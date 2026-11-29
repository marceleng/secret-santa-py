from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from secret_santa import store
from secret_santa.secret_santa.player import Player

T0 = datetime(2026, 11, 1, 12, 0, tzinfo=timezone.utc)

ALICE = Player("Alice", "alice@example.com")
BOB = Player("Bob", "bob@example.com")
CAROL = Player("Carol", "carol@example.com")
DAVE = Player("Dave", "dave@example.com")  # not in the draw


@pytest.fixture
def conn(tmp_path: Path) -> Iterator[sqlite3.Connection]:
    connection = store.connect(str(tmp_path / "test.db"))
    yield connection
    connection.close()


def later(seconds: int = 0) -> datetime:
    return T0 + timedelta(seconds=seconds)


@pytest.fixture
def world(conn: sqlite3.Connection) -> dict[str, int]:
    """Draw 'Noel' with Alice->Bob, Bob->Carol, Carol->Alice; Dave exists outside it."""
    draw_id = store.save_draw(
        conn,
        "Noel",
        [ALICE, BOB, CAROL],
        {ALICE: {BOB}, BOB: {CAROL}, CAROL: {ALICE}},
        T0,
        "email-gift.png",
    )
    with conn:
        conn.execute("INSERT INTO person (email, name) VALUES (?, ?)", (DAVE.email, DAVE.name))
    ids: dict[str, int] = {"draw": draw_id}
    for p in (ALICE, BOB, CAROL, DAVE):
        person = store.get_person_by_email(conn, p.email)
        assert person is not None
        ids[p.name] = person.id
    return ids
