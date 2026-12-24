"""Checker pacing with disposable workspaces and no provider traffic."""
from contextlib import ExitStack
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

TRIAGE = Path(__file__).resolve().parents[1] / "src/sidequestor/runtime/yaas-triage"
CHECKERS = TRIAGE / "checkers"
with patch.object(sys, "path", [str(TRIAGE), *sys.path]):
    from checkers import read_pacing as pacing


class ReadPacingTest(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.root = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        stack.enter_context(patch.dict(os.environ, SIDEQUESTOR_WORKSPACE=str(self.root)))
        for key in list(os.environ):
            if key.endswith("_READ_SPACING_MS"):
                del os.environ[key]

    def test_defaults_bounds_and_slack_inheritance(self):
        values = dict(SLACK=1300, GITHUB=1000, JIRA=250, NOTION=350, GMAIL=0, TELEGRAM=0, X=0)
        for name, default in values.items():
            for raw in ("", "-1", "3.1", "2001", "invalid"):
                self.assertEqual(pacing.spacing_ms(name, {pacing.setting(name): raw}), default)
            for ms in (0, 456, 2000):
                self.assertEqual(pacing.spacing_ms(name, {pacing.setting(name): str(ms)}), ms)
        env = dict(SIDEQUESTOR_SLACK_READ_SPACING_MS="610",
                   SIDEQUESTOR_SLACK_THREAD_READ_SPACING_MS="bad",
                   SIDEQUESTOR_SLACK_SEARCH_READ_SPACING_MS="0")
        self.assertEqual([pacing.spacing_ms(q, env) for q in pacing.SLACK_QUEUES], [610, 610, 0])

    def test_independent_queues_and_bounded_deferral(self):
        with patch.object(pacing.time, "monotonic", return_value=10) as clock, \
             patch.object(pacing.time, "sleep", side_effect=lambda n: setattr(clock, "return_value", clock.return_value + n)):
            for q in ("GITHUB", "JIRA", "GMAIL", "TELEGRAM", "X"):
                pacing.before_read(q, RuntimeError)
            self.assertEqual(clock.return_value, 10)
            self.assertEqual(sorted(p.name for p in (self.root / "state/triage").iterdir()),
                             ["github_read.slot", "jira_read.slot"])
            with self.assertRaisesRegex(RuntimeError, "local pacing"):
                pacing.before_read("GITHUB", RuntimeError, max_wait=0.5)
            pacing.before_read("JIRA", RuntimeError)
            self.assertEqual(clock.return_value, 10.25)
            pacing.before_read("GITHUB", RuntimeError)
            self.assertEqual(clock.return_value, 11)

    def test_issue_and_pr_share_one_slot_across_processes(self):
        # Timestamp the actual call boundary in each checker. A slow CLI
        # startup can mask an unpaced batch or obscure a valid admission.
        script = """
import os, runpy, subprocess, sys, time
log = os.path.join(os.environ["SIDEQUESTOR_WORKSPACE"], "calls")
def fake_gh(argv, **kwargs):
    started = time.monotonic()
    with open(log, "a") as output:
        print(argv[2], started, file=output)
    return subprocess.CompletedProcess(argv, 0, "[]", "")
subprocess.run = fake_gh
sys.argv = sys.argv[1:]
runpy.run_path(sys.argv[0], run_name="__main__")
"""
        env = dict(os.environ, SIDEQUESTOR_GITHUB_READ_SPACING_MS="150")
        with ExitStack() as stack:
            processes = [
                stack.enter_context(subprocess.Popen(
                    [sys.executable, "-c", script, str(CHECKERS / f"github_{kind}.py"), '{"repo":"test/example"}'],
                    stdout=subprocess.PIPE, env=env, text=True))
                for kind in ("issue", "pr", "issue", "pr")
            ]
            for proc in processes:
                self.assertEqual(json.loads(proc.communicate(timeout=10)[0])["outcome"], "clean")
        calls = (self.root / "calls").read_text().splitlines()
        kinds, timestamps = zip(*(line.split() for line in calls))
        self.assertCountEqual(kinds, ["issues", "prs"] * 2)
        slots = sorted(map(float, timestamps))
        for first, second in zip(slots, slots[1:]):
            self.assertGreaterEqual(second - first, 0.14)  # 10 ms scheduling tolerance

    def test_stalled_lock_owner_cannot_exhaust_reader(self):
        path = self.root / "state/triage/github_read.slot"
        path.parent.mkdir(parents=True)
        script = """
import fcntl, sys, time
with open(sys.argv[1], "a") as handle:
    fcntl.flock(handle, fcntl.LOCK_EX)
    print("locked", flush=True)
    time.sleep(3)
"""
        with subprocess.Popen([sys.executable, "-c", script, str(path)],
                              stdout=subprocess.PIPE, text=True) as owner:
            try:
                self.assertEqual(owner.stdout.readline().strip(), "locked")
                start = time.monotonic()
                with self.assertRaisesRegex(RuntimeError, "deferred"):
                    pacing.before_read("GITHUB", RuntimeError, max_wait=0.05)
                self.assertLess(time.monotonic() - start, 1.0)
                self.assertEqual(path.read_text(), "")
                pacing.before_read("JIRA", RuntimeError)
            finally:
                owner.terminate()
        pacing.before_read("GITHUB", RuntimeError)
        self.assertTrue(path.read_text())

    def test_oversleep_does_not_admit_a_late_request(self):
        with patch.object(pacing.time, "monotonic", return_value=10) as clock, \
             patch.object(pacing.time, "sleep", side_effect=lambda _: setattr(clock, "return_value", 16)):
            pacing.before_read("GITHUB", RuntimeError)
            with self.assertRaisesRegex(RuntimeError, "deferred"):
                pacing.before_read("GITHUB", RuntimeError)
            self.assertEqual(float((self.root / "state/triage/github_read.slot").read_text()), 11)

    def test_unwritable_queue_defers_github_and_jira_without_advancing(self):
        (self.root / "state").touch()
        env = dict(os.environ, GH_BIN="/usr/bin/false", JIRA_CALL="/usr/bin/false")
        for checker in ("github_issue", "github_pr", "jira"):
            with self.subTest(checker=checker):
                entry = {"repo": "test/example", "jql": "project=TEST", "last_checked_ts": 1000000}
                row = json.loads(subprocess.check_output(
                    [sys.executable, str(CHECKERS / f"{checker}.py"), json.dumps(entry)], env=env, text=True))
                self.assertEqual(row["outcome"], "ratelimited")
                self.assertIn("pacing unavailable", row["reason"])
                self.assertNotIn("advance_to", row)

    def test_bridge_calls_take_their_own_slots(self):
        script = """
from unittest.mock import patch
import jira, telegram, x
with patch("subprocess.run") as call:
    call.return_value.returncode = 0
    call.return_value.stdout = '{"messages":[]}'
    call.return_value.stderr = ""
    jira.jira_get("/test")
    telegram._call({})
    x._call("/test", {}, "test")
    assert call.call_count == 3
"""
        env = dict(os.environ, SIDEQUESTOR_X_READ_SPACING_MS="80",
                   SIDEQUESTOR_TELEGRAM_READ_SPACING_MS="100")
        subprocess.run([sys.executable, "-c", script], cwd=CHECKERS, env=env, check=True)
        self.assertEqual({p.name for p in (self.root / "state/triage").iterdir()},
                         {"telegram_read.slot", "x_read.slot", "jira_read.slot"})

    def test_email_metadata_cannot_advance_after_pacing_failure(self):
        # Simulate a slot becoming unwritable after a successful Gmail list.
        fake = self.root / "gws"
        fake.write_text("""#!/bin/sh
mv "$SIDEQUESTOR_WORKSPACE/state/triage" "$SIDEQUESTOR_WORKSPACE/old"
touch "$SIDEQUESTOR_WORKSPACE/state/triage"
echo '{"messages":[{"id":"m"}]}'
""")
        fake.chmod(0o700)
        env = dict(os.environ, GWS_BIN=str(fake), SIDEQUESTOR_GMAIL_READ_SPACING_MS="20")
        row = json.loads(subprocess.check_output(
            [sys.executable, str(CHECKERS / "email.py"), '{"query":"test","last_checked_ts":1000000}'],
            env=env, text=True))
        self.assertEqual(row["outcome"], "ratelimited")
        self.assertIn("pacing unavailable", row["reason"])
        self.assertNotIn("advance_to", row)
