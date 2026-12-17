"""Add one Gmail label to a listed set of messages, after checking each one.

Fork-local. Built for one job: mail restored into a Gmail account, much of
which already exists in another account. Each Gmail message that has a copy
there gets an extra label so the owner can review and delete it himself. The
tool adds a label and does nothing else: it never moves, flags or deletes.

The list comes from a file a script wrote, so it is only a claim. Before
anything is held for labelling, every row is checked against both servers:

* the Gmail message at that UID is the one the row names;
* the copy still exists where the row says, in a mailbox that is not a
  trash, and in a different account;
* the two are the same message: Message-ID, sender, subject and Date header
  agree, the body is the same (which is what shows a truncated copy, since
  the rest all comes from the headers), and the copy is not materially
  smaller. The body is the same when it has the same kinds of parts in the
  same places and of the same sizes; where only sizes differ, those parts
  are read from both servers and must hold the same content;
* every message in the Gmail thread is a row that passed those checks in
  this run. Gmail deletes by conversation, so labelling part of a thread
  would mark for deletion mail that has no copy. Carrying the label already
  is not enough to qualify.

What this cannot prove: parts of equal size are not read, so a deliberately
planted look-alike of exactly the same sizes in the other account would pass.

A row that was not checked is never treated as a row that failed: a lookup
that errors is raised, and rows the time ran out for are reported as not
reached.

The label is added with Gmail's own ``STORE +X-GM-LABELS``. Adding it twice
is the same as adding it once, so a call that failed can simply be repeated
and no journal is needed. Undo is in Gmail: removing or deleting the label.
"""

from __future__ import annotations

import base64
import binascii
import contextlib
import csv
import io
import json
import os
import quopri
import re
import secrets
import stat
import statistics
import threading
import time
import unicodedata
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Protocol

from imapclient import imap_utf7
from imapclient.exceptions import IMAPClientError

from .attachment_exports import _csv_uncell, _envelope_fields, _reading
from .exceptions import MailMailboxNotFoundError
from .imap_connector import _reject_control_chars
from .imap_fetch import fetch_tolerant
from .query_moves import (
    CommitInProgressError,
    PreviewNotFoundError,
    PreviewTooLargeError,
    QueryMoveUnsupportedError,
    SelectionStaleError,
    _identity,
    _is_timeout,
    _uidvalidity,
)

COLUMNS = (
    "uidvalidity", "uid", "message_id",
    "copy_account", "copy_mailbox", "copy_uidvalidity", "copy_uid",
)
"""What the list file must have. Other columns are ignored."""

ROW_CEILING = 2000
"""Most rows in one list file."""

FILE_BYTES_LIMIT = 5 * 1024 * 1024
FETCH_CHUNK = 100
STORE_CHUNK = 100
THREAD_BATCH = 20
"""Threads per search of All Mail. Each one adds a level of nesting to the
search, so the batch is kept small."""
TIME_BUDGET_SECONDS = 20.0
THREAD_SECONDS = 10.0
"""The thread check's own time, on top of whatever the preview's budget
left it. Reading the copies can use up the whole budget on every call of a
long list, and without time of its own the check would do one batch a call."""
CONTENT_SECONDS = 10.0
"""Reading parts gets this long of its own too. A preview re-reads every
row's headers on both servers each call, which can take most of the budget
on a long list, and the parts it has not read yet are the only new work.
None of these allowances runs past ``CALL_CEILING_SECONDS``."""
HEADER_SECONDS = 20.0
"""Reading the headers (size, flags, structure, labels) gets this long of
its own as well, once for Gmail's rows and once for the copies. Headers are
not remembered between previews, so they must be read in full on every
call: a row they do not reach cannot be judged, and neither can its thread.
Measured on a 1,950-row list: Gmail's headers took 6-16 s and the copies'
8-16 s, which a shared 20 s left unfinished on most calls."""
CALL_CEILING_SECONDS = 35.0
"""No stage's own time runs past this long into a preview. The client
restarts the server when a call passes about 60 s, which also loses
everything remembered; measured cold calls reached 41 s without this."""
THREAD_MEMORY_LIMIT = 200_000
"""Most threads whose members are remembered between previews."""
NEW_MAIL_LIMIT = 5_000
"""More new messages in All Mail than this since the last preview, and the
thread memory is dropped rather than brought up to date."""
PREVIEW_TTL_SECONDS = 900.0
HOLD_LIMIT_SECONDS = 3600.0
"""However often a commit renews it, a preview is not used past this long
after it was made: its checks describe the mail as it was then."""
UID_LIMIT = 2**32 - 1
MESSAGE_ID_LIMIT = 998
NAME_LIMIT = 255
RETRY_AFTER_SECONDS = 60
SAMPLE_LIMIT = 3
# How much of two differing bodies a preview shows: enough to see why they
# differ, bounded because part names come from the messages themselves.
BODY_DIFFERENCE_LIMIT = 20
PART_LIMIT = 30
PART_NAME_LIMIT = 40
_HELD_BY_ROW = "by_listed_row_that_failed"
_HELD_BY_STRANGER = "by_message_not_in_list"

SIZE_SLACK_BYTES = 4096
SIZE_SLACK_SHARE = 0.10
"""How much smaller than the Gmail message a copy may be and still count:
the larger of the two, but never more than half the message, so the check
still means something for a small one. Each server adds its own headers, so
sizes never match exactly. A copy that is *larger* always passes.
Provisional until the real spread between the two servers has been measured
(``size_difference`` in the preview reports it)."""

_TRASH_NAMES = frozenset({
    "trash", "deleted messages", "deleted items", "deleted", "bin",
    "junk", "junk e-mail", "junk email", "spam", "bulk mail",
    "_to delete", "to delete",
})
_TRASH_FLAGS = frozenset({b"\\trash", b"\\junk"})

_COPY_REASONS = frozenset({
    "copy_missing", "copy_in_trash", "copy_same_account", "sender_differs",
    "subject_differs", "date_differs", "size_smaller", "size_unknown",
    "body_differs", "body_too_large", "body_unknown",
})
_REASONS = ("stale", *sorted(_COPY_REASONS), "thread_has_other_messages")
_OK = "ok"
_NOT_REACHED = "not_reached"
# Provisional, inside stage two only: the parts match in kind and place but
# not in size, so what they hold has to be read. Never outlives the stage.
_CONTENT = "needs_content_check"
# Inside the content check only: the same, but one side's text carries the
# wrong encoding label. Reported apart; the row's status is plain "ok".
_OK_MISLABELLED = "ok_mislabelled"

# A part bigger than this (as stored, encoded) is not read for comparison.
PART_BYTES_LIMIT = 2 * 1024 * 1024
MATCH_MEMORY_LIMIT = 100_000
# Character sets in which a line break, a space and a tab are the same single
# bytes as in ASCII, so line endings can be made uniform without decoding.
_ASCII_BASED = ("us-ascii", "ascii", "utf-8", "utf8", "iso-8859-", "windows-125", "cp125")
_PLAIN_ENCODINGS = frozenset({"", "7bit", "8bit", "binary"})
_BAD_QUOTED_PRINTABLE = re.compile(rb"=(?![0-9A-Fa-f]{2}|\r?\n)")
# In text taken as it is stored, any equals sign a quoted-printable reader
# could act on: before a hex pair, a line break (padded or not), another
# equals sign, or the end.
_QP_WOULD_ACT = re.compile(rb"=(?:[0-9A-Fa-f]{2}|[ \t]*\r?\n|[ \t]*\r|=|[ \t]*\Z)")
_WRONG_LENGTH = "not the length the server said it was"
# Only the message text itself gets the line-ending allowances.
_BODY_TEXT = frozenset({"plain", "html"})


class _Connector(Protocol):
    def _session(self) -> Any: ...

    @staticmethod
    def _has_capability(client: Any, name: bytes) -> bool: ...

    @staticmethod
    def _find_all_mail_folder(client: Any) -> str | None: ...


@dataclass(frozen=True)
class Row:
    """One line of the list: a Gmail message and the copy claimed for it."""

    line: int
    uidvalidity: int
    uid: int
    message_id: str
    copy_account: str
    copy_mailbox: str
    copy_uidvalidity: int
    copy_uid: int


# ------------------------------------------------------------ the list file


def _whole(text: str | None, line: int, column: str) -> int:
    value = (text or "").strip()
    if (
        not (value.isascii() and value.isdigit())
        or len(value) > 10
        or not 0 < int(value) <= UID_LIMIT
    ):
        raise ValueError(f"line {line}: {column} is not a whole number above zero")
    return int(value)


def _name(
    text: str | None, line: int, column: str, limit: int = NAME_LIMIT,
    *, as_written: bool = False,
) -> str:
    """One cell holding a name.

    ``as_written`` keeps spaces at either end. A mailbox can be named with
    one (" Project Support"), and trimming it names a mailbox that does not
    exist.
    """
    value = _csv_uncell(text or "") if as_written else _csv_uncell((text or "").strip())
    if not value.strip() or any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in value):
        raise ValueError(f"line {line}: {column} is empty or has control characters")
    if len(value) > limit:
        raise ValueError(f"line {line}: {column} is too long")
    return value


def _bare_id(text: str) -> str:
    value = text.strip()
    if value.startswith("<") and value.endswith(">"):
        value = value[1:-1].strip()
    return value


def _open_list(path: Path) -> str:
    """The file's text. The path is the caller's, so nothing is taken on trust."""
    if not path.is_absolute():
        raise ValueError("list_file must be a full path")
    if path.suffix.lower() != ".csv":
        raise ValueError("list_file must be a .csv file")
    if any(part.is_symlink() for part in (path, *path.parents)):
        raise ValueError("list_file is, or is reached through, a link")
    if not path.exists():
        raise ValueError("list_file does not exist")
    try:
        # Non-blocking, so a pipe planted under a .csv name cannot hang this.
        descriptor = os.open(
            path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK
        )
    except OSError as exc:
        raise ValueError(f"list_file cannot be opened: {exc.strerror}") from None
    info = os.fstat(descriptor)
    if not stat.S_ISREG(info.st_mode):
        os.close(descriptor)
        raise ValueError("list_file is not a file")
    with os.fdopen(descriptor, "rb") as handle:
        if info.st_size > FILE_BYTES_LIMIT:
            raise ValueError(
                f"list_file is too large (over {FILE_BYTES_LIMIT // (1024 * 1024)} MB)"
            )
        raw = handle.read(FILE_BYTES_LIMIT + 1)
    try:
        return raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise ValueError("list_file is not UTF-8 text") from None


def read_list(path: Path) -> list[Row]:
    """Read and check the list. Errors never quote what the file holds."""
    text = _open_list(path)
    reader = csv.DictReader(io.StringIO(text, newline=""))
    try:
        missing = [c for c in COLUMNS if c not in (reader.fieldnames or ())]
        if missing:
            raise ValueError(
                f"list_file is missing columns: {', '.join(missing)}. It needs "
                f"{', '.join(COLUMNS)}"
            )
        rows: list[Row] = []
        seen: set[tuple[int, int]] = set()
        for line, cells in enumerate(reader, start=2):
            if line - 1 > ROW_CEILING:
                raise ValueError(
                    f"list_file holds more than {ROW_CEILING} rows; split it "
                    "into several files"
                )
            row = Row(
                line=line,
                uidvalidity=_whole(cells.get("uidvalidity"), line, "uidvalidity"),
                uid=_whole(cells.get("uid"), line, "uid"),
                message_id=_bare_id(
                    _name(cells.get("message_id"), line, "message_id", MESSAGE_ID_LIMIT)
                ),
                copy_account=_name(cells.get("copy_account"), line, "copy_account"),
                copy_mailbox=_name(
                    cells.get("copy_mailbox"), line, "copy_mailbox", as_written=True
                ),
                copy_uidvalidity=_whole(
                    cells.get("copy_uidvalidity"), line, "copy_uidvalidity"
                ),
                copy_uid=_whole(cells.get("copy_uid"), line, "copy_uid"),
            )
            if not row.message_id:
                raise ValueError(f"line {line}: message_id is empty")
            if (row.uidvalidity, row.uid) not in seen:
                seen.add((row.uidvalidity, row.uid))
                rows.append(row)
    except csv.Error:
        raise ValueError("list_file is not a readable CSV file") from None
    if not rows:
        raise ValueError("list_file has no rows")
    return rows


# ----------------------------------------------------------------- the store


@dataclass
class LabelEntry:
    account: str
    source_mailbox: str
    label: str
    uidvalidity: int
    identity: tuple[str | None, str | None]
    total: int
    remaining: list[int]
    rows: dict[int, Row]
    expires_at: float = 0.0
    hard_deadline: float = 0.0
    lock: threading.Lock = field(default_factory=threading.Lock)


class LabelStore:
    """Verified sets waiting to be labelled, in memory until used or expired.

    A server restart drops them, which is the safe direction: the caller
    previews again and every row is checked again.
    """

    def __init__(
        self,
        ttl: float = PREVIEW_TTL_SECONDS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.ttl = ttl
        self._clock = clock
        self._entries: dict[str, LabelEntry] = {}
        self._lock = threading.Lock()

    def put(self, entry: LabelEntry) -> str:
        preview_id = secrets.token_urlsafe(16)
        with self._lock:
            now = self._clock()
            for key in [k for k, e in self._entries.items() if e.expires_at <= now]:
                del self._entries[key]
            entry.expires_at = now + self.ttl
            entry.hard_deadline = now + max(self.ttl, HOLD_LIMIT_SECONDS)
            self._entries[preview_id] = entry
        return preview_id

    def get(self, preview_id: str) -> LabelEntry:
        with self._lock:
            entry = self._entries.get(preview_id)
            if entry is not None and entry.expires_at <= self._clock():
                del self._entries[preview_id]
                entry = None
        if entry is None:
            raise PreviewNotFoundError(
                "preview not found: it is unknown, already completed, or "
                "older than the preview lifetime. Run the preview again."
            )
        return entry

    def touch(self, preview_id: str) -> None:
        with self._lock:
            entry = self._entries.get(preview_id)
            if entry is not None:
                entry.expires_at = min(self._clock() + self.ttl, entry.hard_deadline)

    def discard(self, preview_id: str) -> None:
        with self._lock:
            self._entries.pop(preview_id, None)


# ------------------------------------------------------------- small checks


def _is_trash_like(mailbox: str, delimiter: str = "/") -> bool:
    """A mailbox whose name says its contents are on the way out.

    Judged on every part of the path: ``_To Delete/Hotels`` is as much a
    holding pen as ``_To Delete``. Split on ``/`` and on the server's own
    separator, which need not be the same.
    """
    parts = [mailbox]
    for separator in {"/", delimiter} - {""}:
        parts = [piece for part in parts for piece in part.split(separator)]
    return any(part.strip().casefold() in _TRASH_NAMES for part in parts)


def check_label(label: str, source_mailbox: str) -> None:
    """Refuse a label this tool must never add."""
    name = unicodedata.normalize("NFKC", label).strip()
    if not name:
        raise ValueError("label is empty")
    _reject_control_chars(label, "label")
    if any(unicodedata.category(ch) == "Cf" for ch in label):
        raise ValueError("label contains an invisible formatting character")
    if "*" in label or "%" in label:
        raise ValueError("label contains a wildcard character (* or %)")
    folded = name.casefold()
    if (
        name.startswith("\\")
        or folded == "inbox"
        or folded.startswith(("[gmail]", "[google mail]"))
        or _is_trash_like(name)
    ):
        raise ValueError(
            f"label {label!r} is a system, inbox or trash label; this tool "
            "only adds an ordinary label of your own"
        )
    if folded == source_mailbox.strip().casefold():
        raise ValueError("label is the mailbox the messages are already in")


def _label_name(value: Any) -> str:
    if isinstance(value, (bytes, bytearray)):
        try:
            value = imap_utf7.decode(bytes(value))
        except Exception:  # noqa: BLE001 - not UTF-7: take it as it is
            value = bytes(value).decode("utf-8", errors="replace")
    return "" if value is None else str(value).casefold()


def _has_label(data: dict[bytes, Any], label: str) -> bool:
    wanted = label.strip().casefold()
    return any(_label_name(item) == wanted for item in data.get(b"X-GM-LABELS") or ())


def _same_moment(one: Any, other: Any) -> bool:
    if isinstance(one, datetime) and isinstance(other, datetime):
        if one.tzinfo is not None and other.tzinfo is not None:
            return one.astimezone(timezone.utc) == other.astimezone(timezone.utc)
        return one.replace(tzinfo=None) == other.replace(tzinfo=None) and (
            (one.tzinfo is None) == (other.tzinfo is None)
        )
    # A message with no readable Date gives nothing to compare: not a match.
    return False


def _squash(text: str) -> str:
    return " ".join(text.split())


def _size_ok(gmail_size: int, copy_size: int) -> bool:
    slack = max(SIZE_SLACK_BYTES, int(gmail_size * SIZE_SLACK_SHARE))
    return copy_size >= gmail_size - min(slack, gmail_size // 2)


@dataclass(frozen=True)
class _Leaf:
    """One body part that is not itself a container."""

    section: str  # its IMAP part number: "1", "2.1", ...
    kind: str
    sub: str
    encoding: str
    charset: str
    size: int  # as stored, still encoded
    attached: bool  # a file, not the text of the message itself

    def shape(self) -> tuple[str, str, str]:
        return (self.section, self.kind, self.sub)


_Parts = list[_Leaf]


def _params(value: Any) -> dict[str, str]:
    """A parameter list (name, value, name, value, ...) as a dict."""
    if not isinstance(value, (tuple, list)):
        return {}
    return {
        _lower(name).split("*")[0]: _lower(item)
        for name, item in zip(value[0::2], value[1::2], strict=False)
    }


def _is_attached(structure: Any, params: dict[str, str]) -> bool:
    if "name" in params:
        return True
    for item in structure[7:]:
        if (isinstance(item, (tuple, list)) and item
                and isinstance(item[0], (bytes, bytearray))
                and _lower(item[0]) in ("attachment", "inline")):
            named = len(item) > 1 and "filename" in _params(item[1])
            return _lower(item[0]) == "attachment" or named
    return False


def _body_parts(structure: Any, section: str = "", depth: int = 0) -> _Parts | None:
    """Each leaf part, in order, with its number; None if it cannot be read.

    Two copies of one message have the same parts in the same places. When
    they are also the same sizes the body is taken to be the same: unlike
    the total size, that is not blurred by the headers each server adds, so
    it shows a copy that lost an attachment or was cut short. When only the
    sizes differ, the parts themselves are read (see ``_check_content``),
    because two servers can hold the same text encoded differently.
    """
    if depth > 30 or not isinstance(structure, (tuple, list)) or not structure:
        return None
    first = structure[0]
    if isinstance(first, (list, tuple)):  # multipart: its parts come first
        children = first if isinstance(first, list) else [
            item for item in structure if isinstance(item, (list, tuple))
        ]
        found: _Parts = []
        for number, child in enumerate(children, start=1):
            parts = _body_parts(
                child, f"{section}.{number}" if section else str(number), depth + 1
            )
            if parts is None:
                return None
            found.extend(parts)
        return found or None
    if len(structure) < 7 or not isinstance(structure[6], int):
        return None
    params = _params(structure[2])
    return [_Leaf(
        section=section or "1",
        kind=_lower(first),
        sub=_lower(structure[1]),
        encoding=_lower(structure[5]) if structure[5] is not None else "",
        charset=params.get("charset", ""),
        size=structure[6],
        attached=_is_attached(structure, params),
    )]


_NOT_CLEAN_QP = "quoted-printable that is not clean"


def _decoded(raw: Any, leaf: _Leaf) -> tuple[bytes | None, str]:
    """The part's content with its transfer encoding undone.

    Or None and the reason it cannot be told: the answer was not the whole
    part, or it is in an encoding this does not read, or the encoding is
    malformed. Both encodings are read strictly, so stray or trailing data
    is an error and never something quietly dropped.
    """
    if not isinstance(raw, (bytes, bytearray)) or len(raw) != leaf.size:
        return None, _WRONG_LENGTH
    stored: bytes = bytes(raw)
    if leaf.encoding in _PLAIN_ENCODINGS:
        return stored, ""
    if leaf.encoding == "quoted-printable":
        # The decoder forgives malformed input by dropping it, which could
        # make two different texts decode alike. Anything but "=XX" or a
        # soft line break after an equals sign is refused instead.
        if _BAD_QUOTED_PRINTABLE.search(stored):
            return None, _NOT_CLEAN_QP
        return bytes(quopri.decodestring(stored)), ""
    if leaf.encoding == "base64":
        try:
            return base64.b64decode(
                stored.replace(b"\r", b"").replace(b"\n", b""), validate=True
            ), ""
        except (binascii.Error, ValueError):
            return None, "base64 that is not clean"
    return None, f"an encoding this cannot read ({_plain_token(leaf.encoding) or 'none'})"


def _as_stored(raw: Any) -> tuple[bytes | None, str]:
    """A text part that says quoted-printable but is not, taken as it is.

    Seen on real mail: a copy whose text is stored already decoded while its
    header still says quoted-printable. The text is right and the label is
    wrong. It is accepted as its plain bytes only when reading it the way
    the label says would give the very same text, so that there is one
    answer to what the part holds whichever way a mail program reads it.
    That is checked two ways: no equals sign stands where any
    quoted-printable reader could act on it, and this library's own lenient
    decoder leaves the text unchanged.
    """
    stored = bytes(raw)
    if (_QP_WOULD_ACT.search(stored)
            or _text_lines(bytes(quopri.decodestring(stored))) != _text_lines(stored)):
        return None, (
            "says quoted-printable but is not, and reading it as "
            "quoted-printable would change it"
        )
    return stored, ""


def _text_lines(content: bytes) -> bytes:
    """Text with the three things a mail server may change taken out: the
    kind of line ending, spaces and tabs at the end of a line, and empty
    lines at the very end. Done on bytes, so nothing is decoded or guessed."""
    lines = content.replace(b"\r\n", b"\n").replace(b"\r", b"\n").split(b"\n")
    lines = [line.rstrip(b" \t") for line in lines]
    while lines and not lines[-1]:
        lines.pop()
    return b"\n".join(lines)


def _same_content(
    ours: _Leaf, theirs: _Leaf, mine: Any, yours: Any
) -> tuple[str, str]:
    """A verdict on one part, and for "cannot tell" which side and why."""
    body_text = (
        ours.kind == "text" and ours.sub in _BODY_TEXT
        and not ours.attached and not theirs.attached
        and ours.charset == theirs.charset
        and (not ours.charset or ours.charset.startswith(_ASCII_BASED))
    )
    mislabelled = False
    contents: list[bytes] = []
    for side, leaf, raw in (("gmail", ours, mine), ("copy", theirs, yours)):
        content, why = _decoded(raw, leaf)
        if content is None and body_text and why == _NOT_CLEAN_QP:
            content, why = _as_stored(raw)
            if content is not None:
                mislabelled = True
        if content is None:
            return "body_unknown", f"{side} part {leaf.section}: {why}"
        contents.append(content)
    one, other = contents
    if one == other or (body_text and _text_lines(one) == _text_lines(other)):
        return (_OK_MISLABELLED if mislabelled else _OK), ""
    return "body_differs", ""


class ContentMemory:
    """What reading two messages' parts showed, kept between previews.

    A preview starts from its first row every time, and reading content is
    the slow part, so without this a long list would read the same pairs on
    every call and never get further (and a run of refused rows at the top
    would use up every call). A message's content cannot change under the
    same UIDVALIDITY and UID, so a verdict reached by reading both sides in
    full stays true, whether it was "the same" or not. Only such verdicts
    are kept: a read that got no answer is tried again. A pair that cannot
    be named exactly (``key`` is None) is never kept. Bounded, in memory,
    gone on restart.
    """

    def __init__(self, limit: int = MATCH_MEMORY_LIMIT) -> None:
        self._limit = limit
        self._seen: dict[Any, tuple[str, str]] = {}
        self._lock = threading.Lock()

    def get(self, key: Any) -> tuple[str, str] | None:
        if key is None:
            return None
        with self._lock:
            return self._seen.get(key)

    def put(self, key: Any, verdict: tuple[str, str]) -> None:
        if key is None:
            return
        with self._lock:
            self._seen[key] = verdict
            while len(self._seen) > self._limit:
                del self._seen[next(iter(self._seen))]


_MEMORY = ContentMemory()


class ThreadMemory:
    """Which messages each Gmail thread held, kept between previews.

    Checking a thread means searching All Mail, which takes about a second
    for every twenty threads; a long list never gets through them in one
    call, and a preview starts from the top each time. What is kept is the
    thread's members (their X-GM-MSGIDs), never a verdict: each preview
    judges a remembered thread again against the rows as they check out in
    that run.

    Members are good as of an All Mail UIDNEXT. Any message that joins a
    thread, a reply, an un-archived or un-trashed message, gets a new UID in
    All Mail at or above it, so before a preview uses the memory it reads
    the threads of every message that arrived since and forgets those. A
    message that leaves a thread can only make a remembered thread look
    bigger than it is, which holds it back: never the other way. When All
    Mail does not report UIDNEXT, or its UIDVALIDITY changes, nothing is
    remembered. Bounded, in memory, gone on restart.
    """

    def __init__(self, limit: int = THREAD_MEMORY_LIMIT) -> None:
        self._limit = limit
        self._lock = threading.Lock()
        # By (server identity, All Mail's name, its UIDVALIDITY):
        # the UIDNEXT the members are good to, and the members by thread.
        self._places: dict[Any, tuple[int, dict[int, frozenset[int]]]] = {}

    def catch_up(self, client: Any, place: Any, uidnext: int | None) -> bool:
        """Bring the memory for ``place`` up to ``uidnext``; All Mail must
        be selected. False when nothing may be remembered there this run.

        Called before any thread is searched, so a message that arrives
        during the preview is at or above ``uidnext`` and is caught next time.
        """
        if place is None or not isinstance(uidnext, int) or uidnext <= 0:
            return False
        with self._lock:
            known = self._places.get(place)
        if known is None or uidnext < known[0]:
            self._reset(place, uidnext)
            return True
        as_of = known[0]
        if uidnext == as_of:
            return True
        new = sorted(
            uid for uid in (int(u) for u in client.search(["UID", f"{as_of}:*"]))
            if uid >= as_of
        )
        if len(new) > NEW_MAIL_LIMIT:
            self._reset(place, uidnext)
            return True
        touched: set[int] = set()
        for start in range(0, len(new), FETCH_CHUNK * 5):
            chunk = new[start:start + FETCH_CHUNK * 5]
            fetched = fetch_tolerant(client, chunk, ["X-GM-THRID"])
            for uid in chunk:
                thread = (fetched.get(uid) or {}).get(b"X-GM-THRID")
                if thread is None:
                    # A new message whose thread is unknown could belong to
                    # any of them.
                    self._reset(place, uidnext)
                    return True
                touched.add(int(thread))
        with self._lock:
            current = self._places.get(place)
            if current is None or current[0] != as_of:
                # Another preview moved it meanwhile: start again.
                self._places[place] = (uidnext, {})
                return True
            threads = current[1]
            for thread in touched:
                threads.pop(thread, None)
            self._places[place] = (uidnext, threads)
        return True

    def _reset(self, place: Any, uidnext: int) -> None:
        with self._lock:
            self._places[place] = (uidnext, {})

    def get(self, place: Any, thread: int) -> frozenset[int] | None:
        with self._lock:
            known = self._places.get(place)
            return None if known is None else known[1].get(thread)

    def put(self, place: Any, thread: int, members: frozenset[int]) -> None:
        with self._lock:
            known = self._places.get(place)
            if known is None:
                return
            threads = known[1]
            threads[thread] = members
            while sum(len(t) for _u, t in self._places.values()) > self._limit:
                victim = next(p for p, (_u, t) in self._places.items() if t)
                bucket = self._places[victim][1]
                del bucket[next(iter(bucket))]


_THREADS = ThreadMemory()


def _lower(value: Any) -> str:
    if isinstance(value, (bytes, bytearray)):
        value = bytes(value).decode("ascii", errors="replace")
    return str(value).casefold()


# ------------------------------------------------------------------ preview


@dataclass
class _Seen:
    """What was read about one row's Gmail message."""

    fields: dict[str, Any]
    size: int
    body: _Parts | None
    thread: int | None
    gm_id: int | None
    labelled: bool


@dataclass
class _Work:
    rows: list[Row]
    status: dict[int, str] = field(default_factory=dict)  # by line
    seen: dict[int, _Seen] = field(default_factory=dict)  # by line
    gaps: list[int] = field(default_factory=list)  # Gmail size minus copy size
    threads_checked: int = 0
    threads_remembered: int = 0
    gmail_complete: bool = True
    # By line: the two bodies of a row refused as body_differs (Gmail's,
    # then the copy's), and what held back a row whose thread did not qualify.
    bodies: dict[int, tuple[_Parts, _Parts]] = field(default_factory=dict)
    held: dict[int, set[str]] = field(default_factory=dict)
    # By line: rows whose content was (or had been) read, and those of them
    # that matched, so passed only because of what the parts hold.
    content_checked: set[int] = field(default_factory=set)
    content_matched: set[int] = field(default_factory=set)
    # ...and those that matched although one side's text carries the wrong
    # encoding label; and, for a row that could not be judged, why.
    content_mislabelled: set[int] = field(default_factory=set)
    why: dict[int, str] = field(default_factory=dict)

    def unsettled(self) -> list[Row]:
        return [r for r in self.rows if r.line not in self.status]


class _Budget:
    """Lets the first unit of each stage run, then stops when time is up."""

    def __init__(self, seconds: float, clock: Callable[[], float]) -> None:
        self._seconds = seconds
        self._clock = clock
        self._started = clock()

    def spent(self) -> bool:
        return self._clock() - self._started >= self._seconds

    def with_own(self, seconds: float) -> _Budget:
        """This budget, but not spent until ``seconds`` more from now have
        gone too: a stage that must not be starved by those before it."""
        return _Floor(self, _Budget(seconds, self._clock))


class _Floor(_Budget):
    def __init__(self, shared: _Budget, own: _Budget) -> None:
        super().__init__(0.0, shared._clock)
        self._shared, self._own = shared, own

    def spent(self) -> bool:
        shared = self._shared
        if shared._clock() - shared._started >= CALL_CEILING_SECONDS:
            return True
        return shared.spent() and self._own.spent()


def _read_gmail(client: Any, work: _Work, live_validity: int, label: str,
                budget: _Budget) -> None:
    """Stage one: is each row's Gmail message the one it names?"""
    current = []
    for row in work.rows:
        if row.uidvalidity != live_validity:
            work.status[row.line] = "stale"
        else:
            current.append(row)
    for start in range(0, len(current), FETCH_CHUNK):
        chunk = current[start:start + FETCH_CHUNK]
        if start and budget.spent():
            work.gmail_complete = False
            for row in current[start:]:
                work.status[row.line] = _NOT_REACHED
            return
        fetched = fetch_tolerant(client,
            [r.uid for r in chunk],
            ["ENVELOPE", "RFC822.SIZE", "BODYSTRUCTURE", "X-GM-LABELS",
             "X-GM-THRID", "X-GM-MSGID"],
        )
        for row in chunk:
            data = fetched.get(row.uid)
            if not data or data.get(b"ENVELOPE") is None:
                work.status[row.line] = "stale"
                continue
            fields = _envelope_fields(data)
            if fields["message_id"].casefold() != row.message_id.casefold():
                work.status[row.line] = "stale"
                continue
            size = data.get(b"RFC822.SIZE")
            thread = data.get(b"X-GM-THRID")
            gm_id = data.get(b"X-GM-MSGID")
            work.seen[row.line] = _Seen(
                fields=fields,
                size=size if isinstance(size, int) else 0,
                body=_body_parts(data.get(b"BODYSTRUCTURE")),
                thread=int(thread) if thread is not None else None,
                gm_id=int(gm_id) if gm_id is not None else None,
                labelled=_has_label(data, label),
            )


def _compare(seen: _Seen, data: dict[bytes, Any], row: Row, work: _Work) -> str:
    """Is the copy the same message as the Gmail one?"""
    if any(_lower(flag) == "\\deleted" for flag in data.get(b"FLAGS") or ()):
        return "copy_missing"  # marked for removal: gone at the next expunge
    theirs = _envelope_fields(data)
    ours = seen.fields
    if theirs["message_id"].casefold() != row.message_id.casefold():
        return "copy_missing"  # another message now sits at that UID
    if theirs["sender"].casefold() != ours["sender"].casefold():
        return "sender_differs"
    if _squash(theirs["subject"]) != _squash(ours["subject"]):
        return "subject_differs"
    if not _same_moment(theirs["sent_at"], ours["sent_at"]):
        return "date_differs"
    size = data.get(b"RFC822.SIZE")
    if not isinstance(size, int) or size <= 0 or seen.size <= 0:
        return "size_unknown"
    work.gaps.append(seen.size - size)
    if not _size_ok(seen.size, size):
        return "size_smaller"
    return _compare_bodies(
        seen.body, _body_parts(data.get(b"BODYSTRUCTURE")), row, work
    )


def _compare_bodies(
    ours: _Parts | None, theirs: _Parts | None, row: Row, work: _Work
) -> str:
    """What the two structures alone say about the two bodies."""
    if ours is None or theirs is None:
        return "body_unknown"
    if ours == theirs:
        return _OK
    work.bodies[row.line] = (ours, theirs)
    if [leaf.shape() for leaf in ours] != [leaf.shape() for leaf in theirs]:
        return "body_differs"  # not the same parts in the same places
    if any(
        max(mine.size, yours.size) > PART_BYTES_LIMIT
        for mine, yours in zip(ours, theirs, strict=True)
        if mine != yours
    ):
        return "body_too_large"  # not read, so not compared: judge it by hand
    return _CONTENT


def _folders(client: Any) -> dict[str, tuple[set[bytes], str]]:
    """Every mailbox the server lists: its flags (lower case) and separator."""
    listed: dict[str, tuple[set[bytes], str]] = {}
    for flags, delimiter, name in client.list_folders():
        if isinstance(name, (bytes, bytearray)):
            name = bytes(name).decode("utf-8", errors="replace")
        if isinstance(delimiter, (bytes, bytearray)):
            delimiter = bytes(delimiter).decode("ascii", errors="replace")
        listed[str(name)] = (
            {bytes(f).lower() for f in flags if isinstance(f, (bytes, bytearray))},
            str(delimiter or "/"),
        )
    return listed


def _same_login(one: tuple[Any, Any], other: tuple[Any, Any]) -> bool:
    """The same server and login, whatever the letter case."""
    return [str(v).casefold() for v in one] == [str(v).casefold() for v in other]


_INCOMPLETE_ANSWER = (
    "the mail server's answer left out something that was asked for, so "
    "nothing can be concluded from it. Try again."
)


def _check_content(
    gmail_client: Any,
    client: Any,
    name: str,
    rows: list[Row],
    work: _Work,
    budget: _Budget,
    memory: ContentMemory,
    key: Callable[[Row], Any],
    started: bool,
) -> bool:
    """Read the parts that differ in size, on both sides, and compare them.

    Bodies are only peeked at, so nothing is marked read. A row there is no
    time for keeps its provisional mark; the caller turns that into "not
    reached", never into a refusal.
    """
    def settle(row: Row, verdict: tuple[str, str]) -> None:
        status, why = verdict
        work.content_checked.add(row.line)
        if status in (_OK, _OK_MISLABELLED):
            work.status[row.line] = _OK
            passed = work.content_matched if status == _OK else work.content_mislabelled
            passed.add(row.line)
            del work.bodies[row.line]
            return
        work.status[row.line] = status
        if why:
            work.why[row.line] = why

    unread: list[Row] = []
    for row in rows:  # what is already known costs nothing: settle it first
        known = memory.get(key(row))
        if known is None:
            unread.append(row)
        else:
            settle(row, known)
    selected = False
    for row in unread:
        if started and budget.spent():
            return started
        started = True
        if not selected:
            validity = _uidvalidity(client.select_folder(name, readonly=True))
            selected = True
            if validity is None:
                raise QueryMoveUnsupportedError(
                    "the copy's server did not report UIDVALIDITY for a "
                    "mailbox, so its UIDs cannot be trusted"
                )
            if validity != row.copy_uidvalidity:
                # Rebuilt since the first pass, a moment ago: these UIDs no
                # longer name the messages that were just checked.
                _settle(work, unread, "copy_missing")
                return started
        verdict = _read_and_compare(gmail_client, client, row, work.bodies[row.line])
        if verdict is None:
            # No answer for a part that was asked for. That is not a
            # difference, and not "cannot be read" either: nothing was seen.
            work.status[row.line] = _NOT_REACHED
            continue
        if verdict[1].endswith(_WRONG_LENGTH):
            pass  # may be a passing fault of the read: judge it afresh next time
        else:
            memory.put(key(row), verdict)
        settle(row, verdict)
    return started


def _read_and_compare(
    gmail_client: Any, client: Any, row: Row, bodies: tuple[_Parts, _Parts]
) -> tuple[str, str] | None:
    """Fetch the parts that differ from both sides. None: one did not come."""
    pairs = [(a, b) for a, b in zip(*bodies, strict=True) if a != b]
    wanted = [f"BODY.PEEK[{a.section}]" for a, _b in pairs]
    mine = fetch_tolerant(gmail_client, [row.uid], wanted).get(row.uid) or {}
    yours = fetch_tolerant(client, [row.copy_uid], wanted).get(row.copy_uid) or {}
    answers = [f"BODY[{a.section}]".encode() for a, _b in pairs]
    if any(mine.get(n) is None or yours.get(n) is None for n in answers):
        return None
    mislabelled = False
    for (a, b), answer in zip(pairs, answers, strict=True):
        status, why = _same_content(a, b, mine[answer], yours[answer])
        if status not in (_OK, _OK_MISLABELLED):
            return status, why
        mislabelled = mislabelled or status == _OK_MISLABELLED
    return (_OK_MISLABELLED if mislabelled else _OK), ""


def _read_copies(
    gmail: _Connector,
    gmail_client: Any,
    source: tuple[str, int],
    copies: Callable[[str], _Connector],
    work: _Work,
    budget: _Budget,
    memory: ContentMemory,
) -> None:
    """Stage two: does each row's copy still exist, and is it the same?

    Two passes. The first makes every cheap check for every row. Only then
    are parts read for the rows that need it, so a slow read can never keep
    a cheap check from being made. Whatever is still waiting for its
    content to be read when the stage ends becomes "not reached".
    """
    try:
        _read_copies_in_two_passes(
            gmail, gmail_client, source, copies, work, budget, memory
        )
    finally:
        for row in work.rows:
            if work.status.get(row.line) == _CONTENT:
                work.status[row.line] = _NOT_REACHED


def _read_copies_in_two_passes(
    gmail: _Connector,
    gmail_client: Any,
    source: tuple[str, int],
    copies: Callable[[str], _Connector],
    work: _Work,
    budget: _Budget,
    memory: ContentMemory,
) -> None:
    by_account: dict[str, dict[str, list[Row]]] = {}
    for row in work.rows:
        if row.line in work.seen and row.line not in work.status:
            by_account.setdefault(row.copy_account, {}).setdefault(
                row.copy_mailbox, []
            ).append(row)
    started = False
    headers = budget.with_own(HEADER_SECONDS)
    readable: dict[str, tuple[_Connector, dict[str, list[Row]]]] = {}
    for account, mailboxes in by_account.items():
        pending = dict(mailboxes)
        for name in [n for n in pending if _is_trash_like(n)]:
            _settle(work, pending.pop(name), "copy_in_trash")
        if not pending:
            continue
        connector = copies(account)
        if _same_login(_identity(connector), _identity(gmail)):
            for rows in pending.values():
                _settle(work, rows, "copy_same_account")
            continue
        readable[account] = (connector, pending)
        with _reading(connector) as client:
            folders = _folders(client)
            for name, rows in pending.items():
                started = _read_copy_mailbox(
                    client, name, rows, folders.get(name), work, headers, started
                )
    _read_contents(gmail, gmail_client, source, readable, work, budget, memory)


def _read_contents(
    gmail: _Connector,
    gmail_client: Any,
    source: tuple[str, int],
    readable: dict[str, tuple[_Connector, dict[str, list[Row]]]],
    work: _Work,
    budget: _Budget,
    memory: ContentMemory,
) -> None:
    """The second pass: read parts for the rows the first pass left waiting."""
    budget = budget.with_own(CONTENT_SECONDS)
    started = False
    for connector, pending in readable.values():
        waiting = {
            name: [r for r in rows if work.status.get(r.line) == _CONTENT]
            for name, rows in pending.items()
        }
        if not any(waiting.values()):
            continue
        copy_identity = _identity(connector)
        if not started:
            # Nothing relies on which mailbox an earlier stage left open.
            live = _uidvalidity(gmail_client.select_folder(source[0], readonly=True))
            if live != source[1]:
                raise IMAPClientError(_INCOMPLETE_ANSWER)

        def key(row: Row, copy_identity: Any = copy_identity) -> Any:
            # Both messages, exactly: a rebuilt mailbox on either side has
            # another UIDVALIDITY and so is never taken for the same pair.
            named = (
                *_identity(gmail), *source, row.uid,
                *copy_identity, row.copy_mailbox, row.copy_uidvalidity, row.copy_uid,
            )
            return None if any(part is None for part in named) else named

        with _reading(connector) as client:
            for name, rows in waiting.items():
                if rows:
                    started = _check_content(
                        gmail_client, client, name, rows, work, budget,
                        memory, key, started,
                    )


def _read_copy_mailbox(
    client: Any,
    name: str,
    rows: list[Row],
    listed: tuple[set[bytes], str] | None,
    work: _Work,
    budget: _Budget,
    started: bool,
) -> bool:
    if listed is None:
        # Not a name the server lists, letter for letter. A near match is
        # not accepted: its trash and junk flags could not be read.
        _settle(work, rows, "copy_missing")
        return started
    flags, delimiter = listed
    if flags & _TRASH_FLAGS or _is_trash_like(name, delimiter):
        _settle(work, rows, "copy_in_trash")
        return started
    validity: int | None = None
    selected = False
    for start in range(0, len(rows), FETCH_CHUNK):
        chunk = rows[start:start + FETCH_CHUNK]
        if started and budget.spent():
            _settle(work, rows[start:], _NOT_REACHED)
            return started
        started = True
        if not selected:
            validity = _uidvalidity(client.select_folder(name, readonly=True))
            selected = True
            if validity is None:
                raise QueryMoveUnsupportedError(
                    "the copy's server did not report UIDVALIDITY for a "
                    "mailbox, so its UIDs cannot be trusted"
                )
        current = [r for r in chunk if r.copy_uidvalidity == validity]
        _settle(work, [r for r in chunk if r.copy_uidvalidity != validity], "copy_missing")
        if not current:
            continue
        fetched = fetch_tolerant(client,
            [r.copy_uid for r in current],
            ["ENVELOPE", "RFC822.SIZE", "FLAGS", "BODYSTRUCTURE"],
        )
        for row in current:
            data = fetched.get(row.copy_uid)
            if not data or data.get(b"ENVELOPE") is None:
                work.status[row.line] = "copy_missing"
            else:
                work.status[row.line] = _compare(work.seen[row.line], data, row, work)
    return started


def _settle(work: _Work, rows: list[Row], status: str) -> None:
    for row in rows:
        work.status[row.line] = status


def _thread_criteria(threads: list[int]) -> list[Any]:
    """Match any of the threads: right-nested ORs, as IMAP's OR takes two."""
    clauses: list[list[Any]] = [["X-GM-THRID", str(t)] for t in threads]
    criteria: list[Any] = clauses[-1]
    for clause in reversed(clauses[:-1]):
        criteria = ["OR", *clause, criteria]
    return criteria


def _require_all_mail(gmail: _Connector, client: Any) -> str:
    """Gmail's All Mail folder, which the thread check cannot do without.

    It is the only folder that holds every message of a thread whatever its
    labels (a reply in Sent, an archived message with no label at all), so
    it is the only place a whole thread can be seen. Gmail shows it over
    IMAP only when "Show in IMAP" is on for it. Asked for first, before any
    message is read, so a missing prerequisite is the first thing the
    caller hears and not something found after the rest has run.
    """
    all_mail = gmail._find_all_mail_folder(client)
    if not all_mail:
        raise QueryMoveUnsupportedError(
            "this Gmail account does not show its All Mail folder over IMAP, "
            "and whole threads cannot be checked without it. In Gmail's "
            "settings, under Labels, tick \"Show in IMAP\" for All Mail. "
            "While it is on, the Mail app also downloads All Mail, which is "
            "a second copy of the whole account; you can turn it off again "
            "when the labelling is finished."
        )
    return all_mail


def _check_threads(
    client: Any, all_mail: str, work: _Work, budget: _Budget,
    memory: ThreadMemory | None = None, identity: Any = None,
    thread_seconds: float = THREAD_SECONDS,
) -> None:
    """Stage three: hold back every thread with a message that does not qualify.

    A member qualifies only when it is a row of this list that checked out
    in this run. Anything else keeps the whole thread back: a reply of the
    owner's own, a message with no copy, a row whose copy failed its check.
    Carrying the label already is not enough: the label says what was true
    when it was added, and it can be put on by hand. So a list must hold
    every message of a thread for that thread to be labelled.

    Rows that already carry the label go through this too, so a thread that
    gained a message after it was labelled is reported.
    """
    found = _rows_by_thread(work)
    if found is None:
        return
    row_status, by_thread = found
    selected = client.select_folder(all_mail, readonly=True)
    place = _memory_place(client, selected, all_mail, memory, identity)
    budget = budget.with_own(thread_seconds)

    def expected_of(thread: int) -> set[int | None]:
        return {work.seen[r.line].gm_id for r in by_thread[thread]}

    def judge(batch: list[int], members: dict[int, set[int]]) -> None:
        causes: dict[int, set[str]] = {}
        expected = {thread: expected_of(thread) for thread in batch}
        verdicts = _judge_threads(
            batch, members, row_status, expected, work.gmail_complete, causes
        )
        for thread in batch:
            work.threads_checked += 1
            if verdicts[thread] != _OK:
                _settle(work, by_thread[thread], verdicts[thread])
                for row in by_thread[thread]:
                    work.held[row.line] = causes.get(thread, set())

    unknown = []
    for thread in sorted(by_thread):
        known = memory.get(place, thread) if memory and place else None
        if known is None:
            unknown.append(thread)
        else:
            work.threads_remembered += 1
            judge([thread], {thread: set(known)})
    for start in range(0, len(unknown), THREAD_BATCH):
        batch = unknown[start:start + THREAD_BATCH]
        if start and budget.spent():
            for thread in unknown[start:]:
                _settle(work, by_thread[thread], _NOT_REACHED)
            return
        members = _thread_members(client, batch)
        if memory and place:
            for thread in batch:
                # Only a thread All Mail showed whole is worth keeping.
                if expected_of(thread) <= members.get(thread, set()):
                    memory.put(place, thread, frozenset(members[thread]))
        judge(batch, members)


def _rows_by_thread(
    work: _Work,
) -> tuple[dict[int, str], dict[int, list[Row]]] | None:
    """Every read row's status by X-GM-MSGID, and the rows still in the
    running by thread; None when no row is."""
    candidates = [r for r in work.rows if work.status.get(r.line) == _OK]
    if not candidates:
        return None
    row_status: dict[int, str] = {}
    for row in work.rows:
        seen = work.seen.get(row.line)
        if seen is not None and seen.gm_id is not None:
            row_status[seen.gm_id] = work.status.get(row.line, _NOT_REACHED)
    by_thread: dict[int, list[Row]] = {}
    for row in candidates:
        seen = work.seen[row.line]
        if seen.thread is None or seen.gm_id is None:
            raise IMAPClientError(_INCOMPLETE_ANSWER)
        by_thread.setdefault(seen.thread, []).append(row)
    return row_status, by_thread


def _memory_place(
    client: Any, selected: dict[bytes, Any], all_mail: str,
    memory: ThreadMemory | None, identity: Any,
) -> Any:
    """Where in the memory this account's All Mail is, brought up to date;
    None when nothing may be remembered this run."""
    if memory is None or identity is None or not all(identity):
        return None
    validity = _uidvalidity(selected)
    if validity is None:
        return None
    place = (identity, all_mail, validity)
    return place if memory.catch_up(client, place, selected.get(b"UIDNEXT")) else None


def _thread_members(client: Any, batch: list[int]) -> dict[int, set[int]]:
    """Every message All Mail shows in each thread, by X-GM-MSGID."""
    uids = sorted(int(u) for u in client.search(_thread_criteria(batch)))
    members: dict[int, set[int]] = {}
    for start in range(0, len(uids), FETCH_CHUNK * 5):
        chunk = uids[start:start + FETCH_CHUNK * 5]
        fetched = fetch_tolerant(client, chunk, ["X-GM-THRID", "X-GM-MSGID"])
        for uid in chunk:
            data = fetched.get(uid) or {}
            thread, gm_id = data.get(b"X-GM-THRID"), data.get(b"X-GM-MSGID")
            if thread is None or gm_id is None:
                # A member that cannot be identified is not "no member".
                raise IMAPClientError(_INCOMPLETE_ANSWER)
            members.setdefault(int(thread), set()).add(int(gm_id))
    return members


def _judge_threads(
    batch: list[int],
    members: dict[int, set[int]],
    row_status: dict[int, str],
    expected: dict[int, set[int | None]],
    gmail_complete: bool,
    causes: dict[int, set[str]],
) -> dict[int, str]:
    """Each thread's verdict; ``causes`` is filled with what held one back.

    A thread is held back by a listed row that failed its own check, by a
    message that is not a checked row of the list at all (a reply of the
    owner's, mail outside the listed mailbox), or by both. The caller needs
    to know which: the first is fixed by the copy, the second by the list.
    """
    other = "thread_has_other_messages"
    verdicts: dict[int, str] = {}
    for thread in batch:
        for gm_id in sorted(members.get(thread, set())):
            status = row_status.get(gm_id)
            if status == _OK:
                continue
            if status == _NOT_REACHED or (status is None and not gmail_complete):
                # It may be a row there was no time for: unknown, not "no".
                verdicts.setdefault(thread, _NOT_REACHED)
            else:
                verdicts[thread] = other
                causes.setdefault(thread, set()).add(
                    _HELD_BY_STRANGER if status is None else _HELD_BY_ROW
                )
    for thread in batch:
        if not expected[thread] <= members.get(thread, set()):
            # All Mail did not show even the rows themselves, so it cannot
            # be showing the whole thread.
            verdicts[thread] = other
            causes.setdefault(thread, set()).add(_HELD_BY_STRANGER)
        else:
            verdicts.setdefault(thread, _OK)
    return verdicts


def _sample(row: Row) -> dict[str, Any]:
    return {"uid": row.uid, "message_id": row.message_id}


def _plain_token(name: str) -> str:
    """A part's type as a short plain word.

    The name comes from the message, so it is somebody else's text: only the
    characters a media type may hold are kept, and only so many of them.
    """
    kept = "".join(c for c in name if c.isascii() and (c.isalnum() or c in ".+-"))
    return kept[:PART_NAME_LIMIT]


def _shown_parts(parts: _Parts) -> list[list[Any]]:
    return [
        [_plain_token(leaf.kind), _plain_token(leaf.sub), leaf.size,
         _plain_token(leaf.encoding), _plain_token(leaf.charset)]
        for leaf in parts[:PART_LIMIT]
    ]


def _content_report(work: _Work) -> dict[str, Any]:
    """What reading the parts showed: how many rows needed it, which passed
    by it (and which of those under a wrong encoding label), and why any
    could not be judged."""
    def uids(lines: set[int]) -> list[int]:
        return sorted(row.uid for row in work.rows if row.line in lines)

    return {
        "content_checked": len(work.content_checked),
        "content_matched_uids": uids(work.content_matched),
        "content_matched_mislabelled_uids": uids(work.content_mislabelled),
        "body_unknown_why": {
            str(row.uid): work.why[row.line]
            for row in work.rows if row.line in work.why
        },
    }


def _report(work: _Work, label: str) -> tuple[dict[str, Any], list[Row]]:
    left_out: Counter[str] = Counter()
    samples: dict[str, list[dict[str, Any]]] = {}
    to_label: list[Row] = []
    labelled: Counter[str] = Counter()
    not_reached = 0

    uids: dict[str, list[int]] = {}
    held: dict[str, list[int]] = {_HELD_BY_ROW: [], _HELD_BY_STRANGER: []}
    bodies: list[dict[str, Any]] = []

    def note(reason: str, row: Row) -> None:
        bucket = samples.setdefault(reason, [])
        if len(bucket) < SAMPLE_LIMIT:
            bucket.append(_sample(row))
        uids.setdefault(reason, []).append(row.uid)
        for cause in work.held.get(row.line, ()):
            held[cause].append(row.uid)
        pair = work.bodies.get(row.line)
        if pair is not None and len(bodies) < BODY_DIFFERENCE_LIMIT:
            bodies.append({
                "uid": row.uid,
                "gmail_parts": _shown_parts(pair[0]),
                "copy_parts": _shown_parts(pair[1]),
                "gmail_part_count": len(pair[0]),
                "copy_part_count": len(pair[1]),
                **({"why": work.why[row.line]} if row.line in work.why else {}),
            })

    for row in work.rows:
        status = work.status.get(row.line, _NOT_REACHED)
        seen = work.seen.get(row.line)
        if seen is not None and seen.labelled:
            labelled["all"] += 1
            if status in _COPY_REASONS:
                labelled["copy"] += 1
                note("labelled_but_copy_missing", row)
            elif status == "thread_has_other_messages":
                labelled["thread"] += 1
                note("labelled_but_thread_has_other_messages", row)
            elif status == _NOT_REACHED:
                not_reached += 1
            continue
        if status == _OK:
            to_label.append(row)
        elif status == _NOT_REACHED:
            not_reached += 1
        else:
            left_out[status] += 1
            note(status, row)
    result: dict[str, Any] = {
        "rows": len(work.rows),
        "to_label": len(to_label),
        "already_labelled": labelled["all"],
        "labelled_but_copy_missing": labelled["copy"],
        "labelled_but_thread_has_other_messages": labelled["thread"],
        "left_out": {reason: left_out[reason] for reason in _REASONS},
        "samples": samples,
        "left_out_uids": {reason: sorted(found) for reason, found in uids.items()},
        "thread_held_back": {cause: sorted(found) for cause, found in held.items()},
        "body_differences": bodies,
        **_content_report(work),
        "rows_not_reached": not_reached,
        "threads_checked": work.threads_checked,
        "threads_remembered": work.threads_remembered,
        "label": label,
        "preview_id": None,
    }
    if work.gaps:
        shortfalls = [gap for gap in work.gaps if gap > 0]
        result["size_difference"] = {
            "pairs": len(work.gaps),
            "copy_smaller": len(shortfalls),
            "largest_shortfall_bytes": max(shortfalls, default=0),
            "median_bytes": int(statistics.median(work.gaps)),
        }
    return result, to_label


def preview(
    connector: _Connector,
    copies: Callable[[str], _Connector],
    store: LabelStore,
    *,
    account: str,
    source_mailbox: str,
    label: str,
    rows: list[Row],
    budget: float = TIME_BUDGET_SECONDS,
    clock: Callable[[], float] = time.monotonic,
    matches: ContentMemory | None = None,
    threads: ThreadMemory | None = None,
    thread_seconds: float = THREAD_SECONDS,
) -> dict[str, Any]:
    """Check every row against both servers. Changes nothing."""
    _reject_control_chars(source_mailbox, "source_mailbox")
    check_label(label, source_mailbox)
    if not rows:
        raise ValueError("the list has no rows")
    work = _Work(rows=list(rows))
    timer = _Budget(budget, clock)
    with _reading(connector) as client:
        _require_gmail(connector, client, label)
        all_mail = _require_all_mail(connector, client)
        validity = _uidvalidity(client.select_folder(source_mailbox, readonly=True))
        if validity is None:
            raise QueryMoveUnsupportedError(
                "the server did not report UIDVALIDITY for the mailbox; a "
                "preview cannot be bound to it safely"
            )
        _read_gmail(client, work, validity, label, timer.with_own(HEADER_SECONDS))
        _read_copies(
            connector, client, (source_mailbox, validity), copies, work, timer,
            matches if matches is not None else _MEMORY,
        )
        _check_threads(
            client, all_mail, work, timer,
            threads if threads is not None else _THREADS, _identity(connector),
            thread_seconds,
        )
    result, to_label = _report(work, label)
    if to_label:
        result["preview_id"] = store.put(LabelEntry(
            account=account,
            source_mailbox=source_mailbox,
            label=label,
            uidvalidity=validity,
            identity=_identity(connector),
            total=len(to_label),
            remaining=sorted(r.uid for r in to_label),
            rows={r.uid: r for r in to_label},
        ))
        result["expires_in_seconds"] = int(store.ttl)
        result["commit_time_budget_seconds"] = int(TIME_BUDGET_SECONDS)
    return result


_SPECIAL_FOLDER_FLAGS = frozenset({
    b"\\all", b"\\trash", b"\\junk", b"\\sent", b"\\drafts", b"\\flagged",
    b"\\important", b"\\archive", b"\\noselect",
})


def _require_gmail(connector: _Connector, client: Any, label: str) -> None:
    if not connector._has_capability(client, b"X-GM-EXT-1"):
        raise QueryMoveUnsupportedError(
            "adding a label works on Gmail accounts only: this server does "
            "not offer Gmail's label extension"
        )
    # Looked up in the server's own list, by name: asking "does it exist"
    # would treat the name as a pattern.
    wanted = label.strip().casefold()
    found = [flags for name, (flags, _d) in _folders(client).items()
             if name.casefold() == wanted]
    if not found:
        raise MailMailboxNotFoundError(
            f"label {label!r} does not exist in this account. Create it in "
            "Gmail first; this tool does not create labels."
        )
    if any(flags & _SPECIAL_FOLDER_FLAGS for flags in found):
        raise ValueError(
            f"label {label!r} is one of Gmail's own folders; this tool only "
            "adds an ordinary label of your own"
        )


# ------------------------------------------------------------------- commit


@dataclass
class _Progress:
    labelled: list[int] = field(default_factory=list)
    missing: int = 0
    not_labelled: int = 0
    error: str | None = None
    timed_out: bool = False


def _label_chunks(
    client: Any, entry: LabelEntry, time_budget: float, clock: Callable[[], float],
    progress: _Progress,
) -> None:
    started = clock()
    while entry.remaining:
        if (progress.labelled or progress.missing) and clock() - started >= time_budget:
            return
        chunk = entry.remaining[:STORE_CHUNK]
        # Silent, then read back: the plain form can raise on the server's
        # answer after the label is already on.
        client.add_gmail_labels(chunk, [entry.label], silent=True)
        shown = fetch_tolerant(client, chunk, ["X-GM-LABELS"])
        labelled = [u for u in chunk if u in shown and _has_label(shown[u], entry.label)]
        gone = [u for u in chunk if u not in shown]
        refused = len(chunk) - len(labelled) - len(gone)
        progress.labelled.extend(labelled)
        progress.missing += len(gone)
        done = set(labelled) | set(gone)
        entry.remaining = [u for u in entry.remaining if u not in done]
        if refused:
            progress.not_labelled += refused
            progress.error = (
                f"the server did not show the label on {refused} message(s) "
                "after it was added"
            )
            return


def _write_receipt(path: Path, entry: LabelEntry, uids: list[int]) -> None:
    record = {
        "labelled_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "account": entry.account,
        "source_mailbox": entry.source_mailbox,
        "label": entry.label,
        "uidvalidity": entry.uidvalidity,
        "messages": [
            {
                "uid": uid,
                "message_id": entry.rows[uid].message_id,
                "copy_account": entry.rows[uid].copy_account,
                "copy_mailbox": entry.rows[uid].copy_mailbox,
                "copy_uid": entry.rows[uid].copy_uid,
            }
            for uid in sorted(uids)
        ],
    }
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    descriptor = os.open(
        path, os.O_CREAT | os.O_WRONLY | os.O_APPEND | os.O_NOFOLLOW | os.O_CLOEXEC,
        0o600,
    )
    with os.fdopen(descriptor, "a", encoding="utf-8") as handle:
        os.fchmod(handle.fileno(), 0o600)  # it names accounts and messages
        handle.write(json.dumps(record, ensure_ascii=True) + "\n")


def commit(
    connector: _Connector,
    store: LabelStore,
    *,
    preview_id: str,
    max_count: int,
    receipts_path: Path | None = None,
    time_budget: float = TIME_BUDGET_SECONDS,
    clock: Callable[[], float] = time.monotonic,
) -> dict[str, Any]:
    """Add the label to the next slice of a previewed set. Repeat until
    ``complete``."""
    entry = store.get(preview_id)
    if not entry.lock.acquire(blocking=False):
        raise CommitInProgressError(
            "another commit call is still working on this preview; wait for "
            "it to finish, then call again"
        )
    progress = _Progress()
    try:
        if entry.total > max_count:
            raise PreviewTooLargeError(
                f"the preview holds {entry.total} messages, above max_count="
                f"{max_count}; nothing was labelled"
            )
        if _identity(connector) != entry.identity:
            store.discard(preview_id)
            raise SelectionStaleError(
                "the account now resolves to a different server or login "
                "than the one previewed; nothing was labelled. Preview again."
            )
        check_label(entry.label, entry.source_mailbox)
        _run_commit(connector, store, preview_id, entry, time_budget, clock, progress)
        receipt_error = None
        if progress.labelled and receipts_path is not None:
            try:
                _write_receipt(receipts_path, entry, progress.labelled)
            except OSError as exc:
                receipt_error = exc.strerror or str(exc)
    finally:
        entry.lock.release()

    result: dict[str, Any] = {
        "total": entry.total,
        "labelled": len(progress.labelled),
        "missing": progress.missing,
        "not_labelled": progress.not_labelled,
        "remaining": len(entry.remaining),
        "label": entry.label,
    }
    if receipt_error:
        result["receipt_error"] = receipt_error
    if progress.error is not None:
        result["outcome"] = "failed"
        result["error"] = progress.error
        if progress.timed_out:
            result["server_slow"] = True
            result["retry_after_seconds"] = RETRY_AFTER_SECONDS
        store.touch(preview_id)
    elif entry.remaining:
        result["outcome"] = "more"
        store.touch(preview_id)
    else:
        result["outcome"] = "complete"
        store.discard(preview_id)
    return result


def _run_commit(
    connector: _Connector,
    store: LabelStore,
    preview_id: str,
    entry: LabelEntry,
    time_budget: float,
    clock: Callable[[], float],
    progress: _Progress,
) -> None:
    """One session of labelling. Protocol and network failures are reported
    in the result, with the unfinished chunk left for the next call."""
    try:
        with _reading(connector) as client:
            _require_gmail(connector, client, entry.label)
            selected = client.select_folder(entry.source_mailbox, readonly=False)
            if _uidvalidity(selected) != entry.uidvalidity:
                store.discard(preview_id)
                raise SelectionStaleError(
                    "the mailbox was rebuilt since the preview (UIDVALIDITY "
                    "changed); nothing was labelled. Preview again."
                )
            _label_chunks(client, entry, time_budget, clock, progress)
    except (
        SelectionStaleError, QueryMoveUnsupportedError, MailMailboxNotFoundError,
        ValueError,
    ):
        raise  # all raised before anything is stored
    except Exception as exc:  # noqa: BLE001 - reported to the caller
        with contextlib.suppress(Exception):
            progress.error = str(exc) or type(exc).__name__
        progress.timed_out = _is_timeout(exc)
