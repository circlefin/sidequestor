---
name: yaas-quest-creation
description: Scaffold a new quest folder under state/quests/active/. Use this when the user wants to start tracking a Slack thread, a reaction-triggered follow-up, or an ongoing conversation with a specific person. Invoke interactively — ask the user for title and watch targets, then create the 4-file quest folder. An explicit creation request authorizes scaffolding; unresolved details go to manual review.
---

# yaas-quest-creation

Scaffold a new yaas quest. A quest is a folder under `state/quests/active/` containing exactly four files. This skill creates that folder with correctly-shaped content and tells the user what was created.

## When to invoke

- User says "track this thread", "let's make a quest for X", "I want to follow up on Y"
- User pastes a Slack permalink and asks to be reminded when someone replies
- User mentions a recurring conversation they want the triage loop to monitor

## When NOT to invoke

- If the user is just asking a question about a thread
- If the task can be completed inside the current session (no follow-up needed)
- If the user is updating an existing quest — use the locking helpers and Mode B coexistence
  rules from `yaas-quest-dispatch`; never hand-edit shared JSON

## Run loop

### 1. Gather inputs interactively

Use information already supplied and reasonable defaults. An explicit request to create or track authorizes creation. Missing details are collected through manual review after scaffolding (see Edge cases below), and must not hold creation open in a terminal. Gather the following when available:

1. **Title** — one short line, used both as the display name and to generate the quest ID slug.
2. **What to watch** — at least one entry, each with a `type`:
   - **`slack_thread`** — provide Slack permalink(s). Extract `channel_id` and `thread_ts` from each URL. Use when watching a specific thread for new replies.
   - **`slack_channel`** — provide channel name or ID. Watches entire channel for new top-level messages. Does NOT catch replies inside existing threads; for those, add the specific thread as `slack_thread`.
   - **`slack_dm`** — needs BOTH `user_id` and `channel_id` (the DM channel, `D…`). Resolve a name → user ID via `mcp__slack__slack_search_users`, then resolve that user's DM channel; a `user_id` is not a channel. Fires on new DMs from that person.
   - **`slack_mention`** — a Slack `user_id`. Fires on any new message that @mentions that user, anywhere the searcher can see (global, not channel-scoped). No channel field; the worker re-runs the mention search to locate each hit. Use for "back me up: respond when anyone @mentions me." Skips `[BOT]` authors and the watched user's own messages.
   - **`slack_search`** — a Slack search `query` expression. Finds new matching messages across conversations the connected account can search, including private channels and DMs it can access. Quote a phrase for phrase matching, such as `"docs.google.com"` or `"Jane Doe"`. Optional `in:` and `from:` modifiers can narrow it. Add `-from:<@USER_ID>` whenever Sidequestor may post messages matching the query, to prevent self-triggering; omit it only when intentionally tracking the connected user's messages. Do not include `after:`, `before:`, `on:`, or `during:` because the checker adds its own watermark boundary; quote literal text that looks like one of these modifiers. Slack search uses its own indexing and matching rules, so verify important link queries against known messages.
   - **`schedule`** — fires the quest at a time you choose, in one of two shapes:
     - **repeating**: `cron` (5-field) + `tz` (IANA timezone). `tz` is required alongside `cron` — a bare cron is ambiguous.
     - **one-shot**: `next_fire_ts` (epoch seconds), and no `cron`. Fires once, then the watch is spent.
     Cron cannot express "every other week" and similar; for those, schedule the inner interval and have `context.md` gate on a state file the worker writes after it acts.
   - **`email`** — field name is `query` (a Gmail search string, e.g. `from:partner@example.com subject:invoice`). Matches any email matching the query that arrived after the watermark.
   - **`notion_page`** — `page_id` UUID. Covers root properties/content, nested blocks and their comments/replies; new blocks enroll automatically. One page remains one watch.
   - **`notion_data_source`** — `data_source_id`, or single-source `database_id`. Every existing/new item receives page/block/comment coverage. `include_archived` defaults true; trash is not enumerable through source queries.
   - **`notion_comments`** — `block_id` UUID (page IDs also work). Comments-only coverage throughout that page/block tree, without body-edit triggers.
     For all three, subpages are opt-in: `subpage_depth` defaults 0 (0–100), with independent boolean `include_subpage_content` and `include_subpage_comments` flags defaulting false. Positive depth with a flag includes that many generations; each database item starts at depth 0. Nested ordinary blocks do not consume page depth. Child databases and links are boundaries; add an explicit source watch for database items. Use the `notion` connector with Read content/Read comments and parent-page access. `max_requests` defaults 8 (1–50), `scan_seconds` 8 (3–30), `max_entities` 10000 (1–100000). Legacy `max_pages` aliases the request budget. Scans resume across ticks; inspect coverage age/limits on the dashboard. Scanning has no LLM cost but consumes API calls; avoid promising instant or complete event history. Scope settings are identity fields; use supported retire/recreate rather than editing existing watch entries. The stored cursor is a local delivery cursor, not Notion event time.
   - **`jira`** — a JQL string (e.g. `labels=my-label`, `project=PROJ AND assignee=currentUser()`). Fires when any issue in that set changes: status transition, new comment, or any field edit. Reads through the packaged bridge at `$SIDEQUESTOR_RUNTIME_ROOT/yaas-triage/surfaces/jira-call.sh`, so it works headless (the Atlassian MCP does not). Requires the Keychain API token `jira-api-token`/`yaas`. Do NOT include `ORDER BY` in the JQL: the checker adds its own ordering, and a caller-supplied one disables its early stop and makes every tick page to the cap.
   - **`github_pr`**: a `repo` as `owner/name`. Fires on any PR update in that repo: new PR, new commit, review, comment, or merge. Use it alongside `jira` when a fix lands as a PR, because **a PR review comment does not bump the linked Jira issue**, so the `jira` watch cannot see it. Optional `search` (extra GitHub qualifiers), `limit` (default 100), and `gh_account` (a `gh` login whose token to use when the active account cannot see a private repo). Two traps before you add a `search`: repeated qualifiers AND rather than OR (`author:a author:b` matches nothing and the watch reports clean forever), and full-text terms only match what a PR happens to say. Also avoid `is:open`, which hides merges. Verify recall against a known PR set first; the details are in `checkers/github_pr.py`'s docstring.

   - **`github_issue`** — a `repo` as `owner/name`. Fires on any issue update in that repo: new issue, comment, label change, close. Pull requests are excluded (`gh search issues` omits them unless asked), so it never double-reports with `github_pr` — pair the two when you want both halves. Optional `search` (extra qualifiers, same AND-not-OR trap as `github_pr`), `limit` (default 100), and `gh_account` (a `gh` login whose token to use, for a private repo the ACTIVE `gh` account cannot see; resolved per-run via `gh auth token -u`, never persisted).
   - **`telegram_chat`** — a Telegram cloud-chat `peer`: use its `@username`/public link when available, or its numeric dialog ID for private chats. Reads as the user authorized by `sq telegram-auth`, not as a bot. Optional `credential_id`, `from_user` (an `@username`), `filter_sender_ids`, `filter_keywords`, `filter_kinds`, `include_outgoing`, and `limit`. Detects new messages only; it cannot see Secret Chats or reliably detect later edits, deletions, or reactions.
   - **`telegram_search`** — a `peer` plus non-empty `query`, with the same optional filters as `telegram_chat` and optional `from_user`. Search is index-backed and deliberately trails the current time by 30 seconds.
   - **`x_search`** — an X recent-search `query` (maximum 1024 characters). Use `@handle` for mentions or `from:handle` for an author's posts. Optional `credential_id`, `filter_keywords`, and `exclude_user_ids`. Broad searches incur API read charges; narrow at the source and with checker filters.
   - **`x_mentions`** — mentions of the authorized X account. `credential_id` is required. Optional `user_id`, `filter_keywords`, and `exclude_user_ids`.
   - **`x_user_posts`** — posts from one selected X `user_id`. Optional `credential_id`, `exclude_replies`, `exclude_reposts`, `filter_keywords`, and `exclude_user_ids`.
   - **`x_home`** — the authorized account's reverse-chronological home timeline. `credential_id` is required. Optional `filter_keywords` and `exclude_user_ids`.
   - **`x_dm`** — incoming X direct messages visible to the authorized account. `credential_id` is required. Optional `conversation_id`, `participant_id`, and `filter_keywords`; omit both selectors to watch all accessible conversations. X exposes only the last 30 days of DM events.

   One-shot `schedule` watches use `next_fire_ts`: a finite positive Unix timestamp
   in seconds, as a JSON number or numeric string (fractions are accepted). Compute
   a minute ahead with `python3 -c 'import time; print(int(time.time()) + 60)'`.
   Do not use an ISO date. Repeating schedules use `cron` plus `tz` instead.

   External watches run only when their connector is present in
   `SIDEQUESTOR_CHECKER_CONNECTORS`. The default is `slack,email,github,jira`.
   Read the enabled connector list in the dispatch and honor workspace AGENTS.md
   routing overrides. For watch setup, never use a disabled connector or attempt `gws`
   to verify an email watch when email is disabled.
   An operator-provided local email feed can be read by a scheduled quest instead.
   Creation rejects disabled watch types. Only if the operator explicitly asks to stage
   inactive setup, pass `--allow-dormant` to `sq new-quest` or `sq watch`; its watermark
   remains frozen until the connector is enabled. Never use that flag to bypass a setup failure.

   GitHub and broad Telegram/X searches can fire on items unrelated to the quest. Say so in the `reason`, and make the quest's `context.md` tell the worker to exit immediately without acting when the changed item is out of scope.
   - **`approval`** — effectively runtime-only: the worker appends one itself when it queues a manual-review item (§3c of the `yaas-quest-dispatch` skill). Do not put one in a creation spec — there is no approval to track before the quest exists. `new-quest.py` does accept the type (with a required `approval_id`) so its type list matches `checkers/`, so this is a rule you follow, not one the script enforces.
   - **Anything else** — there is no other type. `new-quest.py` rejects a type with no
     `checkers/<type>.py`, because an unknown type would otherwise scaffold cleanly and then be
     skipped silently on every tick. To add one, write the checker first, then add
     `checkers/<type>.watch.json` beside it so the manifest defines the required fields.
     `.yaas/engine/current/skills/yaas-ops/SKILL.md` has the state-file reference.

   **Prefer a pre-dispatch filter over waking Opus to decide relevance.** `slack_channel`
   and `slack_thread` watches accept two optional filter fields, evaluated inside the
   checker scripts (not the orchestrator) before the worker is woken — so a non-matching message costs nothing:
   - **`filter_user_ids`** — list of Slack user IDs; only messages authored by one of
     them wake the worker.
   - **`filter_keywords`** — list of strings; a message must contain at least one
     (case-insensitive **substring** match) to wake the worker.

   When both are set they are AND-ed (right author AND a keyword hit). Use these whenever
   the quest is "watch channel X for person Y saying Z" — e.g. a command prefix
   (`filter_keywords: ["/add-josh-safely"]`), a person's posts on a topic, or an alerting
   keyword set. Without them the worker wakes on every channel message and pays a model
   round-trip just to reject it. Reference: any quest of the form `watch channel X for person Y saying Z`.

   Two cautions: (a) substring match means `filter_keywords: ["/cmd"]` also matches a
   message that merely mentions `/cmd` mid-sentence, so if you need a true prefix, re-check
   `startswith` in the worker after wake; (b) extra watch fields are passed through
   verbatim and NOT validated, so a typo like `filter_keyword` (singular) is silently
   written and silently ignored — spell them exactly.

   **Note:** reaction-workflow triggers (`process`, `draft`, `save`, `adopt`, and `expand`) are tracked globally by the triage orchestrator and are NOT a per-quest watch input. Do not include them in `watches[]`.
3. **Priority** — high / normal / low. Default to normal if unspecified.
4. **Context** — ask the user to paste or describe what this quest is about. Turn it into a
   compact mission brief: objective, durable decision rules, important links, and the
   latest summary of things. Do not seed `context.md` with a conversation transcript or chronological
   updates; those belong in `timeline.ndjson`. If they already gave context earlier in the
   conversation, use that; don't re-ask.

   **Format the context as Markdown for the dashboard.** For a longer brief, split distinct
   topics into short sections with explicit headings, such as `### Objective`, `### Source`,
   `### Eligibility`, and `### Review method`. The scaffold inserts this body under
   `## Why this quest exists`, so use level-three headings inside it rather than adding
   another title. Use `**Label:** value` for short attributes and flat bullet or numbered
   lists for field mappings, eligibility rules, and procedural steps. Do not leave labels
   such as `Objective:`, `Fields:`, or `Eligibility:` as unformatted paragraph prefixes.
   Put a blank line before and after headings and before lists; use inline code for field
   names, query expressions, and commands, and Markdown links for sources. Avoid tables,
   nested lists, and fenced code blocks, which the context renderer does not support.
   Keep a short context short; add sections only when they help the reader scan it.

   For an action-capable quest, also define the outcome, allowed action types, review gates,
   completion evidence, explicit exclusions, and what should become a task, commitment, approval
   draft, or brief. A read-only quest states that boundary explicitly. Load
   `.yaas/engine/current/skills/yaas-action-closure/SKILL.md` when making these decisions.

### 2. Generate the quest ID

Format: `quest-<slug>-YYYY-MM-DD`

- Slug: lowercase title, non-alphanumerics replaced with `-`, collapsed, trimmed, max 40 chars. Example: "Correct EURC→USDC mechanism" → `correct-eurc-usdc-mechanism`.
- Date: today's UTC date, appended at the end.

Full example: `quest-correct-eurc-usdc-mechanism-2026-04-27`

### 3. Create the folder

**Always use `sq new-quest` — never write the files manually.**

The script handles all timestamps, ID generation, and correctly-shaped files. Manual `Write` calls have caused bugs (wrong `id` in meta.json, missing fields in watch.json). The script prevents all of that. Note: `watch_id` values are NOT in the scaffolded output — `ensure-watch-ids.py` injects them on the first triage tick. That is intentional and safe.

Build a JSON spec and pass it to the script via Bash:

```bash
sq new-quest '<spec_json>'
```

Spec fields:
- `title` (required) — display name
- `watches` (required) — entries WITHOUT `last_checked_ts`; the script injects it
- `priority` — `"high"` | `"normal"` | `"low"` (default: `"normal"`)
- `allow_send` — `true` | `false` (default: `false`)
- `allow_send_channels` — optional list of Slack conversation IDs authorized by the owner for text messages through `slack-send.py`. Grants no other send authority. Guided onboarding may grant its live-verified owner DM and the private interface channel explicitly approved by the owner; an ongoing interface quest may grant that approved channel only. Never widen permissions without authorization.
- `sidequestor_bootstrap` is an internal dashboard/onboarding flag. With `true`, `watches` must be
  empty and triage uses its dedicated bootstrap dispatch to resolve and install exact watches.
  Interactive creation with confirmed watches omits it; authorized creation with unresolved
  details uses it with empty watches, then queues the setup manual review described below.
- `context` — body text for `context.md`
- `note` — short note for the `created` timeline event (defaults to first 80 chars of context)
- **Omit `retire_slack_threads_after_days` by default**, including for long-running
  quests, recurring monitors and partner conversations. This keeps automatic retirement
  enabled for individual Slack threads and inherits `SIDEQUESTOR_RETIRE_DEFAULT_DAYS`
  (14 days by default). The quest and its channel and DM watches remain active.
  Housekeeping counts from the latest of the parent message, watch creation and last
  recorded thread activity. An ordinary poll does not reset that clock.
  Only set an override when the user explicitly requests one. A positive integer sets
  a custom number of days. Use `false` or `0` only for an explicit request to keep
  every thread in the quest indefinitely.

Example call:
```bash
sq new-quest '{
  "title": "Partner question — follow-up tracker",
  "priority": "normal",
  "allow_send": true,
  "context": "A partner asked a technical question; we replied and want to track the follow-up.",
  "watches": [
    {
      "type": "slack_thread",
      "channel_id": "C0123456789",
      "thread_ts": "1700000000.123456",
      "reason": "watching for partner follow-up on the technical question"
    },
    {
      "type": "schedule",
      "cron": "0 9 * * 1",
      "tz": "Asia/Singapore",
      "reason": "weekly Monday recap"
    }
  ]
}'
```

The script will:
1. Generate a unique quest ID from the title + today's UTC date
2. Set all `last_checked_ts` to the current epoch (so triage only looks forward)
3. Write all 4 files with the full canonical schema
4. Print a confirmation summary

Do NOT include `last_checked_ts` in the watches — the script will reject it.
Do NOT include reaction watch entries — reactions are tracked globally.

After the script runs, update `context.md` via `Edit` if you need to add more detail (Slack
permalinks, links, richer current-state narrative) that wasn't in the spec. Before editing it in
an interactive session, confirm no dispatch manifest is active for the quest; creation and the
background loop may overlap immediately after the folder appears.

### 4. Confirm to the user

The script prints its own confirmation. Relay it to the user and note any manual context.md updates you made.

## Extracting channel_id + thread_ts from a Slack permalink

A permalink looks like:
`https://<workspace>.slack.com/archives/<CHANNEL_ID>/p<TS_WITH_DOT_REMOVED>?thread_ts=<PARENT_TS>`

- **channel_id** = the segment after `/archives/`
- **thread_ts** = the `thread_ts` query param **if present**, otherwise the path `p...` segment converted back to `<10digits>.<6digits>` format

Example:
- `https://acme.slack.com/archives/C0123456789/p1700000000123456`
  → channel_id = `C0123456789`, thread_ts = `1700000000.123456`
- `https://acme.slack.com/archives/C0123456789/p1700000800000000?thread_ts=1700000000.123456`
  → channel_id = `C0123456789`, thread_ts = `1700000000.123456` (parent, not the reply)

Always watch the **parent thread_ts**, not a reply's ts.

## Validation checks before writing

**The script enforces these** — it exits non-zero rather than scaffolding something broken:

- Quest ID uniqueness across `state/quests/active/`, `archived/` **and `completed/`**. On a
  collision it appends `-2`, `-3`, … itself.
- `watches[]` has at least one entry, and every entry has a `type` and a `reason`.
- The `type` has an executable `checkers/<type>.py`, and carries that type's required fields.
- No `last_checked_ts` — the script sets it.
- Slack IDs are in the right namespace: `channel_id` is a conversation and `user_id` is a
  member (`U…`, or `W…` on Enterprise Grid). A conversation is `C…` (public channels,
  private channels **and group DMs** — a group DM really does come back as `C…`), `D…` (a
  one-to-one DM), or `G…` (legacy private channels and legacy group DMs, still in use).
  There is **no `MP` prefix**; that was this doc's own invention. A user ID pasted into a
  channel field is the mistake this catches: it sends fine and then watches a conversation
  that does not exist, silently, forever.

**This one is yours to check; the script does NOT** — shape is checkable, meaning is not:

- The IDs point at what the user actually meant. Resolve names via
  `mcp__slack__slack_search_users` and confirm before writing them in.

## Error handling

Missing details must not stall an authorized quest creation. Use the supplied objective and a short derived title; never invent external identifiers. Scaffold the quest with `watches: []` and `sidequestor_bootstrap: true` when exact watches are unresolved. After creation, use `sq approval write` with action_type `remote_request`, target `{"action":"quest_setup"}`, the quest ID/title, and concrete setup instructions in message_text. List uncertainties and questions in context and risk_reason. The helper arms an approval watch; verify it exists and let bootstrap finish with that durable watch. Keep allow_send false. Users answer through Request change in manual review; do not require a terminal. Install only live-verified external watches after the answers arrive.

## Resolving names to user IDs

If the user gives a name instead of a Slack user ID, look it up via:

```
mcp__slack__slack_search_users with query="<name>"
```

Verify an unambiguous match by live read before installing a watch. If multiple matches remain, create the quest and list the candidates in its setup manual review; do not stall creation.

Notion multi-tick progress returns clean with the same delivery cursor, so ordinary
scanning never increments stalled-watch backoff. Descendant 400/404 reads produce
`coverage_gap` events and partial coverage while other branches continue. Root
failures still require repair. The worker inspector fails when state/scope is missing;
only dashboard reads may explicitly request not_started status.
