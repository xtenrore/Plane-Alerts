"""Community Setup Wizard API routes (0.0.0.0 LAN detection, Static IP guidance & Exposure Mode)."""
from __future__ import annotations

import asyncio
from typing import Any

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, Field

from app.config import settings
from app.v7.db import v7_db
from app.v7.first_owner import owner_exists
from app.v7.relay_client import community_relay_client, detect_lan_ip
from app.v7.security import AuthContext, client_ip, from_home_network, require_owner_csrf
from app.version import VERSION

router = APIRouter(prefix="/setup", tags=["v7-setup"])


class SetupExposureRequest(BaseModel):
    exposure_mode: str = Field(..., pattern="^(lan_only|lan_plus_cloud|hosted)$")
    cloud_url: str = Field(default="https://planealerts-api.xtenrore.com", max_length=200)


@router.get("/info")
async def setup_environment_info(request: Request) -> dict[str, Any]:
    """Setup readiness for everybody, and for callers from the home network also where the server is found there."""
    needs_owner = not await owner_exists()
    if not from_home_network(request):
        return {"version": VERSION, "needs_initial_owner_setup": needs_owner}
    lan_ip = await asyncio.to_thread(detect_lan_ip)
    port = int(settings.port)
    exposure_mode = str(await v7_db.aget_setting("exposure_mode", settings.v7_exposure_mode or "lan_only"))
    return {
        "version": VERSION,
        "bind_host": settings.host or "0.0.0.0",
        "port": port,
        "lan_ip": lan_ip,
        "lan_url": f"http://{lan_ip}:{port}",
        "setup_url": f"http://{lan_ip}:{port}/setup",
        "needs_initial_owner_setup": needs_owner,
        "exposure_mode": exposure_mode,
        "cloud_url": settings.v7_cloud_url,
        "relay_client": community_relay_client.snapshot(),
        "static_ip_recommendation": (
            f"Reserve a Static DHCP IP for {lan_ip} in your router settings so your LAN address "
            f"http://{lan_ip}:{port} never changes after a reboot."
        ),
    }


@router.post("/exposure")
async def update_setup_exposure(
    payload: SetupExposureRequest,
    request: Request,
    ctx: AuthContext = Depends(require_owner_csrf),
) -> dict[str, Any]:
    updated = await v7_db.aset_settings({"exposure_mode": payload.exposure_mode}, actor_user_id=ctx.user_id)
    await v7_db.awrite_audit(
        action="setup_update_exposure",
        actor_user_id=ctx.user_id,
        actor_label=ctx.actor_label,
        target_type="system_settings",
        target_id="exposure_mode",
        ip_address=client_ip(request),
        details={"exposure_mode": payload.exposure_mode, "cloud_url": payload.cloud_url},
    )
    return {"ok": True, "exposure_mode": updated["exposure_mode"]}
