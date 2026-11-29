"""Renders the two emails (draw announcement, magic link) as text + HTML."""

from __future__ import annotations

import re
import struct
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote

from jinja2 import Environment, FileSystemLoader, select_autoescape
from markupsafe import Markup, escape

# Neutral opener for the text part: pushes the recipient's name further back in previews
# built from text/plain. It does not hide it from long previews; the HTML preheader does that.
TEXT_OPENER = "Ton tirage Secret Santa est prêt.\n\n"

_ENV = Environment(
    loader=FileSystemLoader(str(Path(__file__).parent / "templates" / "email")),
    autoescape=select_autoescape(["html"], default=False),
    trim_blocks=True,
    lstrip_blocks=True,
)


@dataclass(frozen=True)
class RenderedEmail:
    subject: str
    text: str
    html: str


def join_names(names: Sequence[str]) -> str:
    """'Alice', 'Alice et Bob', 'Alice, Bob et Carol': shared by the CLI, the emails and the web."""
    names = list(names)
    if len(names) <= 1:
        return "".join(names)
    return f"{', '.join(names[:-1])} et {names[-1]}"


def _static(base_url: str) -> str:
    return f"{base_url.rstrip('/')}/static"


HEADER_WIDTH = 188  # CSS px; the PNGs are 2x
DEFAULT_HEADER_IMAGE = "email-gift.png"
# Email images are served by the web app, so they must live in its static folder.
IMG_DIR = Path(__file__).parent / "web" / "static" / "img"
MAX_HEIGHT_RATIO = 1.5  # taller images push the email text below the fold
_PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
_SETTING = "[Email Template] header image"


class HeaderImageError(ValueError):
    """The configured header image cannot be used."""


@dataclass(frozen=True)
class HeaderImage:
    name: str
    width: int
    height: int


def load_header_image(name: str) -> HeaderImage:
    """The single validation point of the header image. Outlook ignores height:auto, so the
    img needs the height that keeps the PNG's ratio."""

    def bad(reason: str) -> HeaderImageError:
        return HeaderImageError(f"{_SETTING} '{name}': {reason}")

    if Path(name).is_absolute() or name.startswith(("/", "\\")):
        raise bad(f"must be relative to {IMG_DIR}")
    root = IMG_DIR.resolve()
    path = (IMG_DIR / name).resolve()
    if not path.is_relative_to(root):
        raise bad(f"must stay inside {IMG_DIR}")
    try:
        with open(path, "rb") as f:
            head = f.read(24)
    except OSError:
        raise bad(f"no such file in {IMG_DIR}") from None
    if len(head) < 24 or head[:8] != _PNG_SIGNATURE or head[12:16] != b"IHDR":
        raise bad("not a PNG file")
    width, height = struct.unpack(">II", head[16:24])
    if width == 0 or height == 0:
        raise bad("the PNG has an empty size")
    if height > MAX_HEIGHT_RATIO * width:
        raise bad(f"too tall ({width}x{height}): at most {MAX_HEIGHT_RATIO}x the width")
    return HeaderImage(name, HEADER_WIDTH, round(HEADER_WIDTH * height / width))


def header_image_path(name: str) -> str:
    """Path under /static of a header image (percent-encoded, `/` kept)."""
    return f"img/{quote(name)}"


DEFAULT_HEADER = load_header_image(DEFAULT_HEADER_IMAGE)


def render_draw_email(
    *,
    text_template: str,
    subject: str,
    santa: str,
    recipient: str,
    base_url: str,
    header: HeaderImage = DEFAULT_HEADER,
) -> RenderedEmail:
    """Text and HTML both come from the configured template (existing configs keep working)."""
    letter = text_template.format(santa=santa, recipient=recipient, url=base_url)
    html = _ENV.get_template("draw.html").render(
        url=base_url,
        static=_static(base_url),
        header_src=f"{_static(base_url)}/{header_image_path(header.name)}",
        header=header,
        text_paragraphs=[
            _html_paragraph(p.strip(), base_url) for p in letter.split("\n\n") if p.strip()
        ],
    )
    return RenderedEmail(subject=subject, text=TEXT_OPENER + letter, html=html)


def _html_paragraph(paragraph: str, url: str) -> Markup:
    """Escape, keep French ! ? : ; » off line starts, and style the app link like the site's."""
    html = re.sub(r" (?=[!?:;»])", "\u00a0", str(escape(paragraph)))
    if url:  # an empty url (dry runs) would match between every character
        link = str(escape(url))
        # The template module sets its names via __dict__, which is the typed way in for mypy.
        berry = _ENV.get_template("_style.html").module.__dict__["berry"]
        anchor = f'<a class="e-link" href="{link}" style="color:{berry};">{link}</a>'
        html = html.replace(link, anchor)
    return Markup(html)


def render_magic_link_email(
    *, name: str, link: str, base_url: str, valid_minutes: int
) -> RenderedEmail:
    ctx = {
        "name": name,
        "link": link,
        "minutes": valid_minutes,
        "static": _static(base_url),
        "header_src": f"{_static(base_url)}/{header_image_path(DEFAULT_HEADER.name)}",
        "header": DEFAULT_HEADER,
    }
    return RenderedEmail(
        subject="Ton lien de connexion Secret Santa",
        text=_ENV.get_template("magic_link.txt").render(**ctx),
        html=_ENV.get_template("magic_link.html").render(**ctx),
    )
