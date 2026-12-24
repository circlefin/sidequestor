#!/usr/bin/env python3
# Copyright 2026 Circle Internet Group, Inc. All rights reserved.
#
# SPDX-License-Identifier: Apache-2.0
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""
tick.py — the yaas idle-triage orchestrator (v3), a faithful port of the original shell orchestrator.

This is the coordinator that the original shell orchestrator was: it loops every active quest's watch.json, runs the
per-type checkers, decides per watch whether the watermark holds or advances, and — when there
is genuinely new activity — dispatches one paid worker per dirty target and commits only the
watermarks the worker's acks earned. Same gates (lock, bad-env, idle, budget, slack), same
evidence-based commit, same fairness rotation. (Stale replies are handled by slack-send.py's
always-on 24h draft guard, not by a whole-tick hold.)

What changed is HOW the decisions are made, not WHICH: the risky pure logic now lives in tested
modules (tick_state / tick_check / tick_dispatch, and the pre-existing ledger/dispatch helpers),
and this file is the sequencer that calls them and does the I/O they deliberately avoid — the
watch.json writes, the run-log events, the subprocess fan-out. The differential harness held
this file to the same goldens the original shell orchestrator produced (`run.sh check tick.py`),
so the port is behaviour-preserving by construction: same watch movements, same run-log event
sequence, same ack manifests, same exit code.

This is the live orchestrator — `triage-loop.sh` runs it. The port is complete and validated;
the original shell orchestrator has been retired to archive/.
"""

import copy
import errno
import fcntl
import json
import math
import os
import socket
import subprocess
import sys
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor, wait, FIRST_COMPLETED
from pathlib import Path
from types import SimpleNamespace

_HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(_HERE))
import dispatch_coordinator as coordinator
import approval_state
import action_guard
import tick_state
from surfaces import polling_metrics
import tick_check
import tick_dispatch
import system_health
import reaction_lifecycle
import quest_worker
from reaction_config import load_reaction_emojis

BOOTSTRAP_ITEM_ID = "sidequestor-bootstrap"
BOOTSTRAP_ITEM_TYPE = "sidequestor_bootstrap"
UNREADABLE_MANIFEST_ITEM_ID = "<unreadable-manifest>"
LEGACY_BOOTSTRAP_REASON = (
    "Run the operator's initial request once, then wait for follow-up instructions."
)


# ── small I/O helpers ────────────────────────────────────────────────────────

def _now_utc():
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


class Tick:
    """One triage tick. Holds the derived config + clock and the accumulated check results,
    and owns every side effect (run-log, watch.json, subprocess). Mirrors the original shell orchestrator's globals
    as instance attributes so the control flow reads the same top to bottom."""

    def __init__(self):
        self.cfg = tick_state.Config(str(_HERE))
        r = self.cfg.repo_root
        self.repo_root = r
        self.script_dir = _HERE
        self.quests_dir = self.cfg.quests_dir
        self.triage_state = self.cfg.triage_state
        self.run_log = self.cfg.run_log
        self.log_dir = self.cfg.log_dir
        self.log_file = self.cfg.log_file
        self.manifest_dir = self.cfg.manifest_dir
        self.unacked_file = self.manifest_dir / "unacked-counts.json"
        self.checker_health = self.manifest_dir / "checker-health.json"
        self.pending_reactions = self.manifest_dir / "pending_reactions.json"
        self.approvals_file = r / "state" / "pending-approvals.json"
        self.lag_map = self.cfg.lag_map
        # cfg.env is os.environ with REPO_ROOT/.env merged in (real env wins), exactly what
        # the original shell orchestrator gets from `set -a; source .env`. Subprocesses inherit it, and the agent
        # backend + knobs are read from it — NOT bare os.environ, which misses .env-only vars
        # like YAAS_AGENT (the fixture sets it to "stub"; the shell honours that, so must we).
        self.env = dict(self.cfg.env)
        try:
            self.reaction_emojis = load_reaction_emojis(self.env)
        except ValueError as exc:
            raise SystemExit(f"invalid reaction emoji configuration: {exc}")
        # Knobs (validated in Config.__init__; here as ints/strings for the flow).
        self.agent = self.env.get("YAAS_AGENT", "codex")
        self.unacked_promote = self.cfg.knob("YAAS_UNACKED_PROMOTE")
        self.error_promote = self.cfg.knob("YAAS_CHECKER_ERROR_PROMOTE")
        self.max_parallel = self.cfg.knob("YAAS_TRIAGE_MAX_PARALLEL")
        self.max_fanout = self.cfg.knob("YAAS_MAX_DISPATCH_FANOUT")
        self.slack_checkers_enabled = self.cfg.checker_enabled("slack_thread")
        self.tick_budget = self.cfg.knob("YAAS_TICK_DISPATCH_BUDGET")
        self.min_slice = self.cfg.knob("YAAS_MIN_DISPATCH_SLICE")
        self.worker_timeout = int(self.env.get("YAAS_WORKER_TIMEOUT", "1800") or "1800")
        self.now_utc = _now_utc()
        self.now_ts = time.time()
        # subprocess env: mirror the exports the original shell orchestrator makes.
        self.env["MCP_CALL"] = str(self.script_dir / "surfaces" / "mcp-call.sh")
        self.env.setdefault("YAAS_AGENT", self.agent)
        self.mcp_call = self.env["MCP_CALL"]
        # snapshot checker-health once (in-memory), like the shell.
        self.checker_health_json = self._read_json(self.checker_health, {})
        if not isinstance(self.checker_health_json, dict):
            self.checker_health_json = {}
        # accumulators
        self.dirty_quests = []
        self.clean_watches = []   # {quest_id, watch_id, type, advance_to}
        self.dirty_watches = []   # {quest_id, watch_id, type, checker_outcome, advance_to, complete}
        self.skipped_quests = []
        self.results = []         # every per-watch row (dicts), for counters + digest
        self.reactions_dirty = False
        self.dispatch_run_id = ""
        self.dispatch_exit = 1
        self.dispatch_wall = 0
        # Last worker-visible failure text for the run in flight, recorded onto the no-progress
        # counter so the dashboard can show WHY a watch is backing off, not just that it is.
        self.dispatch_last_error = ""
        self.dispatch_start_utc = ""
        self.dispatch_slack_read_ok = 0
        self.dispatched = 0
        self._log_lock = threading.Lock()

    # ---- logging / io ----
    def log(self, msg):
        line = f"{_now_utc()}  {msg}\n"
        # A lock so concurrent quest checks (run_tick's ThreadPoolExecutor) cannot interleave
        # partial lines into triage.log / stderr.
        with self._log_lock:
            try:
                with open(self.log_file, "a") as f:
                    f.write(line)
            except OSError:
                pass
            sys.stderr.write(line)

    def slog(self, msg):
        print(f"{time.strftime('%Y-%m-%dT%H:%M:%S+00:00', time.gmtime())}  {msg}")

    def event(self, obj):
        """Append one run-log event. `ts` is stamped here so callers pass only the payload.
        Compact separators to match the original shell orchestrator's `jq -c`/`echo` output, so the run-log stays a
        single uniform format and grep-based consumers keep working."""
        rec = {"ts": _now_utc()}
        rec.update(obj)
        try:
            with open(self.run_log, "a") as f:
                f.write(json.dumps(rec, separators=(",", ":")) + "\n")
        except OSError:
            pass

    @staticmethod
    def _read_json(path, default=None):
        try:
            return json.loads(Path(path).read_text())
        except Exception:
            return default

    def run(self, argv, capture=True, check=False, env=None):
        """Run a helper subprocess with the tick's env (or a per-dispatch copy)."""
        return subprocess.run(argv, capture_output=capture, text=True, cwd=getattr(self, "run_cwd", None),
                              env=self.env if env is None else env, check=check)

    def py(self, *args):
        python = self.env.get("SIDEQUESTOR_PYTHON") or self.env.get("YAAS_PYTHON") or sys.executable
        return [python, *[str(a) for a in args]]

    def helper(self, *parts):
        return str(self.script_dir.joinpath(*parts))

    # ---- state counters (best-effort, matching the shell's inline python) ----
    def _bump_state(self, **kv):
        d = self._read_json(self.triage_state, {}) or {}
        if not isinstance(d, dict):
            d = {}
        for k, v in kv.items():
            if v is None:
                continue
            if k.endswith("+"):
                base = k[:-1]
                d[base] = int(d.get(base, 0)) + v
            else:
                d[k] = v
        try:
            tmp = str(self.triage_state) + ".tmp"
            with open(tmp, "w") as f:
                json.dump(d, f, indent=2)
            os.replace(tmp, self.triage_state)
        except OSError:
            pass


def slack_ts(value):
    """Format a watermark the way Slack writes timestamps: exactly 6 decimals.

    Not cosmetic. Slack's `oldest`/`latest` silently return ZERO messages when handed
    more precision than that, so `str(time.time())` — 17 significant digits, e.g.
    '1786939623.4141629' — makes any consumer that passes the watermark through
    verbatim blind to every message after it. The checkers normalize on the way out
    (checkers/slack_channel.py, slack_thread.py), but a dispatched worker reads this
    field straight from watch.json, so the stored value has to be safe by itself.
    That asymmetry drops messages silently: the checker sees them, the worker does
    not, and the watermark advances past them.

    Truncates rather than rounds. Rounding can move the watermark FORWARD by up to
    half a microsecond, which is enough to step over a message sitting exactly on the
    rounded value; truncating can only ever re-show a message, and re-showing is
    cheap while skipping is silent data loss.
    """
    try:
        v = float(value)
    except (TypeError, ValueError):
        return str(value)
    return f"{math.floor(v * 1_000_000) / 1_000_000:.6f}"


# ── The single place a watermark ever moves ──────────────────────────────────
# Both the clean path and the post-dispatch commit call this. One writer, one rule: use the
# checker's own advance_to when it gave one, else advance to now minus the type's lag. Mirrors
# the original shell orchestrator _advance_watches (append-only to the watermark field; never touches other fields).
def advance_watches(t, qid, moves):
    """moves: list of {watch_id, advance_to}. Returns True on success (or nothing to do)."""
    watch = t.quests_dir / qid / "watch.json"
    if not watch.exists() or not moves:
        return True
    try:
        lock_path = watch.with_name(watch.name + ".lock")
        with open(lock_path, "a+") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            data = t._read_json(watch, None)
            if not isinstance(data, dict):
                raise ValueError("unreadable watch.json")
            by_id = {m["watch_id"]: m for m in moves}
            if not coordinator.current(t, qid, data, by_id):
                t.log(f"Stale watch generation held for {qid}")
                return False
            for w in data.get("watches", []) or []:
                m = by_id.get(w.get("watch_id"))
                if m is None:
                    continue
                adv = m.get("advance_to")
                if adv is not None and str(adv) != "":
                    w["last_checked_ts"] = slack_ts(adv)
                else:
                    lag = t.lag_map.get(w.get("type"), 0)
                    w["last_checked_ts"] = slack_ts(t.now_ts - lag)
            tmp = watch.parent / f".watch.{os.getpid()}.tmp"
            tmp.write_text(json.dumps(data, indent=2) + "\n")
            os.replace(tmp, watch)
            if qid in getattr(t, "checked_entries", {}):
                for entry in data.get("watches", []):
                    wid = entry.get("watch_id")
                    if wid in by_id:
                        t.checked_entries[qid][wid] = coordinator.generation(entry)
    except (OSError, ValueError):
        t.log(f"WATCH WRITE FAILED: {qid} — {len(moves)} watermark(s) not advanced")
        return False
    return True


def record_thread_activity(t):
    """Persist newest observed message timestamps before age-based housekeeping.

    This is deliberately independent of worker acknowledgement: acknowledgement owns the
    processing watermark, while the checker has already proved that the thread was active.
    Returns quest IDs whose activity could not be persisted so retirement can fail closed.
    """
    by_quest = {}
    for move in t.dirty_watches:
        if move.get("type") != "slack_thread":
            continue
        try:
            activity = float(move.get("advance_to"))
        except (TypeError, ValueError):
            continue
        if not (activity > 0 and math.isfinite(activity) and activity <= t.now_ts + 300):
            continue
        by_quest.setdefault(move["quest_id"], {})[move["watch_id"]] = activity

    failed = set()
    for qid, activity_by_id in by_quest.items():
        watch = t.quests_dir / qid / "watch.json"
        lock_path = watch.with_name(watch.name + ".lock")
        try:
            with open(lock_path, "a+") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                data = t._read_json(watch, None)
                if not isinstance(data, dict):
                    raise ValueError("unreadable watch.json")
                changed = False
                for entry in data.get("watches", []) or []:
                    activity = activity_by_id.get(entry.get("watch_id"))
                    if activity is None:
                        continue
                    try:
                        current = float(entry.get("last_activity_ts") or 0)
                    except (TypeError, ValueError):
                        current = 0.0
                    if not math.isfinite(current) or activity > current:
                        entry["last_activity_ts"] = slack_ts(activity)
                        changed = True
                if changed:
                    tmp = watch.parent / f".watch-activity.{os.getpid()}.tmp"
                    tmp.write_text(json.dumps(data, indent=2) + "\n")
                    os.replace(tmp, watch)
        except (OSError, ValueError) as exc:
            failed.add(qid)
            t.log(f"WATCH ACTIVITY WRITE FAILED: {qid} — housekeeping held ({exc})")
    return failed


# ── Per-quest check ───────────────────────────────────────────────────────────
# Ports the original shell orchestrator check_quest: run each watch's checker (local watches before slack_ ones so a
# rate-limit skip can't shadow a local dirty signal), turn each result into a verdict via the
# pure tick_check.classify(), and layer the side effects classify() deliberately omits: persist
# checker-health on error/recovery, and stop remaining Slack calls after a Slack ratelimit.
# Emits per-watch rows (dicts) onto t.results.
def _watermark_sort_key(entry):
    """Sort key for stalest-first checking: a watch with no readable watermark sorts first."""
    try:
        value = float(entry.get("last_checked_ts") or 0)
    except (TypeError, ValueError):
        return 0.0
    # "nan"/"inf" parse as floats but would break the ordering; treat them as unreadable.
    return value if math.isfinite(value) else 0.0


def check_quest(t, qid, *, approval_ids=None, exclude_ids=()):
    """Check one quest's watches and RETURN its list of result rows. Returns rather than
    mutating shared state so quests can run concurrently (see run_tick's ThreadPoolExecutor)
    and their rows be reassembled in a deterministic quest order. Side effects it does make —
    checker-health persist/recover and t.log — are individually thread-safe."""
    rows = []
    watch = t.quests_dir / qid / "watch.json"
    if not watch.exists():
        rows.append({"qid": qid, "status": "clean", "reason": "no_watch_file"})
        return rows
    data = t._read_json(watch, None)
    if not isinstance(data, dict):
        rows.append({"qid": qid, "status": "skip", "reason": "unreadable watch.json"})
        return rows
    watches = data.get("watches", []) or []
    if exclude_ids:
        watches = [w for w in watches if w.get("watch_id") not in exclude_ids]
    if approval_ids is not None:
        watches = [w for w in watches if w.get("type") == "approval"
                   and w.get("approval_id") in approval_ids]
    # Disabled connector entries remain stored with unchanged watermarks. Re-enabling a
    # connector resumes from the same point; local schedule/approval watches always run.
    if hasattr(t, "cfg") and hasattr(t.cfg, "checker_enabled"):
        watches = [w for w in watches if t.cfg.checker_enabled(w.get("type", ""))]
    elif not getattr(t, "slack_checkers_enabled", True):
        watches = [w for w in watches if not str(w.get("type", "")).startswith("slack_")]
    if hasattr(t, "checked_entries"):
        t.checked_entries[qid] = {w["watch_id"]: coordinator.generation(w)
                                  for w in watches if w.get("watch_id")}
    # Grouping by slack_ prefix is intentional here: the manifest's upstream field is the
    # declaration, and checker-contract.test.sh asserts the prefix and upstream stay aligned.
    # local (non-slack) first, then slack_ — the ordering that stops a rate-limit skip from
    # short-circuiting a local dirty/approval watch at the array tail.
    # Slack watches then run stalest watermark first. A Slack ratelimit stops the rest of this
    # quest's Slack calls, so a fixed array order starves the same tail watches every tick
    # (a quest with 35 Slack watches left its last ten unchecked for hours). Each clean check
    # advances its watermark and sends that watch to the back, so every watch reaches the
    # front. This is rotate_check_order's guarantee, applied inside a quest. The sort is
    # stable, so ties keep array order and a tick stays replayable.
    order = ([w for w in watches if not str(w.get("type", "")).startswith("slack_")]
             + sorted((w for w in watches if str(w.get("type", "")).startswith("slack_")),
                      key=_watermark_sort_key))
    slack_expected = sum(1 for w in watches if str(w.get("type", "")).startswith("slack_"))
    slack_succeeded = 0
    had_dirty = had_skip = False

    unacked_counts = t._read_json(t.unacked_file, {}) or {}
    if not isinstance(unacked_counts, dict):
        unacked_counts = {}

    held_methods = set()
    for entry in order:
        wid = entry.get("watch_id")
        wtype = entry.get("type", "unknown")
        method = {"slack_dm": "search", "slack_mention": "search",
                  "slack_search": "search"}.get(wtype, wtype) if isinstance(wtype, str) else None
        if method in held_methods:
            continue
        if wtype == "health_issue":
            # These are evaluated once, after current check/recovery evidence is collected.
            continue
        # health for this watch: in_backoff (next_retry_ts still ahead) + consecutive_errors.
        hrec = t.checker_health_json.get(wid) if wid else None
        health = None
        if isinstance(hrec, dict):
            health = dict(hrec)
            health["in_backoff"] = not tick_check.is_due(hrec, t.now_ts)
        unacked = 0
        # Due unless a no-progress backoff window is still open. Mirrors the checker-health
        # in_backoff computation directly above, on purpose: same shape, same failure mode,
        # same reasoning — a repeatedly-failing thing is retried at a decaying rate, never
        # abandoned and never parked for a human.
        unacked_due = True
        if wid:
            urec = unacked_counts.get(f"{qid}|{wid}")
            if isinstance(urec, dict):
                try:
                    unacked = int(urec.get("count", 0))
                except (TypeError, ValueError):
                    unacked = 0
                unacked_due = tick_check.is_due(urec, t.now_ts)
        # `wtype` is read straight from watch.json and names a checker script under
        # checkers/, so a value with a path separator or `..` would escape that dir
        # and run an arbitrary executable. A legitimate watch type is always
        # [a-z0-9_]+ (see checkers/*.py); treat anything else as a missing checker,
        # which routes to the misconfig verdict rather than an exec.
        checker = t.script_dir / "checkers" / f"{wtype}.py"
        checker_exists = (isinstance(wtype, str)
                          and bool(_re.fullmatch(r"[a-z0-9_]+", wtype))
                          and checker.is_file())

        # Structural gates first — exactly the shell's order — and only run the checker once
        # they pass (so a held watch costs nothing and side-effects nothing). Each maps to a
        # classify() verdict, but we decide them inline because whether to EXEC the checker
        # depends on them; classify then owns the result→verdict routing.
        structural = tick_check.structural_verdict(entry, health, unacked, unacked_due,
                                                   t.unacked_promote, checker_exists)
        if structural is not None:
            # A structural gate fired; all of them precede classify's None→error branch, so
            # classify(None) returns exactly that structural verdict (misconfig or in-backoff).
            verdict = structural
        else:
            cp = t.run(t.py(checker, json.dumps(entry)))
            result = _parse_checker((cp.stdout or "").strip())
            verdict = tick_check.classify(result, entry, health=health, unacked=unacked,
                                          unacked_due=unacked_due,
                                          unacked_promote=t.unacked_promote,
                                          error_promote=t.error_promote,
                                          checker_exists=checker_exists)

        v = verdict["verdict"]
        reason = verdict.get("reason", "")

        if v == tick_check.MISCONFIG:
            rows.append({"qid": qid, "status": "misconfig", "watch_id": wid,
                              "type": wtype, "reason": reason,
                              "error": bool(verdict.get("error"))})
            had_skip = True
            # persist the error side effect if this was the error-promotion path
            if verdict.get("error"):
                t.run(t.py(t.helper("ledger", "checker-health.py"), "fail", wid, reason))
            # No-progress no longer reaches here: it backs off forever instead of parking as
            # misconfig, so it never needs to ask a human for anything. The remaining misconfig
            # reasons (bad watch_id, missing checker) are repo defects, not stranded work.
            continue
        if v == tick_check.SKIP:
            # A known Slack throttle holds only this method. Other Slack
            # transients still stop this quest's remaining Slack calls.
            rows.append({"qid": qid, "status": "skip", "watch_id": wid,
                              "type": wtype, "reason": reason, "ratelimited": True})
            had_skip = True
            if str(wtype).startswith("slack_"):
                if "slack ratelimited" in reason:
                    held_methods.add(method)
                    continue
                break
            continue
        if v == tick_check.HOLD:
            # complete=False so the watches_truncated counter (which keys off complete is False)
            # counts held-undrained windows, matching the original shell orchestrator — a hold is by definition an
            # undrained window.
            rows.append({"qid": qid, "status": "hold", "watch_id": wid,
                              "type": wtype, "reason": reason, "complete": False})
            had_skip = True
            if str(wtype).startswith("slack_"):
                slack_succeeded += 1
            continue
        if v == tick_check.BACKOFF:
            rows.append({"qid": qid, "status": "backoff", "watch_id": wid,
                              "type": wtype, "reason": reason, "checked_error": bool(verdict.get("error"))})
            had_skip = True
            if verdict.get("error"):
                t.run(t.py(t.helper("ledger", "checker-health.py"), "fail", wid, reason))
            continue

        # clean or dirty: a successful checker read. Count slack coverage + recover health.
        if str(wtype).startswith("slack_"):
            slack_succeeded += 1
        if wid and wid in t.checker_health_json:
            t.run(t.py(t.helper("ledger", "checker-health.py"), "ok", wid))
            t.log(f"CHECKER RECOVERED: {qid} [{wtype}] {wid}")

        advance_to = verdict.get("advance_to")
        complete = verdict.get("complete", True)
        if v == tick_check.DIRTY:
            row = {"qid": qid, "status": "dirty", "watch_id": wid, "type": wtype,
                   "advance_to": advance_to, "complete": complete, "reason": reason}
            if wtype == "slack_search":
                row["last_checked_ts"] = entry.get("last_checked_ts")
            rows.append(row)
            had_dirty = True
        else:  # CLEAN
            rows.append({"qid": qid, "status": "ok", "watch_id": wid, "type": wtype,
                              "advance_to": advance_to, "complete": complete, "reason": reason})

    if slack_expected > 0 and slack_succeeded == slack_expected:
        rows.append({"qid": qid, "status": "source_recovered", "type": "slack",
                          "reason": "all Slack watches checked successfully"})
    if not had_dirty and not had_skip:
        rows.append({"qid": qid, "status": "clean", "reason": "all_checks_passed"})
    return rows


def _parse_checker(raw):
    """Two accepted shapes: one line of result.py JSON, or legacy `count|preview`. Returns the
    dict tick_check.classify expects, or None if unparseable (classify routes None → error)."""
    if not raw:
        return {"outcome": "error", "preview": "checker produced no output"}
    if raw.lstrip().startswith("{"):
        try:
            d = json.loads(raw)
        except ValueError:
            return {"outcome": "error", "preview": "malformed checker json"}
        reason = d.get("reason") or ""
        preview = d.get("preview") or ""
        if reason:
            preview = f"{preview} — {reason}" if preview else reason
        d["preview"] = preview
        return d
    # legacy count|preview
    count, _, preview = raw.partition("|")
    try:
        n = int(count)
        return {"outcome": "dirty" if n > 0 else "clean", "count": n, "preview": preview}
    except ValueError:
        # a bare word like "error|..." — treat the head as the outcome
        return {"outcome": count, "preview": preview}


# The tick's connectivity precondition. Probed against the API the configured worker backend
# actually needs, not a generic ping target: a captive-portal wifi that resolves and routes but
# cannot reach the model API is, for our purposes, offline, and a generic probe would call it
# online. Keyed by YAAS_AGENT because this repo also dispatches to Codex and Cursor, and
# probing Anthropic on a Codex host would freeze a perfectly healthy system.
NETWORK_PROBE_HOSTS = {
    "claude": "api.anthropic.com",
    "codex":  "chatgpt.com",
    "cursor": "api2.cursor.sh",
}
NETWORK_PROBE_DEFAULT = "api.anthropic.com"
NETWORK_PROBE_PORT    = 443
NETWORK_PROBE_TIMEOUT = 3.0


def network_probe_host(t):
    """Which host this tick's connectivity depends on. `YAAS_NETWORK_PROBE_HOST` overrides,
    for a deployment behind a proxy or a backend this map does not know about."""
    override = str(t.cfg.env.get("YAAS_NETWORK_PROBE_HOST", "")).strip()
    if override:
        return override
    return NETWORK_PROBE_HOSTS.get(str(t.agent).strip().lower(), NETWORK_PROBE_DEFAULT)


def _probe_network(t, host):
    """True if a TCP connection to the worker backend's API can be opened right now.

    FAILS OPEN on anything that is not unambiguously a network failure. A probe that wrongly
    reports "offline" silently stops the entire orchestrator, which is far worse than the
    wasted dispatch it exists to prevent. So only DNS-resolution failure, connection refusal /
    unreachability, and timeout count as offline; every other OSError (fd exhaustion, a
    sandbox denial, anything else local) is treated as "probe inconclusive, carry on".

    Bounded by a watchdog thread rather than by the socket timeout alone, because
    `create_connection` resolves the name BEFORE the timeout applies to anything — a stalled
    resolver would otherwise hang the tick well past NETWORK_PROBE_TIMEOUT. A probe that does
    not answer in time is inconclusive, so it too fails open.
    """
    if str(t.cfg.env.get("YAAS_SKIP_NETWORK_PROBE", "")).strip() == "1":
        return True

    verdict = {}

    def probe():
        try:
            with socket.create_connection((host, NETWORK_PROBE_PORT), NETWORK_PROBE_TIMEOUT):
                verdict["online"] = True
        except (socket.gaierror, socket.timeout, TimeoutError, ConnectionError) as e:
            verdict["online"] = False
            verdict["why"] = f"{type(e).__name__}: {e}"
        except OSError as e:
            # Unreachable network/host is a real offline signal; anything else local is not.
            if e.errno in (errno.ENETDOWN, errno.ENETUNREACH, errno.EHOSTDOWN,
                           errno.EHOSTUNREACH, errno.ENETRESET):
                verdict["online"] = False
                verdict["why"] = f"{type(e).__name__}: {e}"
            else:
                verdict["online"] = True
        except Exception:
            verdict["online"] = True

    th = threading.Thread(target=probe, daemon=True)
    th.start()
    th.join(NETWORK_PROBE_TIMEOUT + 1.0)
    if "online" not in verdict:
        return True  # watchdog fired: inconclusive, fail open
    if not verdict["online"]:
        t.log(f"network probe {host}:{NETWORK_PROBE_PORT} failed — {verdict.get('why', '')}")
    return verdict["online"]


def have_network(t):
    primary = network_probe_host(t)
    if _probe_network(t, primary):
        return True
    if t.cfg.env.get("YAAS_NETWORK_PROBE_HOST", "").strip():
        return False
    # A single provider outage should not suppress another backend or local checks.
    alternate = "slack.com" if t.slack_checkers_enabled else next(
        (host for host in NETWORK_PROBE_HOSTS.values() if host != primary), primary)
    if not _probe_network(t, alternate):
        return False
    t.offline_host = primary
    t.event({"event": "gate_provider_offline", "host": primary})
    return True


def _write_json_atomic(path, data):
    """Replace one JSON document without exposing a partially-written file."""
    try:
        tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
        tmp.write_text(json.dumps(data, indent=2) + "\n")
        os.replace(tmp, path)
        return True
    except OSError:
        return False


def _legacy_bootstrap_watch(watch):
    """Match only the exact placeholder emitted by the old dashboard endpoint."""
    return (isinstance(watch, dict)
            and watch.get("type") == "schedule"
            and "cron" not in watch
            and bool(watch.get("next_fire_ts"))
            and watch.get("reason") == LEGACY_BOOTSTRAP_REASON)


def _clear_bootstrap_flag(t, qid, meta, quest_dir=None):
    updated = dict(meta)
    updated.pop("sidequestor_bootstrap", None)
    quest_dir = quest_dir or (t.quests_dir / qid)
    if not _write_json_atomic(quest_dir / "meta.json", updated):
        t.log(f"BOOTSTRAP STATE WRITE FAILED: {qid} — flag retained")
        return False
    return True


def prepare_bootstrap_quests(t, quest_dirs):
    """Return active quest IDs that need the synthetic bootstrap dispatch.

    The old dashboard used `requires_initial_run` plus a specially-worded one-shot
    schedule. Migrate only that exact shape (or its already-retired empty form); never
    infer bootstrap intent from an arbitrary one-shot schedule.
    """
    pending = set()
    for quest_dir in quest_dirs:
        qid = quest_dir.name
        meta_path = quest_dir / "meta.json"
        watch_path = quest_dir / "watch.json"
        meta = t._read_json(meta_path, None)
        watch_doc = t._read_json(watch_path, None)
        if not isinstance(meta, dict) or not isinstance(watch_doc, dict):
            continue
        watches = watch_doc.get("watches")
        if not isinstance(watches, list):
            continue

        if meta.get("requires_initial_run") is True:
            legacy = [w for w in watches if _legacy_bootstrap_watch(w)]
            if legacy or not watches:
                remaining = [w for w in watches if not _legacy_bootstrap_watch(w)]
                if remaining != watches:
                    updated_watch = dict(watch_doc)
                    updated_watch["watches"] = remaining
                    if not _write_json_atomic(watch_path, updated_watch):
                        t.log(f"BOOTSTRAP MIGRATION FAILED: {qid} — watch file unchanged")
                        continue
                    watches = remaining
                updated_meta = dict(meta)
                updated_meta.pop("requires_initial_run", None)
                if not watches:
                    updated_meta["sidequestor_bootstrap"] = True
                if not _write_json_atomic(meta_path, updated_meta):
                    t.log(f"BOOTSTRAP MIGRATION FAILED: {qid} — metadata unchanged")
                    continue
                meta = updated_meta
                t.log(f"BOOTSTRAP MIGRATED: {qid} — removed legacy placeholder schedule")
                t.event({"event": "bootstrap_migrated", "quest": qid})

        if meta.get("sidequestor_bootstrap") is not True:
            continue
        # Do not clear the flag just because a watch appeared. The worker may have crashed
        # or acked blocked after a partial append. commit_bootstrap() requires both the
        # manifest acknowledgment and durable activation evidence from the same dispatch.
        pending.add(qid)
    return pending


def bootstrap_result(t, qid):
    """Create the synthetic dirty row, respecting the normal no-progress backoff."""
    counts = t._read_json(t.unacked_file, {}) or {}
    rec = counts.get(f"{qid}|{BOOTSTRAP_ITEM_ID}") if isinstance(counts, dict) else None
    if isinstance(rec, dict) and not tick_check.is_due(rec, t.now_ts):
        return {"qid": qid, "status": "backoff", "watch_id": BOOTSTRAP_ITEM_ID,
                "type": BOOTSTRAP_ITEM_TYPE, "reason": "bootstrap retry backoff"}
    return {"qid": qid, "status": "dirty", "watch_id": BOOTSTRAP_ITEM_ID,
            "type": BOOTSTRAP_ITEM_TYPE, "advance_to": None, "complete": True,
            "reason": "quest requires bootstrap setup"}


BUSY_POLL_SECONDS = 20

REVIEW_POLL_SECONDS = 1.0


def take_review_wake(t):
    # Consume before reading the durable ledger so a concurrent review wakes us again.
    try:
        (t.manifest_dir / "review.wake").unlink()
        return True
    except (OSError, AttributeError):
        return False


def approval_items(t):
    ledger = t._read_json(t.approvals_file, {}) if hasattr(t, "approvals_file") else {}
    items = ledger.get("items") if isinstance(ledger, dict) else None
    if not isinstance(items, list):
        return {}
    return {i["id"]: i for i in items if isinstance(i, dict) and isinstance(i.get("id"), str)
            and isinstance(i.get("target", {}), dict)
            and i.get("target", {}).get("action") != "sidequestor_upgrade"}


def reviewed_quests(t, *, armable=()):
    reviewed = {}
    for aid, item in approval_items(t).items():
        qid = item.get("quest_id")
        if isinstance(qid, str) and item.get("status") == "reviewed" and item.get("reviewed_at"):
            if (qid in armable and item.get("action_type") == "manual_instruction"
                    and item.get("watch_armed") is not True):
                # Only the tick owner may append these watches. A failed arm leaves
                # the durable instruction pending for the normal startup sweep.
                try:
                    t.run(t.py(t.helper("ledger", "approval-helper.py"), "arm", aid))
                except (OSError, subprocess.SubprocessError):
                    continue
            reviewed.setdefault(qid, set()).add(aid)
    return reviewed


def live_dirty(t, target, rows):
    """Resource locks serialize shared approvals, but queued checker results can age."""
    from datetime import datetime, timezone
    items = None
    for row in rows:
        if row["status"] != "dirty":
            continue
        if row.get("type") == "approval":
            if items is None:
                items = approval_items(t)
            entry = t.checked_entries.get(target, {}).get(row["watch_id"], {})
            item = items.get(entry.get("approval_id"), {})
            if (item.get("quest_id") and item["quest_id"] != target) or not (
                    item.get("status") in ("reviewed", "needs_reply")
                    or approval_state.is_stalled(item, datetime.now(timezone.utc))):
                continue
        yield dirty_move(row)


def _dispatch_when_registered(admission, run, target, timeout, worker):
    # ThreadPoolExecutor can queue work before thread creation raises.
    if admission.result():
        return dispatch_one(run, target, timeout, run.dirty_watches, worker=worker)


def stream_phase(t, checkable):
    """One lease owner checks gates, admits jobs and commits completed futures."""
    width = coordinator.slots(t)
    computed, running, ready = {}, {}, {}
    t.stream_seen = set()
    t.event({"event": "stream_started", "slots": width})
    t.stream_exit = 0
    t.stream_count = 0
    t.stream_start = None
    group = f"{os.getpid()}-{time.time_ns()}"
    began = time.monotonic()
    next_poll = began + BUSY_POLL_SECONDS
    probe = 0

    initial = set(checkable)
    pending = list(checkable)
    take_review_wake(t)
    priority = reviewed_quests(t, armable=initial)
    refresh = priority.keys() & initial
    early = {}
    partial_launches = set()
    launched_approvals = set()
    wake_next = False
    woke = False

    def snapshot():
        if not hasattr(t, "manifest_dir"):
            return
        now = time.monotonic()
        _write_json_atomic(t.manifest_dir / "scheduler.json", {
            "tick": getattr(t, "now_utc", None), "slots": width,
            "remaining_checks": len(initial), "total_checks": len(checkable),
            "active": [{"target": q, "run_id": r.claim_id, "started_at": r.started_at,
                        "wait_ms": r.ready_ms} for r, q in running.values()],
            "queue": [{"target": q, "since": round(time.time() - (now - at), 3)}
                      for q, at in ready.items()]})

    def read(qid, exclude_ids=()):
        reader = copy.copy(t)
        reader.checked_entries = {}
        rows = (check_quest(reader, qid, exclude_ids=exclude_ids) if exclude_ids
                else check_quest(reader, qid))
        return rows, reader.checked_entries

    def receive(qid, rows, entries):
        nonlocal wake_next
        if qid in partial_launches and any(
                r["status"] == "dirty" and r.get("watch_id") not in early[qid][1] for r in rows):
            # A sibling became dirty after admission. Keep its cursor and skip the
            # idle pause, without starting a second worker in this scan.
            wake_next = True
        # A full reader may have started before the new watch existed. Overlay
        # only the locally checked IDs, retaining every sibling and generation.
        if qid in early:
            local, generations = early[qid]
            rows = [r for r in rows if r.get("watch_id") not in generations] + local
            entries.setdefault(qid, {}).update(generations)
            if any(r["status"] not in ("ok", "clean", "source_recovered") for r in rows):
                rows = [r for r in rows if r["status"] != "clean"]
        t.checked_entries.update(entries)
        computed[qid] = rows
        if qid not in t.stream_seen and any(r["status"] == "dirty" for r in rows):
            ready.setdefault(qid, time.monotonic())

    def refresh_reviews(qid):
        reader = copy.copy(t)
        reader.checked_entries = {}
        rows = check_quest(reader, qid, approval_ids=priority[qid])
        entries = reader.checked_entries.get(qid, {})
        if not entries:
            return
        early[qid] = ([r for r in rows if r["status"] != "clean"], entries)
        receive(qid, computed.get(qid, []), {qid: dict(t.checked_entries.get(qid, {}))})

    def reactions():
        try:
            check_reactions(t)
        except Exception as exc:
            failed("reactions", exc)
            return
        if t.reactions_dirty and "reactions" not in t.stream_seen:
            ready["reactions"] = time.monotonic()

    def failed(target, exc):
        t.stream_exit = 8
        t.log(f"Stream deferred {target}: {type(exc).__name__}")
        t.event({"event": "gate_stream_failure", "target": target, "error": type(exc).__name__})

    def explain_hold(run, target, reason):
        # The tick lock excludes release. Never create a missing claim or replace
        # a different run. A failed annotation leaves the original hold intact.
        path = coordinator.claim_file(run, target)
        expected = {"target": target, "run_id": run.claim_id}
        try:
            if reason in coordinator.HOLD_REASONS and run._read_json(path, None) == expected:
                _write_json_atomic(path, dict(expected, reason=reason))
        except (OSError, ValueError, TypeError):
            # Hold reporting must never prevent the existing failure handling.
            pass

    def finish(future, run, target):
        try:
            future.result()
        except Exception as exc:
            # A failed supervisor cannot establish whether an external write landed.
            # Release only a proven pre-launch failure. Keep the original claim otherwise.
            failed(target, exc)
            run.dispatch_exit = 8
            run.dispatch_last_error = f"Worker supervision failed ({type(exc).__name__})"
            if target != "reactions":
                if run.dispatch_launch_failed:
                    coordinator.claim_file(run, target).unlink(missing_ok=True)
                else:
                    explain_hold(run, target, "supervision")
                    coordinator.held(run, target)
            try:
                system_health.dispatch_result(run, target)
            except Exception as health_error:
                t.log(f"DISPATCH HEALTH SYNC FAILED — {health_error}")
            return
        if run.dispatch_exit:
            t.stream_exit = run.dispatch_exit
        if target == "reactions":
            commit_reactions(run)
            t.reactions_dirty = t.pending_reactions.exists()
            if not t.reactions_dirty and not run.dispatch_exit:
                t.stream_seen.discard("reactions")
        else:
            try:
                commit_quest(run, target, run.dirty_watches)
            except Exception:
                explain_hold(run, target, "commit_error")
                raise
            # A crash, invalid ledger or stale generation needs reconciliation.
            if run.settled or run.dispatch_launch_failed:
                coordinator.claim_file(run, target).unlink()
            else:
                explain_hold(run, target, run.hold_reason)
                coordinator.held(run, target)
        try:
            system_health.dispatch_result(run, target)
        except Exception as exc:
            t.log(f"DISPATCH HEALTH SYNC FAILED — {exc}")

    admitting = None

    def launch(pool):
        nonlocal admitting
        for target in sorted(ready, key=lambda q: (q != "reactions", q not in priority)):
            admitting = target
            if target != "reactions" and sum(q != "reactions" for _, q in running.values()) >= width:
                return
            active = [job[0] for job in running.values()]
            keys = coordinator.resources(t, target)
            if any(not keys.isdisjoint(r.keys) for r in active):
                continue
            detected = ready.pop(target)
            t.stream_seen.add(target)
            run = coordinator.isolate(t, t.dispatched)
            run.env.pop("SQ_READ_METRICS", None)
            run.group_id = group
            run.keys = keys
            run.dirty_quests = []
            run.dirty_watches = list(live_dirty(run, target, computed.get(target, [])))
            if target != "reactions" and not run.dirty_watches:
                continue
            run.dirty_quests = [target] if target != "reactions" else []
            run.results = computed.get(target, [])
            if target != "reactions":
                if not (t.quests_dir / target / "meta.json").is_file():
                    continue
                if target not in initial and target not in record_thread_activity(run):
                    retire_quest(run, t.quests_dir / target)
                doc = t._read_json(t.quests_dir / target / "watch.json", None)
                if not doc or not coordinator.current(run, target, doc, [w["watch_id"] for w in run.dirty_watches]):
                    t.log(f"Stale dispatch deferred for {target}")
                    continue
            if budget_exceeded(run, [target], [target]):
                continue
            if tick_dispatch.needs_slack(target, run.dirty_watches) and not slack_health_ok(run):
                t.event({"event": "gate_slack_down", "targets": [target], "still_dispatched": []})
                continue
            spent = int(time.monotonic() - t.stream_start) if t.stream_start else 0
            worker = eligible_worker(run, target, run.dirty_watches, spent, t.stream_count)
            if worker is None:
                continue
            run.reserved = coordinator.reservation(t, active, width + 1)
            if run.reserved < 1:
                t.event({"event": "gate_reservation_deferred", "target": target})
                continue
            now = time.monotonic()
            timeout = min(t.worker_timeout, t.tick_budget - math.ceil(now - (t.stream_start or now)))
            if timeout < t.min_slice:
                continue
            if target != "reactions":
                approval_ids = {run.checked_entries[target][w["watch_id"]]["approval_id"]
                                for w in run.dirty_watches if w["type"] == "approval"}
                if approval_ids and (approval_ids & launched_approvals or
                                     list(live_dirty(run, target, run.results)) != run.dirty_watches):
                    continue
                if not coordinator.hold(run, target):
                    continue
            admission = Future()
            try:
                future = pool.submit(_dispatch_when_registered, admission, run, target, timeout, worker)
                running[future] = run, target
            except BaseException:
                admission.set_result(False)
                if target != "reactions":
                    coordinator.claim_file(run, target).unlink(missing_ok=True)
                raise
            try:
                if target != "reactions":
                    if target in initial and target in early:
                        partial_launches.add(target)
                    launched_approvals.update(approval_ids)
                    t.stream_count += 1
                t.stream_start = t.stream_start or now
                t.dispatched += 1
                launched = time.monotonic()
                run.started_at = _now_utc()
                run.ready_ms = round((launched - detected) * 1000)
                t.event({"event": "gate_dispatch", "targets": [target], "dirty_watches": run.dirty_watches,
                         "ts": run.started_at, "ready_ms": run.ready_ms,
                         "tick_to_launch_ms": round((launched - began) * 1000), "active": len(active)+1})
            finally:
                # A logging error must not strand a registered worker.
                admission.set_result(True)

    if t.slack_checkers_enabled and t.pending_reactions.exists():
        t.reactions_dirty = True
        ready["reactions"] = began
    else:
        reactions()
    with ThreadPoolExecutor(max_workers=max(1, t.max_parallel)) as readers, ThreadPoolExecutor(max_workers=width + 1) as workers:
        checks = {}
        while pending or checks or running or ready:
            for future in list(running):
                if future.done():
                    run, target = running.pop(future)
                    try:
                        finish(future, run, target)
                    except Exception as exc:
                        failed(target, exc)
            for future in list(checks):
                if future.done():
                    qid = checks.pop(future)
                    if qid in initial:
                        initial.remove(qid)
                        if not initial:
                            t.event({"event": "stream_checks_complete", "ts": _now_utc(),
                                     "elapsed_ms": round(1000 * (time.monotonic() - began))})
                    try:
                        receive(qid, *future.result())
                    except Exception as exc:
                        failed(qid, exc)
                        receive(qid, [{"qid": qid, "status": "skip", "reason": "checker exception"}], {})
            if woke or take_review_wake(t):
                woke = False
                priority = reviewed_quests(t, armable=set(checkable) - t.stream_seen)
                for q in priority.keys() & set(checkable):
                    if q in t.stream_seen:
                        wake_next = True
                    else:
                        refresh.add(q)
            for q in sorted(refresh):
                refresh.remove(q)
                if q in priority and q not in t.stream_seen:
                    try:
                        refresh_reviews(q)
                    except Exception as exc:
                        failed(q, exc)
            # Bound submissions so a newly approved quest can take the next reader.
            pending.sort(key=lambda q: q not in priority)
            while pending and len(checks) < max(1, t.max_parallel):
                q = pending.pop(0)
                exclude = tuple(early[q][1]) if q in early else ()
                checks[readers.submit(read, q, exclude)] = q
            now = time.monotonic()
            if now >= next_poll and (checks or running) and t.slack_checkers_enabled:
                if "reactions" not in t.stream_seen and not t.reactions_dirty:
                    reactions()
                # Recheck a complete, previously clean quest while workers drain.
                if not checks and t.stream_count < t.max_fanout:
                    candidates = [q for q in checkable if q not in t.stream_seen and q not in ready
                                  and any(row["status"] == "clean" for row in computed[q])
                                  and any(str(row.get("type")).startswith("slack_") for row in computed[q])]
                    if candidates:
                        q = candidates[probe % len(candidates)]
                        probe += 1
                        checks[readers.submit(read, q)] = q
                next_poll = time.monotonic() + BUSY_POLL_SECONDS
            try:
                launch(workers)
            except Exception as exc:
                failed(admitting, exc)
                ready.pop(admitting, None)
                t.stream_seen.add(admitting)
            snapshot()
            if checks or running:
                # Only stat the wake file on timeout. Do not rewrite scheduler.json
                # or trigger network checks on the local wake cadence.
                while True:
                    timeout = REVIEW_POLL_SECONDS
                    if t.slack_checkers_enabled:
                        timeout = min(timeout, max(0, next_poll-time.monotonic()))
                    done, _ = wait(set(checks) | set(running), return_when=FIRST_COMPLETED,
                                   timeout=timeout)
                    woke = take_review_wake(t)
                    if done or woke or (t.slack_checkers_enabled and time.monotonic() >= next_poll):
                        break
    if wake_next:
        try:
            (t.manifest_dir / "review.wake").touch()
        except OSError:
            pass
    if t.dispatched:
        t._bump_state(**{"runs_dispatched+": 1, "last_dispatch_utc": _now_utc()})
    return computed


def check_phase(t, checkable, quest_dirs, unreadable, bootstrap_quests):
    computed = {}
    streaming = hasattr(t, "checked_entries") and not system_health.harness_problem(t.env)
    if streaming:
        computed = stream_phase(t, checkable)
    elif checkable:
        with ThreadPoolExecutor(max_workers=max(1, t.max_parallel)) as pool:
            for qid, rows in zip(checkable, pool.map(lambda q: check_quest(t, q), checkable)):
                computed[qid] = rows
    # Reassemble in the original quest_dirs order (unreadable skips interleaved where they
    # belong), so t.results — and every log/diff built from it — is deterministic regardless
    # of which checker finished first.
    for qd in quest_dirs:
        qid = qd.name
        if qid in unreadable:
            t.results.append({"qid": qid, "status": "misconfig",
                              "reason": "watch.json missing or invalid; watch IDs could not be ensured; watermark held"})
        elif qid in bootstrap_quests:
            t.results.append(bootstrap_result(t, qid))
        else:
            t.results.extend(computed.get(qid, []))

    if not streaming:
        check_reactions(t)


def check_reactions(t):
    # ── Global reaction sweep ───────────────────────────────────────────────────
    # Reactions use the same local Slack adapter as slack_* checkers. When that adapter
    # is intentionally disabled, leave any existing pending file untouched and quiet; it
    # can resume if the adapter is re-enabled.
    if t.slack_checkers_enabled:
        cutoff = time.strftime("%Y-%m-%d", time.gmtime(t.now_ts - 60 * 86400))
        cp = t.run(t.py(t.helper("checkers", "reactions.py"), t.mcp_call, cutoff,
                        str(t.repo_root), str(t.pending_reactions)))
        react_out = (cp.stdout or "") + (cp.stderr or "")
        if cp.returncode != 0:
            # The first stdout line is a generic marker. Never log raw adapter output.
            detail = polling_metrics.reaction_reason(cp.returncode, cp.stderr)
            t.log(f"REACTIONS sweep incomplete (non-fatal) "
                  f"(exit {cp.returncode}{': ' + detail[:200] if detail else ''})")
            t.event({"event": "gate_reactions_checker_failed",
                     "exit_code": cp.returncode, "detail": detail[:500]})
            t.reaction_check_error = detail[:500] or f"Reaction checker exited {cp.returncode}"
        else:
            t.reaction_check_ok = True
        if "REACTIONS_TRUNCATED=1" in react_out:
            t.log("REACTIONS TRUNCATED — the emoji search hit its page cap; older reacted messages were not seen.")
            t.event({"event": "gate_watch_backlog", "quest": "reactions",
                     "reason": "reaction search truncated at page cap"})
        if t.pending_reactions.exists():
            t.reactions_dirty = True
            t.log(f"DIRTY: reactions — pending in {t.pending_reactions}")


def run_tick(t):
    """The whole tick after config is loaded. Returns the process exit code."""
    # tick start stamp (health-monitor watches started-vs-completed)
    t._bump_state(tick_started_utc=t.now_utc)

    cp = t.run(t.py(t.helper("ledger", "approval-helper.py"), "ensure-inbox"))
    if cp.returncode != 0:
        t.log(f"INBOX RECOVERY FAILED — {(cp.stderr or '').strip()[:300]}")
    for check in (system_health.sync_updates, system_health.preflight):
        try:
            check(t)
        except Exception as exc:
            t.log(f"SYSTEM REVIEW SYNC FAILED [{check.__name__}] — {exc}")

    # Dashboard instructions are written to the approval ledger immediately, even
    # while a previous tick owns the global lock. Arm their watches only now, under
    # this tick's lock, so no concurrent watermark/housekeeping write can erase an
    # append made from the dashboard process.
    cp = t.run(t.py(t.helper("ledger", "approval-helper.py"),
                    "arm-pending-instructions"))
    if cp.returncode != 0:
        t.log(f"MANUAL QUEUE ARM FAILED — {(cp.stderr or cp.stdout or '').strip()[:300]}")

    # Nothing this tick does works without a network, and everything it does when the network
    # is missing is harmful: checkers fail, dispatches burn ~3 minutes each reaching nothing,
    # and every dispatched watch takes a no-progress strike it did not earn. So the offline
    # case is a SKIP, not a failure — the tick simply does not happen, exactly as if launchd
    # had not fired. Nothing is checked, nothing is dispatched, no counter moves, and the next
    # scheduled tick tries again. A laptop that loses wifi for an hour therefore comes
    # back with its state untouched rather than with an hour of accumulated backoff.
    if not have_network(t):
        t.log("OFFLINE — no network; skipping this tick entirely (no checks, no dispatch).")
        t.event({"event": "gate_tick_offline", "probe": f"{network_probe_host(t)}:{NETWORK_PROBE_PORT}"})
        t.slog("Run OK — offline, tick skipped (will retry).")
        t._bump_state(**{"runs_offline+": 1})
        return 0

    if t.slack_checkers_enabled:
        try:
            reaction_lifecycle.Lifecycle(t.repo_root, t.env).recover()
            reaction_lifecycle.kick(t.repo_root, t.env)
        except Exception as exc:
            t.log(f"REACTION STATUS RECOVERY FAILED — {type(exc).__name__}: {exc}")

    quest_dirs = sorted(d for d in t.quests_dir.iterdir()
                        if d.is_dir()) if t.quests_dir.is_dir() else []
    quest_count = len(quest_dirs)
    t.log(f"Triage starting. Active quests: {quest_count}")
    apply_queued_retirements(t, quest_dirs)

    # Bootstrap is quest state, not a fake schedule. Reconcile the one legacy dashboard
    # shape under the tick lock, then keep pending bootstrap quests out of ordinary checker
    # dispatch until the dedicated worker has installed a real watch.
    bootstrap_quests = prepare_bootstrap_quests(t, quest_dirs)

    # NOTE: zero active quests does NOT mean the tick is idle — the global reaction
    # sweep (below) is independent of quests. Returning here would silently stop the
    # bot from ever answering an emoji-triggered message whenever no quest is active.
    # With an empty quest_dirs the check block below is a natural no-op, so we fall
    # through to the reaction sweep and the normal dispatch decision.

    # Ensure watch_ids (migrate legacy files); a failure marks the quest unreadable.
    unreadable = set()
    for qd in quest_dirs:
        qid = qd.name
        watch = qd / "watch.json"
        if not watch.exists():
            continue
        cp = t.run(t.py(t.helper("ledger", "ensure-watch-ids.py"), qid, str(watch)))
        if cp.returncode != 0:
            unreadable.add(qid)
            t.log(f"SKIP: {qid} — invalid watch.json; watch IDs could not be ensured")
            t.event({"event": "gate_quest_unreadable", "quest": qid,
                     "reason": "invalid watch.json; watch IDs could not be ensured"})

    # ── Check every quest, a few at a time ──────────────────────────────────────
    # Bounded concurrency (YAAS_TRIAGE_MAX_PARALLEL, default 1) is the peak number of
    # concurrent quest checks. The low default is deliberate: burst concurrency is what trips
    # Slack's rate-limit detection. Each check_quest RETURNS its rows,
    # which we reassemble in the original quest order so t.results — and therefore analyze() —
    # is deterministic regardless of which checker finished first. The dispatch order is
    # separately re-sorted anyway, so ordering here is about a stable log/diff, not correctness.
    checkable = [qd.name for qd in quest_dirs
                 if qd.name not in unreadable and qd.name not in bootstrap_quests]
    # Fairness rotation for the CHECK phase. The Slack budget runs out partway through a
    # tick, and with a fixed (alphabetical) order the same tail loses every time: a quest
    # can be rate-limited on every single tick purely for sorting last.
    # Rotating the START each tick spreads that loss, so a quest waits a few ticks instead
    # of forever. Execution order only — results are reassembled in quest_dirs order below,
    # so every log, diff and golden stays deterministic.
    st0 = t._read_json(t.triage_state, {}) or {}
    check_cursor = st0.get("check_cursor", 0) if isinstance(st0, dict) else 0
    checkable, next_check_cursor = tick_check.rotate_check_order(checkable, check_cursor)
    # Persist BEFORE the checks, not after: a tick killed mid-check (watchdog, reboot, the
    # flock being stolen) would otherwise replay the same starting point next time and the
    # rotation would silently stop rotating for exactly the quests it exists to protect.
    if checkable:
        t._bump_state(check_cursor=next_check_cursor)
    coordinator.prepare(t, checkable)
    with polling_metrics.measure(t):
        check_phase(t, checkable, quest_dirs, unreadable, bootstrap_quests)

    harness_problem = None
    try:
        harness_problem = system_health.collect(t)
    except Exception as exc:
        t.log(f"HEALTH REVIEW SYNC FAILED — {exc}")
    analyze(t)

    # ── Advance clean watch watermarks ──────────────────────────────────────────
    clean_by_quest = {}
    for w in t.clean_watches:
        clean_by_quest.setdefault(w["quest_id"], []).append(
            {"watch_id": w["watch_id"], "advance_to": w.get("advance_to")})
    for qid, moves in clean_by_quest.items():
        advance_watches(t, qid, moves)

    activity_write_failures = record_thread_activity(t)

    # ── Update check-phase counters + housekeeping ──────────────────────────────
    dirty_count = len(t.dirty_quests)
    clean_count = sum(1 for r in t.results if r["status"] == "clean")
    skipped_count = len(t.skipped_quests)
    watches_skipped = sum(1 for r in t.results
                          if r["status"] in ("skip", "misconfig", "backoff", "hold"))
    watches_misconfigured = sum(1 for r in t.results if r["status"] == "misconfig")
    watches_backoff = sum(1 for r in t.results if r["status"] == "backoff")
    watches_truncated = sum(1 for r in t.results
                            if r["status"] in ("dirty", "hold") and r.get("complete") is False)
    t._bump_state(**{"runs_total+": 1, "quests_checked": quest_count,
                     "quests_dirty": dirty_count, "quests_clean": clean_count,
                     "quests_skipped": skipped_count, "watches_skipped": watches_skipped,
                     "watches_misconfigured": watches_misconfigured,
                     "watches_in_backoff": watches_backoff,
                     "watches_truncated": watches_truncated,
                     # A current snapshot lets the dashboard clear a warning as soon as a
                     # watch recovers. Recent run-log events alone linger after recovery.
                     "watch_issues": [
                         {"quest": r["qid"], "watch_id": r.get("watch_id"),
                          "type": r.get("type"), "status": r["status"],
                          "error": bool(r.get("error")),
                          "reason": r.get("reason", "")}
                         for r in t.results
                         if r["status"] == "misconfig"
                         or (r["status"] == "skip" and r.get("ratelimited"))
                     ]})
    housekeep(t, quest_dirs, skip_quests=activity_write_failures)

    if harness_problem:
        t.log(f"HARNESS UNAVAILABLE — {harness_problem}; review recovery steps in Inbox.")
        return 0

    # ── Decide: idle? ────────────────────────────────────────────────────────────
    if dirty_count == 0 and not t.reactions_dirty and not getattr(t, "stream_seen", None):
        t.event({"event": "gate_idle", "quests_checked": quest_count,
                 "quests_skipped": skipped_count, "watches_skipped": watches_skipped,
                 "watches_misconfigured": watches_misconfigured,
                 "watches_in_backoff": watches_backoff, "watches_truncated": watches_truncated})
        t._bump_state(**{"runs_idle+": 1})
        t.log(f"IDLE — {quest_count} quest(s) checked, 0 dirty, {skipped_count} fully skipped "
              f"quest(s), {watches_skipped} held watch(es). Watermarks advanced where safe.")
        t.slog(f"Run OK — idle. {quest_count} quest(s) swept, 0 activity.")
        return getattr(t, "stream_exit", 0)

    # ── Build the dispatch target list (sorted quests + optional 'reactions') ──
    # Appended here for a stable, sorted target list; the dispatch loop moves it to the
    # FRONT after the fairness rotation, because a reaction is the one target a human is
    # actively waiting on. See the reordering below.
    seen = getattr(t, "stream_seen", set())
    dispatch_targets = sorted(q for q in t.dirty_quests if q not in seen)
    if t.reactions_dirty and "reactions" not in seen:
        dispatch_targets.append("reactions")
    if not dispatch_targets:
        return getattr(t, "stream_exit", 0)
    targets_json = dispatch_targets

    if t.env.get("DRY_RUN", "0") == "1":
        t.event({"event": "gate_dirty_dry_run", "targets": targets_json,
                 "dirty_watches": t.dirty_watches})
        t.log(f"DRY_RUN=1 — would dispatch for {' '.join(dispatch_targets)}.")
        t.slog(f"[DRY RUN] Would dispatch worker for: {' '.join(dispatch_targets)}")
        return 0

    # ── Budget gate ──────────────────────────────────────────────────────────────
    if budget_exceeded(t, dispatch_targets, targets_json):
        return 0

    # ── Pre-dispatch Slack health gate (per target) ────────────────────────────────
    needs_any = any(tick_dispatch.needs_slack(x, t.dirty_watches) for x in dispatch_targets)
    if needs_any and not slack_health_ok(t):
        kept, gated = tick_dispatch.slack_gate(dispatch_targets, False, t.dirty_watches)
        t.event({"event": "gate_slack_down", "targets": gated, "still_dispatched": kept})
        if not kept:
            t.log(f"SLACK DOWN — every dirty target needs Slack {gated}. Skipping dispatch.")
            t.slog("Run OK — Slack unreachable, dispatch skipped (will retry).")
            return 0
        t.log(f"SLACK DOWN — gating {gated}; still dispatching {kept}.")
        dispatch_targets = kept
        targets_json = kept

    # ── Dispatch ──────────────────────────────────────────────────────────────────
    rc = dispatch_loop(t, dispatch_targets, targets_json)
    # Commits can recreate a counter for a watch housekeep retired earlier in this tick, or
    # the worker may have closed a quest; sweep again so the tick ends with no orphans.
    prune_unacked(t, sorted(d for d in t.quests_dir.iterdir() if d.is_dir())
                  if t.quests_dir.is_dir() else [])
    return rc


def dirty_move(r):
    return {"quest_id": r["qid"], "watch_id": r["watch_id"], "type": r["type"],
                                    "checker_outcome": "dirty", "advance_to": r.get("advance_to"),
                                    "complete": r.get("complete") is not False,
                                    **({"last_checked_ts": r.get("last_checked_ts")}
                                       if r["type"] == "slack_search" else {})}


def analyze(t):
    """Fold the per-watch rows into dirty/clean/skipped sets + the dirty/clean watch records,
    emitting the same run-log events (gate_watch_backlog, gate_watch_misconfigured) as the shell.
    Mirrors the original shell orchestrator's analyze while-loop."""
    for r in t.results:
        status, qid = r["status"], r["qid"]
        if status == "ok":
            if r.get("complete") is not False:
                t.clean_watches.append({"quest_id": qid, "watch_id": r["watch_id"],
                                        "type": r["type"], "advance_to": r.get("advance_to")})
        elif status == "dirty":
            if qid not in t.dirty_quests:
                t.dirty_quests.append(qid)
            t.dirty_watches.append(dirty_move(r))
            t.log(f"DIRTY: {qid} — {r.get('reason','')}")
        elif status == "hold":
            if qid not in t.skipped_quests:
                t.skipped_quests.append(qid)
            t.log(f"HOLD: {qid} — {r.get('reason','')}")
            _bump_unacked(t, f"{qid}|{r.get('watch_id')}", r.get("type", ""),
                          "held_incomplete_window")
            t.event({"event": "gate_watch_backlog", "quest": qid, "watch_id": r.get("watch_id"),
                     "type": r.get("type"), "reason": "clean but window not drained"})
        elif status == "backoff":
            if qid not in t.skipped_quests:
                t.skipped_quests.append(qid)
            t.log(f"BACKOFF: {qid} — {r.get('reason','')}")
        elif status == "skip":
            if qid not in t.skipped_quests:
                t.skipped_quests.append(qid)
            t.log(f"SKIP: {qid} — {r.get('reason','')}")
            # A transient skip leaves no persisted state (the watermark is just held), so
            # without a run-log event the dashboard cannot tell a quest is throttled.
            # Emit one — the dashboard reads recent ones as a transient "rate limited" flag,
            # the same shape as gate_watch_misconfigured. Only for real ratelimits, not the
            # migration/unreadable skips (which carry no `ratelimited` tag).
            if r.get("ratelimited"):
                t.event({"event": "gate_watch_ratelimited", "quest": qid,
                         "watch_id": r.get("watch_id"), "type": r.get("type"),
                         "reason": r.get("reason", "")})
        elif status == "misconfig":
            if qid not in t.skipped_quests:
                t.skipped_quests.append(qid)
            t.log(f"MISCONFIG: {qid} — {r.get('reason','')} (will not self-heal)")
            t.event({"event": "gate_watch_misconfigured", "quest": qid,
                     "watch_id": r.get("watch_id"), "type": r.get("type"),
                     "reason": r.get("reason", "")})
        elif status == "clean":
            pass
        elif status == "source_recovered":
            pass

    # A quest with both dirty and skipped watches counts as dirty only.
    if t.dirty_quests and t.skipped_quests:
        t.skipped_quests = [q for q in t.skipped_quests if q not in t.dirty_quests]


# _bump_unacked and _record_progress both run in the sequential phase and need no lock;
# cross-process races are already excluded by the tick's own flock.


def _bump_unacked(t, key, wtype, status):
    """Bump the no-progress counter for a watch held OUTSIDE the dispatch path.

    Same ledger, same backoff. `analyze()` calls this for a clean-but-saturated window, which is
    a livelock, not an unacked dispatch: the watermark cannot move, so the same window re-fires
    every tick forever (observed on a github_pr watch: 424 ticks over 14 hours). Writing the
    backoff fields here too means the dashboard's "backing off" badge is telling the truth about
    these records rather than labelling a record that has no retry schedule at all — and it
    makes the livelock decay instead of spinning at tick cadence.
    """
    counts = t._read_json(t.unacked_file, {}) or {}
    if not isinstance(counts, dict):
        counts = {}
    rec = counts.get(key) or {}
    rec["count"] = int(rec.get("count", 0)) + 1
    rec["first_utc"] = rec.get("first_utc") or t.now_utc
    rec["last_utc"] = t.now_utc
    rec["type"] = wtype
    rec["last_status"] = status
    _apply_unacked_backoff(t, rec)
    counts[key] = rec
    try:
        tmp = str(t.unacked_file) + ".tmp"
        with open(tmp, "w") as f:
            json.dump(counts, f, indent=2)
        os.replace(tmp, t.unacked_file)
    except OSError:
        pass


def apply_queued_retirements(t, quest_dirs):
    """Retire watches queued by `sq watch retire` during an earlier tick (a worker always
    runs inside one). Runs under the tick lock and before any checker reads watch.json."""
    for qd in quest_dirs:
        if not (qd / "watch-retire-queue.json").exists():
            continue
        cp = t.run(t.py(t.helper("ledger", "add-watch.py"), "apply-queued", qd.name))
        for line in (cp.stdout or "").splitlines():
            if line.strip():
                t.log(f"QUEUED RETIRE applied: {line.strip()[:200]} ({qd.name})")
        problems = [line.strip() for line in (cp.stderr or "").splitlines() if line.strip()]
        if cp.returncode or problems:
            detail = "; ".join(problems)[:300] or f"exit {cp.returncode}"
            t.log(f"QUEUED RETIRE problem (kept for retry if the watch remains): {detail} ({qd.name})")


def retire_quest(t, qd):
    watch = qd / "watch.json"
    meta = qd / "meta.json"
    if not watch.exists():
        return
    cp = t.run(t.py(t.helper("ledger", "housekeep.py"), "retire", str(watch),
                    str(meta) if meta.exists() else "/nonexistent", str(t.approvals_file)))
    for line in (cp.stdout or "").splitlines():
        if line.strip():
            t.log(f"{line} ({qd.name})")


def housekeep(t, quest_dirs, skip_quests=None):
    """Retire dead watches (housekeep.py owns the predicate) + prune ledgers. Best-effort."""
    skip_quests = skip_quests or set()
    for qd in quest_dirs:
        if qd.name in skip_quests:
            continue
        retire_quest(t, qd)
    t.run(t.py(t.helper("ledger", "ack-watch.py"), "prune",
               t.env.get("YAAS_MANIFEST_RETAIN_DAYS", "7")))
    t.run(t.py(t.helper("ledger", "checker-health.py"), "prune",
               t.env.get("YAAS_CHECKER_HEALTH_RETAIN_DAYS", "30")))
    t.run(t.py(t.helper("ledger", "checker-health.py"), "prune-inactive"))
    prune_unacked(t, quest_dirs)
    _prune_worker_logs(t)


def _live_unacked_items(t, quest_dir):
    """Item IDs in one active quest that may legitimately own a no-progress counter, or None
    when that cannot be established. None means 'prune nothing here', never 'prune all'."""
    watch_doc = t._read_json(quest_dir / "watch.json", None)
    meta = t._read_json(quest_dir / "meta.json", None)
    if not isinstance(watch_doc, dict) or not isinstance(meta, dict):
        return None
    watches = watch_doc.get("watches")
    if not isinstance(watches, list):
        return None
    live = {UNREADABLE_MANIFEST_ITEM_ID}
    for w in watches:
        wid = w.get("watch_id") if isinstance(w, dict) else None
        if not isinstance(wid, str) or not wid:
            return None   # an entry we cannot name could be the owner of any counter
        live.add(wid)
    if meta.get("sidequestor_bootstrap") is True:
        live.add(BOOTSTRAP_ITEM_ID)
    return live


def prune_unacked(t, quest_dirs):
    """Drop no-progress counters whose watch no longer exists.

    Counters are removed only when the watch makes progress, so a watch retired by housekeep,
    replaced by hand, or left behind when its quest closed kept its record forever — and the
    dashboard kept rendering it as a watch "backing off" that nothing would ever retry. Runs
    every online tick after housekeep and again after dispatch commits, so it also clears
    records left by older versions.

    Fails closed: an unreadable counter file, watch.json, or meta.json prunes nothing for that
    scope. Reaction counters (commit_reactions owns them) and scopes that are not a known quest
    are left alone.
    """
    if not t.unacked_file.exists():
        return
    counts = t._read_json(t.unacked_file, None)
    if not isinstance(counts, dict):
        return
    active = {qd.name: _live_unacked_items(t, qd) for qd in quest_dirs}
    quests_root = t.quests_dir.parent
    try:
        closed = {qid for bucket in ("completed", "archived")
                  for qid in ({d.name for d in (quests_root / bucket).iterdir() if d.is_dir()}
                              if (quests_root / bucket).is_dir() else set())}
    except OSError:
        return
    dropped = []
    for key in list(counts):
        qid, sep, item = key.partition("|")
        if not sep:
            continue
        if qid in active:
            live = active[qid]
            if live is None or item in live:
                continue
        elif qid not in closed:
            continue
        counts.pop(key)
        dropped.append(key)
    if not dropped:
        return
    try:
        tmp = str(t.unacked_file) + ".tmp"
        with open(tmp, "w") as f:
            json.dump(counts, f, indent=2)
        os.replace(tmp, t.unacked_file)
    except OSError:
        return
    t.log(f"PRUNED {len(dropped)} no-progress counter(s) for retired watches: "
          + ", ".join(dropped[:10]) + (" …" if len(dropped) > 10 else ""))
    t.event({"event": "unacked_pruned", "keys": dropped})


def _prune_worker_logs(t):
    """Delete per-dispatch worker-*.{log,ndjson} older than YAAS_LOG_RETAIN_DAYS (default 14;
    0 disables). Mirrors the original shell orchestrator; rotate-logs.py handles triage.log, not these."""
    try:
        days = int(t.env.get("YAAS_LOG_RETAIN_DAYS", "14") or "14")
    except ValueError:
        days = 14
    if days <= 0:
        return
    cutoff = t.now_ts - days * 86400
    pruned = 0
    for pat in ("worker-*.log", "worker-*.ndjson"):
        for f in t.log_dir.glob(pat):
            try:
                if f.stat().st_mtime < cutoff:
                    f.unlink()
                    pruned += 1
            except OSError:
                pass
    if pruned:
        t.log(f"Pruned {pruned} worker log file(s) older than {days}d")


def slack_health_ok(t):
    cp = t.run([t.mcp_call, "slack_search_public_and_private",
                '{"query":"yaas-health-ping","limit":1}'])
    if cp.returncode == 0:
        # This existing per-tick probe is also recovery evidence for a cached block.
        try:
            from sidequestor.worker_readiness import save_state
            from sidequestor.workspace import load_workspace
            from sidequestor.job_path import find_agent
            binary = find_agent(t.agent, t.env.get("PATH", os.environ.get("PATH", "")))
            if binary:
                save_state(load_workspace(t.repo_root), t.agent, binary, t.env, scope="slack")
        except (ImportError, SystemExit, OSError):
            pass
    return cp.returncode == 0


def budget_exceeded(t, dispatch_targets, targets_json):
    cp = t.run(t.py(t.helper("dispatch", "spend-window.py"), str(t.run_log),
                    "--cap-1h", t.env.get("YAAS_MAX_SPEND_1H", "40"),
                    "--cap-24h", t.env.get("YAAS_MAX_SPEND_24H", "250"),
                    "--cap-dispatch-6h", t.env.get("YAAS_MAX_DISPATCH_6H", "250")))
    if cp.returncode != 0 or not cp.stdout.strip():
        return False  # fails OPEN
    try:
        b = json.loads(cp.stdout)
    except ValueError:
        return False
    breach = b.get("breach") or ""
    if breach:
        t.event({"event": "gate_budget_exceeded", "reason": breach, "budget": b,
                 "targets": targets_json})
        t.log(f"BUDGET EXCEEDED — {breach}. Dispatch withheld for {dispatch_targets}.")
        t.slog(f"Run OK — budget cap hit ({breach}). Dispatch withheld.")
        return True
    return False


_RUN_DISCIPLINE = ("watch.json is not editable: append with yaas-triage/ledger/add-watch.py per "
                   "§ 3a. ACT SILENTLY. OUTPUT CONTRACT: emit the summary ONLY if something "
                   "material happened; else exit with no text.")


def _dispatch_read_instructions(skill: str) -> str:
    """Return the invariant startup instructions for every worker dispatch."""
    return ("First read .yaas/engine/current/OPERATING.md. Read and follow workspace "
            "AGENTS.md if it exists, then load and follow "
            f".yaas/engine/current/skills/{skill}/SKILL.md. ")


def eligible_worker(t, target, dirty_watches_json, tick_spent, quest_dispatched):
    if coordinator.held(t, target):
        return None
    if hasattr(t, "checked_entries") and target != "reactions":
        ids = [w["watch_id"] for w in dirty_watches_json if w.get("quest_id") == target
               and str(w.get("type")).startswith("slack_")]
        if ids and not coordinator.current(t, target, t._read_json(t.quests_dir / target / "watch.json", {}), ids):
            t.log(f"Stale dispatch deferred for {target}")
            return None
    remaining = t.tick_budget - tick_spent
    # Reactions does not consume a quest's fan-out slot. Without this exemption, putting
    # reactions first turns the priority into starvation: with YAAS_MAX_DISPATCH_FANOUT=1
    # and a reaction pending across ticks (a slow, failing or partially-acking reaction
    # worker), reactions takes the only slot every tick and every dirty quest is deferred
    # indefinitely — trading one starvation bug for a worse one. There is only ever a
    # single reactions target, so exempting it costs at most one extra invocation per
    # tick. The TIME budget below still applies to it, so it cannot overrun the tick.
    over_fanout = target != "reactions" and quest_dispatched >= t.max_fanout
    if over_fanout or remaining < t.min_slice:
        t.log(f"DEFERRED: {target} (dispatched={t.dispatched} spent={tick_spent}s)")
        t.event({"event": "gate_dispatch_deferred", "target": target,
                 "dispatched": t.dispatched, "spent_sec": tick_spent})
        return None
    # per-target hourly breaker
    cpb = t.run(t.py(t.helper("dispatch", "spend-window.py"), str(t.run_log),
                     "--target", target))
    recent = 0
    try:
        recent = int(json.loads(cpb.stdout).get("target_dispatches_1h", 0))
    except (ValueError, AttributeError, TypeError):
        recent = 0
    cap = t.env.get("YAAS_MAX_TARGET_DISPATCH_PER_HOUR", "25")
    cpo = t.run(t.py(t.helper("dispatch", "plan.py"), "breaker-open", str(recent), str(cap)))
    if cpo.returncode == 0:
        t.log(f"TARGET BREAKER OPEN: {target} dispatched {recent} time(s) in the last hour; skipping.")
        t.event({"event": "gate_target_breaker_open", "target": target,
                 "dispatches_1h": recent})
        return None

    worker = resolve_dispatch_worker(t, target)
    if getattr(t, "offline_host", None) == NETWORK_PROBE_HOSTS.get(worker.agent, NETWORK_PROBE_DEFAULT):
        t.event({"event": "gate_worker_offline", "target": target})
        return None
    # Positive credential failures pause work before any manifest or backoff changes.
    reason = worker_preflight(t, target, worker, dirty_watches_json)
    if reason:
        t.log(f"WORKER PAUSED [{target}] — {reason}")
        t.event({"event": "gate_worker_not_ready", "target": target, "reason": reason})
        try:
            system_health.dependency_paused(t, target)
        except Exception as exc:
            t.log(f"DISPATCH HEALTH SYNC FAILED — {exc}")
        return None
    return worker


def dispatch_loop(t, dispatch_targets, targets_json):
    """The per-target dispatch: emit the plan, rotate for fairness, then for each target apply
    the fanout/budget defer and per-target breaker, dispatch one worker, and commit. Mirrors
    the original shell orchestrator's dispatch section; returns the worst non-zero exit as the tick's code."""
    t.run_cwd = t.repo_root
    dirty_watches_json = t.dirty_watches
    t.log(f"DISPATCH — {len(dispatch_targets)} target(s) (backend={t.agent}): {dispatch_targets}")
    t.slog(f"Run OK — {len(dispatch_targets)} dirty target(s): {dispatch_targets}. Dispatching...")

    # Fairness rotation (plan.py rotate; stable input order already guaranteed by the sort).
    cursor = 0
    st = t._read_json(t.triage_state, {}) or {}
    if isinstance(st, dict):
        try:
            cursor = int(st.get("dispatch_cursor", 0))
        except (TypeError, ValueError):
            cursor = 0
    cp = t.run(t.py(t.helper("dispatch", "plan.py"), "rotate",
                    json.dumps(dispatch_targets), str(cursor)))
    rotated, offset = dispatch_targets, 0
    try:
        rot = json.loads(cp.stdout)
        if rot.get("order"):
            rotated = rot["order"]
        offset = int(rot.get("offset", 0))
    except (ValueError, AttributeError):
        pass
    if offset:
        t.log(f"Rotated dispatch order by {offset} for fairness: {rotated}")

    # Reactions jump the queue, AFTER the rotation so the cursor cannot push them back.
    # A reaction is the one target with a human watching: you add the emoji and wait for the
    # bot to acknowledge it. Everything else is background work nobody is staring at. Queued
    # last (the previous behaviour) a reaction waits for every dirty quest to finish first: a
    # few quest dispatches ahead of it push the worker minutes back, so the emoji shows nothing
    # for minutes and looks broken.
    # Excluded from the rotation rather than merely sorted first: the rotation exists to stop
    # a quest starving, and there is only ever one reactions target, so rotating it buys
    # nothing and would just reintroduce the delay on some ticks.
    if "reactions" in rotated:
        # index/slice rather than a filter comprehension: a filter would COLLAPSE two
        # entries into one, and if a quest folder were ever literally named "reactions"
        # that would silently drop a real target. Moving the first occurrence preserves
        # the list exactly. (dispatch_one already treats the name as the reaction fast
        # path, so such a folder is unsupported anyway — but unsupported should not mean
        # a vanished dispatch.)
        _i = rotated.index("reactions")
        rotated = [rotated[_i]] + rotated[:_i] + rotated[_i + 1:]

    tick_spent = int(time.monotonic() - t.stream_start) if getattr(t, "stream_start", None) else 0
    worst_exit = getattr(t, "stream_exit", 0)
    quest_dispatched = getattr(t, "stream_count", 0)   # fan-out counts QUESTS; see the reactions exemption below
    started = time.monotonic()

    for target in rotated:
        tick_spent = max(tick_spent, int(time.monotonic() - started))
        worker = eligible_worker(t, target, dirty_watches_json, tick_spent, quest_dispatched)
        if worker is None:
            continue
        remaining = t.tick_budget - max(tick_spent, int(time.monotonic() - started))
        if remaining < t.min_slice:
            break
        t.event({"event": "gate_dispatch", "targets": [target],
                 "dirty_watches": [w for w in dirty_watches_json if w.get("quest_id") == target]})
        dispatch_one(t, target, min(t.worker_timeout, remaining), dirty_watches_json, worker=worker)
        t.dispatched += 1
        if target != "reactions":
            quest_dispatched += 1
        tick_spent += t.dispatch_wall
        if t.dispatch_exit != 0:
            worst_exit = t.dispatch_exit
        if target == "reactions":
            commit_reactions(t)
        else:
            commit_quest(t, target, dirty_watches_json)
        try:
            system_health.dispatch_result(t, target)
        except Exception as exc:
            t.log(f"DISPATCH HEALTH SYNC FAILED — {exc}")

    # persist rotation cursor
    st = t._read_json(t.triage_state, {}) or {}
    if isinstance(st, dict) and t.triage_state.exists():
        st["dispatch_cursor"] = offset + t.dispatched
        try:
            tmp = str(t.triage_state) + ".tmp"
            with open(tmp, "w") as f:
                json.dump(st, f, indent=2)
            os.replace(tmp, t.triage_state)
        except OSError:
            t.log("CURSOR WRITE FAILED — dispatch rotation not advanced")

    if t.dispatched > 0 and not getattr(t, "stream_start", None):
        t._bump_state(**{"runs_dispatched+": 1, "last_dispatch_utc": _now_utc()})
    t.log(f"DISPATCH DONE — {t.dispatched} invocation(s), {tick_spent}s total, "
          f"last non-zero exit {worst_exit}")
    return worst_exit


def _quest_dispatch_items(target, dirty_watches_json):
    items = []
    for watch in dirty_watches_json:
        if watch["quest_id"] != target:
            continue
        item = {"item_id": watch["watch_id"], "type": watch["type"],
                "complete": watch.get("complete") is not False}
        if watch["type"] == "slack_search":
            item["last_checked_ts"] = watch.get("last_checked_ts")
            item["advance_to"] = watch.get("advance_to")
        items.append(item)
    return items


# ── per-quest worker (meta.json `worker`) ───────────────────────────────────

WORKER_FALLBACK_FILE = "worker-fallback.json"


def _global_worker(t):
    return quest_worker_info(t, "global", None, {})


def quest_worker_info(t, source, env, override, *, agent=None):
    info = quest_worker.describe(t.env, override, agent=agent)
    return SimpleNamespace(agent=info["agent"], model=info["model"], effort=info["effort"],
                           model_label=info["model_label"], env=env, source=source)


def _is_override(t, worker):
    """True when this dispatch's worker differs from the global one in any way (agent,
    model or effort). Its failures belong to its own readiness record, never the global."""
    return worker.env is not None and worker.env != t.env


def _agent_not_ready(t, agent, env):
    """Cached per tick by agent + model + effort (the readiness identity), so one model's
    result never decides another's. An unavailable check never blocks the quest's choice."""
    cache = getattr(t, "_agent_ready_cache", None)
    if cache is None:
        cache = {}
        try:
            t._agent_ready_cache = cache
        except AttributeError:
            pass
    key = (agent, env.get(f"YAAS_{agent.upper()}_MODEL", ""),
           env.get(f"YAAS_{agent.upper()}_EFFORT", ""))
    if key in cache:
        return cache[key]
    reason = None
    try:
        from sidequestor.worker_readiness import agent_ready
        from sidequestor.workspace import load_workspace
        reason = agent_ready(load_workspace(t.repo_root), agent, env)
    except (ImportError, SystemExit):
        reason = None  # standalone runtime fixtures: nothing to check with
    except OSError as exc:
        t.log(f"WORKER READINESS CHECK UNAVAILABLE [{agent}] — {type(exc).__name__}")
    cache[key] = reason
    return reason


def _fallback_path(t):
    manifest_dir = getattr(t, "manifest_dir", None)
    return Path(manifest_dir) / WORKER_FALLBACK_FILE if manifest_dir else None


def _update_worker_fallback(t, target, record):
    """Keep manifests/worker-fallback.json (the dashboard's warning source) current.
    Returns True when the record changed, so the timeline gets one event per episode."""
    path = _fallback_path(t)
    if path is None or (record is None and not path.exists()):
        return False
    lock_path = path.with_name(path.name + ".lock")
    with open(lock_path, "a+") as lf:
        fcntl.flock(lf, fcntl.LOCK_EX)
        try:
            current = Tick._read_json(path, {}) or {}
            if not isinstance(current, dict):
                current = {}
            previous = current.get(target)
            if record is None:
                if previous is None:
                    return False
                current.pop(target, None)
            else:
                same = (isinstance(previous, dict) and
                        all(previous.get(k) == record.get(k) for k in
                            ("requested_agent", "requested_model", "used_agent", "reason")))
                if same:
                    return False
                current[target] = record
            _write_json_atomic(path, current)
            return True
        finally:
            fcntl.flock(lf, fcntl.LOCK_UN)


def _append_timeline(t, target, entry):
    path = Path(t.quests_dir) / target / "timeline.ndjson"
    try:
        with open(path, "a", encoding="utf-8") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            try:
                f.write(json.dumps(entry, ensure_ascii=False) + "\n")
            finally:
                fcntl.flock(f, fcntl.LOCK_UN)
    except OSError as exc:
        t.log(f"TIMELINE WRITE FAILED [{target}] — {type(exc).__name__}")


def worker_preflight(t, target, worker, dirty_watches_json):
    """The pre-dispatch readiness gate; returns a pause reason or None.

    The saved preflight record belongs to the global agent. For the global worker this is
    the unchanged preflight. For a quest's own agent, whose install/auth was already checked
    (with fallback) by resolve_dispatch_worker, only the agent-independent Slack gate
    applies, read through the global record without rewriting its auth state."""
    try:
        from sidequestor.worker_readiness import preflight, slack_gate
        from sidequestor.workspace import load_workspace
        from sidequestor.job_path import find_agent
        worker_workspace = load_workspace(t.repo_root)
        worker_binary = find_agent(t.agent, t.env.get("PATH", os.environ.get("PATH", "")))
        if not worker_binary:
            return None
        needs_slack = tick_dispatch.needs_slack(target, dirty_watches_json)
        if worker.agent == t.agent:
            return preflight(worker_workspace, t.agent, worker_binary, t.env, needs_slack=needs_slack)
        return slack_gate(worker_workspace, t.agent, worker_binary, t.env) if needs_slack else None
    except (ImportError, SystemExit):
        return None  # Standalone runtime fixtures and legacy non-package workspaces.
    except OSError as exc:
        t.log(f"WORKER READINESS CHECK UNAVAILABLE — {type(exc).__name__}")
        return None


def resolve_dispatch_worker(t, target):
    """The effective worker for one dispatch: agent, model, effort and its env copy.

    `env` is None for the global worker, so a legacy quest runs with exactly the tick's
    environment. A quest whose own agent is not ready falls back to the global worker
    (owner decision), with a `worker_fallback` timeline event and a dashboard warning.
    """
    if target == "reactions" or not getattr(t, "quests_dir", None):
        return _global_worker(t)
    override, problem = quest_worker.read_override(Path(t.quests_dir) / target)
    if problem:
        t.log(f"WORKER OVERRIDE IGNORED [{target}] — {problem}")
    requested = override.get("agent") or t.agent
    if override.get("effort") and override["effort"] not in quest_worker.EFFORTS.get(requested, ()):
        t.log(f"WORKER EFFORT IGNORED [{target}] — {requested} does not accept "
              f"effort '{override['effort']}'; using the inherited effort")
    env = quest_worker.worker_env(t.env, override) if override else None
    if env is not None and env != t.env:
        reason = _agent_not_ready(t, requested, env)
        if reason:
            used = quest_worker.describe(t.env, override, agent=t.agent)
            asked = quest_worker.describe(t.env, override)
            requested_model = asked["model"] if not asked["inherited"]["model"] else ""
            wanted = f"{requested} ({requested_model})" if requested_model else requested
            t.log(f"WORKER FALLBACK [{target}] — quest asks for {wanted} but it is not ready "
                  f"({reason}); dispatching with the global {t.agent} worker")
            t.event({"event": "gate_worker_fallback", "target": target,
                     "requested_agent": requested, "requested_model": requested_model,
                     "agent": t.agent, "model": used["model"], "reason": reason})
            record = {"ts": _now_utc(), "requested_agent": requested,
                      "requested_model": requested_model, "used_agent": t.agent,
                      "reason": reason}
            try:
                changed = _update_worker_fallback(t, target, record)
            except OSError as exc:
                changed = True
                t.log(f"WORKER FALLBACK STATE WRITE FAILED — {type(exc).__name__}")
            if changed:
                _append_timeline(t, target, {
                    "ts": record["ts"], "event": "worker_fallback",
                    "requested_agent": requested, "requested_model": requested_model,
                    "used_agent": t.agent, "reason": reason,
                    "note": f"{wanted} is not ready ({reason}) — dispatched with the "
                            f"global {t.agent} worker instead."})
            return quest_worker_info(t, "fallback", None, override, agent=t.agent)
    try:
        _update_worker_fallback(t, target, None)
    except OSError:
        pass
    if not override:
        return _global_worker(t)
    return quest_worker_info(t, "quest", env, override)


def dispatch_one(t, target, timeout, dirty_watches_json, worker=None):
    """One agent invocation for one target. Sets t.dispatch_* for the commit step."""
    if worker is None:
        worker = resolve_dispatch_worker(t, target)
    t.dispatch_launch_failed = True
    t.dispatch_worker = worker
    agent = worker.agent
    run_env = {} if worker.env is None else {"env": worker.env}
    if hasattr(t, "group_id"):
        run_env = {"env": dict(worker.env or t.env, SQ_GROUP_ID=t.group_id,
                               SQ_RUN_BUDGET=str(t.reserved))}
        run_env["env"].pop("SQ_READ_METRICS", None)
    t.dispatch_dependency_blocked = False
    t.dispatch_exit = 1
    t.dispatch_wall = 0
    t.dispatch_slack_read_ok = 0
    t.dispatch_start_utc = _now_utc()
    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    t.dispatch_run_id = getattr(t, "claim_id", f"run-{stamp}-{os.getpid()}-{t.dispatched}")

    is_bootstrap = any(
        w.get("quest_id") == target and w.get("type") == BOOTSTRAP_ITEM_TYPE
        for w in dirty_watches_json
    )
    if target == "reactions":
        kind = "reactions"
        try:
            reaction_lifecycle.Lifecycle(t.repo_root, t.env).prune_pending()
        except Exception as exc:
            t.log(f"REACTION RECEIPTS UNREADABLE — dispatch held: {type(exc).__name__}")
            t.dispatch_exit = 8
            return
        pend = t._read_json(t.pending_reactions, {}) or {}
        items = [{"item_id": f"{emoji}:{ts}", "type": emoji}
                 for emoji, tss in pend.items() for ts in tss]
        try:
            with reaction_lifecycle.Lifecycle(t.repo_root, t.env).locked() as receipts:
                items = [item for item in items if not (
                    receipts.get(item['item_id'], {}).get('final') or
                    receipts.get(item['item_id'], {}).get('review_pending'))]
        except Exception as exc:
            t.log(f"REACTION RECEIPTS UNREADABLE — dispatch held: {type(exc).__name__}")
            t.dispatch_exit = 8
            return
        sources = reaction_lifecycle.read(t.repo_root / 'state/reaction-sources.json', {})
        for item in items:
            source = sources.get(item['item_id'], {})
            if isinstance(source, dict) and source.get('channel_id'):
                item['channel_id'] = source['channel_id']
    else:
        kind = "quest"
        items = _quest_dispatch_items(target, dirty_watches_json)
    if not items:
        t.log(f"DISPATCH SKIPPED: {target} — no dispatchable items in manifest")
        t.dispatch_exit = 0 if target == 'reactions' else 8
        return
    # Compact separators to match the original shell orchestrator's `jq -c` output — the manifest JSON is embedded in
    # the worker prompt verbatim, and consumers (and the worker's own eyes) expect the compact
    # {"item_id":"..."} form, not json.dumps's spaced default.
    items_json = json.dumps(items, separators=(",", ":"))
    cp = t.run(t.py(t.helper("ledger", "ack-watch.py"), "open", t.dispatch_run_id,
                    target, kind, items_json))
    if cp.returncode != 0:
        t.log(f"ACK MANIFEST FAILED: {target} — dispatch skipped, watermarks held")
        t.event({"event": "gate_ack_manifest_failed", "target": target})
        t.dispatch_exit = 8
        return

    if target != "reactions":
        t.run(t.py(t.helper("ledger", "watch-guard.py"), "snapshot", target))
    else:
        # Persist pickup before starting the harness. A non-LLM delivery process
        # applies emojis concurrently with harness startup, not after thread reads.
        try:
            lifecycle = reaction_lifecycle.Lifecycle(t.repo_root, t.env)
            for item in items:
                lifecycle.request(item, 'loading')
            reaction_lifecycle.kick(t.repo_root, t.env)
        except Exception as exc:
            t.log(f"REACTION STATUS FAILED — {type(exc).__name__}: {exc}")
            # An unreadable completion receipt must not become permission to
            # repeat an external action. Hold this dispatch for health diagnosis.
            t.dispatch_exit = 8
            return

    ack_block = (f"ACK LEDGER (REQUIRED): this dispatch has run_id {t.dispatch_run_id}. Before "
                 f"you exit, close EVERY item listed above with exactly one call each: python3 "
                 f"yaas-triage/ledger/ack-watch.py ack {t.dispatch_run_id} <item_id> "
                 f"handled|nothing_to_do|blocked \"<one-line note>\".")
    runtime_root = t.env.get("YAAS_RUNTIME_ROOT", "")
    runtime_hint = (
        f" Use this exact absolute runtime helper root: {runtime_root}."
        " Do not use shell-variable expansion; substitute this absolute path in commands."
        if runtime_root else ""
    )
    if target == "reactions":
        prompt = (f"Yaas worker dispatch: dirty target: reactions. Ack items (JSON): {items_json}"
                  f" — each item_id is \"<emoji>:<msg_ts>\". "
                  f"{_dispatch_read_instructions('yaas-reactions')}"
                  f"(the Reactions Fast Path). "
                  f"The workspace has no yaas-triage/ source directory; for helper commands "
                  f"use the packaged runtime path.{runtime_hint} "
                  f"{ack_block} {_RUN_DISCIPLINE}")
    elif is_bootstrap:
        prompt = (
            f"Sidequestor bootstrap dispatch for quest {target}. Bootstrap item (JSON): "
            f"{items_json}. This quest was created from Quest Control with the operator's "
            f"request in context.md. It normally has no watch; after an interrupted prior "
            f"attempt it may contain an unverified appended watch that you must inspect. "
            f"{_dispatch_read_instructions('yaas-quest-dispatch')}"
            "BOOTSTRAP PROTOCOL: read the quest context and metadata first. Resolve every "
            "external identifier with the available tools; never guess a channel, person, "
            "thread, repository, or query. Do not call `sq watch` until you have performed a "
            "live read using the exact identifiers proposed for that watch. For a Slack thread, "
            "read the candidate `channel_id` plus parent `thread_ts` and confirm the intended "
            "parent thread is returned; a reply timestamp is not a parent thread timestamp. For "
            "a Slack channel or DM, read the candidate channel and confirm it is accessible and "
            "belongs to the intended channel or person. Permalink parsing, a name match, or a "
            "search result alone is not verification. Apply the same checker-equivalent live-read "
            "test to repository, issue, email-query, and other external watches whenever the "
            "source supports it. Only after verification, use `sq watch` to append at least one "
            "exact durable watch. If a live read is missing, forbidden, mismatched, or cannot be "
            "performed, do not install that external watch; queue a setup manual review instead. A legitimate one-shot request may "
            "instead be completed and moved out of "
            "state/quests/active according to OPERATING.md. If exact setup is ambiguous or a "
            "dependency is unavailable, reuse any existing nonterminal quest_setup review and re-arm "
            "its approval watch with `sq approval arm <id>`. Otherwise finish creation by calling `sq approval write` with "
            "action_type `remote_request`, target {action: quest_setup}, the quest ID and title, "
            "and message_text describing the concrete setup to resume after the operator answers. "
            "Put all uncertainties and specific questions in context and risk_reason. This atomically "
            "arms an approval watch; verify it exists, then ack the bootstrap item handled. "
            "Keep allow_send false and install only verified external watches. The quest must appear "
            "under manual review rather than remain initialising or require a terminal. If writing "
            "the review itself fails, record the failure and ack blocked. Do not install a speculative watch. Do not edit or remove the "
            "sidequestor_bootstrap field yourself; triage clears it only after verifying a real "
            "watch or terminal quest state. The workspace has no yaas-triage/ source directory; "
            f"for helper commands use the packaged runtime path.{runtime_hint} "
            f"Close the bootstrap item exactly once with `sq ack ack {t.dispatch_run_id} "
            f"{BOOTSTRAP_ITEM_ID} handled|nothing_to_do|blocked \"<one-line note>\"`. "
            f"{_RUN_DISCIPLINE}"
        )
    else:
        prompt = (f"Yaas worker dispatch: dirty target: {target}. Exact dirty watches (JSON): "
                  f"{items_json} — each item_id is a watch_id. Process EVERY listed watch_id. "
                  f"{_dispatch_read_instructions('yaas-quest-dispatch')}"
                  f"The workspace has no yaas-triage/ source directory; for helper commands "
                  f"use the packaged runtime path.{runtime_hint} "
                  f"{ack_block} {_RUN_DISCIPLINE}")

    prompt += (
        f" Enabled checker connectors (SIDEQUESTOR_CHECKER_CONNECTORS): "
        f"{','.join(sorted(t.cfg.checker_connectors)) or 'none'}. Slack checks are "
        f"{'enabled' if t.cfg.checker_enabled('slack_thread') else 'disabled'}. "
        "Create watches only for enabled connectors; do not use --allow-dormant unless the operator "
        "explicitly requests inactive setup. Honor AGENTS.md source-routing overrides. "
        "For watch setup when email is disabled, do not install an email watch or attempt gws to verify one; "
        "an operator-provided local feed can instead be read through a scheduled quest."
    )
    health_watches = {w.get("watch_id"): w for w in system_health.quest_watches(t.quests_dir / target)}
    health_instructions = [system_health.diagnosis(t.repo_root, health_watches.get(i["item_id"], {}))
                           for i in items if i.get("type") == "health_issue"]
    if any(health_instructions):
        prompt += "\n" + "\n".join(s for s in health_instructions if s)

    run_agent = t.env.get("YAAS_RUN_AGENT", t.helper("dispatch", "run-agent.py"))
    headers = ["--header", f"Target: {target}", "--header", f"Run ID: {t.dispatch_run_id}",
               "--header", f"Ack manifest items: {items_json}"]
    if worker.source != "global":
        headers += ["--header", f"Worker: {quest_worker.label(vars(worker))} ({worker.source})"]
        t.log(f"WORKER [{target}] — {quest_worker.label(vars(worker))} ({worker.source})")
    if hasattr(t, "group_id"):
        entries = t.checked_entries.get(target, {})
        identities = [(item["item_id"], entries.get(item["item_id"])) for item in items]
        run_env["env"].update(SQ_RUN_ID=t.dispatch_run_id,
                              SQ_ACTION_GENERATION=action_guard.digest([target, identities]))
    t.dispatch_launch_failed = False
    cp = t.run(t.py(run_agent, "--prompt", prompt,
                    "--label", target, "--timeout", str(timeout), *headers), **run_env)
    agent_json = {}
    try:
        agent_json = json.loads(cp.stdout)
    except ValueError:
        pass
    try:
        t.dispatch_exit = int(agent_json.get("exit", 1))
    except (TypeError, ValueError):
        t.dispatch_exit = 1
    t.dispatch_launch_failed = t.dispatch_exit in (126, 127) or (
        not hasattr(t, "group_id") and not agent_json and cp.returncode != 0)
    try:
        t.dispatch_wall = int(agent_json.get("wall_sec", 0))
    except (TypeError, ValueError):
        t.dispatch_wall = 0
    worker_ndjson = agent_json.get("ndjson", "") or ""
    worker_log = agent_json.get("log", "")
    t.dispatch_worker_log = worker_log
    if agent == "codex" and t.dispatch_exit and coordinator.rejected_before_tools(worker_ndjson):
        t.dispatch_launch_failed = True
        t.event({"event": "gate_model_rejected", "target": target})
    t.log(f"Worker [{target}] exited with {t.dispatch_exit} in {t.dispatch_wall}s "
          f"(agent: {agent}, model: {worker.model_label}; readable: {worker_log})")

    t.dispatch_last_error = ""
    if t.dispatch_exit != 0:
        t.dispatch_last_error = system_health.safe_error((cp.stderr or "").strip()[-1500:])
    if t.dispatch_exit != 0 and worker_ndjson and os.path.exists(worker_ndjson):
        t.dispatch_last_error = system_health.safe_error(_worker_error_text(worker_ndjson)) or t.dispatch_last_error
        if t.dispatch_last_error:
            t.log(f"WORKER ERROR [{target}] — {t.dispatch_last_error}")
            t.event({"event": "gate_dispatch_error", "targets": [target],
                     "exit_code": t.dispatch_exit, "error": t.dispatch_last_error})

    if t.dispatch_exit != 0 and t.dispatch_last_error and _is_override(t, worker):
        # The saved readiness record belongs to the global worker; never overwrite it with
        # a quest override's failure (another agent, or the same agent with its own model
        # or effort). A proven CLI-level failure is held in the per-agent/model record so
        # this quest alone falls back next time; anything else is simply re-checked.
        try:
            from sidequestor.worker_readiness import record_agent_failure
            from sidequestor.workspace import load_workspace
            held = record_agent_failure(
                load_workspace(t.repo_root), agent, worker.env or t.env, t.dispatch_last_error,
                trusted_cli=bool(worker_ndjson and Path(worker_ndjson).is_file()
                                 and Path(worker_ndjson).stat().st_size == 0))
            if held:
                t.log(f"WORKER NOT READY [{target}] — {held} Next dispatch uses the global worker.")
        except (ImportError, SystemExit, OSError):
            pass
    elif t.dispatch_exit != 0 and t.dispatch_last_error:
        try:
            from sidequestor.worker_readiness import invocation_failure
            from sidequestor.workspace import load_workspace
            from sidequestor.job_path import find_agent
            binary = find_agent(t.agent, t.env.get("PATH", os.environ.get("PATH", "")))
            if binary and invocation_failure(load_workspace(t.repo_root), t.agent, binary,
                                             t.env, t.dispatch_last_error,
                                             slack="slack" in t.dispatch_last_error.lower(),
                                             trusted_cli=bool(worker_ndjson and Path(worker_ndjson).is_file() and Path(worker_ndjson).stat().st_size == 0)):
                t.dispatch_dependency_blocked = True
        except (ImportError, SystemExit, OSError):
            pass

    # Prefer observed reads over the native MCP connection's startup status.
    if t.dispatch_exit == 0 and worker_ndjson and os.path.exists(worker_ndjson):
        cpe = t.run(t.py(t.helper("dispatch", "slack-read-health.py"), worker_ndjson))
        if cpe.returncode == 0:
            t.dispatch_slack_read_ok = 1
            t.log(f"WORKER SLACK READ OK [{target}]: successful Slack read observed")

        # A schedule can use Slack without a dirty Slack watch. Hold only work
        # that actually attempted a read and has no successful read evidence;
        # an unused native MCP server's startup status is not a dependency.
        scheduled = any(w.get("quest_id") == target and w.get("type") == "schedule"
                        for w in dirty_watches_json)
        if scheduled and t.dispatch_slack_read_ok != 1:
            attempted = t.run(t.py(t.helper("dispatch", "slack-read-health.py"),
                                   worker_ndjson, "--failed-access"))
            if attempted.returncode == 0:
                # Existing read evidence is conservative and can reject text that
                # merely quotes an error. Verify the supported helper before
                # changing the outcome, as the native-MCP guard below does.
                helper_ready = False
                try:
                    from sidequestor.worker_readiness import verify_slack_access
                    from sidequestor.workspace import load_workspace
                    from sidequestor.job_path import find_agent
                    binary = find_agent(t.agent, t.env.get("PATH", os.environ.get("PATH", "")))
                    if binary:
                        helper_ready = verify_slack_access(
                            load_workspace(t.repo_root), t.agent, binary, t.env) is None
                except (ImportError, SystemExit, OSError):
                    pass
                if not helper_ready:
                    t.dispatch_exit = 9
                    # Keep bounded no-progress backoff: schedule-only dispatches
                    # do not consult saved Slack readiness before their next run.
                    t.dispatch_last_error = "Scheduled work attempted Slack reads but none were verified and the supported helper is unavailable; check Slack access."
                    t.log(f"INCOMPLETE SLACK READ [{target}] — {t.dispatch_last_error}")

    if worker_ndjson and os.path.exists(worker_ndjson):
        status = _slack_init_status(worker_ndjson)
        relevant = tick_dispatch.needs_slack(target, dirty_watches_json)
        if relevant and (status in ("needs-auth", "failed") or t.dispatch_slack_read_ok == 1):
            helper_ready = t.dispatch_slack_read_ok == 1
            try:
                from sidequestor.worker_readiness import verify_slack_access
                from sidequestor.workspace import load_workspace
                from sidequestor.job_path import find_agent
                binary = find_agent(t.agent, t.env.get("PATH", os.environ.get("PATH", "")))
                if binary:
                    helper_ready = verify_slack_access(
                        load_workspace(t.repo_root), t.agent, binary, t.env,
                        read_succeeded=helper_ready) is None
            except (ImportError, SystemExit, OSError):
                pass
            if status in ("needs-auth", "failed"):
                if helper_ready:
                    t.log(f"SLACK NATIVE MCP [{target}] status='{status}'; supported helper verified")
                else:
                    t.log(f"INFRA FAILURE [{target}] — native Slack MCP status='{status}' and helper read not verified. Forcing exit 9.")
                    t.dispatch_exit = 9
                    t.dispatch_dependency_blocked = True

    # Token accounting — emits gate_dispatch_tokens (the event snapshot reads for `dispatches`).
    # Rows name the agent and model that actually ran, not the global default.
    if agent == "claude":
        t.run(t.py(t.helper("dispatch", "extract-tokens.py"), worker_ndjson, str(t.dispatch_exit),
                   str(t.dispatch_wall), target, str(t.run_log), str(t.log_file), str(worker_log),
                   agent, worker.model_label))
    else:
        cpt = t.run(t.py(t.helper("dispatch", "translate-stream.py"), agent, worker_ndjson,
                         str(t.dispatch_exit)))
        try:
            tok = json.loads(cpt.stdout)
            t.event({"event": "gate_dispatch_tokens", "backend": agent, "model": worker.model_label,
                     "input_tokens": tok.get("input_tokens", 0),
                     "output_tokens": tok.get("output_tokens", 0),
                     "wall_sec": t.dispatch_wall, "targets": [target], "exit": t.dispatch_exit,
                     "note": "raw tokens; no cost (non-claude backend)"})
        except (ValueError, AttributeError):
            pass


def _worker_error_text(ndjson_path):
    """The worker's own failure message from its final result record, or "".

    Not parsed or classified — whatever the backend put in `result` is what the dashboard
    shows. The point is that a human reading "backing off" can see "Can't reach the API server
    (ENOTFOUND)" next to it and know it is the network, without opening a log file.
    """
    try:
        last = None
        for line in Path(ndjson_path).read_text().splitlines():
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            if isinstance(rec, dict) and rec.get("type") == "result":
                last = rec
        if not last or not last.get("is_error"):
            return ""
        txt = str(last.get("result") or last.get("terminal_reason") or "").strip()
        return " ".join(txt.split())
    except OSError:
        return ""


def _slack_init_status(ndjson_path):
    try:
        for line in Path(ndjson_path).read_text().splitlines():
            rec = json.loads(line)
            if rec.get("type") == "system" and rec.get("subtype") == "init":
                for srv in rec.get("mcp_servers", []) or []:
                    if srv.get("name") == "slack":
                        return srv.get("status")
    except Exception:
        pass
    return None


# No-progress backoff: 5 minutes doubling to a 24h cap, and it never stops retrying.
#
# Applied only once the count reaches YAAS_UNACKED_PROMOTE, so the first few retries stay at
# tick cadence and a one-tick blip costs nothing. From there: 5m, 10m, 20m, 40m, 80m, 160m,
# 5.3h, 10.6h, 21.3h, then 24h forever. A watch failing for a real reason therefore settles at
# about one dispatch a day — cheap enough to leave running indefinitely, frequent enough that
# a fixed credential or a restored network heals it on its own within a day, with no card to
# clear. Deliberately the same shape as checker-health's backoff, one tier slower, because the
# thing being retried here is a paid dispatch rather than a local checker process.
UNACKED_BASE_BACKOFF = 300
UNACKED_MAX_BACKOFF  = 86400



def unacked_backoff_for(n, promote):
    """Seconds to wait before the next dispatch of a watch with `n` no-progress dispatches.
    0 below the promote threshold (retry at normal tick cadence). PURE."""
    if n < promote:
        return 0
    return min(UNACKED_BASE_BACKOFF * (2 ** (n - promote)), UNACKED_MAX_BACKOFF)


def _apply_unacked_backoff(t, rec):
    wait = unacked_backoff_for(rec["count"], t.unacked_promote)
    rec["next_retry_ts"] = f"{t.now_ts + wait:.6f}" if wait else "0"
    rec["backoff_sec"] = wait


def _approval_ids_by_watch(t, quest_id):
    watch_data = t._read_json(t.quests_dir / quest_id / "watch.json", {}) or {}
    return {
        str(watch.get("watch_id")): str(watch.get("approval_id"))
        for watch in watch_data.get("watches", [])
        if isinstance(watch, dict)
        and watch.get("type") == "approval"
        and watch.get("watch_id")
        and watch.get("approval_id")
    }


def _return_approval_for_review(t, approval_id, reason):
    cp = t.run(t.py(
        t.helper("ledger", "approval-helper.py"), "fail", approval_id, reason,
    ))
    if cp.returncode != 0:
        t.log(f"APPROVAL RETURN FAILED [{approval_id}] — {(cp.stderr or cp.stdout).strip()[:200]}")
        return False
    t.log(f"APPROVAL RETURNED FOR REVIEW [{approval_id}] — {reason}")
    t.event({"event": "gate_approval_failed", "approval_id": approval_id,
             "run_id": t.dispatch_run_id, "reason": reason})
    return True


def _record_progress(t, scope, committed_ids):
    """Bump the no-progress counter for every manifest item NOT in committed_ids; clear it for
    those that were. Mirrors the original shell orchestrator _record_progress."""
    if getattr(t, "dispatch_dependency_blocked", False):
        return  # Preserve existing receipts and counters; sq setup verifies recovery.
    manifest_path = t.manifest_dir / f"dispatch-{t.dispatch_run_id}.json"
    counts = t._read_json(t.unacked_file, {}) or {}
    if not isinstance(counts, dict):
        counts = {}
    manifest = t._read_json(manifest_path, None)
    approval_ids = _approval_ids_by_watch(t, scope) if scope != "reactions" else {}

    def bump(key, itype="", status=""):
        rec = counts.get(key) or {}
        rec["count"] = int(rec.get("count", 0)) + 1
        rec["first_utc"] = rec.get("first_utc") or t.now_utc
        rec["last_utc"] = t.now_utc
        if itype:
            rec["type"] = itype
        if status:
            rec["last_status"] = status
        _apply_unacked_backoff(t, rec)
        # Why the dispatch made no progress, in the worker's own words where we have them.
        # Without this the dashboard can say a watch is backing off but not what is wrong,
        # which is the whole reason someone opens the dashboard.
        note = (t.dispatch_last_error or "").strip()
        if note:
            rec["last_error"] = note[:300]
        counts[key] = rec

    if manifest is None:
        if approval_ids:
            for approval_id in sorted(set(approval_ids.values())):
                _return_approval_for_review(t, approval_id, "worker result manifest was unreadable")
            for watch_id in approval_ids:
                counts.pop(f"{scope}|{watch_id}", None)
        else:
            bump(f"{scope}|{UNREADABLE_MANIFEST_ITEM_ID}")
    else:
        # A readable manifest means the condition that recorded this sentinel has cleared.
        counts.pop(f"{scope}|{UNREADABLE_MANIFEST_ITEM_ID}", None)
        committed = set(committed_ids or [])
        for item in manifest.get("items", []):
            iid = item.get("item_id", "")
            key = f"{scope}|{iid}"
            if iid in committed:
                counts.pop(key, None)
            else:
                approval_id = approval_ids.get(str(iid))
                if approval_id:
                    reason = str(
                        item.get("note") or t.dispatch_last_error
                        or "worker did not complete the reviewed action"
                    )[:1000]
                    _return_approval_for_review(t, approval_id, reason)
                    counts.pop(key, None)
                    continue
                bump(key, item.get("type", ""), item.get("status", "pending"))
    try:
        tmp = str(t.unacked_file) + ".tmp"
        with open(tmp, "w") as f:
            json.dump(counts, f, indent=2)
        os.replace(tmp, t.unacked_file)
    except OSError:
        pass


import re as _re

# The slack-tooling-outage recovery matcher, mirroring the original shell orchestrator's jq in mark_recovered_if_blocked.
_SLACK_TOOL = _re.compile(r"slack[_ *-]+(mcp|tools?)")
_OUTAGE = _re.compile(r"unavailable|outage|not (exposed|registered|authenticated|connected)|"
                      r"absent|no[ -]such[ -]tool|protocol|malformed|failed to connect|"
                      r"needs authentication")


def quest_has_recovery_evidence(t, qid, source):
    """True iff this tick saw all of the quest's `source` watches read cleanly (a source_recovered
    row) AND nothing unsafe (skip/error/misconfig) for the quest — the same awk over the results
    that the original shell orchestrator runs. Guards against clearing a blocker on a half-healthy tick."""
    recovered = any(r["qid"] == qid and r["status"] == "source_recovered" and r.get("type") == source
                    for r in t.results)
    unsafe = any(r["qid"] == qid and r["status"] in ("skip", "error", "misconfig")
                 for r in t.results)
    return recovered and not unsafe


def mark_recovered_if_blocked(t, qid, source, note, run_start_utc):
    """If the quest's last timeline event is a `blocked` from BEFORE this dispatch, and it is a
    Slack-tooling outage that the worker's successful Slack read now clears, append a recovery
    `note` so the dashboard blocker lifts. Faithful port of the original shell orchestrator; fails closed on anything
    ambiguous (missing/malformed ts, non-slack source, business-dependency blockers)."""
    timeline = t.quests_dir / qid / "timeline.ndjson"
    if not timeline.exists():
        return
    try:
        last = [ln for ln in timeline.read_text().splitlines() if ln.strip()][-1]
        rec = json.loads(last)
    except (IndexError, ValueError, OSError):
        return
    if rec.get("event") != "blocked":
        return
    # A later successful read proves access recovered, not whether an earlier
    # write landed. Only explicit delivery reconciliation can clear this blocker.
    if (rec.get("blocker_kind") == "delivery_uncertain"
            or rec.get("delivery_status") == "uncertain"):
        return
    # Never let this dispatch's own evidence clear a blocker created during the same dispatch.
    try:
        bt = dt_fromiso(rec.get("ts", ""))
        rs = dt_fromiso(run_start_utc)
        if not (bt and rs and bt < rs):
            return
    except Exception:
        return
    if source != "slack":
        return
    kind = rec.get("blocker_kind", "")
    if kind == "slack_tooling_outage":
        recoverable = True
    else:
        text = " ".join(str(rec.get(k, "")) for k in ("reason", "note")).lower()
        recoverable = bool(_SLACK_TOOL.search(text) and _OUTAGE.search(text))
    if not recoverable:
        return
    try:
        with open(timeline, "a") as f:
            f.write(json.dumps({"ts": t.now_utc, "event": "note", "note": note,
                                "recovered_from": "blocked", "recovered_source": source},
                               separators=(",", ":")) + "\n")
        t.log(f"RECOVERED: {qid} — {note}")
    except OSError:
        t.log(f"RECOVERY WRITE FAILED: {qid} — stale blocker left unchanged")


def dt_fromiso(s):
    try:
        return __import__("datetime").datetime.fromisoformat(str(s).replace("Z", "+00:00"))
    except (ValueError, TypeError):
        return None


def _find_quest_dir(t, qid):
    root = t.repo_root / "state" / "quests"
    for bucket in ("active", "completed", "archived"):
        candidate = root / bucket / qid
        if candidate.is_dir():
            return bucket, candidate
    return None, None


def commit_bootstrap(t, qid, acked):
    """Verify durable activation evidence and clear bootstrap state, or retry safely."""
    if BOOTSTRAP_ITEM_ID not in acked:
        t.log(f"BOOTSTRAP UNACKED [{qid}] — explicit bootstrap state retained.")
        t.event({"event": "gate_bootstrap_unacked", "quest": qid,
                 "run_id": t.dispatch_run_id})
        _record_progress(t, qid, [])
        return

    bucket, quest_dir = _find_quest_dir(t, qid)
    meta = t._read_json(quest_dir / "meta.json", None) if quest_dir else None
    watch_doc = t._read_json(quest_dir / "watch.json", None) if quest_dir else None
    watches = watch_doc.get("watches") if isinstance(watch_doc, dict) else None
    terminal = bucket in ("completed", "archived") and isinstance(meta, dict) \
        and meta.get("status") != "active"
    armed = bucket == "active" and isinstance(watches, list) and bool(watches)

    if not isinstance(meta, dict) or not isinstance(watches, list) or not (armed or terminal):
        t.log(f"BOOTSTRAP INCOMPLETE [{qid}] — no verified watch or terminal quest state; "
              "bootstrap flag retained.")
        t.event({"event": "gate_bootstrap_incomplete", "quest": qid,
                 "run_id": t.dispatch_run_id})
        _record_progress(t, qid, [])
        return

    if meta.get("sidequestor_bootstrap") is True:
        if not _clear_bootstrap_flag(t, qid, meta, quest_dir):
            _record_progress(t, qid, [])
            return
    t.log(f"BOOTSTRAP COMPLETE [{qid}] — "
          f"{'real watch installed' if armed else 'quest completed'}.")
    t.event({"event": "gate_bootstrap_success", "targets": [qid],
             "outcome": "armed" if armed else "completed"})
    _record_progress(t, qid, [BOOTSTRAP_ITEM_ID])


def commit_quest(t, qid, dirty_watches_json):
    is_bootstrap = any(
        w.get("quest_id") == qid and w.get("type") == BOOTSTRAP_ITEM_TYPE
        for w in dirty_watches_json
    )
    watch = t.quests_dir / qid / "watch.json"
    if not watch.exists() and not is_bootstrap:
        t.hold_reason = "watch_missing"
        t.settled = not watch.parent.exists()
        return
    if t.dispatch_exit not in (0, 124):
        t.hold_reason = "worker_error"
        t.log(f"WORKER FAILURE [{qid}] — exit {t.dispatch_exit}; watermarks left intact.")
        t.event({"event": "gate_dispatch_failure", "exit_code": t.dispatch_exit, "targets": [qid]})
        _record_progress(t, qid, [])
        return

    claimed = [w["watch_id"] for w in dirty_watches_json if w.get("quest_id") == qid
               and w.get("type") not in (BOOTSTRAP_ITEM_TYPE, "health_issue")]
    if hasattr(t, "claim_id") and claimed and not coordinator.current(t, qid, t._read_json(watch, {}), claimed):
        t.hold_reason = "stale_watch"
        if not coordinator.held(t, qid):
            coordinator.hold(t, qid)
        _record_progress(t, qid, [])
        t.event({"event": "gate_stale_claim", "quest": qid})
        return
    # Watch-guard: revert any illegal rewrite of a pre-existing entry (appends are kept).
    cpg = t.run(t.py(t.helper("ledger", "watch-guard.py"), "verify", qid))
    if cpg.returncode != 0:
        detail = (cpg.stdout or "").strip()
        t.log(f"WATCH GUARD [{qid}] — worker modified existing entries; repaired: {detail}")
        try:
            t.event({"event": "gate_watch_tampered", "quest": qid, "detail": json.loads(detail)})
        except ValueError:
            pass
    t.run(t.py(t.helper("ledger", "watch-guard.py"), "clear", qid))

    cpa = t.run(t.py(t.helper("ledger", "ack-watch.py"), "acked", t.dispatch_run_id))
    if cpa.returncode != 0:
        t.hold_reason = "ack_unreadable"
        t.log(f"ACK MANIFEST UNREADABLE [{qid}] — no watermark advanced.")
        t.event({"event": "gate_ack_manifest_unreadable", "quest": qid,
                 "run_id": t.dispatch_run_id})
        _record_progress(t, qid, [])
        return
    acked = [x for x in (cpa.stdout or "").splitlines() if x.strip()]

    if is_bootstrap:
        commit_bootstrap(t, qid, acked)
        return

    decision_in = {"quest_id": qid, "acked": acked, "dirty_watches": dirty_watches_json}
    cpd = t.run(t.py(t.helper("ledger", "commit.py"), json.dumps(decision_in)))
    try:
        decision = json.loads(cpd.stdout)
    except ValueError:
        decision = {}

    cpsum = t.run(t.py(t.helper("ledger", "ack-watch.py"), "summary", t.dispatch_run_id))
    t.log(f"ACK SUMMARY [{qid}] {(cpsum.stdout or '').strip()}")

    # A worker can explicitly decline an item. Preserve its normal retry backoff
    # rather than stranding the quest behind a crash hold.
    manifest = t._read_json(t.manifest_dir / f"dispatch-{t.dispatch_run_id}.json", {}) or {}
    blocked = {item.get("item_id") for item in manifest.get("items", [])
               if item.get("status") == "blocked" and item.get("acked_utc")}
    t.hold_reason = "timeout" if t.dispatch_exit == 124 else "ack_missing"
    if cpd.returncode or "acked" not in decision:
        t.hold_reason = "commit_error"
    if not (decision.get("acked") or []):
        t.settled = bool(claimed) and set(claimed).issubset(blocked)
        t.log(f"NO ACKS [{qid}] — worker exited 0 without a committable item; every watermark held.")
        t.event({"event": "gate_dispatch_unacked", "quest": qid, "run_id": t.dispatch_run_id})
        _record_progress(t, qid, [])
        return

    moves = decision.get("moves") or []
    if not advance_watches(t, qid, moves):
        t.hold_reason = "cursor_write"
        t.event({"event": "gate_watch_commit_held", "quest": qid, "run_id": t.dispatch_run_id})
        if claimed and hasattr(t, "claim_id") and not coordinator.held(t, qid):
            coordinator.hold(t, qid)
        _record_progress(t, qid, [])
        return
    committed_ids = decision.get("committed_ids") or []
    truncated = decision.get("truncated", 0) or 0
    if truncated > 0:
        t.log(f"BACKLOG [{qid}] — {truncated} acked watch(es) had a saturated window; cursor held.")
        t.event({"event": "gate_watch_backlog", "quest": qid, "watches": truncated})
    t.log(f"Advanced {len(moves)} acked watch watermark(s) for dirty quest {qid} (post-worker-success)")
    t.event({"event": "gate_dispatch_success", "targets": [qid], "acked": len(moves)})

    # If the worker read Slack cleanly on a quest that was blocked by a Slack-tooling outage,
    # clear the dashboard blocker with a recovery note (matches the original shell orchestrator).
    if t.dispatch_slack_read_ok == 1 and quest_has_recovery_evidence(t, qid, "slack"):
        mark_recovered_if_blocked(
            t, qid, "slack",
            "Every Slack watch was readable and the worker completed a successful Slack read "
            "after the previous tooling outage.", t.dispatch_start_utc)

    _record_progress(t, qid, committed_ids)
    t.settled = bool(claimed) and set(claimed).issubset(blocked.union(decision["acked"]))


def commit_reactions(t):
    # Worker exit is not a reliable business receipt: terminal per-item acks
    # survive a later worker failure, and their status updates still need delivery.
    lifecycle = reaction_lifecycle.Lifecycle(t.repo_root, t.env)
    try:
        lifecycle.recover()
        lifecycle.prune_pending()
        manifest = t._read_json(t.manifest_dir / f"dispatch-{t.dispatch_run_id}.json", {}) or {}
        for item in manifest.get('items', []):
            if not item.get('acked_utc'):
                lifecycle.request(item, 'blocked', reason='Worker stopped without an outcome receipt.')
        reaction_lifecycle.kick(t.repo_root, t.env)
    except Exception as exc:
        t.log(f"REACTION STATUS FAILED — {type(exc).__name__}: {exc}")
    if t.dispatch_exit not in (0, 124):
        t.log(f"WORKER FAILURE [reactions] — exit {t.dispatch_exit}; pending_reactions.json left intact.")
        t.event({"event": "gate_dispatch_failure", "exit_code": t.dispatch_exit,
                 "targets": ["reactions"]})
        return
    # Lifecycle pruning can leave the manifest as the only evidence of completion.
    pruned = not t.pending_reactions.exists()
    if not pruned:
        cpsum = t.run(t.py(t.helper("ledger", "ack-watch.py"), "summary", t.dispatch_run_id))
        t.log(f"ACK SUMMARY [reactions] {(cpsum.stdout or '').strip()}")

    manifest = t._read_json(t.manifest_dir / f"dispatch-{t.dispatch_run_id}.json", None)
    items = manifest.get("items") if isinstance(manifest, dict) else None
    if not isinstance(items, list) or not items or not all(isinstance(i, dict) for i in items):
        t.event({"event": "gate_reactions_unknown", "run_id": t.dispatch_run_id})
        return
    if pruned:
        if all(i.get("acked_utc") and i.get("status") in ("handled", "nothing_to_do")
               for i in items):
            t.event({"event": "gate_dispatch_success", "targets": ["reactions"]})
        else:
            t.event({"event": "gate_reactions_partial", "run_id": t.dispatch_run_id})
        return
    pending = t._read_json(t.pending_reactions, None)
    if not isinstance(pending, dict):
        t.event({"event": "gate_reactions_unknown", "run_id": t.dispatch_run_id})
        return
    counts = t._read_json(t.unacked_file, {}) or {}
    if not isinstance(counts, dict):
        counts = {}
    promote = t.unacked_promote
    done = {i.get("item_id") for i in manifest.get("items", [])
            if i.get("status") in ("handled", "nothing_to_do")}
    state_files = {t.reaction_emojis["process"]: "claude_intensifies_replied.json",
                   t.reaction_emojis["draft"]: "writing_hand_replied.json",
                   t.reaction_emojis["save"]: "floppy_disk_saved.json",
                   t.reaction_emojis["adopt"]: "incoming_envelope_adopted.json",
                   t.reaction_emojis["expand"]: "magic_wand_expanded.json"}
    state_dir = t.repo_root / "state"
    parked, remaining = [], {}
    status_by_iid = {i.get("item_id"): i.get("status", "pending")
                     for i in manifest.get("items", [])}
    for emoji, ts_list in pending.items():
        keep = []
        for ts in ts_list:
            iid = f"{emoji}:{ts}"
            key = f"reactions|{iid}"
            if iid in done:
                counts.pop(key, None)
                continue
            rec = counts.get(key) or {}
            rec["count"] = int(rec.get("count", 0)) + 1
            rec["first_utc"] = rec.get("first_utc") or t.now_utc
            rec["last_utc"] = t.now_utc
            rec["type"] = emoji
            counts[key] = rec
            if rec["count"] >= promote and emoji in state_files:
                # Persist a real Inbox review before removing the retry item. The
                # spinner becomes an honest blocked marker, never a fake success.
                try:
                    lifecycle.review({'item_id': iid},
                        f"Stopped after {rec['count']} dispatches without progress. Last status: "
                        f"{status_by_iid.get(iid, 'pending')}. Reconcile before retrying.")
                    reaction_lifecycle.kick(t.repo_root, t.env)
                except Exception as exc:
                    t.log(f"REACTION REVIEW FAILED [{iid}] — {type(exc).__name__}: {exc}")
                    keep.append(ts)
                    continue
                sp = state_dir / state_files[emoji]
                sdata = t._read_json(sp, {}) or {}
                notes = sdata.setdefault("skipped_notes", {})
                notes[ts] = (f"parked by triage after {rec['count']} dispatch(es) with no "
                             f"progress (last status: {rec.get('last_status','pending')}) — needs review")
                try:
                    stmp = str(sp) + ".tmp"
                    with open(stmp, "w") as f:
                        json.dump(sdata, f, indent=2)
                    os.replace(stmp, sp)
                    counts.pop(key, None)
                    parked.append(iid)
                    continue
                except OSError:
                    pass
            rec["last_status"] = status_by_iid.get(iid, "pending")
            keep.append(ts)
        if keep:
            remaining[emoji] = keep
    try:
        ctmp = str(t.unacked_file) + ".tmp"
        with open(ctmp, "w") as f:
            json.dump(counts, f, indent=2)
        os.replace(ctmp, t.unacked_file)
    except OSError:
        pass
    if parked:
        t.log("reactions: parked " + ", ".join(parked) + " into skipped_notes (no progress)")
    if remaining:
        try:
            tmp = str(t.pending_reactions) + ".tmp"
            with open(tmp, "w") as f:
                json.dump(remaining, f, indent=2)
            os.replace(tmp, t.pending_reactions)
        except OSError:
            pass
        t.log("REACTIONS PARTIAL — unacked/blocked reactions retained in pending_reactions.json.")
        t.event({"event": "gate_reactions_partial", "run_id": t.dispatch_run_id})
    else:
        try:
            os.unlink(t.pending_reactions)
        except OSError:
            pass
        t.log("Cleared pending_reactions.json (every reaction progressed)")
        t.event({"event": "gate_dispatch_success", "targets": ["reactions"]})


def pace(interval):
    """A review can end the pause early. Keep reaction probes on their usual cadence."""
    try:
        owner = Tick()
    except (OSError, ValueError, tick_state.BadEnvKnob, SystemExit):
        owner = None
    until = time.monotonic() + interval
    while True:
        remaining = until - time.monotonic()
        if remaining <= 0:
            return
        deadline = min(until, time.monotonic() + BUSY_POLL_SECONDS)
        while time.monotonic() < deadline:
            if owner and take_review_wake(owner):
                return
            time.sleep(max(0, min(REVIEW_POLL_SECONDS, deadline - time.monotonic())))
        if time.monotonic() >= until:
            return
        try:
            t = Tick()
            if (coordinator.slots(t) <= 1 or not t.slack_checkers_enabled or
                    t.env.get("DRY_RUN") == "1" or t.pending_reactions.exists()):
                continue
            with (t.log_dir / "triage.lock").open("a") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                if not t.pending_reactions.exists():
                    check_reactions(t)
                    if t.reactions_dirty:
                        return
        except (OSError, ValueError, tick_state.BadEnvKnob, SystemExit):
            continue


def loop_once(interval):
    """Run one normal tick, then wait only for the unused part of its period."""
    started = time.monotonic()
    code = main()
    if code:
        # The shell counts failures immediately and gives them a full retry pause.
        return code
    # main() has released the tick lock. Approval wakes and reaction probes
    # can still interrupt the idle portion of a short sweep.
    finished = time.time()
    remaining = interval - (time.monotonic() - started)
    if remaining > 0:
        pace(remaining)
    # Dashboard and health readers compare second-resolution UTC stamps.
    # Don't let the next start look identical to the previous completion.
    boundary = int(finished) + 1 - time.time()
    if 0 < boundary <= 1:
        time.sleep(boundary)
    return 0


def main():
    if len(sys.argv) == 3 and sys.argv[1] == "--pace":
        pace(float(sys.argv[2]))
        return 0
    # ── Config + knob validation (Config raises BadEnvKnob → exit 2 like the shell) ──
    try:
        t = Tick()
    except (tick_state.BadEnvKnob, ValueError, SystemExit) as e:
        # Best-effort run-log; repo paths are derivable without the knobs.
        try:
            root = tick_state._repo_root(_HERE)
            with open(root / "state" / "run-log.ndjson", "a") as f:
                f.write(json.dumps({"ts": _now_utc(), "event": "gate_bad_env_knob",
                                    "bad": str(e)}) + "\n")
        except Exception:
            pass
        try:
            system_health.configuration_failure(str(e))
        except Exception as exc:
            sys.stderr.write(f"Could not queue configuration review: {exc}\n")
        sys.stderr.write(f"INVALID CONFIGURATION — {e}. Refusing to run.\n")
        return 2

    os.makedirs(t.log_dir, exist_ok=True)
    os.makedirs(t.quests_dir, exist_ok=True)
    os.makedirs(os.path.dirname(t.triage_state), exist_ok=True)

    # ── Single-instance lock ──────────────────────────────────────────────────
    # The loop fires regardless of whether the previous tick finished, and a worker
    # dispatch can take minutes, so two ticks could race watch.json / the run log. Take
    # an exclusive non-blocking flock; if another tick holds it, skip this one (exit 0).
    # The OS releases the lock when this process exits, so no cleanup is needed. Mirrors
    # the original shell orchestrator's flock — NOT covered by the differential harness (it runs a single tick),
    # so it lives here in the sequencer, not in a golden.
    import fcntl
    lockfile = t.log_dir / "triage.lock"
    holderfile = t.log_dir / "triage.lock.holder"
    lock_fd = open(lockfile, "a")
    try:
        fcntl.flock(lock_fd.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        holder = "unknown"
        try:
            holder = holderfile.read_text().strip() or "unknown"
        except OSError:
            pass
        t.log(f"SKIP — previous triage still running (holder pid: {holder}). Will retry next tick.")
        t.event({"event": "gate_skip_locked", "holder_pid": holder})
        lock_fd.close()
        return 0
    try:
        holderfile.write_text(str(os.getpid()))
    except OSError:
        pass

    # _on_exit in a finally so log rotation / notify / v2-sync (and the completion stamp) run on
    # ANY exit, including an unhandled exception mid-tick — matching the original shell orchestrator's `trap _on_exit
    # EXIT`. Only a SIGKILL/hang skips it, which is exactly the "started but never completed"
    # state health-monitor is built to catch.
    try:
        code = run_tick(t)
        if t.results:
            try:
                health = system_health.Health(t.repo_root, t.env)
                if "tick-crash" in health.sources:
                    health.observe("tick-crash", healthy=True)
                    health.reconcile(can_launch=system_health.harness_problem(t.env) is None)
            except Exception as exc:
                t.log(f"TICK RECOVERY SYNC FAILED — {exc}")
        return code
    except Exception as exc:
        detail = system_health.safe_error(f"{type(exc).__name__}: {exc}")
        t.log(f"TICK ABORTED — {detail}")
        try:
            health = system_health.Health(t.repo_root, t.env)
            health.helper("ensure-inbox")
            health.observe("tick-crash", kind="config", reason=f"Sidequestor tick aborted: {detail}",
                           diagnosis_unavailable=True)
            health.reconcile(can_launch=False)
        except Exception as review_error:
            t.log(f"COULD NOT QUEUE TICK FAILURE — {review_error}")
        return 1
    finally:
        try:
            _on_exit(t)
        finally:
            lock_fd.close()


def _on_exit(t):
    """Post-run hook — mirrors the original shell orchestrator _on_exit. Stamps completion, rotates logs, notifies,
    syncs. All best-effort; a failure here never changes the tick's verdict."""
    t._bump_state(last_triage_completed_utc=_now_utc())
    for argv in (t.py(t.helper("ops", "rotate-logs.py")),
                 t.py(t.helper("ops", "notify.py")),
                 ["bash", t.helper("ops", "sync-yaas-v2.sh")]):
        try:
            t.run(argv)
        except Exception:
            pass


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--loop-once":
        sys.exit(loop_once(float(sys.argv[2])))
    sys.exit(main())
