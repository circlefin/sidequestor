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
new-quest.py — create a new quest folder with correctly-shaped files.

Usage (model calls this via Bash):
  sq new-quest [--allow-dormant] '<spec_json>'

  Or pipe spec from stdin:
  echo '<spec_json>' | sq new-quest -

Spec JSON fields:
  title       (required) — display name, also used to generate the quest ID slug
  watches     (required) — list of watch entries; do NOT include last_checked_ts
                           (this script sets it to now)
  priority    (optional) — "high" | "normal" | "low" — default: "normal"
  allow_send  (optional) — true | false — default: false
  allow_send_channels (optional) — list of Slack conversation IDs (C…/D…/G…) this quest
                           may post to through slack-send even when allow_send is false.
                           No other send surface honours it. Default: omitted
  sidequestor_bootstrap (internal) — true creates an empty quest for the dedicated
                           dashboard bootstrap dispatch; ordinary callers omit it
  context     (optional) — body text for context.md
  note        (optional) — short note for the created timeline event

Watch entry fields by type:
  slack_thread:  channel_id, thread_ts, reason
  slack_channel: channel_id, reason
  slack_dm:      channel_id (the D… DM conversation), user_id, reason
  slack_mention: user_id, reason   (fires on any message that @mentions user_id, anywhere)
  slack_search:  query, reason     (Slack search expression across accessible conversations)
                 Quote phrases for phrase matching. Date modifiers are reserved for the watch
                 watermark; optional in: and from: modifiers may narrow the search.
  schedule:      cron + tz (repeating), or next_fire_ts (Unix seconds); reason [optional: id]
  email:         query (Gmail search string), reason
  jira:          jql (JQL string, e.g. "labels=my-label"), reason
                 Fires when any issue in the set changes (status, comment, any edit).
                 Reads via the packaged runtime's surfaces/jira-call.sh; needs the Keychain API token.
                 Do NOT put ORDER BY in the jql: it disables the checker's early
                 stop and makes every tick page to the cap.
  github_pr:     repo ("owner/name"), reason  [optional: search, limit, gh_account]
                 Fires on any PR update in the repo (new PR, commit, review,
                 comment, merge). `search` adds GitHub qualifiers, but read the
                 warning in checkers/github_pr.py first: repeated qualifiers AND
                 rather than OR, so a bad one silently matches nothing forever.
                 `gh_account` pins the gh login whose token is used, for a repo the
                 ACTIVE gh account cannot see.
  github_issue:  repo ("owner/name"), reason  [optional: search, limit, gh_account]
                 Fires on any ISSUE update in the repo (new issue, comment, label,
                 close). Pull requests are excluded, so this does not double-report
                 with github_pr. `search` carries the same AND-not-OR trap as above.
                 `gh_account` pins the gh login whose token is used, for a repo the
                 ACTIVE gh account cannot see.

Optional pre-dispatch filters (slack_channel + slack_thread only) — set these to avoid
waking the worker on irrelevant messages; evaluated inside the checker scripts
(checkers/slack_channel.py, checkers/slack_thread.py) before any dispatch decision:
  filter_user_ids:  [<user_id>, ...]  only these authors wake the worker
  filter_keywords:  [<str>, ...]      message must contain >=1 (case-insensitive substring)
  (both set → AND-ed. Passed through verbatim; spell exactly — unknown keys are silently ignored.)

Example spec:
  {
    "title": "Weekly Wednesday check-in DM",
    "priority": "normal",
    "allow_send": true,
    "context": "Send a weekly DM every Wednesday at 09:00 local time.",
    "watches": [
      {
        "type": "schedule",
        "cron": "0 9 * * 3",
        "tz": "Asia/Singapore",
        "reason": "Wednesday check-in DM at 09:00 SGT"
      }
    ]
  }
"""

import sys
import os
import json
import re
import time
from datetime import datetime, timezone
from pathlib import Path

def _repo_root(start):
    """The repo root is the nearest ancestor directory that contains yaas-triage/.

    NOT counted as `parent.parent`: that is correct only while every script sits directly
    in yaas-triage/, and silently resolves to yaas-triage/ itself once a script moves into
    a subdirectory, producing a parallel state/ tree nothing reads. NOT keyed on a worker
    instruction file and NOT on .git (two git dirs here, none in
    fixtures). Ambient $REPO_ROOT is deliberately ignored: a stale value pointing at another
    checkout would pass any marker check and silently redirect writes. Test fixtures copy
    the whole tree, so the walk-up finds the fixture on its own.

    Kept byte-identical across every file that needs it; tests/behaviour/repo-root.test.sh
    asserts that, because a shared module would need sys.path handling whose own path is
    depth-dependent, which is the bug being fixed.
    """
    override = os.environ.get("SIDEQUESTOR_WORKSPACE") or os.environ.get("YAAS_WORKSPACE")
    if override:
        return Path(override).expanduser().resolve()
    p = Path(start).resolve()
    for d in (p, *p.parents):
        if (d / "yaas-triage").is_dir():
            return d
    raise SystemExit(f"cannot locate repo root above {start} (no ancestor has yaas-triage/)")


REPO_ROOT = _repo_root(__file__)
# The workspace owns quests; the installed package owns checker manifests.
# This keeps direct execution correct when SIDEQUESTOR_RUNTIME_ROOT is not exported.
RUNTIME_ROOT = Path(os.environ.get("SIDEQUESTOR_RUNTIME_ROOT")
                    or os.environ.get("YAAS_RUNTIME_ROOT")
                    or Path(__file__).resolve().parents[3])
sys.path.insert(0, str(RUNTIME_ROOT / "yaas-triage"))
from tick_state import (load_watch_manifests, slack_id_problem,
                        schedule_timestamp_problem, Config, BadEnvKnob,
                        initial_watch_watermark)

SLACK_CONVERSATION = re.compile(r"[CDG][A-Z0-9]{2,}")

QUESTS_ACTIVE    = REPO_ROOT / "state" / "quests" / "active"
QUESTS_COMPLETED = REPO_ROOT / "state" / "quests" / "completed"
QUESTS_ARCHIVED  = REPO_ROOT / "state" / "quests" / "archived"

def _watch_manifest_shapes():
    manifests = load_watch_manifests(RUNTIME_ROOT / "yaas-triage")
    required_fields = {wtype: manifest["required"] for wtype, manifest in manifests.items()}
    known_types = set(manifests)
    user_creatable_types = {wtype for wtype, manifest in manifests.items()
                            if manifest["user_creatable"]}
    return required_fields, known_types, user_creatable_types

# Canonical field order for each type (for readable output)
FIELD_ORDER = ["type", "channel_id", "thread_ts", "user_id", "cron", "tz", "next_fire_ts",
               "id", "query",
               "jql", "repo", "search", "limit",
               "watch_mode", "last_checked_ts", "filter_user_ids", "filter_keywords", "reason"]


def die(msg):
    print(f"ERROR: {msg}", file=sys.stderr)
    sys.exit(1)


def slugify(title, max_len=40):
    s = title.lower()
    s = re.sub(r"[^a-z0-9]+", "-", s)
    s = s.strip("-")
    return s[:max_len].rstrip("-")


def id_exists(quest_id):
    for base in [QUESTS_ACTIVE, QUESTS_COMPLETED, QUESTS_ARCHIVED]:
        if (base / quest_id).exists():
            return True
    return False


def unique_quest_id(title):
    date = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    base = f"quest-{slugify(title)}-{date}"
    if not id_exists(base):
        return base
    for n in range(2, 100):
        candidate = f"{base}-{n}"
        if not id_exists(candidate):
            return candidate
    die("Could not generate a unique quest ID after 99 attempts")


def ordered_entry(raw_entry, now_ts):
    """Return a watch entry dict with fields in canonical order and last_checked_ts injected."""
    entry = {}
    for field in FIELD_ORDER:
        if field == "last_checked_ts":
            entry["last_checked_ts"] = initial_watch_watermark(raw_entry.get("type"), now_ts)
        elif field in raw_entry:
            entry[field] = raw_entry[field]
    # Append any extra fields not in FIELD_ORDER
    for k, v in raw_entry.items():
        if k not in entry:
            entry[k] = v
    return entry


def validate_watches(watches, *, allow_empty=False):
    required_fields, known_types, user_creatable_types = _watch_manifest_shapes()
    if not watches and not allow_empty:
        die("watches must have at least one entry")
    for i, w in enumerate(watches):
        t = w.get("type")
        if not t:
            die(f"watches[{i}] missing 'type'")
        if t not in known_types:
            # Without this guard an unknown/typo'd type scaffolds fine, then triage
            # finds no checkers/<type>.py and skips it silently on every tick, so the
            # quest looks healthy while that watch never fires once.
            die(f"watches[{i}] has unknown type {t!r}. "
                f"Known types: {', '.join(sorted(known_types))}. "
                f"If this is a new type, add checkers/{t}.py first, then register it "
                f"in checkers/{t}.watch.json.")
        if t not in user_creatable_types:
            die(f"watches[{i}] has runtime-only type {t!r}; it cannot be created in a new quest")
        if t == "slack_search":
            from tick_state import slack_search_query_problem

            if isinstance(w.get("query"), str):
                w["query"] = w["query"].strip()
            problem = slack_search_query_problem(w.get("query"))
            if problem:
                die(f"watches[{i}] (type='slack_search') {problem}")
        if not w.get("reason"):
            die(f"watches[{i}] (type={t!r}) missing 'reason'")
        if not any(all(w.get(field) for field in alt) for alt in required_fields[t]):
            if t == "schedule":
                die(f"watches[{i}] (type='schedule') needs either 'cron' + 'tz' "
                    f"(repeating) or 'next_fire_ts' (one-shot)")
            for field in required_fields[t][0]:
                if not w.get(field):
                    die(f"watches[{i}] (type={t!r}) missing required field '{field}'")
            die(f"watches[{i}] (type={t!r}) is missing required fields")
        problem = schedule_timestamp_problem(t, w)
        if problem:
            die(f"watches[{i}] (type={t!r}) {problem}")
        problem = slack_id_problem(t, w)
        if problem:
            # A Slack member id pasted into channel_id scaffolds cleanly and then polls a
            # conversation that does not exist, silently, forever. Mirrors add-watch.py's
            # check via the same shared helper so neither creation path can drift.
            die(f"watches[{i}] (type={t!r}) {problem[1]}")
        if "last_checked_ts" in w:
            die(f"watches[{i}] must not include 'last_checked_ts' — this script sets it")


def main():
    args = sys.argv[1:]
    allow_dormant = '--allow-dormant' in args
    args = [arg for arg in args if arg != '--allow-dormant']
    if len(args) > 1:
        die('usage: sq new-quest [--allow-dormant] <spec_json|->')
    if not args or args[0] == "-":
        raw = sys.stdin.read()
    else:
        raw = args[0]

    try:
        spec = json.loads(raw)
    except json.JSONDecodeError as e:
        die(f"Invalid JSON spec: {e}")

    title      = spec.get("title", "").strip()
    priority   = spec.get("priority", "normal")
    allow_send = spec.get("allow_send", False)
    send_channels = spec.get("allow_send_channels")
    sidequestor_bootstrap = spec.get("sidequestor_bootstrap", False)
    context    = spec.get("context", "")
    watches_in = spec.get("watches", [])
    note_raw   = spec.get("note", context[:80] if context else "Quest created")
    retire_days = spec.get("retire_slack_threads_after_days", None)  # None → SIDEQUESTOR_RETIRE_DEFAULT_DAYS (14)

    if not title:
        die("'title' is required")
    if priority not in ("high", "normal", "low"):
        die(f"priority must be high/normal/low, got: {priority!r}")
    if not isinstance(sidequestor_bootstrap, bool):
        die(f"sidequestor_bootstrap must be a boolean, got: {sidequestor_bootstrap!r}")
    if "requires_initial_run" in spec:
        die("requires_initial_run is obsolete; use sidequestor_bootstrap with no watches")
    if send_channels is not None and (
            not isinstance(send_channels, list)
            or not all(isinstance(c, str) and SLACK_CONVERSATION.fullmatch(c) for c in send_channels)):
        die(f"allow_send_channels must be a list of Slack conversation IDs (C…/D…/G…), "
            f"got: {send_channels!r}")
    if retire_days is not None and retire_days is not False:
        if not isinstance(retire_days, int) or retire_days < 0:
            die(f"retire_slack_threads_after_days must be a non-negative int or false, got: {retire_days!r}")

    if sidequestor_bootstrap and watches_in:
        die("sidequestor_bootstrap quests must start with an empty watches list")
    validate_watches(watches_in, allow_empty=sidequestor_bootstrap)
    if watches_in:
        try:
            config = Config(RUNTIME_ROOT / 'yaas-triage', repo_root=REPO_ROOT)
            for watch in watches_in:
                config.require_checker_enabled(watch['type'], allow_dormant=allow_dormant)
        except (BadEnvKnob, ValueError) as exc:
            die(str(exc))

    quest_id = unique_quest_id(title)
    now_ts   = f"{time.time():.6f}"
    now_utc  = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    note     = (note_raw or "Quest created")[:80]

    watches = [ordered_entry(w, now_ts) for w in watches_in]

    # ── Create folder ────────────────────────────────────────────────────────
    quest_dir = QUESTS_ACTIVE / quest_id
    try:
        quest_dir.mkdir(parents=True, exist_ok=False)
    except FileExistsError:
        die(f"Quest folder already exists: {quest_dir}")

    # ── meta.json ────────────────────────────────────────────────────────────
    meta = {
        "id":         quest_id,   # always matches folder name — no more drift
        "title":      title,
        "status":     "active",
        "created":    now_utc,
        "priority":   priority,
        "allow_send": allow_send,
    }
    if send_channels is not None:
        meta["allow_send_channels"] = send_channels
    if retire_days is not None:
        meta["retire_slack_threads_after_days"] = retire_days
    if sidequestor_bootstrap:
        meta["sidequestor_bootstrap"] = True
    (quest_dir / "meta.json").write_text(json.dumps(meta, indent=2) + "\n")

    # ── watch.json ───────────────────────────────────────────────────────────
    watch_doc = {
        "watches": watches,
    }
    (quest_dir / "watch.json").write_text(json.dumps(watch_doc, indent=2) + "\n")

    # ── timeline.ndjson ──────────────────────────────────────────────────────
    created_event = {"ts": now_utc, "event": "created", "by": "human", "note": note}
    (quest_dir / "timeline.ndjson").write_text(json.dumps(created_event) + "\n")

    # ── context.md ───────────────────────────────────────────────────────────
    watch_lines = []
    for w in watches:
        t = w["type"]
        if t == "slack_thread":
            watch_lines.append(f"- `slack_thread` channel `{w['channel_id']}` ts `{w['thread_ts']}`  \n  _{w['reason']}_")
        elif t == "slack_channel":
            watch_lines.append(f"- `slack_channel` `{w['channel_id']}`  \n  _{w['reason']}_")
        elif t == "slack_dm":
            watch_lines.append(f"- `slack_dm` from `{w['user_id']}`  \n  _{w['reason']}_")
        elif t == "slack_search":
            query_display = json.dumps(w["query"])
            fence = "`" * (max((len(match.group(0)) for match in
                                 re.finditer(r"`+", query_display)), default=0) + 1)
            watch_lines.append(
                f"- `slack_search` query {fence}{query_display}{fence}  \n  _{w['reason']}_"
            )
        elif t == "schedule":
            if w.get("cron"):
                schedule = f"`{w['cron']}` ({w['tz']})"
            else:
                schedule = f"once at `{w['next_fire_ts']}`"
            watch_lines.append(f"- `schedule` {schedule}  \n  _{w['reason']}_")
        elif t == "email":
            watch_lines.append(f"- `email` query: `{w['query']}`  \n  _{w['reason']}_")
        else:
            watch_lines.append(f"- `{t}`  \n  _{w['reason']}_")

    context_md = f"""# {title}

## Why this quest exists

{context if context else "_Fill in why this quest exists._"}

## What we're watching

{chr(10).join(watch_lines)}

## Current state

_Quest just created._

_Keep the latest summary of things here. Replace this summary as the situation changes; do not append chronological logs._

## Links

_Add Slack permalinks, Coda docs, Jira tickets as they emerge._
"""
    (quest_dir / "context.md").write_text(context_md)

    # ── artifact: the default quest replay, replaceable with `sq artifact apply` ──
    # A link into the engine, so upgrades bring visualizer improvements with them.
    # Optional: the dashboard shows the default for a quest without one.
    try:
        (quest_dir / "artifact").symlink_to(
            os.path.join("..", "..", "..", "..", ".yaas", "engine", "current", "artifacts", "visualizer"),
            target_is_directory=True)
    except OSError:
        pass

    # ── Confirmation ─────────────────────────────────────────────────────────
    type_counts: dict[str, int] = {}
    for w in watches:
        type_counts[w["type"]] = type_counts.get(w["type"], 0) + 1
    watch_summary = ", ".join(f"{n} {t}" for t, n in type_counts.items())
    if sidequestor_bootstrap:
        watch_summary = "bootstrap dispatch pending"

    print(f"✓ Created {quest_id}")
    print(f"  Path:       state/quests/active/{quest_id}/")
    print(f"  Watching:   {watch_summary}")
    print(f"  Priority:   {priority}  allow_send: {allow_send}")
    print()
    print("Triage will pick this up on its next tick.")
    print(f"Dry-run check: DRY_RUN=1 sq tick")


if __name__ == "__main__":
    main()
