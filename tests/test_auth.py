from __future__ import annotations

import sqlite3

import pytest

from secret_santa import auth, store
from tests.conftest import T0, later


def test_issue_and_redeem(conn: sqlite3.Connection, world: dict[str, int]) -> None:
    issued = auth.issue_token(conn, "alice@example.com", T0)
    assert issued is not None
    assert issued.person.name == "Alice"
    assert issued.expires_at == T0 + auth.TOKEN_TTL
    person = auth.redeem_token(conn, issued.raw, later(60))
    assert person.id == world["Alice"]


def test_email_lookup_is_case_insensitive(conn: sqlite3.Connection, world: dict[str, int]) -> None:
    assert auth.issue_token(conn, " ALICE@Example.com ", T0) is not None


def test_unknown_email_returns_none(conn: sqlite3.Connection, world: dict[str, int]) -> None:
    assert auth.issue_token(conn, "nobody@example.com", T0) is None


def test_only_hash_is_stored(conn: sqlite3.Connection, world: dict[str, int]) -> None:
    issued = auth.issue_token(conn, "alice@example.com", T0)
    assert issued is not None
    rows = conn.execute("SELECT token_hash FROM login_token").fetchall()
    assert len(rows) == 1
    stored = rows[0]["token_hash"]
    assert stored != issued.raw
    assert issued.raw not in stored
    assert len(stored) == 64
    assert store.get_token(conn, issued.raw) is None


def test_single_use(conn: sqlite3.Connection, world: dict[str, int]) -> None:
    issued = auth.issue_token(conn, "alice@example.com", T0)
    assert issued is not None
    auth.redeem_token(conn, issued.raw, later(1))
    with pytest.raises(auth.InvalidToken):
        auth.redeem_token(conn, issued.raw, later(2))


def test_expired(conn: sqlite3.Connection, world: dict[str, int]) -> None:
    issued = auth.issue_token(conn, "alice@example.com", T0)
    assert issued is not None
    with pytest.raises(auth.InvalidToken):
        auth.redeem_token(conn, issued.raw, T0 + auth.TOKEN_TTL)


def test_unknown_token(conn: sqlite3.Connection, world: dict[str, int]) -> None:
    with pytest.raises(auth.InvalidToken):
        auth.redeem_token(conn, "garbage", T0)


def test_throttle(conn: sqlite3.Connection, world: dict[str, int]) -> None:
    assert auth.issue_token(conn, "alice@example.com", T0) is not None
    assert auth.issue_token(conn, "alice@example.com", later(30)) is None
    assert auth.issue_token(conn, "bob@example.com", later(30)) is not None
    assert auth.issue_token(conn, "alice@example.com", later(60)) is not None


def test_redeeming_invalidates_the_other_outstanding_tokens(
    conn: sqlite3.Connection, world: dict[str, int]
) -> None:
    first = auth.issue_token(conn, "alice@example.com", T0)
    second = auth.issue_token(conn, "alice@example.com", later(120))
    bob = auth.issue_token(conn, "bob@example.com", T0)
    assert first is not None and second is not None and bob is not None
    auth.redeem_token(conn, second.raw, later(130))
    with pytest.raises(auth.InvalidToken):
        auth.redeem_token(conn, first.raw, later(131))
    assert auth.redeem_token(conn, bob.raw, later(131)).name == "Bob"


def test_peek_does_not_consume(conn: sqlite3.Connection, world: dict[str, int]) -> None:
    issued = auth.issue_token(conn, "alice@example.com", T0)
    assert issued is not None
    assert auth.peek_token(conn, issued.raw, later(1)).name == "Alice"
    assert auth.peek_token(conn, issued.raw, later(2)).name == "Alice"
    auth.redeem_token(conn, issued.raw, later(3))
    with pytest.raises(auth.InvalidToken):
        auth.peek_token(conn, issued.raw, later(4))


def test_peek_rejects_unknown_and_expired(conn: sqlite3.Connection, world: dict[str, int]) -> None:
    issued = auth.issue_token(conn, "alice@example.com", T0)
    assert issued is not None
    with pytest.raises(auth.InvalidToken):
        auth.peek_token(conn, "garbage", T0)
    with pytest.raises(auth.InvalidToken):
        auth.peek_token(conn, issued.raw, T0 + auth.TOKEN_TTL)


def test_end_all_sessions_bumps_the_epoch(conn: sqlite3.Connection, world: dict[str, int]) -> None:
    auth.end_all_sessions(conn, world["Alice"])
    alice = store.get_person(conn, world["Alice"])
    assert alice is not None and alice.session_epoch == 1
