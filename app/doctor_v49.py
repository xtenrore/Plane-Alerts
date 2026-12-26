"""The old name of the doctor, for `python -m app.doctor_v49`."""
from __future__ import annotations

from app.doctor_v55 import DoctorCheck, main, run_doctor, static_checks  # noqa: F401

if __name__ == "__main__":
    raise SystemExit(main())
