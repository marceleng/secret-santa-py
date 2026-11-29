from __future__ import annotations

import io
import json
import runpy
import smtplib
import sys
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

import main as cli
from secret_santa import emails, store
from secret_santa.mailer import Contact, MailerSettings
from secret_santa.secret_santa.player import Player

PLAYERS = {Player(n, f"{n.lower()}@example.com") for n in ("Alice", "Bob", "Carol", "Dave")}
SETTINGS = MailerSettings("smtp.example.com", 465, "login", "pw")
SENDER = Contact("Santa", "santa@example.com")
BODY = "{santa} -> {recipient} at {url}"


real_check_header_image_served = cli.check_header_image_served  # before the fixture patches it


@pytest.fixture(autouse=True)
def header_image_served():
    """No network in tests: the served-image check is replaced by a mock."""
    with patch("main.check_header_image_served") as check:
        yield check


def run(db: Path, name: str | None, dry: bool = False,
        header_image: str = "email-gift.png") -> None:
    cli.main(PLAYERS, set(), 1, SETTINGS, "Subject", BODY, SENDER, dry,
             base_url="https://santa.example.com", db_path=str(db), draw_name=name,
             header_image=header_image)


def test_saves_draw_then_sends_with_url(tmp_path: Path) -> None:
    db = tmp_path / "d.db"
    with patch("main.Mailer") as mailer_cls:
        run(db, "Noel")
    send = mailer_cls.return_value.__enter__.return_value.send_email
    assert send.call_count == 4
    assert all("https://santa.example.com" in c.args[3] for c in send.call_args_list)
    conn = store.connect(str(db))
    assert conn.execute("SELECT COUNT(*) FROM assignment").fetchone()[0] == 4


def test_duplicate_draw_sends_nothing(tmp_path: Path) -> None:
    db = tmp_path / "d.db"
    with patch("main.Mailer"):
        run(db, "Noel")
    with patch("main.Mailer") as mailer_cls, pytest.raises(store.DuplicateDrawError):
        run(db, "Noel")
    mailer_cls.return_value.__enter__.return_value.send_email.assert_not_called()


def draws(db: Path) -> int:
    if not db.exists():
        return 0
    conn = store.connect(str(db))
    try:
        return int(conn.execute("SELECT COUNT(*) FROM draw").fetchone()[0])
    finally:
        conn.close()


def test_smtp_login_failure_saves_no_draw(tmp_path: Path) -> None:
    db = tmp_path / "d.db"
    with patch("main.Mailer") as mailer_cls:
        mailer_cls.return_value.__enter__.side_effect = smtplib.SMTPAuthenticationError(
            535, b"bad credentials"
        )
        with pytest.raises(smtplib.SMTPAuthenticationError):
            run(db, "Noel")
    assert draws(db) == 0


def test_template_failure_saves_no_draw_and_opens_no_connection(tmp_path: Path) -> None:
    db = tmp_path / "d.db"
    with patch("main.Mailer") as mailer_cls, pytest.raises(KeyError):
        cli.main(PLAYERS, set(), 1, SETTINGS, "Subject", "{santa} {nonexistent}", SENDER, False,
                 base_url="https://santa.example.com", db_path=str(db), draw_name="Noel")
    mailer_cls.assert_not_called()
    assert draws(db) == 0


def test_draw_is_saved_after_login_and_before_the_first_email(tmp_path: Path) -> None:
    db = tmp_path / "d.db"
    events: list[str] = []
    with patch("main.Mailer") as mailer_cls:
        mailer_cls.return_value.__enter__.side_effect = lambda: (
            events.append("login"), mailer_cls.return_value)[1]
        mailer_cls.return_value.send_email.side_effect = lambda *a, **k: events.append(
            f"send:{draws(db)}")
        run(db, "Noel")
    assert events[0] == "login" and events[1:] == ["send:1"] * 4


def test_duplicate_emails_rejected_case_insensitively_before_anything(tmp_path: Path) -> None:
    db = tmp_path / "d.db"
    players = {Player("Alice", "alice@example.com"), Player("Alicia", "ALICE@example.com"),
               Player("Bob", "bob@example.com")}
    with patch("main.Mailer") as mailer_cls, pytest.raises(cli.DuplicateEmailError, match="share"):
        cli.main(players, set(), 1, SETTINGS, "Subject", BODY, SENDER, False,
                 base_url="u", db_path=str(db), draw_name="Noel")
    mailer_cls.assert_not_called()
    assert not db.exists()


def test_recipients_are_joined_with_french_et(capsys: pytest.CaptureFixture[str]) -> None:
    five = PLAYERS | {Player("Erin", "erin@example.com")}
    cli.main(five, set(), 2, SETTINGS, "Subject", "{recipient}", SENDER, True)
    out = capsys.readouterr().out
    assert " et " in out and " and " not in out


def test_sends_the_rendered_subject(tmp_path: Path) -> None:
    with patch("main.Mailer") as mailer_cls:
        run(tmp_path / "d.db", "Noel")
    send = mailer_cls.return_value.__enter__.return_value.send_email
    assert {c.args[2] for c in send.call_args_list} == {"Subject"}


def test_dry_run_writes_nothing(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    db = tmp_path / "d.db"
    with patch("main.Mailer") as mailer_cls:
        run(db, None, dry=True)
    mailer_cls.assert_not_called()
    assert not db.exists()
    assert "https://santa.example.com" in capsys.readouterr().out


def test_existing_draw_name_is_refused_before_any_smtp_work(tmp_path: Path) -> None:
    db = tmp_path / "d.db"
    with patch("main.Mailer"):
        run(db, "Noel")
    with patch("main.Mailer") as mailer_cls, pytest.raises(store.DuplicateDrawError):
        run(db, "Noel")
    mailer_cls.assert_not_called()  # not even a connection attempt
    assert draws(db) == 1


def test_script_does_not_prompt_for_the_password_when_the_name_is_taken(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    db = tmp_path / "d.db"
    with patch("main.Mailer"):
        run(db, "Noel")
    players = [{"name": p.name, "email": p.email} for p in PLAYERS]
    inp = tmp_path / "in.json"
    inp.write_text(json.dumps({"players": players, "incompatibilities": []}))
    cfg = Path(__file__).parent.parent / "config.example.ini"
    argv = ["main.py", "-c", str(cfg), "--db", str(db), "--draw-name", "Noel",
            "--smtp-login", "someone", str(inp)]
    with patch.object(sys, "argv", argv), patch("getpass.getpass") as ask, \
            patch("secret_santa.mailer.Mailer") as mailer_cls, \
            pytest.raises(SystemExit) as exit_info:
        runpy.run_path(str(Path(cli.__file__)), run_name="__main__")
    ask.assert_not_called()
    mailer_cls.assert_not_called()
    assert "already exists" in str(exit_info.value)


RERUN = ["python", "main.py", "--resend"]


def names(*ns: str) -> set[Player]:
    return {Player(n, f"{''.join(c for c in n.lower() if c.isalnum())}@example.com") for n in ns}


class TestSendingFailures:
    """Partial failures while sending: the draw is already saved, so it can be resent."""

    def run_main(
        self, tmp_path: Path, side_effect: object
    ) -> tuple[str, BaseException | None, MagicMock]:
        players = names("A", "B", 'Jean "JJ" Dupont')
        mailer = MagicMock()
        mailer.send_email.side_effect = side_effect
        out = io.StringIO()
        with patch("main.Mailer") as mailer_cls, redirect_stdout(out):
            mailer_cls.return_value.__enter__.return_value = mailer
            try:
                cli.main(players, set(), 1, SETTINGS, "Subject", "{santa} -> {recipient}", SENDER,
                         False, db_path=str(tmp_path / "d.db"), draw_name="Noel",
                         rerun_command=RERUN)
            except BaseException as e:
                return out.getvalue(), e, mailer
        return out.getvalue(), None, mailer

    def test_refused_address_does_not_stop_the_others(self, tmp_path: Path) -> None:
        refused = smtplib.SMTPRecipientsRefused({"x@example.com": (550, b"no such user")})
        out, exc, mailer = self.run_main(tmp_path, [refused, None, None])
        assert mailer.send_email.call_count == 3
        assert isinstance(exc, SystemExit) and exc.code == 1
        assert "Address refused for" in out
        assert "python main.py --resend --only " in out
        assert out.count("--only") == 1

    def test_temporary_refusal_stops_and_is_not_a_bad_address(self, tmp_path: Path) -> None:
        busy = smtplib.SMTPRecipientsRefused({"x@example.com": (421, b"try again later")})
        out, exc, mailer = self.run_main(tmp_path, [busy, None, None])
        assert exc is busy
        assert mailer.send_email.call_count == 1
        assert "Address" not in out and "interrupted" not in out
        assert out.count("--only") == 3
        assert draws(tmp_path / "d.db") == 1

    def test_interrupt_reports_and_flags_in_flight(self, tmp_path: Path) -> None:
        out, exc, _ = self.run_main(tmp_path, [None, KeyboardInterrupt()])
        assert isinstance(exc, KeyboardInterrupt)
        assert "Sending to" in out and "was interrupted" in out
        assert out.count("Sent to") == 1
        assert out.count("--only") == 2

    def test_no_rerun_command_when_everything_was_sent(self, tmp_path: Path) -> None:
        out, exc, _ = self.run_main(tmp_path, [None, None, None])
        assert exc is None
        assert "--resend" not in out

    def test_login_failure_prints_no_resend_command(self, tmp_path: Path) -> None:
        out = io.StringIO()
        with patch("main.Mailer") as mailer_cls, redirect_stdout(out), \
                pytest.raises(smtplib.SMTPAuthenticationError):
            mailer_cls.return_value.__enter__.side_effect = smtplib.SMTPAuthenticationError(
                535, b"bad credentials")
            cli.main(PLAYERS, set(), 1, SETTINGS, "Subject", BODY, SENDER, False,
                     db_path=str(tmp_path / "d.db"), draw_name="Noel", rerun_command=RERUN)
        assert "--resend" not in out.getvalue()
        assert draws(tmp_path / "d.db") == 0


class TestResend:
    def draw(self, db: Path) -> dict[str, str]:
        """Run a real draw; returns what each santa was told."""
        with patch("main.Mailer") as mailer_cls:
            run(db, "Noel")
        send = mailer_cls.return_value.__enter__.return_value.send_email
        return {c.args[0].name: c.args[3] for c in send.call_args_list}

    def resend(self, db: Path, name: str | None = "Noel", only: set[str] | None = None,
               players: set[Player] = PLAYERS) -> dict[str, str]:
        with patch("main.Mailer") as mailer_cls:
            cli.main(players, set(), 1, SETTINGS, "Subject", BODY, SENDER, False,
                     base_url="https://santa.example.com", db_path=str(db), draw_name=name,
                     resend=True, only=only)
        send = mailer_cls.return_value.__enter__.return_value.send_email
        return {c.args[0].name: c.args[3] for c in send.call_args_list}

    def test_resends_the_saved_draw_without_drawing_or_saving_again(self, tmp_path: Path) -> None:
        db = tmp_path / "d.db"
        first = self.draw(db)
        assert self.resend(db) == first
        assert draws(db) == 1

    def test_only_restricts_the_players(self, tmp_path: Path) -> None:
        db = tmp_path / "d.db"
        first = self.draw(db)
        assert self.resend(db, only={"Bob", "Dave"}) == {k: first[k] for k in ("Bob", "Dave")}

    def test_only_unknown_player(self, tmp_path: Path) -> None:
        db = tmp_path / "d.db"
        self.draw(db)
        with pytest.raises(ValueError, match="Zed"):
            self.resend(db, only={"Zed"})

    def test_unknown_draw(self, tmp_path: Path) -> None:
        with pytest.raises(ValueError, match="no draw named 'Nope'"):
            self.resend(tmp_path / "d.db", name="Nope")

    def test_draw_naming_players_missing_from_the_input(self, tmp_path: Path) -> None:
        db = tmp_path / "d.db"
        self.draw(db)
        with pytest.raises(ValueError, match="missing from the input file"):
            self.resend(db, players={p for p in PLAYERS if p.name != "Dave"})

    def test_resend_uses_the_emails_of_the_input_file(self, tmp_path: Path) -> None:
        db = tmp_path / "d.db"
        self.draw(db)
        fixed = {Player(p.name, "new@example.com" if p.name == "Bob" else p.email)
                 for p in PLAYERS}
        with patch("main.Mailer") as mailer_cls:
            cli.main(fixed, set(), 1, SETTINGS, "Subject", BODY, SENDER, False,
                     base_url="u", db_path=str(db), draw_name="Noel", resend=True, only={"Bob"})
        send = mailer_cls.return_value.__enter__.return_value.send_email
        assert send.call_args.args[0] == Contact("Bob", "new@example.com")

    def test_resend_login_failure_sends_nothing(self, tmp_path: Path) -> None:
        db = tmp_path / "d.db"
        self.draw(db)
        with patch("main.Mailer") as mailer_cls, pytest.raises(smtplib.SMTPAuthenticationError):
            mailer_cls.return_value.__enter__.side_effect = smtplib.SMTPAuthenticationError(
                535, b"bad")
            cli.main(PLAYERS, set(), 1, SETTINGS, "Subject", BODY, SENDER, False, db_path=str(db),
                     draw_name="Noel", resend=True)

    def test_only_requires_resend(self, tmp_path: Path) -> None:
        with pytest.raises(ValueError, match="resend"):
            cli.main(PLAYERS, set(), 1, SETTINGS, "Subject", BODY, SENDER, False,
                     db_path=str(tmp_path / "d.db"), draw_name="Noel", only={"Alice"})


def test_script_prints_the_exact_resend_command_with_draw_name_and_db(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    db = tmp_path / "d.db"
    players = [{"name": p.name, "email": p.email} for p in PLAYERS]
    inp = tmp_path / "in.json"
    inp.write_text(json.dumps({"players": players, "incompatibilities": []}))
    cfg = Path(__file__).parent.parent / "config.example.ini"
    argv = ["main.py", "-c", str(cfg), "--db", str(db), "--draw-name", "Noel",
            "--smtp-login", "someone", str(inp)]
    boom = smtplib.SMTPServerDisconnected("gone")
    # Real run through the script, with the SMTP connection faked.
    with patch.object(sys, "argv", argv), patch("getpass.getpass", return_value="pw"), \
            patch("secret_santa.mailer.smtplib.SMTP_SSL") as smtp_ssl, \
            patch("urllib.request.urlopen", return_value=_served(200, "image/png")), \
            pytest.raises(smtplib.SMTPServerDisconnected):
        smtp_ssl.return_value.send_message.side_effect = boom
        runpy.run_path(str(Path(cli.__file__)), run_name="__main__")
    out = capsys.readouterr().out
    assert f"--db {db} --draw-name Noel --smtp-login someone {inp} --resend --only " in out
    assert draws(db) == 1


def test_report_quotes_names_in_the_resend_command(capsys: pytest.CaptureFixture[str]) -> None:
    messages = [(Contact(n, "x@example.com"), cli.emails.RenderedEmail("s", "t", "h"))
                for n in ("A", 'Jean "JJ" Dupont')]
    cli.report_unsent(messages, ["A"], [], None, RERUN)
    out = capsys.readouterr().out
    assert "Already sent: A." in out
    assert "python main.py --resend --only 'Jean \"JJ\" Dupont'" in out


class TestInputValidation:
    def test_duplicate_names_rejected_before_anything(self, tmp_path: Path) -> None:
        players = {Player("Bob", "bob1@example.com"), Player(" bob ", "bob2@example.com"),
                   Player("Al", "al@example.com")}
        with patch("main.Mailer") as mailer_cls, \
                pytest.raises(cli.DuplicateNameError, match="names"):
            cli.main(players, set(), 1, SETTINGS, "S", BODY, SENDER, False,
                     db_path=str(tmp_path / "d.db"), draw_name="Noel")
        mailer_cls.assert_not_called()
        assert draws(tmp_path / "d.db") == 0

    def test_invalid_emails_are_listed_and_nothing_is_saved(self, tmp_path: Path) -> None:
        players = {Player("Bob", "bob@example.com, eve@evil.example"),
                   Player("Al", "al@example.com"), Player("Cy", "nobody")}
        with patch("main.Mailer") as mailer_cls, pytest.raises(cli.InvalidEmailError) as exc:
            cli.main(players, set(), 1, SETTINGS, "S", BODY, SENDER, False,
                     db_path=str(tmp_path / "d.db"), draw_name="Noel")
        assert "Bob" in str(exc.value) and "Cy" in str(exc.value) and "Al" not in str(exc.value)
        mailer_cls.assert_not_called()
        assert draws(tmp_path / "d.db") == 0

    def test_script_exits_on_duplicate_names_before_prompting(
        self, tmp_path: Path
    ) -> None:
        inp = tmp_path / "in.json"
        inp.write_text(json.dumps({"players": [
            {"name": "Bob", "email": "a@example.com"}, {"name": "Bob", "email": "b@example.com"}],
            "incompatibilities": []}))
        cfg = Path(__file__).parent.parent / "config.example.ini"
        argv = ["main.py", "-c", str(cfg), "--db", str(tmp_path / "d.db"), "--draw-name", "N",
                "--smtp-login", "x", str(inp)]
        with patch.object(sys, "argv", argv), patch("getpass.getpass") as gp, \
                pytest.raises(SystemExit, match="names must be unique"):
            runpy.run_path(str(Path(cli.__file__)), run_name="__main__")
        gp.assert_not_called()


class TestResendIdentity:
    def draw(self, db: Path, players: set[Player]) -> None:
        with patch("main.Mailer"):
            cli.main(players, set(), 1, SETTINGS, "S", BODY, SENDER, False,
                     base_url="u", db_path=str(db), draw_name="Noel")

    def resend(self, db: Path, players: set[Player], only: set[str] | None = None,
               dry: bool = False) -> MagicMock:
        with patch("main.Mailer") as mailer_cls:
            cli.main(players, set(), 1, SETTINGS, "S", BODY, SENDER, dry, base_url="u",
                     db_path=str(db), draw_name="Noel", resend=True, only=only)
        return mailer_cls

    def test_legacy_draw_with_ambiguous_names_is_refused(self, tmp_path: Path) -> None:
        db = tmp_path / "d.db"
        legacy = {Player("Bob", "bob1@example.com"), Player("Bob", "bob2@example.com"),
                  Player("Al", "al@example.com"), Player("Cy", "cy@example.com")}
        conn = store.connect(str(db))
        ordered = sorted(legacy, key=lambda p: p.email)
        store.save_draw(conn, "Noel", legacy,
                        {a: {b} for a, b in zip(ordered, ordered[1:] + ordered[:1], strict=True)},
                        datetime.now(timezone.utc), "email-gift.png")
        conn.close()
        with patch("main.Mailer") as mailer_cls:
            with pytest.raises(ValueError, match="several participants named 'Bob'"):
                cli.load_saved_draw(str(db), "Noel", legacy)
            # The input file is refused first: its names are ambiguous too.
            with pytest.raises(cli.DuplicateNameError):
                self.resend(db, legacy)
        mailer_cls.assert_not_called()

    def test_resend_sends_every_assignment(self, tmp_path: Path) -> None:
        db = tmp_path / "d.db"
        self.draw(db, PLAYERS)
        mailer_cls = self.resend(db, PLAYERS)
        assert mailer_cls.return_value.__enter__.return_value.send_email.call_count == 4

    def test_correction_moves_login_to_the_new_address(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        from secret_santa import auth
        db = tmp_path / "d.db"
        self.draw(db, PLAYERS)
        conn = store.connect(str(db))
        bob = store.get_person_by_email(conn, "bob@example.com")
        assert bob is not None
        old_token = auth.issue_token(conn, "bob@example.com", datetime.now(timezone.utc))
        assert old_token is not None
        epoch = bob.session_epoch
        fixed = {Player(p.name, "robert@example.com" if p.name == "Bob" else p.email)
                 for p in PLAYERS}
        mailer_cls = self.resend(db, fixed)
        send = mailer_cls.return_value.__enter__.return_value.send_email
        assert send.call_count == 4
        assert "Address of Bob updated: bob@example.com -> robert@example.com " \
               "(applies to every draw Bob is in)" in capsys.readouterr().out
        later = datetime.now(timezone.utc) + timedelta(minutes=2)
        assert auth.issue_token(conn, "bob@example.com", later) is None
        fresh = auth.issue_token(conn, "robert@example.com", later)
        assert fresh is not None and fresh.person.id == bob.id
        assert auth.redeem_token(conn, fresh.raw, later).id == bob.id
        updated = store.get_person(conn, bob.id)
        assert updated is not None and updated.session_epoch > epoch  # sessions are rejected
        with pytest.raises(auth.InvalidToken):
            auth.redeem_token(conn, old_token.raw, later)
        conn.close()

    def test_case_only_difference_is_not_a_correction(self, tmp_path: Path) -> None:
        db = tmp_path / "d.db"
        self.draw(db, PLAYERS)
        same = {Player(p.name, p.email.upper()) for p in PLAYERS}
        assert cli.plan_email_corrections(str(db), "Noel", same) == []

    def test_conflict_changes_and_sends_nothing(self, tmp_path: Path) -> None:
        db = tmp_path / "d.db"
        self.draw(db, PLAYERS)
        # The address belongs to someone outside the draw.
        conn = store.connect(str(db))
        with conn:
            conn.execute("INSERT INTO person (email, name) VALUES ('zed@example.com', 'Zed')")
        conn.close()
        clash = {Player(p.name, "zed@example.com" if p.name == "Bob" else p.email)
                 for p in PLAYERS}
        with patch("main.Mailer") as mailer_cls, \
                pytest.raises(store.EmailConflictError, match="Zed"):
            cli.main(clash, set(), 1, SETTINGS, "S", BODY, SENDER, False, db_path=str(db),
                     draw_name="Noel", resend=True)
        mailer_cls.return_value.__enter__.return_value.send_email.assert_not_called()
        conn = store.connect(str(db))
        assert store.get_person_by_email(conn, "bob@example.com") is not None
        conn.close()

    def test_conflict_detected_at_apply_time_rolls_everything_back(self, tmp_path: Path) -> None:
        db = tmp_path / "d.db"
        self.draw(db, PLAYERS)
        conn = store.connect(str(db))
        alice = store.get_person_by_email(conn, "alice@example.com")
        bob = store.get_person_by_email(conn, "bob@example.com")
        assert alice is not None and bob is not None
        with conn:
            conn.execute("INSERT INTO person (email, name) VALUES ('zed@example.com', 'Zed')")
        conn.close()
        corrections = [
            cli.EmailCorrection(alice.id, "Alice", "alice@example.com", "a2@example.com"),
            cli.EmailCorrection(bob.id, "Bob", "bob@example.com", "zed@example.com")]
        with pytest.raises(store.EmailConflictError):
            cli.apply_email_corrections(str(db), corrections)
        conn = store.connect(str(db))
        assert store.get_person_by_email(conn, "alice@example.com") is not None
        conn.close()

    def test_dry_resend_reports_but_changes_nothing(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        db = tmp_path / "d.db"
        self.draw(db, PLAYERS)
        fixed = {Player(p.name, "robert@example.com" if p.name == "Bob" else p.email)
                 for p in PLAYERS}
        mailer_cls = self.resend(db, fixed, dry=True)
        mailer_cls.assert_not_called()
        assert "Would update the address of Bob: bob@example.com -> robert@example.com" \
            in capsys.readouterr().out
        conn = store.connect(str(db))
        assert store.get_person_by_email(conn, "bob@example.com") is not None
        assert store.get_person_by_email(conn, "robert@example.com") is None
        conn.close()


@pytest.mark.parametrize("url", ["http://localhost:5000", "http://127.0.0.1:5050",
                                 "http://[::1]/", "http://santa.localhost", ""])
def test_loopback_base_url_is_refused(url: str) -> None:
    with pytest.raises(ValueError, match="own machine"):
        cli.check_public_base_url(url)


def test_public_base_url_is_accepted() -> None:
    cli.check_public_base_url("https://santa.example.com")


def test_script_refuses_to_send_with_the_default_base_url(tmp_path: Path) -> None:
    """An old config without [Web] would email links to http://localhost:5000."""
    example = (Path(__file__).parent.parent / "config.example.ini").read_text()
    cfg = tmp_path / "old.ini"
    cfg.write_text(example.split("[Web]")[0])
    players = [{"name": p.name, "email": p.email} for p in PLAYERS]
    inp = tmp_path / "in.json"
    inp.write_text(json.dumps({"players": players, "incompatibilities": []}))
    db = tmp_path / "d.db"
    argv = ["main.py", "-c", str(cfg), "--db", str(db), "--draw-name", "Noel",
            "--smtp-login", "someone", str(inp)]
    with patch.object(sys, "argv", argv), patch("getpass.getpass") as ask, \
            patch("secret_santa.mailer.Mailer") as mailer_cls, \
            pytest.raises(SystemExit) as exit_info:
        runpy.run_path(str(Path(cli.__file__)), run_name="__main__")
    ask.assert_not_called()
    mailer_cls.assert_not_called()
    assert "own machine" in str(exit_info.value)
    assert not db.exists()


class TestHeaderImage:
    def sent(self, mailer_cls: MagicMock) -> list[str]:
        send = mailer_cls.return_value.__enter__.return_value.send_email
        return [c.kwargs["html"] for c in send.call_args_list]

    def resend(self, db: Path, header_image: str) -> None:
        cli.main(PLAYERS, set(), 1, SETTINGS, "Subject", BODY, SENDER, False,
                 base_url="https://santa.example.com", db_path=str(db), draw_name="Noel",
                 resend=True, header_image=header_image)

    def test_draw_sends_and_stores_the_configured_image(
        self, tmp_path: Path, header_image_served: MagicMock
    ) -> None:
        db = tmp_path / "d.db"
        with patch("main.Mailer") as mailer_cls:
            run(db, "Noel", header_image="email-sprig.png")
        htmls = self.sent(mailer_cls)
        assert len(htmls) == 4
        assert all("https://santa.example.com/static/img/email-sprig.png" in h for h in htmls)
        conn = store.connect(str(db))
        assert store.draw_header_image(conn, "Noel") == "email-sprig.png"
        conn.close()
        header_image_served.assert_called_once()
        assert header_image_served.call_args.args[1].name == "email-sprig.png"

    def test_resend_uses_the_stored_image_not_the_configured_one(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        db = tmp_path / "d.db"
        with patch("main.Mailer"):
            run(db, "Noel", header_image="email-sprig.png")
        capsys.readouterr()
        with patch("main.Mailer") as mailer_cls:
            self.resend(db, "email-gift.png")
        assert all("img/email-sprig.png" in h for h in self.sent(mailer_cls))
        out = capsys.readouterr().out
        assert "email-sprig.png" in out and "email-gift.png" in out

    def test_resend_of_a_draw_without_stored_image_uses_the_default(self, tmp_path: Path) -> None:
        db = tmp_path / "d.db"
        with patch("main.Mailer"):
            run(db, "Noel", header_image="email-sprig.png")
        conn = store.connect(str(db))
        with conn:
            conn.execute("UPDATE draw SET header_image = NULL")
        conn.close()
        with patch("main.Mailer") as mailer_cls:
            self.resend(db, "email-sprig.png")
        assert all("img/email-gift.png" in h for h in self.sent(mailer_cls))

    def test_unserved_image_aborts_before_saving_or_sending(
        self, tmp_path: Path, header_image_served: MagicMock
    ) -> None:
        db = tmp_path / "d.db"
        header_image_served.side_effect = ValueError("not served")
        with patch("main.Mailer") as mailer_cls, pytest.raises(ValueError, match="not served"):
            run(db, "Noel")
        assert draws(db) == 0
        mailer_cls.assert_not_called()

    def test_invalid_image_aborts_before_saving(self, tmp_path: Path) -> None:
        db = tmp_path / "d.db"
        with patch("main.Mailer") as mailer_cls, pytest.raises(ValueError, match="header image"):
            run(db, "Noel", header_image="../../../etc/passwd")
        assert draws(db) == 0
        mailer_cls.assert_not_called()

    def test_dry_run_prints_the_image(self, tmp_path: Path, capsys: pytest.CaptureFixture[str],
                                      header_image_served: MagicMock) -> None:
        run(tmp_path / "d.db", None, dry=True, header_image="email-sprig.png")
        assert "Header image: email-sprig.png" in capsys.readouterr().out
        header_image_served.assert_not_called()


def image(name: str) -> emails.HeaderImage:
    return emails.HeaderImage(name, 188, 100)


def _served(status: int, content_type: str) -> MagicMock:
    response = MagicMock(status=status)
    response.headers = {"Content-Type": content_type}
    response.__enter__.return_value = response
    return response


def test_served_check_requests_the_encoded_url_and_accepts_a_png() -> None:
    with patch("urllib.request.urlopen", return_value=_served(200, "image/png")) as urlopen:
        real_check_header_image_served("https://s.example.com/", image("a b#.png"))
    assert urlopen.call_args.args[0] == "https://s.example.com/static/img/a%20b%23.png"


@pytest.mark.parametrize("status, content_type", [(200, "text/html"), (404, "image/png")])
def test_served_check_refuses_a_non_png_response(status: int, content_type: str) -> None:
    with patch("urllib.request.urlopen", return_value=_served(status, content_type)), \
            pytest.raises(ValueError, match="not served as a PNG"):
        real_check_header_image_served("https://s.example.com", image("a.png"))


def test_served_check_refuses_an_unreachable_server() -> None:
    with patch("urllib.request.urlopen", side_effect=OSError("boom")), \
            pytest.raises(ValueError, match="cannot be fetched"):
        real_check_header_image_served("https://s.example.com", image("a.png"))
