"""Authentication guard, CSRF protection and security headers."""

from __future__ import annotations

import hmac
import secrets
from collections.abc import Callable
from functools import wraps
from typing import Any, TypeVar, cast
from urllib.parse import urlsplit

from flask import Flask, Response, flash, g, redirect, request, session, url_for
from flask.typing import ResponseReturnValue

from secret_santa import store
from secret_santa.web.deps import get_db

CSP = (
    "default-src 'self'; img-src 'self' data:; style-src 'self'; script-src 'self'; "
    "font-src 'self'; form-action 'self'; frame-ancestors 'none'; base-uri 'none'"
)
SESSION_EXPIRED = "Ta session a expiré, reconnecte-toi."
SESSION_ENDED = "Tu as été déconnecté·e. Reconnecte-toi pour continuer."
STALE_PAGE = "La page n'était plus à jour, elle a été rechargée."
F = TypeVar("F", bound=Callable[..., Any])


def csrf_token() -> str:
    token = session.get("csrf")
    if not isinstance(token, str):
        token = secrets.token_urlsafe(32)
        session["csrf"] = token
    return token


def is_htmx() -> bool:
    return request.headers.get("HX-Request") == "true"


def _to_login() -> Response:
    """Send an anonymous visitor to the login page (htmx: tell it to redirect)."""
    if is_htmx():
        resp = Response(status=401)
        resp.headers["HX-Redirect"] = url_for("web.login")
        return resp
    return cast(Response, redirect(url_for("web.login")))


def login_required(view: F) -> F:
    @wraps(view)
    def wrapper(*args: Any, **kwargs: Any) -> ResponseReturnValue:
        if g.user is None:
            return _to_login()
        return cast(ResponseReturnValue, view(*args, **kwargs))

    return cast(F, wrapper)


def _load_user() -> None:
    g.user = None
    g.session_ended = False
    person_id = session.get("person_id")
    if isinstance(person_id, int):
        person = store.get_person(get_db(), person_id)
        # A logout elsewhere bumps the epoch, which ends this session too.
        if person is not None and session.get("epoch") == person.session_epoch:
            g.user = person
        else:
            session.clear()
            g.session_ended = True


def _same_origin_path(url: str | None) -> str | None:
    """The path of `url` when it points at this site, else None (never an open redirect)."""
    if not url:
        return None
    parts = urlsplit(url)
    if parts.netloc and parts.netloc != request.host:
        return None
    path = parts.path
    if not path.startswith("/") or path.startswith("//") or "\\" in path:
        return None
    return path


def _stale_page() -> Response:
    """A logged-in user whose CSRF token no longer matches: another login replaced the session
    token. Bring the page up to date instead of failing."""
    flash(STALE_PAGE, "info")
    if is_htmx():
        resp = Response(status=409)
        resp.headers["HX-Refresh"] = "true"  # reloads, and the flash shows on the new page
        return resp
    return cast(Response, redirect(_same_origin_path(request.referrer) or url_for("web.home")))


def _check_csrf() -> Response | None:
    if request.method not in ("POST", "PUT", "PATCH", "DELETE"):
        return None
    if request.endpoint == "web.logout":
        # Exempt on purpose: logout must always work, even from a tab left stale by a newer
        # login (a user on a shared computer must never think they are logged out when they
        # are not). The SameSite=Lax session cookie is not sent on cross-site POSTs, so a
        # forged logout request arrives anonymous and changes nothing.
        return None
    expected = session.get("csrf")
    sent = request.form.get("csrf_token") or request.headers.get("X-CSRF-Token") or ""
    if isinstance(expected, str) and hmac.compare_digest(expected, sent):
        return None
    if g.user is None:
        # Most likely an expired session: send them to log in again rather than show an error.
        flash(SESSION_EXPIRED, "info")
        return _to_login()
    return _stale_page()


def _set_headers(response: Response) -> Response:
    h = response.headers
    h["Content-Security-Policy"] = CSP
    h["Referrer-Policy"] = "no-referrer"
    h["X-Content-Type-Options"] = "nosniff"
    if response.mimetype == "text/html":
        h["Cache-Control"] = "no-store"
    return response


def init_security(app: Flask, *, secure_cookies: bool) -> None:
    app.config.update(
        SESSION_COOKIE_SECURE=secure_cookies,
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Lax",
    )

    @app.before_request
    def _before() -> Response | None:
        if request.endpoint == "static":
            return None
        _load_user()
        endpoint = request.endpoint or ""
        # Not on the login pages: a stale cookie must not get in the way of a fresh link.
        if g.session_ended and request.method == "GET" and not endpoint.startswith("web.login"):
            flash(SESSION_ENDED, "info")
            return _to_login()
        return _check_csrf()

    app.after_request(_set_headers)
    app.jinja_env.globals["csrf_token"] = csrf_token
