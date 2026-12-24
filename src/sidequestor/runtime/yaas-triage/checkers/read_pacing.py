"""Minimum gaps between checker reads, shared by all readers of one workspace."""
import fcntl
import os
from pathlib import Path
import time

DEFAULT_MS = {
    "SLACK": 1300, "GITHUB": 1000, "JIRA": 250, "NOTION": 350,
    "GMAIL": 0, "TELEGRAM": 0, "X": 0,
}
SLACK_QUEUES = ("SLACK_THREAD", "SLACK_CHANNEL", "SLACK_SEARCH")
MAX_MS = 2000
MAX_WAIT = 5


def setting(queue):
    return f"SIDEQUESTOR_{queue}_READ_SPACING_MS"


def spacing_ms(queue, env=None):
    env = os.environ if env is None else env
    fallback = spacing_ms("SLACK", env) if queue in SLACK_QUEUES else DEFAULT_MS[queue]
    try:
        value = int(env.get(setting(queue), fallback))
    except (TypeError, ValueError):
        return fallback
    return value if 0 <= value <= MAX_MS else fallback


def workspace_root():
    value = os.environ.get("SIDEQUESTOR_WORKSPACE") or os.environ.get("YAAS_WORKSPACE")
    if value:
        root = Path(value).expanduser()
        if root.is_dir():
            return root
    return None


def lock_until(handle, mode, expires):
    """A suspended peer must not hold a checker past its wait budget."""
    while True:
        try:
            fcntl.flock(handle, mode | fcntl.LOCK_NB)
            return
        except BlockingIOError:
            remaining = expires - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("read queue lock busy") from None
            time.sleep(min(0.02, remaining))


def take_slot(path, spacing, *, deadline=None, yield_to_priority=None, max_wait=MAX_WAIT):
    """Return zero on admission or a wall-clock retry time. Never sleep under lock."""
    start = time.monotonic()
    expires = start + max_wait
    while True:
        with path.open("a+") as slot:
            try:
                lock_until(slot, fcntl.LOCK_EX, expires)
            except TimeoutError:
                return time.time() + spacing
            until = deadline() if deadline else 0
            if until:
                return until
            if time.monotonic() >= expires:
                return time.time() + spacing
            slot.seek(0)
            try:
                wait = float(slot.read()) - time.monotonic()
            except ValueError:
                wait = 0
            # Ignore stale monotonic timestamps from a previous boot.
            if not 0 < wait <= MAX_MS / 1000:
                if yield_to_priority and yield_to_priority(time.monotonic() - start):
                    wait = 0.05
                else:
                    slot.seek(0)
                    slot.truncate()
                    slot.write(str(time.monotonic() + spacing))
                    slot.flush()
                    return 0
        if time.monotonic() + wait > expires:
            return time.time() + wait
        time.sleep(wait)


def before_read(queue, transient, *, max_wait=MAX_WAIT):
    """Apply pacing at each CLI/bridge call, including subsequent pages."""
    spacing = spacing_ms(queue) / 1000
    if not spacing:
        return
    root = workspace_root()
    if root is None:
        return
    path = root / "state/triage" / f"{queue.lower()}_read.slot"
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        if take_slot(path, spacing, max_wait=min(max_wait, MAX_WAIT)):
            raise transient(f"{queue} read deferred by local pacing")
    except OSError as exc:
        raise transient(f"{queue} read pacing unavailable") from exc
