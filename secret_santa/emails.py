"""Renders the two emails (draw announcement, magic link) as text + HTML."""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from jinja2 import Environment, FileSystemLoader, select_autoescape
from markupsafe import Markup, escape

# Neutral opener for the text part: clients that preview the text/plain alternative
# stop here instead of reaching the letter, which names the recipient.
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


def render_draw_email(
    *,
    text_template: str,
    subject: str,
    santa: str,
    recipient: str,
    base_url: str,
) -> RenderedEmail:
    """Text and HTML both come from the configured template (existing configs keep working)."""
    letter = text_template.format(santa=santa, recipient=recipient, url=base_url)
    html = _ENV.get_template("draw.html").render(
        url=base_url,
        static=_static(base_url),
        text_paragraphs=[_html_paragraph(p.strip(), base_url) for p in letter.split("\n\n") if p.strip()],
    )
    return RenderedEmail(subject=subject, text=TEXT_OPENER + letter, html=html)


def _html_paragraph(paragraph: str, url: str) -> Markup:
    """Escape, keep French ! ? : ; » off the start of a line, and style the app link like the site's."""
    html = re.sub(r" (?=[!?:;»])", "\u00a0", str(escape(paragraph)))
    link, berry = str(escape(url)), _ENV.get_template("_style.html").module.berry
    html = html.replace(link, f'<a class="e-link" href="{link}" style="color:{berry};">{link}</a>')
    return Markup(html)


def render_magic_link_email(
    *, name: str, link: str, base_url: str, valid_minutes: int
) -> RenderedEmail:
    ctx = {
        "name": name,
        "link": link,
        "minutes": valid_minutes,
        "static": _static(base_url),
    }
    return RenderedEmail(
        subject="Ton lien de connexion Secret Santa",
        text=_ENV.get_template("magic_link.txt").render(**ctx),
        html=_ENV.get_template("magic_link.html").render(**ctx),
    )
