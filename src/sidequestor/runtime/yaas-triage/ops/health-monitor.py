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
health-monitor.py — the dead-man switch. Runs OUTSIDE triage.

Why this exists
───────────────
The whole system can be dead for hours while every surface still says it is fine. Two
ways that happens:

  * A crashing tick. `triage-loop.sh` swallows the orchestrator's exit code behind
    `|| true`, so if every tick crashes on import, launchd still reports a healthy
    long-running job.
  * launchd's StartInterval delivery silently stopping (a macOS update is enough to do
    it). Same outcome: nothing looks wrong.

Both share a property: a health check living inside triage cannot detect triage being
dead. So this runs as its own package-owned launchd job, shares no code path
with the triage loop, and is deliberately dependency-free: it reads state files and
shells out to `osascript`. Nothing it does can be broken by the thing it watches.

What it checks
──────────────
  triage_stalled     no tick has completed and no healthy dispatch explains it
  tick_hung          an open tick exceeded the normal or dispatch-aware ceiling
  worker_unhealthy   a current dispatch lost its heartbeat or exceeded its timeout
  tick_failures      the orchestrator has exited non-zero N times in a row
  checker_stuck      a watch's checker has failed enough to be promoted to misconfig
  approval_stuck     an approval has sat in `executing` past any plausible run
  health_events      misconfigured watch / budget breach / saturated window / breaker
  state_unreadable   last-run.json is missing or corrupt

Usage
─────
  health-monitor.py [--notify] [--repo <path>] [--json]

  --notify   fire desktop notifications (the launchd job passes this; tests do not)
  --repo     override the repo root, for tests
  --json     print the full status object rather than a one-line summary

Always writes state/health-status.json so the dashboard can render the same verdict.
Exits 0 when healthy, 1 when any condition is firing, so it is usable by hand and in
tests. Notification dedup lives in state/triage/health-alerts.json: each condition
re-notifies only when its signature changes or after a cooldown, so a persistent
fault does not shout every five minutes.
"""

import json
import math
import os
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

_RUNTIME_ROOT = Path(
    os.environ.get("SIDEQUESTOR_RUNTIME_ROOT")
    or os.environ.get("YAAS_RUNTIME_ROOT", Path(__file__).resolve().parents[2])
)
sys.path.insert(0, str(_RUNTIME_ROOT / "yaas-triage"))
from tick_state import load_environment, Config, BadEnvKnob

# Thresholds. Defaults are deliberately loose enough not to cry wolf; every one is
# overridable so a slower install can tune it. ``configure`` refreshes them from the
# workspace dotenv before the monitor runs; launchd does not source that file itself.
STALL_MIN = 10.0
HUNG_MIN = 75.0
FAIL_STREAK = 5
CHECKER_PROMOTE = 6
APPROVAL_STUCK_MIN = 45.0
EVENT_LOOKBACK_MIN = 60.0
COOLDOWN_MIN = 360.0
WORKER_TIMEOUT_S = 1800.0
TICK_BUDGET_S = 3600.0
WORKER_HEARTBEAT_GRACE_S = 60.0
WORKER_EXIT_GRACE_S = 300.0
WORKER_TIMEOUT_GRACE_S = 120.0
CLOCK_SKEW_S = 30.0
TRANSIENT_ALERT_CONFIRM_MIN = 1.0


def configure(environment):
    """Apply the effective workspace environment to the monitor thresholds."""
    global STALL_MIN, HUNG_MIN, FAIL_STREAK, CHECKER_PROMOTE
    global APPROVAL_STUCK_MIN, EVENT_LOOKBACK_MIN, COOLDOWN_MIN
    global WORKER_TIMEOUT_S, TICK_BUDGET_S, WORKER_HEARTBEAT_GRACE_S

    def number(key, default, integer=False):
        try:
            value = float(environment.get(key, default))
        except (TypeError, ValueError):
            return int(default) if integer else float(default)
        if not math.isfinite(value) or value <= 0:
            return int(default) if integer else float(default)
        if integer and value != int(value):
            return int(default)
        return int(value) if integer else value

    STALL_MIN = number("YAAS_HEALTH_STALL_MIN", 10)
    HUNG_MIN = number("YAAS_HEALTH_HUNG_MIN", 75)
    FAIL_STREAK = max(1, number("YAAS_HEALTH_FAIL_STREAK", 5, integer=True))
    CHECKER_PROMOTE = max(1, number("YAAS_CHECKER_ERROR_PROMOTE", 6, integer=True))
    APPROVAL_STUCK_MIN = number("YAAS_HEALTH_APPROVAL_STUCK_MIN", 45)
    EVENT_LOOKBACK_MIN = number("YAAS_HEALTH_EVENT_LOOKBACK_MIN", 60)
    COOLDOWN_MIN = number("YAAS_HEALTH_COOLDOWN_MIN", 360)
    WORKER_TIMEOUT_S = number("YAAS_WORKER_TIMEOUT", 1800)
    TICK_BUDGET_S = number("YAAS_TICK_DISPATCH_BUDGET", 3600)
    WORKER_HEARTBEAT_GRACE_S = max(
        60.0, 2 * number("YAAS_WORKER_HEARTBEAT_SECONDS", 15) + 15.0)

WATCHED_EVENTS = {
    "gate_watch_misconfigured":      "a watch is misconfigured and has stopped being checked",
    "gate_budget_exceeded":          "a spend/dispatch ceiling was hit; dispatch is withheld",
    "gate_watch_backlog":            "a watch's window saturated; its cursor is held",
    "gate_target_breaker_open":      "a target's hourly breaker opened",
    "gate_ack_manifest_unreadable":  "an ack manifest could not be read; work is held",
    "gate_quest_unreadable":         "a quest's watch.json is invalid",
}


def _now():
    return datetime.now(timezone.utc)


def _parse(raw):
    if not raw:
        return None
    try:
        parsed = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
        return parsed.replace(tzinfo=timezone.utc) if parsed.tzinfo is None else parsed
    except (TypeError, ValueError):
        return None


def _age_min(stamp):
    t = _parse(stamp)
    return None if t is None else (_now() - t).total_seconds() / 60.0


def _read_json(path, default=None):
    try:
        with open(path) as f:
            return json.load(f)
    except Exception:
        return default


def _setting(repo, key, default=""):
    """Read an install setting using the same resolver as the triage loop."""
    value = load_environment(repo).get(key)
    return str(value).strip() if value not in (None, "") else default


def _dispatch_state(last_run: dict, worker: dict, now=None) -> str:
    """Classify a worker belonging to the open tick, using lifecycle timestamps only."""
    now = now or _now()
    started = _parse(last_run.get("tick_started_utc"))
    completed = _parse(last_run.get("last_triage_completed_utc"))
    if not started or (completed and started <= completed):
        return "none"
    if not isinstance(worker, dict) or worker.get("schema") != 1:
        return "none"
    worker_started = _parse(worker.get("started_at"))
    if not worker_started or worker_started < started:
        return "none"
    if worker.get("state") == "exited":
        ended = _parse(worker.get("ended_at"))
        if ended and ended >= started and -CLOCK_SKEW_S <= (now - ended).total_seconds() <= WORKER_EXIT_GRACE_S:
            return "gap"
        return "none"
    if worker.get("state") != "running":
        return "none"
    heartbeat = _parse(worker.get("heartbeat_at"))
    heartbeat_age = (now - heartbeat).total_seconds() if heartbeat else float("inf")
    worker_age = (now - worker_started).total_seconds()
    if not -CLOCK_SKEW_S <= heartbeat_age <= WORKER_HEARTBEAT_GRACE_S or worker_age < -CLOCK_SKEW_S:
        return "stale_heartbeat"
    try:
        timeout = float(worker.get("timeout_s"))
        if not math.isfinite(timeout) or timeout <= 0:
            raise ValueError
    except (TypeError, ValueError):
        timeout = WORKER_TIMEOUT_S
    if worker_age > timeout + WORKER_TIMEOUT_GRACE_S:
        return "overdue"
    return "active"


class Health:
    def __init__(self, repo: Path):
        self.repo = repo
        self.state = repo / "state"
        self.problems = []   # (key, signature, headline, detail)
        self.notes = []
        self.post_dispatch_gap = False

    def flag(self, key, signature, headline, detail=""):
        self.problems.append({"key": key, "signature": str(signature),
                              "headline": headline, "detail": detail})

    # ── the triage loop itself ────────────────────────────────────────────────
    def check_triage_liveness(self):
        path = self.state / "triage" / "last-run.json"
        d = _read_json(path)
        if not isinstance(d, dict):
            self.flag("state_unreadable", "missing" if not path.exists() else "corrupt",
                      "triage state unreadable",
                      f"{path} is {'missing' if not path.exists() else 'not valid JSON'}")
            return

        completed = d.get("last_triage_completed_utc")
        started   = d.get("tick_started_utc")
        worker = _read_json(self.state / "triage" / "worker-current.json", {})
        if isinstance(worker, dict) and isinstance(worker.get("members"), dict):
            for member in worker["members"].values():
                if _dispatch_state(d, member) in ("overdue", "stale_heartbeat"):
                    worker = member
                    break
        worker_state = _dispatch_state(d, worker)
        st, cp = _parse(started), _parse(completed)
        worker_started = _parse(worker.get("started_at")) if isinstance(worker, dict) else None
        worker_ended = _parse(worker.get("ended_at")) if isinstance(worker, dict) else None
        self.post_dispatch_gap = bool(
            st and (cp is None or st > cp) and isinstance(worker, dict)
            and worker.get("schema") == 1 and worker.get("state") == "exited"
            and worker_started and worker_started >= st and worker_ended and worker_ended >= st)
        tick_age = (_now() - st).total_seconds() / 60.0 if st and (cp is None or st > cp) else None
        # Several workers may run in one tick. Allow the dispatch budget plus one
        # worker timeout and bookkeeping before declaring the whole tick hung.
        hard_hung_min = max(HUNG_MIN, (TICK_BUDGET_S + WORKER_TIMEOUT_S) / 60.0 + 15.0)
        if worker_state in ("active", "gap", "stale_heartbeat", "overdue"):
            if worker_state in ("stale_heartbeat", "overdue"):
                run_ref = worker.get("run_ref") or worker.get("started_at") or "unknown"
                detail = ("worker heartbeat stopped" if worker_state == "stale_heartbeat"
                          else "worker exceeded its timeout and cleanup grace")
                targets = ", ".join(map(str, worker.get("targets") or [])) or "unknown"
                self.flag("worker_unhealthy", f"{run_ref}:{worker_state}",
                          "dispatch worker needs attention",
                          f"{detail}; target(s): {targets}. Check logs/worker-latest.log")
            elif worker_state == "active":
                self.notes.append("current triage tick is dispatching with a fresh worker heartbeat")
            else:
                self.notes.append("current triage tick is between dispatch workers")
            if tick_age is not None and tick_age > hard_hung_min:
                self.flag("tick_hung", f"tick:{started}",
                          "triage tick exceeded its dispatch ceiling",
                          f"tick began {int(tick_age)} minutes ago; check logs/triage.log")
            return

        comp_age = _age_min(completed)
        if comp_age is None:
            self.flag("triage_stalled", "no-completion-stamp",
                      "triage has never recorded a completed tick",
                      "last_triage_completed_utc is missing or unparseable")
        elif comp_age > STALL_MIN:
            self.flag("triage_stalled", f"since:{completed}",
                      "triage is not running",
                      f"no tick has completed for {int(comp_age)} minutes "
                      f"(threshold {int(STALL_MIN)}m). Check: sq doctor")
        else:
            self.notes.append(f"last tick completed {comp_age:.1f}m ago")

        # A tick that STARTED but never finished is the crash-loop shape that went
        # undetected for 6.5 hours. It is only meaningful when the start stamp is
        # newer than the completion stamp.
        if st and (cp is None or st > cp):
            hung_for = (_now() - st).total_seconds() / 60.0
            if hung_for > hard_hung_min:
                self.flag("tick_hung", f"tick:{started}",
                          "a triage tick started and never finished",
                          f"tick began {int(hung_for)} minutes ago and has not completed "
                          f"(threshold {int(hard_hung_min)}m). Check logs/worker-latest.log")

    def check_tick_failures(self):
        path = self.state / "triage" / "consecutive-tick-failures"
        try:
            n = int(path.read_text().strip() or 0)
        except Exception:
            return
        if n >= FAIL_STREAK:
            self.flag("tick_failures", str(n),
                      f"the orchestrator has failed {n} ticks in a row",
                      "triage-loop.sh discards exit codes, so this counter is the only "
                      "signal. Check logs/triage.err.log")
        elif n:
            self.notes.append(f"{n} consecutive tick failure(s), under the threshold")

    # ── work that has silently stopped moving ────────────────────────────────
    def check_checker_health(self):
        d = _read_json(self.state / "triage" / "checker-health.json", {}) or {}
        try:
            live = Config(_RUNTIME_ROOT / 'yaas-triage', repo_root=self.repo).active_checker_ids()
        except (BadEnvKnob, OSError, ValueError):
            live = None  # Keep failure evidence and keep the monitor running.
            self.notes.append('Cannot filter checker health: configuration is unreadable or invalid')
        if live is not None:
            d = {wid: rec for wid, rec in d.items() if wid in live}
        stuck = {k: v for k, v in d.items()
                 if isinstance(v, dict) and int(v.get("consecutive_errors", 0)) >= CHECKER_PROMOTE}
        if stuck:
            first = next(iter(stuck.items()))
            self.flag("checker_stuck", ",".join(sorted(stuck)),
                      f"{len(stuck)} watch checker(s) have failed past the promotion threshold",
                      f"e.g. {first[0]}: {first[1].get('last_error', '')[:90]}")
        elif d:
            self.notes.append(f"{len(d)} watch(es) in checker backoff, none promoted")

    def check_stuck_approvals(self):
        d = _read_json(self.state / "pending-approvals.json", {}) or {}
        stuck = []
        for item in d.get("items", []):
            if not isinstance(item, dict) or item.get("status") != "executing":
                continue
            # lease_expires_at is item 7's mechanism and may not exist yet; fall back
            # to the age of executing_at, which does.
            lease = _parse(item.get("lease_expires_at"))
            if lease is not None:
                if lease < _now():
                    stuck.append(item)
                continue
            age = _age_min(item.get("executing_at"))
            if age is not None and age > APPROVAL_STUCK_MIN:
                stuck.append(item)
        if stuck:
            ids = ",".join(sorted(i.get("id", "?") for i in stuck))
            self.flag("approval_stuck", ids,
                      f"{len(stuck)} approved action(s) stuck mid-execution",
                      "its execution lease has expired, so the send may or may not have "
                      f"landed and it needs reconciling rather than resending. ids: {ids[:120]}")

    def check_recent_events(self):
        path = self.state / "run-log.ndjson"
        if not path.exists():
            return
        cutoff = _now() - timedelta(minutes=EVENT_LOOKBACK_MIN)
        seen = {}
        try:
            with open(path) as f:
                for line in f:
                    if not line.startswith("{"):
                        continue
                    try:
                        e = json.loads(line)
                    except Exception:
                        continue
                    if not isinstance(e, dict):
                        continue
                    ev = e.get("event")
                    if ev not in WATCHED_EVENTS:
                        continue
                    if (_setting(self.repo, "YAAS_SLACK_CHECKERS_ENABLED", "1") == "0"
                            and str(e.get("type", "")).startswith("slack_")):
                        continue
                    t = _parse(e.get("ts"))
                    if t is None or t < cutoff:
                        continue
                    seen.setdefault(ev, []).append(e)
        except OSError:
            return
        for ev, hits in seen.items():
            detail = hits[-1].get("reason") or hits[-1].get("quest") or hits[-1].get("target") or ""
            self.flag(f"event:{ev}", f"{len(hits)}@{hits[-1].get('ts','')}",
                      WATCHED_EVENTS[ev],
                      f"{len(hits)} in the last {int(EVENT_LOOKBACK_MIN)}m — {str(detail)[:100]}")

    def run(self):
        self.check_triage_liveness()
        self.check_tick_failures()
        self.check_checker_health()
        self.check_stuck_approvals()
        self.check_recent_events()
        return self


def _should_notify(alerts: dict, prob: dict) -> bool:
    """Alert on a genuinely new condition, on a changed signature, or after the
    cooldown. Without this a permanent fault would notify every five minutes and get
    muted by the human, which is worse than not alerting at all."""
    prev = alerts.get(prob["key"])
    if not isinstance(prev, dict):
        return True
    if prev.get("signature") != prob["signature"]:
        return True
    age = _age_min(prev.get("at"))
    return age is None or age > COOLDOWN_MIN


def _recent_fired(rec) -> dict | None:
    """Find the last fired alert, including one preserved beneath a pending change."""
    if not isinstance(rec, dict):
        return None
    candidate = rec.get("previous") if rec.get("pending_since") else rec
    if not isinstance(candidate, dict) or not candidate.get("signature"):
        return None
    age = _age_min(candidate.get("at"))
    return candidate if age is not None and age <= COOLDOWN_MIN else None


def _retain_alert_history(alerts: dict, problems: list) -> dict:
    """Keep fired incidents through the cooldown, even if a condition briefly clears."""
    live = {p["key"] for p in problems}
    kept = {}
    for key, rec in alerts.items():
        if not isinstance(rec, dict):
            continue
        if key in live:
            kept[key] = rec
        else:
            fired = _recent_fired(rec)
            if fired:
                kept[key] = fired
    return kept


def _notify(headline, detail, cmd=None):
    title, subtitle, body = "Sidequestor health", headline, detail[:200]
    if cmd:
        subprocess.run([cmd, title, subtitle, body], check=False)
        return
    script = (f'display notification {json.dumps(body)} '
              f'with title {json.dumps(title)} subtitle {json.dumps(subtitle)}')
    subprocess.run(["osascript", "-e", script], check=False,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def _repo_root(start):
    """The repo root is the nearest ancestor directory that contains yaas-triage/.

    NOT counted as `parent.parent`: that is correct only while every script sits directly
    in yaas-triage/, and silently resolves to yaas-triage/ itself once a script moves into
    a subdirectory, producing a parallel state/ tree nothing reads. NOT keyed on AGENTS.md
    (a fresh clone has only CLAUDE.example.md) and NOT on .git (two git dirs here, none in
    fixtures). Ambient $REPO_ROOT is deliberately ignored: a stale value pointing at another
    checkout would pass any marker check and silently redirect writes. Test fixtures copy
    the whole tree, so the walk-up finds the fixture on its own.

    Kept byte-identical across every file that needs it; tests/behaviour/repo-root.test.sh
    asserts that, because a shared module would need sys.path handling whose own path is
    depth-dependent, which is the bug being fixed.
    """
    override = (os.environ.get("SIDEQUESTOR_WORKSPACE")
                or os.environ.get("YAAS_WORKSPACE"))
    if override:
        return Path(override).expanduser().resolve()
    p = Path(start).resolve()
    for d in (p, *p.parents):
        if (d / "yaas-triage").is_dir():
            return d
    raise SystemExit(f"cannot locate repo root above {start} (no ancestor has yaas-triage/)")


def main():
    args = sys.argv[1:]
    def opt(flag, default=None):
        return args[args.index(flag) + 1] if flag in args and args.index(flag) + 1 < len(args) else default



    workspace_override = (os.environ.get("SIDEQUESTOR_WORKSPACE")
                          or os.environ.get("YAAS_WORKSPACE")
                          or os.environ.get("YAAS_HEALTH_REPO_ROOT"))
    repo = Path(opt("--repo") or workspace_override
                or _repo_root(__file__))
    environment = load_environment(repo)
    configure(environment)
    notify_cmd = environment.get("YAAS_HEALTH_NOTIFY_CMD")

    h = Health(repo).run()
    healthy = not h.problems
    status = {
        "ts": _now().strftime("%Y-%m-%dT%H:%M:%SZ"),
        "healthy": healthy,
        "problems": h.problems,
        "notes": h.notes,
    }

    # Always publish the monitor verdict for diagnostics; the dashboard derives its
    # live phase independently from the same lifecycle records and thresholds.
    out = repo / "state" / "health-status.json"
    try:
        out.parent.mkdir(parents=True, exist_ok=True)
        tmp = out.with_name(out.name + ".tmp")
        tmp.write_text(json.dumps(status, indent=2))
        os.replace(tmp, out)
    except OSError as exc:
        print(f"warn: could not write {out}: {exc}", file=sys.stderr)

    if "--notify" in args:
        alerts_path = repo / "state" / "triage" / "health-alerts.json"
        alerts = _read_json(alerts_path, {}) or {}
        fired = 0
        for prob in h.problems:
            if prob["key"] == "worker_unhealthy" or (prob["key"] == "triage_stalled" and h.post_dispatch_gap):
                prev = alerts.get(prob["key"])
                if not isinstance(prev, dict) or prev.get("signature") != prob["signature"]:
                    prior_fired = _recent_fired(prev)
                    if prior_fired and prior_fired["signature"] == prob["signature"]:
                        alerts[prob["key"]] = prior_fired
                        continue
                    alerts[prob["key"]] = {
                        "signature": prob["signature"], "pending_since": status["ts"],
                        **({"previous": prior_fired} if prior_fired else {})}
                    continue
                if prev.get("pending_since"):
                    age = _age_min(prev["pending_since"])
                    if age is None or age < TRANSIENT_ALERT_CONFIRM_MIN:
                        continue
            if not _should_notify(alerts, prob):
                continue
            _notify(prob["headline"], prob["detail"], notify_cmd)
            alerts[prob["key"]] = {"signature": prob["signature"], "at": status["ts"]}
            fired += 1
        alerts = _retain_alert_history(alerts, h.problems)
        try:
            alerts_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = alerts_path.with_name(alerts_path.name + ".tmp")
            tmp.write_text(json.dumps(alerts, indent=2))
            os.replace(tmp, alerts_path)
        except OSError:
            pass
        if fired:
            print(f"notified {fired} condition(s)", file=sys.stderr)

    if "--json" in args:
        print(json.dumps(status, indent=2))
    elif healthy:
        print("healthy — " + "; ".join(h.notes) if h.notes else "healthy")
    else:
        for prob in h.problems:
            print(f"PROBLEM {prob['key']}: {prob['headline']} — {prob['detail']}")

    return 0 if healthy else 1


if __name__ == "__main__":
    raise SystemExit(main())
