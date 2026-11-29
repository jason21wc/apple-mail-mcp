"""Tests for what the 2026-11-28 retest of the inventory asked of the manifest.

A match between two accounts on Message-ID, sender and subject proves
little: the sender chooses all three. Each row now also carries the
message's size and its own ``Date:`` header. Adding a column must not orphan
the manifests already written, so a manifest with the previous header is
brought up to date in place.
"""

from __future__ import annotations

import csv
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from apple_mail_fast_mcp import attachment_exports as ax
from tests.unit.test_attachment_exports import (
    FakeConnector,
    StrictClient,
    _commit,
    _manifest,
    _message,
    _preview,
    _reports,
)

PREVIOUS_FIELDS = (
    "exported_at", "account", "mailbox", "uidvalidity", "uid", "message_id",
    "subject", "date_received", "sender", "to", "cc", "attachment_index",
    "attachment_name", "saved_path", "size", "sha256", "status", "note",
    "export_key",
)


def _plain() -> ax.Naming:
    return ax.build_naming(filename_template="{name}")


def _three() -> dict[int, dict[str, Any]]:
    return {
        uid: _message(uid, f"Hotel thread {uid}", received=datetime(2026, 5, uid, 9, 0))
        for uid in (1, 2, 3)
    }


def _list(conn: FakeConnector, folder: Path) -> dict[str, Any]:
    store = ax.ExportStore()
    preview = _preview(conn, store, folder, naming=_plain(), manifest_only=True)
    return _commit(conn, store, preview["preview_id"])


def _old_manifest(folder: Path, rows: list[dict[str, str]]) -> Path:
    path = folder / ax.MANIFEST_NAME
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=PREVIOUS_FIELDS)
        writer.writeheader()
        writer.writerows(rows)
    return path


def _old_row(uid: int, **more: str) -> dict[str, str]:
    row = dict.fromkeys(PREVIOUS_FIELDS, "")
    row.update(
        exported_at="2026-11-28T01:00:00.000000+00:00", account="iCloud",
        mailbox="Opportunities/Hotels", uidvalidity="7", uid=str(uid),
        message_id=f"old{uid}@example.org", subject=f"Old, with a comma {uid}",
        date_received="2025-01-02T03:04:05+00:00", sender="owen@example.org",
        status="listed", export_key="k",
    )
    row.update(more)
    return row


class TestHeader:
    def test_date_sent_is_the_new_last_column(self) -> None:
        assert ax.MANIFEST_FIELDS == (*PREVIOUS_FIELDS, "date_sent")


class TestListedRows:
    def test_size_is_the_message_size(self, tmp_path: Path) -> None:
        messages = _three()
        conn = FakeConnector(StrictClient(messages))
        _list(conn, tmp_path)
        rows = {int(r["uid"]): r for r in _manifest(tmp_path)}
        for uid, message in messages.items():
            assert rows[uid]["status"] == "listed"
            assert rows[uid]["size"] == str(len(message["raw"]))

    def test_date_sent_is_the_header_date_in_utc(self, tmp_path: Path) -> None:
        messages = _three()
        messages[1]["sent"] = datetime(
            2026, 4, 30, 23, 15, 7, tzinfo=timezone(timedelta(hours=-6))
        )
        conn = FakeConnector(StrictClient(messages))
        _list(conn, tmp_path)
        row = next(r for r in _manifest(tmp_path) if r["uid"] == "1")
        assert row["date_sent"] == "2026-05-01T05:15:07+00:00"

    def test_a_header_date_without_a_zone_is_kept_as_it_is(self, tmp_path: Path) -> None:
        messages = _three()
        messages[2]["sent"] = datetime(2026, 5, 2, 8, 30)
        conn = FakeConnector(StrictClient(messages))
        _list(conn, tmp_path)
        row = next(r for r in _manifest(tmp_path) if r["uid"] == "2")
        assert row["date_sent"] == "2026-05-02T08:30:00"

    def test_no_header_date_leaves_the_cell_empty(self, tmp_path: Path) -> None:
        messages = _three()
        messages[3]["sent"] = None
        conn = FakeConnector(StrictClient(messages))
        _list(conn, tmp_path)
        row = next(r for r in _manifest(tmp_path) if r["uid"] == "3")
        assert row["date_sent"] == ""
        assert row["status"] == "listed"

    def test_a_message_the_preview_could_not_size_is_read_again(
        self, tmp_path: Path
    ) -> None:
        messages = _three()
        client = StrictClient(messages)
        client.hide_size_once = True
        conn = FakeConnector(client)
        store = ax.ExportStore()
        preview = _preview(conn, store, tmp_path, naming=_plain(), manifest_only=True)
        _commit(conn, store, preview["preview_id"])
        rows = {int(r["uid"]): r for r in _manifest(tmp_path)}
        for uid, message in messages.items():
            assert rows[uid]["size"] == str(len(message["raw"]))
        assert not [p for _, p in client.fetches if "BODY.PEEK[]" in p]

    def test_a_size_the_server_never_gives_is_an_empty_cell(
        self, tmp_path: Path
    ) -> None:
        class NoSizes(StrictClient):
            def fetch(self, uids: list[int], parts: list[str]) -> dict[int, Any]:
                out = super().fetch(uids, parts)
                for data in out.values():
                    data.pop(b"RFC822.SIZE", None)
                return out

        conn = FakeConnector(NoSizes(_three()))
        out = _list(conn, tmp_path)
        assert out["listed"] == 3
        # Unknown is an empty cell, never a zero that reads as a real size.
        assert {r["size"] for r in _manifest(tmp_path)} == {""}

    def test_no_message_is_downloaded_for_it(self, tmp_path: Path) -> None:
        conn = FakeConnector(StrictClient(_three()))
        _list(conn, tmp_path)
        assert not [p for _, p in conn.client.fetches if "BODY.PEEK[]" in p]


class TestFileRows:
    def test_file_rows_keep_the_file_size_and_gain_date_sent(
        self, tmp_path: Path
    ) -> None:
        messages = _reports(4)
        for message in messages.values():
            message["sent"] = datetime(2026, 5, 1, 12, 0, tzinfo=timezone.utc)
        conn = FakeConnector(StrictClient(messages))
        store = ax.ExportStore()
        preview = _preview(conn, store, tmp_path)
        _commit(conn, store, preview["preview_id"])
        rows = [r for r in _manifest(tmp_path) if r["status"] == "saved"]
        assert rows
        for row in rows:
            assert int(row["size"]) == (tmp_path / row["saved_path"]).stat().st_size
            assert row["date_sent"] == "2026-05-01T12:00:00+00:00"


class TestUpgradeInPlace:
    def test_a_previous_manifest_is_upgraded_and_appended_to(
        self, tmp_path: Path
    ) -> None:
        path = _old_manifest(tmp_path, [_old_row(1), _old_row(2, subject="=SUM(A1)")])
        before = path.read_bytes().split(b"\r\n", 1)[1]
        conn = FakeConnector(StrictClient(_three()))

        out = _list(conn, tmp_path)

        assert out["outcome"] == "complete"
        with path.open(newline="", encoding="utf-8") as handle:
            reader = csv.reader(handle)
            assert tuple(next(reader)) == ax.MANIFEST_FIELDS
        # The old rows are byte for byte what they were.
        assert path.read_bytes().split(b"\r\n", 1)[1].startswith(before)
        rows = _manifest(tmp_path)
        assert len(rows) == 5
        old = [r for r in rows if r["account"] == "iCloud" and r["export_key"] == "k"]
        assert [r["message_id"] for r in old] == ["old1@example.org", "old2@example.org"]
        assert all(not r["date_sent"] for r in old)
        new = [r for r in rows if r["export_key"] != "k"]
        assert len(new) == 3
        assert all(r["date_sent"] and r["size"] for r in new)

    def test_nothing_else_is_left_in_the_folder(self, tmp_path: Path) -> None:
        # A folder of its own: the suite keeps the app's data in tmp_path.
        folder = tmp_path / "save"
        folder.mkdir()
        _old_manifest(folder, [_old_row(1)])
        _list(FakeConnector(StrictClient(_three())), folder)
        assert sorted(p.name for p in folder.iterdir()) == [ax.MANIFEST_NAME]

    def test_a_preview_does_not_touch_a_previous_manifest(self, tmp_path: Path) -> None:
        path = _old_manifest(tmp_path, [_old_row(1)])
        before = path.read_bytes()
        conn = FakeConnector(StrictClient(_reports(4)))
        preview = _preview(conn, ax.ExportStore(), tmp_path)
        assert path.read_bytes() == before
        assert "manifest_unreadable" not in preview

    def test_a_previous_manifest_still_counts_for_resume(self, tmp_path: Path) -> None:
        # Export with the current code, then put the manifest back under the
        # previous header: a rerun must still see those messages as done.
        conn = FakeConnector(StrictClient(_reports(4)))
        store = ax.ExportStore()
        preview = _preview(conn, store, tmp_path)
        _commit(conn, store, preview["preview_id"])
        rows = _manifest(tmp_path)
        _old_manifest(tmp_path, [{k: r[k] for k in PREVIOUS_FIELDS} for r in rows])

        again = _preview(conn, ax.ExportStore(), tmp_path)

        assert again["already_exported"] == 4
        assert again["to_export"] == 0

    def test_an_upgraded_manifest_keeps_its_mode(self, tmp_path: Path) -> None:
        path = _old_manifest(tmp_path, [_old_row(1)])
        os.chmod(path, 0o600)
        _list(FakeConnector(StrictClient(_three())), tmp_path)
        assert path.stat().st_mode & 0o777 == 0o600

    @pytest.mark.parametrize(
        "header",
        [
            "a,b,c",
            ",".join(PREVIOUS_FIELDS[:-1]),            # older still: no export_key
            ",".join((*PREVIOUS_FIELDS, "something")),  # a different last column
            ",".join(reversed(PREVIOUS_FIELDS)),
        ],
    )
    def test_any_other_header_is_still_refused(
        self, tmp_path: Path, header: str
    ) -> None:
        path = tmp_path / ax.MANIFEST_NAME
        path.write_text(header + "\r\nx,y,z\r\n", encoding="utf-8")
        before = path.read_bytes()
        conn = FakeConnector(StrictClient(_three()))
        store = ax.ExportStore()
        preview = _preview(conn, store, tmp_path, naming=_plain(), manifest_only=True)
        with pytest.raises(ax.ExportDirectoryError):
            _commit(conn, store, preview["preview_id"])
        assert path.read_bytes() == before

    def test_a_linked_manifest_is_not_followed(self, tmp_path: Path) -> None:
        elsewhere = tmp_path / "elsewhere"
        elsewhere.mkdir()
        target = _old_manifest(elsewhere, [_old_row(1)])
        before = target.read_bytes()
        folder = tmp_path / "save"
        folder.mkdir()
        (folder / ax.MANIFEST_NAME).symlink_to(target)
        conn = FakeConnector(StrictClient(_three()))
        store = ax.ExportStore()
        preview = _preview(conn, store, folder, naming=_plain(), manifest_only=True)
        with pytest.raises(ax.ExportDirectoryError):
            _commit(conn, store, preview["preview_id"])
        assert target.read_bytes() == before

    def test_a_failed_swap_leaves_the_manifest_and_no_temp_file(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        path = _old_manifest(tmp_path, [_old_row(1)])
        before = path.read_bytes()

        def refuse(*_args: Any, **_kwargs: Any) -> None:
            raise OSError(28, "No space left on device")

        monkeypatch.setattr(ax.os, "replace", refuse)
        conn = FakeConnector(StrictClient(_three()))
        store = ax.ExportStore()
        preview = _preview(conn, store, tmp_path, naming=_plain(), manifest_only=True)
        with pytest.raises(ax.ExportDirectoryError, match="it is unchanged"):
            _commit(conn, store, preview["preview_id"])
        assert path.read_bytes() == before
        assert not [p for p in tmp_path.iterdir() if p.name.startswith(".export-")]

    def test_a_manifest_resaved_with_old_mac_line_ends_is_refused(
        self, tmp_path: Path
    ) -> None:
        path = tmp_path / ax.MANIFEST_NAME
        path.write_bytes(
            (",".join(PREVIOUS_FIELDS) + "\r" + "a,b\r" * 50).encode()
        )
        before = path.read_bytes()
        conn = FakeConnector(StrictClient(_three()))
        store = ax.ExportStore()
        preview = _preview(conn, store, tmp_path, naming=_plain(), manifest_only=True)
        with pytest.raises(ax.ExportDirectoryError):
            _commit(conn, store, preview["preview_id"])
        assert path.read_bytes() == before


class TestCollisionHint:
    def test_a_hint_comes_with_duplicate_paths(self, tmp_path: Path) -> None:
        naming = ax.build_naming(filename_template="{received:%Y} {name}")
        conn = FakeConnector(StrictClient(_reports(4)))
        preview = _preview(conn, ax.ExportStore(), tmp_path, naming=naming)
        assert preview["duplicate_target_paths"] == 4
        hint = preview["duplicate_hint"]
        assert "{uid}" in hint and "{subject}" in hint and "suffix" in hint
        # The name includes the attachment's own, so a clash is only possible.
        assert "if their attachments have the same name" in hint
        assert "name_collision" in hint

    def test_the_hint_says_what_each_setting_does(self, tmp_path: Path) -> None:
        naming = ax.build_naming(filename_template="{received:%Y} report.txt")
        conn = FakeConnector(StrictClient(_reports(4)))
        hints = {
            mode: _preview(
                conn, ax.ExportStore(), tmp_path, naming=naming, if_exists=mode
            )["duplicate_hint"]
            for mode in ("skip", "overwrite", "suffix")
        }
        assert "name_collision" in hints["skip"]
        assert "only the last is kept" in hints["overwrite"]
        assert "numbered name" in hints["suffix"]
        assert 'pass if_exists="suffix"' not in hints["suffix"]
        assert all("another message also gets" in h for h in hints.values())

    def test_no_hint_without_duplicates(self, tmp_path: Path) -> None:
        conn = FakeConnector(StrictClient(_reports(4)))
        preview = _preview(conn, ax.ExportStore(), tmp_path)
        assert preview["duplicate_target_paths"] == 0
        assert "duplicate_hint" not in preview
