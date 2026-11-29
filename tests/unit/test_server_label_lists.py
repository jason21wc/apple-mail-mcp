"""Server-layer tests for preview_add_label / commit_add_label.

``label_lists`` itself is covered in test_label_lists.py. These check what
the tool wrappers add: gates, structured errors, the list file, and that a
missing password is reported for the right account.
"""

from __future__ import annotations

import json
import shlex
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest

from apple_mail_fast_mcp import label_lists, server
from apple_mail_fast_mcp.exceptions import MailKeychainEntryNotFoundError
from tests.unit.test_label_lists import LABEL, SOURCE, World, _line, _write


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> World:
    world = World()
    connectors = {"Work": world.gmail_conn, "iCloud": world.icloud_conn}
    monkeypatch.setattr(server, "mail", MagicMock())
    monkeypatch.setattr(server, "_label_store", label_lists.LabelStore())
    monkeypatch.setattr(server, "_export_connector", lambda name: connectors[name])
    monkeypatch.setattr(server, "_label_receipts_path", lambda: tmp_path / "receipts.jsonl")
    monkeypatch.delenv("MAIL_TEST_MODE", raising=False)
    return world


def _list(world: World, tmp_path: Path, uids: tuple[int, ...] = (1, 2, 3)) -> str:
    for uid in uids:
        world.pair(uid)
    return str(_write(tmp_path / "pairs.csv", [_line(uid) for uid in uids]))


async def _preview(list_file: str, **overrides: Any) -> dict[str, Any]:
    args: dict[str, Any] = {
        "account": "Work", "source_mailbox": SOURCE, "label": LABEL,
        "list_file": list_file,
    }
    args.update(overrides)
    return await server.preview_add_label(**args)


class TestPreviewTool:
    async def test_success_changes_nothing(self, world: World, tmp_path: Path) -> None:
        out = await _preview(_list(world, tmp_path))
        assert out["success"] is True
        assert out["to_label"] == 3
        assert out["preview_id"]
        assert world.labelled() == []
        assert "content_is_untrusted" not in out  # counts only, no samples

    async def test_samples_mark_the_response_untrusted(
        self, world: World, tmp_path: Path
    ) -> None:
        list_file = _list(world, tmp_path)
        del world.icloud.folders["Opportunities/Hotels"][102]
        out = await _preview(list_file)
        assert out["left_out"]["copy_missing"] == 1
        assert out["content_is_untrusted"] is True

    @pytest.mark.parametrize(
        ("change", "error_type"),
        [
            ({"label": "[Gmail]/Trash"}, "validation_error"),
            ({"label": "No Such Label"}, "not_found"),
            ({"list_file": "relative.csv"}, "validation_error"),
        ],
    )
    async def test_structured_errors(
        self, world: World, tmp_path: Path, change: dict[str, Any], error_type: str
    ) -> None:
        list_file = _list(world, tmp_path)
        out = await _preview(**{"list_file": list_file, **change})
        assert out["success"] is False
        assert out["error_type"] == error_type
        assert world.labelled() == []

    async def test_not_gmail_is_unsupported(self, world: World, tmp_path: Path) -> None:
        list_file = _list(world, tmp_path)
        world.gmail.gmail = False
        out = await _preview(list_file)
        assert out["error_type"] == "unsupported_account"

    async def test_a_bad_file_error_does_not_quote_the_file(
        self, world: World, tmp_path: Path
    ) -> None:
        path = tmp_path / "pairs.csv"
        path.write_text("uidvalidity,uid\nTOP-SECRET,1\n")
        out = await _preview(str(path))
        assert out["error_type"] == "validation_error"
        assert "TOP-SECRET" not in json.dumps(out)

    async def test_a_missing_password_names_the_account_that_lacks_it(
        self, world: World, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        list_file = _list(world, tmp_path)

        def connector(name: str) -> Any:
            if name == "iCloud":
                raise MailKeychainEntryNotFoundError("No Keychain entry")
            return world.gmail_conn

        monkeypatch.setattr(server, "_export_connector", connector)
        out = await _preview(list_file)
        assert out["error_type"] == "imap_required"
        assert shlex.split(out["setup_command"])[-1] == "--account=iCloud"

    async def test_test_mode_covers_the_copy_account_too(
        self, world: World, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        list_file = _list(world, tmp_path)
        monkeypatch.setenv("MAIL_TEST_MODE", "true")
        monkeypatch.setenv("MAIL_TEST_ACCOUNT", "Work")
        out = await _preview(list_file)
        assert out["success"] is False
        assert world.icloud.selected == []

    async def test_rate_limited(
        self, world: World, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        list_file = _list(world, tmp_path)
        limited = {"success": False, "error_type": "rate_limited"}
        monkeypatch.setattr(server, "check_rate_limit", lambda *_a, **_k: limited)
        assert await _preview(list_file) == limited


class TestCommitTool:
    async def test_labels_and_writes_a_receipt(
        self, world: World, tmp_path: Path
    ) -> None:
        preview = await _preview(_list(world, tmp_path))
        out = await server.commit_add_label(preview["preview_id"], max_count=3)
        assert out["success"] is True
        assert out["outcome"] == "complete"
        assert out["labelled"] == 3
        assert world.labelled() == [1, 2, 3]
        record = json.loads((tmp_path / "receipts.jsonl").read_text())
        assert [m["uid"] for m in record["messages"]] == [1, 2, 3]

    async def test_counts_only(self, world: World, tmp_path: Path) -> None:
        preview = await _preview(_list(world, tmp_path))
        out = await server.commit_add_label(preview["preview_id"], max_count=3)
        text = json.dumps(out)
        assert "example.org" not in text
        assert "content_is_untrusted" not in out

    async def test_max_count_too_small(self, world: World, tmp_path: Path) -> None:
        preview = await _preview(_list(world, tmp_path))
        out = await server.commit_add_label(preview["preview_id"], max_count=2)
        assert out["error_type"] == "max_count_exceeded"
        assert world.labelled() == []

    async def test_unknown_preview(self, world: World) -> None:
        out = await server.commit_add_label("nope", max_count=5)
        assert out["error_type"] == "preview_not_found"

    async def test_a_failed_store_is_a_failure_with_counts(
        self, world: World, tmp_path: Path
    ) -> None:
        preview = await _preview(_list(world, tmp_path))
        world.gmail.fail_store = TimeoutError("timed out")
        out = await server.commit_add_label(preview["preview_id"], max_count=3)
        assert out["success"] is False
        assert out["error_type"] == "imap_error"
        assert out["remaining"] == 3
        assert out["server_slow"] is True

    async def test_a_logging_failure_does_not_hide_the_result(
        self, world: World, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        preview = await _preview(_list(world, tmp_path))

        def boom(*_args: Any, **_kwargs: Any) -> None:
            raise OSError("disk full")

        monkeypatch.setattr(server.operation_logger, "log_operation", boom)
        out = await server.commit_add_label(preview["preview_id"], max_count=3)
        assert out["success"] is True
        assert out["labelled"] == 3
        assert "disk full" in out["audit_log_error"]

    async def test_test_mode_gate(
        self, world: World, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        preview = await _preview(_list(world, tmp_path))
        monkeypatch.setenv("MAIL_TEST_MODE", "true")
        monkeypatch.setenv("MAIL_TEST_ACCOUNT", "SomethingElse")
        out = await server.commit_add_label(preview["preview_id"], max_count=3)
        assert out["success"] is False
        assert world.labelled() == []
