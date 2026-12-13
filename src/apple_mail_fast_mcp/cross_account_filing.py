"""File messages from one account into a mailbox of another (fork-local).

Mail's own cross-account move is a copy followed by a remove, done on Mail's
schedule. Cut off partway (a timeout, a slow upload) it has left a message
in neither place the owner looks, and its built-in check cannot tell: it
compares only the folder's last name and treats "cannot read the message's
folder" as arrival.

So this module never asks Mail to move. For each message, on its own:

1. Look on the destination's server. If the message is already there, no
   second copy is made.
2. Record the copy request on disk, unless one is already recorded (then
   only look for its arrival), and ask Mail to **copy** it into the
   destination mailbox. A client that gives up on a slow call and calls
   again finds the record, whichever server process answers.
3. Wait until the destination's server shows the copy. Only that counts.
4. Only then take the original out of the source folder, and only where
   that cannot delete anything: on a Gmail-hosted account, by removing the
   folder's label, which leaves the message in All Mail.

Every message gets a state. "Could not check" is ``unknown``, never a
verdict, and each state describes the servers as they answered at that
moment.
"""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import threading
import time
from collections import Counter
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

from .exceptions import (
    MailAccountNotFoundError,
    MailAnchorLookupIncompleteError,
    MailError,
    MailImapRequiredError,
    MailKeychainEntryNotFoundError,
    MailMailboxNotFoundError,
)
from .imap_connector import ImapConnector, _bracket_message_id, _reject_control_chars
from .imap_fetch import fetch_tolerant
from .mail_connector import (
    _IMAP_FALLBACK_EXCS,
    _MAILBOX_RESOLVER_HANDLERS,
    _wrap_with_timeout,
)
from .utils import (
    applescript_account_clause,
    escape_applescript_string,
    sanitize_input,
)

# How long to wait for a copy Mail accepted to show on the destination's
# server: CONFIRM_ATTEMPTS looks, CONFIRM_WAIT_SECONDS apart.
CONFIRM_ATTEMPTS = 5
CONFIRM_WAIT_SECONDS = 2.0

# One call stops starting new messages after this long, so the caller gets
# its answer while it is still listening. The rest are reported
# ``not_attempted``; calling again carries on.
TIME_BUDGET_SECONDS = 40.0

# After Mail has been asked for a copy that the server does not show yet,
# the same message is not copied into the same mailbox again for this long.
# A large message can take longer to upload than one call waits; copying it
# again on the retry would leave two.
COPY_HOLD_SECONDS = 900.0

FILED = "filed"
ALREADY = "already_in_destination"
NOT_REMOVED = "filed_source_not_removed"
NOT_VISIBLE = "copied_not_visible_yet"
NOT_FOUND = "not_found_in_source"
FAILED = "failed"
UNKNOWN = "unknown"
NOT_ATTEMPTED = "not_attempted"

_ARCHIVED = "archived"
_GONE = "not_in_source_folder"
_LEFT = "left_in_place"

_NOT_THERE = "NOTFOUND"
_NO_ID = "NOMESSAGEID"

# The only AppleScript errors that mean "no such message": -1719 (invalid
# index) and -1728 (no such object). Anything else, a timeout included, is
# raised, so that "Mail did not answer" is never reported as "not there".
_FIND_MESSAGE = (
    "            set matched to false\n"
    "            try\n"
    "                set msg to first message of sourceMb whose id is {internal_id}\n"
    "                set matched to true\n"
    "            on error errText number errNumber\n"
    "                if errNumber is not -1719 and errNumber is not -1728 then\n"
    "                    error errText number errNumber\n"
    "                end if\n"
    "            end try\n"
    '            if not matched then return "' + _NOT_THERE + '"'
)

# Everything that means "the server did not answer the question".
_CHECK_FAILED: tuple[type[Exception], ...] = (
    *_IMAP_FALLBACK_EXCS,
    MailAnchorLookupIncompleteError,
    MailImapRequiredError,
)
_LOOKUP_FAILED: tuple[type[Exception], ...] = (MailError, *_CHECK_FAILED)

# Raised while the script is still finding its account and mailboxes, which
# comes before the copy.
_REFUSED_BEFORE_COPY: tuple[type[Exception], ...] = (
    MailAccountNotFoundError,
    MailMailboxNotFoundError,
)

Connect = Callable[[Any, str], Any]


HOLD_FILE = "cross_account_copy_requests.json"


def _hold_path() -> Path:
    """Where copy requests are kept: the app's data directory, resolved now."""
    home = os.environ.get("APPLE_MAIL_MCP_HOME")
    return (Path(home) if home else Path.home() / ".apple_mail_mcp") / HOLD_FILE


class HoldUnreadable(Exception):
    """The record of earlier copy requests could not be read or written."""


Key = tuple[str, str, str]


class CopyRequests:
    """Copies Mail was asked for and no server has shown yet.

    Kept on disk, under a file lock, so that every caller sees them: a call
    made while an earlier one is still waiting on Mail, another server
    process, and this server after a restart. A client that gave up on a
    slow call and called again used to see none of them, and copied again.
    """

    def __init__(
        self,
        clock: Callable[[], float] = time.time,
        path: Callable[[], Path] = _hold_path,
    ) -> None:
        self._clock = clock
        self._path = path
        self._lock = threading.Lock()

    @contextlib.contextmanager
    def _held(self) -> Iterator[dict[Key, float]]:
        """The live requests, locked; changes are written back on exit."""
        path = self._path()
        with self._lock:
            try:
                path.parent.mkdir(parents=True, exist_ok=True)
                with open(path.with_suffix(".lock"), "w") as lock:
                    fcntl.flock(lock, fcntl.LOCK_EX)
                    try:
                        asked = self._read(path)
                        before = dict(asked)
                        now = self._clock()
                        for key, at in list(asked.items()):
                            # A request is let go after the hold, or when its
                            # time is that far ahead (the clock was set back).
                            if abs(now - at) >= COPY_HOLD_SECONDS:
                                del asked[key]
                        yield asked
                        if asked != before:
                            self._write(path, asked)
                    finally:
                        fcntl.flock(lock, fcntl.LOCK_UN)
            except OSError as exc:
                raise HoldUnreadable(f"{path}: {exc}") from exc

    @staticmethod
    def _read(path: Path) -> dict[Key, float]:
        try:
            raw = path.read_bytes()
        except FileNotFoundError:
            return {}
        try:
            rows = json.loads(raw.decode("utf-8"))
            return {
                (str(r["server"]), str(r["mailbox"]), str(r["message_id"])): float(r["at"])
                for r in rows
            }
        except (ValueError, TypeError, KeyError) as exc:
            raise HoldUnreadable(
                f"{path} could not be read ({exc}). It records copies Mail was "
                "asked for and the destination does not show yet; without it a "
                "copy still on its way could be made twice. Check the "
                "destination by hand, then remove the file."
            ) from exc

    @staticmethod
    def _write(path: Path, asked: dict[Key, float]) -> None:
        rows = [
            {"server": k[0], "mailbox": k[1], "message_id": k[2], "at": at}
            for k, at in sorted(asked.items())
        ]
        part = path.with_suffix(".part")
        with open(part, "w", encoding="utf-8") as handle:
            handle.write(json.dumps(rows, indent=1))
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(part, path)

    def reserve(self, key: Key) -> float | None:
        """Record a copy request, in the same step as looking for one.

        Returns None when this caller may ask Mail for the copy (and the
        request is now recorded), or the seconds since an earlier request
        for it, which this caller must not repeat.
        """
        with self._held() as asked:
            at = asked.get(key)
            now = self._clock()
            if at is not None:
                return max(0.0, now - at)
            asked[key] = now
            return None

    def restamp(self, key: Key) -> None:
        """Start the hold again from now: Mail has just been asked."""
        with self._held() as asked:
            asked[key] = self._clock()

    def clear(self, key: Key) -> None:
        """Let go of a request Mail was never asked for.

        A copy that arrived is not cleared: its hold simply runs out. The
        destination is looked at before the hold anyway, and clearing it
        could let a call that looked a moment before the copy showed make
        a second one.
        """
        with self._held() as asked:
            asked.pop(key, None)


_COPY_REQUESTS = CopyRequests()


def _identity(host: str, login: str) -> tuple[str, str]:
    """One server login, however it is spelled.

    Gmail answers on two host names and two domains, and ignores dots in
    the part before the @.
    """
    host = host.strip().casefold().replace("googlemail.com", "gmail.com")
    login = login.strip().casefold()
    local, at, domain = login.rpartition("@")
    if at and domain in ("gmail.com", "googlemail.com"):
        login = f"{local.replace('.', '')}@gmail.com"
    return host, login


def connector_for(mail: Any, account: str) -> ImapConnector:
    """An IMAP connector for ``account``; refuses when IMAP is not set up."""
    host, port, email = mail._resolve_imap_config(account)
    if not host:
        raise MailImapRequiredError(
            f"IMAP is not set up for {account!r}. Run "
            f"`apple-mail-fast-mcp setup-imap --account <name>`."
        )
    password = mail._get_imap_password_with_fallback(account, email)
    return ImapConnector(host, port, email, password, pool=mail._imap_pool)


def same_account(mail: Any, one: str, other: str) -> bool:
    """Whether two account references (names or UUIDs) are one account.

    Equal text is the same account. Otherwise the two are the same only when
    both resolve to the same IMAP server and login. Anything unresolved is
    treated as different, which sends the call down the careful path.
    """
    if one.strip().casefold() == other.strip().casefold():
        return True
    try:
        first = mail._resolve_imap_config(one)
        second = mail._resolve_imap_config(other)
    except Exception:
        return False
    if not (first[0] and first[2] and second[0] and second[2]):
        return False
    return _identity(first[0], first[2]) == _identity(second[0], second[2])


def _present(connector: Any, mailbox: str, rfc_id: str) -> bool:
    """Whether ``mailbox`` on this server holds the Message-ID right now, on
    a message not marked deleted.

    The search is for ``<id>`` first. A header written another way (no
    angle brackets) is not found by that, and a retry would copy the
    message again, so the bare id is searched next; what that finds counts
    only if its Message-ID is this one. Raises when the server did not
    answer; empty searches are the only "no".
    """
    with connector._session() as client:
        client.select_folder(mailbox, readonly=True)
        if client.search(["UNDELETED", "HEADER", "Message-ID", _bracket_message_id(rfc_id)]):
            return True
        bare = rfc_id.strip().strip("<>")
        hits = client.search(["UNDELETED", "HEADER", "Message-ID", bare])
        if not hits:
            return False
        for data in fetch_tolerant(client, hits, [b"ENVELOPE"]).values():
            raw = getattr(data.get(b"ENVELOPE"), "message_id", None)
            # Exact: only the server's own search ignores case.
            if isinstance(raw, bytes) and (
                raw.decode("utf-8", "replace").strip().strip("<>") == bare
            ):
                return True
        return False


def _mailbox_refs(
    source_account: str, source_mailbox: str, account: str, destination_mailbox: str
) -> str:
    source = escape_applescript_string(sanitize_input(source_mailbox))
    destination = escape_applescript_string(sanitize_input(destination_mailbox))
    return (
        f"            set sourceMb to my resolveMailbox("
        f'{applescript_account_clause(source_account)}, "{source}")\n'
        f"            set destMailbox to my resolveMailbox("
        f'{applescript_account_clause(account)}, "{destination}")'
    )


def _script(mail: Any, body: str) -> str:
    return f"{_MAILBOX_RESOLVER_HANDLERS}\n" + _wrap_with_timeout(
        f'tell application "Mail"\n{body}\n        end tell', timeout=mail.timeout
    )


class _NoMessageId(Exception):
    """The message exists but has no Message-ID, so it cannot be confirmed."""


def _read_message_id(
    mail: Any, internal_id: str, source_account: str, source_mailbox: str
) -> str | None:
    """The RFC Message-ID of the message with this Mail id.

    None means Mail says there is no such message. A message without a
    Message-ID raises ``_NoMessageId``: copying it could never be confirmed,
    and every retry would add another copy.
    """
    source = escape_applescript_string(sanitize_input(source_mailbox))
    answer = mail._run_applescript(_script(mail, (
        f"            set sourceMb to my resolveMailbox("
        f'{applescript_account_clause(source_account)}, "{source}")\n'
        f"{_FIND_MESSAGE.format(internal_id=internal_id)}\n"
        f"            set rfcId to message id of msg\n"
        f'            if rfcId is missing value then return "{_NO_ID}"\n'
        f'            if (rfcId as text) is "" then return "{_NO_ID}"\n'
        f"            return rfcId as text"
    ))).strip()
    if answer == _NOT_THERE:
        return None
    rfc_id = str(answer).strip().strip("<>")
    if not rfc_id or answer == _NO_ID or rfc_id == "missing value":
        raise _NoMessageId
    return rfc_id


def _copy(
    mail: Any, internal_id: str, *, source_account: str, source_mailbox: str,
    account: str, destination_mailbox: str,
) -> str:
    """Ask Mail to copy one message. Copies; never moves or deletes."""
    refs = _mailbox_refs(source_account, source_mailbox, account, destination_mailbox)
    return str(mail._run_applescript(_script(mail, (
        f"{refs}\n"
        f"{_FIND_MESSAGE.format(internal_id=internal_id)}\n"
        f"            duplicate msg to destMailbox\n"
        f'            return "COPIED"'
    )))).strip()


def _await_arrival(
    destination: Any, mailbox: str, rfc_id: str, wait: Callable[[float], None]
) -> bool:
    for attempt in range(CONFIRM_ATTEMPTS):
        if attempt:
            wait(CONFIRM_WAIT_SECONDS)
        if _present(destination, mailbox, rfc_id):
            return True
    return False


def _gmail_label(mailbox: str) -> str | None:
    """The label a Gmail folder stands for, or None for one never touched."""
    if mailbox.strip().upper() == "INBOX":
        return "\\Inbox"
    if mailbox.startswith("["):
        # [Gmail]/Sent Mail, [Gmail]/All Mail and the like are views of the
        # account, not labels the owner put on the message.
        return None
    return mailbox


def _release_original(
    mail: Any, rfc_id: str, source_account: str, source_mailbox: str, connect: Connect
) -> tuple[str, str]:
    """Take the original out of the source folder where that deletes nothing.

    Returns ``(_ARCHIVED | _GONE | _LEFT, why)``. Only called after the copy
    is confirmed on the destination's server. Any doubt leaves the original.
    """
    criteria = ["HEADER", "Message-ID", _bracket_message_id(rfc_id)]
    try:
        source = connect(mail, source_account)
        with source._session() as client:
            client.select_folder(source_mailbox, readonly=True)
            in_folder = client.search(criteria)
            if not in_folder:
                return _GONE, ""
            if len(in_folder) != 1:
                return _LEFT, (
                    f"The original was left in place: {len(in_folder)} messages "
                    f"in {source_mailbox!r} carry this Message-ID, and only one "
                    "was copied."
                )
            if not ImapConnector._has_capability(client, b"X-GM-EXT-1"):
                return _LEFT, (
                    "The original was left in place: only on a Gmail-hosted "
                    "account can it be taken out of a folder without deleting it."
                )
            label = _gmail_label(source_mailbox)
            if label is None:
                return _LEFT, (
                    f"The original was left in place: {source_mailbox!r} is a "
                    f"Gmail system folder, not a label."
                )
            all_mail = ImapConnector._find_all_mail_folder(client)
            if all_mail is None:
                return _LEFT, (
                    "The original was left in place: Gmail's All Mail folder is "
                    "not shown over IMAP, so the label cannot be removed safely."
                )
            fetched = fetch_tolerant(client, in_folder, [b"X-GM-MSGID"])
            gmail_id = (fetched.get(in_folder[0]) or {}).get(b"X-GM-MSGID")
            if not isinstance(gmail_id, int):
                return _LEFT, (
                    "The original was left in place: Gmail did not give its "
                    "id for the message, so it could not be matched in All Mail."
                )
            client.select_folder(all_mail)
            uids = client.search(["X-GM-MSGID", gmail_id])
            if len(uids) != 1:
                return _LEFT, (
                    "The original was left in place: it could not be matched "
                    "to exactly one message in All Mail."
                )
            client.remove_gmail_labels(uids, [label], silent=True)
            client.select_folder(source_mailbox, readonly=True)
            if client.search(criteria):
                return _LEFT, (
                    "The copy is confirmed, but the original is still in "
                    f"{source_mailbox!r} after the label was removed."
                )
            return _ARCHIVED, "The original is out of the source folder and still in All Mail."
    except Exception as exc:  # whatever went wrong, the original stays
        return _LEFT, (
            "The copy is confirmed; the original could not be taken out of "
            f"{source_mailbox!r} ({type(exc).__name__}: {exc})."
        )


def _is_number(text: str) -> bool:
    return text.isascii() and text.isdigit()


def _timed_out(script_error: str) -> bool:
    """Whether Mail was cut off, by this server's timer or by its own."""
    text = script_error.lower()
    return any(sign in text for sign in ("timeout", "timed out", "-1712"))


def _not_arrived(script_error: str) -> tuple[str, str]:
    """State and wording for a copy the destination's server does not show."""
    if _timed_out(script_error):
        # Mail may still finish a copy after the script is cut off.
        return UNKNOWN, (
            f"Mail did not answer in time ({script_error}). The copy "
            "may still complete; the destination's server does not "
            "show it as of now. The original was not touched. Call "
            "again later; a copy that arrived is not made twice."
        )
    if script_error:
        return FAILED, (
            f"Mail did not complete the copy ({script_error}) and the "
            "destination's server does not show it as of now. The "
            "original was not touched. In case a copy is still on its way, "
            f"it is not copied again for {int(COPY_HOLD_SECONDS // 60)} "
            "minutes; calling again before then only checks whether it "
            "arrived."
        )
    return NOT_VISIBLE, (
        "Mail accepted the copy, but the destination's server does not "
        "show it yet. The original was not touched. Do not copy it by "
        "another route; call again later to finish."
    )


def _hold_key(destination: Any, account: str, mailbox: str, rfc_id: str) -> Key:
    """One copy request, named by the destination's server login (however
    the account was spelled in the call), mailbox and Message-ID."""
    server = _server_identity(destination)
    return (
        "\n".join(server) if server else account.strip().casefold(),
        mailbox,
        rfc_id.strip().strip("<>").casefold(),
    )


def _copy_and_confirm(
    mail: Any, rfc_id: str, internal: str | None, *, source_account: str,
    source_mailbox: str, account: str, destination_mailbox: str,
    destination: Any, wait: Callable[[float], None], requests: CopyRequests,
) -> tuple[str, str] | None:
    """Copy one message and wait for the server to show it.

    None means the copy is confirmed. Otherwise the state and wording to
    report; the original has not been touched.
    """
    key = _hold_key(destination, account, destination_mailbox, rfc_id)
    script_error = ""
    try:
        # Looked for and recorded in one step, before Mail is asked: a call
        # that comes in while this one waits on Mail must find it.
        held = requests.reserve(key)
    except HoldUnreadable as exc:
        return UNKNOWN, f"Nothing was copied: {exc}"
    if held is None:
        asked = False
        try:
            if internal is None:
                try:
                    internal = mail.find_message_by_message_id(
                        rfc_id, account=source_account, source_mailbox=source_mailbox
                    )
                except _LOOKUP_FAILED as exc:
                    return UNKNOWN, f"The source could not be checked; nothing was copied ({exc})."
                if internal is None:
                    return NOT_FOUND, ""
                if not _is_number(str(internal)):
                    return UNKNOWN, "Mail returned an id that is not a number; nothing was copied."
            asked = True
            try:
                answer = _copy(
                    mail, str(internal), source_account=source_account,
                    source_mailbox=source_mailbox, account=account,
                    destination_mailbox=destination_mailbox,
                )
            except _REFUSED_BEFORE_COPY as exc:
                # Mail never reached the copy, so there is nothing to wait for.
                asked = False
                return FAILED, (
                    f"Mail could not start the copy ({exc}). Nothing was copied "
                    "and the original was not touched."
                )
            except MailError as exc:
                # The copy may or may not have gone through. The server
                # decides, and the request stays recorded: an error does not
                # prove that no copy is on its way.
                answer, script_error = "", str(exc)
            if answer == _NOT_THERE:
                asked = False
                return NOT_FOUND, ""
            # The copy script can take as long as Mail's timeout; the hold
            # runs from when Mail answered, not from before the lookup.
            with contextlib.suppress(HoldUnreadable):
                requests.restamp(key)
        finally:
            if not asked:
                with contextlib.suppress(HoldUnreadable):
                    requests.clear(key)

    try:
        arrived = _await_arrival(destination, destination_mailbox, rfc_id, wait)
    except _CHECK_FAILED as exc:
        return UNKNOWN, (
            "A copy was requested, but the destination could not be checked "
            f"afterwards ({type(exc).__name__}: {exc}). The original was not "
            "touched. Call again later; a copy that arrived is not made twice."
        )
    if arrived:
        return None
    if held is not None:
        return NOT_VISIBLE, (
            f"A copy was requested {int(held)} seconds ago and the "
            "destination's server still does not show it. It was not copied "
            "again, so that a slow upload cannot leave two. The original was "
            f"not touched. Call again later; after {int(COPY_HOLD_SECONDS // 60)} "
            "minutes without it showing, a new copy is made."
        )
    return _not_arrived(script_error)


def _file_one(
    mail: Any, given: str, *, source_account: str, source_mailbox: str,
    account: str, destination_mailbox: str, destination: Any,
    connect: Connect, wait: Callable[[float], None], requests: CopyRequests,
) -> dict[str, Any]:
    row: dict[str, Any] = {"message_id": given}

    def done(state: str, detail: str = "", source: str | None = None) -> dict[str, Any]:
        row["state"] = state
        if source is not None:
            row["source"] = source
        if detail:
            row["detail"] = detail
        return row

    # Which message is it? A Mail id has no Message-ID to look up, so read it.
    internal: str | None = None
    if "@" in given:
        rfc_id = given.strip().strip("<>")
    else:
        internal = given.strip()
        if not _is_number(internal):
            return done(UNKNOWN, "Not a Message-ID and not a Mail id; nothing was copied.")
        try:
            read = _read_message_id(mail, internal, source_account, source_mailbox)
        except _NoMessageId:
            return done(UNKNOWN, (
                "The message has no Message-ID, so a copy could never be "
                "confirmed; nothing was copied."
            ))
        except MailError as exc:
            return done(UNKNOWN, f"Could not read the message; nothing was copied ({exc}).")
        if read is None:
            return done(NOT_FOUND)
        rfc_id = read
        row["rfc_message_id"] = rfc_id

    # Is it already in the destination? Then never copy it a second time.
    try:
        already = _present(destination, destination_mailbox, rfc_id)
    except _CHECK_FAILED as exc:
        return done(UNKNOWN, (
            "The destination could not be checked, so nothing was copied "
            f"({type(exc).__name__}: {exc})."
        ))

    if not already:
        stopped = _copy_and_confirm(
            mail, rfc_id, internal, source_account=source_account,
            source_mailbox=source_mailbox, account=account,
            destination_mailbox=destination_mailbox, destination=destination,
            wait=wait, requests=requests,
        )
        if stopped is not None:
            return done(*stopped)

    released, why = _release_original(mail, rfc_id, source_account, source_mailbox, connect)
    if released == _LEFT:
        return done(NOT_REMOVED, why, _LEFT)
    return done(ALREADY if already else FILED, why, released)


def _server_identity(connector: Any) -> tuple[str, str] | None:
    host = getattr(connector, "_host", None)
    login = getattr(connector, "_email", None)
    if not (isinstance(host, str) and isinstance(login, str) and host and login):
        return None
    return _identity(host, login)


def _refuse_one_account(
    mail: Any, source_account: str, account: str, destination: Any, connect: Connect
) -> None:
    """Refuse when the two accounts are one server login.

    Otherwise "already in the destination" could be the original itself,
    and releasing the original would take it out of the very folder it was
    meant to be filed in.
    """
    try:
        source = connect(mail, source_account)
    except (MailImapRequiredError, MailKeychainEntryNotFoundError):
        # No IMAP for the source, so nothing is ever removed from it.
        return
    except Exception as exc:
        raise MailImapRequiredError(
            f"Could not check whether {source_account!r} and {account!r} are "
            f"one account, so nothing was copied ({type(exc).__name__}: {exc})."
        ) from exc
    one, other = _server_identity(source), _server_identity(destination)
    if one is not None and one == other:
        raise ValueError(
            f"{source_account!r} and {account!r} are the same account. Use an "
            "ordinary move: pass the account once, with source_mailbox."
        )


def file_messages(
    mail: Any,
    message_ids: list[str],
    *,
    source_account: str,
    source_mailbox: str,
    account: str,
    destination_mailbox: str,
    connect: Connect = connector_for,
    wait: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
    time_budget: float = TIME_BUDGET_SECONDS,
    requests: CopyRequests | None = None,
) -> dict[str, Any]:
    """File each message into ``destination_mailbox`` of ``account``.

    Returns ``{"outcomes": [...], "counts": {state: n}}`` with one outcome
    per id, in order. Raises only for what makes the whole call impossible:
    the destination's account has no IMAP (arrivals could not be confirmed)
    or the destination mailbox does not exist.
    """
    if not message_ids:
        return {"outcomes": [], "counts": {}}
    for name, value in (
        ("source_mailbox", source_mailbox),
        ("destination_mailbox", destination_mailbox),
    ):
        _reject_control_chars(value, name)

    destination = connect(mail, account)
    _refuse_one_account(mail, source_account, account, destination, connect)
    try:
        with destination._session() as client:
            exists = client.folder_exists(destination_mailbox)
    except _IMAP_FALLBACK_EXCS as exc:
        raise MailImapRequiredError(
            f"The server for {account!r} could not be reached to confirm "
            f"arrivals, so nothing was copied ({type(exc).__name__}: {exc})."
        ) from exc
    if not exists:
        raise MailMailboxNotFoundError(
            f"Mailbox {destination_mailbox!r} does not exist in {account!r}."
        )

    if requests is None:
        requests = _COPY_REQUESTS
    started = clock()
    outcomes: list[dict[str, Any]] = []
    for position, given in enumerate(message_ids):
        if position and clock() - started >= time_budget:
            outcomes.append({
                "message_id": given,
                "state": NOT_ATTEMPTED,
                "detail": "Not started: this call ran out of time. Call again with it.",
            })
            continue
        try:
            row = _file_one(
                mail, given, source_account=source_account,
                source_mailbox=source_mailbox, account=account,
                destination_mailbox=destination_mailbox, destination=destination,
                connect=connect, wait=wait, requests=requests,
            )
        except Exception as exc:  # one message's fault must not lose the rest
            row = {
                "message_id": given,
                "state": UNKNOWN,
                "detail": (
                    f"Stopped by an unexpected error ({type(exc).__name__}: "
                    f"{exc}). The original is only ever removed after a "
                    "confirmed copy; call again to see where this one stands."
                ),
            }
        outcomes.append(row)
    counts = Counter(row["state"] for row in outcomes)
    return {"outcomes": outcomes, "counts": dict(counts)}


__all__ = ["file_messages", "same_account", "connector_for"]
