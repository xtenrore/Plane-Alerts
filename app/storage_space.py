"""How much room the disks have, and how much of it has to stay free.

15 GB stay free, or a tenth of a disk that is smaller than 150 GB. When there is less, old Prediction Lab evidence
is thinned out first (app/storage_protocol_v61.py). User data is never deleted to make room.

When other programs fill the disk to the last byte, the databases could not even be opened after a restart. For that
case a small file next to them holds a reserve, which is given back when nothing else is left.
"""
from __future__ import annotations

from dataclasses import dataclass
import logging
import os
from pathlib import Path
import shutil
from typing import Any

logger = logging.getLogger(__name__)

_MB = 1024 * 1024
KEEP_FREE_MAX_BYTES = 15 * 1024 * _MB
_FULL_MIN_BYTES, _FULL_MAX_BYTES = 32 * _MB, 512 * _MB
_RESERVE_MAX_BYTES = 32 * _MB
_RESERVE_NAME = "reserve-for-a-full-disk"


@dataclass(frozen=True, slots=True)
class DiskSpace:
    total: int
    free: int

    @property
    def keep_free(self) -> int:
        return min(KEEP_FREE_MAX_BYTES, self.total // 10)

    @property
    def state(self) -> str:
        """``full``: only what alerts and accounts need is still written. ``low``: old evidence has to go."""
        if self.free < max(_FULL_MIN_BYTES, min(_FULL_MAX_BYTES, self.total // 100)):
            return "full"
        return "low" if self.free < self.keep_free else "ok"


def disk_space(path: Path | str) -> DiskSpace | None:
    """Space on the disk that holds ``path``, or None when that cannot be told."""
    folder = Path(path)
    while not folder.exists() and folder != folder.parent:
        folder = folder.parent
    try:
        usage = shutil.disk_usage(folder)
    except OSError:
        return None
    return DiskSpace(int(usage.total), int(usage.free))


def _data_folders() -> dict[str, Path]:
    from app.database import _sqlite_path, database_backend_name
    from app.prediction_lab_files_v55 import root_path
    from app.v7.db import v7_db

    folders = {"accounts": v7_db.path.parent, "prediction_lab": root_path()}
    if database_backend_name() == "sqlite":
        folders["alerts"] = Path(_sqlite_path()).expanduser().parent
    return folders


def _tend_reserve(folder: Path, space: DiskSpace) -> None:
    """Hold a little room while there is plenty, and give it to the databases when there is none."""
    size = min(_RESERVE_MAX_BYTES, space.total // 200)
    reserve = folder / _RESERVE_NAME
    try:
        if space.free < size:
            if reserve.exists():
                reserve.unlink()
                logger.warning("disk_reserve_released bytes=%d folder=%s", size, folder)
        elif space.state == "ok" and folder.is_dir() and not reserve.exists():
            block = os.urandom(_MB // 4)  # nothing that a file system could compress away
            with reserve.open("wb") as handle:
                for _ in range(max(1, size // len(block))):
                    handle.write(block)
    except OSError as exc:
        logger.debug("disk_reserve_failed folder=%s error=%s", folder, exc)


_WORSE = {"ok": 0, "low": 1, "full": 2}
_report: dict[str, Any] = {"state": "unknown"}


def disk_report() -> dict[str, Any]:
    """The last check, for /health."""
    return dict(_report)


def disk_is_full() -> bool:
    return _report["state"] == "full"


def check_disks() -> dict[str, Any]:
    """Look at every disk that holds data of ours. The fullest one decides."""
    global _report
    spaces = []
    for name, folder in _data_folders().items():
        space = disk_space(folder)
        if space is not None:
            spaces.append(space)
            if name != "prediction_lab":
                _tend_reserve(folder, space)
    if not spaces:
        _report = {"state": "unknown"}
        return disk_report()
    worst = max(spaces, key=lambda space: (_WORSE[space.state], -space.free / space.total if space.total else 0.0))
    report = {
        "state": worst.state,
        "free_gb": round(worst.free / 1024 / _MB, 2),
        "keep_free_gb": round(worst.keep_free / 1024 / _MB, 2),
        "total_gb": round(worst.total / 1024 / _MB, 1),
    }
    if report["state"] != _report["state"] and {report["state"], _report["state"]} != {"ok", "unknown"}:
        logger.warning("disk_state now=%s before=%s free_gb=%s keep_free_gb=%s", report["state"], _report["state"], report["free_gb"], report["keep_free_gb"])
    _report = report
    return disk_report()
