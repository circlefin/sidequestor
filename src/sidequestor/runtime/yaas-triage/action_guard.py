"""Serialize supported writes by actual destination. No message bodies on disk."""
from contextlib import contextmanager, ExitStack
import fcntl
import hashlib
import json
import os
from pathlib import Path
import time


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def publish(path, data):
    tmp = path.with_suffix(f".{os.getpid()}.tmp")
    with tmp.open("w") as out:
        json.dump(data, out)
        out.flush()
        os.fsync(out.fileno())
    os.replace(tmp, path)


@contextmanager
def writing(workspace, destination, action, approval=None):
    """Record intent before calling the provider. Exceptions leave an uncertain receipt."""
    group = os.environ.get("SQ_GROUP_ID")
    if os.environ.get("SQ_RUN_ID") and not group:
        raise SystemExit("Missing dispatch group. Write withheld.")
    if not group:
        yield lambda *_: None
        return
    root = Path(workspace) / "state/triage/actions"
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    key = digest([destination, action])
    locks = {digest(destination)}
    receipts = [root / (key + ".json")]
    if approval:
        ident = digest(["approval", approval])
        locks.add(ident)
        receipts.append(root / (ident + ".json"))
    with ExitStack() as stack:
        for name in sorted(locks):
            lock = stack.enter_context((root / (name + ".lock")).open("a"))
            fcntl.flock(lock, fcntl.LOCK_EX)
        generation = os.environ.get("SQ_ACTION_GENERATION", group)
        for path in receipts:
            if path.exists():
                old = json.loads(path.read_text())
                if (old.get("state") != "confirmed" or old.get("group") == group
                        or old.get("generation") == generation or path != receipts[0]):
                    raise SystemExit(f"Duplicate or uncertain write held. Inspect receipt {path.name} and provider before retrying.")
        record = dict(group=group, generation=generation, state="pending",
                      run_id=os.environ.get("SQ_RUN_ID"), created=time.time(),
                      receipt_keys=[p.stem for p in receipts])
        for path in receipts:
            publish(path, record)

        def finish(state="confirmed"):
            for path in receipts:
                if state == "rejected":
                    path.unlink()
                elif state == "confirmed":
                    publish(path, dict(record, state=state))
        yield finish


def reconcile(workspace, key, run_id):
    """Archive the pending attempt only after the operator verified non-delivery."""
    if len(key) != 64 or any(c not in "0123456789abcdef" for c in key):
        raise ValueError("Invalid receipt key")
    with (workspace / "logs/triage.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        root = workspace / "state/triage/actions"
        record = json.loads((root / (key + ".json")).read_text())
        if record.get("run_id") != run_id or record.get("state") != "pending":
            raise ValueError("Only a matching pending receipt may be released")
        paths = []
        for item in record["receipt_keys"]:
            if len(item) != 64 or any(c not in "0123456789abcdef" for c in item):
                raise ValueError("Invalid receipt key")
            path = root / (item + ".json")
            if json.loads(path.read_text()) != record:
                raise ValueError("Receipt set changed")
            paths.append(path)
        for path in paths:
            path.rename(path.with_suffix(".resolved-" + str(time.time_ns())))


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(description="Release a confirmed non-delivery")
    parser.add_argument("workspace", type=Path)
    parser.add_argument("key")
    parser.add_argument("run_id")
    parser.add_argument("--verified-not-sent", action="store_true", required=True)
    args = parser.parse_args()
    reconcile(args.workspace, args.key, args.run_id)
