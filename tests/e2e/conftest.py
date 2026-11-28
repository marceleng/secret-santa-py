from __future__ import annotations

import logging
import sqlite3
import threading
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path

import pytest
from playwright.sync_api import Browser, BrowserContext, Page, expect
from werkzeug.serving import make_server

from secret_santa import store, wishlist
from secret_santa.web import create_app
from tests.conftest import T0
from tests.webhelpers import (
    ALICE,
    BOB,
    CAROL,
    DAVE,
    Clock,
    FakeSender,
    make_config,
    run_inline,
    seed_draw,
)

logging.getLogger("werkzeug").setLevel(logging.WARNING)
SCREENSHOTS = Path(__file__).parent / "screenshots"
AXE = Path(__file__).parent / "vendor" / "axe.min.js"


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    here = str(Path(__file__).parent)
    for item in items:
        if str(item.path).startswith(here):
            item.add_marker(pytest.mark.e2e)


@dataclass
class Site:
    url: str
    db: Path
    sender: FakeSender
    clock: Clock

    def conn(self) -> sqlite3.Connection:
        return store.connect(str(self.db))

    def person_id(self, name: str) -> int:
        conn = self.conn()
        try:
            person = store.get_person_by_email(conn, f"{name.lower()}@example.com")
            assert person is not None
            return person.id
        finally:
            conn.close()

    def add_item(
        self, owner: str, title: str, note: str | None = None, url: str | None = None
    ) -> int:
        conn = self.conn()
        try:
            data = wishlist.ItemInput(title=title, url=url, note=note)
            return wishlist.add_item(conn, self.person_id(owner), 1, data, T0).id
        finally:
            conn.close()

    def claim(self, claimer: str, item_id: int) -> None:
        conn = self.conn()
        try:
            wishlist.claim(conn, self.person_id(claimer), item_id, T0)
        finally:
            conn.close()

    def delete(self, owner: str, item_id: int) -> None:
        conn = self.conn()
        try:
            wishlist.delete_item(conn, self.person_id(owner), item_id, T0)
        finally:
            conn.close()


@pytest.fixture
def site(tmp_path: Path) -> Iterator[Site]:
    db = tmp_path / "e2e.db"
    # Alice -> Bob -> Carol -> Dave -> Alice
    seed_draw(
        db,
        "Noel",
        [ALICE, BOB, CAROL, DAVE],
        {ALICE: {BOB}, BOB: {CAROL}, CAROL: {DAVE}, DAVE: {ALICE}},
    )
    sender = FakeSender()
    clock = Clock()
    holder: dict[str, str] = {}
    app = create_app(
        make_config(db, base_url="http://127.0.0.1:0"),
        sender=sender,
        clock=clock,
        secret_key="e2e",
        spawn=run_inline,
    )
    server = make_server("127.0.0.1", 0, app, threaded=True)
    url = f"http://127.0.0.1:{server.server_port}"
    holder["url"] = url
    # Links in emails use the configured base URL: point it at the real port.
    app.extensions["santa"] = type(app.extensions["santa"])(
        config=make_config(db, base_url=url), sender=sender, clock=clock, spawn=run_inline
    )
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield Site(url, db, sender, clock)
    finally:
        server.shutdown()
        thread.join(timeout=5)


@pytest.fixture
def new_context(browser: Browser, site: Site) -> Iterator[Callable[..., BrowserContext]]:
    contexts: list[BrowserContext] = []

    def factory(**kwargs: object) -> BrowserContext:
        kwargs.setdefault("base_url", site.url)
        kwargs.setdefault("locale", "fr-FR")
        context = browser.new_context(**kwargs)  # type: ignore[arg-type]
        context.set_default_timeout(8000)
        contexts.append(context)
        return context

    yield factory
    for context in contexts:
        context.close()


def login(page: Page, site: Site, name: str) -> None:
    """Through the real UI: request a link, open the captured link, click the button."""
    email = f"{name.lower()}@example.com"
    site.clock.advance(minutes=2)  # stay clear of the resend throttle
    page.goto("/login")
    page.get_by_label("Ton adresse email").fill(email)
    page.get_by_role("button", name="Recevoir mon lien").click()
    expect(page.get_by_role("heading", name="Lien envoyé")).to_be_visible()
    page.goto(site.sender.last_link(email))
    page.get_by_role("button", name="Me connecter").click()
    expect(page.get_by_role("button", name="Se déconnecter")).to_be_visible()


def reveal(page: Page) -> None:
    button = page.get_by_role("button", name="Touche pour découvrir")
    if button.count():
        button.click()
        expect(button).to_have_count(0)


def open_person(page: Page, name: str):  # type: ignore[no-untyped-def]
    section = page.locator("details.person", has=page.locator(".person__name", has_text=name))
    if not section.locator(".person__body").is_visible():
        section.locator("summary").click()
    expect(section.locator(".person__body")).to_be_visible()
    return section


def card(scope, title: str):  # type: ignore[no-untyped-def]
    return scope.locator("article.tag", has=scope.page.get_by_role("heading", name=title))
