"""Screenshots (for eyeballing the design) and automated accessibility checks."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import pytest
from playwright.sync_api import BrowserContext, Page, Playwright, expect

from tests.e2e.conftest import AXE, SCREENSHOTS, Site, login, reveal
from tests.webhelpers import ALICE, BOB, CAROL, DAVE, Player, seed_draw

Ctx = Callable[..., BrowserContext]
SCHEMES = ["light", "dark"]
DEVICES = ["iphone13", "desktop"]


def device_args(playwright: Playwright, device: str) -> dict[str, Any]:
    if device == "iphone13":
        args = dict(playwright.devices["iPhone 13"])
        args.pop("default_browser_type", None)
        return args
    return {"viewport": {"width": 1280, "height": 900}}


def seed_states(site: Site) -> None:
    """Items in every state, from Alice's point of view (her recipient is Bob)."""
    site.add_item("Alice", "Carnet de croquis", note="Papier épais, format A5")
    site.add_item("Alice", "Thé vert", url="https://example.com/the")
    site.add_item(
        "Bob", "Un roman policier", note="Poche, de préférence", url="https://example.com/r"
    )
    mine = site.add_item("Bob", "Bougie ambre")
    taken = site.add_item("Bob", "Gants en laine", note="Taille M")
    site.add_item("Carol", "Écharpe")
    plaid = site.add_item("Carol", "Plaid")
    site.claim("Alice", mine)
    site.claim("Carol", taken)
    site.claim("Alice", plaid)
    site.delete("Carol", plaid)


def open_all(page: Page) -> None:
    closed = page.locator("details.person:not([open]) > summary")
    while closed.count():
        closed.first.click()


def shot(page: Page, name: str, device: str, scheme: str, full: bool = True) -> None:
    SCREENSHOTS.mkdir(parents=True, exist_ok=True)
    page.wait_for_timeout(700)  # let entrance animations settle
    page.screenshot(path=str(SCREENSHOTS / f"{name}-{device}-{scheme}.png"), full_page=full)


@pytest.mark.parametrize("scheme", SCHEMES)
@pytest.mark.parametrize("device", DEVICES)
def test_screenshots(
    site: Site, new_context: Ctx, playwright: Playwright, device: str, scheme: str
) -> None:
    context = new_context(color_scheme=scheme, **device_args(playwright, device))
    page = context.new_page()

    page.goto("/login")
    expect(page.get_by_role("heading", name="Ton Secret Santa t'attend")).to_be_visible()
    shot(page, "login", device, scheme)

    login(page, site, "Alice")
    expect(page.get_by_role("button", name="Touche pour découvrir")).to_be_visible()
    # Nothing below the wrap may give the recipient away.
    expect(page.locator("#others")).to_be_hidden()
    expect(page.locator("#my-claims")).to_be_hidden()
    shot(page, "reveal", device, scheme, full=True)
    reveal(page)

    # The logout button is on screen without scrolling, label included.
    logout = page.get_by_role("button", name="Se déconnecter")
    box = logout.bounding_box()
    viewport = page.viewport_size
    assert box is not None and viewport is not None
    assert box["x"] >= 0 and box["x"] + box["width"] <= viewport["width"] and box["y"] >= 0
    assert box["height"] >= 44
    expect(logout).to_contain_text("Se déconnecter")

    shot(page, "empty", device, scheme)
    seed_states(site)
    page.reload()
    expect(page.get_by_text("Pris par Carol")).to_be_visible()
    shot(page, "draw", device, scheme)
    open_all(page)
    page.locator("#my-claims").scroll_into_view_if_needed()
    shot(page, "draw-open", device, scheme)

    page.goto("/draw/999")
    expect(page.get_by_role("heading", name="Introuvable")).to_be_visible()
    shot(page, "404", device, scheme)


@pytest.mark.parametrize("scheme", SCHEMES)
@pytest.mark.parametrize("device", DEVICES)
def test_hero_with_long_name(
    site: Site, new_context: Ctx, playwright: Playwright, device: str, scheme: str
) -> None:
    long = Player("Marie-Christine", "marie@example.com")
    seed_draw(site.db, "Long", [ALICE, long], {ALICE: {long}, long: {ALICE}})
    context = new_context(color_scheme=scheme, **device_args(playwright, device))
    page = context.new_page()
    login(page, site, "Alice")
    page.goto("/draw/2")
    reveal(page)
    name = page.locator(".hero__name")
    expect(name).to_have_text("Marie-Christine")
    art = page.locator(".hero__art")
    for other in (name, page.locator(".hero__content .btn")):
        a, b = art.bounding_box(), other.bounding_box()
        assert a is not None and b is not None
        assert b["x"] + b["width"] <= a["x"] + 1 or a["x"] + a["width"] <= b["x"] + 1
    box = art.bounding_box()
    viewport = page.viewport_size
    assert box is not None and viewport is not None
    assert box["x"] >= 0 and box["x"] + box["width"] <= viewport["width"]
    shot(page, "hero-long-name", device, scheme, full=False)


def test_add_form_collapses_on_mobile(
    site: Site, new_context: Ctx, playwright: Playwright
) -> None:
    context = new_context(**device_args(playwright, "iphone13"))
    page = context.new_page()
    login(page, site, "Alice")
    reveal(page)
    add = page.locator("#my-list details.add")
    expect(add).to_have_attribute("open", "")  # empty list: open
    page.locator("#my-list").get_by_label("Titre").fill("Un livre")
    page.get_by_role("button", name="Ajouter à ma liste").click()
    expect(page.locator("#my-list").get_by_role("heading", name="Un livre")).to_be_visible()
    expect(add).not_to_have_attribute("open", "")
    page.get_by_text("+ Ajouter une idée").click()
    expect(add).to_have_attribute("open", "")
    page.get_by_role("button", name="Ajouter à ma liste").click()  # empty title
    expect(page.get_by_text("Le titre est obligatoire.")).to_be_visible()
    expect(add).to_have_attribute("open", "")


def violations(page: Page) -> list[dict[str, Any]]:
    page.wait_for_timeout(900)  # entrance animations would skew contrast measurements
    page.add_script_tag(path=str(AXE))
    result = page.evaluate("axe.run(document, {resultTypes: ['violations']})")
    return [v for v in result["violations"] if v["impact"] in ("serious", "critical")]


def describe(found: list[dict[str, Any]]) -> str:
    return "\n".join(
        f"{v['id']} ({v['impact']}): {[n['target'] for n in v['nodes']][:5]}" for v in found
    )


@pytest.mark.parametrize("scheme", SCHEMES)
def test_accessibility(site: Site, new_context: Ctx, scheme: str) -> None:
    # Our own CSP forbids injecting axe, so only this test bypasses it.
    context = new_context(color_scheme=scheme, bypass_csp=True)
    page = context.new_page()

    page.goto("/login")
    found = violations(page)
    assert not found, "login page:\n" + describe(found)

    page.get_by_label("Ton adresse email").fill("alice@example.com")
    page.get_by_role("button", name="Recevoir mon lien").click()
    expect(page.get_by_role("heading", name="Lien envoyé")).to_be_visible()
    found = violations(page)
    assert not found, "sent page:\n" + describe(found)

    login(page, site, "Alice")
    reveal(page)
    seed_states(site)
    page.reload()
    open_all(page)
    page.locator(".tag--own details.edit > summary").first.click()
    page.wait_for_timeout(700)
    found = violations(page)
    assert not found, "draw page:\n" + describe(found)

    page.goto("/draw/999")
    found = violations(page)
    assert not found, "404 page:\n" + describe(found)


def test_other_draws_page_is_accessible(site: Site, new_context: Ctx) -> None:
    seed_draw(site.db, "Autre", [BOB, CAROL, DAVE], {BOB: {CAROL}, CAROL: {DAVE}, DAVE: {BOB}})
    seed_draw(site.db, "Troisième", [BOB, CAROL], {BOB: {CAROL}, CAROL: {BOB}})
    page = new_context(bypass_csp=True).new_page()
    login(page, site, "Bob")
    expect(page.get_by_role("heading", name="Mes tirages")).to_be_visible()
    found = violations(page)
    assert not found, describe(found)
