"""`aaestro login-hash` prints a login users file line (#1101)."""

from __future__ import annotations

import getpass

from aaestro.cli.main import main
from aaestro.orchestrator.login import LoginOutcome, Logins, load_users

PASSWORD = "fake-pass-1101"  # noqa: S105 — 가짜 비밀번호


def answers(monkeypatch, *values: str) -> None:
    queue = list(values)
    monkeypatch.setattr(getpass, "getpass", lambda prompt="": queue.pop(0))


async def test_a_printed_line_logs_in(monkeypatch, capsys, tmp_path):
    answers(monkeypatch, PASSWORD, PASSWORD)

    assert main(["login-hash", "operator"]) == 0

    out = capsys.readouterr().out
    assert PASSWORD not in out
    users_file = tmp_path / "login-users"
    users_file.write_text(out, encoding="utf-8")
    users_file.chmod(0o600)
    logins = Logins(load_users(str(users_file)))
    assert (await logins.login("operator", PASSWORD)).outcome is LoginOutcome.SUCCEEDED


def test_mismatched_passwords_print_nothing(monkeypatch, capsys):
    answers(monkeypatch, PASSWORD, "other")

    assert main(["login-hash", "operator"]) != 0
    assert capsys.readouterr().out == ""


def test_a_bad_username_is_refused_before_asking(monkeypatch, capsys):
    answers(monkeypatch)  # 묻지 않는다 — 비면 pop 이 실패한다

    assert main(["login-hash", "Bad Name"]) != 0
    assert capsys.readouterr().out == ""


def test_an_over_long_password_prints_nothing(monkeypatch, capsys):
    from aaestro.orchestrator.login import MAX_PASSWORD_CHARS

    long = "p" * (MAX_PASSWORD_CHARS + 1)
    answers(monkeypatch, long, long)

    assert main(["login-hash", "operator"]) != 0
    captured = capsys.readouterr()
    assert captured.out == ""
    assert long not in captured.err
