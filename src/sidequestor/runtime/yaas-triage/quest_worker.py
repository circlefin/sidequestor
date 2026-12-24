"""Optional per-quest worker selection: meta.json `worker: {agent, model, effort}`.

Every field is optional. A missing field inherits the workspace's global `.env`
(`SIDEQUESTOR_AGENT` / `SIDEQUESTOR_<AGENT>_MODEL` / `SIDEQUESTOR_<AGENT>_EFFORT`, which
reach the runtime as `YAAS_*`). A quest without a `worker` field dispatches exactly as
before: `worker_env` returns an unchanged copy of the tick environment.

This module is pure apart from `set_worker`, which mirrors
`dashboard_permissions.set_send_permission`: it holds the triage lock, validates input
and records an audit entry in the same atomic metadata write.
"""
from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
import re

AGENTS = ("claude", "codex", "cursor")
DEFAULT_AGENT = "codex"  # tick.py's fallback when YAAS_AGENT is unset
# Mirrors dispatch-agent.sh: Codex validates its effort list; Claude passes --effort;
# Cursor exposes no effort flag through Sidequestor.
EFFORTS = {
    "claude": ("low", "medium", "high", "xhigh", "max"),
    "codex": ("none", "low", "medium", "high", "xhigh", "max"),
    "cursor": (),
}
ALL_EFFORTS = tuple(dict.fromkeys(e for values in EFFORTS.values() for e in values))
# What dispatch-agent.sh uses when the model variable is empty (display only).
RUNTIME_MODEL_FALLBACK = {"claude": "opus", "codex": "", "cursor": ""}
MODEL_MAX = 100
_MODEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/@+\[\]-]{0,%d}" % (MODEL_MAX - 1))
_QUEST_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,159}")
FIELDS = ("agent", "model", "effort")
HISTORY_MAX = 50


class WorkerConflict(ValueError):
    pass


def _text(value, field):
    if value is None:
        return ""
    if not isinstance(value, str):
        raise ValueError(f"worker {field} must be a string")
    return value.strip()


def validate(worker, inherited_agent=None) -> dict:
    """Return the normalised override (only non-empty fields) or raise ValueError.

    `inherited_agent` is the global agent a quest without its own `agent` will run; an
    effort is checked against it so an unsupported combination is rejected on write
    rather than silently dropped at dispatch."""
    if worker is None:
        return {}
    if not isinstance(worker, dict):
        raise ValueError("worker must be an object")
    unknown = sorted(set(worker) - set(FIELDS))
    if unknown:
        raise ValueError(f"unknown worker field(s): {', '.join(unknown)}")
    agent = _text(worker.get("agent"), "agent").lower()
    model = _text(worker.get("model"), "model")
    effort = _text(worker.get("effort"), "effort").lower()
    if agent and agent not in AGENTS:
        raise ValueError(f"worker agent must be one of: {', '.join(AGENTS)}")
    if model and (len(model) > MODEL_MAX or not _MODEL.fullmatch(model)):
        raise ValueError(f"worker model must be at most {MODEL_MAX} characters of letters, "
                         "digits and . _ - : / @ + [ ]")
    if effort:
        target = agent or (inherited_agent if inherited_agent in EFFORTS else None)
        allowed = EFFORTS[target] if target else ALL_EFFORTS
        if not allowed:
            raise ValueError(f"{target} does not support a reasoning effort setting")
        if effort not in allowed:
            raise ValueError(f"worker effort must be one of: {', '.join(allowed)}")
    return {k: v for k, v in (("agent", agent), ("model", model), ("effort", effort)) if v}


def sanitize(worker):
    """Lenient read for dispatch: (clean override, problem or None).

    A hand-edited invalid `worker` must never stop a quest from dispatching; it is
    ignored (the quest inherits the global worker) and the problem is logged.
    """
    try:
        return validate(worker), None
    except ValueError as exc:
        return {}, str(exc)


def global_agent(env) -> str:
    return str(env.get("YAAS_AGENT") or DEFAULT_AGENT)


def _key(agent, field):
    return f"YAAS_{agent.upper()}_{field.upper()}"


def describe(env, override=None, *, agent=None) -> dict:
    """Effective {agent, model, effort} plus which fields came from the quest."""
    override = override or {}
    chosen = agent or override.get("agent") or global_agent(env)
    same_agent = chosen == (override.get("agent") or global_agent(env))
    model = override.get("model") if same_agent and override.get("model") else env.get(_key(chosen, "model"), "")
    effort = override.get("effort") if same_agent and override.get("effort") else env.get(_key(chosen, "effort"), "")
    if effort and chosen in EFFORTS and effort not in EFFORTS[chosen]:
        effort = ""  # dispatch-agent.sh would reject it; worker_env drops it too
    return {
        "agent": chosen,
        "model": model or "",
        "effort": effort or "",
        "model_label": model or RUNTIME_MODEL_FALLBACK.get(chosen, "") or "CLI default",
        "inherited": {f: not (same_agent and override.get(f)) for f in FIELDS},
    }


def worker_env(base_env: dict, override=None, *, agent=None) -> dict:
    """A per-dispatch environment copy. `agent` forces the agent (readiness fallback),
    in which case the quest's model/effort are dropped because they targeted the
    other agent. An empty override returns an unchanged copy (legacy golden env)."""
    env = dict(base_env)
    override = override or {}
    if not override and agent is None:
        return env
    chosen = agent or override.get("agent") or global_agent(base_env)
    use_override = chosen == (override.get("agent") or global_agent(base_env))
    if chosen != global_agent(base_env):
        env["YAAS_AGENT"] = chosen
        env["SIDEQUESTOR_AGENT"] = chosen
    if use_override:
        for field in ("model", "effort"):
            value = override.get(field)
            if not value:
                continue
            if field == "effort" and value not in EFFORTS.get(chosen, ()):
                continue
            env[_key(chosen, field)] = value
            env["SIDEQUESTOR_" + _key(chosen, field)[len("YAAS_"):]] = value
    return env


def read_override(quest_dir: Path):
    """(clean override, problem) from a quest folder; legacy quests give ({}, None)."""
    try:
        meta = json.loads((Path(quest_dir) / "meta.json").read_text())
    except (OSError, ValueError):
        return {}, None
    if not isinstance(meta, dict) or "worker" not in meta:
        return {}, None
    return sanitize(meta.get("worker"))


def label(info: dict) -> str:
    """Chip text, matching the dashboard: "Codex · gpt-6.1-sol · high"."""
    parts = [info["agent"].capitalize(), info.get("model_label") or info.get("model")]
    if info.get("effort"):
        parts.append(info["effort"])
    return " · ".join(p for p in parts if p)


def _workspace_agent(workspace):
    """The global agent from the workspace .env (same dotenv/alias rules as tick.py)."""
    try:
        from tick_state import load_environment
        return global_agent(load_environment(Path(workspace)))
    except Exception:
        return None


def _quest_meta_path(workspace: Path, quest_id: str) -> Path:
    if not isinstance(quest_id, str) or not _QUEST_ID.fullmatch(quest_id) or quest_id in {".", ".."}:
        raise ValueError("invalid quest id")
    base = (Path(workspace) / "state/quests/active").resolve()
    folder = base / quest_id
    if folder.is_symlink() or folder.resolve().parent != base:
        raise ValueError("invalid quest path")
    if not folder.is_dir():
        raise FileNotFoundError(quest_id)
    path = folder / "meta.json"
    if path.is_symlink():
        raise ValueError("quest metadata must not be a symlink")
    return path


def set_worker(workspace: Path, quest_id: str, payload: dict, *, source: str = "dashboard") -> dict:
    """Replace (or clear) a quest's worker override under the triage lock.

    payload: {"worker": {agent?, model?, effort?} | null, "clear": bool?,
              "expected": <previous override> (optional compare-and-set)}.
    Never changes the worker while triage is checking or dispatching.
    """
    from sidequestor.workspace import _write_json, file_lock

    if not isinstance(payload, dict):
        raise ValueError("request must be an object")
    unknown = sorted(set(payload) - {"worker", "clear", "expected", "merge"})
    if unknown:
        raise ValueError(f"unknown field(s): {', '.join(unknown)}")
    for flag in ("clear", "merge"):
        if flag in payload and type(payload[flag]) is not bool:
            raise ValueError(f"{flag} must be a boolean")
    merge = payload.get("merge") is True
    clear = payload.get("clear") is True
    if clear and payload.get("worker"):
        raise ValueError("choose either clear or worker settings, not both")
    if merge and not isinstance(payload.get("worker"), dict):
        raise ValueError("merge needs worker settings")
    inherited = _workspace_agent(workspace)
    requested = {} if clear or merge else validate(payload.get("worker"), inherited)
    if not clear and not merge and not requested and "worker" not in payload:
        raise ValueError("give worker settings or clear")
    check_expected = "expected" in payload
    expected = validate(payload.get("expected")) if check_expected else None
    path = _quest_meta_path(workspace, quest_id)
    try:
        with file_lock(Path(workspace) / "logs/triage.lock", blocking=False):
            meta = json.loads(path.read_text())
            if not isinstance(meta, dict) or meta.get("status", "active") != "active":
                raise ValueError("only active quests can change their worker")
            previous, problem = sanitize(meta.get("worker"))
            if problem and "worker" in meta:
                previous = meta.get("worker")
            if check_expected and previous != expected:
                raise WorkerConflict("Worker settings changed in another session. Refresh and try again.")
            if merge:
                # An empty string removes that one field; omitted fields are kept.
                base = previous if isinstance(previous, dict) and not problem else {}
                requested = validate({**base, **payload["worker"]}, inherited)
            if requested != previous or (not requested and "worker" in meta):
                history = meta.get("worker_changes", [])
                if not isinstance(history, list):
                    raise ValueError("quest worker history is invalid")
                if requested:
                    meta["worker"] = requested
                else:
                    meta.pop("worker", None)
                meta["worker_changes"] = [*history, {
                    "at": datetime.now(timezone.utc).isoformat(), "source": source,
                    "previous": previous or None, "worker": requested or None,
                }][-HISTORY_MAX:]
                _write_json(path, meta)
            return {"ok": True, "quest_id": quest_id, "worker": requested or None}
    except BlockingIOError as exc:
        raise WorkerConflict("Triage is checking or dispatching. Try again when it is idle.") from exc


def main(argv=None) -> int:
    """`sq quest set-worker <id> [--agent A] [--model M] [--effort E] [--clear]`.

    Given fields are merged into the existing override; an empty value (`--model ""`)
    removes that one field so it inherits the global default again."""
    import argparse
    import os
    import sys

    parser = argparse.ArgumentParser(prog="sidequestor quest")
    parser.add_argument("action", choices=("set-worker",))
    parser.add_argument("quest_id")
    parser.add_argument("--agent", choices=(*AGENTS, ""))
    parser.add_argument("--model")
    parser.add_argument("--effort")
    parser.add_argument("--clear", action="store_true",
                        help="remove the override so the quest uses the global worker")
    values = parser.parse_args(argv)
    fields = {k: getattr(values, k) for k in FIELDS if getattr(values, k) is not None}
    if values.clear and fields:
        parser.error("--clear cannot be combined with --agent, --model or --effort")
    if not values.clear and not fields:
        parser.error("give --agent, --model, --effort or --clear")
    workspace = Path(os.environ.get("SIDEQUESTOR_WORKSPACE") or os.environ.get("YAAS_WORKSPACE") or os.getcwd())
    payload = {"clear": True} if values.clear else {"worker": fields, "merge": True}
    try:
        result = set_worker(workspace, values.quest_id, payload, source="cli")
    except FileNotFoundError:
        print(f"active quest not found: {values.quest_id}", file=sys.stderr)
        return 1
    except (ValueError, OSError) as exc:
        print(f"set-worker failed: {exc}", file=sys.stderr)
        return 1
    worker = result["worker"]
    print(f"{values.quest_id}: worker " + (json.dumps(worker, sort_keys=True) if worker
                                          else "cleared; uses the global default"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
