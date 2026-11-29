"""Persistent Private AI Ops v2 Settings, Encrypted GitHub Token Store & Daily Auto-Triage Scheduler.

- Stores settings permanently on the Railway persistent volume (`/data/prediction_lab/ai_ops/settings.json`, 0600).
- Encrypts the saved GitHub token at rest using a key derived from `ADMIN_PASSWORD` (stdlib HMAC-SHA256 stream + MAC).
- Mirrors ONLY the secret-free schedule config (`auto_triage_enabled`, `auto_triage_time`,
  `auto_triage_tz_offset`, `auto_triage_provider`, `auto_triage_model`) to GitHub branch
  `prediction-lab-data` at `prediction_lab/ai_ops/schedule.json` so GitHub Actions always
  honors the exact provider & model selected in `/ai-ops`.
- Default schedule: every day at `00:00 GMT+3` (`+03:00`, i.e. `21:00 UTC`).
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import os
import pathlib
import re
import secrets
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx

from app.config import settings as app_settings
from app.private_ai_ops_v63 import DATA_BRANCH_NAME
from app.private_ai_ops_v63.key_router import (
    AUTO_FREE_PROVIDER,
    DEFAULT_PROVIDER_ORDER,
    RECOMMENDED_MODELS_BY_PROVIDER,
)

logger = logging.getLogger(__name__)

_TIME_RE = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")
_TZ_RE = re.compile(r"^([+-])([01]\d):([0-5]\d)$")

DEFAULT_SCHEDULE_CONFIG: dict[str, Any] = {
    "auto_triage_enabled": True,
    "auto_triage_time": "00:00",
    "auto_triage_tz_offset": "+03:00",
    "auto_triage_provider": "openrouter",
    "auto_triage_model": RECOMMENDED_MODELS_BY_PROVIDER["openrouter"][0]["id"],
    "last_auto_triage_date": "",
    "last_auto_triage_status": "",
    # Auto-Route Free-Tier Pool: when ON, waiting tasks are dispatched automatically
    # across whichever API keys/providers are currently available (free-tier models).
    "auto_route_enabled": False,
    "auto_route_max_concurrency": 3,
    "auto_route_last_tick": "",
    "auto_route_last_status": "",
}


def _lab_root() -> pathlib.Path:
    return pathlib.Path(os.environ.get("PREDICTION_LAB_ROOT", "/data/prediction_lab"))


def settings_file_path(lab_root: pathlib.Path | None = None) -> pathlib.Path:
    root = lab_root or _lab_root()
    return root / "ai_ops" / "settings.json"


def _encryption_key() -> bytes:
    secret = (app_settings.admin_password or "").strip() or "plane-alerts-local-fallback-key"
    return hashlib.sha256(f"plane-alerts-ai-ops-token-v1:{secret}".encode("utf-8")).digest()


def _keystream(key: bytes, nonce: bytes, length: int) -> bytes:
    out = bytearray()
    counter = 0
    while len(out) < length:
        block = hmac.new(key, nonce + counter.to_bytes(4, "big"), hashlib.sha256).digest()
        out.extend(block)
        counter += 1
    return bytes(out[:length])


def encrypt_token(plaintext: str) -> str:
    """Encrypt token using stdlib HMAC-SHA256 stream + HMAC tag."""
    raw = plaintext.strip().encode("utf-8")
    if not raw:
        return ""
    key = _encryption_key()
    nonce = secrets.token_bytes(16)
    stream = _keystream(key, nonce, len(raw))
    ct = bytes(a ^ b for a, b in zip(raw, stream))
    tag = hmac.new(key, nonce + ct, hashlib.sha256).digest()[:16]
    return "enc1:" + base64.urlsafe_b64encode(nonce + tag + ct).decode("ascii")


def decrypt_token(blob: str) -> str:
    if not blob or not blob.startswith("enc1:"):
        return ""
    try:
        packed = base64.urlsafe_b64decode(blob[5:].encode("ascii"))
        if len(packed) <= 32:
            return ""
        nonce, tag, ct = packed[:16], packed[16:32], packed[32:]
        key = _encryption_key()
        expected = hmac.new(key, nonce + ct, hashlib.sha256).digest()[:16]
        if not hmac.compare_digest(tag, expected):
            return ""
        stream = _keystream(key, nonce, len(ct))
        return bytes(a ^ b for a, b in zip(ct, stream)).decode("utf-8").strip()
    except Exception:
        return ""


def mask_token_preview(token: str) -> str:
    tok = (token or "").strip()
    if not tok:
        return ""
    if len(tok) <= 8:
        return "••••"
    return f"{tok[:4]}••••{tok[-4:]}"


def parse_tz_offset(tz_str: str) -> timezone:
    m = _TZ_RE.match((tz_str or "").strip())
    if not m:
        return timezone(timedelta(hours=3))
    sign = 1 if m.group(1) == "+" else -1
    hours, mins = int(m.group(2)), int(m.group(3))
    return timezone(timedelta(minutes=sign * (hours * 60 + mins)))


def load_ai_ops_settings(lab_root: pathlib.Path | None = None) -> dict[str, Any]:
    """Load persisted settings merged with defaults (never returns raw plaintext token in public view)."""
    data = dict(DEFAULT_SCHEDULE_CONFIG)
    data["_github_token_enc"] = ""
    path = settings_file_path(lab_root)
    if path.exists():
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                for k in DEFAULT_SCHEDULE_CONFIG:
                    if k in raw:
                        data[k] = raw[k]
                if isinstance(raw.get("_github_token_enc"), str):
                    data["_github_token_enc"] = raw["_github_token_enc"]
        except Exception as exc:
            logger.warning("ai_ops_settings_load_failed err=%s", type(exc).__name__)
    return data


def get_effective_github_token(lab_root: pathlib.Path | None = None) -> tuple[str, str]:
    """Return `(token, source)` checking persisted dashboard token first, then env vars."""
    stored = load_ai_ops_settings(lab_root)
    tok = decrypt_token(str(stored.get("_github_token_enc") or ""))
    if tok:
        return tok, "dashboard_saved"
    for env_name in ("AI_OPS_GITHUB_TOKEN", "GITHUB_TOKEN", "GH_TOKEN"):
        val = os.environ.get(env_name, "").strip()
        if val:
            return val, f"env:{env_name}"
    return "", "none"


def public_ai_ops_settings(lab_root: pathlib.Path | None = None) -> dict[str, Any]:
    """Return secret-free settings safe to send to `/ai-ops` frontend."""
    stored = load_ai_ops_settings(lab_root)
    tok, source = get_effective_github_token(lab_root)
    return {
        "auto_triage_enabled": bool(stored.get("auto_triage_enabled", True)),
        "auto_triage_time": str(stored.get("auto_triage_time") or "00:00"),
        "auto_triage_tz_offset": str(stored.get("auto_triage_tz_offset") or "+03:00"),
        "auto_triage_provider": str(stored.get("auto_triage_provider") or "openrouter"),
        "auto_triage_model": str(stored.get("auto_triage_model") or RECOMMENDED_MODELS_BY_PROVIDER["openrouter"][0]["id"]),
        "last_auto_triage_date": str(stored.get("last_auto_triage_date") or ""),
        "last_auto_triage_status": str(stored.get("last_auto_triage_status") or ""),
        "auto_route_enabled": bool(stored.get("auto_route_enabled", False)),
        "auto_route_max_concurrency": int(stored.get("auto_route_max_concurrency") or 3),
        "auto_route_last_tick": str(stored.get("auto_route_last_tick") or ""),
        "auto_route_last_status": str(stored.get("auto_route_last_status") or ""),
        "github_token_configured": bool(tok),
        "github_token_source": source,
        "github_token_masked": mask_token_preview(tok) if tok else "",
    }


def save_ai_ops_settings(
    updates: dict[str, Any],
    *,
    github_token: str | None = None,
    clear_github_token: bool = False,
    lab_root: pathlib.Path | None = None,
) -> dict[str, Any]:
    """Validate and permanently persist settings (and encrypted GitHub token if provided)."""
    current = load_ai_ops_settings(lab_root)

    if "auto_triage_enabled" in updates:
        current["auto_triage_enabled"] = bool(updates["auto_triage_enabled"])
    if "auto_triage_time" in updates:
        t = str(updates["auto_triage_time"]).strip()
        if not _TIME_RE.match(t):
            raise ValueError("auto_triage_time must be in HH:MM 24-hour format (e.g. 00:00)")
        current["auto_triage_time"] = t
    if "auto_triage_tz_offset" in updates:
        tz = str(updates["auto_triage_tz_offset"]).strip()
        if not _TZ_RE.match(tz):
            raise ValueError("auto_triage_tz_offset must be in ±HH:MM format (e.g. +03:00)")
        current["auto_triage_tz_offset"] = tz
    if "auto_triage_provider" in updates:
        prov = str(updates["auto_triage_provider"]).lower().strip()
        if prov not in DEFAULT_PROVIDER_ORDER and prov != AUTO_FREE_PROVIDER:
            raise ValueError(f"Unsupported provider: {prov}")
        current["auto_triage_provider"] = prov
    if "auto_triage_model" in updates:
        current["auto_triage_model"] = str(updates["auto_triage_model"]).strip()[:128]
    if "last_auto_triage_date" in updates:
        current["last_auto_triage_date"] = str(updates["last_auto_triage_date"]).strip()
    if "last_auto_triage_status" in updates:
        current["last_auto_triage_status"] = str(updates["last_auto_triage_status"]).strip()[:200]
    if "auto_route_enabled" in updates:
        current["auto_route_enabled"] = bool(updates["auto_route_enabled"])
    if "auto_route_max_concurrency" in updates:
        try:
            conc = int(updates["auto_route_max_concurrency"])
        except (TypeError, ValueError):
            raise ValueError("auto_route_max_concurrency must be an integer 1-6")
        current["auto_route_max_concurrency"] = max(1, min(6, conc))
    if "auto_route_last_tick" in updates:
        current["auto_route_last_tick"] = str(updates["auto_route_last_tick"]).strip()[:40]
    if "auto_route_last_status" in updates:
        current["auto_route_last_status"] = str(updates["auto_route_last_status"]).strip()[:240]

    if clear_github_token:
        current["_github_token_enc"] = ""
    elif github_token is not None and github_token.strip():
        current["_github_token_enc"] = encrypt_token(github_token.strip())

    path = settings_file_path(lab_root)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(current, indent=2, sort_keys=True), encoding="utf-8")
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    return public_ai_ops_settings(lab_root)


def should_trigger_auto_triage(
    cfg: dict[str, Any],
    *,
    now_utc: datetime | None = None,
) -> tuple[bool, str]:
    """Return `(should_run, local_date_str)` if daily auto-triage is due now."""
    if not bool(cfg.get("auto_triage_enabled", True)):
        return False, ""
    now = now_utc or datetime.now(timezone.utc)
    tz = parse_tz_offset(str(cfg.get("auto_triage_tz_offset") or "+03:00"))
    local_now = now.astimezone(tz)
    local_date = local_now.strftime("%Y-%m-%d")
    if str(cfg.get("last_auto_triage_date") or "") == local_date:
        return False, local_date

    t_str = str(cfg.get("auto_triage_time") or "00:00").strip()
    m = _TIME_RE.match(t_str)
    if not m:
        return False, local_date
    sched_h, sched_m = int(m.group(1)), int(m.group(2))
    sched_dt = local_now.replace(hour=sched_h, minute=sched_m, second=0, microsecond=0)
    delta_s = (local_now - sched_dt).total_seconds()
    # Trigger within a 15-minute window starting at scheduled time so restarts don't miss it
    if 0.0 <= delta_s < 900.0:
        return True, local_date
    return False, local_date


async def sync_schedule_to_github(
    pub_cfg: dict[str, Any],
    *,
    token: str,
    repo: str,
) -> bool:
    """Persist ONLY secret-free schedule.json to `prediction-lab-data` so GitHub Actions uses it."""
    if not token:
        return False
    schedule_payload = {
        "schema": "plane-alerts-ai-ops-schedule-v2",
        "auto_triage_enabled": pub_cfg["auto_triage_enabled"],
        "auto_triage_time": pub_cfg["auto_triage_time"],
        "auto_triage_tz_offset": pub_cfg["auto_triage_tz_offset"],
        "auto_triage_provider": pub_cfg["auto_triage_provider"],
        "auto_triage_model": pub_cfg["auto_triage_model"],
        "auto_route_enabled": pub_cfg.get("auto_route_enabled", False),
        "auto_route_max_concurrency": pub_cfg.get("auto_route_max_concurrency", 3),
        "updated_at": datetime.now(timezone.utc).replace(microsecond=0).isoformat(),
    }
    url = f"https://api.github.com/repos/{repo}/contents/prediction_lab/ai_ops/schedule.json"
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "User-Agent": "PlaneAlerts-AIOps/6.3",
    }
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(12.0)) as client:
            existing_sha = None
            get_resp = await client.get(url, params={"ref": DATA_BRANCH_NAME}, headers=headers)
            if get_resp.status_code == 200:
                existing_sha = (get_resp.json() or {}).get("sha")
            content_b64 = base64.b64encode(
                json.dumps(schedule_payload, indent=2, sort_keys=True).encode("utf-8")
            ).decode("ascii")
            body: dict[str, Any] = {
                "message": "Private AI Ops v2: update auto-triage schedule & preferred model",
                "content": content_b64,
                "branch": DATA_BRANCH_NAME,
            }
            if existing_sha:
                body["sha"] = existing_sha
            put_resp = await client.put(url, headers=headers, json=body)
            return put_resp.status_code in (200, 201)
    except Exception as exc:
        logger.warning("ai_ops_schedule_github_sync_failed err=%s", type(exc).__name__)
        return False
