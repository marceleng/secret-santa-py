from __future__ import annotations

import sqlite3
from dataclasses import fields
from datetime import timedelta

import pytest

from secret_santa import store, wishlist
from secret_santa.wishlist import AlreadyClaimed, ItemInput, NotFound, ValidationError
from tests.conftest import T0, later

DATA = ItemInput("Livre", None, None)


def add(conn: sqlite3.Connection, w: dict[str, int], who: str, title: str = "Livre") -> int:
    return wishlist.add_item(conn, w[who], w["draw"], ItemInput(title, None, None), T0).id


# --- validation ------------------------------------------------------------------------------


def test_validate_strips_and_normalises() -> None:
    assert wishlist.validate_item("  Livre ", "  ", " \n") == ItemInput("Livre", None, None)
    ok = wishlist.validate_item("a", " https://x.example/p ", " une note ")
    assert ok == ItemInput("a", "https://x.example/p", "une note")


def test_validate_messages() -> None:
    with pytest.raises(ValidationError) as exc:
        wishlist.validate_item("   ", "ftp://x", "n" * 501)
    assert exc.value.errors == {
        "title": "Le titre est obligatoire.",
        "url": "Le lien doit commencer par http:// ou https://.",
        "note": "La note ne doit pas dépasser 500 caractères.",
    }
    with pytest.raises(ValidationError) as exc:
        wishlist.validate_item("t" * 121, "https://" + "a" * 2000, None)
    assert exc.value.errors == {
        "title": "Le titre ne doit pas dépasser 120 caractères.",
        "url": "Le lien ne doit pas dépasser 2000 caractères.",
    }
    wishlist.validate_item("t" * 120, "https://" + "a" * 1992, "n" * 500)


# --- non participant -------------------------------------------------------------------------


def test_non_participant_gets_not_found_everywhere(
    conn: sqlite3.Connection, world: dict[str, int]
) -> None:
    item_id = add(conn, world, "Alice")
    store.insert_claim(conn, item_id, world["Bob"], T0)
    dave, draw = world["Dave"], world["draw"]
    calls = [
        lambda: wishlist.draw_page(conn, dave, draw, T0),
        lambda: wishlist.add_item(conn, dave, draw, DATA, T0),
        lambda: wishlist.edit_item(conn, dave, item_id, DATA),
        lambda: wishlist.delete_item(conn, dave, item_id, T0),
        lambda: wishlist.restore_item(conn, dave, item_id, T0),
        lambda: wishlist.claim(conn, dave, item_id, T0),
        lambda: wishlist.unclaim(conn, dave, item_id),
        lambda: wishlist.other_item_view(conn, dave, item_id),
        lambda: wishlist.own_item(conn, dave, item_id),
        lambda: wishlist.draw_page(conn, 9999, draw, T0),
    ]
    for call in calls:
        with pytest.raises(NotFound):
            call()
    assert wishlist.my_draw_summaries(conn, dave) == []


def test_unknown_item_is_not_found(conn: sqlite3.Connection, world: dict[str, int]) -> None:
    with pytest.raises(NotFound):
        wishlist.claim(conn, world["Alice"], 12345, T0)


# --- owner view ------------------------------------------------------------------------------


def test_owner_page_has_no_claim_info(conn: sqlite3.Connection, world: dict[str, int]) -> None:
    item_id = add(conn, world, "Alice")
    wishlist.claim(conn, world["Bob"], item_id, T0)
    page = wishlist.draw_page(conn, world["Alice"], world["draw"], T0)
    assert [i.id for i in page.my_items] == [item_id]
    assert {f.name for f in fields(page.my_items[0])} == {
        "id", "draw_id", "owner_id", "title", "url", "note", "created_at", "deleted_at",
    }
    assert page.my_claims == []
    assert all(w.person.id != world["Alice"] for w in page.others)
    with pytest.raises(NotFound):
        wishlist.other_item_view(conn, world["Alice"], item_id)
    assert wishlist.own_item(conn, world["Alice"], item_id).id == item_id


def test_owner_query_never_reads_claim_table(
    conn: sqlite3.Connection, world: dict[str, int]
) -> None:
    add(conn, world, "Alice")
    statements: list[str] = []
    conn.set_trace_callback(statements.append)
    store.live_items_of_owner(conn, world["draw"], world["Alice"])
    conn.set_trace_callback(None)
    assert statements
    assert not any("claim" in s.lower() for s in statements)


# --- others' view ----------------------------------------------------------------------------


def test_others_see_states_and_claimer(conn: sqlite3.Connection, world: dict[str, int]) -> None:
    free_id = add(conn, world, "Alice", "Libre")
    mine_id = add(conn, world, "Alice", "Pris par Bob")
    taken_id = add(conn, world, "Alice", "Pris par Carol")
    wishlist.claim(conn, world["Bob"], mine_id, T0)
    wishlist.claim(conn, world["Carol"], taken_id, T0)

    bob_page = wishlist.draw_page(conn, world["Bob"], world["draw"], T0)
    alice_list = next(w for w in bob_page.others if w.person.name == "Alice")
    states = {v.item.id: (v.state, v.claimer_name) for v in alice_list.items}
    assert states == {
        free_id: ("free", None),
        mine_id: ("mine", "Bob"),
        taken_id: ("taken", "Carol"),
    }
    assert wishlist.other_item_view(conn, world["Bob"], taken_id).state == "taken"
    assert [c.item.id for c in bob_page.my_claims] == [mine_id]
    assert bob_page.my_claims[0].owner_name == "Alice"
    assert not bob_page.my_claims[0].removed


def test_others_order_recipients_first(conn: sqlite3.Connection, world: dict[str, int]) -> None:
    # Carol's recipient is Alice, so Alice comes before Bob despite... being first anyway;
    # use Bob, whose recipient is Carol: Carol must precede Alice.
    page = wishlist.draw_page(conn, world["Bob"], world["draw"], T0)
    assert [w.person.name for w in page.others] == ["Carol", "Alice"]
    assert [w.is_my_recipient for w in page.others] == [True, False]
    assert [p.name for p in page.recipients] == ["Carol"]


# --- claiming --------------------------------------------------------------------------------


def test_cannot_claim_own_item(conn: sqlite3.Connection, world: dict[str, int]) -> None:
    item_id = add(conn, world, "Alice")
    with pytest.raises(NotFound):
        wishlist.claim(conn, world["Alice"], item_id, T0)


def test_cannot_claim_deleted_item(conn: sqlite3.Connection, world: dict[str, int]) -> None:
    item_id = add(conn, world, "Alice")
    wishlist.delete_item(conn, world["Alice"], item_id, T0)
    with pytest.raises(NotFound):
        wishlist.claim(conn, world["Bob"], item_id, T0)


def test_double_claim(conn: sqlite3.Connection, world: dict[str, int]) -> None:
    item_id = add(conn, world, "Alice")
    wishlist.claim(conn, world["Bob"], item_id, T0)
    with pytest.raises(AlreadyClaimed):
        wishlist.claim(conn, world["Carol"], item_id, T0)
    with pytest.raises(AlreadyClaimed):
        wishlist.claim(conn, world["Bob"], item_id, T0)


def test_claim_relies_on_primary_key_not_precheck(
    conn: sqlite3.Connection, world: dict[str, int], monkeypatch: pytest.MonkeyPatch
) -> None:
    item_id = add(conn, world, "Alice")
    store.insert_claim(conn, item_id, world["Bob"], T0)
    # Simulate the race: the reader saw no claim, the insert then loses.
    monkeypatch.setattr(store, "get_claim", lambda c, i: None)
    with pytest.raises(AlreadyClaimed):
        wishlist.claim(conn, world["Carol"], item_id, T0)


def test_unclaim(conn: sqlite3.Connection, world: dict[str, int]) -> None:
    item_id = add(conn, world, "Alice")
    wishlist.claim(conn, world["Bob"], item_id, T0)
    with pytest.raises(NotFound):
        wishlist.unclaim(conn, world["Carol"], item_id)
    with pytest.raises(NotFound):
        wishlist.unclaim(conn, world["Alice"], item_id)
    wishlist.unclaim(conn, world["Bob"], item_id)
    assert wishlist.other_item_view(conn, world["Carol"], item_id).state == "free"
    with pytest.raises(NotFound):
        wishlist.unclaim(conn, world["Bob"], item_id)


# --- soft delete -----------------------------------------------------------------------------


def test_soft_delete_tombstone_only_for_claimer(
    conn: sqlite3.Connection, world: dict[str, int]
) -> None:
    item_id = add(conn, world, "Alice")
    wishlist.claim(conn, world["Bob"], item_id, T0)
    deleted = wishlist.delete_item(conn, world["Alice"], item_id, later(5))
    assert deleted.deleted_at == later(5)

    alice = wishlist.draw_page(conn, world["Alice"], world["draw"], T0)
    assert alice.my_items == []
    assert alice.my_claims == []
    with pytest.raises(NotFound):
        wishlist.own_item(conn, world["Alice"], item_id)

    carol = wishlist.draw_page(conn, world["Carol"], world["draw"], T0)
    assert all(w.items == [] for w in carol.others)
    assert carol.my_claims == []
    with pytest.raises(NotFound):
        wishlist.other_item_view(conn, world["Carol"], item_id)

    bob = wishlist.draw_page(conn, world["Bob"], world["draw"], T0)
    assert all(w.items == [] for w in bob.others)
    assert len(bob.my_claims) == 1
    assert bob.my_claims[0].removed
    assert bob.my_claims[0].item.id == item_id

    # The claimer can release the tombstone.
    wishlist.unclaim(conn, world["Bob"], item_id)
    assert wishlist.draw_page(conn, world["Bob"], world["draw"], T0).my_claims == []


def test_restore_keeps_claim(conn: sqlite3.Connection, world: dict[str, int]) -> None:
    item_id = add(conn, world, "Alice")
    wishlist.claim(conn, world["Bob"], item_id, T0)
    wishlist.delete_item(conn, world["Alice"], item_id, later(5))
    with pytest.raises(NotFound):
        wishlist.restore_item(conn, world["Bob"], item_id, later(6))
    restored = wishlist.restore_item(conn, world["Alice"], item_id, later(6))
    assert restored.deleted_at is None
    assert [i.id for i in wishlist.draw_page(conn, world["Alice"], world["draw"], T0).my_items] == [
        item_id
    ]
    view = wishlist.other_item_view(conn, world["Carol"], item_id)
    assert (view.state, view.claimer_name) == ("taken", "Bob")
    bob = wishlist.draw_page(conn, world["Bob"], world["draw"], T0)
    assert not bob.my_claims[0].removed


def test_edit_owner_only(conn: sqlite3.Connection, world: dict[str, int]) -> None:
    item_id = add(conn, world, "Alice")
    edited = wishlist.edit_item(conn, world["Alice"], item_id, ItemInput("Autre", None, "n"))
    assert (edited.title, edited.note) == ("Autre", "n")
    with pytest.raises(NotFound):
        wishlist.edit_item(conn, world["Bob"], item_id, DATA)
    with pytest.raises(NotFound):
        wishlist.delete_item(conn, world["Bob"], item_id, T0)
    with pytest.raises(NotFound):
        wishlist.restore_item(conn, world["Bob"], item_id, T0)


# --- undo tombstones -------------------------------------------------------------------------


def test_recently_deleted_items_are_listed_for_the_owner_only(
    conn: sqlite3.Connection, world: dict[str, int]
) -> None:
    gone = add(conn, world, "Alice", "Parti")
    old = add(conn, world, "Alice", "Ancien")
    other = add(conn, world, "Bob", "Pas à Alice")
    wishlist.delete_item(conn, world["Alice"], old, T0)
    wishlist.delete_item(conn, world["Alice"], gone, later(3000))
    wishlist.delete_item(conn, world["Bob"], other, later(3000))
    now = later(3000 + 60)
    page = wishlist.draw_page(conn, world["Alice"], world["draw"], now)
    # 'Ancien' was deleted 51 minutes ago: past the undo window.
    assert [i.title for i in page.my_deleted] == ["Parti"]
    assert page.my_items == []
    expired = wishlist.draw_page(conn, world["Alice"], world["draw"], later(3000 + 601))
    assert expired.my_deleted == []


def test_tombstone_query_never_reads_claim_table(
    conn: sqlite3.Connection, world: dict[str, int]
) -> None:
    item = add(conn, world, "Alice")
    store.insert_claim(conn, item, world["Bob"], T0)
    wishlist.delete_item(conn, world["Alice"], item, T0)
    statements: list[str] = []
    conn.set_trace_callback(statements.append)
    store.recently_deleted_items_of_owner(conn, world["draw"], world["Alice"], T0)
    conn.set_trace_callback(None)
    assert statements and not any("claim" in s.lower() for s in statements)


def test_restored_item_leaves_the_tombstones(
    conn: sqlite3.Connection, world: dict[str, int]
) -> None:
    item = add(conn, world, "Alice")
    wishlist.delete_item(conn, world["Alice"], item, T0)
    wishlist.restore_item(conn, world["Alice"], item, T0)
    page = wishlist.draw_page(conn, world["Alice"], world["draw"], T0)
    assert page.my_deleted == [] and [i.id for i in page.my_items] == [item]


def test_is_http_url() -> None:
    assert wishlist.is_http_url("https://a.b") and wishlist.is_http_url("http://a.b")
    assert not wishlist.is_http_url("javascript:alert(1)")
    assert not wishlist.is_http_url("ftp://a.b")


# --- gone items, undo window, CRLF -----------------------------------------------------------


def test_restore_is_refused_after_the_undo_window(
    conn: sqlite3.Connection, world: dict[str, int]
) -> None:
    item = add(conn, world, "Alice")
    wishlist.delete_item(conn, world["Alice"], item, T0)
    edge = T0 + wishlist.UNDO_WINDOW
    assert wishlist.restore_item(conn, world["Alice"], item, edge).deleted_at is None
    wishlist.delete_item(conn, world["Alice"], item, T0)
    with pytest.raises(wishlist.Gone) as info:
        wishlist.restore_item(conn, world["Alice"], item, edge + timedelta(seconds=1))
    assert (info.value.draw_id, info.value.item_id) == (world["draw"], item)
    assert wishlist.draw_page(conn, world["Alice"], world["draw"], edge).my_items == []


def test_gone_only_for_participants_and_not_for_other_peoples_items_of_others(
    conn: sqlite3.Connection, world: dict[str, int]
) -> None:
    item = add(conn, world, "Alice")
    wishlist.delete_item(conn, world["Alice"], item, T0)
    with pytest.raises(wishlist.Gone):
        wishlist.claim(conn, world["Bob"], item, T0)
    with pytest.raises(wishlist.Gone):
        wishlist.edit_item(conn, world["Alice"], item, DATA)
    with pytest.raises(wishlist.Gone):
        wishlist.delete_item(conn, world["Alice"], item, T0)
    # Not a participant, or not the owner: the existence stays hidden.
    for call in (
        lambda: wishlist.claim(conn, world["Dave"], item, T0),
        lambda: wishlist.edit_item(conn, world["Bob"], item, DATA),
        lambda: wishlist.restore_item(conn, world["Bob"], item, T0),
    ):
        with pytest.raises(NotFound) as info:
            call()
        assert not isinstance(info.value, wishlist.Gone)


def test_can_undo_boundaries() -> None:
    assert not wishlist.can_undo(None, T0)
    assert wishlist.can_undo(T0, T0 + wishlist.UNDO_WINDOW)
    assert not wishlist.can_undo(T0, T0 + wishlist.UNDO_WINDOW + timedelta(seconds=1))


def test_crlf_in_a_note_is_normalised_before_the_length_check() -> None:
    note = "\r\n".join(["x" * 9] * 50)  # 499 characters once a newline counts for one
    assert len(note) > wishlist.NOTE_MAX
    data = wishlist.validate_item("t", None, note)
    assert data.note is not None and "\r" not in data.note and len(data.note) == 499
    with pytest.raises(ValidationError):
        wishlist.validate_item("t", None, "\n".join(["x" * 9] * 56))
