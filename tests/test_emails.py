from __future__ import annotations

import struct
from pathlib import Path

import pytest

from secret_santa import emails
from secret_santa.emails import (
    join_names,
    load_header_image,
    render_draw_email,
    render_magic_link_email,
)
from secret_santa.mailer import Contact, Mailer, MailerSettings


def test_draw_email_text_comes_from_config_template_and_html_is_escaped() -> None:
    mail = render_draw_email(
        text_template="Dear {santa}, give to {recipient}.\n\nSee {url}",
        subject="S",
        santa="<Al>",
        recipient="Bob & Co",
        base_url="https://s.example.com",
    )
    assert mail.text == (
        "Ton tirage Secret Santa est prêt.\n\nDear <Al>, give to Bob & Co.\n\nSee https://s.example.com"
    )
    assert "&lt;Al&gt;" in mail.html and "Bob &amp; Co" in mail.html
    assert "https://s.example.com/static/img/email-gift.png" in mail.html
    assert "#A4243B" in mail.html and "<table" in mail.html


def test_draw_email_html_is_only_template_paragraphs_and_button() -> None:
    mail = render_draw_email(
        text_template="Para one {recipient}.\n\nPara two",
        subject="S",
        santa="Alice",
        recipient="Bob",
        base_url="https://s.example.com",
    )
    assert "Ho ho ho" not in mail.html and "Cette année" not in mail.html
    assert mail.html.count("<p ") == 2  # exactly the configured paragraphs
    assert "Para one Bob." in mail.html and "Para two" in mail.html
    assert 'href="https://s.example.com"' in mail.html


def test_draw_email_html_keeps_french_punctuation_attached_and_styles_the_link() -> None:
    mail = render_draw_email(
        text_template="Garde le secret !\n\nIci : {url}",
        subject="S",
        santa="A",
        recipient="B",
        base_url="https://s.example.com",
    )
    assert "secret\u00a0!" in mail.html and "Ici\u00a0:" in mail.html
    assert '<a class="e-link" href="https://s.example.com" style="color:#A4243B;">' in mail.html
    # The text part is untouched.
    assert mail.text.endswith("Garde le secret !\n\nIci : https://s.example.com")


def test_draw_email_preheader_is_hidden_and_does_not_name_the_recipient() -> None:
    mail = render_draw_email(
        text_template="Hi {santa}, give to {recipient} !",
        subject="S",
        santa="Alice",
        recipient="Bob",
        base_url="https://s.example.com",
    )
    start = mail.html.index("display:none")
    preheader = mail.html[start : mail.html.index("</div>", start)]
    assert start < mail.html.index("<h1")
    assert "Ton tirage Secret Santa est prêt" in preheader
    assert "Bob" in mail.html and "Bob" not in preheader and "Alice" not in preheader
    assert mail.text.startswith("Ton tirage Secret Santa est prêt.\n\n")
    # Filler stops inbox previews from reading on into the letter, which names the recipient.
    assert preheader.count("&zwnj;") >= 100


def test_join_names_uses_french_et() -> None:
    assert join_names([]) == ""
    assert join_names(["A"]) == "A"
    assert join_names(["A", "B"]) == "A et B"
    assert join_names(["A", "B", "C"]) == "A, B et C"


def test_magic_link_email() -> None:
    mail = render_magic_link_email(
        name="Alice", link="https://s/login/tok", base_url="https://s", valid_minutes=30
    )
    assert "https://s/login/tok" in mail.text and "https://s/login/tok" in mail.html
    assert "30 minutes" in mail.text
    # The button itself, not just the fallback link in the footer.
    assert 'bgcolor="#A4243B"' in mail.html
    assert '<a href="https://s/login/tok" style="display:inline-block' in mail.html
    assert "Ton lien de connexion, valable 30 minutes" in mail.html


def test_mailer_adds_html_alternative(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    sent = []

    class FakeSmtp:
        sock = object()  # connected

        def __init__(self, *a: object, **k: object) -> None: ...
        def login(self, *a: object) -> None: ...
        def send_message(self, msg: object, **envelope: object) -> None:
            sent.append(msg)

        def quit(self) -> None: ...

    monkeypatch.setattr("secret_santa.mailer.smtplib.SMTP_SSL", FakeSmtp)
    with Mailer(MailerSettings("h", 465, "", "")) as m:
        m.send_email(
            Contact("A", "a@x.com"), Contact("S", "s@x.com"), "Sub", "plain", html="<p>h</p>"
        )
        m.send_email(Contact("A", "a@x.com"), Contact("S", "s@x.com"), "Sub", "plain")
    assert (
        sent[0].is_multipart() and sent[0].get_body(("html",)).get_content().strip() == "<p>h</p>"
    )
    assert not sent[1].is_multipart()


def png(width: int, height: int) -> bytes:
    """Just enough of a PNG for the header: signature, IHDR length and type, size."""
    return b"\x89PNG\r\n\x1a\n" + b"\x00\x00\x00\r" + b"IHDR" + struct.pack(">II", width, height)


@pytest.fixture
def img_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    directory = tmp_path / "img"
    directory.mkdir()
    monkeypatch.setattr(emails, "IMG_DIR", directory)
    return directory


def test_draw_email_header_image_is_configurable_and_keeps_its_ratio() -> None:
    # sprig is 400x134 (2x): rendered 188 wide, height follows the ratio.
    mail = render_draw_email(
        text_template="x", subject="S", santa="A", recipient="B",
        base_url="https://s.example.com", header=load_header_image("email-sprig.png"),
    )
    src = 'src="https://s.example.com/static/img/email-sprig.png"'
    assert f'{src} width="188" height="63"' in mail.html


def test_load_header_image_accepts_the_shipped_images() -> None:
    gift = load_header_image("email-gift.png")
    assert (gift.width, gift.height) == (188, 182)
    assert load_header_image("email-sprig.png").height == 63


def test_load_header_image_rejects_paths_outside_the_image_folder() -> None:
    with pytest.raises(ValueError, match=r"\[Email Template\] header image"):
        load_header_image(str(Path(emails.IMG_DIR) / "email-gift.png"))
    with pytest.raises(ValueError, match="inside"):
        load_header_image("../static/img/email-gift.png")


def test_load_header_image_rejects_a_missing_file(img_dir: Path) -> None:
    with pytest.raises(ValueError, match="no such file"):
        load_header_image("nope.png")


@pytest.mark.parametrize(
    "content", [b"<html>not a png at all, but long enough</html>", b"\x89PNG", png(10, 10)[:20]]
)
def test_load_header_image_rejects_a_file_that_is_not_a_png(img_dir: Path, content: bytes) -> None:
    (img_dir / "a.png").write_bytes(content)
    with pytest.raises(ValueError, match="not a PNG"):
        load_header_image("a.png")


def test_load_header_image_rejects_a_bad_ihdr_and_an_empty_size(img_dir: Path) -> None:
    (img_dir / "a.png").write_bytes(png(10, 10).replace(b"IHDR", b"XXXX"))
    with pytest.raises(ValueError, match="not a PNG"):
        load_header_image("a.png")
    (img_dir / "b.png").write_bytes(png(0, 10))
    with pytest.raises(ValueError, match="empty size"):
        load_header_image("b.png")


def test_load_header_image_rejects_a_too_tall_image(img_dir: Path) -> None:
    (img_dir / "ok.png").write_bytes(png(200, 300))
    assert load_header_image("ok.png").height == 282
    (img_dir / "tall.png").write_bytes(png(200, 301))
    with pytest.raises(ValueError, match="too tall"):
        load_header_image("tall.png")


def test_header_image_src_is_percent_encoded(img_dir: Path) -> None:
    (img_dir / "my pic#1.png").write_bytes(png(376, 376))
    mail = render_draw_email(
        text_template="x", subject="S", santa="A", recipient="B",
        base_url="https://s.example.com", header=load_header_image("my pic#1.png"),
    )
    assert 'src="https://s.example.com/static/img/my%20pic%231.png"' in mail.html
