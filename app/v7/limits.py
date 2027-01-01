"""How many of something one person may have. 0 means as many as they like."""
from __future__ import annotations

from typing import Any


def limit_of(own: Any, general: Any, standard: int) -> int | None:
    """The person's own limit, otherwise the one for everybody. None is no limit."""
    for value in (own, general, standard):
        try:
            number = int(value)
        except (TypeError, ValueError):
            continue
        if number >= 0:
            return number or None
    return None
