"""Argon2id password hashing. The server imports it, and also starts it as a small process that hashes for it.

It imports nothing of the app, so the process stays small.
"""
from __future__ import annotations

import json
import os
import sys
import threading
import time
from typing import Any

from cryptography.exceptions import InvalidKey
from cryptography.hazmat.primitives.kdf.argon2 import Argon2id

# OWASP-recommended Argon2id parameters (64 MiB, 2 iterations, 2 lanes).
_MEMORY_KIB = 65536
_ITERATIONS = 2
_LANES = 2
_LENGTH = 32
_SALT_LENGTH = 16
_IDLE_S = 600.0


def new_hash(password: str) -> str:
    """The password in PHC format, with a random salt."""
    kdf = Argon2id(salt=os.urandom(_SALT_LENGTH), length=_LENGTH, iterations=_ITERATIONS, lanes=_LANES, memory_cost=_MEMORY_KIB)
    return kdf.derive_phc_encoded(password.encode("utf-8"))


def matches(password: str, phc: str) -> bool:
    try:
        Argon2id.verify_phc_encoded(password.encode("utf-8"), phc)
        return True
    except (InvalidKey, ValueError, TypeError):
        return False


def answer(request: dict[str, str]) -> Any:
    return matches(request["password"], request["phc"]) if "phc" in request else new_hash(request["password"])


def _serve() -> None:
    """Answer one request a line, until the server closes the pipe or has not asked for a while."""
    if hasattr(os, "nice"):
        os.nice(10)  # the alert loop goes first
    last_used = [time.monotonic()]

    def leave_when_idle() -> None:
        while time.monotonic() - last_used[0] < _IDLE_S:
            time.sleep(15.0)
        os._exit(0)

    threading.Thread(target=leave_when_idle, daemon=True).start()
    for line in sys.stdin.buffer:
        last_used[0] = time.monotonic()
        sys.stdout.buffer.write(json.dumps(answer(json.loads(line))).encode() + b"\n")
        sys.stdout.buffer.flush()
        last_used[0] = time.monotonic()


if __name__ == "__main__":
    _serve()
