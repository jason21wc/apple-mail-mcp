"""File the messages a list names from a Gmail account into another account.

Fork-local. The caller supplies a CSV: one row per message, naming where it
is (a Gmail label, a uid, a Message-ID) and the mailbox of another account
it goes to. Nothing in the file is taken on trust. For each row, on its own:

1. The message is read from the source server by uid, and must be the one
   the row names (Message-ID).
2. Unless the destination mailbox already holds it, it is appended there,
   with its received date and its read and flagged state.
3. The copy is read back from the destination's server and must be the same
   bytes that were sent, or those bytes followed by exactly one more line
   break (see ``_LINE_BREAK``). Only that counts as a copy.
4. Only then is the source label taken off the original. On Gmail that
   leaves the message in All Mail with its other labels.

With ``keep_source_label`` step 4 is left out: the source is only read, and
the message ends up in both places on purpose.

Mail.app takes no part: the copy goes from one server to the other, so its
result is known when the call returns. Nothing is deleted anywhere: no
delete flag, no expunge, no Trash. The worst outcome is a copy in the
destination with the label still on the original, and it is reported.

There is no journal. Every step can be read again from the two servers: a
repeat run looks in the destination before it copies, so an append whose
answer was lost is found, not repeated.

Limits. Gmail sources only (only there can a message leave a folder without
being deleted). Messages over ``SIZE_LIMIT`` are left out. A copy that an
earlier tool made is accepted only if it is byte for byte the same.
"""

from __future__ import annotations

import contextlib
import csv
import fcntl
import hashlib
import io
import re
import secrets
import statistics
import threading
import time
from collections import Counter
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from email.parser import BytesHeaderParser
from pathlib import Path
from typing import Any

from imapclient.exceptions import IMAPClientAbortError

from . import query_moves as qm
from .cross_account_filing import _gmail_label
from .cross_account_filing import _identity as _login_identity
from .imap_connector import (
    ImapConnector,
    _bracket_message_id,
    _or_message_id_criteria,
    _reject_control_chars,
    _strip_brackets,
)
from .imap_fetch import fetch_tolerant
from .label_lists import (
    MESSAGE_ID_LIMIT,
    ROW_CEILING,
    _bare_id,
    _is_trash_like,
    _name,
    _open_list,
    _whole,
)

COLUMNS = (
    "source_account", "source_mailbox", "uidvalidity", "uid", "message_id",
    "dest_account", "dest_mailbox",
)
"""Columns the list must have. Any others are ignored."""

SIZE_LIMIT = 25 * 1024 * 1024
"""Largest message filed. It is held in memory twice (sent, read back)."""

ALONE_BYTES = 5 * 1024 * 1024
"""A message this large is the only one worked in its call."""

CHUNK = 10
"""Rows checked again together immediately before they are worked."""

FETCH_ROWS = 100
SEARCH_ROWS = 50
PREVIEW_TTL_SECONDS = qm.PREVIEW_TTL_SECONDS
TIME_BUDGET_SECONDS = qm.TIME_BUDGET_SECONDS
SAMPLE_LIMIT = 3
UID_LIST_LIMIT = 200

REASONS = (
    "stale", "size_unknown", "too_large", "no_gmail_id", "id_not_searchable",
    "destination_missing",
)

TRANSFERRED = "transferred"
COPIED = "copied_label_kept"
"""``TRANSFERRED`` for a copy-only run. Reported only by one."""
ALREADY = "already_in_destination"
LABEL_NOT_REMOVED = "copied_label_not_removed"
COPY_DIFFERS = "copy_differs"
SKIPPED = "skipped"
UNKNOWN = "unknown"
STATES = (TRANSFERRED, ALREADY, LABEL_NOT_REMOVED, COPY_DIFFERS, SKIPPED, UNKNOWN)

_DRAFT_NAMES = frozenset({"drafts", "draft"})
_SOURCE_ITEMS = ["ENVELOPE", "RFC822.SIZE", "FLAGS", "X-GM-MSGID"]
_APPENDUID_RE = re.compile(rb"APPENDUID (\d+) (\d+)")
_BODY = b"BODY[]"
_LINE_BREAK = b"\r\n"
"""A stored copy may end with one more line break than the message that was
sent or copied: some servers and mail programs add it. Such a copy holds
every byte of the original, in order, and is accepted as the same message.
Nothing else is: not a bare ``\\n``, not two line breaks, not spaces."""
_BROKEN_CONNECTION = (OSError, IMAPClientAbortError)
"""Errors that mean a connection died, not that a server refused something.
Leaving a session by way of one makes the pool drop that connection, so a
second try gets new ones."""


# ------------------------------------------------------------ the list file


@dataclass(frozen=True)
class Row:
    """One line of the list: a message and the mailbox it is filed into."""

    line: int
    mailbox: str
    uidvalidity: int
    uid: int
    message_id: str
    destination: str


def _is_on_its_way_out(mailbox: str) -> bool:
    return _is_trash_like(mailbox) or any(
        part.strip().casefold() in _DRAFT_NAMES for part in mailbox.split("/")
    )


def _same_id(one: str, other: str) -> bool:
    return _strip_brackets(one).casefold() == _strip_brackets(other).casefold()


def _matcher(
    account: str, same_account: Callable[[str, str], bool] | None
) -> Callable[[str], bool]:
    """Whether a name in the file is ``account``, by text or by lookup."""
    wanted = account.strip()
    known: dict[str, bool] = {}

    def matches(name: str) -> bool:
        if name.casefold() == wanted.casefold():
            return True
        if same_account is None:
            return False
        if name not in known:
            known[name] = bool(same_account(name, wanted))
        return known[name]

    return matches


def _read_row(
    cells: dict[str, Any], line: int,
    is_source: Callable[[str], bool], is_destination: Callable[[str], bool],
) -> Row:
    if not is_source(_name(cells.get("source_account"), line, "source_account")):
        raise ValueError(
            f"line {line}: source_account is not the source account this call names"
        )
    if not is_destination(_name(cells.get("dest_account"), line, "dest_account")):
        raise ValueError(
            f"line {line}: dest_account is not the account this call names"
        )
    row = Row(
        line=line,
        mailbox=_name(
            cells.get("source_mailbox"), line, "source_mailbox", as_written=True
        ),
        uidvalidity=_whole(cells.get("uidvalidity"), line, "uidvalidity"),
        uid=_whole(cells.get("uid"), line, "uid"),
        message_id=_bare_id(
            _name(cells.get("message_id"), line, "message_id", MESSAGE_ID_LIMIT)
        ),
        destination=_name(
            cells.get("dest_mailbox"), line, "dest_mailbox", as_written=True
        ),
    )
    if not row.message_id:
        raise ValueError(f"line {line}: message_id is empty")
    if _is_on_its_way_out(row.mailbox) or _gmail_label(row.mailbox) is None:
        raise ValueError(
            f"line {line}: source_mailbox is a drafts, trash or junk folder or "
            "a Gmail system folder; this tool does not file mail out of those"
        )
    if _is_on_its_way_out(row.destination):
        raise ValueError(
            f"line {line}: dest_mailbox is a drafts, trash or junk folder; "
            "this tool does not file mail into those"
        )
    return row


def read_list(
    path: Path,
    source_account: str,
    account: str,
    same_account: Callable[[str, str], bool] | None = None,
) -> list[Row]:
    """Read and check the list. Errors never quote what the file holds.

    Refused whole, as badly built: a message listed twice (which would also
    give it two destinations), two rows sending one Message-ID to the same
    mailbox, and one mailbox given two UIDVALIDITY values.
    """
    text = _open_list(path)
    is_source = _matcher(source_account, same_account)
    is_destination = _matcher(account, same_account)
    reader = csv.DictReader(io.StringIO(text, newline=""))
    rows: list[Row] = []
    listed: set[tuple[str, int]] = set()
    filed: set[tuple[str, str]] = set()
    validity: dict[str, int] = {}
    try:
        missing = [c for c in COLUMNS if c not in (reader.fieldnames or ())]
        if missing:
            raise ValueError(
                f"list_file is missing columns: {', '.join(missing)}. It needs "
                f"{', '.join(COLUMNS)}"
            )
        for line, cells in enumerate(reader, start=2):
            if line - 1 > ROW_CEILING:
                raise ValueError(
                    f"list_file holds more than {ROW_CEILING} rows; split it "
                    "into several files"
                )
            row = _read_row(cells, line, is_source, is_destination)
            box = qm._mailbox_key(row.mailbox)
            if validity.setdefault(box, row.uidvalidity) != row.uidvalidity:
                raise ValueError(
                    f"line {line}: this mailbox is given two different "
                    "uidvalidity values"
                )
            if (box, row.uid) in listed:
                raise ValueError(f"line {line}: this message is listed twice")
            listed.add((box, row.uid))
            target = (qm._mailbox_key(row.destination), row.message_id.casefold())
            if target in filed:
                raise ValueError(
                    f"line {line}: another row sends a message with the same "
                    "Message-ID to the same mailbox; only one copy is filed"
                )
            filed.add(target)
            rows.append(row)
    except csv.Error:
        raise ValueError("list_file is not a readable CSV file") from None
    if not rows:
        raise ValueError("list_file has no rows")
    return rows


# ------------------------------------------------------------ the two servers


def _check_servers(source: Any, src: Any, destination: Any, dst: Any) -> str:
    """Refuse a pair of servers this tool cannot file between safely.

    Returns the source's All Mail folder.
    """
    if not source._has_capability(src, b"X-GM-EXT-1"):
        raise qm.QueryMoveUnsupportedError(
            "the source account is not Gmail-hosted. Only there can a message "
            "be taken out of a folder without deleting it, so nothing is filed "
            "from any other kind of account"
        )
    all_mail = ImapConnector._find_all_mail_folder(src)
    if all_mail is None:
        raise qm.QueryMoveUnsupportedError(
            "Gmail's All Mail folder is not shown over IMAP for the source "
            "account, so a label could not be removed safely"
        )
    if destination._has_capability(dst, b"X-GM-EXT-1"):
        raise qm.QueryMoveUnsupportedError(
            "the destination account is Gmail-hosted; filing into Gmail is "
            "not supported"
        )
    return str(all_mail)


def _identity(connector: Any) -> tuple[str, str]:
    host, login = qm._identity(connector)
    return _login_identity(str(host or ""), str(login or ""))


def _refuse_one_login(source: Any, destination: Any) -> None:
    if _identity(source) == _identity(destination):
        raise ValueError(
            "source_account and account are the same account; this tool files "
            "between two different accounts"
        )


def _written_id(data: dict[bytes, Any]) -> str:
    """The Message-ID header as the server gives it, angle brackets and all."""
    raw = getattr(data.get(b"ENVELOPE"), "message_id", None)
    return raw.decode("utf-8", "replace") if isinstance(raw, bytes) else ""


def _message_id(data: dict[bytes, Any]) -> str:
    return _strip_brackets(_written_id(data))


# What a Message-ID may hold and still go into an IMAP search as it is.
_SEARCHABLE_ID = re.compile(r"[A-Za-z0-9!#$&'+\-./=?^_`|~@:;,]+")


def _searchable(row: Row, written: str) -> bool:
    """Whether the destination can be searched for this message later.

    The search is for ``<id>``. A header written any other way (no angle
    brackets, a comment after them) would not be found by it, and a repeat
    run would then copy the message a second time. An id with characters
    the search cannot carry would fail the search itself.
    """
    bare = _strip_brackets(row.message_id)
    return bool(_SEARCHABLE_ID.fullmatch(bare)) and (
        written.strip().casefold() == f"<{bare}>".casefold()
    )


def _flags(data: dict[bytes, Any]) -> set[str]:
    return {
        (flag.decode("ascii", "replace") if isinstance(flag, bytes) else str(flag)).casefold()
        for flag in data.get(b"FLAGS") or ()
    }


def _source_reason(row: Row, data: dict[bytes, Any] | None) -> str | None:
    """Why a row cannot be filed, from what the source says about it now."""
    if data is None or "\\deleted" in _flags(data):
        return "stale"
    if not _same_id(_message_id(data), row.message_id):
        return "stale"
    if not _searchable(row, _written_id(data)):
        return "id_not_searchable"
    size = data.get(b"RFC822.SIZE")
    if not isinstance(size, int) or size <= 0:
        return "size_unknown"
    if size > SIZE_LIMIT:
        return "too_large"
    if not isinstance(data.get(b"X-GM-MSGID"), int):
        return "no_gmail_id"
    return None


# ------------------------------------------------------------------ preview


@dataclass
class Item:
    """A row that passed the preview, and what the source said about it."""

    row: Row
    size: int
    gmail_id: int
    already: bool
    # The destination's copy reports another size. Sizes are not proof
    # either way: the commit compares the bytes.
    size_differs: bool = False
    # What the destination reports for each message with this Message-ID.
    held_sizes: tuple[int, ...] = ()


@dataclass
class Entry:
    source_account: str
    account: str
    source_identity: tuple[str, str]
    destination_identity: tuple[str, str]
    read_status: bool | None
    pending: list[Item]
    total: int
    created: float
    # Copy only: the source label stays on.
    keep_source_label: bool = False


class Store:
    """Previews held in memory until they lapse or are used up."""

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._lock = threading.Lock()
        self._entries: dict[str, tuple[Entry, float]] = {}

    def put(self, entry: Entry) -> str:
        preview_id = secrets.token_urlsafe(16)
        with self._lock:
            now = self._clock()
            for old in [k for k, (_e, at) in self._entries.items() if at <= now]:
                del self._entries[old]
            self._entries[preview_id] = (entry, now + PREVIEW_TTL_SECONDS)
        return preview_id

    def get(self, preview_id: str) -> Entry:
        with self._lock:
            held = self._entries.get(preview_id)
            if held is None or held[1] <= self._clock():
                self._entries.pop(preview_id, None)
                raise qm.PreviewNotFoundError(
                    "preview not found or expired; run preview_transfer_by_list "
                    "again with the same arguments, keep_source_label included"
                )
            return held[0]

    def touch(self, preview_id: str) -> None:
        with self._lock:
            held = self._entries.get(preview_id)
            if held is not None:
                self._entries[preview_id] = (
                    held[0], self._clock() + PREVIEW_TTL_SECONDS,
                )

    def discard(self, preview_id: str) -> None:
        with self._lock:
            self._entries.pop(preview_id, None)


@dataclass
class _Tally:
    counts: Counter[str] = field(default_factory=Counter)
    uids: dict[str, list[dict[str, Any]]] = field(default_factory=dict)

    def add(self, heading: str, row: Row) -> None:
        self.counts[heading] += 1
        listed = self.uids.setdefault(heading, [])
        if len(listed) < UID_LIST_LIMIT:
            listed.append({"source_mailbox": row.mailbox, "uid": row.uid})


@dataclass
class _Clock:
    started: float
    seconds: float
    now: Callable[[], float]

    def spent(self) -> bool:
        return self.now() - self.started >= self.seconds


def _grouped(rows: list[Any], key: Callable[[Any], str]) -> dict[str, list[Any]]:
    groups: dict[str, list[Any]] = {}
    for row in rows:
        groups.setdefault(key(row), []).append(row)
    return groups


def _read_source(
    src: Any, rows: list[Row], left_out: _Tally, clock: _Clock
) -> tuple[list[tuple[Row, dict[bytes, Any]]], list[Row]]:
    """What the source says about each row. Returns (live rows, not reached)."""
    live: list[tuple[Row, dict[bytes, Any]]] = []
    unreached: list[Row] = []
    for mailbox, group in _grouped(rows, lambda r: r.mailbox).items():
        if clock.spent():
            unreached.extend(group)
            continue
        found = qm._uidvalidity(src.select_folder(mailbox, readonly=True))
        if found != group[0].uidvalidity:
            raise qm.SelectionStaleError(
                f"the uids listed for {mailbox!r} are no longer valid there "
                "(its UIDVALIDITY changed); rebuild the list from a new inventory"
            )
        for start in range(0, len(group), FETCH_ROWS):
            batch = group[start:start + FETCH_ROWS]
            if clock.spent():
                unreached.extend(batch)
                continue
            fetched = fetch_tolerant(src, [row.uid for row in batch], _SOURCE_ITEMS)
            for row in batch:
                data = fetched.get(row.uid)
                reason = _source_reason(row, data)
                if reason is None:
                    live.append((row, data))
                else:
                    left_out.add(reason, row)
    return live, unreached


def _held_sizes(dst: Any, message_ids: list[str]) -> dict[str, list[int]]:
    """Sizes of the undeleted messages in the selected mailbox, by Message-ID."""
    held: dict[str, list[int]] = {}
    for start in range(0, len(message_ids), SEARCH_ROWS):
        chunk = message_ids[start:start + SEARCH_ROWS]
        hits = dst.search(["UNDELETED", _or_message_id_criteria(chunk)])
        if not hits:
            continue
        for data in fetch_tolerant(dst, hits, ["ENVELOPE", "RFC822.SIZE"]).values():
            size = data.get(b"RFC822.SIZE")
            held.setdefault(_message_id(data).casefold(), []).append(
                size if isinstance(size, int) else -1
            )
    return held


def _read_destination(
    dst: Any, live: list[tuple[Row, dict[bytes, Any]]], left_out: _Tally,
    clock: _Clock,
) -> tuple[list[Item], list[Row], list[str]]:
    """Sort live rows by what the destination holds.

    Returns (items to work, rows not reached, missing mailboxes).
    """
    items: list[Item] = []
    unreached: list[Row] = []
    missing: list[str] = []
    for mailbox, group in _grouped(live, lambda pair: pair[0].destination).items():
        if clock.spent():
            unreached.extend(row for row, _data in group)
            continue
        if not dst.folder_exists(mailbox):
            missing.append(mailbox)
            for row, _data in group:
                left_out.add("destination_missing", row)
            continue
        dst.select_folder(mailbox, readonly=True)
        held = _held_sizes(dst, [row.message_id for row, _data in group])
        for row, data in group:
            size = int(data[b"RFC822.SIZE"])
            sizes = held.get(row.message_id.casefold())
            items.append(Item(
                row=row, size=size, gmail_id=int(data[b"X-GM-MSGID"]),
                already=bool(sizes),
                size_differs=bool(sizes) and size not in (sizes or []),
                held_sizes=tuple(sizes or ()),
            ))
    return items, unreached, missing


def preview(
    source: Any,
    destination: Any,
    store: Store,
    *,
    source_account: str,
    account: str,
    list_file: Path | str,
    read_status: bool | None = None,
    keep_source_label: bool = False,
    same_account: Callable[[str, str], bool] | None = None,
    time_budget: float = TIME_BUDGET_SECONDS,
    clock: Callable[[], float] = time.monotonic,
) -> dict[str, Any]:
    """Check every row live and hold the ones that pass. Changes nothing."""
    rows = read_list(Path(list_file), source_account, account, same_account)
    for row in rows:
        _reject_control_chars(row.mailbox, "source_mailbox")
        _reject_control_chars(row.destination, "dest_mailbox")
    _refuse_one_login(source, destination)
    for attempt in (1, 2):
        # A preview only reads, so a connection that died is simply replaced
        # and everything read again from the start.
        timer = _Clock(started=clock(), seconds=time_budget, now=clock)
        left_out = _Tally()
        try:
            with source._session() as src, destination._session() as dst:
                _check_servers(source, src, destination, dst)
                live, unreached = _read_source(src, rows, left_out, timer)
                items, more_unreached, missing = _read_destination(
                    dst, live, left_out, timer
                )
        except _BROKEN_CONNECTION:
            if attempt == 2:
                raise
            continue
        break
    unreached.extend(more_unreached)
    # Worked in the order of the list, one source mailbox at a time. In a
    # copy-only run finished rows stay in the list for good, so a run that is
    # started again first does what is still missing.
    items.sort(key=lambda item: (keep_source_label and item.already, item.row.line))

    preview_id: str | None = None
    if items:
        preview_id = store.put(Entry(
            source_account=source_account, account=account,
            source_identity=_identity(source),
            destination_identity=_identity(destination),
            read_status=read_status, pending=items, total=len(items),
            created=clock(), keep_source_label=keep_source_label,
        ))
    already = sum(1 for item in items if item.already)
    result: dict[str, Any] = {
        "rows": len(rows),
        "to_copy": len(items) - already,
        "already_in_destination": already,
        "to_work": len(items),
        "destination_size_differs": sum(1 for item in items if item.size_differs),
        "left_out": {reason: left_out.counts.get(reason, 0) for reason in REASONS},
        "left_out_uids": left_out.uids,
        "destinations": dict(Counter(item.row.destination for item in items)),
        "rows_not_reached": len(unreached),
        "preview_id": preview_id,
        "expires_in_seconds": int(PREVIEW_TTL_SECONDS) if preview_id else 0,
    }
    if keep_source_label:
        result["keep_source_label"] = True
    if missing:
        result["missing_destination_mailboxes"] = sorted(missing)[:UID_LIST_LIMIT]
    result.update(_size_gaps(items))
    return result


def _size_gaps(items: list[Item]) -> dict[str, Any]:
    """How far each differing destination copy is from its original, in bytes.

    ``gap`` is the destination's size minus the source's, for the copy
    closest in size. A few bytes either way points at headers or line
    endings; a copy smaller by kilobytes or more points at lost content.
    Sizes are what each server reports, so this is a guide, not proof.
    """
    listed: list[dict[str, Any]] = []
    gaps: list[int] = []
    largest_percent = 0.0
    one_more_line_break = 0
    for item in items:
        if not item.size_differs:
            continue
        known = [size for size in item.held_sizes if size >= 0]
        if item.size + len(_LINE_BREAK) in known:
            one_more_line_break += 1
        gap = min((size - item.size for size in known), key=abs, default=None)
        if len(listed) < UID_LIST_LIMIT:
            listed.append({
                "source_mailbox": item.row.mailbox, "uid": item.row.uid,
                "dest_mailbox": item.row.destination, "source_size": item.size,
                "destination_sizes": sorted(known), "gap": gap,
            })
        if gap is not None:
            gaps.append(gap)
            if item.size:
                largest_percent = max(largest_percent, abs(gap) * 100 / item.size)
    if not listed:
        return {}
    report: dict[str, Any] = {"destination_size_gaps": listed}
    if gaps:
        report["destination_size_gap_summary"] = {
            "destination_smaller": sum(1 for gap in gaps if gap < 0),
            "destination_larger": sum(1 for gap in gaps if gap > 0),
            "smallest_gap": min(gaps),
            "median_gap": int(statistics.median_high(gaps)),
            "largest_gap": max(gaps),
            "largest_gap_percent": round(largest_percent, 1),
            # Accepted at commit when every other byte matches.
            "one_line_break_larger": one_more_line_break,
        }
    return report


# ------------------------------------------------------------------- commit


_LOCKS_GUARD = threading.Lock()
_LOCKS: dict[tuple[str, str], threading.Lock] = {}


@contextlib.contextmanager
def _destination_lock(
    identity: tuple[str, str], lock_dir: Path | None
) -> Iterator[None]:
    """One transfer at a time per destination account, across processes.

    Two runs at once could each look, see no copy, and each append one.
    Refuses instead of waiting, as the query move's lock does.
    """
    busy = qm.CommitInProgressError(
        "another transfer into this account is still running; wait for it "
        "to finish, then call again"
    )
    with _LOCKS_GUARD:
        lock = _LOCKS.setdefault(identity, threading.Lock())
    if not lock.acquire(blocking=False):
        raise busy
    try:
        if lock_dir is None:
            yield
            return
        digest = hashlib.sha256(repr(identity).encode()).hexdigest()[:16]
        lock_dir.mkdir(parents=True, exist_ok=True)
        with open(lock_dir / f"list_transfer.dest-{digest}.lock", "w") as handle:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                raise busy from None
            try:
                yield
            finally:
                fcntl.flock(handle, fcntl.LOCK_UN)
    finally:
        lock.release()


def _header_message_id(raw: bytes) -> str:
    # Only the header block is parsed: the body can be tens of megabytes.
    ends = [at for at in (raw.find(b"\r\n\r\n"), raw.find(b"\n\n")) if at >= 0]
    head = raw[: min(ends)] if ends else raw
    value = BytesHeaderParser().parsebytes(head, headersonly=True).get("Message-ID")
    return str(value).strip() if value is not None else ""


def _appended_uid(reply: Any) -> int | None:
    if isinstance(reply, str):
        reply = reply.encode("ascii", "replace")
    if not isinstance(reply, (bytes, bytearray)):
        return None
    found = _APPENDUID_RE.search(bytes(reply))
    return int(found.group(2)) if found else None


def _same_bytes(dst: Any, uids: list[int], raw: bytes) -> tuple[int, bool] | None:
    """The first of ``uids`` (in the selected mailbox) that holds ``raw``.

    Returns its uid and whether it is ``raw`` plus one trailing line break
    (see ``_LINE_BREAK``). An exact copy is preferred over one with the
    extra line break.
    """
    if not uids:
        return None
    longer = raw + _LINE_BREAK
    wanted = {len(raw): raw, len(longer): longer}
    sizes = fetch_tolerant(dst, uids, ["RFC822.SIZE"])
    with_line_break: int | None = None
    for uid in uids:
        if (sizes.get(uid) or {}).get(b"RFC822.SIZE") not in (*wanted, None):
            continue
        body = (fetch_tolerant(dst, [uid], ["BODY.PEEK[]"]).get(uid) or {}).get(_BODY)
        if not isinstance(body, bytes):
            continue
        expected = wanted.get(len(body))
        if expected is None or (
            hashlib.sha256(body).digest() != hashlib.sha256(expected).digest()
        ):
            continue
        if expected is raw:
            return uid, False
        if with_line_break is None:
            with_line_break = uid
    return None if with_line_break is None else (with_line_break, True)


def _copy(
    dst: Any, item: Item, raw: bytes, flags: list[bytes], received: Any
) -> tuple[str | None, str, tuple[int, bool] | None, bool, Exception | None]:
    """Make sure the destination holds ``raw``. Returns (problem state or
    None, wording, the copy's uid and whether it has one more trailing line
    break, whether this call appended it, the error that ended the attempt).
    Appends at most once."""
    mailbox = item.row.destination
    criteria = [
        "UNDELETED", "HEADER", "Message-ID", _bracket_message_id(item.row.message_id),
    ]
    dst.select_folder(mailbox, readonly=True)
    there = list(dst.search(criteria))
    if there:
        same = _same_bytes(dst, there, raw)
        if same is None:
            return COPY_DIFFERS, (
                "The destination already holds a message with this Message-ID "
                "whose content is not identical. Nothing was copied and the "
                "original was not touched."
            ), None, False, None
        return None, "", same, False, None
    try:
        reply = dst.append(mailbox, raw, flags=flags, msg_time=received)
    except Exception as exc:  # noqa: BLE001 - the copy may or may not have landed
        return UNKNOWN, (
            f"The destination did not confirm the copy ({type(exc).__name__}: "
            f"{exc}). It may or may not be there. The original was not "
            "touched. Preview again: a copy that landed is not made twice."
        ), None, False, exc
    dst.select_folder(mailbox, readonly=True)
    named = _appended_uid(reply)
    same = _same_bytes(dst, [named], raw) if named is not None else None
    if same is None:
        # No uid in the reply, or not this mailbox's: find the copy itself.
        same = _same_bytes(dst, list(dst.search(criteria)), raw)
    if same is None:
        return COPY_DIFFERS, (
            "A copy was appended, but what the destination's server gives "
            "back is not identical to what was sent. The original was not "
            "touched. Check the copy by hand."
        ), (named, False) if named is not None else None, True, None
    return None, "", same, True, None


def _remove_label(src: Any, item: Item, all_mail: str) -> str:
    """Take the source label off the original. Returns "" or why it stayed."""
    label = _gmail_label(item.row.mailbox)
    if label is None:
        return "the source mailbox is a Gmail system folder, not a label"
    src.select_folder(all_mail)
    uids = src.search(["X-GM-MSGID", item.gmail_id])
    if len(uids) != 1:
        return "the original could not be matched to exactly one message in All Mail"
    src.remove_gmail_labels(uids, [label], silent=True)
    src.select_folder(item.row.mailbox, readonly=True)
    if src.search(["UID", str(item.row.uid)]):
        return "the original is still in the source mailbox after the label was removed"
    return ""


def _transfer(
    src: Any, dst: Any, item: Item, data: dict[bytes, Any], all_mail: str,
    read_status: bool | None, keep_source_label: bool = False,
) -> dict[str, Any]:
    """File one message. ``data`` is what the source just said about it.

    An error that should end the call (the connection may be broken) is
    left under ``_cause`` for the caller to raise once the row is recorded.
    """
    row = item.row
    out: dict[str, Any] = {
        "source_mailbox": row.mailbox, "uid": row.uid,
        "dest_mailbox": row.destination,
    }

    def done(state: str, detail: str = "") -> dict[str, Any]:
        out["state"] = state
        if detail:
            out["detail"] = detail
        return out

    fetched = fetch_tolerant(src, [row.uid], ["BODY.PEEK[]", "INTERNALDATE"]).get(row.uid) or {}
    raw = fetched.get(_BODY)
    if not isinstance(raw, bytes) or not raw:
        return done(SKIPPED, "The source did not give the message's content.")
    written = _header_message_id(raw)
    if not _same_id(written, row.message_id):
        return done(SKIPPED, "The message at this uid is not the one the list names.")
    if not _searchable(row, written):
        return done(SKIPPED, (
            "Its Message-ID is written in a form the destination cannot be "
            "searched for, so a repeat run could not tell it was already "
            "filed. File it by hand."
        ))
    received = fetched.get(b"INTERNALDATE")
    if received is None:
        return done(SKIPPED, "The source did not give the message's received date.")
    seen = "\\seen" in _flags(data) if read_status is None else read_status
    flags = [b"\\Seen"] if seen else []
    if "\\flagged" in _flags(data):
        flags.append(b"\\Flagged")

    problem, detail, copy, appended, cause = _copy(dst, item, raw, flags, received)
    if copy is not None:
        out["dest_uid"] = copy[0]
        if copy[1]:
            out["trailing_line_break"] = True
    if problem is not None:
        if cause is not None:
            out["_cause"] = cause
        return done(problem, detail)
    out["appended"] = appended
    out["bytes"] = len(raw)

    if keep_source_label:
        return done(COPIED if out.pop("appended") else ALREADY)

    # The copy is confirmed. Only now is the original touched.
    try:
        kept = _remove_label(src, item, all_mail)
    except Exception as exc:  # noqa: BLE001 - whatever went wrong, the copy stands
        kept = f"{type(exc).__name__}: {exc}"
        out["_cause"] = exc
    if kept:
        return done(LABEL_NOT_REMOVED, (
            f"The copy is confirmed in the destination, but the label was "
            f"not removed from the original ({kept})."
        ))
    return done(TRANSFERRED if out.pop("appended", False) else ALREADY)


def _still_good(
    src: Any, chunk: list[Item]
) -> dict[int, dict[bytes, Any] | str]:
    """Check a chunk's rows again. Per uid: the source's data, or a reason."""
    mailbox = chunk[0].row.mailbox
    found = qm._uidvalidity(src.select_folder(mailbox, readonly=True))
    if found != chunk[0].row.uidvalidity:
        return {item.row.uid: "stale" for item in chunk}
    fetched = fetch_tolerant(src, [item.row.uid for item in chunk], _SOURCE_ITEMS)
    checked: dict[int, dict[bytes, Any] | str] = {}
    for item in chunk:
        data = fetched.get(item.row.uid)
        reason = _source_reason(item.row, data)
        if reason is None and data.get(b"X-GM-MSGID") != item.gmail_id:
            reason = "stale"
        checked[item.row.uid] = reason if reason is not None else data
    return checked


def _next_chunk(pending: list[Item]) -> list[Item]:
    """The next rows to check together: one source mailbox, at most CHUNK."""
    chunk = [pending[0]]
    for item in pending[1:CHUNK]:
        if item.row.mailbox != chunk[0].row.mailbox:
            break
        chunk.append(item)
    return chunk


def commit(
    source: Any,
    destination: Any,
    store: Store,
    *,
    preview_id: str,
    max_count: int,
    receipts_path: Path | None = None,
    lock_dir: Path | None = None,
    time_budget: float = TIME_BUDGET_SECONDS,
    clock: Callable[[], float] = time.monotonic,
) -> dict[str, Any]:
    """File the messages a preview holds, for about ``time_budget`` seconds."""
    entry = store.get(preview_id)
    if entry.total > max_count:
        raise qm.PreviewTooLargeError(
            f"the preview holds {entry.total} messages, above "
            f"max_count={max_count}; nothing was filed"
        )
    if (_identity(source), _identity(destination)) != (
        entry.source_identity, entry.destination_identity,
    ):
        store.discard(preview_id)
        raise qm.SelectionStaleError(
            "an account now resolves to a different server or login than "
            "when the preview was made; preview again"
        )
    store.touch(preview_id)
    timer = _Clock(started=clock(), seconds=time_budget, now=clock)
    outcomes: list[dict[str, Any]] = []
    error: Exception | None = None
    for attempt in (1, 2):
        try:
            with (
                _destination_lock(entry.destination_identity, lock_dir),
                source._session() as src,
                destination._session() as dst,
            ):
                all_mail = _check_servers(source, src, destination, dst)
                _work(src, dst, entry, all_mail, timer, outcomes, receipts_path)
        except Exception as exc:  # noqa: BLE001
            # Leaving the sessions by way of the error lets each drop a
            # connection that may be broken. What was already done still has
            # to be reported: labels may have come off before the error.
            if outcomes:
                error = exc
            elif attempt == 1 and isinstance(exc, _BROKEN_CONNECTION):
                # No row has been started (a started row is always in
                # ``outcomes``), so nothing has been copied or changed and
                # the call can start over on new connections. Once a row has
                # been started it never is: its copy may have landed.
                continue
            else:
                raise
        break
    return _report(store, preview_id, entry, outcomes, error)


def _work(
    src: Any, dst: Any, entry: Entry, all_mail: str, timer: _Clock,
    outcomes: list[dict[str, Any]], receipts_path: Path | None,
) -> None:
    """Work the held rows until time is up, a large message has been
    handled, or an error. An error is raised only after its row is recorded.
    """
    while entry.pending:
        chunk = _next_chunk(entry.pending)
        checked = _still_good(src, chunk)
        for item in chunk:
            large = item.size > ALONE_BYTES
            if outcomes and (timer.spent() or large):
                return
            where = {
                "source_mailbox": item.row.mailbox, "uid": item.row.uid,
                "dest_mailbox": item.row.destination,
            }
            state = checked[item.row.uid]
            cause: Exception | None = None
            if isinstance(state, str):
                outcome = {
                    **where, "state": SKIPPED,
                    "detail": f"No longer passes the check: {state}.",
                }
            else:
                try:
                    src.select_folder(item.row.mailbox, readonly=True)
                    outcome = _transfer(
                        src, dst, item, state, all_mail, entry.read_status,
                        entry.keep_source_label,
                    )
                    held = outcome.pop("_cause", None)
                    cause = held if isinstance(held, Exception) else None
                except Exception as exc:  # noqa: BLE001
                    cause = exc
                    outcome = {
                        **where, "state": UNKNOWN,
                        "detail": (
                            f"Stopped by an error ({type(exc).__name__}: "
                            f"{exc}). A label is only removed after a "
                            "confirmed copy. Preview again to see where "
                            "this message stands."
                        ),
                    }
            entry.pending.remove(item)
            outcomes.append(outcome)
            _receipt(receipts_path, entry, item, outcome)
            if cause is not None:
                raise cause
            if large:
                return


def _receipt(
    path: Path | None, entry: Entry, item: Item, outcome: dict[str, Any]
) -> None:
    if path is None:
        return
    record = {
        "tool": "transfer_by_list",
        "at": datetime.now(UTC).isoformat(timespec="seconds"),
        "source": list(entry.source_identity),
        "destination": list(entry.destination_identity),
        "source_mailbox": item.row.mailbox,
        "uidvalidity": item.row.uidvalidity,
        "uid": item.row.uid,
        "gmail_id": item.gmail_id,
        "message_id": item.row.message_id,
        "dest_mailbox": item.row.destination,
        "dest_uid": outcome.get("dest_uid"),
        "bytes": outcome.get("bytes"),
        "state": outcome["state"],
    }
    if outcome.get("trailing_line_break"):
        record["trailing_line_break"] = True
    if entry.keep_source_label:
        record["keep_source_label"] = True
    # The mail has already changed; a receipt that cannot be written must
    # not turn that into an error.
    with contextlib.suppress(OSError):
        qm._write_receipt(path, record)


def _report(
    store: Store, preview_id: str, entry: Entry, outcomes: list[dict[str, Any]],
    error: Exception | None = None,
) -> dict[str, Any]:
    counts = Counter(outcome["state"] for outcome in outcomes)
    remaining = len(entry.pending)
    if remaining == 0:
        store.discard(preview_id)
    result: dict[str, Any] = {
        "outcome": "complete" if remaining == 0 else "more",
        "worked": len(outcomes),
        "remaining": remaining,
        "total": entry.total,
        **{state: counts.get(state, 0) for state in STATES},
    }
    if entry.keep_source_label:
        result["keep_source_label"] = True
        result[COPIED] = counts.get(COPIED, 0)
    attention = [
        o for o in outcomes if o["state"] not in (TRANSFERRED, COPIED, ALREADY)
    ]
    if attention:
        result["needs_attention"] = attention[:UID_LIST_LIMIT]
    extra = sum(
        1 for o in outcomes
        if o.get("trailing_line_break")
        and o["state"] in (TRANSFERRED, COPIED, ALREADY, LABEL_NOT_REMOVED)
    )
    if extra:
        result["accepted_with_trailing_line_break"] = extra
    if error is not None:
        result["stopped_by_error"] = f"{type(error).__name__}: {error}"
    return result


__all__ = ["preview", "commit", "read_list", "Store", "COLUMNS", "STATES", "REASONS"]
