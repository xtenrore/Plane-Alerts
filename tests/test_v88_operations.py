"""Installing, updating, starting, stopping and administration: proofs for the 8.8.0 fixes.

Nothing here touches the machine: folders are temporary, and systemctl and schtasks are stand-ins. The live server
may run on the same computer under the same service name, so UNITS must always point somewhere else.
"""
from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
posix_only = pytest.mark.skipif(os.name == "nt", reason="systemd and POSIX file rights")


class Machine:
    """The installer with a stand-in for the service manager. Everything else (git, files, SQLite) is real."""

    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        spec = importlib.util.spec_from_file_location("installer_under_test", ROOT / "scripts/community_installer_v55.py")
        self.code = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.code)
        self.units = tmp_path / "units"
        self.units.mkdir()
        self.running, self.commands, self.log = True, [], []
        self.doctor = lambda offline: True
        self.dependencies = lambda root: None
        self.newest = "v9.1.0"
        self._run = self.code.run
        monkeypatch.setattr(self.code, "UNITS", self.units)
        for name in ("XDG_DATA_HOME", "PROGRAMDATA"):
            monkeypatch.setenv(name, str(tmp_path / "default-places"))
        monkeypatch.setattr(self.code, "run", self.run)
        monkeypatch.setattr(self.code, "run_doctor", lambda root, offline=False: self.doctor(offline))
        monkeypatch.setattr(self.code, "install_dependencies", lambda root: self.dependencies(root))
        monkeypatch.setattr(self.code, "latest_stable_release", lambda: {"tag_name": self.newest})
        monkeypatch.setattr(self.code.time, "sleep", lambda _s: None)

    def run(self, cmd, **kwargs):
        self.commands.append([str(part) for part in cmd])
        if cmd[0] == "git":
            return self._run(cmd, **kwargs)
        assert cmd[0] == "systemctl", f"unexpected command {cmd}"
        if cmd[1] in {"stop", "restart"}:
            self.running = cmd[1] == "restart"
            self.log.append(cmd[1])
        return SimpleNamespace(returncode=0, stdout="active\n" if self.running else "inactive\n", stderr="")


@pytest.fixture
def machine(tmp_path, monkeypatch):
    return Machine(tmp_path, monkeypatch)


def _git(cwd: Path, *args: str) -> str:
    who = {f"GIT_{role}_{what}": "t@example.invalid" for role in ("AUTHOR", "COMMITTER") for what in ("NAME", "EMAIL")}
    return subprocess.run(["git", *args], cwd=cwd, check=True, text=True, capture_output=True, env={**os.environ, **who}).stdout.strip()


@pytest.fixture
def home(tmp_path):
    """An installation of release 9.0.0 with data, and a newer release 9.1.0 to fetch."""
    work, root = tmp_path / "work", tmp_path / "Plane Alerts"
    (work / "scripts").mkdir(parents=True)
    _git(work, "init", "-q")
    shutil.copy(ROOT / "scripts/planealerts", work / "scripts/planealerts")
    (work / ".gitignore").write_text(".env\n.venv*\n.community/\n", encoding="utf-8")
    for version in ("9.0.0", "9.1.0"):
        (work / "code.txt").write_text(version, encoding="utf-8")
        _git(work, "add", "-A")
        _git(work, "commit", "-q", "-m", version)
        _git(work, "tag", f"v{version}")
    _git(tmp_path, "clone", "-q", str(work), str(root))
    _git(root, "checkout", "-q", "--detach", "v9.0.0")
    _git(root, "tag", "-d", "v9.1.0")
    data = root / ".community/data"
    data.mkdir(parents=True)
    (root / ".env").write_text(
        f"DATABASE_BACKEND=sqlite\nSQLITE_PATH={data / 'planealerts.db'}\nV7_SQLITE_PATH={data / 'planealerts_v7.db'}\n", encoding="utf-8"
    )
    for name in ("planealerts.db", "planealerts_v7.db"):
        _write_row(data / name, "from before")
    (root / ".community/installation.json").write_text(json.dumps({"installed_tag": "v9.0.0"}), encoding="utf-8")
    (root / ".venv/lib").mkdir(parents=True)
    (root / ".venv/lib/package.py").write_text("old packages", encoding="utf-8")
    return root


def _write_row(path: Path, text: str) -> None:
    db = sqlite3.connect(path)
    db.execute("CREATE TABLE IF NOT EXISTS notes (text TEXT)")
    db.execute("DELETE FROM notes")
    db.execute("INSERT INTO notes VALUES (?)", (text,))
    db.commit()
    db.close()


def _row(path: Path) -> str:
    db = sqlite3.connect(path)
    try:
        return db.execute("SELECT text FROM notes").fetchone()[0]
    finally:
        db.close()


def _code(root: Path) -> str:
    return (root / "code.txt").read_text(encoding="utf-8")


# ── Updating ─────────────────────────────────────────────────────────────────


@posix_only
def test_without_internet_the_server_is_never_stopped(machine, home, tmp_path):
    (tmp_path / "work").rename(tmp_path / "gone")
    with pytest.raises(subprocess.CalledProcessError):
        machine.code.update(home)
    assert machine.log == [] and machine.running and _code(home) == "9.0.0"


@posix_only
def test_an_update_ends_with_the_new_release_running(machine, home):
    assert machine.code.update(home) is True
    assert _code(home) == "9.1.0" and machine.running and machine.log == ["stop", "restart"]
    assert machine.code.read_json(home / ".community/installation.json")["installed_tag"] == "v9.1.0"
    left = {path.name for path in (home / ".community").iterdir()}
    assert not left & {"update-in-progress.json", "wheels-for-update", "next-release"} and not (home / ".venv-before-update").exists()


@posix_only
@pytest.mark.parametrize("trouble", [RuntimeError("no such package"), KeyboardInterrupt(), SystemExit(143)])
def test_whatever_goes_wrong_the_old_release_runs_again_without_the_internet(machine, home, trouble):
    calls = []

    def dependencies(root):
        calls.append(root)
        package = root / ".venv/lib/package.py"
        package.unlink()
        package.write_text("half of the new packages", encoding="utf-8")
        _write_row(root / ".community/data/planealerts_v7.db", "changed by the new release")
        raise trouble

    machine.dependencies = dependencies
    with pytest.raises(type(trouble)):
        machine.code.update(home)
    assert machine.running and machine.log[-1] == "restart" and _code(home) == "9.0.0"
    assert (home / ".venv/lib/package.py").read_text(encoding="utf-8") == "old packages"
    assert len(calls) == 1, "going back must not need the package index"
    assert _row(home / ".community/data/planealerts_v7.db") == "from before"


@posix_only
def test_the_server_starts_again_even_when_going_back_fails_too(machine, home, monkeypatch):
    stops = []

    def stop():
        stops.append(1)
        if len(stops) > 1:
            raise RuntimeError("still active")

    machine.doctor = lambda offline: offline
    monkeypatch.setattr(machine.code, "stop_service", stop)
    with pytest.raises(RuntimeError):
        machine.code.update(home)
    assert len(stops) == 2 and machine.log[-1] == "restart"


@posix_only
def test_a_release_that_failed_is_not_tried_again_every_night(machine, home):
    machine.doctor = lambda offline: offline
    with pytest.raises(RuntimeError, match="live doctor"):
        machine.code.update(home, non_interactive=True)
    machine.log.clear()
    machine.code._record_update_check(home, now_epoch=1.0)
    assert machine.code.update(home, non_interactive=True) is True
    assert machine.log == [], "the server was stopped again for a release that is known not to work here"
    machine.doctor = lambda offline: True
    assert machine.code.update(home) is True and _code(home) == "9.1.0"


@posix_only
def test_a_power_cut_in_the_middle_is_put_right_and_new_data_stays(machine, home, monkeypatch):
    class PowerCut(BaseException):
        pass

    def dead(*_args, **_kwargs):
        raise PowerCut

    with monkeypatch.context() as patch:
        machine.dependencies = dead
        patch.setattr(machine.code, "roll_back", dead)
        patch.setattr(machine.code, "tidy_after_update", lambda _root: None)
        patch.setattr(machine.code, "restart_service", lambda: None)
        with pytest.raises(PowerCut):
            machine.code.update(home)
    assert _code(home) == "9.1.0" and (home / ".community/update-in-progress.json").is_file()

    _write_row(home / ".community/data/planealerts_v7.db", "signed up after the power cut")
    machine.dependencies = lambda root: None
    machine.doctor = lambda offline: offline
    machine.code._record_update_check(home)
    machine.code.update(home, non_interactive=True)
    assert _code(home) == "9.0.0" and machine.running
    assert (home / ".venv/lib/package.py").read_text(encoding="utf-8") == "old packages"
    assert _row(home / ".community/data/planealerts_v7.db") == "signed up after the power cut"
    assert not (home / ".community/update-in-progress.json").exists()


@posix_only
def test_backups_do_not_fill_the_disk_and_nobody_else_can_read_them(machine, home):
    for _ in range(6):
        machine.code.backup_for_update(home)
    folder = home / ".community/backups"
    assert len(list(folder.iterdir())) == 3
    assert folder.stat().st_mode & 0o077 == 0


@posix_only
def test_an_update_needs_room_and_says_so_before_it_changes_anything(machine, home, monkeypatch):
    monkeypatch.setattr(machine.code.shutil, "disk_usage", lambda _p: SimpleNamespace(total=1, used=0, free=50 * 1024**2))
    with pytest.raises(RuntimeError, match="Not enough room"):
        machine.code.update(home)
    assert machine.log == []


@posix_only
def test_the_updater_works_when_the_folder_belongs_to_somebody_else(machine, home, monkeypatch):
    for scope in ("GLOBAL", "SYSTEM"):  # some computers, such as GitHub's, trust every folder
        monkeypatch.setenv(f"GIT_CONFIG_{scope}", os.devnull)
    monkeypatch.setenv("GIT_TEST_ASSUME_DIFFERENT_OWNER", "1")  # git's own switch for this case
    refused = subprocess.run(["git", "status"], cwd=home, capture_output=True, text=True)
    assert "dubious ownership" in refused.stderr
    assert machine.code.git_head(home) and machine.code.local_changes(home) is False


@posix_only
def test_two_updates_never_run_at_once(machine, home):
    with machine.code.one_updater(home), pytest.raises(RuntimeError, match="Another update"):
        machine.code.update(home)


@posix_only
def test_a_crashing_service_is_stopped_too(machine):
    machine.running = False
    machine.code.stop_service()
    assert machine.log == ["stop"]


def test_the_update_hour_from_the_settings_counts(machine, tmp_path):
    (tmp_path / ".community").mkdir()
    (tmp_path / ".env").write_text("PLANE_ALERTS_UPDATE_HOUR=10\n", encoding="utf-8")
    last = 1_700_000_000 // 86400 * 86400 + 10 * 3600 + 1200  # 10:20 UTC
    (tmp_path / ".community/installation.json").write_text(json.dumps({"last_update_check_epoch": last}), encoding="utf-8")
    due = [hour for hour in range(1, 40) if machine.code.should_run_scheduled_update(tmp_path, now_epoch=last + hour * 3600)[0]]
    assert due[0] == 24, "it has to run at 10:00 UTC the next day"
    assert 36 in due, "a computer that was off at that hour still gets its update"


# ── The service files ────────────────────────────────────────────────────────


@posix_only
def test_an_old_service_file_is_replaced_and_one_of_your_own_is_not(machine, home):
    unit = machine.units / "plane-alerts-community.service"
    unit.write_text(machine.code.old_service_unit(home), encoding="utf-8")
    with (home / ".env").open("a", encoding="utf-8") as env:
        env.write("PORT=9000\n")
    assert machine.code.refresh_service(home) is True
    text = unit.read_text(encoding="utf-8")
    assert "OOMScoreAdjust=-600" in text and "MemoryMax=" in text and "planealerts" in text
    assert machine.code.parse_env(home / ".env")["PORT"] == "8000", "the server was on port 8000 so far and must stay there"
    assert machine.code.refresh_service(home) is False

    own = text.replace(machine.code.WRITTEN_BY_US.format(name=unit.name), "# mine")
    unit.write_text(own, encoding="utf-8")
    assert machine.code.refresh_service(home) is False and unit.read_text(encoding="utf-8") == own


@posix_only
def test_the_service_file_of_another_installation_is_left_alone(machine, home, tmp_path):
    unit = machine.units / "plane-alerts-community.service"
    other = machine.code.service_unit(home).replace(str(home), "/srv/other")
    unit.write_text(other, encoding="utf-8")
    assert machine.code.refresh_service(home) is False and unit.read_text(encoding="utf-8") == other


@posix_only
def test_going_back_to_a_release_without_the_serve_command_still_starts(machine, home):
    (home / "scripts/planealerts").write_text("# release 8.7\n", encoding="utf-8")
    assert "uvicorn app.community_main_v55:app" in machine.code.service_unit(home)


@posix_only
@pytest.mark.skipif(shutil.which("systemd-analyze") is None, reason="no systemd here")
def test_systemd_understands_the_files_also_with_a_space_in_the_folder(machine, tmp_path):
    root = tmp_path / "Plane 100% Alerts"
    (root / "scripts").mkdir(parents=True)
    (root / ".venv/bin").mkdir(parents=True)
    shutil.copy(ROOT / "scripts/planealerts", root / "scripts/planealerts")
    (root / ".venv/bin/python").symlink_to(sys.executable)
    (root / ".env").touch()
    machine.code.write_units(root)
    result = subprocess.run(
        ["systemd-analyze", "verify", "--man=no", *map(str, sorted(machine.units.glob("plane-alerts-*")))], capture_output=True, text=True
    )
    ours = [line for line in (result.stdout + result.stderr).splitlines() if str(machine.units) in line or "plane-alerts-community" in line]
    assert not ours, "\n".join(ours)


# ── Settings ─────────────────────────────────────────────────────────────────


def _answers(monkeypatch, code):
    monkeypatch.setattr("builtins.input", lambda _prompt="": "")
    monkeypatch.setattr(code.getpass, "getpass", lambda _prompt="": "")
    monkeypatch.setattr(code, "validate_telegram", lambda _token: (True, "ok"))


def test_pressing_enter_all_the_way_keeps_every_setting(machine, tmp_path, monkeypatch):
    _answers(monkeypatch, machine.code)
    shutil.copy(ROOT / ".env.example", tmp_path / ".env.example")
    before = {
        "DATABASE_BACKEND": "sqlite", "SQLITE_PATH": "/big disk/planes.db", "V7_SQLITE_PATH": "/big disk/accounts.db",
        "HOST": "127.0.0.1", "PORT": "9000", "V7_EXPOSURE_MODE": "lan_plus_cloud", "V7_NODE_TOKEN": "pa_node_x",
        "TELEGRAM_BOT_TOKEN": "1:a", "LOCAL_ADSB_URL": "http://10.0.0.5:8080", "OPENSKY_1": "a:b", "V7_MASTER_KEY": "k",
        "PLANE_ALERTS_AUTO_UPDATE": "false",
    }
    (tmp_path / ".env").write_text("".join(f"{k}={v}\n" for k, v in before.items()), encoding="utf-8")
    metadata = machine.code.configure(tmp_path, reconfigure=True)
    after = machine.code.parse_env(tmp_path / ".env")
    assert {name: after.get(name) for name in before} == before
    assert metadata["update_policy"] == "manual" and metadata["receiver_configured"]


def test_pressing_enter_keeps_mongodb_and_finds_the_accounts_that_are_in_use(machine, tmp_path, monkeypatch):
    _answers(monkeypatch, machine.code)
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "share"))
    monkeypatch.setenv("PROGRAMDATA", str(tmp_path / "share"))
    accounts = machine.code.old_default_places() / "planealerts_v7.db"
    accounts.parent.mkdir(parents=True)
    accounts.touch()
    shutil.copy(ROOT / ".env.example", tmp_path / ".env.example")
    (tmp_path / ".env").write_text("DATABASE_BACKEND=mongodb\nMONGO_URI=mongodb://db.example\n", encoding="utf-8")
    machine.code.configure(tmp_path, reconfigure=True)
    after = machine.code.parse_env(tmp_path / ".env")
    assert after["DATABASE_BACKEND"] == "mongodb" and after["MONGO_URI"] == "mongodb://db.example"
    assert after["V7_SQLITE_PATH"] == str(accounts)


def test_browser_setup_on_an_existing_installation_keeps_its_settings(machine, tmp_path, monkeypatch):
    monkeypatch.setattr(machine.code, "install_service", lambda *_a: None)
    shutil.copy(ROOT / ".env.example", tmp_path / ".env.example")
    (tmp_path / ".env").write_text("DATABASE_BACKEND=mongodb\nMONGO_URI=mongodb://db.example\nSQLITE_PATH=/data/p.db\nPORT=9000\n", encoding="utf-8")
    (tmp_path / ".community").mkdir()
    note = tmp_path / ".community/installation.json"
    note.write_text(json.dumps({"update_policy": "manual", "installed_at": "then"}), encoding="utf-8")
    machine.code.browser_bootstrap(tmp_path)
    after, meta = machine.code.parse_env(tmp_path / ".env"), json.loads(note.read_text(encoding="utf-8"))
    assert (after["DATABASE_BACKEND"], after["SQLITE_PATH"], after["PORT"]) == ("mongodb", "/data/p.db", "9000")
    assert after["V7_SQLITE_PATH"] == str(Path("/data/planealerts_v7.db"))
    assert (meta["update_policy"], meta["installed_at"]) == ("manual", "then")


def test_a_full_disk_leaves_the_settings_file_whole(machine, tmp_path, monkeypatch):
    env = tmp_path / ".env"
    env.write_text("TELEGRAM_BOT_TOKEN=1:a\n", encoding="utf-8")

    def full(_fd):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(machine.code.os, "fsync", full)
    with pytest.raises(OSError):
        machine.code.write_text_atomic(env, "TELEGRAM")
    assert env.read_text(encoding="utf-8") == "TELEGRAM_BOT_TOKEN=1:a\n" and list(tmp_path.glob("tmp*")) == []


@posix_only
def test_uninstall_removes_only_the_files_in_the_units_folder_and_gives_the_reserved_room_back(machine, home):
    machine.code.write_units(home)
    reserve = home / ".community/data/reserve-for-a-full-disk"
    reserve.write_bytes(b"x" * 1000)
    machine.code.uninstall(home, keep_data=True)
    assert list(machine.units.iterdir()) == []
    assert not reserve.exists() and _row(home / ".community/data/planealerts.db") == "from before"


def test_the_installer_names_the_system_folder_in_one_place_only():
    """A second place once made a test aim at the unit file of the live server."""
    assert (ROOT / "scripts/community_installer_v55.py").read_text(encoding="utf-8").count("/etc/systemd") == 1


def test_the_support_bundle_hides_every_kind_of_secret(machine):
    hidden = ("SMTP_PASS", "VAPID_PRIVATE_KEY", "GROQ_KEY_7", "ALL_KEYS", "OPENSKY_CREDENTIALS_JSON", "MONGO_URI")
    assert {machine.code.redact_value(name, "value") for name in hidden} == {"***"}
    assert "pw" not in machine.code.redact_value("LOCAL_ADSB_URL", "http://me:pw@10.0.0.5:8080")
    assert machine.code.redact_value("PORT", "8000") == "8000"


# ── The planealerts command ──────────────────────────────────────────────────


def _command(root: Path, *args: str, **environment: str) -> subprocess.CompletedProcess[str]:
    names = ("PATH", "HOME", "SYSTEMROOT", "TEMP", "TMP", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY", "PYTHONDONTWRITEBYTECODE")
    clean = {name: os.environ[name] for name in names if name in os.environ}
    return subprocess.run(
        [sys.executable, str(root / "scripts/planealerts"), *args],
        cwd=root.parent, env={**clean, **environment}, capture_output=True, text=True, timeout=90,
    )


@pytest.fixture
def copy(tmp_path):
    """This source tree at another place, without the settings file of the original."""
    root = tmp_path / "copy of it"
    (root / "scripts").mkdir(parents=True)
    for name in ("app", "deploy", "data"):
        (root / name).symlink_to(ROOT / name, target_is_directory=True)
    shutil.copy(ROOT / "scripts/planealerts", root / "scripts/planealerts")
    return root


def _self_hosted(folder: Path, **more: str) -> dict[str, str]:
    return {
        "DATABASE_BACKEND": "sqlite", "PLANE_ALERTS_COMMUNITY_SELF_HOST": "true", "PORT": "1",
        "SQLITE_PATH": str(folder / "p.db"), "V7_SQLITE_PATH": str(folder / "v.db"), **more,
    }


@posix_only
def test_doctor_accepts_an_installation_without_telegram_and_mongodb(tmp_path, copy):
    """What the installer asks before it sets up the service, and again before every update."""
    result = _command(copy, "doctor", "--offline", **_self_hosted(tmp_path))
    assert result.returncode == 0, result.stdout + result.stderr


@posix_only
def test_live_doctor_forgives_a_bad_internet_but_not_a_broken_database(tmp_path, copy):
    for name in ("p.db", "v.db"):
        _write_row(tmp_path / name, "x")
    env = _self_hosted(tmp_path, TELEGRAM_BOT_TOKEN="1:a")  # conftest.py leads every request into nowhere
    result = _command(copy, "doctor", "--timeout", "0.3", **env)
    assert result.returncode == 0, result.stdout + result.stderr
    (tmp_path / "v.db").write_bytes(b"this is no database" * 100)
    assert _command(copy, "doctor", "--timeout", "0.3", **env).returncode == 2


@posix_only
def test_after_an_update_the_doctor_waits_for_the_server_and_fails_without_it(tmp_path, copy):
    result = _command(copy, "doctor", "--wait-for-server", "0.1", **_self_hosted(tmp_path))
    assert result.returncode == 2 and "does not answer on port 1" in result.stdout


@posix_only
def test_serve_uses_the_settings_file_and_the_one_place_for_environment_values(tmp_path):
    root = tmp_path / "place"
    for name in ("scripts", "deploy", "app"):
        (root / name).mkdir(parents=True)
    shutil.copy(ROOT / "scripts/planealerts", root / "scripts/planealerts")
    shutil.copy(ROOT / "app/env_file.py", root / "app/env_file.py")
    (root / ".env").write_text("PORT=9123\nSQLITE_PATH=/x y/p.db\nGIVEN=file\nBOTH=env file\n", encoding="utf-8")
    (root / "deploy/service.env").write_text("MALLOC_ARENA_MAX=2\nBOTH=service\n", encoding="utf-8")
    (root / "uvicorn.py").write_text("import os, sys, json\nprint(json.dumps([sys.argv[1:], dict(os.environ), os.getcwd()]))\n", encoding="utf-8")
    result = _command(root, "serve", GIVEN="outside")
    args, environment, folder = json.loads(result.stdout)
    assert args[0] == "app.community_main_v55:app" and args[args.index("--port") + 1] == "9123" and folder == str(root)
    assert "--timeout-graceful-shutdown" in args and "--loop" not in args
    assert [environment[name] for name in ("MALLOC_ARENA_MAX", "SQLITE_PATH", "GIVEN", "BOTH")] == ["2", "/x y/p.db", "outside", "env file"]
