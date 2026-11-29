"""Renders the two emails (draw announcement, magic link) as text + HTML."""

from __future__ import annotations

import re
import struct
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from jinja2 import Environment, FileSystemLoader, select_autoescape
from markupsafe import Markup, escape

from secret_santa.config import DEFAULT_HEADER_IMAGE, IMG_DIR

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


@dataclass(frozen=True)
class HeaderImage:
    src: str
    width: int
    height: int


def _header(base_url: str, image: str) -> HeaderImage:
    """Outlook ignores height:auto, so the img needs the height that keeps the PNG's ratio."""
    with open(IMG_DIR / image, "rb") as f:
        width, height = struct.unpack(">II", f.read(24)[16:24])  # PNG IHDR
    return HeaderImage(
        f"{_static(base_url)}/img/{image}", HEADER_WIDTH, round(HEADER_WIDTH * height / width)
    )


def render_draw_email(
    *,
    text_template: str,
    subject: str,
    santa: str,
    recipient: str,
    base_url: str,
    header_image: str = DEFAULT_HEADER_IMAGE,
) -> RenderedEmail:
    """Text and HTML both come from the configured template (existing configs keep working)."""
    letter = text_template.format(santa=santa, recipient=recipient, url=base_url)
    html = _ENV.get_template("draw.html").render(
        url=base_url,
        static=_static(base_url),
        header=_header(base_url, header_image),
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
        "header": _header(base_url, DEFAULT_HEADER_IMAGE),
    }
    return RenderedEmail(
        subject="Ton lien de connexion Secret Santa",
        text=_ENV.get_template("magic_link.txt").render(**ctx),
        html=_ENV.get_template("magic_link.html").render(**ctx),
    )
