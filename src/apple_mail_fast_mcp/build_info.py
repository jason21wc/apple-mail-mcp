"""Which commit the running server was started from, and whether the code on
disk has moved on since.

Fork-local. The version number does not change between merges to the fork,
so it cannot tell a caller whether the server it is talking to has the
change it wants to use. The checkout's commit can: it is read once when the
server starts and again when asked, and a difference means the server needs
a restart to pick up what is on disk.

The commit is read from the checkout's own files, with no ``git``
subprocess: this runs on ``list_accounts``, the first call of most sessions,
and must not be able to hang. Anything unexpected reads as ``"unknown"``,
which is never reported as up to date.

Limit: commits are compared, so an edit that has not been committed is not
noticed.
"""

from __future__ import annotations

import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import __version__

UNKNOWN = "unknown"
SHORT = 12
"""Characters of the commit that are reported."""

_READ_LIMIT = 4096
_PACKED_LINE_LIMIT = 100_000
_SHA = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")


def _first_line(path: Path) -> str:
    with path.open(encoding="utf-8", errors="replace") as handle:
        return handle.read(_READ_LIMIT).split("\n", 1)[0].strip()


def _sha(text: str) -> str:
    return text[:SHORT] if _SHA.fullmatch(text) else UNKNOWN


def _git_directories(root: Path) -> tuple[Path, Path] | None:
    """This checkout's own git directory and the one its refs are shared from.

    They are the same in an ordinary checkout. In a worktree ``.git`` is a
    file naming a per-worktree directory, which names the shared one.
    """
    marker = root / ".git"
    if marker.is_dir():
        return marker, marker
    if not marker.is_file():
        return None
    line = _first_line(marker)
    if not line.startswith("gitdir:"):
        return None
    own = (root / line[len("gitdir:"):].strip()).resolve()
    common = own
    pointer = own / "commondir"
    if pointer.is_file():
        common = (own / _first_line(pointer)).resolve()
    return own, common


def _packed(common: Path, ref: str) -> str:
    packed = common / "packed-refs"
    if not packed.is_file():
        return UNKNOWN
    with packed.open(encoding="utf-8", errors="replace") as handle:
        for number, line in enumerate(handle):
            if number >= _PACKED_LINE_LIMIT:
                break
            sha, _, name = line.strip().partition(" ")
            if name == ref:
                return _sha(sha)
    return UNKNOWN


def _resolve(own: Path, common: Path, head: str) -> str:
    if not head.startswith("ref:"):
        return _sha(head)  # a detached HEAD holds the commit itself
    ref = head[len("ref:"):].strip()
    parts = ref.split("/")
    if parts[0] != "refs" or any(p in ("", ".", "..") for p in parts):
        return UNKNOWN
    for base in dict.fromkeys((own, common)):
        loose = base / ref
        if loose.is_file():
            return _sha(_first_line(loose))
    return _packed(common, ref)


def read_commit(here: Path | None = None) -> str:
    """The commit checked out where this package's source lives.

    ``here`` is this module's path; the checkout is looked for only at the
    place a source checkout has it (two folders above the package), so an
    installed copy inside some other repository is not mistaken for one.
    """
    try:
        root = Path(here or __file__).resolve().parents[2]
        directories = _git_directories(root)
        if directories is None:
            return UNKNOWN
        own, common = directories
        return _resolve(own, common, _first_line(own / "HEAD"))
    except Exception:  # noqa: BLE001 - runs at import; must never stop the server
        return UNKNOWN


COMMIT_AT_START = read_commit()
STARTED_AT = datetime.now(timezone.utc).isoformat(timespec="seconds")


def report() -> dict[str, Any]:
    """What a caller needs to know about the build it is talking to."""
    try:
        on_disk = read_commit()
    except Exception:  # noqa: BLE001 - this must never fail the call it rides on
        on_disk = UNKNOWN
    known = UNKNOWN not in (COMMIT_AT_START, on_disk)
    return {
        "version": __version__,
        "commit_at_start": COMMIT_AT_START,
        "commit_on_disk": on_disk,
        # None when either commit could not be read: unknown is not "no".
        "restart_needed": (COMMIT_AT_START != on_disk) if known else None,
        "started_at": STARTED_AT,
    }
