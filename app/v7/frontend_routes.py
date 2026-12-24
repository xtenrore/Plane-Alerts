"""Static asset & SPA route serving for the compiled Plane Alerts v7.0 TypeScript PWA."""
from __future__ import annotations

from pathlib import Path

from fastapi import APIRouter, HTTPException
from fastapi.responses import FileResponse

STATIC_DIST_DIR = Path(__file__).resolve().parent / "static_dist"

frontend_router = APIRouter(include_in_schema=False)


def _index_file() -> Path:
    return STATIC_DIST_DIR / "index.html"


def has_built_frontend() -> bool:
    return _index_file().is_file()


def serve_spa_index() -> FileResponse:
    idx = _index_file()
    if not idx.is_file():
        raise HTTPException(status_code=404, detail="Plane Alerts v7 frontend bundle is not built.")
    return FileResponse(idx, media_type="text/html", headers={"Cache-Control": "no-cache"})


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


@frontend_router.get("/developers")
@frontend_router.get("/auth")
@frontend_router.get("/setup")
@frontend_router.get("/app")
@frontend_router.get("/summaries")
@frontend_router.get("/admin-v7")
@frontend_router.get("/settings/{rest:path}")
async def pwa_spa_routes(rest: str = "") -> FileResponse:
    return serve_spa_index()
