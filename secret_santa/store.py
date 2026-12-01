"""SQLite persistence. This is the only module that contains SQL.

Timestamps are stored as ISO-8601 UTC strings (fixed width, so they also sort correctly);
callers always pass `now` as a timezone-aware datetime.
"""

from __future__ import annotations

import logging
import os
import sqlite3
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime, timezone

from secret_santa.secret_santa.player import Player

log = logging.getLogger(__name__)

_SCHEMA_V1 = (
    """CREATE TABLE IF NOT EXISTS person (
    id INTEGER PRIMARY KEY,
    email TEXT NOT NULL UNIQUE COLLATE NOCASE,
    name TEXT NOT NULL,
    session_epoch INTEGER NOT NULL DEFAULT 0
)""",
    """CREATE TABLE IF NOT EXISTS draw (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL UNIQUE,
    created_at TEXT NOT NULL,
    header_image TEXT
)""",
    """CREATE TABLE IF NOT EXISTS participant (
    draw_id INTEGER NOT NULL REFERENCES draw(id),
    person_id INTEGER NOT NULL REFERENCES person(id),
    PRIMARY KEY (draw_id, person_id)
)""",
    """CREATE TABLE IF NOT EXISTS assignment (
    draw_id INTEGER NOT NULL REFERENCES draw(id),
    santa_id INTEGER NOT NULL REFERENCES person(id),
    recipient_id INTEGER NOT NULL REFERENCES person(id),
    PRIMARY KEY (draw_id, santa_id, recipient_id)
)""",
    """CREATE TABLE IF NOT EXISTS item (
    id INTEGER PRIMARY KEY,
    draw_id INTEGER NOT NULL REFERENCES draw(id),
    owner_id INTEGER NOT NULL REFERENCES person(id),
    title TEXT NOT NULL,
    url TEXT,
    note TEXT,
    created_at TEXT NOT NULL,
    deleted_at TEXT
)""",
    "CREATE INDEX IF NOT EXISTS item_draw_owner ON item(draw_id, owner_id)",
    """CREATE TABLE IF NOT EXISTS claim (
    item_id INTEGER PRIMARY KEY REFERENCES item(id),
    claimer_id INTEGER NOT NULL REFERENCES person(id),
    created_at TEXT NOT NULL
)""",
    """CREATE TABLE IF NOT EXISTS login_token (
    token_hash TEXT PRIMARY KEY,
    person_id INTEGER NOT NULL REFERENCES person(id),
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    used_at TEXT
)""",
)


def _add_column_if_missing(conn: sqlite3.Connection, table: str, column: str, ddl: str) -> None:
    columns = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
    if column not in columns:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}")


def _migrate_0_to_1(conn: sqlite3.Connection) -> None:
    """Version 1 is the schema as it was before versioning existed.

    Production databases were created by older code and have `user_version` 0, with or without
    the two columns added since; an empty database gets everything from the CREATEs.
    """
    for statement in _SCHEMA_V1:
        conn.execute(statement)
    # Databases created before session epochs existed.
    _add_column_if_missing(conn, "person", "session_epoch", "INTEGER NOT NULL DEFAULT 0")
    # Databases created before the header image was saved with the draw.
    _add_column_if_missing(conn, "draw", "header_image", "TEXT")


# One entry per schema version: entry i upgrades a database from version i to i + 1, and
# SCHEMA_VERSION follows the length. Rules:
# - every step runs inside the single transaction opened by `migrate`: no `executescript`,
#   no COMMIT, one statement per `execute`;
# - write steps for SQLite's ALTER TABLE limits (see CONTRIBUTING.md): rebuild the table to
#   rename, drop or constrain a column, and check existing data first;
# - never edit a step once it has been released: add a new entry instead.
MIGRATIONS: list[Callable[[sqlite3.Connection], None]] = [_migrate_0_to_1]
SCHEMA_VERSION = len(MIGRATIONS)


# SQLite INTEGER is a signed 64-bit value: anything above cannot be an id, and binding it
# raises OverflowError.
MAX_ID = 2**63 - 1


class SchemaTooNewError(Exception):
    """The database was migrated by a newer version of the code than the one running."""


class DuplicateDrawError(Exception):
    """A draw with this name already exists."""


class AlreadyClaimedError(Exception):
    """The item already has a claim."""


@dataclass(frozen=True)
class Person:
    id: int
    email: str
    name: str
    # Bumped on logout: sessions opened under an older epoch are no longer valid.
    session_epoch: int = 0


@dataclass(frozen=True)
class Draw:
    id: int
    name: str
    created_at: datetime


@dataclass(frozen=True)
class Item:
    id: int
    draw_id: int
    owner_id: int
    title: str
    url: str | None
    note: str | None
    created_at: datetime
    deleted_at: datetime | None


@dataclass(frozen=True)
class Claim:
    item_id: int
    claimer_id: int
    claimer_name: str
    created_at: datetime


@dataclass(frozen=True)
class LoginToken:
    token_hash: str
    person_id: int
    created_at: datetime
    expires_at: datetime
    used_at: datetime | None


def _ts(moment: datetime) -> str:
    if moment.tzinfo is None:
        raise ValueError("timestamps must be timezone-aware")
    return moment.astimezone(timezone.utc).isoformat(timespec="microseconds")


def _parse(value: str) -> datetime:
    return datetime.fromisoformat(value)


def _parse_opt(value: str | None) -> datetime | None:
    return None if value is None else _parse(value)


def _restrict_permissions(path: str) -> None:
    """Make the database and its WAL sidecars private to the owner (assignments, emails).

    SQLite creates -wal/-shm with the mode of the main file, so fixing the main file first
    covers the files created later; sidecars that already exist are fixed here.
    """
    if not path or path == ":memory:":
        return
    try:
        os.close(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
    except FileExistsError:
        pass
    except OSError as exc:
        log.warning("cannot create %s with mode 0600: %s", path, exc)
    for candidate in (path, path + "-wal", path + "-shm"):
        try:
            if os.stat(candidate).st_mode & 0o077:
                os.chmod(candidate, 0o600)
        except FileNotFoundError:
            pass
        except OSError as exc:
            log.warning("cannot restrict permissions of %s: %s", candidate, exc)


def _user_version(conn: sqlite3.Connection) -> int:
    return int(conn.execute("PRAGMA user_version").fetchone()[0])


def _refuse_newer(found: int) -> None:
    if found > SCHEMA_VERSION:
        raise SchemaTooNewError(
            f"the database is at schema version {found} but this code only knows version "
            f"{SCHEMA_VERSION}: upgrade the code or restore the pre-update backup "
            "(docs/deploy-ubuntu.md, section 10)"
        )


def migrate(conn: sqlite3.Connection) -> None:
    """Bring the database to `SCHEMA_VERSION`, once, however many connections race for it.

    The connection must not be inside a transaction (setting `isolation_level` would commit it).
    The common case (already up to date) is a single pragma read: no write, no lock. Otherwise
    the migration takes the write lock with BEGIN IMMEDIATE (other connections wait for it,
    up to the connection's busy timeout), re-reads the version under the lock because another
    process may have migrated meanwhile, and applies the pending steps and the new version in
    one transaction. SQLite DDL and `PRAGMA user_version` are transactional, so a failure leaves
    the database at its old version. The connection's isolation level is restored afterwards.
    """
    assert not conn.in_transaction, "migrate() would commit the open transaction"
    version = _user_version(conn)
    _refuse_newer(version)
    if version == SCHEMA_VERSION:
        return
    previous = conn.isolation_level
    conn.isolation_level = None  # sqlite3 must not open or commit transactions on its own
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            version = _user_version(conn)
            _refuse_newer(version)
            for step in MIGRATIONS[version:SCHEMA_VERSION]:
                step(conn)
            conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
    finally:
        conn.isolation_level = previous


def connect(path: str) -> sqlite3.Connection:
    _restrict_permissions(path)
    conn = sqlite3.connect(path)  # default busy timeout: 5 s
    try:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        # Persistent: a no-op once the database is in WAL mode. Switching to it takes an exclusive
        # lock without waiting for the busy timeout, so on a brand-new database two workers
        # starting together can fail with "database is locked"; systemd restarts the loser.
        conn.execute("PRAGMA journal_mode=WAL")
        migrate(conn)
    except BaseException:
        conn.close()
        raise
    return conn


def _person(row: sqlite3.Row) -> Person:
    return Person(
        id=row["id"], email=row["email"], name=row["name"], session_epoch=row["session_epoch"]
    )


def _draw(row: sqlite3.Row) -> Draw:
    return Draw(id=row["id"], name=row["name"], created_at=_parse(row["created_at"]))


def _item(row: sqlite3.Row) -> Item:
    return Item(
        id=row["id"],
        draw_id=row["draw_id"],
        owner_id=row["owner_id"],
        title=row["title"],
        url=row["url"],
        note=row["note"],
        created_at=_parse(row["created_at"]),
        deleted_at=_parse_opt(row["deleted_at"]),
    )


def _claim(row: sqlite3.Row) -> Claim:
    return Claim(
        item_id=row["item_id"],
        claimer_id=row["claimer_id"],
        claimer_name=row["claimer_name"],
        created_at=_parse(row["created_at"]),
    )


# --- draws -----------------------------------------------------------------------------------


def save_draw(
    conn: sqlite3.Connection,
    name: str,
    players: Iterable[Player],
    assignments: Mapping[Player, Iterable[Player]],
    now: datetime,
    header_image: str,
) -> int:
    """Persist a draw, its participants and assignments in a single transaction."""
    with conn:
        try:
            cur = conn.execute(
                "INSERT INTO draw (name, created_at, header_image) VALUES (?, ?, ?)",
                (name, _ts(now), header_image),
            )
        except sqlite3.IntegrityError:
            raise DuplicateDrawError(name) from None
        draw_id = cur.lastrowid
        assert draw_id is not None
        ids: dict[Player, int] = {}
        for player in players:
            conn.execute(
                "INSERT INTO person (email, name) VALUES (?, ?) "
                "ON CONFLICT(email) DO UPDATE SET name = excluded.name",
                (player.email, player.name),
            )
            row = conn.execute("SELECT id FROM person WHERE email = ?", (player.email,)).fetchone()
            ids[player] = row["id"]
            conn.execute(
                "INSERT INTO participant (draw_id, person_id) VALUES (?, ?)",
                (draw_id, row["id"]),
            )
        for santa, recipients in assignments.items():
            for recipient in recipients:
                conn.execute(
                    "INSERT INTO assignment (draw_id, santa_id, recipient_id) VALUES (?, ?, ?)",
                    (draw_id, ids[santa], ids[recipient]),
                )
    return draw_id


def draw_name_exists(conn: sqlite3.Connection, name: str) -> bool:
    row = conn.execute("SELECT 1 FROM draw WHERE name = ?", (name,)).fetchone()
    return row is not None


def draw_header_image(conn: sqlite3.Connection, draw_name: str) -> str | None:
    """The header image saved with the draw (None for draws saved before it was stored)."""
    row = conn.execute("SELECT header_image FROM draw WHERE name = ?", (draw_name,)).fetchone()
    return None if row is None else row["header_image"]


def get_draw(conn: sqlite3.Connection, draw_id: int) -> Draw | None:
    row = conn.execute("SELECT * FROM draw WHERE id = ?", (draw_id,)).fetchone()
    return None if row is None else _draw(row)


def draws_for_person(conn: sqlite3.Connection, person_id: int) -> list[Draw]:
    rows = conn.execute(
        "SELECT d.* FROM draw d JOIN participant p ON p.draw_id = d.id "
        "WHERE p.person_id = ? ORDER BY d.created_at DESC, d.id DESC",
        (person_id,),
    ).fetchall()
    return [_draw(r) for r in rows]


def is_participant(conn: sqlite3.Connection, draw_id: int, person_id: int) -> bool:
    row = conn.execute(
        "SELECT 1 FROM participant WHERE draw_id = ? AND person_id = ?", (draw_id, person_id)
    ).fetchone()
    return row is not None


def participants(conn: sqlite3.Connection, draw_id: int) -> list[Person]:
    rows = conn.execute(
        "SELECT pe.* FROM person pe JOIN participant pa ON pa.person_id = pe.id "
        "WHERE pa.draw_id = ? ORDER BY pe.name COLLATE NOCASE, pe.id",
        (draw_id,),
    ).fetchall()
    return [_person(r) for r in rows]


def recipients(conn: sqlite3.Connection, draw_id: int, santa_id: int) -> list[Person]:
    rows = conn.execute(
        "SELECT pe.* FROM person pe JOIN assignment a ON a.recipient_id = pe.id "
        "WHERE a.draw_id = ? AND a.santa_id = ? ORDER BY pe.name COLLATE NOCASE, pe.id",
        (draw_id, santa_id),
    ).fetchall()
    return [_person(r) for r in rows]


# --- persons ---------------------------------------------------------------------------------


def get_person(conn: sqlite3.Connection, person_id: int) -> Person | None:
    row = conn.execute("SELECT * FROM person WHERE id = ?", (person_id,)).fetchone()
    return None if row is None else _person(row)


def get_person_by_email(conn: sqlite3.Connection, email: str) -> Person | None:
    row = conn.execute("SELECT * FROM person WHERE email = ?", (email,)).fetchone()
    return None if row is None else _person(row)


def bump_session_epoch(conn: sqlite3.Connection, person_id: int) -> None:
    """Invalidate every session of this person."""
    with conn:
        conn.execute(
            "UPDATE person SET session_epoch = session_epoch + 1 WHERE id = ?", (person_id,)
        )


class EmailConflictError(ValueError):
    """The new address already belongs to another person."""


def draw_participants_by_name(conn: sqlite3.Connection, name: str) -> list[Person]:
    """The participants of the draw called `name`. Raises UnknownDrawError."""
    row = conn.execute("SELECT id FROM draw WHERE name = ?", (name,)).fetchone()
    if row is None:
        raise UnknownDrawError(name)
    return participants(conn, row["id"])


def change_person_emails(
    conn: sqlite3.Connection, changes: Mapping[int, str], now: datetime
) -> None:
    """Give each person (id -> new address) a new email, all in one transaction.

    The person's sessions end (epoch bump) and every outstanding login token is retired, so
    only the new mailbox can log in. Raises EmailConflictError, changing nothing, if an address
    belongs to someone else.
    """
    with conn:
        for person_id, email in changes.items():
            other = conn.execute(
                "SELECT 1 FROM person WHERE email = ? AND id != ?", (email, person_id)
            ).fetchone()
            if other is not None:
                raise EmailConflictError(email)
            conn.execute(
                "UPDATE person SET email = ?, session_epoch = session_epoch + 1 WHERE id = ?",
                (email, person_id),
            )
            conn.execute(
                "UPDATE login_token SET used_at = ? WHERE person_id = ? AND used_at IS NULL",
                (_ts(now), person_id),
            )


# --- items -----------------------------------------------------------------------------------


def get_item(conn: sqlite3.Connection, item_id: int) -> Item | None:
    row = conn.execute("SELECT * FROM item WHERE id = ?", (item_id,)).fetchone()
    return None if row is None else _item(row)


def live_items(conn: sqlite3.Connection, draw_id: int) -> list[Item]:
    """Non-deleted items of a draw, all owners, oldest first."""
    rows = conn.execute(
        "SELECT * FROM item WHERE draw_id = ? AND deleted_at IS NULL ORDER BY created_at, id",
        (draw_id,),
    ).fetchall()
    return [_item(r) for r in rows]


def live_items_of_owner(conn: sqlite3.Connection, draw_id: int, owner_id: int) -> list[Item]:
    """Non-deleted items of one owner. Deliberately never touches the claim table."""
    rows = conn.execute(
        "SELECT * FROM item WHERE draw_id = ? AND owner_id = ? AND deleted_at IS NULL "
        "ORDER BY created_at, id",
        (draw_id, owner_id),
    ).fetchall()
    return [_item(r) for r in rows]


def recently_deleted_items_of_owner(
    conn: sqlite3.Connection, draw_id: int, owner_id: int, since: datetime
) -> list[Item]:
    """Items the owner deleted at or after `since`, oldest deletion first.

    Deliberately never touches the claim table.
    """
    rows = conn.execute(
        "SELECT * FROM item WHERE draw_id = ? AND owner_id = ? AND deleted_at IS NOT NULL "
        "AND deleted_at >= ? ORDER BY deleted_at, id",
        (draw_id, owner_id, _ts(since)),
    ).fetchall()
    return [_item(r) for r in rows]


def insert_item(
    conn: sqlite3.Connection,
    draw_id: int,
    owner_id: int,
    title: str,
    url: str | None,
    note: str | None,
    now: datetime,
) -> Item:
    with conn:
        cur = conn.execute(
            "INSERT INTO item (draw_id, owner_id, title, url, note, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (draw_id, owner_id, title, url, note, _ts(now)),
        )
    assert cur.lastrowid is not None
    item = get_item(conn, cur.lastrowid)
    assert item is not None
    return item


def update_item(
    conn: sqlite3.Connection, item_id: int, title: str, url: str | None, note: str | None
) -> None:
    with conn:
        conn.execute(
            "UPDATE item SET title = ?, url = ?, note = ? WHERE id = ?",
            (title, url, note, item_id),
        )


def set_item_deleted(conn: sqlite3.Connection, item_id: int, deleted_at: datetime | None) -> None:
    with conn:
        conn.execute(
            "UPDATE item SET deleted_at = ? WHERE id = ?",
            (None if deleted_at is None else _ts(deleted_at), item_id),
        )


# --- claims ----------------------------------------------------------------------------------


def get_claim(conn: sqlite3.Connection, item_id: int) -> Claim | None:
    row = conn.execute(
        "SELECT c.item_id, c.claimer_id, c.created_at, pe.name AS claimer_name "
        "FROM claim c JOIN person pe ON pe.id = c.claimer_id WHERE c.item_id = ?",
        (item_id,),
    ).fetchone()
    return None if row is None else _claim(row)


def claims_of_draw(conn: sqlite3.Connection, draw_id: int) -> list[Claim]:
    rows = conn.execute(
        "SELECT c.item_id, c.claimer_id, c.created_at, pe.name AS claimer_name "
        "FROM claim c JOIN item i ON i.id = c.item_id JOIN person pe ON pe.id = c.claimer_id "
        "WHERE i.draw_id = ?",
        (draw_id,),
    ).fetchall()
    return [_claim(r) for r in rows]


def items_claimed_by(conn: sqlite3.Connection, draw_id: int, claimer_id: int) -> list[Item]:
    """Items of a draw claimed by `claimer_id`, including soft-deleted ones."""
    rows = conn.execute(
        "SELECT i.* FROM item i JOIN claim c ON c.item_id = i.id "
        "WHERE i.draw_id = ? AND c.claimer_id = ? ORDER BY c.created_at, i.id",
        (draw_id, claimer_id),
    ).fetchall()
    return [_item(r) for r in rows]


def insert_claim(
    conn: sqlite3.Connection, item_id: int, claimer_id: int, now: datetime
) -> None:
    """Raise AlreadyClaimedError if the item is taken (decided by the claim primary key)."""
    try:
        with conn:
            conn.execute(
                "INSERT INTO claim (item_id, claimer_id, created_at) VALUES (?, ?, ?)",
                (item_id, claimer_id, _ts(now)),
            )
    except sqlite3.IntegrityError as exc:
        if "UNIQUE" in str(exc) or "PRIMARY KEY" in str(exc):
            raise AlreadyClaimedError(item_id) from None
        raise


def delete_claim(conn: sqlite3.Connection, item_id: int, claimer_id: int) -> bool:
    with conn:
        cur = conn.execute(
            "DELETE FROM claim WHERE item_id = ? AND claimer_id = ?", (item_id, claimer_id)
        )
    return cur.rowcount > 0


# --- login tokens ----------------------------------------------------------------------------


def insert_token(
    conn: sqlite3.Connection,
    token_hash: str,
    person_id: int,
    created_at: datetime,
    expires_at: datetime,
) -> None:
    with conn:
        conn.execute(
            "INSERT INTO login_token (token_hash, person_id, created_at, expires_at) "
            "VALUES (?, ?, ?, ?)",
            (token_hash, person_id, _ts(created_at), _ts(expires_at)),
        )


def get_token(conn: sqlite3.Connection, token_hash: str) -> LoginToken | None:
    row = conn.execute(
        "SELECT * FROM login_token WHERE token_hash = ?", (token_hash,)
    ).fetchone()
    if row is None:
        return None
    return LoginToken(
        token_hash=row["token_hash"],
        person_id=row["person_id"],
        created_at=_parse(row["created_at"]),
        expires_at=_parse(row["expires_at"]),
        used_at=_parse_opt(row["used_at"]),
    )


def consume_token(conn: sqlite3.Connection, token_hash: str, person_id: int, now: datetime) -> bool:
    """Atomically consume a token and retire all the person's other outstanding tokens.

    False if the token was already used (or does not exist); nothing is changed then.
    """
    with conn:
        cur = conn.execute(
            "UPDATE login_token SET used_at = ? WHERE token_hash = ? AND used_at IS NULL",
            (_ts(now), token_hash),
        )
        if cur.rowcount != 1:
            return False
        conn.execute(
            "UPDATE login_token SET used_at = ? WHERE person_id = ? AND used_at IS NULL",
            (_ts(now), person_id),
        )
    return True


def latest_token_created_at(conn: sqlite3.Connection, person_id: int) -> datetime | None:
    row = conn.execute(
        "SELECT MAX(created_at) AS latest FROM login_token WHERE person_id = ?", (person_id,)
    ).fetchone()
    return None if row["latest"] is None else _parse(row["latest"])


class UnknownDrawError(Exception):
    pass


def draw_assignments(conn: sqlite3.Connection, name: str) -> dict[Player, set[Player]]:
    """The assignments of the draw called `name`, as players. Raises UnknownDrawError."""
    row = conn.execute("SELECT id FROM draw WHERE name = ?", (name,)).fetchone()
    if row is None:
        raise UnknownDrawError(name)
    result: dict[Player, set[Player]] = {}
    for r in conn.execute(
        "SELECT s.name AS santa_name, s.email AS santa_email, "
        "r.name AS recipient_name, r.email AS recipient_email "
        "FROM assignment a JOIN person s ON s.id = a.santa_id "
        "JOIN person r ON r.id = a.recipient_id WHERE a.draw_id = ?",
        (row["id"],),
    ):
        santa = Player(r["santa_name"], r["santa_email"])
        result.setdefault(santa, set()).add(Player(r["recipient_name"], r["recipient_email"]))
    return result
