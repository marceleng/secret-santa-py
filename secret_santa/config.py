"""Configuration loading. Secrets never live in the file: the SMTP password comes from the env."""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from configobj import ConfigObj

SMTP_PASSWORD_ENV = "SMTP_PASSWORD"
DEFAULT_DB = "secret_santa.db"
DEFAULT_BASE_URL = "http://localhost:5000"
DEFAULT_HEADER_IMAGE = "email-gift.png"
# Email images are served by the web app, so they must live in its static folder.
IMG_DIR = Path(__file__).parent / "web" / "static" / "img"


class ConfigError(Exception):
    """Raised when the configuration file is missing a required section or key."""


@dataclass(frozen=True)
class SmtpConfig:
    domain: str
    port: int
    password: str | None
    # None means: no SMTP authentication. Defaults to the sender address when a password is set.
    login: str | None = None


@dataclass(frozen=True)
class EmailConfig:
    subject: str
    sender_name: str
    sender_email: str
    template: str
    # PNG under web/static/img/ shown at the top of the draw email.
    header_image: str = DEFAULT_HEADER_IMAGE


@dataclass(frozen=True)
class WebConfig:
    base_url: str
    db: str
    secure_cookies: bool = True


@dataclass(frozen=True)
class AppConfig:
    smtp: SmtpConfig
    email: EmailConfig
    web: WebConfig


def _section(raw: Mapping[str, object], name: str, required: bool = True) -> Mapping[str, object]:
    section = raw.get(name)
    if section is None and not required:
        return {}
    if not isinstance(section, Mapping):
        raise ConfigError(f"Missing section [{name}] in the configuration file")
    return section


def _text(section: Mapping[str, object], section_name: str, key: str, default: str | None) -> str:
    """A string value; `default` None makes the key mandatory."""
    if key not in section:
        if default is None:
            raise ConfigError(f"Missing key '{key}' in section [{section_name}]")
        return default
    value = section[key]
    if not isinstance(value, str):  # ConfigObj turns "a, b" into a list
        raise ConfigError(
            f"Key '{key}' in section [{section_name}] must be a single value "
            "(quote it if it contains a comma)"
        )
    return value


def _key(section: Mapping[str, object], section_name: str, key: str) -> str:
    return _text(section, section_name, key, None)


def load_config(path: str, environ: Mapping[str, str] | None = None) -> AppConfig:
    """Read the INI file at `path`; `environ` defaults to os.environ."""
    env = os.environ if environ is None else environ
    raw = ConfigObj(path, file_error=True)

    smtp = _section(raw, "SMTP Server")
    email = _section(raw, "Email Template")
    web = _section(raw, "Web", required=False)

    try:
        port = int(_key(smtp, "SMTP Server", "port"))
    except ValueError:
        raise ConfigError("[SMTP Server] port must be an integer") from None

    sender_email = _key(email, "Email Template", "sender email")
    password = env.get(SMTP_PASSWORD_ENV) or None
    login = _text(smtp, "SMTP Server", "login", "").strip() or None
    if login is None and password:
        login = sender_email

    header_image = _text(email, "Email Template", "header image", DEFAULT_HEADER_IMAGE).strip()
    if not header_image.endswith(".png") or not (IMG_DIR / header_image).is_file():
        raise ConfigError(
            f"[Email Template] header image must be a PNG file in {IMG_DIR}: '{header_image}'"
        )

    # A relative database path is relative to the configuration file, not to the cwd.
    db = Path(_text(web, "Web", "db", DEFAULT_DB))
    if not db.is_absolute():
        db = Path(path).resolve().parent / db

    return AppConfig(
        smtp=SmtpConfig(
            domain=_key(smtp, "SMTP Server", "domain"),
            port=port,
            password=password,
            login=login,
        ),
        email=EmailConfig(
            subject=_key(email, "Email Template", "subject"),
            sender_name=_key(email, "Email Template", "sender name"),
            sender_email=sender_email,
            template=_key(email, "Email Template", "email template"),
            header_image=header_image,
        ),
        web=WebConfig(
            base_url=_text(web, "Web", "base_url", DEFAULT_BASE_URL).rstrip("/"),
            db=str(db),
            secure_cookies=_text(web, "Web", "secure_cookies", "true").strip().lower()
            not in ("false", "no", "0", "off"),
        ),
    )
