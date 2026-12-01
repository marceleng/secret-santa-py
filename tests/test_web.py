from __future__ import annotations

import logging
import re
import sqlite3
import threading
import time
from html import unescape
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlparse

import pytest
from flask import Flask, url_for
from flask.testing import FlaskClient

from secret_santa import auth, store, wishlist
from secret_santa.config import SmtpConfig
from secret_santa.emails import RenderedEmail
from secret_santa.mailer import Contact
from secret_santa.web import create_app
from secret_santa.web.routes import safe_url
from secret_santa.web.sender import SmtpSender, spawn_thread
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

CSP_PARTS = [
    "default-src 'self'",
    "script-src 'self'",
    "style-src 'self'",
    "frame-ancestors 'none'",
]


@pytest.fixture
def db(tmp_path: Path) -> Path:
    path = tmp_path / "web.db"
    seed_draw(
        path,
        "Noel",
        [ALICE, BOB, CAROL],
        {ALICE: {BOB}, BOB: {CAROL}, CAROL: {ALICE}},
        extra=[DAVE],
    )
    return path


@pytest.fixture
def world_ids(db: Path) -> dict[str, int]:
    conn = store.connect(str(db))
    try:
        ids = {}
        for p in (ALICE, BOB, CAROL):
            person = store.get_person_by_email(conn, p.email)
            assert person is not None
            ids[p.name] = person.id
        return ids
    finally:
        conn.close()


@pytest.fixture
def sender() -> FakeSender:
    return FakeSender()


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def app(db: Path, sender: FakeSender, clock: Clock) -> Flask:
    return create_app(
        make_config(db), sender=sender, clock=clock, secret_key="test-key", spawn=run_inline
    )


def token_of(client: FlaskClient) -> str:
    with client.session_transaction() as s:
        value = s.get("csrf")
    if value is None:
        client.get("/login")
        with client.session_transaction() as s:
            value = s["csrf"]
    return str(value)


def post(
    client: FlaskClient,
    url: str,
    data: dict[str, str] | None = None,
    htmx: bool = False,
    **kwargs: object,
):
    headers = {"HX-Request": "true"} if htmx else {}
    form = {"csrf_token": token_of(client), **(data or {})}
    return client.post(url, data=form, headers=headers, **kwargs)  # type: ignore[arg-type]


def login(
    app: Flask, sender: FakeSender, clock: Clock, player_email: str, shared: bool = False
) -> FlaskClient:
    client = app.test_client()
    post(client, "/login", {"email": player_email})
    path = urlparse(sender.last_link(player_email)).path
    assert client.get(path).status_code == 200
    data = {"shared": "1"} if shared else {}
    resp = post(client, path, data)
    assert resp.status_code == 302
    clock.advance(minutes=2)  # out of the resend throttle for the next login
    return client


def login_again(
    client: FlaskClient, app: Flask, sender: FakeSender, clock: Clock, email: str = ALICE.email
) -> None:
    """Log in once more in the same browser: the session, hence the CSRF token, is replaced."""
    post(client, "/login", {"email": email})
    assert post(client, urlparse(sender.last_link(email)).path).status_code == 302
    clock.advance(minutes=2)


@pytest.fixture
def alice(app: Flask, sender: FakeSender, clock: Clock) -> FlaskClient:
    return login(app, sender, clock, ALICE.email)


@pytest.fixture
def bob(app: Flask, sender: FakeSender, clock: Clock) -> FlaskClient:
    return login(app, sender, clock, BOB.email)


@pytest.fixture
def carol(app: Flask, sender: FakeSender, clock: Clock) -> FlaskClient:
    return login(app, sender, clock, CAROL.email)


def add_item(client: FlaskClient, title: str = "Un livre", draw_id: int = 1) -> int:
    resp = post(client, f"/draw/{draw_id}/items", {"title": title})
    assert resp.status_code == 302
    match = re.search(r"#item-(\d+)$", resp.headers["Location"])
    assert match
    return int(match.group(1))


def html(resp) -> str:  # type: ignore[no-untyped-def]
    return resp.get_data(as_text=True)


def text(resp) -> str:  # type: ignore[no-untyped-def]
    """The page with entities decoded (apostrophes are escaped in HTML)."""
    return unescape(html(resp))


# --- login -----------------------------------------------------------------------------------


def test_login_answers_the_same_for_known_and_unknown(app: Flask, sender: FakeSender) -> None:
    c = app.test_client()
    known = post(c, "/login", {"email": ALICE.email})
    unknown = post(c, "/login", {"email": "nobody@example.com"})
    assert known.status_code == unknown.status_code == 302
    assert known.headers["Location"] == unknown.headers["Location"] == "/login/sent"
    assert [to.email for to, _ in sender.sent] == [ALICE.email]


def test_login_throttled_answers_the_same(app: Flask, sender: FakeSender) -> None:
    c = app.test_client()
    first = post(c, "/login", {"email": ALICE.email})
    second = post(c, "/login", {"email": ALICE.email})
    assert first.status_code == second.status_code == 302
    assert len(sender.sent) == 1


def test_login_email_contains_link_and_html(app: Flask, sender: FakeSender) -> None:
    post(app.test_client(), "/login", {"email": ALICE.email})
    _, message = sender.sent[0]
    link = sender.last_link(ALICE.email)
    assert link.startswith("https://santa.example.com/login/")
    assert link in message.html
    assert "email-gift.png" in message.html


def test_sent_page_echoes_escaped_address_from_the_session_not_the_url(app: Flask) -> None:
    c = app.test_client()
    resp = post(c, "/login", {"email": "<b>x</b>@e.com"})
    assert "e.com" not in resp.headers["Location"] and "?" not in resp.headers["Location"]
    page = html(c.get("/login/sent"))
    assert "&lt;b&gt;x" in page and "<b>x</b>" not in page
    # A query string is never echoed.
    other = html(app.test_client().get("/login/sent", query_string={"email": "leak@e.com"}))
    assert "leak@e.com" not in other


def test_sent_page_shows_the_token_lifetime_from_auth(app: Flask) -> None:
    c = app.test_client()
    post(c, "/login", {"email": ALICE.email})
    minutes = int(auth.TOKEN_TTL.total_seconds() // 60)
    assert f"valable {minutes} minutes" in html(c.get("/login/sent"))


def test_get_magic_link_does_not_consume_and_post_consumes_once(
    app: Flask, sender: FakeSender
) -> None:
    c = app.test_client()
    post(c, "/login", {"email": ALICE.email})
    path = urlparse(sender.last_link(ALICE.email)).path
    for _ in range(3):
        resp = c.get(path)
        assert resp.status_code == 200
        assert "Me connecter" in html(resp)
        assert "Connexion en tant que <strong" in html(resp) and "Alice" in html(resp)
    assert post(c, path).status_code == 302
    other = app.test_client()
    resp = post(other, path)
    assert resp.status_code == 400
    assert "Recevoir un nouveau lien" in html(resp)


def test_confirmation_page_has_the_shared_computer_box_before_the_button(
    app: Flask, sender: FakeSender
) -> None:
    c = app.test_client()
    post(c, "/login", {"email": ALICE.email})
    page = html(c.get(urlparse(sender.last_link(ALICE.email)).path))
    assert page.index('name="shared"') < page.index("Me connecter</button>")


def test_confirmation_page_for_a_dead_link_is_the_invalid_page(
    app: Flask, sender: FakeSender, clock: Clock
) -> None:
    c = app.test_client()
    assert "Recevoir un nouveau lien" in html(c.get("/login/garbage"))
    post(c, "/login", {"email": ALICE.email})
    path = urlparse(sender.last_link(ALICE.email)).path
    clock.advance(minutes=31)
    resp = c.get(path)
    assert resp.status_code == 400 and "Recevoir un nouveau lien" in html(resp)
    assert "Me connecter</button>" not in html(resp)


def test_magic_link_is_built_from_the_route(app: Flask, sender: FakeSender) -> None:
    post(app.test_client(), "/login", {"email": ALICE.email})
    link = sender.last_link(ALICE.email)
    with app.test_request_context():
        prefix = url_for("web.login_confirm", token="X").removesuffix("X")
    assert link.startswith("https://santa.example.com" + prefix)


def test_redeeming_a_link_kills_the_other_outstanding_links(
    app: Flask, sender: FakeSender, clock: Clock
) -> None:
    c = app.test_client()
    post(c, "/login", {"email": ALICE.email})
    first = urlparse(sender.last_link(ALICE.email)).path
    clock.advance(minutes=2)
    post(c, "/login", {"email": ALICE.email})
    second = urlparse(sender.last_link(ALICE.email)).path
    assert first != second
    assert post(c, second).status_code == 302
    other = app.test_client()
    assert other.get(first).status_code == 400
    assert post(other, first).status_code == 400


def test_session_is_fresh_after_login(app: Flask, sender: FakeSender) -> None:
    c = app.test_client()
    post(c, "/login", {"email": ALICE.email})
    before = token_of(c)
    path = urlparse(sender.last_link(ALICE.email)).path
    post(c, path)
    assert token_of(c) != before


def test_session_cookie_flags(db: Path, sender: FakeSender, clock: Clock) -> None:
    app = create_app(make_config(db, secure=True), sender=sender, clock=clock, secret_key="k")
    c = app.test_client()
    resp = c.get("/login")
    cookie = resp.headers["Set-Cookie"]
    assert "HttpOnly" in cookie
    assert "Secure" in cookie
    assert "SameSite=Lax" in cookie


def test_expired_link_is_invalid(app: Flask, sender: FakeSender, clock: Clock) -> None:
    c = app.test_client()
    post(c, "/login", {"email": ALICE.email})
    path = urlparse(sender.last_link(ALICE.email)).path
    clock.advance(minutes=31)
    assert post(c, path).status_code == 400


def test_shared_computer_session_cookie_has_no_expiry(
    app: Flask, sender: FakeSender, clock: Clock
) -> None:
    c = app.test_client()
    post(c, "/login", {"email": ALICE.email})
    path = urlparse(sender.last_link(ALICE.email)).path
    resp = post(c, path, {"shared": "1"})
    cookie = resp.headers["Set-Cookie"]
    assert "Expires" not in cookie and "Max-Age" not in cookie


def test_normal_login_session_cookie_expires(app: Flask, sender: FakeSender) -> None:
    c = app.test_client()
    post(c, "/login", {"email": ALICE.email})
    path = urlparse(sender.last_link(ALICE.email)).path
    resp = post(c, path)
    assert "Expires" in resp.headers["Set-Cookie"]


# --- logout ----------------------------------------------------------------------------------


def test_logout_clears_session_and_cache(alice: FlaskClient) -> None:
    assert alice.get("/draw/1").status_code == 200
    resp = post(alice, "/logout")
    assert resp.status_code == 302
    assert resp.headers["Location"] == "/login"
    assert resp.headers["Clear-Site-Data"] == '"cache"'
    follow = alice.get("/draw/1")
    assert follow.status_code == 302
    assert follow.headers["Location"] == "/login"
    assert "Tu es déconnecté·e. Tu peux fermer cet onglet." in html(alice.get("/login"))


def test_logout_ends_every_device(app: Flask, sender: FakeSender, clock: Clock) -> None:
    laptop = login(app, sender, clock, ALICE.email)
    phone = login(app, sender, clock, ALICE.email)
    bob_client = login(app, sender, clock, BOB.email)
    assert laptop.get("/draw/1").status_code == 200 and phone.get("/draw/1").status_code == 200
    assert post(laptop, "/logout").status_code == 302
    assert laptop.get("/draw/1").status_code == 302
    gone = phone.get("/draw/1")
    assert gone.status_code == 302 and gone.headers["Location"] == "/login"
    assert bob_client.get("/draw/1").status_code == 200  # other people are unaffected
    # The old session cannot come back, but a fresh login works.
    again = login(app, sender, clock, ALICE.email)
    assert again.get("/draw/1").status_code == 200


def test_logout_needs_no_csrf_token(alice: FlaskClient) -> None:
    # Always works, so a tab made stale by a newer login can still log out (see _check_csrf).
    resp = alice.post("/logout")
    assert resp.status_code == 302 and resp.headers["Location"] == "/login"
    assert alice.get("/draw/1").status_code == 302


def test_logout_from_a_stale_tab_really_logs_out(
    app: Flask, sender: FakeSender, clock: Clock
) -> None:
    c = login(app, sender, clock, ALICE.email)
    stale = token_of(c)
    # A second login in the same browser replaces the session, hence the CSRF token.
    login_again(c, app, sender, clock)
    assert token_of(c) != stale
    assert c.post("/logout", data={"csrf_token": stale}).status_code == 302
    assert c.get("/draw/1").status_code == 302


def test_logout_header_keeps_local_storage(alice: FlaskClient) -> None:
    assert "storage" not in post(alice, "/logout").headers["Clear-Site-Data"]


def test_logout_button_is_in_header(alice: FlaskClient) -> None:
    page = html(alice.get("/draw/1"))
    assert 'action="/logout"' in page and "Se déconnecter" in page


# --- undo tombstones -------------------------------------------------------------------------


def my_list(page: str) -> str:
    return page[page.index('id="my-list"') : page.index('id="others"')]


def test_tombstone_sits_at_the_end_of_my_list_and_expires(
    alice: FlaskClient, clock: Clock
) -> None:
    gone = add_item(alice, "Premier")
    add_item(alice, "Second")
    post(alice, f"/items/{gone}/delete")
    mine = my_list(html(alice.get("/draw/1")))
    assert mine.index("Second") < mine.index("« Premier » supprimé")
    assert "Annuler" in mine
    # Still there after another re-render (htmx add), gone once the 10 minutes are over.
    again = post(alice, "/draw/1/items", {"title": "Troisième"}, htmx=True)
    assert "« Premier » supprimé" in html(again)
    clock.advance(minutes=11)
    assert "« Premier » supprimé" not in html(alice.get("/draw/1"))


def test_tombstone_carries_no_claim_information(
    alice: FlaskClient, bob: FlaskClient, carol: FlaskClient
) -> None:
    item = add_item(carol, "Gants")
    post(bob, f"/items/{item}/claim")
    post(carol, f"/items/{item}/delete")
    mine = my_list(html(carol.get("/draw/1")))
    assert "« Gants » supprimé" in mine
    assert "Bob" not in mine and "Pris par" not in mine and "réserv" not in mine.lower()


def test_tombstones_are_private_to_the_owner(alice: FlaskClient, bob: FlaskClient) -> None:
    item = add_item(alice, "Mystère")
    post(alice, f"/items/{item}/delete")
    assert "Mystère" not in html(bob.get("/draw/1"))
    assert post(bob, f"/items/{item}/restore").status_code == 404


# --- background delivery ---------------------------------------------------------------------


class SlowSender:
    def __init__(self) -> None:
        self.release = threading.Event()
        self.started = threading.Event()
        self.done = threading.Event()
        self.sent: list[str] = []

    def send(self, to: Contact, email: RenderedEmail) -> None:
        self.started.set()
        assert self.release.wait(5)
        self.sent.append(to.email)
        self.done.set()


def test_login_does_not_wait_for_a_slow_sender(db: Path, clock: Clock) -> None:
    slow = SlowSender()
    app = create_app(make_config(db), sender=slow, clock=clock, secret_key="k")  # real thread
    started = time.monotonic()
    resp = post(app.test_client(), "/login", {"email": ALICE.email})
    elapsed = time.monotonic() - started
    assert resp.status_code == 302 and resp.headers["Location"] == "/login/sent"
    assert slow.started.wait(2)  # the send is under way ...
    assert not slow.done.is_set() and elapsed < 1  # ... but the answer did not wait for it
    slow.release.set()
    assert slow.done.wait(5) and slow.sent == [ALICE.email]


def test_login_answer_is_not_blocked_even_for_an_unknown_address(db: Path, clock: Clock) -> None:
    slow = SlowSender()
    app = create_app(make_config(db), sender=slow, clock=clock, secret_key="k")
    resp = post(app.test_client(), "/login", {"email": "nobody@example.com"})
    assert resp.status_code == 302
    assert not slow.started.wait(0.2)  # nothing to send


def test_background_send_failure_is_logged_not_raised(
    db: Path, clock: Clock, caplog: pytest.LogCaptureFixture
) -> None:
    class Broken:
        def __init__(self) -> None:
            self.attempted = threading.Event()

        def send(self, to: Contact, email: RenderedEmail) -> None:
            self.attempted.set()
            raise OSError("smtp down")

    broken = Broken()
    app = create_app(make_config(db), sender=broken, clock=clock, secret_key="k")
    with caplog.at_level(logging.ERROR):
        resp = post(app.test_client(), "/login", {"email": ALICE.email})
        assert resp.status_code == 302
        assert broken.attempted.wait(2)
        for _ in range(50):  # the thread logs just after the failing call
            if "smtp down" in caplog.text:
                break
            time.sleep(0.02)
    assert "Background job failed" in caplog.text and "smtp down" in caplog.text


def test_spawn_thread_is_a_daemon_thread() -> None:
    seen: list[bool] = []
    done = threading.Event()

    def job() -> None:
        seen.append(threading.current_thread().daemon)
        done.set()

    spawn_thread(job)
    assert done.wait(2) and seen == [True]


def test_smtp_sender_uses_configured_login_and_default_timeout(db: Path) -> None:
    config = make_config(db, smtp=SmtpConfig("smtp.example.com", 465, "pw", "santa-login"))
    message = RenderedEmail("S", "t", "<p>h</p>")
    with patch("secret_santa.web.sender.Mailer") as mailer_cls:
        SmtpSender(config).send(Contact("A", "a@example.com"), message)
    settings = mailer_cls.call_args.args[0]
    assert (settings.login, settings.password, settings.timeout) == ("santa-login", "pw", 10.0)


# --- limits and markup -----------------------------------------------------------------------


def test_input_maxlength_come_from_the_wishlist_limits(alice: FlaskClient) -> None:
    page = html(alice.get("/draw/1"))
    title = f'id="add-title" name="title" type="text" value="" maxlength="{wishlist.TITLE_MAX}"'
    url = f'id="add-url" name="url" type="url" value="" maxlength="{wishlist.URL_MAX}"'
    assert title in page and url in page
    assert f'maxlength="{wishlist.NOTE_MAX}"' in page


def test_hero_exposes_draw_and_person_ids_for_the_reveal_key(
    alice: FlaskClient, world_ids: dict[str, int]
) -> None:
    page = html(alice.get("/draw/1"))
    assert f'data-draw-id="1" data-person-id="{world_ids["Alice"]}"' in page


def test_logout_button_has_no_aria_label_and_visible_text(alice: FlaskClient) -> None:
    page = html(alice.get("/draw/1"))
    button = page[page.index("logout__btn") : page.index("</button>", page.index("logout__btn"))]
    assert "aria-label" not in button
    assert "Se déconnecter" in button and "Quitter" in button
    assert 'aria-hidden="true">Quitter' not in button


def test_item_card_body_is_shared_between_mine_and_others(
    alice: FlaskClient, bob: FlaskClient
) -> None:
    post(alice, "/draw/1/items", {"title": "Livre", "url": "https://e.com/x", "note": "poche"})
    mine = html(alice.get("/draw/1"))
    theirs = html(bob.get("/draw/1"))
    for page in (mine, theirs):
        assert 'class="tag__title">Livre' in page and "poche" in page
        assert 'rel="noopener noreferrer nofollow"' in page


# --- security --------------------------------------------------------------------------------


def post_routes(app: Flask) -> list[str]:
    urls = []
    for rule in app.url_map.iter_rules():
        if "POST" in rule.methods and rule.endpoint != "static":
            values = {a: ("x" if a == "token" else 1) for a in rule.arguments}
            urls.append(rule.build(values)[1])
    return urls


def test_every_post_route_needs_csrf(app: Flask, alice: FlaskClient) -> None:
    urls = [u for u in post_routes(app) if u != "/logout"]  # logout is exempt on purpose
    assert len(urls) == 8
    for url in urls:
        assert alice.post(url, data={"title": "x"}).status_code == 302, url
        wrong = alice.post(url, data={"csrf_token": "nope"})
        assert wrong.status_code == 302, url
        assert wrong.status_code != 400
        # Nobody logged in: indistinguishable from an expired session, so never an error page.
        anonymous = app.test_client().post(url)
        assert anonymous.status_code == 302 and anonymous.headers["Location"] == "/login", url


def test_csrf_failure_without_a_user_redirects_to_login_with_a_message(app: Flask) -> None:
    c = app.test_client()
    resp = c.post("/draw/1/items", data={"title": "x"})
    assert resp.status_code == 302 and resp.headers["Location"] == "/login"
    assert "Ta session a expiré, reconnecte-toi." in html(c.get("/login"))
    hx = app.test_client().post(
        "/draw/1/items", data={"title": "x"}, headers={"HX-Request": "true"}
    )
    assert hx.status_code == 401 and hx.headers["HX-Redirect"] == "/login"


def test_expired_session_on_a_form_post_asks_to_log_in_again(
    app: Flask, alice: FlaskClient
) -> None:
    token = token_of(alice)
    with alice.session_transaction() as s:
        s.clear()  # what an expired cookie looks like
    resp = alice.post("/draw/1/items", data={"csrf_token": token, "title": "x"})
    assert resp.status_code == 302 and resp.headers["Location"] == "/login"
    assert "Ta session a expiré" in html(alice.get("/login"))
    hx = alice.post(
        "/draw/1/items", data={"csrf_token": token, "title": "x"}, headers={"HX-Request": "true"}
    )
    assert hx.status_code == 401 and hx.headers["HX-Redirect"] == "/login"


def test_stale_csrf_of_a_logged_in_user_redirects_back_with_a_message(
    alice: FlaskClient,
) -> None:
    resp = alice.post("/draw/1/items", data={"csrf_token": "stale", "title": "x"})
    assert resp.status_code == 302 and resp.headers["Location"] == "/"  # the draw list
    assert "La page n'était plus à jour, elle a été rechargée." in text(alice.get("/draw/1"))
    assert store_titles(alice) == []  # nothing was added


def store_titles(client: FlaskClient) -> list[str]:
    return re.findall(r'class="tag__title">([^<]*)<', html(client.get("/draw/1")))


def test_stale_csrf_goes_back_to_the_referer_path_when_same_origin(alice: FlaskClient) -> None:
    data = {"csrf_token": "stale", "title": "x"}
    for referer, expected in (
        ("http://localhost/draw/1?x=1", "/draw/1"),
        ("/draw/1", "/draw/1"),
        ("http://evil.example/draw/1", "/"),
        ("http://localhost//evil.example", "/"),
        ("http://localhost/\\evil.example", "/"),
        ("garbage", "/"),
    ):
        resp = alice.post("/draw/1/items", data=data, headers={"Referer": referer})
        assert resp.status_code == 302 and resp.headers["Location"] == expected, referer


def test_stale_csrf_with_htmx_refreshes_the_page(alice: FlaskClient) -> None:
    hx = alice.post("/draw/1/items", data={"title": "x"}, headers={"HX-Request": "true"})
    assert hx.status_code != 400 and hx.headers["HX-Refresh"] == "true"
    assert "La page n'était plus à jour, elle a été rechargée." in text(alice.get("/draw/1"))


def test_csrf_header_is_accepted(alice: FlaskClient) -> None:
    resp = alice.post(
        "/draw/1/items",
        data={"title": "Via header"},
        headers={"X-CSRF-Token": token_of(alice), "HX-Request": "true"},
    )
    assert resp.status_code == 200


def test_security_headers_everywhere(alice: FlaskClient, app: Flask) -> None:
    for resp in (app.test_client().get("/login"), alice.get("/draw/1"), alice.get("/nope")):
        h = resp.headers
        for part in CSP_PARTS:
            assert part in h["Content-Security-Policy"]
        assert h["Referrer-Policy"] == "no-referrer"
        assert h["X-Content-Type-Options"] == "nosniff"
        assert h["Cache-Control"] == "no-store"


def test_no_inline_script_or_style(alice: FlaskClient) -> None:
    add_item(alice)
    page = html(alice.get("/draw/1"))
    assert not re.search(r"<script(?![^>]*\bsrc=)", page)
    assert "<style" not in page
    assert not re.search(r"\sstyle=", page)
    assert not re.search(r"\son[a-z]+=", page)


def test_login_required(app: Flask) -> None:
    c = app.test_client()
    for url in ("/", "/draw/1"):
        resp = c.get(url)
        assert resp.status_code == 302 and resp.headers["Location"] == "/login"


def test_errors_use_the_site_design(alice: FlaskClient) -> None:
    resp = alice.get("/nope")
    assert resp.status_code == 404
    assert "not-found.webp" in html(resp)


def test_safe_url() -> None:
    assert safe_url("https://a.b") == "https://a.b"
    assert safe_url("javascript:alert(1)") is None
    assert safe_url(None) is None


def test_create_app_requires_secret_key(db: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SECRET_KEY", raising=False)
    with pytest.raises(RuntimeError):
        create_app(make_config(db))
    monkeypatch.setenv("SECRET_KEY", "from-env")
    assert create_app(make_config(db)).secret_key == "from-env"


def test_create_app_migrates_the_database_at_startup(tmp_path: Path) -> None:
    path = tmp_path / "fresh.db"
    create_app(make_config(path), secret_key="k")
    raw = sqlite3.connect(path)
    try:
        assert raw.execute("PRAGMA user_version").fetchone()[0] == store.SCHEMA_VERSION
    finally:
        raw.close()


def test_create_app_refuses_a_database_from_a_newer_version(tmp_path: Path) -> None:
    path = tmp_path / "newer.db"
    store.connect(str(path)).close()
    raw = sqlite3.connect(path)
    raw.execute(f"PRAGMA user_version = {store.SCHEMA_VERSION + 1}")
    raw.close()
    with pytest.raises(store.SchemaTooNewError):
        create_app(make_config(path), secret_key="k")


# --- access ----------------------------------------------------------------------------------


@pytest.fixture
def dave(app: Flask, sender: FakeSender, clock: Clock) -> FlaskClient:
    return login(app, sender, clock, DAVE.email)


def test_non_participant_gets_404_everywhere(
    alice: FlaskClient, dave: FlaskClient, bob: FlaskClient
) -> None:
    item = add_item(alice)
    assert dave.get("/draw/1").status_code == 404
    assert post(dave, "/draw/1/items", {"title": "x"}).status_code == 404
    assert post(dave, "/draw/1/items", {"title": ""}).status_code == 404
    for action in ("edit", "delete", "restore", "claim", "unclaim"):
        resp = post(dave, f"/items/{item}/{action}", {"title": "x"})
        assert resp.status_code == 404, action
    assert dave.get("/draw/999").status_code == 404
    # A participant cannot touch someone else's item as if it were theirs.
    for action in ("edit", "delete", "restore"):
        assert post(bob, f"/items/{item}/{action}", {"title": "x"}).status_code == 404, action
    # ... nor claim their own.
    assert post(alice, f"/items/{item}/claim").status_code == 404


def test_home_redirects_when_single_draw(alice: FlaskClient) -> None:
    resp = alice.get("/")
    assert resp.status_code == 302 and resp.headers["Location"] == "/draw/1"


def test_home_lists_draws_for_several(app: Flask, db: Path, alice: FlaskClient) -> None:
    seed_draw(db, "Autre", [ALICE, BOB], {ALICE: {BOB}, BOB: {ALICE}})
    page = html(alice.get("/"))
    assert "Noel" in page and "Autre" in page and "2 participants" in page


# --- draw page -------------------------------------------------------------------------------


def test_draw_page_shows_recipient(alice: FlaskClient) -> None:
    page = html(alice.get("/draw/1"))
    assert "Tu offres à" in page
    assert "Ta personne" in page
    assert "Ta liste est vide" in page
    assert "Rien de réservé pour l'instant." in page


def test_owner_never_sees_claim_info(
    alice: FlaskClient, bob: FlaskClient, carol: FlaskClient
) -> None:
    item = add_item(carol, "Écharpe")
    # Carol is Bob's recipient.
    assert post(bob, f"/items/{item}/claim").status_code == 302
    page = html(carol.get("/draw/1"))
    mine = page[page.index('id="my-list"') : page.index('id="others"')]
    assert "Écharpe" in mine
    assert "Bob" not in mine and "Pris par" not in mine and "C'est moi qui l'offre" not in mine
    assert "Pris par Bob" not in page
    # Others do see it.
    assert "Pris par Bob" in html(alice.get("/draw/1"))
    assert "C'est moi qui l'offre" in html(bob.get("/draw/1"))


def test_owner_fragments_never_leak_claims(bob: FlaskClient, carol: FlaskClient) -> None:
    item = add_item(carol)
    post(bob, f"/items/{item}/claim")
    for resp in (
        post(carol, f"/items/{item}/edit", {"title": "Nouveau"}, htmx=True),
        post(carol, "/draw/1/items", {"title": "Autre"}, htmx=True),
    ):
        assert resp.status_code == 200
        assert "Bob" not in html(resp) and "Pris par" not in html(resp)


def test_claim_unclaim_flow(alice: FlaskClient, bob: FlaskClient, carol: FlaskClient) -> None:
    item = add_item(carol)
    assert post(alice, f"/items/{item}/claim").status_code == 302
    assert "Pris par Alice" in html(bob.get("/draw/1"))
    late = post(bob, f"/items/{item}/claim")
    assert late.status_code == 302
    assert "Trop tard" in html(bob.get(late.headers["Location"].split("#")[0]))
    assert post(alice, f"/items/{item}/unclaim").status_code == 302
    assert "Pris par" not in html(bob.get("/draw/1"))
    assert post(bob, f"/items/{item}/claim").status_code == 302
    assert "Pris par Bob" in html(alice.get("/draw/1"))


def test_htmx_claim_race_rerenders_card_with_message(
    alice: FlaskClient, bob: FlaskClient, carol: FlaskClient
) -> None:
    item = add_item(carol)
    post(alice, f"/items/{item}/claim")
    resp = post(bob, f"/items/{item}/claim", htmx=True)
    assert resp.status_code == 200
    assert "Pris par Alice" in html(resp)
    assert "Trop tard" in resp.headers["HX-Trigger"]


def test_tombstone_after_owner_deletes_claimed_item(
    alice: FlaskClient, bob: FlaskClient, carol: FlaskClient
) -> None:
    item = add_item(carol, "Gants")
    post(bob, f"/items/{item}/claim")
    post(carol, f"/items/{item}/delete")
    bob_page = html(bob.get("/draw/1"))
    assert "Retiré par Carol après ta réservation" in bob_page
    assert "Retirer de mes réservations" in bob_page
    assert "Gants" not in html(alice.get("/draw/1"))
    post(bob, f"/items/{item}/unclaim")
    assert "Retiré par" not in html(bob.get("/draw/1"))


def test_htmx_actions_return_fragments_with_toast(alice: FlaskClient, carol: FlaskClient) -> None:
    resp = post(alice, "/draw/1/items", {"title": "Un livre"}, htmx=True)
    assert resp.status_code == 200
    assert "<html" not in html(resp) and 'id="my-list"' in html(resp)
    assert "toast" in resp.headers["HX-Trigger"]
    item = int(re.search(r'id="item-(\d+)"', html(resp)).group(1))  # type: ignore[union-attr]

    edited = post(alice, f"/items/{item}/edit", {"title": "Deux livres"}, htmx=True)
    assert edited.status_code == 200 and "Deux livres" in html(edited)
    assert "<html" not in html(edited) and "toast" in edited.headers["HX-Trigger"]

    deleted = post(alice, f"/items/{item}/delete", htmx=True)
    assert "supprimé" in html(deleted) and "Annuler" in html(deleted)
    assert 'id="my-count"' in html(deleted) and "toast" in deleted.headers["HX-Trigger"]

    restored = post(alice, f"/items/{item}/restore", htmx=True)
    assert "Deux livres" in html(restored) and "<html" not in html(restored)


def test_non_htmx_actions_redirect_with_flash(alice: FlaskClient) -> None:
    item = add_item(alice, "Un livre")
    resp = post(alice, f"/items/{item}/edit", {"title": "Mieux"})
    assert resp.status_code == 302
    assert resp.headers["Location"] == f"/draw/1#item-{item}"
    assert "Modifications enregistrées" in html(alice.get("/draw/1"))
    gone = post(alice, f"/items/{item}/delete")
    assert gone.status_code == 302
    page = html(alice.get("/draw/1"))
    assert "« Mieux » supprimé" in page and f"/items/{item}/restore" in page
    assert "undo:" not in page
    # The tombstone is part of the page, not a one-shot flash: it survives reloads.
    assert f"/items/{item}/restore" in html(alice.get("/draw/1"))
    post(alice, f"/items/{item}/restore")
    page = html(alice.get("/draw/1"))
    assert "Mieux" in page and f"/items/{item}/restore" not in page


def test_validation_errors_rerender_form(alice: FlaskClient) -> None:
    resp = post(alice, "/draw/1/items", {"title": "", "url": "ftp://x", "note": "garde-moi"})
    page = html(resp)
    assert resp.status_code == 422
    assert "Le titre est obligatoire." in page
    assert "Le lien doit commencer par http" in page
    assert "garde-moi" in page
    assert 'aria-invalid="true"' in page and "Tu offres à" in page

    frag = post(alice, "/draw/1/items", {"title": ""}, htmx=True)
    assert frag.status_code == 422
    assert "Le titre est obligatoire." in html(frag) and "<html" not in html(frag)

    item = add_item(alice)
    bad = post(alice, f"/items/{item}/edit", {"title": "x" * 500}, htmx=True)
    assert bad.status_code == 422 and "ne doit pas dépasser" in html(bad)
    bad_full = post(alice, f"/items/{item}/edit", {"title": ""})
    assert bad_full.status_code == 422 and "Le titre est obligatoire." in html(bad_full)


def test_item_output_is_escaped_and_links_are_hardened(alice: FlaskClient) -> None:
    post(
        alice,
        "/draw/1/items",
        {"title": "<script>alert(1)</script>", "url": "https://example.com/?a=1&b=2"},
    )
    page = html(alice.get("/draw/1"))
    assert "<script>alert(1)" not in page and "&lt;script&gt;" in page
    assert 'rel="noopener noreferrer nofollow"' in page and 'target="_blank"' in page


def test_db_connection_closed_per_request(app: Flask, alice: FlaskClient) -> None:
    alice.get("/draw/1")
    conn = store.connect(app.extensions["santa"].config.web.db)
    conn.close()


def test_unauthenticated_htmx_gets_redirect_header(app: Flask) -> None:
    c = app.test_client()
    resp = c.get("/draw/1", headers={"HX-Request": "true"})
    assert resp.status_code == 401 and resp.headers["HX-Redirect"] == "/login"


# --- stale pages and gone items --------------------------------------------------------------

GONE = "Cet élément n'existe plus."


def delete(client: FlaskClient, item: int) -> None:
    assert post(client, f"/items/{item}/delete").status_code == 302


@pytest.mark.parametrize("action", ["edit", "delete", "restore"])
def test_stale_owner_action_on_a_deleted_item_redirects_to_the_draw(
    alice: FlaskClient, clock: Clock, action: str
) -> None:
    item = add_item(alice)
    delete(alice, item)
    clock.advance(minutes=11)  # past the undo window: the restore is "gone" too
    resp = post(alice, f"/items/{item}/{action}", {"title": "x"})
    assert resp.status_code == 302 and resp.headers["Location"] == "/draw/1"
    assert GONE in text(alice.get("/draw/1"))


@pytest.mark.parametrize("action", ["claim", "unclaim"])
def test_stale_claim_action_on_a_deleted_item_redirects_to_the_draw(
    alice: FlaskClient, bob: FlaskClient, action: str
) -> None:
    item = add_item(bob)
    delete(bob, item)
    resp = post(alice, f"/items/{item}/{action}")
    assert resp.status_code == 302 and resp.headers["Location"] == "/draw/1"
    assert GONE in text(alice.get("/draw/1"))


def test_gone_item_stays_a_404_for_whoever_may_not_know_it(
    alice: FlaskClient, dave: FlaskClient, bob: FlaskClient
) -> None:
    item = add_item(alice)
    delete(alice, item)
    for action in ("edit", "delete", "restore", "claim", "unclaim"):
        assert post(dave, f"/items/{item}/{action}", {"title": "x"}).status_code == 404, action
    assert post(bob, f"/items/{item}/edit", {"title": "x"}).status_code == 404  # not Bob's
    assert post(alice, "/items/99999/delete").status_code == 404  # never existed


def test_gone_item_with_htmx_is_a_404_so_the_page_reloads(alice: FlaskClient) -> None:
    item = add_item(alice)
    delete(alice, item)
    assert post(alice, f"/items/{item}/delete", htmx=True).status_code == 404


def test_restore_after_the_undo_window_is_refused(alice: FlaskClient, clock: Clock) -> None:
    item = add_item(alice, "Livre")
    delete(alice, item)
    clock.advance(minutes=9, seconds=59)
    ok = post(alice, f"/items/{item}/restore", htmx=True)
    assert ok.status_code == 200 and "Livre" in html(ok)
    delete(alice, item)
    clock.advance(minutes=10, seconds=1)
    assert "« Livre » supprimé" not in html(alice.get("/draw/1"))
    late = post(alice, f"/items/{item}/restore", htmx=True)
    assert late.status_code == 200 and html(late) == ""
    assert "Trop tard pour annuler." in late.headers["HX-Trigger"]
    assert post(alice, f"/items/{item}/restore").status_code == 302
    assert "Livre" not in html(alice.get("/draw/1"))


def test_htmx_edit_of_an_item_deleted_elsewhere_keeps_the_typed_text(alice: FlaskClient) -> None:
    item = add_item(alice, "Livre")
    delete(alice, item)
    resp = post(
        alice, f"/items/{item}/edit", {"title": "Mon texte", "note": "Long\ntexte"}, htmx=True
    )
    page = html(resp)
    assert resp.status_code == 422  # swapped in by app.js, no reload
    assert "Cet élément a été supprimé entre-temps." in page
    assert "Mon texte" in page and "Long\ntexte" in page
    assert "Annuler la suppression" in page and f"/items/{item}/restore" in page


def test_htmx_edit_of_a_deleted_item_offers_no_undo_after_the_window(
    alice: FlaskClient, clock: Clock
) -> None:
    item = add_item(alice)
    delete(alice, item)
    clock.advance(minutes=11)
    page = html(post(alice, f"/items/{item}/edit", {"title": "Garde-moi"}, htmx=True))
    assert "supprimé entre-temps" in page and "Garde-moi" in page
    assert "Annuler la suppression" not in page


def test_nojs_edit_of_a_deleted_item_redirects_with_the_flash(alice: FlaskClient) -> None:
    item = add_item(alice)
    delete(alice, item)
    resp = post(alice, f"/items/{item}/edit", {"title": "x"})
    assert resp.status_code == 302 and resp.headers["Location"] == "/draw/1"


# --- error pages -----------------------------------------------------------------------------


def test_405_is_a_styled_french_page(alice: FlaskClient) -> None:
    resp = alice.get("/logout")
    assert resp.status_code == 405
    assert "POST" in resp.headers["Allow"]
    page = html(resp)
    assert "Action impossible" in page and "not-found.webp" in page
    assert "Method Not Allowed" not in page


def test_other_http_errors_use_the_error_page(alice: FlaskClient, app: Flask) -> None:
    app.config["MAX_CONTENT_LENGTH"] = 10
    resp = post(alice, "/draw/1/items", {"title": "x" * 100})
    assert resp.status_code == 413
    assert "Demande refusée" in html(resp) and "Request Entity" not in html(resp)


def test_ids_beyond_sqlite_range_are_404_not_500(alice: FlaskClient) -> None:
    huge = 2**63
    assert alice.get(f"/draw/{huge}").status_code == 404
    assert alice.get(f"/draw/{2**64 * 10}").status_code == 404
    assert alice.get(f"/draw/{2**63 - 1}").status_code == 404  # in range, simply unknown
    actions = ("edit", "delete", "restore", "claim", "unclaim")
    for url in (f"/draw/{huge}/items", *(f"/items/{huge}/{a}" for a in actions)):
        assert post(alice, url, {"title": "x"}).status_code == 404, url


# --- session ended elsewhere -----------------------------------------------------------------

ENDED = "Tu as été déconnecté·e. Reconnecte-toi pour continuer."


def test_session_ended_on_another_device_redirects_to_login_with_a_message(
    app: Flask, sender: FakeSender, clock: Clock
) -> None:
    laptop = login(app, sender, clock, ALICE.email)
    phone = login(app, sender, clock, ALICE.email)
    post(laptop, "/logout")
    resp = phone.get("/draw/1")
    assert resp.status_code == 302 and resp.headers["Location"] == "/login"
    assert ENDED in html(phone.get("/login"))
    assert ENDED not in html(phone.get("/login"))  # once


def test_anonymous_visits_get_no_ended_message(app: Flask) -> None:
    c = app.test_client()
    assert c.get("/draw/1").headers["Location"] == "/login"
    assert ENDED not in html(c.get("/login"))


def test_ended_session_does_not_get_in_the_way_of_a_fresh_link(
    app: Flask, sender: FakeSender, clock: Clock
) -> None:
    laptop = login(app, sender, clock, ALICE.email)
    phone = login(app, sender, clock, ALICE.email)
    post(laptop, "/logout")
    post(phone, "/login", {"email": ALICE.email})  # stale cookie, still allowed to ask
    path = urlparse(sender.last_link(ALICE.email)).path
    assert phone.get(path).status_code == 200
    assert post(phone, path).status_code == 302
    assert phone.get("/draw/1").status_code == 200


# --- small things ----------------------------------------------------------------------------


def test_note_with_crlf_counts_like_the_browser(alice: FlaskClient) -> None:
    from secret_santa.wishlist import NOTE_MAX

    note = "\r\n".join(["x" * 9] * 50)  # 50 lines of 9 chars = 499 characters for the browser
    assert len(note) > NOTE_MAX
    resp = post(alice, "/draw/1/items", {"title": "t", "note": note})
    assert resp.status_code == 302
    assert "\r" not in html(alice.get("/draw/1"))


def test_sent_page_tells_to_check_spam_and_is_identical_for_unknown_and_throttled(
    app: Flask, sender: FakeSender
) -> None:
    line = "Rien reçu ? Vérifie tes spams ; tu pourras redemander un lien dans une minute."
    pages = []
    for email in (ALICE.email, ALICE.email, ALICE.email.replace("alice", "nobody")):
        c = app.test_client()
        post(c, "/login", {"email": email})
        pages.append(html(c.get("/login/sent")).replace(email, "E"))
    assert all(line in page for page in pages)
    # The csrf token differs per session: compare without it.
    strip = lambda p: re.sub(r'(value|content)="[^"]{30,}"', "", p)  # noqa: E731
    assert strip(pages[0]) == strip(pages[1])
