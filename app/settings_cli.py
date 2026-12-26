"""Plane Alerts v6.7 Interactive Terminal Settings CLI & .env Configurator.

Manages host-level operator settings cleanly from the terminal without touching
Telegram `/settings` (which remains dedicated to spotter alert profiles):
  1. Anonymous Community Telemetry (`TELEMETRY_ENABLED`, `TELEMETRY_ENDPOINT`)
  2. Overnight Auto-Updates (`PLANE_ALERTS_AUTO_UPDATE`, `update_policy` in
     `.community/installation.json`)
  3. Auto-Update Interval (`PLANE_ALERTS_UPDATE_INTERVAL_DAYS`: 1, 3, or 7 days)
  4. Overnight Update Hour (`PLANE_ALERTS_UPDATE_HOUR`: 0..23 UTC)
  5. Prediction Lab Storage Cap (`PREDICTION_LAB_MAX_GB`)

Supports both an interactive menu (`python -m app.settings_cli`) and
scriptable flags (`--show`, `--telemetry on|off`, `--auto-update on|off`,
`--update-interval 1|3|7`, `--update-hour 4`, `--prediction-lab-max-gb 20`).
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass
import json
import os
from pathlib import Path
import sys
import tempfile
from typing import Any

from app.telemetry_v67 import DEFAULT_TELEMETRY_ENDPOINT
from app.version import VERSION

DEFAULT_ROUTE_ORACLE_URL = "https://routes.xtenrore.com"
ALLOWED_UPDATE_INTERVALS = (1, 3, 7)


@dataclass
class HostSettings:
    telemetry_enabled: bool = True
    telemetry_endpoint: str = DEFAULT_TELEMETRY_ENDPOINT
    auto_update_enabled: bool = True
    update_interval_days: int = 1
    update_hour: int = 4
    prediction_lab_max_gb: float = 2.0
    route_oracle_enabled: bool = True
    route_oracle_url: str = DEFAULT_ROUTE_ORACLE_URL
    route_oracle_local_fallback_enabled: bool = True
    route_oracle_local_max_days: int = 30
    route_oracle_local_max_mb: int = 500

    def as_dict(self) -> dict[str, Any]:
        return {
            "telemetry_enabled": self.telemetry_enabled,
            "telemetry_endpoint": self.telemetry_endpoint,
            "auto_update_enabled": self.auto_update_enabled,
            "update_interval_days": self.update_interval_days,
            "update_hour": self.update_hour,
            "prediction_lab_max_gb": self.prediction_lab_max_gb,
            "route_oracle_enabled": self.route_oracle_enabled,
            "route_oracle_url": self.route_oracle_url,
            "route_oracle_local_fallback_enabled": self.route_oracle_local_fallback_enabled,
            "route_oracle_local_max_days": self.route_oracle_local_max_days,
            "route_oracle_local_max_mb": self.route_oracle_local_max_mb,
        }


def _parse_bool(raw: str | None, default: bool) -> bool:
    if raw is None or not str(raw).strip():
        return default
    return str(raw).strip().lower() not in {"0", "false", "no", "off", "manual"}


def _parse_env_file(env_path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    if not env_path.is_file():
        return values
    for line in env_path.read_text(encoding="utf-8", errors="replace").splitlines():
        s = line.strip()
        if not s or s.startswith("#") or "=" not in s:
            continue
        k, v = s.split("=", 1)
        values[k.strip()] = v.strip().strip('"').strip("'")
    return values


def _write_env_updates(env_path: Path, updates: dict[str, str]) -> None:
    lines: list[str] = []
    if env_path.is_file():
        lines = env_path.read_text(encoding="utf-8", errors="replace").splitlines()
    seen: set[str] = set()
    new_lines: list[str] = []
    for line in lines:
        stripped = line.strip()
        if stripped and not stripped.startswith("#") and "=" in stripped:
            key = stripped.split("=", 1)[0].strip()
            if key in updates:
                new_lines.append(f"{key}={updates[key]}")
                seen.add(key)
                continue
        new_lines.append(line)
    for k, v in updates.items():
        if k not in seen:
            new_lines.append(f"{k}={v}")
    env_path.parent.mkdir(parents=True, exist_ok=True)
    _replace_file(env_path, "\n".join(new_lines) + "\n")


def _replace_file(path: Path, text: str) -> None:
    """The old file stays until the new one is complete. Only the owner may read it, from the first moment on."""
    handle, name = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as file:
            file.write(text)
        os.replace(name, path)
    except BaseException:
        Path(name).unlink(missing_ok=True)
        raise


def _installation_json(root: Path) -> Path:
    """The same place as installation_paths() in scripts/community_installer_v55.py."""
    return (root.parent / "plane-alerts-data" if root.name == "app" else root / ".community") / "installation.json"


def _sync_installation_json(root: Path, cfg: HostSettings) -> None:
    meta_path = _installation_json(root)
    if not meta_path.parent.exists():
        meta_path.parent.mkdir(parents=True, exist_ok=True)
    meta: dict[str, Any] = {}
    if meta_path.is_file():
        try:
            loaded = json.loads(meta_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                meta = loaded
        except Exception:
            meta = {}
    meta["update_policy"] = "automatic" if cfg.auto_update_enabled else "manual"
    meta["update_interval_days"] = int(cfg.update_interval_days)
    meta["update_hour"] = int(cfg.update_hour)
    meta["telemetry_enabled"] = bool(cfg.telemetry_enabled)
    _replace_file(meta_path, json.dumps(meta, indent=2) + "\n")


def load_host_settings(root: Path) -> HostSettings:
    env_vals = _parse_env_file(root / ".env")
    meta_path = _installation_json(root)
    meta: dict[str, Any] = {}
    if meta_path.is_file():
        try:
            loaded = json.loads(meta_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                meta = loaded
        except Exception:
            meta = {}

    tel_enabled = _parse_bool(env_vals.get("TELEMETRY_ENABLED"), True)
    tel_endpoint = (env_vals.get("TELEMETRY_ENDPOINT") or "").strip() or DEFAULT_TELEMETRY_ENDPOINT

    if "PLANE_ALERTS_AUTO_UPDATE" in env_vals:
        auto_upd = _parse_bool(env_vals.get("PLANE_ALERTS_AUTO_UPDATE"), True)
    elif "update_policy" in meta:
        auto_upd = str(meta.get("update_policy", "")).strip().lower() == "automatic"
    else:
        auto_upd = True

    raw_interval = env_vals.get("PLANE_ALERTS_UPDATE_INTERVAL_DAYS") or str(meta.get("update_interval_days") or "1")
    try:
        interval = int(raw_interval)
    except ValueError:
        interval = 1
    if interval not in ALLOWED_UPDATE_INTERVALS:
        interval = 1

    raw_hour = env_vals.get("PLANE_ALERTS_UPDATE_HOUR") or str(meta.get("update_hour") or "4")
    try:
        hour = max(0, min(23, int(raw_hour)))
    except ValueError:
        hour = 4

    raw_gb = env_vals.get("PREDICTION_LAB_MAX_GB") or "2.0"
    try:
        max_gb = max(0.25, float(raw_gb))
    except ValueError:
        max_gb = 2.0

    ro_enabled = _parse_bool(env_vals.get("ROUTE_ORACLE_ENABLED"), True)
    ro_url = (env_vals.get("ROUTE_ORACLE_URL") or "").strip() or DEFAULT_ROUTE_ORACLE_URL
    ro_fb_enabled = _parse_bool(env_vals.get("ROUTE_ORACLE_LOCAL_FALLBACK_ENABLED"), True)
    try:
        ro_max_days = max(1, min(365, int(env_vals.get("ROUTE_ORACLE_LOCAL_MAX_DAYS") or "30")))
    except ValueError:
        ro_max_days = 30
    try:
        ro_max_mb = max(64, min(20480, int(env_vals.get("ROUTE_ORACLE_LOCAL_MAX_MB") or "500")))
    except ValueError:
        ro_max_mb = 500

    return HostSettings(
        telemetry_enabled=tel_enabled,
        telemetry_endpoint=tel_endpoint,
        auto_update_enabled=auto_upd,
        update_interval_days=interval,
        update_hour=hour,
        prediction_lab_max_gb=round(max_gb, 2),
        route_oracle_enabled=ro_enabled,
        route_oracle_url=ro_url,
        route_oracle_local_fallback_enabled=ro_fb_enabled,
        route_oracle_local_max_days=ro_max_days,
        route_oracle_local_max_mb=ro_max_mb,
    )


def save_host_settings(root: Path, cfg: HostSettings) -> HostSettings:
    interval = cfg.update_interval_days if cfg.update_interval_days in ALLOWED_UPDATE_INTERVALS else 1
    hour = max(0, min(23, int(cfg.update_hour)))
    max_gb = max(0.25, round(float(cfg.prediction_lab_max_gb), 2))
    endpoint = (cfg.telemetry_endpoint or "").strip() or DEFAULT_TELEMETRY_ENDPOINT
    ro_url = (cfg.route_oracle_url or "").strip() or DEFAULT_ROUTE_ORACLE_URL
    ro_max_days = max(1, min(365, int(cfg.route_oracle_local_max_days)))
    ro_max_mb = max(64, min(20480, int(cfg.route_oracle_local_max_mb)))
    normalized = HostSettings(
        telemetry_enabled=bool(cfg.telemetry_enabled),
        telemetry_endpoint=endpoint,
        auto_update_enabled=bool(cfg.auto_update_enabled),
        update_interval_days=interval,
        update_hour=hour,
        prediction_lab_max_gb=max_gb,
        route_oracle_enabled=bool(cfg.route_oracle_enabled),
        route_oracle_url=ro_url,
        route_oracle_local_fallback_enabled=bool(cfg.route_oracle_local_fallback_enabled),
        route_oracle_local_max_days=ro_max_days,
        route_oracle_local_max_mb=ro_max_mb,
    )
    _write_env_updates(
        root / ".env",
        {
            "TELEMETRY_ENABLED": "true" if normalized.telemetry_enabled else "false",
            "TELEMETRY_ENDPOINT": normalized.telemetry_endpoint,
            "PLANE_ALERTS_AUTO_UPDATE": "true" if normalized.auto_update_enabled else "false",
            "PLANE_ALERTS_UPDATE_INTERVAL_DAYS": str(normalized.update_interval_days),
            "PLANE_ALERTS_UPDATE_HOUR": str(normalized.update_hour),
            "PREDICTION_LAB_MAX_GB": str(normalized.prediction_lab_max_gb),
            "ROUTE_ORACLE_ENABLED": "true" if normalized.route_oracle_enabled else "false",
            "ROUTE_ORACLE_URL": normalized.route_oracle_url,
            "ROUTE_ORACLE_LOCAL_FALLBACK_ENABLED": "true" if normalized.route_oracle_local_fallback_enabled else "false",
            "ROUTE_ORACLE_LOCAL_MAX_DAYS": str(normalized.route_oracle_local_max_days),
            "ROUTE_ORACLE_LOCAL_MAX_MB": str(normalized.route_oracle_local_max_mb),
        },
    )
    _sync_installation_json(root, normalized)
    return normalized


def _format_table(cfg: HostSettings, root: Path) -> str:
    return "\n".join([
        f"Plane Alerts v{VERSION} — Host & Operator Settings ({root})",
        "-" * 62,
        f"  1. Community Telemetry   : {'ENABLED' if cfg.telemetry_enabled else 'DISABLED'}",
        f"     Telemetry Endpoint    : {cfg.telemetry_endpoint}",
        f"  2. Auto Overnight Updates: {'ENABLED' if cfg.auto_update_enabled else 'DISABLED'}",
        f"  3. Update Check Interval : every {cfg.update_interval_days} day(s)",
        f"  4. Overnight Update Hour : {cfg.update_hour:02d}:00 UTC",
        f"  5. Prediction Lab Cap    : {cfg.prediction_lab_max_gb:.2f} GiB (oldest-first FIFO)",
        f"  6. Route History Oracle  : {'ENABLED' if cfg.route_oracle_enabled else 'DISABLED'} ({cfg.route_oracle_url})",
        f"  7. Local Oracle Fallback : {'ENABLED' if cfg.route_oracle_local_fallback_enabled else 'DISABLED'} ({cfg.route_oracle_local_max_days}d / {cfg.route_oracle_local_max_mb} MB cap)",
        "-" * 62,
        "Changes are written to .env and .community/installation.json.",
        "Restart the Plane Alerts service after changing settings.",
    ])


def interactive_menu(root: Path) -> int:
    cfg = load_host_settings(root)
    while True:
        print("\n" + _format_table(cfg, root))
        print("\nChoose an option:")
        print("  [1] Toggle Community Telemetry (on/off)")
        print("  [2] Toggle Overnight Auto-Updates (on/off)")
        print("  [3] Change Update Interval (1 / 3 / 7 days)")
        print("  [4] Change Overnight Update Hour (0..23 UTC)")
        print("  [5] Change Prediction Lab Max Storage (GiB)")
        print("  [6] Change Telemetry Endpoint URL")
        print("  [s] Save & Exit")
        print("  [q] Quit without saving")
        try:
            choice = input("Select > ").strip().lower()
        except (EOFError, KeyboardInterrupt):
            print("\nExited without saving.")
            return 0
        if choice == "1":
            cfg.telemetry_enabled = not cfg.telemetry_enabled
        elif choice == "2":
            cfg.auto_update_enabled = not cfg.auto_update_enabled
        elif choice == "3":
            raw = input("Interval in days (1, 3, or 7): ").strip()
            if raw in {"1", "3", "7"}:
                cfg.update_interval_days = int(raw)
            else:
                print("Invalid choice; please pick 1, 3, or 7.")
        elif choice == "4":
            raw = input("Overnight update hour UTC (0-23): ").strip()
            try:
                h = int(raw)
                if 0 <= h <= 23:
                    cfg.update_hour = h
                else:
                    print("Hour must be between 0 and 23.")
            except ValueError:
                print("Please enter an integer between 0 and 23.")
        elif choice == "5":
            raw = input("Prediction Lab max storage in GiB (e.g. 2 or 20): ").strip()
            try:
                val = float(raw)
                if val >= 0.25:
                    cfg.prediction_lab_max_gb = round(val, 2)
                else:
                    print("Minimum allowed cap is 0.25 GiB.")
            except ValueError:
                print("Please enter a valid number.")
        elif choice == "6":
            raw = input(f"Telemetry endpoint URL [{DEFAULT_TELEMETRY_ENDPOINT}]: ").strip()
            cfg.telemetry_endpoint = raw or DEFAULT_TELEMETRY_ENDPOINT
        elif choice == "s":
            saved = save_host_settings(root, cfg)
            print("\nSaved settings:\n" + _format_table(saved, root))
            return 0
        elif choice == "q":
            print("Cancelled; no files modified.")
            return 0
        else:
            print("Unknown selection.")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=f"Plane Alerts v{VERSION} Terminal Settings CLI")
    parser.add_argument("--root", default=".", help="Plane Alerts installation directory (default: .)")
    parser.add_argument("--show", action="store_true", help="Display current settings and exit")
    parser.add_argument("--json", action="store_true", help="Output settings as JSON")
    parser.add_argument("--telemetry", choices=["on", "off"], help="Enable or disable anonymous community telemetry")
    parser.add_argument("--telemetry-endpoint", help="Override community telemetry endpoint URL")
    parser.add_argument("--auto-update", choices=["on", "off"], help="Enable or disable overnight automatic updates")
    parser.add_argument("--update-interval", type=int, choices=list(ALLOWED_UPDATE_INTERVALS), help="Update interval in days (1, 3, 7)")
    parser.add_argument("--update-hour", type=int, help="Preferred overnight update hour UTC (0-23)")
    parser.add_argument("--prediction-lab-max-gb", type=float, help="Prediction Lab FIFO storage cap in GiB")
    parser.add_argument("--route-oracle", choices=["on", "off"], help="Enable or disable Route History Oracle")
    parser.add_argument("--route-oracle-url", help="Override Route History Oracle URL")
    parser.add_argument("--route-oracle-local-fallback", choices=["on", "off"], help="Enable or disable automatic local regional fallback")
    parser.add_argument("--route-oracle-local-max-days", type=int, help="Local regional fallback retention days (1-365; default 30)")
    parser.add_argument("--route-oracle-local-max-mb", type=int, help="Local regional fallback FIFO storage cap in MB (64-20480)")
    args = parser.parse_args(argv)

    root = Path(args.root).expanduser().resolve()
    cfg = load_host_settings(root)

    mutated = False
    if args.telemetry is not None:
        cfg.telemetry_enabled = args.telemetry == "on"
        mutated = True
    if args.telemetry_endpoint is not None:
        cfg.telemetry_endpoint = args.telemetry_endpoint.strip() or DEFAULT_TELEMETRY_ENDPOINT
        mutated = True
    if args.auto_update is not None:
        cfg.auto_update_enabled = args.auto_update == "on"
        mutated = True
    if args.update_interval is not None:
        cfg.update_interval_days = int(args.update_interval)
        mutated = True
    if args.update_hour is not None:
        if not (0 <= args.update_hour <= 23):
            parser.error("--update-hour must be between 0 and 23")
        cfg.update_hour = int(args.update_hour)
        mutated = True
    if args.prediction_lab_max_gb is not None:
        if args.prediction_lab_max_gb < 0.25:
            parser.error("--prediction-lab-max-gb must be at least 0.25")
        cfg.prediction_lab_max_gb = round(float(args.prediction_lab_max_gb), 2)
        mutated = True
    if args.route_oracle is not None:
        cfg.route_oracle_enabled = args.route_oracle == "on"
        mutated = True
    if args.route_oracle_url is not None:
        cfg.route_oracle_url = args.route_oracle_url.strip() or DEFAULT_ROUTE_ORACLE_URL
        mutated = True
    if args.route_oracle_local_fallback is not None:
        cfg.route_oracle_local_fallback_enabled = args.route_oracle_local_fallback == "on"
        mutated = True
    if args.route_oracle_local_max_days is not None:
        if not (1 <= args.route_oracle_local_max_days <= 365):
            parser.error("--route-oracle-local-max-days must be between 1 and 365")
        cfg.route_oracle_local_max_days = int(args.route_oracle_local_max_days)
        mutated = True
    if args.route_oracle_local_max_mb is not None:
        if not (64 <= args.route_oracle_local_max_mb <= 20480):
            parser.error("--route-oracle-local-max-mb must be between 64 and 20480")
        cfg.route_oracle_local_max_mb = int(args.route_oracle_local_max_mb)
        mutated = True

    if mutated:
        cfg = save_host_settings(root, cfg)
        if args.json:
            print(json.dumps(cfg.as_dict(), indent=2))
        else:
            print(_format_table(cfg, root))
        return 0

    if args.show or args.json:
        if args.json:
            print(json.dumps(cfg.as_dict(), indent=2))
        else:
            print(_format_table(cfg, root))
        return 0

    return interactive_menu(root)


if __name__ == "__main__":
    raise SystemExit(main())
