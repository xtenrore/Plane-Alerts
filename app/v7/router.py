"""Top-level FastAPI router assembling all Plane Alerts v7.0 API sub-routers."""
from __future__ import annotations

from fastapi import APIRouter

from app.v7.admin_routes import router as v7_admin_router
from app.v7.auth_routes import router as v7_auth_router
from app.v7.live_pages import router as v7_live_router
from app.v7.node_routes import router as v7_node_router
from app.v7.own_keys import router as v7_own_keys_router
from app.v7.push_routes import admin_push_router as v7_admin_push_router
from app.v7.push_routes import router as v7_push_router
from app.v7.requests_desk import admin_router as v7_admin_requests_router
from app.v7.requests_desk import router as v7_requests_router
from app.v7.setup_routes import router as v7_setup_router
from app.v7.smart_location import router as v7_smart_router
from app.v7.user_routes import admin_phase3_router as v7_admin_phase3_router
from app.v7.user_routes import router as v7_user_router
from app.v7.videos import router as v7_videos_router

router = APIRouter(prefix="/api/v7")
router.include_router(v7_auth_router)
router.include_router(v7_setup_router)
router.include_router(v7_user_router)
router.include_router(v7_smart_router)
router.include_router(v7_push_router)
router.include_router(v7_requests_router)
router.include_router(v7_own_keys_router)
router.include_router(v7_live_router)
router.include_router(v7_admin_requests_router)
router.include_router(v7_videos_router)
router.include_router(v7_node_router)
router.include_router(v7_admin_router)
router.include_router(v7_admin_push_router)
router.include_router(v7_admin_phase3_router)

__all__ = ["router"]
