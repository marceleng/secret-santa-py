"""Shared builders for the web and e2e tests."""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path

from secret_santa import store
from secret_santa.config import AppConfig, EmailConfig, SmtpConfig, WebConfig
from secret_santa.emails import RenderedEmail
from secret_santa.mailer import Contact
from secret_santa.secret_santa.player import Player
from tests.conftest import T0

ALICE = Player("Alice", "alice@example.com")
BOB = Player("Bob", "bob@example.com")
CAROL = Player("Carol", "carol@example.com")
DAVE = Player("Dave", "dave@example.com")


@dataclass
class FakeSender:
    sent: list[tuple[Contact, RenderedEmail]] = field(default_factory=list)

    def send(self, to: Contact, email: RenderedEmail) -> None:
        self.sent.append((to, email))

    def last_link(self, email: str) -> str:
        for to, message in reversed(self.sent):
            if to.email == email:
                for word in message.text.split():
                    if "/login/" in word:
                        return word
        raise AssertionError(f"no login email sent to {email}")


def run_inline(job: Callable[[], None]) -> None:
    """Synchronous stand-in for the background spawner, so tests can read what was sent."""
    job()


class Clock:
    def __init__(self) -> None:
        self.now: datetime = T0

    def __call__(self) -> datetime:
        return self.now

    def advance(self, **kwargs: float) -> None:
        self.now += timedelta(**kwargs)  # type: ignore[arg-type]


def make_config(
    db: Path,
    base_url: str = "https://santa.example.com",
    secure: bool = False,
    smtp: SmtpConfig | None = None,
) -> AppConfig:
    return AppConfig(
        smtp=smtp or SmtpConfig("smtp.example.com", 465, None),
        email=EmailConfig("Subject", "Santa", "santa@example.com", "Hi {santa}: {recipient} {url}"),
        web=WebConfig(base_url=base_url, db=str(db), secure_cookies=secure),
    )


def seed_draw(
    db: Path,
    name: str,
    players: list[Player],
    assignments: dict[Player, set[Player]],
    extra: list[Player] | None = None,
) -> int:
    conn: sqlite3.Connection = store.connect(str(db))
    try:
        draw_id = store.save_draw(conn, name, players, assignments, T0, "email-gift.png")
        for p in extra or []:
            with conn:
                conn.execute(
                    "INSERT OR IGNORE INTO person (email, name) VALUES (?, ?)", (p.email, p.name)
                )
        return draw_id
    finally:
        conn.close()
