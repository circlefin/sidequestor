import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1] / "src/sidequestor/runtime/yaas-triage"
with patch.object(sys, "path", [str(ROOT), *sys.path]):
    from surfaces import polling_metrics as metrics


class MetricsTests(unittest.TestCase):
    def test_diagnostics_only_allow_known_causes(self):
        for line, expected in [('Slack adapter timed out', 'timeout'), ('HTTP 429', 'throttle'),
                               ('HTTP 503', 'server'), ('rate_limited', 'throttle'),
                               ('xoxp-sensitive', 'transient')]:
            self.assertEqual(metrics.reaction_reason(4, 'REACTIONS_TRANSIENT_ERROR: ' + line), expected)

    def test_page_counts_and_malformed_data(self):
        with tempfile.TemporaryDirectory() as root:
            env = {}
            meter = metrics.Sweep(env, Path(root))
            with patch.dict(os.environ, env):
                meter.file.write(b'junk\n')
                metrics.record('slack_read_channel', 'ok', True, 50, 3, 42)
                metrics.record('slack_read_thread', 'throttle', False, 15, 1, 10)
            event = meter.finish([{'type':'slack_thread','status':'skip'},
                                  {'type':'slack_channel','status':'ok','complete':True}])
            self.assertNotIn('SQ_READ_METRICS', env)
            self.assertEqual(event['methods']['slack_read_channel']['continuations'], 1)
            self.assertEqual(event['methods']['slack_read_thread']['throttle'], 1)
            self.assertTrue(event['metrics_incomplete'])
            self.assertEqual(event['verified'], 1)
            self.assertFalse(list(Path(root).iterdir()))

    def test_unavailable_metrics_do_not_block_checks(self):
        env = {}
        meter = metrics.Sweep(env, Path('/dev/null/unavailable'))
        self.assertNotIn('SQ_READ_METRICS', env)
        self.assertEqual(meter.finish([])['verified'], 0)

    def test_cleanup_on_exception(self):
        from types import SimpleNamespace
        with tempfile.TemporaryDirectory() as root:
            events = []
            t = SimpleNamespace(env={}, manifest_dir=Path(root), event=events.append, results=[])
            with metrics.measure(t):
                self.assertNotIn("SQ_READ_METRICS", t.env)
            self.assertFalse(events)
            t.env["SIDEQUESTOR_POLL_METRICS"] = "1"
            with self.assertRaises(RuntimeError), metrics.measure(t):
                self.assertTrue(Path(t.env['SQ_READ_METRICS']).exists())
                raise RuntimeError()
            self.assertNotIn('SQ_READ_METRICS', t.env)
            self.assertFalse(list(Path(root).iterdir()))
