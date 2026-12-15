"""Plane Alerts v7.0 core package: relational SQL, Argon2id auth, unified admin."""
from __future__ import annotations

from app.v7.db import V7Database, v7_db

__all__ = ["V7Database", "v7_db"]
