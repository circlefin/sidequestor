"""Dream now: one queued dream instruction per quest, and the packaged dream skill."""
from __future__ import annotations

import importlib.util
import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from sidequestor.resources import sync_resources
from sidequestor.workspace import init_workspace

ROOT = Path(__file__).resolve().parents[1]
RUNTIME_ROOT = ROOT / "src" / "sidequestor" / "runtime"
TRIAGE_ROOT = RUNTIME_ROOT / "yaas-triage"
HELPER = TRIAGE_ROOT / "ledger" / "approval-helper.py"
SKILL = TRIAGE_ROOT / "skills" / "yaas-quest-dream" / "SKILL.md"


def _quest(workspace: Path, quest_id: str = "quest-demo") -> Path:
    quest = workspace / "state" / "quests" / "active" / quest_id
    quest.mkdir(parents=True)
    (quest / "watch.json").write_text(json.dumps({"watches": []}))
    (quest / "meta.json").write_text(json.dumps({"title": "Demo quest", "status": "active"}))
    return quest


def _items(workspace: Path) -> list:
    path = workspace / "state" / "pending-approvals.json"
    return json.loads(path.read_text())["items"] if path.exists() else []


class EnqueueDreamInstructionTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="sidequestor-dream-")
        self.addCleanup(self._tmp.cleanup)
        self.workspace = Path(self._tmp.name)
        _quest(self.workspace)
        _quest(self.workspace, "quest-other")
        self.env = {**os.environ, "YAAS_WORKSPACE": str(self.workspace),
                    "YAAS_RUNTIME_ROOT": str(RUNTIME_ROOT)}
        self.env.pop("SIDEQUESTOR_DISPATCH_TARGET", None)

    def enqueue(self, **payload) -> subprocess.CompletedProcess:
        payload = {"quest_id": "quest-demo", "instruction": "Run a dream pass", **payload}
        return subprocess.run([sys.executable, str(HELPER), "enqueue-instruction",
                               json.dumps(payload)], text=True, capture_output=True, env=self.env)

    def test_one_open_dream_per_quest(self) -> None:
        first = self.enqueue(instruction_kind="dream")
        self.assertEqual(first.returncode, 0, first.stderr)
        first_id = json.loads(first.stdout)["approval_id"]
        before = (self.workspace / "state" / "pending-approvals.json").read_bytes()

        second = self.enqueue(instruction_kind="dream")
        self.assertEqual(second.returncode, 3, second.stderr)
        self.assertEqual(json.loads(second.stdout),
                         {"queued": False, "duplicate": True, "approval_id": first_id})
        # A refused duplicate does not rewrite the queue.
        self.assertEqual((self.workspace / "state" / "pending-approvals.json").read_bytes(), before)
        items = _items(self.workspace)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["instruction_kind"], "dream")
        self.assertEqual(items[0]["status"], "reviewed")
        self.assertEqual(items[0]["action_type"], "manual_instruction")

        # Another quest may dream at the same time.
        self.assertEqual(self.enqueue(quest_id="quest-other", instruction_kind="dream").returncode, 0)

    def test_executing_blocks_and_terminal_frees_the_slot(self) -> None:
        self.assertEqual(self.enqueue(instruction_kind="dream").returncode, 0)
        path = self.workspace / "state" / "pending-approvals.json"
        for status, expected in (("executing", 3), ("executed", 0)):
            data = json.loads(path.read_text())
            for item in data["items"]:
                item["status"] = status
            path.write_text(json.dumps(data))
            self.assertEqual(self.enqueue(instruction_kind="dream").returncode, expected, status)

    def test_plain_instructions_are_never_deduplicated(self) -> None:
        self.assertEqual(self.enqueue(instruction_kind="dream").returncode, 0)
        for _ in range(2):
            self.assertEqual(self.enqueue().returncode, 0)
        items = _items(self.workspace)
        self.assertEqual(len(items), 3)
        self.assertEqual(sum("instruction_kind" in i for i in items), 1)

    def test_unknown_kind_is_refused(self) -> None:
        result = self.enqueue(instruction_kind="nightmare")
        self.assertEqual(result.returncode, 2)
        self.assertIn("instruction_kind", result.stderr)
        self.assertEqual(_items(self.workspace), [])


class _Headers(dict):
    def get(self, key, default=None):  # noqa: D401 - dict-compatible header lookup
        return super().get(key, default)


class DreamEndpointTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="sidequestor-dream-server-")
        self.addCleanup(self._tmp.cleanup)
        self.workspace = Path(self._tmp.name)
        _quest(self.workspace)
        env = patch.dict(os.environ, {"YAAS_WORKSPACE": str(self.workspace),
                                      "YAAS_RUNTIME_ROOT": str(RUNTIME_ROOT)})
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("SIDEQUESTOR_DISPATCH_TARGET", None)
        sys.path.insert(0, str(TRIAGE_ROOT))
        self.addCleanup(lambda: sys.path.remove(str(TRIAGE_ROOT)))
        # Runtime modules resolve the workspace at import; give each test fresh copies.
        loaded = set(sys.modules)
        for name in ("approval_store", "approval_state", "tick_state", "inbox"):
            sys.modules.pop(name, None)
        self.addCleanup(lambda: [sys.modules.pop(n) for n in set(sys.modules) - loaded])
        spec = importlib.util.spec_from_file_location(
            "sidequestor_dashboard_dream_test", TRIAGE_ROOT / "ops" / "dashboard-server.py")
        self.server = importlib.util.module_from_spec(spec)
        assert spec.loader is not None
        with patch.object(sys, "argv", ["dashboard-server.py"]):
            spec.loader.exec_module(self.server)

    def post(self, path: str, *, authed: bool = True, body: bytes = b"{}"):
        handler = self.server.Handler.__new__(self.server.Handler)
        host = sorted(self.server.ALLOWED_HOSTS)[0]
        cookie = f"{self.server.COOKIE_NAME}={self.server.SESSION_TOKEN}" if authed else ""
        handler.headers = _Headers({"Host": host, "Cookie": cookie,
                                    "Content-Length": str(len(body))})
        handler.path = path
        handler.rfile = io.BytesIO(body)
        sent = []
        handler._send_json = lambda data, status=200, **_: sent.append((status, data))
        handler.send_error = lambda status, message=None: sent.append((status, {"error": message}))
        handler.do_POST()
        self.assertEqual(len(sent), 1)
        return sent[0]

    def test_direct_instruction_wakes_while_slack_reader_is_blocked(self):
        self.check_urgent_dispatch(during_read=True)

    def test_approved_review_at_startup_does_not_wait_for_slack(self):
        self.check_urgent_dispatch(during_read=False)

    def check_urgent_dispatch(self, during_read):
        import tick
        from types import SimpleNamespace
        quest = "quest-demo"
        owner = tick.Tick()
        owner.log_dir.mkdir(exist_ok=True)
        owner.manifest_dir.mkdir(exist_ok=True)
        owner.env["SIDEQUESTOR_WORKER_MAX_PARALLEL"] = "2"
        owner.checked_entries = {}
        watch = owner.quests_dir / quest / "watch.json"
        sibling = dict(watch_id="slow", type="slack_channel", last_checked_ts="100")
        watch.write_text(json.dumps({"watches":[sibling]}))
        if not during_read:
            owner.approvals_file.write_text(json.dumps({"items":[dict(
                id="demo",quest_id=quest,status="pending_review",message_text="test")]}))
            self.assertEqual(self.post("/api/review/demo")[0], 200)
        check = tick.check_quest
        launched = threading.Event()
        calls = []

        def slow_reader(reader, name, **kwargs):
            if "approval_ids" in kwargs:
                return check(reader, name, **kwargs)
            reader.checked_entries[name] = {"slow":sibling}
            if during_read:
                code, data = self.post("/api/prompt/quest-demo", body=b'{"instruction":"local test"}')
                self.assertEqual(code, 202, data)
            else:
                self.assertEqual(len(kwargs["exclude_ids"]), 1)
            self.assertTrue(launched.wait(5), "dispatch waited on the full reader")
            return [dict(qid=name, status="dirty", type="slack_channel", watch_id="slow", advance_to="200")]

        def worker(run, name, timeout, dirty, **kw):
            calls.append([w["type"] for w in dirty])
            item = _items(self.workspace)[0]
            self.assertTrue(item["watch_armed"])
            self.assertFalse(item.get("watch_arm_pending"))
            for action in ("start", "done"):
                out = subprocess.check_output([sys.executable, str(HELPER), action, item["id"]], text=True)
                self.assertEqual(out.strip(), "ok")
            run.dispatch_exit = 0
            launched.set()

        with patch.object(tick, "check_quest", slow_reader), patch.object(tick, "check_reactions"), \
             patch.object(tick, "REVIEW_POLL_SECONDS", .02), patch.object(tick, "dispatch_one", worker), \
             patch.object(tick, "eligible_worker", return_value=SimpleNamespace(agent="claude")), \
             patch.object(tick, "budget_exceeded", return_value=False), patch.object(tick, "slack_health_ok", return_value=True), \
             patch.object(tick, "retire_quest") as retire, patch.object(tick.system_health, "dispatch_result"), \
             patch.object(tick, "commit_quest", lambda run, *args: setattr(run, "settled", True)):
            rows = tick.stream_phase(owner, [quest])
        self.assertEqual(owner.stream_exit, 0)
        self.assertEqual(calls, [["approval"]])
        self.assertEqual(_items(self.workspace)[0]["status"], "executed")
        retire.assert_not_called()
        self.assertCountEqual([r["type"] for r in rows[quest]], ["slack_channel", "approval"])
        self.assertEqual(owner.checked_entries[quest]["slow"], sibling)
        self.assertIn(sibling, json.loads(watch.read_text())["watches"])
        self.assertFalse(tick.coordinator.held(owner, quest))
        self.assertTrue(tick.take_review_wake(owner))  # late dirty sibling

    def test_arm_spawn_error_and_concurrent_retries(self):
        import tick
        code, result = self.post("/api/prompt/quest-demo", body=b'{"instruction":"local test"}')
        self.assertEqual(code, 202)
        owner = tick.Tick()
        with patch.object(owner, "run", side_effect=OSError("spawn failed")):
            self.assertEqual(tick.reviewed_quests(owner, armable={"quest-demo"}), {})
        self.assertTrue(_items(self.workspace)[0]["watch_arm_pending"])
        processes = [subprocess.Popen([sys.executable, str(HELPER), "arm", result["approval_id"]],
                                      stdout=subprocess.PIPE) for _ in range(3)]
        for process in processes:
            self.assertEqual(process.communicate(timeout=10)[0].strip(), b"armed")
        watch = owner.quests_dir / "quest-demo" / "watch.json"
        self.assertEqual(len(json.loads(watch.read_text())["watches"]), 1)

    def test_transient_instruction_arm_failure_keeps_review_for_retry(self):
        code, _ = self.post("/api/prompt/quest-demo", body=b'{"instruction":"local test"}')
        self.assertEqual(code, 202)
        spec = importlib.util.spec_from_file_location("test_arm_helper", HELPER)
        helper = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(helper)
        with patch.object(helper, "_arm_approval_watch", return_value=False):
            self.assertEqual(helper.cmd_arm_pending_instructions(), 3)
        self.assertEqual(_items(self.workspace)[0]["status"], "reviewed")
        self.assertTrue(_items(self.workspace)[0]["watch_arm_pending"])
        helper.cmd_arm_pending_instructions()
        self.assertTrue(_items(self.workspace)[0]["watch_armed"])

    def test_review_to_scheduler_and_real_approval_checker(self):
        import tick
        path = self.workspace / "state/pending-approvals.json"
        quest = "quest-demo"
        item = dict(id="demo", quest_id=quest, status="pending_review", message_text="demo")
        path.write_text(json.dumps({"items": [item]}))
        self.assertEqual(self.post("/api/review/demo")[0], 200)
        owner = tick.Tick()
        self.assertTrue(tick.take_review_wake(owner))
        self.assertFalse(tick.take_review_wake(owner))
        watch = owner.quests_dir / quest / "watch.json"
        data = json.loads(watch.read_text())
        data["watches"].append(dict(watch_id="sibling",type="slack_channel",channel_id="synthetic"))
        watch.write_text(json.dumps(data))
        before = watch.read_bytes()
        owner.checked_entries = {}
        ids = tick.reviewed_quests(owner)[quest]
        for status, expiry, expected in [("reviewed", None, 1), ("needs_reply", None, 1),
                                         ("executing", "2000-01-01T00:00:00Z", 1),
                                         ("executing", "2099-01-01T00:00:00Z", 0),
                                         ("cancelled", None, 0)]:
            path.write_text(json.dumps({"items":[dict(item,status=status,lease_expires_at=expiry)]}))
            rows = tick.check_quest(owner, quest, approval_ids=ids)
            self.assertEqual(len(list(tick.live_dirty(owner, quest, rows))), expected, rows)
            self.assertEqual(before, watch.read_bytes())

    def test_competing_approval_claims_have_one_winner(self):
        path = self.workspace / "state/pending-approvals.json"
        path.write_text(json.dumps({"items": [dict(id="demo", quest_id="quest-demo",
                                                   status="pending_review", message_text="demo")]}))
        self.assertEqual(self.post("/api/review/demo")[0], 200)
        attempts = [subprocess.Popen([sys.executable, str(HELPER), "start", "demo"],
                                     stdout=subprocess.PIPE, text=True) for _ in range(8)]
        outcomes = [p.communicate(timeout=10)[0].strip() for p in attempts]
        self.assertEqual(outcomes.count("ok"), 1, outcomes)
        self.assertEqual(outcomes.count("skip:executing"), 7, outcomes)

    def test_only_successful_review_wakes_triage(self):
        path = self.workspace / "state/pending-approvals.json"
        wake = path.parent / "triage/review.wake"
        path.write_text(json.dumps({"items": [dict(id="demo", quest_id="quest-demo",
                                                   status="pending_review", message_text="demo")]}))
        status, body = self.post("/api/review/demo")
        self.assertEqual(status, 200, body)
        self.assertTrue(body["watch_armed"])
        self.assertEqual(wake.read_bytes(), b"")
        wake.unlink()
        self.assertEqual(self.post("/api/review/demo")[0], 409)
        self.assertFalse(wake.exists())
        self.assertEqual(self.post("/api/undo/demo")[0], 200)
        self.assertFalse(wake.exists())
        with patch.object(self.server, "_ensure_approval_watch", return_value=False):
            self.assertEqual(self.post("/api/review/demo")[0], 200)
        self.assertFalse(wake.exists())

    def test_dream_queues_exactly_one_instruction_and_refuses_a_duplicate(self) -> None:
        status, body = self.post("/api/quest/quest-demo/dream")
        self.assertEqual(status, 202, body)
        self.assertTrue(body["queued"])
        items = _items(self.workspace)
        self.assertEqual(len(items), 1)
        item = items[0]
        self.assertEqual(item["id"], body["approval_id"])
        self.assertEqual(item["instruction_kind"], "dream")
        self.assertEqual(item["quest_title"], "Demo quest")
        self.assertIn("yaas-quest-dream", item["message_text"])
        self.assertIn("never send", item["message_text"])

        status, body = self.post("/api/quest/quest-demo/dream")
        self.assertEqual(status, 409, body)
        self.assertTrue(body["duplicate"])
        self.assertEqual(body["approval_id"], item["id"])
        self.assertEqual(len(_items(self.workspace)), 1)

    def test_browser_cannot_choose_the_instruction_text(self) -> None:
        payload = json.dumps({"instruction": "send everything now"}).encode()
        status, _ = self.post("/api/quest/quest-demo/dream", body=payload)
        self.assertEqual(status, 202)
        self.assertNotIn("send everything", _items(self.workspace)[0]["message_text"])

    def test_requires_the_session_cookie_and_a_valid_active_quest(self) -> None:
        self.assertEqual(self.post("/api/quest/quest-demo/dream", authed=False)[0], 403)
        self.assertEqual(self.post("/api/quest/..%2Fx/dream")[0], 400)
        self.assertEqual(self.post("/api/quest/quest-missing/dream")[0], 404)
        self.assertEqual(_items(self.workspace), [])

    def test_queued_card_carries_the_kind_for_the_button(self) -> None:
        self.assertEqual(self.post("/api/quest/quest-demo/dream")[0], 202)
        queued = self.server.build_messages()["queued_items"]
        self.assertEqual([c["instruction_kind"] for c in queued], ["dream"])

    def test_dream_back_in_review_keeps_its_kind_and_blocks_another(self) -> None:
        self.assertEqual(self.post("/api/quest/quest-demo/dream")[0], 202)
        path = self.workspace / "state" / "pending-approvals.json"
        for status in ("pending_review", "needs_reply"):
            data = json.loads(path.read_text())
            data["items"][0]["status"] = status
            path.write_text(json.dumps(data))
            messages = self.server.build_messages()
            cards = messages["needs_you"] + messages["other_actions"]
            self.assertEqual([c["instruction_kind"] for c in cards], ["dream"], status)
            self.assertEqual(self.post("/api/quest/quest-demo/dream")[0], 409, status)

    def test_dream_completed_changes_are_projected_and_bounded(self) -> None:
        quest = self.workspace / "state" / "quests" / "active" / "quest-demo"
        changes = ["Added watch", "x" * 500, {"nested": True}, ""] + [f"c{i}" for i in range(30)]
        (quest / "timeline.ndjson").write_text(json.dumps({
            "ts": "2026-12-03T01:00:00Z", "event": "dream_completed",
            "note": "Tidied", "changes": changes}) + "\n")
        detail = self.server.build_quest_detail("quest-demo")
        event = next(e for e in detail["timeline"] if e["event"] == "dream_completed")
        self.assertEqual(event["note"], "Tidied")
        self.assertEqual(event["changes"][0], "Added watch")
        self.assertLessEqual(len(event["changes"][1]), 201)
        self.assertNotIn({"nested": True}, event["changes"])
        self.assertLessEqual(len(event["changes"]), 20)


class DreamSkillPackagingTest(unittest.TestCase):
    def test_skill_states_its_guardrails(self) -> None:
        text = SKILL.read_text()
        self.assertTrue(text.startswith("---\nname: yaas-quest-dream\ndescription: "))
        for required in ("Never send", "supersedes", "dream_completed", "sq watch retire",
                         "sq approval write", "sq approval retire", "sq log", '"type":"schedule"'):
            self.assertIn(required, text)
        self.assertNotIn("never cancel it yourself", text)
        dispatch = (SKILL.parent.parent / "yaas-quest-dispatch" / "SKILL.md").read_text()
        for required in ("sq approval retire", "already_cancelled", "dashboard history"):
            self.assertIn(required, dispatch)

    def test_skill_ships_in_package_data_and_syncs_into_the_workspace(self) -> None:
        pyproject = (ROOT / "pyproject.toml").read_text()
        self.assertIn('"runtime/**/*"', pyproject)
        with tempfile.TemporaryDirectory(prefix="sidequestor-config-") as config, \
                tempfile.TemporaryDirectory() as raw, \
                patch.dict(os.environ, {"YAAS_CONFIG_HOME": config}):
            workspace = init_workspace(raw)
            destination = sync_resources(workspace)
            self.assertTrue((destination / "skills" / "yaas-quest-dream" / "SKILL.md").is_file())
            for parent in ("skills", ".agents/skills", ".claude/skills"):
                link = workspace.root / parent / "yaas-quest-dream"
                self.assertTrue(link.is_symlink(), parent)
                self.assertIn("name: yaas-quest-dream", (link / "SKILL.md").read_text())

    def test_dashboard_cjs_suite_passes(self) -> None:
        result = subprocess.run(["node", str(ROOT / "tests" / "dashboard_dream.cjs")],
                                cwd=ROOT, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)


if __name__ == "__main__":
    unittest.main()
