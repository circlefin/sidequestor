"""Offline concurrency comparison using the real check phase and a synthetic adapter."""
import json
from pathlib import Path
import sys
import tempfile
import time
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1] / "src/sidequestor/runtime/yaas-triage"
sys.path.insert(0, str(ROOT))
import tick


def replay(slots):
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        qids = [f'quest-{i}' for i in range(16)]
        for i, qid in enumerate(qids):
            (root / qid).mkdir()
            watches = [dict(watch_id=f'watch-{i:02x}-{n}', type=kind, channel_id='C1',
                            thread_ts='100.000000', last_checked_ts=str(10+i))
                       for n,kind in enumerate(('slack_thread','slack_channel'))]
            (root / qid / 'watch.json').write_text(json.dumps({'watches':watches}))
        t = SimpleNamespace(quests_dir=root, script_dir=ROOT, results=[], max_parallel=slots,
                            env={'SIDEQUESTOR_SLACK_RATE_COORDINATION':'1'}, slack_checkers_enabled=False,
                            checker_health_json={}, unacked_file=root/'unacked', now_ts=200,
                            unacked_promote=3, error_promote=3, _read_json=tick.Tick._read_json,
                            cfg=SimpleNamespace(checker_enabled=lambda _:True))
        t.py = lambda *a: tick.Tick.py(t,*a)

        def run(argv):
            time.sleep(.04)
            e = json.loads(argv[-1])
            i = int(e['last_checked_ts'])-10
            result = dict(outcome='clean',complete=True,count=0)
            if e['type']=='slack_thread':
                if i==0:
                    result.update(outcome='ratelimited',preview='slack ratelimited')
                elif i==1:
                    result.update(outcome='ratelimited',preview='network')
                elif i==2:
                    result.update(outcome='hold',complete=False)
                else:
                    result.update(outcome='dirty',count=1,advance_to='105.000000')
            return SimpleNamespace(stdout=json.dumps(result))

        t.run = run
        start = time.monotonic()
        tick.check_phase(t,qids,[root/q for q in qids],set(),set())
        return round(time.monotonic()-start,3), t.results


if __name__ == '__main__':
    for slots in range(1,5):
        elapsed, rows = replay(slots)
        if slots==1:
            baseline = rows
            assert any(r['qid']=='quest-0' and r.get('type')=='slack_channel' for r in rows)
            assert any(r['status']=='hold' for r in rows)
        assert rows==baseline
        print(slots, elapsed, 'seconds',len(rows),'rows')
