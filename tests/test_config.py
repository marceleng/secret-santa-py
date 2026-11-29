from __future__ import annotations

from pathlib import Path

import pytest

from secret_santa.config import ConfigError, load_config

ROOT = Path(__file__).resolve().parent.parent


def test_example_config_loads() -> None:
    cfg = load_config(str(ROOT / "config.example.ini"), environ={"SMTP_PASSWORD": "pw"})
    assert cfg.smtp.domain == "smtp.example.com"
    assert cfg.smtp.port == 465
    assert cfg.smtp.password == "pw"
    assert cfg.email.sender_name == "Santa"
    assert "{url}" in cfg.email.template
    assert "{santa}" in cfg.email.template
    assert cfg.web.base_url == "https://santa.example.com"
    assert cfg.web.db == str(ROOT / "secret_santa.db")  # relative to the config file
    assert cfg.smtp.login == "santa@example.com"  # password set: the sender address


def test_password_absent_from_env(tmp_path: Path) -> None:
    cfg = load_config(str(ROOT / "config.example.ini"), environ={})
    assert cfg.smtp.password is None
    assert cfg.smtp.login is None  # no password: no SMTP authentication


MINIMAL = """[SMTP Server]
domain=a
port=465
{smtp_extra}
[Email Template]
subject=s
sender name=n
sender email=n@example.com
email template=hi
{web}
"""


def write(tmp_path: Path, web: str = "", smtp_extra: str = "") -> str:
    ini = tmp_path / "conf" / "c.ini"
    ini.parent.mkdir(exist_ok=True)
    ini.write_text(MINIMAL.format(web=web, smtp_extra=smtp_extra))
    return str(ini)


def test_explicit_login_wins_over_the_sender_address(tmp_path: Path) -> None:
    path = write(tmp_path, smtp_extra="login=smtp-user")
    assert load_config(path, environ={"SMTP_PASSWORD": "pw"}).smtp.login == "smtp-user"
    assert load_config(path, environ={}).smtp.login == "smtp-user"


def test_web_section_is_optional(tmp_path: Path) -> None:
    cfg = load_config(write(tmp_path), environ={})
    assert cfg.web.base_url == "http://localhost:5000"
    assert cfg.web.db == str(tmp_path / "conf" / "secret_santa.db")
    assert cfg.web.secure_cookies is True


def test_relative_db_is_resolved_against_the_config_directory(tmp_path: Path) -> None:
    cfg = load_config(write(tmp_path, "[Web]\ndb=data/x.db"), environ={})
    assert cfg.web.db == str(tmp_path / "conf" / "data" / "x.db")
    absolute = tmp_path / "abs.db"
    assert load_config(write(tmp_path, f"[Web]\ndb={absolute}"), environ={}).web.db == str(absolute)


def test_comma_value_is_a_config_error(tmp_path: Path) -> None:
    ini = Path(write(tmp_path))
    ini.write_text(ini.read_text().replace("subject=s", "subject=Hello, world"))
    with pytest.raises(ConfigError, match="subject"):
        load_config(str(ini), environ={})


def test_comma_in_web_value_is_a_config_error(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="base_url"):
        load_config(write(tmp_path, "[Web]\nbase_url=http://a, b"), environ={})


def test_bad_port_is_a_config_error(tmp_path: Path) -> None:
    path = Path(write(tmp_path))
    path.write_text(path.read_text().replace("port=465", "port=abc"))
    with pytest.raises(ConfigError, match="port"):
        load_config(str(path), environ={})
    path.write_text(path.read_text().replace("port=abc", "port=1, 2"))
    with pytest.raises(ConfigError, match="port"):
        load_config(str(path), environ={})


def test_missing_required_key(tmp_path: Path) -> None:
    ini = tmp_path / "c.ini"
    ini.write_text("[SMTP Server]\ndomain=a\nport=1\n[Email Template]\nsubject=s\n")
    with pytest.raises(ConfigError):
        load_config(str(ini), environ={})


def test_header_image_defaults_to_the_gift(tmp_path: Path) -> None:
    assert load_config(write(tmp_path)).email.header_image == "email-gift.png"


def test_header_image_is_a_stripped_string_not_checked_on_disk(tmp_path: Path) -> None:
    ini = Path(write(tmp_path))
    extra = "template=hi\nheader image= private/nope.png "
    ini.write_text(ini.read_text().replace("template=hi", extra))
    assert load_config(str(ini)).email.header_image == "private/nope.png"
