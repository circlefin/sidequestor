---
name: yaas-ops
description: Operating and extending the yaas triage system — adding new channel types, understanding the checker plugin architecture, state file layout, setup, and migration runbook. Load when asked to add a new watcher, debug triage, or understand how the system is wired.
---

# yaas-ops

Operational reference for the Yourself-as-a-Service triage system. For the
full architecture, see `ARCHITECTURE.md` at the repo root.

---

## System layout

The tree below is relative to the packaged runtime root (`$SIDEQUESTOR_RUNTIME_ROOT`),
not the user's workspace.

```
yaas-triage/
├── tick.py                   ← launchd-driven main loop, one tick (every ~60s) — THE ORCHESTRATOR
│   ├── tick_state.py         ←   config/loading: repo root, knobs, lag map, active quests
│   ├── tick_check.py         ←   classify(): the six-way per-watch verdict
│   └── tick_dispatch.py      ←   the dispatch gates: slack-need, budget/fanout/slice
├── triage-loop.sh            ← the launchd wrapper that sleeps between ticks (runs tick.py)
├── checkers/                 ← one script per watch type (plugin directory)
│   ├── notion_page.py · notion_data_source.py · notion_comments.py ← known Notion resources
│   ├── slack_thread.py · slack_channel.py · slack_dm.py · slack_mention.py · slack_search.py
│   ├── schedule.py · email.py
│   ├── jira.py               ← Jira issues via ../surfaces/jira-call.sh (no MCP needed)
│   ├── github_pr.py          ← PR activity via `gh search prs`
│   ├── github_issue.py       ← issue activity via `gh search issues` (excludes PRs)
│   ├── telegram_chat.py · telegram_search.py  ← MTProto user-session history/search
│   ├── x_search.py · x_mentions.py · x_user_posts.py
│   ├── x_home.py · x_dm.py            ← official X user-level polling
│   ├── reactions.py          ← global reaction sweep (not per-quest)
│   ├── result.py             ← the outcome contract every checker returns
│   ├── slack_utils.py        ← shared drain()/parse helpers
│   ├── cron-due.py           ← cron evaluation logic (used by schedule.py)
│   └── *.lag                 ← per-type watermark lag in seconds
├── dispatch/                 ← "run a worker": run-agent.py, plan.py, spend-window.py,
│                               slack-read-health.py, extract/translate-stream.py, worker.mcp.json
├── ledger/                   ← "owns a state file, atomically": ack-watch.py, commit.py,
│                               housekeep.py, checker-health.py, watch-guard.py, add-watch.py,
│                               approval-helper.py, ensure-watch-ids.py
├── surfaces/                 ← "talk to the outside": client.py, telegram-call.py, x-call.py,
│                               credential helpers, slack-send.py, slack-file.py, react-lifecycle.py
├── ops/                      ← "keep it alive and visible": dashboard-server.py, health-monitor.py,
│                               rotate-logs.py, notify.py, doctor.sh, sync-yaas-v2.sh
├── tests/                    ← unit/ + behaviour/ + differential/ (goldens + mutations)
├── setup/                    ← one-time install (setup.sh, install-launchd*.sh, plist templates)
└── skills/                   ← generic worker skills (loaded on demand)
    ├── yaas-quest-creation/  ← scaffolds new quest folders (new-quest.py)
    ├── yaas-quest-dream/     ← dream pass: re-read a quest, fix coverage, refresh drafts
    ├── yaas-quest-artifact/  ← build, check and apply a quest's one view-only artifact
    ├── yaas-gmail-reply/     ← threaded Gmail reply utility (gmail-reply.py)
    ├── yaas-gdoc-anchored-comments/ ← guarded, verified inline Google Doc comments
    ├── yaas-answering-quality/ ← bot reply quality rules
    └── yaas-ops/             ← this file

state/
├── triage/
│   ├── last-run.json         ← triage run counters + last completion time
│   ├── worker-current.json   ← atomic worker lifecycle + heartbeat for the dashboard
│   └── pending_reactions.json  ← transient: reactions awaiting worker (deleted on success)
├── quests/
│   ├── active/               ← ongoing quests (4-file folders)
│   ├── completed/            ← finished quests (kept for audit)
│   └── archived/             ← cancelled or stale
├── run-log.ndjson            ← append-only log of every triage tick + dispatch
├── claude_intensifies_replied.json ← processed `process` reaction timestamps
├── writing_hand_replied.json  ← processed `draft` reactions + skipped notes
├── floppy_disk_saved.json     ← processed `save` reaction timestamps
└── context-memory/           ← `save` reaction context (people/, topics/)

logs/
├── triage.log                ← human-readable triage run log
├── triage.out.log · triage.err.log  ← launchd stdout/stderr
├── worker-latest.log         ← symlink to most recent worker run (human-readable)
├── worker-latest.ndjson      ← symlink to most recent worker run (raw stream-json)
└── worker-<stamp>.{log,ndjson}  ← per-run worker logs (pruned after SIDEQUESTOR_LOG_RETAIN_DAYS)

.env                          ← per-install secrets + knobs (gitignored)
.env.example                  ← template for new installs
AGENTS.md          ← optional user-owned worker instructions (never written by Sidequestor)
ARCHITECTURE.md               ← full system design
```

---

## Checker plugin architecture

### How it works

The orchestrator's `check_quest` (`tick.py`, ported from the original shell orchestrator) iterates over every entry in a quest's `watches[]` array. For each entry it looks up `$SIDEQUESTOR_RUNTIME_ROOT/yaas-triage/checkers/<type>.py` and runs it:

```
python3 "$SIDEQUESTOR_RUNTIME_ROOT/yaas-triage/checkers/<type>.py" '<watch_entry_json>'
```

The checker outputs one line to stdout:

| Output | Meaning |
|---|---|
| `0\|` | Nothing new — clean |
| `N\|<preview>` | N new items — quest is dirty, dispatch worker |
| `error\|<reason>` | Failure (network, API error, malformed response) — treat as dirty so worker retries |

For Slack checkers specifically: a non-JSON response is treated as `error|` and surfaces in the log, except for the carve-outs `thread_not_found` / `channel_not_found` (permanent conditions) which return `0|`.

Environment variables available to all checkers (exported by the orchestrator after merging `.env`):
- `MCP_CALL` — path to `mcp-call.sh`
- `GWS_BIN` — path to `gws` CLI

### The reactions sweep

`checkers/reactions.py` is special — it doesn't follow the per-entry interface. It runs once per triage tick (called directly by the orchestrator with 4 positional args) and sweeps Slack globally for the configured process, draft, save, adopt, and expand reactions across a 60-day window. `.env.example` lists their defaults and override variables. The configured names still map to fixed semantic state files under `state/`. New reactions → writes `state/triage/pending_reactions.json`.

### Watermark lag

If a channel type has indexing latency (e.g. Gmail's search index takes ~60s to reflect new mail), create a companion file `checkers/<type>.lag` containing the lag in integer seconds. the orchestrator reads these at startup and subtracts the lag when advancing watermarks, so clean ticks never claim "I've seen everything up to now" when the source hasn't indexed it yet.

Currently: `email.lag = 120` (Gmail's index is slow), `slack_mention.lag = 90`,
`github_pr.lag = 30`, `github_issue.lag = 30`, `telegram_chat.lag = 2`, `telegram_search.lag = 30`,
`x_search.lag = 30`, `x_mentions.lag = 30`, `x_user_posts.lag = 30`, `x_home.lag = 30`,
`x_dm.lag = 30`, and `jira.lag = 15`. Types with no
`.lag` file get lag = 0.

Keep the lag as small as the source allows. Every second of lag widens the window in which an already-seen change gets re-reported, and each re-report costs a full dispatch that finds nothing. Note `*.lag` is gitignored, so a fresh clone starts at lag 0 for every type; recreate them from the values above.

### watch.json schema

```json
{
  "watches": [
    {"type": "slack_thread",  "channel_id": "C...", "thread_ts": "1234.567", "last_checked_ts": "0", "reason": "..."},
    {"type": "slack_channel", "channel_id": "C...", "last_checked_ts": "0", "reason": "..."},
    {"type": "slack_dm",      "channel_id": "D...", "user_id": "U...", "last_checked_ts": "0", "reason": "..."},
    {"type": "slack_mention", "user_id": "U...",    "last_checked_ts": "0", "reason": "..."},
    {"type": "slack_search",  "query": "\"docs.google.com\"", "reason": "..."},
    {"type": "schedule",      "cron": "0 9 * * 1", "tz": "Asia/Singapore", "last_checked_ts": "0", "reason": "..."},
    {"type": "email",         "query": "from:partner@company.com subject:Re:", "last_checked_ts": "0", "reason": "..."},
    {"type": "jira",          "jql": "labels=my-label", "last_checked_ts": "0", "reason": "..."},
    {"type": "github_pr",     "repo": "owner/repo", "last_checked_ts": "0", "reason": "..."},
    {"type": "github_issue",  "repo": "owner/repo", "last_checked_ts": "0", "reason": "..."},
    {"type": "telegram_chat", "peer": "-1001234567890", "last_checked_ts": "1770000000", "reason": "..."},
    {"type": "telegram_search", "peer": "@channel", "query": "release", "last_checked_ts": "1770000000", "reason": "..."},
    {"type": "x_search",      "query": "from:XDevelopers", "last_checked_ts": "1770000000", "reason": "..."},
    {"type": "x_mentions",    "credential_id": "default", "last_checked_ts": "1770000000", "reason": "..."},
    {"type": "x_user_posts",  "user_id": "2244994945", "last_checked_ts": "1770000000", "reason": "..."},
    {"type": "x_home",        "credential_id": "default", "last_checked_ts": "1770000000", "reason": "..."},
    {"type": "x_dm",          "credential_id": "default", "last_checked_ts": "1770000000", "reason": "..."}
  ]
}
```

`jira` needs the REST bridge (`$SIDEQUESTOR_RUNTIME_ROOT/yaas-triage/surfaces/jira-call.sh`, Basic-auth API token in Keychain `jira-api-token`/`yaas`) because the Atlassian MCP is interactive-OAuth only and is absent in headless dispatch. `github_pr` and `github_issue` both accept optional `search` (extra GitHub qualifiers), `limit` (default 100), and `gh_account` (a `gh` login whose token to use, for a repo the ACTIVE `gh` account cannot see; resolved per-run via `gh auth token -u`, never persisted). Read the warning in `checkers/github_pr.py`'s docstring before adding a `search`, since repeated qualifiers AND rather than OR and can silently match nothing. A `search` may contain qualifiers only: anything starting with `-` is refused as `misconfig`, because the string is spliced into argv ahead of gh's own flags and e.g. `--include-prs` would make a `github_issue` watch double-report every PR against a `github_pr` watch on the same repo.

`.lag` note: `github_issue.lag = 30`, same as `github_pr` and for the same reason (GitHub's search index is eventually consistent).

`last_checked_ts` is always a Unix epoch float string. The orchestrator is the sole owner of this field — the worker must never modify existing entries (it may only append new ones). `sq watch` supplies the creation-time watermark when it is omitted; set an earlier value only when an intentional backfill is wanted.

`slack_search` accepts a Slack search expression in `query`; the query is its watch identity. The checker adds the safe date boundary itself, so `after:`, `before:`, `on:`, and `during:` are reserved and rejected in the supplied query. Quote literal text that looks like a date modifier. Its shared search helper holds the watermark 120 seconds behind Slack's eventually consistent search index, paginates bounded prefixes, and filters exact timestamps after the stored watermark. This is a finite safety window: a message indexed later can be missed. The default watch starts at creation time; an earlier explicit watermark can backfill in bounded prefixes. Results span public and private conversations and DMs the connected account can search; follow quest audience rules before sharing message content. Bot-authored results are skipped, and their message bodies are not copied into triage logs. Add `-from:<@USER_ID>` if Sidequestor may post messages that match the query, to prevent self-triggering.

In an interactive session, retire an obsolete entry by persistent ID with
`sq watch retire <quest_id> <watch_id> "<reason>"`. The helper shares the triage lock, removes
exactly one watch atomically, and records `watch_retired` in the quest timeline. During a tick
(always the case inside a dispatch) it checks the watch, queues the retirement in the quest's
`watch-retire-queue.json` and prints `"queued": true`; the next tick applies the queue before it
checks any watch. There is no replace command; retire the old watch, then add the new one.

Old quests may carry six dead arrays at the bottom (`threads`, `dm_partners`, `channels`, `schedules`, `emails`, `reactions`) — harmless legacy. New quests created via `new-quest.py` only have `watches[]`.

### meta.json schema

```json
{
  "id": "quest-...",                           // must match folder name
  "title": "...",
  "status": "active",                          // active | awaiting_reply | blocked | completed | cancelled
  "created": "2026-...T...Z",
  "priority": "normal",                        // high | normal | low
  "allow_send": false,                         // true = worker can send directly
  "retire_slack_threads_after_days": 14,       // optional; int / false / null — see ARCHITECTURE.md §6
  "worker": {"agent": "claude", "model": "…", "effort": "high"}  // optional; any field may be omitted
}
```

`worker` overrides the global `.env` worker for this quest only; missing fields inherit
`SIDEQUESTOR_AGENT` / `SIDEQUESTOR_<AGENT>_MODEL` / `_EFFORT`. Change it with
`sq quest set-worker <id> [--agent] [--model] [--effort] [--clear]` (never by hand during a
tick; the helper holds the triage lock and audits the change). If that agent is not ready,
triage dispatches the global agent and logs a `worker_fallback` timeline event.

---

## Telegram and X credentials

Telegram uses the authorized user's cloud history, not a bot update queue. Run
`sq telegram-auth authorize [API_ID] [CREDENTIAL_ID]`; when `API_ID` is omitted, it is read from the
workspace `.env` key `TELEGRAM_API_ID`. The phone number and API hash are prompted without echo,
and the Telethon `StringSession` is stored in macOS Keychain. `telegram_chat` accepts `peer` plus
optional `filter_sender_ids`, `filter_keywords`, `filter_kinds`, `include_outgoing`, and `limit`.
Both types accept `from_user` as an @username; `telegram_search` additionally requires `query`.
Quest replies can be drafted through `sq telegram-send --peer ... --message ... [--quest-id ...]`;
the helper logs `message_text` automatically when `quest_id` is present. It saves a native Telegram
cloud draft by default. Pass `--send` to deliver instead. Quest-owned sends require
`allow_send: true` or an exact claimed approval, and dispatched sends require a unique idempotency
key.
Secret Chats
and later edits/deletes/reactions are not observable through these history-window checkers.

For X, configure a public/native OAuth 2.0 Developer App with callback
`http://127.0.0.1:8765/callback`, then run `sq x-auth authorize CLIENT_ID [CREDENTIAL_ID]`.
The browser consent grants user-level access and Keychain stores the rotating token pair. Use
`sq x-auth status` to inspect the account and scopes or `sq x-auth revoke` to revoke it. App-only
bearer tokens are rejected. `x_search`, `x_mentions`, `x_user_posts`, `x_home`, and `x_dm` cover
recent search, mentions, selected accounts, the home timeline, and incoming DMs. X API reads are
billable, and DMs are limited to the API's 30-day history window.

`sq x-send` acts as the authorized account. It supports posts, replies, threads, DMs, media uploads,
post deletion, likes, reposts, bookmarks, follows, mutes, blocks, and their inverse actions. Active
quests need `allow_send: true` or an exact claimed `remote_request` approval. Dispatched writes need
an `idempotency_key`; a started key is never retried automatically after an uncertain interruption.

Authentication alone does not activate polling. Add `telegram` and/or `x` to
`SIDEQUESTOR_CHECKER_CONNECTORS` in the workspace `.env`. The default is
`slack,email,github,jira`; connector-disabled watches stay stored with frozen watermarks. An
unknown or repeated connector name is rejected by `setup.sh` and reported by `doctor.sh`, because
`tick.py` exits 2 on it.

Two consequences of freezing a watermark are worth knowing. X recent search serves only the last
seven days, so a watch whose cursor falls behind that floor is clamped forward to it and reports
`skipped Ns of unrecoverable history` on the next row — the interval is gone either way, and
clamping is what lets the watch resume at all. Telegram instead catches up in 24-hour windows, one
per tick, until it reaches the present. Resolving a *numeric* Telegram peer requires enumerating
the authorized user's dialogs, so the resolved identity is cached in
`state/telegram-peers.json`, keyed by `credential_id`; deleting that file only costs one dialog
scan per peer to rebuild.

---

## Worker utilities

### `$SIDEQUESTOR_RUNTIME_ROOT/yaas-triage/ledger/approval-helper.py`

Besides ordinary review drafts, the approval ledger carries dashboard-submitted manual quest
instructions. `enqueue-instruction <json>` durably records one distinct reviewed item without
touching `watch.json`; `tick.py` calls `arm-pending-instructions` under the global triage lock on
the next cycle. It is for the dashboard and `sq queue` only and refuses inside a dispatch.
For its own obsolete, untouched pending draft, a dispatched worker can run
`sq approval retire <approval_id> "<specific reason>"`. The dashboard records the
actor and reason. Edited, restored and approved items are protected.
Workers claim with `start`, close successful work with `done`, and use
`abandon <id> <reason>` only when an expired manual-instruction lease makes the outcome uncertain.

### `$SIDEQUESTOR_RUNTIME_ROOT/yaas-triage/skills/yaas-gmail-reply/gmail-reply.py`

Requires an explicit sender-only or reply-all decision, then delegates threading and quoted history to native `gws` Gmail reply helpers.

```bash
GWS_BIN="${GWS_BIN:-$(command -v gws)}" \
  python3 "$SIDEQUESTOR_RUNTIME_ROOT/yaas-triage/skills/yaas-gmail-reply/gmail-reply.py" \
  <gmail_message_id> --reply-sender --draft --body "<reply text>"
# Or use --reply-all. Exactly one mode is required.
```

`--reply-sender` invokes `gws gmail +reply`; `--reply-all` invokes
`gws gmail +reply-all`. Reply-all supports `--cc` and `--remove`; both are
rejected with sender-only mode. The helper also supports `--html`,
repeatable `--attach`, and requires exactly one of `--draft`, `--send` or `--approval-spec`.
`--send` requires `--quest-id` and either `allow_send: true` or a claimed approval
(`--approval-id`) matching the `--approval-spec` output. Reads `SIDEQUESTOR_FROM_EMAIL` from env
for the send-as alias. See `.yaas/engine/current/skills/yaas-gmail-reply/SKILL.md`.
Draft first unless `allow_send: true` or an exact claimed approval authorizes
the email and its audience. A temporary workaround for `googleworkspace/cli#911`
preserves noncanonical original CC headers; remove it after the minimum supported
GWS release contains the upstream fix.

### `$SIDEQUESTOR_RUNTIME_ROOT/yaas-triage/skills/yaas-quest-creation/new-quest.py`

Deterministic quest scaffolding. Takes a JSON spec on argv or stdin, creates the four-file folder under `state/quests/active/`, validates fields, injects `last_checked_ts` so the worker can never forget it. See `.yaas/engine/current/skills/yaas-quest-creation/SKILL.md`.

### `sq slack-channel`

Create private channels, invite users, and set topics/descriptions through the rotating
Slack user token. Read `yaas-slack-channel/SKILL.md` for payloads, exact approvals, and
uncertain-outcome handling. Creation always sets `is_private: true`. Existing installs
need the three `groups:write*` scopes, app reinstallation, and `sq setup` reauthorization.
Use `interactive: true` only for explicit manual work outside dispatch; otherwise pass
an active `quest_id` with send permission or an exact claimed approval. Force-draft
mode blocks all channel mutations. Successful quest operations log automatically.

### `sq slack-file`

`$SIDEQUESTOR_RUNTIME_ROOT/yaas-triage/surfaces/slack-file.py`. The Slack MCP can neither upload a
file nor return a file's bytes, so this goes to the Slack Web API with the same rotating user token.
For interactive upload and download instructions, load
`.yaas/engine/current/skills/yaas-slack-file/SKILL.md`.

- `send '<json>'` uploads a local file into a conversation (`channel_id` must be `C…`/`D…`/`G…`). Same
  checks as `slack-send.py`: dispatch target, active quest with `allow_send` or a claimed
  `remote_request` approval, timeline logging with the file's SHA-256.
- `approval-spec '<json>'` prints the `{action_type, target, message_text}` to merge into
  `sq approval write`. The target pins path, filename, title, size and SHA-256.
- `fetch '<json>'` downloads a message's attachments (`channel_id` + `ts`, or `file_id`) into a fresh
  private temp dir. Images and PDFs only unless `any_type`; 20 MiB cap; never under `state/`.

Exit codes: 0 done or held, 1 bad args or denied, 2 failed, 3 outcome unknown (Slack may have posted
the file; never retry blindly), 4 transient (nothing posted; safe to retry). A posted upload whose
timeline write failed still exits 0, with `"logged": false` and `log_error`.

Scopes: `files:write` (send), `files:read` (fetch), and `*:history` to find a message's files. They
are in `setup/yaas-app-config.json`; a workspace authorized before they were added must re-run
`sq setup` and approve the new scopes. Workspace-specific rules for outbound messages (an identity
prefix, Slack Connect handling) apply to `initial_comment` exactly as to `slack-send.py`; the helper
does not add them.

### `sq gdoc-comment`

Adds real text-anchored Google Doc comments through the Docs API using `gws`.
The writer enforces active-quest scope, `allow_send` or an exact claimed approval, dispatch
idempotency, serialized writes, Docs API verification, and quest timeline logging. Every write
requires an idempotency key. One
exact-case anchor is accepted per idempotency key, avoiding partial multi-comment writes. The `gws` CLI
must be installed and authenticated with Docs and Drive access as an author with comment access.
The writer uses a document revision guard when available. Comments are limited to 2048 UTF-8 bytes.
The capability is enabled by default and
can be disabled workspace-wide with
`SIDEQUESTOR_GDOC_COMMENTS_ENABLED=0`. See
`.yaas/engine/current/skills/yaas-gdoc-anchored-comments/SKILL.md`.

---

## Setup (first time or new colleague)

```bash
uv tool install sidequestor
uv tool update-shell
# Open a new terminal if sq is not yet on PATH.
mkdir -p "$HOME/sidequestor"
cd "$HOME/sidequestor"
sq init .
sq setup --manifest > slack-app-manifest.yaml
# Create/install your Slack app from the manifest, then configure this exact folder.
sq --workspace . setup
sq --workspace . doctor
```

For another workspace, replace the folder above. Always use `--workspace` for a
new workspace or a repair aimed at a particular folder; changing directory alone
does not override an exported workspace or saved default. `sq init` also prints
the exact next setup command. Ordinary `sq start`, `sq stop`, and `sq setup` use
explicit selection, then environment, then saved default, then current directory.
Never combine `--workspace` and `--instance`. `sq setup --select-workspace` offers
only current, valid registrations and rechecks the selected identity before saving.
Use `sq instances list --all` to inspect stale or missing registrations, then
`sq --workspace /path/to/workspace instances register` to refresh a known folder.
Do not edit the managed engine or launch its legacy setup script to install package jobs.

With local Slack checking enabled, `sq --workspace . setup` walks through Slack OAuth (PKCE flow, no client secret needed), stores the complete rotating user-token bundle
in macOS Keychain at `(service=slack-oauth-token-bundle, account=yaas)`, runs a connectivity check,
and installs the triage, independent heartbeat, and dashboard launchd jobs after verification.
Each user creates their own Slack app at
https://api.slack.com/apps from the manifest printed by `sq setup --manifest`; the manifest and
OAuth flow share `setup/yaas-app-config.json`, so their scopes cannot drift. The list
includes `channels:write` and `channels:write.invites` alongside the private-channel
`groups:write`, `groups:write.invites` and `groups:write.topic` scopes. The public-channel
scopes are not needed for the private onboarding interface; channel creation through
`sq slack-channel` remains private-only. Existing apps must add new scopes, reinstall
and rerun `sq setup` to re-authorize; upgrading the package alone does not grant access.

The deterministic Slack adapter refreshes within five minutes of access-token expiry. It also
refreshes and retries once after a definitive token rejection. `python3 "$SIDEQUESTOR_RUNTIME_ROOT/yaas-triage/surfaces/slack_credentials.py" status`
reports redacted credential health; `refresh-now` performs an immediate manual rotation.

Remove `slack` from `SIDEQUESTOR_CHECKER_CONNECTORS` when no local Slack app is available. The
legacy `SIDEQUESTOR_SLACK_CHECKERS_ENABLED=0` setting is an additional Slack-only kill switch.
Setup and doctor then
treat Slack app fields and the Keychain token as intentionally absent. The tick skips all
`slack_*` checker entries and the global reaction sweep without advancing their watermarks;
schedule and non-Slack checks continue, and paid workers retain their own MCP access.

For the interim paid-sweep pattern, give the quest a recurring `schedule` watch and state in its
`context.md` that the schedule must inspect the quest's dormant `slack_*` entries through Slack
MCP. The schedule watch's watermark is the shared sweep cursor. The worker must block that
schedule acknowledgement if any required Slack read fails, so the window is retried rather than
skipped. This is intentionally quest-scoped; a dispatch never scans other quests' folders.

### Manual launchd control

```bash
sq stop                    # temporarily stop this workspace's Sidequestor jobs
sq start                   # start triage, heartbeat, and dashboard; labels are instance-specific
sq doctor                  # inspect all three package-owned launchd jobs

DRY_RUN=1 VERBOSE=1 sq tick   # one tick, no dispatch

tail -f logs/triage.log
tail -f logs/worker-latest.log
```

The legacy `setup/install-launchd*.sh` scripts install fixed `com.yaas.*` labels and are not
used by the package lifecycle; do not run them for a Sidequestor workspace.

---

## Configurable knobs (in `.env`)

The workspace `.env.example` (materialized from packaged `env.example`) is the
documented settings catalog with full reasoning, not a single
source of all runtime defaults. The dashboard settings view imports numeric/switch
defaults from `tick_state.py` and emoji defaults from `reaction_config.py`, plus
display copies of fallback values from other runtime consumers in `dashboard_settings.py`. Exported
dashboard process values override `.env`; an absent value uses its runtime fallback,
while explicit empty values remain visible as empty. The Python loader uses the
first duplicate assignment; avoid duplicates because a sourced shell can use the last. The gear dialog lists `.env`
entries first and masks credentials. `SIDEQUESTOR_OPEN_IN` selects dashboard launch
buttons independently of `SIDEQUESTOR_AGENT`: `codex` (default), `claude`, `cursor`
(folder only, no prompt), or `terminal`. Onboarding asks the owner to choose early.

### Maintaining configuration defaults

The duplicated defaults are an accepted stabilization decision. Runtime consumers
remain authoritative; `dashboard_settings.FALLBACKS` contains display copies for
settings not already imported from shared definitions. Adding a new template entry
does not automatically add its runtime default to that table.

When adding a variable or changing a fallback, review the runtime reader, dashboard
mirror/shared import, shipped `package_data/env.example`, setup/provisioning values,
and relevant docs together. Check unset, explicit, empty and process-overridden
values, plus aliases where applicable. Add focused runtime and display regression
coverage. Keep credentials redacted and preserve existing user settings. Do not
centralize defaults as incidental cleanup.

The full rationale, checklist and corrected Cursor permission-default example are
recorded in the package repository at
`docs/architecture-decisions/0006-ACCEPTED-CONFIG-DEFAULT-DUPLICATION.md`.

The knobs most likely to come up while debugging:

| Variable | Default | Effect |
|---|---|---|
| `SIDEQUESTOR_CHECKER_CONNECTORS` | `slack,email,github,jira` | Comma-separated external connectors allowed to poll. Add `telegram` and `x` explicitly after authentication. Disabled connector watches and watermarks are preserved. Local schedule/approval checks always run. |
| `SIDEQUESTOR_SLACK_CHECKERS_ENABLED` | 1 | `0` disables all local `slack_*` Python checks and the reaction sweep. Slack watermarks are held; schedules and worker MCP access are unaffected. |
| `SIDEQUESTOR_GDOC_COMMENTS_ENABLED` | 1 | `0` disables the guarded external-write surface for text-anchored Google Doc comments. |
| `SIDEQUESTOR_MAX_SPEND_1H` | 40 | Hourly dollar ceiling. On breach, checks still run but the dispatch is withheld and `gate_budget_exceeded` is logged. This is the first thing to check when nothing is dispatching despite dirty quests. |
| `SIDEQUESTOR_MAX_SPEND_24H` | 250 | Daily dollar ceiling. |
| `SIDEQUESTOR_MAX_DISPATCH_6H` | 250 | Dispatch-count ceiling. The only ceiling that works under the codex/cursor backends, which report no cost. |
| `SIDEQUESTOR_MAX_TARGET_DISPATCH_PER_HOUR` | 25 | Per-target breaker; logs `gate_target_breaker_open`. |
| `SIDEQUESTOR_WORKER_MAX_PARALLEL` | 10 | Concurrent quest workers across quests (1–100). Changes apply next scan. |
| `SIDEQUESTOR_MAX_DISPATCH_FANOUT` | 4 | Max quest launches per tick, excluding reactions. Extra targets are deferred (`gate_dispatch_deferred`) with watermarks untouched. |
| `SIDEQUESTOR_UNACKED_PROMOTE` | 3 | Dispatches a watch may go unacked in the ledger before it starts backing off (5m doubling to a 24h cap). It keeps retrying forever and is never parked; the dashboard shows it as `backing off` with the worker's last error. |
| `SIDEQUESTOR_APPROVAL_LEASE_MIN` | 45 | Minutes a worker approval lease remains claimable before the dashboard can reclaim it. |
| `SIDEQUESTOR_CHECKER_ERROR_PROMOTE` | 6 | Consecutive checker errors before backoff becomes `misconfig`. |
| `SIDEQUESTOR_TRIAGE_INTERVAL` | 20 | Minimum seconds between regular starts. A long tick consumes the interval. Reviews and reactions can wake the loop early. |
| `SIDEQUESTOR_SLACK_READ_SPACING_MS` | 1300 | Milliseconds between starts within each independent thread, channel and search queue. Accepts 0–2000. Shared cooldowns always apply, even with zero spacing. |
| `SIDEQUESTOR_SLACK_{THREAD,CHANNEL,SEARCH}_READ_SPACING_MS` | Inherit Slack | Optional per-queue overrides. DMs, mentions and reactions share search. |
| `SIDEQUESTOR_{GITHUB,JIRA,NOTION,GMAIL,TELEGRAM,X}_READ_SPACING_MS` | 1000, 250, 350, 0, 0, 0 respectively | One gap per service across quest readers. GitHub issues and PRs share a queue. Notion retains its per-credential queue. All spacing settings accept 0–2000 ms. |
| `SIDEQUESTOR_TRIAGE_MAX_PARALLEL` | 1 | Concurrent quest readers. All readers in this workspace share each queue’s pacing and cooldowns. |
| `SIDEQUESTOR_LOG_RETAIN_DAYS` | 14 | Per-dispatch worker logs older than N days are deleted each tick. `0` disables. |
| `SIDEQUESTOR_UPDATE_CHECK` | 1 | Daily PyPI release check by the heartbeat job, cached in `state/update-status.json` and shown in the dashboard header and `sq doctor`. `0` disables. Never upgrades; mention a pending update only when the user asks about Sidequestor itself. |
| `SIDEQUESTOR_RETIRE_DEFAULT_DAYS` | 14 | Default age threshold for retiring stale `slack_thread` watches. Per-quest override via `retire_slack_threads_after_days` in meta.json (`false` or `0` = never). |

Current spend against the ceilings:
`python3 "$SIDEQUESTOR_RUNTIME_ROOT/yaas-triage/dispatch/spend-window.py" state/run-log.ndjson | jq .`

---

## Debugging

| Symptom | Check |
|---|---|
| Quest never fires | `DRY_RUN=1 VERBOSE=1 sq tick` — see per-type checker output |
| Checker returns `0\|` when it should find messages | Run checker directly: `MCP_CALL="$SIDEQUESTOR_RUNTIME_ROOT/yaas-triage/surfaces/mcp-call.sh" python3 "$SIDEQUESTOR_RUNTIME_ROOT/yaas-triage/checkers/slack_thread.py" '<entry_json>'` |
| Email quest misses messages | Watermark too far ahead? Check `watches[].last_checked_ts` in the quest's `watch.json`. Gmail indexes ~60s after delivery; `email.lag=120` gives a 2-min buffer |
| Worker keeps retrying the same error | Check `logs/worker-latest.log` and the watch's checker-health entry. Never delete an existing watch by hand; resolve or archive the quest, or change its objective through the supported quest workflow. |
| Triage lock stuck | Check `logs/triage.lock.holder`. If PID is dead, the OS releases the lock automatically on next tick |
| `LastExitStatus = 512` on launchd | Exit code 2 — a bad `.env` knob (a spend/limit value that isn't numeric) makes the orchestrator refuse to run (`gate_bad_env_knob`). Fix the value in `.env`; run `sq tick` manually to see it. (The old bash orchestrator exited 2 the same way on `.env` syntax errors under `set -eu`.) |
| `LastExitStatus = 36608` on launchd | Exit 143 (SIGTERM). Expected if the worker watchdog killed a runaway dispatch; or if macOS slept mid-run. |

### Notion polling

Opt in with `notion` in `SIDEQUESTOR_CHECKER_CONNECTORS`. `notion_page` takes `page_id`,
`notion_data_source` takes `data_source_id` or single-source `database_id`, and
`notion_comments` takes `block_id` (page/block). The first two include nested block content
and comments; comments-only watches ignore body changes. Database items enroll automatically.
A 100-block page is one watch. `subpage_depth=0` stops at child-page boundaries; positive
values (maximum 100) combine with independent `include_subpage_content` and
`include_subpage_comments` booleans. Child databases/links are not traversed.

The transport `$SIDEQUESTOR_RUNTIME_ROOT/yaas-triage/surfaces/notion-call.py` uses `NOTION_TOKEN`
or Keychain (`NOTION_KEYCHAIN_SERVICE=sidequestor-notion`, `NOTION_KEYCHAIN_ACCOUNT=sidequestor`,
optional `NOTION_KEYCHAIN_PATH`). Legacy `sidequestor-notion-test` remains a fallback if the
default is absent and no service is explicitly configured. Both content/comment capabilities
and explicit parent-page grants apply. Tokens never belong in watch entries or logs.

`state/notion/collector.sqlite3` is a private durable store (directory 0700, database 0600).
It contains fingerprint baselines, resumable BFS work, a pending inbox and a shared 20-second
API cache. Preserve it across restarts/upgrades. `max_requests` (default 8, 1–50),
`scan_seconds` (default 8, 3–30) and `max_entities` (default 10000, 1–100000) bound work.
`max_pages` is retained as a request-budget alias. Visited IDs prevent cycles. Pending changes
are coalesced by resource and bounded at 10000; acknowledge outstanding work before exceeding
that limit. Limits/incomplete server responses hold visibly rather than pretending complete
coverage. Rate limits share a cooldown and honor Retry-After within the workspace.

The dashboard shows scan status, pending tasks, scope limits and last complete scan. Inspect
pending changes without network requests using
`python3 "$SIDEQUESTOR_RUNTIME_ROOT/yaas-triage/surfaces/notion-state.py" '<exact watch JSON>'`.
The cursor is a local delivery token; never use it as a Notion timestamp. Initial baselines
may replay the cursor's minute because Notion rounds timestamps. Snapshot fingerprints catch
same-minute edits. A durable pending prefix may dispatch while other branches remain scanning;
acknowledged cursors clear only that prefix, and a later edit survives an earlier worker ack.

No `.lag` files are needed and no webhooks are used. Idle scans use no LLM tokens, but API
requests and CPU still consume time. Source trash enumeration, resolved/deleted comments,
inaccessible content and intermediate edits remain limitations. Normal production bridges
never write Notion content. Changing scope requires supported watch retirement/recreation.

Notion multi-tick progress returns clean with the same delivery cursor, so ordinary
scanning never increments stalled-watch backoff. Descendant 400/404 reads produce
`coverage_gap` events and partial coverage while other branches continue. Root
failures still require repair. The worker inspector fails when state/scope is missing;
only dashboard reads may explicitly request not_started status.
