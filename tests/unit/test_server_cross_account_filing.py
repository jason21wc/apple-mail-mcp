"""`update_message` as a tool: moves must name their source, and a move into
another account goes through copy-confirm-release with one outcome per id."""

from __future__ import annotations

from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from apple_mail_fast_mcp import cross_account_filing as filing
from apple_mail_fast_mcp.exceptions import (
    MailImapRequiredError,
    MailMailboxNotFoundError,
)
from apple_mail_fast_mcp.server import update_message


@pytest.fixture
def mock_mail() -> Any:
    with patch("apple_mail_fast_mcp.server.mail") as m:
        yield m


@pytest.fixture
def mock_logger() -> Any:
    with patch("apple_mail_fast_mcp.server.operation_logger") as m:
        yield m


@pytest.fixture
def different(monkeypatch: Any) -> None:
    monkeypatch.setattr(filing, "same_account", lambda mail, a, b: False)


@pytest.fixture
def filed(monkeypatch: Any) -> MagicMock:
    """Stand-in for the filing itself; returns whatever ``.result`` holds."""
    stub = MagicMock()
    stub.result = {
        "outcomes": [{"message_id": "a@x", "state": "filed", "source": "archived"}],
        "counts": {"filed": 1},
    }
    stub.side_effect = lambda *a, **kw: stub.result
    monkeypatch.setattr(filing, "file_messages", stub)
    return stub


async def _file(ids: list[str], **extra: Any) -> dict[str, Any]:
    arguments: dict[str, Any] = {
        "destination_mailbox": "Deals/Open",
        "account": "iCloud",
        "source_account": "Work",
        "source_mailbox": "INBOX",
    }
    arguments.update(extra)
    return await update_message(ids, **arguments)


class TestAMoveMustNameItsSource:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("source", [None, "", "   "])
    async def test_refused_before_anything_runs(
        self, mock_mail: MagicMock, source: str | None
    ) -> None:
        with patch("apple_mail_fast_mcp.server._elicit_confirmation") as elicit:
            result = await update_message(
                ["1"], destination_mailbox="Trash", account="iCloud",
                source_mailbox=source,
            )
        assert result["success"] is False
        assert result["error_type"] == "validation_error"
        assert "source_mailbox" in result["error"]
        mock_mail.update_message.assert_not_called()
        elicit.assert_not_called()

    @pytest.mark.asyncio
    async def test_flag_and_read_changes_need_no_source(
        self, mock_mail: MagicMock, mock_logger: MagicMock
    ) -> None:
        mock_mail.update_message.return_value = 1
        result = await update_message(["1"], read_status=True)
        assert result["success"] is True

    @pytest.mark.asyncio
    async def test_source_account_without_a_move_is_refused(
        self, mock_mail: MagicMock
    ) -> None:
        result = await update_message(
            ["1"], read_status=True, source_account="Work", source_mailbox="INBOX"
        )
        assert result["error_type"] == "validation_error"
        mock_mail.update_message.assert_not_called()


class TestFilingIntoAnotherAccount:
    @pytest.mark.asyncio
    async def test_goes_through_the_filing_path(
        self, mock_mail: MagicMock, mock_logger: MagicMock,
        different: None, filed: MagicMock,
    ) -> None:
        result = await _file(["a@x"])
        assert result == {
            "success": True,
            "updated": 1,
            "requested": 1,
            "outcomes": filed.result["outcomes"],
            "counts": {"filed": 1},
        }
        mock_mail.update_message.assert_not_called()
        assert filed.call_args.args[1] == ["a@x"]
        assert filed.call_args.kwargs == {
            "source_account": "Work",
            "source_mailbox": "INBOX",
            "account": "iCloud",
            "destination_mailbox": "Deals/Open",
        }

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "state",
        [
            "copied_not_visible_yet", "not_found_in_source", "failed",
            "unknown", "not_attempted",
        ],
    )
    async def test_an_unfinished_message_is_not_success(
        self, mock_mail: MagicMock, mock_logger: MagicMock,
        different: None, filed: MagicMock, state: str,
    ) -> None:
        filed.result = {
            "outcomes": [
                {"message_id": "a@x", "state": "filed"},
                {"message_id": "b@x", "state": state},
            ],
            "counts": {"filed": 1, state: 1},
        }
        result = await _file(["a@x", "b@x"])
        assert result["success"] is False
        assert result["error_type"] == "partial_filing"
        assert result["updated"] == 1
        assert result["requested"] == 2
        assert result["outcomes"] == filed.result["outcomes"]

    @pytest.mark.asyncio
    async def test_copy_confirmed_but_original_left_is_reported_not_failed(
        self, mock_mail: MagicMock, mock_logger: MagicMock,
        different: None, filed: MagicMock,
    ) -> None:
        filed.result = {
            "outcomes": [{"message_id": "a@x", "state": "filed_source_not_removed"}],
            "counts": {"filed_source_not_removed": 1},
        }
        result = await _file(["a@x"])
        assert result["success"] is True
        assert result["updated"] == 1
        assert result["counts"] == {"filed_source_not_removed": 1}
        assert "1 message(s)" in result["note"]
        assert "still in 'INBOX'" in result["note"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "extra", [{"read_status": True}, {"flagged": True}, {"flag_color": "red"}]
    )
    async def test_cannot_be_combined_with_flag_or_read(
        self, mock_mail: MagicMock, different: None, filed: MagicMock,
        extra: dict[str, Any],
    ) -> None:
        result = await _file(["a@x"], **extra)
        assert result["error_type"] == "validation_error"
        filed.assert_not_called()
        mock_mail.update_message.assert_not_called()

    @pytest.mark.asyncio
    async def test_same_account_given_twice_takes_the_ordinary_path(
        self, mock_mail: MagicMock, mock_logger: MagicMock,
        monkeypatch: Any, filed: MagicMock,
    ) -> None:
        monkeypatch.setattr(filing, "same_account", lambda mail, a, b: True)
        mock_mail.update_message.return_value = 1
        result = await _file(["1"], source_account="iCloud")
        assert result == {"success": True, "updated": 1, "requested": 1}
        filed.assert_not_called()
        assert mock_mail.update_message.call_args.kwargs["account"] == "iCloud"
        assert mock_mail.update_message.call_args.kwargs["source_mailbox"] == "INBOX"

    @pytest.mark.asyncio
    async def test_missing_destination_and_missing_imap_are_typed(
        self, mock_mail: MagicMock, different: None, filed: MagicMock,
    ) -> None:
        filed.side_effect = MailMailboxNotFoundError("no such mailbox")
        assert (await _file(["a@x"]))["error_type"] == "not_found"
        filed.side_effect = MailImapRequiredError("IMAP is not set up")
        assert (await _file(["a@x"]))["error_type"] == "imap_required"

    @pytest.mark.asyncio
    async def test_a_logging_fault_does_not_hide_the_outcomes(
        self, mock_mail: MagicMock, mock_logger: MagicMock,
        different: None, filed: MagicMock,
    ) -> None:
        mock_logger.log_operation.side_effect = OSError("disk full")
        result = await _file(["a@x"])
        assert result["success"] is True
        assert result["outcomes"] == filed.result["outcomes"]
        assert result["audit_log_error"] == "disk full"

    @pytest.mark.asyncio
    async def test_a_move_to_trash_in_another_account_is_still_confirmed(
        self, mock_mail: MagicMock, mock_logger: MagicMock,
        different: None, filed: MagicMock,
    ) -> None:
        with patch(
            "apple_mail_fast_mcp.server._elicit_confirmation",
            return_value={"success": False, "error_type": "cancelled"},
        ) as elicit:
            result = await _file(["a@x"], destination_mailbox="Trash")
        assert elicit.called
        assert result["error_type"] == "cancelled"
        filed.assert_not_called()


class TestTestMode:
    @pytest.mark.asyncio
    async def test_the_source_account_is_gated_too(
        self, mock_mail: MagicMock, monkeypatch: Any, filed: MagicMock,
        different: None,
    ) -> None:
        monkeypatch.setenv("MAIL_TEST_MODE", "true")
        monkeypatch.setenv("MAIL_TEST_ACCOUNT", "iCloud")
        monkeypatch.setattr(
            "apple_mail_fast_mcp.security._get_test_account_identifiers",
            lambda name: {name},
        )
        result = await _file(["a@x"])
        assert result["success"] is False
        assert "Work" in result["error"]
        filed.assert_not_called()
        mock_mail.update_message.assert_not_called()
