"""One view-only artifact per quest (artifact API v1).

Each quest has a single artifact slot, `state/quests/active/<id>/artifact`:

- missing (every quest created before 0.3.0), or a symlink to the packaged default
  under `.yaas/engine/current/artifacts/visualizer`: the default quest replay.
- a real folder: a custom artifact with `artifact.json`, its entry page, assets and an
  optional `data.json` the worker keeps current.
- anything else (a symlink elsewhere, a broken manifest): invalid. The dashboard shows
  why and how to reset it; nothing from it is served.

The dashboard renders the artifact in a sandboxed frame (opaque origin, no network) and
hands it data through a read-only postMessage bridge, so artifact code never sees the
dashboard cookie and cannot approve, send or change anything.

The module is pure apart from the `sq artifact` management commands at the bottom,
which change the slot under a per-quest lock and log an `artifact_updated` event.
"""
from __future__ import annotations

from datetime import datetime, timezone
import fcntl
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import shutil
import stat
from urllib.parse import quote, unquote

API_VERSION = 1
DEFAULT_NAME = "visualizer"
SLOT = "artifact"
NEXT = "artifact.next"
PREVIOUS = "artifact.prev"
MANIFEST = "artifact.json"
DATA = "data.json"
SCOPES = ("quest", "visualization", "data")
ENGINE_DEFAULT = Path(".yaas/engine/current/artifacts") / DEFAULT_NAME
# From state/quests/active/<id>/artifact up to the workspace root.
DEFAULT_LINK = os.path.join("..", "..", "..", "..", str(ENGINE_DEFAULT))

MANIFEST_LIMIT = 32 * 1024
DATA_LIMIT = 2 * 1024 * 1024
FILE_LIMIT = 5 * 1024 * 1024
TOTAL_LIMIT = 20 * 1024 * 1024
MAX_FILES = 200
MAX_DEPTH = 6
TITLE_MAX = 80
DESCRIPTION_MAX = 300
MIME_TYPES = {
    ".html": "text/html; charset=utf-8", ".js": "text/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8", ".json": "application/json",
    ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".gif": "image/gif",
    ".webp": "image/webp", ".avif": "image/avif", ".woff": "font/woff", ".woff2": "font/woff2",
}
TEXT_SUFFIXES = {".html", ".js", ".css"}
_QUEST_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,159}")
_PART = re.compile(r"[A-Za-z0-9_][A-Za-z0-9._-]{0,99}")
# Lint only: the frame's CSP already blocks every off-host load.
_EXTERNAL = re.compile(
    r"""(?:\b(?:src|href|action|poster|data)\s*=\s*["']?\s*(?:https?:)?//)"""
    r"""|(?:url\(\s*["']?\s*(?:https?:)?//)|(?:@import\s+(?:url\()?\s*["']?(?:https?:)?//)"""
    r"""|(?:\bimport\s*\(?\s*["'](?:https?:)?//)|(?:\bfrom\s+["'](?:https?:)?//)""", re.I)


class ArtifactError(ValueError):
    pass


# ── locating the slot ─────────────────────────────────────────────────────────

def quest_dir(workspace: Path, quest_id: str) -> Path:
    if not isinstance(quest_id, str) or not _QUEST_ID.fullmatch(quest_id) or quest_id in {".", ".."}:
        raise ArtifactError("invalid quest id")
    base = (Path(workspace) / "state/quests/active").resolve()
    folder = base / quest_id
    if folder.is_symlink() or folder.resolve().parent != base:
        raise ArtifactError("invalid quest path")
    if not folder.is_dir():
        raise FileNotFoundError(quest_id)
    return folder


def packaged_default(runtime_root: Path) -> Path:
    return Path(runtime_root) / "artifacts" / DEFAULT_NAME


def _is_default_link(folder: Path, workspace: Path, runtime_root: Path) -> bool:
    target = os.readlink(folder / SLOT)
    where = os.path.normpath(os.path.join(folder, target))
    allowed = {os.path.normpath(Path(workspace).resolve() / ENGINE_DEFAULT),
               os.path.normpath(Path(workspace) / ENGINE_DEFAULT),
               os.path.normpath(packaged_default(runtime_root))}
    try:
        allowed.add(os.path.normpath(packaged_default(runtime_root).resolve()))
    except OSError:
        pass
    return where in allowed


def validate_manifest(value) -> dict:
    """Return the normalized manifest, or raise ArtifactError."""
    if not isinstance(value, dict):
        raise ArtifactError("artifact.json must be a JSON object")
    unknown = sorted(set(value) - {"api_version", "title", "description", "scopes", "entry"})
    if unknown:
        raise ArtifactError(f"artifact.json has unknown field(s): {', '.join(unknown)}")
    if value.get("api_version") != API_VERSION or isinstance(value.get("api_version"), bool):
        raise ArtifactError(f"artifact.json api_version must be {API_VERSION}")
    title = value.get("title")
    if not isinstance(title, str) or not title.strip() or len(title) > TITLE_MAX \
            or any(ord(c) < 32 or ord(c) == 127 for c in title):
        raise ArtifactError(f"artifact.json title must be 1-{TITLE_MAX} printable characters")
    description = value.get("description", "")
    if not isinstance(description, str) or len(description) > DESCRIPTION_MAX:
        raise ArtifactError(f"artifact.json description must be text up to {DESCRIPTION_MAX} characters")
    scopes = value.get("scopes", [])
    if not isinstance(scopes, list) or any(s not in SCOPES for s in scopes) or len(set(scopes)) != len(scopes):
        raise ArtifactError(f"artifact.json scopes must be distinct values from: {', '.join(SCOPES)}")
    entry = value.get("entry", "index.html")
    if not isinstance(entry, str) or not entry.endswith(".html") or not _safe_parts(entry.split("/")):
        raise ArtifactError("artifact.json entry must be a relative .html path inside the artifact")
    return {"api_version": API_VERSION, "title": title.strip(), "description": description.strip(),
            "scopes": scopes, "entry": entry}


def _safe_parts(parts: list[str]) -> bool:
    return (0 < len(parts) <= MAX_DEPTH
            and all(isinstance(p, str) and _PART.fullmatch(p) and ".." not in p for p in parts))


def _custom_read(workspace: Path, quest_id: str, parts: list[str], limit: int) -> bytes:
    """Read from a custom slot, walking state/quests/active/<id>/artifact from the
    workspace root with O_NOFOLLOW, so no ancestor can be swapped for a link."""
    return _read(Path(workspace), ["state", "quests", "active", quest_id, SLOT, *parts], limit,
                 pin_root=True)


def resolve(workspace: Path, quest_id: str, runtime_root: Path) -> dict:
    """Describe the quest's active artifact without serving anything.

    Returns {kind: default|custom|invalid, root, manifest, error, has_previous}.
    """
    folder = quest_dir(workspace, quest_id)
    slot = folder / SLOT
    has_previous = os.path.lexists(folder / PREVIOUS)
    if not os.path.lexists(slot) or (slot.is_symlink() and _is_default_link(folder, workspace, runtime_root)):
        root = packaged_default(runtime_root)
        try:
            manifest = validate_manifest(json.loads(_read(root, [MANIFEST], MANIFEST_LIMIT)))
        except (OSError, OverflowError, ValueError) as exc:
            return {"kind": "invalid", "root": None, "manifest": None, "has_previous": has_previous,
                    "error": f"the packaged default artifact is unavailable: {exc}"}
        return {"kind": "default", "root": root, "manifest": manifest, "error": None,
                "has_previous": has_previous}
    if slot.is_symlink():
        return {"kind": "invalid", "root": None, "manifest": None, "has_previous": has_previous,
                "error": "the artifact is a link that does not point at the packaged default"}
    if not slot.is_dir():
        return {"kind": "invalid", "root": None, "manifest": None, "has_previous": has_previous,
                "error": "the artifact must be a folder"}
    try:
        manifest = validate_manifest(json.loads(_custom_read(workspace, quest_id, [MANIFEST], MANIFEST_LIMIT)))
    except FileNotFoundError:
        return {"kind": "invalid", "root": None, "manifest": None, "has_previous": has_previous,
                "error": "artifact.json is missing"}
    except (OSError, OverflowError, ValueError, UnicodeError, RecursionError) as exc:
        return {"kind": "invalid", "root": None, "manifest": None, "has_previous": has_previous,
                "error": str(exc) if isinstance(exc, ArtifactError) else f"artifact.json is unreadable: {exc}"}
    return {"kind": "custom", "root": slot, "manifest": manifest, "error": None,
            "has_previous": has_previous}


# ── reading files ─────────────────────────────────────────────────────────────

def _read(root: Path, parts: list[str], limit: int, *, pin_root: bool = False) -> bytes:
    """Open each component relative to a pinned directory fd; never follow links.

    pin_root also refuses a root that is itself a symlink (a custom slot swapped for
    a link after it was resolved) and any file with more than one hard link, which
    could alias a file outside the artifact."""
    descriptors = []
    try:
        flags = os.O_RDONLY | os.O_DIRECTORY | (os.O_NOFOLLOW if pin_root else 0)
        parent = os.open(root, flags)
        descriptors.append(parent)
        for component in parts[:-1]:
            parent = os.open(component, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
            descriptors.append(parent)
        fd = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
        descriptors.append(fd)
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise OSError("artifact files must be regular files")
        if pin_root and info.st_nlink > 1:
            raise OSError("artifact files must not be hard links")
        if info.st_size > limit:
            raise OverflowError("artifact file exceeds its size limit")
        with os.fdopen(os.dup(fd), "rb") as source:
            body = source.read(limit + 1)
        if len(body) > limit:
            raise OverflowError("artifact file exceeds its size limit")
        return body
    finally:
        for fd in reversed(descriptors):
            os.close(fd)


def read_file(workspace: Path, runtime_root: Path, quest_id: str, rel_path: str) -> tuple[int, str, bytes]:
    """Serve one file of the quest's active artifact: (status, content type, body)."""
    if re.search(r"%(?:2f|5c|00)", rel_path, re.I):
        return 404, "text/plain", b""
    try:
        parts = [unquote(p, errors="strict") for p in rel_path.split("/")]
    except UnicodeError:
        return 404, "text/plain", b""
    content_type = MIME_TYPES.get(Path(parts[-1]).suffix.lower()) if parts else None
    if not _safe_parts(parts) or content_type is None:
        return 404, "text/plain", b""
    try:
        info = resolve(workspace, quest_id, runtime_root)
    except (ArtifactError, FileNotFoundError):
        return 404, "text/plain", b""
    if info["kind"] == "invalid":
        return 404, "text/plain", b""
    try:
        body = (_custom_read(workspace, quest_id, parts, FILE_LIMIT) if info["kind"] == "custom"
                else _read(info["root"], parts, FILE_LIMIT))
    except OverflowError:
        return 413, "text/plain", b""
    except OSError:
        return 404, "text/plain", b""
    return 200, content_type, body


def read_data(workspace: Path, runtime_root: Path, quest_id: str):
    """The artifact's own data.json, for an artifact that declares the `data` scope."""
    info = resolve(workspace, quest_id, runtime_root)
    if info["kind"] != "custom" or "data" not in info["manifest"]["scopes"]:
        raise ArtifactError("this artifact does not declare the data scope")
    try:
        return json.loads(_custom_read(workspace, quest_id, [DATA], DATA_LIMIT))
    except FileNotFoundError:
        return None
    except (OSError, OverflowError, ValueError, UnicodeError, RecursionError) as exc:
        raise ArtifactError(f"data.json is unreadable: {exc}") from exc


def frame_token(secret: str, quest_id: str) -> str:
    """Unguessable path segment that only the cookie-holding dashboard learns."""
    return hmac.new(secret.encode(), f"artifact:{quest_id}".encode(), hashlib.sha256).hexdigest()[:32]


def token_ok(secret: str, quest_id: str, token: str) -> bool:
    return hmac.compare_digest(frame_token(secret, quest_id), token or "")


def view(workspace: Path, runtime_root: Path, quest_id: str, secret: str) -> dict:
    """The dashboard's description of the quest's artifact (no filesystem paths)."""
    info = resolve(workspace, quest_id, runtime_root)
    manifest = info["manifest"] or {}
    out = {"kind": info["kind"], "title": manifest.get("title") or "Artifact",
           "description": manifest.get("description", ""), "scopes": manifest.get("scopes", []),
           "api_version": API_VERSION, "error": info["error"], "has_previous": info["has_previous"],
           "frame_url": None}
    if info["kind"] != "invalid":
        entry = "/".join(quote(p, safe="") for p in manifest["entry"].split("/"))
        out["frame_url"] = f"/artifact/{quote(quest_id, safe='')}/{frame_token(secret, quest_id)}/{entry}"
    return out


def frame_csp(host: str, allowed_hosts) -> str:
    """CSP for every artifact response. `sandbox` keeps the document in an opaque origin
    even when opened directly, so artifact code can never ride the dashboard cookie."""
    origin = f"http://{host}"
    ancestors = " ".join(f"http://{h}" for h in sorted(allowed_hosts))
    return ("sandbox allow-scripts allow-popups allow-popups-to-escape-sandbox; "
            "default-src 'none'; "
            f"script-src {origin}; style-src {origin} 'unsafe-inline'; "
            f"img-src {origin} data:; font-src {origin}; "
            "connect-src 'none'; form-action 'none'; base-uri 'none'; object-src 'none'; "
            f"frame-ancestors {ancestors}")


# ── checking a folder ─────────────────────────────────────────────────────────

def check_dir(path: Path) -> list[str]:
    """Problems that stop a folder from being applied as a custom artifact."""
    path = Path(path)
    if path.is_symlink() or not path.is_dir():
        return [f"{path.name} must be a real folder, not a link or file"]
    problems = []
    try:
        manifest = validate_manifest(json.loads(_read(path, [MANIFEST], MANIFEST_LIMIT, pin_root=True)))
    except FileNotFoundError:
        return ["artifact.json is missing"]
    except (OSError, OverflowError, ValueError, UnicodeError, RecursionError) as exc:
        return [str(exc) if isinstance(exc, ArtifactError) else f"artifact.json is unreadable: {exc}"]
    total = files = 0
    for current, dirs, names in os.walk(path, followlinks=False):
        rel_dir = Path(current).relative_to(path)
        for name in sorted(dirs):
            entry = Path(current) / name
            rel = (rel_dir / name).as_posix()
            if entry.is_symlink():
                problems.append(f"{rel}: links are not allowed")
            elif not _safe_parts(rel.split("/")):
                problems.append(f"{rel}: folder names must be plain (letters, digits, . _ -), "
                                f"not hidden, at most {MAX_DEPTH} levels deep")
        dirs[:] = [d for d in dirs if not (Path(current) / d).is_symlink()
                   and _safe_parts((rel_dir / d).as_posix().split("/"))]
        for name in sorted(names):
            entry = Path(current) / name
            rel = (rel_dir / name).as_posix()
            files += 1
            info = os.lstat(entry)
            if stat.S_ISLNK(info.st_mode):
                problems.append(f"{rel}: links are not allowed")
                continue
            if not stat.S_ISREG(info.st_mode):
                problems.append(f"{rel}: only regular files are allowed")
                continue
            if info.st_nlink > 1:
                problems.append(f"{rel}: hard links are not allowed; copy the file instead")
                continue
            suffix = Path(name).suffix.lower()
            if not _safe_parts(rel.split("/")) or suffix not in MIME_TYPES:
                problems.append(f"{rel}: not an allowed file (plain name; "
                                f"{', '.join(sorted(MIME_TYPES))})")
                continue
            limit = DATA_LIMIT if rel == DATA else MANIFEST_LIMIT if rel == MANIFEST else FILE_LIMIT
            if info.st_size > limit:
                problems.append(f"{rel}: larger than {limit // 1024} KB")
                continue
            total += info.st_size
            if suffix in TEXT_SUFFIXES:
                text = entry.read_bytes().decode("utf-8", errors="replace")
                if _EXTERNAL.search(text):
                    problems.append(f"{rel}: loads something from another host; "
                                    "artifacts may only use their own files")
            if rel == DATA:
                try:
                    json.loads(entry.read_bytes())
                except (ValueError, UnicodeError, RecursionError) as exc:
                    problems.append(f"data.json is not valid JSON: {exc}")
    if files > MAX_FILES:
        problems.append(f"more than {MAX_FILES} files")
    if total > TOTAL_LIMIT:
        problems.append(f"larger than {TOTAL_LIMIT // (1024 * 1024)} MB in total")
    entry_parts = manifest["entry"].split("/")
    if not (path.joinpath(*entry_parts).is_file() and not path.joinpath(*entry_parts).is_symlink()):
        problems.append(f"entry page {manifest['entry']} is missing")
    return problems


# ── changing the slot (sq artifact …) ─────────────────────────────────────────

def _remove(path: Path) -> None:
    if path.is_symlink() or path.is_file():
        path.unlink()
    elif path.is_dir():
        shutil.rmtree(path)


def _log(folder: Path, action: str, note: str, title: str | None = None) -> None:
    entry = {"ts": datetime.now(timezone.utc).isoformat(), "event": "artifact_updated",
             "action": action, "note": note}
    if title:
        entry["title"] = title
    fd = os.open(folder / "timeline.ndjson", os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW, 0o644)
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)
        raise ArtifactError("timeline.ndjson must be a regular file")
    with os.fdopen(fd, "a", encoding="utf-8") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        try:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")
        finally:
            fcntl.flock(f, fcntl.LOCK_UN)


class _SlotLock:
    def __init__(self, folder: Path):
        self.path = folder / ".artifact.lock"

    def __enter__(self):
        self.handle = open(self.path, "a+")
        try:
            fcntl.flock(self.handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            self.handle.close()
            raise ArtifactError("another artifact change is in progress for this quest") from exc
        return self

    def __exit__(self, *exc):
        fcntl.flock(self.handle, fcntl.LOCK_UN)
        self.handle.close()


def link_default(folder: Path) -> None:
    """Point the slot at the packaged default (used at quest creation and by reset)."""
    temporary = folder / ".artifact.tmp"
    if os.path.lexists(temporary):
        _remove(temporary)
    temporary.symlink_to(DEFAULT_LINK, target_is_directory=True)
    os.replace(temporary, folder / SLOT)


def apply(workspace: Path, quest_id: str) -> dict:
    """Swap artifact.next in as the active artifact; the old one becomes artifact.prev."""
    folder = quest_dir(workspace, quest_id)
    staged = folder / NEXT
    if not os.path.lexists(staged):
        raise ArtifactError(f"nothing to apply: build the new artifact in {NEXT}/ first")
    problems = check_dir(staged)
    if problems:
        raise ArtifactError("artifact.next is not valid:\n- " + "\n- ".join(problems))
    title = validate_manifest(json.loads((staged / MANIFEST).read_text()))["title"]
    with _SlotLock(folder):
        if os.path.lexists(folder / PREVIOUS):
            _remove(folder / PREVIOUS)
        if os.path.lexists(folder / SLOT):
            os.rename(folder / SLOT, folder / PREVIOUS)
        os.rename(staged, folder / SLOT)
        _log(folder, "applied", f"Custom artifact applied: {title}", title)
    return {"quest_id": quest_id, "kind": "custom", "title": title}


def revert(workspace: Path, quest_id: str) -> dict:
    """Swap the previous artifact back in (one step)."""
    folder = quest_dir(workspace, quest_id)
    if not os.path.lexists(folder / PREVIOUS):
        raise ArtifactError("there is no previous artifact to revert to")
    with _SlotLock(folder):
        swap = folder / ".artifact.swap"
        if os.path.lexists(swap):
            _remove(swap)
        had_slot = os.path.lexists(folder / SLOT)
        if had_slot:
            os.rename(folder / SLOT, swap)
        os.rename(folder / PREVIOUS, folder / SLOT)
        if had_slot:
            os.rename(swap, folder / PREVIOUS)
        _log(folder, "reverted", "Artifact reverted to the previous version")
    return {"quest_id": quest_id, "reverted": True}


def reset(workspace: Path, quest_id: str) -> dict:
    """Restore the default artifact; a custom one is kept as artifact.prev."""
    folder = quest_dir(workspace, quest_id)
    slot = folder / SLOT
    with _SlotLock(folder):
        if os.path.lexists(slot) and not (slot.is_symlink() and os.readlink(slot) == DEFAULT_LINK):
            if os.path.lexists(folder / PREVIOUS):
                _remove(folder / PREVIOUS)
            os.rename(slot, folder / PREVIOUS)
        link_default(folder)
        _log(folder, "reset", "Artifact reset to the default quest replay")
    return {"quest_id": quest_id, "kind": "default"}


def main(argv=None) -> int:
    """`sq artifact status|check|apply|revert|reset <quest_id>`."""
    import argparse
    import sys

    parser = argparse.ArgumentParser(prog="sidequestor artifact")
    parser.add_argument("action", choices=("status", "check", "apply", "revert", "reset"))
    parser.add_argument("quest_id")
    parser.add_argument("--dir", help="check this folder instead of artifact.next/ or the active artifact")
    values = parser.parse_args(argv)
    workspace = Path(os.environ.get("SIDEQUESTOR_WORKSPACE") or os.environ.get("YAAS_WORKSPACE") or os.getcwd())
    runtime_root = Path(os.environ.get("SIDEQUESTOR_RUNTIME_ROOT") or os.environ.get("YAAS_RUNTIME_ROOT")
                        or Path(__file__).resolve().parent.parent)
    try:
        if values.action == "status":
            info = resolve(workspace, values.quest_id, runtime_root)
            manifest = info["manifest"] or {}
            print(f"{values.quest_id}: {info['kind']}"
                  + (f" — {manifest['title']} (scopes: {', '.join(manifest['scopes']) or 'none'})" if manifest else "")
                  + (f"\n  problem: {info['error']}" if info["error"] else "")
                  + ("\n  a previous version is kept (sq artifact revert)" if info["has_previous"] else ""))
            return 1 if info["kind"] == "invalid" else 0
        if values.action == "check":
            folder = quest_dir(workspace, values.quest_id)
            target = Path(values.dir) if values.dir else (
                folder / NEXT if os.path.lexists(folder / NEXT) else folder / SLOT)
            if target == folder / SLOT and (not os.path.lexists(target) or target.is_symlink()):
                info = resolve(workspace, values.quest_id, runtime_root)
                if info["kind"] == "default":
                    print(f"{values.quest_id}: uses the packaged default artifact; nothing to check")
                    return 0
                print(f"{values.quest_id}: {info['error']}", file=sys.stderr)
                return 1
            problems = check_dir(target)
            if problems:
                print(f"{target}: not valid", file=sys.stderr)
                for problem in problems:
                    print(f"- {problem}", file=sys.stderr)
                return 1
            print(f"{target}: valid")
            return 0
        result = {"apply": apply, "revert": revert, "reset": reset}[values.action](workspace, values.quest_id)
        print(json.dumps(result))
        return 0
    except FileNotFoundError:
        print(f"active quest not found: {values.quest_id}", file=sys.stderr)
        return 1
    except (ArtifactError, OSError) as exc:
        print(f"artifact {values.action} failed: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
