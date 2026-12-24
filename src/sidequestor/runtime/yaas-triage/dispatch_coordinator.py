"""Single-writer dispatch coordination under the workspace tick lease."""
import copy
import json
import os
import time
import math

from tick_state import worker_slots


def generation(entry):
    # Thread activity is maintained separately by housekeeping.
    return {k: v for k, v in entry.items() if k != "last_activity_ts"}


def current(t, qid, data, ids):
    expected = getattr(t, "checked_entries", {}).get(qid)
    if expected is None:
        return True
    actual = {w.get("watch_id"): generation(w) for w in (data or {}).get("watches", [])}
    return all(wid in expected and expected[wid] == actual.get(wid) for wid in ids)


def isolate(t, sequence):
    run = copy.copy(t)
    for name in ("env", "dirty_watches", "dirty_quests", "results", "checked_entries"):
        if hasattr(t, name):
            setattr(run, name, copy.deepcopy(getattr(t, name)))
    run.settled = False
    run.hold_reason = "commit_error"
    run.dispatch_launch_failed = False
    run.dispatched = sequence
    run.run_cwd = t.repo_root
    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    run.claim_id = f"run-{stamp}-{os.getpid()}-{sequence}"
    return run


def prepare(t, checkable):
    if t.env.get("DRY_RUN") == "1":
        return
    if slots(t) > 1 or t.env.get("SIDEQUESTOR_BUSY_POLL") == "1":
        t.checked_entries = {}


def claim_file(t, target):
    import hashlib
    key = hashlib.sha256(target.encode()).hexdigest()
    return t.manifest_dir / "dispatch-holds" / (key + ".json")


def hold(t, target):
    path = claim_file(t, target)
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        stream = path.open("x")
    except FileExistsError:
        return False
    with stream:
        json.dump({"target": target, "run_id": t.claim_id}, stream)
        stream.flush()
        os.fsync(stream.fileno())
    return True


def held(t, target):
    if hasattr(t, "manifest_dir") and claim_file(t, target).exists():
        t.log(f"Dispatch held for reconciliation: {target}")
        t.event({"event": "gate_dispatch_review", "target": target})
        return True
    return False


def slots(t):
    return worker_slots(t.env)


def resources(t, target):
    """Read-only overlap is safe. A shared approval must still have a single owner."""
    if target == "reactions":
        return {"reactions"}
    folder = t.quests_dir / target
    keys = {"quest:" + str(folder.resolve())}
    doc = t._read_json(folder / "watch.json", {}) or {}
    for watch in doc.get("watches", []):
        if watch.get("type") == "approval" and watch.get("approval_id"):
            keys.add("approval:" + str(watch["approval_id"]))
    return keys


def rejected_before_tools(path):
    """Only an explicit Codex startup rejection with a complete, tool-free trace."""
    try:
        with open(path) as stream:
            rows = [json.loads(line) for line in stream]
        return (bool(rows) and rows[0]["type"] == "thread.started"
                and rows[-1]["type"] == "turn.failed"
                and "403 Forbidden" in rows[-1]["error"]["message"]
                and "reasoning level" in rows[-1]["error"]["message"]
                and sum(r["type"] == "turn.started" for r in rows) == 1
                and all(r["type"] in ("thread.started","turn.started","error")
                        or (r["type"] == "item.completed" and r["item"]["type"] == "error")
                        for r in rows[:-1]))
    except (OSError, ValueError, KeyError, TypeError):
        return False


def reservation(t, active, width):
    """Share remaining spend among free slots. Re-read usage after every completion."""
    cp = t.run(t.py(t.helper("dispatch", "spend-window.py"), str(t.run_log)))
    try:
        usage = json.loads(cp.stdout)
        if cp.returncode or usage["dispatches_6h"] + len(active) + 1 > int(t.env.get("YAAS_MAX_DISPATCH_6H", "250")):
            return 0
        funds = min(float(t.env.get("YAAS_MAX_SPEND_1H", "40")) - usage["spend_1h"],
                    float(t.env.get("YAAS_MAX_SPEND_24H", "250")) - usage["spend_24h"])
        available = funds - sum(r.reserved for r in active)
        # Do not divide a viable budget into unusable sub-dollar reservations.
        # The admission gate requires at least one dollar per worker.
        if available < 1 or not math.isfinite(available) or width <= len(active):
            return 0
        funded_slots = min(width - len(active), math.floor(available))
        return math.floor(100 * available / funded_slots) / 100
    except (ValueError, TypeError, KeyError, OverflowError):
        return 0


# Persist only a classification, never a worker trace or message content.
HOLD_REASONS = {
    "supervision": ("Worker supervision stopped unexpectedly.",
                    "Check the worker log for the last completed action."),
    "worker_error": ("The worker failed after launch.",
                     "Check the worker error and verify any partial actions at their destinations."),
    "timeout": ("The worker timed out with unresolved items.",
                "Match each unfinished item against the destination history."),
    "ack_missing": ("Some work has no final acknowledgment.",
                    "Check pending items in the dispatch record against the worker log."),
    "ack_unreadable": ("The acknowledgment record could not be read.",
                       "Recover the dispatch record or reconstruct the outcomes from logs and destination history."),
    "stale_watch": ("A claimed watch changed during dispatch.",
                    "Compare the current watch with the dispatched version and reconcile any changes."),
    "watch_missing": ("The active quest lost its watch file.",
                      "Verify the quest is still active and repair its watch file before retrying."),
    "cursor_write": ("The scheduler could not save watch progress.",
                     "Check watch file access and reconcile saved progress with completed work."),
    "commit_error": ("The scheduler could not finish recording the result.",
                     "Compare acknowledgments with saved watch progress and check the triage log."),
}


def release(workspace, target, run_id):
    """Operator has reconciled the ledger and verified that retry is safe."""
    import fcntl
    from types import SimpleNamespace
    owner = SimpleNamespace(manifest_dir=workspace / "state/triage")
    with (workspace / "logs/triage.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        path = claim_file(owner, target)
        claim = json.loads(path.read_text())
        if isinstance(claim, dict) and isinstance(claim.get("reason"), str) and claim["reason"] in HOLD_REASONS:
            claim.pop("reason")
        if claim != {"target": target, "run_id": run_id}:
            raise ValueError("Hold changed. Reconcile the current run before retrying.")
        path.rename(path.with_suffix(".resolved-" + str(time.time_ns())))


if __name__ == "__main__":
    import argparse
    from pathlib import Path
    parser = argparse.ArgumentParser(description="Release a reconciled dispatch for retry")
    parser.add_argument("workspace", type=Path)
    parser.add_argument("target")
    parser.add_argument("run_id")
    parser.add_argument("--reconciled", action="store_true", required=True)
    args = parser.parse_args()
    release(args.workspace, args.target, args.run_id)
