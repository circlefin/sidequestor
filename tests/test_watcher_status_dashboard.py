from __future__ import annotations

import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch


TRIAGE_ROOT = Path(__file__).resolve().parents[1] / "src" / "sidequestor" / "runtime" / "yaas-triage"
RUNTIME_ROOT = TRIAGE_ROOT.parent


class WatcherStatusDashboardTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="sidequestor-watch-status-")
        self.addCleanup(self.temp.cleanup)
        self.workspace = Path(self.temp.name)
        self.env = patch.dict(os.environ, {
            "YAAS_WORKSPACE": str(self.workspace),
            "YAAS_RUNTIME_ROOT": str(RUNTIME_ROOT),
            "SIDEQUESTOR_CHECKER_CONNECTORS": "slack,email,github,jira,x",
        })
        self.env.start()
        self.addCleanup(self.env.stop)
        sys.path.insert(0, str(TRIAGE_ROOT))
        self.addCleanup(lambda: sys.path.remove(str(TRIAGE_ROOT)))
        spec = importlib.util.spec_from_file_location(
            "sidequestor_dashboard_watch_status_test", TRIAGE_ROOT / "ops" / "dashboard-server.py")
        self.server = importlib.util.module_from_spec(spec)
        assert spec.loader is not None
        with patch.object(sys, "argv", ["dashboard-server.py"]):
            spec.loader.exec_module(self.server)

    def test_rate_limit_display_ignores_legacy_shared_deadline(self):
        path = self.workspace / 'state/triage/slack-read-cooldown.json'
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('{"retry_at": 9999999999}')
        before = path.read_bytes()
        for kind in ['github_pr', 'slack_thread']:
            with self.subTest(kind=kind):
                issue = self.server._watch_issue('transient', {'type': kind, 'reason': 'HTTP 429 ratelimited'}, 1000)
                self.assertIsNone(issue['retry_at'])
                self.assertNotIn('Slack reads resume', issue['next'])
                self.assertIn('retries automatically', issue['next'])
        self.assertIsNone(self.server.build_control()['slack_read_retry_at'])
        self.assertEqual(path.read_bytes(), before)

    def test_closed_quest_approvals_do_not_count_as_live_work(self) -> None:
        quests = self.workspace / "state/quests"
        for bucket, qid in (("archived", "cancelled-quest"),
                            ("completed", "completed-quest"),
                            ("active", "active-quest")):
            folder = quests / bucket / qid
            folder.mkdir(parents=True)
            (folder / "meta.json").write_text(json.dumps({"title": qid, "status":
                "active" if bucket == "active" else "cancelled" if bucket == "archived" else "completed"}))
            (folder / "watch.json").write_text('{"watches": []}')
        items = [{"id": f"{qid}-{status}", "quest_id": qid, "status": status,
                  "action_type": "remote_request", "message_text": "Review this", "target": {}}
                 for qid in ("cancelled-quest", "completed-quest", "active-quest")
                 for status in ("pending_review", "needs_reply", "reviewed", "executing")]
        queue = {"items": items}
        self.server.APPROVALS_FILE.write_text(json.dumps(queue))
        before = self.server.APPROVALS_FILE.read_bytes()
        with patch.object(self.server, "_read_approvals", return_value=queue):
            messages = self.server.build_messages()
            control = self.server.build_control()
            dashboard = self.server.build_dashboard()
        live = messages["needs_you"] + messages["other_actions"] + messages["queued_items"]
        self.assertEqual({card["quest_id"] for card in live}, {"active-quest"})
        self.assertEqual(len(live), 4)
        self.assertEqual(len([a for a in control["attention"] if a["kind"] == "review"]), 2)
        self.assertEqual(len(control["queued"]), 2)
        self.assertEqual({i["quest_id"] for i in dashboard["pending_review"]}, {"active-quest"})
        self.assertEqual(self.server.APPROVALS_FILE.read_bytes(), before)

    def test_active_copy_and_unknown_quest_approvals_remain_visible(self) -> None:
        quests = self.workspace / "state/quests"
        (quests / "active/restored").mkdir(parents=True)
        (quests / "archived/restored").mkdir(parents=True)
        items = [{"quest_id": qid, "status": "pending_review"}
                 for qid in ("restored", "missing")]
        self.assertEqual(self.server._live_approval_items({"items": items}), items)
        # Missing directories and unreadable closure state must not hide work.
        with patch.object(Path, "iterdir", side_effect=PermissionError):
            self.assertEqual(self.server._live_approval_items({"items": items}), items)

    def test_notion_targets_link_and_access_remediation(self) -> None:
        page_id = "00000000-0000-0000-0000-000000000001"
        for kind, key in (("notion_page", "page_id"),
                          ("notion_data_source", "database_id"),
                          ("notion_comments", "block_id")):
            link, surface = self.server._watch_link({key: page_id}, kind, None, None)
            self.assertEqual(surface, "notion")
            self.assertTrue(link.endswith(page_id.replace("-", "")))
            issue = self.server._watch_issue("misconfig", {"type": kind})
            self.assertIn("page access grants", issue["next"])
        self.assertEqual(self.server._watch_link({"page_id": "https://evil"},
                                                "notion_page", None, None), (None, None))

    def test_notion_coverage_read_is_visible_without_creating_state(self) -> None:
        page_id = "00000000-0000-0000-0000-000000000001"
        entry = {"watch_id": "watch-abcd", "type": "notion_page", "page_id": page_id}
        self.assertEqual(self.server._notion_coverage(entry)["status"], "not_started")
        self.assertFalse((self.workspace / "state" / "notion").exists())
        with patch.dict(os.environ, {"NOTION_STATE_DIR": str(self.workspace / "notion-test")}):
            module = self.server._NOTION_INSPECTOR
            with patch.object(module, "inspect", return_value={"coverage": {
                    "status": "scanning", "pending_tasks": 99, "last_complete_scan": None}}):
                coverage = self.server._notion_coverage(entry)
            self.assertEqual(coverage["pending_tasks"], 99)
            self.assertIsNone(coverage["last_complete_scan"])
        self.assertIsNone(self.server._notion_coverage({"type": "slack_thread"}))

    def _quest(self) -> Path:
        quest = self.workspace / "state" / "quests" / "active" / "quest-one"
        quest.mkdir(parents=True)
        (quest / "meta.json").write_text(json.dumps({"id": "quest-one", "title": "Quest one",
                                                    "status": "active"}))
        (quest / "watch.json").write_text(json.dumps({"watches": [
            {"watch_id": "watch-abcd", "type": "x_mentions", "last_checked_ts": "0"},
        ]}))
        return quest

    def test_disabled_watches_are_visible_without_changing_state(self) -> None:
        quest = self._quest()
        path = quest / "watch.json"
        path.write_text(json.dumps({"watches": [
            {"watch_id": "slack-one", "type": "slack_thread", "last_checked_ts": "123.000001"},
            {"watch_id": "x-one", "type": "x_mentions", "last_checked_ts": "456.000001"},
        ]}))
        before = path.read_bytes()
        triage = self.workspace / "state/triage"
        triage.mkdir(parents=True)
        records = {
            "unacked-counts.json": {"quest-one|x-one": {"count": 3, "type": "x_mentions",
                                    "next_retry_ts": "9999999999", "last_error": "Old timeout"}},
            "checker-health.json": {"x-one": {"consecutive_errors": 3,
                                    "next_retry_ts": "9999999999", "last_error": "Old timeout"}},
            "last-run.json": {"watch_issues": [{"quest": "quest-one", "watch_id": "x-one",
                                "type": "x_mentions", "status": "skip", "reason": "Old rate limit"}]},
        }
        for name, record in records.items():
            (triage / name).write_text(json.dumps(record))
        before_state = {name: (triage / name).read_bytes() for name in records}
        with patch.dict(os.environ, {"SIDEQUESTOR_CHECKER_CONNECTORS": "email"}):
            dashboard = self.server.build_dashboard()
            detail = self.server.build_quest_detail("quest-one")
            control = self.server.build_control()
        summary = dashboard["quests"][0]
        self.assertEqual(summary["active_watch_count"], 0)
        self.assertEqual(summary["inactive_watch_count"], 2)
        self.assertTrue(summary["all_watches_inactive"])
        self.assertFalse(control["reactions_enabled"])
        self.assertTrue(all(w["monitoring_enabled"] is False for w in detail["watches"]))
        self.assertEqual(detail["monitoring"]["inactive_watch_count"], 2)
        self.assertEqual(detail["open_items"]["backoff_watches"], [])
        self.assertEqual(detail["open_items"]["watch_issues"], [])
        self.assertEqual({name: (triage / name).read_bytes() for name in records}, before_state)
        self.assertFalse(any(a["kind"] == "quest_health" for a in control["attention"]))
        self.assertEqual(path.read_bytes(), before)
        # Re-enabling a connector updates the projection, not its bookmark.
        with patch.dict(os.environ, {"SIDEQUESTOR_CHECKER_CONNECTORS": "slack,email,x",
                                     "SIDEQUESTOR_SLACK_CHECKERS_ENABLED": "1"}):
            detail = self.server.build_quest_detail("quest-one")
            self.assertEqual(detail["monitoring"]["active_watch_count"], 2)
            self.assertTrue(self.server.build_dashboard()["reactions_enabled"])
        self.assertEqual(path.read_bytes(), before)

    def test_slack_kill_switch_leaves_local_schedules_active(self) -> None:
        quest = self._quest()
        (quest / "watch.json").write_text(json.dumps({"watches": [
            {"watch_id": "slack-one", "type": "slack_thread"},
            {"watch_id": "clock-one", "type": "schedule", "next_fire_ts": "2000000000"},
        ]}))
        with patch.dict(os.environ, {"SIDEQUESTOR_SLACK_CHECKERS_ENABLED": "0"}):
            detail = self.server.build_quest_detail("quest-one")
            self.assertEqual(detail["monitoring"]["active_watch_count"], 1)
            self.assertEqual(detail["monitoring"]["inactive_watch_count"], 1)
            self.assertFalse(detail["monitoring"]["all_watches_inactive"])
            self.assertEqual([w["monitoring_enabled"] for w in detail["watches"]], [False, True])
            self.assertFalse(self.server.build_dashboard()["reactions_enabled"])

    def test_invalid_config_does_not_claim_monitoring_is_disabled(self) -> None:
        summary = self.server._monitoring_summary([], SimpleNamespace(validation_error="bad settings"))
        self.assertIsNone(summary["active_watch_count"])
        self.assertIsNone(summary["inactive_watch_count"])
        self.assertFalse(summary["all_watches_inactive"])

    @unittest.skipUnless(shutil.which("node"), "Node.js is needed for dashboard behavior checks")
    def test_inactive_watch_rendering(self) -> None:
        root = TRIAGE_ROOT.parents[3]
        result = subprocess.run(["node", str(root / "tests/dashboard_monitoring.cjs")],
                                cwd=root, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def _snapshot(self, issues: list[dict]) -> None:
        triage = self.workspace / "state" / "triage"
        triage.mkdir(parents=True, exist_ok=True)
        (triage / "last-run.json").write_text(json.dumps({"watch_issues": issues}))

    def test_transient_skip_is_visible_but_does_not_request_a_call(self) -> None:
        self._quest()
        self._snapshot([{"quest": "quest-one", "watch_id": "watch-abcd",
                         "type": "x_mentions", "status": "skip", "reason": "timeout"}])
        quest = self.server.build_dashboard()["quests"][0]
        self.assertTrue(quest["ratelimited"])
        self.assertEqual(self.server._quest_watch_issues(quest)[0]["title"],
                         "Temporary read interruption")
        with patch.object(self.server, "build_dashboard", return_value={
                "quests": [quest], "workspace": {}, "triage": {}, "live_run": {}}), \
                patch.object(self.server, "build_messages", return_value={
                    "needs_you": [], "other_actions": [], "queued_items": [],
                    "recent_activity": []}), \
                patch.object(self.server, "build_history", return_value={}), \
                patch.object(self.server, "build_reaction_emojis", return_value={}):
            self.assertEqual(self.server.build_control()["attention"], [])

    def test_explicit_misconfig_clears_on_next_successful_snapshot(self) -> None:
        self._quest()
        self._snapshot([{"quest": "quest-one", "watch_id": "watch-abcd",
                         "type": "x_mentions", "status": "misconfig",
                         "reason": "token revoked"}])
        quest = self.server.build_dashboard()["quests"][0]
        issue = self.server._quest_watch_issues(quest)[0]
        self.assertEqual(issue["severity"], "action")
        self.assertIn("sq x-auth status", issue["next"])
        detail = self.server.build_quest_detail("quest-one")
        self.assertEqual(detail["open_items"]["watch_issues"][0]["severity"], "action")
        with patch.object(self.server, "build_dashboard", return_value={
                "quests": [quest], "workspace": {}, "triage": {}, "live_run": {}}), \
                patch.object(self.server, "build_messages", return_value={
                    "needs_you": [], "other_actions": [], "queued_items": [],
                    "recent_activity": []}), \
                patch.object(self.server, "build_history", return_value={}), \
                patch.object(self.server, "build_reaction_emojis", return_value={}):
            attention = self.server.build_control()["attention"]
        self.assertEqual(attention[0]["priority"], "high")
        self._snapshot([])
        recovered = self.server.build_dashboard()["quests"][0]
        self.assertEqual(recovered["misconfigured_watches"], [])

    def test_repeated_checker_error_keeps_retry_language(self) -> None:
        self._quest()
        self._snapshot([{"quest": "quest-one", "watch_id": "watch-abcd",
                         "type": "x_mentions", "status": "misconfig", "error": True,
                         "reason": "6 consecutive checker errors"}])
        self.assertEqual(self.server.build_dashboard()["quests"][0]["misconfigured_watches"], [])
        issue = self.server._watch_issue("backoff", {
            "type": "slack_thread", "source": "checker", "count": 27,
            "last_error": "invalid_auth", "next_retry_ts": "9999999999",
        }, now=0)
        self.assertEqual(issue["severity"], "uncertain")
        self.assertIn("Automatic retry", issue["next"])

    def test_recovered_watcher_hold_is_not_a_current_quest_blocker(self) -> None:
        quest = self._quest()
        (quest / "watch.json").write_text(json.dumps({"watches": [{
            "watch_id": "watch-dm",
            "type": "slack_dm",
            "channel_id": "D0A0L38D18V",
            "last_checked_ts": "1790738206.609046",
        }]}))
        (quest / "timeline.ndjson").write_text(json.dumps({
            "ts": "2026-09-30T00:02:39Z",
            "event": "blocked",
            "channel_id": "D0A0L38D18V",
            "reason": "Holding watermark for retry rather than acknowledging an unobserved event.",
        }) + "\n")

        dashboard_quest = self.server.build_dashboard()["quests"][0]
        self.assertIsNone(dashboard_quest["last_blocked"])
        detail = self.server.build_quest_detail("quest-one")
        self.assertIsNotNone(detail)
        self.assertIsNone(detail["open_items"]["blocked"])

    def test_unrecovered_watcher_hold_remains_visible(self) -> None:
        quest = self._quest()
        (quest / "watch.json").write_text(json.dumps({"watches": [{
            "watch_id": "watch-dm",
            "type": "slack_dm",
            "channel_id": "D0A0L38D18V",
            "last_checked_ts": "1790720000.000000",
        }]}))
        (quest / "timeline.ndjson").write_text(json.dumps({
            "ts": "2026-09-30T00:02:39Z",
            "event": "blocked",
            "channel_id": "D0A0L38D18V",
            "reason": "Holding watermark for retry rather than acknowledging an unobserved event.",
        }) + "\n")

        dashboard_quest = self.server.build_dashboard()["quests"][0]
        self.assertEqual(
            dashboard_quest["last_blocked"]["reason"],
            "Holding watermark for retry rather than acknowledging an unobserved event.",
        )

    def test_advanced_watermark_does_not_clear_a_business_blocker(self) -> None:
        quest = self._quest()
        (quest / "watch.json").write_text(json.dumps({"watches": [{
            "watch_id": "watch-dm",
            "type": "slack_dm",
            "channel_id": "D0A0L38D18V",
            "last_checked_ts": "1790738206.609046",
        }]}))
        (quest / "timeline.ndjson").write_text(json.dumps({
            "ts": "2026-09-30T00:02:39Z",
            "event": "blocked",
            "channel_id": "D0A0L38D18V",
            "reason": "Waiting for the API owner to confirm the production key scope.",
        }) + "\n")

        dashboard_quest = self.server.build_dashboard()["quests"][0]
        self.assertEqual(
            dashboard_quest["last_blocked"]["reason"],
            "Waiting for the API owner to confirm the production key scope.",
        )

    def test_recovered_watcher_hold_does_not_hide_earlier_business_blocker(self) -> None:
        quest = self._quest()
        (quest / "watch.json").write_text(json.dumps({"watches": [{
            "watch_id": "watch-dm",
            "type": "slack_dm",
            "channel_id": "D0A0L38D18V",
            "last_checked_ts": "1790738206.609046",
        }]}))
        business_reason = "Waiting for the API owner to confirm the production key scope."
        events = [
            {"ts": "2026-09-30T00:01:00Z", "event": "blocked",
             "reason": business_reason},
            {"ts": "2026-09-30T00:02:39Z", "event": "blocked",
             "channel_id": "D0A0L38D18V",
             "reason": "Holding watermark for retry rather than acknowledging an unobserved event."},
        ]
        (quest / "timeline.ndjson").write_text(
            "".join(json.dumps(event) + "\n" for event in events))

        dashboard_quest = self.server.build_dashboard()["quests"][0]
        self.assertEqual(dashboard_quest["last_blocked"]["reason"], business_reason)
        detail = self.server.build_quest_detail("quest-one")
        self.assertIsNotNone(detail)
        self.assertEqual(detail["open_items"]["blocked"]["reason"], business_reason)
        self.assertEqual(self.server.build_open_items()["blocked"][0]["reason"],
                         business_reason)

    def test_jira_surface_auth_exit_is_explicit_misconfig(self) -> None:
        spec = importlib.util.spec_from_file_location(
            "sidequestor_jira_watch_status_test", TRIAGE_ROOT / "checkers" / "jira.py")
        jira = importlib.util.module_from_spec(spec)
        assert spec.loader is not None
        spec.loader.exec_module(jira)
        completed = SimpleNamespace(returncode=1, stdout="", stderr="ERROR: Jira HTTP 401")
        with patch.object(jira.subprocess, "run", return_value=completed):
            with self.assertRaises(jira.Misconfig):
                jira.jira_get("/rest/api/3/search")


if __name__ == "__main__":
    unittest.main()


class SchedulerDisplayTest(unittest.TestCase):
    def test_active_claim_is_not_a_stalled_hold(self):
        case = WatcherStatusDashboardTest()
        case.setUp()
        self.addCleanup(case.doCleanups)
        root = case.workspace / "state/triage"
        holds = root / "dispatch-holds"
        holds.mkdir(parents=True, exist_ok=True)
        for q in ["a", "b"]:
            (holds / (q+".json")).write_text(json.dumps(dict(target=q, run_id=q)))
        (root/"scheduler.json").write_text(json.dumps(dict(tick="2026",slots=8,
            active=[{"run_id":"a","target":"a"}],queue=[{"target":"c","since":1234}])))
        status = case.server.scheduler_status({"tick_started_utc":"2026"})
        self.assertEqual(status["slots"],8)
        self.assertEqual([h["target"] for h in status["holds"]], ["b"])
        self.assertIn("No hold reason", status["holds"][0]["reason"])
        self.assertNotIn("release_command", status["holds"][0])
        self.assertEqual(status["queue"][0]["target"],"c")
        self.assertNotIn("active",case.server.scheduler_status({"tick_started_utc":"2027"}))

    def test_recovery_guidance_and_guarded_release(self):
        import shlex
        case = WatcherStatusDashboardTest()
        case.setUp()
        self.addCleanup(case.doCleanups)
        dc = case.server.dispatch_coordinator
        root = case.workspace
        (root/"logs").mkdir(exist_ok=True)
        run = SimpleNamespace(manifest_dir=root/"state/triage", claim_id="run-20261222T100000Z-22-0")
        self.assertTrue(dc.hold(run, "quest-one"))
        path = dc.claim_file(run, "quest-one")
        data = json.loads(path.read_text())
        for reason in dc.HOLD_REASONS:
            path.write_text(json.dumps(dict(data, reason=reason)))
            hold, = case.server.scheduler_status({})["holds"]
            self.assertEqual((hold["reason"], hold["next"]), dc.HOLD_REASONS[reason])
            cmd = shlex.split(hold["release_command"])
            self.assertEqual(cmd[-4:], [str(root.resolve()), "quest-one", run.claim_id, "--reconciled"])
        with self.assertRaises(ValueError):
            dc.release(root, "quest-one", "wrong")
        subprocess.run(cmd, check=True)
        self.assertFalse(path.exists())
        self.assertFalse(case.server.scheduler_status({})["holds"])
        for malformed in ["{", "[]", json.dumps(dict(data,reason="unexpected")), json.dumps(dict(data,run_id=[]))]:
            path.write_text(malformed)
            hold, = case.server.scheduler_status({})["holds"]
            self.assertNotIn("release_command", hold)
            with self.assertRaises(ValueError):
                dc.release(root, "quest-one", run.claim_id)
