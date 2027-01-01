"""Talks to Google for the "Videos" page: the sign-in, the upload in pieces, and the figures afterwards.

Everything here answers with plain data or raises `Trouble`, whose words are written for the owner. What Google sent is
never repeated in an error or a log, because it can hold a token or the address of a running upload.
"""
from __future__ import annotations

import base64
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import hashlib
import json
import logging
import re
import time
from typing import Any
from urllib.parse import urlencode, urlsplit
from zoneinfo import ZoneInfo

import httpx

from app.aircraft.providers import get_http_client

logger = logging.getLogger(__name__)

SIGN_IN = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN = "https://oauth2.googleapis.com/token"
REVOKE = "https://oauth2.googleapis.com/revoke"
API = "https://www.googleapis.com/youtube/v3"
UPLOAD = "https://www.googleapis.com/upload/youtube/v3"
FIGURES = "https://youtubeanalytics.googleapis.com/v2/reports"

UPLOAD_RIGHT = "https://www.googleapis.com/auth/youtube.upload"
READ_RIGHT = "https://www.googleapis.com/auth/youtube.readonly"
FIGURES_RIGHT = "https://www.googleapis.com/auth/yt-analytics.readonly"
MANAGE_RIGHT = "https://www.googleapis.com/auth/youtube.force-ssl"  # to take a published video back
PIECE = 8 * 1024 * 1024  # Google wants a multiple of 256 KB

_CLIENT_ID = re.compile(r"[\w-]{5,200}\.apps\.googleusercontent\.com")
_WAIT = httpx.Timeout(connect=10.0, read=30.0, write=30.0, pool=10.0)
_WAIT_PIECE = httpx.Timeout(connect=10.0, read=120.0, write=120.0, pool=10.0)


class Trouble(Exception):
    """`kind`: "passing" (try again by itself), "pause" (for now nothing works, until `until`), "signin" (the owner has
    to connect again), "setup" (something in the Google project), "video" (this one video) or "gone" (this upload)."""

    def __init__(self, kind: str, words: str, until: datetime | None = None, reason: str = "") -> None:
        super().__init__(words)
        self.kind, self.words, self.until, self.reason = kind, words, until, reason


@dataclass(frozen=True, slots=True)
class Client:
    id: str
    secret: str
    addresses: tuple[str, ...] = ()


def read_client_file(text: str) -> Client:
    try:
        data = json.loads(text)
    except ValueError:
        data = None
    if not isinstance(data, dict):
        raise ValueError("This is not the file from Google. It ends in .json and its name starts with client_secret.")
    if "installed" in data:
        raise ValueError("This file belongs to a \"Desktop app\". Create the client again and choose \"Web application\".")
    if data.get("type") == "service_account":
        raise ValueError("This is the key of a service account. Create an OAuth client of the type \"Web application\" instead.")
    web = data.get("web")
    client_id, secret = (str(web.get("client_id") or ""), str(web.get("client_secret") or "")) if isinstance(web, dict) else ("", "")
    if not _CLIENT_ID.fullmatch(client_id):
        raise ValueError("This is not the file from Google. It ends in .json and its name starts with client_secret.")
    if not re.fullmatch(r"[\x21-\x7e]{10,200}", secret):
        raise ValueError("The secret is missing in this file. Google shows it only once: add a new secret to the client and download the file again.")
    addresses = web.get("redirect_uris")
    # The other addresses in the file are ignored on purpose: a changed file must not send the secret somewhere else.
    return Client(client_id, secret, tuple(str(a)[:300] for a in addresses[:20]) if isinstance(addresses, list) else ())


def challenge_of(verifier: str) -> str:
    return base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest()).rstrip(b"=").decode("ascii")


def sign_in_address(client: Client, redirect: str, state: str, verifier: str) -> str:
    return SIGN_IN + "?" + urlencode({
        "client_id": client.id, "redirect_uri": redirect, "response_type": "code", "scope": " ".join((UPLOAD_RIGHT, READ_RIGHT, FIGURES_RIGHT, MANAGE_RIGHT)),
        "access_type": "offline", "prompt": "consent select_account", "state": state, "code_challenge": challenge_of(verifier), "code_challenge_method": "S256",
    })


def _next_midnight_pacific() -> datetime:
    """When Google gives out the new daily allowance."""
    day = datetime.now(ZoneInfo("America/Los_Angeles")).date() + timedelta(days=1)
    return datetime(day.year, day.month, day.day, 0, 5, tzinfo=ZoneInfo("America/Los_Angeles")).astimezone(timezone.utc)


_VIDEO_WORDS = {
    "invalidTitle": "YouTube does not accept the title.", "invalidDescription": "YouTube does not accept the description.",
    "invalidTags": "YouTube does not accept the tags.", "uploadTooLarge": "The video is too large for YouTube.",
    "invalidVideoMetadata": "YouTube does not accept the title, description or tags.", "badRequest": "YouTube does not accept this video file.",
    "forbiddenPrivacySetting": "YouTube does not let this channel publish publicly.", "mediaBodyRequired": "The video file is empty.",
}


def _trouble(answer: httpx.Response) -> Trouble:
    """What an answer that is no success means."""
    try:
        error = answer.json().get("error")
        reasons = {str(e.get("reason")) for e in error.get("errors") or ()} | {str(d.get("reason")) for d in error.get("details") or () if d.get("reason")}
    except (ValueError, AttributeError, TypeError):
        reasons = set()
    code, reason = answer.status_code, next(iter(sorted(reasons)), "")
    logger.warning("youtube_refused status=%d reasons=%s", code, ",".join(sorted(re.sub(r"\W", "", r)[:40] for r in reasons)))
    if reasons & {"accessNotConfigured", "SERVICE_DISABLED"}:
        return Trouble("setup", "A part of YouTube is not switched on in your Google project. Do step 2 again, wait five minutes, then try again.", reason=reason)
    if "youtubeSignupRequired" in reasons:
        return Trouble("signin", "This Google account has no YouTube channel. Create one on YouTube, then connect again.", reason=reason)
    if reasons & {"quotaExceeded", "dailyLimitExceeded"}:
        return Trouble("pause", "Google's allowance for today is used up. It goes on by itself tomorrow.", _next_midnight_pacific(), reason)
    if "uploadLimitExceeded" in reasons:
        return Trouble("pause", "YouTube lets this channel upload no more videos today. It goes on by itself later.", datetime.now(timezone.utc) + timedelta(hours=12), reason)
    if code == 429 or code >= 500 or code == 408 or reasons & {"rateLimitExceeded", "userRateLimitExceeded", "uploadRateLimitExceeded", "backendError"}:
        return Trouble("passing", "YouTube has a problem at the moment.", reason=reason)
    if code == 401 or reasons & {"insufficientPermissions", "ACCESS_TOKEN_SCOPE_INSUFFICIENT"}:
        return Trouble("signin", "Google has ended the connection. Connect YouTube again.", reason=reason)
    known = next((_VIDEO_WORDS[r] for r in sorted(reasons) if r in _VIDEO_WORDS), None)
    if known:
        return Trouble("video", known, reason=reason)
    if code == 403:
        return Trouble("video", "YouTube does not allow this. Open YouTube Studio and look for a message about your channel.", reason=reason)
    return Trouble("video", "YouTube refused this video.", reason=reason)


async def _ask(method: str, address: str, *, wait: httpx.Timeout = _WAIT, **more: Any) -> httpx.Response:
    try:
        return await (await get_http_client()).request(method, address, timeout=wait, follow_redirects=False, **more)
    except (httpx.HTTPError, httpx.InvalidURL) as exc:
        logger.warning("youtube_unreachable error=%s", type(exc).__name__)
        raise Trouble("passing", "YouTube cannot be reached at the moment.") from None


def _json(answer: httpx.Response) -> dict[str, Any]:
    try:
        data = answer.json()
    except ValueError:
        data = None
    if not isinstance(data, dict):
        raise Trouble("passing", "YouTube gave an answer that makes no sense.")
    return data


async def _token(form: dict[str, str]) -> dict[str, Any]:
    answer = await _ask("POST", TOKEN, data=form)
    if answer.status_code == 200:
        data = _json(answer)
        if not data.get("access_token"):
            raise Trouble("passing", "Google gave an answer that makes no sense.")
        return data
    try:
        error = str(answer.json().get("error") or "")
    except (ValueError, AttributeError):
        error = ""
    logger.warning("youtube_token_refused status=%d error=%s", answer.status_code, re.sub(r"\W", "", error)[:40])
    if answer.status_code >= 500 or answer.status_code == 429:
        raise Trouble("passing", "Google has a problem at the moment.")
    if error in {"invalid_client", "unauthorized_client", "deleted_client"}:
        raise Trouble("signin", "Google does not know this project file any more. Disconnect, then upload a new file.", reason=error)
    if error == "redirect_uri_mismatch":
        raise Trouble("setup", "The address from step 4 is missing in your Google project, or it is not exactly the same.", reason=error)
    raise Trouble("signin", "Google has ended the connection. Connect YouTube again.", reason=error)


async def trade_code(client: Client, code: str, verifier: str, redirect: str) -> dict[str, Any]:
    return await _token({"grant_type": "authorization_code", "code": code, "client_id": client.id, "client_secret": client.secret, "redirect_uri": redirect, "code_verifier": verifier})


async def end_connection(token: str) -> None:
    """Tells Google to forget the permission. Here it is deleted either way."""
    try:
        await _ask("POST", REVOKE, data={"token": token})
    except Trouble:
        pass


class YouTube:
    """One connected channel. A pass for an hour is fetched when needed and only kept in memory."""

    def __init__(self, client: Client, refresh_token: str, access: str = "") -> None:
        self._client, self._refresh = client, refresh_token
        self._access, self._until = access, time.monotonic() + 3000.0 if access else 0.0

    async def _pass(self) -> str:
        if not self._access or time.monotonic() >= self._until:
            data = await _token({"grant_type": "refresh_token", "refresh_token": self._refresh, "client_id": self._client.id, "client_secret": self._client.secret})
            self._access, self._until = str(data["access_token"]), time.monotonic() + max(60.0, float(data.get("expires_in") or 3600) - 300.0)
        return self._access

    async def _signed(self, method: str, address: str, headers: dict[str, str] | None = None, **more: Any) -> httpx.Response:
        answer = await _ask(method, address, headers={**(headers or {}), "Authorization": f"Bearer {await self._pass()}"}, **more)
        if answer.status_code == 401:  # the pass was withdrawn early. With a new one it either works, or the connection is over.
            self._access = ""
            answer = await _ask(method, address, headers={**(headers or {}), "Authorization": f"Bearer {await self._pass()}"}, **more)
        return answer

    async def _get(self, address: str, **params: str) -> dict[str, Any]:
        answer = await self._signed("GET", address, params=params)
        if answer.status_code != 200:
            raise _trouble(answer)
        return _json(answer)

    async def channel(self) -> tuple[str, str]:
        items = (await self._get(f"{API}/channels", part="snippet", mine="true")).get("items") or []
        if not items:
            raise Trouble("signin", "This Google account has no YouTube channel. Create one on YouTube, then connect again.")
        return str(items[0]["id"]), str((items[0].get("snippet") or {}).get("title") or "Your channel")[:200]

    async def subscribers(self) -> int | None:
        """How many people follow the channel. From 1,000 on YouTube rounds it down, and the owner can hide it."""
        items = (await self._get(f"{API}/channels", part="statistics", mine="true")).get("items") or []
        figures = (items[0].get("statistics") or {}) if items else {}
        value = str(figures.get("subscriberCount") or "")
        return int(value) if value.isdigit() and not figures.get("hiddenSubscriberCount") else None

    async def show(self, video_id: str, public: bool) -> bool:
        """Make a published video public or private. False when it no longer exists."""
        found = (await self.look([video_id])).get(video_id)
        if found is None:
            return False
        # YouTube resets every setting that is left out, so the others are sent back as they are.
        state = found.get("status") or {}
        about = {key: state[key] for key in ("embeddable", "license", "publicStatsViewable", "selfDeclaredMadeForKids", "containsSyntheticMedia") if key in state}
        answer = await self._signed("PUT", f"{API}/videos", params={"part": "status"}, json={"id": video_id, "status": {**about, "privacyStatus": "public" if public else "private"}})
        if answer.status_code == 404:
            return False
        if answer.status_code != 200:
            raise _trouble(answer)
        got = str((_json(answer).get("status") or {}).get("privacyStatus") or "")
        if got != ("public" if public else "private"):
            raise Trouble("video", "YouTube did not change it. Open YouTube Studio and look for a message about this video.")
        return True

    async def begin(self, title: str, description: str, tags: list[str], size: int) -> str:
        """Announce a video. Google answers with an address of its own for the pieces; no video exists before the last one."""
        about = {"snippet": {"title": title, "description": description, "tags": tags}, "status": {"privacyStatus": "public", "selfDeclaredMadeForKids": False, "embeddable": True}}
        answer = await self._signed("POST", f"{UPLOAD}/videos", params={"uploadType": "resumable", "part": "snippet,status"}, json=about,
                                    headers={"X-Upload-Content-Length": str(size), "X-Upload-Content-Type": "video/mp4"})
        if answer.status_code != 200:
            raise _trouble(answer)
        address = answer.headers.get("location", "")
        parts = urlsplit(address)
        if parts.scheme != "https" or not (parts.hostname or "").endswith(".googleapis.com"):
            raise Trouble("passing", "YouTube gave an answer that makes no sense.")
        return address

    async def send(self, address: str, piece: bytes, start: int, size: int) -> tuple[int, dict[str, Any] | None]:
        """Send one piece, or with an empty one ask how much has arrived. Returns that, and the video once it is complete."""
        about = f"bytes {start}-{start + len(piece) - 1}/{size}" if piece else f"bytes */{size}"
        answer = await self._signed("PUT", address, {"Content-Range": about, "Content-Type": "video/mp4"}, content=piece, wait=_WAIT_PIECE)
        if answer.status_code in (200, 201):
            video = _json(answer)
            if not re.fullmatch(r"[\w-]{5,20}", str(video.get("id") or "")):
                raise Trouble("passing", "YouTube gave an answer that makes no sense.")
            return size, video
        if answer.status_code == 308:
            got = re.fullmatch(r"bytes=0-(\d+)", answer.headers.get("range", ""))
            return (int(got[1]) + 1 if got else 0), None
        if answer.status_code in (404, 410):
            raise Trouble("gone", "This upload took too long and has to start again.")
        raise _trouble(answer)

    async def find(self, title: str, since: datetime, known: set[str]) -> dict[str, Any] | None:
        """A video of this channel with exactly this title that arrived since then and that we do not know yet."""
        items = (await self._get(f"{API}/channels", part="contentDetails", mine="true")).get("items") or []
        playlist = str((((items[0] if items else {}).get("contentDetails") or {}).get("relatedPlaylists") or {}).get("uploads") or "")
        if not playlist:
            return None
        for item in (await self._get(f"{API}/playlistItems", part="snippet", playlistId=playlist, maxResults="50")).get("items") or []:
            about = item.get("snippet") or {}
            video_id = str((about.get("resourceId") or {}).get("videoId") or "")
            try:
                arrived = datetime.fromisoformat(str(about.get("publishedAt")).replace("Z", "+00:00"))
            except ValueError:
                continue
            if video_id and video_id not in known and str(about.get("title") or "").strip() == title.strip() and arrived >= since - timedelta(minutes=2):
                return (await self.look([video_id])).get(video_id)
        return None

    async def look(self, ids: list[str]) -> dict[str, dict[str, Any]]:
        """State and figures of up to 50 videos. One that is missing in the answer no longer exists."""
        data = await self._get(f"{API}/videos", part="status,statistics", id=",".join(ids[:50]))
        return {str(item["id"]): item for item in data.get("items") or [] if item.get("id")}

    async def cover(self, video_id: str, picture: bytes) -> None:
        answer = await self._signed("POST", f"{UPLOAD}/thumbnails/set", {"Content-Type": "image/jpeg"}, params={"videoId": video_id, "uploadType": "media"}, content=picture)
        if answer.status_code != 200:
            raise _trouble(answer)

    async def watched(self, video_id: str, since: str) -> float | None:
        """How much of the video people see on average, in percent. YouTube knows this only after a day or two."""
        data = await self._get(FIGURES, ids="channel==MINE", startDate=since[:10], endDate=datetime.now(timezone.utc).strftime("%Y-%m-%d"), metrics="averageViewPercentage", filters=f"video=={video_id}")
        rows = data.get("rows") or []
        return round(float(rows[0][0]), 1) if rows and rows[0] and rows[0][0] is not None else None
