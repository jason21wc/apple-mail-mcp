"""Server-level tests for the list-driven transfer tools (fork-local)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from apple_mail_fast_mcp import list_transfers, query_moves, security, server
from apple_mail_fast_mcp.exceptions import MailKeychainEntryNotFoundError
from tests.unit.test_list_transfers import FILED, LABEL, World


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> World:
    world = World(tmp_path)
    world.add(11, "a@x")
    world.add(12, "b@x")
    connectors = {"Work": world.gmail, "iCloud": world.icloud}
    monkeypatch.setattr(server, "_list_transfer_store", world.store)
    monkeypatch.setattr(
        query_moves, "connector_for", lambda _mail, account: connectors[account]
    )
    monkeypatch.setattr(server.mail, "_same_account", lambda a, b: a == b, raising=False)
    monkeypatch.setenv("APPLE_MAIL_MCP_HOME", str(tmp_path / "home"))
    monkeypatch.delenv("MAIL_TEST_MODE", raising=False)
    return world


async def _preview(world: World, **over: Any) -> dict[str, Any]:
    args: dict[str, Any] = {
        "source_account": "Work",
        "account": "iCloud",
        "list_file": str(world.write()),
    }
    args.update(over)
    return await server.preview_transfer_by_list(**args)


def _no_writes(world: World) -> bool:
    return world.gmail.writes == [] and world.icloud.writes == []


class TestPreviewTool:
    async def test_success_holds_the_rows_and_changes_nothing(self, world: World) -> None:
        out = await _preview(world)
        assert out["success"] is True
        assert out["to_copy"] == 2
        assert out["preview_id"]
        assert out["content_is_untrusted"] is True
        assert _no_writes(world)

    async def test_a_badly_built_list_is_a_validation_error(self, world: World) -> None:
        world.lines.append(world.lines[0])
        out = await _preview(world)
        assert out["success"] is False
        assert out["error_type"] == "validation_error"

    async def test_a_relative_path_is_a_validation_error(self, world: World) -> None:
        out = await _preview(world, list_file="list.csv")
        assert out["success"] is False
        assert out["error_type"] == "validation_error"

    async def test_a_source_that_is_not_gmail_is_unsupported(self, world: World) -> None:
        world.gmail.gmail = False
        out = await _preview(world)
        assert out["success"] is False
        assert out["error_type"] == "unsupported_account"

    async def test_no_stored_password_names_the_setup_command(
        self, world: World, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def refuse(_mail: Any, account: str) -> Any:
            error = MailKeychainEntryNotFoundError("no password")
            error.mail_account = account  # type: ignore[attr-defined]
            raise error

        monkeypatch.setattr(query_moves, "connector_for", refuse)
        monkeypatch.setattr(server, "_imap_setup_command", lambda account: f"setup {account}")
        out = await _preview(world)
        assert out["error_type"] == "imap_required"
        assert out["setup_command"] == "setup Work"

    async def test_rate_limit_is_honoured(
        self, world: World, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        limited = {"success": False, "error_type": "rate_limited"}
        monkeypatch.setattr(server, "check_rate_limit", lambda *_a, **_k: limited)
        assert await _preview(world) is limited

    @pytest.mark.parametrize("outside", ["source_account", "account"])
    async def test_test_mode_refuses_either_account_outside_the_test_account(
        self, world: World, monkeypatch: pytest.MonkeyPatch, outside: str
    ) -> None:
        monkeypatch.setenv("MAIL_TEST_MODE", "true")
        monkeypatch.setenv("MAIL_TEST_ACCOUNT", "Work" if outside == "account" else "iCloud")
        monkeypatch.setattr(security, "_get_test_account_identifiers", lambda a: {a})
        out = await _preview(world)
        assert out["success"] is False
        assert out["error_type"] == "safety_violation"
        assert _no_writes(world)


class TestCommitTool:
    async def test_files_the_messages_and_removes_the_label(self, world: World) -> None:
        pid = (await _preview(world))["preview_id"]
        out = await server.commit_transfer_by_list(pid, max_count=10)
        assert out["success"] is True
        assert out["transferred"] == 2
        assert out["outcome"] == "complete"
        assert len(world.icloud.boxes[FILED]) == 2
        assert world.gmail.boxes[LABEL] == {}

    async def test_copy_only_is_set_at_the_preview_and_followed_by_the_commit(
        self, world: World, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        logged: list[dict[str, Any]] = []
        monkeypatch.setattr(
            server.operation_logger, "log_operation",
            lambda _op, params, _result: logged.append(params),
        )
        preview = await _preview(world, keep_source_label=True)
        out = await server.commit_transfer_by_list(preview["preview_id"], max_count=10)
        assert preview["keep_source_label"] is True
        assert (out["copied_label_kept"], out["transferred"]) == (2, 0)
        assert len(world.icloud.boxes[FILED]) == 2
        assert len(world.gmail.boxes[LABEL]) == 2
        assert world.gmail.writes == []
        assert [entry["keep_source_label"] for entry in logged] == [True, True]
        assert logged[1]["copied_label_kept"] == 2

    async def test_receipts_go_beside_the_other_bulk_tools(
        self, world: World, tmp_path: Path
    ) -> None:
        pid = (await _preview(world))["preview_id"]
        await server.commit_transfer_by_list(pid, max_count=10)
        lines = (tmp_path / "home" / "query_move_receipts.jsonl").read_text().splitlines()
        assert len(lines) == 2
        assert '"transfer_by_list"' in lines[0]

    async def test_an_unknown_preview_id_is_an_error(self, world: World) -> None:
        out = await server.commit_transfer_by_list("nope", max_count=10)
        assert out["success"] is False
        assert out["error_type"] == "preview_not_found"

    async def test_max_count_below_the_preview_files_nothing(self, world: World) -> None:
        pid = (await _preview(world))["preview_id"]
        out = await server.commit_transfer_by_list(pid, max_count=1)
        assert out["success"] is False
        assert out["error_type"] == "max_count_exceeded"
        assert _no_writes(world)

    async def test_a_commit_that_fails_outright_says_nothing_was_filed(
        self, world: World
    ) -> None:
        pid = (await _preview(world))["preview_id"]
        world.gmail.fail["fetch"] = OSError("cannot read from timed out object")
        out = await server.commit_transfer_by_list(pid, max_count=10)
        assert out["success"] is False
        assert out["error_type"] == "imap_error"
        assert "No message was copied" in out["nothing_changed"]
        assert _no_writes(world)
        # The preview is still held, so the same call can simply be made again.
        del world.gmail.fail["fetch"]
        again = await server.commit_transfer_by_list(pid, max_count=10)
        assert again["transferred"] == 2

    async def test_a_message_needing_attention_is_marked_untrusted(
        self, world: World
    ) -> None:
        pid = (await _preview(world))["preview_id"]
        world.icloud.mangle = True
        out = await server.commit_transfer_by_list(pid, max_count=10)
        assert out["success"] is True
        assert out["copy_differs"] >= 1
        assert out["needs_attention"]
        assert out["content_is_untrusted"] is True
        assert len(world.gmail.boxes[LABEL]) == 2

    async def test_an_audit_log_failure_does_not_hide_the_result(
        self, world: World, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        pid = (await _preview(world))["preview_id"]

        def broken(*_a: Any, **_k: Any) -> None:
            raise OSError("disk full")

        monkeypatch.setattr(server.operation_logger, "log_operation", broken)
        out = await server.commit_transfer_by_list(pid, max_count=10)
        assert out["success"] is True
        assert out["transferred"] == 2
        assert "disk full" in out["audit_log_error"]

    async def test_test_mode_is_checked_again_at_commit(
        self, world: World, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        pid = (await _preview(world))["preview_id"]
        monkeypatch.setenv("MAIL_TEST_MODE", "true")
        monkeypatch.setenv("MAIL_TEST_ACCOUNT", "Work")
        monkeypatch.setattr(security, "_get_test_account_identifiers", lambda a: {a})
        out = await server.commit_transfer_by_list(pid, max_count=10)
        assert out["success"] is False
        assert out["error_type"] == "safety_violation"
        assert _no_writes(world)

    async def test_rate_limit_is_honoured(
        self, world: World, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        pid = (await _preview(world))["preview_id"]
        limited = {"success": False, "error_type": "rate_limited"}
        monkeypatch.setattr(server, "check_rate_limit", lambda *_a, **_k: limited)
        assert await server.commit_transfer_by_list(pid, max_count=10) is limited
        assert _no_writes(world)


def test_both_tools_are_rate_limited_and_account_gated() -> None:
    for name in ("preview_transfer_by_list", "commit_transfer_by_list"):
        assert security.OPERATION_TIERS[name] == "expensive_ops"
        assert name in security.ACCOUNT_GATED_OPERATIONS


def test_the_server_keeps_its_own_store() -> None:
    assert isinstance(server._list_transfer_store, list_transfers.Store)
