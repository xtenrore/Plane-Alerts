"""Puts the settings of the .env file into the environment.

app/config.py reads the file itself, but the database, the Prediction Lab and others ask the environment. Whoever
starts the program without systemd or Docker, which fill the environment themselves, needs this first.
"""
from __future__ import annotations

import os
from pathlib import Path

from dotenv import dotenv_values

ENV_FILE = Path(__file__).resolve().parents[1] / ".env"


def load_env_file(path: Path = ENV_FILE) -> None:
    """What is set already stays as it is."""
    if path.is_file():
        for name, value in dotenv_values(path, interpolate=False, encoding="utf-8").items():
            if value is not None:
                os.environ.setdefault(name, value)
