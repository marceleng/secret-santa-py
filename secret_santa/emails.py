"""Renders the two emails (draw announcement, magic link) as text + HTML."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from jinja2 import Environment, FileSystemLoader, select_autoescape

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


def _banner(base_url: str) -> str:
    return f"{base_url.rstrip('/')}/static/img/email-banner.jpg"


def render_draw_email(
    *,
    text_template: str,
    subject: str,
    santa: str,
    recipient: str,
    base_url: str,
) -> RenderedEmail:
    """Text and HTML both come from the configured template (existing configs keep working)."""
    text = text_template.format(santa=santa, recipient=recipient, url=base_url)
    html = _ENV.get_template("draw.html").render(
        url=base_url,
        banner=_banner(base_url),
        text_paragraphs=[p.strip() for p in text.split("\n\n") if p.strip()],
    )
    return RenderedEmail(subject=subject, text=text, html=html)


def render_magic_link_email(
    *, name: str, link: str, base_url: str, valid_minutes: int
) -> RenderedEmail:
    ctx = {
        "name": name,
        "link": link,
        "minutes": valid_minutes,
        "banner": _banner(base_url),
    }
    return RenderedEmail(
        subject="Ton lien de connexion Secret Santa",
        text=_ENV.get_template("magic_link.txt").render(**ctx),
        html=_ENV.get_template("magic_link.html").render(**ctx),
    )
