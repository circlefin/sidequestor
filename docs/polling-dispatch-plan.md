# Slack polling and parallel dispatch

**0.4.0 · 24 December 2026**

The current settings and recovery procedure appear below. Sections starting
with “Historical dev5 trial” document experiments and superseded settings.
For upgrades, see the [0.4.0 guide](../README.md#upgrading-to-040).

## Current rollout

The default is ten quest slots and a separate reaction slot. Set `SIDEQUESTOR_WORKER_MAX_PARALLEL` to an integer from 1 through 100. An invalid limit stops the tick with a configuration error. One slot with busy polling off restores the original serial scheduling path. `SIDEQUESTOR_MAX_DISPATCH_FANOUT` independently limits quest launches per tick to four by default. `SIDEQUESTOR_TRIAGE_MAX_PARALLEL` defaults to one quest reader. Readers share per-tool spacing and cooldowns. No manual scope list is needed.

1. Completed quest checks feed the queue. A single coordinator holds the workspace file lock and commits results. Each quest runs at most once per tick. Shared approval IDs serialize the affected quests. A shared read channel, a schedule, a worker override or send permission alone does not prevent overlap.
2. While scanning and dispatching, the coordinator checks reactions about every 20 seconds when the reaction lane is free. The normal idle pause also checks for new reactions and can wake the next tick early. A running reaction keeps exclusive use of its pending file. The cadence is best effort. Provider limits, long checks, preflight and budgets can delay work.
3. Admission reserves spend for active workers and the additional slot. A reservation under USD 1 defers work. The Claude command receives a per-run cap. Other backends only have the accounting and admission checks. Available capacity cannot guarantee 100 simultaneous jobs.
4. Supported Slack message, draft, file, channel and Gmail helpers take destination locks around writes. A fingerprint identifies repeats within the same dispatch group or generation. Approval IDs have their own receipts. Telegram, X and Docs retain their existing idempotency safeguards. This does not protect direct writes outside helpers or recognize differently worded duplicate messages.
5. Expand the dashboard worker panel to see active, queued and held targets, slot counts, initial check progress, wait durations and worker heartbeat times. A failed primary network probe only blocks its backend when a secondary probe succeeds. Explicit network probe overrides remain authoritative.

### Recovery

The claim is the hold. For an interrupted dispatch compare state/triage/dispatch-holds, the matching dispatch manifest, the worker trace and provider history. Automatic recovery only covers pre-launch failure, narrowly identified tool-free model rejections, or recorded outcomes. A blocked acknowledgement retains normal backoff. A pending action receipt in state/triage/actions means delivery was uncertain. After verifying no delivery and stopping any surviving worker, run `python3 /path/to/yaas-triage/action_guard.py WORKSPACE RECEIPT_KEY RUN_ID --verified-not-sent` with the receipt filename stem. Never release a confirmed send for retry. Reconcile any quest hold separately. Once the target is safe to retry, run `python3 /path/to/yaas-triage/dispatch_coordinator.py WORKSPACE TARGET RUN_ID --reconciled` with the original run ID. Roll back only after draining jobs and accounting for outstanding effects.

## Historical dev5 trial

Dev5 replaces dev4 pairing and manual scopes. Set `SIDEQUESTOR_WORKER_MAX_PARALLEL=2` in the workspace .env for the local trial. The dev5 through dev9 default was one. Dev6 supports 1 through 100 workers and rejects out-of-range settings. The dev5 build supports 1 through 8. The separate fanout limit caps quest launches per tick. With one slot and the legacy busy-poll switch unset, the serial sweep runs as before. Reader concurrency remains independent. No user-maintained resource list is needed.

1. Check reactions, then submit quest checks. As each quest finishes checking, queue its dirty watches together. Revalidate its generation, budget, breaker, credentials and Slack health before launch. A held or deferred watch keeps its cursor.
2. The coordinator owns the tick lock and admits one job per quest per tick. Only non-sending Claude quests consisting of Slack channel or thread watches with disjoint channels and no applicable active approval may overlap. All other jobs drain the pool first. Sender permissions, unknowns and shared channels are handled conservatively. Health-only and bootstrap work still runs after the sweep.
3. Refill on individual completion. Commit acknowledgements serially. The remaining hourly and daily budget is shared across free slots, including reservations for active workers. Claude gets a per-run cap. A reservation below USD 1 defers admission. Estimated usage cannot guarantee provider billing.
4. While workers are active, recheck reactions at roughly one-minute intervals until the first reaction dispatch. After initial checks, recheck one previously clean Slack quest per interval while workers drain. Activity arriving for a running quest is covered by the next tick's normal check. This does not provide socket delivery.
5. Use `stream_started`, `stream_checks_complete`, `gate_dispatch` (active, ready_ms, tick_to_launch_ms), `gate_stream_failure` and `gate_dispatch_review` in state/run-log.ndjson. The polling summary now includes worker drain time. Use stream_checks_complete.elapsed_ms for initial sweep comparisons.

**Recovery.** Check state/triage/dispatch-holds before any downgrade. Inspect each affected run's manifest, logs and side effects. Release only reconciled holds as described below. To disable streaming, change the worker limit to one with busy polling off. Keep the dev4 trial environment available for rollback.

**Checks.** Opus 5.5 identified sibling failures, stranded claims and reservation risks. The coordinator now handles exceptions per future, and the worker launch passes the reserved amount through SQ_RUN_BUDGET. Integration tests use fake workers with the actual ack ledger, including concurrent manifests and independent cursor updates. No live messages are part of the fixtures.

## Historical dev1–dev4 plan

Keep 0.3.1 running until each candidate passes the checks below. Socket Mode is independent of this work. Give the rate coordinator, independent polling and parallel workers separate off switches. Roll back by stopping new claims, draining workers, reconciling pending work and restoring the stable runtime. Preserve any newer queue records that 0.3.1 cannot interpret.

## Baseline

The retired 0.3.2.dev0 trial shared 0 of 18,643 eligible checks across 123 sweeps. Median quest checking took 112 seconds. In the separate workspace log sample from 20 December 12:24 to 21 December 12:24 SGT, 206 of 212 explicit Slack rate-limit entries came from thread checks. Of 57 dispatch plans, 48 listed one target. These are mixed-version observations, not a controlled comparison. Collect a fresh 0.3.1 baseline for the same hours before evaluating each change.

## Start here

- [x] Restore the live workspace to 0.3.1 and remove exact checker sharing from the checkout.
- [x] Prepare local branch `codex/0.3.2.dev1` at `51e73c6`. Compared with release `b77d944`, only the Telegram dispatch instructions and changelog differ.
- [x] Run the seven focused suites below in separate temporary exports of both revisions. All 136 tests passed on each. This establishes a functional baseline. The live performance baseline still needs to be collected.
- [ ] Capture a matched 0.3.1 window before changing the installation. Record active watch mix, idle cycle times, dispatch batch sizes, explicit throttles and reaction failures. Mark unavailable metrics as unknown. Use identical recorded inputs to compare candidates.
- [x] Begin with a failing test for reaction timeouts and wrapped throttles. In `tick.py`, the generic stdout marker currently masks the more specific stderr cause. Classify the cause without logging raw Slack response bodies. Confirm the failed watch stays pending and no worker starts solely because a read failed.
- [x] Add aggregate counters around `surfaces/client.py`, `checkers/reactions.py` and the check phase of `tick.py`. Validate one-page, paginated, partial, failed and locally deferred cases separately. Keep scheduling unchanged in dev1.
- [x] Once implementation starts, align `pyproject.toml`, `src/sidequestor/__init__.py` and the changelog. Before installing a candidate, run the full wheel regression suite and have Opus review the changes. Preserve 0.3.1 as the rollback target.

Run the focused checks from the repository root using a disposable home.

```sh
test_home=$(mktemp -d)
HOME="$test_home" YAAS_CONFIG_HOME="$test_home/.config" PYTHONPATH="$PWD/src:$PWD/tests" \
  .venv/bin/python -m unittest test_slack_read_cooldown test_slack_parser \
  test_slack_search test_reaction_pending test_reaction_lifecycle \
  test_dispatch_manifest test_triage_liveness
```

## 0.3.2.dev1 — Measure useful work

- Count attempted, completed, held and paginated reads by Slack tool. Separate 429s, wrapped MCP throttles, other transient errors and local deferrals. Preserve sanitised reaction errors. Record process startup, credential lookup, transport and queue time separately. Keep secrets and message bodies out of metrics.
- Track verified watch windows per minute, p95 age of the last complete check, oldest unchecked watch, event-to-detection and ready-to-worker latency. Exclude incomplete or failed scans from verified coverage. Record worker duration separately.
- Keep the current sequential behaviour and compare replayed watch verdicts, coverage and acknowledgements against 0.3.1.

## 0.3.2.dev2 — Use the available Slack capacity

- Coordinate all local Slack read paths across processes. Key deadlines by Slack workspace, app and method where known. Measure MCP-specific constraints separately. Honour Retry-After, defer the affected method, keep unrelated checks eligible, and retain the existing token-refresh lock. Never let one busy thread consume every slot.
- Prioritise reactions, direct instructions and active conversations with a maximum wait for quiet watches. Bound pagination per turn and resume from verified coverage. Measure process overhead before pooling clients.
- Compare 1, 2, 3 and 4 checker slots with the same replay including 429s, partial pages and outages. Start live trials at two and stop increasing concurrency if throttling or stale-watch age grows. Select the smallest setting near peak verified throughput.
- Optional shadow trial only. Use compound search to prioritise exact reads. Compare against independent history and thread reads, counting missed hits, extra pages and total calls. A search miss cannot clear a thread. The 120-second indexing margin is a heuristic.

## 0.3.2.dev3 — Keep polling while a worker runs

- Replace shared Tick dispatch fields with per-run inputs and results. Assign unique IDs before launch. Use explicit subprocess working directories, per-run logs and heartbeat files. Update dashboard and health readers together.
- Have one coordinator own a durable ready queue, watch snapshots, budget reservations and serial commits. Keep a single worker initially. Retain the workspace lease throughout. Let the same coordinator poll while worker threads run. Retain approval, spend, health and credential gates.
- Queue a quest once its required checks and global gates pass. Coalesce repeat signals while it runs. An acknowledgement may cover only the claimed watch generation and time range. New work must survive an older worker finishing late.

## 0.3.2.dev4 — Run at most two independent workers

- Lock by quest and conflicting external action or destination. Serialise reactions and any work whose effects cannot be safely isolated. Reserve slots and spend before launch. Use elapsed time for the wall-clock budget.
- Test with fake workers first. Exercise simultaneous completions, two quests addressing one thread, duplicate approvals, budget exhaustion, a crash after sending, restart, watch retirement and token refresh. Reconcile uncertain sends before retrying.
- Require zero missed fixture events, duplicate actions, lost acknowledgements, stale commits or budget overruns. Verify a slow worker cannot stop polling. Compare p95 ready-to-start latency against single-worker mode under equivalent load. Default to one worker until the two-worker trial passes.

## Execution and independent review

Implement through dev4 on a local development branch, starting at 51e73c6. Keep checkpoints for each version. Ask Claude Opus 5.5 to challenge the design and review the implementation and regression evidence read-only. Record disagreements, changes and residual risk in the review log. Review the wheel from an exported commit, run the full suite and test the rollback before switching the requested local workspace. Keep 0.3.1 available. Do not publish. Keep production concurrency at one until trials justify additional capacity.

## Local review log and operating limits

The trial uses 0.3.1 at b77d944 as the fallback. Runtime candidate f0cec03 includes these checkpoints.

| Stage | Evidence | Limits |
| --- | --- | --- |
| dev1 41d9c72 | 141 focused tests. Opus flagged privacy and exception cleanup. Added both checks. | Aggregate check phase and adapter timings. No message previews in metrics. |
| dev2 5ca24ee | 145 focused tests. Confirmed exit 4 maps to a transient skip, bypasses health promotion and uses response headers. Tested spacing and method isolation. | One app per workspace. A cross-method provider quota could still throttle. |
| dev3 7ce29c4 | 148 focused tests. A blocked fake worker allowed reaction and watch polling. Opus flagged stale commits and shared mutable data. | The durable reaction queue can interrupt the remaining quest order after a worker finishes. Other hints only prioritise the next full sweep. |
| dev4 06602a1 and f0cec03 | Overlap, serial commit, independent IDs, conflict, approval, spend, heartbeat, restart and hold release fixtures. Opus rechecked serial selection. Both worker status fields reset before early returns. | Explicit scopes are an operator assertion. They cannot sandbox arbitrary worker tools. Do not enable pairs for external actions. |

The offline replay took 1.471, 0.754, 0.525 and 0.374 seconds at one through four slots with identical 45 rows. In 24 two-job trials with 45 ms simulated jobs, second-job p95 startup was 55.48 ms serial and 0.34 ms paired, excluding gates and agent startup. Neither benchmark establishes live latency. A short post-dev0 log sample through 04:50 UTC included four plans of sizes 1, 2, 5 and 2, three idle events and one rate-limit event. There were 121 thread and 32 channel watches. A matched full day is outstanding.

### Historical dev4 settings

- Enable `SIDEQUESTOR_POLL_METRICS=1` and inspect `polling_summary` in `state/run-log.ndjson` for phase_ms, verified, methods and metrics_incomplete. Workspace Slack reads always share per-tool cooldowns. Request spacing defaults to 1,300 ms per tool. Regular triage starts default to at least 20 seconds apart.
- Leave `SIDEQUESTOR_BUSY_POLL` off until the baseline is captured. Setting it to 1 allows a reaction sweep and one Slack watch probe per minute during quest dispatch. A probe can delay commit if its request stalls. A single owner writes the hints file. All quest results are rechecked. No compound search or change to the indexing margin.
- Leave `SIDEQUESTOR_WORKER_MAX_PARALLEL` at one. Two requires explicit `SIDEQUESTOR_PARALLEL_SCOPES` JSON mapping each trusted local quest to a nonempty list of shared resources. Only adjacent Claude quests with disjoint scope and channels, explicit send denial, channel or thread watches only, empty approvals and available budget qualify. Each invocation gets a USD 1 CLI limit. Verify provider accounting and crash recovery before a live trial. A pair waits for both workers before committing. No live send test was run.
- After a crash inspect `state/triage/dispatch-holds/*.json`, the matching manifest and worker logs. Verify workers have stopped and reconcile external effects. Only when retry is safe run `python3 /path/to/yaas-triage/dispatch_coordinator.py WORKSPACE TARGET RUN_ID --reconciled`. The release checks the ID under the workspace lock. Reconcile all holds before rollback because 0.3.1 ignores them.
- Before widening rollout measure reaction age, oldest unchecked watch, verified coverage per request, provider throttles and failures. Remaining work includes fair pagination across busy methods, a matched live benchmark, and end-to-end fault injection with real harnesses.

The clean export at f0cec03 built a wheel and sdist. All tracked runtime files matched the wheel byte for byte. A dependency-free CLI smoke test required truststore, so the validation environment installed the declared dependencies. Of 1,311 tests, 1,310 passed and the opt-in Keychain test was skipped. A subsequent two-target serial selection regression also passed. The disposable workspace switched from 0.3.1 to dev4 and back to 0.3.1 via resource sync. This tests the engine rollback only. Opus 5.5 cleared serial selection after checking the full loop and required exit and duration resets, both present in dispatch_one.
