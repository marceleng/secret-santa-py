"""How the web app sends emails. Tests inject a fake with the same `send` method."""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from typing import Protocol

from secret_santa.config import AppConfig
from secret_santa.emails import RenderedEmail
from secret_santa.mailer import Contact, Mailer, MailerSettings

log = logging.getLogger(__name__)


class EmailSender(Protocol):
    def send(self, to: Contact, email: RenderedEmail) -> None: ...


# Runs a job without blocking the request. Tests inject a synchronous version.
Spawn = Callable[[Callable[[], None]], None]


class SmtpSender:
    """One short-lived SMTP connection per email, built on the existing Mailer."""

    def __init__(self, config: AppConfig) -> None:
        self._config = config

    def send(self, to: Contact, email: RenderedEmail) -> None:
        smtp = self._config.smtp
        settings = MailerSettings(smtp.domain, smtp.port, smtp.login, smtp.password)
        sender = Contact(self._config.email.sender_name, self._config.email.sender_email)
        with Mailer(settings) as mailer:
            mailer.send_email(to, sender, email.subject, email.text, html=email.html)


def spawn_thread(job: Callable[[], None]) -> None:
    """Run `job` on a daemon thread; whatever it raises is logged, never propagated."""

    def run() -> None:
        try:
            job()
        except Exception:
            log.exception("Background job failed")

    # ponytail: fire and forget, no retry and no queue: a failed send is only logged and the
    # user asks for a new link. Upgrade path: a job queue if delivery must be guaranteed.
    threading.Thread(target=run, name="send-email", daemon=True).start()
