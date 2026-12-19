"""Filing listed Gmail messages into another account (fork-local).

Two pretend servers stand in for Gmail and for the destination. The rules
under test: a label comes off only after the destination gives back the
very bytes that were sent; nothing is ever deleted; a repeat run never
makes a second copy.
"""

from __future__ import annotations

import contextlib
import json
import re
from collections.abc import Iterator
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest
from imapclient.response_types import Envelope

from apple_mail_fast_mcp import list_transfers as lt
from apple_mail_fast_mcp import query_moves as qm

LABEL = "Restored 2026-11-16"
ALL_MAIL = "[Gmail]/All Mail"
FILED = "Investments Current/Collier Holdings"
HEADER = (
    "source_account,source_mailbox,uidvalidity,uid,message_id,dest_account,"
    "dest_mailbox\n"
)


def _raw(mid: str, body: str = "hello", written: str | None = None) -> bytes:
    """``written`` is the Message-ID header exactly as the sender wrote it."""
    written = f"<{mid}>" if written is None else written
    return f"Message-ID: {written}\r\nSubject: s\r\n\r\n{body}\r\n".encode()


class Message:
    def __init__(self, raw: bytes, flags: set[bytes] | None = None, gm: int = 0):
        self.raw = raw
        self.flags = set(flags or ())
        self.gm = gm
        self.labels: set[str] = set()

    @property
    def written(self) -> str:
        return self.raw.split(b"\r\n", 1)[0].split(b": ", 1)[1].decode()


class Server:
    """One account: mailboxes of uid -> Message, and a log of every write."""

    def __init__(self, host: str, login: str, gmail: bool) -> None:
        self._host, self._email, self.gmail = host, login, gmail
        self.boxes: dict[str, dict[int, Message]] = {}
        self.validity: dict[str, int] = {}
        self.selected = ""
        self.readonly = True
        self.selects: list[tuple[str, bool]] = []
        self.wrong_append_uid = False
        self.no_received_date = False
        self.writes: list[tuple[Any, ...]] = []
        self.fail: dict[str, Exception] = {}
        self.fail_once: dict[str, Exception] = {}
        self.mangle = False
        self.lose_append_reply = False
        self.keep_label = False
        self.append_adds_line_break = False

    # -- the connector side
    def _has_capability(self, _client: Any, name: bytes) -> bool:
        return name == b"X-GM-EXT-1" and self.gmail

    @contextlib.contextmanager
    def _session(self) -> Iterator[Server]:
        yield self

    # -- the client side
    def list_folders(self) -> list[tuple[tuple[bytes, ...], bytes, str]]:
        return [
            ((b"\\All",) if name == ALL_MAIL else (), b"/", name)
            for name in self.boxes
        ]

    def folder_exists(self, name: str) -> bool:
        return name in self.boxes

    def select_folder(self, name: str, readonly: bool = False) -> dict[bytes, int]:
        if "select" in self.fail_once:
            raise self.fail_once.pop("select")
        if "select" in self.fail:
            raise self.fail["select"]
        self.selected, self.readonly = name, readonly
        self.selects.append((name, readonly))
        return {b"UIDVALIDITY": self.validity.get(name, 7)}

    def _box(self) -> dict[int, Message]:
        return self.boxes[self.selected]

    def search(self, criteria: Any) -> list[int]:
        text = repr(criteria)
        if criteria[0] == "X-GM-MSGID":
            return [u for u, m in self._box().items() if m.gm == criteria[1]]
        if criteria[0] == "UID":
            return [u for u in self._box() if str(u) == criteria[1]]
        # As a server does: the header must contain the text searched for.
        # A header with no angle brackets never holds "<id>".
        return [
            uid for uid, message in self._box().items()
            if any(
                token.casefold() in text.casefold()
                for token in re.findall(r"<[^>]+>", message.written)
            )
            and not ("UNDELETED" in text and b"\\Deleted" in message.flags)
        ]

    def fetch(self, uids: list[int], items: list[str]) -> dict[int, dict[bytes, Any]]:
        if "fetch" in self.fail_once:
            raise self.fail_once.pop("fetch")
        if "fetch" in self.fail:
            raise self.fail["fetch"]
        # Reading a body any other way would mark the message read.
        assert not [i for i in items if i in ("BODY[]", "RFC822", "RFC822.TEXT")], items
        out: dict[int, dict[bytes, Any]] = {}
        for uid in uids:
            message = self._box().get(uid)
            if message is None:
                continue
            raw = message.raw + (b"X" if self.mangle else b"")
            out[uid] = {
                b"ENVELOPE": Envelope(
                    None, b"s", None, None, None, None, None, None, None,
                    message.written.encode(),
                ),
                b"RFC822.SIZE": len(raw),
                b"FLAGS": tuple(message.flags),
                b"X-GM-MSGID": message.gm if self.gmail else None,
                b"INTERNALDATE": (
                    None if self.no_received_date else datetime(2023, 12, 31, 8, 0, 0)
                ),
                b"BODY[]": raw,
            }
        return out

    def append(self, folder: str, raw: bytes, flags: Any = (), msg_time: Any = None) -> bytes:
        self.writes.append(("append", folder, tuple(flags), msg_time))
        if "append" in self.fail_once:
            raise self.fail_once.pop("append")
        if "append" in self.fail:
            raise self.fail["append"]
        uid = max(self.boxes[folder], default=100) + 1
        stored = raw + (b"\r\n" if self.append_adds_line_break else b"")
        self.boxes[folder][uid] = Message(stored, set(flags))
        if self.lose_append_reply:
            return b"Append completed."
        named = uid + 500 if self.wrong_append_uid else uid
        return f"[APPENDUID 7 {named}] (Success)".encode()

    def remove_gmail_labels(self, uids: list[int], labels: list[str], silent: bool = False) -> None:
        assert not self.readonly and self.selected == ALL_MAIL
        self.writes.append(("remove_label", self.selected, list(uids), list(labels)))
        if "remove_label" in self.fail:
            raise self.fail["remove_label"]
        if self.keep_label:
            return
        for uid in uids:
            gm = self._box()[uid].gm
            for label in labels:
                box = self.boxes[label]
                for labelled in [u for u, m in box.items() if m.gm == gm]:
                    del box[labelled]

    def __getattr__(self, name: str) -> Any:
        # Anything else would be a write this tool must never make.
        raise AssertionError(f"unexpected IMAP call: {name}")


class World:
    def __init__(
        self, tmp_path: Path, source: str = "Work", account: str = "iCloud"
    ) -> None:
        self.source_name, self.account_name = source, account
        self.gmail = Server("imap.gmail.com", "owner@work.example", gmail=True)
        self.icloud = Server("imap.mail.me.com", "owner@icloud.com", gmail=False)
        self.gmail.boxes = {LABEL: {}, ALL_MAIL: {}}
        self.icloud.boxes = {FILED: {}}
        self.store = lt.Store()
        self.path = tmp_path / "list.csv"
        self.lines: list[str] = []
        self.receipts = tmp_path / "receipts.jsonl"
        self.locks = tmp_path

    def add(
        self, uid: int, mid: str, *, dest: str = FILED, flags: set[bytes] | None = None,
        body: str = "hello", written: str | None = None,
    ) -> Message:
        message = Message(_raw(mid, body, written), flags, gm=9000 + uid)
        self.gmail.boxes[LABEL][uid] = message
        self.gmail.boxes[ALL_MAIL][50000 + uid] = message
        self.lines.append(
            f"{self.source_name},{LABEL},7,{uid},{mid},{self.account_name},{dest}"
        )
        return message

    def write(self) -> Path:
        self.path.write_text(HEADER + "\n".join(self.lines) + "\n", encoding="utf-8")
        return self.path

    def preview(self, **more: Any) -> dict[str, Any]:
        return lt.preview(
            self.gmail, self.icloud, self.store,
            source_account=self.source_name, account=self.account_name,
            list_file=self.write(), **more,
        )

    def commit(self, preview_id: str, max_count: int = 100, **more: Any) -> dict[str, Any]:
        return lt.commit(
            self.gmail, self.icloud, self.store, preview_id=preview_id,
            max_count=max_count, receipts_path=self.receipts,
            lock_dir=self.locks, **more,
        )

    def run(self, **more: Any) -> dict[str, Any]:
        return self.commit(self.preview(**more)["preview_id"])

    def filed(self) -> list[bytes]:
        return [m.raw for m in self.icloud.boxes[FILED].values()]


@pytest.fixture
def world(tmp_path: Path) -> World:
    return World(tmp_path)


# ------------------------------------------------------------- the list file


class TestListFile:
    def _read(self, world: World, lines: list[str]) -> list[lt.Row]:
        world.lines = lines
        return lt.read_list(world.write(), "Work", "iCloud")

    def test_reads_a_row(self, world: World) -> None:
        rows = self._read(world, [f"Work,{LABEL},7,11,<a@x>,iCloud,{FILED}"])
        assert (rows[0].uid, rows[0].message_id, rows[0].destination) == (
            11, "a@x", FILED,
        )

    @pytest.mark.parametrize(
        ("lines", "words"),
        [
            ([f"Other,{LABEL},7,11,a@x,iCloud,{FILED}"], "source_account"),
            ([f"Work,{LABEL},7,11,a@x,Other,{FILED}"], "dest_account"),
            ([f"Work,{LABEL},7,11,<>,iCloud,{FILED}"], "message_id is empty"),
            ([f"Work,{LABEL},7,11,a@x,iCloud,{FILED}"] * 2, "listed twice"),
            (
                [f"Work,{LABEL},7,11,a@x,iCloud,{FILED}",
                 f"Work,{LABEL},7,11,a@x,iCloud,Elsewhere"],
                "listed twice",
            ),
            (
                [f"Work,{LABEL},7,11,a@x,iCloud,{FILED}",
                 f"Work,{LABEL},7,12,A@X,iCloud,{FILED}"],
                "same Message-ID",
            ),
            (
                [f"Work,{LABEL},7,11,a@x,iCloud,{FILED}",
                 f"Work,{LABEL},8,12,b@x,iCloud,{FILED}"],
                "uidvalidity",
            ),
            ([f"Work,[Gmail]/All Mail,7,11,a@x,iCloud,{FILED}"], "source_mailbox"),
            ([f"Work,Trash,7,11,a@x,iCloud,{FILED}"], "source_mailbox"),
            ([f"Work,{LABEL},7,11,a@x,iCloud,Deleted Messages"], "dest_mailbox"),
            ([f"Work,{LABEL},7,0,a@x,iCloud,{FILED}"], "uid"),
        ],
    )
    def test_badly_built_lists_are_refused_whole(
        self, world: World, lines: list[str], words: str
    ) -> None:
        with pytest.raises(ValueError, match=words):
            self._read(world, lines)

    def test_mailbox_names_keep_their_spaces(self, world: World) -> None:
        # " Project Support" is a real mailbox; trimmed, it names none.
        rows = self._read(
            world, [f"Work, {LABEL},7,11,a@x, iCloud , Project Support/Tax "]
        )
        assert rows[0].mailbox == f" {LABEL}"
        assert rows[0].destination == " Project Support/Tax "

    def test_mailbox_name_of_spaces_only_is_refused(self, world: World) -> None:
        with pytest.raises(ValueError, match="dest_mailbox is empty"):
            self._read(world, [f"Work,{LABEL},7,11,a@x,iCloud,   "])

    def test_missing_column_is_named(self, world: World) -> None:
        world.path.write_text("uid,message_id,dest\n1,a@x,F\n", encoding="utf-8")
        with pytest.raises(ValueError, match="missing columns"):
            lt.read_list(world.path, "Work", "iCloud")

    def test_account_may_be_named_another_way(self, world: World) -> None:
        world.lines = [f"Work,{LABEL},7,11,a@x,iCloud,{FILED}"]
        rows = lt.read_list(
            world.write(), "F07B", "8901",
            lambda one, other: (one, other) in {("Work", "F07B"), ("iCloud", "8901")},
        )
        assert len(rows) == 1


# ------------------------------------------------------------------ preview


class TestPreview:
    def test_changes_nothing_and_sorts_the_rows(self, world: World) -> None:
        world.add(11, "a@x")
        world.add(12, "b@x")
        world.icloud.boxes[FILED][5] = Message(_raw("b@x"))
        world.add(13, "c@x", body="longer than the copy")
        world.icloud.boxes[FILED][6] = Message(_raw("c@x"))

        result = world.preview()

        assert (result["rows"], result["to_copy"], result["already_in_destination"]) == (
            3, 1, 2,
        )
        # A copy of another size is not ruled out by its size: the commit
        # compares the bytes.
        assert result["destination_size_differs"] == 1
        assert result["to_work"] == 3 and result["preview_id"]
        assert world.gmail.writes == [] and world.icloud.writes == []

    def test_left_out_reasons(self, world: World, monkeypatch: pytest.MonkeyPatch) -> None:
        world.add(11, "a@x")
        del world.gmail.boxes[LABEL][11]
        world.add(12, "b@x").flags.add(b"\\Deleted")
        world.add(13, "c@x")
        world.lines[-1] = world.lines[-1].replace("c@x", "other@x")
        world.add(14, "d@x", dest="No Such Folder")
        world.add(15, "e@x").gm = None  # type: ignore[assignment]
        world.add(16, "f@x", body="y" * 200)
        monkeypatch.setattr(lt, "SIZE_LIMIT", 100)

        result = world.preview()

        assert result["left_out"] == {
            "stale": 3, "size_unknown": 0, "too_large": 1, "no_gmail_id": 1,
            "id_not_searchable": 0, "destination_missing": 1,
        }
        assert result["missing_destination_mailboxes"] == ["No Such Folder"]
        assert result["preview_id"] is None

    def test_changed_uidvalidity_is_refused(self, world: World) -> None:
        world.add(11, "a@x")
        world.gmail.validity[LABEL] = 8
        with pytest.raises(qm.SelectionStaleError):
            world.preview()

    def test_source_that_is_not_gmail_is_refused(self, world: World) -> None:
        world.add(11, "a@x")
        world.gmail.gmail = False
        with pytest.raises(qm.QueryMoveUnsupportedError, match="not Gmail-hosted"):
            world.preview()

    def test_gmail_destination_is_refused(self, world: World) -> None:
        world.add(11, "a@x")
        world.icloud.gmail = True
        with pytest.raises(qm.QueryMoveUnsupportedError, match="destination"):
            world.preview()

    def test_one_login_on_both_sides_is_refused(self, world: World) -> None:
        world.add(11, "a@x")
        world.icloud._host, world.icloud._email = "imap.googlemail.com", "Owner@work.example"
        with pytest.raises(ValueError, match="same account"):
            world.preview()

    @pytest.mark.parametrize(
        ("mid", "written"),
        [
            ("a@x", "a@x"),  # no angle brackets
            ("a@x", "<a@x> (sent by a script)"),
            ("a(b)@x", None),  # would break the search itself
            ("a{3}@x", None),
            ("a*@x", None),
        ],
    )
    def test_id_the_destination_could_not_be_searched_for_is_left_out(
        self, world: World, mid: str, written: str | None
    ) -> None:
        # Otherwise a repeat run could not find the copy and would make another.
        world.add(11, mid, written=written)
        result = world.preview()
        assert result["left_out"]["id_not_searchable"] + result["left_out"]["stale"] == 1
        assert result["preview_id"] is None

    def test_a_dead_connection_is_tried_once_more(self, world: World) -> None:
        world.add(11, "a@x")
        world.add(12, "gone@x")
        del world.gmail.boxes[LABEL][12]
        world.icloud.fail_once["select"] = OSError("cannot read from timed out object")

        result = world.preview()

        assert result["to_copy"] == 1
        # The first try's findings are not counted a second time.
        assert result["left_out"]["stale"] == 1

    def test_a_connection_that_stays_dead_is_an_error(self, world: World) -> None:
        world.add(11, "a@x")
        world.gmail.fail["select"] = OSError("down")
        with pytest.raises(OSError, match="down"):
            world.preview()

    def test_a_refusal_is_not_tried_again(self, world: World) -> None:
        world.add(11, "a@x")
        world.gmail.validity[LABEL] = 8
        with pytest.raises(qm.SelectionStaleError):
            world.preview()
        assert world.gmail.selects.count((LABEL, True)) == 1

    def test_size_gap_is_given_for_each_copy_that_differs(self, world: World) -> None:
        world.add(11, "a@x", body="hello")
        world.add(12, "b@x", body="hello")
        world.add(13, "c@x", body="hello")
        world.icloud.boxes[FILED][5] = Message(_raw("a@x", body="hello and more"))
        world.icloud.boxes[FILED][6] = Message(_raw("b@x", body="h"))
        world.icloud.boxes[FILED][7] = Message(_raw("c@x", body="hello"))
        size = len(_raw("a@x", body="hello"))

        result = world.preview()

        assert result["destination_size_differs"] == 2
        assert result["destination_size_gaps"] == [
            {
                "source_mailbox": LABEL, "uid": 11, "dest_mailbox": FILED,
                "source_size": size, "destination_sizes": [size + 9], "gap": 9,
            },
            {
                "source_mailbox": LABEL, "uid": 12, "dest_mailbox": FILED,
                "source_size": size, "destination_sizes": [size - 4], "gap": -4,
            },
        ]
        assert result["destination_size_gap_summary"] == {
            "destination_smaller": 1, "destination_larger": 1,
            "smallest_gap": -4, "median_gap": 9, "largest_gap": 9,
            "largest_gap_percent": round(900 / size, 1),
            "one_line_break_larger": 0,
        }

    def test_size_gap_summary_counts_copies_one_line_break_larger(
        self, world: World
    ) -> None:
        original = world.add(11, "a@x")
        world.add(12, "b@x")
        world.icloud.boxes[FILED][5] = Message(original.raw + b"\r\n")
        world.icloud.boxes[FILED][6] = Message(_raw("b@x", body="h"))

        summary = world.preview()["destination_size_gap_summary"]

        assert summary["one_line_break_larger"] == 1

    def test_line_break_copy_is_counted_beside_a_closer_sized_one(
        self, world: World
    ) -> None:
        world.add(11, "a@x", body="hello")
        world.icloud.boxes[FILED][5] = Message(_raw("a@x", body="hello") + b"\r\n")
        world.icloud.boxes[FILED][6] = Message(_raw("a@x", body="hell"))

        result = world.preview()

        assert result["destination_size_gaps"][0]["gap"] == -1
        assert result["destination_size_gap_summary"]["one_line_break_larger"] == 1

    def test_no_size_gap_report_when_no_copy_differs(self, world: World) -> None:
        world.add(11, "a@x")
        result = world.preview()
        assert "destination_size_gaps" not in result
        assert "destination_size_gap_summary" not in result

    def test_out_of_time_reports_rows_not_reached(self, world: World) -> None:
        world.add(11, "a@x")
        ticks = iter([0.0, 100.0, 100.0, 100.0, 100.0])
        result = world.preview(time_budget=20.0, clock=lambda: next(ticks, 100.0))
        assert result["rows_not_reached"] == 1 and result["preview_id"] is None


# ------------------------------------------------------------------- commit


class TestCommit:
    def test_files_the_message_then_removes_the_label(self, world: World) -> None:
        original = world.add(11, "a@x", flags={b"\\Seen", b"\\Flagged"})

        result = world.run()

        assert (result["outcome"], result["transferred"], result["remaining"]) == (
            "complete", 1, 0,
        )
        assert world.filed() == [original.raw]
        assert 11 not in world.gmail.boxes[LABEL]
        assert original in world.gmail.boxes[ALL_MAIL].values()
        append = world.icloud.writes[0]
        assert append[:2] == ("append", FILED)
        assert set(append[2]) == {b"\\Seen", b"\\Flagged"}
        assert append[3] == datetime(2023, 12, 31, 8, 0, 0)
        assert world.gmail.writes == [("remove_label", ALL_MAIL, [50011], [LABEL])]

    def test_writes_are_only_one_append_and_one_label_removal(self, world: World) -> None:
        # Server.__getattr__ fails the test on any other call (move, copy,
        # add_flags, expunge, delete_messages ...).
        world.add(11, "a@x")
        world.run()
        assert [w[0] for w in world.icloud.writes] == ["append"]
        assert [w[0] for w in world.gmail.writes] == ["remove_label"]

    def test_only_all_mail_is_ever_opened_for_writing(self, world: World) -> None:
        # The fake also fails any body fetch that is not a PEEK, so the
        # source's read state cannot change.
        world.add(11, "a@x")
        world.run()
        assert {name for name, readonly in world.gmail.selects if not readonly} == {ALL_MAIL}
        assert all(readonly for _name, readonly in world.icloud.selects)

    def test_copy_that_reads_back_differently_keeps_the_label(self, world: World) -> None:
        world.add(11, "a@x")
        preview_id = world.preview()["preview_id"]
        world.icloud.mangle = True

        result = world.commit(preview_id)

        assert result["copy_differs"] == 1 and result["transferred"] == 0
        assert 11 in world.gmail.boxes[LABEL]
        assert world.gmail.writes == []
        assert result["needs_attention"][0]["state"] == "copy_differs"

    def test_a_copy_that_differs_is_not_copied_again(self, world: World) -> None:
        world.add(11, "a@x")
        preview_id = world.preview()["preview_id"]
        world.icloud.mangle = True
        world.commit(preview_id)
        world.icloud.mangle = False
        world.icloud.boxes[FILED][101].raw += b"X"

        again = world.preview()
        result = world.commit(again["preview_id"])

        assert again["destination_size_differs"] == 1
        assert result["copy_differs"] == 1
        assert len(world.filed()) == 1 and 11 in world.gmail.boxes[LABEL]

    def test_identical_copy_is_accepted_whatever_size_the_servers_report(
        self, world: World, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Gmail's reported size can differ from the bytes it serves.
        original = world.add(11, "a@x")
        world.icloud.boxes[FILED][5] = Message(original.raw)
        real = world.gmail.fetch

        def off_by_two(uids: list[int], items: list[str]) -> Any:
            out = real(uids, items)
            for data in out.values():
                data[b"RFC822.SIZE"] += 2
            return out

        monkeypatch.setattr(world.gmail, "fetch", off_by_two)
        result = world.run()

        assert result["already_in_destination"] == 1
        assert world.icloud.writes == [] and 11 not in world.gmail.boxes[LABEL]

    def test_already_there_is_not_appended_and_label_comes_off(self, world: World) -> None:
        original = world.add(11, "a@x")
        world.icloud.boxes[FILED][5] = Message(original.raw)

        result = world.run()

        assert result["already_in_destination"] == 1
        assert world.icloud.writes == []
        assert 11 not in world.gmail.boxes[LABEL]

    def test_copy_with_one_more_line_break_at_the_end_is_accepted(
        self, world: World
    ) -> None:
        original = world.add(11, "a@x")
        world.icloud.boxes[FILED][5] = Message(original.raw + b"\r\n")

        result = world.run()

        assert result["already_in_destination"] == 1
        assert result["accepted_with_trailing_line_break"] == 1
        assert world.icloud.writes == []
        assert 11 not in world.gmail.boxes[LABEL]

    @pytest.mark.parametrize("tail", [b"\n", b"\r\n\r\n", b"\r\nX", b"  "])
    def test_any_other_ending_keeps_the_label(self, world: World, tail: bytes) -> None:
        original = world.add(11, "a@x")
        world.icloud.boxes[FILED][5] = Message(original.raw + tail)

        result = world.run()

        assert result["copy_differs"] == 1
        assert world.icloud.writes == [] and world.gmail.writes == []

    def test_line_break_at_the_end_does_not_excuse_other_content(
        self, world: World
    ) -> None:
        world.add(11, "a@x", body="hello")
        world.icloud.boxes[FILED][5] = Message(_raw("a@x", body="jello") + b"\r\n")

        result = world.run()

        assert result["copy_differs"] == 1
        assert world.gmail.writes == []

    def test_exact_copy_is_not_counted_as_having_a_line_break(self, world: World) -> None:
        original = world.add(11, "a@x")
        world.icloud.boxes[FILED][5] = Message(original.raw)
        assert "accepted_with_trailing_line_break" not in world.run()

    def test_server_that_stores_one_more_line_break_still_files(
        self, world: World
    ) -> None:
        world.add(11, "a@x")
        world.icloud.append_adds_line_break = True

        result = world.run()

        assert result["transferred"] == 1
        assert result["accepted_with_trailing_line_break"] == 1
        assert 11 not in world.gmail.boxes[LABEL]
        # A second run finds that copy and does not append another.
        world.gmail.boxes[LABEL][11] = world.gmail.boxes[ALL_MAIL][50011]
        again = world.run()
        assert again["already_in_destination"] == 1
        assert len(world.filed()) == 1

    def test_receipt_says_when_the_copy_has_one_more_line_break(
        self, world: World
    ) -> None:
        original = world.add(11, "a@x")
        world.icloud.boxes[FILED][5] = Message(original.raw + b"\r\n")
        world.run()
        assert '"trailing_line_break": true' in world.receipts.read_text()

    def test_copy_missing_its_last_line_break_keeps_the_label(self, world: World) -> None:
        original = world.add(11, "a@x")
        assert original.raw.endswith(b"\r\n")
        world.icloud.boxes[FILED][5] = Message(original.raw[:-2])

        result = world.run()

        assert result["copy_differs"] == 1
        assert world.gmail.writes == []

    def test_line_break_anywhere_but_the_end_keeps_the_label(
        self, world: World
    ) -> None:
        original = world.add(11, "a@x")
        cut = original.raw.index(b"hello")
        world.icloud.boxes[FILED][5] = Message(
            original.raw[:cut] + b"\r\n" + original.raw[cut:]
        )

        result = world.run()

        assert result["copy_differs"] == 1
        assert world.gmail.writes == []

    def test_exact_copy_is_preferred_over_one_with_a_line_break(
        self, world: World
    ) -> None:
        original = world.add(11, "a@x")
        world.icloud.boxes[FILED][5] = Message(original.raw + b"\r\n")
        world.icloud.boxes[FILED][6] = Message(original.raw)

        result = world.run()

        assert result["already_in_destination"] == 1
        assert "accepted_with_trailing_line_break" not in result
        assert '"dest_uid": 6' in world.receipts.read_text()

    @pytest.mark.parametrize("flag", ["lose_append_reply", "wrong_append_uid"])
    def test_stored_line_break_is_found_when_the_reply_does_not_name_the_copy(
        self, world: World, flag: str
    ) -> None:
        world.add(11, "a@x")
        world.icloud.append_adds_line_break = True
        setattr(world.icloud, flag, True)

        result = world.run()

        assert result["transferred"] == 1
        assert len(world.filed()) == 1

    def test_line_break_copy_is_still_counted_when_the_label_stays(
        self, world: World
    ) -> None:
        original = world.add(11, "a@x")
        world.icloud.boxes[FILED][5] = Message(original.raw + b"\r\n")
        world.gmail.fail["remove_label"] = OSError("no")

        result = world.run()

        assert result["copied_label_not_removed"] == 1
        assert result["accepted_with_trailing_line_break"] == 1

    def test_same_size_but_other_content_keeps_the_label(self, world: World) -> None:
        world.add(11, "a@x", body="hello")
        world.icloud.boxes[FILED][5] = Message(_raw("a@x", body="jello"))

        result = world.run()

        assert result["copy_differs"] == 1
        assert world.icloud.writes == [] and world.gmail.writes == []

    def test_copy_that_appears_before_its_row_is_not_appended(self, world: World) -> None:
        original = world.add(11, "a@x")
        preview_id = world.preview()["preview_id"]
        world.icloud.boxes[FILED][5] = Message(original.raw)

        result = world.commit(preview_id)

        assert world.icloud.writes == []
        assert result["already_in_destination"] == 1

    def test_append_that_fails_is_unknown_and_not_repeated(self, world: World) -> None:
        original = world.add(11, "a@x")
        preview_id = world.preview()["preview_id"]
        world.icloud.fail["append"] = TimeoutError("timed out")

        result = world.commit(preview_id)

        assert result["unknown"] == 1 and world.gmail.writes == []
        assert 11 in world.gmail.boxes[LABEL]
        # The append had in fact landed. The next run finds it.
        del world.icloud.fail["append"]
        world.icloud.boxes[FILED][101] = Message(original.raw)
        result = world.run()
        assert result["already_in_destination"] == 1
        assert len(world.icloud.writes) == 1  # the one failed attempt only

    def test_lost_append_reply_is_confirmed_by_search(self, world: World) -> None:
        world.add(11, "a@x")
        world.icloud.lose_append_reply = True
        assert world.run()["transferred"] == 1

    def test_append_reply_naming_another_uid_is_confirmed_by_search(
        self, world: World
    ) -> None:
        world.add(11, "a@x")
        world.icloud.wrong_append_uid = True
        assert world.run()["transferred"] == 1

    def test_append_error_ends_the_call(self, world: World) -> None:
        # The connection may be half-way through sending a message: nothing
        # more goes down it, and the error leaves through the sessions.
        world.add(11, "a@x")
        world.add(12, "b@x")
        preview_id = world.preview()["preview_id"]
        world.icloud.fail["append"] = TimeoutError("timed out")

        result = world.commit(preview_id)

        assert (result["worked"], result["unknown"], result["remaining"]) == (1, 1, 1)
        assert "TimeoutError" in result["stopped_by_error"]
        assert len(world.icloud.writes) == 1

    def test_no_second_copy_after_a_label_removal_that_failed(self, world: World) -> None:
        world.add(11, "a@x")
        world.gmail.fail["remove_label"] = OSError("down")
        world.run()
        del world.gmail.fail["remove_label"]

        result = world.run()

        assert result["already_in_destination"] == 1
        assert len(world.filed()) == 1 and 11 not in world.gmail.boxes[LABEL]

    def test_message_without_a_received_date_is_skipped(self, world: World) -> None:
        # Appending it would date the copy today.
        world.add(11, "a@x")
        world.gmail.no_received_date = True
        result = world.run()
        assert result["skipped"] == 1 and world.icloud.writes == []

    def test_error_between_rows_still_reports_what_was_done(self, world: World) -> None:
        for uid in range(11, 23):  # two chunks
            world.add(uid, f"m{uid}@x")
        preview_id = world.preview()["preview_id"]
        real = lt._still_good
        calls = []

        def second_check_fails(src: Any, chunk: list[Any]) -> Any:
            calls.append(1)
            if len(calls) == 2:
                raise OSError("connection reset")
            return real(src, chunk)

        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(lt, "_still_good", second_check_fails)
            result = world.commit(preview_id)

        assert (result["transferred"], result["remaining"], result["outcome"]) == (
            10, 2, "more",
        )
        assert "connection reset" in result["stopped_by_error"]
        # The lock is free again, and the rest goes through.
        assert world.commit(preview_id)["outcome"] == "complete"

    def test_error_before_anything_is_done_is_raised(self, world: World) -> None:
        world.add(11, "a@x")
        preview_id = world.preview()["preview_id"]
        world.gmail.fail["fetch"] = OSError("down")
        with pytest.raises(OSError, match="down"):
            world.commit(preview_id)
        del world.gmail.fail["fetch"]
        assert world.commit(preview_id)["transferred"] == 1

    def test_a_dead_connection_before_any_row_is_tried_once_more(
        self, world: World
    ) -> None:
        world.add(11, "a@x")
        preview_id = world.preview()["preview_id"]
        world.gmail.fail_once["fetch"] = OSError("cannot read from timed out object")

        result = world.commit(preview_id)

        assert result["transferred"] == 1 and "stopped_by_error" not in result
        assert len(world.filed()) == 1

    def test_an_error_once_a_row_is_started_is_not_tried_again(
        self, world: World
    ) -> None:
        world.add(11, "a@x")
        world.add(12, "b@x")
        preview_id = world.preview()["preview_id"]
        world.icloud.fail_once["append"] = OSError("connection reset")

        result = world.commit(preview_id)

        assert result["worked"] == 1 and result["unknown"] == 1
        assert "connection reset" in result["stopped_by_error"]
        assert len(world.icloud.writes) == 1 and world.filed() == []

    def test_inbox_row_is_archived_not_deleted(self, world: World) -> None:
        message = Message(_raw("a@x"), gm=9011)
        world.gmail.boxes["INBOX"] = {11: message}
        world.gmail.boxes["\\Inbox"] = world.gmail.boxes["INBOX"]
        world.gmail.boxes[ALL_MAIL][50011] = message
        world.lines.append(f"Work,INBOX,7,11,a@x,iCloud,{FILED}")

        result = world.run()

        assert result["transferred"] == 1
        assert world.gmail.writes == [("remove_label", ALL_MAIL, [50011], ["\\Inbox"])]
        assert message in world.gmail.boxes[ALL_MAIL].values()

    @pytest.mark.parametrize("matches", [0, 2])
    def test_original_not_matched_to_one_message_keeps_its_label(
        self, world: World, matches: int
    ) -> None:
        original = world.add(11, "a@x")
        if matches == 0:
            world.gmail.boxes[ALL_MAIL].clear()
        else:
            world.gmail.boxes[ALL_MAIL][60000] = original

        result = world.run()

        assert result["copied_label_not_removed"] == 1
        assert world.gmail.writes == [] and 11 in world.gmail.boxes[LABEL]

    def test_label_removal_that_fails_leaves_the_copy(self, world: World) -> None:
        world.add(11, "a@x")
        world.gmail.fail["remove_label"] = OSError("down")

        result = world.run()

        assert result["copied_label_not_removed"] == 1
        assert len(world.filed()) == 1 and 11 in world.gmail.boxes[LABEL]

    def test_label_still_there_afterwards_is_reported(self, world: World) -> None:
        world.add(11, "a@x")
        world.gmail.keep_label = True
        assert world.run()["copied_label_not_removed"] == 1

    def test_message_that_changed_since_the_preview_is_skipped(self, world: World) -> None:
        world.add(11, "a@x")
        world.add(12, "b@x")
        preview_id = world.preview()["preview_id"]
        world.gmail.boxes[LABEL][11] = Message(_raw("other@x"), gm=1)
        del world.gmail.boxes[LABEL][12]

        result = world.commit(preview_id)

        assert result["skipped"] == 2 and result["outcome"] == "complete"
        assert world.icloud.writes == [] and world.gmail.writes == []

    def test_read_state_is_kept_unless_set(self, world: World) -> None:
        world.add(11, "a@x", flags={b"\\Seen"})
        world.add(12, "b@x")
        world.run()
        assert [set(w[2]) for w in world.icloud.writes] == [{b"\\Seen"}, set()]

    @pytest.mark.parametrize(("read", "flags"), [(True, {b"\\Seen"}), (False, set())])
    def test_read_state_can_be_set(self, world: World, read: bool, flags: set[bytes]) -> None:
        world.add(11, "a@x", flags={b"\\Seen"})
        world.add(12, "b@x")
        world.run(read_status=read)
        assert [set(w[2]) for w in world.icloud.writes] == [flags, flags]

    def test_max_count_below_the_preview_files_nothing(self, world: World) -> None:
        world.add(11, "a@x")
        world.add(12, "b@x")
        preview_id = world.preview()["preview_id"]
        with pytest.raises(qm.PreviewTooLargeError):
            world.commit(preview_id, max_count=1)
        assert world.icloud.writes == []

    def test_out_of_time_stops_and_carries_on_next_call(self, world: World) -> None:
        for uid in (11, 12, 13):
            world.add(uid, f"m{uid}@x")
        preview_id = world.preview()["preview_id"]
        ticks = iter([0.0, 100.0])

        first = world.commit(preview_id, clock=lambda: next(ticks, 100.0))
        second = world.commit(preview_id)

        assert (first["outcome"], first["worked"], first["remaining"]) == ("more", 1, 2)
        assert (second["outcome"], second["transferred"]) == ("complete", 2)
        assert len(world.filed()) == 3

    def test_a_large_message_is_worked_alone(
        self, world: World, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        world.add(11, "a@x")
        world.add(12, "b@x", body="y" * 500)
        world.add(13, "c@x")
        monkeypatch.setattr(lt, "ALONE_BYTES", 300)
        preview_id = world.preview()["preview_id"]

        assert [world.commit(preview_id)["worked"] for _ in range(3)] == [1, 1, 1]

    def test_error_mid_row_stops_the_call_and_says_unknown(self, world: World) -> None:
        world.add(11, "a@x")
        world.add(12, "b@x")
        preview_id = world.preview()["preview_id"]
        real = world.icloud.search
        world.icloud.search = lambda criteria: (_ for _ in ()).throw(OSError("down"))  # type: ignore[method-assign]

        result = world.commit(preview_id)

        world.icloud.search = real  # type: ignore[method-assign]
        assert (result["unknown"], result["worked"], result["remaining"]) == (1, 1, 1)
        assert world.gmail.writes == []

    def test_expired_or_unknown_preview_is_refused(self, world: World) -> None:
        with pytest.raises(qm.PreviewNotFoundError):
            world.commit("nope")

    def test_account_that_now_resolves_elsewhere_is_refused(self, world: World) -> None:
        world.add(11, "a@x")
        preview_id = world.preview()["preview_id"]
        world.icloud._email = "someone-else@icloud.com"
        with pytest.raises(qm.SelectionStaleError):
            world.commit(preview_id)

    def test_second_commit_into_the_account_is_refused_while_one_runs(
        self, world: World
    ) -> None:
        world.add(11, "a@x")
        preview_id = world.preview()["preview_id"]
        with (
            lt._destination_lock(lt._identity(world.icloud), world.locks),
            pytest.raises(qm.CommitInProgressError),
        ):
            world.commit(preview_id)
        assert world.icloud.writes == []

    def test_receipt_names_both_ends(self, world: World) -> None:
        world.add(11, "a@x")
        world.run()
        record = json.loads(world.receipts.read_text().splitlines()[0])
        assert record["tool"] == "transfer_by_list"
        assert (record["uid"], record["gmail_id"], record["dest_uid"]) == (11, 9011, 101)
        assert (record["state"], record["dest_mailbox"]) == ("transferred", FILED)


# ---------------------------------------------------------------- copy only


class TestKeepSourceLabel:
    """``keep_source_label``: the same proven copy, and Gmail left as it is."""

    def test_copies_and_leaves_the_label(self, world: World) -> None:
        raw = world.add(11, "a@x").raw

        out = world.run(keep_source_label=True)

        assert world.filed() == [raw]
        assert set(world.gmail.boxes[LABEL]) == {11}
        assert (out["copied_label_kept"], out["transferred"]) == (1, 0)
        assert out["outcome"] == "complete"
        assert "needs_attention" not in out

    def test_gmail_is_never_written_to_or_opened_for_writing(self, world: World) -> None:
        world.add(11, "a@x")
        world.add(12, "b@x")
        world.icloud.boxes[FILED][5] = Message(_raw("b@x"))

        world.run(keep_source_label=True)

        assert world.gmail.writes == []
        assert all(readonly for _name, readonly in world.gmail.selects)

    def test_identical_copy_already_there_keeps_the_label(self, world: World) -> None:
        world.add(11, "a@x")
        world.icloud.boxes[FILED][5] = Message(_raw("a@x"))

        out = world.run(keep_source_label=True)

        assert out["already_in_destination"] == 1
        assert len(world.filed()) == 1
        assert set(world.gmail.boxes[LABEL]) == {11}

    def test_copy_is_still_compared_byte_for_byte(self, world: World) -> None:
        world.add(11, "a@x")
        world.icloud.mangle = True

        out = world.run(keep_source_label=True)

        assert (out["copy_differs"], out["copied_label_kept"]) == (1, 0)
        assert out["needs_attention"][0]["state"] == "copy_differs"

    def test_repeat_run_makes_no_second_copy(self, world: World) -> None:
        world.add(11, "a@x")
        world.run(keep_source_label=True)

        out = world.run(keep_source_label=True)

        assert (out["already_in_destination"], len(world.filed())) == (1, 1)

    def test_rows_still_to_copy_come_before_those_already_there(
        self, world: World
    ) -> None:
        # The label stays, so a list started again still holds every row
        # already done. Reading those again first would hold up the rest.
        world.add(11, "a@x")
        world.add(12, "b@x")
        world.icloud.boxes[FILED][5] = Message(_raw("a@x"))
        ticks = iter([0.0, 100.0])

        pid = world.preview(keep_source_label=True)["preview_id"]
        out = world.commit(pid, clock=lambda: next(ticks, 100.0))

        assert (out["copied_label_kept"], out["remaining"]) == (1, 1)

    def test_default_run_keeps_the_order_of_the_list(self, world: World) -> None:
        world.add(11, "a@x")
        world.add(12, "b@x")
        world.icloud.boxes[FILED][5] = Message(_raw("a@x"))
        ticks = iter([0.0, 100.0])

        pid = world.preview()["preview_id"]
        out = world.commit(pid, clock=lambda: next(ticks, 100.0))

        assert (out["already_in_destination"], out["transferred"]) == (1, 0)

    def test_append_that_landed_without_an_answer_is_not_repeated(
        self, world: World
    ) -> None:
        raw = world.add(11, "a@x").raw
        world.icloud.fail_once["append"] = OSError("timed out")
        first = world.run(keep_source_label=True)
        world.icloud.boxes[FILED][5] = Message(raw)  # it had landed

        second = world.run(keep_source_label=True)

        assert (first["unknown"], second["already_in_destination"]) == (1, 1)
        assert len(world.filed()) == 1
        assert world.gmail.writes == []

    def test_an_expired_preview_says_to_set_it_again(self, world: World) -> None:
        with pytest.raises(qm.PreviewNotFoundError, match="keep_source_label"):
            world.commit("nope")

    def test_a_later_run_without_it_takes_the_label_off(self, world: World) -> None:
        world.add(11, "a@x")
        world.run(keep_source_label=True)

        out = world.run()

        assert out["already_in_destination"] == 1
        assert world.gmail.boxes[LABEL] == {}
        assert len(world.filed()) == 1

    def test_line_break_copy_is_counted(self, world: World) -> None:
        world.add(11, "a@x")
        world.icloud.append_adds_line_break = True
        out = world.run(keep_source_label=True)
        assert out["copied_label_kept"] == 1
        assert out["accepted_with_trailing_line_break"] == 1

    def test_both_answers_and_the_receipt_say_so(self, world: World) -> None:
        world.add(11, "a@x")

        preview = world.preview(keep_source_label=True)
        out = world.commit(preview["preview_id"])

        assert preview["keep_source_label"] is True
        assert out["keep_source_label"] is True
        receipt = json.loads(world.receipts.read_text())
        assert receipt["state"] == "copied_label_kept"
        assert receipt["keep_source_label"] is True

    def test_default_answers_and_receipt_are_as_before(self, world: World) -> None:
        world.add(11, "a@x")

        preview = world.preview()
        out = world.commit(preview["preview_id"])

        assert world.gmail.boxes[LABEL] == {}
        for answer in (preview, out, json.loads(world.receipts.read_text())):
            assert "keep_source_label" not in answer
            assert "copied_label_kept" not in answer
