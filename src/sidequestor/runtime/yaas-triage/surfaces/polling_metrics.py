"""Optional, per-sweep aggregate metrics. Never serialize provider text or identifiers."""
import collections
from contextlib import contextmanager
import json
import os
from pathlib import Path
import tempfile
import time


def reaction_reason(code, stderr):
    if code != 4:
        return {1: 'auth', 2: 'error', 3: 'bad_args'}.get(code, 'failed')
    text = (stderr or '').lower()
    for cause, patterns in (
        ('deferred', ('local cooldown',)),
        ('throttle', ('http 429', 'ratelimited', 'rate_limited', 'rate limit')),
        ('timeout', ('timed out', 'timeout')),
        ('server', ('http 50', 'service_unavailable')),
        ('network', ('urlerror', 'connection refused', 'dns', 'connection reset')),
    ):
        if any(pattern in text for pattern in patterns):
            return cause
    return 'transient'


def record(tool, outcome, cursor, elapsed, credential, transport):
    path = os.environ.get("SQ_READ_METRICS")
    if not path or not Path(path).name.startswith('.sq-meter-'):
        return
    try:
        row = json.dumps([tool, outcome, bool(cursor), elapsed, credential, transport])
        fd = os.open(path, os.O_APPEND | os.O_WRONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        try:
            os.write(fd, (row + '\n').encode())
        finally:
            os.close(fd)
    except OSError:
        pass


class Sweep:
    def __init__(self, env, directory):
        self.start = time.monotonic()
        self.env = env
        self.file = None
        try:
            self.file = tempfile.NamedTemporaryFile(dir=directory, prefix='.sq-meter-', buffering=0)
            env['SQ_READ_METRICS'] = self.file.name
        except OSError:
            pass

    def finish(self, rows):
        self.env.pop('SQ_READ_METRICS', None)
        methods = collections.defaultdict(collections.Counter)
        slack = [r for r in rows if str(r.get('type')).startswith('slack_')]
        verified = sum(r.get('status') in ('dirty', 'ok') and r.get('complete') is not False for r in slack)
        lost = self.file is None
        if self.file:
            try:
                with self.file as stream:
                    stream.seek(0)
                    for line in stream:
                        try:
                            tool, result, cursor, ms, auth, network = json.loads(line)
                            if tool not in ('slack_read_channel', 'slack_read_thread', 'slack_search_public_and_private'):
                                continue
                            if result not in ('ok','auth','error','bad_args','deferred','throttle','timeout','server','network','transient'):
                                continue
                            if not all(type(x) is int and x >= 0 for x in (ms, auth, network)):
                                continue
                            methods[tool].update({result: 1, 'continuations': int(bool(cursor)),
                                                  'elapsed_ms': ms, 'credential_ms': auth, 'transport_ms': network})
                        except (ValueError, TypeError):
                            lost = True
            except OSError:
                lost = True
        return dict(event='polling_summary', methods=dict(methods), verified=verified,
                    watch_rows=len(slack), metrics_incomplete=lost,
                    phase_ms=round(1000 * (time.monotonic() - self.start)))


@contextmanager
def measure(t):
    t.env.pop('SQ_READ_METRICS', None)
    if t.env.get('SIDEQUESTOR_POLL_METRICS') != '1':
        yield
        return
    meter = Sweep(t.env, t.manifest_dir)
    try:
        yield
    finally:
        t.event(meter.finish(t.results))
