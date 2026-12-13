"""Move the messages a list names, each only while its keep copy holds up.

Fork-local. The caller supplies a CSV of duplicates: one row per message to
move, naming the copy in the same mailbox that is being kept. Nothing in the
file is taken on trust. A row is moved only when, read live from the server,

* the message is there and is the one the row names (by Message-ID), and
* the copy being kept is there, is the same message (Message-ID, sender,
  subject and Date), is not smaller, and has the same parts in the same
  places, none of them smaller, or, where one is smaller, holding the same
  thing once both are read and decoded.

The check runs for the preview and again for every chunk immediately before
it moves, in the same connection. The moving itself is ``query_moves``'
(journal, destination lock, time budget, receipts), so the two bulk moves
cannot disagree about a half-finished chunk. A chunk interrupted after its
copy carries its keep copies in the journal, and whichever tool later
finishes it checks them again first.

Limits. It compares headers, sizes and the shape of the parts. What a part
holds is read only where the keep copy's is the smaller one (seen on real
mail: a server stores the same file with or without a final line break, two
bytes apart) or is stored under another transfer encoding; otherwise a part
that is the same size or larger in the keep copy is taken on its size. A keep copy could still be removed by something else in the
moment between a chunk's check and its move. Nothing is deleted here either
way: the messages go to the destination mailbox.

IMAP only, and not Gmail (the same rule as the query move).
"""

from __future__ import annotations

import csv
import io
import secrets
import threading
import time
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from imapclient.exceptions import IMAPClientAbortError, IMAPClientError

from . import query_moves as qm
from .attachment_exports import _envelope_fields
from .exceptions import MailMailboxNotFoundError
from .imap_connector import _reject_control_chars
from .imap_fetch import fetch_tolerant
from .label_lists import (
    _OK,
    _OK_MISLABELLED,
    _WRONG_LENGTH,
    MESSAGE_ID_LIMIT,
    PART_BYTES_LIMIT,
    ContentMemory,
    _bare_id,
    _body_parts,
    _is_trash_like,
    _Leaf,
    _lower,
    _name,
    _open_list,
    _same_content,
    _same_moment,
    _squash,
    _whole,
)

COLUMNS = ("account", "mailbox", "uidvalidity", "uid", "message_id", "keep_uid")
"""Columns the list must have. Any others are ignored."""

ROW_CEILING = 5000
"""Most rows in one list: the query move's ceiling."""

FETCH_ROWS = 100
"""Rows checked per round trip while previewing."""

PREVIEW_TTL_SECONDS = qm.PREVIEW_TTL_SECONDS
HOLD_LIMIT_SECONDS = 3600.0
"""However often a commit renews it, a preview is not held longer than this."""

TIME_BUDGET_SECONDS = qm.TIME_BUDGET_SECONDS
SAMPLE_LIMIT = 3
UID_LIST_LIMIT = 200
"""Most rows listed by number under any one heading of a report."""

REASONS = (
    "stale", "keep_missing", "keep_differs", "size_unknown", "keep_smaller",
    "keep_parts_differ", "content_not_read",
)
NOT_READ = "content_not_read"
"""A keep part is smaller and what the two hold could not be read this time.
Never grounds for moving. A preview counts such a row as not reached."""
# Inside a check only, never reported: the parts line up but one of the keep
# copy's is smaller, so what the two hold has to be read.
_CONTENT = "needs_content_check"
_DRAFT_NAMES = frozenset({"drafts", "draft"})
_FETCH_ITEMS = ["ENVELOPE", "RFC822.SIZE", "FLAGS", "BODYSTRUCTURE"]


# ------------------------------------------------------------ the list file


@dataclass(frozen=True)
class Row:
    """One line of the list: a message to move and the copy to keep."""

    line: int
    mailbox: str
    uidvalidity: int
    uid: int
    message_id: str
    keep_uid: int


def _is_not_a_source(mailbox: str) -> bool:
    """Drafts, and anything already on its way out, are not moved from."""
    return _is_trash_like(mailbox) or any(
        part.strip().casefold() in _DRAFT_NAMES for part in mailbox.split("/")
    )


def _read_row(
    cells: dict[str, Any], line: int, is_account: Callable[[str], bool]
) -> Row:
    if not is_account(_name(cells.get("account"), line, "account")):
        raise ValueError(f"line {line}: account is not the account this call names")
    row = Row(
        line=line,
        mailbox=_name(cells.get("mailbox"), line, "mailbox", as_written=True),
        uidvalidity=_whole(cells.get("uidvalidity"), line, "uidvalidity"),
        uid=_whole(cells.get("uid"), line, "uid"),
        message_id=_bare_id(
            _name(cells.get("message_id"), line, "message_id", MESSAGE_ID_LIMIT)
        ),
        keep_uid=_whole(cells.get("keep_uid"), line, "keep_uid"),
    )
    if not row.message_id:
        raise ValueError(f"line {line}: message_id is empty")
    if _is_not_a_source(row.mailbox):
        raise ValueError(
            f"line {line}: mailbox is a drafts, trash or junk folder; this "
            "tool does not move mail out of those"
        )
    if row.keep_uid == row.uid:
        raise ValueError(f"line {line}: keep_uid is the message itself")
    return row


def read_list(
    path: Path, account: str, same_account: Callable[[str, str], bool] | None = None
) -> list[Row]:
    """Read and check the list. Errors never quote what the file holds.

    Refused as badly built, whole: a message listed twice or with two keep
    copies, one mailbox given two UIDVALIDITY values, and a keep copy that
    is itself a row to move ("1 keep 2" with "2 keep 1" would move both).

    A row names the account as the caller does, or, when ``same_account``
    is given, by any other name it says is that account (a list may carry
    the account's name where the call carries its UUID).
    """
    text = _open_list(path)
    wanted = account.strip().casefold()
    known: dict[str, bool] = {}

    def is_account(name: str) -> bool:
        if name.casefold() == wanted:
            return True
        if same_account is None:
            return False
        if name not in known:
            known[name] = bool(same_account(name, account.strip()))
        return known[name]

    reader = csv.DictReader(io.StringIO(text, newline=""))
    rows: list[Row] = []
    moving: dict[tuple[str, int], Row] = {}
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
            row = _read_row(cells, line, is_account)
            box = qm._mailbox_key(row.mailbox)
            if validity.setdefault(box, row.uidvalidity) != row.uidvalidity:
                raise ValueError(
                    f"line {line}: this mailbox was given a different "
                    "uidvalidity on an earlier line"
                )
            earlier = moving.get((box, row.uid))
            if earlier is not None:
                raise ValueError(
                    f"line {line}: this message is listed twice"
                    if earlier.keep_uid == row.keep_uid
                    else f"line {line}: this message is listed with two "
                    "different keep copies"
                )
            moving[(box, row.uid)] = row
            rows.append(row)
    except csv.Error:
        raise ValueError("list_file is not a readable CSV file") from None
    if not rows:
        raise ValueError("list_file has no rows")
    for row in rows:
        other = moving.get((qm._mailbox_key(row.mailbox), row.keep_uid))
        if other is not None:
            raise ValueError(
                f"line {row.line}: keep_uid {row.keep_uid} of this row is "
                f"itself a row to move (line {other.line})"
            )
    return rows


# ------------------------------------------------------------ the live check


@dataclass
class Verdict:
    """What the server said about a set of (message, keep copy) pairs."""

    refused: dict[int, str] = field(default_factory=dict)  # uid -> reason
    # Passed only because a smaller keep part was read and held the same.
    by_content: list[int] = field(default_factory=list)
    flagged_only: list[int] = field(default_factory=list)
    unread_only: list[int] = field(default_factory=list)
    shown: dict[int, dict[str, str]] = field(default_factory=dict)


def _found(client: Any, uids: list[int], *, undeleted: bool) -> set[int]:
    """Which of ``uids`` the selected mailbox holds."""
    # UID SEARCH, not FETCH: imapclient keys an unsolicited FETCH reply that
    # carries no UID by sequence number, which could pass for a wanted UID.
    criteria: list[Any] = ["UID", ",".join(str(u) for u in uids)]
    if undeleted:
        criteria.append("UNDELETED")
    wanted = set(uids)
    return {int(u) for u in client.search(criteria) if int(u) in wanted}


def _flags(data: dict[bytes, Any]) -> set[str]:
    return {_lower(flag) for flag in data.get(b"FLAGS") or ()}


def _compare(
    mine: dict[bytes, Any] | None, kept: dict[bytes, Any] | None, message_id: str
) -> str | None:
    """Why this pair must not be moved, or None when the keep copy holds up."""
    if mine is None:
        return "stale"
    ours = _envelope_fields(mine)
    if not message_id or ours["message_id"].casefold() != message_id.casefold():
        return "stale"  # another message now sits at that UID
    if kept is None:
        return "keep_missing"
    theirs = _envelope_fields(kept)
    if (
        theirs["message_id"].casefold() != message_id.casefold()
        or theirs["sender"].casefold() != ours["sender"].casefold()
        or _squash(theirs["subject"]) != _squash(ours["subject"])
        or not _same_moment(theirs["sent_at"], ours["sent_at"])
    ):
        return "keep_differs"
    return _compare_sizes(mine, kept)


def _compare_sizes(mine: dict[bytes, Any], kept: dict[bytes, Any]) -> str | None:
    """Whether the keep copy holds at least what the other does, by size."""
    size, keep_size = mine.get(b"RFC822.SIZE"), kept.get(b"RFC822.SIZE")
    if (
        not isinstance(size, int) or not isinstance(keep_size, int)
        or size <= 0 or keep_size <= 0
    ):
        return "size_unknown"
    if keep_size < size:  # exact: one byte smaller is smaller
        return "keep_smaller"
    unsettled = _unsettled_parts(mine, kept)
    if unsettled is None:
        # A larger total can hide a missing attachment; the parts cannot.
        return "keep_parts_differ"
    if not unsettled:
        return None
    if any(
        max(ours.size, theirs.size) > PART_BYTES_LIMIT
        for ours, theirs in unsettled
    ):
        return "keep_parts_differ"  # too large to read, so not compared
    return _CONTENT


def _unsettled_parts(
    mine: dict[bytes, Any], kept: dict[bytes, Any]
) -> list[tuple[_Leaf, _Leaf]] | None:
    """The parts whose sizes do not settle it, each with its twin.

    That is a part of which the keep copy's is the smaller, and a part
    the two store under different transfer encodings: sizes are of the
    encoded part, so there a larger one can still hold less.

    None when the two do not have the same kinds of parts in the same
    places, or either structure cannot be read.
    """
    parts = _body_parts(mine.get(b"BODYSTRUCTURE"))
    keep_parts = _body_parts(kept.get(b"BODYSTRUCTURE"))
    if (
        parts is None or keep_parts is None
        or [leaf.shape() for leaf in parts] != [leaf.shape() for leaf in keep_parts]
    ):
        return None
    return [
        (ours, theirs)
        for ours, theirs in zip(parts, keep_parts, strict=True)
        if theirs.size < ours.size or theirs.encoding != ours.encoding
    ]


@dataclass
class _Reading:
    """How one call of the check may read what parts hold."""

    memory: ContentMemory | None = None
    scope: Any = None  # names the mailbox the UIDs belong to; None: remember nothing
    spent: Callable[[], bool] | None = None
    started: bool = False


def _read_parts(
    client: Any, uid: int, keep: int, pairs: list[tuple[_Leaf, _Leaf]]
) -> tuple[str, str] | None:
    """Read the given parts of both messages and compare what they hold.

    Peeked at, so nothing is marked read. None when any of them did not
    come: nothing was seen, which is neither "the same" nor "different".
    """
    wanted = [f"BODY.PEEK[{ours.section}]" for ours, _theirs in pairs]
    got = fetch_tolerant(client, [uid, keep], wanted)
    one, other = got.get(uid) or {}, got.get(keep) or {}
    answers = [f"BODY[{ours.section}]".encode() for ours, _theirs in pairs]
    if any(one.get(name) is None or other.get(name) is None for name in answers):
        return None
    for (ours, theirs), name in zip(pairs, answers, strict=True):
        status, why = _same_content(ours, theirs, one[name], other[name])
        if status != _OK:
            return status, why
    return _OK, ""


def _content_reason(
    client: Any,
    uid: int,
    keep: int,
    mine: dict[bytes, Any],
    kept: dict[bytes, Any],
    reading: _Reading,
) -> str | None:
    """Settle a pair whose keep copy has a smaller part by what the parts hold.

    None when every such part holds the same in both. A message's content
    cannot change under one UIDVALIDITY and UID, so a verdict reached by
    reading both in full is remembered; a read that got no answer is not.
    """
    pairs = _unsettled_parts(mine, kept)
    if not pairs:
        return "keep_parts_differ"  # nothing to read is not "the same"
    key = None
    if reading.memory is not None and reading.scope is not None:
        # The sizes are part of the name, so a remembered verdict is only
        # ever used for the very parts it was reached on.
        seen = tuple((ours.section, ours.size, theirs.size) for ours, theirs in pairs)
        key = (reading.scope, uid, keep, seen)
    known = reading.memory.get(key) if reading.memory is not None else None
    if known is None:
        if reading.started and reading.spent is not None and reading.spent():
            return NOT_READ
        reading.started = True  # the first read is always made, so calls get on
        known = _read_parts(client, uid, keep, pairs)
        if known is None or known[1].endswith(_WRONG_LENGTH):
            # No answer, or not the whole part: nothing was seen, and it
            # may be a passing fault of the read. Not remembered.
            return NOT_READ
        if reading.memory is not None:
            reading.memory.put(key, known)
    # Only a plain match will do. Text that matches only once a wrong
    # encoding label is set aside (which the label tool accepts) does not:
    # here the other copy leaves the mailbox.
    if known[0] == _OK_MISLABELLED:
        return "keep_parts_differ"
    return None if known[0] == _OK else "keep_parts_differ"


def _settle_pair(
    client: Any,
    uid: int,
    keep: int,
    fetched: dict[int, dict[bytes, Any]],
    message_id: str,
    reading: _Reading,
    verdict: Verdict,
) -> None:
    """Put one pair, both of which the search found, into the verdict."""
    mine, kept = fetched.get(uid), fetched.get(keep)
    if kept is not None and "\\deleted" in _flags(kept):
        kept = None  # marked for removal since the search a moment ago
    reason = _compare(mine, kept, message_id)
    if reason == _CONTENT:
        assert mine is not None and kept is not None
        reason = _content_reason(client, uid, keep, mine, kept, reading)
        if reason is None:
            verdict.by_content.append(uid)
    if reason is not None:
        verdict.refused[uid] = reason
        return
    assert mine is not None and kept is not None
    fields = _envelope_fields(mine)
    verdict.shown[uid] = {"subject": fields["subject"], "sender": fields["sender"]}
    flags, keep_flags = _flags(mine), _flags(kept)
    if "\\flagged" in flags and "\\flagged" not in keep_flags:
        verdict.flagged_only.append(uid)
    if "\\seen" not in flags and "\\seen" in keep_flags:
        verdict.unread_only.append(uid)


def check_pairs(
    client: Any,
    pairs: dict[int, int],
    message_ids: dict[int, str],
    *,
    deleted_ok: bool = False,
    memory: ContentMemory | None = None,
    scope: Any = None,
    spent: Callable[[], bool] | None = None,
) -> Verdict:
    """Check each message against its keep copy, in the selected mailbox.

    ``pairs`` maps the UID to move to the UID to keep. Every pair that may
    not be moved comes back in ``refused`` with its reason; a pair that is
    not there is the only kind that can be moved.

    ``deleted_ok`` is for finishing an interrupted move, where the original
    may already carry the deleted flag. The keep copy never may.

    A pair whose keep copy has a smaller part, or one stored under another
    transfer encoding, is settled by reading those parts from both. ``memory`` and ``scope`` (which must name the server,
    login, mailbox and UIDVALIDITY) let a verdict reached that way be
    reused. Once ``spent`` says the time is up, pairs not yet read are
    refused as ``content_not_read``, as is one the server gave no answer
    for; without ``spent`` every pair is read.
    """
    verdict = Verdict()
    reading = _Reading(memory=memory, scope=scope, spent=spent)
    if not pairs:
        return verdict
    alive = _found(client, sorted({*pairs, *pairs.values()}), undeleted=True)
    there = _found(client, sorted(pairs), undeleted=False) if deleted_ok else alive
    ready: dict[int, int] = {}
    for uid, keep in pairs.items():
        if keep == uid:
            verdict.refused[uid] = "keep_missing"  # no other copy is named
        elif uid not in there:
            verdict.refused[uid] = "stale"
        elif keep not in alive:
            verdict.refused[uid] = "keep_missing"
        else:
            ready[uid] = keep
    if not ready:
        return verdict
    wanted = {*ready, *ready.values()}
    fetched = {
        int(uid): data
        for uid, data in fetch_tolerant(client, sorted(wanted), _FETCH_ITEMS).items()
        # Only what was asked for, and only with an envelope: anything else
        # is not proof that the message is there.
        if int(uid) in wanted and data.get(b"ENVELOPE") is not None
    }
    for uid, keep in ready.items():
        _settle_pair(
            client, uid, keep, fetched, message_ids.get(uid, ""), reading, verdict
        )
    return verdict


# ----------------------------------------------------------------- the store


@dataclass
class ListEntry:
    account: str
    destination_mailbox: str
    identity: tuple[str | None, str | None]
    total: int
    parts: list[qm.PreviewEntry]  # one per source mailbox, in list order
    expires_at: float = 0.0
    hard_deadline: float = 0.0
    lock: threading.Lock = field(default_factory=threading.Lock)


class ListStore:
    """Checked lists waiting to be moved, in memory until used or expired.

    A server restart drops them, which is the safe direction: the caller
    previews again and every row is checked again. ``inner`` is the query
    move's store, shared so both tools remember how large a step the server
    last coped with; the lists themselves are never put in it.
    """

    def __init__(
        self,
        ttl: float = PREVIEW_TTL_SECONDS,
        clock: Callable[[], float] = time.monotonic,
        inner: qm.PreviewStore | None = None,
    ) -> None:
        self.ttl = ttl
        self._clock = clock
        self.inner = inner if inner is not None else qm.PreviewStore(ttl, clock)
        # What reading parts has shown, so a commit, or the next preview of
        # a long list, does not read the same pairs again.
        self.memory = ContentMemory()
        self._entries: dict[str, ListEntry] = {}
        self._lock = threading.Lock()

    def put(self, entry: ListEntry) -> str:
        preview_id = secrets.token_urlsafe(16)
        with self._lock:
            now = self._clock()
            for key in [k for k, e in self._entries.items() if e.expires_at <= now]:
                del self._entries[key]
            entry.expires_at = now + self.ttl
            entry.hard_deadline = now + max(self.ttl, HOLD_LIMIT_SECONDS)
            self._entries[preview_id] = entry
        return preview_id

    def get(self, preview_id: str) -> ListEntry:
        with self._lock:
            entry = self._entries.get(preview_id)
            if entry is not None and entry.expires_at <= self._clock():
                del self._entries[preview_id]
                entry = None
        if entry is None:
            raise qm.PreviewNotFoundError(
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


# ------------------------------------------------------------------ preview


@dataclass
class _Tally:
    """Rows a report counts under headings, listing only the first of each."""

    counts: Counter[str] = field(default_factory=Counter)
    listed: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    truncated: bool = False

    def add(self, heading: str, mailbox: str, uid: int) -> None:
        self.counts[heading] += 1
        shown = self.listed.setdefault(heading, [])
        if len(shown) < UID_LIST_LIMIT:
            shown.append({"mailbox": mailbox, "uid": uid})
        else:
            self.truncated = True


@dataclass
class _Plan:
    """What the preview settled for one source mailbox."""

    mailbox: str
    uidvalidity: int
    keep: dict[int, int] = field(default_factory=dict)
    message_ids: dict[int, str] = field(default_factory=dict)
    pending: int = 0


@dataclass
class _Work:
    started: float
    seconds: float
    clock: Callable[[], float]
    memory: ContentMemory | None = None
    identity: tuple[Any, Any] = (None, None)
    left_out: _Tally = field(default_factory=_Tally)
    state: _Tally = field(default_factory=_Tally)
    by_content: _Tally = field(default_factory=_Tally)
    samples: list[dict[str, Any]] = field(default_factory=list)
    plans: list[_Plan] = field(default_factory=list)
    batches: int = 0
    selected: int = 0
    not_reached: int = 0
    out_of_time: bool = False

    def spent(self) -> bool:
        return self.clock() - self.started >= self.seconds


def _scope(identity: tuple[Any, Any], mailbox: str, uidvalidity: int | None) -> Any:
    """What a pair of UIDs must be named with for a verdict on it to keep."""
    if uidvalidity is None or any(part is None for part in identity):
        return None  # not known exactly: remember nothing
    return (*identity, qm._mailbox_key(mailbox), uidvalidity)


def _check_batch(client: Any, batch: list[Row], plan: _Plan, work: _Work) -> None:
    verdict = check_pairs(
        client,
        {row.uid: row.keep_uid for row in batch},
        {row.uid: row.message_id for row in batch},
        memory=work.memory,
        scope=_scope(work.identity, plan.mailbox, plan.uidvalidity),
        spent=work.spent,
    )
    for uid in verdict.by_content:
        work.by_content.add("passed", plan.mailbox, uid)
    for row in batch:
        reason = verdict.refused.get(row.uid)
        if reason == NOT_READ:
            # Not looked at, so not a finding about the mail: the next
            # preview takes it up where this one stopped.
            work.not_reached += 1
            continue
        if reason is not None:
            work.left_out.add(reason, row.mailbox, row.uid)
            continue
        plan.keep[row.uid] = row.keep_uid
        plan.message_ids[row.uid] = row.message_id
        if len(work.samples) < SAMPLE_LIMIT:
            work.samples.append({
                "mailbox": row.mailbox, "uid": row.uid, "keep_uid": row.keep_uid,
                **verdict.shown.get(row.uid, {}),
            })
    for uid in verdict.flagged_only:
        work.state.add("flagged", plan.mailbox, uid)
    for uid in verdict.unread_only:
        work.state.add("unread", plan.mailbox, uid)


def _preview_mailbox(
    client: Any, mailbox: str, group: list[Row], work: _Work
) -> _Plan | None:
    """Check one mailbox's rows. None when the mailbox itself is not usable."""
    if work.out_of_time or (work.selected and not work.batches and work.spent()):
        # The second test bounds a run of mailboxes that are all gone or
        # rebuilt, where no batch is ever checked.
        work.out_of_time = True
        work.not_reached += len(group)
        return None
    work.selected += 1
    try:
        selected = client.select_folder(mailbox, readonly=True)
    except IMAPClientAbortError:
        raise
    except IMAPClientError:
        selected = None  # renamed or removed since the list was made
    live = qm._uidvalidity(selected)
    if live is None or live != group[0].uidvalidity:
        # Rebuilt (or gone): the list's UIDs name other messages now.
        for row in group:
            work.left_out.add("stale", row.mailbox, row.uid)
        return None
    plan = _Plan(mailbox=mailbox, uidvalidity=live)
    for start in range(0, len(group), FETCH_ROWS):
        if work.batches and work.spent():
            work.out_of_time = True
            work.not_reached += len(group) - start
            break
        work.batches += 1
        _check_batch(client, group[start:start + FETCH_ROWS], plan, work)
    return plan


def _pending(
    journal_path: Path | None, identity: tuple[Any, Any], plan: _Plan
) -> int:
    """Messages an interrupted move left part-way through in this mailbox."""
    key = (*identity, qm._mailbox_key(plan.mailbox))
    return sum(
        len(record.get("uids", []))
        for record in qm.MoveJournal(journal_path).load()
        if qm._record_key(record) == key
        and record.get("uidvalidity") == plan.uidvalidity
    )


def _grouped(rows: list[Row]) -> dict[str, list[Row]]:
    """Rows by mailbox, in the order the list first names each one."""
    names: dict[str, str] = {}
    groups: dict[str, list[Row]] = {}
    for row in rows:
        name = names.setdefault(qm._mailbox_key(row.mailbox), row.mailbox)
        groups.setdefault(name, []).append(row)
    return groups


def preview(
    connector: Any,
    store: ListStore,
    *,
    account: str,
    list_file: Path | str,
    destination_mailbox: str,
    journal_path: Path | None = None,
    time_budget: float = TIME_BUDGET_SECONDS,
    clock: Callable[[], float] = time.monotonic,
    same_account: Callable[[str, str], bool] | None = None,
) -> dict[str, Any]:
    """Check every row live and hold the ones that pass. Changes nothing."""
    _reject_control_chars(destination_mailbox, "destination_mailbox")
    rows = read_list(Path(list_file), account, same_account)
    groups = _grouped(rows)
    destination = destination_mailbox.strip().casefold()
    if any(name.strip().casefold() == destination for name in groups):
        raise ValueError(
            "destination_mailbox must differ from every mailbox in the list"
        )
    identity = qm._identity(connector)
    work = _Work(
        started=clock(), seconds=time_budget, clock=clock,
        memory=store.memory, identity=identity,
    )
    with connector._session() as client:
        qm._check_server(connector, client)
        if not client.folder_exists(destination_mailbox):
            raise MailMailboxNotFoundError(
                f"destination mailbox not found: {destination_mailbox}"
            )
        for mailbox, group in groups.items():
            plan = _preview_mailbox(client, mailbox, group, work)
            if plan is not None:
                plan.pending = _pending(journal_path, identity, plan)
                work.plans.append(plan)

    to_move = sum(len(plan.keep) for plan in work.plans)
    pending = sum(plan.pending for plan in work.plans)
    result: dict[str, Any] = {
        "rows": len(rows),
        "mailboxes": len(groups),
        "to_move": to_move,
        "left_out": dict(work.left_out.counts),
        "left_out_uids": work.left_out.listed,
        "rows_not_reached": work.not_reached,
        "state_only_on_moved": {
            "flagged": work.state.listed.get("flagged", []),
            "unread": work.state.listed.get("unread", []),
        },
        "passed_by_content": work.by_content.listed.get("passed", []),
        "samples": work.samples,
        "preview_id": None,
    }
    if work.left_out.truncated or work.state.truncated or work.by_content.truncated:
        result["lists_truncated_at"] = UID_LIST_LIMIT
    if pending:
        # An earlier call left chunks part-way through. An id is issued even
        # with nothing else to move: the commit is what settles them.
        result["interrupted_pending"] = pending
    if not to_move and not pending:
        return result
    parts = [
        qm.PreviewEntry(
            account=account,
            source_mailbox=plan.mailbox,
            destination_mailbox=destination_mailbox,
            uidvalidity=plan.uidvalidity,
            total=len(plan.keep),
            selector={"tool": "move_by_list", "list_file": str(list_file)},
            expires_at=0.0,
            remaining=sorted(plan.keep),
            identity=identity,
            chunk_size=store.inner.chunk_size_for(identity),
            keep=plan.keep,
            message_ids=plan.message_ids,
        )
        for plan in work.plans
        if plan.keep or plan.pending
    ]
    result["preview_id"] = store.put(ListEntry(
        account=account,
        destination_mailbox=destination_mailbox,
        identity=identity,
        total=to_move,
        parts=parts,
    ))
    result["expires_in_seconds"] = int(store.ttl)
    result["max_per_commit_call"] = qm.MAX_PER_CALL
    result["commit_time_budget_seconds"] = int(time_budget)
    return result


# ------------------------------------------------------------------- commit


def _checker(
    part: qm.PreviewEntry, memory: ContentMemory | None = None
) -> Callable[[Any, list[int]], dict[int, str]]:
    """The check a chunk of this mailbox gets immediately before it moves.

    Whether both copies are still there is asked again every time. What
    their parts hold, where the preview had to read it, is taken from
    ``memory`` when it is there (it cannot have changed) and read again
    when it is not; a chunk is small, so that reading is not cut short.
    """
    scope = _scope(part.identity, part.source_mailbox, part.uidvalidity)

    def check(client: Any, uids: list[int]) -> dict[int, str]:
        return check_pairs(
            client,
            {uid: part.keep[uid] for uid in uids},
            {uid: part.message_ids[uid] for uid in uids},
            memory=memory,
            scope=scope,
        ).refused

    return check


@dataclass
class _Totals:
    moved: int = 0
    gone: int = 0
    resumed: int = 0
    held: int = 0
    unconfirmed: int = 0
    waiting: int = 0
    slowest: float = 0.0
    slow: bool = False
    unverified: bool = False
    error: str | None = None
    receipt_error: str | None = None
    left_out: _Tally = field(default_factory=_Tally)
    mailboxes: list[dict[str, Any]] = field(default_factory=list)

    def take(self, part: qm.PreviewEntry, out: dict[str, Any]) -> None:
        refused: dict[int, str] = out.pop("refused", {})
        for uid, reason in refused.items():
            self.left_out.add(reason, part.source_mailbox, uid)
        self.moved += out["moved"]
        self.gone += out["already_gone"]
        self.resumed += out.get("resumed", 0)
        self.held += out.get("held_back_uncertain", 0)
        self.unconfirmed += out.get("moved_unconfirmed", 0)
        self.waiting += out.get("awaiting_copy_check", 0)
        self.slowest = max(self.slowest, out.get("slowest_chunk_seconds", 0.0))
        self.slow = self.slow or bool(out.get("server_slow"))
        self.unverified = self.unverified or bool(out.get("remaining_unverified"))
        self.error = out.get("error", self.error)
        self.receipt_error = out.get("receipt_error", self.receipt_error)
        self.mailboxes.append({
            "mailbox": part.source_mailbox,
            "moved": out["moved"],
            "left_out_now": len(refused),
            "remaining": len(part.remaining),
            "outcome": out["outcome"],
        })


def _run_parts(
    connector: Any,
    store: ListStore,
    entry: ListEntry,
    preview_id: str,
    receipts_path: Path | None,
    journal: qm.MoveJournal,
    time_budget: float,
    clock: Callable[[], float],
) -> _Totals:
    """Work through the mailboxes in turn until done, out of time or failing."""
    totals = _Totals()
    started = clock()
    left = time_budget
    attempted = False
    while entry.parts:
        part = entry.parts[0]
        if attempted:
            left = time_budget - (clock() - started)
            if left <= 0:
                break
        first, attempted = not attempted, True
        try:
            out = qm._commit_locked(
                connector, store.inner, part, preview_id, part.total,
                receipts_path, journal, left, clock,
                check=_checker(part, store.memory),
            )
        except qm.SelectionStaleError:
            # This mailbox was rebuilt since the preview. Its rows stay where
            # they are; the other mailboxes are not affected.
            for uid in part.remaining:
                totals.left_out.add("stale", part.source_mailbox, uid)
            entry.parts.pop(0)
            continue
        except Exception as exc:  # noqa: BLE001 - reported with the counts so far
            if first:
                raise  # nothing done yet: report the refusal as it is
            # Earlier mailboxes were worked on: their counts must not be
            # replaced by an error that reads as "nothing happened".
            totals.error = str(exc) or type(exc).__name__
            break
        totals.take(part, out)
        if out["outcome"] != "complete":
            break
        entry.parts.pop(0)
    return totals


def commit(
    connector: Any,
    store: ListStore,
    *,
    preview_id: str,
    max_count: int,
    receipts_path: Path | None = None,
    journal_path: Path | None = None,
    time_budget: float = TIME_BUDGET_SECONDS,
    clock: Callable[[], float] = time.monotonic,
) -> dict[str, Any]:
    """Move the next slice of a previewed list. Repeat until ``complete``."""
    entry = store.get(preview_id)
    if not entry.lock.acquire(blocking=False):
        raise qm.CommitInProgressError(
            "another commit call is still working on this preview; wait "
            "for it to finish, then preview again to see what is left"
        )
    try:
        if entry.total > max_count:
            raise qm.PreviewTooLargeError(
                f"the preview holds {entry.total} messages, above max_count="
                f"{max_count}; nothing was moved"
            )
        if qm._identity(connector) != entry.identity:
            store.discard(preview_id)
            raise qm.SelectionStaleError(
                "the account now resolves to a different server or login than "
                "the one previewed; nothing was moved. Preview again."
            )
        totals = _run_parts(
            connector, store, entry, preview_id, receipts_path,
            qm.MoveJournal(journal_path), time_budget, clock,
        )
        return _commit_report(store, entry, preview_id, totals)
    finally:
        entry.lock.release()


def _commit_report(
    store: ListStore, entry: ListEntry, preview_id: str, totals: _Totals
) -> dict[str, Any]:
    remaining = sum(len(part.remaining) for part in entry.parts)
    result: dict[str, Any] = {
        "moved": totals.moved,
        "already_gone": totals.gone,
        "left_out_now": dict(totals.left_out.counts),
        "left_out_now_uids": totals.left_out.listed,
        "remaining": remaining,
        "total": entry.total,
        "mailboxes": totals.mailboxes,
    }
    optional: dict[str, Any] = {
        "resumed": totals.resumed,
        "held_back_uncertain": totals.held,
        "moved_unconfirmed": totals.unconfirmed,
        "awaiting_copy_check": totals.waiting,
        "remaining_unverified": totals.unverified,
        "error": totals.error,
        "receipt_error": totals.receipt_error,
    }
    result.update({key: value for key, value in optional.items() if value})
    if totals.left_out.truncated:
        result["lists_truncated_at"] = UID_LIST_LIMIT
    if totals.moved:
        result["slowest_chunk_seconds"] = totals.slowest
    if totals.slow:
        result["server_slow"] = True
        result["retry_after_seconds"] = int(qm.COPY_GRACE_SECONDS)
    if totals.error is not None:
        result["outcome"] = "failed"
    elif entry.parts:
        result["outcome"] = "more"
    else:
        result["outcome"] = "complete"
    if result["outcome"] == "complete":
        store.discard(preview_id)
    else:
        store.touch(preview_id)
    return result
