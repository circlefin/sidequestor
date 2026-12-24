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
approval-helper.py — manage entries in state/pending-approvals.json.

All reads and writes use an exclusive flock to prevent races between the
dashboard server (which writes "reviewed"/"cancelled") and the worker (which
writes new items and "executing"/"executed").

Sub-commands
────────────
write <json>
    Add a new pending_review item. Missing quest_id and the reserved reactions
    source are normalized to quest-inbox; an unknown explicit quest is rejected.
    Prints the generated approval ID on success.
    Prints nothing (exit 0) if an identical pending entry already exists
    (same quest, destination, and request; Slack messages retain thread dedup).
    Also appends an `approval` watch to the quest's watch.json (additive,
    idempotent) so triage re-dispatches the worker when the reviewer approves
    or sends the item back. This is done as part of `write` on purpose: an
    approval with no watch is invisible to triage and never re-surfaces.
    Optional `supersedes: [<id>, ...]` retires older drafts in the same locked
    write: each listed item must belong to the same quest and still await review
    (pending_review or needs_reply). Those items become cancelled with
    `superseded_by` set to the new ID, and they no longer count as duplicates.
    Inbox items must also share the writer's `source`. An item already cancelled is
    skipped; if it was superseded by an identical draft (a retry after a crash), that
    draft's ID is printed and nothing new is queued. Any other listed item rejects
    the whole write, so a draft the reviewer already approved is never retired.

retire <approval_id> <reason>
    A dispatched worker can cancel its own obsolete pending draft without
    creating a replacement. Keeps the reason and supports dashboard Undo.

enqueue-instruction <json>
    Add a dashboard-authorized manual instruction with status reviewed. Every
    call creates a distinct item; its generated id is the uniqueness boundary.
    The next locked tick arms its approval watch. Prints a JSON result.
    Optional `instruction_kind` (only "dream") marks a one-shot instruction the
    dashboard queues itself. At most one open item of a kind exists per quest:
    while one is not yet executed or cancelled, another is refused (exit 3,
    `{"queued": false, "duplicate": true, "approval_id": <open id>}`), checked
    under the queue lock so two clicks cannot both queue.

arm-pending-instructions
    Arm queued manual instructions and retry explicitly unarmed approvals.
    Called by tick.py only after it has acquired the global triage lock.

ensure-inbox
    Idempotently create the permanent Inbox quest. Called by setup.sh.

migrate-inbox
    One-time migration of legacy blank/reaction approvals into Inbox.

start <id>
    Transition status pending_review|reviewed → executing.
    Prints "ok" on success.
    Prints "skip:<current_status>" if already executing/executed/cancelled.

answer <id> <json>
    Worker's response to a reviewer question (status needs_reply). <json> may
    carry: worker_reply (the answer text), message_text (a revised draft).
    Records both, appends the round to review_history, and flips status back to
    pending_review so the item re-surfaces on the dashboard for another review
    pass. Does NOT send. Prints "ok", or "skip:<status>" if not needs_reply.

done <id> [response_ts | result_url] [report]
  report: one line per action the instruction produced; lands in the review trail
    Transition executing → executed. Optionally records the Slack response_ts,
    or — for a Jira comment / GitHub PR comment / Gmail reply — pass the URL of
    the posted reply instead and it is stored as result_url so the dashboard can
    link to it. Prints "ok" on success.

abandon <id> <reason>
    Terminally cancel an executing manual instruction whose outcome cannot be
    reconciled safely. This prevents an expired lease from dispatching forever.

fail <id> <reason>
    Return an approval the worker could not process to pending_review and record
    the error for the operator. The approval will not dispatch again until reviewed.
"""

from __future__ import annotations  # PEP 604 unions below must not be
# evaluated at def time: this file has to import on Python < 3.10.

import fcntl
import json
import os
import random
import string
import subprocess
import sys
from datetime import datetime, timedelta, timezone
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


REPO_ROOT      = _repo_root(__file__)
# Workspace state and packaged runtime are separate roots after installation.
# Resolve imports from this file so direct helper execution works without PYTHONPATH.
RUNTIME_ROOT   = Path(os.environ.get("YAAS_RUNTIME_ROOT", Path(__file__).resolve().parents[1]))
if (RUNTIME_ROOT / "yaas-triage").is_dir():
    RUNTIME_ROOT = RUNTIME_ROOT / "yaas-triage"
sys.path.insert(0, str(RUNTIME_ROOT))
import approval_state
import approval_store
import tick_state
from inbox import ensure_inbox

approval_state.configure(tick_state.load_environment(REPO_ROOT))

APPROVALS_FILE = approval_store.APPROVALS_FILE
QUESTS_DIR     = REPO_ROOT / "state" / "quests"


def _arm_approval_watch(quest_id: str, approval_id: str):
    """Append an `approval` watch so triage re-dispatches the worker when the
    reviewer approves or sends the item back (needs_reply). Additive only, and
    idempotent on approval_id. This is coupled to item creation on purpose: an
    approval with no watch is invisible to triage and sits forever (an item that
    gets queued off this path, with no watch, strands in needs_reply). Failure
    here must not lose the already-written approval, so any error is reported to
    stderr and swallowed."""
    entry = {
        "type": "approval",
        "approval_id": approval_id,
        "last_checked_ts": str(int(datetime.now(timezone.utc).timestamp())),
        "reason": f"execute reviewed approval {approval_id}",
    }
    helper = RUNTIME_ROOT / "ledger" / "add-watch.py"
    cp = subprocess.run(
        ["python3", str(helper), quest_id, json.dumps(entry)],
        capture_output=True, text=True, cwd=str(REPO_ROOT),
    )
    if cp.returncode == 0:
        return True
    reason = (cp.stderr or cp.stdout or "approval watch append failed").strip()[:200]
    print(f"warn:arm_watch_failed:{approval_id}:{reason}", file=sys.stderr)
    _flag_unarmed(approval_id, reason)
    return False


def _flag_unarmed(approval_id: str, reason: str):
    """Mark an approval whose watch could not be armed. Swallowing the arming error is
    correct (losing the approval would be worse) but it must not be silent: triage
    cannot see an unarmed approval at all, so the dashboard is the only backstop, and
    it reads pending-approvals.json directly without needing the watch."""
    try:
        approval_store.mutate_item(approval_id, lambda item: {
            "watch_armed": False,
            "watch_arm_error": reason[:200],
        })
    except Exception:
        pass


def _uid() -> str:
    return "".join(random.choices(string.ascii_lowercase + string.digits, k=4))


def _new_id(data: dict) -> str:
    """Mint an existing-style id that is unique within the durable ledger."""
    existing = {i.get("id") for i in data.get("items", []) if isinstance(i, dict)}
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    while True:
        approval_id = f"appr-{stamp}-{_uid()}"
        if approval_id not in existing:
            return approval_id


# Every approval has one dispatch owner. Unlinked work is filed into the permanent Inbox quest;
# `source` records where it came from without creating a second routing identity.
REACTIONS_TARGET = "reactions"
INBOX_QUEST = "quest-inbox"
LEGACY_HOST_QUEST = "quest-reactions-approvals"

def _ensure_inbox():
    return ensure_inbox(REPO_ROOT) / "watch.json"


def _is_file_upload(target) -> bool:
    return isinstance(target, dict) and target.get("action") == "file_upload"


def _same_review_request(existing, new, existing_message, new_message) -> bool:
    """Keep Slack thread dedup; compare full requests without a channel ID."""
    if (_is_file_upload(existing) or _is_file_upload(new)
            or not (isinstance(existing, dict) and existing.get("channel_id"))
            or not (isinstance(new, dict) and new.get("channel_id"))):
        return existing == new and existing_message == new_message
    return True


SUMMARY_MAX = 120


def _actor():
    owner = os.environ.get("SIDEQUESTOR_DISPATCH_TARGET", "").strip()
    if not owner:
        return {"kind": "cli"}
    actor = {"kind": "worker", "target": owner}
    if os.environ.get("SQ_RUN_ID"):
        actor["run_id"] = os.environ["SQ_RUN_ID"]
    return actor


def cmd_write(payload_json: str):
    payload = json.loads(payload_json)

    requested_quest_id = str(payload.get("quest_id") or "").strip()
    source = str(payload.get("source") or "").strip() or None
    if not requested_quest_id or requested_quest_id == REACTIONS_TARGET:
        source = source or (requested_quest_id or "unlinked")
        quest_id = INBOX_QUEST
    else:
        quest_id = requested_quest_id
    active_watch = QUESTS_DIR / "active" / quest_id / "watch.json"
    if not active_watch.exists():
        print(f"error:approval quest is not active:{quest_id}", file=sys.stderr)
        raise SystemExit(2)
    target     = payload.get("target", {})
    system_key = str(target.get("system_key") or "")
    if system_key.startswith("health:"):
        try:
            state = json.loads((REPO_ROOT / "state/triage/health-issues.json").read_text())
            issue = next(i for i in state.get("issues", {}).values()
                         if i.get("active") and i.get("system_key") == system_key)
        except (OSError, ValueError, StopIteration):
            raise SystemExit("error:unknown or inactive health issue")
        repair = target.get("action") == "health_repair" and target.get("repair_mode") in ("headless", "interactive", "uncertain")
        from system_health import BUG_REPORT_EMAIL
        from sidequestor import __version__
        report = (target.get("report_kind") == "package_bug" and target.get("surface") == "gmail"
                  and target.get("action") == "send" and target.get("to") == BUG_REPORT_EMAIL
                  and target.get("installed_version") == __version__ and bool(target.get("subject"))
                  and set(target) == {"system_key", "surface", "action", "to", "subject", "report_kind", "installed_version"})
        if (issue.get("owner") != quest_id or payload.get("action_type") != "remote_request"
                or not (repair or report)
                or os.environ.get("SIDEQUESTOR_DISPATCH_TARGET", quest_id) != quest_id):
            raise SystemExit("error:health proposal does not match its dispatch owner or repair protocol")
    elif system_key.startswith("upgrade:"):
        if (os.environ.get("SIDEQUESTOR_DISPATCH_TARGET") or quest_id != INBOX_QUEST
                or target.get("action") != "sidequestor_upgrade"
                or system_key != f"upgrade:{target.get('version')}"):
            raise SystemExit("error:upgrade notices are tick-only")
    channel_id = target.get("channel_id")
    thread_ts  = target.get("thread_ts")
    supersedes = payload.get("supersedes") or []
    if (not isinstance(supersedes, list)
            or not all(isinstance(i, str) and i.strip() for i in supersedes)):
        raise SystemExit("error:supersedes must be a list of approval IDs")
    supersedes = list(dict.fromkeys(i.strip() for i in supersedes))
    # Optional one-line "what and for whom" headline for the dashboard preview.
    summary = payload.get("summary")
    summary = " ".join(summary.split())[:SUMMARY_MAX].rstrip() if isinstance(summary, str) else ""

    def _write(data):
        data.setdefault("items", [])
        # Inbox can receive distinct review requests for the same thread from different
        # producers. Ordinary quest dedup remains unchanged.
        if target.get("action") == "quest_setup":
            existing = next((i for i in data["items"]
                             if i.get("quest_id") == quest_id
                             and i.get("target", {}).get("action") == "quest_setup"
                             and i.get("status") not in ("executed", "cancelled")), None)
            if existing:
                return existing["id"]  # Re-arm the same review after an interrupted write.
        origin = source if quest_id == INBOX_QUEST else quest_id
        duplicate = any(
            i for i in data.get("items", [])
            if i.get("id") not in supersedes
            and (i.get("quest_id") or "") == quest_id
            and ((i.get("source") or "") if quest_id == INBOX_QUEST else quest_id) == (origin or "")
            and i.get("status") == "pending_review"
            and i.get("target", {}).get("channel_id") == channel_id
            and i.get("target", {}).get("thread_ts") == thread_ts
            and _same_review_request(i.get("target"), target,
                                     i.get("message_text") or "", payload.get("message_text") or "")
        )
        # System producers use a stable identity, including terminal/dismissed items.
        # Rewording a diagnosis or checking PyPI again must not resurrect a dismissal.
        system_key = target.get("system_key")
        if system_key:
            duplicate = duplicate or any(
                i.get("quest_id") == quest_id
                and i.get("target", {}).get("system_key") == system_key
                for i in data["items"]
            )
        if duplicate:
            return approval_store.NO_WRITE

        by_id = {i.get("id"): i for i in data["items"]}
        retire = []
        for old_id in supersedes:
            old = by_id.get(old_id)
            old_origin = (old or {}).get("source") or "" if quest_id == INBOX_QUEST else quest_id
            if old is None or old.get("quest_id") != quest_id or old_origin != (origin or ""):
                raise SystemExit(f"error:cannot supersede {old_id}: not an item of {origin or quest_id}")
            if old.get("status") == "cancelled":
                # A retry after a crash: this exact replacement already committed, maybe
                # already reviewed. Return it rather than queue the action a second time.
                prior = by_id.get(old.get("superseded_by"))
                if (prior and prior.get("target") == target
                        and prior.get("message_text") == payload.get("message_text", "")):
                    return prior["id"]
                continue
            if old.get("status") not in ("pending_review", "needs_reply"):
                raise SystemExit(f"error:cannot supersede {old_id}: status {old.get('status')}")
            retire.append(old)

        now_dt = datetime.now(timezone.utc)
        now = now_dt.isoformat()
        item = {
            "id":           _new_id(data),
            "quest_id":     quest_id,
            "quest_title":  "Inbox" if quest_id == INBOX_QUEST else (payload.get("quest_title") or quest_id),
            "created_at":   now,
            "status":       "pending_review",
            "action_type":  payload.get("action_type", "slack_message"),
            "target":       target,
            "message_text": payload.get("message_text", ""),
            "context":      payload.get("context", ""),
            "source_url":   payload.get("source_url") or target.get("source_url"),
            "risk_reason":  payload.get("risk_reason", ""),
        }
        if source:
            item["source"] = source
        if summary:
            item["summary"] = summary
        if supersedes:
            item["supersedes"] = supersedes
        for old in retire:
            updates = approval_state.apply_transition(
                old, "supersede", {"superseded_by": item["id"]}, now_dt, actor=_actor())
            for key, value in updates.items():
                if value is None:
                    old.pop(key, None)
                else:
                    old[key] = value
        data["items"].append(item)
        return item["id"]

    new_id = approval_store.mutate_queue(_write)
    if new_id is approval_store.NO_WRITE:
        return

    # Arm the tracking watch OUTSIDE the approvals lock (different file, its own
    # flock). Coupled here so an approval can never be created without its watch.
    if new_id:
        armed = cmd_arm(new_id, emit=False) == 0
        print(new_id)
        if not armed and target.get("action") == "quest_setup":
            raise SystemExit(3)


def cmd_arm(approval_id: str, emit: bool = True) -> int:
    """Ensure a non-terminal approval has a dispatch watch.

    This is the shared re-arm boundary for dashboard transitions.
    """
    item = next((i for i in approval_store.read_queue().get("items", [])
                 if i.get("id") == approval_id), None)
    if item is None:
        print(f"error:not_found:{approval_id}", file=sys.stderr)
        return 1
    if item.get("target", {}).get("action") == "sidequestor_upgrade":
        if emit:
            print("not-needed")
        return 0
    if item.get("status") in ("executed", "cancelled"):
        if emit:
            print("not-needed")
        return 0

    quest_id = str(item.get("quest_id") or "").strip()
    active_watch = QUESTS_DIR / "active" / quest_id / "watch.json"
    if not quest_id or not active_watch.exists():
        _flag_unarmed(approval_id, "approval quest is not active")
        print("error:approval_quest_not_active", file=sys.stderr)
        return 3
    if not _arm_approval_watch(quest_id, approval_id):
        return 3
    approval_store.mutate_item(approval_id, lambda _current: {
        "watch_armed": True,
        "watch_arm_pending": None,
        "watch_arm_error": None,
    })
    if emit:
        print("armed")
    return 0


def cmd_ensure_inbox() -> int:
    watch_path = _ensure_inbox()
    existing = json.loads(watch_path.read_text()).get("watches", [])
    armed = {w.get("approval_id") for w in existing if w.get("type") == "approval"}
    failed = False
    for item in approval_store.read_queue().get("items", []):
        if (item.get("quest_id") == INBOX_QUEST
                and item.get("status") not in ("executed", "cancelled")
                and item.get("id") not in armed):
            failed = cmd_arm(item["id"], emit=False) != 0 or failed
    print(watch_path)
    return 3 if failed else 0


def cmd_resolve_system_items(payload_json):
    """Close obsolete notices from verified state, never from a worker's assertion."""
    if os.environ.get("SIDEQUESTOR_DISPATCH_TARGET"):
        raise SystemExit("error:system notice reconciliation is tick-only")
    payload = json.loads(payload_json)
    active = payload.get("active_health_keys")
    installed = payload.get("installed")
    latest = payload.get("latest")
    failed_health = payload.get("failed_health", {})
    reopened = []

    def mutate(data):
        changed = False
        for item in data.get("items", []):
            target = item.get("target", {})
            key = target.get("system_key", "")
            if item.get("status") == "executed" and key in failed_health and target.get("action") == "health_repair":
                try:
                    completed = datetime.fromisoformat(item["sent_at"].replace("Z", "+00:00")).timestamp()
                except (KeyError, ValueError, TypeError):
                    completed = float("inf")
                if failed_health[key] > completed:
                    item.update(status="pending_review", processing_error="The proposed repair ran, but a subsequent check still reports this failure. Review the remaining steps.",
                                processing_error_at=datetime.now(timezone.utc).isoformat())
                    reopened.append(item["id"])
                    changed = True
            if item.get("status") not in ("pending_review", "reviewed", "needs_reply"):
                continue
            recovered = active is not None and key.startswith("health:") and key not in active
            upgraded = False
            superseded = False
            if installed and key.startswith("upgrade:"):
                from sidequestor.update_check import parse_version
                want, have = parse_version(target.get("version")), parse_version(installed)
                upgraded = want is not None and have is not None and have >= want
                newest = parse_version(latest)
                superseded = (item.get("status") != "reviewed" and want is not None
                              and newest is not None and newest > want)
            if recovered or upgraded or superseded:
                now = datetime.now(timezone.utc).isoformat()
                item.update(approval_state.cancellation(now, {"kind": "system"}), resolution_note="Verified recovery" if recovered else
                            "Superseded by a newer release notice" if superseded and not upgraded else "Installed version satisfies this upgrade",
                            resolved_at=now)
                changed = True
        return True if changed else approval_store.NO_WRITE

    approval_store.mutate_queue(mutate)
    for approval_id in reopened:
        cmd_arm(approval_id, emit=False)


def cmd_migrate_inbox() -> int:
    """One-time migration from blank/reaction/legacy-host approvals into Inbox."""
    _ensure_inbox()

    def _migrate(data):
        migrated = []
        for item in data.get("items", []):
            quest_id = str(item.get("quest_id") or "").strip()
            legacy_executor = str(item.get("executor_quest_id") or "").strip()
            if (quest_id not in ("", REACTIONS_TARGET, LEGACY_HOST_QUEST)
                    and legacy_executor != LEGACY_HOST_QUEST):
                continue
            item["source"] = item.get("source") or (quest_id if quest_id == REACTIONS_TARGET else "unlinked")
            item["quest_id"] = INBOX_QUEST
            item["quest_title"] = "Inbox"
            item.pop("executor_quest_id", None)
            migrated.append(item.get("id"))
        return [x for x in migrated if x]

    migrated_ids = approval_store.mutate_queue(_migrate)
    armed = failed = 0
    for approval_id in migrated_ids:
        item = next((i for i in approval_store.read_queue().get("items", [])
                     if i.get("id") == approval_id), {})
        if item.get("status") in ("executed", "cancelled"):
            continue
        if cmd_arm(approval_id, emit=False) == 0:
            armed += 1
        else:
            failed += 1

    legacy_dir = QUESTS_DIR / "active" / LEGACY_HOST_QUEST
    archived = False
    if legacy_dir.exists() and failed == 0:
        archive_root = QUESTS_DIR / "archived"
        archive_root.mkdir(parents=True, exist_ok=True)
        destination = archive_root / LEGACY_HOST_QUEST
        if destination.exists():
            destination = archive_root / f"{LEGACY_HOST_QUEST}-{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}"
        try:
            meta_path = legacy_dir / "meta.json"
            meta = json.loads(meta_path.read_text()) if meta_path.exists() else {}
            meta["status"] = "archived"
            meta_path.write_text(json.dumps(meta, indent=2) + "\n")
            os.replace(legacy_dir, destination)
            archived = True
        except OSError as exc:
            print(f"warn:legacy_host_archive_failed:{exc}", file=sys.stderr)

    print(json.dumps({"migrated": len(migrated_ids), "armed": armed,
                      "failed": failed, "legacy_host_archived": archived}))
    return 0 if failed == 0 else 3


# One-shot instructions the dashboard queues on the operator's behalf. Each kind is
# deduplicated per quest while an item of that kind is still open.
INSTRUCTION_KINDS = ("dream",)


def cmd_enqueue_instruction(payload_json: str) -> int:
    """Persist one operator-authorized instruction without target deduplication.

    Notify triage after the durable write. Only the tick owner arms this watch,
    either in the current scan or during the next startup sweep.
    """
    # The item is born reviewed and read as the operator's words, so a dispatched worker must
    # not mint one. Like slack-file.py's interactive refusal, this stops mistakes and casual
    # injection; a worker with a shell can unset the variable.
    if os.environ.get("SIDEQUESTOR_DISPATCH_TARGET", "").strip():
        print("error:operator instructions cannot be queued from inside a dispatch",
              file=sys.stderr)
        return 2
    payload = json.loads(payload_json)
    quest_id = str(payload.get("quest_id") or "").strip()
    instruction = str(payload.get("instruction") or "").strip()
    if not quest_id or not instruction:
        print("error:quest_id and instruction are required", file=sys.stderr)
        return 2
    kind = payload.get("instruction_kind")
    if kind is not None and kind not in INSTRUCTION_KINDS:
        print(f"error:unknown instruction_kind:{kind}", file=sys.stderr)
        return 2
    if not (QUESTS_DIR / "active" / quest_id / "watch.json").exists():
        print(f"error:approval quest is not active:{quest_id}", file=sys.stderr)
        return 2

    now = datetime.now(timezone.utc).isoformat()
    duplicate_of = None
    def _enqueue(data):
        nonlocal duplicate_of
        data.setdefault("items", [])
        if kind:
            open_item = next((
                i for i in data["items"]
                if i.get("quest_id") == quest_id
                and i.get("action_type") == "manual_instruction"
                and i.get("instruction_kind") == kind
                and i.get("status") not in ("executed", "cancelled")
            ), None)
            if open_item is not None:
                duplicate_of = open_item.get("id")
                return approval_store.NO_WRITE
        item = {
            "id":           _new_id(data),
            "quest_id":     quest_id,
            "quest_title":  payload.get("quest_title", quest_id),
            "created_at":   now,
            "status":       "reviewed",
            "action_type":  "manual_instruction",
            "target":       {},
            "message_text": instruction,
            "context":      payload.get("context", "Submitted from the quest dashboard."),
            "risk_reason":  "",
            "reviewed_at":  now,
            "watch_armed":  False,
            "watch_arm_pending": True,
        }
        if kind:
            item["instruction_kind"] = kind
        data["items"].append(item)
        return item

    item = approval_store.mutate_queue(_enqueue)
    if item is approval_store.NO_WRITE:
        print(json.dumps({"queued": False, "duplicate": True,
                          "approval_id": duplicate_of}))
        return 3

    approval_store.wake_triage()
    print(json.dumps({"approval_id": item["id"], "queued": True}))
    return 0


def cmd_arm_pending_instructions() -> int:
    """Arm queued manual instructions while the caller owns the triage lock."""
    data = approval_store.read_queue()
    pending = [
        (i.get("id"), i.get("quest_id"))
        for i in data.get("items", [])
        if i.get("action_type") == "manual_instruction"
        and i.get("status") == "reviewed"
        and i.get("watch_armed") is not True
    ]

    armed_count = cancelled_count = retry_failed_count = 0
    for approval_id, quest_id in pending:
        active_watch = QUESTS_DIR / "active" / str(quest_id) / "watch.json"
        armed = active_watch.exists() and _arm_approval_watch(str(quest_id), str(approval_id))
        def _update(item):
            nonlocal armed_count, cancelled_count, retry_failed_count
            if item.get("action_type") != "manual_instruction" or item.get("status") != "reviewed":
                return approval_store.NO_WRITE
            if armed:
                armed_count += 1
                return {
                    "watch_armed": True,
                    "watch_arm_pending": None,
                    "watch_arm_error": None,
                }
            if active_watch.exists():
                # Preserve the error recorded by _flag_unarmed and retry next tick.
                retry_failed_count += 1
                return approval_store.NO_WRITE
            cancelled_count += 1
            return approval_state.apply_transition(item, "auto_cancel", {
                "reason": "quest is no longer active",
            }, datetime.now(timezone.utc))

        approval_store.mutate_item(approval_id, _update)
    # Creation and dashboard review normally arm synchronously. Retry the explicit
    # watch_armed=false cases here so a transient filesystem/subprocess failure cannot
    # leave an approved action stranded forever. Missing flags are legacy successes,
    # not evidence of failure, so they are deliberately excluded.
    retry_ids = [
        i.get("id") for i in approval_store.read_queue().get("items", [])
        if i.get("action_type") != "manual_instruction"
        and i.get("status") not in ("executed", "cancelled")
        and i.get("watch_armed") is False
        and i.get("id")
    ]
    rearmed_count = 0
    for approval_id in retry_ids:
        if cmd_arm(str(approval_id), emit=False) == 0:
            rearmed_count += 1
        else:
            retry_failed_count += 1

    print(json.dumps({"pending": len(pending), "armed": armed_count,
                      "cancelled": cancelled_count, "rearmed": rearmed_count,
                      "retry_failed": retry_failed_count}))
    return 0 if cancelled_count == 0 and retry_failed_count == 0 else 3


def cmd_start(approval_id: str):
    current = next((i for i in approval_store.read_queue().get("items", []) if i.get("id") == approval_id), {})
    if current.get("target", {}).get("action") == "sidequestor_upgrade":
        raise SystemExit("error:upgrades are claimed only by the independent upgrade job")
    item = approval_store.mutate_item(
        approval_id,
        lambda current: approval_state.apply_transition(current, "start", {}, datetime.now(timezone.utc)),
    )
    if item is approval_store.NOT_FOUND:
        print(f"error:not_found:{approval_id}", file=sys.stderr)
        sys.exit(1)
    if item is approval_state.ILLEGAL:
        current = next((i for i in approval_store.read_queue().get("items", []) if i.get("id") == approval_id), None)
        print(f"skip:{(current or {}).get('status', 'unknown')}")
        return
    print("ok")


def cmd_answer(approval_id: str, payload_json: str):
    payload = json.loads(payload_json)
    item = approval_store.mutate_item(
        approval_id,
        lambda current: approval_state.apply_transition(current, "answer", payload, datetime.now(timezone.utc)),
    )
    if item is approval_store.NOT_FOUND:
        print(f"error:not_found:{approval_id}", file=sys.stderr)
        sys.exit(1)
    if item is approval_state.ILLEGAL:
        current = next((i for i in approval_store.read_queue().get("items", []) if i.get("id") == approval_id), None)
        print(f"skip:{(current or {}).get('status', 'unknown')}")
        return
    print("ok")


def cmd_done(approval_id: str, response_ts: str | None = None, worker_reply: str | None = None):
    item = approval_store.mutate_item(
        approval_id,
        lambda current: approval_state.apply_transition(
            current,
            "done",
            {"response_ts": response_ts, "worker_reply": worker_reply},
            datetime.now(timezone.utc),
        ),
    )
    if item is approval_store.NOT_FOUND:
        print(f"error:not_found:{approval_id}", file=sys.stderr)
        sys.exit(1)
    if item is approval_state.ILLEGAL:
        current = next((i for i in approval_store.read_queue().get("items", []) if i.get("id") == approval_id), None)
        print(f"skip:{(current or {}).get('status', 'unknown')}")
        return
    print("ok")


def cmd_retire(approval_id: str, reason: str):
    actor = _actor()
    if actor["kind"] != "worker" or not reason.strip():
        raise SystemExit("error:dispatch target and retirement reason required")

    def retire(item):
        # Recheck ownership and reviewer state under the same lock as the write.
        if item.get("status") == "cancelled" and approval_state.owns_draft(item, actor):
            return approval_store.NO_WRITE
        updates = approval_state.apply_transition(
            item, "cancel", {"reason": reason}, datetime.now(timezone.utc), actor=actor)
        if updates is approval_state.ILLEGAL:
            raise SystemExit("error:protected approval or status changed; re-read before proceeding")
        return updates

    result = approval_store.mutate_item(approval_id, retire)
    if result is approval_store.NOT_FOUND:
        raise SystemExit("error:approval not found")
    print("already_cancelled" if result is approval_store.NO_WRITE else "ok")


def cmd_abandon(approval_id: str, reason: str):
    reason = reason.strip()
    if not reason:
        print("error:reason_required", file=sys.stderr)
        sys.exit(1)
    try:
        item = approval_store.mutate_item(
            approval_id,
            lambda current: approval_state.apply_transition(
                current, "abandon", {"reason": reason}, datetime.now(timezone.utc), actor=_actor()
            ),
        )
    except approval_state.InvalidPayload as e:
        print(str(e), file=sys.stderr)
        sys.exit(1)
    if item is approval_store.NOT_FOUND:
        print(f"error:not_found:{approval_id}", file=sys.stderr)
        sys.exit(1)
    if item is approval_state.ILLEGAL:
        current = next((i for i in approval_store.read_queue().get("items", []) if i.get("id") == approval_id), None)
        print(f"skip:{(current or {}).get('status', 'unknown')}")
        return
    print("ok")


def cmd_fail(approval_id: str, reason: str):
    reason = reason.strip()[:1000]
    if not reason:
        print("error:reason_required", file=sys.stderr)
        sys.exit(1)
    try:
        item = approval_store.mutate_item(
            approval_id,
            lambda current: approval_state.apply_transition(
                current, "fail", {"reason": reason}, datetime.now(timezone.utc)
            ),
        )
    except approval_state.InvalidPayload as e:
        print(str(e), file=sys.stderr)
        sys.exit(1)
    if item is approval_store.NOT_FOUND:
        print(f"error:not_found:{approval_id}", file=sys.stderr)
        sys.exit(1)
    if item is approval_state.ILLEGAL:
        current = next((i for i in approval_store.read_queue().get("items", [])
                        if i.get("id") == approval_id), None)
        print(f"skip:{(current or {}).get('status', 'unknown')}")
        return
    print("ok")


def main():
    if len(sys.argv) < 2:
        print(__doc__)
        sys.exit(1)

    cmd = sys.argv[1]
    if cmd == "write":
        cmd_write(sys.argv[2])
    elif cmd == "arm":
        sys.exit(cmd_arm(sys.argv[2]))
    elif cmd == "ensure-inbox":
        sys.exit(cmd_ensure_inbox())
    elif cmd == "resolve-system-items":
        cmd_resolve_system_items(sys.argv[2])
    elif cmd == "migrate-inbox":
        sys.exit(cmd_migrate_inbox())
    elif cmd == "enqueue-instruction":
        sys.exit(cmd_enqueue_instruction(sys.argv[2]))
    elif cmd == "arm-pending-instructions":
        sys.exit(cmd_arm_pending_instructions())
    elif cmd == "start":
        cmd_start(sys.argv[2])
    elif cmd == "answer":
        cmd_answer(sys.argv[2], sys.argv[3])
    elif cmd == "done":
        cmd_done(
            sys.argv[2],
            sys.argv[3] if len(sys.argv) > 3 else None,
            sys.argv[4] if len(sys.argv) > 4 else None,
        )
    elif cmd == "retire":
        if len(sys.argv) != 4:
            raise SystemExit("usage: sq approval retire <approval_id> <reason>")
        cmd_retire(sys.argv[2], sys.argv[3])
    elif cmd == "abandon":
        cmd_abandon(sys.argv[2], sys.argv[3])
    elif cmd == "fail":
        cmd_fail(sys.argv[2], sys.argv[3])
    else:
        print(f"unknown command: {cmd}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
