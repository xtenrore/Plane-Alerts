#!/usr/bin/env python3
"""Plane Alerts v5.5 guided community self-hosting installer."""
from __future__ import annotations

import argparse
from collections.abc import Iterator
from contextlib import closing, contextmanager
from datetime import datetime, timezone
import getpass
import hashlib
import json
import os
from pathlib import Path
import platform
import re
import shutil
import signal
import socket
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
import time
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import Request, urlopen
from xml.sax.saxutils import escape

REPO = "xtenrore/Plane-Alerts"
REPO_URL = f"https://github.com/{REPO}.git"
GITHUB_API = f"https://api.github.com/repos/{REPO}"
SEMVER = re.compile(r"^v?(\d+)\.(\d+)\.(\d+)$")
SECRET_KEYS = {
    "TELEGRAM_BOT_TOKEN", "WEBHOOK_SECRET", "MONGO_URI", "OPENSKY_1",
    "OPENSKY_2", "OPENSKY_3", "OPENSKY_4", "OPENSKY_5",
    "OPENSKY_CREDENTIALS_JSON", "GEMINI_API_KEY", "GEMINI_API_KEY_2",
    "GROQ_KEY", "GROQ_KEY_2", "GROQ_API_KEY", "GOOGLE_CONTRAILS_API_KEY",
    "LOCAL_ADSB_AUTH_HEADER", "ADMIN_PASSWORD",
    "V7_NODE_TOKEN", "V7_MASTER_KEY", "RESEND_API_KEY",
}


def detect_lan_ip() -> str:
    """Detect primary LAN IPv4 address so headless Raspberry Pi users get an immediate URL."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.connect(("8.8.8.8", 80))
        ip = str(sock.getsockname()[0])
        if ip and not ip.startswith("127."):
            return ip
    except OSError:
        pass
    finally:
        sock.close()
    return "127.0.0.1"


def heading(title: str) -> None:
    """The same quiet look for every step."""
    print(f"\n  {title}\n  {'-' * len(title)}")


def print_lan_gui_banner(port: int = 8000, exposure_mode: str = "lan_only") -> str:
    """Say where the website of this server is."""
    lan_ip = detect_lan_ip()
    setup_url = f"http://{lan_ip}:{port}/setup"
    heading("Plane Alerts is running.")
    print(f"  Open this address on your phone or computer:\n\n      {setup_url}\n")
    print("  It works inside your own network." if exposure_mode == "lan_only" else f"  Access: {exposure_mode}.")
    print(f"  Tell your router to always give this computer the address {lan_ip}, so the link stays the same.\n")
    return setup_url


def initiate_cloud_pairing(cloud_url: str, node_name: str, lan_url: str, receiver_type: str = "adsb") -> dict[str, Any]:
    """Request a 6-digit zero-port-forwarding pairing code from planealerts.xtenrore.com."""
    base = cloud_url.strip().rstrip("/")
    payload = json.dumps({
        "node_name": node_name[:64],
        "lan_url": lan_url[:200],
        "app_version": "7.0.0",
        "receiver_type": receiver_type[:32],
    }).encode("utf-8")
    return api_json(
        f"{base}/api/v7/nodes/initiate-pairing",
        method="POST",
        data=payload,
        headers={"Content-Type": "application/json"},
        timeout=10.0,
    )


def claim_cloud_pairing(cloud_url: str, pairing_session_id: str, poll_secret: str) -> dict[str, Any]:
    base = cloud_url.strip().rstrip("/")
    payload = json.dumps({
        "pairing_session_id": pairing_session_id,
        "poll_secret": poll_secret,
    }).encode("utf-8")
    return api_json(
        f"{base}/api/v7/nodes/claim-pairing",
        method="POST",
        data=payload,
        headers={"Content-Type": "application/json"},
        timeout=10.0,
    )


def run(cmd: list[str], *, cwd: Path | None = None, check: bool = True, capture: bool = False) -> subprocess.CompletedProcess[str]:
    environment = None
    if cmd[0] == "git" and cwd is not None:
        # The updater runs as root. Git refuses a folder that belongs to somebody else unless it is told to trust it.
        environment = {**os.environ, "GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "safe.directory", "GIT_CONFIG_VALUE_0": str(cwd)}
    return subprocess.run(cmd, cwd=str(cwd) if cwd else None, check=check, text=True,
                          capture_output=capture, env=environment)


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def semver(value: str) -> tuple[int, int, int]:
    match = SEMVER.fullmatch(str(value or "").strip())
    if not match:
        raise ValueError(f"Invalid stable release tag: {value!r}")
    return tuple(int(part) for part in match.groups())  # type: ignore[return-value]


def api_json(url: str, *, method: str = "GET", data: bytes | None = None,
             headers: dict[str, str] | None = None, timeout: float = 10.0) -> Any:
    request_headers = {"User-Agent": "Plane-Alerts-Community-Installer/5.5", "Accept": "application/json"}
    request_headers.update(headers or {})
    request = Request(url, method=method, data=data, headers=request_headers)
    with urlopen(request, timeout=timeout) as response:
        return json.loads(response.read().decode("utf-8"))


def latest_stable_release() -> dict[str, Any]:
    payload = api_json(f"{GITHUB_API}/releases/latest")
    if not isinstance(payload, dict) or payload.get("draft") or payload.get("prerelease"):
        raise RuntimeError("GitHub did not return a stable Plane Alerts release")
    tag = str(payload.get("tag_name") or "")
    semver(tag)
    return payload


def parse_env(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    if not path.exists():
        return values
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        values[key.strip()] = value.strip()
    return values


def render_env(template: Path, updates: dict[str, str]) -> str:
    source = template.read_text(encoding="utf-8").splitlines()
    seen: set[str] = set()
    out: list[str] = []
    for line in source:
        if "=" in line and not line.lstrip().startswith("#"):
            key = line.split("=", 1)[0].strip()
            if key in updates:
                out.append(f"{key}={updates[key]}")
                seen.add(key)
                continue
        out.append(line)
    for key, value in updates.items():
        if key not in seen:
            out.append(f"{key}={value}")
    return "\n".join(out).rstrip() + "\n"


def redact_value(key: str, value: str) -> str:
    upper = key.upper()
    if upper in SECRET_KEYS or (value and any(word in upper for word in ("TOKEN", "SECRET", "PASS", "KEY", "AUTH", "CREDENTIAL"))):
        return "***"
    parsed = urlsplit(value) if "://" in value else None
    if parsed is not None and "@" in parsed.netloc:
        return f"{parsed.scheme}://***@{parsed.netloc.rpartition('@')[2]}"
    if upper in {"LOCAL_ADSB_RECEIVER_LATITUDE", "LOCAL_ADSB_RECEIVER_LONGITUDE"}:
        return "***"
    return value


def write_text_atomic(path: Path, text: str) -> None:
    """The old file stays until the new one is complete, also when the disk is full or the power goes. Only the owner may read it."""
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=path.parent, delete=False)  # made with mode 600
    tmp = Path(handle.name)
    try:
        with handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        tmp.replace(path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def write_json_atomic(path: Path, payload: dict[str, Any]) -> None:
    write_text_atomic(path, json.dumps(payload, indent=2, sort_keys=True) + "\n")


def read_json(path: Path) -> dict[str, Any]:
    """What a file holds, or nothing when it is missing or unreadable."""
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return loaded if isinstance(loaded, dict) else {}


def harden_env(path: Path) -> None:
    if os.name == "nt":
        user = os.environ.get("USERNAME", "")
        if user:
            subprocess.run(["icacls", str(path), "/inheritance:r", "/grant:r", f"{user}:(R,W)", "SYSTEM:(F)", "Administrators:(F)"],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
    else:
        path.chmod(0o600)


def validate_telegram(token: str) -> tuple[bool, str]:
    token = token.strip()
    if not token:
        return False, "Telegram bot token is required"
    try:
        payload = api_json(f"https://api.telegram.org/bot{token}/getMe", timeout=8.0)
        if isinstance(payload, dict) and payload.get("ok"):
            username = str((payload.get("result") or {}).get("username") or "bot")
            return True, f"Telegram authenticated as @{username}"
        return False, "Telegram rejected this bot token"
    except HTTPError as exc:
        return False, f"Telegram rejected this bot token (HTTP {exc.code})"
    except (URLError, TimeoutError, OSError):
        return False, "Telegram could not be reached from this machine"


def _parse_opensky(value: str) -> tuple[str, str] | None:
    value = value.strip()
    if not value:
        return None
    try:
        obj = json.loads(value)
    except json.JSONDecodeError:
        obj = None
    if isinstance(obj, dict):
        client = str(obj.get("clientId") or "").strip()
        secret = str(obj.get("clientSecret") or "").strip()
        return (client, secret) if client and secret else None
    if ":" in value:
        client, secret = value.split(":", 1)
        if client.strip() and secret.strip():
            return client.strip(), secret.strip()
    return None


def validate_opensky(value: str) -> tuple[bool, str]:
    parsed = _parse_opensky(value)
    if parsed is None:
        return False, "OpenSky credential must be clientId:clientSecret or equivalent JSON"
    client_id, client_secret = parsed
    body = urlencode({"grant_type": "client_credentials", "client_id": client_id,
                      "client_secret": client_secret}).encode()
    url = "https://auth.opensky-network.org/auth/realms/opensky-network/protocol/openid-connect/token"
    try:
        payload = api_json(url, method="POST", data=body,
                           headers={"Content-Type": "application/x-www-form-urlencoded"}, timeout=10.0)
        if isinstance(payload, dict) and payload.get("access_token"):
            return True, "OpenSky OAuth2 credentials authenticated"
        return False, "OpenSky authentication did not return an access token"
    except HTTPError as exc:
        return False, f"OpenSky credentials were not accepted (HTTP {exc.code})"
    except (URLError, TimeoutError, OSError):
        return False, "OpenSky authentication endpoint could not be reached"


def check_receiver(url: str) -> tuple[bool, str]:
    base = url.rstrip("/")
    candidates = [base] if base.lower().endswith(".json") else [
        f"{base}/data/aircraft.json", f"{base}/tar1090/data/aircraft.json", f"{base}/aircraft.json"]
    for candidate in candidates:
        try:
            payload = api_json(candidate, timeout=3.0)
            aircraft = payload.get("aircraft") if isinstance(payload, dict) else None
            if isinstance(aircraft, list):
                return True, f"Receiver reachable; aircraft currently reported: {len(aircraft)}"
        except Exception:
            continue
    return False, "Plane Alerts could not reach a supported aircraft JSON endpoint on this receiver"


def choose(prompt: str, options: list[str], default: int = 1) -> int:
    while True:
        print(f"\n  {prompt}\n")
        for index, option in enumerate(options, 1):
            suffix = " (recommended)" if index == default else ""
            print(f"    {index}  {option}{suffix}")
        answer = input(f"\n  Number [{default}]: ").strip()
        if not answer:
            return default
        if answer.lower() in {"q", "quit", "cancel", "c"}:
            raise KeyboardInterrupt
        if answer.isdigit() and 1 <= int(answer) <= len(options):
            return int(answer)
        print("  Type one of the numbers, or Cancel.")


def prompt_secret(label: str, existing: bool = False) -> str:
    suffix = " (press Enter to keep current)" if existing else ""
    return getpass.getpass(f"{label}{suffix}: ").strip()


def venv_python(root: Path) -> Path:
    return root / (".venv/Scripts/python.exe" if os.name == "nt" else ".venv/bin/python")


def wheel_folder(root: Path) -> Path:
    return installation_paths(root)[1].parent / "wheels-for-update"


def airport_sources(root: Path) -> str:
    """A fingerprint of everything the airport database is made from. Empty when the release has none."""
    script = root / "scripts/build_airport_database.py"
    if not script.is_file():
        return ""
    digest = hashlib.sha256()
    aviation = root / "data/aviation"
    for path in (script, *sorted(aviation.glob("ourairports/*.json")), *sorted(aviation.glob("overrides/*.json"))):
        digest.update(path.read_bytes())
    return digest.hexdigest()


AIRPORTS = Path("data/aviation/compiled/global_airports.sqlite3")
AIRPORTS_MADE_FROM = Path("data/aviation/compiled/global_airports.made-from")


def build_airports(root: Path, python: Path) -> None:
    """The sources come from the internet, so they are only fetched when they changed."""
    sources, made_from = airport_sources(root), root / AIRPORTS_MADE_FROM
    if not sources or ((root / AIRPORTS).is_file() and made_from.is_file() and made_from.read_text(encoding="utf-8") == sources):
        return
    run([str(python), str(root / "scripts/build_airport_database.py")], cwd=root)
    made_from.parent.mkdir(parents=True, exist_ok=True)
    made_from.write_text(sources, encoding="utf-8")


def install_dependencies(root: Path) -> None:
    py = venv_python(root)
    if not py.exists():
        run([sys.executable, "-m", "venv", str(root / ".venv")])
    install = [str(py), "-m", "pip", "install"]
    wheels = wheel_folder(root)
    if (wheels / "complete").is_file():  # an update fetched everything while the server was still running
        run([*install, "--no-index", "--find-links", str(wheels), "-r", str(root / "requirements.txt")])
    else:
        run([*install, "--upgrade", "pip", "setuptools", "wheel"])
        run([*install, "-r", str(root / "requirements.txt")])
    build_airports(root, py)


def installation_paths(root: Path) -> tuple[Path, Path, Path]:
    data = root.parent / "plane-alerts-data" if root.name == "app" else root / ".community"
    data.mkdir(parents=True, exist_ok=True)
    return root / ".env", data / "installation.json", data / "setup-state.json"


def old_default_places() -> Path:
    """Where the server keeps its databases when the settings do not name a place (app/local_database_v55.py)."""
    if os.name == "nt":
        return Path(os.environ.get("PROGRAMDATA") or Path.home()) / "PlaneAlerts" / "data"
    return Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share") / "plane-alerts"


def database_places(data_dir: Path, current: dict[str, str]) -> dict[str, str]:
    """Where the databases are. Files that are in use already are never swapped for empty ones."""
    data_dir.mkdir(parents=True, exist_ok=True)

    def folder_of(name: str) -> Path:
        in_use = old_default_places()
        return in_use if (in_use / name).is_file() and not (data_dir / name).is_file() else data_dir

    main = current.get("SQLITE_PATH") or str(folder_of("planealerts.db") / "planealerts.db")
    beside = Path(main).parent if current.get("SQLITE_PATH") else folder_of("planealerts_v7.db")  # as app/v7/db.py looks for it
    return {"SQLITE_PATH": main, "V7_SQLITE_PATH": current.get("V7_SQLITE_PATH") or str(beside / "planealerts_v7.db")}


def configure(root: Path, *, reconfigure: bool = False) -> dict[str, Any]:
    env_path, metadata_path, checkpoint_path = installation_paths(root)
    current = parse_env(env_path)
    state = {"step": "configuration", "updated_at": now_iso(), "secrets": "not-stored"}
    write_json_atomic(checkpoint_path, state)

    # Enter always keeps what is set up. Another database would look like all data was gone.
    uses_mongodb = bool(current) and current.get("DATABASE_BACKEND", "").lower() in {"mongodb", "mongo"}
    db_choice = choose("Database", ["Local Database (SQLite)", "MongoDB Atlas", "Existing MongoDB Server"], 3 if uses_mongodb else 1)
    updates: dict[str, str] = {
        "PLANE_ALERTS_COMMUNITY_SELF_HOST": "true",
        "HOST": current.get("HOST") or "0.0.0.0",
        **database_places(metadata_path.parent / "data", current),
    }
    if db_choice == 1:
        updates["DATABASE_BACKEND"] = "sqlite"
        updates["MONGO_URI"] = current.get("MONGO_URI", "mongodb://localhost:27017")
    else:
        updates["DATABASE_BACKEND"] = "mongodb"
        print("\nMongoDB URI format: mongodb+srv://USERNAME:PASSWORD@cluster.example.mongodb.net/")
        if db_choice == 2:
            print("In MongoDB Atlas, create a database user and allow this machine under Network Access before continuing.")
        uri = prompt_secret("MongoDB connection URI", existing=bool(current.get("MONGO_URI")))
        updates["MONGO_URI"] = uri or current.get("MONGO_URI", "")
        if not updates["MONGO_URI"].startswith(("mongodb://", "mongodb+srv://")):
            raise RuntimeError("MongoDB URI must start with mongodb:// or mongodb+srv://")

    exposure_choice = choose(
        "Network exposure & mobile push mode (binds on 0.0.0.0 so headless Raspberry Pis work over LAN)",
        [
            "LAN Only (0.0.0.0:8000 — private home network)",
            "LAN + Connected to planealerts.xtenrore.com (Zero port forwarding — remote GUI & native iOS/Android push)",
        ],
        2 if current.get("V7_EXPOSURE_MODE") == "lan_plus_cloud" else 1,
    )
    if exposure_choice == 2:
        updates["V7_EXPOSURE_MODE"] = "lan_plus_cloud"
        cloud_url = current.get("V7_CLOUD_URL") or "https://planealerts-api.xtenrore.com"
        updates["V7_CLOUD_URL"] = cloud_url
        if not current.get("V7_NODE_TOKEN"):
            lan_ip = detect_lan_ip()
            node_name = input(f"Station / Node name [{platform.node() or 'My Plane Alerts Pi'}]: ").strip() or (platform.node() or "My Plane Alerts Pi")
            try:
                init = initiate_cloud_pairing(cloud_url, node_name, f"http://{lan_ip}:8000")
                print(f"\n  6-DIGIT PAIRING CODE:  {init['pairing_code']}")
                print(f"  Log into {cloud_url}/app?tab=nodes and enter this code (waiting up to 90s; Ctrl+C to skip)...")
                deadline = time.time() + 90
                while time.time() < deadline:
                    time.sleep(3)
                    claim = claim_cloud_pairing(cloud_url, str(init["pairing_session_id"]), str(init["poll_secret"]))
                    if claim.get("status") == "paired" and claim.get("node_token"):
                        updates["V7_NODE_TOKEN"] = str(claim["node_token"])
                        print("  Paired! Outbound zero-port-forwarding relay token saved.")
                        break
            except Exception as exc:
                print(f"  Cloud pairing deferred ({exc}). You can pair anytime from the browser GUI.")
    else:
        updates["V7_EXPOSURE_MODE"] = "lan_only"

    print("\nAlerts go straight to your phone and computer. Telegram is not needed.")
    print("To use the Telegram bot as well, paste the token from @BotFather. Press Enter to go on without it.")
    while True:
        token = prompt_secret("Legacy Telegram bot token (optional, Enter to skip)", existing=bool(current.get("TELEGRAM_BOT_TOKEN")))
        token = token or current.get("TELEGRAM_BOT_TOKEN", "")
        if not token:
            print("No Telegram. Alerts come from the website.")
            break
        ok, detail = validate_telegram(token)
        print(detail)
        if ok:
            updates["TELEGRAM_BOT_TOKEN"] = token
            break
        if choose("Telegram validation failed", ["Try again", "Skip Legacy Telegram"], 1) == 2:
            break

    open_choice = choose("OpenSky", ["Keep the OpenSky credential" if current.get("OPENSKY_1") else "Skip OpenSky for now", "Configure one OAuth2 client credential"], 1)
    if open_choice == 2:
        print("OpenSky uses OAuth2 client credentials. Enter clientId:clientSecret; the secret is never logged.")
        while True:
            credential = prompt_secret("OpenSky credential", existing=bool(current.get("OPENSKY_1")))
            credential = credential or current.get("OPENSKY_1", "")
            ok, detail = validate_opensky(credential)
            print(detail)
            if ok:
                updates["OPENSKY_1"] = credential
                break
            if choose("OpenSky validation failed", ["Try again", "Skip OpenSky"], 1) == 2:
                break

    receiver_choice = choose("Local ADS-B receiver", ["Keep the receiver" if current.get("LOCAL_ADSB_URL") else "No local receiver", "Configure readsb/dump1090/ultrafeeder receiver"], 1)
    if receiver_choice == 2:
        url = input("Receiver base URL (example http://127.0.0.1:8080): ").strip()
        if not url.startswith(("http://", "https://")):
            raise RuntimeError("Receiver URL must start with http:// or https://")
        ok, detail = check_receiver(url)
        print(detail)
        if not ok and choose("Receiver validation failed", ["Continue with public providers only", "Cancel setup"], 1) == 2:
            raise KeyboardInterrupt
        if ok:
            updates["LOCAL_ADSB_URL"] = url.rstrip("/")
            updates["LOCAL_ADSB_RECEIVER_TYPE"] = "auto"
            print("Receiver location is used only for receiver coverage. Telegram profile locations remain separate.")
            lat = input("Receiver latitude (-90..90): ").strip()
            lon = input("Receiver longitude (-180..180): ").strip()
            coverage = input("Estimated receiver coverage in km [150]: ").strip() or "150"
            lat_f, lon_f, cov_f = float(lat), float(lon), float(coverage)
            if not (-90 <= lat_f <= 90 and -180 <= lon_f <= 180 and 1 <= cov_f <= 800):
                raise RuntimeError("Receiver coordinates/coverage are outside supported ranges")
            updates["LOCAL_ADSB_RECEIVER_LATITUDE"] = str(lat_f)
            updates["LOCAL_ADSB_RECEIVER_LONGITUDE"] = str(lon_f)
            updates["LOCAL_ADSB_RECEIVER_COVERAGE_KM"] = str(cov_f)

    updates.setdefault("POLL_INTERVAL_SECONDS", current.get("POLL_INTERVAL_SECONDS", "5") or "5")
    updates.setdefault("PORT", current.get("PORT", "8000") or "8000")
    updates.setdefault("LOG_LEVEL", current.get("LOG_LEVEL", "INFO") or "INFO")
    previous = read_json(metadata_path)
    manual = not should_update_by_itself(current, previous)
    policy_choice = choose("Stable update policy", ["Automatic stable updates", "Manual updates"], 2 if manual else 1)
    updates["PLANE_ALERTS_AUTO_UPDATE"] = "true" if policy_choice == 1 else "false"
    write_text_atomic(env_path, render_env(root / ".env.example", {**current, **updates}))
    harden_env(env_path)

    metadata = {
        **previous,
        "format": 1,
        "community": True,
        "repository": REPO,
        "installed_at": previous.get("installed_at") or now_iso(),
        "platform": platform.system(),
        "architecture": platform.machine(),
        "database_backend": updates["DATABASE_BACKEND"],
        "update_policy": "automatic" if policy_choice == 1 else "manual",
        "receiver_configured": bool(updates.get("LOCAL_ADSB_URL") or current.get("LOCAL_ADSB_URL")),
        "exposure_mode": updates.get("V7_EXPOSURE_MODE", "lan_only"),
    }
    write_json_atomic(metadata_path, metadata)
    write_json_atomic(checkpoint_path, {"step": "configuration-complete", "updated_at": now_iso(), "secrets": "not-stored"})
    return metadata


def service_name() -> str:
    return "Plane Alerts Community"


UNITS = Path("/etc/systemd/system")
SERVICE, UPDATER = "plane-alerts-community.service", "plane-alerts-community-update"
WRITTEN_BY_US = "# Written by the Plane Alerts installer. Put changes of your own into {name}.d/, this file is replaced."


def has_serve_command(root: Path) -> bool:
    """Releases up to 8.7 have no `planealerts serve`; after going back to one of them it must still start."""
    launcher = root / "scripts/planealerts"
    return launcher.is_file() and 'command == "serve"' in launcher.read_text(encoding="utf-8")


def unit_word(value: object) -> str:
    """One word of a command line in a unit file, for folders with spaces and other special characters."""
    text = str(value).replace("%", "%%").replace("\\", "\\\\").replace('"', '\\"').replace("$", "$$")
    return f'"{text}"'


def unit_path(value: object) -> str:
    return str(value).replace("%", "%%")


def old_service_unit(root: Path) -> str:
    """Letter for letter what the installer wrote up to 8.7, to tell it from a file somebody changed."""
    return (
        "[Unit]\nDescription=Plane Alerts Community\nAfter=network-online.target\nWants=network-online.target\n\n"
        "[Service]\nType=simple\nRestart=always\nRestartSec=5\n"
        f"WorkingDirectory={root}\nEnvironmentFile={root / '.env'}\n"
        f"ExecStart={venv_python(root)} -m uvicorn app.community_main_v55:app --host 0.0.0.0 --port 8000\n"
        "\n[Install]\nWantedBy=multi-user.target\n")


def service_unit(root: Path) -> str:
    if not has_serve_command(root):
        return old_service_unit(root)
    # Environment values for the server belong into deploy/service.env, which `planealerts serve` reads.
    return f"""{WRITTEN_BY_US.format(name=SERVICE)}
[Unit]
Description=Plane Alerts Community
After=network-online.target
Wants=network-online.target
StartLimitIntervalSec=0

[Service]
Type=simple
WorkingDirectory={unit_path(root)}
EnvironmentFile={unit_path(root / '.env')}
ExecStart={unit_word(venv_python(root))} {unit_word(root / 'scripts/planealerts')} serve
Restart=always
RestartSec=5
TimeoutStopSec=90
LimitNOFILE=65536
UMask=0077
NoNewPrivileges=yes
# When memory runs out everything else goes first. The server itself may not take all of it: at this limit only
# the server is started again, and well before that it pauses what alerts can do without.
OOMScoreAdjust=-600
OOMPolicy=continue
MemoryMax=80%
# The server says every few seconds that it is well. When it hangs completely, it is started again, and after
# repeated failures with longer and longer pauses.
WatchdogSec=120
NotifyAccess=main
RestartSteps=5
RestartMaxDelaySec=300

[Install]
WantedBy=multi-user.target
"""


def updater_units(root: Path) -> dict[str, str]:
    """The timer asks every hour. Whether it is time follows from the settings, so changing them needs no new timer."""
    command = [venv_python(root), root / "scripts/community_installer_v55.py", "--update", "--non-interactive", "--install-dir", root]
    return {
        f"{UPDATER}.service": f"""{WRITTEN_BY_US.format(name=f"{UPDATER}.service")}
[Unit]
Description=Plane Alerts stable updater

[Service]
Type=oneshot
WorkingDirectory={unit_path(root)}
ExecStart={' '.join(unit_word(part) for part in command)}
TimeoutStopSec=600
UMask=0077
Nice=10
OOMScoreAdjust=600
MemoryMax=60%
""",
        f"{UPDATER}.timer": f"""{WRITTEN_BY_US.format(name=f"{UPDATER}.timer")}
[Unit]
Description=Plane Alerts stable update check

[Timer]
OnCalendar=*-*-* *:15:00
Persistent=true
RandomizedDelaySec=900

[Install]
WantedBy=timers.target
""",
    }


def windows_task(command: Path, arguments: str, folder: Path, trigger: str, *, keep_running: bool) -> str:
    """A task made with plain `schtasks /Create` is ended after 72 hours, stops on battery and stays down after a crash."""
    again = "<RestartOnFailure><Interval>PT1M</Interval><Count>999</Count></RestartOnFailure>" if keep_running else ""
    limit = "PT0S" if keep_running else "PT3H"
    return f"""<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <Triggers>{trigger}</Triggers>
  <Principals><Principal id="Author"><UserId>S-1-5-18</UserId><RunLevel>HighestAvailable</RunLevel></Principal></Principals>
  <Settings>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <AllowHardTerminate>true</AllowHardTerminate>
    <StartWhenAvailable>true</StartWhenAvailable>
    <ExecutionTimeLimit>{limit}</ExecutionTimeLimit>
    <Priority>{5 if keep_running else 8}</Priority>
    {again}
  </Settings>
  <Actions Context="Author"><Exec>
    <Command>{escape(str(command))}</Command>
    <Arguments>{escape(arguments)}</Arguments>
    <WorkingDirectory>{escape(str(folder))}</WorkingDirectory>
  </Exec></Actions>
</Task>
"""


def windows_tasks(root: Path) -> dict[str, str]:
    py = venv_python(root)
    start = f'"{root / "scripts/planealerts"}" serve' if has_serve_command(root) else "-m uvicorn app.community_main_v55:app --host 0.0.0.0 --port 8000"
    update_command = f'"{root / "scripts/community_installer_v55.py"}" --update --non-interactive --install-dir "{root}"'
    hourly = (
        "<CalendarTrigger><Repetition><Interval>PT1H</Interval><Duration>P1D</Duration></Repetition>"
        "<StartBoundary>2024-01-01T00:15:00Z</StartBoundary><ScheduleByDay><DaysInterval>1</DaysInterval></ScheduleByDay></CalendarTrigger>"
    )
    return {
        service_name(): windows_task(py, start, root, "<BootTrigger/>", keep_running=True),
        f"{service_name()} Updater": windows_task(py, update_command, root, hourly, keep_running=False),
    }


def install_windows_tasks(root: Path) -> None:
    for name, task in windows_tasks(root).items():
        with tempfile.TemporaryDirectory() as folder:
            description = Path(folder) / "task.xml"
            description.write_text(task, encoding="utf-16")
            run(["schtasks", "/Create", "/TN", name, "/XML", str(description), "/F"])


def write_units(root: Path) -> bool:
    """Write the systemd files. Returns whether something changed."""
    changed = False
    for name, text in {SERVICE: service_unit(root), **updater_units(root)}.items():
        path = UNITS / name
        if not path.is_file() or path.read_text(encoding="utf-8") != text:
            path.write_text(text, encoding="utf-8")
            changed = True
    return changed


def install_service(root: Path, metadata: dict[str, Any]) -> None:
    """Set up the background service and start it, or start it again with what changed."""
    if os.name == "nt":
        install_windows_tasks(root)
        restart_service()
        return
    installation_paths(root)[1].parent.chmod(0o700)  # databases, keys and backups are nobody else's business
    write_units(root)
    run(["systemctl", "daemon-reload"])
    run(["systemctl", "enable", SERVICE, f"{UPDATER}.timer"])
    run(["systemctl", "restart", SERVICE])
    run(["systemctl", "start", f"{UPDATER}.timer"])


def refresh_service(root: Path) -> bool:
    """Bring the systemd files of an older release up to date. A file that somebody wrote by hand stays."""
    unit = UNITS / SERVICE
    if os.name == "nt" or not unit.is_file():
        return False
    text = unit.read_text(encoding="utf-8")
    if text == old_service_unit(root) and has_serve_command(root):
        # Those releases always used this address, whatever the settings said. Say so there, or it would move now.
        env_path = root / ".env"
        write_text_atomic(env_path, render_env(env_path, {"HOST": "0.0.0.0", "PORT": "8000"}))
    elif not text.startswith(WRITTEN_BY_US.format(name=SERVICE)) or f"\nWorkingDirectory={unit_path(root)}\n" not in text:
        return False
    if not write_units(root):
        return False
    run(["systemctl", "daemon-reload"])
    run(["systemctl", "enable", "--now", f"{UPDATER}.timer"], check=False)
    return True


def restart_service() -> None:
    if os.name == "nt":
        run(["schtasks", "/End", "/TN", service_name()], check=False)
        time.sleep(1)
        started = run(["schtasks", "/Run", "/TN", service_name()], check=False)
    else:
        started = run(["systemctl", "restart", SERVICE], check=False)
    if started.returncode != 0:
        print("WARNING: the Plane Alerts service could not be started.", file=sys.stderr)


def run_doctor(root: Path, *, offline: bool = False) -> bool:
    """Whether this installation works: its settings alone, or also the running server and its data.

    Outside services are not asked. An update must not be taken back because Telegram has a bad minute.
    """
    cmd = [str(venv_python(root)), str(root / "scripts/planealerts"), "doctor"]
    if offline:
        cmd.append("--offline")
    elif has_serve_command(root):
        cmd.extend(["--wait-for-server", "180"])
    return run(cmd, cwd=root, check=False).returncode == 0


def diagnose(root: Path) -> bool:
    """Everything, for a person to read."""
    return run([str(venv_python(root)), str(root / "scripts/planealerts"), "doctor"], cwd=root, check=False).returncode == 0


def git_head(root: Path) -> str:
    return run(["git", "rev-parse", "HEAD"], cwd=root, capture=True).stdout.strip()


def current_tag(root: Path) -> str:
    result = run(["git", "describe", "--tags", "--exact-match", "HEAD"], cwd=root, check=False, capture=True)
    return result.stdout.strip() if result.returncode == 0 else ""


def sqlite_database_path(root: Path, values: dict[str, str]) -> Path | None:
    raw = str(values.get("SQLITE_PATH", "") or "").strip()
    if not raw:
        return None
    path = Path(raw).expanduser()
    return path if path.is_absolute() else root / path


def stop_service() -> None:
    """Stop the community service before snapshotting local SQLite or replacing code."""
    if os.name == "nt":
        query = run(["schtasks", "/Query", "/TN", service_name(), "/FO", "LIST"], check=False, capture=True)
        if query.returncode != 0 or "running" not in query.stdout.casefold():
            return
        stopped = run(["schtasks", "/End", "/TN", service_name()], check=False, capture=True)
        if stopped.returncode != 0:
            raise RuntimeError("Could not stop the Plane Alerts community scheduled task before update")
        time.sleep(1)
        verify = run(["schtasks", "/Query", "/TN", service_name(), "/FO", "LIST"], check=False, capture=True)
        if verify.returncode == 0 and "running" in verify.stdout.casefold():
            raise RuntimeError("Plane Alerts community scheduled task is still running; update refused")
        return

    # Also when it does not run right now: a service that keeps crashing would come back in the middle of the update.
    run(["systemctl", "stop", SERVICE], check=False, capture=True)
    state = run(["systemctl", "is-active", SERVICE], check=False, capture=True).stdout.strip()
    if state in {"active", "activating", "deactivating", "reloading"}:
        raise RuntimeError(f"{SERVICE} is still {state}; update refused")


def databases(root: Path) -> dict[str, Path]:
    """The database files of this installation, by the name they have in a backup."""
    values = parse_env(root / ".env")
    local = values.get("DATABASE_BACKEND", "").lower() == "sqlite"
    main = sqlite_database_path(root, values)
    found = {"planealerts.db": main} if local and main else {}
    accounts = Path(values["V7_SQLITE_PATH"]).expanduser() if values.get("V7_SQLITE_PATH") else None
    if accounts is None:
        accounts = (main.parent if main else old_default_places()) / "planealerts_v7.db"
    found["planealerts_v7.db"] = accounts if accounts.is_absolute() else root / accounts
    return found


def copy_database(source: Path, target: Path) -> None:
    with closing(sqlite3.connect(source)) as original, closing(sqlite3.connect(target)) as copy:
        original.backup(copy)


_BACKUPS_KEPT = 3
_ROOM_FOR_AN_UPDATE = 700 * 1024 * 1024


def check_room_for_update(root: Path) -> None:
    data = installation_paths(root)[1].parent
    size = sum(path.stat().st_size for path in databases(root).values() if path.is_file())
    free = shutil.disk_usage(data).free
    if free < size + _ROOM_FOR_AN_UPDATE:
        raise RuntimeError(
            f"Not enough room for a safe update: {free // 1024**2} MB free, {(size + _ROOM_FOR_AN_UPDATE) // 1024**2} MB needed. Nothing was changed."
        )


def forget_old_backups(folder: Path) -> None:
    kept = sorted(path for path in folder.iterdir() if (path / "rollback.json").is_file())
    unfinished = [path for path in folder.iterdir() if path.is_dir() and path not in kept]
    for path in [*kept[:-_BACKUPS_KEPT], *unfinished]:
        shutil.rmtree(path, ignore_errors=True)


def backup_for_update(root: Path) -> Path:
    env_path, metadata_path, checkpoint_path = installation_paths(root)
    folder = metadata_path.parent / "backups"
    backup_root = folder / datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    backup_root.mkdir(parents=True, exist_ok=True)
    folder.chmod(0o700)  # copies of passwords, keys and accounts
    for source_path, backup_name in (
        (env_path, ".env"),
        (metadata_path, "installation.json"),
        (checkpoint_path, "setup-state.json"),
    ):
        if source_path.exists():
            shutil.copy2(source_path, backup_root / backup_name)
    for name, path in databases(root).items():
        if path.exists():
            copy_database(path, backup_root / name)
        key_file = path.parent / ".v7_master.key"
        if name == "planealerts_v7.db" and key_file.exists():
            shutil.copy2(key_file, backup_root / ".v7_master.key")
    write_json_atomic(backup_root / "rollback.json", {"commit": git_head(root), "tag": current_tag(root), "created_at": now_iso()})
    forget_old_backups(folder)
    return backup_root


def local_changes(root: Path) -> bool:
    output = run(["git", "status", "--porcelain", "--untracked-files=no"], cwd=root, capture=True).stdout.strip()
    allowed = {".env"}
    return any(line[3:].strip() not in allowed for line in output.splitlines() if len(line) >= 4)


def should_update_by_itself(env_vals: dict[str, str], meta: dict[str, Any]) -> bool:
    env_auto = str(env_vals.get("PLANE_ALERTS_AUTO_UPDATE") or "").strip().lower()
    if env_auto:
        return env_auto not in {"0", "false", "no", "off"}
    return str(meta.get("update_policy") or "").strip().lower() != "manual"


def should_run_scheduled_update(root: Path, *, now_epoch: float | None = None) -> tuple[bool, str]:
    """Whether it is time for an unattended update. The timer asks every hour, the settings decide."""
    env_path, metadata_path, _ = installation_paths(root)
    env_vals, meta = parse_env(env_path), read_json(metadata_path)
    if not should_update_by_itself(env_vals, meta):
        return False, "Automatic overnight updates are disabled (PLANE_ALERTS_AUTO_UPDATE, update_policy)."

    def number(setting: str, name: str, default: int) -> int:
        try:
            return int(env_vals.get(setting) or meta.get(name) or default)
        except (TypeError, ValueError):
            return default

    interval_days = max(1, number("PLANE_ALERTS_UPDATE_INTERVAL_DAYS", "update_interval_days", 1))
    hour = number("PLANE_ALERTS_UPDATE_HOUR", "update_hour", 4) % 24
    now = time.time() if now_epoch is None else float(now_epoch)
    try:
        last_check = float(meta.get("last_update_check_epoch") or 0.0)
    except (TypeError, ValueError):
        last_check = 0.0
    if last_check <= 0.0 or last_check > now:
        return True, "ok"
    since = now - last_check
    if since < interval_days * 86400.0 - 3600.0:
        return False, f"Skipping scheduled update check (interval={interval_days}d not yet elapsed)."
    # A computer that is off at that hour gets its update half a day later.
    if datetime.fromtimestamp(now, timezone.utc).hour != hour and since < interval_days * 86400.0 + 43200.0:
        return False, f"Skipping scheduled update check (waiting for {hour:02d}:00 UTC)."
    return True, "ok"


def _record_update_check(root: Path, *, now_epoch: float | None = None) -> None:
    _, metadata_path, _ = installation_paths(root)
    meta = {**read_json(metadata_path), "last_update_check_epoch": float(time.time() if now_epoch is None else now_epoch)}
    try:
        write_json_atomic(metadata_path, meta)
    except OSError:
        pass


def installed_version(root: Path) -> str:
    """The release that is installed. Somebody who follows main has no tag, but a version file."""
    tag = current_tag(root)
    if tag:
        return tag
    version_file = root / "app/version.py"
    found = re.search(r'^VERSION = "(\d+\.\d+\.\d+)"', version_file.read_text(encoding="utf-8"), re.M) if version_file.is_file() else None
    return f"v{found.group(1)}" if found else ""


def fetch_release(root: Path, tag: str) -> str:
    """Get everything an update needs from the internet while the server still runs. Returns the commit."""
    run(["git", "fetch", "--force", "origin", f"refs/tags/{tag}:refs/tags/{tag}"], cwd=root)
    commit = run(["git", "rev-list", "-n", "1", tag], cwd=root, capture=True).stdout.strip()
    if not re.fullmatch(r"[0-9a-f]{40}", commit):
        raise RuntimeError("Stable tag did not resolve to an immutable commit")

    py, wheels, release = venv_python(root), wheel_folder(root), next_release_folder(root)
    for folder in (wheels, release):
        shutil.rmtree(folder, ignore_errors=True)
        folder.mkdir(parents=True)
    archive = release / "release.tar"
    run(["git", "archive", "--format=tar", f"--output={archive}", commit], cwd=root)
    with tarfile.open(archive) as files:
        files.extractall(release, filter="data")
    archive.unlink()
    if (release / "requirements.txt").is_file() and py.exists():
        if any(read_bytes(release / name) != read_bytes(root / name) for name in ("requirements.txt", "requirements.lock")):
            run([str(py), "-m", "pip", "wheel", "--wheel-dir", str(wheels), "-r", str(release / "requirements.txt")])
        (wheels / "complete").touch()
        if airport_sources(release) != (read_bytes(root / AIRPORTS_MADE_FROM) or b"").decode() or not (root / AIRPORTS).is_file():
            build_airports(release, py)
    return commit


def read_bytes(path: Path) -> bytes | None:
    return path.read_bytes() if path.is_file() else None


def next_release_folder(root: Path) -> Path:
    return installation_paths(root)[1].parent / "next-release"


def venv_before_update(root: Path) -> Path:
    return root / ".venv-before-update"


def switch_code(root: Path, commit: str, backup: Path) -> None:
    """Put the new release in place. The old Python packages stay beside it, so that going back needs no internet."""
    venv, before = root / ".venv", venv_before_update(root)
    shutil.rmtree(before, ignore_errors=True)
    if venv.is_dir():
        try:
            shutil.copytree(venv, before, symlinks=True, copy_function=os.link)  # no copies: pip replaces files, it never writes into them
        except (OSError, shutil.Error):
            shutil.rmtree(before, ignore_errors=True)
    run(["git", "checkout", "--detach", commit], cwd=root)
    new = next_release_folder(root)
    if (new / AIRPORTS).is_file():
        for name in (AIRPORTS, AIRPORTS_MADE_FROM):
            if (root / name).is_file():
                shutil.move(root / name, backup / name.name)
            (root / name).parent.mkdir(parents=True, exist_ok=True)
            shutil.move(new / name, root / name)
    install_dependencies(root)


def roll_back(root: Path, backup: Path, commit: str, *, databases_too: bool) -> None:
    """Back to the release and the data from before the update."""
    stop_service()
    run(["git", "checkout", "--detach", commit], cwd=root)
    if git_head(root) != commit:
        raise RuntimeError("Rollback could not restore the previously verified code commit")
    _, metadata_path, checkpoint_path = installation_paths(root)
    for backup_name, target_path in (
        (".env", root / ".env"),
        ("installation.json", metadata_path),
        ("setup-state.json", checkpoint_path),
    ):
        backup_path = backup / backup_name
        if backup_path.exists():
            shutil.copy2(backup_path, target_path)
        else:
            target_path.unlink(missing_ok=True)
    if databases_too:
        for name, path in databases(root).items():
            copy = backup / name
            if not copy.exists():
                continue  # nothing was there before the update; whatever is there now is not ours to delete
            path.parent.mkdir(parents=True, exist_ok=True)
            for suffix in ("-wal", "-shm"):
                Path(f"{path}{suffix}").unlink(missing_ok=True)
            shutil.copy2(copy, path)
    for name in (AIRPORTS, AIRPORTS_MADE_FROM):
        if (backup / name.name).is_file():
            shutil.copy2(backup / name.name, root / name)
    before = venv_before_update(root)
    if before.is_dir():
        try:
            shutil.rmtree(root / ".venv")
            before.rename(root / ".venv")
        except OSError:  # Windows keeps the files of a running program
            install_dependencies(root)
    else:
        install_dependencies(root)
    refresh_service(root)


def update_notes(root: Path) -> tuple[Path, Path]:
    """Two small files: an update that has begun, and the last one that did not work."""
    folder = installation_paths(root)[1].parent
    return folder / "update-in-progress.json", folder / "failed-update.json"


def record_installed(root: Path, tag: str, commit: str) -> None:
    _, metadata_path, checkpoint_path = installation_paths(root)
    metadata: dict[str, Any] = {}
    if metadata_path.exists():
        metadata = read_json(metadata_path)
        if not metadata:
            raise RuntimeError("Existing installation metadata is unreadable; update cannot be recorded safely")
    metadata.setdefault("format", 1)
    metadata.setdefault("community", True)
    metadata.setdefault("repository", REPO)
    metadata.update({
        "installed_tag": tag,
        "installed_commit": commit,
        "verified_at": now_iso(),
        "last_update_check_epoch": time.time(),
    })
    write_json_atomic(metadata_path, metadata)
    write_json_atomic(checkpoint_path, {"step": "ready", "updated_at": now_iso(), "secrets": "not-stored"})


def tidy_after_update(root: Path) -> None:
    update_notes(root)[0].unlink(missing_ok=True)
    for folder in (venv_before_update(root), wheel_folder(root), next_release_folder(root)):
        shutil.rmtree(folder, ignore_errors=True)


def finish_interrupted_update(root: Path) -> None:
    """The computer went off, or memory ran out, in the middle of an update."""
    note = update_notes(root)[0]
    if not note.is_file():
        return
    begun = read_json(note)
    backup, tag, target = Path(str(begun.get("backup") or "")), str(begun.get("tag") or ""), str(begun.get("target") or "")
    if begun.get("backup") and (backup / "rollback.json").is_file():
        restart_service()
        if git_head(root) == target and run_doctor(root):
            record_installed(root, tag, target)
        else:
            print("An update was interrupted. Going back to the release from before...")
            try:
                # Nobody knows for how long the new release ran, so what people saved since then stays.
                roll_back(root, backup, str(read_json(backup / "rollback.json")["commit"]), databases_too=False)
            finally:
                restart_service()
            write_json_atomic(update_notes(root)[1], {"tag": tag, "failed_at_epoch": time.time()})
    else:
        restart_service()
    tidy_after_update(root)


@contextmanager
def one_updater(root: Path) -> Iterator[None]:
    """The nightly update and one started by hand must not meet."""
    if os.name == "nt":
        yield
        return
    import fcntl

    with (installation_paths(root)[1].parent / "update.lock").open("w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError("Another update is running") from None
        yield


def update(root: Path, *, non_interactive: bool = False) -> bool:
    with one_updater(root):
        finish_interrupted_update(root)
        if refresh_service(root):
            restart_service()
        return _update(root, non_interactive=non_interactive)


_TRY_A_FAILED_RELEASE_AGAIN_S = 7 * 86400.0


def _update(root: Path, *, non_interactive: bool) -> bool:
    if non_interactive:
        allowed, reason = should_run_scheduled_update(root)
        if not allowed:
            print(reason)
            return True
    tag = str(latest_stable_release()["tag_name"])
    installed = installed_version(root)
    if installed and semver(installed) >= semver(tag):
        _record_update_check(root)
        print(f"Plane Alerts {installed} is already the newest stable release.")
        return True
    in_progress, failed = update_notes(root)
    last_failure = read_json(failed)
    if non_interactive and last_failure.get("tag") == tag and time.time() - float(last_failure.get("failed_at_epoch") or 0) < _TRY_A_FAILED_RELEASE_AGAIN_S:
        _record_update_check(root)
        print(f"The update to {tag} did not work here before. Waiting for the next release, or for a week. Try now: --update")
        return True
    if local_changes(root):
        raise RuntimeError("Local changes were detected. Plane Alerts will not overwrite them automatically.")
    # Up to 8.7 this check wanted a Telegram bot from everybody, so its answer says nothing.
    if not run_doctor(root, offline=True) and has_serve_command(root):
        raise RuntimeError("Offline doctor failed; update refused before changing the installation")
    check_room_for_update(root)
    try:
        target_commit = fetch_release(root, tag)
    except BaseException:
        tidy_after_update(root)  # nothing was changed, the server runs on
        raise

    write_json_atomic(in_progress, {"tag": tag, "target": target_commit})
    try:
        stop_service()
        backup = backup_for_update(root)
        old_commit = str(read_json(backup / "rollback.json")["commit"])
        write_json_atomic(in_progress, {"tag": tag, "target": target_commit, "backup": str(backup)})
    except BaseException:
        restart_service()
        tidy_after_update(root)
        raise
    print(f"Updating from {installed or old_commit[:12]} to {tag}...")
    try:
        switch_code(root, target_commit, backup)
        if not run_doctor(root, offline=True):
            raise RuntimeError("Target release failed offline doctor")
        refresh_service(root)
        restart_service()
        if not run_doctor(root, offline=False):
            raise RuntimeError("Target release failed live doctor")
        record_installed(root, tag, target_commit)
    except BaseException:
        print("Update validation failed. Rolling back to the previously verified commit...")
        with no_interruption():
            try:
                roll_back(root, backup, old_commit, databases_too=True)
            finally:
                restart_service()
            write_json_atomic(failed, {"tag": tag, "failed_at_epoch": time.time()})
            tidy_after_update(root)
        raise
    failed.unlink(missing_ok=True)
    tidy_after_update(root)
    print(f"Updated successfully to {tag} ({target_commit[:12]}).")
    return True


@contextmanager
def no_interruption() -> Iterator[None]:
    """Ctrl+C or a shutdown must not stop the way back half-way."""
    try:
        before = {number: signal.signal(number, signal.SIG_IGN) for number in (signal.SIGINT, signal.SIGTERM)}
    except ValueError:  # not the main thread
        before = {}
    try:
        yield
    finally:
        for number, handler in before.items():
            signal.signal(number, handler)


def repair(root: Path) -> None:
    install_dependencies(root)
    env_path, metadata_path, _ = installation_paths(root)
    if not env_path.exists():
        configure(root, reconfigure=True)
    metadata = read_json(metadata_path) or {"update_policy": "manual"}
    install_service(root, metadata)
    if not run_doctor(root, offline=False):
        raise RuntimeError("Repair completed but doctor still reports a failure")


def uninstall(root: Path, *, keep_data: bool) -> None:
    if os.name == "nt":
        run(["schtasks", "/End", "/TN", service_name()], check=False)
        run(["schtasks", "/Delete", "/TN", service_name(), "/F"], check=False)
        run(["schtasks", "/Delete", "/TN", f"{service_name()} Updater", "/F"], check=False)
    else:
        run(["systemctl", "disable", "--now", "plane-alerts-community.service"], check=False)
        run(["systemctl", "disable", "--now", "plane-alerts-community-update.timer"], check=False)
        for name in (SERVICE, f"{UPDATER}.service", f"{UPDATER}.timer"):
            (UNITS / name).unlink(missing_ok=True)
        run(["systemctl", "daemon-reload"], check=False)
    if not keep_data:
        env_path, metadata_path, _ = installation_paths(root)
        env_path.unlink(missing_ok=True)
        shutil.rmtree(metadata_path.parent, ignore_errors=True)
    else:
        for path in databases(root).values():
            (path.parent / "reserve-for-a-full-disk").unlink(missing_ok=True)  # room the server held back (app/storage_space.py)
    print("Plane Alerts background service removed. Application files may now be deleted safely.")


def support_bundle(root: Path) -> Path:
    env_path, metadata_path, _ = installation_paths(root)
    values = parse_env(env_path)
    payload = {
        "generated_at": now_iso(), "repository": REPO, "commit": git_head(root), "tag": current_tag(root),
        "platform": platform.platform(), "architecture": platform.machine(),
        "config": {key: redact_value(key, value) for key, value in values.items()},
    }
    if metadata_path.exists():
        payload["installation"] = read_json(metadata_path)
    out = metadata_path.parent / "support-bundle.json"
    write_json_atomic(out, payload)
    print(f"Sanitized support bundle: {out}")
    return out


def install(root: Path) -> None:
    heading("Plane Alerts")
    print(f"System: {platform.system()} {platform.release()} / {platform.machine()}")
    if sys.version_info < (3, 11):
        raise RuntimeError("Plane Alerts requires Python 3.11 or newer")
    install_dependencies(root)
    metadata = configure(root)
    if not run_doctor(root, offline=True):
        raise RuntimeError("Configuration validation failed. Service was not installed.")
    install_service(root, metadata)
    if not run_doctor(root, offline=False):
        raise RuntimeError("Plane Alerts started but live doctor validation failed")
    env_path, metadata_path, checkpoint_path = installation_paths(root)
    metadata.update({"installed_tag": current_tag(root), "installed_commit": git_head(root), "verified_at": now_iso()})
    write_json_atomic(metadata_path, metadata)
    port = int(parse_env(env_path).get("PORT") or 8000)
    write_json_atomic(checkpoint_path, {"step": "ready", "updated_at": now_iso(), "secrets": "not-stored"})
    print_lan_gui_banner(port=port, exposure_mode=str(metadata.get("exposure_mode") or "lan_only"))


def browser_bootstrap(root: Path) -> None:
    """Zero-prompt LAN bootstrap that starts Plane Alerts on 0.0.0.0:8000 for browser /setup."""
    install_dependencies(root)
    env_path, metadata_path, checkpoint_path = installation_paths(root)
    current, previous = parse_env(env_path), read_json(metadata_path)
    updates = {
        "PLANE_ALERTS_COMMUNITY_SELF_HOST": "true",
        "DATABASE_BACKEND": "sqlite",
        "HOST": "0.0.0.0",
        "PORT": "8000",
        "V7_EXPOSURE_MODE": "lan_only",
        "POLL_INTERVAL_SECONDS": "5",
        **{name: value for name, value in current.items() if value},  # what is set up already stays
        **database_places(metadata_path.parent / "data", current),
    }
    write_text_atomic(env_path, render_env(root / ".env.example", updates))
    harden_env(env_path)
    metadata = {
        "format": 1,
        "community": True,
        "repository": REPO,
        "installed_at": now_iso(),
        "update_policy": "automatic",
        **previous,
        "platform": platform.system(),
        "architecture": platform.machine(),
        "database_backend": updates["DATABASE_BACKEND"],
        "exposure_mode": updates["V7_EXPOSURE_MODE"],
    }
    write_json_atomic(metadata_path, metadata)
    install_service(root, metadata)
    if not run_doctor(root, offline=False):
        raise RuntimeError("Plane Alerts was set up but the server is not ready yet")
    write_json_atomic(checkpoint_path, {"step": "browser-setup-ready", "updated_at": now_iso(), "secrets": "not-stored"})
    print_lan_gui_banner(port=int(updates["PORT"]), exposure_mode=updates["V7_EXPOSURE_MODE"])


def menu(root: Path) -> None:
    while True:
        heading("Plane Alerts")
        option = choose("Choose an action", ["Install Plane Alerts", "Repair Existing Installation", "Change Configuration", "Update Plane Alerts", "Run Diagnostics", "Uninstall", "Exit"], 1)
        if option == 1: install(root); return
        if option == 2: repair(root); return
        if option == 3:
            install_service(root, configure(root, reconfigure=True)); return
        if option == 4: update(root); return
        if option == 5: diagnose(root); support_bundle(root); return
        if option == 6:
            keep = choose("Keep configuration and database?", ["Keep data", "Remove data"], 1) == 1
            uninstall(root, keep_data=keep); return
        return


def self_test() -> None:
    assert semver("v5.5.1") == (5, 5, 1)
    assert semver("v7.0.0") == (7, 0, 0)
    assert _parse_opensky("client:secret") == ("client", "secret")
    assert redact_value("TELEGRAM_BOT_TOKEN", "secret") == "***"
    assert redact_value("V7_NODE_TOKEN", "pa_node_secret") == "***"
    assert redact_value("V7_MASTER_KEY", "master_secret") == "***"
    assert detect_lan_ip()
    print("COMMUNITY_INSTALLER_SELF_TEST=ok")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Plane Alerts v7.0 community installer (0.0.0.0 GUI + Terminal)")
    parser.add_argument("--install-dir", default=".")
    parser.add_argument("--platform", default="auto")
    parser.add_argument("--non-interactive", action="store_true")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--install", action="store_true")
    group.add_argument("--terminal", action="store_true", help="Interactive SSH/terminal setup for headless Raspberry Pi")
    group.add_argument("--browser-setup", action="store_true", help="Bootstrap 0.0.0.0:8000 and finish setup in the browser at /setup")
    group.add_argument("--repair", action="store_true")
    group.add_argument("--reconfigure", action="store_true")
    group.add_argument("--update", action="store_true")
    group.add_argument("--doctor", action="store_true")
    group.add_argument("--uninstall", action="store_true")
    group.add_argument("--support-bundle", action="store_true")
    group.add_argument("--self-test", action="store_true")
    args = parser.parse_args(argv)
    root = Path(args.install_dir).expanduser().resolve()

    def stopped(_signal: int, _frame: object) -> None:
        raise SystemExit(143)

    signal.signal(signal.SIGTERM, stopped)  # otherwise a shutdown would end an update without the way back
    try:
        if args.self_test: self_test(); return 0
        if args.install or args.terminal: install(root); return 0
        if args.browser_setup: browser_bootstrap(root); return 0
        if args.repair: repair(root); return 0
        if args.reconfigure:
            install_service(root, configure(root, reconfigure=True)); return 0
        if args.update: return 0 if update(root, non_interactive=bool(args.non_interactive)) else 2
        if args.doctor: return 0 if diagnose(root) else 2
        if args.uninstall: uninstall(root, keep_data=True); return 0
        if args.support_bundle: support_bundle(root); return 0
        if args.non_interactive:
            parser.error("--non-interactive requires an explicit operation")
        menu(root)
        return 0
    except KeyboardInterrupt:
        print("\nSetup cancelled. Existing configuration was not deliberately removed.")
        return 130
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
