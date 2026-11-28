"""Magic-link login tokens. Only the sha256 of a token is ever stored."""

from __future__ import annotations

import hashlib
import secrets
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta

from secret_santa import store
from secret_santa.store import Person

TOKEN_TTL = timedelta(minutes=30)
RESEND_THROTTLE = timedelta(seconds=60)


class InvalidToken(Exception):
    """Unknown, expired or already used token."""


@dataclass(frozen=True)
class IssuedToken:
    raw: str
    person: Person
    expires_at: datetime


def _hash(raw: str) -> str:
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def issue_token(conn: sqlite3.Connection, email: str, now: datetime) -> IssuedToken | None:
    """None when the email is unknown or a token was issued too recently.

    Callers must show the same message in both cases so emails cannot be enumerated.
    """
    person = store.get_person_by_email(conn, email.strip())
    if person is None:
        return None
    latest = store.latest_token_created_at(conn, person.id)
    if latest is not None and now - latest < RESEND_THROTTLE:
        return None
    raw = secrets.token_urlsafe(32)
    expires_at = now + TOKEN_TTL
    store.insert_token(conn, _hash(raw), person.id, now, expires_at)
    return IssuedToken(raw=raw, person=person, expires_at=expires_at)


def _valid_token(conn: sqlite3.Connection, raw: str, now: datetime) -> store.LoginToken:
    token = store.get_token(conn, _hash(raw))
    if token is None or token.used_at is not None or now >= token.expires_at:
        raise InvalidToken
    return token


def peek_token(conn: sqlite3.Connection, raw: str, now: datetime) -> Person:
    """Who a still-valid token would log in, without consuming it."""
    person = store.get_person(conn, _valid_token(conn, raw, now).person_id)
    if person is None:
        raise InvalidToken
    return person


def redeem_token(conn: sqlite3.Connection, raw: str, now: datetime) -> Person:
    token = _valid_token(conn, raw, now)
    person = store.get_person(conn, token.person_id)
    if person is None:
        raise InvalidToken
    # The conditional UPDATE makes single use hold even under concurrent redemptions; it also
    # retires the person's other outstanding links, so only the one in use ever worked.
    if not store.consume_token(conn, token.token_hash, person.id, now):
        raise InvalidToken
    return person


def end_all_sessions(conn: sqlite3.Connection, person_id: int) -> None:
    """Log the person out everywhere (every device)."""
    store.bump_session_epoch(conn, person_id)
