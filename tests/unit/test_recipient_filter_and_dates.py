"""Tests for two follow-ups from the 2026-11-27 field test.

A recipient filter: half of a "mail involving this person" job is mail
where they are only on To or Cc, which a sender filter cannot select.

One clock for dates: date ranges were worked out from this machine's local
day while the server filters on its own, so a suggested range and the
preview of that range disagreed by a day at the edges.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest

from apple_mail_fast_mcp import attachment_exports as ax
from apple_mail_fast_mcp import date_windows as dw
from apple_mail_fast_mcp import query_moves as qm
from apple_mail_fast_mcp import search_summary as ss
from apple_mail_fast_mcp import server
from tests.unit.test_attachment_exports import (
    FakeConnector,
    StrictClient,
    _commit,
    _manifest,
    _message,
    _preview,
)

OWEN = "owen@uscanrealestate.com"
UTC = timezone.utc
DENVER = timezone(timedelta(hours=-7))


@pytest.fixture(autouse=True)
def _a_clock_west_of_utc(monkeypatch: pytest.MonkeyPatch) -> Any:
    """Run every test here as if the machine were in Denver.

    On a machine set to UTC (a CI runner, usually) the local day and the
    server's day are the same, and a version that still used local days
    would pass. Pinning a zone west of UTC makes the two differ.
    """
    import time

    monkeypatch.setenv("TZ", "America/Denver")
    time.tzset()
    yield
    monkeypatch.undo()
    time.tzset()


# --------------------------------------------------------------- recipient


class TestRecipientCriteria:
    def test_matches_to_or_cc(self) -> None:
        assert qm.build_criteria(qm.Selector(recipient_contains=OWEN)) == [
            "OR", "TO", OWEN, "CC", OWEN,
        ]

    def test_combines_with_the_other_filters(self) -> None:
        selector = qm.Selector(
            sender_contains="a@x.com", recipient_contains=OWEN, date_to="2026-05-16"
        )
        assert qm.build_criteria(selector) == [
            "FROM", "a@x.com", "BEFORE", "17-May-2026", "OR", "TO", OWEN, "CC", OWEN,
        ]

    def test_counts_as_a_positive_filter_on_its_own(self) -> None:
        qm.build_criteria(qm.Selector(recipient_contains=OWEN))  # does not raise

    @pytest.mark.parametrize("blank", ["", "   "])
    def test_blank_is_rejected_not_ignored(self, blank: str) -> None:
        with pytest.raises(ValueError, match="recipient_contains"):
            qm.build_criteria(qm.Selector(recipient_contains=blank, date_to="2026-05-16"))

    def test_control_characters_are_rejected(self) -> None:
        with pytest.raises(ValueError, match="control character"):
            qm.build_criteria(qm.Selector(recipient_contains="a\r\nb"))

    def test_non_ascii_asks_for_a_charset(self) -> None:
        from apple_mail_fast_mcp.imap_connector import _search_charset

        criteria = qm.build_criteria(qm.Selector(recipient_contains="zoë@x.com"))
        assert _search_charset(criteria) == "UTF-8"

    def test_is_recorded_with_the_selector(self) -> None:
        assert qm.Selector(recipient_contains=OWEN).as_dict() == {
            "recipient_contains": OWEN
        }


class TestRecipientOnEachTool:
    def test_export_preview_searches_by_recipient(self, tmp_path: Path) -> None:
        conn = FakeConnector(StrictClient({1: _message(1, "Sheraton ABQ")}))
        _preview(
            conn, ax.ExportStore(), tmp_path,
            selector=qm.Selector(recipient_contains=OWEN),
            naming=ax.build_naming(), manifest_only=True,
        )
        assert conn.client.searches == [["OR", "TO", OWEN, "CC", OWEN]]

    def test_summary_searches_by_recipient(self) -> None:
        client = StrictClient({1: _message(1, "Sheraton ABQ")})
        out = ss.summarize(
            FakeConnector(client), mailbox="Opportunities", by="address",
            recipient_contains=OWEN, date_from="2026-05-01",
        )
        assert client.searches == [
            ["SINCE", "01-May-2026", "OR", "TO", OWEN, "CC", OWEN]
        ]
        assert out["total"] == 1

    def test_summary_rejects_a_blank_recipient(self) -> None:
        with pytest.raises(ValueError, match="recipient_contains"):
            ss.summarize(
                FakeConnector(StrictClient({})), mailbox="X", recipient_contains=" "
            )


@pytest.fixture
def tools(monkeypatch: pytest.MonkeyPatch) -> FakeConnector:
    messages = {1: _message(1, "Sheraton ABQ")}
    messages[1]["cc"] = (OWEN,)
    connector = FakeConnector(StrictClient(messages))
    mail = MagicMock()
    mail.search_messages.return_value = []
    monkeypatch.setattr(server, "mail", mail)
    monkeypatch.setattr(server, "_export_store", ax.ExportStore())
    monkeypatch.setattr(server, "_export_connector", lambda _account: connector)
    monkeypatch.setattr(qm, "connector_for", lambda _mail, _account: connector)
    monkeypatch.delenv("MAIL_TEST_MODE", raising=False)
    return connector


class TestRecipientThroughTheServer:
    async def test_attachment_export_preview(
        self, tools: FakeConnector, tmp_path: Path
    ) -> None:
        out = await server.preview_attachment_export(
            account="iCloud", mailbox="Opportunities", save_directory=str(tmp_path),
            recipient_contains=OWEN, manifest_only=True,
        )
        assert out["success"] is True
        assert out["matched"] == 1
        assert tools.client.searches == [["OR", "TO", OWEN, "CC", OWEN]]

    def test_statistics_uses_imap_and_never_the_search_path(
        self, tools: FakeConnector
    ) -> None:
        """The ordinary search path has no recipient filter; dropping the
        filter silently there would widen the answer."""
        out = server.get_statistics(
            account="iCloud", mailbox="Opportunities", recipient_contains=OWEN,
            date_from="2026-05-01",
        )
        assert out["success"] is True
        assert out["statistics"]["total"] == 1
        assert tools.client.searches == [
            ["SINCE", "01-May-2026", "OR", "TO", OWEN, "CC", OWEN]
        ]
        server.mail.search_messages.assert_not_called()

    def test_move_preview_accepts_the_parameter(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        seen: dict[str, Any] = {}

        def fake_preview(_connector: Any, _store: Any, **kwargs: Any) -> dict[str, Any]:
            seen.update(kwargs)
            return {"matched": 0, "preview_id": None}

        monkeypatch.setattr(server, "mail", MagicMock())
        monkeypatch.setattr(qm, "connector_for", lambda _mail, _account: object())
        monkeypatch.setattr(qm, "preview", fake_preview)
        monkeypatch.delenv("MAIL_TEST_MODE", raising=False)
        out = server.preview_move_by_query(
            "iCloud", "Opportunities", "_To Delete", recipient_contains=OWEN
        )
        assert out["success"] is True
        assert seen["selector"].recipient_contains == OWEN


# -------------------------------------------------------------------- dates


class TestServerDay:
    def test_an_aware_time_keeps_the_day_the_server_sent(self) -> None:
        late = datetime(2025, 7, 6, 23, 30, tzinfo=UTC)
        assert dw.server_day(late) == date(2025, 7, 6)
        # In Denver that moment is still the afternoon of the 6th, but an
        # early-morning UTC time is the evening before there.
        early = datetime(2025, 7, 7, 2, 0, tzinfo=UTC)
        assert dw.server_day(early) == date(2025, 7, 7)
        assert dw.local_naive(early.astimezone(DENVER)).tzinfo is None

    def test_a_naive_time_is_taken_as_it_is(self) -> None:
        assert dw.server_day(datetime(2025, 7, 6, 23, 30)) == date(2025, 7, 6)
        assert dw.local_naive(datetime(2025, 7, 6, 23, 30)) == datetime(2025, 7, 6, 23, 30)

    def test_anything_else_is_no_day(self) -> None:
        assert dw.server_day(None) is None
        assert dw.server_day("2025-07-06") is None
        assert dw.local_naive(None) is None

    def test_server_times_asks_for_unconverted_times_and_puts_it_back(self) -> None:
        client = MagicMock()
        client.normalise_times = True
        with dw.server_times(client):
            assert client.normalise_times is False
        assert client.normalise_times is True

    def test_server_times_restores_after_an_error(self) -> None:
        client = MagicMock()
        client.normalise_times = True
        with pytest.raises(RuntimeError), dw.server_times(client):
            raise RuntimeError("boom")
        assert client.normalise_times is True


class TestWindowsUseTheServersDay:
    def test_days_are_bucketed_as_the_server_will_filter_them(self) -> None:
        """02:00 UTC on the 7th is the 6th in local time west of UTC. The
        server's date filter puts it on the 7th, so the windows must too."""
        client = MagicMock()
        client.normalise_times = True
        seen: list[bool] = []

        def fetch(chunk: list[int], parts: list[str]) -> dict[int, dict[bytes, Any]]:
            seen.append(client.normalise_times)
            return {
                1: {b"INTERNALDATE": datetime(2025, 7, 6, 12, 0, tzinfo=UTC)},
                2: {b"INTERNALDATE": datetime(2025, 7, 7, 2, 0, tzinfo=UTC)},
            }

        client.fetch.side_effect = fetch
        counts = dw.read_day_counts(client, [1, 2])
        assert counts == {date(2025, 7, 6): 1, date(2025, 7, 7): 1}
        assert seen == [False]
        assert client.normalise_times is True


class TestMovePreviewReportsTheServersDay:
    def test_dates_fall_inside_the_range_that_was_asked_for(self) -> None:
        """The field-test symptom: a range starting on the 7th was previewed
        and reported its oldest message as the 6th, because 02:00 UTC on the
        7th is the evening of the 6th in Denver."""
        from tests.unit.test_query_moves import FakeConnector as MoveConnector
        from tests.unit.test_query_moves import _client as move_client

        when = datetime(2025, 7, 7, 2, 0, tzinfo=UTC)
        local = when.astimezone().replace(tzinfo=None)
        assert local.date() == date(2025, 7, 6)  # the zone pin is in force
        client = move_client([1], dates={1: local})
        client.normalise_times = True
        real_fetch = client.fetch.side_effect
        seen: list[bool] = []

        def fetch(chunk: list[int], parts: list[str]) -> dict[int, dict[bytes, Any]]:
            seen.append(client.normalise_times)
            client._received = {1: local if client.normalise_times else when}
            return real_fetch(chunk, parts)

        client.fetch.side_effect = fetch
        out = qm.preview(
            MoveConnector(client), qm.PreviewStore(),
            account="iCloud", source_mailbox="News", destination_mailbox="_To Delete",
            selector=qm.Selector(date_from="2025-07-07", date_to="2025-07-31"),
        )
        assert out["oldest_date"] == "2025-07-07"
        assert out["newest_date"] == "2025-07-07"
        assert seen == [False]
        assert client.normalise_times is True  # put back for the next user

    def test_header_dates_outside_the_range_are_still_counted(self) -> None:
        from tests.unit.test_query_moves import FakeConnector as MoveConnector
        from tests.unit.test_query_moves import _client as move_client

        client = move_client([1, 2], dates={1: datetime(2025, 6, 1), 2: datetime(2025, 7, 9)})
        client._received = {
            1: datetime(2025, 7, 8, 12, 0, tzinfo=UTC),  # sent in June, arrived in July
            2: datetime(2025, 7, 9, 12, 0, tzinfo=UTC),
        }
        out = qm.preview(
            MoveConnector(client), qm.PreviewStore(),
            account="iCloud", source_mailbox="News", destination_mailbox="_To Delete",
            selector=qm.Selector(date_from="2025-07-07", date_to="2025-07-31"),
        )
        assert out["oldest_date"] == "2025-07-08"
        assert out["header_dates_outside_window"] == 1

    def test_the_real_preview_searches_by_recipient(self) -> None:
        from tests.unit.test_query_moves import FakeConnector as MoveConnector
        from tests.unit.test_query_moves import _client as move_client

        client = move_client([1])
        qm.preview(
            MoveConnector(client), qm.PreviewStore(),
            account="iCloud", source_mailbox="News", destination_mailbox="_To Delete",
            selector=qm.Selector(recipient_contains=OWEN),
        )
        searched = [call.args[0] for call in client.search.call_args_list]
        assert ["OR", "TO", OWEN, "CC", OWEN, "UNDELETED"] in searched
        assert ["OR", "TO", OWEN, "CC", OWEN, "DELETED"] in searched


class TestWireForm:
    def test_the_search_the_server_receives(self) -> None:
        """Pin what imapclient puts on the wire: OR must take exactly the two
        terms after it, with the other filters ANDed around it."""
        from imapclient.imapclient import _normalise_search_criteria

        criteria = [
            *qm.build_criteria(qm.Selector(
                sender_contains="a@x.com", recipient_contains=OWEN, date_to="2026-05-16",
            )),
            "UNDELETED",
        ]
        wire = b" ".join(_normalise_search_criteria(criteria, None))
        assert wire == (
            b"FROM a@x.com BEFORE 17-May-2026 OR TO " + OWEN.encode()
            + b" CC " + OWEN.encode() + b" UNDELETED"
        )


class TestInterruptionsDropTheConnection:
    def test_the_pool_recognises_every_interruption(self) -> None:
        """The pool drops a connection only for errors it knows. These carry
        a partial answer out of a session whose connection has just failed,
        and must be among them or the dead connection is handed out again."""
        from apple_mail_fast_mcp.imap_connector import _POOL_INVALIDATE_EXCS

        for error in (qm._WindowsInterrupted({}), ax._WindowsInterrupted({}), ss._Interrupted()):
            assert isinstance(error, _POOL_INVALIDATE_EXCS)


def _aware_message(uid: int, when: datetime) -> dict[str, Any]:
    row = _message(uid, f"Report {uid}", received=when.astimezone().replace(tzinfo=None))
    row["received_raw"] = when
    return row


class TestExportReportsTheServersDay:
    def _messages(self) -> dict[int, dict[str, Any]]:
        return {
            1: _aware_message(1, datetime(2025, 7, 6, 12, 0, tzinfo=UTC)),
            2: _aware_message(2, datetime(2025, 7, 7, 2, 0, tzinfo=UTC)),
        }

    def test_preview_dates_match_the_date_filters(self, tmp_path: Path) -> None:
        conn = FakeConnector(StrictClient(self._messages()))
        out = _preview(
            conn, ax.ExportStore(), tmp_path, naming=ax.build_naming(),
            manifest_only=True,
        )
        assert out["oldest_date"] == "2025-07-06"
        assert out["newest_date"] == "2025-07-07"
        assert conn.client.normalise_times is True  # put back afterwards

    def test_manifest_dates_carry_their_offset(self, tmp_path: Path) -> None:
        conn = FakeConnector(StrictClient(self._messages()))
        store = ax.ExportStore()
        preview = _preview(
            conn, store, tmp_path, naming=ax.build_naming(), manifest_only=True
        )
        _commit(conn, store, preview["preview_id"])
        rows = {r["uid"]: r for r in _manifest(tmp_path)}
        assert rows["1"]["date_received"] == "2025-07-06T12:00:00+00:00"
        assert rows["2"]["date_received"] == "2025-07-07T02:00:00+00:00"

    def test_the_received_token_stays_in_local_time(self, tmp_path: Path) -> None:
        """File names are for the person reading them, so {received} is the
        local date. Only reported dates and the manifest follow the server."""
        when = datetime(2025, 7, 7, 2, 0, tzinfo=UTC)
        local_day = when.astimezone().strftime("%Y.%m.%d")
        conn = FakeConnector(StrictClient({1: _aware_message(1, when)}))
        out = _preview(
            conn, ax.ExportStore(), tmp_path,
            naming=ax.build_naming(filename_template="{received:%Y.%m.%d} {uid}"),
        )
        assert out["sample_paths"] == [f"{local_day} 1"]

    def test_resume_still_recognises_its_own_rows(self, tmp_path: Path) -> None:
        messages = self._messages()
        conn = FakeConnector(StrictClient(messages))
        store = ax.ExportStore()
        naming = ax.build_naming(filename_template="{uid} {name}")
        preview = _preview(conn, store, tmp_path, naming=naming)
        out = _commit(conn, store, preview["preview_id"])
        assert out["saved"] == 2
        again = _preview(
            FakeConnector(StrictClient(messages)), ax.ExportStore(), tmp_path, naming=naming
        )
        assert again["already_exported"] == 2


class TestSummaryUsesTheServersDay:
    def _client(self) -> StrictClient:
        return StrictClient({
            1: _aware_message(1, datetime(2025, 7, 6, 12, 0, tzinfo=UTC)),
            2: _aware_message(2, datetime(2025, 7, 7, 2, 0, tzinfo=UTC)),
        })

    def test_by_day_groups_as_the_date_filters_would(self) -> None:
        out = ss.summarize(FakeConnector(self._client()), mailbox="X", by="day")
        assert out["groups"] == [
            {"key": "2025-07-07", "count": 1},
            {"key": "2025-07-06", "count": 1},
        ]

    def test_an_hours_window_still_compares_in_local_time(self) -> None:
        cutoff = datetime(2025, 7, 6, 18, 0, tzinfo=UTC).astimezone().replace(tzinfo=None)
        out = ss.summarize(
            FakeConnector(self._client()), mailbox="X", by="day", received_since=cutoff
        )
        assert out["groups"] == [{"key": "2025-07-07", "count": 1}]
