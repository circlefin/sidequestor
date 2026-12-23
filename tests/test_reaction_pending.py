from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock


PACKAGE_ROOT = Path(__file__).resolve().parents[1]
CHECKER = (PACKAGE_ROOT / "src" / "sidequestor" / "runtime" / "yaas-triage"
           / "checkers" / "reactions.py")


class ReactionPendingQueueTest(unittest.TestCase):
    def _run_checker(self, workspace: Path, pending: Path, results: str) -> None:
        adapter = workspace / "fake-reaction-search.py"
        adapter.write_text(
            "#!/usr/bin/env python3\n"
            "import json\n"
            "import os\n"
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
        self.assertEqual(result.returncode, 0, result.stderr)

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

    def test_slow_adapter_is_reported_as_transient_and_leaves_state_unchanged(self) -> None:
        spec = importlib.util.spec_from_file_location("reactions_checker_under_test", CHECKER)
        checker = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(checker)
        with tempfile.TemporaryDirectory(prefix="sidequestor-reactions-") as raw:
            workspace = Path(raw)
            state = workspace / "state"
            pending = state / "triage" / "pending_reactions.json"
            pending.parent.mkdir(parents=True)
            original_pending = json.dumps({"robot_face": ["1000.000002"]})
            pending.write_text(original_pending)
            replied = state / "claude_intensifies_replied.json"
            original_replied = json.dumps({"replied_timestamps": ["1000.000003"]})
            replied.write_text(original_replied)
            adapter = workspace / "slow-reaction-search.py"
            adapter.write_text(
                "#!/usr/bin/env python3\n"
                "import time\n"
                "time.sleep(60)\n"
                "print('{\"results\": \"\"}')\n"
            )
            adapter.chmod(0o755)
            before = {p.relative_to(state): p.read_bytes() for p in state.rglob("*") if p.is_file()}

            stderr, stdout = io.StringIO(), io.StringIO()
            with mock.patch.object(checker, "SEARCH_TIMEOUT_SECONDS", 0.5), mock.patch.object(
                sys, "argv",
                [str(CHECKER), str(adapter), "1970-01-01", str(workspace), str(pending)],
            ):
                with contextlib.redirect_stderr(stderr), contextlib.redirect_stdout(stdout):
                    code = checker.main()

            self.assertEqual(code, 4)
            self.assertIn("REACTIONS_TRANSIENT_ERROR", stderr.getvalue())
            self.assertNotIn("Traceback", stderr.getvalue())
            self.assertIn("REACTIONS_TRANSIENT_ERROR=1", stdout.getvalue())
            after = {p.relative_to(state): p.read_bytes() for p in state.rglob("*") if p.is_file()}
            self.assertEqual(after, before)
            self.assertEqual(pending.read_text(), original_pending)
            self.assertEqual(replied.read_text(), original_replied)


if __name__ == "__main__":
    unittest.main()
