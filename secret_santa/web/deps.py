"""Per-app services and the per-request database connection."""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime

from flask import current_app, g

from secret_santa import store
from secret_santa.config import AppConfig
from secret_santa.web.sender import EmailSender, Spawn, spawn_thread


@dataclass(frozen=True)
class Runtime:
    config: AppConfig
    sender: EmailSender
    clock: Callable[[], datetime]
    spawn: Spawn = spawn_thread


def runtime() -> Runtime:
    rt: Runtime = current_app.extensions["santa"]
    return rt


def now() -> datetime:
    return runtime().clock()


def get_db() -> sqlite3.Connection:
    if "db" not in g:
        g.db = store.connect(runtime().config.web.db)
    conn: sqlite3.Connection = g.db
    return conn


def close_db(_exc: BaseException | None = None) -> None:
    conn: sqlite3.Connection | None = g.pop("db", None)
    if conn is not None:
        conn.close()
