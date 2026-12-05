"""Server-level tests for the list-driven move tools (fork-local)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastmcp.server.elicitation import AcceptedElicitation, DeclinedElicitation

from apple_mail_fast_mcp import list_moves, query_moves, security, server
from apple_mail_fast_mcp.exceptions import MailKeychainEntryNotFoundError
from tests.unit.test_list_moves import ACCOUNT, DEST, World, row, write


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> World:
    world = World(tmp_path / "mail", [(1, 2), (3, 4)])
    (tmp_path / "mail").mkdir()
    inner = query_moves.PreviewStore()
    monkeypatch.setattr(server, "_query_move_store", inner)
    monkeypatch.setattr(server, "_list_move_store", list_moves.ListStore(inner=inner))
    monkeypatch.setattr(
        query_moves, "connector_for", lambda _mail, _account: world.connector
    )
    monkeypatch.setenv("APPLE_MAIL_MCP_HOME", str(tmp_path / "home"))
    monkeypatch.delenv("MAIL_TEST_MODE", raising=False)
    return world


async def _preview(world: World, **over: Any) -> dict[str, Any]:
    args: dict[str, Any] = {
        "account": ACCOUNT,
        "list_file": str(write(world.tmp_path, world.rows)),
        "destination_mailbox": DEST,
    }
    args.update(over)
    return await server.preview_move_by_list(**args)


class TestPreviewTool:
    async def test_success_is_marked_untrusted_and_moves_nothing(self, world: World) -> None:
        out = await _preview(world)
        assert out["success"] is True
        assert out["to_move"] == 2
        assert out["preview_id"]
        assert out["content_is_untrusted"] is True
        assert world.server.copies == []

    async def test_a_badly_built_list_is_a_validation_error(self, world: World) -> None:
        world.rows.append(row(1, 2))
        out = await _preview(world)
        assert out["success"] is False
        assert out["error_type"] == "validation_error"
        assert world.server.selected is None

    async def test_a_relative_path_is_a_validation_error(self, world: World) -> None:
        out = await _preview(world, list_file="list.csv")
        assert out["error_type"] == "validation_error"

    async def test_gmail_is_refused(self, world: World) -> None:
        world.server.capabilities = (b"MOVE", b"X-GM-EXT-1")
        assert (await _preview(world))["error_type"] == "unsupported_account"

    async def test_missing_destination(self, world: World) -> None:
        out = await _preview(world, destination_mailbox="Nowhere")
        assert out["error_type"] == "not_found"

    async def test_missing_imap_credentials_fail_closed(
        self, world: World, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def no_creds(_mail: Any, _account: str) -> Any:
            raise MailKeychainEntryNotFoundError("no entry")

        monkeypatch.setattr(query_moves, "connector_for", no_creds)
        out = await _preview(world)
        assert out["success"] is False
        assert out["error_type"] == "imap_required"

    async def test_test_mode_blocks_a_real_account(
        self, world: World, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("MAIL_TEST_MODE", "true")
        monkeypatch.setenv("MAIL_TEST_ACCOUNT", "TestAccount")
        monkeypatch.setattr(security, "_get_test_account_identifiers", lambda a: {a})
        out = await _preview(world)
        assert out["error_type"] == "safety_violation"
        assert world.server.selected is None


class TestCommitTool:
    async def test_moves_and_writes_a_receipt(self, world: World, tmp_path: Path) -> None:
        pid = (await _preview(world))["preview_id"]
        out = await server.commit_move_by_list(pid, max_count=10)
        assert out["success"] is True
        assert (out["moved"], out["outcome"]) == (2, "complete")
        assert sorted(world.news) == [2, 4, 999]
        receipt = tmp_path / "home" / "query_move_receipts.jsonl"
        record = json.loads(receipt.read_text().splitlines()[0])
        assert record["preview_id"] == pid
        assert record["keep_uids"] == {"1": 2, "3": 4}

    async def test_a_keep_copy_gone_since_the_preview(self, world: World) -> None:
        pid = (await _preview(world))["preview_id"]
        del world.news[2]
        out = await server.commit_move_by_list(pid, max_count=10)
        assert out["success"] is True
        assert out["moved"] == 1
        assert out["left_out_now"] == {"keep_missing": 1}
        assert 1 in world.news

    async def test_unknown_preview_id(self, world: World) -> None:
        out = await server.commit_move_by_list("nope", max_count=10)
        assert out["success"] is False
        assert out["error_type"] == "preview_not_found"

    async def test_a_query_move_id_is_not_accepted(self, world: World) -> None:
        # The two tools hold their previews apart: neither commits the other's.
        pid = (await _preview(world))["preview_id"]
        out = await server.commit_move_by_query(pid, max_count=10)
        assert out["error_type"] == "preview_not_found"
        assert world.server.copies == []

    async def test_max_count_exceeded(self, world: World) -> None:
        pid = (await _preview(world))["preview_id"]
        out = await server.commit_move_by_list(pid, max_count=1)
        assert out["error_type"] == "max_count_exceeded"
        assert world.server.copies == []

    async def test_failed_outcome_is_not_success(self, world: World) -> None:
        pid = (await _preview(world))["preview_id"]

        def fail(_uids: list[int]) -> None:
            raise OSError("dropped")

        world.server.before["copy"] = fail
        out = await server.commit_move_by_list(pid, max_count=10)
        assert out["success"] is False
        assert out["outcome"] == "failed"
        assert out["error_type"] == "imap_error"
        assert sorted(world.news) == [1, 2, 3, 4, 999]

    async def test_confirmed_move_survives_an_audit_log_failure(
        self, world: World, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        pid = (await _preview(world))["preview_id"]

        def boom(*_a: Any, **_k: Any) -> None:
            raise OSError("audit log unavailable")

        monkeypatch.setattr(server.operation_logger, "log_operation", boom)
        out = await server.commit_move_by_list(pid, max_count=10)
        assert out["success"] is True
        assert out["moved"] == 2
        assert "audit_log_error" in out

    async def test_trash_destination_requires_confirmation(self, world: World) -> None:
        world.server.box("Deleted Messages", {})
        pid = (await _preview(world, destination_mailbox="Deleted Messages"))["preview_id"]

        blocked = await server.commit_move_by_list(pid, max_count=10, ctx=None)
        assert blocked["error_type"] == "confirmation_required"

        declined = MagicMock()
        declined.elicit = AsyncMock(return_value=DeclinedElicitation())
        out = await server.commit_move_by_list(pid, max_count=10, ctx=declined)
        assert out["error_type"] == "cancelled"
        assert world.server.copies == []

        accepted = MagicMock()
        accepted.elicit = AsyncMock(return_value=AcceptedElicitation(data=True))
        out = await server.commit_move_by_list(pid, max_count=10, ctx=accepted)
        assert out["moved"] == 2

    async def test_to_delete_is_not_a_trash_prompt(self, world: World) -> None:
        pid = (await _preview(world))["preview_id"]
        ctx = MagicMock()
        ctx.elicit = AsyncMock()
        out = await server.commit_move_by_list(pid, max_count=10, ctx=ctx)
        assert out["moved"] == 2
        ctx.elicit.assert_not_called()

    async def test_test_mode_blocks_a_real_account(
        self, world: World, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        pid = (await _preview(world))["preview_id"]
        monkeypatch.setenv("MAIL_TEST_MODE", "true")
        monkeypatch.setenv("MAIL_TEST_ACCOUNT", "TestAccount")
        monkeypatch.setattr(security, "_get_test_account_identifiers", lambda a: {a})
        out = await server.commit_move_by_list(pid, max_count=10)
        assert out["error_type"] == "safety_violation"
        assert world.server.copies == []
