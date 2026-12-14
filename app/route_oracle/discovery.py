"""Dynamic adsb.lol archive discovery — zero hardcoded years, multi-year rolling lookups.

Discovery pipeline (live-verified against adsb.lol):
1. Fetch `https://www.adsb.lol/docs/open-data/historical.md` (with HTML fallback on
   `/docs/open-data/historical`) to find the canonical GitHub repository pointer
   (`https://github.com/adsblol/globe_history`).
2. Follow HTTP 301/302 redirect on `globe_history` to learn the active year repo
   automatically (`globe_history_2026`, `globe_history_2027`, ...).
3. Enumerate `https://api.github.com/orgs/adsblol/repos` to map every yearly
   `globe_history_<YYYY>` repository needed for rolling 365-day queries crossing
   year boundaries (e.g., 2025-12-11 -> 2026-12-11).
4. Resolve each UTC date `YYYY-MM-DD` to its best GitHub Release (`prod-0` preferred,
   automatically falling back to `prod-1` or `staging-0` if `prod-0` is missing or
   abnormally small per adsb.lol's own guidance).
"""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
import json
import logging
import os
from pathlib import Path
import re
import time
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from .models import DiscoveredRelease, ReleaseAsset

logger = logging.getLogger(__name__)

ADSBLOL_HISTORICAL_MD_URL = "https://www.adsb.lol/docs/open-data/historical.md"
ADSBLOL_HISTORICAL_HTML_URL = "https://www.adsb.lol/docs/open-data/historical"
DEFAULT_CANONICAL_REPO_URL = "https://github.com/adsblol/globe_history"
GITHUB_API_BASE = "https://api.github.com"

_GITHUB_REPO_RE = re.compile(r"https://github\.com/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)")
_YEAR_REPO_RE = re.compile(r"^globe_history_(\d{4})$")
_PART_SUFFIX_RE = re.compile(r"\.tar(?:\.([a-z]{2}))?$")


def _load_github_token(token: str | None = None) -> str:
    if token and token.strip():
        return token.strip()
    env_tok = os.getenv("GITHUB_TOKEN") or os.getenv("GH_TOKEN") or os.getenv("ROUTE_ORACLE_GITHUB_TOKEN") or ""
    if env_tok.strip():
        return env_tok.strip()
    # Optional homelab secret file outside git repos
    for candidate in (
        Path("/home/Plane Alerts/.secrets/github_pat"),
        Path.home() / ".secrets" / "github_pat",
    ):
        try:
            if candidate.is_file():
                val = candidate.read_text(encoding="utf-8").strip()
                if val:
                    return val
        except OSError:
            continue
    return ""


def _http_get_text(
    url: str,
    *,
    headers: dict[str, str] | None = None,
    timeout_s: float = 12.0,
) -> tuple[int, str, dict[str, str], str]:
    """Perform an HTTP GET returning (status, final_url, lower_headers, body_text)."""
    req_headers = {
        "User-Agent": "PlaneAlerts-RouteOracle/6.8 (+https://github.com/xtenrore/Plane-Alerts)",
        "Accept": "application/vnd.github+json, text/markdown, text/html;q=0.9, */*;q=0.5",
    }
    if headers:
        req_headers.update(headers)
    req = Request(url, headers=req_headers, method="GET")
    with urlopen(req, timeout=timeout_s) as resp:
        body = resp.read().decode("utf-8", errors="replace")
        hdrs = {k.lower(): v for k, v in resp.headers.items()}
        return (int(resp.status), str(resp.geturl()), hdrs, body)


class AdsbLolArchiveDiscovery:
    """Discovers adsb.lol yearly archive repos and daily split-tar GitHub Releases dynamically."""

    def __init__(
        self,
        *,
        github_token: str | None = None,
        docs_md_url: str = ADSBLOL_HISTORICAL_MD_URL,
        docs_html_url: str = ADSBLOL_HISTORICAL_HTML_URL,
        timeout_s: float = 12.0,
    ) -> None:
        self._token = _load_github_token(github_token)
        self._docs_md_url = docs_md_url
        self._docs_html_url = docs_html_url
        self._timeout_s = float(timeout_s)

        self._canonical_org: str = "adsblol"
        self._active_repo: str = ""
        self._year_repos: dict[int, str] = {}
        self._discovery_expires_at: float = 0.0
        self._etags: dict[str, tuple[str, Any]] = {}
        self._release_cache: dict[str, tuple[float, DiscoveredRelease | None]] = {}

    def _github_headers(self, etag: str | None = None) -> dict[str, str]:
        hdrs = {
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        }
        if self._token:
            hdrs["Authorization"] = f"Bearer {self._token}"
        if etag:
            hdrs["If-None-Match"] = etag
        return hdrs

    def _github_get_json(self, url: str) -> Any:
        cached_etag, cached_payload = self._etags.get(url, ("", None))
        try:
            status, _, resp_hdrs, body = _http_get_text(
                url,
                headers=self._github_headers(cached_etag or None),
                timeout_s=self._timeout_s,
            )
            if status == 200:
                payload = json.loads(body)
                new_etag = resp_hdrs.get("etag", "")
                if new_etag:
                    self._etags[url] = (new_etag, payload)
                return payload
        except HTTPError as exc:
            if exc.code == 304 and cached_payload is not None:
                return cached_payload
            if exc.code == 404:
                return None
            raise
        return cached_payload

    def discover_repositories(self, *, force_refresh: bool = False) -> dict[int, str]:
        """Discover active & historical `globe_history_<YYYY>` repos starting from adsb.lol's site."""
        now = time.monotonic()
        if not force_refresh and self._year_repos and now < self._discovery_expires_at:
            return dict(self._year_repos)

        canonical_url = DEFAULT_CANONICAL_REPO_URL
        # Step 1: Parse adsb.lol main site's open-data/historical documentation
        for doc_url in (self._docs_md_url, self._docs_html_url):
            try:
                _, _, _, text = _http_get_text(doc_url, timeout_s=self._timeout_s)
                matches = _GITHUB_REPO_RE.findall(text)
                for slug in matches:
                    cleaned = slug.rstrip(").,;\"'")
                    if "globe_history" in cleaned.lower():
                        canonical_url = f"https://github.com/{cleaned}"
                        self._canonical_org = cleaned.split("/", 1)[0]
                        break
                if canonical_url != DEFAULT_CANONICAL_REPO_URL or matches:
                    break
            except Exception as exc:
                logger.debug("adsblol_docs_probe_failed url=%s err=%s", doc_url, exc)

        # Step 2: Follow GitHub redirect on canonical URL (e.g. globe_history -> globe_history_2026)
        year_repos: dict[int, str] = {}
        try:
            _, final_url, _, _ = _http_get_text(canonical_url, timeout_s=self._timeout_s)
            m = _GITHUB_REPO_RE.search(final_url)
            if m:
                slug = m.group(1).rstrip("/")
                org, repo = slug.split("/", 1)
                self._canonical_org = org
                self._active_repo = slug
                ym = _YEAR_REPO_RE.match(repo)
                if ym:
                    year_repos[int(ym.group(1))] = slug
        except Exception as exc:
            logger.debug("adsblol_redirect_probe_failed url=%s err=%s", canonical_url, exc)

        # Step 3: Enumerate org repos to catch prior/next year repos (e.g. 2025 + 2026 + 2027)
        try:
            org_url = f"{GITHUB_API_BASE}/orgs/{self._canonical_org}/repos?per_page=100&sort=updated"
            repos = self._github_get_json(org_url)
            if isinstance(repos, list):
                for item in repos:
                    name = str(item.get("name") or "")
                    ym = _YEAR_REPO_RE.match(name)
                    if ym:
                        yr = int(ym.group(1))
                        full = str(item.get("full_name") or f"{self._canonical_org}/{name}")
                        year_repos[yr] = full
        except Exception as exc:
            logger.warning("adsblol_org_repo_enum_failed org=%s err=%s", self._canonical_org, exc)

        # Fallback deterministic year mapping if network momentarily restricted
        if not year_repos:
            cur_year = datetime.now(timezone.utc).year
            for yr in (cur_year - 1, cur_year, cur_year + 1):
                year_repos[yr] = f"{self._canonical_org}/globe_history_{yr}"

        if not self._active_repo and year_repos:
            latest_yr = max(year_repos)
            self._active_repo = year_repos[latest_yr]

        self._year_repos = year_repos
        self._discovery_expires_at = now + 6 * 3600.0
        return dict(year_repos)

    @property
    def active_repo(self) -> str:
        if not self._active_repo:
            self.discover_repositories()
        return self._active_repo

    def repo_for_date(self, target_date: date) -> str:
        repos = self.discover_repositories()
        if target_date.year in repos:
            return repos[target_date.year]
        # Force one refresh in case the calendar just rolled into a new year (e.g. 2027-01-01)
        repos = self.discover_repositories(force_refresh=True)
        if target_date.year in repos:
            return repos[target_date.year]
        return f"{self._canonical_org}/globe_history_{target_date.year}"

    def rolling_dates(self, *, days: int = 365, reference_utc: datetime | None = None) -> list[date]:
        """Return exact rolling dates `[ref - days, ..., ref - 1]` spanning year boundaries cleanly.

        Example: on 2026-12-11 with days=365, spans 2025-12-11 through 2026-12-10 (newest first).
        """
        ref = (reference_utc or datetime.now(timezone.utc)).astimezone(timezone.utc)
        # Include today-1 back to today-days; also check today if published early
        start_day = ref.date()
        return [start_day - timedelta(days=offset) for offset in range(1, max(1, int(days)) + 1)]

    @staticmethod
    def _parse_release_assets(raw_release: dict[str, Any]) -> tuple[ReleaseAsset, ...]:
        assets_raw = raw_release.get("assets") or []
        parsed: list[tuple[str, ReleaseAsset]] = []
        for a in assets_raw:
            name = str(a.get("name") or "")
            url = str(a.get("browser_download_url") or "")
            size = int(a.get("size") or 0)
            if not name or not url or size <= 0:
                continue
            m = _PART_SUFFIX_RE.search(name)
            if not m:
                continue
            suffix = m.group(1) or ""
            parsed.append((suffix, ReleaseAsset(name=name, url=url, size_bytes=size)))
        # Ensure deterministic concatenation order: .tar or .tar.aa, .tar.ab, .tar.ac ...
        parsed.sort(key=lambda item: (item[0], item[1].name))
        return tuple(item[1] for item in parsed)

    def resolve_release_for_date(
        self,
        target_date: date,
        *,
        min_healthy_bytes: int = 400_000_000,
    ) -> DiscoveredRelease | None:
        """Resolve the best GitHub Release for `target_date` (`prod-0` -> `prod-1` -> `staging-0`).

        Follows adsb.lol's README rule: prefer `planes-readsb-prod-0`, falling back to
        `prod-1` or `staging-0` if `prod-0` is missing or anomalously truncated.
        """
        date_str = target_date.isoformat()
        cached = self._release_cache.get(date_str)
        now = time.monotonic()
        if cached and now < cached[0]:
            return cached[1]

        repo = self.repo_for_date(target_date)
        tag_date = target_date.strftime("%Y.%m.%d")
        variants = ("prod-0", "prod-1", "staging-0")
        candidates: list[DiscoveredRelease] = []

        for variant in variants:
            tag = f"v{tag_date}-planes-readsb-{variant}"
            url = f"{GITHUB_API_BASE}/repos/{repo}/releases/tags/{tag}"
            try:
                raw = self._github_get_json(url)
            except (HTTPError, URLError, TimeoutError) as exc:
                logger.debug("release_tag_probe_error tag=%s repo=%s err=%s", tag, repo, exc)
                continue
            if not isinstance(raw, dict):
                continue
            assets = self._parse_release_assets(raw)
            if not assets:
                continue
            total_bytes = sum(a.size_bytes for a in assets)
            rel = DiscoveredRelease(
                utc_date=date_str,
                repo_full_name=repo,
                tag_name=str(raw.get("tag_name") or tag),
                source_variant=variant,
                published_at=str(raw.get("published_at") or ""),
                total_size_bytes=total_bytes,
                assets=assets,
            )
            candidates.append(rel)
            # If primary prod-0 looks completely healthy (>= min_healthy_bytes), stop immediately
            if variant == "prod-0" and total_bytes >= min_healthy_bytes:
                self._release_cache[date_str] = (now + 3600.0, rel)
                return rel

        if not candidates:
            # Cache miss briefly (15 min) so newly published releases are picked up promptly
            self._release_cache[date_str] = (now + 900.0, None)
            return None

        # Choose the healthiest release: if prod-0 is <35% of the largest candidate, pick largest
        best = candidates[0]
        largest = max(candidates, key=lambda r: r.total_size_bytes)
        if best.total_size_bytes < largest.total_size_bytes * 0.35:
            best = largest
        self._release_cache[date_str] = (now + 3600.0, best)
        return best
