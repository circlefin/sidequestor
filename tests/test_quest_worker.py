"""Per-quest worker (meta.json `worker: {agent, model, effort}`): dispatch, fallback, write path."""
from __future__ import annotations

import io
import json
import os
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from sidequestor import worker_readiness as readiness
from sidequestor.workspace import file_lock, init_workspace

RUNTIME = Path(__file__).resolve().parents[1] / 'src/sidequestor/runtime/yaas-triage'
sys.path.insert(0, str(RUNTIME))
import quest_worker  # noqa: E402
import tick  # noqa: E402

GLOBAL_ENV = {
    'HOME': '/nonexistent-home', 'PATH': '/usr/bin:/bin', 'YAAS_AGENT': 'codex',
    'YAAS_CODEX_MODEL': 'gpt-6.1-sol', 'YAAS_CODEX_EFFORT': 'high',
    'YAAS_CLAUDE_MODEL': 'claude-opus-5-5', 'SIDEQUESTOR_AGENT': 'codex',
    'SIDEQUESTOR_CODEX_MODEL': 'gpt-6.1-sol', 'SIDEQUESTOR_CODEX_EFFORT': 'high',
}


class ValidationTests(unittest.TestCase):
    def test_accepts_partial_and_normalises(self):
        self.assertEqual(quest_worker.validate({'agent': ' Claude ', 'model': ' claude-opus-5-5[1m] '}),
                         {'agent': 'claude', 'model': 'claude-opus-5-5[1m]'})
        self.assertEqual(quest_worker.validate({'effort': 'HIGH'}), {'effort': 'high'})
        self.assertEqual(quest_worker.validate({'agent': '', 'model': None}), {})
        self.assertEqual(quest_worker.validate(None), {})

    def test_rejects_invalid_values(self):
        for worker in ({'agent': 'gpt'}, {'agent': 'stub'}, {'model': 'x' * 101},
                       {'model': 'bad model'}, {'model': '-flag'}, {'model': 'a;rm -rf /'},
                       {'effort': 'ultra'}, {'agent': 'claude', 'effort': 'none'},
                       {'agent': 'cursor', 'effort': 'high'}, {'agent': 1}, {'model': ['x']},
                       {'unknown': 'x'}, 'codex', ['codex']):
            with self.subTest(worker=worker), self.assertRaises(ValueError):
                quest_worker.validate(worker)

    def test_effort_is_checked_against_the_inherited_agent(self):
        self.assertEqual(quest_worker.validate({'effort': 'none'}, 'codex'), {'effort': 'none'})
        for inherited, effort in (('claude', 'none'), ('cursor', 'high')):
            with self.subTest(inherited=inherited), self.assertRaises(ValueError):
                quest_worker.validate({'effort': effort}, inherited)
        # An explicit agent wins over the inherited one.
        self.assertEqual(quest_worker.validate({'agent': 'codex', 'effort': 'none'}, 'claude'),
                         {'agent': 'codex', 'effort': 'none'})

    def test_sanitize_never_raises(self):
        self.assertEqual(quest_worker.sanitize({'agent': 'nope'})[0], {})
        self.assertIn('agent', quest_worker.sanitize({'agent': 'nope'})[1])


class EnvResolutionTests(unittest.TestCase):
    def test_legacy_quest_env_is_an_identical_copy(self):
        env = quest_worker.worker_env(GLOBAL_ENV, {})
        self.assertEqual(env, GLOBAL_ENV)
        self.assertIsNot(env, GLOBAL_ENV)

    def test_override_applies_to_the_chosen_agent(self):
        env = quest_worker.worker_env(GLOBAL_ENV, {'agent': 'claude', 'model': 'sonnet', 'effort': 'max'})
        self.assertEqual(env['YAAS_AGENT'], 'claude')
        self.assertEqual(env['SIDEQUESTOR_AGENT'], 'claude')
        self.assertEqual(env['YAAS_CLAUDE_MODEL'], 'sonnet')
        self.assertEqual(env['YAAS_CLAUDE_EFFORT'], 'max')
        self.assertEqual(GLOBAL_ENV['YAAS_AGENT'], 'codex')  # caller's env untouched

    def test_partial_override_inherits_the_rest(self):
        env = quest_worker.worker_env(GLOBAL_ENV, {'model': 'gpt-6.1-mini'})
        self.assertEqual(env['YAAS_AGENT'], 'codex')
        self.assertEqual(env['YAAS_CODEX_MODEL'], 'gpt-6.1-mini')
        self.assertEqual(env['YAAS_CODEX_EFFORT'], 'high')
        env = quest_worker.worker_env(GLOBAL_ENV, {'agent': 'claude'})
        self.assertEqual(env['YAAS_CLAUDE_MODEL'], 'claude-opus-5-5')  # from the global .env
        self.assertNotIn('YAAS_CLAUDE_EFFORT', env)

    def test_effort_invalid_for_inherited_agent_is_dropped(self):
        env = quest_worker.worker_env({**GLOBAL_ENV, 'YAAS_AGENT': 'claude'}, {'effort': 'none'})
        self.assertNotIn('YAAS_CLAUDE_EFFORT', env)

    def test_forced_global_agent_drops_the_other_agents_model(self):
        env = quest_worker.worker_env(GLOBAL_ENV, {'agent': 'claude', 'model': 'sonnet'}, agent='codex')
        self.assertEqual(env, GLOBAL_ENV)

    def test_describe_and_label(self):
        info = quest_worker.describe(GLOBAL_ENV, {})
        self.assertEqual(quest_worker.label(info), 'Codex · gpt-6.1-sol · high')
        self.assertTrue(all(info['inherited'].values()))
        info = quest_worker.describe(GLOBAL_ENV, {'agent': 'claude'})
        self.assertEqual(quest_worker.label(info), 'Claude · claude-opus-5-5')
        self.assertFalse(info['inherited']['agent'])
        self.assertTrue(info['inherited']['model'])
        self.assertEqual(quest_worker.describe({'YAAS_AGENT': 'claude'}, {})['model_label'], 'opus')


class DispatchTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        patcher = patch.dict(os.environ, {'YAAS_CONFIG_HOME': str(self.root / 'config')})
        patcher.start(); self.addCleanup(patcher.stop)
        self.ws = init_workspace(self.root / 'workspace')
        self.quests = self.ws.root / 'state/quests/active'
        self.quests.mkdir(parents=True, exist_ok=True)
        self.manifests = self.ws.root / 'state/triage'
        self.manifests.mkdir(parents=True, exist_ok=True)

    def quest(self, name='quest-test', worker=None):
        folder = self.quests / name
        folder.mkdir()
        meta = {'title': 'Test', 'status': 'active'}
        if worker is not None:
            meta['worker'] = worker
        (folder / 'meta.json').write_text(json.dumps(meta))
        (folder / 'timeline.ndjson').write_text('')
        return folder

    def tick(self, agent='codex'):
        calls, logs, events = [], [], []
        env = {**GLOBAL_ENV, 'YAAS_AGENT': agent}

        def run(args, **kwargs):
            calls.append((list(args), kwargs))
            if args[1].endswith('run-agent.py'):
                return subprocess.CompletedProcess(args, 0, json.dumps({'exit': 0, 'wall_sec': 3}), '')
            if args[1].endswith('translate-stream.py'):
                return subprocess.CompletedProcess(args, 0, json.dumps({'input_tokens': 7, 'output_tokens': 2}), '')
            return subprocess.CompletedProcess(args, 0, '', '')
        t = SimpleNamespace(repo_root=self.ws.root, env=env, agent=agent, dispatched=0,
            cfg=SimpleNamespace(checker_connectors=set(), checker_enabled=lambda _: True),
            quests_dir=self.quests, manifest_dir=self.manifests, run_log=self.root / 'runs.jsonl',
            log_file=self.root / 'triage.log', log=logs.append, event=events.append,
            helper=lambda *parts: str(RUNTIME.joinpath(*parts)),
            py=lambda *args: [sys.executable, *map(str, args)], run=run)
        return t, calls, logs, events

    def dispatch(self, t, target='quest-test', ready=None):
        with patch.object(readiness, 'agent_ready', return_value=ready) as check:
            tick.dispatch_one(t, target, 30, [{'quest_id': target, 'watch_id': 'w1', 'type': 'schedule'}])
        return check

    @staticmethod
    def agent_call(calls):
        return next((args, kw) for args, kw in calls if args[1].endswith('run-agent.py'))

    def test_legacy_quest_dispatches_with_the_tick_env_unchanged(self):
        self.quest()
        t, calls, logs, _ = self.tick()
        before = dict(t.env)
        check = self.dispatch(t)
        args, kwargs = self.agent_call(calls)
        self.assertNotIn('env', kwargs)  # t.run falls back to t.env: today's exact env
        self.assertEqual(t.env, before)
        self.assertFalse(any('--header' == a and 'Worker:' in b for a, b in zip(args, args[1:])))
        check.assert_not_called()
        self.assertFalse((self.manifests / 'worker-fallback.json').exists())
        self.assertIn('agent: codex', ' '.join(logs))

    def test_real_tick_run_uses_tick_env_by_default_and_a_copy_when_given(self):
        t = SimpleNamespace(env={'A': '1'})
        with patch.object(tick.subprocess, 'run') as run:
            tick.Tick.run(t, ['x'])
            self.assertIs(run.call_args.kwargs['env'], t.env)
            tick.Tick.run(t, ['x'], env={'A': '2'})
            self.assertEqual(run.call_args.kwargs['env'], {'A': '2'})

    def test_override_env_is_applied_per_dispatch_without_leaking(self):
        self.quest(worker={'agent': 'claude', 'model': 'claude-sonnet-5-5', 'effort': 'max'})
        self.quest('quest-other')
        t, calls, logs, events = self.tick()
        before = dict(t.env)
        self.dispatch(t)
        _, kwargs = self.agent_call(calls)
        env = kwargs['env']
        self.assertEqual(env['YAAS_AGENT'], 'claude')
        self.assertEqual(env['YAAS_CLAUDE_MODEL'], 'claude-sonnet-5-5')
        self.assertEqual(env['YAAS_CLAUDE_EFFORT'], 'max')
        self.assertEqual(t.env, before)
        # The next quest in the same tick gets the global env again.
        calls.clear()
        self.dispatch(t, 'quest-other')
        self.assertNotIn('env', self.agent_call(calls)[1])

    def test_partial_override_inherits_global_agent_and_effort(self):
        self.quest(worker={'model': 'gpt-6.1-mini'})
        t, calls, _, _ = self.tick()
        check = self.dispatch(t)
        env = self.agent_call(calls)[1]['env']
        self.assertEqual(env['YAAS_AGENT'], 'codex')
        self.assertEqual(env['YAAS_CODEX_MODEL'], 'gpt-6.1-mini')
        self.assertEqual(env['YAAS_CODEX_EFFORT'], 'high')
        # Same agent, own model: checked under its own identity (a held model failure counts).
        check.assert_called_once()
        self.assertEqual(check.call_args.args[2]['YAAS_CODEX_MODEL'], 'gpt-6.1-mini')

    def test_logs_and_token_rows_record_the_effective_agent_and_model(self):
        self.quest(worker={'agent': 'codex', 'model': 'gpt-6.1-mini'})
        t, calls, logs, events = self.tick(agent='claude')
        self.dispatch(t)
        args, _ = self.agent_call(calls)
        self.assertIn('Worker: Codex · gpt-6.1-mini · high (quest)', args)
        translate = next(a for a, _ in calls if a[1].endswith('translate-stream.py'))
        self.assertEqual(translate[2], 'codex')
        self.assertFalse(any(a[1].endswith('extract-tokens.py') for a, _ in calls))
        self.assertTrue(any('agent: codex, model: gpt-6.1-mini' in line for line in logs))
        # Claude override on a codex workspace: claude token accounting, with backend + model.
        self.quest('quest-claude', worker={'agent': 'claude'})
        t, calls, logs, _ = self.tick(agent='codex')
        self.dispatch(t, 'quest-claude')
        extract = next(a for a, _ in calls if a[1].endswith('extract-tokens.py'))
        self.assertEqual(extract[-2:], ['claude', 'claude-opus-5-5'])

    def test_non_claude_token_row_lists_its_target_and_exit(self):
        # The dashboard's run history joins `targets`; a bare string broke its render loop.
        self.quest(worker={'agent': 'codex', 'model': 'gpt-6-luna'})
        t, _, _, events = self.tick(agent='claude')
        self.dispatch(t)
        row = next(e for e in events if e.get('event') == 'gate_dispatch_tokens')
        self.assertEqual(row['targets'], ['quest-test'])
        self.assertEqual(row['exit'], 0)
        self.assertEqual((row['backend'], row['model']), ('codex', 'gpt-6-luna'))

    def test_not_ready_agent_falls_back_to_global_with_one_timeline_event(self):
        folder = self.quest(worker={'agent': 'claude', 'model': 'sonnet'})
        t, calls, logs, events = self.tick()
        reason = 'The claude CLI is not installed or not on PATH.'
        self.dispatch(t, ready=reason)
        self.assertNotIn('env', self.agent_call(calls)[1])  # global codex env, unchanged
        self.assertEqual(t.dispatch_worker.agent, 'codex')
        self.assertEqual(t.dispatch_worker.source, 'fallback')
        self.assertTrue(any(line.startswith('WORKER FALLBACK [quest-test]') for line in logs))
        self.assertEqual(events[0]['event'], 'gate_worker_fallback')
        self.assertEqual(events[0]['requested_agent'], 'claude')
        record = json.loads((self.manifests / 'worker-fallback.json').read_text())['quest-test']
        self.assertEqual((record['requested_agent'], record['used_agent'], record['reason']),
                         ('claude', 'codex', reason))
        timeline = [json.loads(l) for l in (folder / 'timeline.ndjson').read_text().splitlines()]
        self.assertEqual([e['event'] for e in timeline], ['worker_fallback'])
        # A second dispatch while still not ready does not repeat the timeline event.
        t, calls, _, _ = self.tick()
        self.dispatch(t, ready=reason)
        self.assertEqual(len((folder / 'timeline.ndjson').read_text().splitlines()), 1)
        # Once ready again, the quest's own agent runs and the warning clears.
        t, calls, _, _ = self.tick()
        self.dispatch(t, ready=None)
        self.assertEqual(self.agent_call(calls)[1]['env']['YAAS_AGENT'], 'claude')
        self.assertNotIn('quest-test', json.loads((self.manifests / 'worker-fallback.json').read_text()))

    def test_readiness_is_checked_once_per_agent_per_tick(self):
        self.quest(worker={'agent': 'claude'})
        self.quest('quest-two', worker={'agent': 'claude'})
        t, _, _, _ = self.tick()
        with patch.object(readiness, 'agent_ready', return_value=None) as check:
            for target in ('quest-test', 'quest-two'):
                tick.dispatch_one(t, target, 30, [{'quest_id': target, 'watch_id': 'w', 'type': 'schedule'}])
        check.assert_called_once()

    def test_same_agent_model_failure_never_pauses_the_global_worker(self):
        """Regression: a quest overriding only its model must not record its CLI model error
        against the global worker; it falls back alone and other quests are unaffected."""
        folder = self.quest(worker={'model': 'gpt-bogus'})
        self.quest('quest-legacy')
        binary = self.root / 'codex'; binary.write_text('')
        ndjson = self.root / 'worker.ndjson'; ndjson.write_text('')  # CLI failed before any output
        t, calls, logs, _ = self.tick()

        def run(args, **kwargs):
            calls.append((list(args), kwargs))
            if args[1].endswith('run-agent.py'):
                return subprocess.CompletedProcess(args, 0, json.dumps({'exit': 1, 'ndjson': str(ndjson)}),
                                                   'error: model gpt-bogus does not exist')
            return subprocess.CompletedProcess(args, 0, '', '')
        t.run = run
        with patch('sidequestor.job_path.find_agent', return_value=str(binary)), \
                patch.object(readiness, 'auth_status', return_value=('unknown', None)), \
                patch.object(readiness, 'invocation_failure') as global_failure:
            tick.dispatch_one(t, 'quest-test', 30, [{'quest_id': 'quest-test', 'watch_id': 'w', 'type': 'schedule'}])
            global_failure.assert_not_called()
            self.assertFalse(t.dispatch_dependency_blocked)
            self.assertEqual(readiness.read_state(self.ws), {})  # global record untouched
            self.assertTrue(any(line.startswith('WORKER NOT READY [quest-test]') for line in logs))
            # Next tick: this quest alone falls back; the legacy quest is not paused.
            t, calls, logs, _ = self.tick()
            self.assertIsNone(tick.worker_preflight(t, 'quest-legacy', tick.resolve_dispatch_worker(t, 'quest-legacy'), []))
            calls.clear()
            self.dispatch_unpatched(t)
        self.assertEqual(t.dispatch_worker.source, 'fallback')
        self.assertNotIn('env', self.agent_call(calls)[1])
        record = json.loads((self.manifests / 'worker-fallback.json').read_text())['quest-test']
        self.assertEqual((record['requested_agent'], record['requested_model']), ('codex', 'gpt-bogus'))
        self.assertIn('codex (gpt-bogus) is not ready', (folder / 'timeline.ndjson').read_text())

    def dispatch_unpatched(self, t, target='quest-test'):
        tick.dispatch_one(t, target, 30, [{'quest_id': target, 'watch_id': 'w1', 'type': 'schedule'}])

    def test_readiness_cache_is_keyed_by_model_and_effort(self):
        """Regression: one model's cached result must not decide another model's quest."""
        self.quest('quest-m1', worker={'model': 'm1'})
        self.quest('quest-m2', worker={'model': 'm2'})
        self.quest('quest-m1-again', worker={'model': 'm1'})
        self.quest('quest-m1-low', worker={'model': 'm1', 'effort': 'low'})
        t, _, _, _ = self.tick()
        ready = lambda ws, agent, env: 'model m1 rejected' if env['YAAS_CODEX_MODEL'] == 'm1' else None
        with patch.object(readiness, 'agent_ready', side_effect=ready) as check:
            sources = {q: tick.resolve_dispatch_worker(t, q).source
                       for q in ('quest-m1', 'quest-m2', 'quest-m1-again', 'quest-m1-low')}
        self.assertEqual(sources, {'quest-m1': 'fallback', 'quest-m2': 'quest',
                                   'quest-m1-again': 'fallback', 'quest-m1-low': 'fallback'})
        self.assertEqual(check.call_count, 3)  # m1/high, m2/high, m1/low; m1/high again is cached

    def test_invalid_stored_worker_is_ignored_and_logged(self):
        self.quest(worker={'agent': 'gpt-9'})
        t, calls, logs, _ = self.tick()
        self.dispatch(t)
        self.assertNotIn('env', self.agent_call(calls)[1])
        self.assertTrue(any(line.startswith('WORKER OVERRIDE IGNORED') for line in logs))

    def test_override_agent_failure_never_overwrites_global_readiness(self):
        self.quest(worker={'agent': 'claude'})
        t, calls, _, _ = self.tick()

        def run(args, **kwargs):
            calls.append((list(args), kwargs))
            if args[1].endswith('run-agent.py'):
                return subprocess.CompletedProcess(args, 0, json.dumps({'exit': 1}), 'not logged in')
            return subprocess.CompletedProcess(args, 0, '', '')
        t.run = run
        with patch.object(readiness, 'invocation_failure') as failure, \
                patch.object(readiness, 'record_agent_failure', return_value='held') as record, \
                patch.object(readiness, 'agent_ready', return_value=None):
            tick.dispatch_one(t, 'quest-test', 30, [{'quest_id': 'quest-test', 'watch_id': 'w', 'type': 'schedule'}])
        failure.assert_not_called()
        record.assert_called_once()
        self.assertEqual(record.call_args.args[1], 'claude')
        self.assertEqual(record.call_args.args[2]['YAAS_AGENT'], 'claude')  # the dispatch env
        self.assertEqual(record.call_args.args[3], 'not logged in')

    def test_override_agent_keeps_the_slack_gate_without_global_auth_preflight(self):
        self.quest(worker={'agent': 'claude'})
        t, _, _, _ = self.tick()
        with patch.object(readiness, 'agent_ready', return_value=None):
            worker = tick.resolve_dispatch_worker(t, 'quest-test')
        slack = [{'quest_id': 'quest-test', 'watch_id': 'w', 'type': 'slack_thread'}]
        schedule = [{'quest_id': 'quest-test', 'watch_id': 'w', 'type': 'schedule'}]
        with patch('sidequestor.job_path.find_agent', return_value='/bin/codex'), \
                patch.object(readiness, 'preflight') as preflight, \
                patch.object(readiness, 'slack_gate', return_value='Slack access could not be verified.') as gate:
            self.assertEqual(tick.worker_preflight(t, 'quest-test', worker, slack), 'Slack access could not be verified.')
            self.assertIsNone(tick.worker_preflight(t, 'quest-test', worker, schedule))
        preflight.assert_not_called()
        gate.assert_called_once()
        self.assertEqual(gate.call_args.args[1], 'codex')  # read through the global record
        # The global worker keeps the unchanged preflight.
        with patch('sidequestor.job_path.find_agent', return_value='/bin/codex'), \
                patch.object(readiness, 'preflight', return_value=None) as preflight:
            tick.worker_preflight(t, 'quest-test', tick._global_worker(t), slack)
        preflight.assert_called_once()

    def test_stored_effort_the_agent_cannot_use_is_logged(self):
        self.quest(worker={'effort': 'none'})
        t, calls, logs, _ = self.tick(agent='claude')
        self.dispatch(t)
        self.assertNotIn('YAAS_CLAUDE_EFFORT', self.agent_call(calls)[1].get('env', {}))
        self.assertTrue(any(line.startswith('WORKER EFFORT IGNORED') for line in logs))


class AgentReadinessTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        patcher = patch.dict(os.environ, {'YAAS_CONFIG_HOME': str(Path(self.temp.name) / 'config')})
        patcher.start(); self.addCleanup(patcher.stop)
        self.ws = init_workspace(Path(self.temp.name) / 'workspace')
        self.env = {'HOME': self.temp.name, 'PATH': '/usr/bin:/bin'}

    def test_missing_binary_is_not_ready(self):
        with patch('sidequestor.job_path.find_agent', return_value=None):
            self.assertIn('not installed', readiness.agent_ready(self.ws, 'claude', self.env))

    def test_auth_result_is_cached_per_agent_and_separate_from_global_record(self):
        binary = Path(self.temp.name) / 'claude'; binary.write_text('')
        with patch.object(readiness, 'auth_status', return_value=('error', 'AI account is not connected. Run sq setup.')) as status:
            for _ in range(2):
                self.assertIn('not connected', readiness.agent_ready(self.ws, 'claude', self.env, binary=str(binary)))
        status.assert_called_once()
        self.assertEqual(readiness.read_state(self.ws), {})  # global record untouched
        readiness.forget_agent(self.ws, 'claude')
        with patch.object(readiness, 'auth_status', return_value=('unknown', None)):
            self.assertIsNone(readiness.agent_ready(self.ws, 'claude', self.env, binary=str(binary)))

    def test_proven_dispatch_failure_is_held_over_an_inconclusive_probe(self):
        binary = Path(self.temp.name) / 'codex'; binary.write_text('')
        env = {**self.env, 'OPENAI_API_KEY': 'expired'}  # status probe is inconclusive
        held = readiness.record_agent_failure(self.ws, 'codex', env, '401 Unauthorized: invalid api key',
                                              trusted_cli=True, binary=str(binary))
        self.assertIn('could not authenticate', held)
        with patch.object(readiness, 'auth_status', return_value=('unknown', None)) as status:
            self.assertEqual(readiness.agent_ready(self.ws, 'codex', env, binary=str(binary)), held)
        status.assert_not_called()
        # A new credential (new fingerprint) is checked afresh.
        with patch.object(readiness, 'auth_status', return_value=('unknown', None)):
            self.assertIsNone(readiness.agent_ready(self.ws, 'codex', {**env, 'OPENAI_API_KEY': 'new'}, binary=str(binary)))
        # Model output quoting an auth error is not CLI evidence: nothing is held.
        self.assertIsNone(readiness.record_agent_failure(self.ws, 'codex', env, 'invalid api key',
                                                         trusted_cli=False, binary=str(binary)))
        with patch.object(readiness, 'auth_status', return_value=('unknown', None)) as status:
            self.assertIsNone(readiness.agent_ready(self.ws, 'codex', env, binary=str(binary)))
        status.assert_called_once()
        self.assertEqual(readiness.read_state(self.ws), {})

    def test_held_failure_is_specific_to_model_and_effort(self):
        binary = Path(self.temp.name) / 'codex'; binary.write_text('')
        base = {**self.env, 'YAAS_CODEX_MODEL': 'm1', 'YAAS_CODEX_EFFORT': 'high'}
        held = readiness.record_agent_failure(self.ws, 'codex', base, 'unrecognized model m1',
                                              trusted_cli=True, binary=str(binary))
        self.assertTrue(held)
        with patch.object(readiness, 'auth_status', return_value=('ok', None)):
            self.assertEqual(readiness.agent_ready(self.ws, 'codex', base, binary=str(binary)), held)
            self.assertIsNone(readiness.agent_ready(self.ws, 'codex', {**base, 'YAAS_CODEX_MODEL': 'm2'}, binary=str(binary)))
            self.assertIsNone(readiness.agent_ready(self.ws, 'codex', {**base, 'YAAS_CODEX_EFFORT': 'low'}, binary=str(binary)))

    def test_slack_gate_reads_the_global_record_without_touching_auth(self):
        binary = Path(self.temp.name) / 'codex'; binary.write_text('')
        self.assertIsNone(readiness.slack_gate(self.ws, 'codex', str(binary), self.env))
        readiness.save_state(self.ws, 'codex', str(binary), self.env, 'AI account is not connected.')
        readiness.save_state(self.ws, 'codex', str(binary), self.env, readiness.SLACK_ACCESS_ERROR, scope='slack')
        with patch.object(readiness, 'slack_helper_ready') as probe:
            self.assertEqual(readiness.slack_gate(self.ws, 'codex', str(binary), self.env), readiness.SLACK_ACCESS_ERROR)
        probe.assert_not_called()  # recent: no re-probe
        self.assertEqual(readiness.read_state(self.ws)['blocked'], 'AI account is not connected.')


class SetWorkerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.meta = self.root / 'state/quests/active/quest-demo/meta.json'
        self.meta.parent.mkdir(parents=True)
        self.original = {'title': 'Demo', 'status': 'active', 'allow_send': False, 'custom': {'keep': 1}}
        self.meta.write_text(json.dumps(self.original))

    def read(self):
        return json.loads(self.meta.read_text())

    def test_set_replace_and_clear_are_audited(self):
        result = quest_worker.set_worker(self.root, 'quest-demo', {'worker': {'agent': 'claude', 'effort': 'high'}})
        self.assertEqual(result['worker'], {'agent': 'claude', 'effort': 'high'})
        meta = self.read()
        self.assertEqual(meta['worker'], {'agent': 'claude', 'effort': 'high'})
        self.assertEqual(meta['custom'], {'keep': 1})
        self.assertEqual(meta['worker_changes'][0]['previous'], None)
        self.assertEqual(meta['worker_changes'][0]['source'], 'dashboard')
        quest_worker.set_worker(self.root, 'quest-demo', {'worker': {'agent': 'claude', 'effort': 'high'}})
        self.assertEqual(len(self.read()['worker_changes']), 1)  # no-op is not audited
        quest_worker.set_worker(self.root, 'quest-demo', {'clear': True, 'expected': {'agent': 'claude', 'effort': 'high'}})
        meta = self.read()
        self.assertNotIn('worker', meta)
        self.assertEqual(meta['worker_changes'][-1]['worker'], None)
        self.assertEqual(len(meta['worker_changes']), 2)

    def test_merge_keeps_other_fields_and_empty_removes_one(self):
        quest_worker.set_worker(self.root, 'quest-demo', {'worker': {'agent': 'codex', 'model': 'm1'}})
        quest_worker.set_worker(self.root, 'quest-demo', {'worker': {'effort': 'none'}, 'merge': True})
        self.assertEqual(self.read()['worker'], {'agent': 'codex', 'model': 'm1', 'effort': 'none'})
        quest_worker.set_worker(self.root, 'quest-demo', {'worker': {'model': ''}, 'merge': True})
        self.assertEqual(self.read()['worker'], {'agent': 'codex', 'effort': 'none'})
        with self.assertRaises(ValueError):  # merged result is validated as a whole
            quest_worker.set_worker(self.root, 'quest-demo', {'worker': {'agent': 'claude'}, 'merge': True})

    def test_invalid_input_is_rejected_without_writing(self):
        original = self.meta.read_bytes()
        for payload in ({'worker': {'agent': 'gpt'}}, {'worker': {'model': 'x' * 200}},
                        {'worker': {'effort': 'ultra'}}, {'worker': 'codex'}, {},
                        {'clear': 'yes'}, {'clear': True, 'worker': {'agent': 'codex'}},
                        {'worker': {'agent': 'codex'}, 'extra': 1}, {'merge': True}):
            with self.subTest(payload=payload), self.assertRaises(ValueError):
                quest_worker.set_worker(self.root, 'quest-demo', payload)
        self.assertEqual(self.meta.read_bytes(), original)

    def test_effort_validated_against_workspace_agent(self):
        (self.root / '.env').write_text('SIDEQUESTOR_AGENT=claude\n')
        with self.assertRaises(ValueError):
            quest_worker.set_worker(self.root, 'quest-demo', {'worker': {'effort': 'none'}})
        quest_worker.set_worker(self.root, 'quest-demo', {'worker': {'effort': 'max'}})
        self.assertEqual(self.read()['worker'], {'effort': 'max'})

    def test_invalid_stored_override_can_be_replaced_or_cleared(self):
        self.meta.write_text(json.dumps({**self.original, 'worker': {'agent': 'gpt-9'}}))
        quest_worker.set_worker(self.root, 'quest-demo', {'clear': True})
        meta = self.read()
        self.assertNotIn('worker', meta)
        self.assertEqual(meta['worker_changes'][-1]['previous'], {'agent': 'gpt-9'})
        self.meta.write_text(json.dumps({**self.original, 'worker': 'codex'}))
        quest_worker.set_worker(self.root, 'quest-demo', {'worker': {'agent': 'codex'}})
        self.assertEqual(self.read()['worker'], {'agent': 'codex'})

    def test_lock_compare_and_set_and_paths(self):
        with file_lock(self.root / 'logs/triage.lock'):
            with self.assertRaises(quest_worker.WorkerConflict):
                quest_worker.set_worker(self.root, 'quest-demo', {'worker': {'agent': 'codex'}})
        with self.assertRaises(quest_worker.WorkerConflict):
            quest_worker.set_worker(self.root, 'quest-demo', {'worker': {'agent': 'codex'},
                                                              'expected': {'agent': 'claude'}})
        self.assertNotIn('worker', self.read())
        for qid in ('../quest-demo', '..', '', '/etc', 'quest-demo/..'):
            with self.subTest(qid=qid), self.assertRaises(ValueError):
                quest_worker.set_worker(self.root, qid, {'worker': {'agent': 'codex'}})
        with self.assertRaises(FileNotFoundError):
            quest_worker.set_worker(self.root, 'quest-missing', {'worker': {'agent': 'codex'}})
        self.meta.write_text(json.dumps({**self.original, 'status': 'completed'}))
        with self.assertRaises(ValueError):
            quest_worker.set_worker(self.root, 'quest-demo', {'worker': {'agent': 'codex'}})
        self.meta.unlink()
        outside = self.root / 'outside.json'; outside.write_text(json.dumps(self.original))
        self.meta.symlink_to(outside)
        with self.assertRaises(ValueError):
            quest_worker.set_worker(self.root, 'quest-demo', {'worker': {'agent': 'codex'}})
        self.assertNotIn('worker', json.loads(outside.read_text()))


class CliRoundTripTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        patcher = patch.dict(os.environ, {'YAAS_CONFIG_HOME': str(Path(self.tmp.name) / 'config'),
                                          'SIDEQUESTOR_CONFIG_HOME': str(Path(self.tmp.name) / 'config')})
        patcher.start(); self.addCleanup(patcher.stop)
        self.ws = init_workspace(Path(self.tmp.name) / 'workspace')
        self.meta = self.ws.root / 'state/quests/active/quest-demo/meta.json'
        self.meta.parent.mkdir(parents=True, exist_ok=True)
        self.meta.write_text(json.dumps({'title': 'Demo', 'status': 'active'}))

    def sq(self, *args):
        from sidequestor import cli
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            try:
                code = cli.main(['--workspace', str(self.ws.root), 'quest', 'set-worker', 'quest-demo', *args])
            except SystemExit as exc:
                code = exc.code
        return code

    def test_set_worker_round_trip(self):
        self.assertEqual(self.sq('--agent', 'claude', '--model', 'claude-opus-5-5'), 0)
        self.assertEqual(json.loads(self.meta.read_text())['worker'], {'agent': 'claude', 'model': 'claude-opus-5-5'})
        self.assertEqual(self.sq('--effort', 'high'), 0)
        self.assertEqual(json.loads(self.meta.read_text())['worker'],
                         {'agent': 'claude', 'model': 'claude-opus-5-5', 'effort': 'high'})
        self.assertEqual(self.sq('--model', ''), 0)
        self.assertEqual(json.loads(self.meta.read_text())['worker'], {'agent': 'claude', 'effort': 'high'})
        self.assertNotEqual(self.sq('--effort', 'none'), 0)  # invalid for claude
        self.assertNotEqual(self.sq('--agent', 'gpt'), 0)
        self.assertNotEqual(self.sq(), 0)
        self.assertNotEqual(self.sq('--clear', '--agent', 'codex'), 0)
        self.assertEqual(self.sq('--clear'), 0)
        meta = json.loads(self.meta.read_text())
        self.assertNotIn('worker', meta)
        self.assertEqual([c['source'] for c in meta['worker_changes']], ['cli'] * 4)

    def test_cli_refuses_while_triage_runs(self):
        with file_lock(self.ws.root / 'logs/triage.lock'):
            self.assertNotEqual(self.sq('--agent', 'codex'), 0)
        self.assertNotIn('worker', json.loads(self.meta.read_text()))


class WorkerHTTPTests(unittest.TestCase):
    from test_dashboard_theme import ThemeHTTPTests as _HTTPFixture
    setUp = _HTTPFixture.setUp
    shutdown = _HTTPFixture.shutdown
    request = _HTTPFixture.request

    def post(self, payload, quest='quest-demo'):
        import http.client
        connection = http.client.HTTPConnection('127.0.0.1', self.server.server_port, timeout=3)
        headers = {'Content-Type': 'application/json'}
        if self.cookie:
            headers['Cookie'] = self.cookie
        connection.request('POST', f'/api/quest/{quest}/worker', json.dumps(payload), headers)
        response = connection.getresponse()
        raw = response.read()
        try:
            body = json.loads(raw or b'{}')
        except ValueError:
            body = {'raw': raw}
        result = (response.status, body)
        connection.close()
        return result

    def test_endpoint_validates_locks_and_projects_the_worker(self):
        meta = self.root / 'state/quests/active/quest-demo/meta.json'
        meta.parent.mkdir(parents=True)
        meta.write_text('{"status":"active","title":"Demo"}')
        (self.root / '.env').write_text('SIDEQUESTOR_AGENT=codex\nSIDEQUESTOR_CODEX_MODEL=gpt-6.1-sol\n')
        payload = {'worker': {'agent': 'claude', 'effort': 'max'}, 'expected': None}
        self.assertEqual(self.post(payload)[0], 403)
        _, headers, _ = self.request('/')
        self.cookie = headers['Set-Cookie'].split(';')[0]
        self.assertEqual(self.post({'worker': {'agent': 'gpt'}})[0], 400)
        self.assertEqual(self.post(payload, quest='quest-missing')[0], 404)
        status, body = self.post(payload)
        self.assertEqual((status, body['worker']), (200, {'agent': 'claude', 'effort': 'max'}))
        self.assertEqual(self.post(payload)[0], 409)  # stale expected value
        status, _, raw = self.request('/api/quest/quest-demo')
        worker = json.loads(raw)['worker']
        self.assertEqual(worker['configured'], {'agent': 'claude', 'effort': 'max'})
        self.assertEqual(worker['effective']['agent'], 'claude')
        self.assertEqual(worker['global']['agent'], 'codex')
        self.assertEqual(worker['global']['model'], 'gpt-6.1-sol')
        self.assertIsNone(worker['fallback'])
        (self.root / 'state/triage').mkdir(parents=True, exist_ok=True)
        (self.root / 'state/triage/worker-fallback.json').write_text(json.dumps({'quest-demo': {
            'ts': '2026-12-03T00:00:00Z', 'requested_agent': 'claude', 'used_agent': 'codex',
            'reason': 'not installed'}}))
        worker = json.loads(self.request('/api/quest/quest-demo')[2])['worker']
        self.assertEqual(worker['fallback']['used_agent'], 'codex')
        from sidequestor.workspace import file_lock as lock
        with lock(self.root / 'logs/triage.lock'):
            self.assertEqual(self.post({'clear': True})[0], 409)
        self.assertEqual(self.post({'clear': True})[0], 200)
        self.assertNotIn('worker', json.loads(meta.read_text()))


class DashboardChipTests(unittest.TestCase):
    def test_chip_rendering_node_harness(self):
        root = Path(__file__).resolve().parents[1]
        result = subprocess.run(['node', str(root / 'tests/dashboard_quest_worker.cjs')], cwd=root,
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('dashboard quest worker: ok', result.stdout)


if __name__ == '__main__':
    unittest.main()
