from __future__ import annotations
from contextlib import redirect_stderr, redirect_stdout
from concurrent.futures import ThreadPoolExecutor
from email.utils import formatdate
import importlib.util
import io
import json
import os
import shutil
import subprocess
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
SURFACES = ROOT / 'src/sidequestor/runtime/yaas-triage/surfaces'


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class SlackReadCooldownTests(unittest.TestCase):
    def setUp(self):
        with patch.object(sys, 'path', [str(SURFACES), *sys.path]):
            self.client = load('cooldown_client_test', SURFACES / 'client.py')
        self.cooldown = self.client.read_cooldown
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        # An old workspace opting out must still coordinate all read tools.
        env = patch.dict(os.environ, {'SIDEQUESTOR_WORKSPACE': str(self.root),
                                      'SIDEQUESTOR_SLACK_RATE_COORDINATION': '0',
                                      'SIDEQUESTOR_SLACK_READ_SPACING_MS': '0'})
        env.start()
        self.addCleanup(env.stop)

    def invoke(self, tool='slack_read_thread'):
        output = io.StringIO()
        with redirect_stdout(output), redirect_stderr(output):
            code = self.client.cmd_mcp([tool, '{}'])
        return code, output.getvalue()

    def test_retry_after_seconds_dates_and_unusable_values(self):
        self.assertEqual(self.cooldown.retry_seconds({'rEtRy-AfTeR': '12'}, 1000), 12)
        self.assertEqual(self.cooldown.retry_seconds({'Retry-After': formatdate(1060,usegmt=True)},1000),60)
        for value in ('-1','0','garbage','nan','inf','1e300',formatdate(990,usegmt=True)):
            self.assertEqual(self.cooldown.retry_seconds({'Retry-After':value},1000),60,value)
        self.assertEqual(self.cooldown.retry_seconds({},1000),60)
        # A legitimate long Retry-After must not be shortened into an early retry.
        self.assertEqual(self.cooldown.retry_seconds({'Retry-After':'7200'},1000),7200)

    def test_legacy_opt_out_cannot_bypass_retry_after_even_with_zero_spacing(self):
        with patch.object(self.client, 'slack_request_with_headers', return_value=(429, 'ratelimited', {'Retry-After': '30'})) as request:
            self.assertEqual(self.invoke()[0], self.client.TRANSIENT)
            request.assert_called_once()
        self.assertFalse((self.root / 'state/triage/slack-read-cooldown.json').exists())
        for tool in self.cooldown.READ_TOOLS:
            with self.subTest(tool=tool), patch.object(self.client, 'slack_request_with_headers', return_value=(200, '{"result":{"content":[{"text":"ok"}]}}', {})) as request:
                if tool == 'slack_read_thread':
                    code, detail = self.invoke(tool)
                    self.assertEqual(code, self.client.TRANSIENT)
                    self.assertIn('local cooldown', detail)
                    request.assert_not_called()
                else:
                    self.assertEqual(self.invoke(tool)[0], self.client.OK)
                    request.assert_called_once()

    def test_legacy_switch_cannot_disable_default_pacing(self):
        os.environ.pop('SIDEQUESTOR_SLACK_READ_SPACING_MS')
        with patch.object(self.cooldown.time, 'monotonic', return_value=10) as clock, \
             patch.object(self.cooldown.time, 'sleep', side_effect=lambda n: setattr(clock, 'return_value', clock.return_value+n)), \
             patch.object(self.client, 'slack_request_with_headers', return_value=(200, '{"result":{"content":[{"text":"ok"}]}}', {})):
            for tool in self.cooldown.READ_TOOLS:
                self.assertEqual(self.invoke(tool)[0], self.client.OK)
            self.assertEqual(clock.return_value, 10)
            for tool in self.cooldown.READ_TOOLS:
                self.assertEqual(self.invoke(tool)[0], self.client.OK)
            self.assertAlmostEqual(clock.return_value, 11.3)

    def test_saved_legacy_deadline_cannot_suppress_requests(self):
        self.cooldown.record_cooldown(self.root, {'Retry-After': '7200'})
        path = self.root / 'state/triage/slack-read-cooldown.json'
        before = path.read_bytes()
        for tool in self.cooldown.READ_TOOLS:
            with self.subTest(tool=tool), patch.object(self.client, 'slack_request_with_headers', return_value=(200, '{"result":{"content":[{"text":"ok"}]}}', {})) as request:
                self.assertEqual(self.invoke(tool)[0], self.client.OK)
                request.assert_called_once()
        self.assertEqual(path.read_bytes(), before)

    def test_http_200_tool_rate_limits_remain_transient_without_shared_deadline(self):
        results = [
            {'isError': True, 'content': [{'type': 'text', 'text': 'ratelimited'}]},
            {'content': [{'type': 'text', 'text': json.dumps({'ok': False, 'error': 'rate_limited'})}]},
        ]
        for tool, result in zip(('slack_read_thread', 'slack_read_channel'), results):
            with self.subTest(result=result), patch.object(self.cooldown.time, 'time', return_value=1000), \
                    patch.object(self.client, 'slack_request_with_headers', return_value=(200, json.dumps({'result': result}), {'Retry-After': '30'})) as request:
                path = self.root / 'state/triage/slack-read-cooldown.json'
                path.unlink(missing_ok=True)
                self.assertEqual(self.invoke(tool)[0], self.client.TRANSIENT)
                self.assertEqual(self.cooldown.read_deadline(self.root, tool=tool), 1030)
                self.assertFalse(path.exists())
                request.assert_called_once()

    def test_tool_error_handling_does_not_throttle_success_or_unrelated_failures(self):
        cases = [
            ({'content': [{'type': 'text', 'text': json.dumps({'ok': True, 'messages': [{'text': 'Discuss ratelimited and invalid_auth errors'}]})}]}, self.client.OK),
            ({'isError': True, 'content': [{'type': 'text', 'text': 'timeout'}]}, self.client.TRANSIENT),
            ({'isError': True, 'content': [{'type': 'text', 'text': 'invalid_auth'}]}, self.client.AUTH),
            ({'isError': True, 'content': [{'type': 'text', 'text': 'invalid_arguments'}]}, self.client.ERROR),
            ({'content': [{'type': 'text', 'text': json.dumps({'ok': False, 'error': {}})}]}, self.client.ERROR),
            ({'isError': True, 'content': [{'type': 'text', 'text': {'unexpected': 'object'}}]}, self.client.ERROR),
        ]
        for result, expected in cases:
            with self.subTest(result=result), patch.object(self.client, 'slack_request_with_headers', return_value=(200, json.dumps({'result': result}), {})):
                self.assertEqual(self.invoke()[0], expected)
                self.assertFalse((self.root / 'state/triage/slack-read-cooldown.json').exists())

    def test_auth_transport_never_refreshes_on_429(self):
        with patch.object(self.client,'request_with_headers', return_value=(429,'{"error":"invalid_auth"}',{'Retry-After':'20'})) as transport, \
                patch.object(self.client,'get_slack_access_token', return_value='not-a-real-token') as auth:
            self.assertEqual(self.invoke()[0],4)
            self.assertEqual(transport.call_count,1)
            self.assertEqual(auth.call_count,1)

    def test_rate_limits_and_other_transients_do_not_create_shared_deadlines(self):
        with patch.object(self.cooldown.time,'time',return_value=1000), \
                patch.object(self.client,'slack_request_with_headers',return_value=(200,'{"error":{"message":"ratelimited"}}',{})):
            self.assertEqual(self.invoke()[0],4)
            self.assertFalse((self.root/'state/triage/slack-read-cooldown.json').exists())
        path=self.root/'state/triage/slack-read-cooldown.json'
        for reply in [(503,'service unavailable',{}),(401,'invalid_auth',{}),(200,'{"ok":false,"error":"missing_scope"}',{})]:
            with patch.object(self.client,'slack_request_with_headers',return_value=reply):
                self.invoke()
                self.assertFalse(path.exists())

    def test_writes_unknown_tools_and_other_workspaces_unaffected(self):
        self.cooldown.record_cooldown(self.root,{'Retry-After':'100'})
        for tool in ('slack_send_message','slack_send_message_draft','unknown_future_tool'):
            with patch.object(self.client,'slack_request',return_value=(200,'{"ok":true}')) as mutate:
                self.assertEqual(self.invoke(tool)[0],0)
                mutate.assert_called_once()
        with tempfile.TemporaryDirectory() as other:
            self.assertEqual(self.cooldown.read_deadline(Path(other)),0)
        with patch.dict(os.environ,{'SIDEQUESTOR_WORKSPACE':'','YAAS_WORKSPACE':''}):
            self.assertIsNone(self.cooldown.workspace_root())
            self.assertGreater(self.cooldown.record_cooldown(None,{}),0)

    def test_concurrent_updates_keep_latest_deadline_and_corrupt_state_fails_open(self):
        with ThreadPoolExecutor(max_workers=4) as pool:
            list(pool.map(lambda delay:self.cooldown.record_cooldown(self.root,{'Retry-After':str(delay)},1000),[30,90,10,60]))
        self.assertEqual(self.cooldown.read_deadline(self.root,1000),1090)
        path=self.root/'state/triage/slack-read-cooldown.json'
        for text in ('not json','[]','{"retry_at": "nan"}','{"retry_at":1e300}'):
            path.write_text(text)
            with self.assertLogs('slack_read_cooldown',level='WARNING'):
                self.assertEqual(self.cooldown.read_deadline(self.root,1000),0)

    def test_ratelimited_read_uses_existing_skip_classification(self):
        with patch.object(sys, 'path', [str(SURFACES.parent), *sys.path]):
            check=load('cooldown_tick_check_test',SURFACES.parent/'tick_check.py')
        watch={'type':'slack_thread','watch_id':'watch-abcdef'}
        verdict=check.classify({'outcome':'ratelimited','preview':'slack ratelimited','complete':False},watch)
        self.assertEqual(verdict['verdict'],'skip')
        self.assertNotIn('advance_to',verdict)

    @unittest.skipUnless(shutil.which('node'), 'Node is needed for dashboard classification checks')
    def test_temporary_read_delay_stays_watching_without_hiding_actionable_states(self):
        script = r"""
const fs=require('node:fs'), vm=require('node:vm'), assert=require('node:assert/strict');
const source=fs.readFileSync('src/sidequestor/runtime/dashboard.html','utf8');
const definitions=source.split('\n').find(line=>line.startsWith('function isInitialising('));
const context={attentionFor:()=>[],isRunning:()=>false};vm.createContext(context);
vm.runInContext(definitions+';globalThis.group=questGroup',context);
const q={id:'quest',ratelimited_watches:[{type:'slack_thread',reason:'slack ratelimited'}]};
assert.equal(context.group(q),'Watching');
assert.equal(context.group({...q,status:'blocked'}),'Needs a fix');
assert.equal(context.group({...q,backoff_watches:[{}]}),'Investigate');
context.isRunning=()=>true;assert.equal(context.group(q),'Running');
context.attentionFor=()=>[{kind:'review'}];assert.equal(context.group(q),'Needs you');
"""
        result = subprocess.run(['node','-e',script],cwd=ROOT,text=True,capture_output=True)
        self.assertEqual(result.returncode,0,result.stdout+result.stderr)

class MeterIntegration(unittest.TestCase):
    def test_read_retry_and_privacy(self):
        with patch.object(sys, 'path', [str(SURFACES), *sys.path]):
            client = load('metered_client', SURFACES / 'client.py')
        with tempfile.TemporaryDirectory() as root, patch.dict(os.environ):
            meter = client.polling_metrics.Sweep(os.environ, Path(root))
            with patch.object(client, 'get_slack_access_token', return_value='secret') as auth, \
                 patch.object(client, 'request_with_headers', side_effect=[
                     (401,'invalid_auth',{}),(200,'{"result":{"content":[{"text":"secret"}]}}',{}),
                     (429,'rate_limited secret',{})]), redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                call = ['slack_read_thread','{"cursor":"secret"}']
                self.assertEqual(client.cmd_mcp(call),0)
                self.assertEqual(auth.call_count,2)
                self.assertEqual(client.cmd_mcp(call),4)
            self.assertNotIn('secret', Path(meter.file.name).read_text())
            counts = meter.finish([])['methods']['slack_read_thread']
            self.assertEqual((counts['ok'],counts['throttle'],counts['continuations']), (1,1,2))

class MethodDeadlines(unittest.TestCase):
    def setUp(self):
        with patch.object(sys, 'path', [str(SURFACES), *sys.path]):
            self.client = load('coordinated_client', SURFACES / 'client.py')
        self.cooldown = self.client.read_cooldown
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        env = patch.dict(os.environ, SIDEQUESTOR_WORKSPACE=tmp.name, SIDEQUESTOR_SLACK_READ_SPACING_MS='0')
        env.start()
        self.addCleanup(env.stop)

    def test_stalled_writer_preserves_longest_cooldown_even_at_zero_spacing(self):
        c = self.cooldown
        tool = c.SEARCH_TOOL
        path = c._path(self.root, tool)
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.with_suffix(".lock").open("a") as owner:
            c.fcntl.flock(owner, c.fcntl.LOCK_EX)
            for seconds in (90, 15):
                self.assertEqual(c.record_cooldown(self.root, {"Retry-After": str(seconds)},
                                                   1000, tool=tool), 1090)
        # A previously suspended writer resumes with a stale, shorter value.
        path.write_text('{"retry_at":1030}')
        with patch.object(c.time, "time", return_value=1001):
            self.assertEqual(c.acquire(self.root, tool), 1090)
            self.assertEqual(c.acquire(self.root, "slack_read_thread"), 0)
        self.assertEqual(c.read_deadline(self.root, 1090, tool=tool), 0)
        self.assertEqual(list(path.with_suffix(".pending").iterdir()), [])

    def test_stalled_slack_slot_and_priority_defer_without_sending(self):
        c = self.cooldown
        path = c._path(self.root, c.SEARCH_TOOL)
        path.parent.mkdir(parents=True, exist_ok=True)
        with patch.dict(os.environ, SIDEQUESTOR_SLACK_READ_SPACING_MS="200", SQ_REACTION_SEARCH="1"), \
             patch.object(c.read_pacing, "MAX_WAIT", 0.05), \
             patch.object(self.client, "slack_request_with_headers") as send:
            for suffix in (".slot", ".priority"):
                with self.subTest(suffix=suffix), path.with_suffix(suffix).open("a") as owner:
                    c.fcntl.flock(owner, c.fcntl.LOCK_EX)
                    with redirect_stderr(io.StringIO()):
                        self.assertEqual(self.client.cmd_mcp([c.SEARCH_TOOL, "{}"]), self.client.TRANSIENT)
            send.assert_not_called()
            self.assertEqual(c.acquire(self.root, c.SEARCH_TOOL), 0)

    def test_default_spacing_applies_independently_to_all_read_tools(self):
        c = self.cooldown
        with patch.dict(os.environ, {}, clear=True), \
             patch.object(c.time, 'monotonic', return_value=10) as clock, \
             patch.object(c.time, 'sleep', side_effect=lambda n: setattr(clock, 'return_value', clock.return_value+n)) as delay:
            for tool in c.READ_TOOLS:
                self.assertEqual(c.acquire(self.root, tool), 0)
            delay.assert_not_called()
            for tool in c.READ_TOOLS:
                self.assertEqual(c.acquire(self.root, tool), 0)
            self.assertEqual(delay.call_count, 1)
            self.assertAlmostEqual(clock.return_value, 11.3)

    def test_spacing_override_zero_and_invalid_settings(self):
        c = self.cooldown
        for raw, expected in [('650', .65), ('0', 0), ('-1', 1.3), ('2001', 1.3), ('bad', 1.3)]:
            with self.subTest(raw=raw), patch.dict(os.environ, SIDEQUESTOR_SLACK_READ_SPACING_MS=raw), \
                 patch.object(c.time, 'monotonic', return_value=10) as clock, \
                 patch.object(c.time, 'sleep', side_effect=lambda n: setattr(clock, 'return_value', clock.return_value+n)):
                for _ in range(2):
                    self.assertEqual(c.acquire(self.root / raw, 'slack_read_thread'), 0)
                self.assertAlmostEqual(clock.return_value, 10 + expected)

    def test_queue_overrides_preserve_deadlines_and_global_fallback(self):
        c = self.cooldown
        with patch.dict(os.environ, SIDEQUESTOR_SLACK_READ_SPACING_MS="650",
                        SIDEQUESTOR_SLACK_THREAD_READ_SPACING_MS="1500",
                        SIDEQUESTOR_SLACK_SEARCH_READ_SPACING_MS="0"), \
             patch.object(c.time, "monotonic", return_value=10):
            for tool in c.READ_TOOLS:
                self.assertEqual(c.acquire(self.root, tool), 0)
            slots = {f.name: float(f.read_text()) for f in (self.root / "state/triage").glob("*.slot")}
            self.assertEqual(slots, {"slack_read_channel.deadline.slot": 10.65,
                                     "slack_read_thread.deadline.slot": 11.5})
            until = c.record_cooldown(self.root, {"Retry-After": "20"}, tool=c.SEARCH_TOOL)
            self.assertEqual(c.acquire(self.root, c.SEARCH_TOOL), until)

    def test_method_isolation_and_retry(self):
        c = self.client
        with patch.object(c, 'slack_request_with_headers', side_effect=[
            (429, '', {'Retry-After':'90'}), (200, '{"result":{"content":[{"text":"ok"}]}}', {}),
            (200, '{"result":{"isError":true,"content":[{"text":"rate_limited"}]}}', {})]) as request, \
            patch.object(self.cooldown.time, "time", return_value=1000), redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            self.assertEqual(c.cmd_mcp(['slack_read_thread','{}']),4)
            self.assertEqual(c.cmd_mcp(['slack_read_channel','{}']),0)
            self.assertEqual(c.cmd_mcp(['slack_search_public_and_private','{}']),4)
            for tool, deadline in [('slack_read_thread',1090),('slack_search_public_and_private',1060)]:
                self.assertEqual(c.cmd_mcp([tool,'{}']),4)
                self.assertEqual(self.cooldown.read_deadline(self.root, tool=tool), deadline)
                self.assertEqual(self.cooldown.read_deadline(self.root, deadline, tool=tool), 0)
            self.assertEqual(request.call_count,3)

    def test_503_does_not_pause(self):
        with patch.object(self.client, 'slack_request_with_headers', return_value=(503,'service_unavailable',{})), redirect_stderr(io.StringIO()):
            self.assertEqual(self.client.cmd_mcp(['slack_read_thread','{}']),4)
        self.assertEqual(self.cooldown.read_deadline(self.root,tool='slack_read_thread'),0)

    def test_concurrent_processes_share_longest_deadline(self):
        cmd = [sys.executable,'-c', 'import slack_read_cooldown as c,sys; c.record_cooldown(sys.argv[1],{"Retry-After":sys.argv[2]},1000,tool="slack_read_channel")']
        with ThreadPoolExecutor(4) as pool:
            list(pool.map(lambda n: subprocess.run(cmd+[str(self.root),str(n)], cwd=SURFACES, check=True), [45,90,25,60]))
        self.assertEqual(self.cooldown.read_deadline(self.root,1000,tool='slack_read_channel'),1090)

    def test_reaction_overtakes_waiting_search_and_preserves_spacing(self):
        c = self.cooldown
        events = []
        # A separate process advertises a reaction waiting for the next slot.
        script = """
import sys, pathlib
import slack_read_cooldown as c
def contend(root, tool, path, spacing, priority=None, **kwargs):
    print("waiting", flush=True)
    input()
    return original(root, tool, path, spacing, priority, **kwargs)
original = c._take_slot
c._take_slot = contend
print(c.acquire(pathlib.Path(sys.argv[1]), c.SEARCH_TOOL), flush=True)
"""
        with patch.dict(os.environ, SIDEQUESTOR_SLACK_READ_SPACING_MS="200", SQ_REACTION_SEARCH="0"), \
             subprocess.Popen([sys.executable, "-c", script, str(self.root)], cwd=SURFACES,
                              env={**os.environ, "SQ_REACTION_SEARCH": "1"},
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as child:
            try:
                self.assertEqual(child.stdout.readline().strip(), "waiting")
                self.assertEqual(c.acquire(self.root, "slack_read_channel"), 0)
                self.assertEqual(c.acquire(self.root, "slack_read_thread"), 0)
                sleep = c.time.sleep
                def resume(seconds):
                    events.append(seconds)
                    if len(events) == 1:
                        child.stdin.write("\n")
                        child.stdin.flush()
                        child.wait(timeout=5)
                        self.assertEqual(child.stdout.readline().strip(), "0")
                    else:
                        sleep(seconds)
                with patch.object(c.time, "sleep", side_effect=resume):
                    self.assertEqual(c.acquire(self.root, c.SEARCH_TOOL), 0)
                self.assertEqual(events[0], .05)
                self.assertTrue(0 < events[1] <= .2)
            finally:
                if child.poll() is None:
                    child.kill()

    def test_search_priority_expires_and_cannot_bypass_retry_after(self):
        c = self.cooldown
        with patch.dict(os.environ, SIDEQUESTOR_SLACK_READ_SPACING_MS="650", SQ_REACTION_SEARCH="0"), \
             patch.object(c, "_reaction_waiting", return_value=True), \
             patch.object(c.time, "monotonic", return_value=10) as clock, \
             patch.object(c.time, "sleep", side_effect=lambda n: setattr(clock, "return_value", clock.return_value+n)):
            self.assertEqual(c.acquire(self.root, c.SEARCH_TOOL), 0)
            self.assertTrue(12.5 <= clock.return_value < 12.6)
            deadline = c.record_cooldown(self.root, {"Retry-After":"45"}, tool=c.SEARCH_TOOL)
            with patch.dict(os.environ, SQ_REACTION_SEARCH="1"):
                self.assertEqual(c.acquire(self.root, c.SEARCH_TOOL), deadline)

    def test_cooldown_arrives_during_yield(self):
        c = self.cooldown
        def throttle(_):
            self.deadline = c.record_cooldown(self.root, {"Retry-After":"30"}, tool=c.SEARCH_TOOL)
        with patch.dict(os.environ, SIDEQUESTOR_SLACK_READ_SPACING_MS="650", SQ_REACTION_SEARCH="0"), \
             patch.object(c, "_reaction_waiting", return_value=True), \
             patch.object(c.time, "sleep", side_effect=throttle):
            result = c.acquire(self.root, c.SEARCH_TOOL)
            self.assertEqual(result, self.deadline)

    def test_priority_leaves_room_for_maximum_spacing(self):
        c = self.cooldown
        with patch.dict(os.environ, SIDEQUESTOR_SLACK_READ_SPACING_MS="2000", SQ_REACTION_SEARCH="0"), \
             patch.object(c, "_reaction_waiting", return_value=True), \
             patch.object(c.time, "monotonic", return_value=10) as clock:
            def advance(seconds):
                clock.return_value += seconds
                if 12.45 <= clock.return_value < 12.5:
                    with patch.dict(os.environ, SQ_REACTION_SEARCH="1"):
                        self.assertEqual(c.acquire(self.root, c.SEARCH_TOOL), 0)
            with patch.object(c.time, "sleep", side_effect=advance):
                self.assertEqual(c.acquire(self.root, c.SEARCH_TOOL), 0)
            self.assertTrue(14.45 <= clock.return_value < 15)

    def test_spacing_and_deadline(self):
        c = self.cooldown
        with patch.dict(os.environ, SIDEQUESTOR_SLACK_READ_SPACING_MS="500"), \
             patch.object(c.time, "monotonic", return_value=10) as clock, \
             patch.object(c.time, "sleep", side_effect=lambda n: setattr(clock, "return_value", 10+n)) as delay:
            self.assertEqual(c.acquire(self.root, "slack_read_thread"), 0)
            self.assertEqual(c.acquire(self.root, "slack_read_channel"), 0)
            self.assertEqual(c.acquire(self.root, "slack_read_thread"), 0)
            delay.assert_called_once_with(.5)
            deadline = c.record_cooldown(self.root, {"Retry-After":"30"}, tool="slack_read_thread")
            self.assertEqual(c.acquire(self.root, "slack_read_thread"), deadline)
