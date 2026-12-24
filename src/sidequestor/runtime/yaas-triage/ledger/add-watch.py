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
add-watch.py — the only way to add a watch.

Why this exists
───────────────
`watch.json` has one invariant: triage owns every existing `last_checked_ts`, and the
worker may only APPEND. That invariant lived solely as prose in AGENTS.md, and prose
does not stop an Edit tool call. It has been violated in production (the `threads[]`
versus `watches[]` dead drop, where appends went to a key nothing read).

So the raw Edit/Write path is now blocked by a PreToolUse hook, and this is the
supported path. New watches are append-only. Its sole existing-entry mutation is an
explicit, locked, monotonic activity refresh for an adopted Slack thread.

Usage
─────
  add-watch.py <quest_id> '<entry_json>'

  entry_json needs `type` plus that type's required fields, and `reason`.
  `last_checked_ts` should be the response_ts of the message you just sent (see
  `yaas-quest-dispatch` §3a) — pass it explicitly. If omitted, a slack_thread watch falls back
  to its own thread_ts, which is the documented behaviour for a draft with no send
  timestamp; every other type defaults to now.

Prints the assigned watch_id, or `skip:duplicate` if an equivalent watch already
exists (idempotent, so a retry is safe). A slack_thread caller may pass the transient
`refresh_activity: true` option; on a duplicate, the helper monotonically refreshes
that existing watch's `last_activity_ts` instead of appending another entry. Exits
non-zero on a validation failure, so a malformed watch is loud rather than silently
appended and never checked.

Disabled connector watches are rejected unless --allow-dormant is passed explicitly.

Retire an existing watch by persistent ID:
  add-watch.py retire <quest_id> <watch_id> '<reason>'

Retirement is atomic and appends a `watch_retired` event to the quest timeline.
Repeating the same retirement is safe. While a triage tick is running (always the
case inside a dispatch), the retirement is checked and queued in the quest's
watch-retire-queue.json instead, and the next tick applies it before checking any
watch (`add-watch.py apply-queued <quest_id>`, tick only).
"""

import fcntl
import hashlib
import json
import math
import os
import subprocess
import sys
import time
from pathlib import Path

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


REPO_ROOT  = _repo_root(__file__)
QUESTS_DIR = REPO_ROOT / "state" / "quests"

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "surfaces"))
from timeline_io import append_timeline, utc_now


def _tick_state():
    """The installed runtime's tick_state module, plus the triage root it was found in.

    Imported lazily and by path because the runtime may be installed anywhere; every caller
    goes through here so the sys.path handling exists once rather than per import site.
    """
    runtime_root = Path(os.environ.get("YAAS_RUNTIME_ROOT", Path(__file__).resolve().parents[1]))
    triage_root = runtime_root / "yaas-triage" if (runtime_root / "yaas-triage").is_dir() else runtime_root
    sys.path.insert(0, str(triage_root))
    import tick_state
    return tick_state, triage_root


def _load_watch_manifests():
    tick_state, triage_root = _tick_state()
    return tick_state.load_watch_manifests(triage_root)


def _slack_id_problem(wtype, entry):
    return _tick_state()[0].slack_id_problem(wtype, entry)


def _watch_shapes():
    manifests = _load_watch_manifests()
    required = {wtype: tuple(tuple(alt) for alt in manifest["required"])
                for wtype, manifest in manifests.items()}
    identity = {wtype: tuple(manifest["identity"])
                for wtype, manifest in manifests.items()}
    return required, identity


def die(msg):
    print(f"error:{msg}", file=sys.stderr)
    sys.exit(2)


def normalize_ts(value):
    """Truncate an epoch to Slack's six-decimal timestamp precision."""
    return f"{math.floor(float(value) * 1_000_000) / 1_000_000:.6f}"


def normalize_identity_value(value):
    """Match optional blank string identity fields as absent without mutating stored watches."""
    if isinstance(value, str):
        value = value.strip()
        return value or None
    return value


def identity_value(watch, field):
    value = watch.get(field)
    if str(watch.get("type", "")).startswith("notion_"):
        defaults = {"subpage_depth": 0, "include_subpage_content": False,
                    "include_subpage_comments": False, "include_archived": True}
        if value is None and field in defaults:
            value = defaults[field]
        if value and field in ("page_id", "block_id", "database_id", "data_source_id"):
            try:
                from uuid import UUID
                value = str(UUID(str(value)))
            except ValueError:
                pass  # checker reports malformed IDs as misconfiguration
    return normalize_identity_value(value)


def find_watch(quest_id):
    if not quest_id or "/" in quest_id or ".." in quest_id:
        die(f"bad_quest_id:{quest_id}")
    for bucket in ("active", "completed", "archived"):
        p = QUESTS_DIR / bucket / quest_id / "watch.json"
        if p.exists():
            return p
    die(f"no_watch_json_for_quest:{quest_id}")


def make_watch_id(quest_id, index, watch):
    """Same scheme as ensure-watch-ids.py, so an appended watch is indistinguishable
    from a migrated one."""
    identity = {k: v for k, v in watch.items() if k not in ("last_checked_ts", "watch_id")}
    canonical = json.dumps(identity, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    digest = hashlib.sha256(f"{quest_id}\0{index}\0{canonical}".encode()).hexdigest()[:16]
    return f"watch-{digest}"


def validate(entry):
    required, identity = _watch_shapes()
    wtype = entry.get("type")
    if wtype not in required:
        die(f"unknown_type:{wtype}:known are {', '.join(sorted(required))}")
    problem = _tick_state()[0].schedule_timestamp_problem(wtype, entry)
    if problem:
        die(f"bad_next_fire_ts:{problem}")
    for field in identity[wtype]:
        value = identity_value(entry, field)
        if value is None:
            entry.pop(field, None)
        else:
            entry[field] = value
    if wtype == "slack_search":
        if isinstance(entry.get("query"), str):
            entry["query"] = entry["query"].strip()
        problem = _tick_state()[0].slack_search_query_problem(entry.get("query"))
        if problem:
            die(f"bad_query_for_slack_search:{problem}")
    if not any(all(entry.get(field) for field in alt) for alt in required[wtype]):
        if wtype == "schedule":
            die("schedule_needs_cron_and_tz_or_next_fire_ts")
        die(f"missing_fields_for_{wtype}:{','.join(required[wtype][0])}")
    if not entry.get("reason"):
        # A watch with no reason is unmaintainable: nobody can tell later whether it
        # is still wanted.
        die("missing_reason")
    problem = _slack_id_problem(wtype, entry)
    if problem:
        field, message = problem
        die(f"bad_{field}_for_{wtype}:{entry.get(field)}:{message}")
    eph = entry.get("ephemeral")
    if eph is not None and not isinstance(eph, bool):
        # Strict: housekeep retires on `is True`, so a string "false" would be truthy to a
        # careless reader while doing nothing here, and "true" would silently NOT expire.
        # Both directions are silent, so reject anything that is not a real JSON boolean.
        die(f"bad_ephemeral:{eph!r}:must be JSON true or false, not a string")
    include_parent = entry.get("include_parent")
    if include_parent is not None and not isinstance(include_parent, bool):
        die(f"bad_include_parent:{include_parent!r}:must be JSON true or false")
    if include_parent is not None and wtype != "slack_thread":
        die(f"include_parent_needs_slack_thread:{wtype}")
    one_shot_until = entry.get("one_shot_until_ts")
    if include_parent is True and one_shot_until is None:
        die("include_parent_needs_one_shot_until_ts")
    if one_shot_until is not None:
        if wtype != "slack_thread":
            die(f"one_shot_until_ts_needs_slack_thread:{wtype}")
        try:
            value = float(one_shot_until)
        except (TypeError, ValueError):
            die(f"bad_one_shot_until_ts:{one_shot_until!r}")
        if not (value > 0 and math.isfinite(value)):
            die(f"bad_one_shot_until_ts:{one_shot_until!r}")
        if entry.get("include_parent") is not True:
            die("one_shot_until_ts_needs_include_parent_true")
        try:
            watermark = float(entry.get("last_checked_ts"))
        except (TypeError, ValueError):
            die("one_shot_until_ts_needs_explicit_last_checked_ts")
        if not (watermark > 0 and math.isfinite(watermark) and watermark < value):
            die("one_shot_until_ts_must_be_after_last_checked_ts")
        if entry.get("ephemeral") is not True:
            die("one_shot_until_ts_needs_ephemeral_true")
    refresh = entry.get("refresh_activity")
    if refresh is not None and not isinstance(refresh, bool):
        die(f"bad_refresh_activity:{refresh!r}:must be JSON true or false")
    if refresh is True and wtype != "slack_thread":
        die(f"refresh_activity_needs_slack_thread:{wtype}")
    activity = entry.get("last_activity_ts")
    if activity is not None:
        if wtype != "slack_thread":
            die(f"last_activity_ts_needs_slack_thread:{wtype}")
        try:
            value = float(activity)
        except (TypeError, ValueError):
            die(f"bad_last_activity_ts:{activity!r}")
        if not (value > 0 and math.isfinite(value)):
            die(f"bad_last_activity_ts:{activity!r}")


def _write_atomic(path, data):
    tmp = str(path) + ".tmp"
    with open(tmp, "w") as out:
        json.dump(data, out, indent=2)
        out.write("\n")
        out.flush()
        os.fsync(out.fileno())
    os.replace(tmp, path)


def _already_retired(quest_dir, watch_id):
    """Whether the timeline already records this retirement, so a replay is a no-op.

    Skips malformed lines rather than aborting the scan: one bad NDJSON line must not
    make an earlier real `watch_retired` invisible and turn a safe replay into
    `unknown_watch_id`.
    """
    timeline = quest_dir / "timeline.ndjson"
    try:
        lines = timeline.read_text().splitlines()
    except OSError:
        return False
    for line in lines:
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(event, dict):
            continue
        if event.get("event") == "watch_retired" and event.get("watch_id") == watch_id:
            return True
    return False


RETIRE_QUEUE = "watch-retire-queue.json"


def retire(quest_id, watch_id, reason):
    """Retire now when no tick is running; otherwise queue it for the next tick.

    A tick holds the triage lock while it checks and dispatches, so a worker (always inside
    a tick) and an owner's terminal during a tick could never retire directly. Queuing keeps
    the rule that only one process changes watch state at a time: the next tick applies the
    queue under its own lock, before it checks any watch.
    """
    log_dir = REPO_ROOT / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    with open(log_dir / "triage.lock", "a+") as tick_lock:
        try:
            fcntl.flock(tick_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return _queue_retire(quest_id, watch_id, reason)
        try:
            return _retire_without_tick(quest_id, watch_id, reason)
        finally:
            fcntl.flock(tick_lock, fcntl.LOCK_UN)


def _check_retire_args(watch_id, reason):
    if not watch_id or "/" in watch_id or ".." in watch_id:
        die(f"bad_watch_id:{watch_id}")
    reason = reason.strip()
    if not reason:
        die("retire_reason_required")
    return reason


def _read_queue(queue_path):
    try:
        queued = json.loads(queue_path.read_text())
    except FileNotFoundError:
        return []
    except (OSError, ValueError):
        return []
    if not isinstance(queued, list):
        return []
    return [q for q in queued if isinstance(q, dict) and isinstance(q.get("watch_id"), str)]


def _queue_retire(quest_id, watch_id, reason):
    """Record a retirement for the next tick, after checking the watch exists now."""
    reason = _check_retire_args(watch_id, reason)
    path = find_watch(quest_id)
    if path.parent.parent.name != "active":
        # The tick only applies queues for active quests; anything else would wait forever.
        die(f"active_dispatch:{quest_id}:retry after the tick finishes")
    queue_path = path.with_name(RETIRE_QUEUE)
    lock_path = path.with_name(path.name + ".lock")
    with open(lock_path, "a+") as lf:
        fcntl.flock(lf, fcntl.LOCK_EX)
        try:
            try:
                watches = json.loads(path.read_text()).get("watches")
            except Exception as exc:
                die(f"unreadable_watch_json:{exc}")
            if not isinstance(watches, list):
                die("watches_is_not_a_list")
            if not any(isinstance(w, dict) and w.get("watch_id") == watch_id for w in watches):
                if _already_retired(path.parent, watch_id):
                    print(f"skip:already_retired:{watch_id}")
                    return 0
                die(f"unknown_watch_id:{watch_id}")
            queued = _read_queue(queue_path)
            if not any(q["watch_id"] == watch_id for q in queued):
                queued.append({"watch_id": watch_id, "reason": reason, "queued_at": utc_now()})
                _write_atomic(queue_path, queued)
        finally:
            fcntl.flock(lf, fcntl.LOCK_UN)
    print(json.dumps({
        "quest_id": quest_id,
        "watch_id": watch_id,
        "queued": True,
        "note": "a triage tick is running; the next tick retires this watch before checking",
    }))
    return 0


def apply_queued(quest_id):
    """Apply a quest's queued retirements. Only the tick calls this, while holding the
    triage lock, so it must not take that lock again."""
    path = find_watch(quest_id)
    queue_path = path.with_name(RETIRE_QUEUE)
    if not queue_path.exists():
        return 0
    lock_path = path.with_name(path.name + ".lock")

    def locked(fn):
        with open(lock_path, "a+") as lf:
            fcntl.flock(lf, fcntl.LOCK_EX)
            try:
                return fn()
            finally:
                fcntl.flock(lf, fcntl.LOCK_UN)

    def watch_present(watch_id):
        try:
            watches = json.loads(path.read_text()).get("watches")
        except Exception:
            return True  # unreadable: keep the request and retry next tick
        return isinstance(watches, list) and any(
            isinstance(w, dict) and w.get("watch_id") == watch_id for w in watches)

    status, done = 0, set()
    # The queue is read but not removed up front, so a crash part-way loses nothing: each
    # request leaves the queue only once its watch is gone (retired now, or already gone).
    for item in locked(lambda: _read_queue(queue_path)):
        watch_id = item["watch_id"]
        try:
            # 3 = removed but the timeline event failed; the replay command is on stderr,
            # which the tick logs, and the watch is gone, so the request is done.
            status = status or _retire_without_tick(quest_id, watch_id, str(item.get("reason") or ""))
        except SystemExit as exc:
            # One bad entry must not block the rest; die() has already printed why.
            status = status or int(exc.code or 1)
        if not locked(lambda: watch_present(watch_id)):
            done.add(watch_id)

    def drop_done():
        # Re-read: a request queued while this ran must survive.
        remaining = [q for q in _read_queue(queue_path) if q["watch_id"] not in done]
        if remaining:
            _write_atomic(queue_path, remaining)
        else:
            queue_path.unlink(missing_ok=True)
    locked(drop_done)
    return status


def _retire_without_tick(quest_id, watch_id, reason):
    reason = _check_retire_args(watch_id, reason)

    path = find_watch(quest_id)
    quest_dir = path.parent
    lock_path = path.with_name(path.name + ".lock")
    with open(lock_path, "a+") as lf:
        fcntl.flock(lf, fcntl.LOCK_EX)
        try:
            try:
                data = json.loads(path.read_text())
            except Exception as exc:
                die(f"unreadable_watch_json:{exc}")
            watches = data.get("watches")
            if not isinstance(watches, list):
                die("watches_is_not_a_list")
            index = next(
                (i for i, watch in enumerate(watches)
                 if isinstance(watch, dict) and watch.get("watch_id") == watch_id),
                None,
            )
            if index is None:
                if _already_retired(quest_dir, watch_id):
                    print(f"skip:already_retired:{watch_id}")
                    return 0
                die(f"unknown_watch_id:{watch_id}")
            retired = watches.pop(index)
            _write_atomic(path, data)
        finally:
            fcntl.flock(lf, fcntl.LOCK_UN)

    cleared = subprocess.run([sys.executable, str(Path(__file__).with_name('checker-health.py')),
                              'ok', watch_id], capture_output=True, text=True)
    if cleared.returncode:
        print('warning:checker_health_cleanup_failed; next tick will retry', file=sys.stderr)

    _, identities = _watch_shapes()
    identity = {
        field: retired.get(field)
        for field in identities.get(retired.get("type"), ())
        if retired.get(field) is not None
    }
    event = {
        "ts": utc_now(),
        "event": "watch_retired",
        "watch_id": watch_id,
        "watch_type": retired.get("type", ""),
        "watch_identity": identity,
        "reason": reason,
    }
    # watch.json is already written, so a failure here loses only the audit record --
    # never the removal. Replay is no longer safe (with no `watch_retired` line, a second
    # attempt reports unknown_watch_id), so print the event and its replay command rather
    # than exiting quietly: the operator can restore the record by hand.
    try:
        append_timeline(quest_dir, event)
    except Exception as exc:
        print(f"error:retired_but_unlogged:{exc}", file=sys.stderr)
        print(f"  the watch IS removed from {path}; log it with:", file=sys.stderr)
        # log-event.py stamps its own ts and ignores a caller-supplied one, so drop it.
        replay = {k: v for k, v in event.items() if k != "ts"}
        print(f"  sq log '{json.dumps(dict(replay, quest_id=quest_id))}'", file=sys.stderr)
        return 3
    print(json.dumps({
        "quest_id": quest_id,
        "watch_id": watch_id,
        "watch_type": retired.get("type", ""),
        "retired": True,
    }))
    return 0


def main():
    if len(sys.argv) > 1 and sys.argv[1] == "retire":
        if len(sys.argv) != 5:
            print("usage: add-watch.py retire <quest_id> <watch_id> '<reason>'", file=sys.stderr)
            return 1
        return retire(sys.argv[2], sys.argv[3], sys.argv[4])
    if len(sys.argv) > 1 and sys.argv[1] == "apply-queued":
        if len(sys.argv) != 3:
            print("usage: add-watch.py apply-queued <quest_id>   (triage tick only)", file=sys.stderr)
            return 1
        return apply_queued(sys.argv[2])
    args = sys.argv[1:]
    allow_dormant = '--allow-dormant' in args
    args = [arg for arg in args if arg != '--allow-dormant']
    if len(args) != 2:
        print(__doc__)
        return 1
    quest_id = args[0]
    try:
        entry = json.loads(args[1])
    except Exception as exc:
        die(f"bad_entry_json:{exc}")
    if not isinstance(entry, dict):
        die("entry_must_be_object")

    validate(entry)
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    from tick_state import Config, BadEnvKnob, initial_watch_watermark
    try:
        config = Config(Path(__file__).resolve().parent.parent, repo_root=REPO_ROOT)
    except (BadEnvKnob, ValueError) as exc:
        die(str(exc))
    refresh_activity = entry.pop("refresh_activity", False)
    requested_at = f"{time.time():.6f}"
    path = find_watch(quest_id)
    _, identity = _watch_shapes()

    # Default the watermark. Explicit is better: `yaas-quest-dispatch` §3a is specific that this
    # should be the response_ts of your own reply, not "now", or a reply arriving
    # between the send and this write is silently swallowed.
    if not entry.get("last_checked_ts"):
        if entry["type"] == "slack_thread" and entry.get("thread_ts"):
            entry["last_checked_ts"] = str(entry["thread_ts"])
        else:
            entry["last_checked_ts"] = initial_watch_watermark(entry["type"], f"{time.time():.6f}")
    # Normalize to Slack's own 6-decimal precision, including a caller-supplied value.
    # A raw `time.time()` handed in here used to be stored verbatim (17 significant
    # digits), and Slack's `oldest` returns ZERO messages for anything more precise
    # than 6 decimals, so any consumer passing the watermark through would go blind.
    # Truncate, never round: rounding can step the watermark forward over a message.
    _raw = str(entry["last_checked_ts"])
    try:
        entry["last_checked_ts"] = normalize_ts(_raw)
    except ValueError:
        entry["last_checked_ts"] = _raw

    # Stamp WHEN this watch was created, which is not derivable from anything else on the
    # entry. last_checked_ts looks like an age but is a watermark: it advances every tick,
    # so a watch that should expire looks permanently fresh. Without this field a
    # slack_channel watch opened to catch one DM reply can never be aged out, and on
    # two such watches were still waking on every self-DM message 12 and 3 days after their
    # question was answered — one of them acted on an unrelated message and double-sent.
    # housekeep.retire_ephemeral() ages against this field.
    if not entry.get("created_ts"):
        entry["created_ts"] = requested_at
    entry["created_ts"] = str(entry["created_ts"])
    if refresh_activity:
        # Adoption is activity now, even when the reacted Slack message is old.
        entry["last_activity_ts"] = requested_at
    elif entry.get("last_activity_ts") is not None:
        entry["last_activity_ts"] = normalize_ts(entry["last_activity_ts"])
    if entry.get("one_shot_until_ts") is not None:
        entry["one_shot_until_ts"] = normalize_ts(entry["one_shot_until_ts"])

    # Lock a SIDECAR, not the data file. We replace watch.json's inode below, and a
    # lock held on the old inode would not serialise pathname replacement: two writers
    # could each flock the old inode, then each replace the path from its own stale
    # snapshot, losing the first append. That is the exact failure this script exists
    # to prevent, so the lock has to outlive the inode.
    lock_path = path.with_name(path.name + ".lock")
    with open(lock_path, "a+") as lf:
        fcntl.flock(lf, fcntl.LOCK_EX)
        try:
            try:
                data = json.loads(path.read_text())
            except Exception as exc:
                die(f"unreadable_watch_json:{exc}")
            watches = data.setdefault("watches", [])
            if not isinstance(watches, list):
                die("watches_is_not_a_list")

            ident = identity[entry["type"]]
            for w in watches:
                if not isinstance(w, dict) or w.get("type") != entry["type"]:
                    continue
                if all(identity_value(w, k) == identity_value(entry, k) for k in ident):
                    if refresh_activity:
                        try:
                            current = float(w.get("last_activity_ts") or 0)
                        except (TypeError, ValueError):
                            current = 0.0
                        candidate = float(entry["last_activity_ts"])
                        if not math.isfinite(current) or candidate > current:
                            w["last_activity_ts"] = entry["last_activity_ts"]
                            _write_atomic(path, data)
                    print(f"skip:duplicate:{w.get('watch_id', '?')}")
                    return 0

            try:
                config.require_checker_enabled(entry['type'], allow_dormant=allow_dormant)
            except BadEnvKnob as exc:
                die(str(exc))
            entry["watch_id"] = make_watch_id(quest_id, len(watches), entry)
            existing_ids = {w.get("watch_id") for w in watches if isinstance(w, dict)}
            suffix = 0
            base = entry["watch_id"]
            while entry["watch_id"] in existing_ids:
                suffix += 1
                entry["watch_id"] = f"{base}-{suffix}"

            # APPEND ONLY. Every pre-existing entry is written back byte-identical,
            # which is the whole point of routing through this script.
            watches.append(entry)
            _write_atomic(path, data)
            print(entry["watch_id"])
        finally:
            fcntl.flock(lf, fcntl.LOCK_UN)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
