"""Unit tests for the list-driven move (fork-local, ``list_moves``).

A small in-memory IMAP server stands in for the real one, so every test can
ask the question that matters: after the call, which messages are where?
The property under test is that a listed message is moved only while the
copy being kept is verified, live, to hold everything it holds.
"""

from __future__ import annotations

import copy
import csv
import json
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from imapclient.exceptions import IMAPClientAbortError, IMAPClientError
from imapclient.response_types import Address, Envelope

from apple_mail_fast_mcp import list_moves as lm
from apple_mail_fast_mcp import query_moves as qm
from apple_mail_fast_mcp.exceptions import MailMailboxNotFoundError

WHEN = datetime(2026, 3, 1, 9, 0, tzinfo=timezone.utc)
ACCOUNT = "iCloud"
DEST = "_To Delete"
Part = tuple[str, str, int]  # kind, subtype, size; a subtype of "pdf" is a file


@dataclass
class Msg:
    message_id: str
    sender: str = "ann@example.com"
    subject: str = "Hello"
    when: datetime | None = WHEN
    size: int | None = 1000
    flags: set[bytes] = field(default_factory=lambda: {b"\\Seen"})
    parts: list[Part] | None = field(default_factory=lambda: [("text", "plain", 400)])
    # What a part holds, by part number. A part with no entry holds filler
    # of the size its structure states.
    bodies: dict[str, bytes] = field(default_factory=dict)
    # Transfer encoding by part number, where not the usual one.
    encodings: dict[str, str] = field(default_factory=dict)

    def body(self, section: str) -> bytes | None:
        if section in self.bodies:
            return self.bodies[section]
        if self.parts is None or not section.isdigit():
            return None
        index = int(section) - 1
        if not 0 <= index < len(self.parts):
            return None
        return b"x" * self.parts[index][2]

    def envelope(self) -> Envelope:
        mailbox, host = self.sender.split("@")
        who = Address(None, None, mailbox.encode(), host.encode())
        return Envelope(
            self.when, self.subject.encode(), (who,), (who,), (who,), None, None,
            None, None, f"<{self.message_id}>".encode() if self.message_id else None,
        )

    def structure(self) -> Any:
        if self.parts is None:
            return None
        leaves = [
            (
                kind.encode(), sub.encode(),
                (b"name", b"file.pdf") if sub == "pdf" else (b"charset", b"utf-8"),
                None, None,
                self.encodings.get(
                    str(number), "base64" if sub == "pdf" else "7bit"
                ).encode(),
                size,
            )
            for number, (kind, sub, size) in enumerate(self.parts, start=1)
        ]
        return leaves[0] if len(leaves) == 1 else (leaves, b"mixed")


class Server:
    """Mailboxes of one account, and a record of everything that changed."""

    def __init__(self, capabilities: tuple[bytes, ...] = (b"IMAP4REV1", b"UIDPLUS")) -> None:
        self.capabilities = capabilities
        self.boxes: dict[str, dict[int, Msg]] = {DEST: {}}
        self.validity: dict[str, int] = {DEST: 900}
        self.next_uid: dict[str, int] = {DEST: 5000}
        self.selected: str | None = None
        self.copies: list[tuple[str, list[int]]] = []
        self.expunged: list[tuple[str, list[int]]] = []
        self.moved: list[tuple[str, list[int]]] = []
        self.fetches = 0
        self.body_fetches = 0
        self.answers_bodies = True
        self.before: dict[str, Callable[..., None]] = {}
        self._imap = SimpleNamespace(untagged_responses={})

    def box(self, name: str, messages: dict[int, Msg], validity: int = 7) -> None:
        self.boxes[name] = messages
        self.validity[name] = validity
        self.next_uid[name] = max(messages, default=0) + 1

    def _hook(self, name: str, *args: Any) -> None:
        if name in self.before:
            self.before[name](*args)

    # -- the parts of imapclient the tools use --------------------------------
    def select_folder(self, name: str, readonly: bool = False) -> dict[bytes, int]:
        if name not in self.boxes:
            raise IMAPClientError(f"no mailbox {name}")
        self.selected = name
        return {b"UIDVALIDITY": self.validity[name]}

    def folder_exists(self, name: str) -> bool:
        return name in self.boxes

    def folder_status(self, name: str, items: list[str]) -> dict[bytes, int]:
        return {b"UIDVALIDITY": self.validity[name], b"UIDNEXT": self.next_uid[name]}

    def _here(self) -> dict[int, Msg]:
        assert self.selected is not None
        return self.boxes[self.selected]

    def search(self, criteria: list[Any]) -> list[int]:
        assert criteria[0] == "UID", criteria
        here = self._here()
        token = str(criteria[1])
        if ":" in token:
            low, high = (int(part) for part in token.split(":"))
            found = [u for u in here if low <= u <= high]
        else:
            found = [u for u in (int(t) for t in token.split(",")) if u in here]
        if "UNDELETED" in criteria:
            found = [u for u in found if b"\\Deleted" not in here[u].flags]
        return sorted(set(found))

    def fetch(self, uids: list[int], items: list[str]) -> dict[int, dict[bytes, Any]]:
        self.fetches += 1
        self._hook("fetch")
        out: dict[int, dict[bytes, Any]] = {}
        for uid in uids:
            msg = self._here().get(uid)
            if msg is None:
                continue
            out[uid] = {b"ENVELOPE": msg.envelope()}
            if "RFC822.SIZE" in items:
                out[uid][b"RFC822.SIZE"] = msg.size
                out[uid][b"FLAGS"] = tuple(msg.flags)
                out[uid][b"BODYSTRUCTURE"] = msg.structure()
            for item in items:
                if not item.startswith("BODY.PEEK["):
                    continue
                section = item[len("BODY.PEEK["):-1]
                content = msg.body(section)
                if self.answers_bodies and content is not None:
                    out[uid][f"BODY[{section}]".encode()] = content
        if any(item.startswith("BODY.PEEK[") for item in items):
            self.body_fetches += 1
        return out

    def copy(self, uids: list[int], destination: str) -> list[None]:
        self._hook("copy", uids)
        assert self.selected is not None
        new: list[int] = []
        for uid in uids:
            landed = self.next_uid[destination]
            self.next_uid[destination] += 1
            self.boxes[destination][landed] = copy.deepcopy(self._here()[uid])
            new.append(landed)
        self.copies.append((self.selected, list(uids)))
        self._imap.untagged_responses["COPYUID"] = [
            b"%d %s %s" % (
                self.validity[destination],
                ",".join(map(str, uids)).encode(),
                ",".join(map(str, new)).encode(),
            )
        ]
        return [None]

    def add_flags(self, uids: list[int], flags: list[bytes], silent: bool = False) -> None:
        self._hook("add_flags", uids)
        for uid in uids:
            self._here()[uid].flags.update(flags)

    def uid_expunge(self, uids: list[int]) -> None:
        assert self.selected is not None
        gone = [u for u in uids if b"\\Deleted" in self._here()[u].flags]
        for uid in gone:
            del self._here()[uid]
        self.expunged.append((self.selected, gone))

    def move(self, uids: list[int], destination: str) -> None:
        assert self.selected is not None
        for uid in uids:
            landed = self.next_uid[destination]
            self.next_uid[destination] += 1
            self.boxes[destination][landed] = self._here().pop(uid)
        self.moved.append((self.selected, list(uids)))


class Connector:
    def __init__(self, server: Server) -> None:
        self.server = server
        self._host = "imap.mail.me.com"
        self._email = "me@icloud.com"

    @contextmanager
    def _session(self) -> Iterator[Server]:
        yield self.server

    @staticmethod
    def _has_capability(client: Server, name: bytes) -> bool:
        return name in client.capabilities


def pair(uid: int, keep: int, mid: str = "", **changes: Any) -> dict[int, Msg]:
    """A message to move and the copy to keep, the same unless told otherwise."""
    mid = mid or f"m{uid}@x"
    return {uid: Msg(mid, **changes), keep: Msg(mid)}


def write(tmp_path: Path, rows: list[dict[str, Any]], name: str = "list.csv") -> Path:
    path = tmp_path / name
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=[*lm.COLUMNS, "note"])
        writer.writeheader()
        for row in rows:
            writer.writerow(row)
    return path


def row(uid: int, keep: int, mailbox: str = "News", mid: str = "", **over: Any) -> dict[str, Any]:
    return {
        "account": ACCOUNT, "mailbox": mailbox, "uidvalidity": 7, "uid": uid,
        "message_id": mid or f"m{uid}@x", "keep_uid": keep, "note": "ignored", **over,
    }


class World:
    """A server holding ``News`` with the given pairs, and a list naming them."""

    def __init__(
        self, tmp_path: Path, pairs: list[tuple[int, int]], **server: Any
    ) -> None:
        self.tmp_path = tmp_path
        self.server = Server(**server)
        messages: dict[int, Msg] = {}
        for uid, keep in pairs:
            messages.update(pair(uid, keep))
        messages[999] = Msg("bystander@x")
        self.server.box("News", messages)
        self.connector = Connector(self.server)
        self.store = lm.ListStore()
        self.rows = [row(uid, keep) for uid, keep in pairs]
        self.journal = tmp_path / "journal.json"
        self.receipts = tmp_path / "receipts.jsonl"

    @property
    def news(self) -> dict[int, Msg]:
        return self.server.boxes["News"]

    def preview(self, **over: Any) -> dict[str, Any]:
        args: dict[str, Any] = {
            "account": ACCOUNT,
            "list_file": write(self.tmp_path, self.rows),
            "destination_mailbox": DEST,
            "journal_path": self.journal,
        }
        args.update(over)
        return lm.preview(self.connector, self.store, **args)

    def commit(self, preview_id: str, max_count: int = 5000, **over: Any) -> dict[str, Any]:
        return lm.commit(
            self.connector, self.store, preview_id=preview_id, max_count=max_count,
            receipts_path=self.receipts, journal_path=self.journal, **over,
        )

    def run(self) -> dict[str, Any]:
        return self.commit(self.preview()["preview_id"])


# ------------------------------------------------------------- the list file


class TestListFile:
    def read(self, tmp_path: Path, rows: list[dict[str, Any]]) -> list[lm.Row]:
        return lm.read_list(write(tmp_path, rows), ACCOUNT)

    def test_reads_rows_and_ignores_other_columns(self, tmp_path: Path) -> None:
        rows = self.read(tmp_path, [row(1, 2), row(3, 4, mailbox="Old/2019")])
        assert [(r.mailbox, r.uid, r.keep_uid) for r in rows] == [
            ("News", 1, 2), ("Old/2019", 3, 4),
        ]
        assert rows[0].message_id == "m1@x"

    def test_mailbox_name_keeps_its_spaces(self, tmp_path: Path) -> None:
        # " Project Support" is a real mailbox; trimmed, it names none.
        rows = self.read(tmp_path, [row(1, 2, mailbox=" Project Support/Tax ")])
        assert rows[0].mailbox == " Project Support/Tax "

    def test_mailbox_name_of_spaces_only_is_refused(self, tmp_path: Path) -> None:
        with pytest.raises(ValueError, match="mailbox is empty"):
            self.read(tmp_path, [row(1, 2, mailbox="   ")])

    def test_missing_column(self, tmp_path: Path) -> None:
        path = tmp_path / "list.csv"
        path.write_text("account,mailbox,uid\niCloud,News,1\n", encoding="utf-8")
        with pytest.raises(ValueError, match="missing columns"):
            lm.read_list(path, ACCOUNT)

    def test_path_rules_are_the_label_lists(self, tmp_path: Path) -> None:
        with pytest.raises(ValueError, match="full path"):
            lm.read_list(Path("list.csv"), ACCOUNT)
        other = tmp_path / "list.txt"
        other.write_text("x")
        with pytest.raises(ValueError, match=r"\.csv"):
            lm.read_list(other, ACCOUNT)

    def test_a_row_for_another_account_is_refused(self, tmp_path: Path) -> None:
        with pytest.raises(ValueError, match="line 3: account"):
            self.read(tmp_path, [row(1, 2), row(3, 4, account="Work")])

    def test_duplicate_row(self, tmp_path: Path) -> None:
        with pytest.raises(ValueError, match="line 3: .*listed twice"):
            self.read(tmp_path, [row(1, 2), row(1, 2)])

    def test_one_message_with_two_keep_copies(self, tmp_path: Path) -> None:
        with pytest.raises(ValueError, match="line 3: .*two different keep"):
            self.read(tmp_path, [row(1, 2), row(1, 5)])

    def test_empty_message_id(self, tmp_path: Path) -> None:
        with pytest.raises(ValueError, match="line 2: message_id"):
            self.read(tmp_path, [row(1, 2, message_id="  ")])
        with pytest.raises(ValueError, match="line 2: message_id"):
            self.read(tmp_path, [row(1, 2, message_id="<>")])

    def test_two_uidvalidities_for_one_mailbox(self, tmp_path: Path) -> None:
        with pytest.raises(ValueError, match="line 3: .*uidvalidity"):
            self.read(tmp_path, [row(1, 2), row(3, 4, uidvalidity=8)])

    def test_keep_is_the_message_itself(self, tmp_path: Path) -> None:
        with pytest.raises(ValueError, match="line 2: keep_uid is the message"):
            self.read(tmp_path, [row(1, 1)])

    def test_a_keep_copy_that_is_itself_listed(self, tmp_path: Path) -> None:
        # "1 keep 2" and "2 keep 1" would move both copies.
        with pytest.raises(ValueError, match="keep_uid 2 .* is itself a row to move"):
            self.read(tmp_path, [row(1, 2), row(2, 1)])
        with pytest.raises(ValueError, match="is itself a row to move"):
            self.read(tmp_path, [row(1, 2), row(2, 3)])

    def test_the_same_numbers_in_another_mailbox_are_fine(self, tmp_path: Path) -> None:
        assert len(self.read(tmp_path, [row(1, 2), row(2, 1, mailbox="Other")])) == 2

    @pytest.mark.parametrize(
        "mailbox", ["Drafts", "Trash", "Junk", "Deleted Messages", "_To Delete/Old", "INBOX/Drafts"]
    )
    def test_sources_that_are_not_filing_folders(self, tmp_path: Path, mailbox: str) -> None:
        with pytest.raises(ValueError, match="line 2: mailbox"):
            self.read(tmp_path, [row(1, 2, mailbox=mailbox)])

    def test_too_many_rows(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(lm, "ROW_CEILING", 2)
        with pytest.raises(ValueError, match="more than 2 rows"):
            self.read(tmp_path, [row(1, 2), row(3, 4), row(5, 6)])

    def test_bad_numbers(self, tmp_path: Path) -> None:
        with pytest.raises(ValueError, match="line 2: keep_uid"):
            self.read(tmp_path, [row(1, 0)])

    def test_no_rows(self, tmp_path: Path) -> None:
        with pytest.raises(ValueError, match="no rows"):
            self.read(tmp_path, [])


# ------------------------------------------------------------------ preview


class TestPreview:
    def test_reports_and_changes_nothing(self, tmp_path: Path) -> None:
        world = World(tmp_path, [(1, 2), (3, 4)])
        before = copy.deepcopy(world.server.boxes)
        out = world.preview()
        assert out["rows"] == 2
        assert out["to_move"] == 2
        assert out["left_out"] == {}
        assert out["rows_not_reached"] == 0
        assert out["preview_id"]
        assert out["expires_in_seconds"] == int(lm.PREVIEW_TTL_SECONDS)
        assert out["samples"][0] == {
            "mailbox": "News", "uid": 1, "keep_uid": 2,
            "subject": "Hello", "sender": "ann@example.com",
        }
        assert world.server.boxes == before
        assert world.server.copies == world.server.expunged == world.server.moved == []

    def left(self, tmp_path: Path, change: Callable[[World], None]) -> dict[str, Any]:
        world = World(tmp_path, [(1, 2), (3, 4)])
        change(world)
        out = world.preview()
        assert out["to_move"] == 1  # the untouched pair still qualifies
        return out

    @pytest.mark.parametrize(
        ("reason", "change"),
        [
            ("stale", lambda w: w.news.pop(1)),
            ("stale", lambda w: w.news[1].flags.add(b"\\Deleted")),
            ("stale", lambda w: setattr(w.news[1], "message_id", "other@x")),
            ("keep_missing", lambda w: w.news.pop(2)),
            ("keep_missing", lambda w: w.news[2].flags.add(b"\\Deleted")),
            ("keep_differs", lambda w: setattr(w.news[2], "message_id", "other@x")),
            ("keep_differs", lambda w: setattr(w.news[2], "sender", "bob@example.com")),
            ("keep_differs", lambda w: setattr(w.news[2], "subject", "Goodbye")),
            ("keep_differs", lambda w: setattr(w.news[2], "when", WHEN + timedelta(seconds=1))),
            ("keep_differs", lambda w: setattr(w.news[2], "when", None)),
            ("size_unknown", lambda w: setattr(w.news[2], "size", None)),
            ("size_unknown", lambda w: setattr(w.news[1], "size", 0)),
            ("keep_smaller", lambda w: setattr(w.news[2], "size", 999)),
            ("keep_parts_differ", lambda w: setattr(w.news[2], "parts", None)),
            (
                "keep_parts_differ",
                lambda w: setattr(w.news[2], "parts", [("text", "plain", 399)]),
            ),
            (
                "keep_parts_differ",
                lambda w: setattr(w.news[2], "parts", [("text", "html", 400)]),
            ),
        ],
    )
    def test_each_reason_a_row_is_left_out(
        self, tmp_path: Path, reason: str, change: Callable[[World], None]
    ) -> None:
        out = self.left(tmp_path, change)
        assert out["left_out"] == {reason: 1}
        assert out["left_out_uids"] == {reason: [{"mailbox": "News", "uid": 1}]}

    def test_the_same_size_passes_and_one_byte_less_does_not(self, tmp_path: Path) -> None:
        world = World(tmp_path, [(1, 2)])
        assert world.preview()["to_move"] == 1
        world.news[2].size = 1001
        assert world.preview()["to_move"] == 1
        world.news[2].size = 999
        assert world.preview()["to_move"] == 0

    def test_bigger_does_not_stand_in_for_having_everything(self, tmp_path: Path) -> None:
        # The copy to keep is larger overall but has lost the attached file.
        world = World(tmp_path, [(1, 2)])
        world.news[1].parts = [("text", "plain", 400), ("application", "pdf", 300)]
        world.news[2].parts = [("text", "plain", 5000)]
        world.news[2].size = 9000
        assert world.preview()["left_out"] == {"keep_parts_differ": 1}

    def test_a_keep_copy_with_larger_parts_passes(self, tmp_path: Path) -> None:
        world = World(tmp_path, [(1, 2)])
        for uid, extra in ((1, 0), (2, 7)):
            world.news[uid].parts = [
                ("text", "plain", 400 + extra), ("application", "pdf", 300 + extra),
            ]
        assert world.preview()["to_move"] == 1

    def test_read_and_flag_state_that_would_be_lost_is_reported(self, tmp_path: Path) -> None:
        world = World(tmp_path, [(1, 2), (3, 4), (5, 6)])
        world.news[1].flags = {b"\\Seen", b"\\Flagged"}
        world.news[3].flags = set()
        world.news[5].flags = {b"\\Flagged"}
        world.news[6].flags = {b"\\Flagged"}
        out = world.preview()
        assert out["to_move"] == 3
        assert out["state_only_on_moved"] == {
            "flagged": [{"mailbox": "News", "uid": 1}],
            "unread": [{"mailbox": "News", "uid": 3}],
        }

    def test_several_mailboxes_and_a_rebuilt_one(self, tmp_path: Path) -> None:
        world = World(tmp_path, [(1, 2)])
        world.server.box("Old", pair(1, 2, mid="old1@x"))
        world.server.box("Rebuilt", pair(1, 2, mid="r1@x"), validity=8)
        world.rows += [
            row(1, 2, mailbox="Old", mid="old1@x"),
            row(1, 2, mailbox="Rebuilt", mid="r1@x"),
        ]
        out = world.preview()
        assert out["mailboxes"] == 3
        assert out["to_move"] == 2
        assert out["left_out"] == {"stale": 1}
        assert out["left_out_uids"]["stale"] == [{"mailbox": "Rebuilt", "uid": 1}]

    def test_a_mailbox_that_is_gone_leaves_its_rows_out(self, tmp_path: Path) -> None:
        world = World(tmp_path, [(1, 2)])
        world.rows.append(row(1, 2, mailbox="Gone"))
        out = world.preview()
        assert out["to_move"] == 1
        assert out["left_out"] == {"stale": 1}

    def test_out_of_time_says_how_many_rows_were_not_reached(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(lm, "FETCH_ROWS", 1)
        world = World(tmp_path, [(1, 2), (3, 4), (5, 6)])
        ticks = iter(range(0, 1000, 15))
        out = world.preview(time_budget=20.0, clock=lambda: float(next(ticks)))
        assert out["to_move"] + out["rows_not_reached"] == 3
        assert out["rows_not_reached"] >= 1
        assert out["preview_id"]

    def test_nothing_qualifying_issues_no_id(self, tmp_path: Path) -> None:
        world = World(tmp_path, [(1, 2)])
        world.news.pop(2)
        out = world.preview()
        assert out["to_move"] == 0
        assert out["preview_id"] is None

    def test_gmail_is_refused(self, tmp_path: Path) -> None:
        world = World(tmp_path, [(1, 2)], capabilities=(b"IMAP4REV1", b"MOVE", b"X-GM-EXT-1"))
        with pytest.raises(qm.QueryMoveUnsupportedError):
            world.preview()

    def test_missing_destination(self, tmp_path: Path) -> None:
        world = World(tmp_path, [(1, 2)])
        with pytest.raises(MailMailboxNotFoundError):
            world.preview(destination_mailbox="Nowhere")

    def test_destination_that_is_also_a_source(self, tmp_path: Path) -> None:
        world = World(tmp_path, [(1, 2)])
        with pytest.raises(ValueError, match="differ"):
            world.preview(destination_mailbox="news")

    def test_only_fetched_data_for_a_message_that_exists_counts(self, tmp_path: Path) -> None:
        # A reply keyed by a number that is not a live UID proves nothing.
        world = World(tmp_path, [(1, 2)])
        ghost = world.news.pop(2)
        real_fetch = world.server.fetch

        def fetch(uids: list[int], items: list[str]) -> dict[int, dict[bytes, Any]]:
            out = real_fetch(uids, items)
            out[2] = {
                b"ENVELOPE": ghost.envelope(), b"RFC822.SIZE": 1000,
                b"FLAGS": (), b"BODYSTRUCTURE": ghost.structure(),
            }
            return out

        world.server.fetch = fetch  # type: ignore[method-assign]
        assert world.preview()["left_out"] == {"keep_missing": 1}


# ------------------------------------------------------------------- commit


class TestCommit:
    def test_moves_exactly_the_listed_messages(self, tmp_path: Path) -> None:
        world = World(tmp_path, [(1, 2), (3, 4)])
        out = world.run()
        assert out["outcome"] == "complete"
        assert out["moved"] == 2
        assert out["remaining"] == 0
        assert sorted(world.news) == [2, 4, 999]
        assert world.server.expunged == [("News", [1, 3])]
        assert sorted(m.message_id for m in world.server.boxes[DEST].values()) == [
            "m1@x", "m3@x",
        ]
        assert b"\\Deleted" not in world.news[2].flags | world.news[999].flags

    def test_a_server_with_move_uses_it(self, tmp_path: Path) -> None:
        world = World(tmp_path, [(1, 2)], capabilities=(b"IMAP4REV1", b"MOVE"))
        assert world.run()["moved"] == 1
        assert world.server.moved == [("News", [1])]
        assert sorted(world.news) == [2, 999]

    def test_a_keep_copy_that_vanishes_after_the_preview(self, tmp_path: Path) -> None:
        world = World(tmp_path, [(1, 2), (3, 4)])
        preview_id = world.preview()["preview_id"]
        del world.news[2]
        out = world.commit(preview_id)
        assert out["moved"] == 1
        assert out["left_out_now"] == {"keep_missing": 1}
        assert out["left_out_now_uids"] == {"keep_missing": [{"mailbox": "News", "uid": 1}]}
        assert 1 in world.news and 3 not in world.news
        assert world.server.copies == [("News", [3])]

    def test_a_keep_copy_that_shrinks_after_the_preview(self, tmp_path: Path) -> None:
        world = World(tmp_path, [(1, 2)])
        preview_id = world.preview()["preview_id"]
        world.news[2] = Msg("m1@x", size=10, parts=[("text", "plain", 5)])
        out = world.commit(preview_id)
        assert out["moved"] == 0
        assert out["left_out_now"] == {"keep_smaller": 1}
        assert 1 in world.news
        assert world.server.copies == []

    def test_a_message_already_gone_is_counted_not_copied(self, tmp_path: Path) -> None:
        world = World(tmp_path, [(1, 2), (3, 4)])
        preview_id = world.preview()["preview_id"]
        del world.news[1]
        out = world.commit(preview_id)
        assert out["moved"] == 1
        assert out["already_gone"] == 1

    def test_max_count_too_small_moves_nothing(self, tmp_path: Path) -> None:
        world = World(tmp_path, [(1, 2), (3, 4)])
        preview_id = world.preview()["preview_id"]
        with pytest.raises(qm.PreviewTooLargeError):
            world.commit(preview_id, max_count=1)
        assert world.server.copies == []

    def test_unknown_preview(self, tmp_path: Path) -> None:
        world = World(tmp_path, [(1, 2)])
        with pytest.raises(qm.PreviewNotFoundError):
            world.commit("nope")

    def test_several_mailboxes(self, tmp_path: Path) -> None:
        world = World(tmp_path, [(1, 2)])
        world.server.box("Old", pair(1, 2, mid="old1@x"))
        world.rows.append(row(1, 2, mailbox="Old", mid="old1@x"))
        out = world.run()
        assert out["moved"] == 2
        assert out["outcome"] == "complete"
        assert sorted(world.server.boxes["Old"]) == [2]
        assert [m["mailbox"] for m in out["mailboxes"]] == ["News", "Old"]

    def test_a_mailbox_rebuilt_after_the_preview_is_left(self, tmp_path: Path) -> None:
        world = World(tmp_path, [(1, 2)])
        world.server.box("Old", pair(1, 2, mid="old1@x"))
        world.rows.append(row(1, 2, mailbox="Old", mid="old1@x"))
        preview_id = world.preview()["preview_id"]
        world.server.validity["News"] = 8
        out = world.commit(preview_id)
        assert out["moved"] == 1
        assert out["left_out_now"] == {"stale": 1}
        assert sorted(world.news) == [1, 2, 999]

    def test_out_of_time_says_what_is_left_and_carries_on(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(qm, "MOVE_CHUNK", 1)
        world = World(tmp_path, [(1, 2), (3, 4), (5, 6)])
        world.store = lm.ListStore()
        preview_id = world.preview()["preview_id"]
        ticks = iter(range(0, 10_000, 15))
        first = world.commit(
            preview_id, time_budget=20.0, clock=lambda: float(next(ticks))
        )
        assert first["outcome"] == "more"
        assert 0 < first["moved"] < 3
        assert first["remaining"] == 3 - first["moved"]
        second = world.commit(preview_id)
        assert second["outcome"] == "complete"
        assert sorted(world.news) == [2, 4, 6, 999]
        with pytest.raises(qm.PreviewNotFoundError):
            world.commit(preview_id)

    def test_the_receipt_names_the_keep_copy(self, tmp_path: Path) -> None:
        world = World(tmp_path, [(1, 2)])
        world.run()
        record = json.loads(world.receipts.read_text().splitlines()[0])
        assert record["source_uids"] == [1]
        assert record["keep_uids"] == {"1": 2}
        assert record["source_mailbox"] == "News"

    def test_the_account_resolving_elsewhere_moves_nothing(self, tmp_path: Path) -> None:
        world = World(tmp_path, [(1, 2)])
        preview_id = world.preview()["preview_id"]
        world.connector._email = "someone@else"
        with pytest.raises(qm.SelectionStaleError):
            world.commit(preview_id)
        assert world.server.copies == []


# -------------------------------------------------------- interrupted moves


class TestInterrupted:
    def interrupt(self, tmp_path: Path) -> World:
        """A commit whose connection breaks after the copy, before the removal."""
        world = World(tmp_path, [(1, 2)])
        preview_id = world.preview()["preview_id"]

        def fail(uids: list[int]) -> None:
            raise IMAPClientAbortError("connection lost")

        world.server.before["add_flags"] = fail
        out = world.commit(preview_id)
        assert out["outcome"] == "failed"
        assert 1 in world.news  # the original was not removed
        del world.server.before["add_flags"]
        (record,) = json.loads(world.journal.read_text())
        assert record["stage"] == "copied"
        assert record["keep"] == {"1": 2}
        assert record["message_ids"] == {"1": "m1@x"}
        return world

    def test_the_next_commit_finishes_it_without_copying_again(self, tmp_path: Path) -> None:
        world = self.interrupt(tmp_path)
        out = world.run()
        assert out["resumed"] == 1
        assert sorted(world.news) == [2, 999]
        assert world.server.copies == [("News", [1])]
        assert json.loads(world.journal.read_text()) == []

    def test_it_is_not_finished_when_the_keep_copy_has_gone(self, tmp_path: Path) -> None:
        world = self.interrupt(tmp_path)
        world.rows.append(row(3, 4))
        world.news.update(pair(3, 4))
        del world.news[2]
        out = world.run()
        assert "resumed" not in out
        assert 1 in world.news  # still there: its keep copy no longer exists
        assert 3 not in world.news  # the rest of the list still moved
        assert len(json.loads(world.journal.read_text())) == 1

    def test_move_by_query_does_not_finish_it_either(self, tmp_path: Path) -> None:
        # The other bulk tool settles leftovers on the same mailbox. It must
        # apply the same check before removing an original.
        world = self.interrupt(tmp_path)
        del world.news[2]
        store = qm.PreviewStore()
        preview_id = store.put(
            account=ACCOUNT, source_mailbox="News", destination_mailbox=DEST,
            uidvalidity=7, uids=[], selector={},
            identity=(world.connector._host, world.connector._email),
        )
        out = qm.commit(
            world.connector, store, preview_id=preview_id, max_count=10,
            journal_path=world.journal,
        )
        assert "resumed" not in out
        assert 1 in world.news

    def test_move_by_query_finishes_it_when_the_keep_copy_holds(self, tmp_path: Path) -> None:
        world = self.interrupt(tmp_path)
        store = qm.PreviewStore()
        preview_id = store.put(
            account=ACCOUNT, source_mailbox="News", destination_mailbox=DEST,
            uidvalidity=7, uids=[], selector={},
            identity=(world.connector._host, world.connector._email),
        )
        out = qm.commit(
            world.connector, store, preview_id=preview_id, max_count=10,
            journal_path=world.journal,
        )
        assert out["resumed"] == 1
        assert 1 not in world.news

    def test_a_preview_offers_to_settle_even_with_nothing_left_to_move(
        self, tmp_path: Path
    ) -> None:
        world = self.interrupt(tmp_path)
        # The removal got as far as flagging before it was cut off.
        world.news[1].flags.add(b"\\Deleted")
        out = world.preview()
        assert out["to_move"] == 0
        assert out["interrupted_pending"] == 1
        assert out["preview_id"]
        done = world.commit(out["preview_id"])
        assert done["resumed"] == 1
        assert 1 not in world.news


class TestReviewHardening:
    @pytest.mark.parametrize("damage", [{"keep": {}}, {"keep": None}, {"message_ids": {}}])
    def test_a_damaged_list_record_is_never_finished_unchecked(
        self, tmp_path: Path, damage: dict[str, Any]
    ) -> None:
        world = TestInterrupted().interrupt(tmp_path)
        (record,) = json.loads(world.journal.read_text())
        record.update(damage)
        world.journal.write_text(json.dumps([record]))
        out = world.run()
        assert "resumed" not in out
        assert 1 in world.news

    def test_a_keep_copy_flagged_deleted_between_search_and_fetch(
        self, tmp_path: Path
    ) -> None:
        world = World(tmp_path, [(1, 2)])
        world.server.before["fetch"] = lambda: world.news[2].flags.add(b"\\Deleted")
        assert world.preview()["left_out"] == {"keep_missing": 1}

    def test_a_rebuilt_mailbox_is_still_reported_when_a_later_one_fails(
        self, tmp_path: Path
    ) -> None:
        world = World(tmp_path, [(1, 2)])
        world.server.box("Old", pair(1, 2, mid="old1@x"))
        world.rows.append(row(1, 2, mailbox="Old", mid="old1@x"))
        preview_id = world.preview()["preview_id"]
        world.server.validity["News"] = 8
        world.journal.write_text("not json")
        out = world.commit(preview_id)
        assert out["outcome"] == "failed"
        assert out["left_out_now"] == {"stale": 1}
        assert out["moved"] == 0
        assert world.server.copies == []

    def test_a_run_of_rebuilt_mailboxes_does_not_outlast_the_budget(
        self, tmp_path: Path
    ) -> None:
        world = World(tmp_path, [(1, 2)])
        world.rows = []
        for name in ("A", "B", "C"):
            world.server.box(name, pair(1, 2, mid=f"{name}@x"), validity=8)
            world.rows.append(row(1, 2, mailbox=name, mid=f"{name}@x"))
        ticks = iter(range(0, 1000, 15))
        out = world.preview(time_budget=20.0, clock=lambda: float(next(ticks)))
        assert out["left_out"]["stale"] + out["rows_not_reached"] == 3
        assert out["rows_not_reached"] >= 1


def shorter_keep(world: World, uid: int = 1, keep: int = 2) -> None:
    """The keep copy holds the same file, stored without its last line break.

    Seen on real mail: the copy a server stored itself ends each part two
    bytes sooner than the one a mail program appended.
    """
    stored = b"QUJDREVGR0g="  # one line of base64
    for number, tail in ((uid, b"\r\n"), (keep, b"")):
        message = world.news[number]
        message.parts = [("text", "plain", 400), ("application", "pdf", len(stored + tail))]
        message.bodies = {"2": stored + tail}
    world.news[keep].size = 1500  # larger overall: its headers are longer


class TestContentCheck:
    """A keep copy with a smaller part passes only if the part holds the same."""

    def test_the_same_file_stored_two_bytes_shorter_passes(self, tmp_path: Path) -> None:
        world = World(tmp_path, [(1, 2), (3, 4)])
        shorter_keep(world)
        out = world.preview()
        assert out["to_move"] == 2
        assert out["left_out"] == {}
        assert out["passed_by_content"] == [{"mailbox": "News", "uid": 1}]

    def test_rows_that_needed_no_reading_are_not_listed(self, tmp_path: Path) -> None:
        world = World(tmp_path, [(1, 2)])
        out = world.preview()
        assert out["passed_by_content"] == []
        assert world.server.body_fetches == 0

    def test_text_that_differs_only_in_its_last_line_break_passes(
        self, tmp_path: Path
    ) -> None:
        world = World(tmp_path, [(1, 2)])
        world.news[1].parts = [("text", "plain", 9)]
        world.news[1].bodies = {"1": b"Hello\r\n\r\n"}
        world.news[2].parts = [("text", "plain", 7)]
        world.news[2].bodies = {"1": b"Hello\r\n"}
        assert world.preview()["to_move"] == 1

    def test_a_file_that_holds_something_else_is_refused(self, tmp_path: Path) -> None:
        world = World(tmp_path, [(1, 2)])
        shorter_keep(world)
        world.news[2].bodies = {"2": b"QUJDREVGR0c="}  # same length, another file
        out = world.preview()
        assert out["to_move"] == 0
        assert out["left_out"] == {"keep_parts_differ": 1}
        assert out["passed_by_content"] == []

    def test_a_file_cut_short_is_refused(self, tmp_path: Path) -> None:
        world = World(tmp_path, [(1, 2)])
        shorter_keep(world)
        world.news[2].parts = [("text", "plain", 400), ("application", "pdf", 8)]
        world.news[2].bodies = {"2": b"QUJDREVG"}
        assert world.preview()["left_out"] == {"keep_parts_differ": 1}

    def test_a_part_that_does_not_come_back_whole_is_no_verdict(
        self, tmp_path: Path
    ) -> None:
        # The keep copy answers with the very same file, but one byte
        # short of the size its structure states: only the length rule
        # stands between this and a pass.
        world = World(tmp_path, [(1, 2)])
        shorter_keep(world)
        world.news[2].parts = [("text", "plain", 400), ("application", "pdf", 13)]
        out = world.preview()
        assert out["to_move"] == 0 and out["left_out"] == {}
        assert out["rows_not_reached"] == 1
        world.preview()
        assert world.server.body_fetches == 2  # not remembered: read again

    def test_text_that_lost_a_line_is_refused(self, tmp_path: Path) -> None:
        world = World(tmp_path, [(1, 2)])
        world.news[1].parts = [("text", "plain", 14)]
        world.news[1].bodies = {"1": b"Hello\r\nWorld\r\n"}
        world.news[2].parts = [("text", "plain", 7)]
        world.news[2].bodies = {"1": b"Hello\r\n"}
        world.news[2].size = 1500
        assert world.preview()["left_out"] == {"keep_parts_differ": 1}

    def test_a_file_may_not_differ_even_in_blank_space(self, tmp_path: Path) -> None:
        # The allowance for line endings is for the message text only.
        world = World(tmp_path, [(1, 2)])
        for uid, content in ((1, b"Hello  \r\n"), (2, b"Hello\r\n")):
            world.news[uid].parts = [("text", "plain", 400), ("text", "pdf", len(content))]
            world.news[uid].bodies = {"2": content}
            world.news[uid].encodings = {"2": "7bit"}
        world.news[2].size = 1500
        assert world.preview()["left_out"] == {"keep_parts_differ": 1}

    def test_the_second_of_two_smaller_parts_decides_too(self, tmp_path: Path) -> None:
        world = World(tmp_path, [(1, 2)])
        same, other = b"QUJDREVGR0g=", b"QUJDREVGR0c="
        for uid, tail, second in ((1, b"\r\n", same), (2, b"", other)):
            world.news[uid].parts = [
                ("application", "pdf", len(same + tail)),
                ("application", "pdf", len(second + tail)),
            ]
            world.news[uid].bodies = {"1": same + tail, "2": second + tail}
        world.news[2].size = 1500
        assert world.preview()["left_out"] == {"keep_parts_differ": 1}

    def test_an_answer_for_one_of_the_two_is_no_verdict(self, tmp_path: Path) -> None:
        world = World(tmp_path, [(1, 2)])
        shorter_keep(world)
        world.news[2].bodies = {"2": None}  # type: ignore[dict-item]
        out = world.preview()
        assert out["to_move"] == 0 and out["rows_not_reached"] == 1

    def test_a_larger_part_under_another_encoding_is_read(self, tmp_path: Path) -> None:
        # Sizes are of the encoded part: base64 of less can be longer
        # than the plain bytes of more.
        world = World(tmp_path, [(1, 2)])
        world.news[1].parts = [("text", "plain", 400), ("application", "pdf", 8)]
        world.news[1].bodies = {"2": b"ABCDEFGH"}
        world.news[1].encodings = {"2": "8bit"}
        world.news[2].parts = [("text", "plain", 400), ("application", "pdf", 8)]
        world.news[2].bodies = {"2": b"QUJDRA=="}  # base64 of ABCD only
        assert world.preview()["left_out"] == {"keep_parts_differ": 1}
        world.news[2].parts = [("text", "plain", 400), ("application", "pdf", 12)]
        world.news[2].bodies = {"2": b"QUJDREVGR0g="}  # the whole of it
        out = world.preview()
        assert out["to_move"] == 1
        assert out["passed_by_content"] == [{"mailbox": "News", "uid": 1}]

    def test_a_verdict_is_not_used_for_another_mailbox(self, tmp_path: Path) -> None:
        world = World(tmp_path, [(1, 2)])
        shorter_keep(world)
        assert world.preview()["to_move"] == 1
        old = copy.deepcopy({1: world.news[1], 2: world.news[2]})
        old[2].bodies = {"2": b"QUJDREVGR0c="}  # same numbers, another file
        world.server.box("Old", old)
        world.rows = [row(1, 2, mailbox="Old")]
        assert world.preview()["left_out"] == {"keep_parts_differ": 1}

    def test_a_verdict_is_not_used_for_another_login(self, tmp_path: Path) -> None:
        world = World(tmp_path, [(1, 2)])
        shorter_keep(world)
        assert world.preview()["to_move"] == 1
        world.connector._email = "other@icloud.com"
        world.news[2].bodies = {"2": b"QUJDREVGR0c="}
        assert world.preview()["left_out"] == {"keep_parts_differ": 1}

    def test_a_login_that_is_not_known_remembers_nothing(self, tmp_path: Path) -> None:
        world = World(tmp_path, [(1, 2)])
        shorter_keep(world)
        world.connector._email = None  # type: ignore[assignment]
        world.preview()
        world.preview()
        assert world.server.body_fetches == 2

    def test_a_part_too_large_to_read_is_refused_unread(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(lm, "PART_BYTES_LIMIT", 10)
        world = World(tmp_path, [(1, 2)])
        shorter_keep(world)
        assert world.preview()["left_out"] == {"keep_parts_differ": 1}
        assert world.server.body_fetches == 0

    def test_text_under_a_wrong_encoding_label_is_refused(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # The label tool lets such a copy through; here the original would
        # leave the mailbox, so only a plain match will do.
        monkeypatch.setattr(lm, "_same_content", lambda *a: (lm._OK_MISLABELLED, ""))
        world = World(tmp_path, [(1, 2)])
        shorter_keep(world)
        assert world.preview()["left_out"] == {"keep_parts_differ": 1}

    def test_no_answer_is_not_a_verdict(self, tmp_path: Path) -> None:
        world = World(tmp_path, [(1, 2), (3, 4)])
        shorter_keep(world)
        world.server.answers_bodies = False
        out = world.preview()
        assert out["to_move"] == 1  # the pair that needed no reading
        assert out["left_out"] == {}
        assert out["rows_not_reached"] == 1
        world.server.answers_bodies = True
        assert world.preview()["to_move"] == 2  # nothing was remembered against it

    def test_reading_stops_when_the_time_is_up(self, tmp_path: Path) -> None:
        world = World(tmp_path, [(1, 2), (3, 4), (5, 6)])
        for uid, keep in ((1, 2), (3, 4), (5, 6)):
            shorter_keep(world, uid, keep)
        ticks = iter([0.0])
        out = world.preview(time_budget=20.0, clock=lambda: next(ticks, 30.0))
        assert out["to_move"] >= 1  # the first read is always made
        assert out["to_move"] + out["rows_not_reached"] == 3
        assert out["rows_not_reached"] >= 1
        assert out["left_out"] == {}

    def test_what_was_read_is_not_read_again(self, tmp_path: Path) -> None:
        world = World(tmp_path, [(1, 2)])
        shorter_keep(world)
        world.preview()
        assert world.server.body_fetches == 1
        out = world.preview()
        assert out["to_move"] == 1
        assert out["passed_by_content"] == [{"mailbox": "News", "uid": 1}]
        assert world.server.body_fetches == 1

    def test_a_refusal_is_remembered_too(self, tmp_path: Path) -> None:
        world = World(tmp_path, [(1, 2)])
        shorter_keep(world)
        world.news[2].bodies = {"2": b"QUJDREVGR0c="}
        world.preview()
        assert world.preview()["left_out"] == {"keep_parts_differ": 1}
        assert world.server.body_fetches == 1

    def test_a_rebuilt_mailbox_is_read_afresh(self, tmp_path: Path) -> None:
        world = World(tmp_path, [(1, 2)])
        shorter_keep(world)
        world.preview()
        world.server.validity["News"] = 8
        world.rows = [row(1, 2, uidvalidity=8)]
        world.news[2].bodies = {"2": b"QUJDREVGR0c="}
        assert world.preview()["left_out"] == {"keep_parts_differ": 1}

    def test_commit_moves_a_row_passed_by_content(self, tmp_path: Path) -> None:
        world = World(tmp_path, [(1, 2)])
        shorter_keep(world)
        out = world.run()
        assert out["moved"] == 1 and out["outcome"] == "complete"
        assert 1 not in world.news and 2 in world.news
        assert world.server.body_fetches == 1  # the preview's reading stands

    def test_commit_with_nothing_remembered_reads_again(self, tmp_path: Path) -> None:
        world = World(tmp_path, [(1, 2)])
        shorter_keep(world)
        preview_id = world.preview()["preview_id"]
        world.store.memory = lm.ContentMemory()
        assert world.commit(preview_id)["moved"] == 1
        assert world.server.body_fetches == 2

    def test_commit_without_an_answer_moves_nothing(self, tmp_path: Path) -> None:
        world = World(tmp_path, [(1, 2)])
        shorter_keep(world)
        preview_id = world.preview()["preview_id"]
        world.store.memory = lm.ContentMemory()
        world.server.answers_bodies = False
        out = world.commit(preview_id)
        assert out["moved"] == 0
        assert out["left_out_now"] == {"content_not_read": 1}
        assert 1 in world.news and world.server.copies == []

    def test_the_bare_check_reads_content_and_fails_closed(self, tmp_path: Path) -> None:
        # The path that finishes an interrupted chunk: no memory, no clock.
        world = World(tmp_path, [(1, 2)])
        shorter_keep(world)
        world.server.select_folder("News", readonly=True)
        assert lm.check_pairs(world.server, {1: 2}, {1: "m1@x"}).refused == {}
        world.server.answers_bodies = False
        verdict = lm.check_pairs(world.server, {1: 2}, {1: "m1@x"})
        assert verdict.refused == {1: "content_not_read"}


class TestCheckPairs:
    def test_a_message_cannot_be_its_own_keep_copy(self, tmp_path: Path) -> None:
        world = World(tmp_path, [(1, 2)])
        world.server.select_folder("News", readonly=True)
        verdict = lm.check_pairs(world.server, {1: 1}, {1: "m1@x"})
        assert verdict.refused == {1: "keep_missing"}

    def test_no_fetch_for_rows_that_are_not_there(self, tmp_path: Path) -> None:
        world = World(tmp_path, [(1, 2)])
        world.news.pop(1)
        world.news.pop(2)
        world.server.select_folder("News", readonly=True)
        verdict = lm.check_pairs(world.server, {1: 2}, {1: "m1@x"})
        assert verdict.refused == {1: "stale"}
        assert world.server.fetches == 0
