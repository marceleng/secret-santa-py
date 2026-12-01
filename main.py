from __future__ import annotations

from types import TracebackType
import json
import shlex
import smtplib
import sys
from dataclasses import dataclass
from datetime import datetime, timezone

from getpass import getpass
import urllib.request
from urllib.parse import urlsplit

from optparse import OptionParser

from secret_santa import emails, store
from secret_santa.mailer import Mailer, Contact, MailerSettings, validate_email_address
from secret_santa.secret_santa.gift_graph import NGiftGraph
from secret_santa.secret_santa.incompatibility import Incompatibility
from secret_santa.secret_santa.player import Player

Assignments = dict[Player, set[Player]]


class InvalidPlayersError(ValueError):
    """The players of the input file cannot be used."""


class DuplicateEmailError(InvalidPlayersError):
    """Two players share an email address (compared case-insensitively)."""


class DuplicateNameError(InvalidPlayersError):
    """Two players share a name (names identify players when resending)."""


class InvalidEmailError(InvalidPlayersError):
    """Some player emails are not a single plain address."""


def check_unique_names(players: set[Player]) -> None:
    seen: dict[str, str] = {}
    for player in sorted(players, key=lambda p: (p.name, p.email)):
        key = player.name.strip().casefold()
        if key in seen:
            raise DuplicateNameError(
                f"two players are named '{seen[key]}' and '{player.name}': names must be unique "
                "(add a surname or initial)")
        seen[key] = player.name


def check_valid_emails(players: set[Player]) -> None:
    bad = []
    for player in sorted(players, key=lambda p: p.name):
        try:
            validate_email_address(player.email)
        except ValueError:
            bad.append(f"{player.name}: {player.email!r}")
    if bad:
        raise InvalidEmailError("invalid email address for " + "; ".join(bad))


LOOPBACK_HOSTS = {"localhost", "127.0.0.1", "::1", "0.0.0.0", ""}


def check_public_base_url(base_url: str) -> None:
    """Real emails must not send players to their own machine (e.g. a config without [Web])."""
    host = (urlsplit(base_url).hostname or "").lower()
    if host in LOOPBACK_HOSTS or host.endswith(".localhost"):
        raise ValueError(
            f"[Web] base_url is {base_url or 'empty'!r}: the emails would link to the "
            "recipient's own machine. Set the public address of the web app in the config "
            "(use --dry to preview without sending)")


def check_players(players: set[Player]) -> None:
    check_unique_names(players)
    check_valid_emails(players)
    check_unique_emails(players)


def check_unique_emails(players: set[Player]) -> None:
    seen: dict[str, str] = {}
    for player in sorted(players, key=lambda p: p.name):
        key = player.email.strip().casefold()
        if key in seen:
            raise DuplicateEmailError(
                f"players '{seen[key]}' and '{player.name}' share the email address {player.email}")
        seen[key] = player.name


def ensure_draw_name_free(db_path: str, draw_name: str) -> None:
    """Fail early, before any SMTP work. save_draw's own check stays the authoritative guard."""
    conn = store.connect(db_path)
    try:
        if store.draw_name_exists(conn, draw_name):
            raise store.DuplicateDrawError(draw_name)
    finally:
        conn.close()


def _unambiguous_names(participants: list[store.Person], draw_name: str) -> None:
    seen: set[str] = set()
    for person in participants:
        key = person.name.strip().casefold()
        if key in seen:
            raise ValueError(
                f"draw '{draw_name}' has several participants named '{person.name}' (data saved "
                "before names had to be unique): it cannot be resent safely by name")
        seen.add(key)


def load_saved_draw(db_path: str, draw_name: str, players: set[Player]) -> Assignments:
    """The draw saved in the database, expressed with the players of the input file.

    Emails come from the input file, so a wrong address can be fixed before resending.
    Raises ValueError if the draw does not exist, has ambiguous names, or names players
    missing from the input file.
    """
    conn = store.connect(db_path)
    try:
        try:
            saved = store.draw_assignments(conn, draw_name)
            _unambiguous_names(store.draw_participants_by_name(conn, draw_name), draw_name)
        except store.UnknownDrawError:
            raise ValueError(f"no draw named '{draw_name}' in {db_path}") from None
    finally:
        conn.close()
    players_by_name = {p.name: p for p in players}
    unknown = {p.name for santa, dsts in saved.items() for p in (santa, *dsts)
               if p.name not in players_by_name}
    if unknown:
        raise ValueError(f"draw '{draw_name}' names players missing from the input file: "
                         f"{', '.join(sorted(unknown))}")
    return {players_by_name[santa.name]: {players_by_name[p.name] for p in dsts}
            for santa, dsts in saved.items()}


@dataclass(frozen=True)
class EmailCorrection:
    person_id: int
    name: str
    old: str
    new: str

    def describe(self, dry: bool = False) -> str:
        scope = f"(applies to every draw {self.name} is in)"
        if dry:
            return f"Would update the address of {self.name}: {self.old} -> {self.new} {scope}"
        return f"Address of {self.name} updated: {self.old} -> {self.new} {scope}"


def plan_email_corrections(db_path: str, draw_name: str,
                           players: set[Player]) -> list[EmailCorrection]:
    """The participants of the draw whose email in the input file differs from the stored one.

    Matched by name within the draw. Raises store.EmailConflictError if a new address already
    belongs to another person.
    """
    by_name = {p.name: p for p in players}
    conn = store.connect(db_path)
    try:
        try:
            participants = store.draw_participants_by_name(conn, draw_name)
        except store.UnknownDrawError:
            raise ValueError(f"no draw named '{draw_name}' in {db_path}") from None
        corrections = []
        for person in participants:
            player = by_name.get(person.name)
            if player is None or player.email.casefold() == person.email.casefold():
                continue
            owner = store.get_person_by_email(conn, player.email)
            if owner is not None and owner.id != person.id:
                raise store.EmailConflictError(
                    f"the address {player.email} given for {person.name} already belongs to "
                    f"{owner.name}: nothing was changed and nothing was sent")
            corrections.append(EmailCorrection(person.id, person.name, person.email, player.email))
        return corrections
    finally:
        conn.close()


def apply_email_corrections(db_path: str, corrections: list[EmailCorrection]) -> None:
    conn = store.connect(db_path)
    try:
        store.change_person_emails(conn, {c.person_id: c.new for c in corrections},
                                   datetime.now(timezone.utc))
    finally:
        conn.close()
    for correction in corrections:
        print(correction.describe())


def report_unsent(messages: list[tuple[Contact, emails.RenderedEmail]], sent: list[str],
                  refused: list[str], in_flight: str | None, rerun_command: list[str]):
    remaining = [c.name for c, _ in messages if c.name not in sent]
    print(f'Already sent: {", ".join(sent) or "nobody"}.')
    if refused:
        print(f'Address refused for: {", ".join(refused)}. Fix their email in the input file first.')
    if in_flight is not None:
        print(f'Sending to {in_flight} was interrupted: they may already have received the email, '
              'check before resending to them.')
    if remaining:
        only_args = [arg for name in remaining for arg in ('--only', name)]
        print('To send the rest from the same draw, run:')
        print('  ' + shlex.join(rerun_command + only_args))


def check_header_image_served(base_url: str, header: emails.HeaderImage) -> None:
    """The email links to the image on the web server: make sure it is really there."""
    url = f"{base_url.rstrip('/')}/static/{emails.header_image_path(header.name)}"
    try:
        with urllib.request.urlopen(url, timeout=10) as response:
            status = response.status
            content_type = response.headers.get("Content-Type", "")
    except OSError as exc:  # URLError, HTTPError, timeouts
        raise emails.HeaderImageError(
            f"header image {url} cannot be fetched ({exc}): deploy it on the web server") from exc
    if status != 200 or not content_type.startswith("image/png"):
        raise emails.HeaderImageError(f"header image {url} is not served as a PNG (status {status}, "
                         f"Content-Type '{content_type}'): deploy it on the web server")


def main(players: set[Player], incompatibilities: set[Incompatibility], giftNumber: int, mailer_settings: MailerSettings,
         email_subject: str, email_body_template: str, src_contact: Contact, dry: bool,
         base_url: str = "", db_path: str | None = None, draw_name: str | None = None,
         resend: bool = False, only: set[str] | None = None, rerun_command: list[str] | None = None,
         header_image: str = emails.DEFAULT_HEADER_IMAGE):
    check_players(players)
    if (resend or not dry) and (not draw_name or not db_path):
        raise ValueError("draw_name and db_path are required unless dry")
    if only and not resend:
        raise ValueError("only requires resend")

    if resend:
        assert draw_name and db_path
        assignments = load_saved_draw(db_path, draw_name, players)
        corrections = plan_email_corrections(db_path, draw_name, players)
        conn = store.connect(db_path)
        try:
            stored_image = store.draw_header_image(conn, draw_name)
        finally:
            conn.close()
        # A resend reuses the image the draw was saved with, whatever the configuration says.
        if stored_image is None:
            stored_image = emails.DEFAULT_HEADER_IMAGE
        if stored_image != header_image:
            print(f"Using the header image saved with the draw, '{stored_image}' "
                  f"(not '{header_image}' from the configuration).")
        header_image = stored_image
        if only and (unknown := only - {p.name for p in assignments}):
            raise ValueError(f"unknown players in the draw: {', '.join(sorted(unknown))}")
    else:
        if not dry:
            assert draw_name and db_path
            ensure_draw_name_free(db_path, draw_name)
        graph = NGiftGraph(
             players=players,
             incompatibilities=incompatibilities,
             number_of_gifts=giftNumber,
             allow_2cycles=False)
        graph.verify_assignments()
        print("Graph is correct!")
        assignments = dict(graph.assignments)
        corrections = []

    header = emails.load_header_image(header_image)

    # Everything that can fail is done BEFORE the draw is saved, so a failure never leaves a
    # draw in the database that nobody was told about: render every message, then log in to SMTP.
    messages = [
        (Contact(src.name, src.email),
         emails.render_draw_email(text_template=email_body_template, subject=email_subject,
                                  santa=src.name,
                                  recipient=emails.join_names(sorted(r.name for r in dsts)),
                                  base_url=base_url, header=header))
        for src, dsts in assignments.items()
        if only is None or src.name in only]

    if dry:
        print(f'Header image: {header.name}')
        for correction in corrections:
            print(correction.describe(dry=True))
        for dst_contact, rendered in messages:
            print(f'Mail to {dst_contact.name} ({dst_contact.email}):')
            print(rendered.text)
        return

    if rerun_command is None:
        rerun_command = ['python', 'main.py', '--resend']
    check_header_image_served(base_url, header)
    sent: list[str] = []
    refused: list[str] = []
    in_flight: str | None = None
    saved = resend  # a resend starts from a draw that is already saved
    corrections = corrections if resend else []
    try:
        # Connect and log in once, before saving or sending anything.
        with Mailer(mailer_settings) as mailer:
            if corrections:
                # Nothing was sent yet, so a conflict here has nothing to resume from.
                saved = False
                assert db_path
                apply_email_corrections(db_path, corrections)
                saved = True
            if not saved:
                assert draw_name and db_path
                conn = store.connect(db_path)
                try:
                    store.save_draw(conn, draw_name, players, assignments,
                                    datetime.now(timezone.utc), header_image)
                finally:
                    conn.close()
                saved = True
            for dst_contact, rendered in messages:
                in_flight = dst_contact.name
                try:
                    mailer.send_email(dst_contact, src_contact, rendered.subject, rendered.text,
                                      html=rendered.html)
                except smtplib.SMTPRecipientsRefused as e:
                    in_flight = None
                    if not all(code >= 500 for code, _ in e.recipients.values()):
                        # 4xx is a temporary server refusal, not a bad address: stop here.
                        raise
                    # A bad address only affects this player: carry on with the others.
                    refused.append(dst_contact.name)
                    print(f'Address of {dst_contact.name} ({dst_contact.email}) refused: {e.recipients}')
                    continue
                in_flight = None
                sent.append(dst_contact.name)
                print(f'Sent to {dst_contact.name}')
    except BaseException:
        # BaseException: also report on Ctrl-C. Without a saved draw (login or save failed),
        # there is nothing to resend from.
        if saved:
            print('Sending failed.')
            report_unsent(messages, sent, refused, in_flight, rerun_command)
        raise
    if refused:
        report_unsent(messages, sent, refused, None, rerun_command)
        raise SystemExit(1)


def _report_schema_too_new(kind: type[BaseException], exc: BaseException,
                           tb: TracebackType | None) -> None:
    """A database migrated by a newer version is an operator error, not a crash: no traceback."""
    if isinstance(exc, store.SchemaTooNewError):
        print(f"Error: {exc}", file=sys.stderr)
    else:
        sys.__excepthook__(kind, exc, tb)


if __name__ == '__main__':
    # Imported here so that the tests can import this module without configobj.
    from secret_santa.config import ConfigError, load_config

    sys.excepthook = _report_schema_too_new

    usage = "usage: %prog [options] input_file"
    parser = OptionParser(usage=usage)
    parser.add_option("-d", "--dry", dest="dry_run", action="store_true", default=False,
                      help="Dry run - do not send emails nor save the draw")
    parser.add_option("--smtp-login", dest="login", action="store",
                      help="Login for the SMTP server (default: [SMTP Server] login from the configuration). The password is read from the SMTP_PASSWORD "
                           "environment variable, or prompted for if it is not set")
    parser.add_option("-c", "--config", dest="config_file", action="store", default="config.ini",
                      help="path to configuration file")
    parser.add_option("--db", dest="db", action="store", default=None,
                      help="path to the SQLite database (default: [Web] db from the configuration)")
    parser.add_option("--draw-name", dest="draw_name", action="store", default=None,
                      help="unique name of this draw, saved in the database before sending emails "
                           "(required unless --dry). An existing draw is never overwritten")
    parser.add_option("--resend", dest="resend", action="store_true", default=False,
                      help="send emails from the draw saved under --draw-name instead of drawing again")
    parser.add_option("--only", dest="only", action="append", metavar="NAME",
                      help="with --resend, only email this player (repeatable)")

    (options, [inputfile]) = parser.parse_args()
    dry = options.dry_run
    if options.only and not options.resend:
        parser.error("--only requires --resend")
    if (options.resend or not dry) and not options.draw_name:
        parser.error("--draw-name is required unless --dry (also with --resend)")

    try:
        config = load_config(options.config_file)
    except (ConfigError, OSError) as exc:
        sys.exit(f"Configuration error: {exc}")
    db_path = options.db or config.web.db

    input_data = json.load(open(inputfile))

    giftNumber: int = 1 if "giftNumber" not in input_data else input_data["giftNumber"]
    input_players = set(map(lambda x: Player(**x), input_data["players"]))
    try:
        check_players(input_players)  # before prompting for anything, and before names are used
    except InvalidPlayersError as exc:
        sys.exit(f"Error: {exc}.")
    players_by_name = {p.name: p for p in input_players}
    input_incompatibilities = set(map(
        lambda inc: Incompatibility(players_by_name[inc["fst"]], players_by_name[inc["snd"]],
                                    # Optional: only "fst" gifting "snd" is forbidden.
                                    one_way=inc.get("oneWay", False)),
        input_data["incompatibilities"]))

    if not dry:
        try:
            check_public_base_url(config.web.base_url)  # before prompting for anything
        except ValueError as exc:
            sys.exit(f"Error: {exc}. Nothing was sent.")

    if options.resend:
        try:  # before prompting too
            saved_assignments = load_saved_draw(db_path, options.draw_name, input_players)
            plan_email_corrections(db_path, options.draw_name, input_players)
        except ValueError as exc:
            parser.error(str(exc))
        if options.only and (unknown := set(options.only) - {p.name for p in saved_assignments}):
            parser.error(f"--only: unknown players in the draw: {', '.join(sorted(unknown))}")
    elif not dry:
        try:
            ensure_draw_name_free(db_path, options.draw_name)  # before prompting
        except store.DuplicateDrawError:
            sys.exit(f"Error: a draw named '{options.draw_name}' already exists. Nothing was sent. "
                     "Use --resend to send it again.")

    # Never take the password as an argument: it would leak into shell history and `ps`.
    login = options.login or config.smtp.login
    password = None
    if login and not dry:
        password = config.smtp.password or getpass(f"SMTP password for {login}: ")

    mailer_settings = MailerSettings(
        server_fqdn=config.smtp.domain,
        server_port=config.smtp.port,
        login=login,
        password=password
    )

    src_contact = Contact(name=config.email.sender_name, email=config.email.sender_email)

    rerun_command = [sys.executable, sys.argv[0], '-c', options.config_file]
    if options.db:
        rerun_command += ['--db', options.db]
    rerun_command += ['--draw-name', options.draw_name or '']
    if options.login:
        rerun_command += ['--smtp-login', options.login]
    rerun_command += [inputfile, '--resend']

    try:
        main(input_players, input_incompatibilities, giftNumber, mailer_settings,
             config.email.subject, config.email.template, src_contact, dry,
             base_url=config.web.base_url, db_path=db_path, draw_name=options.draw_name,
             resend=options.resend, only=set(options.only) if options.only else None,
             rerun_command=rerun_command, header_image=config.email.header_image)
    except store.DuplicateDrawError:
        sys.exit(f"Error: a draw named '{options.draw_name}' already exists. Nothing was sent.")
    except emails.HeaderImageError as exc:
        sys.exit(f"Error: {exc}. Nothing was sent.")
