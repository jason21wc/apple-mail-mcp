"""Server-layer tests for two things a caller could not see before a call
failed: which build is running, and how to set up IMAP for an account."""

from __future__ import annotations

import shlex
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest

from apple_mail_fast_mcp import attachment_exports, build_info, server
from apple_mail_fast_mcp.exceptions import (
    MailKeychainAccessDeniedError,
    MailKeychainEntryNotFoundError,
)

ACCOUNT = "jason's work; mail"


@pytest.fixture
def no_imap(monkeypatch: pytest.MonkeyPatch) -> None:
    def missing(_account: str) -> Any:
        raise MailKeychainEntryNotFoundError("No Keychain entry for service=...")

    mail = MagicMock()
    mail.max_attachment_bytes = 100 * 1024 * 1024
    monkeypatch.setattr(server, "mail", mail)
    monkeypatch.setattr(server, "_export_store", attachment_exports.ExportStore())
    monkeypatch.setattr(server, "_export_connector", missing)
    monkeypatch.setattr(server.query_moves, "connector_for", lambda _m, a: missing(a))
    monkeypatch.delenv("MAIL_TEST_MODE", raising=False)


class TestListAccountsBuild:
    def test_reports_the_build(self, monkeypatch: pytest.MonkeyPatch) -> None:
        mail = MagicMock()
        mail.list_accounts.return_value = []
        monkeypatch.setattr(server, "mail", mail)
        monkeypatch.setattr(
            build_info, "report", lambda: {"version": "9", "restart_needed": True}
        )
        out = server.list_accounts()
        assert out["success"] is True
        assert out["server_build"] == {"version": "9", "restart_needed": True}

    def test_the_real_report_has_every_field(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        mail = MagicMock()
        mail.list_accounts.return_value = []
        monkeypatch.setattr(server, "mail", mail)
        build = server.list_accounts()["server_build"]
        assert set(build) == {
            "version", "commit_at_start", "commit_on_disk", "restart_needed",
            "started_at",
        }


class TestSetupCommand:
    def test_names_an_absolute_executable_and_the_account(self) -> None:
        command = server._imap_setup_command(ACCOUNT)
        assert command is not None
        parts = shlex.split(command)
        assert Path(parts[0]).is_absolute()
        assert parts[1:] == ["setup-imap", f"--account={ACCOUNT}"]

    def test_the_account_cannot_break_out_of_the_command(self) -> None:
        command = server._imap_setup_command("x'; rm -rf ~ #")
        assert command is not None
        assert shlex.split(command)[1:] == ["setup-imap", "--account=x'; rm -rf ~ #"]

    def test_a_name_that_begins_with_a_dash_is_not_an_option(self) -> None:
        command = server._imap_setup_command("--host=evil")
        assert command is not None
        assert shlex.split(command)[1:] == ["setup-imap", "--account=--host=evil"]

    @pytest.mark.parametrize("name", ["a\nb", "a\x7fb", "a\u0085b", "a b", "a‮b", ""])
    def test_a_name_that_does_not_print_gives_no_command(self, name: str) -> None:
        assert server._imap_setup_command(name) is None

    def test_no_executable_gives_no_command(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        monkeypatch.setattr(server.sys, "executable", str(tmp_path / "python"))
        monkeypatch.setattr(server.shutil, "which", lambda _name: None)
        assert server._imap_setup_command(ACCOUNT) is None
        out = server._query_move_error(
            "op", MailKeychainEntryNotFoundError("none"), account=ACCOUNT
        )
        assert out["error_type"] == "imap_required"
        assert "setup_command" not in out

    async def test_export_preview_without_a_password_carries_it(
        self, no_imap: None, tmp_path: Path
    ) -> None:
        out = await server.preview_attachment_export(
            account=ACCOUNT, mailbox="INBOX", save_directory=str(tmp_path),
            sender_contains="owen@example.org", date_from="2026-01-01",
            manifest_only=True,
        )
        assert out["error_type"] == "imap_required"
        assert shlex.split(out["setup_command"])[-1] == f"--account={ACCOUNT}"

    def test_move_preview_without_a_password_carries_it(self, no_imap: None) -> None:
        out = server.preview_move_by_query(
            account=ACCOUNT, source_mailbox="INBOX", destination_mailbox="_To Delete",
            sender_contains="owen@example.org", date_from="2026-01-01",
        )
        assert out["error_type"] == "imap_required"
        assert shlex.split(out["setup_command"])[-1] == f"--account={ACCOUNT}"

    def test_statistics_without_a_password_carries_it(self, no_imap: None) -> None:
        out = server.get_statistics(
            account=ACCOUNT, mailbox="INBOX", by="subject", date_from="2026-01-01",
        )
        assert out["error_type"] == "imap_required"
        assert shlex.split(out["setup_command"])[-1] == f"--account={ACCOUNT}"

    def test_a_refused_keychain_is_not_a_setup_problem(self) -> None:
        out = server._query_move_error(
            "op", MailKeychainAccessDeniedError("denied"), account=ACCOUNT
        )
        assert out["error_type"] == "imap_required"
        assert "setup_command" not in out

    def test_other_errors_carry_no_command(self) -> None:
        out = server._query_move_error("op", ValueError("bad"), account=ACCOUNT)
        assert "setup_command" not in out

    def test_without_an_account_there_is_no_command(self) -> None:
        out = server._query_move_error("op", MailKeychainEntryNotFoundError("none"))
        assert out["error_type"] == "imap_required"
        assert "setup_command" not in out
