"""A move that is cut off, or run twice, must not leave a second copy.

Fork-local. Covers the copy-then-remove branch of ``ImapConnector.
move_messages`` (servers without MOVE, iCloud among them), the refusal of a
move into the folder the message is already in, and the cross-account
memory of copies Mail was asked for.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from imapclient.exceptions import IMAPClientAbortError, IMAPClientError
from imapclient.response_types import Envelope

from apple_mail_fast_mcp import cross_account_filing as caf
from apple_mail_fast_mcp import list_moves
from apple_mail_fast_mcp.exceptions import (
    MailAppleScriptError,
    MailMailboxNotFoundError,
    MailMoveIncompleteError,
)
from apple_mail_fast_mcp.imap_connector import ImapConnectionPool, ImapConnector
from apple_mail_fast_mcp.mail_connector import (
    _IMAP_FALLBACK_EXCS,
    AppleMailConnector,
)


class _TwoFolderClient:
    """A server without MOVE: just enough of it to follow one copy-move."""

    def __init__(
        self, source: dict[int, str], destination: dict[int, tuple[str, bool]]
    ) -> None:
        self.source = source
        self.destination = destination  # uid -> (message id, marked deleted)
        self.selected = ""
        self.calls: list[tuple[Any, ...]] = []
        self.fail: dict[str, Exception] = {}

    def capabilities(self) -> set[bytes]:
        return {b"IMAP4REV1", b"UIDPLUS"}

    def login(self, *_args: Any) -> None:
        return None

    def logout(self) -> None:
        return None

    def socket(self) -> MagicMock:
        return MagicMock()

    def select_folder(self, name: str, readonly: bool = False) -> dict[bytes, int]:
        self.selected = name
        return {b"UIDVALIDITY": 1}

    def search(self, criteria: Any) -> list[int]:
        text = repr(criteria)
        if self.selected == "Filed":
            return [
                uid for uid, (mid, deleted) in self.destination.items()
                if mid in text and not (deleted and "UNDELETED" in text)
            ]
        return [uid for uid, mid in self.source.items() if mid in text]

    def fetch(self, uids: list[int], items: Any) -> dict[int, dict[bytes, Any]]:
        return {
            uid: {b"ENVELOPE": Envelope(
                None, b"s", None, None, None, None, None, None, None,
                f"<{self.destination[uid][0]}>".encode(),
            )}
            for uid in uids
        }

    def _step(self, name: str, *args: Any) -> None:
        self.calls.append((name, *args))
        if name in self.fail:
            raise self.fail[name]

    def copy(self, uids: list[int], folder: str) -> None:
        self._step("copy", list(uids), folder)

    def add_flags(self, uids: list[int], flags: Any, silent: bool = False) -> None:
        self._step("add_flags", list(uids))

    def uid_expunge(self, uids: list[int]) -> None:
        self._step("uid_expunge", list(uids))

    def move(self, uids: list[int], folder: str) -> None:
        self._step("move", list(uids), folder)

    def names(self) -> list[str]:
        return [call[0] for call in self.calls]


def _move(ids: list[str]) -> int:
    return ImapConnector("h", 993, "u@e.com", "pw").move_messages(
        ids, source_mailbox="Source", destination_mailbox="Filed"
    )


@patch("apple_mail_fast_mcp.imap_connector.IMAPClient")
class TestCopyThenRemove:
    def test_failure_after_the_copy_is_not_a_fallback_error(
        self, mock_cls: MagicMock
    ) -> None:
        client = _TwoFolderClient({201: "a@x"}, {})
        client.fail["add_flags"] = OSError("timed out")
        mock_cls.return_value = client

        with pytest.raises(MailMoveIncompleteError) as caught:
            _move(["a@x"])

        assert not isinstance(caught.value, _IMAP_FALLBACK_EXCS)
        assert "uid_expunge" not in client.names()
        assert caught.value.moved == 0

    def test_connection_lost_during_the_copy_is_not_a_fallback_error(
        self, mock_cls: MagicMock
    ) -> None:
        client = _TwoFolderClient({201: "a@x"}, {})
        client.fail["copy"] = IMAPClientAbortError("socket error: EOF")
        mock_cls.return_value = client

        with pytest.raises(MailMoveIncompleteError):
            _move(["a@x"])

        assert client.names() == ["copy"]

    def test_copy_refused_by_the_server_keeps_todays_fallback(
        self, mock_cls: MagicMock
    ) -> None:
        client = _TwoFolderClient({201: "a@x"}, {})
        client.fail["copy"] = IMAPClientError("copy failed: [TRYCREATE]")
        mock_cls.return_value = client

        with pytest.raises(IMAPClientError) as caught:
            _move(["a@x"])

        assert not isinstance(caught.value, IMAPClientAbortError)

    def test_message_already_in_destination_is_neither_copied_nor_removed(
        self, mock_cls: MagicMock
    ) -> None:
        client = _TwoFolderClient({201: "a@x", 202: "b@x"}, {900: ("a@x", False)})
        mock_cls.return_value = client

        with pytest.raises(MailMoveIncompleteError) as caught:
            _move(["a@x", "<b@x>"])

        assert client.calls == [
            ("copy", [202], "Filed"), ("add_flags", [202]), ("uid_expunge", [202]),
        ]
        assert caught.value.moved == 1
        assert caught.value.left_in_source == ["a@x"]

    def test_destination_copy_marked_deleted_does_not_count(
        self, mock_cls: MagicMock
    ) -> None:
        client = _TwoFolderClient({201: "a@x"}, {900: ("a@x", True)})
        mock_cls.return_value = client

        assert _move(["a@x"]) == 1
        assert client.names() == ["copy", "add_flags", "uid_expunge"]


    def test_message_id_in_another_case_still_counts_as_already_there(
        self, mock_cls: MagicMock
    ) -> None:
        client = _TwoFolderClient({201: "A@X"}, {900: ("a@x", False)})
        client.search = lambda criteria: (  # type: ignore[method-assign]
            [900] if client.selected == "Filed" else [201]
        )
        mock_cls.return_value = client

        with pytest.raises(MailMoveIncompleteError):
            _move(["A@X"])

        assert client.calls == []

    def test_the_broken_connection_is_not_kept_for_the_retry(
        self, mock_cls: MagicMock
    ) -> None:
        client = _TwoFolderClient({201: "a@x"}, {})
        client.fail["copy"] = OSError("timed out")
        mock_cls.return_value = client
        pool = ImapConnectionPool()

        with pytest.raises(MailMoveIncompleteError):
            ImapConnector("h", 993, "u@e.com", "pw", pool=pool).move_messages(
                ["a@x"], source_mailbox="Source", destination_mailbox="Filed"
            )

        assert not pool._cache


class TestCutOffMoveNeverGoesThroughMail:
    """After a move was cut off, a call the server cannot answer must not
    move the same message through Mail, which cannot see the copy."""

    def _mail(self) -> AppleMailConnector:
        mail = AppleMailConnector()
        mail._run_applescript = MagicMock(return_value="1,0")  # type: ignore[method-assign]
        return mail

    def _update(self, mail: AppleMailConnector, **more: Any) -> int:
        return mail.update_message(
            ["<A@x>"], destination_mailbox="Filed", account="iCloud",
            source_mailbox="INBOX", **more,
        )

    def test_retry_while_the_server_is_unreachable_is_refused(self) -> None:
        mail = self._mail()
        with patch.object(
            mail, "_imap_move_messages",
            side_effect=[MailMoveIncompleteError("cut off"), OSError("down")],
        ):
            with pytest.raises(MailMoveIncompleteError):
                self._update(mail)
            with pytest.raises(MailMoveIncompleteError) as caught:
                self._update(mail)

        assert caught.value.left_in_source == ["a@x"]
        mail._run_applescript.assert_not_called()  # type: ignore[attr-defined]

    def test_retry_combined_with_a_flag_change_is_refused(self) -> None:
        mail = self._mail()
        with patch.object(
            mail, "_imap_move_messages", side_effect=MailMoveIncompleteError("cut off")
        ):
            with pytest.raises(MailMoveIncompleteError):
                self._update(mail)
        with pytest.raises(MailMoveIncompleteError):
            self._update(mail, read_status=True)

        mail._run_applescript.assert_not_called()  # type: ignore[attr-defined]

    def test_a_move_that_then_goes_through_clears_the_memory(self) -> None:
        mail = self._mail()
        with patch.object(
            mail, "_imap_move_messages",
            side_effect=[MailMoveIncompleteError("cut off"), 1],
        ):
            with pytest.raises(MailMoveIncompleteError):
                self._update(mail)
            assert self._update(mail) == 1

        assert not mail._cut_off_moves

    def test_a_message_never_cut_off_still_falls_back_as_before(self) -> None:
        mail = self._mail()
        with (
            patch.object(mail, "_imap_move_messages", side_effect=OSError("down")),
            patch.object(mail, "_run_verified_move", return_value=1) as verified,
        ):
            assert self._update(mail) == 1

        verified.assert_called_once()


class TestSameFolder:
    @pytest.mark.parametrize(
        ("source", "destination"),
        [("Filed", "Filed"), (" Filed ", "Filed"), ("inbox", "INBOX")],
    )
    def test_move_into_the_folder_it_is_in_is_refused(
        self, source: str, destination: str
    ) -> None:
        mail = AppleMailConnector()
        with (
            patch.object(mail, "_run_applescript") as script,
            patch.object(mail, "_try_imap_fast_paths") as imap,
            pytest.raises(ValueError, match="same mailbox"),
        ):
            mail.update_message(
                ["a@x"], destination_mailbox=destination, account="iCloud",
                source_mailbox=source,
            )
        script.assert_not_called()
        imap.assert_not_called()


_LIST = (
    "account,mailbox,uidvalidity,uid,message_id,keep_uid\n"
    "iCloud,Filed,7,11,a@x,12\n"
)


class TestListNamesTheAccountAnotherWay:
    def test_row_with_the_name_is_accepted_when_the_call_gives_the_uuid(
        self, tmp_path: Any
    ) -> None:
        path = tmp_path / "list.csv"
        path.write_text(_LIST, encoding="utf-8")
        asked: list[tuple[str, str]] = []

        def same(one: str, other: str) -> bool:
            asked.append((one, other))
            return (one, other) == ("iCloud", "8901E7A9")

        rows = list_moves.read_list(path, "8901E7A9", same)

        assert [row.uid for row in rows] == [11]
        assert asked == [("iCloud", "8901E7A9")]

    def test_row_for_another_account_is_still_refused(self, tmp_path: Any) -> None:
        path = tmp_path / "list.csv"
        path.write_text(_LIST, encoding="utf-8")

        with pytest.raises(ValueError, match="not the account"):
            list_moves.read_list(path, "Work", lambda _one, _other: False)
        with pytest.raises(ValueError, match="not the account"):
            list_moves.read_list(path, "Work")


class _Destination:
    """The destination server: never shows the copy."""

    _host = "imap.mail.me.com"
    _email = "owner@icloud.com"

    def __init__(self) -> None:
        self.client = MagicMock()
        self.client.folder_exists.return_value = True
        self.client.search.return_value = []

    def _session(self) -> Any:
        holder = MagicMock()
        holder.__enter__.return_value = self.client
        holder.__exit__.return_value = False
        return holder


def _file_once(mail: Any, requests: caf.CopyRequests) -> dict[str, Any]:
    destination = _Destination()

    def connect(_mail: Any, account: str) -> Any:
        if account == "iCloud":
            return destination
        raise caf.MailImapRequiredError("no IMAP for the source")

    return caf.file_messages(
        mail, ["a@x"], source_account="Work", source_mailbox="INBOX",
        account="iCloud", destination_mailbox="Filed", connect=connect,
        wait=lambda _s: None, requests=requests,
    )["outcomes"][0]


class TestCopyRequestsRemembered:
    def _mail(self, error: Exception) -> MagicMock:
        mail = MagicMock()
        mail.timeout = 60
        mail.find_message_by_message_id.return_value = "4242"
        mail._run_applescript.side_effect = error
        return mail

    def test_a_copy_that_errored_is_not_asked_for_again_on_retry(self) -> None:
        mail = self._mail(MailAppleScriptError("Mail got an error: -10000"))
        requests = caf.CopyRequests()

        first = _file_once(mail, requests)
        second = _file_once(mail, requests)

        assert first["state"] == caf.FAILED
        assert second["state"] == caf.NOT_VISIBLE
        assert mail._run_applescript.call_count == 1

    def test_a_copy_refused_for_a_missing_mailbox_can_be_retried(self) -> None:
        mail = self._mail(MailMailboxNotFoundError("no such mailbox"))
        requests = caf.CopyRequests()

        _file_once(mail, requests)
        _file_once(mail, requests)

        assert mail._run_applescript.call_count == 2
