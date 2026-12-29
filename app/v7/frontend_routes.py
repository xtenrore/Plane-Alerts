"""Static asset & SPA route serving for the compiled Plane Alerts v7.0 TypeScript PWA."""
from __future__ import annotations

from functools import lru_cache
import hashlib
from html import escape
import os
import re
from pathlib import Path

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse, PlainTextResponse, Response

from app.config import settings

STATIC_DIST_DIR = Path(__file__).resolve().parent / "static_dist"

frontend_router = APIRouter(include_in_schema=False)


def _index_file() -> Path:
    return STATIC_DIST_DIR / "index.html"


def has_built_frontend() -> bool:
    return _index_file().is_file()


def configured_address() -> str:
    """The public address of this server, or nothing when none was set up."""
    address = settings.v7_public_base_url.strip().rstrip("/")
    return address if address.startswith(("http://", "https://")) else ""


_BUILT_FOR = "https://planealerts.xtenrore.com"  # what frontend/index.html says
_ONLY_WITH_AN_ADDRESS = ('rel="canonical"', 'property="og:url"', '"url":')


@lru_cache(maxsize=4)
def _page(path: Path, _changed: int, address: str) -> tuple[bytes, str]:
    """The start page for this server. Otherwise every installation tells search engines that it is a copy of ours."""
    text = path.read_text(encoding="utf-8")
    if address:
        text = text.replace(_BUILT_FOR, escape(address))
    else:
        lines = text.splitlines(keepends=True)
        text = "".join(line for line in lines if _BUILT_FOR not in line or not any(mark in line for mark in _ONLY_WITH_AN_ADDRESS))
        text = text.replace(_BUILT_FOR, "")
    body = text.encode("utf-8")
    return body, f'"{hashlib.sha256(body).hexdigest()[:32]}"'


def serve_spa_index() -> Response:
    idx = _index_file()
    if not idx.is_file():
        raise HTTPException(status_code=404, detail="Plane Alerts v7 frontend bundle is not built.")
    body, etag = _page(idx, idx.stat().st_mtime_ns, configured_address())
    return Response(body, media_type="text/html", headers={"Cache-Control": "no-cache", "ETag": etag})


def _safe_child(subdir: str, filename: str) -> Path:
    base = (STATIC_DIST_DIR / subdir).resolve()
    target = (base / filename).resolve()
    if base not in target.parents or not target.is_file():
        raise HTTPException(status_code=404, detail="Asset not found.")
    return target


@frontend_router.get("/manifest.webmanifest")
async def pwa_manifest() -> FileResponse:
    path = STATIC_DIST_DIR / "manifest.webmanifest"
    if not path.is_file():
        raise HTTPException(status_code=404, detail="manifest.webmanifest not found.")
    return FileResponse(
        path,
        media_type="application/manifest+json",
        headers={"Cache-Control": "no-cache"},
    )


@frontend_router.get("/sw.js")
async def pwa_service_worker() -> FileResponse:
    path = STATIC_DIST_DIR / "sw.js"
    if not path.is_file():
        raise HTTPException(status_code=404, detail="sw.js not found.")
    return FileResponse(
        path,
        media_type="application/javascript",
        headers={"Cache-Control": "no-cache", "Service-Worker-Allowed": "/"},
    )


@frontend_router.get("/assets/{filename:path}")
async def pwa_assets(filename: str) -> FileResponse:
    path = _safe_child("assets", filename)
    return FileResponse(path, headers={"Cache-Control": "public, max-age=31536000, immutable"})


@frontend_router.get("/icons/{filename:path}")
async def pwa_icons(filename: str) -> FileResponse:
    path = _safe_child("icons", filename)
    return FileResponse(path, headers={"Cache-Control": "public, max-age=86400"})


@frontend_router.get("/icon")
@frontend_router.get("/favicon.ico")
async def site_icon() -> FileResponse:
    """The icon under one short address, and where browsers look for it by themselves."""
    return FileResponse(_safe_child("icons", "icon-512.png"), media_type="image/png", headers={"Cache-Control": "public, max-age=86400"})


def _site_address(request: Request) -> str:
    """The public address of this server: the one that was set up, or else the one it was asked under."""
    return configured_address() or str(request.base_url).rstrip("/")


LEGAL = ("/privacy", "/terms", "/kvkk", "/cookies", "/data-deletion", "/contact")


@frontend_router.get("/sitemap.xml")
async def sitemap(request: Request) -> Response:
    base = escape(_site_address(request))
    pages = "".join(f"  <url><loc>{base}{path}</loc></url>\n" for path in ("/", "/developers", "/auth", *LEGAL))
    return Response(
        f'<?xml version="1.0" encoding="UTF-8"?>\n<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n{pages}</urlset>\n',
        media_type="application/xml",
        headers={"Cache-Control": "public, max-age=3600"},
    )


@frontend_router.get("/robots.txt")
async def robots(request: Request) -> PlainTextResponse:
    closed = "".join(f"Disallow: {path}\n" for path in ("/app", "/summaries", "/settings/", "/setup", "/admin", "/api/internal/"))
    return PlainTextResponse(
        f"User-agent: *\n{closed}Allow: /\nSitemap: {_site_address(request)}/sitemap.xml\n",
        headers={"Cache-Control": "public, max-age=3600"},
    )


_GOOGLE_PROOF = os.getenv("GOOGLE_SITE_VERIFICATION_FILE", "").strip()
if re.fullmatch(r"google[0-9a-z]+\.html", _GOOGLE_PROOF):

    @frontend_router.get(f"/{_GOOGLE_PROOF}")
    async def google_site_verification() -> PlainTextResponse:
        return PlainTextResponse(f"google-site-verification: {_GOOGLE_PROOF}\n")


@frontend_router.get("/privacy")
@frontend_router.get("/terms")
@frontend_router.get("/kvkk")
@frontend_router.get("/cookies")
@frontend_router.get("/data-deletion")
@frontend_router.get("/contact")
@frontend_router.get("/developers")
@frontend_router.get("/auth")
@frontend_router.get("/setup")
@frontend_router.get("/app")
@frontend_router.get("/summaries")
@frontend_router.get("/admin-v7")
@frontend_router.get("/settings/{rest:path}")
async def pwa_spa_routes(rest: str = "") -> Response:
    return serve_spa_index()
