from __future__ import annotations

import importlib.util
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock


PACKAGE_ROOT = Path(__file__).resolve().parents[1]
CHECKER = (PACKAGE_ROOT / "src" / "sidequestor" / "runtime" / "yaas-triage"
           / "checkers" / "reactions.py")


class ReactionPendingQueueTest(unittest.TestCase):
    def test_terminal_receipt_prunes_pending_even_without_worker_state_write(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            workspace = Path(raw)
            pending = workspace / 'state/triage/pending_reactions.json'
            pending.parent.mkdir(parents=True)
            pending.write_text(json.dumps({'robot_face': ['1000.000001']}))
            (pending.parent / 'reaction-lifecycle.json').write_text(json.dumps({'items': {
                'robot_face:1000.000001': {'final': True, 'confirmed': False}}}))
            self._run_checker(workspace, pending, '### Result 1 of 1\nMessage_ts: 1000.000001\n')
            remaining = json.loads(pending.read_text()) if pending.exists() else {}
            self.assertNotIn('robot_face', remaining)

    def test_expand_trigger_is_discovered_and_receipt_prevents_redispatch(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            pending = root / "state/triage/pending_reactions.json"
            results = "### Result 1 of 1\nMessage_ts: 1000.000001\nChannel_id: C123\n"
            self._run_checker(root, pending, "")  # First scan establishes a safe baseline.
            self._run_checker(root, pending, results)
            self.assertIn("1000.000001", json.loads(pending.read_text())["magic_wand"])
            (pending.parent / "reaction-lifecycle.json").write_text(json.dumps({"items": {
                "magic_wand:1000.000001": {"final": True, "confirmed": False}}}))
            self._run_checker(root, pending, results)
            remaining = json.loads(pending.read_text()) if pending.exists() else {}
            self.assertNotIn("magic_wand", remaining)

    def test_enabling_expand_does_not_replay_existing_wand_reactions(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            pending = root / "state/triage/pending_reactions.json"
            existing = "### Result 1 of 1\nMessage_ts: 1000.000001\nChannel_id: C123\n"
            self._run_checker(root, pending, existing)
            self.assertNotIn("magic_wand", json.loads(pending.read_text()))
            self._run_checker(root, pending, existing)
            self.assertNotIn("magic_wand", json.loads(pending.read_text()))
            new = existing + "### Result 2 of 2\nMessage_ts: 1000.000002\nChannel_id: C123\n"
            self._run_checker(root, pending, new)
            self.assertEqual(json.loads(pending.read_text())["magic_wand"], ["1000.000002"])

    def test_invalid_expand_baseline_is_local_error_not_auth_failure(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            pending = root / "state/triage/pending_reactions.json"
            pending.parent.mkdir(parents=True)
            (pending.parent / "reaction-expand-baseline.json").write_text("not json")
            self._run_checker(root, pending, "", expected_exit=2)

    def test_initial_expand_baseline_holds_older_pending_items(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            pending = root / "state/triage/pending_reactions.json"
            pending.parent.mkdir(parents=True)
            pending.write_text(json.dumps({"magic_wand": ["1000.000003"]}))
            self._run_checker(root, pending, "")
            remaining = json.loads(pending.read_text()) if pending.exists() else {}
            self.assertNotIn("magic_wand", remaining)
            baseline = json.loads((pending.parent / "reaction-expand-baseline.json").read_text())
            self.assertIn("1000.000003", baseline["seen_timestamps"])

    def test_pending_reaction_retains_source_link_for_inbox_receipt(self) -> None:
        with tempfile.TemporaryDirectory(prefix="sidequestor-reaction-source-") as raw:
            root = Path(raw)
            pending = root / "state/triage/pending_reactions.json"
            results = "### Result 1 of 1\nMessage_ts: 1000.000001\nPermalink: https://team.slack.com/archives/C123/p1000000001\n"
            self._run_checker(root, pending, results)
            source = json.loads((root / "state/reaction-sources.json").read_text())["robot_face:1000.000001"]
            self.assertEqual(source["channel_id"], "C123")
            self.assertEqual(source["permalink"], "https://team.slack.com/archives/C123/p1000000001")

    def _run_checker(self, workspace: Path, pending: Path, results: str, expected_exit=0) -> None:
        adapter = workspace / "fake-reaction-search.py"
        adapter.write_text(
            "#!/usr/bin/env python3\n"
            "import json\n"
            "import os\n"
            "assert os.environ.get('SQ_REACTION_SEARCH') == '1'\n"
            "print(json.dumps({'results': os.environ['FAKE_RESULTS'], 'pagination_info': ''}))\n"
        )
        adapter.chmod(0o755)
        result = subprocess.run(
            [sys.executable, str(CHECKER), str(adapter), "1970-01-01",
             str(workspace), str(pending)],
            text=True,
            capture_output=True,
            env={**os.environ, "FAKE_RESULTS": results},
        )
        self.assertEqual(result.returncode, expected_exit, result.stderr)

    def test_blocked_pending_survives_a_clean_sweep(self) -> None:
        with tempfile.TemporaryDirectory(prefix="sidequestor-reactions-") as raw:
            workspace = Path(raw)
            pending = workspace / "state" / "triage" / "pending_reactions.json"
            pending.parent.mkdir(parents=True)
            pending.write_text(json.dumps({"robot_face": ["1000.000002"]}))

            self._run_checker(workspace, pending, "")

            self.assertEqual(
                json.loads(pending.read_text()),
                {"robot_face": ["1000.000002"]},
            )

    def test_pending_queue_is_merged_and_completed_entries_are_pruned(self) -> None:
        with tempfile.TemporaryDirectory(prefix="sidequestor-reactions-") as raw:
            workspace = Path(raw)
            state = workspace / "state"
            pending = state / "triage" / "pending_reactions.json"
            pending.parent.mkdir(parents=True)
            pending.write_text(json.dumps({
                "robot_face": ["1000.000002", "1000.000004"],
            }))
            (state / "claude_intensifies_replied.json").write_text(json.dumps({
                "replied_timestamps": ["1000.000002"],
            }))
            results = "### Result 1 of 1\nMessage_ts: 1000.000001\n"

            self._run_checker(workspace, pending, results)

            queued = json.loads(pending.read_text())
            self.assertEqual(
                queued["robot_face"],
                ["1000.000001", "1000.000004"],
            )

    def test_malformed_pending_file_does_not_block_new_discovery(self) -> None:
        with tempfile.TemporaryDirectory(prefix="sidequestor-reactions-") as raw:
            workspace = Path(raw)
            pending = workspace / "state" / "triage" / "pending_reactions.json"
            pending.parent.mkdir(parents=True)
            pending.write_text("not json")
            results = "### Result 1 of 1\nMessage_ts: 1000.000001\n"

            self._run_checker(workspace, pending, results)

            self.assertEqual(
                json.loads(pending.read_text())["robot_face"],
                ["1000.000001"],
            )

    def test_adapter_timeout_is_transient_and_leaves_state_untouched(self) -> None:
        spec = importlib.util.spec_from_file_location("reactions_checker", CHECKER)
        checker = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(checker)
        with tempfile.TemporaryDirectory(prefix="sidequestor-reactions-") as raw:
            workspace = Path(raw)
            state = workspace / "state"
            pending = state / "triage" / "pending_reactions.json"
            pending.parent.mkdir(parents=True)
            pending.write_text(json.dumps({"robot_face": ["1000.000002"]}))
            sources = state / "reaction-sources.json"
            sources.write_text(json.dumps({"robot_face:1000.000002": {"message_ts": "1000.000002"}}))
            before = {path: path.read_text() for path in (pending, sources)}

            stdout, stderr = io.StringIO(), io.StringIO()
            argv = ["reactions.py", "mcp-call", "1970-01-01", str(workspace), str(pending)]
            timeout = subprocess.TimeoutExpired("mcp-call", 30)
            with mock.patch.object(sys, "argv", argv), \
                    mock.patch.object(checker.subprocess, "run", side_effect=timeout), \
                    redirect_stdout(stdout), redirect_stderr(stderr):
                code = checker.main()

            self.assertEqual(code, 4)
            self.assertIn("REACTIONS_TRANSIENT_ERROR=1", stdout.getvalue())
            self.assertIn("REACTIONS_TRANSIENT_ERROR: Slack adapter timed out", stderr.getvalue())
            self.assertEqual({path: path.read_text() for path in before}, before)


class PartialSweepTest(unittest.TestCase):
    names = ["robot_face", "writing_hand", "floppy_disk", "incoming_envelope", "magic_wand"]
    ts = "1000.000001"

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.state = self.root / "state"
        self.tri = self.state / "triage"
        self.tri.mkdir(parents=True)
        self.pending = self.tri / "pending_reactions.json"
        self.sources = self.state / "reaction-sources.json"
        self.baseline = self.tri / "reaction-expand-baseline.json"
        self.baseline.write_text(json.dumps({"emoji": "magic_wand", "seen_timestamps": []}))
        self.watermark = self.tri / "reaction-watermark.json"
        self.initial = '{"initialized_at":"1970-01-01T00:16:39Z"}'
        self.watermark.write_text(self.initial)
        spec = importlib.util.spec_from_file_location("partial_checker", CHECKER)
        self.checker = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.checker)
        self.calls = []

    def queue(self):
        return json.loads(self.pending.read_text()) if self.pending.exists() else {}

    def run_sweep(self, fail=None, hits=None, paginate=None, code=0):
        self.calls.clear()
        def adapter(cmd, **kwargs):
            args = json.loads(cmd[-1])
            name = args["query"].split(":")[2]
            cursor = args.get("cursor")
            self.calls.append((name, cursor))
            if fail == (name, cursor):
                return subprocess.CompletedProcess(cmd, 4, "", "HTTP 429")
            matches = [self.ts] if hits is None else hits.get(name, [])
            if callable(matches):
                matches = matches(cursor)
            data = {"results": "".join(f"### Result 1 of 1\nMessage_ts: {ts}\nChannel_id: C123\n"
                                       for ts in matches),
                    "pagination_info": "cursor `next`" if name == paginate and not cursor else ""}
            return subprocess.CompletedProcess(cmd, 0, json.dumps(data), "")
        argv = ["checker", "fake", "1970-01-01", str(self.root), str(self.pending)]
        with mock.patch.object(sys, "argv", argv), mock.patch.dict(os.environ, {}, clear=True), \
                mock.patch.object(self.checker.subprocess, "run", side_effect=adapter), \
                redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            self.assertEqual(self.checker.main(), code)
        self.assertEqual(self.watermark.read_text(), self.initial)

    def test_every_failure_position_and_duplicate_pages(self):
        for i, name in enumerate(self.names):
            with self.subTest(failed=name):
                self.pending.unlink(missing_ok=True)
                self.run_sweep(fail=(name, None), code=4)
                self.assertEqual(self.queue(), {e: [self.ts] for e in self.names[:i]})
                self.run_sweep(paginate=name)
                if i:
                    self.assertEqual(self.calls[0], (name, None))
                self.assertEqual(self.queue(), {e: [self.ts] for e in self.names})
                self.assertEqual(len(json.loads(self.sources.read_text())), 5)

    def test_retry_after_ack_does_not_requeue_and_preserves_unvisited(self):
        self.pending.write_text(json.dumps({"magic_wand": ["1000.000002", "1000.000003"]}))
        receipts = {"magic_wand:1000.000003": {"review_pending": True}}
        path = self.tri / "reaction-lifecycle.json"
        path.write_text(json.dumps({"items": receipts}))
        self.run_sweep(fail=("incoming_envelope", None), code=4)
        self.assertEqual(self.queue()["magic_wand"], ["1000.000002"])
        for name in self.names[:3]:
            receipts[f"{name}:{self.ts}"] = {"final": True}
        path.write_text(json.dumps({"items": receipts}))
        self.run_sweep()
        self.assertEqual(self.queue(), {"incoming_envelope": [self.ts],
                                       "magic_wand": [self.ts, "1000.000002"]})

    def test_interrupted_page_and_old_messages(self):
        hits = {"writing_hand": ["998.000001", self.ts, self.ts]}
        self.run_sweep(("writing_hand", "next"), hits, "writing_hand", 4)
        self.assertEqual(self.queue(), {"writing_hand": [self.ts]})
        self.run_sweep(hits=hits, paginate="writing_hand")
        self.assertEqual(self.calls[0], ("writing_hand", None))
        self.assertEqual(self.queue(), {"writing_hand": [self.ts]})

    def test_empty_intermediate_page_does_not_hide_later_hit(self):
        hits = {"writing_hand": lambda cursor: [self.ts] if cursor else []}
        self.run_sweep(hits=hits, paginate="writing_hand")
        self.assertEqual(self.queue(), {"writing_hand": [self.ts]})

    def test_partial_expand_never_establishes_baseline(self):
        self.baseline.unlink()
        self.run_sweep(("magic_wand", "next"), paginate="magic_wand", code=4)
        self.assertFalse(self.baseline.exists())
        self.assertNotIn("magic_wand", self.queue())
        self.run_sweep()
        self.assertNotIn("magic_wand", self.queue())
        self.assertEqual(json.loads(self.baseline.read_text())["seen_timestamps"], [self.ts])

    def test_interruption_between_source_and_queue_publication(self):
        real = self.checker.write_json
        def crash(path, data):
            if Path(path) == self.pending and len(data) == 2:
                raise OSError("interrupted before replace")
            real(path, data)
        with mock.patch.object(self.checker, "write_json", crash):
            self.run_sweep(code=2)
        self.assertEqual(self.queue(), {"robot_face": [self.ts]})
        self.assertEqual(json.loads(self.sources.read_text())[f"robot_face:{self.ts}"]["channel_id"], "C123")
        self.run_sweep()
        self.assertEqual(self.queue(), {e: [self.ts] for e in self.names})

    def test_corrupt_processed_history_never_replays_old_commands(self):
        for data in ("not json", "[]", '{"replied_timestamps":"invalid"}'):
            with self.subTest(data=data):
                (self.state / "writing_hand_replied.json").write_text(data)
                self.run_sweep(code=2)
                self.assertFalse(self.calls)
                self.assertFalse(self.pending.exists())

    def test_held_expand_survives_interruption_without_becoming_a_command(self):
        self.baseline.unlink()
        self.pending.write_text(json.dumps({"magic_wand": [self.ts]}))
        self.run_sweep(("incoming_envelope", None), hits={}, code=4)
        self.assertFalse(self.pending.exists())
        self.run_sweep(hits={})
        self.run_sweep(hits={"magic_wand": [self.ts, "1001.000001"]})
        self.assertEqual(self.queue(), {"magic_wand": ["1001.000001"]})

    def test_repeated_failure_gives_later_roles_a_turn(self):
        for _ in range(3):
            self.run_sweep(("writing_hand", None), code=4)
        self.assertEqual(self.queue(), {name: [self.ts] for name in self.names if name != "writing_hand"})

    def test_pending_source_can_be_repaired_without_duplicate(self):
        self.pending.write_text(json.dumps({"robot_face": [self.ts]}))
        self.sources.write_text(json.dumps({f"robot_face:{self.ts}": None}))
        self.run_sweep(hits={"robot_face": [self.ts]})
        self.assertEqual(self.queue(), {"robot_face": [self.ts]})
        self.assertEqual(json.loads(self.sources.read_text())[f"robot_face:{self.ts}"]["channel_id"], "C123")


if __name__ == "__main__":
    unittest.main()
