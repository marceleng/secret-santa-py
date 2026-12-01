from __future__ import annotations

import os
import sqlite3
import threading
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


# --- schema versioning ------------------------------------------------------------------------

# The schema as created by the code before versioning existed, without the two columns added
# since (person.session_epoch, draw.header_image), filled with a few rows.
LEGACY_SCHEMA = """
CREATE TABLE person (id INTEGER PRIMARY KEY, email TEXT NOT NULL UNIQUE COLLATE NOCASE,
    name TEXT NOT NULL{epoch});
CREATE TABLE draw (id INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE,
    created_at TEXT NOT NULL{header});
CREATE TABLE participant (draw_id INTEGER NOT NULL REFERENCES draw(id),
    person_id INTEGER NOT NULL REFERENCES person(id), PRIMARY KEY (draw_id, person_id));
CREATE TABLE assignment (draw_id INTEGER NOT NULL REFERENCES draw(id),
    santa_id INTEGER NOT NULL REFERENCES person(id),
    recipient_id INTEGER NOT NULL REFERENCES person(id),
    PRIMARY KEY (draw_id, santa_id, recipient_id));
CREATE TABLE item (id INTEGER PRIMARY KEY, draw_id INTEGER NOT NULL REFERENCES draw(id),
    owner_id INTEGER NOT NULL REFERENCES person(id), title TEXT NOT NULL, url TEXT, note TEXT,
    created_at TEXT NOT NULL, deleted_at TEXT);
CREATE INDEX item_draw_owner ON item(draw_id, owner_id);
CREATE TABLE claim (item_id INTEGER PRIMARY KEY REFERENCES item(id),
    claimer_id INTEGER NOT NULL REFERENCES person(id), created_at TEXT NOT NULL);
CREATE TABLE login_token (token_hash TEXT PRIMARY KEY,
    person_id INTEGER NOT NULL REFERENCES person(id), created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL, used_at TEXT);
INSERT INTO person (email, name) VALUES ('a@example.com', 'Alice'), ('b@example.com', 'Bob');
INSERT INTO draw (name, created_at) VALUES ('Old', '2025-12-01T10:00:00+00:00');
INSERT INTO participant VALUES (1, 1), (1, 2);
INSERT INTO assignment VALUES (1, 1, 2), (1, 2, 1);
INSERT INTO item (draw_id, owner_id, title, created_at)
    VALUES (1, 2, 'Book', '2025-12-02T10:00:00+00:00');
INSERT INTO claim VALUES (1, 1, '2025-12-03T10:00:00+00:00');
"""

TABLES = {"person", "draw", "participant", "assignment", "item", "claim", "login_token"}


def make_legacy_db(path: Path, *, with_columns: bool = False) -> str:
    """A database as left by the code before versioning (`user_version` 0)."""
    db = sqlite3.connect(path)
    db.executescript(
        LEGACY_SCHEMA.format(
            epoch=", session_epoch INTEGER NOT NULL DEFAULT 0" if with_columns else "",
            header=", header_image TEXT" if with_columns else "",
        )
    )
    # Production databases are already in WAL mode. Switching to it does not wait for the busy
    # timeout, which would make the concurrency test flaky on a rollback-journal file.
    db.execute("PRAGMA journal_mode=WAL")
    db.close()
    return str(path)


def user_version(conn: sqlite3.Connection) -> int:
    return int(conn.execute("PRAGMA user_version").fetchone()[0])


def column_names(conn: sqlite3.Connection, table: str) -> list[str]:
    return [r[1] for r in conn.execute(f"PRAGMA table_info({table})")]


def table_names(conn: sqlite3.Connection) -> set[str]:
    rows = conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
    return {r[0] for r in rows}


def test_fresh_database_is_at_the_current_version(conn: sqlite3.Connection) -> None:
    assert store.SCHEMA_VERSION == 1
    assert user_version(conn) == store.SCHEMA_VERSION
    assert table_names(conn) == TABLES
    assert column_names(conn, "person").count("session_epoch") == 1
    assert column_names(conn, "draw").count("header_image") == 1
    index = conn.execute("SELECT name FROM sqlite_master WHERE type = 'index'").fetchall()
    assert "item_draw_owner" in {r[0] for r in index}


def test_in_memory_database_is_migrated() -> None:
    conn = store.connect(":memory:")
    try:
        assert user_version(conn) == store.SCHEMA_VERSION
        assert table_names(conn) == TABLES
    finally:
        conn.close()


@pytest.mark.parametrize("with_columns", [False, True])
def test_legacy_database_is_upgraded_and_keeps_its_data(
    tmp_path: Path, with_columns: bool
) -> None:
    path = make_legacy_db(tmp_path / "legacy.db", with_columns=with_columns)
    conn = store.connect(path)
    try:
        assert user_version(conn) == store.SCHEMA_VERSION
        assert column_names(conn, "person").count("session_epoch") == 1
        assert column_names(conn, "draw").count("header_image") == 1
        people = [(r["email"], r["session_epoch"]) for r in conn.execute("SELECT * FROM person")]
        assert people == [("a@example.com", 0), ("b@example.com", 0)]
        assert store.draw_header_image(conn, "Old") is None
        assert (count(conn, "participant"), count(conn, "assignment")) == (2, 2)
        assert (count(conn, "item"), count(conn, "claim")) == (1, 1)
    finally:
        conn.close()
    store.connect(path).close()  # idempotent


def test_concurrent_first_connections_migrate_once(tmp_path: Path) -> None:
    """Workers (and CLI runs) can all be the first to open a database that needs upgrading."""
    path = make_legacy_db(tmp_path / "legacy.db")
    workers = 8
    barrier = threading.Barrier(workers)
    results: list[BaseException | None] = []

    def open_it() -> None:
        barrier.wait()
        try:
            store.connect(path).close()
            results.append(None)
        except BaseException as exc:  # reported by the assertion below
            results.append(exc)

    threads = [threading.Thread(target=open_it) for _ in range(workers)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert results == [None] * workers
    check = store.connect(path)
    try:
        assert user_version(check) == store.SCHEMA_VERSION
        assert column_names(check, "person").count("session_epoch") == 1
        assert column_names(check, "draw").count("header_image") == 1
        assert count(check, "person") == 2
    finally:
        check.close()


def test_failing_migration_leaves_the_database_untouched(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = make_legacy_db(tmp_path / "legacy.db")

    def broken(db: sqlite3.Connection) -> None:
        db.execute("CREATE TABLE half_done (id INTEGER)")
        db.execute("ALTER TABLE person ADD COLUMN nickname TEXT")
        raise RuntimeError("boom")

    monkeypatch.setattr(store, "MIGRATIONS", [broken])
    with pytest.raises(RuntimeError, match="boom"):
        store.connect(path)
    monkeypatch.undo()

    raw = sqlite3.connect(path)
    try:
        assert user_version(raw) == 0
        assert "half_done" not in table_names(raw)
        assert "nickname" not in column_names(raw, "person")
        assert "session_epoch" not in column_names(raw, "person")
        assert count(raw, "person") == 2
    finally:
        raw.close()
    store.connect(path).close()  # the next start can still migrate


def test_database_from_a_newer_version_is_refused(tmp_path: Path) -> None:
    path = str(tmp_path / "newer.db")
    store.connect(path).close()
    raw = sqlite3.connect(path)
    raw.execute(f"PRAGMA user_version = {store.SCHEMA_VERSION + 1}")
    raw.close()
    with pytest.raises(store.SchemaTooNewError, match=r"version 2.*version 1.*backup"):
        store.connect(path)


def test_newer_version_appearing_while_waiting_for_the_lock_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The version is read again once the write lock is held."""
    path = make_legacy_db(tmp_path / "legacy.db")
    reads = iter([0, store.SCHEMA_VERSION + 1])
    monkeypatch.setattr(store, "_user_version", lambda _conn: next(reads))
    with pytest.raises(store.SchemaTooNewError):
        store.connect(path)
    monkeypatch.undo()
    raw = sqlite3.connect(path)
    try:
        assert user_version(raw) == 0
        assert "session_epoch" not in column_names(raw, "person")
    finally:
        raw.close()


def test_connect_does_not_write_to_an_up_to_date_database(tmp_path: Path) -> None:
    path = str(tmp_path / "current.db")
    store.connect(path).close()
    # With another connection holding the write lock, a connect that wrote would wait for it
    # (5 s) and fail; one that only reads the version goes through.
    writer = sqlite3.connect(path, isolation_level=None)
    writer.execute("BEGIN IMMEDIATE")
    try:
        conn = store.connect(path)
        conn.close()
    finally:
        writer.execute("ROLLBACK")
        writer.close()


def test_connect_leaves_the_connection_in_legacy_transaction_mode(tmp_path: Path) -> None:
    for path in (str(tmp_path / "fresh.db"), make_legacy_db(tmp_path / "legacy.db")):
        conn = store.connect(path)
        try:
            assert conn.isolation_level == ""
            assert not conn.in_transaction
            before = count(conn, "person")
            with pytest.raises(RuntimeError, match="stop"), conn:
                conn.execute("INSERT INTO person (email, name) VALUES ('x@example.com', 'X')")
                assert conn.in_transaction
                raise RuntimeError("stop")
            assert count(conn, "person") == before
        finally:
            conn.close()
