"""A list of ids where one cannot be looked up (field report, 2026-11-28).

``search_messages(source=[ids])`` on a Gmail account failed the whole call
because an RFC Message-ID could not be read over IMAP and the AppleScript
fallback is refused for such ids (#415). The error asked for an account and
mailbox that had been passed. The other ids were lost with it.

An id that could not be checked is now reported as that, beside the messages
that were read. It is never reported as not found.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from imapclient.exceptions import IMAPClientError

from apple_mail_fast_mcp.exceptions import (
    MailAppleScriptError,
    MailMessageNotFoundError,
    MailMessageReadIncompleteError,
)
from apple_mail_fast_mcp.mail_connector import AppleMailConnector
from apple_mail_fast_mcp.server import get_messages, search_messages

ASKS_FOR_WHAT_WAS_GIVEN = "Pass `account` and `mailbox`"


def _refusal(message_id: str) -> MailAppleScriptError:
    """The connector's own refusal, made by the connector."""
    connector = AppleMailConnector()
    with pytest.raises(MailAppleScriptError) as raised:
        connector._get_message_applescript(message_id, include_content=False)
    return raised.value


def _row(message_id: str) -> dict[str, Any]:
    return {
        "id": message_id, "subject": f"About {message_id}",
        "sender": "owen@example.org", "date_received": "2026-05-01T09:00:00",
        "read_status": True, "flagged": False,
    }


@pytest.fixture
def mail() -> Any:
    with (
        patch("apple_mail_fast_mcp.server.mail") as mock,
        patch("apple_mail_fast_mcp.server.operation_logger"),
    ):
        yield mock


def _answers(mail: MagicMock, answers: dict[str, Any]) -> None:
    def get_message(message_id: str, **_kwargs: Any) -> dict[str, Any]:
        answer = answers[message_id]
        if isinstance(answer, Exception):
            raise answer
        return answer

    mail.get_message.side_effect = get_message


class TestTheRefusalItself:
    def test_the_connector_still_words_it_the_way_the_server_recognises(self) -> None:
        # The server tells a refusal from a slow failure by this text.
        exc = _refusal("x@example.org")
        assert "#415" in str(exc)
        assert ASKS_FOR_WHAT_WAS_GIVEN in str(exc)

    def test_through_the_real_connector_when_imap_fails(self) -> None:
        connector = AppleMailConnector()
        with (
            patch.object(connector, "_imap_breaker_open", return_value=False),
            patch.object(
                connector, "_imap_get_message", side_effect=IMAPClientError("no folder")
            ),
            patch.object(connector, "_log_imap_fallback"),
            patch("apple_mail_fast_mcp.server.mail", connector),
            patch("apple_mail_fast_mcp.server.operation_logger"),
        ):
            out = search_messages(
                account="Work", mailbox="Restored 2026-11-16",
                source=["a@example.org", "b@example.org"],
            )
        assert out["success"] is False
        assert out["error_type"] == "applescript_error"
        assert ASKS_FOR_WHAT_WAS_GIVEN not in out["error"]
        assert "Restored 2026-11-16" in out["error"]


class TestAListWithFailures:
    def test_one_unreadable_id_does_not_lose_the_others(self, mail: MagicMock) -> None:
        _answers(mail, {
            "101": _row("101"),
            "x@example.org": _refusal("x@example.org"),
            "102": _row("102"),
        })
        out = search_messages(
            account="Work", mailbox="Restored 2026-11-16",
            source=["101", "x@example.org", "102"],
        )
        assert out["success"] is True
        assert [m["id"] for m in out["messages"]] == ["101", "102"]
        assert [u["id"] for u in out["unchecked"]] == ["x@example.org"]
        assert any("could not be checked" in w for w in out["warnings"])

    def test_the_reason_does_not_ask_for_what_was_given(self, mail: MagicMock) -> None:
        _answers(mail, {
            "101": _row("101"),
            "x@example.org": _refusal("x@example.org"),
        })
        out = search_messages(
            account="Work", mailbox="Restored 2026-11-16",
            source=["101", "x@example.org"],
        )
        reason = out["unchecked"][0]["reason"]
        assert ASKS_FOR_WHAT_WAS_GIVEN not in reason
        assert "#415" not in reason
        assert "Restored 2026-11-16" in reason
        assert "30 seconds" in reason

    def test_when_every_id_is_refused_the_error_is_reworded_too(
        self, mail: MagicMock
    ) -> None:
        ids = ["a@example.org", "b@example.org"]
        _answers(mail, {i: _refusal(i) for i in ids})
        for out in (
            search_messages(account="Work", mailbox="Restored 2026-11-16", source=ids),
            get_messages(ids, account="Work", mailbox="Restored 2026-11-16"),
        ):
            assert out["success"] is False
            assert out["error_type"] == "applescript_error"
            assert ASKS_FOR_WHAT_WAS_GIVEN not in out["error"]
            assert "Restored 2026-11-16" in out["error"]

    def test_without_an_account_the_reason_says_to_pass_one(
        self, mail: MagicMock
    ) -> None:
        _answers(mail, {"1": _row("1"), "x@example.org": _refusal("x@example.org")})
        out = search_messages(source=["1", "x@example.org"], mailbox=None)
        reason = out["unchecked"][0]["reason"]
        assert reason.startswith("A Message-ID is looked up over IMAP in one mailbox")

    def test_unchecked_is_not_reported_as_not_found(self, mail: MagicMock) -> None:
        _answers(mail, {
            "101": _row("101"),
            "x@example.org": _refusal("x@example.org"),
            "gone@example.org": MailMessageNotFoundError("no such message"),
        })
        out = get_messages(
            ["101", "x@example.org", "gone@example.org"],
            account="Work", mailbox="INBOX",
        )
        assert out["success"] is True
        assert out["not_found"] == ["gone@example.org"]
        assert [u["id"] for u in out["unchecked"]] == ["x@example.org"]
        assert out["count"] == 1

    def test_unchecked_survives_filters_that_remove_every_row(
        self, mail: MagicMock
    ) -> None:
        _answers(mail, {"101": _row("101"), "x@example.org": _refusal("x@example.org")})
        out = search_messages(
            account="Work", source=["101", "x@example.org"],
            sender_contains="nobody@nowhere.example",
        )
        assert out["success"] is True
        assert out["count"] == 0
        assert [u["id"] for u in out["unchecked"]] == ["x@example.org"]

    def test_a_read_that_came_back_incomplete_is_unchecked_too(
        self, mail: MagicMock
    ) -> None:
        _answers(mail, {
            "101": _row("101"),
            "half@example.org": MailMessageReadIncompleteError("no envelope"),
            "102": _row("102"),
        })
        out = get_messages(["101", "half@example.org", "102"], account="Work")
        assert out["success"] is True
        assert out["count"] == 2
        assert out["unchecked"] == [{"id": "half@example.org", "reason": "no envelope"}]
        assert "not_found" not in out

    def test_one_incomplete_read_alone_still_fails_as_itself(
        self, mail: MagicMock
    ) -> None:
        _answers(mail, {"half@example.org": MailMessageReadIncompleteError("no envelope")})
        out = get_messages(["half@example.org"], account="Work")
        assert out["success"] is False
        assert out["error_type"] == "message_read_incomplete"

    def test_nothing_unchecked_leaves_the_response_as_it_was(
        self, mail: MagicMock
    ) -> None:
        _answers(mail, {"101": _row("101")})
        for out in (
            search_messages(account="Work", source=["101"]),
            get_messages(["101"]),
        ):
            assert out["success"] is True
            assert "unchecked" not in out
            assert "warnings" not in out


class TestWhenMailIsNotAnswering:
    def test_nothing_read_at_all_fails_the_call(self, mail: MagicMock) -> None:
        _answers(mail, dict.fromkeys(["1", "2"], MailAppleScriptError("Mail is not responding")))
        for out in (get_messages(["1", "2"]), search_messages(source=["1", "2"])):
            assert out["success"] is False
            assert out["error_type"] == "applescript_error"
            assert "not responding" in out["error"]

    def test_three_slow_failures_in_a_row_stop_the_list(self, mail: MagicMock) -> None:
        ids = [str(n) for n in range(1, 41)]
        _answers(mail, dict.fromkeys(ids, MailAppleScriptError("timed out")))
        out = get_messages(ids)
        assert out["success"] is False
        # Each failed AppleScript read can take a minute.
        assert mail.get_message.call_count == 3

    def test_it_stops_after_a_success_as_well_and_says_what_was_not_tried(
        self, mail: MagicMock
    ) -> None:
        answers: dict[str, Any] = {"ok": _row("ok")}
        slow = [str(n) for n in range(1, 11)]
        answers.update(dict.fromkeys(slow, MailAppleScriptError("timed out")))
        _answers(mail, answers)

        out = get_messages(["ok", *slow])

        assert out["success"] is True
        assert out["count"] == 1
        assert mail.get_message.call_count == 4
        assert [u["id"] for u in out["unchecked"]] == slow
        assert [u["reason"] for u in out["unchecked"][:3]] == ["timed out"] * 3
        assert all(u["reason"].startswith("not attempted") for u in out["unchecked"][3:])

    def test_a_success_between_failures_starts_the_count_again(
        self, mail: MagicMock
    ) -> None:
        slow = MailAppleScriptError("timed out")
        _answers(mail, {
            "1": slow, "2": slow, "3": _row("3"), "4": slow, "5": slow, "6": _row("6"),
        })
        out = get_messages(["1", "2", "3", "4", "5", "6"])
        assert out["count"] == 2
        assert [u["id"] for u in out["unchecked"]] == ["1", "2", "4", "5"]

    def test_refusals_cost_nothing_so_they_never_stop_the_list(
        self, mail: MagicMock
    ) -> None:
        refused = [f"x{n}@example.org" for n in range(6)]
        answers: dict[str, Any] = {i: _refusal(i) for i in refused}
        answers["12345"] = _row("12345")
        _answers(mail, answers)
        # The readable id is last: the order must not decide the outcome.
        out = get_messages([*refused, "12345"])
        assert out["success"] is True
        assert out["count"] == 1
        assert [u["id"] for u in out["unchecked"]] == refused


class TestTheSelection:
    def test_a_selection_that_read_fine_is_kept_when_an_id_is_refused(
        self, mail: MagicMock
    ) -> None:
        mail.get_selected_messages.return_value = [_row("900")]
        _answers(mail, {"x@example.org": _refusal("x@example.org")})
        out = search_messages(source=["SELECTED", "x@example.org"], mailbox=None)
        assert out["success"] is True
        assert [m["id"] for m in out["messages"]] == ["900"]
        assert [u["id"] for u in out["unchecked"]] == ["x@example.org"]

    def test_the_selection_token_is_never_listed_as_not_attempted(
        self, mail: MagicMock
    ) -> None:
        slow = MailAppleScriptError("timed out")
        _answers(mail, {"ok": _row("ok"), "1": slow, "2": slow, "3": slow, "4": slow})
        out = get_messages(["ok", "1", "2", "3", "SELECTED", "4"])
        assert [u["id"] for u in out["unchecked"]] == ["1", "2", "3", "4"]
        mail.get_selected_messages.assert_not_called()
