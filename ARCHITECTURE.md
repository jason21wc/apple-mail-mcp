<!-- scaffold: code/standard template-v2.68.0 2026-08-21 -->
# Architecture

> **Scope note.** This file documents the **fork's** architecture — where the
> fork boundary falls, and the layers CHMG adds around the server. The
> **server's own** internals (connector design, AppleScript emission, IMAP
> dispatch) are documented upstream in `docs/reference/ARCHITECTURE.md`, which
> is the source of truth for them. Nothing is restated here; a copy of an
> upstream doc drifts from it on the next sync.

## Overview

An MCP server that bridges an AI agent and Apple Mail on macOS, reached through
two paths: AppleScript via `osascript` (works for anything Mail.app exposes) and
a direct-IMAP fast path (faster and more reliable for reads, but needs a
per-account app password). CHMG runs it to pull recurring email attachments —
weekly property reports — into local folders, incrementally and undoably.

## System Structure

```
    AI agent (Claude Code / Claude Desktop / Codex / Gemini)
              |
    ai-governance-proxy  (HARD MODE — the only supported entry point)
              |
    apple_mail_fast_mcp.server   FastMCP tool surface  <-- both fork mods live here
              |                          (plus a TEMPORARY connector exception,
              |                           upstream PR #439 and bounded reliability fixes — see below)
              |
      +-------+-------+
      |               |
  imap_connector   mail_connector
  smtp_sender      (osascript -> AppleScript -> Mail.app)
      |               |
   mail host       Mail.app
```

## Component Responsibilities

| Component | Owns | Does NOT own |
|---|---|---|
| `server.py` | The MCP tool surface, response shaping, rate limits, safety gates. **Both fork modifications.** | Anything about how Mail is actually reached. |
| `mail_connector.py` | AppleScript generation and execution. | Tool contracts. **Upstream-owned — the fork does not modify it.** |
| `imap_connector.py` / `smtp_sender.py` | Direct IMAP reads and SMTP submission. | Fallback policy (the connector decides). |
| `security.py` | Input sanitization, AppleScript escaping, path-traversal-safe name validation, audit logging, test-mode safety gate. | Business rules. |
| ai-governance-proxy | **Call-ORDER gating only.** Blocks a tool until `evaluate_governance` has been called within 300s, then forwards. Runs *outside* this repo. | Verdicts. It never reads PROCEED/REVIEW/ESCALATE — it is NOT an approval gate. Measured 2026-08-22. |
| `.claude/skills/attachment-retrieval/` | Recipe-based attachment grabs + append-only undo log. **Fork-only.** | Any server behavior — it is a caller, not a component. |

## The Fork Boundary

The fork is deliberately thin. **Two behavioral modifications, both in
`server.py`:**

1. **`save_attachments(output_filename=...)`** — save a single attachment under
   a caller-chosen name. Used by the attachment-retrieval skill to
   produce deterministic filenames, which is what makes an incremental re-run
   possible without a dedup ledger. Since 2026-11-27 the name is kept as
   written, spaces included, by `utils.sanitize_output_filename`: only
   directory parts, `\` and `:`, control characters and leading dots are
   removed. Names taken from mail still go through the strict
   `sanitize_filename`.
2. **`content_is_untrusted` / `security_notice` marking** — applied through a
   single-source `_mark_untrusted()` helper on every content-returning tool
   (`get_messages`, `get_attachment_content`, `search_messages`, `get_thread`).

A third, smaller one (added 2026-11-27): **`get_statistics` grouped counts.**
`by` gains `"subject"` and `"day"`, the tool gains `sender_contains` and
`subject_contains`, and `scan_limit` may go to 20,000. Those groupings, and
any scan above 500, are read by the fork-local `search_summary.py` over IMAP
only, in chunks under a time budget; they fail with `imap_required` rather
than fall back to AppleScript. It exists because checking what a
38,000-message mailbox holds through `search_messages` returned thousands of
rows or hung Mail.app. The default 30-day window now applies only when no
dates are given. Calls that used the old defaults behave as before.

**One fork-local capability, in its own module (added 2026-11-22):**
`query_moves.py` plus two tool registrations in `server.py`,
`preview_move_by_query` and `commit_move_by_query`. The ID-list tools make the
caller carry every message id through its own context; a bulk job of a few
thousand messages needed hundreds of calls. These two let the server select
with an IMAP SEARCH, show the result, hold that exact UID set in memory, and
then move only that set. It uses MOVE or, where the server lacks it (iCloud), the UIDPLUS
copy-flag-expunge sequence. Commit calls are bounded by elapsed time and every
UIDPLUS chunk is journalled to disk first, because a client that times out
can restart this process mid-move (observed 2026-11-23). It is IMAP-only with no AppleScript fallback, refuses
Gmail, and does not touch `mail_connector.py` (ADR-3). It reuses four private
helpers from `imap_connector.py` and three from `mail_connector.py` (connector
construction), which is the sync cost to watch. It is an upstream candidate
(it answers upstream #442); until it is proposed there it is the fork's third
divergence. When a selection is above the ceiling the preview returns date
ranges that each fit (`date_windows.py`, added 2026-11-27), read from
`INTERNALDATE` only; the ceiling and the caller's `max_count` are unchanged.

**A second fork-local capability, in its own module (added 2026-11-27):**
`attachment_exports.py` plus two tool registrations in `server.py`,
`preview_attachment_export` and `commit_attachment_export`. `save_attachments`
takes one message per call, which made a job of about 15,000 report emails
impractical. These two follow the query-move shape: the preview selects with
an IMAP SEARCH and holds the exact UID set; each commit call downloads a
bounded slice and reports `more` or `complete`. Files are named from a
template whose tokens come from the subject (through a caller-supplied
pattern), the dates and the attachment's own name, and every outcome is
recorded in a manifest CSV in the save directory.

Its boundaries, which are the reason it is safe to run unattended:

- **Read-only toward mail.** Read-only select and `BODY.PEEK[]`; the module
  has no flag, copy, move or expunge call, and a test runs it against a client
  that has none.
- **Writes only inside the save directory.** Each path component is cleaned on
  its own, folders are made one level at a time and never through a symlink,
  and the resolved parent is checked.
- **Nothing dropped quietly.** A different file already at the target is a
  reported `name_collision`; a subject that does not fit the pattern is
  recorded, not guessed.
- **IMAP only**, no AppleScript fallback, and it does not touch
  `mail_connector.py` (ADR-3). It reuses the query-move selector, connector
  construction and store errors, and `draft_builder.extract_attachment_payloads`
  through one adapter function, so attachment indices agree with
  `save_attachments`.

Two additions from its first field test (2026-11-28). `manifest_only` lists
the matched messages in the manifest (Message-ID, subject, dates, sender, To,
Cc) from the envelopes the preview already read, with no download: the test
had used the export as a Message-ID inventory and found it far too slow,
because every message was fetched. And in the ordinary mode a message whose
BODYSTRUCTURE plainly shows nothing that could be saved is recorded without
being fetched. That check is the export's own and deliberately stricter than
`_bodystructure_extract_attachments`: the listing walker and the byte parser
disagree on some messages (an inline part named only in its Content-Type),
and a skip decided on the listing's word would leave a real attachment out
for good. Any doubtful shape is downloaded; a name filter is always settled
from the downloaded message. The export's lock now lives under the app data
directory, named for the folder's device and inode, so the manifest is the
only file it adds to the save directory.

Two more from the same test (2026-11-27). The fork-local query tools
(`preview_move_by_query`, `preview_attachment_export`, and `get_statistics`
on its IMAP-only path) take `recipient_contains`, sent to the server as
`OR TO x CC x`; `search_messages` does not, because its AppleScript side
lives in `mail_connector.py` (ADR-3). And those tools now read times as the
server sent them (`date_windows.server_times`) instead of letting imapclient
convert to local time: the server's SINCE/BEFORE compare its own date, so
date ranges, reported dates, day counts and the manifest's `date_received`
all use that one clock. Only the `{received}` / `{sent}` file-name tokens
stay in local time.

From the retest (2026-11-28). Every manifest row gains `date_sent` (the
message's own Date header), and a `listed` row's `size` is the message's
size: Message-ID, sender and subject are all the sender's choice, so a match
across two accounts needs facts that are harder to get by accident. The new
column is last, and a manifest with the previous header is upgraded in place
at the next commit (header line only, written beside and swapped in under the
directory lock) rather than refused, as happened when `to` / `cc` were added.
A missing IMAP password is reported with `setup_command`, built in
`server.py` beside `_query_move_error`; `list_accounts` deliberately does
**not** probe the Keychain for readiness, which would cost a subprocess per
account on the first call of every session and can hang on a Keychain
dialog. What `list_accounts` does gain is `server_build`
(`build_info.py`): the checkout's commit at start and now, read from plain
files with no `git` subprocess, and whether they differ. That is the one
additive field the fork puts on an upstream tool's response; the version
number alone cannot tell a caller whether a restart is needed, because it
does not change between fork merges.

`preview_add_label` and `commit_add_label` (`label_lists.py`, 2026-11-28).
The job behind them: mail restored into a Gmail account, much of it already
held in iCloud; the owner wanted the duplicated Gmail messages marked for his
own review, with no tool removing anything. `update_message` could not do it
(100 ids a call, a move rather than an added label, and its per-id lookups
failed in the field), and the query move refuses Gmail by design. So this
pair is deliberately narrow: Gmail only, one operation
(`STORE +X-GM-LABELS`, which is idempotent, so there is no journal), and a
label that must already exist and cannot be a system or trash label.

- **The list is a file, and only a claim.** Thousands of ids do not fit in a
  tool call, so a script writes a CSV from two manifest-only inventories. A
  caller-named path is a risk for a server that also handles untrusted mail,
  so the file must be a regular `.csv` reached through no link, is size- and
  row-capped, is read once, and its errors never quote its content.
- **Both sides are checked live.** Each row's Gmail message and its copy are
  read from their servers and must be the same message, with the copy in
  another account and not in a trash-like mailbox. A manifest goes stale, so
  it is never the authority.
- **Whole threads only.** A label that marks mail for deletion is acted on
  in Gmail by conversation. A thread with any member that is not a verified
  row (the owner's own replies, mainly) is left out, using `X-GM-THRID`
  across All Mail.
- **Unchecked is not "no".** A failed read fails the preview. Rows the time
  ran out for are reported as not reached and can be previewed again.
- **Each preview gets further (2026-12-16).** A preview re-reads every row
  on both servers, so on a long list the header reads used up the 20 s budget
  and later stages restarted at the same place every call. Part-read verdicts
  were already remembered; thread members now are too (`ThreadMemory`, good
  as of All Mail's UIDNEXT, with any thread gaining a new message forgotten
  before use), and part reading and the thread check each get 10 s of their
  own, ending 35 s into the call at the latest: the client restarts the
  server past about 60 s, which would also wipe what is remembered. Measured
  on a 1,947-row list: 21 calls to finish, one 18 s call once warm.
- **The headers get time too (2026-12-17).** The first live run (seven
  lists, about 1,950 rows each) still stalled: headers are read in full on
  every call, Gmail's in 6-16 s and the copies' in 8-16 s, so the shared
  20 s often ended before the last copy mailboxes (or, on a slow call,
  part-way through Gmail's). Those rows and their threads were not reached,
  however much was remembered. Each header read now gets 20 s of its own,
  under the same 35 s ceiling. A read-only probe of a 1,950-row list then
  reached every row on its 15th call and stayed there for the next five
  (19-33 s each), where the old code never did in 16. A stage's first unit
  still runs past the ceiling: one cold call with a 23 s Gmail read took 50 s.
- **Not general on purpose.** A "copy listed messages" tool would create
  real duplicates on any server that is not Gmail, the opposite of this job.

It reuses the export's session and envelope helpers and the query move's
store errors, and does not touch `mail_connector.py` (ADR-3).

Why it is fork-local rather than proposed upstream first (ADR-2): it was
needed now for a one-off backlog, and it builds on `query_moves.py`, which is
itself not upstream yet. It is a candidate to propose together with that.

`preview_move_by_list` and `commit_move_by_list` (`list_moves.py`,
2026-12-05). The job behind them: thousands of same-folder duplicates in an
iCloud account, found by a script from manifest-only inventories, to be put
in a holding folder the owner empties himself. The query move selects by
filter and cannot say "this one, because that one stays".

- **A row is a pair.** The message to move and the copy being kept, in the
  same mailbox. The file is a claim: both are read live and must be the same
  message, with the keep copy holding everything the moved one holds.
- **Size first, then content.** A keep copy that is at least as large in
  every part, under the same transfer encoding, passes on the server's
  figures alone. Where a keep part is smaller or stored under another
  encoding, both parts are read, decoded and compared, because the same
  attachment can be a different size on the server. Only identical content
  passes (`passed_by_content`). Different content, or a part over 2 MiB, is
  `keep_parts_differ`. An answer that does not arrive, or arrives short, is
  `content_not_read`: no verdict, nothing moves, and nothing is remembered.
  Verdicts are held for the life of the server, bound to the login, the
  mailbox and its UIDVALIDITY, and the part sizes.
- **Checked twice.** At preview, and again for each chunk in the connection
  that moves it, immediately before the move.
- **One mover.** There is no second chunk loop: `query_moves._run_chunks`
  takes an optional per-chunk check, and the journal, destination lock,
  time budget and receipts are the query move's. That is this pair's one
  change to `query_moves.py`.
- **An interrupted chunk keeps its condition.** A list move's journal record
  carries each message's keep copy. Whichever tool later finishes that chunk
  checks the keep copies again before removing an original, and holds the
  chunk if one fails.
- **The list cannot name both copies.** A keep copy that is itself a row to
  move is refused when the file is read.

`preview_transfer_by_list` and `commit_transfer_by_list`
(`list_transfers.py`, 2026-12-07). The job behind them: filing listed
messages out of a 20,000-message Gmail label into named folders of another
account, one destination per row. `update_message` has to find each message
inside Mail first, and that lookup fails for a label this size.

- **Server to server.** The message is fetched from Gmail by uid and
  appended to the destination. Mail is not involved, so the answer comes
  from the destination server itself, not from Mail's schedule.
- **Proven before the label comes off.** The copy is read back and compared
  byte for byte (one more CRLF at the very end of the copy is the only
  difference accepted). Only then is the one label removed, through All Mail by
  Gmail id. Nothing is deleted.
- **Copy only, on request** (`keep_source_label`, 2026-12-18). The same proven
  copy, with the label left on and Gmail only read. `preview_add_label` passes
  a thread only when every message in it is still a row under the label, so
  the owner's sent replies must be copied without losing theirs.
- **No journal.** Every step is worked out again from the two servers; the
  destination is searched for the Message-ID before each append. One
  transfer per destination account at a time, held by a file lock.
- Fork-local for the same reason as the list move (ADR-2). Cross-account
  `update_message` still copies through Mail; moving it onto this core is a
  recorded follow-up, after this has run live.

Everything else the fork once carried has converged into upstream and been
dropped. Fork infrastructure that is not a behavior change: governance
integration, the attachment-retrieval skill, and
`tests/integration/test_fork_extensions_integration.py`.

**Temporary exception (2026-08-22).** PR #54 modifies `imap_connector.py` and `mail_connector.py` to give `get_thread` `account`/`mailbox` hints — a deliberate, owner-approved departure from the connectors-untouched rule, taken because the bug blocked the fork's primary use case. It is upstream-bound; until it lands there the fork carries divergence in two hot files, which raises the cost of every sync. Do not treat it as licence for more connector work.

**Why thin matters:** the fork and upstream churn the same hot files. Drift is
paid for at merge time, superlinearly — one past sync cost 109 conflicts.
Sync small and often; prefer contributing upstream over accumulating fork code.

**Authorized sender-alias exception.** Draft creation and replacement accept a
configured `sender_email` independently of the account used for authentication.
This bounded repair spans `server.py`, `mail_connector.py`, and
`draft_builder.py`; it preserves aliases on update and excludes configured self
addresses when deriving clean MIME reply-all recipients. It is suitable for
upstream adoption, not a new fork-only workflow. See `docs/reference/TOOLS.md`
for the contract.

## Data Flow

An attachment retrieval, end to end:

1. Agent calls a tool; ai-governance-proxy checks that a governance call occurred within its recency window, then forwards it. The agent must interpret and follow the governance verdict.
2. `server.py` sanitizes input, checks rate limits and the test-mode safety gate.
3. The connector tries direct IMAP first, falling back to AppleScript.
4. Bytes come back; `_mark_untrusted()` tags the response as external data.
5. `save_attachments` writes to disk under a validated name.
6. The skill appends to its per-recipe undo log in `~/.apple_mail_mcp/retrieval_runs/`.

## Dependencies

Python 3.14+, FastMCP, `osascript` (system), stdlib `imaplib`/`smtplib`.
`.python-version` is the one place that sets the Python version; the server,
local checks and GitHub workflows all read it through uv. `requires-python`
matches it, so an older interpreter is refused, and ruff and mypy follow it too.
Upstream still supports 3.10, so code offered upstream must first be made to run
there (for example, `datetime.UTC` needs 3.11).
Locked in `uv.lock`; audited by a weekly `dependency-audit.yml` workflow that is
expected to stay green — see `_ai-context/OPERATIONS.md`.

## Security Architecture

**Trust boundaries.** Email content is attacker-controlled and crosses into an
LLM's context. Attachment payloads are the fork's primary threat surface —
externally-sent hotel PDFs — which is why fork modification #2 exists: upstream's
`prompt_injection` flag covers message *bodies*, not attachment *payloads*.
The marking is a signal to the consuming model, not enforcement.

**Input handling.** Input bound for AppleScript is sanitized twice — `sanitize_input()` then `escape_applescript_string()`. That pairing is specific to the AppleScript boundary and is not a blanket guarantee: other boundaries have their own rules (an IMAP mailbox name is checked for control characters only, because `/`, quotes and Unicode are legitimate folder syntax there). Any name used as a
filename stem is regex-validated *before* a path is built; never `Path(user_input)`.

**Credentials.** IMAP/SMTP share one per-account app password, supplied by env
var (`APPLE_MAIL_MCP_IMAP_PASSWORD_<ACCOUNT>`) or Keychain. Never committed.

**Blast radius.** `MAIL_TEST_MODE` + `MAIL_TEST_ACCOUNT` gate destructive
operations to a test account and restrict sends to reserved domains.

**Publication boundary.** This repository is public. `_ai-context/` is
gitignored because project memory carries CHMG business context. Agents read it
from disk; git never sees it.

## Architecture Decisions

**ADR-1 — Run only behind ai-governance-proxy, hard mode.** The server can read
and delete real mail. *Consequence:* never launch the server directly, in any
environment. **But be precise about what it buys:** measured 2026-08-22, the
proxy gates call ORDER, not outcomes — it blocks a tool until
`evaluate_governance` has been called within 300s, then forwards, and never
reads the verdict. One governance call clears every tool for the rest of that
window (observed live: `save_attachments` gated, `update_message` ungated
immediately after). The controls a model cannot reach are the `--read-only`
launch flag and the server-side elicitation gates, which fail closed.

**ADR-2 — Keep the fork thin; converge upstream.** *Rationale:* merge cost
scales with divergence in shared hot files. *Consequence:* new capability is
proposed upstream first; fork-local code needs a reason it cannot live upstream.

**ADR-3 — Do not modify `mail_connector.py`.** *Rationale:* it is the file
upstream churns hardest and the one unit tests cannot validate (they mock
`_run_applescript()`). *Consequence:* fork behavior lives at the server layer,
where it is testable and merge-safe.

**ADR-4 — Mark attachment payloads untrusted even though upstream marks bodies.**
*Rationale:* upstream's #225 covers bodies; payloads are this fork's actual
threat surface. *Consequence:* a deliberate divergence, retired once upstream
adopts payload marking.

**ADR-5 — Incremental retrieval by deterministic filename + an ATOMIC
no-clobber commit, not a dedup ledger.** *Rationale:* a ledger is state that can
desynchronize from the filesystem; the filesystem is already the state.
*Consequence:* fork modification #1 exists to make filenames deterministic. The
guard is `os.link` (and `os.replace` for an explicit overwrite), NOT a
check-then-act `exists()` test — a separate existence check leaves a window in
which two concurrent saves both write, which is what the original
implementation did. *Narrower use in the bulk export (2026-11-27):* its
manifest CSV is not a dedup ledger. A rerun leaves a message out only when
the manifest names files for it **and** those files are still on disk at the
recorded size; anything else is downloaded again and settled by comparing
content. The manifest answers "which message made this file", which a
templated name alone cannot (two messages can render to one name); the
filesystem still decides what is done. The write itself uses the same
`os.link` / `os.replace` guard.

**ADR-6 — `_ai-context/` is gitignored, deviating from the framework default.**
*Rationale:* public repo, private business content. *Consequence:* no team
memory sharing through git — acceptable for a solo fork; revisit if that changes.

**ADR-8 — Gate on the EFFECT, never on the tool name.** *Rationale:* the
approval policy is consequence-based, but each gate was written inside its own
tool, so two tools reaching the same end state carried different gates —
`update_message(destination_mailbox="Trash")` reached `delete_messages`' outcome
with no confirmation. *Consequence:* a gate is chosen by what a call does, and
the check must cover every name the effect goes by (Trash / Deleted Messages /
Deleted Items). To audit this policy, enumerate reachable END STATES and ask
which tools can produce each one — a per-tool walk cannot see an
equivalent-outcome bypass. Upstream #440 tracks the structural fix: tools
declaring their effect, with one enforcement point.

**ADR-9 — Prefer the weakest gate that closes the hole.** *Rationale:* an
explicit `overwrite=True` already IS the caller's consent; a confirmation
prompt on top adds friction without protection, and forced `save_template`
async at the cost of 13 unrelated test conversions. *Consequence:* no-clobber
defaults with an explicit opt-out are the house pattern (`save_attachments`,
`save_template`); reserve elicitation for effects the caller cannot undo and
did not name. Check what the sibling tool already does before inventing a
stronger gate.

**ADR-7 — Derivable facts are never pinned in instruction files.** *Rationale:*
test counts and tool counts drift every PR; a pinned number rots and then
misleads. *Consequence:* instruction files point at `make test` and
`docs/reference/TOOLS.md` instead of quoting them.

### Approved reliability exceptions (September 2026)

The owner authorized bounded fixes alongside the v0.11.0 upstream sync: source
mailbox confinement in test mode, confirmation before activating rules, draft
replacement before cleanup with complete attachment preservation, SMTP partial
recipient outcomes, and IMAP THREAD ancestor discovery. These touch server,
security, and connector code and should be offered upstream as separate fixes
when authorized. They do not expand the fork's standing product scope.

The attachment skill also records file identity, serializes recipe log updates,
and derives stable attachment filenames independent of search order. Legacy undo
records cannot prove ownership and are conservatively left untouched.

The stdio E2E smoke test also requires `ai-governance-proxy` on PATH and launches
the tested interpreter through it in hard mode. It performs handshake and tool
discovery only; it does not call Mail tools.
