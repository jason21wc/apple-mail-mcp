"""Filing a message from one account into a mailbox of another.

The rule under test: copy, confirm the copy on the destination's server,
and only then take the original out of the source folder. A message must
never be in neither place, and no state is reported on a guess.
"""

from __future__ import annotations

import contextlib
import re
import threading
from types import SimpleNamespace
from typing import Any

import pytest
from imapclient.exceptions import IMAPClientError

from apple_mail_fast_mcp import cross_account_filing as filing
from apple_mail_fast_mcp.exceptions import (
    MailAnchorLookupIncompleteError,
    MailAppleScriptError,
    MailImapRequiredError,
    MailMailboxNotFoundError,
)

GMAIL = "work"
ICLOUD = "iCloud"
ALL_MAIL = "[Gmail]/All Mail"
DEST = "Investments/Deal"


class Server:
    """One account's mail on its server: folder name -> Message-IDs."""

    def __init__(
        self, *, gmail: bool, folders: dict[str, list[str]], login: str = "me@x"
    ) -> None:
        self.gmail = gmail
        self.host = "imap.gmail.com" if gmail else "imap.other.example"
        self.login = login
        self.no_gmail_id = False
        self.folders = {name: list(ids) for name, ids in folders.items()}
        self.show_all_mail = True
        self.fail_folder: str | None = None
        self.removals: list[tuple[str, tuple[str, ...]]] = []
        self.ignore_removals = False
        # The Message-ID header as written, when not "<id>".
        self.written: dict[str, str] = {}
        # Messages marked \\Deleted (still listed until expunged).
        self.deleted: set[str] = set()

    def header(self, mid: str) -> str:
        return self.written.get(mid, f"<{mid}>")


class Client:
    def __init__(self, server: Server) -> None:
        self.server = server
        self.folder: str | None = None
        self.readonly = True

    def capabilities(self) -> tuple[bytes, ...]:
        return (b"IMAP4REV1", b"X-GM-EXT-1") if self.server.gmail else (b"IMAP4REV1",)

    def folder_exists(self, name: str) -> bool:
        return name in self.server.folders

    def list_folders(self) -> list[tuple[tuple[bytes, ...], bytes, str]]:
        rows = []
        for name in self.server.folders:
            if name == ALL_MAIL:
                if self.server.show_all_mail:
                    rows.append(((b"\\All",), b"/", name))
            else:
                rows.append(((), b"/", name))
        return rows

    def select_folder(self, name: str, readonly: bool = False) -> dict[bytes, int]:
        if name == self.server.fail_folder:
            raise IMAPClientError("select failed")
        if name not in self.server.folders:
            raise IMAPClientError(f"no such folder {name}")
        self.folder, self.readonly = name, readonly
        return {b"UIDVALIDITY": 1}

    def _gmail_id(self, folder: str, uid: int) -> int:
        """Gmail's own id: the same message has the same one in every folder.
        Two messages sharing a Message-ID differ by their order."""
        listed = self.server.folders[folder]
        mid = listed[uid - 1]
        nth = listed[: uid - 1].count(mid)
        return sum(mid.encode()) * 100 + nth

    def search(self, criteria: list[Any]) -> list[int]:
        assert self.folder is not None
        listed = self.server.folders[self.folder]
        if criteria[0] == "X-GM-MSGID":
            return [
                uid for uid in range(1, len(listed) + 1)
                if self._gmail_id(self.folder, uid) == criteria[1]
            ]
        undeleted = criteria[0] == "UNDELETED"
        if undeleted:
            criteria = criteria[1:]
        assert criteria[:2] == ["HEADER", "Message-ID"]
        # Like a real server: a case-blind substring of the header as written.
        wanted = criteria[2].casefold()
        return [
            index + 1 for index, mid in enumerate(listed)
            if wanted in self.server.header(mid).casefold()
            and not (undeleted and mid in self.server.deleted)
        ]

    def fetch(self, uids: list[int], items: list[bytes]) -> dict[int, dict[bytes, Any]]:
        assert self.folder is not None
        if items == [b"ENVELOPE"]:
            listed = self.server.folders[self.folder]
            return {
                uid: {b"ENVELOPE": SimpleNamespace(
                    message_id=self.server.header(listed[uid - 1]).encode()
                )}
                for uid in uids
            }
        assert items == [b"X-GM-MSGID"]
        if self.server.no_gmail_id:
            return {}
        return {uid: {b"X-GM-MSGID": self._gmail_id(self.folder, uid)} for uid in uids}

    def remove_gmail_labels(
        self, uids: list[int], labels: list[str], silent: bool = False
    ) -> None:
        assert self.server.gmail and not self.readonly
        assert self.folder == ALL_MAIL
        ids = [self.server.folders[ALL_MAIL][uid - 1] for uid in uids]
        self.server.removals.append((labels[0], tuple(ids)))
        if self.server.ignore_removals:
            return
        folder = "INBOX" if labels[0] == "\\Inbox" else labels[0]
        for mid in ids:
            self.server.folders[folder].remove(mid)


class Connector:
    def __init__(self, server: Server) -> None:
        self.server = server
        self._host = server.host
        self._email = server.login

    @contextlib.contextmanager
    def _session(self) -> Any:
        yield Client(self.server)


class Mail:
    """The parts of the Mail connector the filing code leans on."""

    timeout = 60

    def __init__(self, world: World) -> None:
        self.world = world
        self.scripts: list[str] = []

    def find_message_by_message_id(
        self, mid: str, *, account: str, source_mailbox: str
    ) -> str | None:
        self.world.lookups.append((mid, account, source_mailbox))
        if mid in self.world.lookup_fails:
            raise MailAnchorLookupIncompleteError("imap timed out")
        if mid in self.world.lookup_breaks:
            raise self.world.lookup_breaks[mid]
        return self.world.local_ids.get(mid)

    def _run_applescript(self, script: str) -> str:
        self.scripts.append(script)
        number = re.search(r"whose id is (\d+)", script)
        assert number, script
        mid = self.world.by_local_id.get(number.group(1))
        if "duplicate msg" not in script:
            if number.group(1) in self.world.unreadable:
                raise MailAppleScriptError("could not read")
            if number.group(1) in self.world.read_answers:
                return self.world.read_answers[number.group(1)]
            return mid or "NOTFOUND"
        if mid is None:
            return "NOTFOUND"
        behaviour = self.world.copy_behaviour.get(mid, "ok")
        during, self.world.during_copy = self.world.during_copy, None
        if during is not None:
            during()
        if behaviour in ("ok", "timeout_but_arrives"):
            self.world.servers[ICLOUD].folders[DEST].append(mid)
        if behaviour.startswith("timeout"):
            raise MailAppleScriptError("Script execution timeout after 60s")
        if behaviour == "error":
            raise MailAppleScriptError("Mail got an error: disk full")
        return "COPIED"


class World:
    def __init__(self, ids: list[str], *, gmail_source: bool = True) -> None:
        source_folders = {"INBOX": list(ids), "Deals/Open": []}
        if gmail_source:
            source_folders[ALL_MAIL] = list(ids)
        self.servers = {
            GMAIL: Server(gmail=gmail_source, folders=source_folders),
            ICLOUD: Server(
                gmail=False, folders={DEST: [], "INBOX": []}, login="me@icloud"
            ),
        }
        self.local_ids = {mid: str(100 + n) for n, mid in enumerate(ids)}
        self.by_local_id = {v: k for k, v in self.local_ids.items()}
        self.copy_behaviour: dict[str, str] = {}
        self.lookup_fails: set[str] = set()
        self.lookup_breaks: dict[str, Exception] = {}
        self.read_answers: dict[str, str] = {}
        self.now = 0.0
        self.seconds_per_message = 0.0
        self.wall = 0.0
        self.requests = filing.CopyRequests(clock=lambda: self.wall)
        self.unreadable: set[str] = set()
        self.lookups: list[tuple[str, str, str]] = []
        self.no_imap: set[str] = set()
        self.mail = Mail(self)
        self.waits: list[float] = []
        # Runs once, while Mail is in the middle of the next copy.
        self.during_copy: Any = None
        # Other names for an account (its UUID, say).
        self.aliases: dict[str, str] = {}

    def connect(self, mail: Any, account: str) -> Connector:
        if account in self.no_imap:
            raise MailImapRequiredError(f"IMAP is not set up for {account}")
        return Connector(self.servers[self.aliases.get(account, account)])

    def file(
        self, ids: list[str], source_mailbox: str = "INBOX", account: str = ICLOUD
    ) -> dict[str, Any]:
        return filing.file_messages(
            self.mail,
            ids,
            source_account=GMAIL,
            source_mailbox=source_mailbox,
            account=account,
            destination_mailbox=DEST,
            connect=self.connect,
            wait=self.waits.append,
            clock=self.clock,
            requests=self.requests,
        )

    def clock(self) -> float:
        self.now += self.seconds_per_message
        return self.now

    def copies(self) -> list[str]:
        return [s for s in self.mail.scripts if "duplicate msg" in s]

    def place(self, mid: str) -> tuple[bool, bool, bool]:
        """(in source INBOX, in destination, in All Mail)."""
        source = self.servers[GMAIL].folders
        return (
            mid in source["INBOX"],
            mid in self.servers[ICLOUD].folders[DEST],
            mid in source.get(ALL_MAIL, []),
        )


def _states(result: dict[str, Any]) -> list[str]:
    return [row["state"] for row in result["outcomes"]]


class TestFiling:
    def test_copies_confirms_then_archives(self) -> None:
        world = World(["a@x"])
        result = world.file(["a@x"])
        assert _states(result) == ["filed"]
        assert result["outcomes"][0]["source"] == "archived"
        assert world.place("a@x") == (False, True, True)
        assert result["counts"] == {"filed": 1}

    def test_the_script_copies_and_never_moves(self) -> None:
        world = World(["a@x"])
        world.file(["a@x"])
        (script,) = world.copies()
        assert "duplicate msg to destMailbox" in script
        assert "set mailbox of" not in script
        assert "repeat with acc in accounts" not in script
        assert "delete " not in script
        assert f'my resolveMailbox(account "{GMAIL}", "INBOX")' in script
        assert f'my resolveMailbox(account "{ICLOUD}", "{DEST}")' in script
        assert "whose id is 100" in script
        assert "whose message id" not in script

    def test_one_script_per_message(self) -> None:
        world = World(["a@x", "b@x", "c@x"])
        result = world.file(["a@x", "b@x", "c@x"])
        assert _states(result) == ["filed"] * 3
        assert len(world.copies()) == 3

    def test_ids_are_looked_up_in_the_source_account_only(self) -> None:
        world = World(["a@x"])
        world.file(["<a@x>"])
        assert world.lookups == [("a@x", GMAIL, "INBOX")]

    def test_names_are_escaped(self) -> None:
        world = World(["a@x"])
        world.servers[GMAIL].folders['In"box'] = ["a@x"]
        world.file(["a@x"], source_mailbox='In"box')
        assert 'In\\"box' in world.copies()[0]


class TestNothingIsGuessed:
    def test_copy_not_visible_yet_keeps_the_original(self) -> None:
        world = World(["a@x"])
        world.copy_behaviour["a@x"] = "accepted_only"
        result = world.file(["a@x"])
        assert _states(result) == ["copied_not_visible_yet"]
        assert world.place("a@x") == (True, False, True)
        assert world.servers[GMAIL].removals == []
        assert len(world.waits) == filing.CONFIRM_ATTEMPTS - 1

    def test_timeout_on_one_does_not_hide_the_others(self) -> None:
        world = World(["a@x", "b@x", "c@x"])
        world.copy_behaviour["b@x"] = "timeout"
        result = world.file(["a@x", "b@x", "c@x"])
        # Mail may still finish a copy after the script is cut off, so a
        # timeout is "unknown", never "failed".
        assert _states(result) == ["filed", "unknown", "filed"]
        assert "timeout" in result["outcomes"][1]["detail"]
        assert world.place("b@x") == (True, False, True)
        assert result["counts"] == {"filed": 2, "unknown": 1}

    @pytest.mark.parametrize("behaviour", ["accepted_only", "timeout"])
    def test_a_retry_before_a_slow_copy_lands_does_not_copy_again(
        self, behaviour: str
    ) -> None:
        world = World(["a@x"])
        world.copy_behaviour["a@x"] = behaviour
        world.file(["a@x"])
        world.wall += 120
        result = world.file(["a@x"])
        assert _states(result) == ["copied_not_visible_yet"]
        assert "120 seconds ago" in result["outcomes"][0]["detail"]
        assert len(world.copies()) == 1
        # The slow upload lands: the next call confirms it and finishes.
        world.servers[ICLOUD].folders[DEST].append("a@x")
        assert _states(world.file(["a@x"])) == ["already_in_destination"]
        assert len(world.copies()) == 1
        assert world.place("a@x") == (False, True, True)

    def test_a_held_copy_that_shows_during_the_wait_is_filed(self) -> None:
        world = World(["a@x"])
        world.copy_behaviour["a@x"] = "accepted_only"
        world.file(["a@x"])
        arrive = world.waits.append

        def wait(seconds: float) -> None:
            arrive(seconds)
            world.servers[ICLOUD].folders[DEST].append("a@x")

        world.waits = type("W", (), {"append": staticmethod(wait)})()  # type: ignore[assignment]
        assert _states(world.file(["a@x"])) == ["filed"]
        assert len(world.copies()) == 1

    def test_after_the_hold_a_new_copy_is_made(self) -> None:
        world = World(["a@x"])
        world.copy_behaviour["a@x"] = "accepted_only"
        world.file(["a@x"])
        world.wall += filing.COPY_HOLD_SECONDS
        world.file(["a@x"])
        assert len(world.copies()) == 2

    def test_a_copy_that_errored_is_held_too(self) -> None:
        # An error from Mail does not prove no copy is on its way, so the
        # retry waits like any other. (A copy refused before it started, for
        # a missing mailbox, is not held: test_move_leftover_copies.)
        world = World(["a@x"])
        world.copy_behaviour["a@x"] = "error"
        world.file(["a@x"])
        del world.copy_behaviour["a@x"]
        assert _states(world.file(["a@x"])) == ["copied_not_visible_yet"]
        assert len(world.copies()) == 1  # asked once, not again

    @pytest.mark.parametrize(
        "text", ["AppleEvent timed out. (-1712)", "error -1712", "Script execution timeout"]
    )
    def test_mails_own_timeout_is_unknown_too(self, text: str) -> None:
        assert filing._not_arrived(text)[0] == filing.UNKNOWN

    def test_a_definite_script_error_is_failed(self) -> None:
        world = World(["a@x"])
        world.copy_behaviour["a@x"] = "error"
        result = world.file(["a@x"])
        assert _states(result) == ["failed"]
        assert world.place("a@x") == (True, False, True)

    @pytest.mark.parametrize(
        "error",
        [
            MailAppleScriptError("Script execution timeout after 60s"),
            OSError("network down"),
            KeyError("surprise"),
        ],
    )
    def test_an_error_on_one_message_keeps_the_others_outcomes(
        self, error: Exception
    ) -> None:
        world = World(["a@x", "b@x", "c@x"])
        world.lookup_breaks["b@x"] = error
        result = world.file(["a@x", "b@x", "c@x"])
        assert _states(result) == ["filed", "unknown", "filed"]
        assert world.place("b@x") == (True, False, True)

    def test_an_id_with_a_control_character_is_unknown_not_a_crash(self) -> None:
        world = World(["a@x", "b@x"])
        result = world.file(["a@x", "b\t@x"])
        assert _states(result) == ["filed", "unknown"]

    def test_scripts_only_treat_no_such_message_as_absent(self) -> None:
        world = World(["a@x"])
        world.file(["100"])
        for script in world.mail.scripts:
            assert "errNumber is not -1719 and errNumber is not -1728" in script
            assert "error errText number errNumber" in script

    def test_out_of_time_reports_the_rest_as_not_attempted(self) -> None:
        world = World(["a@x", "b@x", "c@x"])
        world.seconds_per_message = 50.0
        result = world.file(["a@x", "b@x", "c@x"])
        assert _states(result) == ["filed", "not_attempted", "not_attempted"]
        assert len(world.copies()) == 1
        assert world.place("b@x") == (True, False, True)

    def test_timeout_but_the_copy_arrived_is_filed(self) -> None:
        world = World(["a@x"])
        world.copy_behaviour["a@x"] = "timeout_but_arrives"
        assert _states(world.file(["a@x"])) == ["filed"]
        assert world.place("a@x") == (False, True, True)

    def test_destination_cannot_be_checked_means_nothing_is_copied(self) -> None:
        world = World(["a@x"])
        world.servers[ICLOUD].fail_folder = DEST
        result = world.file(["a@x"])
        assert _states(result) == ["unknown"]
        assert world.copies() == []
        assert world.place("a@x") == (True, False, True)

    def test_already_there_is_not_copied_again(self) -> None:
        world = World(["a@x"])
        world.servers[ICLOUD].folders[DEST].append("a@x")
        result = world.file(["a@x"])
        assert _states(result) == ["already_in_destination"]
        assert result["outcomes"][0]["source"] == "archived"
        assert world.copies() == []
        assert world.servers[ICLOUD].folders[DEST] == ["a@x"]
        assert world.place("a@x") == (False, True, True)

    def test_already_there_and_already_archived(self) -> None:
        world = World(["a@x"])
        world.servers[ICLOUD].folders[DEST].append("a@x")
        world.servers[GMAIL].folders["INBOX"] = []
        result = world.file(["a@x"])
        assert _states(result) == ["already_in_destination"]
        assert result["outcomes"][0]["source"] == "not_in_source_folder"
        assert world.servers[GMAIL].removals == []

    def test_same_folder_name_in_both_accounts_is_not_arrival(self) -> None:
        world = World(["a@x"])
        world.copy_behaviour["a@x"] = "accepted_only"
        result = filing.file_messages(
            world.mail, ["a@x"], source_account=GMAIL, source_mailbox="INBOX",
            account=ICLOUD, destination_mailbox="INBOX",
            connect=world.connect, wait=world.waits.append,
        )
        assert _states(result) == ["copied_not_visible_yet"]
        assert world.servers[GMAIL].folders["INBOX"] == ["a@x"]

    def test_not_in_source(self) -> None:
        world = World(["a@x"])
        result = world.file(["zzz@x"])
        assert _states(result) == ["not_found_in_source"]
        assert world.copies() == []

    def test_source_lookup_incomplete_is_unknown(self) -> None:
        world = World(["a@x", "b@x"])
        world.lookup_fails.add("a@x")
        result = world.file(["a@x", "b@x"])
        assert _states(result) == ["unknown", "filed"]
        assert world.place("a@x") == (True, False, True)


class TestNumericIds:
    def test_reads_the_message_id_first(self) -> None:
        world = World(["a@x"])
        result = world.file(["100"])
        assert _states(result) == ["filed"]
        assert result["outcomes"][0]["message_id"] == "100"
        assert result["outcomes"][0]["rfc_message_id"] == "a@x"
        assert "duplicate" not in world.mail.scripts[0]
        assert "message id of msg" in world.mail.scripts[0]
        assert world.place("a@x") == (False, True, True)

    def test_unreadable_is_unknown_and_nothing_is_copied(self) -> None:
        world = World(["a@x"])
        world.unreadable.add("100")
        assert _states(world.file(["100"])) == ["unknown"]
        assert world.copies() == []

    @pytest.mark.parametrize("answer", ["NOMESSAGEID", "", "missing value"])
    def test_a_message_without_a_message_id_is_never_copied(self, answer: str) -> None:
        world = World(["a@x"])
        world.read_answers["100"] = answer
        result = world.file(["100"])
        assert _states(result) == ["unknown"]
        assert "Message-ID" in result["outcomes"][0]["detail"]
        assert world.copies() == []

    def test_other_digit_characters_are_not_a_mail_id(self) -> None:
        world = World(["a@x"])
        assert _states(world.file(["\u0661\u0662"])) == ["unknown"]
        assert world.mail.scripts == []

    def test_absent_numeric_id(self) -> None:
        world = World(["a@x"])
        assert _states(world.file(["999"])) == ["not_found_in_source"]

    def test_only_digits_reach_the_script(self) -> None:
        world = World(["a@x"])
        world.local_ids["a@x"] = '1" or true'
        assert _states(world.file(["a@x"])) == ["unknown"]
        assert world.mail.scripts == []


class TestTheOriginal:
    def test_non_gmail_source_is_left_in_place(self) -> None:
        world = World(["a@x"], gmail_source=False)
        result = world.file(["a@x"])
        assert _states(result) == ["filed_source_not_removed"]
        assert "Gmail" in result["outcomes"][0]["detail"]
        assert world.servers[GMAIL].folders["INBOX"] == ["a@x"]

    def test_all_mail_hidden_leaves_it(self) -> None:
        world = World(["a@x"])
        world.servers[GMAIL].show_all_mail = False
        result = world.file(["a@x"])
        assert _states(result) == ["filed_source_not_removed"]
        assert "All Mail" in result["outcomes"][0]["detail"]
        assert world.place("a@x") == (True, True, True)

    def test_removal_that_does_not_take_is_reported(self) -> None:
        world = World(["a@x"])
        world.servers[GMAIL].ignore_removals = True
        result = world.file(["a@x"])
        assert _states(result) == ["filed_source_not_removed"]
        assert world.place("a@x") == (True, True, True)

    def test_source_without_imap_copies_numeric_ids_and_leaves_them(self) -> None:
        world = World(["a@x"])
        world.no_imap.add(GMAIL)
        result = world.file(["100"])
        assert _states(result) == ["filed_source_not_removed"]
        assert world.place("a@x") == (True, True, True)

    def test_when_the_accounts_cannot_be_compared_nothing_is_copied(self) -> None:
        world = World(["a@x"])
        original = world.connect

        def connect(mail: Any, account: str) -> Any:
            if account == GMAIL:
                raise OSError("keychain busy")
            return original(mail, account)

        world.connect = connect  # type: ignore[method-assign]
        with pytest.raises(MailImapRequiredError, match="one account"):
            world.file(["a@x"])
        assert world.mail.scripts == []

    @pytest.mark.parametrize(
        ("host", "login"),
        [
            ("imap.googlemail.com", "me@x"),
            ("IMAP.GMAIL.COM", "ME@X"),
        ],
    )
    def test_one_gmail_login_spelled_two_ways_is_refused(
        self, host: str, login: str
    ) -> None:
        world = World(["a@x"])
        world.servers[ICLOUD].host = host
        world.servers[ICLOUD].login = login
        with pytest.raises(ValueError, match="same account"):
            world.file(["a@x"])

    def test_gmail_ignores_dots_and_its_second_domain(self) -> None:
        assert filing._identity("imap.gmail.com", "j.doe@googlemail.com") == (
            filing._identity("imap.googlemail.com", "jdoe@gmail.com")
        )
        assert filing._identity("imap.x.com", "j.doe@x.com") != (
            filing._identity("imap.x.com", "jdoe@x.com")
        )

    def test_two_messages_with_one_message_id_are_both_left(self) -> None:
        world = World(["a@x"])
        world.servers[GMAIL].folders["INBOX"].append("a@x")
        world.servers[GMAIL].folders[ALL_MAIL].append("a@x")
        result = world.file(["a@x"])
        assert _states(result) == ["filed_source_not_removed"]
        assert "only one was copied" in result["outcomes"][0]["detail"]
        assert world.servers[GMAIL].removals == []
        assert world.servers[GMAIL].folders["INBOX"] == ["a@x", "a@x"]

    def test_only_the_message_in_the_folder_loses_the_label(self) -> None:
        # All Mail holds a second, different message with the same
        # Message-ID that is not in the source folder. It must not be touched.
        world = World(["a@x"])
        world.servers[GMAIL].folders[ALL_MAIL].append("a@x")
        result = world.file(["a@x"])
        assert _states(result) == ["filed"]
        assert world.servers[GMAIL].removals == [("\\Inbox", ("a@x",))]

    def test_no_gmail_id_leaves_it(self) -> None:
        world = World(["a@x"])
        world.servers[GMAIL].no_gmail_id = True
        result = world.file(["a@x"])
        assert _states(result) == ["filed_source_not_removed"]
        assert world.servers[GMAIL].removals == []

    def test_an_unexpected_error_while_releasing_leaves_it(self) -> None:
        world = World(["a@x"])
        original = world.connect
        calls = {"n": 0}

        def connect(mail: Any, account: str) -> Any:
            if account == GMAIL:
                calls["n"] += 1
                if calls["n"] > 1:
                    raise MailAppleScriptError("Mail went away")
            return original(mail, account)

        world.connect = connect  # type: ignore[method-assign]
        result = world.file(["a@x"])
        assert _states(result) == ["filed_source_not_removed"]
        assert world.place("a@x") == (True, True, True)

    def test_inbox_uses_the_system_label(self) -> None:
        world = World(["a@x"])
        world.file(["a@x"])
        assert world.servers[GMAIL].removals == [("\\Inbox", ("a@x",))]

    def test_a_user_label_is_removed_by_name(self) -> None:
        world = World(["a@x"])
        world.servers[GMAIL].folders["Deals/Open"] = ["a@x"]
        world.local_ids["a@x"] = "100"
        result = world.file(["a@x"], source_mailbox="Deals/Open")
        assert _states(result) == ["filed"]
        assert world.servers[GMAIL].removals == [("Deals/Open", ("a@x",))]
        assert world.servers[GMAIL].folders["INBOX"] == ["a@x"]

    @pytest.mark.parametrize("folder", ["[Gmail]/Sent Mail", ALL_MAIL])
    def test_system_folders_are_never_unlabelled(self, folder: str) -> None:
        world = World(["a@x"])
        world.servers[GMAIL].folders[folder] = ["a@x"]
        result = world.file(["a@x"], source_mailbox=folder)
        assert _states(result) == ["filed_source_not_removed"]
        assert world.servers[GMAIL].removals == []

    def test_a_failed_removal_never_undoes_the_copy(self) -> None:
        world = World(["a@x"])
        world.servers[GMAIL].fail_folder = ALL_MAIL
        result = world.file(["a@x"])
        assert _states(result) == ["filed_source_not_removed"]
        assert world.place("a@x") == (True, True, True)


class TestBeforeAnything:
    def test_missing_destination_is_refused(self) -> None:
        world = World(["a@x"])
        del world.servers[ICLOUD].folders[DEST]
        with pytest.raises(MailMailboxNotFoundError):
            world.file(["a@x"])
        assert world.mail.scripts == []

    def test_destination_without_imap_is_refused(self) -> None:
        world = World(["a@x"])
        world.no_imap.add(ICLOUD)
        with pytest.raises(MailImapRequiredError):
            world.file(["a@x"])
        assert world.mail.scripts == []

    def test_one_account_under_two_names_is_refused(self) -> None:
        world = World(["a@x"])
        world.servers[ICLOUD].host = world.servers[GMAIL].host
        world.servers[ICLOUD].login = world.servers[GMAIL].login.upper()
        with pytest.raises(ValueError, match="same account"):
            world.file(["a@x"])
        assert world.mail.scripts == []

    def test_unreachable_destination_is_typed_and_nothing_is_copied(self) -> None:
        world = World(["a@x"])

        class Down:
            _host, _email = "h", "e"

            @contextlib.contextmanager
            def _session(self) -> Any:
                raise OSError("network down")
                yield

        original = world.connect
        world.connect = (  # type: ignore[method-assign]
            lambda mail, account: Down() if account == ICLOUD else original(mail, account)
        )
        with pytest.raises(MailImapRequiredError, match="could not be reached"):
            world.file(["a@x"])
        assert world.mail.scripts == []

    def test_no_ids(self) -> None:
        world = World([])
        assert world.file([]) == {"outcomes": [], "counts": {}}


class TestSameAccount:
    class _Mail:
        def __init__(self, table: dict[str, tuple[str, int, str]]) -> None:
            self.table = table

        def _resolve_imap_config(self, account: str) -> tuple[str, int, str]:
            return self.table[account]

    def test_same_text(self) -> None:
        assert filing.same_account(self._Mail({}), "iCloud", " icloud ")

    def test_name_and_uuid_of_one_account(self) -> None:
        mail = self._Mail({
            "work": ("imap.gmail.com", 993, "me@x.com"),
            "F07B": ("imap.gmail.com", 993, "ME@x.com"),
        })
        assert filing.same_account(mail, "work", "F07B")

    def test_different_accounts(self) -> None:
        mail = self._Mail({
            "work": ("imap.gmail.com", 993, "me@x.com"),
            "iCloud": ("imap.mail.me.com", 993, "me@icloud.com"),
        })
        assert not filing.same_account(mail, "work", "iCloud")

    def test_an_empty_login_is_not_an_identity(self) -> None:
        mail = self._Mail({
            "one": ("imap.x.com", 993, ""),
            "two": ("imap.x.com", 993, ""),
        })
        assert not filing.same_account(mail, "one", "two")

    def test_unknown_config_is_treated_as_different(self) -> None:
        mail = self._Mail({"work": ("", 993, "")})
        assert not filing.same_account(mail, "work", "other")


class TestARetryNeverCopiesTwice:
    """A call that timed out on the client may still be running, or its copy
    still on its way. Whatever calls again, from wherever, must not ask Mail
    for a second copy."""

    def test_a_call_made_while_the_first_is_still_copying_does_not_copy(self) -> None:
        world = World(["a@x"])
        world.copy_behaviour["a@x"] = "accepted_only"
        second: list[dict[str, Any]] = []
        world.during_copy = lambda: second.append(world.file(["a@x"]))
        world.file(["a@x"])
        assert len(world.copies()) == 1
        assert _states(second[0]) == ["copied_not_visible_yet"]

    def test_the_hold_outlives_a_server_restart(self) -> None:
        world = World(["a@x"])
        world.copy_behaviour["a@x"] = "timeout"
        world.file(["a@x"])
        # A new server process: nothing in memory, same data directory.
        world.requests = filing.CopyRequests(clock=lambda: world.wall)
        world.wall += 60
        result = world.file(["a@x"])
        assert len(world.copies()) == 1
        assert _states(result) == ["copied_not_visible_yet"]

    def test_the_hold_is_kept_by_server_not_by_how_the_account_is_named(self) -> None:
        world = World(["a@x"])
        world.aliases["F07B-UUID"] = ICLOUD
        world.copy_behaviour["a@x"] = "accepted_only"
        world.file(["a@x"], account=ICLOUD)
        world.file(["a@x"], account="F07B-UUID")
        assert len(world.copies()) == 1

    def test_a_lookup_that_failed_before_the_copy_holds_nothing(self) -> None:
        world = World(["a@x"])
        world.lookup_fails.add("a@x")
        assert _states(world.file(["a@x"])) == ["unknown"]
        assert world.copies() == []
        world.lookup_fails.clear()
        assert _states(world.file(["a@x"])) == ["filed"]
        assert len(world.copies()) == 1

    def test_the_hold_is_written_where_the_app_keeps_its_data(
        self, tmp_path: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("APPLE_MAIL_MCP_HOME", str(tmp_path / "home"))
        world = World(["a@x"])
        world.copy_behaviour["a@x"] = "accepted_only"
        world.file(["a@x"])
        held = tmp_path / "home" / "cross_account_copy_requests.json"
        assert "a@x" in held.read_text()
        world.servers[ICLOUD].folders[DEST].append("a@x")
        assert _states(world.file(["a@x"])) == ["already_in_destination"]
        assert len(world.copies()) == 1

    def test_a_call_that_looked_just_before_the_copy_showed_does_not_copy(
        self,
    ) -> None:
        # Call B searched the destination a moment before A's copy showed.
        # A then confirmed arrival. B's reservation must still find A's hold.
        world = World(["a@x"])
        world.file(["a@x"])
        assert world.place("a@x")[1]
        world.wall += 30
        key = (f"{world.servers[ICLOUD].host}\n{world.servers[ICLOUD].login}", DEST, "a@x")
        assert world.requests.reserve(key) == 30

    def test_threads_racing_for_one_message_get_one_go(self) -> None:
        requests = filing.CopyRequests()
        key = ("imap.other.example\nme@icloud", DEST, "a@x")
        answers: list[float | None] = []
        start = threading.Barrier(8)

        def race() -> None:
            start.wait()
            answers.append(requests.reserve(key))

        threads = [threading.Thread(target=race) for _ in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        assert answers.count(None) == 1

    def test_the_hold_runs_from_when_mail_answered(self) -> None:
        world = World(["a@x"])
        world.copy_behaviour["a@x"] = "timeout"
        # Mail took ten minutes over the copy script.
        world.during_copy = lambda: setattr(world, "wall", world.wall + 600)
        world.file(["a@x"])
        world.wall += filing.COPY_HOLD_SECONDS - 60
        world.file(["a@x"])
        assert len(world.copies()) == 1

    def test_a_copy_script_that_finds_no_message_holds_nothing(self) -> None:
        world = World(["a@x"])
        del world.by_local_id["100"]
        assert _states(world.file(["a@x"])) == ["not_found_in_source"]
        world.by_local_id["100"] = "a@x"
        assert _states(world.file(["a@x"])) == ["filed"]

    @pytest.mark.parametrize(
        "content", [b"{not json", b"\xff\xfe broken", b'{"server": 1}', b"7"]
    )
    def test_a_damaged_hold_record_copies_nothing(
        self, content: bytes, tmp_path: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("APPLE_MAIL_MCP_HOME", str(tmp_path))
        (tmp_path / "cross_account_copy_requests.json").write_bytes(content)
        world = World(["a@x"])
        result = world.file(["a@x"])
        assert _states(result) == ["unknown"]
        assert world.copies() == []

    def test_an_unreadable_hold_record_copies_nothing(
        self, tmp_path: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("APPLE_MAIL_MCP_HOME", str(tmp_path))
        (tmp_path / "cross_account_copy_requests.json").write_text("{not json")
        world = World(["a@x"])
        result = world.file(["a@x"])
        assert _states(result) == ["unknown"]
        assert "cross_account_copy_requests.json" in result["outcomes"][0]["detail"]
        assert world.copies() == []

    def test_a_data_directory_that_cannot_be_written_copies_nothing(
        self, tmp_path: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        blocker = tmp_path / "home"
        blocker.write_text("a file where the directory should be")
        monkeypatch.setenv("APPLE_MAIL_MCP_HOME", str(blocker))
        world = World(["a@x"])
        result = world.file(["a@x"])
        assert _states(result) == ["unknown"]
        assert world.copies() == []
        assert world.place("a@x") == (True, False, True)


class TestTheDestinationCheckFindsTheCopy:
    def test_a_copy_whose_header_has_no_angle_brackets_is_found(self) -> None:
        world = World(["a@x"])
        world.servers[ICLOUD].folders[DEST].append("a@x")
        world.servers[ICLOUD].written["a@x"] = "a@x"
        assert _states(world.file(["a@x"])) == ["already_in_destination"]
        assert world.copies() == []

    def test_a_longer_id_that_contains_this_one_is_not_taken_for_it(self) -> None:
        world = World(["a@x"])
        world.servers[ICLOUD].folders[DEST].append("za@x")
        assert _states(world.file(["a@x"])) == ["filed"]
        assert len(world.copies()) == 1

    def test_an_id_that_differs_only_in_case_is_not_taken_for_it(self) -> None:
        world = World(["Ab@x"])
        world.servers[ICLOUD].folders[DEST].append("ab@x")
        world.servers[ICLOUD].written["ab@x"] = "ab@x"
        assert _states(world.file(["Ab@x"])) == ["filed"]
        assert len(world.copies()) == 1

    def test_a_copy_marked_deleted_does_not_count(self) -> None:
        world = World(["a@x"])
        world.servers[ICLOUD].folders[DEST].append("a@x")
        world.servers[ICLOUD].deleted.add("a@x")
        world.copy_behaviour["a@x"] = "accepted_only"
        result = world.file(["a@x"])
        assert len(world.copies()) == 1
        assert _states(result) == ["copied_not_visible_yet"]
        assert world.place("a@x")[0]  # the original was not touched
