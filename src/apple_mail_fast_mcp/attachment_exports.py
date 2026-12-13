"""Export the attachments of many messages chosen by a query.

Fork-local. ``save_attachments`` takes one message per call, which makes a
job of thousands of messages impractical. Here the server selects with an
IMAP SEARCH, shows what it found, holds that exact UID list, and a later
commit downloads those messages a bounded slice at a time and writes their
attachments under names built from a template.

What matters most, in order:

* **Mail is only ever read.** The mailbox is opened read-only and bodies are
  fetched with ``BODY.PEEK[]``, so not even the read flag changes. There is
  no flag, copy, move or expunge call in this module.
* **A file can only land inside the directory that was asked for.** Every
  path component is cleaned on its own, folders are created one level at a
  time and never through a symlink, and the resolved parent is checked.
* **Nothing is dropped quietly.** A message whose subject does not fit the
  pattern is recorded and not guessed at. A file already at the target with
  different content is a reported ``name_collision``, never a silent skip.
* **A call is bounded by elapsed time** and reports ``more``, like the query
  move, because a client that gives up on a slow call may kill this process.

The files on disk are the state. The manifest CSV in the save directory is a
record of which message produced which file; a rerun uses it only to avoid
downloading a message again, and only when the files it names are still
there at the recorded size.

IMAP only. There is no AppleScript fallback.
"""

from __future__ import annotations

import contextlib
import csv
import fcntl
import hashlib
import importlib
import logging
import os
import re
import secrets
import shutil
import string
import tempfile
import threading
import time
from collections import Counter
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Protocol

from imapclient.exceptions import IMAPClientAbortError

from . import date_windows
from .draft_builder import extract_attachment_payloads
from .exceptions import MailError, MailMessageUnreadableError
from .imap_connector import (
    _decode,
    _decode_mime_header,
    _format_address_list,
    _format_sender,
    _reject_control_chars,
    _search_charset,
    _strip_brackets,
)
from .imap_fetch import FetchIssue, fetch_tolerant
from .query_moves import (
    CommitInProgressError,
    PreviewNotFoundError,
    PreviewTooLargeError,
    SelectionStaleError,
    Selector,
    _identity,
    _is_timeout,
    _socket_timeout,
    _uidvalidity,
    build_criteria,
)
from .utils import extract_address, rank_senders, sanitize_output_filename


def _pattern_tree(pattern: str) -> Any:
    """The parsed form of a pattern, from the standard library's own parser.

    The parser moved in Python 3.11 (``re._parser``, formerly ``sre_parse``),
    so it is looked up by name.
    """
    try:
        module = importlib.import_module("re._parser")
    except ImportError:  # pragma: no cover - Python 3.10
        module = importlib.import_module("sre_parse")
    return module.parse(pattern)


logger = logging.getLogger(__name__)

EXPORT_CEILING = 2000
"""Most messages one preview will hold. Lower than the move ceiling because
the only live timing is about 11 s to read 2,486 envelopes on iCloud."""

PREVIEW_TTL_SECONDS = 900.0
PREVIEW_BUDGET_SECONDS = 20.0
TIME_BUDGET_SECONDS = 20.0
"""A commit call starts no new batch after this long. Sized well under the
roughly 60 s after which a client was seen to restart the server."""

FETCH_CHUNK = 100
"""UIDs per metadata fetch in the preview."""

MAX_BATCH = 10
"""Most messages per body fetch."""

BATCH_BYTES = 8 * 1024 * 1024
"""Most message bytes per body fetch, by the sizes read at preview."""

SLOW_BATCH_SECONDS = 8.0
"""A batch slower than this halves the next one."""

FAST_BATCH_SECONDS = 3.0
"""A batch faster than this lets the next one grow back."""

RETRY_AFTER_SECONDS = 60

SENDER_LIMIT = 20
SAMPLE_LIMIT = 5
SUBJECT_LIMIT = 300
"""Subjects are cut to this before the caller's pattern is applied."""

PATTERN_LIMIT = 200
TEMPLATE_LIMIT = 300
SUFFIX_LIMIT = 1000

MANIFEST_NAME = "export_manifest.csv"
LOCK_NAME = ".export_manifest.lock"
MANIFEST_FIELDS = (
    "exported_at", "account", "mailbox", "uidvalidity", "uid", "message_id",
    "subject", "date_received", "sender", "to", "cc", "attachment_index",
    "attachment_name", "saved_path", "size", "sha256", "status", "note",
    "export_key", "date_sent",
)
_PREVIOUS_FIELDS = MANIFEST_FIELDS[:-1]
"""The header before ``date_sent`` was added. A manifest that has it is read
as it is, and brought up to the current header before anything is appended:
its rows are simply one cell short, which reads as an empty ``date_sent``."""

_FORMULA_LEADS = ("=", "+", "-", "@", "\t", "\r")
"""A spreadsheet runs a cell that begins with one of these as a formula."""

# Statuses that mean a message still has something left to do.
_UNFINISHED_STATUSES = frozenset({"error", "name_collision"})

BULK_MESSAGE_BYTES = 16 * 1024 * 1024
"""Largest message a bulk export downloads. One fetch cannot be interrupted,
and at a few megabits a second anything larger risks outlasting the client.
Larger messages are recorded ``too_large``; use ``save_attachments`` for them."""

MAX_ATTACHMENTS_PER_MESSAGE = 200
"""Most attachments exported from one message."""

PATTERN_COST_LIMIT = 100_000
"""Most ways ``subject_pattern`` may be able to match one subject, by a
worst-case estimate. See ``_pattern_cost``."""

PATTERN_DEPTH_LIMIT = 4
"""Deepest nesting of groups, choices and repeats in ``subject_pattern``."""

FETCH_FAILURE_LIMIT = 3
"""A message whose own fetch has failed this many times is recorded as an
error and passed over, so it cannot hold up everything behind it."""

CLASSIFY_AHEAD = 50
"""How many upcoming messages are asked about (structure and size) at once."""

LISTING_CHUNK = 500
"""Manifest rows written per step of a manifest-only commit."""

SOLO_MESSAGE_BYTES = 4 * 1024 * 1024
"""A message above this is fetched on its own, as the first work of a call,
so the time it takes is not added to a call that is already part-way."""

IF_EXISTS = ("skip", "suffix", "overwrite")

# Statuses that mean "this message's file is on disk".
_FILE_STATUSES = frozenset({"saved", "identical_existing", "renamed", "overwritten"})

_TEXT_TOKENS = frozenset({"name", "stem", "ext", "subject", "sender", "index", "uid"})
_NAME_TOKENS = frozenset({"name", "stem", "ext", "index"})
_DATE_TOKENS = frozenset({"received", "sent", "subject_date"})
_DATE_DIRECTIVES = frozenset("YymdbBHMSjaA")
_DATE_LITERALS = frozenset(" .-_")
_PARSE_DIRECTIVES = frozenset("YymdbBj")
_DEFAULT_DATE_SPEC = "%Y-%m-%d"


class ExportError(MailError):
    """Base for export failures."""


class _Connector(Protocol):
    def _session(self) -> Any: ...


# --------------------------------------------------------------- templates


@dataclass(frozen=True)
class _Template:
    """A parsed template: literal text and token pieces, in order."""

    pieces: tuple[tuple[str, str | None, str], ...]  # literal, token, date spec

    @property
    def tokens(self) -> frozenset[str]:
        return frozenset(token for _, token, _ in self.pieces if token)


@dataclass(frozen=True)
class Naming:
    """How each exported file is named and filed."""

    filename: _Template
    subfolders: tuple[_Template, ...]
    pattern: re.Pattern[str] | None
    date_format: str | None
    source: tuple[str, ...] = ()  # the options as given, for ``export_key``

    @property
    def tokens(self) -> frozenset[str]:
        used = set(self.filename.tokens)
        for part in self.subfolders:
            used |= part.tokens
        return frozenset(used)


def _check_date_spec(spec: str, what: str, allowed: frozenset[str]) -> None:
    position = 0
    while position < len(spec):
        char = spec[position]
        if char == "%":
            directive = spec[position + 1:position + 2]
            if directive not in allowed:
                raise ValueError(
                    f"{what}: %{directive or ''} is not allowed; use only "
                    f"{', '.join('%' + d for d in sorted(allowed))}"
                )
            position += 2
            continue
        if char not in _DATE_LITERALS and not char.isdigit():
            raise ValueError(
                f"{what}: {char!r} is not allowed in a date format; between "
                f"the % parts use only space, dot, dash and underscore"
            )
        position += 1


def _parse_template(text: str, what: str, groups: frozenset[str]) -> _Template:
    if not text or not text.strip():
        raise ValueError(f"{what} must not be empty")
    if len(text) > TEMPLATE_LIMIT:
        raise ValueError(f"{what} is longer than {TEMPLATE_LIMIT} characters")
    _reject_control_chars(text, what)
    pieces: list[tuple[str, str | None, str]] = []
    try:
        parsed = list(string.Formatter().parse(text))
    except ValueError as exc:
        raise ValueError(f"{what}: {exc}") from exc
    for literal, token, spec, conversion in parsed:
        if token is None:
            pieces.append((literal, None, ""))
            continue
        if conversion:
            raise ValueError(f"{what}: conversions such as !{conversion} are not allowed")
        if not token.isidentifier():
            # Rejects "", "0", "name.attr" and "name[0]" alike.
            raise ValueError(f"{what}: {{{token}}} is not a token")
        spec = spec or ""
        if token in _DATE_TOKENS:
            _check_date_spec(spec, f"{what} {{{token}}}", _DATE_DIRECTIVES)
        elif token in _TEXT_TOKENS or token in groups:
            if spec:
                raise ValueError(
                    f"{what}: {{{token}}} takes no format; only date tokens do"
                )
        else:
            raise ValueError(
                f"{what}: unknown token {{{token}}}. Tokens are "
                f"{', '.join(sorted(_TEXT_TOKENS | _DATE_TOKENS))}, plus the "
                f"named groups of subject_pattern"
            )
        pieces.append((literal, token, spec))
    return _Template(tuple(pieces))


def _has_repeat(items: Any) -> bool:
    return any(_repeats(op, value) for op, value in items)


def _repeats(op: Any, value: Any) -> bool:
    name = str(op)
    if name in ("MAX_REPEAT", "MIN_REPEAT", "POSSESSIVE_REPEAT"):
        return True
    if name == "SUBPATTERN":
        return _has_repeat(value[3])
    if name == "BRANCH":
        return any(_has_repeat(branch) for branch in value[1])
    return False


_PLAIN_NODES = frozenset({"LITERAL", "NOT_LITERAL", "ANY", "IN", "AT"})
_NODE_NAMES = {
    "ASSERT": "lookahead and lookbehind",
    "ASSERT_NOT": "lookahead and lookbehind",
    "GROUPREF": "a backreference",
    "GROUPREF_EXISTS": "a conditional group",
    "ATOMIC_GROUP": "an atomic group",
    "POSSESSIVE_REPEAT": "a possessive repeat",
}


def _pattern_cost(items: Any, depth: int = 0) -> int:
    """A worst-case count of the ways a pattern can match one subject.

    Python's ``re`` backtracks and has no timeout, so a pattern is accepted
    only if this bound is small. Only plain constructs are allowed (text,
    character classes, anchors, groups, choices, repeats); anything else is
    refused by name. A repeat may not contain another repeat or a choice.
    Each variable repeat multiplies the bound by the number of lengths it
    can take (an open-ended one by the length a subject is cut to), and
    each choice by its number of alternatives. So ``.+?`` is fine, two
    open-ended repeats are fine, and ``a*a*a*`` or a row of optional groups
    is refused. The pattern is applied from the start of the subject, which
    is what keeps this bound from being multiplied again by every position.
    """
    if depth > PATTERN_DEPTH_LIMIT:
        # The bound below counts ways to match, not the work each one takes;
        # deeply nested groups make every step expensive.
        raise ValueError(
            f"subject_pattern: groups are nested more than {PATTERN_DEPTH_LIMIT} deep"
        )
    cost = 1
    for op, value in items:
        name = str(op)
        if name in ("MAX_REPEAT", "MIN_REPEAT"):
            low, high, inner = value
            if _has_repeat(inner) or any(str(o) == "BRANCH" for o, _ in _flat(inner)):
                raise ValueError(
                    "subject_pattern: a repeat inside a repeat (or a choice "
                    "inside a repeat) is not allowed; it can take far too long"
                )
            _pattern_cost(inner, depth + 1)  # still checks what it contains
            if low != high:
                cost *= max(1, min(int(high), SUBJECT_LIMIT) - int(low) + 1)
        elif name == "SUBPATTERN":
            cost *= _pattern_cost(value[3], depth + 1)
        elif name == "BRANCH":
            cost *= max(
                1, sum(_pattern_cost(branch, depth + 1) for branch in value[1])
            )
        elif name not in _PLAIN_NODES:
            what = _NODE_NAMES.get(name, name.lower().replace("_", " "))
            raise ValueError(f"subject_pattern: {what} is not allowed")
        if cost > PATTERN_COST_LIMIT:
            raise ValueError(
                "subject_pattern could take far too long on an awkward "
                "subject: use fewer open-ended repeats (such as .* or +), "
                "optional parts and choices. One or two are fine."
            )
    return cost


def _flat(items: Any) -> Iterator[tuple[Any, Any]]:
    for op, value in items:
        yield op, value
        if str(op) == "SUBPATTERN":
            yield from _flat(value[3])


def _compile_pattern(pattern: str) -> re.Pattern[str]:
    if not pattern.strip():
        raise ValueError("subject_pattern must not be blank; omit it instead")
    if len(pattern) > PATTERN_LIMIT:
        raise ValueError(f"subject_pattern is longer than {PATTERN_LIMIT} characters")
    try:
        compiled = re.compile(pattern)
        _pattern_cost(_pattern_tree(pattern))
    except re.error as exc:
        raise ValueError(f"subject_pattern is not a valid pattern: {exc}") from exc
    clash = (set(compiled.groupindex) & (_TEXT_TOKENS | _DATE_TOKENS)) - {"date"}
    if clash:
        raise ValueError(
            f"subject_pattern: group name {sorted(clash)[0]!r} is a built-in "
            f"token; choose another name"
        )
    return compiled


def build_naming(
    filename_template: str = "{name}",
    subfolder_template: str | None = None,
    subject_pattern: str | None = None,
    subject_date_format: str | None = None,
) -> Naming:
    """Validate the naming options. Raises ValueError with what to fix."""
    pattern = _compile_pattern(subject_pattern) if subject_pattern is not None else None
    groups = frozenset(pattern.groupindex) - {"date"} if pattern else frozenset()

    if "/" in filename_template or "\\" in filename_template:
        raise ValueError(
            "filename_template is a file name, not a path; put folders in "
            "subfolder_template"
        )
    filename = _parse_template(filename_template, "filename_template", groups)
    subfolders: list[_Template] = []
    if subfolder_template is not None:
        for part in subfolder_template.split("/"):
            if part.strip() in ("", ".", ".."):
                raise ValueError(
                    "subfolder_template must be a relative path of plain "
                    "folder names: no leading slash, no empty part, no . or .."
                )
            subfolders.append(_parse_template(part, "subfolder_template", groups))
    naming = Naming(
        filename, tuple(subfolders), pattern, subject_date_format,
        source=(
            filename_template, subfolder_template or "",
            subject_pattern or "", subject_date_format or "",
        ),
    )

    if "subject_date" in naming.tokens:
        if pattern is None or "date" not in pattern.groupindex:
            raise ValueError(
                "{subject_date} needs subject_pattern to have a group named "
                "date, for example (?P<date>\\d{2}[A-Za-z]{3}\\d{2})"
            )
        if not subject_date_format:
            raise ValueError(
                "{subject_date} needs subject_date_format, the layout of the "
                "date in the subject, for example %d%b%y for 04May26"
            )
    if subject_date_format is not None:
        if not subject_date_format.strip() or len(subject_date_format) > 40:
            raise ValueError("subject_date_format must be 1 to 40 characters")
        _check_date_spec(subject_date_format, "subject_date_format", _PARSE_DIRECTIVES)
    return naming


def _clean_value(value: str) -> str:
    """Keep a value from mail to a single path component's worth of text."""
    return "".join(
        "_" if ch in "/\\" or ord(ch) < 32 or 127 <= ord(ch) < 160 else ch
        for ch in value
    )


def message_values(
    *,
    subject: str,
    sender: str,
    received: datetime | None,
    sent: datetime | None,
    uid: int,
    naming: Naming,
) -> dict[str, Any] | None:
    """Token values for one message, or None if it does not fit the pattern.

    None is "do not export this one": a subject the caller's pattern does
    not match, a date in it that does not parse, or a date token the message
    has no value for. Nothing is guessed in its place.
    """
    subject = subject[:SUBJECT_LIMIT]
    values: dict[str, Any] = {
        "subject": subject,
        "sender": sender,
        "uid": str(uid),
        "received": received,
        "sent": sent,
    }
    if naming.pattern is not None:
        # From the start of the subject, not anywhere in it: see _pattern_cost.
        match = naming.pattern.match(subject)
        if match is None:
            return None
        used = naming.tokens
        for group, text in match.groupdict().items():
            needed = group in used or (group == "date" and "subject_date" in used)
            if text is None or not text.strip():
                # A group the names depend on gave nothing: no export. One
                # the templates never use (an optional group, the other side
                # of a choice) is simply ignored.
                if needed:
                    return None
                continue
            if group == "date":
                if naming.date_format:
                    try:
                        values["subject_date"] = datetime.strptime(
                            text, naming.date_format
                        )
                    except ValueError:
                        return None
            else:
                values[group] = text.strip()
    for token in naming.tokens & _DATE_TOKENS:
        if not isinstance(values.get(token), datetime):
            return None
    return values


def _render(template: _Template, values: dict[str, Any]) -> str:
    out: list[str] = []
    for literal, token, spec in template.pieces:
        out.append(literal)
        if token is None:
            continue
        value = values[token]
        if isinstance(value, datetime):
            out.append(value.strftime(spec or _DEFAULT_DATE_SPEC))
        else:
            out.append(_clean_value(str(value)))
    return "".join(out)


def render_path(
    naming: Naming, values: dict[str, Any], *, name: str, index: int
) -> tuple[tuple[str, ...], str]:
    """Folder names and file name for one attachment, each already safe."""
    stem, dot, ext = name.rpartition(".")
    if not dot or not stem:
        stem, ext = name, ""
    full = {
        **values,
        "name": name,
        "stem": stem,
        "ext": f".{ext}" if ext else "",
        "index": str(index),
    }
    folders = tuple(
        sanitize_output_filename(_render(part, full)) for part in naming.subfolders
    )
    return folders, sanitize_output_filename(_render(naming.filename, full))


# ------------------------------------------------------------------- store


@dataclass
class ExportEntry:
    account: str
    mailbox: str
    uidvalidity: int | None
    identity: tuple[str | None, str | None]
    total: int
    remaining: list[int]
    sizes: dict[int, int]
    save_directory: Path
    naming: Naming
    attachment_name_contains: str | None
    if_exists: str
    # Matches whose subject does not fit the pattern, with the fields for
    # their manifest row. They are recorded without downloading the message.
    unmatched: dict[int, dict[str, Any]] = field(default_factory=dict)
    fetch_failures: dict[int, int] = field(default_factory=dict)
    # List the messages in the manifest and save nothing.
    manifest_only: bool = False
    # What the preview read of each message (subject, sender, dates, ...).
    fields: dict[int, dict[str, Any]] = field(default_factory=dict)
    # Messages the server says have no attachments at all, and those asked.
    no_attachments: set[int] = field(default_factory=set)
    classified: set[int] = field(default_factory=set)
    expires_at: float = 0.0
    batch_size: int = MAX_BATCH
    lock: threading.Lock = field(default_factory=threading.Lock, repr=False, compare=False)

    @property
    def export_key(self) -> str:
        return export_key(
            self.naming, self.attachment_name_contains, self.manifest_only
        )


def export_key(
    naming: Naming, attachment_name_contains: str | None, manifest_only: bool = False
) -> str:
    """A short fingerprint of the naming and filter settings.

    Written on every manifest row. A rerun only trusts rows made with the
    same settings, so changing a template exports everything again instead
    of skipping it.
    """
    wanted = (attachment_name_contains or "").strip().casefold()
    parts = [*naming.source, wanted]
    if manifest_only:
        parts.append("manifest-only")
    return hashlib.sha256("\x1f".join(parts).encode("utf-8")).hexdigest()[:12]


class ExportStore:
    """Previewed UID sets, in memory until used or expired.

    A server restart drops them, which is the safe direction: the caller
    previews again, and the manifest lets that preview leave out what is
    already on disk.
    """

    def __init__(
        self,
        ttl: float = PREVIEW_TTL_SECONDS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._ttl = ttl
        self._clock = clock
        self._entries: dict[str, ExportEntry] = {}
        self._lock = threading.Lock()

    @property
    def ttl(self) -> float:
        return self._ttl

    def _prune(self) -> None:
        now = self._clock()
        for key in [k for k, e in self._entries.items() if e.expires_at <= now]:
            del self._entries[key]

    def put(self, entry: ExportEntry) -> str:
        preview_id = secrets.token_urlsafe(16)
        with self._lock:
            self._prune()
            entry.expires_at = self._clock() + self._ttl
            self._entries[preview_id] = entry
        return preview_id

    def get(self, preview_id: str) -> ExportEntry:
        with self._lock:
            self._prune()
            entry = self._entries.get(preview_id)
        if entry is None:
            raise PreviewNotFoundError(
                "preview not found: it is unknown, already completed, or "
                "older than the preview lifetime. Run the preview again."
            )
        return entry

    def touch(self, preview_id: str) -> None:
        """A long export is many calls; each one renews the lifetime."""
        with self._lock:
            entry = self._entries.get(preview_id)
            if entry is not None:
                entry.expires_at = self._clock() + self._ttl

    def discard(self, preview_id: str) -> None:
        with self._lock:
            self._entries.pop(preview_id, None)


# ---------------------------------------------------------------- manifest


def _csv_cell(value: Any) -> str:
    """Text for one cell, made inert for a spreadsheet.

    Subjects and names come from mail. A cell that begins with one of these
    characters is run as a formula when the file is opened.
    """
    text = "" if value is None else str(value)
    # A value that itself begins with a quote is quoted too, so reading the
    # cell back is never ambiguous.
    if text[:1] in _FORMULA_LEADS or text[:1] == "'":
        return "'" + text
    return text


def _stamp() -> str:
    """When a row was written, to the microsecond.

    All rows of one message from one run share a stamp, and a later run of
    the same message has a later one: that is how a rerun tells the most
    recent attempt from older ones, even seconds apart.
    """
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def _csv_uncell(text: str | None) -> str:
    """Undo ``_csv_cell`` when the manifest is read back."""
    text = text or ""
    if text[:1] == "'" and (text[1:2] in _FORMULA_LEADS or text[1:2] == "'"):
        return text[1:]
    return text


class ExportDirectoryError(ExportError):
    """The save directory cannot be written to."""


def _open_inside(directory: Path, name: str, flags: int) -> int:
    """Open one of this module's own files in ``directory``, never a symlink.

    A link planted at the manifest's or the lock's name would otherwise have
    its target written to.
    """
    try:
        return os.open(directory / name, flags | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    except OSError as exc:
        raise ExportDirectoryError(
            f"cannot write {name} in the save directory: {exc.strerror or exc}"
        ) from exc


def _lock_directory() -> Path:
    """Where export locks live: the app's own data directory, resolved now.

    Not the save directory: a lock file left there was clutter in the
    user's folder after every export.
    """
    home = os.environ.get("APPLE_MAIL_MCP_HOME")
    root = Path(home) if home else Path.home() / ".apple_mail_mcp"
    return root / "export_locks"


@contextlib.contextmanager
def _directory_lock(directory: Path) -> Iterator[None]:
    """One export at a time per save directory, across processes."""
    locks = _lock_directory()
    try:
        # Named for the folder itself (device and inode), not its path: one
        # folder can be spelled several ways, in different letter case for
        # a start, and each spelling must take the same lock.
        info = os.stat(directory)
        name = f"{info.st_dev}-{info.st_ino}.lock"
        locks.mkdir(parents=True, exist_ok=True)
        descriptor = os.open(
            locks / name,
            os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600,
        )
    except OSError as exc:
        raise ExportDirectoryError(
            f"cannot create the export lock: {exc.strerror or exc}"
        ) from exc
    try:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise CommitInProgressError(
                "another export into this directory is still running; wait "
                "for it to finish, then call again"
            ) from None
        try:
            yield
        finally:
            fcntl.flock(descriptor, fcntl.LOCK_UN)
    finally:
        os.close(descriptor)


def _append_manifest(directory: Path, rows: list[dict[str, Any]]) -> None:
    """Append rows. Raises ExportDirectoryError if they cannot be written."""
    if not rows:
        return
    descriptor = _open_inside(
        directory, MANIFEST_NAME, os.O_CREAT | os.O_RDWR | os.O_APPEND
    )
    try:
        with os.fdopen(descriptor, "r+", newline="", encoding="utf-8",
                       errors="backslashreplace") as handle:
            size = handle.seek(0, os.SEEK_END)
            if size:
                handle.seek(0)
                header = next(csv.reader([handle.readline()]), [])
                if tuple(header) != MANIFEST_FIELDS:
                    raise ExportDirectoryError(
                        f"{MANIFEST_NAME} in the save directory is not a "
                        f"manifest this tool wrote; move it aside and try again"
                    )
                # A row cut short by a crash must not run into the next one.
                handle.seek(size - 1)
                if handle.read(1) not in ("\n", "\r"):
                    handle.write("\r\n")
            writer = csv.DictWriter(handle, fieldnames=MANIFEST_FIELDS)
            if not size:
                writer.writeheader()
            for row in rows:
                writer.writerow(
                    {key: _csv_cell(row.get(key, "")) for key in MANIFEST_FIELDS}
                )
            handle.flush()
            os.fsync(handle.fileno())
    except OSError as exc:
        raise ExportDirectoryError(
            f"could not write the manifest: {exc.strerror or exc}"
        ) from exc


def _latest_rows(
    path: Path, export_key: str
) -> dict[tuple[str, str], tuple[str, list[dict[str, str]]]] | None:
    """Each message's most recent rows for these settings; None if not ours."""
    latest: dict[tuple[str, str], tuple[str, list[dict[str, str]]]] = {}
    with path.open(newline="", encoding="utf-8") as handle:
        reader = csv.DictReader(handle)
        if tuple(reader.fieldnames or ()) not in (MANIFEST_FIELDS, _PREVIOUS_FIELDS):
            return None
        for row in reader:
            message_id = _csv_uncell(row.get("message_id")).strip()
            if not message_id or row.get("export_key") != export_key:
                continue
            # Message-IDs are chosen by the sender, so one alone could be
            # used to make another message look done. The received time is
            # set by the server and survives a move between mailboxes.
            key = (message_id, (row.get("date_received") or "").strip())
            stamp = row.get("exported_at") or ""
            known = latest.get(key)
            if known is None or stamp > known[0]:
                latest[key] = (stamp, [row])
            elif stamp == known[0]:
                known[1].append(row)
    return latest


def _exported_message_ids(
    directory: Path, export_key: str
) -> tuple[set[tuple[str, str]], bool]:
    """Messages that an earlier run with the same settings finished.

    Returns (keys, unreadable), each key a (Message-ID, received time) pair.
    The manifest is evidence, not the authority: the files are. A message
    counts as done only if, in its most recent rows written with these same
    naming and filter settings,

    * at least one file was saved,
    * every such file is inside ``directory`` and still there at the
      recorded size, and
    * nothing was left undone (no ``error`` or ``name_collision`` row).

    So a message one of whose attachments failed is tried again, and so is
    every message when the templates or the attachment filter change.
    """
    path = directory / MANIFEST_NAME
    if path.is_symlink() or not path.exists():
        return set(), False
    try:
        latest = _latest_rows(path, export_key)
    except (OSError, UnicodeDecodeError, csv.Error):
        return set(), True
    if latest is None:
        return set(), True  # not a manifest this module wrote
    root = directory.resolve()
    done: set[tuple[str, str]] = set()
    for done_key, (_, rows) in latest.items():
        statuses = {r.get("status") for r in rows}
        files = [r for r in rows if r.get("status") in _FILE_STATUSES]
        if (
            files
            and not statuses & _UNFINISHED_STATUSES
            and all(_file_still_there(root, r) for r in files)
        ):
            done.add(done_key)
    return done, False


def _file_still_there(root: Path, row: dict[str, str]) -> bool:
    relative = _csv_uncell(row.get("saved_path"))
    try:
        size = int(row.get("size") or "")
        target = root / relative
        if target.is_symlink() or not target.resolve().is_relative_to(root):
            return False
        return target.is_file() and target.stat().st_size == size
    except (OSError, ValueError):
        return False


# ----------------------------------------------------------------- preview


def _check_directory(save_directory: Path) -> Path:
    if not save_directory.is_dir():
        raise ValueError(
            f"save_directory does not exist or is not a directory: {save_directory}"
        )
    if not os.access(save_directory, os.W_OK | os.X_OK):
        raise ValueError(f"save_directory is not writable: {save_directory}")
    return save_directory.resolve()


@contextlib.contextmanager
def _reading(connector: _Connector) -> Iterator[Any]:
    """A session for this module: short read timeout, times as the server
    sent them. An error inside leaves the session as an error, so a broken
    connection is dropped rather than reused."""
    with (
        connector._session() as client,
        _socket_timeout(client),
        date_windows.server_times(client),
    ):
        yield client


def _envelope_fields(data: dict[bytes, Any]) -> dict[str, Any]:
    envelope = data.get(b"ENVELOPE")
    received = data.get(b"INTERNALDATE")
    sent = getattr(envelope, "date", None)
    sender = _format_sender(envelope) if envelope is not None else ""
    return {
        "subject": _text(_decode_mime_header(getattr(envelope, "subject", None))),
        "sender": _text(extract_address(sender) or sender),
        "to": _text(_format_address_list(getattr(envelope, "to", None))),
        "cc": _text(_format_address_list(getattr(envelope, "cc", None))),
        # Two views of the received time. ``received_at`` is as the server
        # sent it (with its zone, when read inside ``server_times``): it is
        # what the date filters compare, so reported dates and the manifest
        # use it. ``received`` is this machine's local clock time, for file
        # names, which are for the person reading them.
        "received_at": received if isinstance(received, datetime) else None,
        "received": date_windows.local_naive(received),
        "sent": date_windows.local_naive(sent),
        # The message's own Date header, as it was written: for the manifest.
        "sent_at": sent if isinstance(sent, datetime) else None,
        "message_id": _text(
            _strip_brackets(_decode(getattr(envelope, "message_id", None)))
        ),
    }


def _text(value: str) -> str:
    """Text from mail, made safe to encode.

    A header can decode to a lone surrogate, which cannot be written to a
    file name or the manifest; it becomes a replacement character. Control
    characters become spaces: a NUL in a subject would otherwise make the
    manifest unreadable for every later run.
    """
    cleaned = value.encode("utf-8", "replace").decode("utf-8")
    return "".join(
        " " if ord(ch) < 32 or 127 <= ord(ch) < 160 else ch for ch in cleaned
    )


class _WindowsInterrupted(OSError):  # an OSError so the pool drops the connection
    def __init__(self, result: dict[str, Any]) -> None:
        super().__init__("connection lost while reading received dates")
        self.result = result


def preview(
    connector: _Connector,
    store: ExportStore,
    *,
    account: str,
    mailbox: str,
    save_directory: Path,
    selector: Selector,
    naming: Naming,
    attachment_name_contains: str | None = None,
    if_exists: str = "skip",
    manifest_only: bool = False,
    ceiling: int = EXPORT_CEILING,
    budget: float = PREVIEW_BUDGET_SECONDS,
    clock: Callable[[], float] = time.monotonic,
) -> dict[str, Any]:
    """Find what the selector matches and hold that set. Writes nothing.

    With ``manifest_only`` the commit lists the messages in the manifest
    (Message-ID, subject, dates, sender, To, Cc) and downloads nothing.
    """
    _reject_control_chars(mailbox, "mailbox")
    if if_exists not in IF_EXISTS:
        raise ValueError(f"if_exists must be one of {', '.join(IF_EXISTS)}")
    if attachment_name_contains is not None and not attachment_name_contains.strip():
        raise ValueError("attachment_name_contains must not be blank; omit it instead")
    directory = _check_directory(save_directory)
    if selector.sender_not_contains or selector.read_status is not None or (
        selector.is_flagged is not None
    ):
        raise ValueError("exports filter by sender, recipient, subject and date only")
    criteria = build_criteria(selector)
    try:
        return _preview(
            connector, store, criteria,
            account=account, mailbox=mailbox, directory=directory,
            selector=selector, naming=naming,
            attachment_name_contains=attachment_name_contains,
            if_exists=if_exists, manifest_only=manifest_only,
            ceiling=ceiling, budget=budget, clock=clock,
        )
    except _WindowsInterrupted as lost:
        return {**lost.result, "windows_unavailable": True}


@dataclass
class _Found:
    """What the preview read from the server."""

    result: dict[str, Any]
    uidvalidity: int | None = None
    uids: list[int] = field(default_factory=list)
    read: dict[int, dict[str, Any]] = field(default_factory=dict)
    sizes: dict[int, int] = field(default_factory=dict)
    final: bool = False  # ``result`` is already the whole answer
    issues: list[FetchIssue] = field(default_factory=list)


def _read_matches(
    connector: _Connector,
    criteria: list[Any],
    *,
    mailbox: str,
    selector: Selector,
    ceiling: int,
    budget: float,
    clock: Callable[[], float],
) -> _Found:
    """Search, and read each match's envelope, received date and size."""
    charset = _search_charset(criteria)
    started = clock()
    with _reading(connector) as client:
        selected = client.select_folder(mailbox, readonly=True)
        uidvalidity = _uidvalidity(selected)
        if uidvalidity is None:
            raise ExportError(
                "the server did not report UIDVALIDITY for the mailbox; a "
                "preview cannot be bound to it safely"
            )
        matched = client.search(criteria, charset) if charset else client.search(criteria)
        uids = sorted(int(u) for u in matched)
        found = _Found({"matched": len(uids), "preview_id": None}, uidvalidity, uids)
        if not uids:
            found.final = True
            return found
        if len(uids) > ceiling:
            found.final = True
            found.result.update(over_limit=True, limit=ceiling)
            try:
                found.result.update(date_windows.suggest(
                    client, uids, ceiling=ceiling,
                    date_from=selector.date_from, date_to=selector.date_to,
                ))
            except (IMAPClientAbortError, OSError) as exc:
                # Raised through the session on purpose, so the broken
                # connection is dropped; the count is still returned.
                raise _WindowsInterrupted(found.result) from exc
            return found
        for start in range(0, len(uids), FETCH_CHUNK):
            if clock() - started >= budget:
                # Too slow to finish inside one call: say so rather than
                # hold a set that was only partly read.
                found.final = True
                found.result["over_budget"] = True
                return found
            chunk = uids[start:start + FETCH_CHUNK]
            # A message the server answers unreadably stays a match (it is
            # read again at commit, like any message not read here) and is
            # named in ``unreadable``.
            fetched = fetch_tolerant(
                client, chunk, ["ENVELOPE", "INTERNALDATE", "RFC822.SIZE"],
                issues=found.issues, skip_unreadable=True,
            )
            for uid in chunk:
                data = fetched.get(uid)
                if not data or data.get(b"ENVELOPE") is None:
                    continue
                found.read[uid] = _envelope_fields(data)
                size = data.get(b"RFC822.SIZE")
                found.sizes[uid] = size if isinstance(size, int) else 0
    return found


@dataclass
class _Plan:
    """Which matches are left to export, and what their paths look like."""

    remaining: list[int] = field(default_factory=list)
    samples: list[str] = field(default_factory=list)
    targets: Counter[str] = field(default_factory=Counter)
    unmatched: dict[int, dict[str, Any]] = field(default_factory=dict)
    no_match: int = 0
    already: int = 0
    over_budget: bool = False


def _plan(
    uids: list[int],
    read: dict[int, dict[str, Any]],
    done_ids: set[tuple[str, str]],
    naming: Naming,
    expired: Callable[[], bool],
) -> _Plan:
    plan = _Plan()
    for uid in uids:
        fields = read.get(uid)
        if fields is None:
            plan.remaining.append(uid)  # settled at commit, from the body fetch
            continue
        key = (fields["message_id"], _message_columns(fields)["date_received"])
        if key[0] and key[1] and key in done_ids:
            plan.already += 1
            continue
        plan.remaining.append(uid)
        if expired():
            # Applying the pattern to every subject has taken too long.
            plan.over_budget = True
            return plan
        values = message_values(
            subject=fields["subject"], sender=fields["sender"],
            received=fields["received"], sent=fields["sent"], uid=uid, naming=naming,
        )
        if values is None:
            plan.no_match += 1
            plan.unmatched[uid] = fields
            continue
        # The attachment's own name is not known until the body is read;
        # NAME and .EXT stand in for it here.
        folders, filename = render_path(naming, values, name="NAME.EXT", index=0)
        path = "/".join((*folders, filename))
        plan.targets[path] += 1
        if len(plan.samples) < SAMPLE_LIMIT:
            plan.samples.append(path)
    return plan


def _preview(
    connector: _Connector,
    store: ExportStore,
    criteria: list[Any],
    *,
    account: str,
    mailbox: str,
    directory: Path,
    selector: Selector,
    naming: Naming,
    attachment_name_contains: str | None,
    if_exists: str,
    manifest_only: bool,
    ceiling: int,
    budget: float,
    clock: Callable[[], float],
) -> dict[str, Any]:
    found = _read_matches(
        connector, criteria, mailbox=mailbox, selector=selector,
        ceiling=ceiling, budget=budget, clock=clock,
    )
    result, uids, read, sizes = found.result, found.uids, found.read, found.sizes
    unreadable = [issue.as_dict() for issue in found.issues if not issue.included]
    if unreadable:
        result["unreadable"] = unreadable
    if found.final:
        return result
    # The server's day, the same one the date filters use, so a preview of
    # a suggested range reports dates inside that range.
    dates = [
        day for f in read.values()
        if (day := date_windows.server_day(f.get("received_at"))) is not None
    ]
    ranked = rank_senders(
        [{"sender": f["sender"]} for f in read.values()], "address", max(len(read), 1)
    )
    result.update(
        oldest_date=min(dates).isoformat() if dates else None,
        newest_date=max(dates).isoformat() if dates else None,
        distinct_senders=len(ranked),
        senders=ranked[:SENDER_LIMIT],
        manifest_path=str(directory / MANIFEST_NAME),
    )
    unmatched: dict[int, dict[str, Any]] = {}
    if manifest_only:
        # A listing is not an export: every match is listed, every time.
        remaining = list(uids)
        result.update(manifest_only=True, to_export=len(remaining))
    else:
        outcome = _plan_export(
            result, uids, read, sizes, directory=directory, naming=naming,
            attachment_name_contains=attachment_name_contains,
            if_exists=if_exists, budget=budget, clock=clock,
        )
        if outcome is None:
            return result
        remaining, unmatched = outcome
    if not remaining:
        return result
    result["preview_id"] = store.put(ExportEntry(
        account=account,
        mailbox=mailbox,
        uidvalidity=found.uidvalidity,
        identity=_identity(connector),
        total=len(remaining),
        remaining=remaining,
        sizes=sizes,
        save_directory=directory,
        naming=naming,
        attachment_name_contains=attachment_name_contains,
        if_exists=if_exists,
        unmatched=unmatched,
        manifest_only=manifest_only,
        fields=read,
    ))
    result["expires_in_seconds"] = int(store.ttl)
    result["commit_time_budget_seconds"] = int(TIME_BUDGET_SECONDS)
    return result


_DUPLICATE_OUTCOMES = {
    "skip": (
        "only the first of each is saved and the rest are skipped as "
        "name_collision"
    ),
    "overwrite": "each one replaces the one before it and only the last is kept",
    "suffix": 'the later ones are saved under a numbered name such as "name (2)"',
}


def _duplicate_hint(count: int, if_exists: str, uses_name: bool) -> str:
    """What sharing a path will do under ``if_exists``, and how to avoid it.

    The bare count was read as noise in the field. When the name includes
    the attachment's own name the count is only what could clash: the real
    names are not known until download.
    """
    shared = (
        f"{count} messages would share a path with another message if "
        "their attachments have the same name"
        if uses_name
        else f"{count} messages render to a path that another message also gets"
    )
    hint = f"{shared}. With if_exists=\"{if_exists}\", {_DUPLICATE_OUTCOMES[if_exists]}."
    fix = "To give each message its own path, add {uid} or {subject} to filename_template"
    if if_exists != "suffix":
        fix += ', or pass if_exists="suffix"'
    return f"{hint} {fix}."


def _plan_export(
    result: dict[str, Any],
    uids: list[int],
    read: dict[int, dict[str, Any]],
    sizes: dict[int, int],
    *,
    directory: Path,
    naming: Naming,
    attachment_name_contains: str | None,
    if_exists: str,
    budget: float,
    clock: Callable[[], float],
) -> tuple[list[int], dict[int, dict[str, Any]]] | None:
    """Fill in what a file export will do. None if it took too long."""
    done_ids: set[tuple[str, str]] = set()
    unreadable = False
    if if_exists == "skip":
        done_ids, unreadable = _exported_message_ids(
            directory, export_key(naming, attachment_name_contains)
        )
    plan_started = clock()
    plan = _plan(
        uids, read, done_ids, naming,
        expired=lambda: clock() - plan_started >= budget,
    )
    if plan.over_budget:
        result["over_budget"] = True
        return None
    result.update(
        to_export=len(plan.remaining),
        already_exported=plan.already,
        pattern_no_match=plan.no_match,
        total_message_bytes=sum(sizes.get(u, 0) for u in plan.remaining),
        sample_paths=plan.samples,
        if_exists=if_exists,
    )
    uses_name = bool(naming.tokens & _NAME_TOKENS)
    if naming.tokens and naming.tokens <= _NAME_TOKENS:
        # Nothing in the names comes from the message, so every message
        # renders to the same placeholder: that says nothing about clashes.
        result["duplicate_target_paths"] = None
        result["duplicate_check"] = (
            "not possible before download: the names depend only on each "
            "attachment's own name"
        )
    else:
        duplicates = sum(n for n in plan.targets.values() if n > 1)
        result["duplicate_target_paths"] = duplicates
        if duplicates:
            result["duplicate_hint"] = _duplicate_hint(duplicates, if_exists, uses_name)
    if uses_name:
        result["sample_note"] = (
            "NAME.EXT stands for each attachment's own name, which is not "
            "known until the message is downloaded"
        )
    if unreadable:
        result["manifest_unreadable"] = True
    return plan.remaining, plan.unmatched


# ------------------------------------------------------------------ commit


@dataclass
class _Progress:
    """What one commit call got through before it stopped."""

    counts: Counter[str] = field(default_factory=Counter)
    done: int = 0
    bytes_written: int = 0
    slowest: float = 0.0
    error: str | None = None
    timed_out: bool = False


def _attachments(raw: bytes) -> list[tuple[str, bytes]]:
    """The one place this module depends on the attachment parser.

    Same enumeration ``save_attachments`` uses, so the indices agree.
    """
    return [
        (_text(name), payload)
        for name, _main, _sub, payload in extract_attachment_payloads(raw)
    ]


def _make_folders(root: Path, folders: tuple[str, ...]) -> Path:
    """Create ``folders`` under ``root`` one level at a time.

    Never through a symlink: a link inside the save directory could point
    anywhere, and ``mkdir(parents=True)`` would follow it.
    """
    current = root
    for name in folders:
        current = current / name
        if current.is_symlink():
            raise OSError(f"refusing to write through a symlink: {current}")
        if not current.exists():
            current.mkdir()
        elif not current.is_dir():
            raise OSError(f"a file is in the way of the folder: {current}")
    if not current.resolve().is_relative_to(root):
        raise OSError(f"folder resolves outside the save directory: {current}")
    return current


def _same_content(path: Path, payload: bytes, digest: str) -> bool:
    try:
        if path.is_symlink() or not path.is_file():
            return False
        if path.stat().st_size != len(payload):
            return False
        return hashlib.sha256(path.read_bytes()).hexdigest() == digest
    except OSError:
        return False


def _write(target: Path, payload: bytes, *, replace: bool) -> bool:
    """Write ``payload`` to ``target`` atomically. False if it already exists.

    The temp file is in the target's own folder, so the final link or
    replace stays on one filesystem. ``os.link`` is the no-clobber check.
    """
    handle = tempfile.NamedTemporaryFile(
        dir=target.parent, prefix=".export-", delete=False
    )
    temp = Path(handle.name)
    try:
        with handle:
            handle.write(payload)
        if replace:
            os.replace(temp, target)
            return True
        try:
            os.link(temp, target)
        except FileExistsError:
            return False
        return True
    finally:
        with contextlib.suppress(OSError):
            temp.unlink()


def _place(target: Path, payload: bytes, digest: str, if_exists: str) -> tuple[str, Path]:
    """Put one attachment on disk. Returns (status, where it is)."""
    if not os.path.lexists(target):
        if _write(target, payload, replace=False):
            return "saved", target
    if _same_content(target, payload, digest):
        return "identical_existing", target
    if target.is_dir() and not target.is_symlink():
        raise OSError(f"a folder is in the way of the file: {target}")
    if if_exists == "overwrite":
        _write(target, payload, replace=True)
        return "overwritten", target
    if if_exists == "skip":
        return "name_collision", target
    stem, dot, ext = target.name.rpartition(".")
    if not dot or not stem:
        stem, ext = target.name, ""
    for number in range(2, SUFFIX_LIMIT):
        candidate = target.with_name(f"{stem} ({number}){'.' + ext if ext else ''}")
        if not os.path.lexists(candidate):
            if _write(candidate, payload, replace=False):
                return "renamed", candidate
        if _same_content(candidate, payload, digest):
            return "identical_existing", candidate
    raise OSError(f"too many files with this name already: {target}")


def _export_message(
    entry: ExportEntry,
    uid: int,
    data: dict[bytes, Any] | None,
    max_attachment_bytes: int,
    progress: _Progress,
) -> list[dict[str, Any]]:
    """Export one message's attachments. Returns its manifest rows."""
    base: dict[str, Any] = {
        "exported_at": _stamp(),
        "account": entry.account,
        "mailbox": entry.mailbox,
        "uidvalidity": entry.uidvalidity,
        "uid": uid,
    }
    base["export_key"] = entry.export_key
    if not data or data.get(b"ENVELOPE") is None:
        progress.counts["missing"] += 1
        return [{**base, "status": "missing", "note": "gone since the preview"}]
    fields = _envelope_fields(data)
    base.update(_message_columns(fields))
    raw = data.get(b"BODY[]")
    if not isinstance(raw, (bytes, bytearray)) or not raw:
        # The message is there but the server sent no body for it. Say so;
        # calling it "gone" would be wrong, and it is worth another try.
        progress.counts["errors"] += 1
        return [{**base, "status": "error", "note": "the server returned an empty body"}]
    values = message_values(
        subject=fields["subject"], sender=fields["sender"],
        received=fields["received"], sent=fields["sent"], uid=uid, naming=entry.naming,
    )
    if values is None:
        progress.counts["pattern_no_match"] += 1
        return [{**base, "status": "pattern_no_match"}]
    try:
        attachments = _attachments(bytes(raw))
    except Exception as exc:  # noqa: BLE001 - a malformed message, recorded
        progress.counts["errors"] += 1
        return [{**base, "status": "error", "note": f"could not be parsed: {exc}"}]

    wanted = (entry.attachment_name_contains or "").strip().casefold()
    rows: list[dict[str, Any]] = []
    if len(attachments) > MAX_ATTACHMENTS_PER_MESSAGE:
        # A message built to carry tens of thousands of parts would turn one
        # call into that many files and folders.
        progress.counts["errors"] += 1
        rows.append({
            **base, "status": "error",
            "note": f"{len(attachments)} attachments; only the first "
                    f"{MAX_ATTACHMENTS_PER_MESSAGE} were considered",
        })
        attachments = attachments[:MAX_ATTACHMENTS_PER_MESSAGE]
    for index, (name, payload) in enumerate(attachments):
        if wanted and wanted not in name.casefold():
            continue
        row = {**base, "attachment_index": index, "attachment_name": name,
               "size": len(payload)}
        if len(payload) > max_attachment_bytes:
            progress.counts["too_large"] += 1
            rows.append({**row, "status": "too_large"})
            continue
        digest = hashlib.sha256(payload).hexdigest()
        try:
            folders, filename = render_path(entry.naming, values, name=name, index=index)
            _refuse_reserved(folders, filename)
            parent = _make_folders(entry.save_directory, folders)
            _refuse_own_file(entry.save_directory, parent / filename)
            status, where = _place(parent / filename, payload, digest, entry.if_exists)
        except OSError as exc:
            progress.counts["errors"] += 1
            rows.append({**row, "status": "error", "note": str(exc)})
            continue
        key = "name_collisions" if status == "name_collision" else status
        progress.counts[key] += 1
        if status in ("saved", "renamed", "overwritten"):
            progress.bytes_written += len(payload)
        rows.append({
            **row,
            "status": status,
            "sha256": digest,
            "saved_path": str(where.relative_to(entry.save_directory)),
        })
    if not rows:
        progress.counts["no_matching_attachment"] += 1
        return [{**base, "status": "no_matching_attachment"}]
    return rows


def _export_one(
    entry: ExportEntry,
    uid: int,
    data: dict[bytes, Any] | None,
    max_attachment_bytes: int,
    progress: _Progress,
) -> list[dict[str, Any]]:
    """``_export_message``, with any surprise turned into an ``error`` row.

    One message that cannot be handled must not stop the export: it would
    fail the same way on every retry and nothing after it would ever run.
    """
    try:
        return _export_message(entry, uid, data, max_attachment_bytes, progress)
    except Exception as exc:  # noqa: BLE001 - recorded, and the run goes on
        logger.warning("export of one message failed: %s", type(exc).__name__)
        progress.counts["errors"] += 1
        return [{
            "exported_at": _stamp(),
            "account": entry.account,
            "mailbox": entry.mailbox,
            "uidvalidity": entry.uidvalidity,
            "uid": uid,
            "export_key": entry.export_key,
            "status": "error",
            "note": f"could not be exported: {type(exc).__name__}",
        }]


def _message_columns(fields: dict[str, Any]) -> dict[str, Any]:
    when = fields.get("received_at") or fields.get("received")
    if when is not None and when.tzinfo is not None:
        # In UTC, so the same moment is the same text whichever offset the
        # server happens to report it in: a rerun matches rows by this.
        when = when.astimezone(timezone.utc)
    sent = fields.get("sent_at")
    if sent is not None and sent.tzinfo is not None:
        sent = sent.astimezone(timezone.utc)
    return {
        # The Date header, chosen by the sender, in UTC when it named a
        # zone. With the size it makes two messages that only share a
        # Message-ID tell apart.
        "date_sent": sent.isoformat() if sent else "",
        "message_id": fields["message_id"],
        "subject": fields["subject"],
        "sender": fields["sender"],
        "to": fields.get("to", ""),
        "cc": fields.get("cc", ""),
        # With its zone offset when the server gave one, so the value means
        # the same moment on any machine.
        "date_received": when.isoformat() if when else "",
    }


_RESERVED_NAMES = frozenset({MANIFEST_NAME.casefold(), LOCK_NAME.casefold()})


def _refuse_reserved(folders: tuple[str, ...], filename: str) -> None:
    """Keep exported files out of this module's own names.

    An attachment called ``export_manifest.csv`` would otherwise become, or
    replace, the manifest (the filesystem is case-insensitive).
    """
    for part in (*folders, filename):
        folded = part.casefold()
        if folded in _RESERVED_NAMES or folded.startswith(".export-"):
            raise OSError(f"{part!r} is a name the export keeps for itself")


def _refuse_own_file(root: Path, target: Path) -> None:
    """The same guard by identity, for filesystems whose name matching the
    name check cannot predict (ones that ignore certain characters)."""
    for name in (MANIFEST_NAME, LOCK_NAME):
        try:
            same = os.path.samefile(target, root / name)
        except OSError:
            continue  # one of the two does not exist
        if same:
            raise OSError(f"{target.name!r} is a file the export keeps for itself")


_HEADER_BYTES = 4096
"""More than any header this module has written; bounds the first read."""


def _upgrade_manifest(directory: Path, rows: Any) -> None:
    """Rewrite a manifest under the current header, keeping its rows.

    ``rows`` is the open manifest, positioned just past its header line.
    The new file is written beside it and swapped in whole, so a reader or
    a crash sees the old manifest or the new one, never part of each. The
    rows are copied as bytes: nothing in them is parsed or rewritten.
    """
    mode = os.fstat(rows.fileno()).st_mode & 0o777
    descriptor, name = tempfile.mkstemp(
        dir=directory, prefix=".export-", suffix=".tmp"
    )
    temp = Path(name)
    try:
        with os.fdopen(descriptor, "wb") as out:
            out.write((",".join(MANIFEST_FIELDS) + "\r\n").encode("ascii"))
            shutil.copyfileobj(rows, out)
            out.flush()
            os.fsync(out.fileno())
        os.chmod(temp, mode)
        os.replace(temp, directory / MANIFEST_NAME)
    finally:
        with contextlib.suppress(OSError):
            temp.unlink()  # gone already when the swap succeeded


def _require_own_manifest(directory: Path) -> None:
    """Refuse, before anything is written, a manifest this module did not
    write, and bring one with the previous header up to the current one.

    Called with the directory's lock held, so no other export is appending
    while the file is swapped.
    """
    path = directory / MANIFEST_NAME
    if not os.path.lexists(path):
        return
    descriptor = _open_inside(directory, MANIFEST_NAME, os.O_RDONLY)
    try:
        with os.fdopen(descriptor, "rb") as handle:
            first = handle.readline(_HEADER_BYTES).decode("utf-8", errors="replace")
            try:
                header = (
                    tuple(next(csv.reader([first]), [])) if first else MANIFEST_FIELDS
                )
            except csv.Error:
                header = ()  # not a header this module wrote
            if header == _PREVIOUS_FIELDS:
                try:
                    _upgrade_manifest(directory, handle)
                except OSError as exc:
                    raise ExportDirectoryError(
                        "could not bring the manifest up to the current "
                        f"columns: {exc.strerror or exc}; it is unchanged"
                    ) from exc
    except OSError as exc:
        raise ExportDirectoryError(
            f"could not read the manifest: {exc.strerror or exc}"
        ) from exc
    if header not in (MANIFEST_FIELDS, _PREVIOUS_FIELDS):
        raise ExportDirectoryError(
            f"{MANIFEST_NAME} in the save directory is not a manifest this "
            f"tool wrote; move it aside and try again"
        )


def _next_batch(entry: ExportEntry, raw_cap: int) -> tuple[list[int], list[int]]:
    """The next UIDs to fetch, and those among them that need no fetch.

    Both come from the front of ``entry.remaining``, interleaved as they
    lie: UIDs to record without a fetch (too large, a subject already known
    not to fit the pattern, or no attachments at all) and the batch to
    download. A message above ``SOLO_MESSAGE_BYTES`` is a batch of its own.
    """
    batch: list[int] = []
    unfetched: list[int] = []
    total = 0
    for uid in entry.remaining:
        if uid not in entry.unmatched and uid not in entry.classified:
            break  # not asked about yet: the next pass classifies it first
        size = entry.sizes.get(uid, 0)
        if size > raw_cap or uid in entry.unmatched or uid in entry.no_attachments:
            # Needs no download, wherever it sits among those that do: a
            # mailbox of mixed mail would otherwise be fetched one or two
            # messages at a time.
            unfetched.append(uid)
            continue
        if size > SOLO_MESSAGE_BYTES:
            if not batch:
                batch.append(uid)
            break
        if batch and (len(batch) >= entry.batch_size or total + size > BATCH_BYTES):
            break
        batch.append(uid)
        total += size
    return batch, unfetched


def _unfetched_row(entry: ExportEntry, uid: int, progress: _Progress) -> dict[str, Any]:
    row: dict[str, Any] = {
        "exported_at": _stamp(),
        "account": entry.account,
        "mailbox": entry.mailbox,
        "uidvalidity": entry.uidvalidity,
        "uid": uid,
        "export_key": entry.export_key,
    }
    fields = entry.unmatched.get(uid)
    if fields is not None:
        progress.counts["pattern_no_match"] += 1
        return {**row, **_message_columns(fields), "status": "pattern_no_match"}
    if uid in entry.no_attachments:
        progress.counts["no_matching_attachment"] += 1
        return {
            **row, **_message_columns(entry.fields[uid]),
            "status": "no_matching_attachment",
        }
    progress.counts["too_large"] += 1
    return {
        **row,
        "size": entry.sizes.get(uid, 0),
        "status": "too_large",
        "note": "message too large for a bulk export; use save_attachments",
    }


def _classify(client: Any, entry: ExportEntry) -> None:
    """Ask the server about the next messages before any is downloaded.

    Two things are learned from one small fetch. Whether a message has any
    attachment at all: one with none is recorded without being downloaded,
    which is most of the time saved on a mailbox of ordinary mail. And its
    size, where the preview could not read it: a message of unknown size
    would otherwise be fetched blind, whatever it weighs.

    Only "no attachments at all" is taken from the structure. The names in
    it are not decoded the way the saved names are, so a name filter is
    always settled from the downloaded message.
    """
    window = [u for u in entry.remaining[:CLASSIFY_AHEAD] if u not in entry.unmatched]
    if not window or window[0] in entry.classified:
        return  # the next message to fetch is already known about
    ahead = [u for u in window if u not in entry.classified]
    try:
        fetched = fetch_tolerant(client, ahead, ["BODYSTRUCTURE", "RFC822.SIZE"])
    except (IMAPClientAbortError, OSError):
        raise  # a broken connection: nothing more can be asked on it
    except Exception as exc:  # noqa: BLE001 - one message's structure, say
        # A structure the server or the parser chokes on must not stop the
        # export for good. Ask for sizes alone and skip nothing.
        logger.warning("structure read failed (%s); sizes only", type(exc).__name__)
        fetched = {
            uid: {b"RFC822.SIZE": data.get(b"RFC822.SIZE")}
            for uid, data in fetch_tolerant(client, ahead, ["RFC822.SIZE"]).items()
        }
    for uid in ahead:
        entry.classified.add(uid)
        data = fetched.get(uid)
        if data is None:
            if entry.sizes.get(uid, 0) <= 0:
                entry.sizes[uid] = 1  # gone: the body fetch will record it
            continue
        if entry.sizes.get(uid, 0) <= 0:
            size = data.get(b"RFC822.SIZE")
            entry.sizes[uid] = (
                size if isinstance(size, int) and size > 0
                else BULK_MESSAGE_BYTES + 1  # will not say: skip it
            )
        if uid in entry.fields and _has_no_attachments(data.get(b"BODYSTRUCTURE")):
            entry.no_attachments.add(uid)


def _has_no_attachments(structure: Any) -> bool:
    """True only when the structure plainly shows nothing that could be saved.

    Deliberately stricter than the listing walker in ``imap_connector``:
    that one and the parser that produces the saved bytes do not agree on
    every message (an inline part named only in its Content-Type, or by an
    RFC 2231 ``filename*``, is an attachment to the parser and not to the
    listing). Skipping on the listing's word would leave such attachments
    out for good, recorded as "no attachment". So a message is skipped only
    if every part is a shape this function recognises and none carries any
    sign of being a file: a disposition of ``attachment``, a disposition of
    ``inline`` with any parameter, a Content-Type ``name``, or a
    ``message/*`` type. Anything else is downloaded and settled from the
    real bytes.
    """
    try:
        return _plainly_no_files(structure, depth=0)
    except Exception:  # noqa: BLE001 - an odd structure: do not guess
        return False


def _plainly_no_files(node: Any, depth: int) -> bool:
    if depth > 20 or not isinstance(node, (tuple, list)) or not node:
        return False
    head = node[0]
    if isinstance(head, list):  # imapclient's multipart: (parts, subtype, ...)
        return bool(head) and all(_plainly_no_files(p, depth + 1) for p in head)
    if isinstance(head, tuple):  # multipart as child tuples, then the subtype
        children = []
        for item in node:
            if not isinstance(item, tuple):
                break
            children.append(item)
        return all(_plainly_no_files(p, depth + 1) for p in children)
    return _leaf_is_plain(node)


def _leaf_is_plain(node: Any) -> bool:
    """One part: a recognised shape with no sign of being a file."""
    head = node[0]
    if not isinstance(head, bytes) or len(node) < 7 or head.lower() == b"message":
        return False
    params = node[2]
    if params is not None and not isinstance(params, (tuple, list)):
        return False
    if any(
        isinstance(key, bytes) and key.lower().startswith(b"name")
        for key in (params or ())[::2]
    ):
        return False  # a Content-Type name, plain or RFC 2231
    return not any(_marks_a_file(extra) for extra in node[7:])


def _marks_a_file(extra: Any) -> bool:
    """Whether a trailing element is a disposition that means "a file"."""
    if not isinstance(extra, (tuple, list)) or not extra or not isinstance(extra[0], bytes):
        return False
    kind = extra[0].lower()
    return kind == b"attachment" or (kind == b"inline" and len(extra) > 1 and bool(extra[1]))


def _next_size(size: int, took: float) -> int:
    if took >= SLOW_BATCH_SECONDS:
        return max(1, size // 2)
    if took <= FAST_BATCH_SECONDS:
        return min(MAX_BATCH, size * 2)
    return size


def _run(
    connector: _Connector,
    store: ExportStore,
    preview_id: str,
    entry: ExportEntry,
    max_attachment_bytes: int,
    time_budget: float,
    clock: Callable[[], float],
) -> _Progress:
    progress = _Progress()
    # A base64 body is about a third larger than what it carries.
    raw_cap = min(int(max_attachment_bytes * 1.4) + 1024 * 1024, BULK_MESSAGE_BYTES)
    started = clock()
    in_flight: list[int] = []
    try:
        with _reading(connector) as client:
            selected = client.select_folder(entry.mailbox, readonly=True)
            if _uidvalidity(selected) != entry.uidvalidity:
                store.discard(preview_id)
                raise SelectionStaleError(
                    "the mailbox was rebuilt since the preview (UIDVALIDITY "
                    "changed); nothing was exported. Preview again."
                )
            while entry.remaining:
                if progress.done and clock() - started >= time_budget:
                    break
                _classify(client, entry)
                batch, unfetched = _next_batch(entry, raw_cap)
                solo = len(batch) == 1 and (
                    entry.sizes.get(batch[0], 0) > SOLO_MESSAGE_BYTES
                )
                if solo and progress.done:
                    # A large message is the first work of a call, never
                    # added to one that has already used part of its time.
                    break
                began = clock()
                in_flight = batch
                fetched = (
                    fetch_tolerant(client, batch, ["BODY.PEEK[]", "ENVELOPE", "INTERNALDATE"])
                    if batch else {}
                )
                in_flight = []
                rows = [_unfetched_row(entry, uid, progress) for uid in unfetched]
                exported = 0
                for uid in batch:
                    if exported and clock() - started >= time_budget * 2:
                        # Fetched but not yet written: left for the next
                        # call rather than run past what a client waits.
                        break
                    rows.extend(_export_one(
                        entry, uid, fetched.get(uid), max_attachment_bytes, progress
                    ))
                    exported += 1
                _append_manifest(entry.save_directory, rows)
                dealt_with = {*unfetched, *batch[:exported]}
                entry.remaining = [u for u in entry.remaining if u not in dealt_with]
                progress.done += len(dealt_with)
                took = clock() - began
                progress.slowest = max(progress.slowest, took)
                entry.batch_size = _next_size(entry.batch_size, took)
    except MailError as exc:
        # A message the server cannot describe goes the way of any other
        # failed fetch: smaller batches, then an error row after a few
        # tries, so one message cannot stop the export for good.
        if not isinstance(exc, MailMessageUnreadableError):
            raise
        _fetch_failed(entry, in_flight, progress, exc)
    except Exception as exc:  # noqa: BLE001 - reported to the caller
        _fetch_failed(entry, in_flight, progress, exc)
    return progress


def _fetch_failed(
    entry: ExportEntry, in_flight: list[int], progress: _Progress, exc: BaseException
) -> None:
    """Record a failed batch and narrow the next one down to the culprit."""
    progress.error = str(exc) or type(exc).__name__
    progress.timed_out = _is_timeout(exc)
    # Smaller next time, whatever went wrong: that is also what narrows a
    # failure down to the one message causing it.
    entry.batch_size = max(1, entry.batch_size // 2)
    if len(in_flight) == 1:
        _note_fetch_failure(entry, in_flight[0], progress)


def _run_listing(
    connector: _Connector,
    entry: ExportEntry,
    time_budget: float,
    clock: Callable[[], float],
) -> _Progress:
    """Write one manifest row per message from what the preview already read.

    No message is downloaded, and normally the mail server is not contacted
    at all: the preview read every envelope. Only a message it could not
    read is asked for again, by header.
    """
    progress = _Progress()
    started = clock()
    try:
        while entry.remaining:
            if progress.done and clock() - started >= time_budget:
                break
            chunk = entry.remaining[:LISTING_CHUNK]
            # Also a message whose size the server did not give the preview.
            unread = [
                u for u in chunk
                if u not in entry.fields or not entry.sizes.get(u)
            ]
            garbled: dict[int, FetchIssue] = {}
            if unread:
                garbled = _read_envelopes(connector, entry, unread)
            rows: list[dict[str, Any]] = []
            for uid in chunk:
                row: dict[str, Any] = {
                    "exported_at": _stamp(),
                    "account": entry.account,
                    "mailbox": entry.mailbox,
                    "uidvalidity": entry.uidvalidity,
                    "uid": uid,
                    "export_key": entry.export_key,
                }
                fields = entry.fields.get(uid)
                if fields is None and uid in garbled:
                    # Still there; the server's reply for it is unreadable.
                    issue = garbled[uid]
                    progress.counts["unreadable"] += 1
                    rows.append({
                        **row, "status": "unreadable",
                        "message_id": _strip_brackets(issue.message_id or ""),
                        "note": "the mail server's reply for this message "
                        "could not be read; it is still in the folder",
                    })
                elif fields is None:
                    progress.counts["missing"] += 1
                    rows.append({**row, "status": "missing",
                                 "note": "gone since the preview"})
                else:
                    progress.counts["listed"] += 1
                    # For a listed row the size is the whole message's, as
                    # the server reports it. Unknown stays empty, not zero.
                    rows.append({
                        **row, **_message_columns(fields), "status": "listed",
                        "size": entry.sizes.get(uid) or "",
                    })
            _append_manifest(entry.save_directory, rows)
            entry.remaining = entry.remaining[len(chunk):]
            progress.done += len(chunk)
    except MailError:
        raise
    except Exception as exc:  # noqa: BLE001 - reported to the caller
        progress.error = str(exc) or type(exc).__name__
        progress.timed_out = _is_timeout(exc)
    return progress


def _read_envelopes(
    connector: _Connector, entry: ExportEntry, uids: list[int]
) -> dict[int, FetchIssue]:
    """Read headers of messages the preview did not get. Never a body.

    Returns the messages whose reply could not be read at all, by UID; they
    are still in the folder and must not be recorded as gone.
    """
    issues: list[FetchIssue] = []
    with _reading(connector) as client:
        selected = client.select_folder(entry.mailbox, readonly=True)
        if _uidvalidity(selected) != entry.uidvalidity:
            raise SelectionStaleError(
                "the mailbox was rebuilt since the preview (UIDVALIDITY "
                "changed). Preview again."
            )
        for start in range(0, len(uids), FETCH_CHUNK):
            chunk = uids[start:start + FETCH_CHUNK]
            fetched = fetch_tolerant(
                client, chunk, ["ENVELOPE", "INTERNALDATE", "RFC822.SIZE"],
                issues=issues, skip_unreadable=True,
            )
            for uid in chunk:
                data = fetched.get(uid)
                if data and data.get(b"ENVELOPE") is not None:
                    entry.fields[uid] = _envelope_fields(data)
                    size = data.get(b"RFC822.SIZE")
                    if isinstance(size, int) and size > 0:
                        entry.sizes[uid] = size
    return {issue.uid: issue for issue in issues if not issue.included}


def _note_fetch_failure(entry: ExportEntry, uid: int, progress: _Progress) -> None:
    """Count a failed fetch of one message; give up on it after a few.

    Without this, a message the server cannot deliver would fail every call
    and nothing behind it would ever be exported.
    """
    failures = entry.fetch_failures.get(uid, 0) + 1
    entry.fetch_failures[uid] = failures
    if failures < FETCH_FAILURE_LIMIT or uid not in entry.remaining:
        return
    row = {
        "exported_at": _stamp(),
        "account": entry.account,
        "mailbox": entry.mailbox,
        "uidvalidity": entry.uidvalidity,
        "uid": uid,
        "export_key": entry.export_key,
        "status": "error",
        "note": f"could not be fetched after {failures} attempts",
    }
    with contextlib.suppress(ExportDirectoryError):
        _append_manifest(entry.save_directory, [row])
    entry.remaining.remove(uid)
    progress.counts["errors"] += 1
    progress.done += 1


def commit(
    connector: _Connector,
    store: ExportStore,
    *,
    preview_id: str,
    max_count: int,
    max_attachment_bytes: int,
    time_budget: float = TIME_BUDGET_SECONDS,
    clock: Callable[[], float] = time.monotonic,
) -> dict[str, Any]:
    """Export the next slice of a previewed set. Repeat until ``complete``."""
    entry = store.get(preview_id)
    if not entry.lock.acquire(blocking=False):
        raise CommitInProgressError(
            "another commit call is still working on this preview; wait for "
            "it to finish, then call again"
        )
    try:
        if entry.total > max_count:
            raise PreviewTooLargeError(
                f"the preview holds {entry.total} messages, above max_count="
                f"{max_count}; nothing was exported"
            )
        if _identity(connector) != entry.identity:
            store.discard(preview_id)
            raise SelectionStaleError(
                "the account now resolves to a different server or login "
                "than the one previewed; nothing was exported. Preview again."
            )
        _check_directory(entry.save_directory)
        with _directory_lock(entry.save_directory):
            _require_own_manifest(entry.save_directory)
            if entry.manifest_only:
                progress = _run_listing(connector, entry, time_budget, clock)
            else:
                progress = _run(
                    connector, store, preview_id, entry,
                    max_attachment_bytes, time_budget, clock,
                )
    finally:
        entry.lock.release()

    counts = progress.counts
    result: dict[str, Any] = {
        "total": entry.total,
        "messages_done": progress.done,
        "remaining": len(entry.remaining),
        "listed": counts["listed"],
        "saved": counts["saved"],
        "identical_existing": counts["identical_existing"],
        "name_collisions": counts["name_collisions"],
        "renamed": counts["renamed"],
        "overwritten": counts["overwritten"],
        "no_matching_attachment": counts["no_matching_attachment"],
        "pattern_no_match": counts["pattern_no_match"],
        "too_large": counts["too_large"],
        "missing": counts["missing"],
        "errors": counts["errors"],
        **({"unreadable": counts["unreadable"]} if counts["unreadable"] else {}),
        "bytes_written": progress.bytes_written,
        "slowest_batch_seconds": round(progress.slowest, 1),
        "manifest_path": str(entry.save_directory / MANIFEST_NAME),
    }
    if progress.error is not None:
        # The batch in flight stays in ``remaining``; nothing of it was
        # recorded, so the next call simply fetches it again.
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
