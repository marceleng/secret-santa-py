"""Flask application factory."""

from __future__ import annotations

import os
from collections.abc import Callable
from datetime import datetime, timedelta, timezone

from flask import Flask

from secret_santa import store, wishlist
from secret_santa.config import AppConfig, load_config
from secret_santa.emails import join_names
from secret_santa.web.deps import Runtime, close_db
from secret_santa.web.security import init_security
from secret_santa.web.sender import EmailSender, SmtpSender, Spawn, spawn_thread

CONFIG_ENV = "SECRET_SANTA_CONFIG"
SECRET_KEY_ENV = "SECRET_KEY"
SESSION_DAYS = 30


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def create_app(
    config: AppConfig | None = None,
    *,
    sender: EmailSender | None = None,
    clock: Callable[[], datetime] | None = None,
    secret_key: str | None = None,
    spawn: Spawn | None = None,
) -> Flask:
    if config is None:
        config = load_config(os.environ.get(CONFIG_ENV, "config.ini"))
    key = secret_key or os.environ.get(SECRET_KEY_ENV)
    if not key:
        raise RuntimeError(f"{SECRET_KEY_ENV} must be set: refusing to start without it")

    # Migrate the schema once, before serving: a database from a newer version or a failing
    # migration stops the worker here instead of failing every request.
    store.connect(config.web.db).close()

    from secret_santa.web.routes import IdConverter, bp, safe_url

    app = Flask(__name__)
    app.secret_key = key
    app.permanent_session_lifetime = timedelta(days=SESSION_DAYS)
    app.extensions["santa"] = Runtime(
        config=config,
        sender=sender if sender is not None else SmtpSender(config),
        clock=clock or _utc_now,
        spawn=spawn or spawn_thread,
    )
    init_security(app, secure_cookies=config.web.secure_cookies)
    app.teardown_appcontext(close_db)
    base_url = config.web.base_url
    app.jinja_env.filters["join_names"] = join_names
    app.jinja_env.filters["safe_url"] = safe_url
    app.jinja_env.globals["config_base_url"] = lambda: base_url
    # One source for the limits: the validators and the maxlength attributes.
    app.jinja_env.globals.update(
        TITLE_MAX=wishlist.TITLE_MAX, NOTE_MAX=wishlist.NOTE_MAX, URL_MAX=wishlist.URL_MAX
    )
    app.url_map.converters["id"] = IdConverter
    app.register_blueprint(bp)
    return app
