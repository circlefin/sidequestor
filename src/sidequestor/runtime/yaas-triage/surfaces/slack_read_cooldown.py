"""Small persisted Slack MCP read cooldown; never changes queue items or cursors."""
from __future__ import annotations

from datetime import timezone
from email.utils import parsedate_to_datetime
import fcntl
import json
import logging
import math
import os
from pathlib import Path
import sys
import tempfile
import time

# Also imported directly by the stand-alone Slack surface.
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
try:
    from checkers import read_pacing
finally:
    sys.path.pop(0)

workspace_root = read_pacing.workspace_root

FALLBACK_SECONDS = 60
DEFAULT_SPACING_MS = read_pacing.DEFAULT_MS["SLACK"]
SEARCH_TOOL = 'slack_search_public_and_private'
PRIORITY_WAIT_SECONDS = 2.5  # Leave room for a full 2s slot within the 5s limit.
QUEUES = {"slack_read_thread": "SLACK_THREAD", "slack_read_channel": "SLACK_CHANNEL",
          SEARCH_TOOL: "SLACK_SEARCH"}
READ_TOOLS = frozenset(QUEUES)


def retry_seconds(headers, now):
    """Honor positive provider deadlines, with a fallback for unusable headers."""
    value = next((str(v).strip() for k, v in (headers or {}).items()
                  if str(k).lower() == 'retry-after'), '')
    try:
        seconds = float(value)
    except ValueError:
        try:
            date = parsedate_to_datetime(value)
            if date.tzinfo is None:
                date = date.replace(tzinfo=timezone.utc)
            seconds = date.timestamp() - now
        except (ValueError, TypeError, OverflowError):
            return FALLBACK_SECONDS
    return seconds if math.isfinite(seconds) and seconds > 0 and math.isfinite(now + seconds) and now + seconds < 253402300799 else FALLBACK_SECONDS


def _path(root, tool=None):
    if tool is not None:
        if tool not in READ_TOOLS:
            raise ValueError("unsupported read method")
        return Path(root) / 'state/triage' / f'{tool}.deadline.json'
    return Path(root) / 'state/triage/slack-read-cooldown.json'


def read_deadline(root, now=None, *, tool=None):
    if root is None:
        return 0.0
    now = time.time() if now is None else now
    path = _path(root, tool)
    deadline = 0.0
    try:
        data = json.loads(path.read_text())
        saved = float(data['retry_at'])
        if not math.isfinite(saved) or saved >= 253402300799:
            raise ValueError('non-finite deadline')
        if saved > now:
            deadline = saved
    except FileNotFoundError:
        pass
    except (OSError, ValueError, TypeError, KeyError):
        logging.getLogger(__name__).warning('Ignoring unreadable Slack read cooldown')
    # A suspended writer may keep the JSON lock. Each contending writer
    # publishes its own deadline so an older writer cannot shorten it.
    try:
        for marker in path.with_suffix('.pending').iterdir():
            try:
                until = float(marker.name)
            except ValueError:
                continue
            if now < until < 253402300799:
                deadline = max(deadline, until)
            elif until <= now:
                try:
                    marker.unlink(missing_ok=True)
                except OSError:
                    pass
    except FileNotFoundError:
        pass
    except OSError:
        logging.getLogger(__name__).warning('Could not read pending Slack cooldowns')
    return deadline


def record_cooldown(root, headers, now=None, *, tool=None):
    now = time.time() if now is None else now
    deadline = now + retry_seconds(headers, now)
    if root is None:
        return deadline
    path = _path(root, tool)
    temporary = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.with_suffix('.lock').open('a') as lock:
            try:
                read_pacing.lock_until(lock, fcntl.LOCK_EX, time.monotonic() + 0.1)
            except TimeoutError:
                pending = path.with_suffix('.pending')
                pending.mkdir(exist_ok=True)
                (pending / str(deadline)).touch(mode=0o600)
                return max(deadline, read_deadline(root, now, tool=tool))
            deadline = max(deadline, read_deadline(root, now, tool=tool))
            fd, temporary = tempfile.mkstemp(prefix='.slack-cooldown-', dir=path.parent)
            with os.fdopen(fd, 'w') as output:
                json.dump({'retry_at': deadline}, output)
                output.write('\n')
            os.replace(temporary, path)
            temporary = None
    except OSError:
        logging.getLogger(__name__).warning('Could not persist Slack read cooldown')
    finally:
        if temporary:
            try:
                os.unlink(temporary)
            except OSError:
                pass
    return deadline


def detail(deadline, now=None):
    from datetime import datetime
    now = time.time() if now is None else now
    return 'slack ratelimited; read queue held; ' + json.dumps({
        'retry_after_seconds': max(0, math.ceil(deadline - now)),
        'retry_at': deadline,
        'retry_at_utc': datetime.fromtimestamp(deadline, timezone.utc).isoformat(),
    })


def acquire(root, tool):
    """Return a provider or local deferral deadline, or zero to start a request.

    One workspace owns a single Slack installation. Separate lock files ensure
    a slow thread read never monopolises the channel or search budget.
    """
    if root is None:
        return 0
    if tool not in QUEUES:
        raise ValueError("unsupported read method")
    spacing_ms = read_pacing.spacing_ms(QUEUES[tool])
    if spacing_ms == 0:
        return read_deadline(root, tool=tool)
    spacing = spacing_ms / 1000
    path = _path(root, tool).with_suffix('.slot')
    path.parent.mkdir(parents=True, exist_ok=True)
    if tool != SEARCH_TOOL:
        return _take_slot(root, tool, path, spacing)

    # Shared locks advertise waiting reactions across processes. Closing the
    # descriptor (including on a crash) withdraws the request before network I/O.
    with path.with_suffix('.priority').open('a') as priority:
        if os.environ.get('SQ_REACTION_SEARCH') == '1':
            expires = time.monotonic() + read_pacing.MAX_WAIT
            try:
                read_pacing.lock_until(priority, fcntl.LOCK_SH, expires)
            except TimeoutError:
                return time.time() + spacing
            return _take_slot(root, tool, path, spacing, expires=expires)
        return _take_slot(root, tool, path, spacing, priority)


def _reaction_waiting(priority):
    try:
        fcntl.flock(priority, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    fcntl.flock(priority, fcntl.LOCK_UN)
    return False


def _take_slot(root, tool, path, spacing, priority=None, *, expires=None):
    def should_yield(elapsed):
        return priority is not None and elapsed < PRIORITY_WAIT_SECONDS and _reaction_waiting(priority)

    return read_pacing.take_slot(path, spacing, deadline=lambda: read_deadline(root, tool=tool),
                                 yield_to_priority=should_yield,
                                 max_wait=read_pacing.MAX_WAIT if expires is None else expires - time.monotonic())
