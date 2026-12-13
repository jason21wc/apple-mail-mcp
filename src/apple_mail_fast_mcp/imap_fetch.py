"""FETCH that survives one message the server describes badly.

imapclient parses a whole FETCH reply at once, so a single message whose
reply breaks IMAP syntax fails every message in the batch with
``ProtocolError``. iCloud does this for a message whose address display name
is an encoded word holding a double quote: it copies the quote into ENVELOPE
unescaped (seen 2025-09 on an iPhone forward; every other FETCH item for the
same message parses).

``fetch_tolerant`` asks for the batch as usual. When the reply does not
parse, it splits the batch in half and tries each half, down to single
messages, so every readable message is still returned. For a single message
that still fails, and whose request includes ENVELOPE, it fetches the other
items on their own and rebuilds the ENVELOPE from the message's header
fields, which the server returns as a literal and cannot garble the same
way. A message that cannot be read even then raises
``MailMessageUnreadableError`` naming it, unless the caller passes
``skip_unreadable=True``: then it is left out of the result and recorded in
``issues``, and the caller must report it as not checked, never as absent.
Only read-only callers that report it may skip: elsewhere in this package a
message missing from a FETCH reply reads as "not there", which for a move,
transfer or filing means "copy it again".

Only ``ProtocolError`` is handled here. A connection failure still raises.
So does a reply that fails for many messages in one call
(``SINGLE_FALLBACK_LIMIT``): that is not one odd message, and working
through it a message at a time would outlast the server's patience.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from email.parser import BytesParser
from email.policy import compat32
from email.utils import getaddresses
from typing import Any

from imapclient.datetime_util import parse_to_datetime
from imapclient.exceptions import ProtocolError
from imapclient.response_types import Address, Envelope

from .exceptions import MailMessageUnreadableError

logger = logging.getLogger(__name__)

_ENVELOPE = b"ENVELOPE"
_HEADER_FIELDS = (
    b"DATE SUBJECT FROM SENDER REPLY-TO TO CC BCC IN-REPLY-TO MESSAGE-ID"
)
_HEADER_ITEM = b"BODY.PEEK[HEADER.FIELDS (" + _HEADER_FIELDS + b")]"
_HEADER_KEY_PREFIX = b"BODY[HEADER.FIELDS"
_ID_ITEM = b"BODY.PEEK[HEADER.FIELDS (MESSAGE-ID)]"

SINGLE_FALLBACK_LIMIT = 10
"""Messages in one call that may each be worked through on their own. Past
this, the original ``ProtocolError`` is raised: each costs a few extra round
trips, and iCloud drops a client after about 60 seconds."""

REASON_REBUILT = "envelope_rebuilt_from_headers"
"""The server's ENVELOPE for this message could not be parsed; it was
rebuilt from the message's own header fields. The message is included."""

REASON_UNREADABLE = "unparseable_fetch_response"
"""The server's reply for this message could not be parsed, and no
fallback could read it. The message is left out of the result."""


@dataclass(frozen=True)
class FetchIssue:
    """One message the server answered badly during a FETCH."""

    uid: int
    reason: str
    detail: str
    message_id: str | None = None

    @property
    def included(self) -> bool:
        """Whether the message is still in the fetch result."""
        return self.reason == REASON_REBUILT

    def as_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "uid": self.uid,
            "reason": self.reason,
            "detail": self.detail,
        }
        if self.message_id:
            out["message_id"] = self.message_id
        return out


def fetch_tolerant(
    client: Any,
    uids: Iterable[int],
    items: Sequence[Any],
    *,
    issues: list[FetchIssue] | None = None,
    skip_unreadable: bool = False,
) -> Any:
    """``client.fetch(uids, items)`` that gets past unparseable replies.

    Returns what ``IMAPClient.fetch`` does. Every message the server
    answered badly is logged and appended to ``issues`` (when given); see
    the module docstring for what is retried, rebuilt, skipped or raised.

    Raises:
        MailMessageUnreadableError: a message could not be read at all and
            ``skip_unreadable`` is False.
    """
    try:
        # The caller's own arguments first, so a clean batch is exactly the
        # call it always was.
        return client.fetch(uids, items)
    except ProtocolError as exc:
        if (
            not isinstance(uids, (list, tuple))
            or not uids
            or not all(isinstance(uid, int) for uid in uids)
        ):
            raise
        first = exc
    found: list[FetchIssue] = []
    uid_list = [int(uid) for uid in uids]
    middle = len(uid_list) // 2
    try:
        if middle:
            result = _fetch_split(client, uid_list[:middle], list(items), found)
            result.update(
                _fetch_split(client, uid_list[middle:], list(items), found)
            )
        else:
            result = _fetch_one_fallback(
                client, uid_list[0], list(items), first, found
            )
    except _TooManyBadReplies:
        logger.warning(
            "IMAP FETCH: replies for more than %d of %d messages could not "
            "be parsed; giving up on this batch",
            SINGLE_FALLBACK_LIMIT, len(uid_list),
        )
        raise first from None
    for issue in found:
        logger.warning(
            "IMAP FETCH: uid %s answered unparseably (%s): %s",
            issue.uid, issue.reason, issue.detail,
        )
    if issues is not None:
        issues.extend(found)
    unreadable = [issue for issue in found if not issue.included]
    if unreadable and not skip_unreadable:
        raise MailMessageUnreadableError(
            describe_unreadable(unreadable),
            [issue.as_dict() for issue in unreadable],
        )
    return result


def describe_unreadable(issues: Sequence[FetchIssue]) -> str:
    """One sentence naming the messages the server's replies made unreadable."""
    named = ", ".join(
        f"uid {issue.uid}" + (f" ({issue.message_id})" if issue.message_id else "")
        for issue in issues
    )
    count = len(issues)
    return (
        f"The mail server's reply for {count} message"
        f"{'' if count == 1 else 's'} could not be read ({named}); "
        f"{'it was' if count == 1 else 'they were'} not checked. "
        "The messages exist; this is not a sign they are missing."
    )


def _fetch_split(
    client: Any,
    uids: list[int],
    items: list[Any],
    found: list[FetchIssue],
) -> dict[int, dict[bytes, Any]]:
    if not uids:
        return {}
    try:
        return dict(client.fetch(uids, items))
    except ProtocolError as exc:
        if len(uids) == 1:
            if len(found) >= SINGLE_FALLBACK_LIMIT:
                raise _TooManyBadReplies from exc
            return _fetch_one_fallback(client, uids[0], items, exc, found)
    middle = len(uids) // 2
    out = _fetch_split(client, uids[:middle], items, found)
    out.update(_fetch_split(client, uids[middle:], items, found))
    return out


class _TooManyBadReplies(Exception):
    """Internal: the per-call single-message budget is spent."""


def _wants_envelope(items: list[Any]) -> bool:
    return any(_item_bytes(item).upper() == _ENVELOPE for item in items)


def _item_bytes(item: Any) -> bytes:
    return item if isinstance(item, bytes) else str(item).encode("ascii")


def _fetch_one_fallback(
    client: Any,
    uid: int,
    items: list[Any],
    exc: ProtocolError,
    found: list[FetchIssue],
) -> dict[int, dict[bytes, Any]]:
    detail = str(exc) or type(exc).__name__
    if _wants_envelope(items):
        try:
            entry = _fetch_with_rebuilt_envelope(client, uid, items)
        except ProtocolError as again:
            detail = f"{detail}; header fallback: {again}"
        else:
            if entry is not None:
                found.append(
                    FetchIssue(
                        uid=uid,
                        reason=REASON_REBUILT,
                        detail="server sent an ENVELOPE that breaks IMAP "
                        "syntax; rebuilt from the header fields",
                        message_id=_text(entry[_ENVELOPE].message_id),
                    )
                )
                return {uid: entry}
    found.append(
        FetchIssue(
            uid=uid,
            reason=REASON_UNREADABLE,
            detail=detail,
            message_id=_message_id_of(client, uid),
        )
    )
    return {}


def _fetch_with_rebuilt_envelope(
    client: Any, uid: int, items: list[Any]
) -> dict[bytes, Any] | None:
    rest = [item for item in items if _item_bytes(item).upper() != _ENVELOPE]
    entry: dict[bytes, Any] = {}
    if rest:
        got = client.fetch([uid], rest).get(uid)
        if got is None:
            return None
        entry.update(got)
    headers = client.fetch([uid], [_HEADER_ITEM]).get(uid)
    if headers is None:
        return None
    raw = next(
        (v for k, v in headers.items()
         if isinstance(k, bytes) and k.startswith(_HEADER_KEY_PREFIX)),
        None,
    )
    if raw is None:
        return None
    entry.setdefault(b"SEQ", headers.get(b"SEQ"))
    entry[_ENVELOPE] = envelope_from_headers(
        raw, normalise_times=getattr(client, "normalise_times", True)
    )
    return entry


def _message_id_of(client: Any, uid: int) -> str | None:
    """Best-effort Message-ID for the report; never raises a parse error."""
    try:
        got = client.fetch([uid], [_ID_ITEM]).get(uid) or {}
    except ProtocolError:
        return None
    raw = next(
        (v for k, v in got.items()
         if isinstance(k, bytes) and k.startswith(_HEADER_KEY_PREFIX)),
        None,
    )
    if not raw:
        return None
    value = _header_values(raw).get("message-id")
    return value.decode("ascii", "replace").strip() if value else None


# --- ENVELOPE from header fields ------------------------------------------

_FOLD = re.compile(rb"\r?\n(?=[ \t])")


def _header_values(raw: bytes) -> dict[str, bytes]:
    """First value of each header, unfolded, as the raw bytes on the wire."""
    msg = BytesParser(policy=compat32).parsebytes(raw, headersonly=True)
    out: dict[str, bytes] = {}
    for name, value in msg.items():
        key = name.lower()
        if key in out:
            continue
        data = str(value).encode("ascii", "surrogateescape")
        out[key] = _FOLD.sub(b"", data).strip()
    return out


def _addresses(value: bytes | None) -> tuple[Address, ...] | None:
    if value is None:
        return None
    text = value.decode("ascii", "surrogateescape")
    found: list[Address] = []
    for name, addr in getaddresses([text]):
        if not name and not addr:
            continue
        mailbox, at, host = addr.rpartition("@")
        if not at:
            mailbox, host = addr, ""
        found.append(
            Address(
                _raw(_tidy_name(name)) or None,
                None,
                _raw(mailbox) or None,
                _raw(host) or None,
            )
        )
    return tuple(found) or None


# getaddresses splits an encoded word that holds a quoted string into
# pieces and joins them with spaces ("=?utf-8?Q? Name ?="), which no longer
# decodes cleanly. Close those gaps so the name decodes as Mail shows it.
_EW_OPEN_GAP = re.compile(r"(=\?[^?\s]+\?[QqBb]\?)\s+")
_EW_CLOSE_GAP = re.compile(r"\s+\?=")


def _tidy_name(name: str) -> str:
    if "=?" not in name:
        return name.strip()
    return _EW_CLOSE_GAP.sub("?=", _EW_OPEN_GAP.sub(r"\1", name)).strip()


def _raw(text: str) -> bytes:
    return text.encode("ascii", "surrogateescape")


def _text(value: bytes | None) -> str | None:
    if not value:
        return None
    return value.decode("ascii", "replace").strip() or None


def envelope_from_headers(raw: bytes, *, normalise_times: bool = True) -> Envelope:
    """Build the ENVELOPE RFC 3501 describes from a message's header bytes.

    Values stay as the raw header bytes, as the server would send them
    (encoded words are not decoded), so callers treat the result exactly
    like a parsed ENVELOPE. Sender and Reply-To fall back to From, as the
    RFC requires of servers.
    """
    values = _header_values(raw)
    date = None
    if values.get("date"):
        try:
            date = parse_to_datetime(values["date"], normalise=normalise_times)
        except ValueError:
            date = None
    from_ = _addresses(values.get("from"))
    sender = _addresses(values.get("sender")) or from_
    reply_to = _addresses(values.get("reply-to")) or from_
    return Envelope(
        date=date,
        subject=values.get("subject"),
        from_=from_,
        sender=sender,
        reply_to=reply_to,
        to=_addresses(values.get("to")),
        cc=_addresses(values.get("cc")),
        bcc=_addresses(values.get("bcc")),
        in_reply_to=values.get("in-reply-to"),
        message_id=values.get("message-id"),
    )
