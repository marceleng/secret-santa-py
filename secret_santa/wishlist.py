"""Wishlist domain rules and access policy. No SQL, no web framework.

Every "not allowed" and "does not exist" case raises NotFound so existence never leaks.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Literal

from secret_santa import store
from secret_santa.store import Draw, Item, Person

TITLE_MAX = 120
NOTE_MAX = 500
URL_MAX = 2000
UNDO_WINDOW = timedelta(minutes=10)


class NotFound(Exception):
    """Unknown, or not visible / not allowed for this viewer."""


class Gone(NotFound):
    """The item is in a draw the viewer takes part in but was deleted (or its undo window closed).

    Safe to tell apart from NotFound: the viewer is allowed to know the draw exists.
    `deleted_at` is only set for the owner's own item, the only one with an undo.
    """

    def __init__(self, draw_id: int, item_id: int, deleted_at: datetime | None = None) -> None:
        super().__init__(item_id)
        self.draw_id = draw_id
        self.item_id = item_id
        self.deleted_at = deleted_at


class AlreadyClaimed(Exception):
    """Someone else claimed the item first."""


class ValidationError(Exception):
    def __init__(self, errors: dict[str, str]) -> None:
        super().__init__(errors)
        self.errors = errors


@dataclass(frozen=True)
class ItemInput:
    title: str
    url: str | None
    note: str | None


@dataclass(frozen=True)
class OtherItemView:
    item: Item
    state: Literal["free", "mine", "taken"]
    claimer_name: str | None


@dataclass(frozen=True)
class PersonWishlist:
    person: Person
    is_my_recipient: bool
    items: list[OtherItemView]


@dataclass(frozen=True)
class ClaimView:
    item: Item
    owner_name: str
    removed: bool


@dataclass(frozen=True)
class DrawPage:
    draw: Draw
    me: Person
    recipients: list[Person]
    my_items: list[Item]
    my_deleted: list[Item]  # recently deleted, still undoable
    others: list[PersonWishlist]
    my_claims: list[ClaimView]


def is_http_url(url: str) -> bool:
    return url.startswith(("http://", "https://"))


def validate_item(title: str | None, url: str | None, note: str | None) -> ItemInput:
    errors: dict[str, str] = {}
    title = (title or "").strip()
    url_clean = (url or "").strip() or None
    # Browsers submit newlines as CRLF but count them as one character for maxlength.
    note_clean = (note or "").replace("\r\n", "\n").strip() or None

    if not title:
        errors["title"] = "Le titre est obligatoire."
    elif len(title) > TITLE_MAX:
        errors["title"] = f"Le titre ne doit pas dépasser {TITLE_MAX} caractères."
    if note_clean is not None and len(note_clean) > NOTE_MAX:
        errors["note"] = f"La note ne doit pas dépasser {NOTE_MAX} caractères."
    if url_clean is not None:
        if not is_http_url(url_clean):
            errors["url"] = "Le lien doit commencer par http:// ou https://."
        elif len(url_clean) > URL_MAX:
            errors["url"] = f"Le lien ne doit pas dépasser {URL_MAX} caractères."
    if errors:
        raise ValidationError(errors)
    return ItemInput(title=title, url=url_clean, note=note_clean)


# --- access helpers --------------------------------------------------------------------------


def _viewer_in_draw(conn: sqlite3.Connection, viewer_id: int, draw_id: int) -> Person:
    """The viewer's Person, provided they take part in the draw."""
    me = store.get_person(conn, viewer_id)
    if me is None or not store.is_participant(conn, draw_id, viewer_id):
        raise NotFound
    return me


def _item_for_viewer(conn: sqlite3.Connection, viewer_id: int, item_id: int) -> Item:
    """Any item of a draw the viewer takes part in (deleted ones included)."""
    item = store.get_item(conn, item_id)
    if item is None:
        raise NotFound
    _viewer_in_draw(conn, viewer_id, item.draw_id)
    return item


def _own_item(conn: sqlite3.Connection, viewer_id: int, item_id: int) -> Item:
    item = _item_for_viewer(conn, viewer_id, item_id)
    if item.owner_id != viewer_id:
        raise NotFound
    return item


def can_undo(deleted_at: datetime | None, now: datetime) -> bool:
    """Whether an item deleted at `deleted_at` can still be restored."""
    return deleted_at is not None and now - deleted_at <= UNDO_WINDOW


def _own_live_item(conn: sqlite3.Connection, viewer_id: int, item_id: int) -> Item:
    item = _own_item(conn, viewer_id, item_id)
    if item.deleted_at is not None:
        raise Gone(item.draw_id, item.id, item.deleted_at)
    return item


def _other_live_item(conn: sqlite3.Connection, viewer_id: int, item_id: int) -> Item:
    item = _item_for_viewer(conn, viewer_id, item_id)
    if item.owner_id == viewer_id:
        raise NotFound
    if item.deleted_at is not None:
        raise Gone(item.draw_id, item.id)
    return item


def _view(item: Item, claim: store.Claim | None, viewer_id: int) -> OtherItemView:
    if claim is None:
        return OtherItemView(item, "free", None)
    state: Literal["mine", "taken"] = "mine" if claim.claimer_id == viewer_id else "taken"
    return OtherItemView(item, state, claim.claimer_name)


# --- queries ---------------------------------------------------------------------------------


def my_draw_summaries(conn: sqlite3.Connection, viewer_id: int) -> list[tuple[Draw, int]]:
    """Each of the viewer's draws with its number of participants."""
    draws = store.draws_for_person(conn, viewer_id)
    return [(d, len(store.participants(conn, d.id))) for d in draws]


def draw_page(
    conn: sqlite3.Connection, viewer_id: int, draw_id: int, now: datetime
) -> DrawPage:
    me = _viewer_in_draw(conn, viewer_id, draw_id)
    draw = store.get_draw(conn, draw_id)
    if draw is None:
        raise NotFound

    recipients = store.recipients(conn, draw_id, viewer_id)
    recipient_ids = {p.id for p in recipients}
    people = {p.id: p for p in store.participants(conn, draw_id)}

    # The owner's own list is read without ever looking at claims.
    my_items = store.live_items_of_owner(conn, draw_id, viewer_id)
    my_deleted = store.recently_deleted_items_of_owner(
        conn, draw_id, viewer_id, now - UNDO_WINDOW
    )

    claims = {c.item_id: c for c in store.claims_of_draw(conn, draw_id)}
    items_by_owner: dict[int, list[OtherItemView]] = {}
    for item in store.live_items(conn, draw_id):
        if item.owner_id != viewer_id:
            items_by_owner.setdefault(item.owner_id, []).append(
                _view(item, claims.get(item.id), viewer_id)
            )
    others = [
        PersonWishlist(p, p.id in recipient_ids, items_by_owner.get(p.id, []))
        for p in people.values()
        if p.id != viewer_id
    ]
    others.sort(key=lambda w: (not w.is_my_recipient, w.person.name.casefold(), w.person.id))

    my_claims = [
        ClaimView(
            item=item,
            owner_name=people[item.owner_id].name if item.owner_id in people else "?",
            removed=item.deleted_at is not None,
        )
        for item in store.items_claimed_by(conn, draw_id, viewer_id)
    ]
    return DrawPage(draw, me, recipients, my_items, my_deleted, others, my_claims)


def own_item(conn: sqlite3.Connection, viewer_id: int, item_id: int) -> Item:
    """One of the viewer's own live items (no claim information)."""
    return _own_live_item(conn, viewer_id, item_id)


def other_item_view(conn: sqlite3.Connection, viewer_id: int, item_id: int) -> OtherItemView:
    """Someone else's live item as seen by the viewer."""
    item = _other_live_item(conn, viewer_id, item_id)
    return _view(item, store.get_claim(conn, item_id), viewer_id)


# --- mutations -------------------------------------------------------------------------------


def add_item(
    conn: sqlite3.Connection, viewer_id: int, draw_id: int, data: ItemInput, now: datetime
) -> Item:
    _viewer_in_draw(conn, viewer_id, draw_id)
    return store.insert_item(conn, draw_id, viewer_id, data.title, data.url, data.note, now)


def edit_item(conn: sqlite3.Connection, viewer_id: int, item_id: int, data: ItemInput) -> Item:
    item = _own_live_item(conn, viewer_id, item_id)
    store.update_item(conn, item.id, data.title, data.url, data.note)
    updated = store.get_item(conn, item.id)
    if updated is None:
        raise NotFound
    return updated


def delete_item(conn: sqlite3.Connection, viewer_id: int, item_id: int, now: datetime) -> Item:
    """Soft delete: the owner can undo with restore_item."""
    item = _own_live_item(conn, viewer_id, item_id)
    store.set_item_deleted(conn, item.id, now)
    deleted = store.get_item(conn, item.id)
    if deleted is None:
        raise NotFound
    return deleted


def restore_item(
    conn: sqlite3.Connection, viewer_id: int, item_id: int, now: datetime
) -> Item:
    """Undo a deletion, within UNDO_WINDOW. Restoring a live item is a harmless no-op."""
    item = _own_item(conn, viewer_id, item_id)
    if item.deleted_at is not None:
        if not can_undo(item.deleted_at, now):
            raise Gone(item.draw_id, item.id)
        store.set_item_deleted(conn, item.id, None)
    restored = store.get_item(conn, item.id)
    if restored is None:
        raise NotFound
    return restored


def claim(conn: sqlite3.Connection, viewer_id: int, item_id: int, now: datetime) -> Item:
    item = _other_live_item(conn, viewer_id, item_id)
    try:
        # No check-then-insert: the claim primary key arbitrates concurrent claimers.
        store.insert_claim(conn, item.id, viewer_id, now)
    except store.AlreadyClaimedError:
        raise AlreadyClaimed from None
    return item


def unclaim(conn: sqlite3.Connection, viewer_id: int, item_id: int) -> Item:
    """Release the viewer's own claim, including on an item its owner has removed."""
    item = _item_for_viewer(conn, viewer_id, item_id)
    if not store.delete_claim(conn, item.id, viewer_id):
        if item.deleted_at is not None and item.owner_id != viewer_id:
            raise Gone(item.draw_id, item.id)
        raise NotFound
    return item
