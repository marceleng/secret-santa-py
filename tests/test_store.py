from __future__ import annotations

import os
import sqlite3
from pathlib import Path
from unittest.mock import patch

import pytest

from secret_santa import store
from secret_santa.secret_santa.player import Player
from tests.conftest import ALICE, BOB, CAROL, T0, later


def count(conn: sqlite3.Connection, table: str) -> int:
    return int(conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])


def test_connect_pragmas(conn: sqlite3.Connection) -> None:
    assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"


def test_save_draw_stores_everything(conn: sqlite3.Connection) -> None:
    draw_id = store.save_draw(
        conn, "Noel", [ALICE, BOB, CAROL], {ALICE: {BOB, CAROL}, BOB: {ALICE}}, T0,
        "email-gift.png",
    )
    alice = store.get_person_by_email(conn, ALICE.email)
    assert alice is not None
    assert [p.name for p in store.participants(conn, draw_id)] == ["Alice", "Bob", "Carol"]
    assert [p.name for p in store.recipients(conn, draw_id, alice.id)] == ["Bob", "Carol"]
    assert [d.name for d in store.draws_for_person(conn, alice.id)] == ["Noel"]
    assert store.is_participant(conn, draw_id, alice.id)


def test_duplicate_draw_refused_and_db_untouched(conn: sqlite3.Connection) -> None:
    store.save_draw(conn, "Noel", [ALICE, BOB], {ALICE: {BOB}}, T0, "email-gift.png")
    before = [count(conn, t) for t in ("person", "draw", "participant", "assignment")]
    with pytest.raises(store.DuplicateDrawError):
        store.save_draw(conn, "Noel", [ALICE, CAROL], {ALICE: {CAROL}}, later(5), "email-gift.png")
    after = [count(conn, t) for t in ("person", "draw", "participant", "assignment")]
    assert before == after


def test_save_draw_is_atomic_on_failure(conn: sqlite3.Connection) -> None:
    stranger = Player("Stranger", "s@example.com")
    with pytest.raises(KeyError):  # assignment refers to a player that is not in the draw
        store.save_draw(conn, "Broken", [ALICE, BOB], {ALICE: {stranger}}, T0, "email-gift.png")
    assert count(conn, "draw") == 0
    assert count(conn, "person") == 0
    assert count(conn, "participant") == 0


def test_email_upsert_is_case_insensitive_and_updates_name(conn: sqlite3.Connection) -> None:
    store.save_draw(conn, "One", [ALICE, BOB], {ALICE: {BOB}}, T0, "email-gift.png")
    renamed = Player("Alice Martin", "ALICE@Example.com")
    store.save_draw(conn, "Two", [renamed, CAROL], {renamed: {CAROL}}, later(1), "email-gift.png")
    assert count(conn, "person") == 3
    person = store.get_person_by_email(conn, "alice@EXAMPLE.com")
    assert person is not None
    assert person.name == "Alice Martin"
    assert len(store.draws_for_person(conn, person.id)) == 2


def test_items_and_soft_delete(conn: sqlite3.Connection, world: dict[str, int]) -> None:
    item = store.insert_item(conn, world["draw"], world["Alice"], "Livre", None, None, T0)
    assert item.deleted_at is None
    assert store.live_items(conn, world["draw"]) == [item]
    store.update_item(conn, item.id, "Roman", "https://x.example", "poche")
    updated = store.get_item(conn, item.id)
    assert updated is not None
    assert (updated.title, updated.url, updated.note) == ("Roman", "https://x.example", "poche")
    store.set_item_deleted(conn, item.id, later(10))
    assert store.live_items(conn, world["draw"]) == []
    assert store.live_items_of_owner(conn, world["draw"], world["Alice"]) == []
    store.set_item_deleted(conn, item.id, None)
    assert len(store.live_items_of_owner(conn, world["draw"], world["Alice"])) == 1


def test_claims(conn: sqlite3.Connection, world: dict[str, int]) -> None:
    item = store.insert_item(conn, world["draw"], world["Alice"], "Livre", None, None, T0)
    store.insert_claim(conn, item.id, world["Bob"], later(1))
    with pytest.raises(store.AlreadyClaimedError):
        store.insert_claim(conn, item.id, world["Carol"], later(2))
    claims = store.claims_of_draw(conn, world["draw"])
    assert [(c.claimer_name, c.item_id) for c in claims] == [("Bob", item.id)]
    assert not store.delete_claim(conn, item.id, world["Carol"])
    assert store.delete_claim(conn, item.id, world["Bob"])
    assert store.claims_of_draw(conn, world["draw"]) == []


def test_token_mark_used_is_single_shot(conn: sqlite3.Connection, world: dict[str, int]) -> None:
    store.insert_token(conn, "h", world["Alice"], T0, later(1800))
    assert store.latest_token_created_at(conn, world["Alice"]) == T0
    assert store.latest_token_created_at(conn, world["Bob"]) is None
    assert store.consume_token(conn, "h", world["Alice"], later(5)) is True
    assert store.consume_token(conn, "h", world["Alice"], later(6)) is False
    token = store.get_token(conn, "h")
    assert token is not None
    assert token.used_at == later(5)
    assert store.get_token(conn, "nope") is None


def test_naive_datetime_rejected(conn: sqlite3.Connection) -> None:
    from datetime import datetime

    with pytest.raises(ValueError):
        store.save_draw(conn, "X", [ALICE], {}, datetime(2026, 1, 1), "email-gift.png")


def test_consume_token_retires_the_persons_other_tokens(
    conn: sqlite3.Connection, world: dict[str, int]
) -> None:
    for name, who in (("a", "Alice"), ("b", "Alice"), ("c", "Bob")):
        store.insert_token(conn, name, world[who], T0, later(1800))
    assert store.consume_token(conn, "a", world["Alice"], later(5))
    used = {n: (store.get_token(conn, n) or None) for n in "abc"}
    assert used["b"] is not None and used["b"].used_at == later(5)
    assert used["c"] is not None and used["c"].used_at is None
    # A token that was already used changes nothing for the others.
    store.insert_token(conn, "d", world["Alice"], T0, later(1800))
    assert not store.consume_token(conn, "a", world["Alice"], later(9))
    d = store.get_token(conn, "d")
    assert d is not None and d.used_at is None


def test_session_epoch_starts_at_zero_and_bumps(
    conn: sqlite3.Connection, world: dict[str, int]
) -> None:
    alice = store.get_person(conn, world["Alice"])
    assert alice is not None and alice.session_epoch == 0
    store.bump_session_epoch(conn, world["Alice"])
    store.bump_session_epoch(conn, world["Alice"])
    after = store.get_person(conn, world["Alice"])
    bob = store.get_person(conn, world["Bob"])
    assert after is not None and after.session_epoch == 2
    assert bob is not None and bob.session_epoch == 0


def test_connect_adds_session_epoch_to_an_existing_database(tmp_path: Path) -> None:
    path = str(tmp_path / "old.db")
    old = sqlite3.connect(path)
    old.executescript(
        "CREATE TABLE person (id INTEGER PRIMARY KEY, email TEXT NOT NULL UNIQUE COLLATE NOCASE,"
        " name TEXT NOT NULL);"
        "INSERT INTO person (email, name) VALUES ('a@example.com', 'Alice');"
    )
    old.close()
    conn = store.connect(path)
    try:
        person = store.get_person(conn, 1)
        assert person is not None and person.session_epoch == 0
        store.connect(path).close()  # idempotent
    finally:
        conn.close()


def test_draw_name_exists(conn: sqlite3.Connection, world: dict[str, int]) -> None:
    assert store.draw_name_exists(conn, "Noel")
    assert not store.draw_name_exists(conn, "Autre")


def _modes(path: Path) -> dict[str, int]:
    return {p.name: p.stat().st_mode & 0o777
            for p in (path, Path(f"{path}-wal"), Path(f"{path}-shm")) if p.exists()}


def test_database_and_sidecars_are_private_even_with_a_permissive_umask(tmp_path: Path) -> None:
    old = os.umask(0o022)
    try:
        path = tmp_path / "private.db"
        conn = store.connect(str(path))
        # a write: WAL and SHM now exist
        store.save_draw(conn, "Noel", [ALICE], {}, T0, "email-gift.png")
        modes = _modes(path)
        assert set(modes) == {"private.db", "private.db-wal", "private.db-shm"}
        assert set(modes.values()) == {0o600}
        conn.close()
    finally:
        os.umask(old)


def test_existing_permissive_database_and_sidecars_are_tightened(tmp_path: Path) -> None:
    old = os.umask(0o022)
    try:
        path = tmp_path / "old.db"
        keep = store.connect(str(path))  # keeps the sidecars alive
        store.save_draw(keep, "Noel", [ALICE], {}, T0, "email-gift.png")
        for p in (path, Path(f"{path}-wal"), Path(f"{path}-shm")):
            p.chmod(0o644)
        other = store.connect(str(path))
        assert set(_modes(path).values()) == {0o600}
        other.close()
        keep.close()
    finally:
        os.umask(old)


def test_chmod_failure_only_warns(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    path = tmp_path / "x.db"
    store.connect(str(path)).close()
    path.chmod(0o644)
    with patch("secret_santa.store.os.chmod", side_effect=PermissionError("not owner")):
        store.connect(str(path)).close()
    assert "cannot restrict permissions" in caplog.text


def test_in_memory_database_is_left_alone() -> None:
    store.connect(":memory:").close()


def test_change_person_emails_ends_sessions_and_tokens(
    conn: sqlite3.Connection, world: dict[str, int]
) -> None:
    store.insert_token(conn, "h1", world["Bob"], T0, later(1800))
    store.insert_token(conn, "h2", world["Alice"], T0, later(1800))
    store.change_person_emails(conn, {world["Bob"]: "robert@example.com"}, later(5))
    bob = store.get_person(conn, world["Bob"])
    assert bob is not None and bob.email == "robert@example.com" and bob.session_epoch == 1
    assert store.get_person_by_email(conn, "bob@example.com") is None
    token = store.get_token(conn, "h1")
    assert token is not None and token.used_at is not None
    other = store.get_token(conn, "h2")
    assert other is not None and other.used_at is None


def test_change_person_emails_conflict_changes_nothing(
    conn: sqlite3.Connection, world: dict[str, int]
) -> None:
    with pytest.raises(store.EmailConflictError):
        store.change_person_emails(
            conn, {world["Bob"]: "new@example.com", world["Carol"]: "ALICE@example.com"}, later(5)
        )
    bob = store.get_person(conn, world["Bob"])
    assert bob is not None and bob.email == "bob@example.com" and bob.session_epoch == 0


def test_connect_adds_header_image_to_an_existing_draw_table(tmp_path: Path) -> None:
    path = str(tmp_path / "old.db")
    old = sqlite3.connect(path)
    old.executescript(
        "CREATE TABLE draw (id INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE,"
        " created_at TEXT NOT NULL);"
        "INSERT INTO draw (name, created_at) VALUES ('Old', '2025-12-01T10:00:00+00:00');"
    )
    old.close()
    conn = store.connect(path)
    try:
        assert store.draw_header_image(conn, "Old") is None
        store.save_draw(conn, "New", [ALICE], {}, T0, "email-sprig.png")
        assert store.draw_header_image(conn, "New") == "email-sprig.png"
        assert store.draw_header_image(conn, "Missing") is None
        store.connect(path).close()  # idempotent
    finally:
        conn.close()
