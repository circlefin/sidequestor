from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path


PACKAGE_ROOT = Path(__file__).resolve().parents[1]
RUNTIME_ROOT = PACKAGE_ROOT / "src" / "sidequestor" / "runtime"
TRIAGE_ROOT = RUNTIME_ROOT / "yaas-triage"


class ApprovalFailureTest(unittest.TestCase):
    def test_setup_retry_reuses_review_and_repairs_watch_and_preserves_source(self):
        with tempfile.TemporaryDirectory() as raw:
            workspace = Path(raw)
            quest = workspace / "state/quests/active/quest-setup"
            quest.mkdir(parents=True)
            watch = quest / "watch.json"
            watch.write_text('{"watches": []}')
            (quest / "meta.json").write_text('{"status":"active","allow_send":false}')
            env = {**os.environ, "YAAS_WORKSPACE": raw,
                   "YAAS_RUNTIME_ROOT": str(RUNTIME_ROOT)}
            payload = {"quest_id": "quest-setup", "action_type": "remote_request",
                       "target": {"action": "quest_setup"}, "message_text": "First plan",
                       "source_url": "https://example.com/original"}
            def write():
                result = subprocess.run([sys.executable,
                    str(TRIAGE_ROOT / "ledger/approval-helper.py"), "write", json.dumps(payload)],
                    env=env, capture_output=True, text=True)
                self.assertEqual(result.returncode, 0, result.stderr)
                return result.stdout.strip()
            first = write()
            watch.write_text('{"watches": []}')  # Interrupted watch installation.
            payload["message_text"] = "Reworded retry plan"
            self.assertEqual(write(), first)
            items = json.loads((workspace / "state/pending-approvals.json").read_text())["items"]
            self.assertEqual(len(items), 1)
            self.assertEqual(items[0]["source_url"], payload["source_url"])
            self.assertTrue(items[0]["watch_armed"])
            self.assertEqual(json.loads(watch.read_text())["watches"][0]["approval_id"], first)

    def test_failure_returns_reviewed_item_to_pending_review(self) -> None:
        sys.path.insert(0, str(TRIAGE_ROOT))
        try:
            import approval_state

            now = datetime(2026, 8, 23, tzinfo=timezone.utc)
            item = {"id": "approval-1", "status": "reviewed"}
            failed = approval_state.apply_transition(
                item, "fail", {"reason": "channel_not_found"}, now,
            )
            self.assertEqual(failed["status"], "pending_review")
            self.assertEqual(failed["processing_error"], "channel_not_found")
            self.assertEqual(failed["failed_from_status"], "reviewed")

            recovered = approval_state.apply_transition(
                {**item, **failed}, "review", {}, now,
            )
            self.assertIsNone(recovered["processing_error"])
            self.assertIsNone(recovered["processing_error_at"])
        finally:
            sys.path.pop(0)

    def test_failed_approval_is_clean_until_human_reviews_again(self) -> None:
        with tempfile.TemporaryDirectory(prefix="sidequestor-approval-failure-") as raw:
            workspace = Path(raw)
            approvals = workspace / "state" / "pending-approvals.json"
            approvals.parent.mkdir(parents=True)
            approvals.write_text(json.dumps({
                "version": 1,
                "items": [{"id": "approval-1", "status": "reviewed"}],
            }))
            env = {
                **os.environ,
                "YAAS_WORKSPACE": str(workspace),
                "YAAS_RUNTIME_ROOT": str(RUNTIME_ROOT),
            }
            helper = TRIAGE_ROOT / "ledger" / "approval-helper.py"
            checker = TRIAGE_ROOT / "checkers" / "approval.py"
            failed = subprocess.run(
                [sys.executable, str(helper), "fail", "approval-1", "channel_not_found"],
                text=True, capture_output=True, env=env,
            )
            self.assertEqual(failed.returncode, 0, failed.stderr)

            checked = subprocess.run(
                [sys.executable, str(checker), json.dumps({"approval_id": "approval-1"})],
                text=True, capture_output=True, env=env,
            )
            self.assertEqual(checked.returncode, 0, checked.stderr)
            result = json.loads(checked.stdout)
            self.assertEqual(result["outcome"], "clean")
            self.assertIn("status=pending_review", result["preview"])
            item = json.loads(approvals.read_text())["items"][0]
            self.assertEqual(item["processing_error"], "channel_not_found")

    def test_tick_returns_unprocessed_approval_without_retry_counter(self) -> None:
        with tempfile.TemporaryDirectory(prefix="sidequestor-tick-approval-failure-") as raw:
            workspace = Path(raw)
            quest = workspace / "state" / "quests" / "active" / "quest-1"
            manifest_dir = workspace / "state" / "triage"
            quest.mkdir(parents=True)
            manifest_dir.mkdir(parents=True)
            (quest / "watch.json").write_text(json.dumps({"watches": [{
                "type": "approval",
                "approval_id": "approval-1",
                "watch_id": "watch-approval-1",
            }]}))
            (workspace / "state" / "pending-approvals.json").write_text(json.dumps({
                "version": 1,
                "items": [{"id": "approval-1", "status": "reviewed"}],
            }))
            (manifest_dir / "dispatch-run-test.json").write_text(json.dumps({
                "items": [{
                    "item_id": "watch-approval-1",
                    "type": "approval",
                    "status": "pending",
                    "note": "channel_not_found",
                }],
            }))
            counts = manifest_dir / "unacked-counts.json"
            counts.write_text(json.dumps({
                "quest-1|watch-approval-1": {"count": 4},
            }))

            spec = importlib.util.spec_from_file_location(
                "sidequestor_tick_failure_test", TRIAGE_ROOT / "tick.py",
            )
            module = importlib.util.module_from_spec(spec)
            assert spec.loader is not None
            sys.path.insert(0, str(TRIAGE_ROOT))
            try:
                spec.loader.exec_module(module)

                class FakeTick:
                    def __init__(self):
                        self.manifest_dir = manifest_dir
                        self.unacked_file = counts
                        self.quests_dir = workspace / "state" / "quests" / "active"
                        self.dispatch_run_id = "run-test"
                        self.dispatch_last_error = ""
                        self.now_utc = "2026-08-23T00:00:00Z"
                        self.unacked_promote = 3

                    def _read_json(self, path, default):
                        try:
                            return json.loads(Path(path).read_text())
                        except (OSError, ValueError):
                            return default

                    def helper(self, *parts):
                        return TRIAGE_ROOT.joinpath(*parts)

                    def py(self, *args):
                        return [sys.executable, *(str(arg) for arg in args)]

                    def run(self, command):
                        return subprocess.run(
                            command,
                            text=True,
                            capture_output=True,
                            env={**os.environ,
                                 "YAAS_WORKSPACE": str(workspace),
                                 "YAAS_RUNTIME_ROOT": str(RUNTIME_ROOT)},
                        )

                    def log(self, message):
                        self.logged = message

                    def event(self, event):
                        self.event_record = event

                module._record_progress(FakeTick(), "quest-1", [])
            finally:
                sys.path.pop(0)

            self.assertEqual(json.loads(counts.read_text()), {})
            item = json.loads(
                (workspace / "state" / "pending-approvals.json").read_text(),
            )["items"][0]
            self.assertEqual(item["status"], "pending_review")
            self.assertEqual(item["processing_error"], "channel_not_found")


class OperatorInstructionTest(unittest.TestCase):
    """enqueue-instruction items are born reviewed and read as the operator's own words."""

    def enqueue(self, dispatch_target: str | None) -> tuple[subprocess.CompletedProcess, list]:
        with tempfile.TemporaryDirectory(prefix="sidequestor-instruction-") as raw:
            workspace = Path(raw)
            quest = workspace / "state" / "quests" / "active" / "quest-1"
            quest.mkdir(parents=True)
            (quest / "watch.json").write_text(json.dumps({"watches": []}))
            env = {**os.environ, "YAAS_WORKSPACE": str(workspace),
                   "YAAS_RUNTIME_ROOT": str(RUNTIME_ROOT)}
            env.pop("SIDEQUESTOR_DISPATCH_TARGET", None)
            if dispatch_target is not None:
                env["SIDEQUESTOR_DISPATCH_TARGET"] = dispatch_target
            completed = subprocess.run(
                [sys.executable, str(TRIAGE_ROOT / "ledger" / "approval-helper.py"),
                 "enqueue-instruction",
                 json.dumps({"quest_id": "quest-1", "instruction": "Email the deck to Bob"})],
                text=True, capture_output=True, env=env,
            )
            approvals = workspace / "state" / "pending-approvals.json"
            items = json.loads(approvals.read_text())["items"] if approvals.exists() else []
        return completed, items

    def test_operator_instruction_is_queued_reviewed_outside_a_dispatch(self) -> None:
        completed, items = self.enqueue(None)
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual([item["status"] for item in items], ["reviewed"])

    def test_dispatched_worker_cannot_queue_an_operator_instruction(self) -> None:
        # A worker steered by text it read must not mint work that the next worker
        # treats as the operator's instruction.
        completed, items = self.enqueue("quest-1")
        self.assertNotEqual(completed.returncode, 0)
        self.assertIn("dispatch", completed.stderr)
        self.assertEqual(items, [])



class ApprovalSupersedeTest(unittest.TestCase):
    """A revised draft retires the drafts it replaces in one locked write."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.workspace = Path(self._tmp.name)
        for quest in ("quest-1", "quest-2"):
            folder = self.workspace / "state/quests/active" / quest
            folder.mkdir(parents=True)
            (folder / "watch.json").write_text('{"watches": []}')
            (folder / "meta.json").write_text('{"status":"active","allow_send":false}')
        self.env = {**os.environ, "YAAS_WORKSPACE": self._tmp.name,
                    "YAAS_RUNTIME_ROOT": str(RUNTIME_ROOT)}
        self.env.pop("SIDEQUESTOR_DISPATCH_TARGET", None)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def write(self, message, supersedes=None, quest="quest-1", target=None):
        payload = {"quest_id": quest, "action_type": "remote_request",
                   "target": target or {"surface": "jira", "jira": "DOC-1"},
                   "message_text": message}
        if supersedes is not None:
            payload["supersedes"] = supersedes
        return subprocess.run(
            [sys.executable, str(TRIAGE_ROOT / "ledger/approval-helper.py"),
             "write", json.dumps(payload)],
            env=self.env, capture_output=True, text=True)

    def items(self):
        path = self.workspace / "state/pending-approvals.json"
        return {i["id"]: i for i in json.loads(path.read_text())["items"]}

    def set_status(self, approval_id, status):
        path = self.workspace / "state/pending-approvals.json"
        data = json.loads(path.read_text())
        for item in data["items"]:
            if item["id"] == approval_id:
                item["status"] = status
        path.write_text(json.dumps(data))

    def test_summary_is_optional_trimmed_and_capped(self) -> None:
        def write(summary, message):
            payload = {"quest_id": "quest-1", "action_type": "remote_request",
                       "target": {"surface": "jira", "jira": message}, "message_text": message}
            if summary is not ...:
                payload["summary"] = summary
            result = subprocess.run(
                [sys.executable, str(TRIAGE_ROOT / "ledger/approval-helper.py"),
                 "write", json.dumps(payload)],
                env=self.env, capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            return self.items()[result.stdout.strip()]

        self.assertNotIn("summary", write(..., "legacy"))
        self.assertNotIn("summary", write("   ", "blank"))
        self.assertNotIn("summary", write(None, "null"))
        self.assertNotIn("summary", write(42, "not text"))
        self.assertEqual(write("  Reply to Dana\n  with the deck  ", "trim")["summary"],
                         "Reply to Dana with the deck")
        capped = write("x" * 200, "long")["summary"]
        self.assertEqual(capped, "x" * 120)

    def test_new_draft_retires_the_drafts_it_supersedes(self) -> None:
        first = self.write("Draft one").stdout.strip()
        second = self.write("Draft two").stdout.strip()
        result = self.write("Draft three", [first, second])
        self.assertEqual(result.returncode, 0, result.stderr)
        third = result.stdout.strip()
        items = self.items()
        self.assertEqual(items[third]["status"], "pending_review")
        self.assertEqual(items[third]["supersedes"], [first, second])
        for old in (first, second):
            self.assertEqual(items[old]["status"], "cancelled")
            self.assertEqual(items[old]["cancelled_by"], {"kind": "cli"})
            self.assertEqual(items[old]["superseded_by"], third)
            self.assertIn(third, items[old]["cancel_reason"])

    def test_superseded_slack_draft_no_longer_blocks_its_revision(self) -> None:
        # Slack drafts deduplicate by thread, so without `supersedes` the revision
        # is silently dropped and the stale draft stays in front of the reviewer.
        thread = {"channel_id": "C1", "thread_ts": "1.0"}
        first = self.write("Stale", target=thread).stdout.strip()
        self.assertEqual(self.write("Revised", target=thread).stdout.strip(), "")
        revised = self.write("Revised", [first], target=thread).stdout.strip()
        items = self.items()
        self.assertEqual(items[first]["status"], "cancelled")
        self.assertEqual(items[revised]["message_text"], "Revised")

    def test_reviewed_or_foreign_items_reject_the_whole_write(self) -> None:
        approved = self.write("Approved draft").stdout.strip()
        self.set_status(approved, "reviewed")
        other_quest = self.write("Other quest", quest="quest-2").stdout.strip()
        for bad in ([approved], [other_quest], ["appr-missing"]):
            result = self.write("Replacement", bad)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("cannot supersede", result.stderr)
        items = self.items()
        self.assertEqual(len(items), 2)
        self.assertEqual(items[approved]["status"], "reviewed")
        self.assertEqual(items[other_quest]["status"], "pending_review")

    def test_retry_after_commit_returns_the_existing_replacement(self) -> None:
        # The first write committed but its ID was lost; the reviewer has since
        # approved the replacement. A retry must not queue the action twice.
        old = self.write("Old").stdout.strip()
        replacement = self.write("New", [old]).stdout.strip()
        self.set_status(replacement, "reviewed")
        retry = self.write("New", [old])
        self.assertEqual(retry.returncode, 0, retry.stderr)
        self.assertEqual(retry.stdout.strip(), replacement)
        self.assertEqual(len(self.items()), 2)

    def test_inbox_item_from_another_source_cannot_be_superseded(self) -> None:
        def inbox(message, source, supersedes=None):
            payload = {"source": source, "action_type": "remote_request",
                       "target": {"surface": "jira", "jira": "DOC-1"},
                       "message_text": message}
            if supersedes:
                payload["supersedes"] = supersedes
            return subprocess.run(
                [sys.executable, str(TRIAGE_ROOT / "ledger/approval-helper.py"),
                 "write", json.dumps(payload)],
                env=self.env, capture_output=True, text=True)
        inbox_dir = self.workspace / "state/quests/active/quest-inbox"
        inbox_dir.mkdir(parents=True)
        (inbox_dir / "watch.json").write_text('{"watches": []}')
        (inbox_dir / "meta.json").write_text('{"status":"active","allow_send":false}')
        theirs = inbox("Theirs", "producer-a").stdout.strip()
        result = inbox("Mine", "producer-b", [theirs])
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("cannot supersede", result.stderr)
        self.assertEqual(self.items()[theirs]["status"], "pending_review")
        same = inbox("Revised", "producer-a", [theirs])
        self.assertEqual(same.returncode, 0, same.stderr)
        self.assertEqual(self.items()[theirs]["status"], "cancelled")

    def test_already_cancelled_item_is_skipped(self) -> None:
        old = self.write("Old").stdout.strip()
        self.set_status(old, "cancelled")
        result = self.write("New", [old])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("superseded_by", self.items()[old])

    def retire(self, approval_id, owner="quest-1", reason="Verified reply in thread"):
        return subprocess.run(
            [sys.executable, str(TRIAGE_ROOT / "ledger/approval-helper.py"),
             "retire", approval_id, reason],
            env={**self.env, "SIDEQUESTOR_DISPATCH_TARGET": owner, "SQ_RUN_ID": "run-9"},
            capture_output=True, text=True)

    def test_retire_without_replacement_is_idempotent_and_undoable(self):
        old = self.write("Request clearance", target={"channel_id": "D1", "thread_ts": "100"}).stdout.strip()
        other = self.write("Other").stdout.strip()
        before = self.items()[other]
        result = self.retire(old)
        self.assertEqual(result.returncode, 0, result.stderr)
        retired = self.items()[old]
        self.assertEqual(retired["status"], "cancelled")
        self.assertEqual(retired["cancelled_by"], {"kind":"worker", "target":"quest-1", "run_id":"run-9"})
        self.assertEqual("Verified reply in thread", retired["cancel_reason"])
        self.assertNotIn("superseded_by", retired)
        self.assertEqual(self.retire(old, reason="retry").stdout.strip(), "already_cancelled")
        self.assertEqual(self.items(), {old: retired, other: before})
        sys.path.insert(0, str(TRIAGE_ROOT))
        try:
            import approval_state
            self.assertNotIn("retire", approval_state.HTTP_ACTIONS)
            undo = approval_state.apply_transition(retired, "undo", {}, datetime.now(timezone.utc))
            self.assertEqual(undo["status"], "pending_review")
            self.assertIsNone(undo["cancel_reason"])
            self.assertIsNone(undo["cancelled_by"])
            self.assertNotIn(("pending_review", "retire"), approval_state.TRANSITIONS)
            self.assertIs(approval_state.apply_transition(
                {**retired, **undo}, "cancel", {"reason": "retry"}, datetime.now(timezone.utc),
                actor=retired["cancelled_by"]), approval_state.ILLEGAL)
            dashboard = approval_state.apply_transition(
                {**retired, **undo}, "cancel", {"cancelled_by": retired["cancelled_by"]},
                datetime.now(timezone.utc), actor={"kind": "dashboard"})
            self.assertEqual(dashboard["cancelled_by"], {"kind": "dashboard"})
            self.assertEqual(dashboard["status"], "cancelled")
        finally:
            sys.path.remove(str(TRIAGE_ROOT))

    def test_retire_requires_dispatch_ownership_and_evidence(self):
        old = self.write("Draft").stdout.strip()
        before = self.items()
        for args in [(old, ""), (old, "quest-2"), (old, "quest-1", "  "), ("missing", "quest-1")]:
            self.assertNotEqual(self.retire(*args).returncode, 0)
        self.assertEqual(self.items(), before)

    def test_retire_respects_reviewer_and_system_state(self):
        old = self.write("Draft").stdout.strip()
        path = self.workspace / "state/pending-approvals.json"
        original = self.items()[old]
        for change in [*({"status": status} for status in
                         ("reviewed", "executing", "executed", "needs_reply")),
                       {"human_edited": True}, {"needs_reconcile": True},
                       {"processing_error": "uncertain"}, {"action_type": "manual_instruction"},
                       {"target": {"action": "quest_setup"}}, {"target": {"system_key": "health:test"}}]:
            with self.subTest(change=change):
                path.write_text(json.dumps({"items": [{**original, **change}]}))
                self.assertNotEqual(self.retire(old).returncode, 0)
                self.assertEqual(self.items()[old], {**original, **change})

    def test_retire_is_scoped_to_inbox_source(self):
        old = self.write("Draft").stdout.strip()
        path = self.workspace / "state/pending-approvals.json"
        item = dict(self.items()[old], quest_id="quest-inbox", source="reactions")
        path.write_text(json.dumps({"items": [item]}))
        self.assertNotEqual(self.retire(old, "quest-inbox").returncode, 0)
        self.assertEqual(self.retire(old, "reactions").returncode, 0)
        item.pop("source")
        path.write_text(json.dumps({"items": [item]}))
        self.assertNotEqual(self.retire(old, "quest-inbox").returncode, 0)

    def test_malformed_supersedes_is_rejected(self) -> None:
        result = self.write("New", "appr-1")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("supersedes", result.stderr)

    def test_supersede_is_worker_only_and_undo_restores_the_item(self) -> None:
        sys.path.insert(0, str(TRIAGE_ROOT))
        try:
            import approval_state

            now = datetime(2026, 11, 24, tzinfo=timezone.utc)
            self.assertNotIn("supersede", approval_state.HTTP_ACTIONS)
            self.assertIs(approval_state.apply_transition(
                {"status": "reviewed"}, "supersede", {"superseded_by": "x"}, now),
                approval_state.ILLEGAL)
            retired = {"status": "needs_reply"}
            retired.update(approval_state.apply_transition(
                retired, "supersede", {"superseded_by": "appr-new"}, now))
            self.assertEqual(retired["status"], "cancelled")
            restored = approval_state.apply_transition(retired, "undo", {}, now)
            self.assertEqual(restored["status"], "pending_review")
            self.assertIsNone(restored["superseded_by"])
            self.assertIsNone(restored["cancel_reason"])
        finally:
            sys.path.remove(str(TRIAGE_ROOT))

if __name__ == "__main__":
    unittest.main()
