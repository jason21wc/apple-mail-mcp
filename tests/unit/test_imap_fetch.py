"""fetch_tolerant: one message the server answers badly must not fail the batch.

The fake client below builds raw FETCH reply lines and runs imapclient's own
parser on them, so a broken ENVELOPE raises the same ProtocolError a real
server reply does. The broken ENVELOPE copies the shape iCloud sent for a
message whose To display name is an encoded word holding a quoted string
with a comma (seen 2026-12-13); names and addresses here are synthetic.
"""

from __future__ import annotations

from typing import Any

import pytest
from imapclient.exceptions import IMAPClientAbortError, IMAPClientError, ProtocolError
from imapclient.response_parser import parse_fetch_response

from apple_mail_fast_mcp.exceptions import (
    MailMessageReadIncompleteError,
    MailMessageUnreadableError,
)
from apple_mail_fast_mcp.imap_fetch import (
    REASON_REBUILT,
    REASON_UNREADABLE,
    SINGLE_FALLBACK_LIMIT,
    FetchIssue,
    envelope_from_headers,
    fetch_tolerant,
)

_ADDR = b'(("Pat Example" NIL "pat" "example.com"))'


def _good_envelope(n: int) -> bytes:
    return (
        b'("Sat, 20 Sep 2025 08:53:49 -0600" "Subject %d" '
        % n
        + _ADDR * 3
        + b' (("Sam" NIL "sam" "example.org")) NIL NIL NIL "<m%d@example.com>")' % n
    )


BROKEN_ENVELOPE = (
    b'("Sat, 20 Sep 2025 08:53:49 -0600" "Fwd: Weekly" '
    + _ADDR * 3
    + b' ((NIL NIL "=?utf-8?Q?"Sam" NIL)("_Sam=E2=80=99s_Brother\\"?=" NIL '
    b'"sam" "example.org")) NIL NIL NIL "<bad@example.com>")'
)

BAD_HEADERS = (
    b"Date: Sat, 20 Sep 2025 08:53:49 -0600\r\n"
    b"Subject: Fwd: Weekly\r\n"
    b"From: Pat Example <pat@example.com>\r\n"
    b'To: =?utf-8?Q?"Sam,_Sam=E2=80=99s_Brother"?= <sam@example.org>\r\n'
    b"Message-ID: <bad@example.com>\r\n\r\n"
)


class FakeClient:
    """Answers FETCH from canned per-uid items through imapclient's parser."""

    normalise_times = True

    def __init__(self, bad: set[int], *, headers_bad: bool = False) -> None:
        self.bad = bad
        self.headers_bad = headers_bad
        self.calls: list[tuple[list[int], list[Any]]] = []

    def fetch(self, uids: list[int], items: list[Any]) -> dict[int, dict]:
        self.calls.append((list(uids), list(items)))
        lines: list[Any] = []
        for seq, uid in enumerate(uids, start=1):
            parts: list[bytes] = [b"UID %d" % uid]
            literal: bytes | None = None
            for item in items:
                name = item if isinstance(item, bytes) else item.encode()
                name = name.upper()
                if name == b"ENVELOPE":
                    env = BROKEN_ENVELOPE if uid in self.bad else _good_envelope(uid)
                    parts.append(b"ENVELOPE " + env)
                elif name == b"RFC822.SIZE":
                    parts.append(b"RFC822.SIZE %d" % (1000 + uid))
                elif name == b"FLAGS":
                    parts.append(b"FLAGS (\\Seen)")
                elif name.startswith(b"BODY.PEEK[HEADER.FIELDS"):
                    key = name.replace(b"BODY.PEEK", b"BODY")
                    if uid in self.bad and self.headers_bad:
                        parts.append(key + b' "unterminated')
                    else:
                        body = BAD_HEADERS if uid in self.bad else (
                            b"Message-ID: <m%d@example.com>\r\n\r\n" % uid
                        )
                        literal = body
                        parts.append(key + b" {%d}" % len(body))
                else:
                    raise AssertionError(f"unexpected item {item!r}")
            head = b"%d (" % seq + b" ".join(parts)
            if literal is not None:
                lines.append((head, literal))
                lines.append(b")")
            else:
                lines.append(head + b")")
        return parse_fetch_response(lines, True, True)


def test_clean_batch_is_one_fetch() -> None:
    client = FakeClient(bad=set())
    issues: list[FetchIssue] = []
    got = fetch_tolerant(client, [1, 2, 3], ["ENVELOPE", "RFC822.SIZE"], issues=issues)
    assert sorted(got) == [1, 2, 3]
    assert issues == []
    assert len(client.calls) == 1


def test_plain_batch_with_bad_message_raises_today() -> None:
    """Guard: the fake reproduces the real failure for a whole batch."""
    with pytest.raises(ProtocolError):
        FakeClient(bad={2}).fetch([1, 2, 3], ["ENVELOPE"])


def test_bad_envelope_is_rebuilt_and_others_survive() -> None:
    client = FakeClient(bad={5})
    issues: list[FetchIssue] = []
    got = fetch_tolerant(
        client, [3, 4, 5, 6, 7], ["ENVELOPE", "RFC822.SIZE"], issues=issues
    )
    assert sorted(got) == [3, 4, 5, 6, 7]
    assert got[4][b"ENVELOPE"].subject == b"Subject 4"
    env = got[5][b"ENVELOPE"]
    assert env.subject == b"Fwd: Weekly"
    assert env.message_id == b"<bad@example.com>"
    assert [(a.mailbox, a.host) for a in env.to] == [(b"sam", b"example.org")]
    # getaddresses differs a little across Python patch releases; the name
    # must carry the person, whatever its exact bytes.
    assert b"Sam" in env.to[0].name
    assert env.from_[0].name == b"Pat Example"
    assert env.sender == env.from_ and env.reply_to == env.from_
    assert env.date is not None
    assert got[5][b"RFC822.SIZE"] == 1005
    assert [(i.uid, i.reason, i.included) for i in issues] == [(5, REASON_REBUILT, True)]
    assert issues[0].message_id == "<bad@example.com>"


def test_unreadable_message_raises_a_typed_error_by_default() -> None:
    """Callers that read absence as "not there" must never see a gap."""
    client = FakeClient(bad={2}, headers_bad=True)
    with pytest.raises(MailMessageUnreadableError) as caught:
        fetch_tolerant(client, [1, 2, 3], ["ENVELOPE"])
    assert isinstance(caught.value, MailMessageReadIncompleteError)
    assert [i["uid"] for i in caught.value.issues] == [2]
    assert "uid 2" in str(caught.value) and "not checked" in str(caught.value)


def test_unreadable_message_is_left_out_and_reported_when_skipping() -> None:
    client = FakeClient(bad={2}, headers_bad=True)
    issues: list[FetchIssue] = []
    got = fetch_tolerant(
        client, [1, 2, 3], ["ENVELOPE"], issues=issues, skip_unreadable=True
    )
    assert sorted(got) == [1, 3]
    assert len(issues) == 1
    assert issues[0].uid == 2
    assert issues[0].reason == REASON_UNREADABLE
    assert not issues[0].included
    assert issues[0].as_dict()["uid"] == 2


def test_bad_reply_without_envelope_is_reported_not_rebuilt() -> None:
    """Only ENVELOPE can be rebuilt; any other bad item is reported."""

    class Flaky(FakeClient):
        def fetch(self, uids, items):  # type: ignore[override]
            if 9 in uids and any(
                (i if isinstance(i, str) else i.decode()) == "RFC822.SIZE"
                for i in items
            ):
                self.calls.append((list(uids), list(items)))
                raise ProtocolError("bad size")
            return super().fetch(uids, items)

    issues: list[FetchIssue] = []
    got = fetch_tolerant(
        Flaky(bad=set()), [8, 9, 10], ["RFC822.SIZE"],
        issues=issues, skip_unreadable=True,
    )
    assert sorted(got) == [8, 10]
    assert [(i.uid, i.reason) for i in issues] == [(9, REASON_UNREADABLE)]
    assert issues[0].message_id == "<m9@example.com>"


def test_connection_errors_still_raise() -> None:
    class Dropped(FakeClient):
        def fetch(self, uids, items):  # type: ignore[override]
            raise IMAPClientAbortError("socket closed")

    with pytest.raises(IMAPClientAbortError):
        fetch_tolerant(Dropped(bad=set()), [1, 2], ["ENVELOPE"])


def test_split_keeps_round_trips_low() -> None:
    client = FakeClient(bad={40})
    fetch_tolerant(client, list(range(1, 65)), ["ENVELOPE"])
    # 64 messages, one bad: a halving search, not 64 single fetches.
    assert len(client.calls) < 20


def test_empty_uid_list_is_passed_through_as_before() -> None:
    client = FakeClient(bad=set())
    assert fetch_tolerant(client, [], ["ENVELOPE"]) == {}
    assert client.calls == [([], ["ENVELOPE"])]


def test_envelope_from_headers_defaults_and_missing_fields() -> None:
    env = envelope_from_headers(
        b"From: a@x.com\r\nSubject: hi\r\n there\r\nDate: not a date\r\n\r\n"
    )
    assert env.subject == b"hi there"
    assert env.date is None
    assert env.to is None and env.cc is None and env.message_id is None
    assert env.sender == env.from_ == env.reply_to
    assert env.from_[0].name is None and env.from_[0].mailbox == b"a"


def test_single_uid_bad_envelope_is_rebuilt() -> None:
    got = fetch_tolerant(FakeClient(bad={4}), [4], ["ENVELOPE"])
    assert got[4][b"ENVELOPE"].message_id == b"<bad@example.com>"


def test_clean_call_passes_arguments_through_unchanged() -> None:
    """Existing callers and their mocks see the very same fetch call."""
    calls = []

    class Spy:
        def fetch(self, uids, items):
            calls.append((uids, items))
            return {"sentinel": True}

    uids, items = (1, 2), ("ENVELOPE",)
    assert fetch_tolerant(Spy(), uids, items) == {"sentinel": True}
    assert calls == [(uids, items)]


def test_non_list_message_set_reraises() -> None:
    class Bad:
        def fetch(self, uids, items):
            raise ProtocolError("bad")

    with pytest.raises(ProtocolError):
        fetch_tolerant(Bad(), "1:*", ["ENVELOPE"])


class TestSearchRows:
    """search_messages leaves an unreadable message out and says so."""

    @staticmethod
    def _rows(client: FakeClient, warnings: list[str]) -> list[dict[str, Any]]:
        from apple_mail_fast_mcp.imap_connector import ImapConnector

        imap = ImapConnector("imap.example.com", 993, "me@example.com", "pw")
        return imap._collect_search_rows(
            client, [1, 2, 3], [b"ENVELOPE", b"FLAGS"],
            has_attachment=None, include_attachments=False, limit=None,
            on_warning=warnings.append, mailbox="Career",
        )

    def test_rebuilt_message_is_a_normal_row(self) -> None:
        warnings: list[str] = []
        rows = self._rows(FakeClient(bad={2}), warnings)
        assert len(rows) == 3
        assert any(r["subject"] == "Fwd: Weekly" for r in rows)
        assert warnings == []

    def test_unreadable_message_is_left_out_with_a_warning(self) -> None:
        warnings: list[str] = []
        rows = self._rows(FakeClient(bad={2}, headers_bad=True), warnings)
        assert len(rows) == 2
        assert len(warnings) == 1
        assert "uid 2" in warnings[0] and "'Career'" in warnings[0]


def test_move_tools_report_unreadable_messages_by_type() -> None:
    from apple_mail_fast_mcp.server import _query_move_error

    exc = MailMessageUnreadableError(
        "uid 5 could not be read", [{"uid": 5, "reason": REASON_UNREADABLE}]
    )
    result = _query_move_error("commit_move_by_query", exc, "iCloud")
    assert result["success"] is False
    assert result["error_type"] == "message_unreadable"
    assert result["unreadable"] == [{"uid": 5, "reason": REASON_UNREADABLE}]


def test_unreadable_error_routes_like_an_imap_error() -> None:
    """Handlers that fall back, skip a folder or degrade on IMAPClientError
    must keep doing so for a message the server cannot describe."""
    exc = MailMessageUnreadableError("x", [])
    assert isinstance(exc, IMAPClientError)
    assert isinstance(exc, MailMessageReadIncompleteError)


def test_several_bad_messages_in_one_batch() -> None:
    issues: list[FetchIssue] = []
    got = fetch_tolerant(
        FakeClient(bad={2, 5, 6}), list(range(1, 9)), ["ENVELOPE", "FLAGS"],
        issues=issues,
    )
    assert sorted(got) == list(range(1, 9))
    assert sorted(i.uid for i in issues) == [2, 5, 6]
    assert all(i.reason == REASON_REBUILT for i in issues)


def test_rebuilt_envelope_but_another_item_bad_is_unreadable() -> None:
    class AlsoBadSize(FakeClient):
        def fetch(self, uids, items):  # type: ignore[override]
            names = [i if isinstance(i, str) else i.decode() for i in items]
            if 3 in uids and "RFC822.SIZE" in names:
                self.calls.append((list(uids), list(items)))
                raise ProtocolError("bad size too")
            return super().fetch(uids, items)

    issues: list[FetchIssue] = []
    got = fetch_tolerant(
        AlsoBadSize(bad={3}), [1, 2, 3], ["ENVELOPE", "RFC822.SIZE"],
        issues=issues, skip_unreadable=True,
    )
    assert sorted(got) == [1, 2]
    assert [(i.uid, i.reason) for i in issues] == [(3, REASON_UNREADABLE)]
    assert "header fallback" in issues[0].detail or "bad size" in issues[0].detail


def test_many_bad_replies_give_up_with_the_original_error() -> None:
    bad = set(range(1, SINGLE_FALLBACK_LIMIT + 3))
    client = FakeClient(bad=bad, headers_bad=True)
    with pytest.raises(ProtocolError):
        fetch_tolerant(client, sorted(bad), ["ENVELOPE"], skip_unreadable=True)
    # Bounded: not every message is worked through on its own.
    singles = [c for c in client.calls if len(c[0]) == 1]
    assert len(singles) <= SINGLE_FALLBACK_LIMIT * 3 + 1


def test_range_strings_in_a_list_reraise_the_original_error() -> None:
    class Bad:
        def fetch(self, uids, items):
            raise ProtocolError("bad")

    with pytest.raises(ProtocolError):
        fetch_tolerant(Bad(), ["1:5"], ["ENVELOPE"])
