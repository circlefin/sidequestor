# Changelog

All notable changes to Sidequestor (YaaS). The package version is declared in `pyproject.toml`.

Versions are dated by the day the snapshot was published.

## 0.4.0 - 2026-12-24

### Dispatch and recovery

- Start eligible quests as their checks finish. Different quests can run together.
  Each quest runs at most once per round and commits its own acknowledged work.
  The default is 10 quest worker slots, with a separate limit of 4 quest launches
  per round. Set `SIDEQUESTOR_WORKER_MAX_PARALLEL=1` for serial dispatch.
- Reserve a separate reaction slot in parallel mode. Check for reactions during
  long scans and dispatches, and recheck selected clean Slack watches while workers finish.
  Approved reviews and dashboard instructions wake triage and can run before slow reads finish.
- Coordinate writes to the same destination through supported Slack and Gmail
  helpers. Check watch versions and worker registration before accepting results.
  Hold uncertain outcomes for reconciliation and release failed pre-launch claims.
- Show active, queued and held quests, check progress, hold reasons and recovery
  instructions on the dashboard. Rotate active quest names in a fixed-height banner.
  Refresh every second by default, configurable with `SIDEQUESTOR_DASHBOARD_REFRESH_SECONDS`.

### Polling and configuration

- Start regular triage rounds at least 20 seconds apart by default. Time spent
  running a round now counts toward `SIDEQUESTOR_TRIAGE_INTERVAL`.
- Coordinate Slack thread, channel and search reads independently within a workspace.
  Each queue defaults to 1,300 ms between starts and honors shared retry deadlines.
  Throttled reads retain their checkpoints. `SIDEQUESTOR_SLACK_RATE_COORDINATION`
  no longer disables coordination. Configure spacing per queue or service.
- Prioritize waiting reaction searches and save discoveries after each page.
  Restart interrupted searches from page one and stop safely if processed history
  cannot be read. Report uncertain outcomes when dispatch records are missing.
- Share pacing across GitHub issue and PR reads (1,000 ms). Jira defaults to
  250 ms, Notion to 350 ms, and Gmail, Telegram and X to zero additional delay.
  Enable `SIDEQUESTOR_POLL_METRICS=1` for aggregate timing and read outcomes.
- Respect late health diagnoses during dispatch and report held checkpoints.
  Telegram worker guidance now queries from the last check through the current time.

### Reviews and Slack sends

- A dispatched worker can use `sq approval retire <id> "<reason>"` to cancel
  its own obsolete, untouched pending draft. History records who cancelled it
  and why. Undo protects the restored draft from repeated retirement.
- Slack replies and file uploads no longer re-read the thread or require review
  based on age. `SIDEQUESTOR_STALE_REPLY_HOURS` has no effect. Send permissions,
  approval checks and forced drafts still apply.
- New quest guidance inherits the workspace thread retirement setting unless
  the operator requests an override.

## 0.3.1 - 2026-12-18

- Update reply guidance to ask follow-up questions only when a decision depends on the
  answer. Wait for a colleague after a handoff and flag requests for a human privately
  to the operator.
- Install Telethon by default. Existing `sidequestor[telegram]` installs remain compatible.
  Telegram watches still require authorization and explicit opt-in. Worker instructions
  now use Sidequestor’s Python and the watch’s last check time for Telegram queries.
- Respect the configured service PATH when choosing Claude, Codex or Cursor. Startup
  checks, health checks and workers now search configured directories before falling
  back to `~/.local/bin` and `/opt/homebrew/bin`.

## 0.3.0 - 2026-12-04

- Show what each review is about at a glance: `approval write` accepts an optional one-line
  `summary` (trimmed, at most 120 characters), and the dashboard previews it, or the first
  useful sentence of the context or cleaned-up draft, after the destination, with the risk
  reason as a badge, the newest pending item plus "+N more" per quest, and local times with
  the timezone name.
- Add **Dream now** to the quest page. It queues one instruction for the quest to run the new
  packaged `yaas-quest-dream` skill: re-read the quest, add missing watches, supersede stale
  drafts, queue missing follow-ups and watch removals for review, refresh `context.md`, and log
  a `dream_completed` event that the Agent Trail shows with its list of changes. A dream never
  sends. `POST /api/quest/<id>/dream` refuses a second dream while one is open, and
  `enqueue-instruction` accepts an optional `instruction_kind` for that check. Recurring
  dreams are an ordinary `schedule` watch the owner adds; see the README.
- Choose the agent, model and effort per quest. An optional `worker: {agent, model, effort}`
  in a quest's `meta.json` overrides the global `.env` worker field by field, set with
  `sq quest set-worker` or the dashboard's worker chip and Quest settings. Quests without it
  dispatch exactly as before. If the chosen agent is not installed or signed in, the quest
  runs on the global agent with a `worker_fallback` timeline event and a dashboard warning.
  Dispatch logs and token rows now name the agent and model that actually ran, and the
  settings page shows setup's Claude model default (`claude-opus-5-5`).
- Make `install.sh` the generic macOS installer: `--workspace`, `--agent codex|claude|cursor`
  (installs a missing CLI and checks its sign-in, printing the login command instead of
  signing in), `--slack-app FILE` for the Slack app's identifiers, `--upgrade`, and setup
  flags after `--`. Every `sq setup` question now has a flag, plus `--accept-defaults`, so a
  desktop agent can run setup with only the browser sign-ins left. The Circle template
  passes its Slack app as a `--slack-app` file; the legacy variables still work.
- Offer the dashboard as a Mac app during `sq setup`, and add `sq dashboard app
  [install|uninstall]`. The app opens the workspace's current dashboard URL in a Chrome app
  window, and uses the workspace theme logo, or the Sidequestor mark, as its icon. A missing
  Chrome or a failed build never stops setup. `--mac-app`/`--no-mac-app` answer the
  offer; `--accept-defaults` skips it.
- Rebuild the dashboard Mac app's icon from the heartbeat when the theme logo changes. It
  only touches an app the workspace already installed, runs in the background, and settles
  on a logo that cannot be converted instead of retrying every cycle.
- Check each quest's Slack watches stalest watermark first. A Slack rate limit stops the
  rest of a quest's Slack calls for that tick, and with a fixed array order the same tail
  watches were starved every tick (one 35-watch quest left a channel unchecked for over two
  hours). Each watch now reaches the front within a few ticks; ties keep array order.
- Give every quest one view-only **artifact** in a new Artifact tab beside Context. The
  quest replay moves out of its dialog and becomes the default artifact: new quests link
  `artifact` to the engine's copy, and quests without one show it too. The new
  `yaas-quest-artifact` skill and the `sq artifact status|check|apply|revert|reset` commands
  build a custom HTML/JS view in `artifact.next/`, check it, and swap it in, keeping one
  previous version. Artifacts run in a sandboxed, opaque-origin frame that cannot fetch
  or use the dashboard cookie. It can still open links, so it can leak what it was
  allowed to read when the user follows one: treat a custom artifact like worker code. They read only the scopes their `artifact.json` declares
  (`quest`, `visualization`, `data`) through a read-only `postMessage` bridge, and their
  files are served under a per-quest token with a sandboxing security policy.
- Keep the dashboard rendering after a non-Claude dispatch. Codex and Cursor token rows wrote
  `targets` as a bare string and no exit code, so run history threw on `.join` (stopping the rest
  of each render) and showed every such run as failed. Rows now carry a list and the exit code;
  the dashboard reads older string rows and treats a missing exit code as unknown.
- Let workers and the review queue retire watches. `sq watch retire` used to refuse whenever a
  triage tick held the lock, which is always the case inside a dispatch, so a dream's approved
  watch removal could never be carried out. During a tick the helper now checks the watch and
  queues the retirement in the quest's `watch-retire-queue.json`; the next tick applies it under
  its lock before checking any watch, and keeps a request it could not apply yet. The
  dispatch skill now tells the worker how to carry out an approved `watch_retire` item.
- Tidy the quest page: review cards keep the risk badge and status on one line, and **Dream
  now** sits in the header's lower-right corner, level with the tabs, with a styled tooltip that
  also shows in the Mac app, where native tooltips do not.
- Refuse dashboard POSTs whose `Origin` is not the dashboard itself. Another `localhost` port
  counts as the same site, so the session cookie alone did not stop a page served there
  from approving a review or queuing a dream.
- `sq setup` reports a launchd start failure, such as an occupied dashboard port, as a
  message instead of a Python traceback.
- Treat a non-finite Slack watermark (`nan`, `inf`) as unreadable when ordering a quest's
  Slack watches stalest first.

## 0.2.13.dev0 - 2026-11-24

- Let a revised review draft retire the drafts it replaces: `approval write` accepts
  `supersedes`, which cancels the quest's older drafts that still await review in the same
  locked write and links them to the new one. Approved items are never retired, Inbox drafts
  are scoped by source, and a retry after a crash returns the existing replacement. A
  superseded Slack draft no longer blocks its revision in the same thread.

## 0.2.12 - 2026-11-11

- Add user-creatable Slack text-search watches with bounded, watermark-safe polling,
  backfill support, and search-scope and privacy guidance.

## 0.2.11 - 2026-11-10

- Create a setup manual review for unresolved quest requirements, rather than leaving
  creation stalled. Reuse setup reviews on retry and repair missing approval watches.
- Distinguish Open Source beside prior context from Open destination in review cards;
  preserve source links and provide channel-level Slack destination links when configured.
- File inbox/adopt reactions under the owning quest before handling a warranted immediate
  reply in the same dispatch, retaining review, retry and uncertain-delivery safeguards.
- Enable Claude's ToolSearch built-in so MCP definitions can load on demand when supported
  by the Claude version and endpoint. All inherited MCP configurations remain available.
  Codex/Cursor launchers and procedure files are unchanged.

## 0.2.11.dev1 - 2026-11-10

- Allow Claude's ToolSearch built-in in worker dispatches so MCP tools can load on
  demand when supported by the Claude version and endpoint. All inherited MCP
  configurations remain available; procedure files and other backend launchers are unchanged.

## 0.2.11.dev0 - 2026-11-10

- The inbox/adopt reaction now files the thread under its owning quest, then handles a
  warranted immediate reply in the same dispatch, with retry and delivery safeguards.

- Finish quest setup with a manual review when identifiers or requirements are unresolved,
  using the approval watch to await answers without leaving the quest initialising.
- Separate review destinations from prior context, with Open destination and Open Source
  links, preserve source permalinks, and link channel-level Slack destinations.

## 0.2.10 - 2026-11-08

- Bookmark recurring and one-shot schedules at the time actually evaluated by
  the checker, preventing a slot from running twice when checking crosses its
  scheduled minute. Preserve acknowledgement, missed-slot collapse and retry rules.
- Verify Slack access for a schedule-triggered worker whose read reported an
  access/transport failure without verified success. Preserve the supported helper
  fallback. Unavailable access holds the watermark with existing bounded backoff
  and health reporting.
  Unused native Slack connections do not block unrelated schedules.
- Validate Slack send/draft receipts before recording success. Record uncertain
  delivery separately and return exit 3 without follow-up message coordinates;
  inspect Slack before retrying. Preserve confirmed sends, drafts, authorization,
  restricted-channel fallback and explicit rejection handling. Do not automatically
  resend after a lost receipt or ambiguous transport failure.
  Keep unresolved delivery warnings after Slack read access recovers. Preserve
  normal failure handling for credential errors that occur before sending.
- Add optional `source_event_ts` to timeline logging for historical information.
  Keep `ts` as recording time and use validated source time for information display
  and replay. Preserve legacy records, action chronology and dispatch associations;
  no historical-log migration is performed. Preserve source chronology in the
  selected-quest trail with the optional replay enabled or disabled.
- Show disabled stored watches as inactive and explain when reaction automation
  is off. These dashboard projections do not change polling, watermarks, credentials
  or persisted health state. Clarify that approval does not establish Slack access.
- Give onboarding instructions for setup-review links using the existing Codex and
  Claude desktop routes, with manual fallback and owner-approved configuration.

## 0.2.9.dev0 - 2026-11-08

Local development snapshot of the fixes released in 0.2.10. This local build was
not published to PyPI.

## 0.2.9 - 2026-11-01

- Disable the shared Slack MCP read cooldown introduced in 0.2.8: one rate-limited
  read no longer pauses reads across other quests or later polling ticks. Ignore
  saved shared deadlines without deleting them, and stop showing those deadlines
  as an active pause in the dashboard.
- Include stderr and stdout diagnostics when `slack_read_thread` fails, including
  exit-code-2 errors previously reduced to the exit code. Prioritize stderr and
  retain diagnostic tails within the existing 300-character checker reason limit
  so the final traceback exception remains visible.
- Keep unknown command failures classified as errors without guessing whether
  Slack, the MCP adapter or a local helper caused them. Preserve auth, transient,
  legacy rate-limit and watermark behavior, HTTP-200-wrapped MCP error handling,
  and the rule that HTTP 429 does not refresh credentials. Slack sends and non-Slack
  work retain their existing behavior.

## 0.2.8 - 2026-10-31

- Add workspace-owned dashboard themes using `theme/custom.css`, local assets and
  optional `branding.json` for a custom logo and GIF/static-image activity train.
  Empty or delete `theme/` and refresh to restore defaults; upgrades preserve it.
  Bundle the `yaas-dashboard-theme` skill and offer optional styling in onboarding.
- Refine dashboard review controls with Execute and Close issue labels, desktop app
  naming, a single-row launch toolbar and discreet update indicators. Ask for the
  preferred dashboard app during setup independently of the worker backend.
- Add an explicit per-quest Draft only / Send allowed control with confirmation,
  compare-and-set protection, triage locking and an atomic audit record. Existing
  approvals and channel exceptions retain their normal behavior.
- Add technical-review troubleshooting links to the selected Codex or Claude app
  using existing local logs and a contextual prompt, without extra context files
  or a separate resolution-check workflow.
- Add an optional, read-only animated quest replay with Watches and Resources,
  category colours/icons, Story/Calendar time, zoom/pan, details, resource links
  and a private presentation mode. Include retained timeline archives, historical
  watch snapshots, dispatch selections and receipts, with bounded grouping and
  coverage details. Recognize all registered watch categories and identifiers for
  email, Slack, Notion, Telegram, X, GitHub, Jira and Google resources where recorded.
- Honor Slack MCP read `Retry-After` deadlines with a shared per-workspace cooldown.
  Recognize rate-limit tool errors wrapped in HTTP 200 responses as well as HTTP
  429. Preserve watermarks and pending work until the next eligible poll; leave sends
  and non-Slack work unaffected. Show temporary read delays under Watching.
- Let Claude workers inherit their configured MCP servers while also loading the
  bundled worker configuration, by removing `--strict-mcp-config`.

Known replay limitations: missing historical identities or monitoring intervals are
shown as unknown, and bounded evidence may omit older activity. A Watch glow can
represent a firing, dispatch selection or receipt; simultaneous glows alone do not
prove causality. The replay does not reconstruct tool calls absent from quest logs.

## 0.2.7 - 2026-10-31

- Offer Claude's existing Slack app in interactive setup when both app identifier
  answers are left blank. Request its reduced 29-scope set; retain the full
  36-scope flow for custom apps and preserve configured identifiers. Recommend a
  workspace-owned app for full functionality, and explain Claude's core-feature
  alternative, workspace approval, and provider-controlled permissions.
- Start fresh Slack OAuth on each interactive setup with Slack checking enabled.
  Bind the callback listener before opening the browser, report port conflicts,
  clean up listeners on cancellation, and serve UTF-8 callback pages. Replace
  credentials only after successful authorization; stop setup if OAuth fails.
- Improve setup readability with numbered sections, spacing, indentation, wrapped
  guidance, copyable commands, and terminal-aware bold headings and prompts.
- Use user-owned `AGENTS.md` instructions for all agents, including Claude, in
  setup guidance, managed skills, onboarding, and dispatch/terminal prompts.
  Preserve existing instruction files and legacy migration backups.
  Claude users should copy relevant Sidequestor instructions from `CLAUDE.md`
  into `AGENTS.md`; setup does not migrate their contents.
- Reject invalid schedule `next_fire_ts` values in both watch-creation helpers
  before writing state. Require finite positive Unix seconds as a number or
  numeric string, retain fractional-second and recurring-schedule support, and
  clarify the format in onboarding and watch-creation documentation. Existing
  watches, polling, token storage, and refresh logic remain unchanged.

## 0.2.7.dev4 - 2026-10-31

- Validate supplied schedule `next_fire_ts` values in both `sq watch` and
  `sq new-quest` before writing state. Require finite positive Unix seconds as a
  number or numeric string, retaining fractional-second support. Reject ISO dates,
  booleans, and non-finite values. Clarify the format in onboarding and creation
  instructions; existing watches and the schedule checker are unchanged.

- Recommend a workspace-owned Sidequestor Slack app for full functionality and
  explain Claude's app as an alternative for core checking, messages and reactions.
  Improve setup spacing and indentation, and use terminal-aware bold headings
  and prompts while preserving plain redirected output.

- Use `AGENTS.md` for every agent's workspace instructions, including Claude.
  Update setup guidance, managed instructions, onboarding, and dispatch/terminal
  prompts. Preserve existing user-owned files and legacy migration backups.

## 0.2.7.dev3 - 2026-10-31

Development release for testing Claude Slack app authorization.

- Let Claude users choose the existing Claude Slack app by leaving both App ID
  and Client ID answers blank in interactive `sq setup`. Keep both prompts visible,
  reject partially entered identities, and preserve existing configured values.
  Non-interactive setup and direct OAuth-script runs still require configured IDs.
- Request 29 user scopes for Claude's Slack client, excluding the seven scopes
  rejected in testing. Keep the full 36-scope manifest and OAuth request for custom
  apps. Preserve Slack checkers, reaction watches/lifecycle, messaging, files, and
  channel helpers; direct profile/status operations retain scope errors with a
  clearer explanation that this feature is optional.
- Guide users through Slack setup without editing `.env`: show app choices and
  custom-app creation instructions, prompt for workspace name/domain with examples,
  and save their answers. Document workspace approval and provider-controlled app
  configuration limitations.
- Always start fresh Slack OAuth during interactive setup when Slack checking is
  enabled, including when a previous token works. Stop before worker checks and
  job installation if OAuth fails. Keep non-interactive setup free of browser OAuth.
- Group setup into numbered sections with wrapped descriptions, indented prompts,
  and copyable commands on separate lines. Simplify the Slack OAuth banner.
- Confirm the Slack OAuth callback listener has bound its port before opening the
  browser. Abort immediately on a port conflict and stop the listener on setup
  cancellation or browser-launch failure, preventing overlapping setup attempts.
  Serve callback pages as UTF-8 and avoid claiming the token was saved before exchange.
- Leave token storage, refresh logic, and polling behavior unchanged.

## 0.2.6 - 2026-10-30

- Default uv upgrades to the system certificate trust store, including when run
  from the dashboard, while preserving explicit uv trust settings and custom CA
  configuration. Support both current and older uv releases.

## 0.2.5 - 2026-10-29

- Exclude approvals for completed or archived quests from the dashboard's live
  review and queued-action lists, fixing invisible items counted as needing a
  decision. Retain the original approval records, keep approvals visible when a
  quest's location is unknown, and prefer an active copy when a quest is restored.

## 0.2.4 - 2026-10-29

- Reject explicitly empty workspace/instance selectors, including a positional
  stop ID, instead of falling back to the saved default or matching a blank name.
  Invalid selectors also fail when combined with `--help`.
  Add a 3,000-case three-instance targeting matrix and lifecycle
  isolation tests covering job labels, plists, saved ports, aliases, stale IDs,
  ambiguous names, and invalid/conflicting selectors without real launchd actions.
- Shell-quote workspace-specific recovery commands and keep setup/start repair
  hints targeted to the affected folder. Allow the default picker to select a
  workspace with duplicate valid registry rows and skip malformed paths. Suppress
  shared-workspace refresh guidance after a no-op upgrade when job definitions are
  already current; still report stale plists left by an earlier install.
  Capture the dashboard's package build identity at startup so a first poll after
  an in-place upgrade cannot label old server code as the new build.
- Reject conflicting workspace/instance selectors before any command action. Filter
  stale and missing registrations out of the default-workspace picker and recheck
  the selected identity before saving. Have `sq init` print an explicitly targeted,
  shell-quoted setup command; update installation/setup recipes, CLI help, the
  shipped environment example, dashboard repair instructions, and ops/onboarding guidance to prevent setup from
  silently configuring an existing default instead of the newly initialized folder.
- Prefer the running package's build identity over inherited launchd version,
  commit, and branch labels in the dashboard and its update comparison. Retain
  environment-based identity only when the package build helper is unavailable.
- Report other running workspaces sharing an installation after package-only
  upgrades as well as workspace upgrades. Ignore stale/duplicate registrations and
  use the upgraded installation's exact Python in refresh instructions so an older
  workspace-local `sq` cannot intercept them. Other workspaces are not stopped
  automatically.
- Reject stale instance IDs before lifecycle actions when the registered folder now
  belongs to a different identity. List mismatched registrations as `STALE` with
  `sq instances list --all`, instead of counting them as running instances.
  Re-registering or rekeying a workspace removes old registrations for that same
  resolved folder and preserves its default-workspace selection.

## 0.2.3 - 2026-10-29

This release also includes the changes listed under the local 0.2.2 snapshot below;
0.2.2 was not published to PyPI.

- Use the operating system's certificate trust for update checks and Jira, Notion,
  and X HTTPS calls through `truststore`, including trusted corporate certificates.
  Keep TLS verification enabled without recording a certificate-bundle path in
  workspace settings. Slack and Telegram transports are unchanged.
- Fix false Claude Slack reconnection warnings by checking the supported Slack
  helper rather than treating an unrelated MCP connection failure as conclusive.
  Refresh worker readiness during normal triage, recover after verified successful
  access, and require actual helper read evidence before clearing Slack blocks.
- Add a configurable dashboard launch app, independent of the worker harness:
  `SIDEQUESTOR_OPEN_IN` supports Codex (default), Claude Desktop, Cursor, or Terminal.
  Workspace, quest, New Quest, and configuration-edit buttons follow the selection.
  Codex and Claude prepare short editable prompts; Cursor opens the folder.
  Terminal retains the existing quest sessions. Refine launch-button styling and sizing.
- Add a searchable, read-only dashboard configuration dialog showing `.env` entries
  first, then documented defaults, with process overrides identified. Mask credentials
  and unknown custom values before sending them to the browser; do not cache the
  settings response. Document the accepted duplication of runtime/display defaults
  and the maintenance checklist for adding settings.
- Ask for the dashboard app preference early in onboarding, separately from the
  background worker choice. Offer optional personalized Slack reaction practice
  based on the owner's work, with resumable progress and duplicate-send protection.
- Use `hourglass_flowing_sand` for reaction work in progress and `clock3` for work
  retained for retry or input. Preserve configured markers and resolve default
  collisions without replaying completed work.
- Allow the Google Doc anchored-comment capability preflight to read shared-drive
  files by sending `supportsAllDrives=true`; comment approval and write guards are
  unchanged.
- Fix `sq ask` and `sq create` parsing of agent flags mixed with prompt words on
  Python 3.11, retaining literal arguments after `--` and invalid-flag checks.
- Show Cursor's actual `default` permission fallback in the dashboard, separately
  from setup's explicit `bypassPermissions` value.
- Use generic Slack labels in the shared bootstrap installer while preserving the
  private Circle wrapper's optional preconfiguration and publication exclusions.
- Apply the configured permission mode to Cursor workers. Setup defaults Cursor to
  `bypassPermissions`; `default` leaves command approval and sandbox behavior to the
  user's Cursor CLI configuration. Cursor workers now always pass `--trust`, fixing
  headless runs that exited on Cursor's workspace trust prompt.

## 0.2.2 - 2026-10-29

- Make `sq start`, `sq stop`, `sq dashboard`, and `sq status` use a saved default
  workspace from any terminal directory. Adopt a sole registered workspace on first
  use; require an explicit choice when several exist. Keep existing dashboard ports,
  default new workspaces to 8877, and report port conflicts without silently moving
  to 8878 or 8879. `sq dashboard` opens the running dashboard in a browser.
- Extend `sq setup` to check the selected Claude Code or Codex login and model, guide
  CLI updates, and verify Slack access. Claude users can reconnect its separate
  worker Slack MCP in the setup flow. Confirmed credential failures pause affected
  dispatches without adding no-progress backoff; startup only advises about newer
  worker CLI releases.
- Let onboarding skip optional private-channel creation when the current Sidequestor
  Slack grant lacks `groups:write`, continuing in the existing DM or terminal.
- Add a `magic_wand` reaction that expands the owner's Slack message in place
  and runs its requested work with the existing reaction lifecycle. Make the reaction
  triggers configurable while keeping their roles and completion markers separate.
- Make runtime failure reviews name the affected worker or checker and give a direct
  recovery step. Retire generic failure reviews when a known setup block is detected.
- Add a macOS source bootstrap script and a separate Circle installer template that
  inserts non-secret Slack app identifiers without requiring a pasted `.env` heredoc.
  Existing workspace settings are preserved.

## 0.2.1 - 2026-10-27

- Add `sq credentials set-token jira|notion` to store a Jira or Notion token at a
  hidden terminal prompt. It updates the Keychain item the checkers already read
  (Jira `jira-api-token`/`yaas`; Notion honours `NOTION_KEYCHAIN_*` and the
  `sidequestor-notion-test` fallback), never takes tokens as arguments and leaves the
  existing token unchanged on cancel or Keychain failure (#16).
- Report a reaction sweep whose Slack adapter hits the 30-second deadline as
  `REACTIONS_TRANSIENT_ERROR` (exit 4) instead of crashing with a traceback; pending
  reactions are retried on the next sweep (#18).
- No `.env` setting names, Keychain records or workspace migrations change; existing
  setups need no action.

## 0.2.0 - 2026-10-26

- Include `channels:write` and `channels:write.invites` in the shared Slack manifest
  and OAuth scope list. Clarify their purpose and existing-app reauthorization steps;
  onboarding channel creation remains private-only.

- Offer an owner-approved private Slack interface during onboarding, with a separate
  ongoing interface quest that remains available after onboarding ends. Support a
  protected Slack channel hand-off, explicit DM recovery (`--slack-dm`), and
  plain-language harness control.
- Add resumable Slack/terminal guided onboarding with one quest per workspace,
  protected channel preferences, daily check-ins and setup integration.
- Support explicit per-conversation Slack text permissions while retaining draft-only
  defaults for other sends; show scoped permissions in quest views.
- Default new setups to Claude Opus 5.5 or Codex GPT-6.1 Sol at high effort,
  preserving existing configured models.
- Add opt-in Notion page, data-source and recursive comment watches with a read-only
  API bridge, scoped Keychain/environment credentials, automatic block/database-item
  enrollment, archive queries and dashboard coverage.
- Bound Notion polling with resumable traversal, configurable subpage depth, private
  workspace state/shared cache and acknowledgement-safe local delivery cursors.
  Idle scanning uses no LLM tokens and requires no webhooks.

## 0.1.56 - 2026-10-26

### Added
- `sq slack-channel` creates private Slack channels, invites members, and sets topics
  and descriptions using the rotating Slack user token. Quest actions require send
  permission or an exact claimed approval and write their result to the timeline.
- OAuth setup and the generated manifest request private-channel creation, invitation,
  and topic scopes. Existing installations must reinstall the app and rerun `sq setup`.
- Packaged Slack channel instructions explain authorization, separate operations, and
  how to reconcile uncertain write outcomes before retrying.

## 0.1.55 - 2026-10-23

### Added
- `sq pause` and `sq resume` are immediate aliases for the existing stop/start lifecycle,
  preserving workspace selection and error handling without adding scheduled resumption.
- The empty Briefings archive explains how to create briefs and offers editable morning
  and one-off briefing quest examples through the existing creation dialog.

### Fixed
- Independent upgrade jobs return startup failures to review, stop installer
  descendants on interruption, and prevent reclaim while an upgrade can still run.
- Maintainer email approval guards cover resolved reply audiences and plus aliases;
  unsent drafts remain ungated.
- Markdown link labels and URL query strings escape exactly once, including
  apostrophes, ampersands, and quotes in Briefings; URL validation remains enforced.
- Long-running services let each tick/request reload workspace `.env` rather than
  freezing its values into inherited environment variables. Explicit exports still win.
- Watch creation rejects disabled connectors unless `--allow-dormant` is requested;
  dispatches include active connector settings and respect local feed routing.
- Retired and disabled watches no longer produce stale checker-health warnings;
  retirement and housekeeping clear their checker backoff records.
- Reaction pickup queues its processing emoji before harness launch. Durable status
  delivery retries Slack failures independently of completed actions; blocked work
  receives a blocked marker and exhausted retries create an Inbox review.
- Review context, concerns, and action previews render bare URLs as safe clickable links.
  Issue-number references also link when the review supplies an explicit repository;
  inline code and unscoped issue references remain plain text.

## 0.1.54 - 2026-10-22

### Added
- Inbox upgrade reviews can be approved for execution by an independent macOS launchd job,
  which waits for triage, runs the upgrade lifecycle, and records a verified result or returns
  failures to review. Separate terminal instructions remain a fallback.
- Suspected package defects produce review-gated, sanitized bug-report emails to the
  maintainer rather than instructions to modify installed package files or watch state.
  Diagnosis prompts and report validation use the actual running package version.
- Gmail sends to the maintainer, including reply/CC audiences and aliases, require an
  exact claimed approval even in send-enabled quests; replies resolve their audience first.

### Fixed
- Slack thread watches can skip workflow-generated parents with a blank author while
  preserving timestamp coverage and strict author validation for replies and included parents.
- The dashboard update check now reports completion, available/current releases, rate limiting,
  and network failure instead of only acknowledging that a background check was launched.

## 0.1.53 - 2026-10-22

### Added
- Runtime health failures trigger scoped, read-only agent diagnosis and a repair proposal
  for manual review. Shared failures use Inbox; quest-specific failures use their quest.
  Missing harnesses and invalid startup configuration create reviews without an agent.
  Proposals distinguish headless repairs, interactive steps, and further investigation.
- New stable releases create dismissible Inbox upgrade notices, using the existing daily
  PyPI cache. The dashboard build control can request an immediate update check.

### Fixed
- Inbox is restored after deletion, retirement, or archiving, preserving surviving history
  and rearming outstanding review watches. Reaction actions and outcomes now appear there.
- Resolved health notices close only after observed recovery. Persistent issue identities
  prevent repeated proposals and preserve dismissal after review-ledger cleanup.
- Invalid runtime settings no longer prevent the dashboard from displaying repair reviews.

## 0.1.52 - 2026-10-22

### Added
- The heartbeat job checks PyPI once a day for a newer release. The dashboard header and
  `sq doctor` show it, with one desktop notification per version. Nothing upgrades on its
  own; `SIDEQUESTOR_UPDATE_CHECK=0` turns the check off.

### Fixed
- A watch that was retired or replaced, or whose quest was closed, no longer stays on the
  dashboard as "backing off" forever. Each tick removes no-progress counters for watches
  that no longer exist, including ones left by earlier versions, and the dashboard ignores
  them in the meantime.
- A quest's "unreadable manifest" retry record clears once a later dispatch writes a
  readable manifest.

## 0.1.51 - 2026-10-17

### Fixed
- Review requests for Google Docs, GitHub, and file edits no longer disappear when a
  different target or message is already pending in the same quest.

## 0.1.50 - 2026-10-16

### Changed
- `sq setup` states the risk when it applies the `bypassPermissions` default.

### Fixed
- Gmail `--send` (`gmail-reply.py`, `send_fresh.py`) requires an active quest matching the
  dispatch target and `allow_send: true` or a claimed approval pinning recipients,
  attachment hashes, and body. `--approval-spec` prints the approval to request.
- Gmail reply approvals retain distinct requests for distinct messages, show the complete
  resolved To/Cc audience, and verify that audience again before sending.
- Recipient review matches `gws` parsing for repeated or malformed address headers and
  pins the reviewed default sending alias. Ambiguous recipients fail closed.
- Jira watches write the JQL bound in the user's Jira time zone, avoiding skipped changes
  for users west of UTC.
- A stale Slack reply that cannot be queued for review fails instead of reporting `held`.
- Gmail bodies, subjects, and recipients beginning with `-` reach `gws` intact.
- Review cards show the file for Slack uploads and the message, full audience, and
  attachments for Gmail replies.
- `enqueue-instruction` refuses inside a dispatch, preventing a worker from queuing an
  operator instruction.

## 0.1.49 - 2026-10-15

### Changed
- Fresh `sq setup` workspaces default Codex and Claude worker permissions to
  `bypassPermissions`. Existing nonempty permission settings are preserved.
- `sq setup` reports Codex and Claude Code CLI availability on the background-job PATH,
  offers npm installation for missing CLIs, and verifies a selected CLI before starting
  jobs. Cursor selection also checks for `cursor-agent`. CLI authentication remains separate.

## 0.1.48 - 2026-10-15

### Changed
- Quest creation and maintenance instructions require explicit Markdown headings for distinct
  topics, bold labels for short attributes, and flat lists for fields, rules, and steps.
  This improves dashboard context readability as quests are created or updated; existing
  context files are not automatically reformatted.

## 0.1.47 - 2026-10-15

### Changed
- Manual review opens with a formatted preview and displays the review context. Use **Edit**
  to change the source or **View source** for read-only items, then **Preview** to return.
  Unsaved text, editing mode, cursor position, and scroll survive dashboard polling.
- Workers use basic Markdown for longer review explanations and action plans while preserving
  the destination's syntax in outbound drafts. Sending still uses the source text; the preview
  is approximate. Code-fenced proposals appear as literal source to preserve indentation.

## 0.1.46 - 2026-10-12

### Added
- **Open in terminal** in the quest footer opens a Terminal window attached to a persistent
  session for that quest; opening it again joins the same session. The session starts in the
  quest folder with a summary and the `ask`, `ctx`, `trail`, `queue` and `help` helpers, also
  available as `sq ask|ctx|trail|queue|terminal QUEST_ID`. It uses tmux when installed,
  otherwise macOS's `screen`. The session is an ordinary shell: focused on the quest, not
  restricted to it. `queue` needs a typed confirmation at an interactive terminal.
- **Create interactively in Terminal instead** in the Create a quest dialog now opens a
  workspace session whose `create` helper (also `sq create`) starts your agent on the
  quest-creation skill, replacing the prompt to copy.

### Changed
- The quest composer now reads "Queue a precise instruction for this quest…".

## 0.1.45 - 2026-10-09

### Fixed
- Slack DM watches count only messages from the watched conversation, not group DMs or other
  conversations returned by Slack search. Those other hits still count toward search coverage,
  so the watch can advance its watermark without dispatching the wrong conversation.

## 0.1.44 - 2026-10-09

### Fixed
- `sq upgrade` works outside an initialized workspace as a package-only upgrade. It explicitly
  says that resource sync, validation, and job restart were skipped; upgrading from a workspace
  retains those steps.
- Pip-managed upgrades bypass pip's cached package-index response, which could hide a release
  just published to PyPI. The upgrader verifies the installed version afterward and reports a
  no-op explicitly instead of claiming that an unchanged package was upgraded.

## 0.1.43 - 2026-10-08

### Fixed
- `sq gdoc-comment` accepts comment-only access. Google does not return a document revision ID
  to commenters, so the writer omits the optional revision guard for them while still checking
  `canComment`, the saved state, and the exact quoted anchor.
- Manual review identifies the destination and labels proposed agent actions separately from
  messages. Recent action failures appear above earlier review concerns with distinct styling
  and timestamps.

## 0.1.42 - 2026-10-08

### Changed
- `sq gdoc-comment` writes text-anchored comments through the Google Docs API using `gws`.
  Authenticate `gws` with Docs and Drive access as an author with edit access. Writes require
  the document revision to prevent concurrent edits from shifting the selected anchor, and
  succeed only when the API confirms the saved comment and exact quoted text. Quest approval,
  idempotency, serialization, and timeline logging remain enforced.
- Removed the Playwright dependency and dedicated Chrome launcher and driver. The
  `SIDEQUESTOR_GDOC_CDP_URL` and `SIDEQUESTOR_GDOC_CHROME_PROFILE` settings are obsolete.

### Fixed
- Anchor matching checks all document tabs, including nested tabs, tables, headers, footers,
  and footnotes, and uses UTF-16 indexes with tab and segment IDs. Ambiguous matches fail
  before reserving an idempotency key.
- Missing document revision IDs fail preflight without consuming the idempotency key.
  Comment-only access is refused because it cannot provide the required revision guard.
- Comments exceeding the API's 2048-byte UTF-8 limit fail validation before any network call
  or idempotency reservation.
- Completed comment writes can replay their stored result and finish timeline logging even
  when `gws` is temporarily unavailable. Indeterminate writes remain held for inspection.

## 0.1.41 - 2026-10-05

### Fixed
- Slack file uploads reconcile `internal_error` and `fatal_error` completion responses,
  which can follow a partial success. An unsettled result exits 3 rather than inviting a
  retry that could duplicate the file and its comment.
- Git upgrades preserve the recorded pipx installation suffix so they upgrade the selected
  environment instead of installing or replacing the unsuffixed tool.

## 0.1.40 - 2026-10-05

### Fixed
- `sq upgrade --installer pip` works again for pip installs that automatic detection cannot
  confirm, such as a virtualenv under a `venvs/` directory or a pyenv, conda, or `--user`
  interpreter. Since 0.1.37 these were refused even though the earlier pip-only upgrader handled
  them. The override is still refused when a uv or pipx receipt or tool directory claims the
  environment, or when pip is not installed in it. Affected installs on 0.1.37 through 0.1.39
  cannot reach this fix through `sq upgrade`; run `python -m pip install --upgrade sidequestor`
  with that installation's interpreter once, then `sq sync-resources` and `sq start`.

## 0.1.39 - 2026-10-02

### Added
- `sq slack-file send` accepts `"interactive": true` for an explicitly requested manual upload
  without a quest. It is refused inside a dispatch, with a `quest_id` or `approval_id`, on a stale
  thread, and in force-draft mode, and it writes no quest timeline entry. Dispatch detection uses
  `SIDEQUESTOR_DISPATCH_TARGET`, so this refusal guards against mistakes rather than acting as a
  security boundary.
- The packaged `yaas-slack-file` skill documents Slack uploads and downloads. Resource sync links it
  into `skills/`, `.agents/skills/`, and `.claude/skills/`.

## 0.1.38 - 2026-10-02

### Added
- `sq slack-file send` posts a local file (such as an image) into a Slack conversation, and
  `sq slack-file fetch` downloads the images and PDFs attached to a message so a worker can open
  them. The Slack MCP can do neither. Uploads go through the same checks as `slack-send.py`:
  dispatch-target matching, `allow_send` or a claimed `remote_request` approval pinned to the
  file's SHA-256 (from `sq slack-file approval-spec`), the stale-thread hold, and timeline logging.
  An upload whose final step may have landed exits 3 instead of being retried. Downloads only send
  the token to Slack-owned HTTPS hosts, stream with a size cap, and never write under `state/`.

### Changed
- The Slack app requests `files:read`, `files:write`, `channels:read`, `groups:read`, `im:read`,
  `im:write`, `mpim:read`, `mpim:write`, `dnd:read`, `emoji:read`, `search:read.users` and the
  `*:write.topic` scopes. Generate the updated manifest with `sq setup --manifest`, add the
  scopes to the existing app, reinstall it, then run `sq setup` to re-authorize.

## 0.1.37 - 2026-10-01

### Changed
- `uv tool install sidequestor` (or `pipx install sidequestor`) is now the recommended install: one
  shared `sq` command works in every terminal without activating a virtualenv. Workspace
  virtualenvs remain supported.
- `sq upgrade` detects whether uv, pipx, or pip owns the installation and upgrades with that tool,
  keeping installed extras. It refuses before stopping jobs when ownership is unclear, validates
  explicit installer overrides against the running environment, and lists other running workspaces
  that share the installation.
- `sq gdoc-comment` checks that its browser driver can start before reserving the idempotency key.
  A missing Playwright installation or a misconfigured driver override now fails without leaving
  an indeterminate record, so the same key can be retried after the fix.
- Launchd jobs and runtime scripts put the installation's own `bin` directory first on PATH, as an
  activated virtualenv did, and keep the caller's PATH after it. When the selected agent CLI is
  still missing, `sq start` consults the login shell's PATH. `SIDEQUESTOR_PATH` pins the PATH
  explicitly. `sq start` and `sq doctor` report the agent CLI the jobs will use.

## 0.1.36 - 2026-09-30

### Changed
- Telegram authorization may omit the API ID when `TELEGRAM_API_ID` is configured in the
  workspace `.env`; the explicit API ID argument remains supported.

## 0.1.35 - 2026-09-30

### Fixed
- The dashboard and open-items views clear a transient watcher watermark hold once that watch
  successfully advances, without clearing an unrelated quest blocker. Unrecovered holds remain
  visible.

## 0.1.34 - 2026-09-30

### Changed
- The dashboard separates watches that need a configuration or authorization fix from checker or
  worker backoffs under investigation and temporary rate limits that will retry automatically.
  Watch cards explain the recorded cause and the next action; resolved checker warnings clear
  from the current-tick snapshot.
- A live dispatch shows as **Dispatching** even when the previous triage tick finished long ago.
  Stopped worker heartbeats, overdue workers, and ticks past the dispatch ceiling have distinct
  dashboard states.

### Fixed
- Long-running but healthy dispatches no longer trigger a false triage-stalled macOS alert.
  Transient worker faults and long gaps between workers require confirmation before notification,
  and notification cooldown survives brief recoveries or changes in the worker fault.
- Slack and Jira checker outcomes retain enough error detail to distinguish access and watch
  configuration problems from throttling and other temporary failures.

## 0.1.33 - 2026-09-24

### Added
- Managed draft-readiness and action-closure policies now require current authoritative context,
  explicit decision states, bounded execution routes, and durable triggers for delayed
  commitments in outbound communication and action-capable quests.

### Fixed
- Slack replies automatically held for stale-thread review now preserve the exact original body
  in the immutable quest timeline, alongside the approval record.
- Delayed commitments now use schedule watches only for time-based triggers and the matching
  surface watch for observable Slack, GitHub, Jira, or email conditions.

## 0.1.32 - 2026-09-24

### Changed
- Gmail reply and fresh-send helpers now delegate threading, quoted history, and message
  construction to the native `gws gmail +reply`, `+reply-all`, and `+send` helpers. Replies
  require an explicit sender-only or reply-all mode and an explicit draft-or-send choice, with
  support for reply-all recipient edits, HTML bodies, attachments, and send-as aliases.

## 0.1.31 - 2026-09-18

### Added
- `sq gdoc-comment` and the managed `yaas-gdoc-anchored-comments` skill add verified,
  text-anchored Google Doc comments through a dedicated Chrome profile. The writer enforces
  quest scope, exact approvals, idempotency, exclusive browser access, Drive verification, and
  timeline logging. The capability is enabled by default and can be disabled with
  `SIDEQUESTOR_GDOC_COMMENTS_ENABLED=0`.
- `sq credentials status` reports Slack credential-helper migration state without reading the
  token, while `sq credentials repair-keychain` provides an explicit foreground recovery flow.

### Changed
- Slack refresh-token access now uses one immutable, versioned Keychain helper per macOS user
  instead of a helper tied to a workspace or Python installation. Existing installs securely
  adopt their previous helper identity on first upgrade; fresh installs use the stable identity
  from their first authorization.
- `sq upgrade` records the instance's actual published dashboard port, waits up to 60 seconds for
  that port to become available after shutdown, and restarts on the same port. If upgrade checks
  or credential migration fail, the affected instance remains stopped for safe recovery.
- Playwright 1.48 or newer is installed as a core dependency for the guarded Google Docs browser
  workflow.

### Fixed
- Slack credential refresh and repair are serialized globally for the current user, preventing
  concurrent workspaces from rotating the same refresh token or racing a repair. Background
  processes fail closed until the foreground helper migration is complete, avoiding repeated
  unattended Keychain prompts; foreground repair allows up to 120 seconds for a response.
- Anchored comment writes now validate CDP as loopback-only before any connection, use exact-case
  unique matching, click Post Comment only once, and preserve a completed idempotency record if
  timeline logging fails. Each idempotent invocation is limited to one anchor to prevent partial
  multi-comment batches, and test-driver overrides require explicit test mode.

## 0.1.30 - 2026-09-17

### Changed
- Quest dispatches now read the complete watched Slack thread before deciding whether the agent
  has a conversational turn, rather than treating every new message as an invitation to reply.
- Routing messages, acknowledgements, intermediate hand-offs, and human-to-human exchanges now
  wait silently; the dispatch watermark still identifies the new activity after full context is
  loaded.

## 0.1.29 - 2026-09-17

### Changed
- Worker replies no longer assign work to colleagues unless the operator explicitly supplied the
  instruction or the recipient already volunteered for that exact work in the same thread.
- Unanswered quest threads receive at most one in-thread nudge before escalation is surfaced to
  the operator; widening the audience or tagging senior colleagues now requires explicit approval.

## 0.1.28 - 2026-09-09

### Fixed
- Complete Slack mention scans transfer an individually blocked conversation to a verified,
  one-shot exact thread watch that includes top-level parent messages, allowing unrelated mentions
  and the broad search watermark to commit without losing the blocked action's retry. Parent
  inclusion is rejected outside this ephemeral bounded handoff protocol, and reads stop at the
  transferred target so later thread replies cannot widen the retry.
- GitHub issue and pull-request watch identity now includes the repository, search qualifiers, and
  pinned account, with empty optional fields normalized before deduplication on both new and legacy
  entries. This permits distinct scoped watches without creating phantom empty-string duplicates.
- GitHub pull-request dispatches ignore updates caused only by their own prior comment or review,
  preventing `involves:<self>` watches from producing repeated responses.

## 0.1.27 - 2026-09-09

### Fixed
- Quest dispatches acknowledge new human replies and comments on the same conversational surface
  before processing them, and retain the event for retry when the connector cannot write.
- Slack DM and mention watches drain paginated search results safely, bank completed prefixes when
  backlogs or transient failures interrupt a scan, and avoid skipping messages or parking their
  watermarks on saturated result pages.

## 0.1.26 - 2026-09-07

### Added
- X user-account watches now cover mentions, selected-user posts, the home timeline, and incoming
  direct messages alongside recent search.
- `sq x-send` supports posts, replies, threads, direct messages, media uploads, and common social
  actions with quest policy, approval binding, and idempotency safeguards.
- `sq telegram-send --send` can explicitly deliver through the authorized Telegram user session;
  drafts remain the default, while quest sends enforce approval and idempotency safeguards.

### Changed
- X authentication now uses OAuth 2.0 Authorization Code with PKCE and rotating user refresh
  tokens instead of app-only bearer tokens.

## 0.1.25 - 2026-09-07

### Changed
- `watch_mode` is now treated as inert legacy watch data: existing and arbitrary values remain
  accepted and preserved on every watch type, but no longer restrict Slack sends or appear in
  the dashboard. Slack send authorization relies on `allow_send` and target-scoped claimed
  approvals.
- Blanket guidance that prohibited worker replies in internal escalation threads has been
  removed. Quests with `allow_send: true` may now reply there when their objective and context
  call for it; use `allow_send: false` when outbound messages require review.

## 0.1.24 - 2026-09-07

### Changed
- Managed workspace resources refresh their generated environment and settings examples during
  engine synchronization and expose engine skills through `.agents/skills` when available.
  `.env.example` and `settings.json.example` are Sidequestor-owned and regenerated, so local
  configuration belongs in `.env` and `settings.json` instead.

## 0.1.23 - 2026-09-07

### Changed
- Triage checker subprocesses run serially by default to avoid connector and state contention.

### Fixed
- Slack watch creation rejects member IDs where conversation IDs are required, threaded sends
  reject unresolved member destinations, and send logging records the resolved DM conversation.
- Slack DM watch guidance uses the correct channel and member identifiers.

## 0.1.22 - 2026-09-06

### Fixed
- `sq stop` removes its workspace's LaunchAgent plists after unloading the jobs, so a stopped
  instance remains stopped across login and reboot while `sq start` can recreate it.
- The quest instruction composer remains mounted across dashboard polls, preserving drafts,
  focus, selection, scroll position, and in-progress text while live quest details refresh.
- Instruction drafts remain scoped to their selected quest, including during detail-fetch and
  submit races, so text cannot be queued against a different quest.

## 0.1.21 - 2026-09-04

### Added
- Telegram replies can be saved as native cloud drafts through `sq telegram-send`; the surface
  uses `SaveDraftRequest` exclusively, never delivers to recipients, and logs drafts to the quest
  timeline for every worker backend.

### Changed
- Telegram draft targets must already exist in the authorized account's dialogs, draft bodies are
  limited to Telegram's 4096-character maximum, and saving replaces that dialog's existing draft.
- The optional Telegram dependency now requires Telethon 1.44 or newer.

### Fixed
- Telegram checker subprocesses use the same Python interpreter as the Sidequestor runtime, so
  optional Telethon installations do not drift between parent and helper processes.

## 0.1.17 - 2026-09-03

### Fixed
- Production upgrades now snapshot and drain every process in each launchd job before installing
  or restarting, including detached worker and dashboard child processes.

## 0.1.16 - 2026-09-03

### Fixed
- Slack approvals authorize only their reviewed channel and thread, including when a recent review
  refreshes the stale-reply guard; an approval for another destination cannot bypass either check.
- Read-only monitoring is limited to exact Slack threads, completed quests cannot send, and watch
  retirement replays tolerate malformed timeline records without losing an earlier audit event.

## 0.1.15 - 2026-09-02

### Fixed
- Slack Connect author metadata is accepted by thread and channel-style message parsers, so
  external replies no longer enter safe backoff or get silently skipped.

## 0.1.14 - 2026-08-31

### Fixed
- Slack Connect process reactions now fall back to an in-thread draft when direct sending is
  restricted, and blocked reaction work is retained across checker sweeps instead of being lost.

## 0.1.13 - 2026-08-31

### Added
- Cursor is now a first-class worker backend in `sq setup`, with optional
  `SIDEQUESTOR_CURSOR_MODEL` pinning and Cursor's account/CLI model default when unset.

### Changed
- The setup template and README document `claude`, `codex`, and `cursor` consistently.
- Cursor setup no longer creates Claude/Codex-only reasoning-effort or permission-mode settings.
- Setup rejects an invalid existing worker backend instead of silently carrying it forward.

## 0.1.6.dev0 - 2026-08-25

### Changed
- Dashboard quest creation now uses explicit `sidequestor_bootstrap` quest metadata and a
  dedicated synthetic dispatch instead of a placeholder one-shot schedule.
- Bootstrap state clears only after the dispatch is acknowledged and triage verifies a real
  watch or terminal quest state; failures use the existing no-progress backoff.
- Legacy dashboard placeholders migrate only when their exact historical reason matches, so
  ordinary one-shot schedules are never reclassified as bootstrap work.
- Dashboard initialising state reads the explicit flag, and copied terminal commands shell-quote
  workspace paths.
- The bootstrap dispatch verifies proposed channel, thread, person, repository, and query
  identifiers with a live source read before installing a watch; unverifiable targets remain
  blocked instead of immediately entering checker backoff.
- Regression builds export a clean committed snapshot and explicitly exclude the intentionally
  removed `dispatch/manual-dispatch.sh` path.

### Added
- `sq upgrade` upgrades the package from PyPI by default, or from an explicit HTTPS GitHub
  repository and branch/tag/commit with `--source` and `--ref`. It stops previously running jobs,
  installs through the command's own Python interpreter, synchronizes resources and validates from
  a fresh process, then restores the prior running state only after those checks succeed.

## 0.1.5 - 2026-08-24

Package `sidequestor` 0.1.5.

### Changed
- `sq start` and `sq setup` now wait for the managed dashboard to bind and print its selected
  free loopback URL alongside the triage and heartbeat jobs.
- `sq stop` stops the complete workspace lifecycle, including a matching foreground dashboard
  started with the explicit `sq dashboard serve` developer escape hatch.
- Bare `sq dashboard` now inspects the current URL; foreground serving requires `sq dashboard serve`.

## 0.1.4 - 2026-08-24

Package `sidequestor` 0.1.4.

### Added
- The dashboard header, `sq --version` and `sq doctor` all report the running build: package
  version, short commit, and engine version, with the full sha, ref and source on the chip's
  tooltip. The commit is read from the `direct_url.json` pip writes for a `git+https://` install,
  so no build-time stamping is needed; a source checkout falls back to `git rev-parse`, and both
  degrade to a blank commit rather than raising. Also served as a `build` block on `/api/control`.
- A "How do I upgrade?" section in the README, which did not exist. It names the trap: re-running
  the documented `pip install 'git+…@branch'` is a no-op when the branch moves but the version
  string does not, so `--upgrade --force-reinstall` is required. It also says what survives an
  upgrade and what does not.
- README sections for prerequisites, the Slack app walkthrough and troubleshooting, and a
  `tests/test_reaction_config.py` covering emoji defaults, override precedence, colon stripping
  and validation — none of which had any test.

### Changed
- The reaction workflow defaults are now all standard Unicode emoji, present in every Slack
  workspace: `process` → `robot_face`, `loading` → `hourglass_flowing_sand`, `done` →
  `white_check_mark`. The previous three were custom emoji, so a fresh install's reaction workflow
  silently never triggered — the sweep searched `hasmy:` for an emoji nobody could react with.
  Items already queued under an old emoji in `state/triage/pending_reactions.json` are not picked
  up again and a message already wearing the old loading emoji keeps it; pin
  `SIDEQUESTOR_REACTION_PROCESS_EMOJI` / `_LOADING_EMOJI` / `_DONE_EMOJI` to keep the old set. The
  four dedup state filenames still carry the old names on purpose — they are keyed by role, and
  renaming them would discard "already replied" history.
- The workspace chip in the dashboard header shows the name only; the full path moved to the
  hover tooltip it was already populating, freeing horizontal space in a crowded header.
- The Slack setup instructions name the actual UI: **Agents → "Slack Model Context Protocol (MCP)
  Server"** must be enabled by hand (the manifest cannot set it), and **OAuth and Permissions →
  User Token Scopes** is where the 18 requested user scopes are verified. `reactions:read` may
  need admin approval and reaction monitoring silently finds nothing without it; `reactions:write`
  is required or every lifecycle transition fails `missing_scope`; granting a scope later means
  reinstalling the app and re-running `sq setup`.
- The README and the setup wizard copy are written to be read by a first-time installer rather
  than to specify behavior. User-visible copy says Sidequestor rather than yaas; the `yaas` CLI
  alias, keychain names and `YAAS_*` env prefixes are unchanged.
- Codex is the default worker backend everywhere, and a codex install now provisions
  `gpt-5.6-luna` at `high` reasoning effort. `sq setup` fills only the SELECTED backend's blank
  model and effort, and `.env.example` says so rather than claiming the Claude values are unset
  while shipping them preset. A workspace whose `.env` never pinned `SIDEQUESTOR_AGENT` switches
  from claude to codex on upgrade: pin it explicitly to keep the old backend.
- The optional instruction block printed by `sq setup` and `sq setup --instructions` targets
  `CLAUDE.md` only under the Claude backend; every other backend (codex, cursor) gets `AGENTS.md`.
  Neither file is ever created or edited by Sidequestor.
- Skill cross-references that pointed at a workspace `CLAUDE.md` now name what actually holds the
  rule: `§3d` lives in the `yaas-quest-dispatch` skill, and coexistence and shared-state rules live
  in `OPERATING.md`. Since `sq init` no longer writes a `CLAUDE.md`, those pointers resolved to
  nothing on a fresh workspace.
- Every Markdown file in `state/briefs/` is now displayed. Briefing names are free-form, ordering
  comes from filesystem creation time, and cadence words in names are optional display hints.

### Fixed
- The dashboard's reaction field guide honors a `SIDEQUESTOR_REACTION_*_EMOJI` override. It built
  its lookup from the legacy `YAAS_*` names only, so an override the checker and tick respected
  was invisible in the UI.
- `setup.sh` reads `SIDEQUESTOR_SLACK_CHECKERS_ENABLED`, falling back to the legacy name. A
  workspace where `sq setup` wrote the canonical toggle as `0` still took the Slack-enabled branch
  and demanded the four `SLACK_*` values.
- `ENGINE_VERSION` tracks the package version instead of being pinned at `0.1.0.dev0`, so engine
  directories are genuinely versioned rather than sharing one slot. Stale sibling directories are
  pruned after the `current` symlink is repointed, never before. `migrations.py` and
  `workspace.py` no longer hardcode the same stale string.

### Removed
- `doctor.sh` no longer has a "Worker instructions" section. The dispatch prompt carries the
  operating contract, so a workspace instruction file is optional and user-owned — the check could
  only ever pass, and reporting on it either way was noise. Remaining sections are renumbered.

## 2.5.1 - 2026-08-17

A same-day patch release: eight defects found by auditing the 2.5 snapshot, plus one reported from
using the dashboard. No new features, no config changes required.

### Fixed
- Watermark claims are truncated to Slack's 6 decimals, never rounded. `checkers/result.py`
  formatted `advance_to` with `:.6f`, which is round-half-even and could move a claim FORWARD of the
  point actually proven covered; a message sitting exactly on the rounded microsecond was then read
  as already-seen forever. `slack_dm` and `slack_mention` were also pre-rounding at the call site,
  which made the emit-side fix a no-op for the two checkers that reach it.
- `result.emit()` no longer raises on a non-finite claim, as its docstring promises.
- `classify()` no longer erases a numeric `0` watermark claim through falsiness. An erased claim is
  not a hold: the commit layer falls back to `now - lag` and jumps the watermark to NOW.
- The dashboard no longer rebuilds DOM it has not changed. Every 2s poll rewrote whole subtrees even
  when the payload was identical, which made the prompt box flicker and reset a long draft's scroll
  in the review interface. Writes now compare first, and a textarea's value is left alone when it
  matches.
- Briefings are no longer rebuilt on every poll and discarded (~114ms and 75KB of JSON per poll on a
  150-file archive). They are served on demand from `/api/briefs`.
- Briefings have one canonical timestamp, `at`, derived from the filename with an explicit UTC
  offset. Dates were previously read from the filename as a bare local wall clock, or from the file's
  mtime, which are different things.
- `build_briefs()` checks the `<date>_<hhmm>_<type>` filename prefix, so a stray `.md` in
  `state/briefs/` can no longer sort above every dated file and be served as the newest briefing. A
  trailing segment is kept in the type rather than silently trimmed.
- The markdown renderer's link placeholder can no longer be forged from prose, and a `$&` in a URL
  or label is inserted literally instead of being expanded as a substitution pattern.

### Changed
- A fractional value for a whole-number knob is now refused at startup instead of being floored to 0
  and silently disabling the cap it was meant to set. Knobs whose reader honours a fraction
  (`YAAS_STALE_REPLY_HOURS`, `YAAS_MAX_SPEND_*`) still accept one.

### Added
- `yaas-triage/tests/unit/dashboard-render.test.sh`: the dashboard's renderer, date helpers and
  write guards are tested by behaviour, running the shipped implementations rather than asserting
  that the file contains certain strings. Skips cleanly where `node` is absent, naming what it did
  not cover.

## 2.5 - 2026-08-17

The first versioned release. Everything below landed after the initial public import.

### Added
- Dashboard v2: a manual-review surface with its own overlay, worker state, clearer metrics, a
  revise-and-resubmit path, and the Field Guide theme.
- A quick start (`QUICKSTART.md`) written for someone who has never run the loop.
- Unit coverage for watermark precision, the re-armed approval watch, and the edit route.
- A `doctor.sh` Python version check, so an unsupported interpreter fails with a readable message
  instead of a `TypeError` mid-dispatch.

### Changed
- Watermarks are stored at Slack's 6-decimal precision, so a message can no longer be re-read or
  skipped because of a rounded timestamp.
- Timeline events are stamped by the logging helper rather than the worker, which has no clock.
- README rewritten around the agent-driven install and the Slack-first workflow; `ARCHITECTURE.md`
  and the shipped skills realigned with the runtime that actually runs.
- The approval watch re-arms on every non-terminal transition, so a reviewed item cannot stall.
- Quests are documented as full local agent missions, including how their watches adapt.
- Python 3.9 is supported again; duplicated helpers consolidated.

### Fixed
- Security hardening: path traversal, the approval gate, the parser, a dispatch loop, and token
  exposure.
- Uninitialised quests are distinguished from empty ones, and the create modal no longer
  overpromises.
- The dashboard logo is served from a file with `no-store` instead of an inlined blob.

## Earlier

Pre-2.5 history is in the git log; the initial public import is the root of this repository.
