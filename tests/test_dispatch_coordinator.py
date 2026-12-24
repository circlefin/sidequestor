import json
from pathlib import Path
import sys
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1] / "src/sidequestor/runtime/yaas-triage"
with patch.object(sys, "path", [str(ROOT), *sys.path]):
    import dispatch_coordinator as dc
    import tick


class CoordinatorTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = root = Path(tmp.name)
        self.t = SimpleNamespace(repo_root=root, quests_dir=root, manifest_dir=root,
                                 env={"SIDEQUESTOR_BUSY_POLL":"1"}, slack_checkers_enabled=True,
                                 reactions_dirty=False, dirty_quests=["slow"], dirty_watches=[],
                                 _read_json=tick.Tick._read_json, log=lambda _: None)
        dc.prepare(self.t, ["slow", "fast"])
        self.entry = dict(watch_id="w", channel_id="C1", type="slack_channel", last_checked_ts="100")
        self.t.checked_entries["fast"] = {"w": self.entry}

    def test_replaced_retired_or_advanced(self):
        path = self.root / "fast" / "watch.json"
        path.parent.mkdir()
        for entries in [[], [dict(self.entry, channel_id="C2")], [dict(self.entry, last_checked_ts="200")]]:
            original = json.dumps({"watches": entries})
            path.write_text(original)
            self.assertFalse(tick.advance_watches(self.t, "fast", [{"watch_id":"w", "advance_to":"110"}]))
            self.assertEqual(path.read_text(), original)

    def configure_pool(self, quests="abcd"):
        t = self.t
        t.env.update(SIDEQUESTOR_WORKER_MAX_PARALLEL="2")
        t.max_parallel = 1
        t.pending_reactions = self.root / "pending_reactions.json"
        t.approvals_file = self.root / "pending.json"
        t.run_log = self.root / "log"
        t.triage_state = self.root / "state.json"
        t.agent = "claude"
        t.helper = lambda *args: args[-1]
        t.py = lambda *args: args
        t.run = lambda args: SimpleNamespace(returncode=int(args[0]=="plan.py"),
              stdout='{"dispatches_6h":0,"spend_1h":0,"spend_24h":0}')
        t.event = t.slog = lambda _: None
        t._bump_state = lambda **kwargs: None
        t.dispatched = 0
        t.worker_timeout = t.tick_budget = 60
        t.max_fanout = t.min_slice = 2
        t.max_fanout = 5
        for q in quests:
            folder = self.root / q
            folder.mkdir()
            entry = dict(self.entry, channel_id="C"+q)
            t.checked_entries[q] = {"w":entry}
            (folder / "meta.json").write_text('{"allow_send":false}')
            (folder / "watch.json").write_text(json.dumps({"watches":[entry]}))
            t.dirty_watches.append(dict(quest_id=q, watch_id="w", type="slack_channel"))
        return t

    def test_conflicts_and_caps(self):
        t = self.configure_pool()
        self.assertTrue(dc.resources(t, "a").isdisjoint(dc.resources(t, "b")))
        self.assertTrue(dc.resources(t,"a").isdisjoint(dc.resources(t,"reactions")))
        (self.root/"b/watch.json").write_text((self.root/"a/watch.json").read_text())
        (self.root/"a/meta.json").write_text('{"allow_send":true}')
        self.assertTrue(dc.resources(t,"a").isdisjoint(dc.resources(t,"b")))
        self.assertEqual(dc.reservation(t, [], 2), 20)
        for key in ("YAAS_MAX_SPEND_1H", "YAAS_MAX_SPEND_24H", "YAAS_MAX_DISPATCH_6H"):
            with patch.dict(t.env, {key:"1"}):
                self.assertEqual(dc.reservation(t,[SimpleNamespace(reserved=1)],2),0)

    def stream(self, t, targets, dispatch, check=None, commit=None, poll=None):
        def dirty(owner, name):
            return [dict(qid=name, status="dirty", type="slack_channel", watch_id="w")]
        def ack(run, name, dirty):
            self.assertIs(threading.current_thread(), threading.main_thread())
            run.settled = True
        for obj, name, fn in [
            (tick, "check_quest", check or dirty),
            (tick, "check_reactions", poll or (lambda owner: None)),
            (tick, "commit_reactions", lambda owner: None),
            (tick, "retire_quest", lambda *args: None),
            (tick, "budget_exceeded", lambda *args: False),
            (tick, "slack_health_ok", lambda owner: True),
            (tick, "worker_preflight", lambda *args: None),
            (tick, "resolve_dispatch_worker", lambda *args: SimpleNamespace(agent="claude")),
            (tick, "dispatch_one", dispatch),
            (tick, "commit_quest", commit or ack),
            (tick.system_health, "dispatch_result", lambda *args: None)]:
            replacement = patch.object(obj, name, fn)
            replacement.start()
            self.addCleanup(replacement.stop)
        return tick.stream_phase(t, targets)

    def test_stream_and_refill_before_slow_worker_finishes(self):
        t = self.configure_pool()
        first, third = threading.Event(), threading.Event()
        started = []
        def check(owner, name):
            if name == "b":
                self.assertTrue(first.wait(3), "dispatch waited for all checks")
            return [dict(qid=name, status="dirty", type="slack_channel", watch_id="w")]
        def dispatch(run, name, timeout, dirty, worker):
            self.assertTrue(dc.claim_file(run, name).exists())
            started.append((name, run.claim_id))
            if name == "a":
                first.set()
                self.assertTrue(third.wait(3), "free slot did not refill")
            if name == "c":
                self.assertFalse(dc.held(t,"b"))
                third.set()
            run.dispatch_exit = 0
        self.stream(t, ["a","b","c"], dispatch, check)
        self.assertEqual([q for q,_ in started], ["a","b","c"])
        self.assertEqual(len(set(ref for _,ref in started)), 3)

    def test_conflicts_serialize_and_other_quests_bypass(self):
        t = self.configure_pool()
        for q in "ab":
            entry = dict(t.checked_entries[q]["w"], type="approval", approval_id="shared")
            t.checked_entries[q]["w"] = entry
            (self.root/q/"watch.json").write_text(json.dumps({"watches":[entry]}))
        done = threading.Event()
        order = []
        def dispatch(run, name, timeout, dirty, worker):
            order.append(name)
            if name == "a":
                self.assertTrue(done.wait(3))
            if name == "c":
                done.set()
            run.dispatch_exit = 0
        self.stream(t, list("abc"), dispatch)
        self.assertEqual(order, ["a","c","b"])

    def test_crash_blocks_retry(self):
        t = self.configure_pool()
        attempts = []
        def fail(*args, **kwargs):
            attempts.append(1)
            raise RuntimeError("uncertain")
        self.stream(t, ["a"], fail)
        self.assertEqual(t.stream_exit, 8)
        self.assertTrue(dc.held(t, "a"))
        self.assertEqual(json.loads(dc.claim_file(t,"a").read_text())["reason"], "supervision")
        self.stream(t, ["a"], fail)
        self.assertEqual(len(attempts), 1)

    def test_submit_failure_releases_claim(self):
        from concurrent.futures import ThreadPoolExecutor
        t = self.configure_pool()
        events, ran = [], []
        t.event = events.append
        original = ThreadPoolExecutor.submit
        def submit(pool, fn, *args, **kwargs):
            if fn is tick._dispatch_when_registered:
                raise RuntimeError("cannot schedule new futures after shutdown")
            return original(pool, fn, *args, **kwargs)
        with patch.object(ThreadPoolExecutor, "submit", submit):
            self.stream(t, ["a"], lambda *args, **kwargs: ran.append("a"))
        self.assertEqual(t.stream_exit, 8)
        self.assertFalse(dc.claim_file(t, "a").exists())
        self.assertEqual((ran, t.dispatched, t.stream_count), ([], 0, 0))
        self.assertNotIn("gate_dispatch", [e["event"] for e in events])

    def test_queued_submission_failure_cannot_run_before_retry(self):
        from concurrent.futures import ThreadPoolExecutor
        t = self.configure_pool("ab")
        events, ran, committed = [], [], []
        t.event = events.append
        started, release = threading.Event(), threading.Event()
        original = ThreadPoolExecutor._adjust_thread_count
        def adjust(pool):
            # CPython puts the work item on the queue before calling this.
            # The dispatch pool has two quest slots plus one reaction slot.
            if pool._max_workers == dc.slots(t) + 1 and pool._threads:
                if not started.wait(3):
                    raise AssertionError("first worker never started")
                release.set()
                raise RuntimeError("cannot start second thread")
            return original(pool)
        def dispatch(run, name, *args, **kwargs):
            ran.append(name)
            if name == "a":
                started.set()
                self.assertTrue(release.wait(3))
            run.dispatch_exit = 0
        def commit(run, name, dirty):
            committed.append(name)
            run.settled = True
        with patch.object(ThreadPoolExecutor, "_adjust_thread_count", adjust):
            self.stream(t, ["a", "b"], dispatch, commit=commit)
        self.assertTrue(release.is_set())
        self.assertEqual(t.stream_exit, 8)
        self.assertEqual((ran, committed), (["a"], ["a"]))
        self.assertEqual((t.dispatched, t.stream_count), (1, 1))
        self.assertEqual([e["targets"] for e in events if e["event"] == "gate_dispatch"], [["a"]])
        self.assertFalse(dc.claim_file(t, "b").exists())
        self.stream(t, ["b"], dispatch, commit=commit)
        self.assertEqual((ran, committed), (["a", "b"], ["a", "b"]))

    def test_pruned_reactions_unknown_without_usable_manifest(self):
        t = self.configure_pool("")
        events = []
        t.event = events.append
        t.dispatch_exit, t.dispatch_run_id = 0, "r1"
        for data in (None, "{", "[]", '{"items":[]}', '{"items":[null]}'):
            with self.subTest(data=data):
                events.clear()
                manifest = t.manifest_dir / "dispatch-r1.json"
                if data is None:
                    manifest.unlink(missing_ok=True)
                else:
                    manifest.write_text(data)
                tick.commit_reactions(t)
                self.assertEqual(events, [{"event": "gate_reactions_unknown", "run_id": "r1"}])

    def test_missing_manifest_preserves_pending_reactions(self):
        t = self.configure_pool("")
        events = []
        t.event = events.append
        t.dispatch_exit, t.dispatch_run_id = 0, "r1"
        pending = '{"robot_face":["1.2"]}'
        t.pending_reactions.write_text(pending)
        tick.commit_reactions(t)
        self.assertEqual(events, [{"event": "gate_reactions_unknown", "run_id": "r1"}])
        self.assertEqual(t.pending_reactions.read_text(), pending)

    def test_reactions_success_after_lifecycle_prunes_pending(self):
        t = self.configure_pool("")
        events = []
        t.event = events.append
        t.dispatch_exit, t.dispatch_run_id = 0, "r1"
        manifest = self.root / "dispatch-r1.json"
        manifest.write_text(json.dumps({"items": [
            {"item_id": "robot_face:1.2", "status": "handled", "acked_utc": "now"}]}))
        tick.commit_reactions(t)
        self.assertIn({"event": "gate_dispatch_success", "targets": ["reactions"]}, events)
        events.clear()
        manifest.write_text(json.dumps({"items": [
            {"item_id": "robot_face:1.2", "status": "blocked", "acked_utc": "now"}]}))
        tick.commit_reactions(t)
        self.assertEqual([e["event"] for e in events], ["gate_reactions_partial"])

    def test_annotation_failure_preserves_original_hold(self):
        t = self.configure_pool()
        t.hold_reason = "timeout"
        self.assertEqual(dc.isolate(t, 0).hold_reason, "commit_error")
        events = []
        t.event = events.append
        write = tick._write_json_atomic
        def fail_reason(path, doc):
            if path.parent.name == "dispatch-holds":
                raise OSError("disk full")
            return write(path, doc)
        def crash(*args, **kwargs):
            raise RuntimeError("worker stopped")
        with patch.object(tick, "_write_json_atomic", fail_reason):
            self.stream(t, ["a"], crash)
        self.assertNotIn("reason", json.loads(dc.claim_file(t, "a").read_text()))
        self.assertIn("gate_dispatch_review", [e["event"] for e in events])

    def test_missing_ack_timeout_and_explicit_block_are_distinct(self):
        t = self.configure_pool()
        def helper(args):
            output = '{"acked":[]}' if args[0] == "commit.py" else ""
            return SimpleNamespace(returncode=0, stdout=output)
        t.run = helper
        with patch.object(tick, "_record_progress"):
            for exit_code, reason in [(0, "ack_missing"), (124, "timeout"), (1, "worker_error")]:
                run = dc.isolate(t, 0)
                run.dispatch_run_id = run.claim_id
                run.dispatch_exit = exit_code
                tick.commit_quest(run, "a", t.dirty_watches)
                self.assertFalse(run.settled)
                self.assertEqual(run.hold_reason, reason)
            run.dispatch_exit = 0
            manifest = self.root / f"dispatch-{run.claim_id}.json"
            manifest.write_text(json.dumps({"items":[dict(item_id="w",status="blocked",acked_utc="now")]}))
            tick.commit_quest(run, "a", t.dirty_watches)
            self.assertTrue(run.settled)

    def test_commit_failure_keeps_claim_and_reader_metrics(self):
        t = self.configure_pool()
        t.env["SQ_READ_METRICS"] = "reader-file"
        attempts = []
        commits = []

        def dispatch(run, name, timeout, dirty, worker):
            attempts.append((name, "SQ_READ_METRICS" in run.env))
            run.dispatch_exit = 0

        def fail_commit(run, name, dirty):
            commits.append(name)
            raise OSError("ledger unavailable")

        self.stream(t, ["a"], dispatch, commit=fail_commit)
        self.assertEqual(commits, ["a"])
        self.assertEqual(json.loads(dc.claim_file(t,"a").read_text())["reason"], "commit_error")
        self.assertEqual(t.stream_exit, 8)
        self.assertTrue(dc.held(t, "a"))
        self.assertEqual(t.env["SQ_READ_METRICS"], "reader-file")
        self.stream(t, ["a"], dispatch)
        self.assertEqual(attempts, [("a", False)])

    def test_interrupted_sweep_dispatches_completed_pages_once(self):
        import subprocess
        import time
        t = self.configure_pool("")
        adapter = self.root / "fake-search"
        adapter.write_text("""#!/usr/bin/env python3
import json, sys
if 'incoming_envelope' in json.loads(sys.argv[2])['query']:
    print('HTTP 429', file=sys.stderr)
    sys.exit(4)
print(json.dumps({'results': '### Result 1 of 1\\nMessage_ts: 1000.000001\\nChannel_id: C123'}))
""")
        adapter.chmod(0o755)
        t.mcp_call = str(adapter)
        t.now_ts = time.time()
        t.pending_reactions = self.root / "state/triage/pending_reactions.json"
        events, runs = [], []
        t.event = events.append
        def invoke(args):
            import os
            env = {k: v for k, v in os.environ.items() if "_REACTION_" not in k}
            return subprocess.run(args, capture_output=True, text=True, env=env)
        with patch.object(t, "run", invoke), patch.object(t, "helper", ROOT.joinpath), \
                patch.object(t, "py", lambda *args: [sys.executable, *args]):
            tick.check_reactions(t)
        self.assertTrue(t.reactions_dirty)
        self.assertEqual(events[0]["detail"], "throttle")
        def dispatch(run, target, *args, **kwargs):
            runs.append((target, json.loads(run.pending_reactions.read_text())))
            run.dispatch_exit = 0
        self.stream(t, [], dispatch)
        self.assertEqual(runs, [("reactions", {name: ["1000.000001"]
                                               for name in ("robot_face", "writing_hand", "floppy_disk")})])

    def test_reaction_priority_and_fanout(self):
        t = self.configure_pool()
        t.max_fanout = 1
        t.reactions_dirty = True
        order = []
        def dispatch(run, name, timeout, dirty, worker):
            order.append(name)
            run.dispatch_exit = 0
        self.stream(t, list("ab"), dispatch)
        self.assertEqual(order, ["reactions", "a"])

    def test_lifecycle_retains_sibling(self):
        import runpy
        mod = runpy.run_path(str(ROOT/"dispatch/run-agent.py"))
        publish = mod["publish_group"]
        path = self.root/"current.json"
        with patch.dict(publish.__globals__, WORKER_STATE_FILE=path):
            for name, state in [("a","running"), ("b","running"), ("a","exited")]:
                publish(dict(run_ref=name, targets=[name], state=state, heartbeat_at="now"), "pair")
        self.assertEqual(json.loads(path.read_text())["targets"], ["b"])

    def test_release_requires_matching_run_and_idle_tick(self):
        import fcntl
        t = self.t
        (self.root/"logs").mkdir()
        t.manifest_dir = self.root/"state/triage"
        run = dc.isolate(t, 0)
        self.assertTrue(dc.hold(run, "a"))
        self.assertFalse(dc.hold(run, "a"))
        with self.assertRaises(ValueError):
            dc.release(self.root, "a", "wrong")
        with (self.root/"logs/triage.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            with self.assertRaises(BlockingIOError):
                dc.release(self.root, "a", run.claim_id)
        dc.release(self.root, "a", run.claim_id)
        self.assertFalse(dc.held(t, "a"))

    def test_explicit_serial_preserves_tick(self):
        t = SimpleNamespace(env={"SIDEQUESTOR_WORKER_MAX_PARALLEL":"1"})
        dc.prepare(t, [])
        self.assertFalse(hasattr(t, "checked_entries"))

    def test_serial_backend_and_target_match_every_time(self):
        t = self.configure_pool()
        t.env = {"SIDEQUESTOR_WORKER_MAX_PARALLEL":"1"}
        del t.checked_entries
        dc.prepare(t, ["a", "b"])
        seen, events = [], []
        t.event = events.append
        def resolve(owner, target):
            return SimpleNamespace(agent={"a":"claude", "b":"codex"}[target])
        def dispatch(run, name, timeout, dirty, worker):
            self.assertIs(run, t)
            seen.append((name, worker.agent))
            run.dispatch_wall = 1
            run.dispatch_exit = 0
        with patch.object(tick, "worker_preflight", return_value=None), \
             patch.object(tick, "resolve_dispatch_worker", resolve), \
             patch.object(tick, "dispatch_one", dispatch), patch.object(tick, "commit_quest"), \
             patch.object(tick.system_health, "dispatch_result"):
            self.assertEqual(tick.dispatch_loop(t, ["a","b"], ["a","b"]), 0)
        self.assertEqual(seen, [("a","claude"),("b","codex")])
        self.assertEqual([e["targets"] for e in events if e["event"] == "gate_dispatch"], [["a"], ["b"]])
        self.assertFalse((t.manifest_dir/"dispatch-holds").exists())

    def test_worker_exception_does_not_lose_sibling_ack(self):
        t = self.configure_pool()
        barrier = threading.Barrier(2)
        def dispatch(run, name, timeout, dirty, worker):
            barrier.wait(3)
            if name == "a":
                raise RuntimeError("crash")
            run.dispatch_exit = 0
        self.stream(t, ["a","b"], dispatch)
        self.assertEqual(t.stream_exit, 8)
        self.assertTrue(dc.held(t, "a"))
        self.assertFalse(dc.held(t, "b"))

    def test_insufficient_budget(self):
        t = self.configure_pool()
        t.env["YAAS_MAX_SPEND_1H"] = "0.50"
        self.stream(t, ["a"], None)
        self.assertEqual(t.dispatched, 0)
        self.assertFalse(dc.held(t, "a"))

    def test_stream_real_ledger(self):
        import os
        from inbox import ensure_inbox, write_json
        ensure_inbox(self.root)
        folder = self.root/"state/quests/active/quest-early"
        folder.mkdir()
        write_json(folder/"meta.json", {"id":"quest-early","status":"active","allow_send":False})
        watch = dict(self.entry, watch_id="watch-early",type="github_pr")
        write_json(folder/"watch.json", {"watches":[watch]})
        runner = self.root/"worker.py"
        runner.write_text("""import pathlib, os, sys, subprocess, json
root = pathlib.Path(os.environ["SIDEQUESTOR_WORKSPACE"])
assert pathlib.Path.cwd().resolve() == root.resolve()
runtime = pathlib.Path(os.environ["YAAS_RUNTIME_ROOT"])/"yaas-triage"
manifest = next((root/"state/triage").glob("dispatch-*.json"))
data = json.loads(manifest.read_text())
subprocess.run([sys.executable, str(runtime/"ledger/ack-watch.py"),"ack",data["run_id"],data["items"][0]["item_id"],"handled","ok"],check=True,capture_output=True)
print(json.dumps({"exit":0,"wall_sec":0,"ndjson":"","log":""}))
""")
        env = dict(SIDEQUESTOR_WORKSPACE=str(self.root), YAAS_AGENT="codex",
                   YAAS_RUN_AGENT=str(runner), YAAS_RUNTIME_ROOT=str(ROOT.parent),
                   SIDEQUESTOR_WORKER_MAX_PARALLEL="2", YAAS_SLACK_CHECKERS_ENABLED="0")
        original = tick.check_quest
        def check(owner, qid):
            if qid != "quest-early":
                return original(owner, qid)
            entry = json.loads((folder/"watch.json").read_text())["watches"][0]
            owner.checked_entries[qid] = {entry["watch_id"]:dc.generation(entry)}
            return [dict(qid=qid, status="dirty", type="github_pr", watch_id=entry["watch_id"],
                         advance_to="200.000000", complete=True)]
        with patch.dict(os.environ, env), patch.object(tick, "have_network", return_value=True), \
             patch.object(tick, "check_quest", check), patch.object(tick, "worker_preflight", return_value=None), \
             patch.object(tick.system_health, "harness_problem", return_value=None):
            t = tick.Tick()
            t.log_dir.mkdir(exist_ok=True)
            self.assertEqual(tick.run_tick(t), 0)
            self.assertEqual(t.dispatched, 1, t.run_log.read_text())
            self.assertEqual(t.stream_seen, {"quest-early"})
            self.assertFalse(dc.held(t, "quest-early"))
            self.assertEqual(float(json.loads((folder/"watch.json").read_text())["watches"][0]["last_checked_ts"]),200)

    def test_repoll_promotes_new_work_while_other_worker_runs(self):
        t = self.configure_pool()
        started = threading.Event()
        calls = []
        def check(owner, name):
            calls.append(name)
            if name == "b" and calls.count(name) == 1:
                return [dict(qid=name, status="ok", type="slack_channel"),
                        dict(qid=name, status="clean")]
            return [dict(qid=name, status="dirty", type="slack_channel",watch_id="w")]
        def dispatch(run, name, timeout, dirty, worker):
            if name == "a":
                if not started.wait(2):
                    raise RuntimeError("did not refill")
            else:
                started.set()
            run.dispatch_exit = 0
        with patch.object(tick, "BUSY_POLL_SECONDS", .02):
            self.stream(t, ["a","b"], dispatch, check)
        self.assertEqual(t.stream_exit, 0)
        self.assertEqual(calls, ["a", "b", "b"])
        self.assertTrue(started.is_set())

    def test_two_concurrent_ack_ledgers(self):
        import os
        from inbox import ensure_inbox, write_json
        ensure_inbox(self.root)
        quests = self.root / "state/quests/active"
        names = ["quest-east", "quest-west"]
        for i, qid in enumerate(names):
            folder = quests/qid
            folder.mkdir()
            write_json(folder/"meta.json", {"id":qid,"status":"active","allow_send":False})
            write_json(folder/"watch.json", {"watches":[dict(self.entry,channel_id=f"C0000000{i}")]})
        env = dict(SIDEQUESTOR_WORKSPACE=str(self.root), YAAS_AGENT="claude",
                   YAAS_RUNTIME_ROOT=str(ROOT.parent), SIDEQUESTOR_WORKER_MAX_PARALLEL="2",
                   YAAS_SLACK_CHECKERS_ENABLED="1", YAAS_RUN_AGENT="")
        launched = threading.Barrier(2)
        budgets = []
        original = tick.Tick.run
        def run(owner, argv, **kwargs):
            if "--prompt" not in argv:
                return original(owner, argv, **kwargs)
            self.assertEqual(argv[argv.index("--label")+1], owner.dirty_quests[0])
            self.assertEqual(kwargs["env"]["SQ_GROUP_ID"], owner.group_id)
            self.assertEqual(kwargs["env"]["SQ_RUN_ID"], owner.claim_id)
            budgets.append(float(kwargs["env"]["SQ_RUN_BUDGET"]))
            manifest = owner.manifest_dir / f"dispatch-{owner.claim_id}.json"
            data = json.loads(manifest.read_text())
            launched.wait(4)
            original(owner, owner.py(ROOT/"ledger/ack-watch.py", "ack", data["run_id"],
                                     data["items"][0]["item_id"], "handled", "confirmed"), check=True)
            return SimpleNamespace(returncode=0,stdout='{"exit":0,"wall_sec":1,"ndjson":"","log":""}',stderr="")
        def check(owner, qid):
            if qid not in names:
                return []
            entry = json.loads((quests/qid/"watch.json").read_text())["watches"][0]
            wid = entry["watch_id"]
            owner.checked_entries[qid] = {wid:dc.generation(entry)}
            return [dict(qid=qid,status="dirty",type="slack_channel",watch_id=wid,
                         advance_to=str(200+names.index(qid)),complete=True)]
        with patch.dict(os.environ,env), patch.object(tick, "have_network",return_value=True), \
             patch.object(tick,"check_quest",check), patch.object(tick,"check_reactions"), \
             patch.object(tick,"slack_health_ok",return_value=True), patch.object(tick.Tick,"run",run), \
             patch.object(tick,"worker_preflight",return_value=None), \
             patch.object(tick.system_health,"harness_problem",return_value=None):
            t = tick.Tick()
            t.log_dir.mkdir(exist_ok=True)
            self.assertEqual(tick.run_tick(t),0)
            self.assertEqual(sorted(budgets),[13.33,13.33])
            for i,qid in enumerate(names):
                self.assertFalse(dc.held(t,qid))
                self.assertEqual(float(json.loads((quests/qid/"watch.json").read_text())["watches"][0]["last_checked_ts"]),200+i)

    def test_worker_slots_reload_from_dotenv(self):
        def slots():
            return tick.tick_state.worker_slots(tick.tick_state.load_environment(self.root, {}))
        self.assertEqual(slots(), 10)
        for value in (1, 8, 100):
            (self.root/".env").write_text(f"SIDEQUESTOR_WORKER_MAX_PARALLEL={value}\n")
            self.assertEqual(slots(), value)

    def test_worker_slot_range(self):
        for raw, expected in [("", 10), ("1", 1), ("8", 8), ("10", 10), ("100", 100)]:
            for prefix in ("SIDEQUESTOR", "YAAS"):
                env = {prefix + "_WORKER_MAX_PARALLEL": raw}
                tick.tick_state.validate_knobs(env)
                t = SimpleNamespace(env=env)
                self.assertEqual(dc.slots(t), expected)
                dc.prepare(t, [])
                self.assertEqual(hasattr(t, "checked_entries"), expected > 1)
        for raw in ("0", "-1", "101", "1.5", "ten", "9" * 5000):
            env = {"SIDEQUESTOR_WORKER_MAX_PARALLEL": raw}
            with self.assertRaisesRegex(tick.tick_state.BadEnvKnob, "1 to 100"):
                tick.tick_state.validate_knobs(env)
            with self.assertRaises(tick.tick_state.BadEnvKnob):
                dc.slots(SimpleNamespace(env=env))

    def test_large_pool_only_reserves_funded_slots(self):
        t = self.configure_pool()
        self.assertEqual(dc.reservation(t, [], 100), 1)
        reserved = [SimpleNamespace(reserved=1)] * 40
        self.assertEqual(dc.reservation(t, reserved, 100), 0)
        self.assertEqual(dc.reservation(t, [], 10), 4)

    def test_reaction_can_run_with_both_quest_slots_busy(self):
        self.assert_reaction_with_full_pool("ab")

    def test_reaction_can_run_with_all_eight_slots_and_fanout_used(self):
        self.assert_reaction_with_full_pool("abcdefgh")

    def assert_reaction_with_full_pool(self, quests):
        t = self.configure_pool(quests)
        t.env["SIDEQUESTOR_WORKER_MAX_PARALLEL"] = str(len(quests))
        t.max_fanout = len(quests)
        t.max_parallel = 2
        active = set()
        reaction = threading.Event()
        def poll(owner):
            if len(active) == len(quests) and not reaction.is_set():
                owner.reactions_dirty = True
        def dispatch(run, name, timeout, dirty, worker):
            if name == "reactions":
                self.assertEqual(active, set(quests))
                reaction.set()
            else:
                active.add(name)
                self.assertTrue(reaction.wait(3))
                active.remove(name)
            run.dispatch_exit = 0
        with patch.object(tick, "BUSY_POLL_SECONDS", .03):
            self.stream(t, list(quests), dispatch, poll=poll)
        self.assertTrue(reaction.is_set())
        self.assertEqual(t.stream_exit, 0)
        self.assertEqual(t.dispatched, len(quests) + 1)

    def test_rejection_requires_no_tool_evidence(self):
        file = self.root / "worker.ndjson"
        trace = [{"type":"thread.started"}, {"type":"turn.started"},
                 {"type":"turn.failed","error":{"message":"403 Forbidden: unavailable reasoning level"}}]
        file.write_text("\n".join(map(json.dumps,trace)))
        self.assertTrue(dc.rejected_before_tools(file))
        trace.insert(2, {"type":"item.started","item":{"type":"command_execution"}})
        file.write_text("\n".join(map(json.dumps,trace)))
        self.assertFalse(dc.rejected_before_tools(file))

    def test_provider_outage_does_not_skip_everything(self):
        t = self.t
        t.agent = "claude"
        t.cfg = SimpleNamespace(env={})
        t.event = lambda _:None
        with patch.object(tick, "_probe_network", side_effect=[False, True]):
            self.assertTrue(tick.have_network(t))
            self.assertEqual(t.offline_host,"api.anthropic.com")
        with patch.object(tick, "_probe_network", return_value=False):
            self.assertFalse(tick.have_network(t))

    def test_write_guard_conflict_uncertainty_and_approval(self):
        import os
        from concurrent.futures import ThreadPoolExecutor
        writing = tick.action_guard.writing
        entered = threading.Event()
        release = threading.Event()
        def send():
            with writing(self.root,"channel","private text","ap1") as finish:
                entered.set()
                release.wait(2)
                finish()
        with patch.dict(os.environ, SQ_GROUP_ID="one"):
            with ThreadPoolExecutor(2) as pool:
                first = pool.submit(send)
                self.assertTrue(entered.wait(2))
                second = pool.submit(send)
                release.set()
                first.result()
                with self.assertRaises(SystemExit):
                    second.result()
            with writing(self.root,"channel","uncertain"):
                pass
        with patch.dict(os.environ, SQ_GROUP_ID="two"):
            for dest, body, approval in [("channel","uncertain",None),("other","text","ap1")]:
                with self.assertRaises(SystemExit):
                    with writing(self.root,dest,body,approval):
                        self.fail()
        for p in (self.root/"state/triage/actions").glob("*.json"):
            self.assertNotIn("private text",p.read_text())

    def test_action_rejection_and_reconciled_release(self):
        import os
        guard = tick.action_guard
        (self.root / "logs").mkdir()
        with patch.dict(os.environ, SQ_GROUP_ID="tick", SQ_RUN_ID="run"):
            with guard.writing(self.root, "channel", "first") as finish:
                finish("rejected")
            with guard.writing(self.root, "channel", "first", "ap"):
                pass
            key = guard.digest(["channel", "first"])
            with self.assertRaises(ValueError):
                guard.reconcile(self.root, key, "other")
            guard.reconcile(self.root, key, "run")
            with guard.writing(self.root, "channel", "first", "ap") as finish:
                finish()
            with self.assertRaises(ValueError):
                guard.reconcile(self.root, key, "run")

    def test_shared_destination_serializes_different_bodies(self):
        from concurrent.futures import ThreadPoolExecutor
        import os
        guard = tick.action_guard
        started = threading.Event()
        def send():
            started.set()
            with guard.writing(self.root, "channel", "two") as finish:
                finish()
        with patch.dict(os.environ, SQ_GROUP_ID="tick", SQ_RUN_ID="run"), ThreadPoolExecutor(1) as pool:
            with guard.writing(self.root, "channel", "one") as finish:
                future = pool.submit(send)
                self.assertTrue(started.wait(1))
                self.assertRaises(TimeoutError, future.result, timeout=.1)
                finish()
            future.result(timeout=1)

    def review(self, t, q="b", status="reviewed"):
        entry = dict(watch_id="review", type="approval", approval_id="test")
        t.checked_entries[q]["review"] = entry
        (self.root/q/"watch.json").write_text(json.dumps({"watches":list(t.checked_entries[q].values())}))
        t.approvals_file.write_text(json.dumps({"items":[dict(id="test", quest_id=q,
                                                            reviewed_at="now", status=status)]}))
        (self.root/"review.wake").touch()
        return dict(qid=q, status="dirty", type="approval", watch_id="review")

    def test_regular_round_waits_only_for_unused_interval(self):
        with patch.object(tick, "main", return_value=0) as run, \
             patch.object(tick.time, "monotonic", side_effect=[10, 18]), \
             patch.object(tick.time, "time", side_effect=[100.4, 112.4]), \
             patch.object(tick, "pace") as pace, patch.object(tick.time, "sleep") as sleep:
            self.assertEqual(tick.loop_once(20), 0)
            run.assert_called_once_with()
            pace.assert_called_once_with(12)
            sleep.assert_not_called()

    def test_long_round_separates_dashboard_timestamps_without_full_pause(self):
        with patch.object(tick, "main", return_value=0), \
             patch.object(tick.time, "monotonic", side_effect=[0, 112]), \
             patch.object(tick.time, "time", side_effect=[110.75, 110.75]), \
             patch.object(tick, "pace") as pace, patch.object(tick.time, "sleep") as sleep:
            self.assertEqual(tick.loop_once(20), 0)
            pace.assert_not_called()
            sleep.assert_called_once_with(.25)

    def test_failed_round_returns_to_shell_for_retry_pause(self):
        with patch.object(tick, "main", return_value=8), patch.object(tick, "pace") as pace:
            self.assertEqual(tick.loop_once(20), 8)
            pace.assert_not_called()

    def test_idle_approval_wakes_serial_without_slack_probe(self):
        t = self.configure_pool()
        t.env = {"SIDEQUESTOR_WORKER_MAX_PARALLEL":"1"}
        self.review(t)
        with patch.object(tick, "Tick", return_value=t), patch.object(tick.time, "sleep") as sleep, \
             patch.object(tick, "check_reactions") as poll:
            sleep.side_effect = AssertionError("unexpected idle wait")
            tick.pace(60)
            poll.assert_not_called()
        self.assertFalse(tick.take_review_wake(t))

    def test_review_first_after_reactions_and_bounded_by_fanout(self):
        t = self.configure_pool()
        t.max_fanout = 1
        row = self.review(t)
        order = []
        def check(owner, name, **kwargs):
            return [row] if name == "b" else [dict(qid=name,status="dirty",type="slack_channel",watch_id="w")]
        def dispatch(run, name, timeout, dirty, worker):
            order.append(name)
            run.dispatch_exit = 0
        t.pending_reactions.touch()
        self.stream(t, ["a","b"], dispatch, check)
        self.assertEqual(order, ["reactions", "b"])

    def test_approval_after_reader_merges_dirty_sibling_once(self):
        t = self.configure_pool()
        launches = []
        def check(reader, name, approval_ids=None):
            if approval_ids is None:
                reader.checked_entries[name] = {"w":entry["w"]}
                return [dict(qid=name,status="dirty",type="slack_channel",watch_id="w")]
            reader.checked_entries[name] = {"review":dict(watch_id="review",type="approval",approval_id="test")}
            return [dict(qid=name,status="dirty",type="approval",watch_id="review")]
        def dispatch(run, name, timeout, dirty, worker):
            launches.append([w["watch_id"] for w in dirty])
            (self.root/"review.wake").touch()
            run.dispatch_exit = 0
        original = tick.take_review_wake
        def wake(owner):
            if "w" in owner.checked_entries.get("b", {}) and not launches and not t.approvals_file.exists():
                self.review(t)
            return original(owner)
        entry = t.checked_entries.pop("b")
        with patch.object(tick, "take_review_wake", wake):
            rows = self.stream(t, ["b"], dispatch, check)
        self.assertEqual(launches, [["w","review"]])
        self.assertEqual(len(rows["b"]), 2)
        self.assertEqual(t.stream_exit, 0)

    def test_approval_during_busy_drain_wakes_and_respects_hold(self):
        t = self.configure_pool()
        done = threading.Event()
        order = []
        def check(reader, name, approval_ids=None):
            if name == "a":
                return [dict(qid=name,status="dirty",type="slack_channel",watch_id="w")]
            if approval_ids is None:
                return [dict(qid=name,status="clean")]
            reader.checked_entries[name] = {"review":t.checked_entries[name]["review"]}
            return [dict(qid=name,status="dirty",type="approval",watch_id="review")]
        def dispatch(run, name, timeout, dirty, worker):
            order.append(name)
            if name == "a":
                self.review(t)
                self.assertTrue(done.wait(3))
            else:
                done.set()
            run.dispatch_exit = 0
        with patch.object(tick, "REVIEW_POLL_SECONDS", .02):
            self.stream(t, ["b","a"], dispatch, check)
        self.assertEqual(order, ["a","b"])
        self.assertEqual(t.stream_exit, 0)
        t.claim_id = "held"
        self.assertTrue(dc.hold(t, "b"))
        row = self.review(t)
        self.stream(t, ["b"], dispatch, lambda *_, **kw: [row])
        self.assertEqual(order, ["a","b"])
        self.assertTrue(dc.held(t, "b"))

    def test_legacy_shared_approval_admitted_once(self):
        t = self.configure_pool()
        rows = {q:self.review(t,q) for q in "ab"}
        t.approvals_file.write_text(json.dumps({"items":[dict(id="test",status="reviewed")]}))
        launches = []
        def dispatch(run, name, timeout, dirty, worker):
            launches.append(name)
            run.dispatch_exit = 0
        self.stream(t, ["a","b"], dispatch, lambda _, q:[rows[q]])
        self.assertEqual(launches, ["a"])
        self.assertEqual(t.stream_exit, 0)

    def test_cancel_between_check_and_claim_blocks_launch(self):
        t = self.configure_pool()
        row = self.review(t)
        launches = []
        def cancel(*args):
            self.review(t, status="cancelled")
            return SimpleNamespace(agent="claude")
        with patch.object(tick, "eligible_worker", cancel):
            self.stream(t, ["b"], lambda *a, **kw: launches.append(a), lambda *_, **kw:[row])
        self.assertEqual(launches, [])
        self.assertFalse(dc.held(t, "b"))
        self.assertEqual(t.stream_exit, 0)

    def test_pace_wakes_on_durable_pending_reaction(self):
        t = self.configure_pool()
        t.log_dir = self.root
        def poll(owner):
            owner.pending_reactions.write_text('{"magic_wand":["100.1"]}')
            owner.reactions_dirty = True
        with patch.object(tick,"Tick",return_value=t), patch.object(tick,"check_reactions",side_effect=poll), \
             patch.object(tick,"BUSY_POLL_SECONDS",.01):
            tick.pace(.2)
        self.assertTrue(t.pending_reactions.is_file())
