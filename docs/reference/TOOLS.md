# Tools Documentation

Complete reference for all MCP tools provided by the Apple Mail MCP server.

## Overview

Tools are listed under Classification below; counts are deliberately not stated here because they go stale. See the [CHANGELOG](../../CHANGELOG.md) for the version history.

## Tool annotations (`readOnlyHint` / `destructiveHint` / `idempotentHint`)

Every tool ships with the per-tool annotations the MCP 2025-03 spec defines so hosts that honor them can group / batch-approve permissions. Hosts that ignore the hints get the same behavior they always did — annotations are forward-compatible.

| Hint | What it means | Defaults |
|---|---|---|
| `readOnlyHint` | `true` if the tool only reads state; `false` if it can mutate Mail.app, the filesystem, or remote IMAP state. | always set explicitly |
| `destructiveHint` | `true` if the tool can remove or overwrite existing state (delete, move, rename, replace). `false` for purely additive tools (create / save-new). | always set explicitly |
| `idempotentHint` | `true` if calling the tool a second time with the same arguments leaves end state unchanged. | always set explicitly |
| `openWorldHint` | Set explicitly on every tool. `false` for the template tools (local disk only); `true` for everything else, which reaches Mail.app or a mail server. | all |

**Classification:**

- **Read-only:** `list_accounts`, `list_mailboxes`, `list_rules`, `list_templates`, `search_messages`, `get_messages`, `get_thread`, `get_statistics`, `preview_move_by_query`, `preview_attachment_export`, `preview_add_label`, `preview_move_by_list`, `preview_transfer_by_list`, `get_attachment_content`, `get_template`, `render_template`. All have `readOnlyHint=true`, `destructiveHint=false`, `idempotentHint=true`.
- **Mutating destructive:** `update_message`, `update_mailbox`, `update_rule`, `update_draft`, `delete_draft`, `delete_mailbox`, `delete_messages`, `delete_rule`, `delete_template`, `save_attachments`, `save_template`, `commit_move_by_query`, `commit_move_by_list`, `commit_transfer_by_list`, `commit_attachment_export`. All have `destructiveHint=true`, and `idempotentHint=true` except `commit_move_by_query`, `commit_move_by_list`, `commit_transfer_by_list` and `commit_attachment_export` (each call works through the next slice of a preview). `save_attachments`, `save_template` and `commit_attachment_export` are here because an overwrite option can replace files the caller did not create — the annotation describes capability, not the default path, which refuses to clobber. `commit_attachment_export` writes files only; it never changes mail.
- **Mutating additive:** `create_mailbox`, `create_draft`, `create_rule`, `commit_add_label`. All have `destructiveHint=false`. Idempotent except `create_draft` and `create_rule` (each call may create a new entity). `commit_add_label` only adds a Gmail label, and adding it again changes nothing.

Counts are deliberately omitted — they are derivable and go stale. `make eval-descriptions` regenerates the authoritative list.

**Host doesn't honor annotations?** Use the split-server config in the [README](../../README.md#optional-split-read--write-servers). Pass `--read-only` to one connector entry to expose only the read-only tools; pair with a second non-read-only entry. Claude Desktop's per-server permission UI then naturally groups them. The two approaches compose: annotations describe the model, the split-server flag enforces it client-side.

## Phase 1 Tools (v0.1.0) - Core Foundation

### search_messages

Search for messages matching specified criteria.

**Parameters:**

| Parameter | Type | Required | Default | Description |
|-----------|------|----------|---------|-------------|
| `account` | string | Conditional | None | Account name (e.g., "Gmail", "iCloud"). Required when `source` is None. With a `source` list it says where RFC Message-IDs (ids containing `@`) are looked up over IMAP; numeric Mail ids do not need it. |
| `mailbox` | string | No | "INBOX" | Mailbox/folder name. With a `source` list, the mailbox RFC Message-IDs are looked up in. An id whose lookup failed is returned in `unchecked` with the reason, not dropped as missing. |
| `sender_contains` | string | No | None | Filter by sender email or domain |
| `subject_contains` | string | No | None | Filter by subject keywords |
| `read_status` | boolean | No | None | Filter by read status (true=read, false=unread) |
| `is_flagged` | boolean | No | None | Filter by flagged status (true=flagged, false=not flagged) |
| `date_from` | string | No | None | Inclusive lower bound on `date_received`. ISO 8601 YYYY-MM-DD. |
| `date_to` | string | No | None | Inclusive upper bound on `date_received` (full day included). ISO 8601 YYYY-MM-DD. |
| `received_within_hours` | integer | No | None | Relative-time filter — only return messages received within the last N hours. Hour precision (Mail.app evaluates the cutoff server-side on the AppleScript path; IMAP path day-floors via SINCE and Python post-filters). Composes with `date_from` / `date_to` — most restrictive filter wins. Must be `> 0`. Days = 24, weeks = 168. |
| `has_attachment` | boolean | No | None | Filter messages with (true) or without (false) attachments |
| `limit` | integer | No | 50 | Maximum number of results to return |
| `source` | list[string] \| null | No | null | Optional list of message ids (with optional `"SELECTED"` sentinel) to scope the search to. `null` (default) searches the account/mailbox normally. |
| `include_attachments` | boolean | No | false | When true, each row includes an `attachments` field with per-attachment metadata. Default off — opt-in because the AppleScript fallback path can be slow on cold caches (#142). Free on the IMAP fast path. |
| `body_contains` | string | No | None | Substring match against message body content. IMAP: server-side `BODY` predicate (sub-second). AppleScript: per-message body read (very slow — see performance note). Case-insensitive. |
| `text_contains` | string | No | None | Substring match against headers + body (RFC 3501 `TEXT`). IMAP: server-side `TEXT` predicate. AppleScript: matches `content + subject + sender` (recipients omitted). Same perf characteristics as `body_contains`. |

**Notes:**
- Returns metadata-only rows (id, subject, sender, date_received, read_status, flagged). For full bodies, pipe the result ids into `get_messages([ids])`.
- Malformed `date_from` / `date_to` raise `error_type: validation_error`. Only ISO 8601 YYYY-MM-DD is accepted; relative dates like "7 days ago" are not supported.
- `has_attachment` is filtered after the initial server-side match because Mail.app rejects attachment predicates inside its `whose` clause.
- `source=[ids]` (folded-in `get_selected_messages` and the `thread_of` use case) scopes the search to a specific id list. Filter parameters (`sender_contains`, `read_status`, etc.) compose with `source` — the resolved messages are post-filtered. The literal token `"SELECTED"` may appear in the list and is server-resolved to Mail.app's current UI selection (zero-or-more ids); mixed lists like `["SELECTED", "12345"]` are valid. Returns `account: null` and `mailbox: null` in the response. Missing ids drop out silently (partial-results convention). An RFC Message-ID (an id containing `@`) is looked up over IMAP in one mailbox, so pass the `account` and `mailbox` the messages are in. An id whose lookup *failed* is returned in `unchecked` (`id` and `reason`), with a `warnings` entry, and the other ids are still returned; it is not known to be absent (fork-local). After three failed reads in a row the rest of the list is not attempted and is listed in `unchecked` too. When no id gave a definite answer the call fails.
- For thread retrieval, call `get_thread(message_id)` to expand an anchor into thread member ids; pipe those ids into `source=[ids]` for filtered metadata.
- Omitting both `account` and `source` returns `error_type: validation_error`.
- `include_attachments` defaults to **false** for `search_messages` (unlike `get_messages` which defaults to true). Reason: search results can span 50+ rows, and the AppleScript fallback path enumerates attachments per row — measured 1s for 50 messages but 97s for 100 cold-cache messages on a 47k-message Gmail INBOX (#142). To get attachment metadata for a small known set, prefer the two-step: `search_messages(...)` to get ids → `get_messages([those_ids])` (default-on attachments, bounded cardinality).

**Performance note for `body_contains` / `text_contains`:**

On the IMAP path, body search is server-side and sub-second. On the AppleScript fallback, body search is **dramatically slower** — measured 148s for 100 cold-cache messages on a 47k-message INBOX, vs 1s for `subject_contains` on the same slice. This is because Mail.app must read each candidate message's body from disk. To get sub-second body search, run `apple-mail-fast-mcp setup-imap --account <name>` to enable IMAP delegation for that account.

When the call commits to the AppleScript path **and** a body/text filter is set, the response includes a `warnings` field describing the cost — see "Warnings" below.

**Warnings field:**

`search_messages` responses may include an optional `warnings: list[str]` field that surfaces proactive cost concerns before slow paths run. The field is **omitted** when there are no warnings (don't pollute the cheap-call default case). It fires for AppleScript-path body/text search, when a `source` list has ids that could not be checked (see `unchecked` above), and when the IMAP server's reply for a matching message could not be read at all, so it is left out of `messages` (the warning names its uid and Message-ID; see "Messages the server describes badly" under Error Handling); future detection conditions may extend the mechanism. Example:

```json
{
  "success": true,
  "messages": [...],
  "count": 17,
  "warnings": [
    "AppleScript body search can take minutes on large mailboxes (measured 148s for 100 cold-cache messages on a 47k-message Gmail INBOX). Run `apple-mail-fast-mcp setup-imap --account 'Gmail'` for sub-second IMAP body search."
  ]
}
```

**Returns:**

```json
{
  "success": true,
  "account": "Gmail",
  "mailbox": "INBOX",
  "messages": [
    {
      "id": "12345",
      "rfc_message_id": "CABc123@example.com",
      "subject": "Meeting Tomorrow",
      "sender": "john@example.com",
      "date_received": "Mon Jan 15 2024 10:30:00",
      "read_status": false,
      "flagged": false
    }
  ],
  "count": 1
}
```

**Row fields:**
- `id` — path-native: Mail.app internal numeric id when the AppleScript path runs, RFC 5322 Message-ID when the IMAP path runs. Fast for downstream same-path operations.
- `rfc_message_id` — RFC 5322 Message-ID (bracketless), or `null` when the message lacks a Message-ID header. Always present, regardless of which path produced the row. Accepted by the IMAP fast paths in `update_message` / `delete_messages` (#149 / #150 / #151 / #152) — the dual-emit means cross-path consumers don't need to know which path generated their input.

**Examples:**

```python
# Find all unread messages
search_messages(account="Gmail", read_status=False)

# Find messages from specific sender
search_messages(account="Gmail", sender_contains="john@example.com")

# Return metadata for Mail.app's current UI selection
search_messages(source=["SELECTED"])

# Scope to specific ids (e.g., from a prior get_thread call)
search_messages(source=["12345", "67890"])

# Mixed list: selection plus an explicit id
search_messages(source=["SELECTED", "12345"])

# Filter the selection to unread messages only
search_messages(source=["SELECTED"], read_status=False)

# Find messages with keyword in subject
search_messages(account="Gmail", subject_contains="invoice", limit=10)

# Complex search
search_messages(
    account="Gmail",
    mailbox="Work",
    sender_contains="@company.com",
    subject_contains="urgent",
    read_status=False,
    limit=20
)
```

**Error Codes:**

- `account_not_found`: Specified account doesn't exist
- `not_found`: Mailbox not found
- `applescript_error`, `message_read_incomplete`: with a `source` list, no id gave a definite answer (a read failed; the messages are not known to be absent)
- `unknown`: Unexpected error occurred

---

### get_messages

Retrieve full details of one or more messages, with bodies. Returns a list (always — possibly of length 0 or 1).

**Parameters:**

| Parameter | Type | Required | Default | Description |
|-----------|------|----------|---------|-------------|
| `message_ids` | list[string] | Yes | - | List of message ids to fetch. May include the literal token `"SELECTED"` (server-resolved to Mail.app's current UI selection at call time). Mixed lists like `["SELECTED", "12345"]` are valid. Empty list is a no-op. |
| `include_content` | boolean | No | true | Include message bodies |
| `headers_only` | boolean | No | false | IMAP fast-path optimization for explicit ids; ignored on AppleScript fallback |
| `account` | string | No | None | Mail.app account name or UUID. Restricts numeric-ID AppleScript lookup; with `mailbox`, enables IMAP for RFC Message-IDs. |
| `mailbox` | string | No | None | Folder to search (e.g. "INBOX"). Restricts both numeric-ID and RFC Message-ID lookup. |
| `include_attachments` | boolean | No | true | When true, each message gains an `attachments: [{name, mime_type, size, downloaded}]` field. Default on for `get_messages` because id-list cardinality is bounded (typically 1-10) — cost is acceptable on both paths. |

**Notes:**
- Genuinely missing ids are listed in `not_found`, present only when an id is absent; `messages` contains whatever was found (partial-results convention). A failed read is not evidence that the message is absent. When some ids were checked and the read of others failed, the failed ones are listed in `unchecked` (each with `id` and `reason`), a `warnings` entry says so, and the rest are returned (fork-local; `search_messages` with a `source` list does the same). After three failed reads in a row the rest of the list is not attempted and is listed in `unchecked` as such. When no id gave a definite answer, AppleScript attachment/read failures return `success: false`, `error_type: "applescript_error"`. An IMAP message returned without required envelope metadata fails with `error_type: "message_read_incomplete"`, rather than appearing in `not_found`.
- Numeric Mail IDs use indexed AppleScript lookup even when IMAP is configured. RFC Message-IDs use IMAP with account/mailbox hints; an unavailable IMAP path must not start an unindexed all-message scan.
- If Mail cannot provide an attachment's MIME type (`-10000`, `-1728`, or a missing/empty value), that attachment remains in its original position with `name`, `size`, and `downloaded`. Its `mime_type` is omitted and `metadata_warnings: [{"field": "mime_type", "error_code": ...}]` explains the missing field. This also applies to attachment metadata returned by search and selection. Other read failures still return an error; no MIME type is guessed from the filename.
- The `"SELECTED"` sentinel is resolved server-side via `mail.get_selected_messages()` at call time. Empty selection expands to nothing.
- Pair with `search_messages` (metadata-only, criteria-based) and `get_thread` (thread member ids) to fetch bodies for specific messages.
- **Body bounding (#365):** each `content` is scrubbed of transport-hostile characters (control bytes, non-UTF8-encodable codepoints) and capped at **1 MB** of UTF-8 text so a single large or malformed body can't crash the stdio server. When a body is truncated, the message carries `content_truncated: true` and `content_original_bytes: <int>`. Override the cap with `APPLE_MAIL_MCP_MAX_BODY_BYTES` (positive integer bytes).

**Performance note (path-dependent cost):**

For accounts configured with IMAP (via `apple-mail-fast-mcp setup-imap --account <name>`), `include_attachments` is essentially free — `BODYSTRUCTURE` bundles into the existing FETCH. For accounts without IMAP, the AppleScript fallback enumerates attachments per message — fine for small id lists (1-10) but can be slow on cold caches for larger lists. If you have a mix of IMAP-configured and non-IMAP accounts, expect variance. To opt out: pass `include_attachments=False`.

**Returns:**

```json
{
  "success": true,
  "messages": [
    {
      "id": "12345",
      "rfc_message_id": "CABc123@example.com",
      "subject": "Meeting Tomorrow",
      "sender": "john@example.com",
      "date_received": "Mon Jan 15 2024 10:30:00",
      "read_status": false,
      "flagged": true,
      "content": "Let's meet tomorrow at 2pm to discuss the project..."
    }
  ],
  "count": 1
}
```

Row fields include both `id` (path-native — see `search_messages` for details) and `rfc_message_id` (always RFC 5322 bracketless, or `null` when the message lacks a Message-ID header). The dual-emit (#148) lets cross-path consumers hand the right id to the right tool without needing to know which path produced the row.

**Examples:**

```python
# Get a single message with body
get_messages(["12345"])

# Get the user's current selection (full bodies)
get_messages(["SELECTED"])

# Mixed: selection plus an explicit id
get_messages(["SELECTED", "12345"])

# Skip body fetch on the IMAP fast path
get_messages(["abc@x"], account="iCloud", mailbox="INBOX", headers_only=True)
```

**Error Codes:**

- `unknown`: Unexpected error occurred

---

### get_thread

Return all messages in the thread containing the given anchor message, sorted by `date_received` ascending. Result rows are metadata-only — pipe ids into `get_messages([ids])` for full bodies, or into `search_messages(source=[ids], ...)` for filtered metadata.

**Parameters:**

| Parameter | Type | Required | Default | Description |
|-----------|------|----------|---------|-------------|
| `message_id` | string | Yes | - | Internal id of any message in the thread (from `search_messages` or `get_messages` results). |

**Returns:**

```json
{
  "success": true,
  "thread": [
    {"id": "100", "rfc_message_id": "anchor@x.com",
     "subject": "Q3 Report", "sender": "alice@x.com",
     "date_received": "Mon Jan 1 2024 10:00:00", "read_status": true, "flagged": false},
    {"id": "101", "rfc_message_id": "reply1@x.com",
     "subject": "Re: Q3 Report", "sender": "bob@x.com",
     "date_received": "Mon Jan 1 2024 14:30:00", "read_status": true, "flagged": false}
  ],
  "count": 2,
  "partial": false
}
```

Row fields include both `id` (path-native — see `search_messages` for details) and `rfc_message_id` (always RFC 5322 bracketless, or `null` when the message lacks a Message-ID header). See `search_messages` for the dual-emit (#148) rationale.

Uses the connector's tiered IMAP threading dispatch (Tier 1 X-GM-THRID for Gmail per #122, Tier 3 header-search BFS fallback) when IMAP is configured; falls back to AppleScript otherwise.

**Completeness (`partial`) — #420.** `partial` is always present. When `true`, the IMAP path could not complete and the rows came from the AppleScript fallback, which is **subject-prefiltered** and therefore misses thread members whose subject was rewritten mid-conversation — it can return strictly fewer messages than the full thread. `partial_reason` is then present and names the cause:

| `partial_reason` | Meaning | Worth retrying? |
|---|---|---|
| `imap_timeout` | IMAP stalled (30s `OPERATION_TIMEOUT_S`) | Yes — usually transient |
| `imap_unavailable` | Connection failed for another reason | Yes |
| `imap_auth_failed` | Credentials rejected, or Keychain access denied | No — re-run `setup-imap` |
| `imap_not_configured` | No Keychain entry; user hasn't opted in to IMAP | No — steady state |
| `imap_breaker_open` | Circuit breaker open after repeated failures | Yes, after a cooldown |

Treat a partial thread as a **lower bound** on the conversation. Before this field existed, a truncated thread was indistinguishable from a complete one.

```json
{"success": true, "thread": [{"id": "100", "...": "..."}], "count": 1,
 "partial": true, "partial_reason": "imap_timeout"}
```

> **⚡ Performance on large accounts (Gmail especially).** IMAP `SEARCH` runs on **one mailbox at a time** — there is no cross-folder search — so threading cost scales with **how many mailboxes must be checked**, not how many messages you have. A thread's messages are inherently spread across mailboxes (INBOX for received, Sent for replies, plus labels/folders).
>
> Gmail is the outlier: it exposes each **label** as a folder and files a copy of a message into *every* label it carries, and accounts routinely have dozens of labels. The shortcut is **All Mail**, which holds every message exactly once — so on Gmail, enable **Settings → Labels → All Mail → "Show in IMAP"** for fast threading (and to search all mail). With All Mail hidden, `get_thread` must walk every label-folder (one `SEARCH` each), which is slow on many-label accounts. Non-Gmail (true folder) accounts usually have a handful of folders with thread members concentrated in INBOX/Sent, so they stay fast without any special mailbox — though an account with genuinely dozens of folders would hit the same per-folder cost.
>
> The cost above is **member collection**, and it is identical for both `message_id` forms — they converge on the same tiered dispatch. **Anchor resolution** differs by form: an RFC Message-ID is resolved over IMAP (one indexed `SEARCH HEADER Message-ID`), while a numeric Mail.app id is resolved by AppleScript against Mail's unified `inbox`, then `sent mailbox` — bounded, and locale-independent. A numeric id that is in neither falls back to a scan of every mailbox of every account, which is correct but markedly slower (~3.0s vs ~1.3s on a 33k-message Gmail account, #419).

**Examples:**

```python
# Get the conversation around a message found via search
matches = search_messages(account="Gmail", subject_contains="Q3")
thread = get_thread(matches["messages"][0]["id"])

# Pipe thread ids into get_messages for bodies
ids = [m["id"] for m in thread["thread"]]
full = get_messages(ids)
```

**Error Codes:**

- `message_not_found`: Anchor message doesn't exist or was deleted — every configured account was checked and definitively did not have it
- `anchor_lookup_incomplete`: At least one account could **not** be checked (timeout / connection failure / rejected credentials), so absence was never established. Carries `retryable: true` — the message may well exist. Distinct from `message_not_found` on purpose (#425)
- `unknown`: Unexpected error occurred

---


---


**Parameters:**

| Parameter | Type | Required | Default | Description |
|-----------|------|----------|---------|-------------|
| `message_id` | string | Yes | - | RFC 5322 Message-ID or Mail.app numeric id of any message in the thread |
| `account` | string | No | None | Account the message lives in — display name or UUID. Narrows anchor resolution to that one account. |
| `mailbox` | string | No | None | Folder the message lives in — pass the one `search_messages` returned it from. Probed before folder discovery. |

**When you need the hints.** Without them, anchor resolution probes a bounded folder set: Gmail's All-Mail when the account has it, otherwise INBOX and Sent. A message filed elsewhere by a rule resolves as `message_not_found`. The hints add one indexed SEARCH in a named folder and never trigger the unindexed all-mailbox scan.

**Applies to Message-ID resolution only.** Numeric Mail.app ids use the legacy AppleScript resolver, which the hints do not affect.

**`message_not_found` semantics.** With `account` supplied, the search is narrowed to that account — so the error means "not in that account", not "not anywhere".

**Errors:** `account_not_found` (the `account` hint names no known account), `validation_error` (control characters in `mailbox`), `anchor_lookup_incomplete` (a probe failed, so absence was never established — retryable).
### get_statistics

Count what a mailbox holds, grouped, without returning the messages: message volume, read/unread/flagged counts, read ratio, and counts by sender address, sender domain, subject pattern or day. Use it instead of `search_messages` to see what a mailbox holds; it returns a handful of groups, not a row per message. Per-folder unread counts live on `list_mailboxes` and are not duplicated here.

Counts cover at most `scan_limit` of the most recent matching messages. `window_fully_covered` is `false` when there were more (or the time budget ran out) — so the numbers are a recent sample, not a silent truncation. It is also `false` when the server's reply for some messages could not be read: those are listed in `unreadable` (`uid`, `reason`, `detail`, and `message_id` when known) and are not counted.

**Two paths (fork-local extension):**

- `by="address"` or `"domain"` with `scan_limit` up to 500 uses the ordinary search path, as before.
- `by="subject"`, `by="day"`, or any `scan_limit` above 500 reads over **IMAP only**: envelopes, flags and received dates in chunks of 100, newest first. No new chunk is started after about 20 seconds; a read that stalls can add up to 20 more before it times out. If the connection drops part-way, the counts read so far are returned with `interrupted: true`. It fails with `imap_required` rather than fall back to AppleScript, which can leave Mail.app unresponsive on a large mailbox. On a mailbox of tens of thousands, keep the date range narrow. This path marks its response `content_is_untrusted` (subjects are mail content).

**Parameters:**

| Parameter | Type | Required | Default | Description |
|-----------|------|----------|---------|-------------|
| `account` | string | Yes | - | Account name (e.g. "Gmail"). |
| `mailbox` | string | No | "INBOX" | Mailbox to summarize. |
| `received_within_hours` | integer | No | None | Window size in hours. With no dates and no value here the window is 720 hours (30 days); when dates are given no 30-day cut is applied. Composes with the dates. |
| `date_from` | string | No | None | Inclusive lower bound, YYYY-MM-DD. |
| `date_to` | string | No | None | Inclusive upper bound, YYYY-MM-DD. |
| `by` | string | No | "address" | `"address"`, `"domain"`, `"subject"` or `"day"`. `"subject"` groups by pattern: numbers and dates become `#`, and `Re:`/`Fwd:` prefixes are dropped, so a daily report is one group. `"day"` is the received day. |
| `top_senders_limit` | integer | No | 10 | How many senders or groups to return. |
| `scan_limit` | integer | No | 500 | Most messages counted, at most 20,000. |
| `sender_contains` | string | No | None | Only messages whose sender contains this. Use a full address on iCloud; its search can miss domain fragments. |
| `subject_contains` | string | No | None | Only messages whose subject contains this. |
| `recipient_contains` | string | No | None | Only messages with this text in To or Cc. Reads over IMAP only (the ordinary search path has no recipient filter, and dropping it silently would over-count). Use a full address on iCloud. |

**Returns:**

```json
{
  "success": true,
  "statistics": {
    "account": "Gmail", "mailbox": "INBOX",
    "window": {"from": null, "to": null, "within_hours": 720},
    "by": "address",
    "scanned": 312, "window_fully_covered": true,
    "total": 312, "unread": 47, "flagged": 5, "read_ratio": 0.849,
    "top_senders": [
      {"address": "newsletter@example.com", "count": 28},
      {"address": "alice@work.com", "count": 12}
    ]
  }
}
```

On the IMAP-only path `total` is the full match count (not just what was read), and the statistics also carry the groups:

```json
{
  "success": true,
  "statistics": {
    "account": "iCloud", "mailbox": "Reports",
    "window": {"from": "2026-05-01", "to": "2026-05-07", "within_hours": null},
    "by": "subject",
    "scanned": 28, "window_fully_covered": true,
    "total": 28, "unread": 0, "flagged": 0, "read_ratio": 1.0,
    "top_senders": [{"address": "reports@example.com", "count": 28}],
    "groups": [
      {"key": "Daily Closing Report # from host#.example.com", "count": 7},
      {"key": "Credit Card Activity # from host#.example.com", "count": 7}
    ],
    "other_groups": 2, "other_count": 14
  },
  "content_is_untrusted": true
}
```

`groups` are most frequent first (newest first for `by="day"`). `other_groups` and `other_count` are what did not fit in `top_senders_limit`. Day keys are the server's days, the same ones `date_from` / `date_to` filter on, so a count for a date range never shows a day outside it. With `received_within_hours` and `window_fully_covered: false`, `total` is an upper bound, because messages that were not read could not be checked against the hour.

**Examples:**

```python
# Last 30 days of INBOX, who emails me most
get_statistics(account="Gmail")

# Group by sending domain over the last week
get_statistics(account="Gmail", by="domain", received_within_hours=168)

# What kinds of mail does one week of a large mailbox hold?
get_statistics(account="iCloud", mailbox="Reports", by="subject",
               date_from="2026-05-01", date_to="2026-05-07", scan_limit=2000)

# How many arrived each day from one sender?
get_statistics(account="iCloud", mailbox="Reports", by="day",
               sender_contains="reports@example.com", date_from="2026-05-01")
```

**Error Codes:**

- `validation_error`: unknown `by`, `scan_limit` outside 1 to 20,000, a blank filter, or a bad date
- `imap_required`: the IMAP-only path was asked for and IMAP is not set up for the account
- `account_not_found`, `not_found`: account or mailbox not found (IMAP-only path)
- `imap_error`: IMAP failed (IMAP-only path; there is no fallback)
- `unknown`: Unexpected error occurred

---

### list_mailboxes

List all mailboxes (folders) for a specific account.

**Parameters:**

| Parameter | Type | Required | Default | Description |
|-----------|------|----------|---------|-------------|
| `account` | string | Yes | - | Account name (e.g., "Gmail", "iCloud") |

**Returns:**

Each mailbox includes both `name` (leaf only) and `path` (full slash-separated path from the account root). For top-level mailboxes `name == path`; for nested mailboxes (Gmail labels under `[Gmail]`, custom folder hierarchies, etc.) the two differ. The `path` field is what `search_messages.mailbox` and `move_messages.destination_mailbox` accept for unambiguous addressing of nested or custom-label mailboxes; the leaf `name` works whenever it's unique.

```json
{
  "success": true,
  "account": "Gmail",
  "mailboxes": [
    {
      "name": "INBOX",
      "path": "INBOX",
      "unread_count": 5
    },
    {
      "name": "Important",
      "path": "[Gmail]/Important",
      "unread_count": 267
    },
    {
      "name": "Archive",
      "path": "Archive",
      "unread_count": 2
    }
  ]
}
```

**Examples:**

```python
# List mailboxes
list_mailboxes(account="Gmail")

# List mailboxes for different account
list_mailboxes(account="iCloud")
```

**Error Codes:**

- `account_not_found`: Account doesn't exist
- `unknown`: Unexpected error occurred

---

### update_message

Patch one or more messages: change read state, flag color, and/or move to another mailbox in a single call. Replaces `mark_as_read`, `move_messages`, and `flag_message`.

**Parameters:**

| Parameter | Type | Required | Default | Description |
|-----------|------|----------|---------|-------------|
| `message_ids` | list[string] | Yes | - | Up to 100 message IDs to update |
| `read_status` | boolean \| null | No | null | `True` marks read, `False` marks unread, `null` leaves unchanged |
| `flagged` | boolean \| null | No | null | `True` flags (red if no `flag_color` given — Mail.app's default flag color), `False` clears, `null` leaves unchanged |
| `flag_color` | string \| null | No | null | One of `orange`, `red`, `yellow`, `blue`, `green`, `purple`, `gray`, `none`. `"none"` clears the flag. Implies `flagged=True` for non-`none` values. |
| `destination_mailbox` | string \| null | No | null | Target mailbox name to move to. Requires `account` and `source_mailbox`. |
| `account` | string \| null | No | null | Account holding the destination mailbox (required when `destination_mailbox` is set; also unlocks the IMAP narrow-path optimization) |
| `source_mailbox` | string \| null | No | null | The mailbox the messages are in now. **Required for every move.** For read and flag changes it is an optional narrow-path hint. |
| `source_account` | string \| null | No | null | The account the messages are in now, when that is not `account`. Only for a move; see "Filing into another account". |
| `gmail_mode` | boolean | No | false | **Deprecated and ignored (#364).** The move strategy is chosen automatically; this flag does nothing. Slated for removal at v1.0 (#369). |

> **Gmail label moves (#364).** The old `gmail_mode` copy+delete strategy silently routed Gmail INBOX→label moves through `[Gmail]/Trash` (stripping the destination label) and reported success anyway — data loss. It has been removed. Moves now run via IMAP `UID MOVE` when the account has IMAP configured (the reliable Gmail relabel); otherwise via a **verified** AppleScript `set mailbox`. If a move can't be confirmed (the Gmail silent-no-op), `update_message` returns `error_type: "imap_required"` instead of falsely succeeding — configure IMAP with `apple-mail-fast-mcp setup-imap --account <name>` and pass `source_mailbox`.

**A move must name its source.** A call with `destination_mailbox` and no `source_mailbox` returns `validation_error` and does nothing. It used to search every mailbox of every account for each ID; on a large account that ran past the 60-second script limit, froze Mail, and a move cut off partway left messages copied but not removed, or removed before the copy had landed.

**A move does not leave a second copy.** A move whose source and destination are the same mailbox returns `validation_error`. On a server without `MOVE` (iCloud is one), a move is a copy followed by a remove, and it can be cut off between the two. So:

- A message the destination already holds (same Message-ID, not marked deleted) is not copied again and its original is left where it is. Nothing is removed on the strength of that match.
- If the connection breaks while the copy is being made, or a step after the copy fails, the move stops. It is not tried again through Mail, which would move the originals as well.

- After a move was cut off, a later move of the same message to the same mailbox that the server cannot answer (it is unreachable, or the call also changes read or flag state) is refused. Mail cannot see the copy already made. This memory lasts until the move goes through or the server process restarts, and it covers Message-IDs only, not Mail's numeric ids.

All these cases return `error_type: "move_incomplete"` with `updated` (how many did move), `requested`, and `left_in_source` (the Message-IDs left in place because the destination already holds them). The message says where the messages are. Nothing is deleted.

**Filing into another account.** To file a message from one account into a mailbox of another (for example from a work inbox into an iCloud folder), pass `source_account` + `source_mailbox` for where it is and `account` + `destination_mailbox` for where it goes. Mail's own cross-account move is a copy followed by a remove on Mail's schedule, and its result cannot be trusted, so this path never asks Mail to move. For each message, on its own:

1. The destination's server is checked for the Message-ID (written with or without angle brackets) on a message not marked deleted. A message already there is not copied again.
2. Mail is asked to **copy** it into the destination mailbox.
3. The destination's server is polled until it shows the copy. Only that counts as arrival.
4. Only then is the original taken out of the source folder, and only where that deletes nothing: on a Gmail-hosted source the folder's label is removed and the message stays in All Mail (this needs All Mail shown over IMAP). On any other source, and for Gmail system folders such as Sent Mail, the original is left in place.

The response carries `outcomes`, one per ID in order, each with a `state`:

| State | Meaning |
|-------|---------|
| `filed` | Copy confirmed on the destination's server; original out of the source folder. |
| `already_in_destination` | It was already there; no second copy was made. `source` says what became of the original. |
| `filed_source_not_removed` | Copy confirmed; the original is still in the source folder. `detail` says why. |
| `copied_not_visible_yet` | Mail accepted the copy but the server does not show it yet. The original is untouched. Call again later; do not copy it by another route. |
| `not_found_in_source` | Not in the source mailbox. |
| `failed` | Mail refused the copy with an error and the server does not show it. The original is untouched. |
| `unknown` | A server could not be checked, Mail did not answer within its 60-second limit, or the message has no Message-ID. Nothing is assumed, and the original is untouched. After a timeout Mail may still finish the copy; call again later. |
| `not_attempted` | The call stopped starting new messages after about 40 seconds, so that it answers while the caller is still listening. Call again with these IDs. |

`counts` totals the states. `updated` counts messages confirmed in the destination. `success` is `false` (with `error_type: "partial_filing"`) when any message is `copied_not_visible_yet`, `not_found_in_source`, `failed`, `unknown` or `not_attempted`. When a copy is confirmed but its original was left in the source folder, `success` stays `true` and a top-level `note` gives the count. Every state is the servers' answer at that moment. Calling again with the same IDs is safe: it finishes what was left and does not make a second copy while an earlier one may still be on its way (see Slow copies below for the 15-minute limit).

Requirements and limits: IMAP must be set up for the destination account (arrivals are confirmed there); RFC Message-IDs also need IMAP on the source account. It cannot be combined with a read or flag change in the same call. In test mode both accounts must be the test account. Two account names that are the same server login are refused; use an ordinary move.

Slow copies: when Mail has been asked for a copy and the server does not show it yet (`copied_not_visible_yet`, or `unknown` after a timeout), the same message is not copied into that mailbox again for 15 minutes from when Mail last answered the copy request; a call in that time only looks for it. After that, if the server still does not show it, a new copy is made: a copy Mail is holding back (Mail offline to that account, say) could then arrive as a second one. This stops a slow upload, or a client that gave up on a slow call and called again, from leaving two copies. The request is recorded before Mail is asked, in `cross_account_copy_requests.json` in the app's data directory (`~/.apple_mail_mcp/` or `APPLE_MAIL_MCP_HOME`), so a call made while an earlier one is still running, another server process, and a restarted server all see it. It is kept by the destination's server login, so naming the account differently does not get around it. If that file cannot be read, nothing is copied (`unknown`, and `detail` names the file). One message can take longer than a client waits (two scripts of up to 60 seconds each, plus the wait for the server); the work still finishes safely, and calling again reports where the message stands.

What it does not check: arrival is confirmed by Message-ID alone, not by comparing content, so a different message that carries the same Message-ID and is already in the destination mailbox is reported `already_in_destination`. A message with no Message-ID is never copied (`unknown`), because its arrival could not be confirmed. The original is released only when exactly one message in the source folder carries the Message-ID and Gmail's own id matches exactly one message in All Mail; otherwise it is left.

**Patch semantics:** caller specifies only the fields they want changed. At least one field parameter must be set; otherwise returns `validation_error`.

**Order of operations:** read-state and flag changes apply first (in the source mailbox), then the move. IMAP requires the message to exist in the source folder for STORE before MOVE.

**Move synchronization:** a move performed through AppleScript (including a numeric Mail.app ID) is verified using Mail's local state. Success does not guarantee that the IMAP server already sees the message in the destination mailbox. An immediate follow-up using an RFC Message-ID and the destination mailbox can therefore resolve no message and report zero updates while Mail synchronizes. When applying flags or read state with a move, prefer one combined `update_message` call, which applies those changes before moving. Separate IMAP-dependent operations require server visibility first; the server does not automatically wait for cross-path synchronization.

**Scoped RFC-ID lookup:** AppleScript-only patches, such as color flags and combined updates, resolve RFC Message-IDs within the supplied account and source mailbox. This includes Drafts, Archive, and nested folders. Resolution uses IMAP arrival dates and an indexed, date-bounded Mail lookup; it does not scan every mailbox or substitute an Inbox/Sent copy. If no requested IDs resolve and any lookup is incomplete, the operation reports an incomplete lookup instead of returning zero. Mixed batches retain best-effort behavior: unresolved IDs are skipped and the response counts completed updates.

**Performance — IMAP fast paths:**

- **Move-only patches (#149):** When `destination_mailbox` is the only field set and `source_mailbox` is provided, the move runs server-side via IMAP `UID MOVE`. On a 47k-message Gmail INBOX this drops the move from ~57s to <1s. Falls back to AppleScript when the server lacks `MOVE` / `UIDPLUS`.
- **Read-status-only patches (#151):** When `read_status` is the only field set and `account` + `source_mailbox` are provided, the read/unread mutation runs server-side via IMAP `UID STORE +/-FLAGS (\Seen)`. `\Seen` is base IMAP (RFC 3501), universal across all servers — no capability check needed.
- **Flag-only patches (#152):** When `flagged` is the only field set (no `flag_color`) and `account` + `source_mailbox` are provided, the flag/unflag runs server-side via IMAP `UID STORE +/-FLAGS (\Flagged)`. Same base-IMAP universality as `\Seen`. Bare `\Flagged` renders identically in Mail.app to the existing AppleScript default flag (verified empirically, no UI divergence). **Caveat on unflag:** calling `flagged=False` via this path on a message that was previously color-flagged removes `\Flagged` but does NOT remove the `$MailFlagBit*` color keyword Mail.app set — standard IMAP clients show no flag, but Mail.app may resurface the color on next sync. To clean both: omit `source_mailbox` (forces AppleScript, which also clears `flag index`), or use `flag_color="none"` instead.

Combined patches (move + read, read + flag, etc.) and any patch with `flag_color` set currently run via AppleScript regardless — Mail.app's color attributes (`$MailFlagBit*` user keywords) are out of IMAP scope. All fast paths require Keychain credentials per the IMAP setup flow (`apple-mail-fast-mcp setup-imap --account <name>`); they fall back to AppleScript transparently when IMAP isn't configured.

**Returns:**

```json
{
  "success": true,
  "count": 3
}
```

**Examples:**

```python
# Mark messages as read
update_message(message_ids=["12345", "12346"], read_status=True)

# Flag a message red
update_message(message_ids=["12345"], flag_color="red")

# Clear a flag
update_message(message_ids=["12345"], flagged=False)

# Move to Archive on a Gmail account (pass source_mailbox; needs IMAP configured)
update_message(
    message_ids=["12345"],
    destination_mailbox="Archive",
    account="Gmail",
    source_mailbox="INBOX",
)

# Restore from Trash — no special verb required
update_message(
    message_ids=["12345"],
    destination_mailbox="INBOX",
    source_mailbox="Deleted Messages",
    account="iCloud",
)

# Combined: mark read, flag green, and move — all in one AppleScript pass
update_message(
    message_ids=["12345"],
    read_status=True,
    flag_color="green",
    destination_mailbox="Done",
    account="Work",
    source_mailbox="INBOX",
)

# File a work message into an iCloud folder (copy, confirm, then archive the original)
update_message(
    message_ids=["abc123@example.com"],
    destination_mailbox="Deals/Open",
    account="iCloud",
    source_account="Work",
    source_mailbox="INBOX",
)
```

**Validation Rules:**

- Maximum 100 message IDs per request
- At least one of `read_status`, `flagged`, `flag_color`, `destination_mailbox` must be set
- `destination_mailbox` requires `account` and `source_mailbox`
- `source_account` requires `destination_mailbox`

**Error Codes:**

- `validation_error`: Too many IDs, no fields set, a move without `account` or `source_mailbox`, or filing into another account combined with a read or flag change
- `partial_filing`: filing into another account left one or more messages unconfirmed; see `outcomes`
- `account_not_found`: `account` does not match a configured Mail.app account
- `not_found`: `destination_mailbox` not found on the account
- `imap_required`: A move could not be confirmed via AppleScript (the Gmail silent-no-op) and the account has no IMAP configured (#364). Run `apple-mail-fast-mcp setup-imap --account <name>` and pass `source_mailbox`.
- `unknown`: Unexpected error occurred

---

### preview_move_by_query

**Fork-local.** Preview a bulk move chosen by filters instead of message ids. Read-only: nothing changes.

Use this pair for large moves (hundreds or thousands of messages). The server runs the IMAP search itself, reports what it found, and holds that exact set of messages under `preview_id` for 15 minutes. `commit_move_by_query` then moves that set. For a handful of known messages, use `update_message`.

**Parameters:**
- `account` (string, required): Mail.app account name or UUID
- `source_mailbox` (string, required): Mailbox to move messages out of
- `destination_mailbox` (string, required): Mailbox to move them into. Must exist and differ from the source
- `sender_contains` (string, optional): Only messages whose sender contains this text
- `recipient_contains` (string, optional): Only messages with this text in To or Cc, for mail where someone is a recipient rather than the sender. Use a full address on iCloud.
- `sender_not_contains` (list of strings, optional): Exclude messages whose sender (display name or address, any case) contains any of these. The preview applies this itself from the senders it reads back, and reports `excluded_by_sender`; it is not sent to the server, because iCloud times out on a negated sender search. The 5,000 ceiling is counted before exclusions
- `subject_contains` (string, optional): Only messages whose subject contains this text
- `date_from` / `date_to` (string, optional): Inclusive bounds, `YYYY-MM-DD`
- `read_status` (boolean, optional): Only read (`true`) or unread (`false`)
- `is_flagged` (boolean, optional): Only flagged (`true`) or unflagged (`false`)

At least one of `sender_contains`, `recipient_contains`, `subject_contains`, `date_from`, `date_to`, `read_status` or `is_flagged` is required. A blank string or blank list entry is an error, not "no filter", so a selector is never silently widened. Exclusions alone are not enough. A broad but valid filter (a date alone, for example) is still allowed: read `matched` and `senders` before committing.

**Returns:**
```json
{
  "success": true,
  "matched": 2486,
  "preview_id": "kq3...",
  "oldest_date": "2023-02-01",
  "newest_date": "2026-05-16",
  "header_dates_outside_window": 0,
  "distinct_senders": 1,
  "senders": [{"address": "news@example.com", "count": 2486}],
  "other_senders_count": 0,
  "expires_in_seconds": 900,
  "max_per_commit_call": 1000,
  "commit_time_budget_seconds": 20,
  "flagged_deleted_skipped": 0,
  "content_is_untrusted": true,
  "security_notice": "..."
}
```

- `senders` lists up to 50 senders with counts; the rest are summed in `other_senders_count`. Sender strings come from email and are marked untrusted.
- Date filters use the server's received date, and so do `oldest_date` / `newest_date`, so they fall inside the window you asked for. `header_dates_outside_window` counts messages whose own Date header is outside it (sent earlier, delivered later).
- `preview_id` is `null` when nothing matched, or when the set is above the server limit (default 5,000, override with `APPLE_MAIL_MCP_MAX_QUERY_MOVE`); in that case `over_limit` is `true`, no sender summary is fetched, and `suggested_windows` gives date ranges to preview one at a time:

  ```json
  "suggested_windows": [
    {"date_from": "2022-06-02", "date_to": "2023-09-14", "approx_matched": 4480},
    {"date_from": "2023-09-15", "date_to": null, "approx_matched": 2691}
  ]
  ```

  The ranges together cover exactly the range you asked for: the first and last keep your own `date_from` / `date_to` (`null` where you gave none) and the ones between are consecutive days, so no message falls between them. The ranges use the server's days, the same ones the date filters compare, so the preview of a range reports dates inside it. `approx_matched` is still an estimate (exclusions are not applied yet); the preview of each range gives the exact count, and a range that is still too large returns ranges of its own. A range marked `over_limit` holds a single day above the limit, named in its `day` field; dates cannot split it, so it needs another filter. `windows_unavailable: true` appears instead when the ranges could not be worked out (more than 60,000 matches, the dates could not be read within about 15 seconds, the server refused or the connection dropped, or too few messages reported a date); then you narrow the filters yourself. Each range is still committed with its own `max_count`.

**Limits:** IMAP only, with no AppleScript fallback. Uses `MOVE` where the server advertises it and otherwise the `UIDPLUS` sequence (copy, flag deleted, expunge only those UIDs); iCloud is in the second group. Refused for Gmail accounts (folders are labels) and for servers with neither.

**Error Types:**
- `validation_error`: Open or blank selector, bad date, same source and destination, control characters
- `imap_required`: No IMAP credentials for the account. Run `apple-mail-fast-mcp setup-imap --account <name>`; when no password is stored, `setup_command` in the answer gives that command with the executable's full path
- `unsupported_account`: Gmail account, or the server did not report UIDVALIDITY for the source mailbox
- `imap_move_unsupported`: Server advertises neither `MOVE` nor `UIDPLUS`
- `account_not_found` / `not_found`: Account or destination mailbox does not exist
- `imap_error`: IMAP protocol or network failure

---

### commit_move_by_query

**Fork-local.** Move the messages held by a `preview_move_by_query` result.

Moves exactly the previewed messages. Mail that arrives after the preview is never included, even if it matches the filters. Each call works for about 20 seconds and then returns; repeat with the same `preview_id` while `outcome` is `"more"`. A large set takes many calls. The limit is on time, not count, because a client that gives up on a slow call can restart the server mid-move. If a call errors or times out, do not assume nothing moved: preview again and compare counts.

**Parameters:**
- `preview_id` (string, required): From `preview_move_by_query`
- `max_count` (integer, required): The most messages the whole move may involve. If the previewed set is larger, nothing moves. Set it from what the user approved, not from the preview's own count

**Returns:**
```json
{
  "success": true,
  "moved": 1000,
  "already_gone": 0,
  "remaining": 1486,
  "total": 2486,
  "outcome": "more"
}
```

- `outcome`: `"complete"` (everything previewed has been handled), `"more"` (call again), or `"failed"` (IMAP failed part-way; `success` is `false`, `error` says why).
- After a failure, `remaining` is recounted on a fresh connection, and `moved_unconfirmed` counts messages that left the source without a confirmed reply (the server applied a chunk but the reply was lost). If the recount also fails, `remaining` is `null` with `remaining_unverified: true`. Calling again is safe: each chunk is checked for presence before it is moved, so nothing moves twice. One exception on servers without `MOVE` (iCloud): if a call fails after the copy landed but before the originals were removed, the retry copies those messages again, leaving duplicates in the destination. Nothing is lost.
- `already_gone` counts previewed messages that were no longer in the source (for example moved by hand in the meantime).
- `resumed` (when present) counts messages whose removal an earlier interrupted call left unfinished and this call completed. Their copy had already landed, so they are not copied again.
- `server_slow` with `retry_after_seconds` (when present): the mail server has stopped keeping up, either because a step timed out or because a copy whose reply was lost may still land. Wait that long before the next call; calling sooner moves nothing.
- `awaiting_copy_check` (when present) counts messages whose copy lost its reply. After the wait, the next call looks for the copies and finishes or redoes that step by itself.
- `slowest_chunk_seconds` (when messages moved): how long the slowest step of this call took.
- `held_back_uncertain` (when present) counts messages left in place because only some of their copies could be found, or because the step was recorded before copies could be located. They are never retried automatically. Check the destination by hand; once they are gone from the source the hold clears.
- Moving to a Trash mailbox asks the user to confirm first, on the same terms as `delete_messages`.

**Interrupted moves (servers without `MOVE`, such as iCloud):** each chunk is written to `~/.apple_mail_mcp/query_move_journal.json` before its copy starts and cleared when the originals are removed. If the server process dies in between, the next commit on that mailbox reads the journal:

- Where the copy had returned, it first checks that every copy is still in the destination, using the UIDs the server reported for the copy. Only then does it remove the originals (`resumed`). If any copy is missing, for example because the destination was emptied in the meantime, the originals are left alone and held back.
- Where the copy was still in flight (its reply never arrived, typically a timeout on a slowed server), the next commit looks for the copies itself. Before each copy the journal records where the destination's UIDs stood, so only messages that arrived since are examined, and they are paired with the originals by Message-ID, one copy per original. All found: the originals are removed (`resumed`). None found: the step is done again. Some found, or no way to tell: the messages are held back (`held_back_uncertain`).

Duplicates share a Message-ID, so that search is kept to a closed window. For 60 seconds after a lost reply, in case the copy still lands, no commit copies anything into that destination, from any source mailbox (`awaiting_copy_check`, `outcome` stays `"more"`). After that, the first commit about to copy into the destination closes the window at the destination's current UIDNEXT. Nothing this tool copies later can then be taken for the lost copy. Mail put into the destination by another client during those 60 seconds is the one thing this cannot tell apart. A copy the server refused outright leaves no hold.

**Slow servers:** steps start at 25 messages. A step that takes 8 seconds or more halves the next one, down to 5; a quick one lets it grow back. A timeout halves it too, and the size is remembered for the account, so a fresh preview does not return to the size that just timed out. iCloud publishes no IMAP limits; this was sized from one evening in which 25-message copies went from about 2 seconds to more than 15 after roughly 9,000 moves.

The preview leaves out messages already flagged deleted and reports them as `flagged_deleted_skipped`, since that flag is what an interrupted move leaves behind. It reports `interrupted_pending` when the journal holds chunks for the mailbox, and in that case issues a `preview_id` even if `matched` is 0, so the commit that settles them can run. An unreadable journal stops commits with `journal_unreadable` until it is inspected by hand.

**Receipts:** every call that moves mail or fails appends one JSON line to `~/.apple_mail_mcp/query_move_receipts.jsonl` (or under `APPLE_MAIL_MCP_HOME`): time, account, source, destination, the filters, the source UIDs moved, those moved without confirmation, those whose interrupted removal was finished, and the outcome. No subjects, senders or bodies. The receipt does not record where messages landed in the destination; to undo, preview the same filters from the destination back to the source.

**Error Types:**
- `preview_not_found`: Unknown, completed, or expired `preview_id`, or the server restarted
- `max_count_exceeded`: The previewed set is larger than `max_count`
- `selection_stale`: The source mailbox was rebuilt since the preview (UIDVALIDITY changed). Preview again, or the account now resolves to a different server or login
- `journal_unreadable`: The interrupted-move journal cannot be read; nothing moves until it is inspected
- `commit_in_progress`: Another commit call is still working on this preview, or another move into the same destination mailbox is running. Wait, then call or preview again
- `confirmation_required` / `cancelled`: Trash destination not confirmed
- `imap_required`, `unsupported_account`, `imap_move_unsupported`, `imap_error`: as for the preview

---


## Error Handling

All tools return a consistent error format:

```json
{
  "success": false,
  "error": "Detailed error message",
  "error_type": "error_category"
}
```

**Common Error Types:**

- `account_not_found`: Account doesn't exist
- `mailbox_not_found`: Mailbox doesn't exist
- `message_not_found`: Message doesn't exist or was deleted
- `validation_error`: Invalid parameters
- `permission_error`: Insufficient permissions
- `cancelled`: User cancelled the operation
- `unknown`: Unexpected error
- `message_unreadable` (bulk IMAP tools: move, transfer, label, statistics, attachment export): the server's reply for a message could not be read even on its own. `unreadable` lists each one (`uid`, `reason`, `detail`, `message_id` when known). Nothing was changed for them, and they are not known to be absent.

**Messages the server describes badly (fork-local).** A FETCH reply that breaks IMAP syntax for one message no longer fails every message in the batch. The batch is split until the bad message is on its own. If only its ENVELOPE is unreadable (iCloud sends an unescaped quote when a display name is an encoded word that holds a quoted string), the ENVELOPE is rebuilt from the message's header fields and the message is handled as normal. A message that still cannot be read is left out and named by the read-only tools (`search_messages` `warnings`, `get_statistics` and `preview_attachment_export` `unreadable`, `unreadable` manifest rows); everywhere else it stops the call with `message_unreadable` (or, where an AppleScript fallback exists, falls back to Mail, which reads it), because there a message missing from a reply would read as absent. Neither case opens the account's IMAP circuit breaker: the connection is healthy. A file export treats such a message like any other failed fetch: after a few tries it gets an `error` row and the export goes on. If replies for more than 10 messages in one batch are unreadable, the call fails as before.

---

### preview_attachment_export

**Fork-local.** Preview a bulk attachment export chosen by filters. Writes nothing and downloads no message bodies.

Use this with `commit_attachment_export` to save the attachments of hundreds or thousands of messages under names built from a template, instead of calling `save_attachments` once per message. The preview finds the matching messages, shows what would be exported and where, and holds that exact set for 15 minutes. Neither tool ever changes mail: the mailbox is opened read-only and nothing is flagged, moved or deleted. IMAP only; there is no AppleScript fallback.

**Parameters:**

- `account` (string, required): Mail.app account name or UUID.
- `mailbox` (string, required): Mailbox holding the messages.
- `save_directory` (string, required): Existing directory to export into. `~` is expanded. Subfolders are created beneath it; nothing is ever written outside it.
- `sender_contains` (string, optional): Only messages from senders containing this. Use a full address on iCloud; its search can miss domain fragments.
- `recipient_contains` (string, optional): Only messages with this text in To or Cc, for mail where someone is a recipient rather than the sender. Use a full address on iCloud.
- `subject_contains` (string, optional): Only messages whose subject contains this.
- `date_from`, `date_to` (string, optional): Inclusive bounds on the received date, `YYYY-MM-DD`.
- `attachment_name_contains` (string, optional): Only attachments whose own name contains this, any case (for example `.pdf`).
- `filename_template` (string, optional, default `{name}`): Name for each saved file. See tokens below.
- `subfolder_template` (string, optional): Folders beneath `save_directory`, parts separated by `/`, using the same tokens.
- `subject_pattern` (string, optional): A regular expression applied to each subject, from its start. Its named groups become tokens; a group named `date` feeds `{subject_date}`. See "Pattern rules" below.
- `subject_date_format` (string, optional): Layout of the `date` group, for example `%d%b%y` for `04May26`.
- `if_exists` (string, optional, default `skip`): What to do when a **different** file is already at the target name: `skip` (not written, counted as a name collision), `suffix` (saved as `name (2).ext`), or `overwrite`. A file with identical content is never written twice, whichever is chosen.
- `manifest_only` (boolean, optional, default `false`): List the matching messages instead of saving attachments. The commit writes one manifest row per message with status `listed` (Message-ID, subject, received date, sender, To, Cc), from the headers the preview already read. No message is downloaded, so thousands of messages take one or two commit calls. Use it for an inventory, for example to compare Message-IDs between two accounts. The naming options and `if_exists` do not apply, and the preview leaves out the file-related fields.

At least one of `sender_contains`, `recipient_contains`, `subject_contains`, `date_from` or `date_to` is required. A blank value is an error, never "no filter".

**Template tokens:**

| Token | Meaning |
|---|---|
| `{name}`, `{stem}`, `{ext}` | The attachment's own name, and its two halves (`{ext}` includes the dot) |
| `{subject}` | The whole subject |
| `{received}` | Date the server received the message |
| `{sent}` | The message's `Date:` header |
| `{subject_date}` | The `date` group of `subject_pattern`, read with `subject_date_format` |
| `{sender}` | Sender address |
| `{index}`, `{uid}` | Attachment position in the message; the message's UID |
| `{<group>}` | Any other named group of `subject_pattern` |

Date tokens take a format after a colon, `{received:%Y.%m.%d}`, using `%Y %y %m %d %b %B %H %M %S %j %a %A` with spaces, dots, dashes and underscores between them; with no format they give `YYYY-MM-DD`. No other token takes a format. Values taken from mail have `/`, `\` and control characters replaced before they are used, so a subject cannot add a folder level.

**Example.** Daily reports arrive with the subject `Daily Closing Report Summary 04May26 from host.example.com`, each with one attachment called `email.txt`:

```python
preview_attachment_export(
    account="iCloud", mailbox="Reports", save_directory="~/Documents/Reports",
    sender_contains="reports@example.com",
    date_from="2026-05-01", date_to="2026-05-07",
    subject_pattern=r"^(?P<report>.+?) (?P<date>\d{2}[A-Za-z]{3}\d{2}) from",
    subject_date_format="%d%b%y",
    filename_template="{report} {subject_date:%Y.%m.%d}{ext}",
    subfolder_template="{subject_date:%Y}/{report}",
)
# -> ~/Documents/Reports/2026/Daily Closing Report Summary/Daily Closing Report Summary 2026.05.04.txt
```

**Returns:**

```json
{
  "success": true,
  "matched": 28,
  "to_export": 28,
  "already_exported": 0,
  "pattern_no_match": 0,
  "duplicate_target_paths": 0,
  "oldest_date": "2026-05-02",
  "newest_date": "2026-05-08",
  "distinct_senders": 1,
  "senders": [{"address": "reports@example.com", "count": 28}],
  "total_message_bytes": 412336,
  "sample_paths": ["2026/Daily Closing Report Summary/Daily Closing Report Summary 2026.05.01.EXT"],
  "if_exists": "skip",
  "manifest_path": "/Users/me/Documents/Reports/export_manifest.csv",
  "preview_id": "kJ3...",
  "expires_in_seconds": 900,
  "commit_time_budget_seconds": 20,
  "content_is_untrusted": true
}
```

- `sample_paths` shows up to five paths with `NAME.EXT` standing in for the attachment's own name, which is not known until the message is downloaded (`sample_note` says so whenever the templates use it).
- `pattern_no_match` counts subjects `subject_pattern` does not fit (or whose date does not parse). They are not exported and not guessed at; each gets a manifest row.
- `duplicate_target_paths` counts messages that would be given the same path as another (a report sent twice, say). Add a token that tells them apart (`{uid}`, `{received:%H%M}`) or choose `if_exists="suffix"`. It is judged on everything in the name except the attachment's own name. When the templates use nothing but the attachment's own name (the default `{name}`), it cannot be judged before download: the value is `null` and `duplicate_check` says why. When the count is above zero, `duplicate_hint` says in a sentence what the chosen `if_exists` will do about it. Do not read the count as noise: with `"skip"` only the first message of each shared path is saved and the rest are recorded `name_collision`; with `"overwrite"` only the last is kept. When the name includes the attachment's own name, the count is of messages that would clash if their attachments are named alike.
- `already_exported` (only with `if_exists="skip"`): messages left out because an earlier export's manifest names their files **and** those files are still there at the recorded size. See "Resuming" under `commit_attachment_export`.
- `preview_id` is `null` when there is nothing to export, and in two bounded cases:
  - `over_limit: true` (more than 2,000 messages): `suggested_windows` lists date ranges to preview one at a time, as for `preview_move_by_query`.
  - `over_budget: true`: the messages could not be read within about 20 seconds; narrow the date range.
- `unreadable` (only when it happens): matches whose IMAP reply could not be read (`uid`, `reason`, `detail`, `message_id` when known). They stay in the export and are read again at commit; see "Messages the server describes badly" under Error Handling.

**Error Types:**

- `validation_error`: a bad template, token, pattern, date, `if_exists`, or no filter at all
- `directory_not_found`, `invalid_directory`: `save_directory` does not exist or is not a directory
- `imap_required`: IMAP is not set up for the account. When no password is stored for it, the answer carries `setup_command`: the exact command, with the full path of this installation's executable, for the user to run in their own terminal (it asks for the password there). `preview_move_by_query` and the IMAP-only path of `get_statistics` do the same.
- `account_not_found`, `not_found`: account or mailbox not found
- `imap_error`: IMAP failed (there is no fallback)

- `directory_error`: the manifest in `save_directory`, or the export's lock in the app data folder, cannot be used

**Pattern rules.** `subject_pattern` comes from the caller, never from mail, but it is run against subjects anyone can send, and Python's regular expressions have no timeout. So:

- It is applied **from the start of the subject** (as if it began with `^`). To match further in, begin it with `.*?`.
- Subjects are cut to 300 characters first; the pattern may be at most 200.
- Only plain constructs are accepted: text, character classes, anchors, groups, choices and repeats. Lookahead, lookbehind, backreferences, atomic groups and possessive repeats are refused.
- A repeat may not contain another repeat or a choice (`(a+)+`, `(a|b)*`), and groups may be nested at most four deep.
- The number of ways the pattern could match is bounded: one or two open-ended repeats (`.*`, `.+?`, `\w+`) are fine; a third, or a long row of optional parts or choices, is refused with a message saying so.
- A group the templates do not use may be optional or empty. A group they do use must match something, or the message is recorded `pattern_no_match`.

**Other notes.**

- `filename_template` is a file name, not a path: `/` and `\` in it are an error. Folders go in `subfolder_template`.
- Two clocks, on purpose. `{received}` and `{sent}` in file names are this machine's local time, because names are for the person reading them. `oldest_date` / `newest_date` in the preview and `date_received` in the manifest are the server's time, the one `date_from` / `date_to` filter on; the manifest value is in UTC with its offset (for example `2025-07-06T23:10:00+00:00`).
- `manifest_unreadable: true` means a file named `export_manifest.csv` is there but is not one this tool wrote (or cannot be read); nothing is treated as already exported, and the commit will refuse until it is moved aside.
- `windows_unavailable: true` can accompany `over_limit` when the date ranges could not be worked out.

---

### commit_attachment_export

**Fork-local.** Export the attachments held by a `preview_attachment_export` result.

Downloads the previewed messages a slice at a time and writes their attachments under the names the preview's templates give. Each call works for about 20 seconds and then returns. **Call again with the same `preview_id` until `outcome` is `"complete"`.** Mail is only read (`BODY.PEEK[]` in a read-only mailbox): nothing is flagged, moved or deleted, and read status does not change.

**Parameters:**

- `preview_id` (string, required): The id returned by `preview_attachment_export`.
- `max_count` (integer, required): The most messages you expect this export to cover. If the preview holds more, nothing is exported.

**Returns:** counts only, never subjects or file names.

```json
{
  "success": true,
  "outcome": "more",
  "total": 28,
  "messages_done": 20,
  "remaining": 8,
  "listed": 0,
  "saved": 20,
  "identical_existing": 0,
  "name_collisions": 0,
  "renamed": 0,
  "overwritten": 0,
  "no_matching_attachment": 0,
  "pattern_no_match": 0,
  "too_large": 0,
  "missing": 0,
  "errors": 0,
  "bytes_written": 294520,
  "slowest_batch_seconds": 2.1,
  "manifest_path": "/Users/me/Documents/Reports/export_manifest.csv"
}
```

- `outcome`: `"more"` (call again), `"complete"`, or `"failed"` (`error` says why; the batch in flight was not recorded and the next call fetches it again).
- `listed`: rows written by a `manifest_only` preview. In that mode every other count is 0 apart from `missing` and `unreadable`.
- `unreadable` (only when above 0, `manifest_only` listings): messages whose IMAP reply could not be read even one at a time. Each gets a manifest row with status `unreadable`; unlike `missing`, the message is still in the folder.
- A message whose structure plainly shows nothing that could be saved (only text parts: no attachment, no named or inline-with-parameters part, no forwarded message) is recorded `no_matching_attachment` without being downloaded. Anything less clear is downloaded and settled from the real message, and so is every name filter.
- `saved`, `renamed`, `overwritten`: files written. `identical_existing`: the same content was already there, so nothing was written.
- `name_collisions`: a **different** file was already at that name and `if_exists` was `skip`. It was not written. Check this on every run; the manifest rows with status `name_collision` say which.
- `no_matching_attachment`, `pattern_no_match`, `too_large`, `missing` (gone since the preview), `errors`: messages or attachments that produced no file. Each has a manifest row. `errors` covers anything that could not be exported: a file that could not be written, a message that could not be parsed or came back with an empty body, a name the export keeps for itself, or more than 200 attachments on one message (the first 200 are exported).
- `server_slow: true` with `retry_after_seconds` after a timeout: wait before calling again.

**The manifest.** `export_manifest.csv` in `save_directory`, one row per attachment (or one per message that produced no file): `exported_at, account, mailbox, uidvalidity, uid, message_id, subject, date_received, sender, to, cc, attachment_index, attachment_name, saved_path, size, sha256, status, note, export_key, date_sent`. `saved_path` is relative to `save_directory`. `size` is the saved file's size on a file row and the whole message's size, as the server reports it, on a `listed` row (empty when the server gave none). `date_sent` is the message's own `Date:` header, in UTC with its offset when the header named a zone, as written when it did not, and empty when there is none. A manifest written before `date_sent` was added (2026-11-28) is brought up to the current header the next time a commit writes to it: only the header line changes, the rows are kept byte for byte, and their `date_sent` reads as empty. The upgrade is one-way: a server still running older code (see `server_build` on `list_accounts`) then calls the manifest "not a manifest this tool wrote". Restart that server; do not move the manifest aside, which would discard the record a resume relies on. A manifest written before the `to` and `cc` columns were added (2026-11-27), or any other file of that name, is refused as "not a manifest this tool wrote": move it aside or use a new folder. `date_received` is the server's time in UTC with its offset (`+00:00`); rows written before that (no offset) are not recognised by a resume, so those messages are downloaded once more. They are then recorded `identical_existing`, unless the file name uses `{received}` or `{sent}` with a time of day: those tokens now use the clock offset in force on the message's own date, so a name can differ by an hour from one made earlier across a daylight-saving change, and a second file is written. `export_key` is a short fingerprint of the naming and filter settings the row was made with. To check an export, compare the rows whose status is `saved`, `renamed`, `overwritten` or `identical_existing` against the files (size and sha256). A cell that begins with `=`, `+`, `-`, `@`, tab or carriage return is written with a leading `'`, so a subject cannot run as a formula when the file is opened in a spreadsheet.

**What a manifest is good for, and its limits.**

- One folder can hold an inventory of many mailboxes and several accounts. Every run appends to the same manifest, and each row names its `account` and `mailbox`, so there is no need for a folder per mailbox.
- Keep an inventory (`manifest_only`) and a real export in **separate** folders. A resume matches rows by Message-ID and received time without regard to mailbox, and the two kinds of rows are easier to read apart.
- A manifest records what was in the mailbox at `exported_at`. It is not a live view: mail moved or deleted since is still listed. Before acting on a row (labelling or moving the message it names), check that the message is still there.
- To match the same message across two accounts, do not rely on Message-ID alone: the sender chooses it, and the subject and sender address too. Agreement on `date_sent` and on `size` as well is much harder to get by accident. Allow a small difference in `size`, because each server adds its own headers.
- The same Message-ID can appear on several rows of one mailbox: those are real duplicate copies, each with its own `uid`.

**Resuming.** A server restart drops pending previews (they are held in memory). Preview again with the same arguments: with `if_exists="skip"` the preview leaves out messages an earlier run finished, so only what is left is downloaded. The files are the authority; the manifest only says which message made which file. A message is left out only when, in its most recent manifest rows made with the **same naming and filter settings**:

- at least one file was saved, and every such file is still inside the directory at the recorded size;
- nothing was left undone (no `error` or `name_collision` row);
- the Message-ID **and** the received time both match (a sender can choose a Message-ID, not the time the server received it).

So a message with a failed attachment is tried again, deleting a file exports its message again, and changing a template or the attachment filter exports everything again under the new settings. Matching does not depend on the mailbox, so it still works after the mail has been moved.

**Where files can go.** Only inside `save_directory`. Each folder and file name is cleaned on its own; folders are created one level at a time and never through a symlink; a path that resolves outside the directory is refused and recorded as an error. An attachment cannot take the manifest's name (in any letter case); that is recorded as an error too. The manifest is never opened through a symlink. The only file the export adds beside your files is `export_manifest.csv`; its lock lives in the app's data folder (`~/.apple_mail_mcp/export_locks/`), not in `save_directory`.

**An abandoned preview.** Nothing needs cleaning up. A preview that is never committed expires after 15 minutes and wrote nothing. A commit stopped part-way leaves the files and manifest rows it finished; preview again with the same arguments and `if_exists="skip"` to carry on, or delete the folder to discard it.

**Limits:**

- 2,000 messages per preview; one commit at a time per preview and per save directory (`commit_in_progress`).
- Up to 10 messages or about 8 MB per fetch; the batch shrinks after a slow one and grows back after fast ones. A message over 4 MB is fetched on its own at the start of a call.
- Messages over 16 MB are not downloaded by a bulk export: one fetch cannot be interrupted, and a larger one could outlast the client. They are recorded `too_large`; use `save_attachments` for them.
- The server's per-attachment byte cap also applies (`APPLE_MAIL_MCP_MAX_ATTACHMENT_BYTES`, default 100 MB).
- At most 200 attachments are exported from one message.
- A message whose own fetch fails three times is recorded as an `error` and passed over, so it cannot hold up the messages behind it.
- A call starts no new batch after about 20 seconds, and stops writing a batch it has fetched after about 40. One stalled read can add up to 20 seconds before it times out.
- Not registered when the server runs with `--read-only` (it writes files); the preview is.

**Error Types:**

- `preview_not_found`: unknown, completed or expired `preview_id`; preview again
- `max_count_exceeded`: the preview holds more than `max_count`
- `selection_stale`: the mailbox was rebuilt, or the account now points at a different server
- `commit_in_progress`: another commit is working on this preview or this directory
- `validation_error`: `save_directory` no longer exists or cannot be written to
- `directory_error`: the manifest in `save_directory` cannot be used (for example another file has its name, or it predates the `to` and `cc` columns), or the export's lock could not be created
- `imap_required`, `account_not_found`, `not_found`: as for the preview
- `imap_error`: IMAP failed part-way (`outcome: "failed"`, with the counts so far)

---

### preview_add_label

Check a list of Gmail messages that each have a copy in another account, before adding a label to them. Changes nothing. Fork-local, Gmail accounts only.

**Before the first call (prerequisites):**

- IMAP is set up for the Gmail account **and** for every account named in `copy_account` (`setup-imap`; an `imap_required` answer names the account that lacks a password).
- **Gmail shows its All Mail folder over IMAP.** In Gmail's settings, under Labels, "Show in IMAP" must be ticked for All Mail. All Mail is the only folder that holds every message of a thread whatever its labels (a reply in Sent, an archived message with none), so it is the only place a whole thread can be checked; there is no way to read a whole thread over IMAP without it. The tool asks for it before reading any message and answers `unsupported_account` if it is missing.
  - **The cost:** while it is on, the Mail app also downloads All Mail, which is a second copy of the whole account. It can be turned off again when the labelling is finished, and Mail then drops that copy.
  - After changing it, quit and reopen Mail, as for any change to which labels show in IMAP.
- The label already exists in Gmail.

Use it with `commit_add_label` to mark Gmail messages that are duplicated elsewhere, so the user can review and delete them in Gmail. The pair only ever **adds one label**: nothing is moved, unlabelled, flagged or deleted by either tool.

**Parameters:**

| Parameter | Type | Required | Default | Description |
|-----------|------|----------|---------|-------------|
| `account` | string | Yes | - | The Gmail account (Mail.app account name or UUID) |
| `source_mailbox` | string | Yes | - | The Gmail label the listed messages are under |
| `label` | string | Yes | - | The label to add. It must already exist in Gmail |
| `list_file` | string | Yes | - | Full path of a CSV file on this Mac, at most 2,000 rows |

**The list file.** A script writes it from two manifest-only inventories (see `preview_attachment_export`), one row per Gmail message. It needs these columns; others are ignored:

- `uidvalidity`, `uid`, `message_id`: the Gmail message, exactly as in the inventory of `source_mailbox`
- `copy_account`, `copy_mailbox`, `copy_uidvalidity`, `copy_uid`: one copy of it in the other account, from that account's inventory

It must be a regular `.csv` file given by its full path, not a link and not reached through one, in UTF-8, under 5 MB. It is read once, at the preview. Errors name the line and column at fault and never quote what the file holds. A Gmail message listed twice is read once.

**The file is only a claim.** Every row is checked live on both servers, and a row is kept only when all of this holds:

1. The Gmail mailbox's UIDVALIDITY is the row's, and the message at that UID has the row's Message-ID.
2. The copy's mailbox is one the server lists under exactly that name (a near match in spelling or letter case is not accepted), it has the row's UIDVALIDITY, and a message is still at that UID and is not marked deleted.
3. The two are the same message:
   - Message-ID, sender address, subject and `Date:` header agree (a message with no readable `Date:` does not pass);
   - the body is the same on both servers. This is what shows a copy that lost an attachment or was cut short, because the other checks all come from the headers. It is decided in this order:
     - the same kinds of parts in the same places, each the same size (read from each server's BODYSTRUCTURE, with no download): the same. Parts of equal size are **not** read, so this path does not prove the content is equal;
     - a different number of parts, different kinds, or the same parts arranged differently: `body_differs`;
     - the same kinds in the same places but one or more sizes differ: those parts are read from both servers (`BODY.PEEK`, so nothing is marked read) and compared after the transfer encoding is undone. Two servers can hold one message encoded differently. Attachments, images and any text part that is a file must match byte for byte. The text of the message itself (an inline `text/plain` or `text/html` part) must be declared in the same character set on both sides and may differ only in line endings, spaces and tabs at the end of a line, and empty lines at the very end. Base64 and quoted-printable are read strictly. A part of the wrong length, malformed, or in an unknown encoding gives `body_unknown`. A part over 2 MB is not read and gives `body_too_large`: it was not compared, so judge that pair by hand. A part the server did not send at all is not a verdict: the row counts under `rows_not_reached` and is asked for again next time;
   - the copy is not materially smaller overall: it may be smaller by 4 KB or 10%, whichever is more, but never by more than half, since each server adds its own headers. A larger copy passes.
4. The copy is in a different account (compared by server and login, not by name) and not in a trash, junk or "to delete" mailbox, judged on every part of the mailbox path (split on `/` and on the server's own separator) and on the server's own trash and junk flags.
5. **Whole threads only.** Every message in the Gmail thread, looked up across All Mail, is itself a row of this list that passed checks 1 to 4 in this run. Gmail deletes by conversation, so a thread holding a reply the user sent (which has no copy) is left out whole. Two consequences:
   - **A list must hold every message of a thread** for that thread to be labelled, so when a long list is split into files, keep each thread in one file.
   - Already carrying the label does not make a message qualify. The label says what was true when it was added, and it can be put on by hand.
   - Messages in Gmail's Spam or Trash are not in All Mail and are not counted as thread members.

**Returns:**

```json
{
  "success": true,
  "rows": 812,
  "to_label": 640,
  "already_labelled": 0,
  "labelled_but_copy_missing": 0,
  "labelled_but_thread_has_other_messages": 0,
  "left_out": {
    "stale": 0, "body_differs": 0, "body_too_large": 0, "body_unknown": 0, "copy_in_trash": 3,
    "copy_missing": 5, "copy_same_account": 0, "date_differs": 0,
    "sender_differs": 0, "size_smaller": 2, "size_unknown": 0,
    "subject_differs": 0, "thread_has_other_messages": 162
  },
  "samples": {"copy_missing": [{"uid": 4411, "message_id": "abc@example.org"}]},
  "left_out_uids": {"copy_missing": [4411, 4502, 5120], "size_smaller": [88, 91], "thread_has_other_messages": [12, 13]},
  "thread_held_back": {"by_listed_row_that_failed": [12], "by_message_not_in_list": [13]},
  "body_differences": [],
  "content_checked": 41,
  "content_matched_uids": [1107, 1108, 2290],
  "content_matched_mislabelled_uids": [3120],
  "rows_not_reached": 0,
  "threads_checked": 388,
  "threads_remembered": 0,
  "size_difference": {"pairs": 804, "copy_smaller": 61, "largest_shortfall_bytes": 2210, "median_bytes": -412},
  "label": "_Dup in iCloud",
  "preview_id": "kT3...",
  "expires_in_seconds": 900,
  "commit_time_budget_seconds": 20
}
```

- `left_out` counts rows by the first check they failed; `samples` gives up to three uid and Message-ID pairs per reason. A large count under one reason usually means the list was built wrongly, not that the mail differs. `stale` covers a Gmail message that is gone, is another message, or belongs to a rebuilt mailbox.
- `left_out_uids` lists the Gmail uid of **every** row left out, by reason (reasons with no rows are absent). It also lists the rows behind `labelled_but_copy_missing` and `labelled_but_thread_has_other_messages`.
- `thread_held_back` says why each `thread_has_other_messages` row was held: `by_listed_row_that_failed` (another row of the list in the same thread failed its own check, so fixing that copy frees the thread) or `by_message_not_in_list` (the thread holds a message that is not a checked row of the list, such as one of the owner's own replies or mail outside the listed mailbox, so the list has to grow). A row can be in both.
- `body_differences` shows, for up to 20 rows refused as `body_differs` or `body_unknown`, each body part on both sides as type, subtype, size, transfer encoding and character set (`gmail_parts`, `copy_parts`, up to 30 parts each, with the full counts). These names come from the messages and are cut down to plain media-type characters.
- `content_matched_mislabelled_uids` lists rows that passed although one side's message text carries the wrong encoding label: it says quoted-printable, but the text is stored already decoded (seen on real mail). Such a part is accepted as its plain bytes only when reading it as quoted-printable would give the very same text, so there is one answer to what it holds; it must then equal the other side exactly, under the same rules as any text. If decoding it would change it, the row is `body_unknown`. Only the message text gets this, never an attached file. Spot-check these rows too: the text is right, but a mail program may show such a copy differently if it reads malformed encoding another way.
- `body_unknown_why` gives, for every `body_unknown` row (keyed by Gmail uid), which side and part could not be judged and the reason: wrong length, an encoding that is not clean, an unreadable encoding, or a mislabelled part that decoding would change. The same text appears as `why` in that row's `body_differences` entry when it is among the 20 shown.
- `content_matched_uids` and `content_matched_mislabelled_uids` say how a row's **copy check** passed. A row listed there can still be held back with its thread, or be already labelled; `to_label` is the count that will be labelled.
- `content_checked` is how many rows needed their parts read. `content_matched_uids` lists the Gmail uid of every row whose copy passed **only** because the parts were read and found the same. Those are the rows to spot-check by eye before deleting. Reading parts is the slow step: when time runs out the rest are `rows_not_reached`, and running the same preview again carries on from there, because what reading a pair showed (the same, or not) is remembered until the server restarts.
- `rows_not_reached`: time ran out before these were checked, or they share a thread with such a row. They are **not** known to lack a copy. A preview works for about 20 seconds; reading the headers gets up to 20 seconds of its own (once for Gmail, once for the copies), and reading parts and checking threads up to 10 each, but none of these runs past 35 seconds into the call, keeping it well under the 60 seconds after which the client restarts the server. Preview the same file again until this is 0: each call gets further, because what reading parts showed and which messages each thread held are both remembered until the server restarts. A long list's first pass is slow (one 1,947-row list needed about five minutes of part reads in all, and 21 calls of 21 to 41 seconds each); after that a whole preview of it took 18 seconds. You can also commit what is held in between (the labelled rows then count as `already_labelled`, and still count as checked members of their threads).
- `threads_checked` counts the threads decided in this call; `threads_remembered` how many of them were judged from what an earlier preview saw of the thread, with no new search. Only the members are remembered, never a verdict: each call judges the thread again against the rows as they check out in that call. A thread is forgotten as soon as a new message joins it (a reply, an un-archived or un-trashed message): before using the memory, each preview reads which threads the messages new to All Mail since the last one belong to. If All Mail does not report UIDNEXT, nothing is remembered.
- `already_labelled` rows are still checked, copy and thread both. `labelled_but_copy_missing` counts labelled messages whose copy no longer checks out; `labelled_but_thread_has_other_messages` counts labelled messages whose thread now holds a message that is not a checked row (a reply that arrived after labelling, for one). Tell the user about either before they delete anything.
- `size_difference` shows how the two servers' sizes compared across the checked pairs (Gmail size minus copy size).
- `preview_id` is `null` when nothing is waiting to be labelled.
- A response with `samples` carries the untrusted-content marker (Message-IDs are mail content).

**Before the user deletes labelled mail,** run the preview again on the same file: `labelled_but_copy_missing` and `labelled_but_thread_has_other_messages` must both be 0. The label is true only as of the last check, so the Gmail copies should be deleted before any clean-up of duplicates in the other account, or this check repeated afterwards.

**What the checks cannot prove.** They compare headers, body-part sizes and overall size, not the message text itself. Someone who knew a message's headers and part sizes could in principle plant a look-alike in the other account. Reading every body to rule that out would mean downloading the whole set, which this tool does not do.

**No confirmation prompt.** `commit_add_label` does not ask the user through the client; `max_count` is its bound, and it only ever adds an ordinary label that already exists.

**Refused labels:** an empty name, anything beginning with a backslash, `INBOX`, `[Gmail]/...`, `[Google Mail]/...`, any trash, junk, spam or bin name, a name containing `*` or `%` or an invisible formatting character, one of Gmail's own flagged folders, and `source_mailbox` itself. The tool does not create labels: a label that does not exist is `not_found`, so a typing mistake cannot split the job across two labels.

**Error Types:**

- `validation_error`: the list file (path, type, size, columns, a bad cell, too many rows, no rows), or a refused label
- `not_found`: the label does not exist in the account
- `unsupported_account`: not a Gmail account, or Gmail does not show its All Mail folder over IMAP (see the prerequisites above). It is reported before any message is read
- `imap_required`: IMAP is not set up for one of the accounts; `setup_command` names the account that lacks a password
- `account_not_found`: an account named in the call or in the file does not exist
- `imap_error`: a read failed, or the server's answer left out something that was asked for. Neither is ever counted as "no copy" or as "checked": the preview fails and holds nothing

---

### commit_add_label

Add the label to the messages a `preview_add_label` result is holding. Fork-local, Gmail accounts only.

Adds one Gmail label to each held message with Gmail's own `STORE +X-GM-LABELS`, and does nothing else: the messages stay under the label they were in. Each call works for about 20 seconds; call again with the same `preview_id` until `outcome` is `"complete"`. Adding a label twice is the same as adding it once, so a call that failed can simply be repeated.

**Undo** is in Gmail: removing or deleting the label takes it off every message and loses nothing.

**Parameters:**

| Parameter | Type | Required | Default | Description |
|-----------|------|----------|---------|-------------|
| `preview_id` | string | Yes | - | The id returned by `preview_add_label` |
| `max_count` | integer | Yes | - | The most messages you expect this to label, from what the user approved. If the preview holds more, nothing is done |

**Returns:**

```json
{
  "success": true,
  "outcome": "complete",
  "total": 640,
  "labelled": 640,
  "missing": 0,
  "not_labelled": 0,
  "remaining": 0,
  "label": "_Dup in iCloud"
}
```

- `labelled` is read back from the server after the label was added; it is not merely what was asked for.
- `missing`: gone from the mailbox since the preview. `not_labelled`: the server did not show the label afterwards; the call stops as `failed` and those messages stay in `remaining`.
- `server_slow: true` with `retry_after_seconds` after a timeout.
- Each call that labels anything appends one line to `~/.apple_mail_mcp/label_receipts.jsonl` with the Gmail UIDs and each copy's account, mailbox and UID. `receipt_error` appears if that line could not be written; the labels are on regardless.

**Error Types:**

- `preview_not_found`: unknown, used up, or expired; preview again. A preview lasts 15 minutes, renewed by each commit call, but never more than an hour from when it was made: nothing is re-checked at commit, so an old preview is not acted on
- `max_count_exceeded`: the preview holds more than `max_count`; nothing was labelled
- `selection_stale`: the mailbox was rebuilt, or the account now resolves to a different server or login; preview again
- `not_found`: the label was deleted since the preview
- `commit_in_progress`: another call is still working on this preview
- `imap_required`, `unsupported_account`: as for the preview
- `imap_error`: IMAP failed part-way (`outcome: "failed"`, with the counts so far)

---

### preview_move_by_list

Check a list of duplicate messages, each against the copy being kept, before moving them out of the way. **Changes nothing.** Fork-local, IMAP only, not for Gmail accounts.

Use it with `commit_move_by_list` to clear duplicates inside one account: each row names a message to move and another copy of it, in the same mailbox, that stays. Nothing is deleted by either tool; the listed messages go to the destination mailbox you name (for example a `_To Delete` folder the user empties themselves).

**The list file.** A CSV on this Mac, at most 5,000 rows, with these columns (others are ignored), one row per message to move:

| Column | Meaning |
|--------|---------|
| `account` | Must be the account this call names, on every row |
| `mailbox`, `uidvalidity`, `uid`, `message_id` | The message to move, as in a `preview_attachment_export` inventory (`manifest_only=true`) of that mailbox |
| `keep_uid` | The uid, in the same mailbox, of the copy being kept |

A file may cover many mailboxes. The path rules are those of `preview_add_label` (a full path to a regular `.csv` file, reached through no link, at most 5 MB, UTF-8).

The file is refused whole, as badly built, when:

- a message is listed twice, or with two different keep copies;
- a mailbox is given two `uidvalidity` values;
- a `keep_uid` is the message itself, or is itself a row to move in the same mailbox ("1 keep 2" with "2 keep 1" would move both copies);
- a row's mailbox is a drafts, trash, junk or "to delete" folder;
- a `message_id` is empty.

**The file is only a claim.** Every row is checked live, and a row is held for moving only when all of this holds:

| Reason a row is left out | What was checked |
|--------------------------|------------------|
| `stale` | The message at `uid` is there, not marked deleted, and has that Message-ID. Also every row of a mailbox whose `uidvalidity` has changed, or that no longer exists |
| `keep_missing` | The copy at `keep_uid` is there and not marked deleted |
| `keep_differs` | The two are the same message: Message-ID, sender, subject and Date header agree |
| `size_unknown` | The server reported a size for both |
| `keep_smaller` | The keep copy is not smaller. Compared exactly: one byte smaller is smaller |
| `keep_parts_differ` | The two have the same kinds of parts in the same places, and no part of the keep copy is smaller, or a smaller one holds exactly the same once both are read and decoded. A larger total cannot stand in for a missing attachment |

A part is read only where the keep copy's is the smaller one, or the two are stored under different transfer encodings. The first happens on real mail: a server may store the same file with or without a final line break, two bytes apart. The two parts are read from the server without marking anything read, decoded, and compared byte for byte; the text of the message itself may differ only in line endings and blank space at the end of a line or of the text. Otherwise a part that is the same size or larger in the keep copy is taken on its size. The row is left out as `keep_parts_differ` when a part that has to be read is over 2 MB (it is not read), cannot be decoded cleanly, or is text that matches only once a wrong encoding label is set aside. Rows held this way are listed in `passed_by_content`.

Read `left_out` before committing: a large count under one reason usually means the list was built wrongly, not that the mail differs.

**Parameters:**

| Parameter | Type | Required | Default | Description |
|-----------|------|----------|---------|-------------|
| `account` | string | Yes | - | The account holding the messages (Mail.app name or UUID) |
| `list_file` | string | Yes | - | Full path of the CSV file |
| `destination_mailbox` | string | Yes | - | Where the listed messages go. It must exist and must not be a mailbox the list moves from |

**Returns:**

```json
{
  "success": true,
  "rows": 2440,
  "mailboxes": 31,
  "to_move": 2431,
  "left_out": {"keep_parts_differ": 6, "stale": 3},
  "left_out_uids": {"stale": [{"mailbox": "Archive/2019", "uid": 412}]},
  "state_only_on_moved": {"flagged": [], "unread": [{"mailbox": "INBOX", "uid": 88}]},
  "passed_by_content": [{"mailbox": "INBOX", "uid": 40}],
  "samples": [{"mailbox": "INBOX", "uid": 88, "keep_uid": 91, "subject": "...", "sender": "..."}],
  "rows_not_reached": 0,
  "preview_id": "…",
  "expires_in_seconds": 900,
  "content_is_untrusted": true
}
```

- `left_out_uids` lists up to 200 rows per reason; `lists_truncated_at` appears when there were more.
- `state_only_on_moved`: rows that qualify, but where only the message being moved is flagged or unread. They are still held. Tell the user: that state goes to the destination with the message.
- `passed_by_content`: rows held only because a smaller part of the keep copy was read and holds the same (up to 200 listed).
- `rows_not_reached`: the preview works for about 20 seconds. Reading parts is the slow step; a row whose parts there was no time to read, or that the server did not return whole, is counted here, and what was read is remembered until the server restarts, so the next preview gets further. Rows it did not get to are **not** known to fail. Commit what is held, then preview the same file again: rows already moved come back `stale` at once, so each round gets further.
- `interrupted_pending`: an earlier move was cut off part-way in one of these mailboxes. A `preview_id` is issued even when nothing else is held, because the commit is what settles it.
- `preview_id` is null when nothing is held.

**Error Types:** `validation_error` (the file or an argument), `not_found` (the destination mailbox), `unsupported_account` (Gmail), `imap_move_unsupported`, `imap_required`, `account_not_found`, `imap_error`.

---

### commit_move_by_list

Move the messages a `preview_move_by_list` result is holding. Fork-local.

**Every chunk is checked again immediately before it moves**, in the same connection and on the same terms as the preview (25 messages a chunk at most). A message whose keep copy no longer holds up stays where it is and is reported under `left_out_now`. The moving itself is `commit_move_by_query`'s: MOVE where the server has it, otherwise copy, mark only those messages deleted, and expunge only those messages (iCloud). Each call works for about 20 seconds; call again with the same `preview_id` until `outcome` is `"complete"`.

**Parameters:**

| Parameter | Type | Required | Default | Description |
|-----------|------|----------|---------|-------------|
| `preview_id` | string | Yes | - | From `preview_move_by_list`. Valid for 15 minutes, renewed by each call, never more than an hour |
| `max_count` | integer | Yes | - | The most messages this whole move may involve, from what the user approved. If the preview holds more, nothing moves |

**Returns:**

```json
{
  "success": true,
  "outcome": "more",
  "moved": 175,
  "already_gone": 0,
  "left_out_now": {"keep_missing": 1},
  "left_out_now_uids": {"keep_missing": [{"mailbox": "INBOX", "uid": 88}]},
  "remaining": 2255,
  "total": 2431,
  "mailboxes": [{"mailbox": "INBOX", "moved": 175, "left_out_now": 1, "remaining": 40, "outcome": "more"}]
}
```

- `outcome`: `"complete"`, `"more"` (call again), or `"failed"` (IMAP failed part-way; `error` says why, and calling again is safe because nothing is moved twice).
- `left_out_now` uses the preview's reasons, and `content_not_read` when a part had to be read again (what the preview read is no longer remembered) and did not come back whole; that row stays where it is, so preview again. A mailbox rebuilt since the preview has all its rows left as `stale`; the other mailboxes are not affected.
- `resumed`: messages whose removal an earlier interrupted call left unfinished and this call completed. **Their keep copies are checked again first.** If a keep copy no longer holds up, the originals are left in place and counted under `held_back_uncertain`; the copies already made in the destination are left too, so check those by hand. `commit_move_by_query` applies the same check when it is the one to find such a chunk.
- `awaiting_copy_check`, `server_slow`, `retry_after_seconds`, `moved_unconfirmed`, `remaining_unverified`: as for `commit_move_by_query`.
- Each call that moves anything appends a line per mailbox to `~/.apple_mail_mcp/query_move_receipts.jsonl`, with `keep_uids` (which copy each message was moved in favour of).

**Limits.**

- The check compares headers, sizes and the shape of the parts. What a part holds is read only where the keep copy's is the smaller one or is stored under another transfer encoding; elsewhere a part is taken on its size.
- A keep copy could be removed by something else in the moment between a chunk's check and its move. The window is one chunk.
- Moving to a Trash mailbox asks the user to confirm first, on the same terms as `delete_messages`. A folder such as `_To Delete` is an ordinary mailbox and does not prompt; `max_count` is the bound.

**Error Types:** `preview_not_found`, `max_count_exceeded`, `selection_stale` (the account now resolves to a different server or login), `commit_in_progress`, `journal_unreadable`, `unsupported_account`, `imap_required`, `confirmation_required` / `cancelled` (Trash destination), `imap_error` (`outcome: "failed"`, with the counts so far).

---

### preview_transfer_by_list

Check a list of messages to file from a Gmail account into mailboxes of another account, one destination per row. **Changes nothing.** Fork-local.

Use it with `commit_transfer_by_list` to file listed messages out of a Gmail label. The copy goes from one mail server straight to the other, so it does not depend on Mail having the message (for a label with tens of thousands of messages, `update_message` cannot find them). To move duplicates aside inside one account, use `preview_move_by_list`.

**The list file.** A CSV file on this Mac (`.csv`, full path, 5 MB and 2,000 rows at most, UTF-8). Columns, others ignored:

| Column | Meaning |
|--------|---------|
| `source_account` | The Gmail account. Must be the call's `source_account` (name or UUID) |
| `source_mailbox` | The label the message is under. `INBOX` is accepted: the message is archived (leaves the inbox, stays in All Mail), unless `keep_source_label` |
| `uidvalidity` | The mailbox's UIDVALIDITY when the list was made |
| `uid` | The message's uid in `source_mailbox` |
| `message_id` | Its Message-ID. The live message must carry it |
| `dest_account` | Must be the call's `account` (name or UUID) |
| `dest_mailbox` | The mailbox it is filed into. Must already exist. Read exactly as written, spaces at either end included (` Project Support/Taxes` is not `Project Support/Taxes`); the same goes for `source_mailbox`, and for the mailbox columns of the other list tools |

The whole file is refused (`validation_error`, naming the line) when it is badly built: a row listed twice, one message with two destinations, two rows sending the same Message-ID to the same mailbox, an empty `message_id`, one mailbox with two `uidvalidity` values, a source that is Drafts, Trash, Junk or a Gmail system folder, or a destination that is Drafts, Trash or Junk.

**Which accounts.** The source must be Gmail-hosted with All Mail visible over IMAP: only there can a message leave a label without being deleted. The destination must be a different login and not Gmail. Anything else is `unsupported_account`.

**Parameters:**

| Parameter | Type | Required | Default | Description |
|-----------|------|----------|---------|-------------|
| `source_account` | string | Yes | - | The Gmail account the messages are in (name or UUID) |
| `account` | string | Yes | - | The account they are filed into (name or UUID) |
| `list_file` | string | Yes | - | Full path of the CSV file |
| `read_status` | boolean | No | keep | Omit to keep each message's read state. `true` or `false` sets it on the copies. The source's read state is never changed |
| `keep_source_label` | boolean | No | `false` | `true` copies only: each copy is made and compared the same way, but the source label stays on, so the message is in both places and nothing in Gmail changes. The commit follows the preview; it has no setting of its own. **Pass it again on every new preview of the same list:** a preview made without it takes the label off the messages already copied |

**Returns:**

```json
{
  "success": true,
  "rows": 123,
  "to_copy": 118,
  "already_in_destination": 2,
  "to_work": 120,
  "destination_size_differs": 0,
  "destinations": {"Taxes/2023": 80, "Taxes/2024": 40},
  "left_out": {"stale": 1, "size_unknown": 0, "too_large": 1, "no_gmail_id": 0, "id_not_searchable": 0, "destination_missing": 1},
  "left_out_uids": {"stale": [{"source_mailbox": "Restored 2026-11-16", "uid": 88}]},
  "missing_destination_mailboxes": ["Taxes/2025"],
  "rows_not_reached": 0,
  "preview_id": "…",
  "expires_in_seconds": 900
}
```

- `to_copy`: in the source, not yet in the destination.
- `already_in_destination`: the destination already holds the same Message-ID. The commit compares the two byte for byte and, only if they match, removes the label (unless `keep_source_label`). It never copies a second one. One difference is accepted: a copy that is the original followed by exactly one more line break (CRLF) at the very end.
- `destination_size_differs`: how many of those report another size than the original. Reported sizes are not proof either way, so they are held; expect `copy_differs` for them at commit, with nothing copied or removed, unless the only difference is one more line break at the very end (a gap of exactly 2).
- `destination_size_gaps` (present when any differ, up to 200 rows): per row, `source_size`, `destination_sizes` and `gap` in bytes (the destination's size minus the source's, for the copy closest in size). `destination_size_gap_summary` gives the spread: how many destination copies are smaller and larger, the smallest, median and largest gap, the largest gap as a percentage of its original, and `one_line_break_larger` (how many are exactly 2 bytes larger). A few bytes points at headers or line endings; a copy smaller by kilobytes or more points at lost content.
- A connection that dies while the preview reads is replaced and the preview read again, once, before `imap_error` is returned.
- `left_out` reasons: `stale` (the uid is gone, marked deleted, or now a different message), `size_unknown`, `too_large` (over 25 MB: file those by hand), `no_gmail_id`, `id_not_searchable` (the Message-ID header is not written as `<id>`, or holds characters an IMAP search cannot carry; the destination could not be searched for it afterwards, so a repeat run could copy it twice: file it by hand), `destination_missing` (mailboxes are never created).
- `rows_not_reached`: time ran out (about 20 seconds) before these were checked. Commit what is held, then preview again; they are not known to fail.
- The preview is held in memory for 15 minutes. A server restart drops it; preview again.
- `keep_source_label: true` is present only in a copy-only run. Such a run works the rows still to copy first: finished rows keep their label, so they stay in the list, and a run that is started again would otherwise compare all of them once more before reaching the rest. For the same reason, if `rows_not_reached` stays above zero from one copy-only preview to the next, split the list into smaller files.

**Error Types:** `validation_error`, `unsupported_account`, `selection_stale` (a source mailbox's UIDVALIDITY is not the list's), `imap_required` (with `setup_command` when an account has no stored IMAP password), `account_not_found`, `imap_error`.

---

### commit_transfer_by_list

File the messages a `preview_transfer_by_list` result is holding. Fork-local.

**The label comes off only after the copy is proven.** For each message, in order:

1. It is checked again in the source, in chunks of 10, immediately before the chunk is worked.
2. Its bytes are fetched without marking it read. They must carry the row's Message-ID.
3. The destination mailbox is searched for that Message-ID now. If it is not there, the message is appended with its received date, flagged state and read state.
4. The copy is read back from the destination server and must equal the original byte for byte (length and SHA-256). Sizes reported by the two servers are not relied on. A copy that holds every byte of the original followed by exactly one more CRLF is also accepted, because some servers and mail programs add one when they store a message; the answer counts these under `accepted_with_trailing_line_break` and each one's receipt says `trailing_line_break`. Nothing else is accepted: not a bare line feed, not two line breaks, not spaces.
5. Only then is the label removed: the message is found in All Mail by its Gmail id and that one label is taken off. If the preview was made with `keep_source_label`, this step is left out: Gmail is only read, never opened for writing.
6. A line is appended to `~/.apple_mail_mcp/query_move_receipts.jsonl` with both logins, both mailboxes, the uid, the Gmail id, the Message-ID, the destination uid, the size and the state (and `keep_source_label` in a copy-only run). With the Gmail id, putting a label back is one step.

**Nothing is deleted anywhere.** No delete flag, no expunge, no Trash. The original stays in the Gmail account's All Mail with its other labels. The worst case is a confirmed copy in the destination with the label still on the original, and it is reported.

**Running the same list again is safe.** There is no journal: every step is worked out again from the two servers, and a message already in its destination is not copied a second time. A copy-only list must be previewed with `keep_source_label` again each time, or the labels come off. One transfer at a time runs into a destination account, across server processes; a second call gets `commit_in_progress`.

Each call works for about 20 seconds; call again with the same `preview_id` until `outcome` is `"complete"`. A message over 5 MB is handled in a call of its own.

**An error ends the call, not the report.** If a server fails after some messages were handled, the answer still carries their counts, plus `stopped_by_error`. The connection that failed is dropped. Call again for the rest.

**An error answer means nothing changed.** A commit returns `success: false` only when no row was started; the answer says so under `nothing_changed`. A connection that dies before any row is started is replaced and the call tried again, once. After a row has been started the call is never tried again by the server, because that row's copy may have landed.

**Parameters:**

| Parameter | Type | Required | Default | Description |
|-----------|------|----------|---------|-------------|
| `preview_id` | string | Yes | - | From `preview_transfer_by_list`. Valid for 15 minutes, renewed by each call |
| `max_count` | integer | Yes | - | The most messages this whole transfer may involve, from what the user approved. If the preview holds more, nothing is filed |

**Returns:**

```json
{
  "success": true,
  "outcome": "more",
  "worked": 14,
  "remaining": 106,
  "total": 120,
  "transferred": 13,
  "already_in_destination": 0,
  "copied_label_not_removed": 0,
  "copy_differs": 0,
  "skipped": 1,
  "unknown": 0,
  "needs_attention": [{"source_mailbox": "Restored 2026-11-16", "uid": 88, "dest_mailbox": "Taxes/2023", "state": "skipped", "detail": "No longer passes the check: stale."}]
}
```

| State | What happened | What to do |
|-------|---------------|------------|
| `transferred` | Copied, confirmed identical, label removed | Nothing |
| `copied_label_kept` | Copied, confirmed identical, label left on as asked. Given only in a `keep_source_label` run, in place of `transferred` | Nothing |
| `already_in_destination` | An identical copy was already there; nothing copied, label removed (left on in a `keep_source_label` run) | Nothing |
| `copied_label_not_removed` | The copy is confirmed; the label could not be removed | Run the list again later |
| `copy_differs` | The copy read back is not identical. The original is untouched | Look at the copy by hand. A repeat run does not copy again |
| `skipped` | Changed since the preview. Untouched | Check the row |
| `unknown` | An error stopped this message part-way, and the call ended there | Preview again to see where it stands |

**Limits.**

- Run live from Gmail to iCloud (2026-12-09), not to any other destination. A server that does not store an appended message byte for byte gives `copy_differs` for every row, with the originals untouched: try a few rows first. `keep_source_label` has not been committed live yet.
- If an append's reply is lost and the destination's search does not show the message yet, a repeat run could add a second copy. Never a loss.
- A message that takes longer to fetch or append than the connection allows is reported `unknown`, never half-filed.
- If a call errors or times out, do not assume nothing happened: preview again and compare.
- The lock covers these tools only. Do not file the same messages into the same mailbox with `update_message` at the same moment.
- Trash and Junk are recognised by name, not by the server's own marking.
- `MAIL_TEST_MODE` allows one test account, and these tools need two different ones, so they are refused in test mode.

**Error Types:** `preview_not_found`, `max_count_exceeded`, `selection_stale` (an account now resolves to a different server or login), `commit_in_progress`, `unsupported_account`, `imap_required`, `imap_error`.

---

## Best Practices


**Moving to Trash requires confirmation.** `destination_mailbox` naming a trash mailbox — `Trash`, `Deleted Messages`, `Deleted Items` — reaches the same end state as `delete_messages` and is gated on the same terms. Ordinary moves stay unprompted because they are reversible.

### Search Performance

```python
# Good: Use specific filters
search_messages(
    account="Gmail",
    sender_contains="@company.com",
    read_status=False,
    limit=20
)

# Bad: Retrieve everything then filter
all_messages = search_messages(account="Gmail", limit=10000)
# ... filter in Python
```

### Error Handling

```python
# Always check success field
result = search_messages(account="Gmail")

if result["success"]:
    messages = result["messages"]
    print(f"Found {result['count']} messages")
else:
    print(f"Error: {result['error']}")
    print(f"Type: {result['error_type']}")
```

### Batch Operations

```python
# Good: Process in batches
message_ids = [...]  # Large list
for i in range(0, len(message_ids), 100):
    batch = message_ids[i:i+100]
    update_message(message_ids=batch, read_status=True)

# Bad: Single request with too many IDs
update_message(message_ids=message_ids, read_status=True)  # May fail if > 100
```

### Account Names

```python
# Use exact account name from Mail.app
# Check in Mail → Settings → Accounts

# Good
list_mailboxes(account="Gmail")

# Bad (won't work)
list_mailboxes(account="gmail")
list_mailboxes(account="my gmail account")
```

---

## Security Considerations

### Sending Emails

- All send operations require user confirmation
- Validate recipients before sending
- Limit recipient count to prevent spam
- Operations are logged for audit trail

### Input Validation

- All inputs are sanitized and validated
- Email addresses must match valid format
- Message IDs are sanitized
- File paths are validated (Phase 2+)

### Rate Limiting

- Bulk operations limited to 100 items
- Consider implementing additional rate limits for production use
- A call refused with `error_type: "rate_limited"` carries `retry_after_seconds`: how long until the limit allows one more call. Wait that long rather than retrying at once.

---

## Phase 2 Tools (v0.2.0)


---

### save_attachments

Save attachments from a message to a directory.

**Parameters:**

| Parameter | Type | Required | Default | Description |
|-----------|------|----------|---------|-------------|
| `message_id` | string | Yes | - | Message ID to save attachments from |
| `save_directory` | string | Yes | - | Directory path to save attachments. `~` is expanded. Must already exist — the tool does not create it (`directory_not_found` otherwise). |
| `attachment_indices` | list[int] | No | None | Specific attachment indices (None = all) |
| `output_filename` | string | No | None | **Fork extension.** Save under this name instead of the attachment's own. The name is kept as written, spaces and non-English letters included (`Daily Closing Report 2026.05.04.txt` stays exactly that). Only what could move the file or break a file name is removed: directory parts (`../../x` becomes `x`), `\` and `:`, control and invisible formatting characters (which can make a name display as something it is not), and leading dots; runs of blanks become one space. Requires exactly one entry in `attachment_indices`. For many messages at once use `preview_attachment_export` / `commit_attachment_export`. |
| `overwrite` | bool | No | `false` | Only meaningful with `output_filename`. Default is **no-clobber**: an existing destination is left untouched and the call returns `error_type: "already_exists"`. `true` replaces it atomically. |
| `account` | string | No | None | Mail.app account name or UUID. With `mailbox`, takes the IMAP fast path (one fetch). Pass the same values you read the message with so attachment ordering matches. |
| `mailbox` | string | No | None | Folder the message lives in (e.g. "INBOX"), used with `account` for the IMAP fast path. |

**Overwrite behavior:** the no-clobber guarantee applies to the `output_filename` path only, where the commit is an atomic `os.link` (so two concurrent saves cannot both win). The **bulk path** — no `output_filename`, saving attachments under their own names — writes through the connector and *does* overwrite same-named files in the destination. Save one attachment per call with `output_filename` when that matters. A directory at the destination is rejected with `error_type: "invalid_destination"` rather than nested into.

**Performance (#371):** pass `account` + `mailbox` to fetch the message once over IMAP and write the bytes straight to disk. Without them, `save_attachments` falls back to an O(accounts × mailboxes) AppleScript scan whose unindexed `message id` lookup is ~20s/mailbox — on Gmail (dozens of labels) that can run for minutes and time out. Mirrors `get_attachment_content`'s fast path.

**Returns:**

```json
{
  "success": true,
  "saved": 2,
  "directory": "/Users/me/Downloads",
  "rejected": []
}
```

`saved` is the number of attachments written. `rejected` lists any attachments skipped by the byte
caps (per-attachment default 100 MB, aggregate 500 MB per call — disk-fill DoS protection, #236),
each as `{"name", "size", "reason"}` where reason is `per_attachment_cap` / `aggregate_cap` (pre-check)
or `*_postwrite` (an oversized file deleted after writing). Override the caps with
`APPLE_MAIL_MCP_MAX_ATTACHMENT_BYTES` / `APPLE_MAIL_MCP_MAX_TOTAL_ATTACHMENT_BYTES`.

**Examples:**

```python
# Save all attachments
save_attachments(
    message_id="12345",
    save_directory="/Users/me/Downloads"
)

# Save specific attachments only
save_attachments(
    message_id="12345",
    save_directory="/Users/me/Downloads",
    attachment_indices=[1, 3]  # Save 1st and 3rd only
)
```

**Security Notes:**
- Directory must exist and be writable
- Path traversal attacks prevented
- Filenames sanitized for safety
- Existing files will be overwritten

---

### get_attachment_content

Read **one** attachment's content inline, without writing it to disk — for "triage" workflows where you want to inspect an attachment before deciding what to do, instead of `save_attachments` → read → clean up. Read-only (`readOnlyHint: true`).

**Parameters:**

| Parameter | Type | Required | Default | Description |
|-----------|------|----------|---------|-------------|
| `message_id` | string | Yes | - | Message id as returned by `search_messages` / `get_messages` (RFC 5322 Message-ID on the IMAP path, Mail's internal id on the AppleScript path). |
| `attachment_index` | integer | Yes | - | **0-based** index into the message's attachments, in the same order `get_attachments` / `get_messages(include_attachments=True)` report. |
| `account` | string \| null | No | null | Mail.app account name or UUID. Supply it (with `mailbox`) for the faster IMAP path; pass the same value you read the message with so ordering matches. |
| `mailbox` | string \| null | No | null | Folder the message lives in (for the IMAP path). |

**Returns:**

```json
{
  "success": true,
  "content": "<utf-8 text or base64>",
  "encoding": "text",
  "name": "report.txt",
  "mime_type": "text/plain",
  "size": 1234
}
```

- **Encoding:** text-like types (`text/*`, `application/json`, `application/xml`, and `+json`/`+xml` suffixes) are returned as a UTF-8 string with `encoding: "text"`. Everything else — and any text type whose bytes aren't valid UTF-8 — is base64 with `encoding: "base64"`.
- **No disk:** the IMAP path fetches and decodes the part in memory; the AppleScript fallback saves to a private temp dir, reads, and deletes it (no caller-managed file).

**Size limit:** attachments over ~25 MB are rejected (`error_type: "attachment_too_large"`) — use `save_attachments` for large files. Override with `APPLE_MAIL_MCP_MAX_INLINE_ATTACHMENT_BYTES`.

**Error Codes:**

- `message_not_found`: no message matches `message_id`.
- `attachment_index_out_of_range`: the message has no attachment at that index.
- `attachment_too_large`: exceeds the inline cap (use `save_attachments`).
- `rate_limited`, `unknown`: standard.

**Example:**

```python
# Peek at the first attachment of a message before routing it
att = get_attachment_content(message_id="12345", attachment_index=0,
                             account="Gmail", mailbox="INBOX")
if att["encoding"] == "text":
    print(att["content"])      # inspect inline
```

---

### create_mailbox

Create a new mailbox/folder.

**Parameters:**

| Parameter | Type | Required | Default | Description |
|-----------|------|----------|---------|-------------|
| `account` | string | Yes | - | Account name to create mailbox in |
| `name` | string | Yes | - | Name of the new mailbox |
| `parent_mailbox` | string | No | None | Parent mailbox for nesting (None = top-level) |

**Returns:**

```json
{
  "success": true,
  "account": "Gmail",
  "mailbox": "Client Work",
  "parent": "Projects"
}
```

**Examples:**

```python
# Create top-level mailbox
create_mailbox(
    account="Gmail",
    name="Archive"
)

# Create nested mailbox
create_mailbox(
    account="Gmail",
    name="Client Work",
    parent_mailbox="Projects"
)

# Create organizational structure
create_mailbox(account="Gmail", name="2024")
create_mailbox(account="Gmail", name="Q1", parent_mailbox="2024")
create_mailbox(account="Gmail", name="Q2", parent_mailbox="2024")
```

**Security Notes:**
- Mailbox names sanitized for safety
- Path traversal attacks prevented
- Special characters removed

---

### update_mailbox

Rename and/or re-parent (move) an existing mailbox.

**Two delivery paths:**

- **Rename only** (`new_name` set, `new_parent` is `None`): AppleScript's `set name of mailbox X to "Y"`. Fast, no IMAP credentials needed.
- **Move** (`new_parent` set, optionally combined with rename): IMAP `RENAME`. Requires IMAP credentials in Keychain (#73 opt-in flow) — returns `error_type: "imap_required"` when missing.

**Parameters:**

| Parameter | Type | Required | Default | Description |
|-----------|------|----------|---------|-------------|
| `account` | string | Yes | - | Mail.app account name or UUID (from `list_accounts`) |
| `name` | string | Yes | - | Current mailbox name. Slash-separated for nested mailboxes (e.g. `"Archive/2024"`) |
| `new_name` | string | No | None | Replacement leaf name. `None` keeps the current leaf when moving. Path-traversal characters stripped via `sanitize_mailbox_name`. At least one of `new_name` / `new_parent` is required. |
| `new_parent` | string | No | None | Destination parent path. `None` keeps current parent (rename-only). `""` (empty string) moves to top-level. Non-empty string moves under that path. |

**Returns:**

```json
{
  "success": true,
  "account": "Gmail",
  "name": "Archive/2024",
  "new_name": null,
  "new_parent": "OldStuff"
}
```

**Examples:**

```python
# Simple rename (no IMAP needed)
update_mailbox(account="Gmail", name="ToDo", new_name="Tasks")

# Rename a nested mailbox (slash-separated path)
update_mailbox(
    account="Gmail", name="Projects/Q1", new_name="Q1-Archive",
)

# Move a nested mailbox to a different parent (IMAP)
update_mailbox(
    account="Gmail", name="Inbox/Projects/Q1",
    new_parent="Archive/2024",
)
# -> "Inbox/Projects/Q1" becomes "Archive/2024/Q1"

# Promote a nested mailbox to top-level
update_mailbox(account="Gmail", name="Inbox/Old", new_parent="")
# -> "Inbox/Old" becomes "Old"

# Move + rename in one IMAP RENAME
update_mailbox(
    account="Gmail", name="A/B", new_name="Renamed", new_parent="C",
)
# -> "A/B" becomes "C/Renamed"
```

**Caveat — Gmail system labels:** Renaming or moving a Gmail folder under
`[Gmail]/` (Drafts, Sent Mail, Trash, etc.) may not stick — Gmail's
IMAP server may auto-restore the canonical name. User-created Gmail
labels behave normally. Tracked as #164.

**Error Codes:**

- `validation_error`: Empty / whitespace-only `name`, missing both `new_name` and `new_parent`, or `new_name` sanitizes to empty.
- `imap_required`: Move requested but no IMAP credentials in Keychain for `account`.
- `mailbox_not_found`: No mailbox at `name`.
- `account_not_found`: `account` doesn't match any configured account.
- `applescript_error`: Mail.app rejected a rename for an underlying reason.
- `unknown`: Unexpected error.

---

### delete_mailbox

Delete a mailbox via IMAP. Mail.app's AppleScript dictionary doesn't
expose a working delete primitive for mailboxes (verified by probe), so
this operation requires IMAP credentials in Keychain (#73 opt-in flow).

**Always elicits user confirmation** (destructive). Refuses non-empty
mailboxes by default to prevent accidental data loss; pass
`delete_messages=True` to cascade.

**Parameters:**

| Parameter | Type | Required | Default | Description |
|-----------|------|----------|---------|-------------|
| `account` | string | Yes | - | Mail.app account name or UUID |
| `name` | string | Yes | - | Mailbox name. Slash-separated for nested. |
| `delete_messages` | boolean | No | False | When False, refuses if the mailbox contains messages. When True, cascade-deletes the mailbox and its contents. |

**Returns:**

```json
{
  "success": true,
  "account": "Gmail",
  "name": "Old/Archive",
  "deleted_message_count": 0
}
```

`deleted_message_count` is 0 when the mailbox was empty; positive when
`delete_messages=True` cascaded.

**Examples:**

```python
# Safe delete (refuses if any messages)
delete_mailbox(account="Gmail", name="Old/Empty")

# Cascade-delete a non-empty mailbox
delete_mailbox(
    account="Gmail", name="Old/Archive", delete_messages=True,
)
```

**Error Codes:**

- `cancelled`: User declined the elicitation prompt.
- `validation_error`: Empty `name`.
- `imap_required`: No IMAP credentials in Keychain for `account`.
- `mailbox_not_empty`: Mailbox contains messages and `delete_messages=False`.
- `mailbox_not_found`: No mailbox at `name`.
- `account_not_found`: `account` doesn't match any configured account.
- `unknown`: Unexpected error.

---

### delete_messages

Delete messages — always moves them to the account's Trash mailbox.

**Parameters:**

| Parameter | Type | Required | Default | Description |
|-----------|------|----------|---------|-------------|
| `message_ids` | list[string] | Yes | - | List of message IDs to delete |
| `permanent` | boolean | No | False | Reserved; currently a no-op. Passing `True` emits a `DeprecationWarning`. See [issue #111](https://github.com/s-morgan-jeffries/apple-mail-fast-mcp/issues/111). |
| `account` | string \| null | No | null | Account name (or UUID). Pair with `source_mailbox` to narrow the scan and unlock the IMAP fast path (#150). |
| `source_mailbox` | string \| null | No | null | Mailbox the messages live in. Required to unlock the IMAP fast path (#150) — without it, the delete runs via AppleScript even when IMAP is configured. Either alone (without `account`) raises `validation_error`. |

**Returns:**

```json
{
  "success": true,
  "count": 2,
  "permanent": false
}
```

**Examples:**

```python
# Move messages to trash (cross-scan; finds them across all mailboxes)
delete_messages(
    message_ids=["12345", "12346"],
)

# Faster: narrow-scan or IMAP fast path when source is known
delete_messages(
    message_ids=["12345", "12346"],
    account="iCloud",
    source_mailbox="INBOX",
)
```

**Performance — IMAP fast path (#150):** When invoked with `account` and `source_mailbox`, the delete runs server-side via IMAP `UID MOVE` to the account's Trash folder. On a 47k-message Gmail INBOX this drops the operation from ~57s to <1s — the AppleScript path uses `whose message id is`, which is a linear scan against RFC 5322 Message-IDs. Trash folder is resolved via RFC 6154 SPECIAL-USE `\Trash`; falls back to conventional names (`Trash`, `[Gmail]/Trash`, `Deleted Messages`, `Deleted Items`). Capability fallback chain: `MOVE` → `UID COPY` + `UID STORE +FLAGS \Deleted` + `UID EXPUNGE` (UIDPLUS only) → AppleScript. Requires Keychain credentials per the IMAP setup flow (`apple-mail-fast-mcp setup-imap --account <name>`); falls back to AppleScript transparently when IMAP isn't configured or the server lacks both `MOVE` and `UIDPLUS`.

**Note on `permanent`:**

Mail.app's AppleScript dictionary exposes no path to permanent-delete that bypasses Trash. Calling `delete msg` always moves to the account's Trash; calling `delete` again on a message already in Trash is a no-op, and there is no `empty trash` command. The `permanent` parameter is preserved for API compatibility but currently has no effect; passing `True` raises a `DeprecationWarning` so the gap is visible. Track #111 for status.

**Safety Notes:**
- Bulk deletions limited to 100 messages for safety
- All deletes are recoverable from the account's Trash mailbox until that mailbox is emptied (typically by Mail.app's per-account "empty trash" schedule, configurable in Mail's preferences)

---

## Drafts Lifecycle (v0.7.0)

The drafts lifecycle replaces the v0.6 send group (`send_email`,
`send_email_with_attachments`, `reply_to_message`, `forward_message`)
with three tools that match Mail.app's actual primitive: every outgoing
message is a draft until you `send` it. Net surface: 4 → 3, with
`update_draft` and `delete_draft` being net-new capabilities (deferred
sends, edit-before-send, discard).

### create_draft

Create a draft (fresh, reply, or forward). Optionally send immediately.

**⚠️ Security Note:** When `send_now=True`, requires user confirmation.

**Parameters:**

| Parameter | Type | Required | Default | Description |
|-----------|------|----------|---------|-------------|
| `reply_to` | string | No | None | Id of a message to reply to. Accepts either Mail's internal numeric id or an RFC 5322 Message-ID — pass the `id` field from any `search_messages` / `get_messages` row verbatim (#205). Mutually exclusive with `forward_of`. When set, `to`/`cc` recipients and `subject` are auto-derived (override by passing them explicitly). |
| `forward_of` | string | No | None | Id of a message to forward. Accepts the same id forms as `reply_to`. Mutually exclusive with `reply_to`. `to` is required (recipient of the forward). |
| `to` | array[string] | When fresh | None | Recipient list. For reply/forward: `None` keeps auto-derived; `[]` clears; populated list replaces. |
| `cc` | array[string] | No | None | CC recipients (same semantics as `to` for reply/forward). |
| `bcc` | array[string] | No | None | BCC recipients. |
| `subject` | string | When fresh | None | Subject. For reply/forward, `None` keeps Mail's `Re:`/`Fwd:` prefix. |
| `body` | string | No | "" | Body text. For reply/forward, a non-empty body **replaces** Mail's auto-quoted content (the auto-quote isn't readable from AppleScript before save). Empty body leaves Mail's auto-quote intact. |
| `body_html` | string | No | None | Optional HTML body (#251). Builds a `multipart/alternative` draft (HTML + a plain-text alternative from `body`, or derived from the HTML when `body` is empty). **Requires IMAP credentials** for the account (built over the clean IMAP path; Mail's AppleScript path is plain-text only) and is **fresh-draft-only**: combining `body_html` with `send_now` or `reply_to`/`forward_of` is rejected (`validation_error`), and if IMAP can't engage the call fails with `html_requires_imap` rather than silently dropping the HTML. HTML is caller-trusted (not sanitized). |
| `attachment_paths` | array[string] | No | None | List of file paths to attach. |
| `reply_all` | boolean | No | False | For `reply_to` only — use `reply to all`. |
| `template_name` | string | No | None | Optional template to render for `subject` + `body`. Caller-supplied `subject`/`body` override the rendered output. |
| `template_vars` | object | No | None | Variables for the template renderer. Requires `template_name`. |
| `from_account` | string | No | None | Mail.app account name or UUID. None = Mail's default. On a save-as-draft with exactly one enabled account, that account is adopted so the clean (no iOS quote bug) IMAP draft path can engage — it's Mail's default sender anyway, so the From is unchanged (#321). |
| `sender_email` | string | No | None | Bare From address from the selected account's configured `email_addresses`. Requires explicit `from_account`; unknown or malformed aliases are rejected. Omitted uses the primary address. This changes sender identity, not the account's authentication login. |
| `send_now` | boolean | No | False | `False` saves as draft. `True` sends immediately and elicits confirmation. When the account has SMTP + IMAP credentials configured, the send goes out over a clean **SMTP** submission (#322) — a wrapper-free RFC 822 message — so sent mail avoids the iOS cite-blockquote (Mail.app bug FB11734014); it falls back to Mail's AppleScript send (which does apply the wrapper) when SMTP isn't available. Unlike a save-as-draft, a `send_now` with no `from_account` is **not** auto-resolved to the sole account (#321) — pass `from_account` to get the clean SMTP path. |

**Returns:**

```json
{
  "success": true,
  "draft_id": "161055",
  "sent_message_id": "",
  "details": {"seed_kind": "new", "send_now": false, "from_account": "iCloud"}
}
```

`draft_id` is empty when sent (`send_now=True`); `sent_message_id` is
reserved for future use. `details.from_account` is the account the draft
was created under (including an auto-resolved one), or `""` when Mail's
default was used.
`details.sender_email` identifies the selected address when known; it is empty
when the sender is left to Mail's implicit choice. Send confirmation includes
the resolved From address when an account is specified. On the clean IMAP/SMTP
paths, derived reply-all recipients exclude the account's configured addresses
and login; explicitly provided recipient groups remain unchanged. AppleScript
fallback delegates reply-all recipient selection to Mail.app.

To select a configured alias, use both fields:

```python
create_draft(
    from_account="iCloud", sender_email="alice@me.com",
    to=["recipient@example.org"], subject="Review", body="Please review."
)
```

A draft created via the clean IMAP path triggers an account sync so it
appears in Mail.app's Drafts promptly; a brief lag can still remain since
Mail controls the final UI refresh (#269).

**Warnings:** when a save-as-draft falls back to the AppleScript path
(IMAP not configured, unreachable, no `from_account` and >1 account), the
response includes an optional `warnings: list[str]` field noting the body
may render as a blockquote on iOS Mail (Mail.app bug FB11734014, #245).
The field is **omitted** on the clean path. Configure IMAP for the account
(`apple-mail-fast-mcp setup-imap`) — or pass `from_account` — to avoid it.

**Send path (`send_now=True`, #322).** Historically every send went out via
Mail's AppleScript `tell theMessage to send`, whose `content` setter wraps
the body in the same FB11734014 cite-blockquote as the draft case — so sent
mail could render as a quote on iOS too. When `from_account` is given and
that account has SMTP + IMAP credentials, `create_draft` now submits a clean,
wrapper-free RFC 822 message (the same `build_draft_mime` output as the draft
path) directly over the account's **SMTP** server, reusing the account's IMAP
app-password (no separate SMTP credential). It falls back to the AppleScript
send when SMTP isn't configured/reachable or the server refuses the message,
but not once submission has begun and the answer was lost
(`send_outcome_unknown`), because that could deliver it twice. In test mode (`MAIL_TEST_MODE`),
the SMTP path re-verifies every **resolved** recipient — including reply-all
recipients derived inside the connector — against the reserved-domain
allowlist at the transport boundary and refuses the send
(`error_type: "safety_violation"`) on a violation, closing the #175 class of
bypass for the new transport.

**Examples:**

```python
# Save a fresh draft for later
create_draft(
    to=["alice@example.com"],
    subject="Project Update",
    body="Here's the latest..."
)

# Reply, save as draft (preserves Mail's auto-quote)
create_draft(reply_to="160989")

# Reply with custom body, then send
create_draft(reply_to="160989", body="Sounds good, thanks!", send_now=True)

# Forward with attachment
create_draft(
    forward_of="160989",
    to=["recipient@example.com"],
    body="FYI",
    attachment_paths=["/tmp/report.pdf"]
)

# Template-driven send
create_draft(
    reply_to="160989",
    template_name="thanks-for-meeting",
    send_now=True
)
```

**Error Codes:**

- `validation_error`: Mutually exclusive seeds, missing required fields, `template_vars` without `template_name`, or `body_html` combined with `send_now` / `reply_to` / `forward_of`.
- `message_not_found`: `reply_to` / `forward_of` doesn't match any Mail.app message.
- `account_not_found`: `from_account` doesn't match.
- `file_not_found`: An attachment path doesn't exist.
- `html_requires_imap`: `body_html` was set but the clean IMAP path couldn't engage (no Keychain opt-in / IMAP credentials). HTML drafts are never silently downgraded to plain text.
- `send_outcome_unknown` (fork-local): sending over SMTP began, but the server's answer was lost (dropped connection, timeout). It may have been delivered, and it was **not** sent again. Check with a recipient or look in Sent before resending; some providers save no copy there, so a message missing from Sent may still have been delivered.
- `draft_outcome_unknown` (fork-local): the same, while saving a draft over IMAP. `possible_draft_id` is the id the draft has if it was saved. Look in Drafts before creating it again.
- `cancelled`: User declined the elicitation prompt (when `send_now=True`).
- `applescript_error`, `unknown`: Lower-level failures.

---

### update_draft

Update an existing draft. Implemented as **create replacement, then remove original** —
Mail.app forbids mutating saved drafts, so this tool reads the
current state, creates a new draft with merged fields, and only then
removes the original. Threading headers (for replies) and forward anchors
are preserved via persisted seed metadata.

Saved replacements require working IMAP access: the generated RFC Message-ID
identifies the saved replacement reliably. If that path is unavailable,
`update_draft` returns `draft_error` and keeps the original; it does not create
an AppleScript replacement whose numeric ID may change during synchronization.
For RFC-ID drafts with a verified account, existing attachments are read directly
from that account's IMAP Drafts folder. The message identity, complete attachment
list, and byte limits must pass validation before replacement proceeds.

**⚠️ Returns a NEW `draft_id`** — the input id is no longer valid
after a complete replacement. Partial outcomes can retain the original.
Callers caching the id must re-read the response.

**Parameters:**

| Parameter | Type | Required | Default | Description |
|-----------|------|----------|---------|-------------|
| `draft_id` | string | Yes | - | Mail.app id of the existing draft. |
| `to` / `cc` / `bcc` | array[string] | No | None | Override recipient groups: `None` keeps existing, `[]` clears, populated list replaces. |
| `subject` | string | No | None | Override subject. `None` keeps existing. |
| `body` | string | No | None | Override body. `None` keeps existing; non-None replaces (including `""`). |
| `body_html` | string | No | None | Optional HTML body for the recreated draft (#251); see `create_draft`. Requires IMAP credentials; limited to fresh-seed drafts (not reply/forward) and `send_now=False`. Existing HTML or an unknown body format is refused when preserving the body. Pass `body_html` again, or `body` to explicitly replace it with plain text. |
| `attachment_paths` | array[string] | No | None | Override attachments: `None` **preserves existing** (extracted to a temp dir and re-attached); `[]` clears; populated list replaces. |
| `template_name` / `template_vars` | string / object | No | None | Optional template render. User-supplied `subject`/`body` override the rendered output. |
| `from_account` | string | No | None | Override account by name or UUID. Omitted preserves the source account. Selecting a different account without `sender_email` uses its primary address. |
| `sender_email` | string | No | None | Override with a configured address on the effective account. Omitted preserves the original alias when keeping the same account (including name/UUID equivalents). Unknown aliases are rejected before creating a replacement or deleting the original. |
| `send_now` | boolean | No | False | `False` saves new draft. `True` sends after eliciting confirmation. |

**Returns:**

```json
{
  "success": true,
  "draft_id": "161200",
  "sent_message_id": "",
  "details": {"seed_kind": "reply", "send_now": false, "from_account": "iCloud", "sender_email": "alice@me.com"}
}
```

**Externally-created drafts:** for drafts not created via `create_draft`,
seed recovery falls back to scanning Mail.app for the draft's
`In-Reply-To` header — this can take 30s+ on large mailboxes. Forward
seeds without persisted state are misclassified as fresh.

**Examples:**

```python
# Fix a typo in the body, keep recipients/attachments/threading
update_draft(draft_id="161055", body="Corrected body text")

# Add a recipient (replaces the to list)
update_draft(draft_id="161055", to=["alice@example.com", "bob@example.com"])

# Clear all attachments
update_draft(draft_id="161055", attachment_paths=[])

# Send the draft after editing
update_draft(draft_id="161055", body="Final version", send_now=True)
```

**Error Codes:** Same as `create_draft`, plus:

- `draft_not_found`: `draft_id` doesn't match any existing draft.
- `invalid_draft_id`: `draft_id` failed validation (path traversal, etc.).

`send_outcome_unknown` and `draft_outcome_unknown` also return
`original_draft_id`: the original draft was kept. Do not send both.

---

### delete_draft

Move a draft to Trash. One-way discard for the lifecycle; Mail.app no
longer treats trashed drafts as editable.

**Parameters:**

| Parameter | Type | Required | Default | Description |
|-----------|------|----------|---------|-------------|
| `draft_id` | string | Yes | - | Mail.app id of the draft. |

**Returns:**

```json
{"success": true, "draft_id": "161055"}
```

**Error Codes:**

- `draft_not_found`: `draft_id` doesn't match any existing draft.
- `invalid_draft_id`: `draft_id` failed validation.

---

## Tool Combinations

### Example Workflows

**Inbox Zero Workflow:**

```python
# 1. Find all unread messages
unread = search_messages(account="Gmail", read_status=False)

# 2. Fetch full details (get_messages takes a list of ids)
full = get_messages(message_ids=[msg["id"] for msg in unread["messages"]])
# Process full["messages"]...

# 3. Mark processed messages as read
processed_ids = [msg["id"] for msg in unread["messages"]]
update_message(message_ids=processed_ids, read_status=True)
```

**Email Response Workflow:**

```python
# 1. Search for specific email
results = search_messages(
    account="Gmail",
    sender_contains="client@company.com",
    subject_contains="proposal",
    limit=1
)

# 2. Get full message
original = get_messages(message_ids=[results["messages"][0]["id"]])

# 3. Send reply (use create_draft with send_now=True to skip the
#    save-then-send dance)
create_draft(
    reply_to=results["messages"][0]["id"],
    body="Thank you for your proposal...",
    send_now=True,
)
```

---

## Phase 4 Tools (v0.5.0)

### list_rules

List all Mail.app rules. Returns each rule's 1-based positional index, name, and enabled state. The `index` is the handle the mutation tools (`update_rule`, `delete_rule`) use to address a specific rule.

**Parameters:** None.

**Returns:**

```json
{
  "success": true,
  "rules": [
    {"index": 1, "name": "Junk filter", "enabled": true},
    {"index": 2, "name": "News From Apple", "enabled": false}
  ],
  "count": 2
}
```

**Field notes:**

- `index`: 1-based positional index, matching Mail.app's AppleScript reference (`rule N`). Indexes can shift if rules are reordered or deleted in Mail's UI between calls — re-fetch the list before mutating.
- `name`: Rule display name. **Not guaranteed unique** — Mail.app allows multiple rules with the same name. Use `index`, not `name`, for unambiguous addressing.
- `enabled`: Reflects the rule's toggle in Mail.app's Rules preferences.

---

### create_rule

Create a new rule. Appended at the end of the rules list.

**Parameters:**

- `name` (str, required): Display name. Need not be unique.
- `conditions` (list, required, ≥1): List of `{field, operator, value}` records. `field` ∈ `from`, `to`, `subject`, `body`, `any_recipient`, `header_name`. `operator` ∈ `contains`, `does_not_contain`, `begins_with`, `ends_with`, `equals`. When `field=="header_name"`, an additional `header_name` key is required to specify which header to test.
- `actions` (dict, required, ≥1 action): Any subset of `move_to`, `copy_to`, `mark_read`, `mark_flagged`, `flag_color`, `delete`, `forward_to`. `move_to`/`copy_to` take `{account, mailbox}`. `flag_color` ∈ `none`, `red`, `orange`, `yellow`, `green`, `blue`, `purple`, `gray` and is only meaningful with `mark_flagged: true`. `forward_to` is a list of email addresses.
- `match_logic` (str, default `"all"`): `"all"` requires every condition; `"any"` requires at least one.
- `enabled` (bool, default `true`): Whether the rule is active immediately.

**Returns:**

```json
{"success": true, "rule_index": 7, "name": "From OmniFocus support"}
```

No confirmation prompt — creation is additive and the rule can be deleted afterward.

**Example:**

```python
create_rule(
    name="File OmniFocus replies",
    conditions=[{"field": "from", "operator": "contains", "value": "@omnifocus.com"}],
    actions={"move_to": {"account": "Personal", "mailbox": "Support"}, "mark_read": True},
)
```

---

### update_rule

Patch a rule's properties. Only the fields you pass are changed. Also serves as the enable/disable mechanism — pass `enabled=True|False` (the standalone `set_rule_enabled` tool was folded into this one in #130).

**Parameters:**

- `rule_index` (int, required): 1-based index from `list_rules`.
- `name` (str, optional): New display name.
- `enabled` (bool, optional): New enabled state.
- `match_logic` (str, optional): `"all"` or `"any"`.
- `actions` (dict, optional): When provided, **replaces** the rule's actions wholesale (per the same schema as `create_rule`'s `actions`).

**Conditional confirmation:** changing conditions or match logic, installing dangerous actions (move, forward, delete, copy), or activating a disabled rule requires confirmation. Activation confirms conservatively because existing actions may have destructive effects. Disabling, renaming, or leaving an already enabled rule enabled skips the prompt.

**Returns:**

```json
{"success": true, "rule_index": 7}
```

**Limitations:**

- **`conditions` cannot be replaced.** Mail.app on macOS Tahoe (16.0 / macOS 26) has a recursion bug in `-[MFMessageRule(Applescript) removeFromCriteriaAtIndex:]`: any AppleScript path that removes a rule condition (delete by index, delete every, or assignment of a new list) crashes Mail. `update_rule` raises `MailUnsupportedRuleActionError` if `conditions=` is passed. To change a rule's conditions, delete it with `delete_rule` and recreate with `create_rule`.
- Rules whose existing actions include unsupported types (`run AppleScript`, `redirect message`, `play sound`, `notify`, `reply text`, color-message highlights) raise `MailUnsupportedRuleActionError` to avoid clobbering settings outside our schema.

---

### delete_rule

Delete a rule by index.

**Parameters:**

- `rule_index` (int, required): 1-based index from `list_rules`.

**Confirmation:** elicits user confirmation before deletion.

**Returns:**

```json
{"success": true, "rule_index": 7, "name": "File OmniFocus replies"}
```

---

### list_accounts

List all configured email accounts in Apple Mail, with identity, type, and enabled state. Account ids are stable across name changes — prefer them over names when chaining into other tools.

**Parameters:** None.

**Returns:**

```json
{
  "success": true,
  "accounts": [
    {
      "id": "B21B254B-CC54-4DA4-B3D9-793E57A8E908",
      "name": "Gmail",
      "email_addresses": ["me@gmail.com"],
      "account_type": "imap",
      "enabled": true
    }
  ],
  "count": 1,
  "server_build": {
    "version": "0.11.0",
    "commit_at_start": "908f67c8e477",
    "commit_on_disk": "908f67c8e477",
    "restart_needed": false,
    "started_at": "2026-11-28T18:02:11+00:00"
  }
}
```

**Field notes:**

- `server_build` (fork-local): which build is answering. `commit_at_start` is the checkout's commit when the server started and `commit_on_disk` is the one there now; `restart_needed` is `true` when they differ, which means newer code is on disk and the client must be restarted to load it. It is `null` when either commit could not be read (shown as `"unknown"`, for example an installed copy with no checkout). Check it before relying on a recently added tool or argument. Commits are compared, so an edit that was never committed is not noticed.
- `id`: Account UUID. Stable across display-name changes; future tools may accept this in place of `name`.
- `account_type`: One of `imap`, `pop`, `iCloud`, `hotmail`, `iCal`, `smtp`. Derived from Mail's internal type constant.
- `enabled`: `false` for accounts the user has disabled in Mail.app preferences.

**Examples:**

```python
# Discover accounts before chaining into a mailbox listing
accounts = list_accounts()
first_enabled = next(a for a in accounts["accounts"] if a["enabled"])
list_mailboxes(first_enabled["name"])
```

---

## Email Templates (v0.5.0)

Store and reuse common reply / forward / send bodies. Templates live as
plain-text files on disk that you can edit in any editor; the tools
provide a programmatic CRUD layer plus a render step that does
placeholder substitution and pulls reply-context fields out of a
referenced message.

### Storage

Templates are files at `~/.apple_mail_mcp/templates/<name>.md`. Override
the location with the `APPLE_MAIL_MCP_HOME` environment variable
(`templates/` is appended automatically). The directory is created on
first save.

### File format

```
subject: Re: {original_subject}

Hi {recipient_name},

Thanks for reaching out.
```

The optional header block (`key: value` lines) is terminated by a blank
line; everything after is the body. The only recognized header in v1 is
`subject:`. Placeholders use Python `str.format` syntax: `{name}`. To
include a literal brace, double it: `{{` / `}}`.

### Placeholder substitution

`render_template` returns the rendered subject (or null) and body. The
following variables are auto-populated:

| Variable | When | Source |
|----------|------|--------|
| `today` | always | Current date, ISO format `YYYY-MM-DD` |
| `recipient_name` | when `message_id` provided | Display name parsed from the original sender |
| `recipient_email` | when `message_id` provided | Email parsed from the original sender |
| `original_subject` | when `message_id` provided | The original message's subject |

User-supplied `vars` always override auto-fills on conflict. Any
placeholder that's neither auto-populated nor user-supplied raises
`MailTemplateMissingVariableError` listing every unfilled name.

### list_templates

List all stored templates. Returns each template's name and subject
(may be null).

```json
{
  "success": true,
  "templates": [
    {"name": "polite-decline", "subject": "Re: {original_subject}"},
    {"name": "status-update", "subject": null}
  ],
  "count": 2
}
```

### get_template

Read a single template by name. Returns name, subject (may be null),
body, and the sorted list of placeholders found across subject + body.

```json
{
  "success": true,
  "name": "polite-decline",
  "subject": "Re: {original_subject}",
  "body": "Hi {recipient_name},\n\nUnfortunately I won't be able to take this on.\n",
  "placeholders": ["original_subject", "recipient_name"]
}
```

### save_template

Create a template, or replace one with `overwrite=true`. **No-clobber by default:** an existing name returns `error_type: "already_exists"` and is left untouched. The no-replace commit is atomic (`O_EXCL`), so two concurrent creates cannot both win. Returns `created: true` for new
templates, `created: false` when an existing template was overwritten.

```python
save_template(
    name="polite-decline",
    body="Hi {recipient_name},\n\nUnfortunately I won't be able to take this on.\n",
    subject="Re: {original_subject}",
)
```

No confirmation prompt — additive (or self-overwrite, which is the
explicit intent of an idempotent save). Names must match
`^[a-zA-Z0-9_-]{1,64}$`; anything outside that range (spaces, slashes,
dots, oversized) raises `invalid_template_name`.

### delete_template

Remove a template by name. **Elicits user confirmation** before deleting.

```json
{"success": true, "name": "polite-decline"}
```

### render_template

Render a template into ready-to-send text. **No side effects** — the
caller passes the rendered subject + body to `create_draft` to send.
For most workflows, use `create_draft(template_name=...)` directly,
which folds rendering into the send call.

```python
# Inline render-then-send (one tool call):
create_draft(
    reply_to="<abc@example.com>",
    template_name="polite-decline",
    send_now=True,
)

# Standalone render for a "preview" workflow (no draft created):
rendered = render_template(
    name="status-update",
    vars={"project": "Q3 plan", "status": "on track"},
)
# rendered = {"success": True, "subject": "...", "body": "...", "used_vars": {...}}
```

User-supplied `vars` override auto-fills. Missing placeholders return
`missing_template_variable` error. Bad message IDs surface as
`message_not_found`.

---

## API Stability

- **Phase 1 (v0.1.x)**: Core tools stable
- **Phase 2 (v0.2.x)**: Attachments + management
- **Phase 3 (v0.3.x)**: Reply/forward
- **Phase 4 (v0.5.x)**: Discovery (list_accounts), email templates
- **Phase 5+**: Further enhancements, backward compatible

Breaking changes will only occur in major versions (1.0.0, 2.0.0, etc.).

## Reliability outcome notes

- In test mode, `update_message` requires both the test account and an explicit,
  nonempty `source_mailbox`; the account alone does not confine its fallback scan.
- Numeric Mail.app IDs use the indexed AppleScript mutation path; they are not
  IMAP UIDs or RFC Message-IDs. Mixed ID batches also stay on AppleScript.
- `update_draft` preserves the original until replacement creation succeeds.
  Incomplete attachment extraction or unknown sender/body preservation fails
  without deleting it. Cleanup failure returns `success: true`, `partial: true`,
  both `draft_id` and `original_draft_id`, and recovery warnings. Inspect those
  IDs rather than repeating the update or send.
- `update_draft` is advertised as non-idempotent: repeating the same call can
  create another draft or send again. A partial SMTP send retains the original
  draft and names it in the result for recovery.
- SMTP sends return `delivery.accepted_recipients`, `refused_recipients` (SMTP
  code and message), and `partial`. Acceptance means the submission server
  accepted the recipient, not proof of final inbox delivery. A partial result
  must never be retried for the original full recipient list. SMTP teardown
  errors do not discard an already accepted result.
- On the SMTP and IMAP routes, a lost answer is not a failure.
  `send_outcome_unknown` and `draft_outcome_unknown` mean the server may have
  acted; `create_draft` and `update_draft` do not try Mail as a second route,
  and `update_draft` keeps the original draft. On the AppleScript route a
  timeout is still reported as `applescript_error`, although Mail may have
  acted: check Sent and Drafts before repeating it.
