"""Regressions found by exploratory browser testing."""

from __future__ import annotations

from collections.abc import Callable

from playwright.sync_api import BrowserContext, Page, expect

from tests.e2e.conftest import Site, login, reveal
from tests.e2e.test_journeys import add

Ctx = Callable[..., BrowserContext]
STALE = "La page n'était plus à jour, elle a été rechargée."


def watch_console(page: Page) -> list[str]:
    """Every console error, page error and CSP violation, except the browser's own log line for
    an expected 4xx response (the 422 of a validation error)."""
    problems: list[str] = []

    def on_console(msg: object) -> None:
        text = getattr(msg, "text", "")
        if getattr(msg, "type", "") == "error" and not (
            text.startswith("Failed to load resource") and "422" in text
        ):
            problems.append(text)

    page.on("console", on_console)
    page.on("pageerror", lambda e: problems.append(str(e)))
    page.add_init_script(
        "document.addEventListener('securitypolicyviolation', e =>"
        " console.error('CSP ' + e.violatedDirective + ' ' + e.sample))"
    )
    return problems


def resize_textarea(page: Page) -> None:
    """What dragging the resize handle does: the browser writes an inline style on the element
    (allowed by CSP: it goes through the CSSOM). htmx must not copy it back as an attribute."""
    area = page.locator("#my-list .panel__add textarea")
    area.evaluate("el => { el.style.height = '160px'; }")
    assert area.get_attribute("style")


def test_sequence_of_adds_with_a_validation_error_raises_no_csp_error(
    site: Site, new_context: Ctx
) -> None:
    page = new_context().new_page()
    problems = watch_console(page)
    login(page, site, "Alice")
    reveal(page)
    add(page, "Un livre")
    expect(page.locator("#my-list .tag--own")).to_have_count(1)
    resize_textarea(page)  # htmx must not re-apply this style (CSP forbids it)
    add(page, "")  # 422
    expect(page.locator("#my-list [aria-invalid=true]")).to_be_visible()
    resize_textarea(page)
    add(page, "Deux", note="une note")
    expect(page.locator("#my-list .tag--own")).to_have_count(2)
    add(page, "Trois")
    expect(page.locator("#my-list .tag--own")).to_have_count(3)
    page.wait_for_timeout(300)
    assert problems == []


def test_stale_tab_after_a_new_login_reloads_with_a_message_and_logout_still_works(
    site: Site, new_context: Ctx
) -> None:
    context = new_context()
    old = context.new_page()
    login(old, site, "Alice")
    reveal(old)
    fresh = context.new_page()
    login(fresh, site, "Alice")  # replaces the session, hence the CSRF token of `old`
    old.bring_to_front()
    add(old, "Dans l'onglet périmé")
    expect(old.get_by_text(STALE)).to_be_visible()  # reloaded, with the message
    expect(old.locator("#my-list .tag--own")).to_have_count(0)  # nothing was saved
    # Back to a stale state, then log out from it: it must really log out.
    login(fresh, site, "Alice")
    old.bring_to_front()
    old.get_by_role("button", name="Se déconnecter").click()
    expect(old).to_have_url(f"{site.url}/login")
    fresh.goto("/")
    expect(fresh).to_have_url(f"{site.url}/login")


def test_edit_of_an_item_deleted_in_another_tab_keeps_the_typed_text(
    site: Site, new_context: Ctx
) -> None:
    context = new_context()
    first = context.new_page()
    login(first, site, "Alice")
    reveal(first)
    add(first, "Livre")
    card_ = first.locator("#my-list article.tag--own")
    card_.get_by_text("Modifier").click()
    card_.get_by_label("Titre").fill("Livre de poche")
    card_.get_by_label("Note").fill("Ma longue note")
    second = context.new_page()
    second.goto("/")
    reveal(second)
    second.get_by_role("button", name="Supprimer").click()
    expect(second.locator(".tag--deleted")).to_be_visible()
    first.bring_to_front()
    card_.get_by_role("button", name="Enregistrer").click()
    expect(first.get_by_text("Cet élément a été supprimé entre-temps.")).to_be_visible()
    assert card_.get_by_label("Titre").input_value() == "Livre de poche"  # no reload, no loss
    assert card_.get_by_label("Note").input_value() == "Ma longue note"
    first.get_by_role("button", name="Annuler la suppression").click()
    expect(first.locator("#my-list article.tag--own h3")).to_have_text("Livre")


def test_tab_order_follows_the_visual_order_on_a_phone(site: Site, new_context: Ctx) -> None:
    site.add_item("Bob", "Bougie")
    gone = site.add_item("Bob", "Gants")
    site.claim("Alice", gone)
    site.delete("Bob", gone)  # a removed reservation is the one with a control to tab to
    site.add_item("Alice", "Carnet")
    page = new_context(viewport={"width": 390, "height": 844}).new_page()
    login(page, site, "Alice")
    reveal(page)
    page.locator("#main").focus()
    tops: list[float] = []
    sections: list[str] = []
    for _ in range(60):
        page.keyboard.press("Tab")
        info = page.evaluate(
            """() => {
              const el = document.activeElement;
              const sec = el.closest('#hero, #my-list, #others, #my-claims, header, footer');
              const top = el.getBoundingClientRect().top + window.scrollY;
              return [top, sec ? (sec.id || sec.tagName) : ''];
            }"""
        )
        if info[1] == "":
            break
        tops.append(info[0])
        sections.append(info[1])
    assert len(tops) >= 6
    # Same-row controls differ by a pixel or two; going back up by more would be a real jump.
    steps = list(zip(tops, tops[1:], strict=False))
    assert all(b >= a - 10 for a, b in steps), list(zip(sections, tops, strict=True))
    order = [s for i, s in enumerate(sections) if i == 0 or s != sections[i - 1]]
    assert [s for s in order if s != "HEADER"] == ["hero", "my-list", "others", "my-claims"]
