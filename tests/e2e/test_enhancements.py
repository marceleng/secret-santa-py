"""Progressive-enhancement behaviours: reveal wrap, htmx failures, focus rings, wide screens."""

from __future__ import annotations

from collections.abc import Callable

from playwright.sync_api import BrowserContext, Page, expect

from tests.e2e.conftest import Site, card, login, open_person, reveal
from tests.e2e.test_journeys import add

Ctx = Callable[..., BrowserContext]


def wrapped(page: Page) -> None:
    expect(page.get_by_role("button", name="Touche pour découvrir")).to_be_visible()
    expect(page.locator("body")).to_have_class("is-wrapped")
    # Nothing that names the recipient is rendered while the gift is wrapped.
    expect(page.locator("#others")).to_be_hidden()
    expect(page.locator("#my-claims")).to_be_hidden()
    expect(page.get_by_text("Ta personne")).to_have_count(1)  # in the DOM, but hidden
    expect(page.get_by_text("Ta personne")).to_be_hidden()


def test_wrap_hides_everything_naming_the_recipient_until_opened(
    site: Site, new_context: Ctx
) -> None:
    site.add_item("Bob", "Bougie")
    page = new_context().new_page()
    login(page, site, "Alice")
    wrapped(page)
    # Rendered text outside the (covered, inert) hero: the only panel left is "Ma liste".
    below = page.evaluate(
        """() => [...document.querySelectorAll('main > .layout > *')]
            .filter(el => el.id !== 'hero' && getComputedStyle(el).display !== 'none')
            .map(el => el.innerText).join(' ')"""
    )
    assert "Bob" not in below and "Bougie" not in below
    page.get_by_role("button", name="Touche pour découvrir").click()
    expect(page.locator("body")).not_to_have_class("is-wrapped")
    expect(page.locator("#others")).to_be_visible()
    expect(page.locator("#my-claims")).to_be_visible()


def test_reveal_is_remembered_per_person_and_draw(site: Site, new_context: Ctx) -> None:
    page = new_context().new_page()
    login(page, site, "Alice")
    reveal(page)
    keys = page.evaluate("Object.keys(localStorage)")
    alice = site.person_id("Alice")
    assert keys == [f"revealed:1:{alice}"]
    page.reload()
    expect(page.get_by_role("button", name="Touche pour découvrir")).to_have_count(0)
    expect(page.locator("#others")).to_be_visible()
    # Someone else on the same browser still gets their own surprise.
    page.get_by_role("button", name="Se déconnecter").click()
    login(page, site, "Bob")
    wrapped(page)


def test_reduced_motion_still_shows_the_wrap(site: Site, new_context: Ctx) -> None:
    page = new_context(reduced_motion="reduce").new_page()
    login(page, site, "Alice")
    wrapped(page)
    page.get_by_role("button", name="Touche pour découvrir").click()
    expect(page.get_by_role("button", name="Touche pour découvrir")).to_have_count(0)
    expect(page.locator("#others")).to_be_visible()


def test_server_error_shows_a_toast(site: Site, new_context: Ctx) -> None:
    page = new_context().new_page()
    login(page, site, "Alice")
    reveal(page)
    page.route("**/draw/1/items", lambda route: route.fulfill(status=500, body="boom"))
    add(page, "Un livre")
    expect(page.locator(".toast--error")).to_have_text("Oups, ça n'a pas marché. Recharge la page.")


def test_network_error_shows_a_toast(site: Site, new_context: Ctx) -> None:
    page = new_context().new_page()
    login(page, site, "Alice")
    reveal(page)
    page.route("**/draw/1/items", lambda route: route.abort())
    add(page, "Un livre")
    expect(page.locator(".toast--error")).to_have_text("Oups, ça n'a pas marché. Recharge la page.")


def test_missing_item_says_so_and_refreshes(site: Site, new_context: Ctx) -> None:
    alice, carol = (new_context().new_page() for _ in range(2))
    login(alice, site, "Alice")
    login(carol, site, "Carol")
    reveal(alice)
    reveal(carol)
    add(carol, "Gants")
    expect(carol.locator("#my-list").get_by_role("heading", name="Gants")).to_be_visible()
    alice.reload()
    gants = card(open_person(alice, "Carol"), "Gants")
    # Carol removes it for good (past the undo window) while Alice's page is still open.
    site.clock.advance(minutes=30)
    conn = site.conn()
    try:
        conn.execute("DELETE FROM item")
        conn.commit()
    finally:
        conn.close()
    gants.get_by_role("button", name="Je m'en occupe").click()
    expect(alice.locator(".toast--error")).to_have_text("Cet élément n'existe plus.")
    expect(alice.get_by_role("heading", name="Gants")).to_have_count(0)  # reloaded


def test_expired_session_during_an_htmx_action_goes_to_login(site: Site, new_context: Ctx) -> None:
    context = new_context()
    page = context.new_page()
    login(page, site, "Alice")
    reveal(page)
    context.clear_cookies()
    add(page, "Un livre")
    expect(page).to_have_url(f"{site.url}/login")


def has_visible_ring(page: Page, selector: str) -> bool:
    return bool(
        page.evaluate(
            """(sel) => {
                const el = document.querySelector(sel);
                if (el !== document.activeElement || !el.matches(':focus-visible')) return false;
                const s = getComputedStyle(el);
                return s.outlineStyle !== 'none' && parseFloat(s.outlineWidth) >= 2;
            }""",
            selector,
        )
    )


def test_focus_after_a_swap_has_a_visible_ring(site: Site, new_context: Ctx) -> None:
    page = new_context().new_page()
    login(page, site, "Alice")
    reveal(page)
    add(page, "Un livre")
    mine = page.locator("#my-list")
    expect(mine.get_by_role("heading", name="Un livre")).to_be_visible()

    # Keyboard use: the card that gets focus after a save, then the tombstone after a delete.
    item = card(mine, "Un livre")
    item.get_by_text("Modifier").press("Enter")
    item.get_by_label("Titre").fill("Deux livres")
    item.get_by_role("button", name="Enregistrer").press("Enter")
    expect(mine.get_by_role("heading", name="Deux livres")).to_be_visible()
    expect(page.locator("#item-1")).to_be_focused()
    assert has_visible_ring(page, "#item-1")

    card(mine, "Deux livres").get_by_role("button", name="Supprimer").press("Enter")
    expect(mine.get_by_text("« Deux livres » supprimé")).to_be_visible()
    expect(page.locator("#item-1")).to_be_focused()
    assert has_visible_ring(page, "#item-1")


def test_claims_panel_focus_ring(site: Site, new_context: Ctx) -> None:
    site.add_item("Bob", "Thé")
    site.claim("Alice", 1)
    site.delete("Bob", 1)
    page = new_context().new_page()
    login(page, site, "Alice")
    reveal(page)
    page.get_by_role("button", name="Retirer de mes réservations").press("Enter")
    expect(page.locator("#my-claims")).to_be_focused()
    assert has_visible_ring(page, "#my-claims")


def test_wide_screens_open_sections_only_on_load(site: Site, new_context: Ctx) -> None:
    page = new_context(viewport={"width": 1280, "height": 900}).new_page()
    login(page, site, "Alice")
    reveal(page)
    carol = page.locator("details.person", has=page.locator(".person__name", has_text="Carol"))
    expect(carol).to_have_attribute("open", "")  # forced open on load
    carol.locator("summary").click()
    expect(carol).not_to_have_attribute("open", "")
    add(page, "Un livre")
    expect(page.locator("#my-list").get_by_role("heading", name="Un livre")).to_be_visible()
    expect(carol).not_to_have_attribute("open", "")  # an htmx swap does not reopen it


def test_logout_button_name_contains_its_visible_label(site: Site, new_context: Ctx) -> None:
    for width, label in ((390, "Se déconnecter"), (320, "Quitter")):
        page = new_context(viewport={"width": width, "height": 700}).new_page()
        if width == 390:
            login(page, site, "Alice")
        else:
            _login_narrow(page, site)
        button = page.locator(".logout__btn")
        expect(button).to_be_visible()
        expect(button.locator(f"text={label}").first).to_be_visible()
        # Role-based lookup uses the real accessible name, which must contain the visible label.
        expect(page.get_by_role("button", name=label)).to_have_count(1)
        assert button.get_attribute("aria-label") is None


def _login_narrow(page: Page, site: Site) -> None:
    email = "alice@example.com"
    site.clock.advance(minutes=2)
    page.goto("/login")
    page.get_by_label("Ton adresse email").fill(email)
    page.get_by_role("button", name="Recevoir mon lien").click()
    expect(page.get_by_role("heading", name="Lien envoyé")).to_be_visible()
    page.goto(site.sender.last_link(email))
    page.get_by_role("button", name="Me connecter").click()
    expect(page.locator(".logout__btn")).to_be_visible()

