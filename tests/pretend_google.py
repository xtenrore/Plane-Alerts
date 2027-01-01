"""A Google that exists only in memory: the sign-in, uploads in pieces, and what YouTube says about a video later."""
from __future__ import annotations

import base64
from datetime import datetime, timezone
import hashlib
import json
import re
from urllib.parse import parse_qs, urlsplit

import httpx

CLIENT_ID, SECRET = "1234567890-abcdef.apps.googleusercontent.com", "GOCSPX-very-secret-value"
RIGHTS = "https://www.googleapis.com/auth/youtube.upload https://www.googleapis.com/auth/youtube.readonly https://www.googleapis.com/auth/yt-analytics.readonly https://www.googleapis.com/auth/youtube.force-ssl"


def client_file(*addresses: str) -> str:
    return json.dumps({"web": {"client_id": CLIENT_ID, "project_id": "plane-alerts", "auth_uri": "https://evil.example/auth", "token_uri": "https://evil.example/token", "client_secret": SECRET, "redirect_uris": list(addresses)}})


class PretendGoogle:
    def __init__(self) -> None:
        self.codes: dict[str, dict] = {}
        self.passes: set[str] = set()
        self.refresh: set[str] = set()
        self.revoked: list[str] = []
        self.rights, self.channel, self.privacy, self.upload_status = RIGHTS, ("UC123", "Plane Alerts"), "public", "uploaded"
        self.sessions: dict[str, dict] = {}
        self.videos: dict[str, dict] = {}
        self.covers: dict[str, bytes] = {}
        self.fail: list[tuple[str, int, str]] = []  # (part of the address, status, reason), each used once
        self.break_after: int | None = None  # the line breaks after this many pieces have arrived
        self.lose_last_answer = False  # the last piece arrives, its answer does not
        self.take_at_most: int | None = None
        self.asked: list[tuple[str, str]] = []
        self.watched: float | None = 61.4
        self.followers: dict = {"subscriberCount": "12", "hiddenSubscriberCount": False}
        self.before_answer = None  # called while a question about videos is on its way
        self._n = 0

    def _new(self, kind: str) -> str:
        self._n += 1
        return f"{kind}-{self._n:05d}-secret"

    def sign_in(self, url: str) -> tuple[str, str]:
        """What the owner does in the browser. Returns the state and a code."""
        q = {key: value[0] for key, value in parse_qs(urlsplit(url).query).items()}
        assert urlsplit(url).netloc == "accounts.google.com" and q["client_id"] == CLIENT_ID and q["code_challenge_method"] == "S256"
        assert q["access_type"] == "offline" and set(q["scope"].split()) == set(RIGHTS.split())
        code = self._new("code")
        self.codes[code] = {"challenge": q["code_challenge"], "redirect": q["redirect_uri"]}
        return q["state"], code

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.answer)

    @staticmethod
    def error(status: int, reason: str) -> httpx.Response:
        return httpx.Response(status, json={"error": {"code": status, "message": f"secret-looking text {SECRET}", "errors": [{"reason": reason, "domain": "youtube"}]}})

    def answer(self, request: httpx.Request) -> httpx.Response:
        host, path = request.url.host, request.url.path
        self.asked.append((request.method, path))
        for item in self.fail:
            if item[0] in str(request.url):
                self.fail.remove(item)
                return self.error(item[1], item[2])
        if host == "oauth2.googleapis.com":
            return self._oauth(path, {key: value[0] for key, value in parse_qs(request.content.decode()).items()})
        assert host in ("www.googleapis.com", "youtubeanalytics.googleapis.com"), f"asked a stranger: {host}"
        if request.headers.get("authorization", "").removeprefix("Bearer ") not in self.passes:
            return self.error(401, "authError")
        q = dict(request.url.params)
        if host == "youtubeanalytics.googleapis.com":
            return httpx.Response(200, json={"rows": [[self.watched]] if self.watched is not None else []})
        if path == "/upload/youtube/v3/videos":
            return self._begin(request) if request.method == "POST" else self._piece(request)
        if path == "/upload/youtube/v3/thumbnails/set":
            self.covers[q["videoId"]] = request.content
            return httpx.Response(200, json={})
        if path == "/youtube/v3/channels":
            if self.channel is None:
                return httpx.Response(200, json={"items": []})
            return httpx.Response(200, json={"items": [{"id": self.channel[0], "snippet": {"title": self.channel[1]}, "statistics": self.followers, "contentDetails": {"relatedPlaylists": {"uploads": "UU123"}}}]})
        if path == "/youtube/v3/playlistItems":
            return httpx.Response(200, json={"items": [{"snippet": {"title": v["snippet"]["title"], "publishedAt": v["at"], "resourceId": {"videoId": key}}} for key, v in self.videos.items()]})
        if path == "/youtube/v3/videos" and request.method == "PUT":
            if "youtube.force-ssl" not in self.rights:
                return self.error(403, "insufficientPermissions")
            sent = json.loads(request.content)
            if sent["id"] not in self.videos:
                return self.error(404, "videoNotFound")
            old = self.videos[sent["id"]]["status"]
            # Like YouTube: what is left out goes back to its standard.
            self.videos[sent["id"]]["status"] = {"embeddable": True, "selfDeclaredMadeForKids": None, **sent["status"], "uploadStatus": old["uploadStatus"]}
            return httpx.Response(200, json={"id": sent["id"], "status": self.videos[sent["id"]]["status"]})
        if path == "/youtube/v3/videos":
            assert "maxResults" not in q  # Google does not take it together with ids
            answer = httpx.Response(200, json={"items": [{"id": key, "status": self.videos[key]["status"], "statistics": {"viewCount": "1204", "likeCount": "88"}} for key in q["id"].split(",") if key in self.videos]})
            if self.before_answer:
                self.before_answer()
            return answer
        raise AssertionError(f"unknown question {request.method} {request.url}")

    def _oauth(self, path: str, form: dict[str, str]) -> httpx.Response:
        if path == "/revoke":
            self.revoked.append(form["token"])
            self.refresh.discard(form["token"])
            return httpx.Response(200, json={})
        if (form.get("client_id"), form.get("client_secret")) != (CLIENT_ID, SECRET):
            return httpx.Response(401, json={"error": "invalid_client"})
        out = {"access_token": self._new("pass"), "expires_in": 3599, "scope": self.rights, "token_type": "Bearer"}
        if form["grant_type"] == "authorization_code":
            begun = self.codes.pop(form["code"], None)
            proof = base64.urlsafe_b64encode(hashlib.sha256(form.get("code_verifier", "").encode()).digest()).rstrip(b"=").decode()
            if begun is None or proof != begun["challenge"] or form["redirect_uri"] != begun["redirect"]:
                return httpx.Response(400, json={"error": "invalid_grant"})
            out["refresh_token"] = self._new("refresh")
            self.refresh.add(out["refresh_token"])
        elif form["refresh_token"] not in self.refresh:
            return httpx.Response(400, json={"error": "invalid_grant", "error_description": "Token has been expired or revoked."})
        self.passes.add(out["access_token"])
        return httpx.Response(200, json=out)

    def _begin(self, request: httpx.Request) -> httpx.Response:
        key = self._new("session")
        self.sessions[key] = {"about": json.loads(request.content), "size": int(request.headers["x-upload-content-length"]), "data": b"", "video": None}
        return httpx.Response(200, headers={"location": f"https://www.googleapis.com/upload/youtube/v3/videos?uploadType=resumable&upload_id={key}"})

    def _piece(self, request: httpx.Request) -> httpx.Response:
        one = self.sessions.get(request.url.params["upload_id"])
        if one is None:
            return httpx.Response(404)
        if request.content:
            start, end, size = (int(x) for x in re.fullmatch(r"bytes (\d+)-(\d+)/(\d+)", request.headers["content-range"]).groups())
            assert start == len(one["data"]) and end - start + 1 == len(request.content) and size == one["size"], "gap or overlap"
            assert (end + 1 == size) or len(request.content) % (256 * 1024) == 0
            if self.break_after is not None:
                if self.break_after == 0:
                    raise httpx.ReadError("line broke", request=request)
                self.break_after -= 1
            one["data"] += request.content[: self.take_at_most]
        else:
            assert request.headers["content-range"] == f"bytes */{one['size']}"
        if len(one["data"]) == one["size"]:
            if one["video"] is None:
                one["video"] = f"vid{len(self.videos):08d}"
                about = one["about"]
                assert about["status"]["privacyStatus"] == "public"
                self.videos[one["video"]] = {**about, "data": one["data"], "at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"), "status": {**about["status"], "privacyStatus": self.privacy, "uploadStatus": self.upload_status}}
            if self.lose_last_answer:
                self.lose_last_answer = False
                raise httpx.ReadTimeout("no answer", request=request)
            return httpx.Response(200 if request.content else 201, json={"id": one["video"], "status": self.videos[one["video"]]["status"]})
        return httpx.Response(308, headers={"range": f"bytes=0-{len(one['data']) - 1}"} if one["data"] else {})
