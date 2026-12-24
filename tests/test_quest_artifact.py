"""One view-only artifact per quest: resolution, file serving, checks, CLI and server routes."""
from __future__ import annotations

import importlib.util
import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from sidequestor.resources import sync_resources
from sidequestor.workspace import init_workspace

ROOT = Path(__file__).resolve().parents[1]
RUNTIME_ROOT = ROOT / "src" / "sidequestor" / "runtime"
TRIAGE_ROOT = RUNTIME_ROOT / "yaas-triage"
DEFAULT = RUNTIME_ROOT / "artifacts" / "visualizer"

sys.path.insert(0, str(TRIAGE_ROOT))
import quest_artifact as qa  # noqa: E402


def _quest(workspace: Path, quest_id: str = "quest-demo") -> Path:
    quest = workspace / "state" / "quests" / "active" / quest_id
    quest.mkdir(parents=True)
    (quest / "watch.json").write_text(json.dumps({"watches": []}))
    (quest / "meta.json").write_text(json.dumps({"title": "Demo quest", "status": "active"}))
    (quest / "timeline.ndjson").write_text("")
    return quest


def _custom(folder: Path, *, scopes=("quest", "data"), title="Tracker", extra=None) -> Path:
    folder.mkdir(parents=True)
    (folder / "artifact.json").write_text(json.dumps(
        {"api_version": 1, "title": title, "scopes": list(scopes)}))
    (folder / "index.html").write_text('<!doctype html><script src="app.js"></script>')
    (folder / "app.js").write_text("SQArtifact.ready();")
    (folder / "data.json").write_text(json.dumps({"rows": [1, 2]}))
    for name, body in (extra or {}).items():
        (folder / name).write_text(body)
    return folder


def _timeline(quest: Path) -> list[dict]:
    return [json.loads(line) for line in (quest / "timeline.ndjson").read_text().splitlines() if line]


class ResolveAndServeTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="sidequestor-artifact-")
        self.addCleanup(self._tmp.cleanup)
        self.ws = Path(self._tmp.name)
        self.quest = _quest(self.ws)

    def test_quest_without_an_artifact_entry_shows_the_default(self) -> None:
        info = qa.resolve(self.ws, "quest-demo", RUNTIME_ROOT)
        self.assertEqual(info["kind"], "default")
        self.assertEqual(info["manifest"]["title"], "Quest replay")
        self.assertEqual(info["manifest"]["scopes"], ["visualization"])

    def test_default_link_resolves_even_before_the_engine_exists(self) -> None:
        qa.link_default(self.quest)
        self.assertEqual(os.readlink(self.quest / "artifact"), qa.DEFAULT_LINK)
        self.assertEqual(qa.resolve(self.ws, "quest-demo", RUNTIME_ROOT)["kind"], "default")
        status, ctype, body = qa.read_file(self.ws, RUNTIME_ROOT, "quest-demo", "index.html")
        self.assertEqual((status, ctype), (200, "text/html; charset=utf-8"))
        self.assertIn(b"sq-artifact.js", body)

    def test_link_anywhere_else_is_invalid_and_serves_nothing(self) -> None:
        secret = self.ws / "secret"
        secret.mkdir()
        (secret / "index.html").write_text("leak")
        (self.quest / "artifact").symlink_to(secret, target_is_directory=True)
        info = qa.resolve(self.ws, "quest-demo", RUNTIME_ROOT)
        self.assertEqual(info["kind"], "invalid")
        self.assertIn("does not point at the packaged default", info["error"])
        self.assertEqual(qa.read_file(self.ws, RUNTIME_ROOT, "quest-demo", "index.html")[0], 404)
        self.assertIsNone(qa.view(self.ws, RUNTIME_ROOT, "quest-demo", "s")["frame_url"])

    def test_custom_folder_is_served_with_confinement(self) -> None:
        folder = _custom(self.quest / "artifact")
        (folder / "notes.txt").write_text("not served")
        (folder / ".hidden.js").write_text("x")
        (self.ws / "outside.js").write_text("outside")
        (folder / "link.js").symlink_to(self.ws / "outside.js")
        self.assertEqual(qa.resolve(self.ws, "quest-demo", RUNTIME_ROOT)["kind"], "custom")
        self.assertEqual(qa.read_file(self.ws, RUNTIME_ROOT, "quest-demo", "app.js")[0], 200)
        for path in ("../meta.json", "..%2Fmeta.json", "notes.txt", ".hidden.js", "link.js",
                     "%2e%2e/meta.json", "", "a//b.js", "app.js%00.png"):
            with self.subTest(path=path):
                self.assertEqual(qa.read_file(self.ws, RUNTIME_ROOT, "quest-demo", path)[0], 404)

    def test_hard_links_are_never_served(self) -> None:
        other = _quest(self.ws, "quest-other")
        _custom(other / "artifact")
        folder = _custom(self.quest / "artifact", scopes=("data",))
        (folder / "data.json").unlink()
        os.link(other / "artifact" / "data.json", folder / "data.json")
        with self.assertRaises(qa.ArtifactError):
            qa.read_data(self.ws, RUNTIME_ROOT, "quest-demo")
        os.link(other / "artifact" / "app.js", folder / "alias.js")
        self.assertEqual(qa.read_file(self.ws, RUNTIME_ROOT, "quest-demo", "alias.js")[0], 404)
        self.assertIn("data.json: hard links are not allowed; copy the file instead", qa.check_dir(folder))

    def test_quest_folder_swapped_for_a_link_is_not_followed(self) -> None:
        other = _quest(self.ws, "quest-other")
        _custom(other / "artifact", title="Other")
        _custom(self.quest / "artifact")
        # Reads walk the workspace with O_NOFOLLOW, so a quest folder that has become a
        # link to another quest serves nothing even if resolution raced ahead of it.
        os.rename(self.quest, self.ws / "moved")
        (self.ws / "state/quests/active/quest-demo").symlink_to(other, target_is_directory=True)
        with self.assertRaises(OSError):
            qa._custom_read(self.ws, "quest-demo", ["artifact.json"], qa.MANIFEST_LIMIT)

    def test_broken_manifest_is_invalid_with_a_reason(self) -> None:
        folder = self.quest / "artifact"
        folder.mkdir()
        cases = [("{", "unreadable"), (json.dumps({"api_version": 2, "title": "x"}), "api_version"),
                 (json.dumps({"api_version": 1, "title": ""}), "title"),
                 (json.dumps({"api_version": 1, "title": "x", "scopes": ["approvals"]}), "scopes"),
                 (json.dumps({"api_version": 1, "title": "x", "entry": "../x.html"}), "entry"),
                 (json.dumps({"api_version": 1, "title": "x", "actions": ["send"]}), "unknown")]
        for body, words in cases:
            with self.subTest(body=body):
                (folder / "artifact.json").write_text(body)
                info = qa.resolve(self.ws, "quest-demo", RUNTIME_ROOT)
                self.assertEqual(info["kind"], "invalid")
                self.assertIn(words, info["error"])

    def test_data_scope_is_enforced(self) -> None:
        _custom(self.quest / "artifact", scopes=("quest",))
        with self.assertRaises(qa.ArtifactError):
            qa.read_data(self.ws, RUNTIME_ROOT, "quest-demo")
        (self.quest / "artifact" / "artifact.json").write_text(json.dumps(
            {"api_version": 1, "title": "T", "scopes": ["data"]}))
        self.assertEqual(qa.read_data(self.ws, RUNTIME_ROOT, "quest-demo"), {"rows": [1, 2]})
        (self.quest / "artifact" / "data.json").unlink()
        self.assertIsNone(qa.read_data(self.ws, RUNTIME_ROOT, "quest-demo"))

    def test_view_has_a_tokened_frame_url_and_no_paths(self) -> None:
        view = qa.view(self.ws, RUNTIME_ROOT, "quest-demo", "secret")
        token = qa.frame_token("secret", "quest-demo")
        self.assertEqual(view["frame_url"], f"/artifact/quest-demo/{token}/index.html")
        self.assertTrue(qa.token_ok("secret", "quest-demo", token))
        self.assertFalse(qa.token_ok("secret", "quest-other", token))
        self.assertFalse(qa.token_ok("other", "quest-demo", token))
        self.assertNotIn(str(self.ws), json.dumps(view))
        self.assertNotIn("root", view)

    def test_frame_csp_sandboxes_and_blocks_the_network(self) -> None:
        csp = qa.frame_csp("127.0.0.1:8877", {"127.0.0.1:8877", "localhost:8877"})
        self.assertTrue(csp.startswith("sandbox allow-scripts "))
        self.assertNotIn("allow-same-origin", csp)
        self.assertIn("connect-src 'none'", csp)
        self.assertIn("default-src 'none'", csp)
        self.assertIn("frame-ancestors http://127.0.0.1:8877 http://localhost:8877", csp)

    def test_invalid_quest_ids_are_refused(self) -> None:
        for quest_id in ("..", "../x", "", "a/b"):
            with self.subTest(quest_id=quest_id), self.assertRaises(qa.ArtifactError):
                qa.resolve(self.ws, quest_id, RUNTIME_ROOT)
        with self.assertRaises(FileNotFoundError):
            qa.resolve(self.ws, "quest-missing", RUNTIME_ROOT)


class CheckDirTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="sidequestor-artifact-check-")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)

    def test_packaged_default_passes_its_own_check(self) -> None:
        self.assertEqual(qa.check_dir(DEFAULT), [])

    def test_valid_custom_folder_passes(self) -> None:
        self.assertEqual(qa.check_dir(_custom(self.root / "a")), [])

    def test_problems_are_listed(self) -> None:
        folder = _custom(self.root / "a", extra={
            "cdn.html": '<script src="https://cdn.example.com/x.js"></script>',
            "font.css": "@import url(//fonts.example.com/a.css);",
            "run.sh": "echo hi"})
        (folder / "data.json").write_text("{not json")
        (self.root / "secret.js").write_text("x")
        (folder / "secret.js").symlink_to(self.root / "secret.js")
        problems = "\n".join(qa.check_dir(folder))
        for words in ("cdn.html: loads something from another host", "font.css: loads something",
                      "run.sh: not an allowed file", "data.json is not valid JSON",
                      "secret.js: links are not allowed"):
            self.assertIn(words, problems)

    def test_missing_entry_and_manifest(self) -> None:
        folder = _custom(self.root / "a")
        (folder / "index.html").unlink()
        self.assertIn("entry page index.html is missing", qa.check_dir(folder))
        (folder / "artifact.json").unlink()
        self.assertEqual(qa.check_dir(folder), ["artifact.json is missing"])

    def test_oversized_data_is_refused(self) -> None:
        folder = _custom(self.root / "a")
        (folder / "data.json").write_text(json.dumps({"x": "y" * (qa.DATA_LIMIT + 10)}))
        self.assertTrue(any("data.json: larger than" in p for p in qa.check_dir(folder)))


class LifecycleTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="sidequestor-artifact-life-")
        self.addCleanup(self._tmp.cleanup)
        self.ws = Path(self._tmp.name)
        self.quest = _quest(self.ws)
        qa.link_default(self.quest)

    def test_apply_revert_reset(self) -> None:
        _custom(self.quest / "artifact.next")
        self.assertEqual(qa.apply(self.ws, "quest-demo")["title"], "Tracker")
        self.assertFalse(os.path.lexists(self.quest / "artifact.next"))
        self.assertEqual(qa.resolve(self.ws, "quest-demo", RUNTIME_ROOT)["kind"], "custom")
        self.assertTrue((self.quest / "artifact.prev").is_symlink())  # the old default link

        qa.revert(self.ws, "quest-demo")
        self.assertEqual(qa.resolve(self.ws, "quest-demo", RUNTIME_ROOT)["kind"], "default")
        qa.revert(self.ws, "quest-demo")
        self.assertEqual(qa.resolve(self.ws, "quest-demo", RUNTIME_ROOT)["kind"], "custom")

        qa.reset(self.ws, "quest-demo")
        self.assertEqual(os.readlink(self.quest / "artifact"), qa.DEFAULT_LINK)
        self.assertTrue((self.quest / "artifact.prev" / "artifact.json").is_file())
        actions = [e["action"] for e in _timeline(self.quest) if e["event"] == "artifact_updated"]
        self.assertEqual(actions, ["applied", "reverted", "reverted", "reset"])
        self.assertTrue(all("ts" in e for e in _timeline(self.quest)))

    def test_logging_never_follows_a_planted_timeline_link(self) -> None:
        target = self.ws / "victim.json"
        target.write_text("{}")
        (self.quest / "timeline.ndjson").unlink()
        (self.quest / "timeline.ndjson").symlink_to(target)
        with self.assertRaises(OSError):
            qa.reset(self.ws, "quest-demo")
        self.assertEqual(target.read_text(), "{}")

    def test_apply_refuses_an_invalid_next_and_changes_nothing(self) -> None:
        _custom(self.quest / "artifact.next", extra={"x.html": '<img src="http://e.com/a.png">'})
        with self.assertRaisesRegex(qa.ArtifactError, "another host"):
            qa.apply(self.ws, "quest-demo")
        self.assertEqual(os.readlink(self.quest / "artifact"), qa.DEFAULT_LINK)
        self.assertEqual(_timeline(self.quest), [])

    def test_apply_without_next_and_revert_without_prev_explain(self) -> None:
        with self.assertRaisesRegex(qa.ArtifactError, "artifact.next"):
            qa.apply(self.ws, "quest-demo")
        with self.assertRaisesRegex(qa.ArtifactError, "no previous"):
            qa.revert(self.ws, "quest-demo")

    def test_reset_of_a_default_quest_keeps_no_previous(self) -> None:
        qa.reset(self.ws, "quest-demo")
        self.assertFalse(os.path.lexists(self.quest / "artifact.prev"))

    def test_cli(self) -> None:
        env = patch.dict(os.environ, {"SIDEQUESTOR_WORKSPACE": str(self.ws),
                                      "SIDEQUESTOR_RUNTIME_ROOT": str(RUNTIME_ROOT)})
        env.start()
        self.addCleanup(env.stop)

        def run(*args):
            out, err = io.StringIO(), io.StringIO()
            with redirect_stdout(out), redirect_stderr(err):
                code = qa.main(list(args))
            return code, out.getvalue() + err.getvalue()

        self.assertEqual(run("status", "quest-demo"), (0, "quest-demo: default — Quest replay (scopes: visualization)\n"))
        self.assertEqual(run("check", "quest-demo")[0], 0)
        _custom(self.quest / "artifact.next", extra={"bad.html": '<script src="//x.io/a.js"></script>'})
        code, text = run("check", "quest-demo")
        self.assertEqual(code, 1)
        self.assertIn("bad.html", text)
        (self.quest / "artifact.next" / "bad.html").unlink()
        self.assertEqual(run("check", "quest-demo")[0], 0)
        self.assertEqual(run("apply", "quest-demo")[0], 0)
        self.assertIn("custom — Tracker", run("status", "quest-demo")[1])
        self.assertEqual(run("reset", "quest-demo")[0], 0)
        self.assertEqual(run("status", "quest-missing")[0], 1)


class PackagingTest(unittest.TestCase):
    def test_sync_ships_the_default_and_new_quests_link_to_it(self) -> None:
        with tempfile.TemporaryDirectory(prefix="sidequestor-artifact-sync-") as temp, \
                patch.dict(os.environ, {"SIDEQUESTOR_CONFIG_HOME": str(Path(temp) / "c")}):
            workspace = init_workspace(Path(temp) / "w", "W")
            sync_resources(workspace)
            engine_default = workspace.root / qa.ENGINE_DEFAULT
            self.assertTrue((engine_default / "artifact.json").is_file())
            self.assertTrue((engine_default.parent / "sq-artifact.js").is_file())
            quest = _quest(workspace.root)
            qa.link_default(quest)
            self.assertEqual((quest / "artifact").resolve(), engine_default.resolve())
            self.assertEqual(qa.resolve(workspace.root, "quest-demo", RUNTIME_ROOT)["kind"], "default")

    def test_new_quest_creates_the_default_link(self) -> None:
        source = (TRIAGE_ROOT / "skills" / "yaas-quest-creation" / "new-quest.py").read_text()
        self.assertIn('"artifacts", "visualizer"', source)
        self.assertIn('(quest_dir / "artifact").symlink_to(', source)

    def test_skill_is_packaged(self) -> None:
        skill = TRIAGE_ROOT / "skills" / "yaas-quest-artifact" / "SKILL.md"
        text = skill.read_text()
        self.assertTrue(text.startswith("---\nname: yaas-quest-artifact\n"))
        for words in ("sq artifact check", "sq artifact apply", "artifact.next", "textContent"):
            self.assertIn(words, text)


class _Headers(dict):
    def get(self, key, default=None):
        return super().get(key, default)


class ServerRoutesTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="sidequestor-artifact-server-")
        self.addCleanup(self._tmp.cleanup)
        self.ws = Path(self._tmp.name)
        self.quest = _quest(self.ws)
        env = patch.dict(os.environ, {"YAAS_WORKSPACE": str(self.ws),
                                      "YAAS_RUNTIME_ROOT": str(RUNTIME_ROOT)})
        env.start()
        self.addCleanup(env.stop)
        loaded = set(sys.modules)
        for name in ("approval_store", "approval_state", "tick_state", "inbox"):
            sys.modules.pop(name, None)
        self.addCleanup(lambda: [sys.modules.pop(n) for n in set(sys.modules) - loaded])
        spec = importlib.util.spec_from_file_location(
            "sidequestor_dashboard_artifact_test", TRIAGE_ROOT / "ops" / "dashboard-server.py")
        self.server = importlib.util.module_from_spec(spec)
        assert spec.loader is not None
        with patch.object(sys, "argv", ["dashboard-server.py"]):
            spec.loader.exec_module(self.server)
        self.host = sorted(self.server.ALLOWED_HOSTS)[0]

    def get(self, path: str, *, authed: bool = True):
        handler = self.server.Handler.__new__(self.server.Handler)
        cookie = f"{self.server.COOKIE_NAME}={self.server.SESSION_TOKEN}" if authed else ""
        handler.headers = _Headers({"Host": self.host, "Cookie": cookie})
        handler.path = path
        handler.wfile = io.BytesIO()
        result = {"status": None, "headers": {}, "json": None}
        handler.send_response = lambda status, *_: result.__setitem__("status", status)
        handler.send_header = lambda key, value: result["headers"].__setitem__(key, value)
        handler.end_headers = lambda: None
        handler.send_error = lambda status, message=None: result.__setitem__("status", status)

        def send_json(data, status=200, **_):
            result["status"], result["json"] = status, data
        handler._send_json = send_json
        handler.do_GET()
        result["body"] = handler.wfile.getvalue()
        return result

    def token(self, quest_id="quest-demo"):
        return self.server.quest_artifact.frame_token(self.server.SESSION_TOKEN, quest_id)

    def test_frame_files_need_the_token_not_the_cookie(self) -> None:
        ok = self.get(f"/artifact/quest-demo/{self.token()}/index.html", authed=False)
        self.assertEqual(ok["status"], 200)
        csp = ok["headers"]["Content-Security-Policy"]
        self.assertTrue(csp.startswith("sandbox allow-scripts"))
        self.assertNotIn("X-Frame-Options", ok["headers"])
        self.assertEqual(ok["headers"]["X-Content-Type-Options"], "nosniff")
        for path in (f"/artifact/quest-demo/{'0' * 32}/index.html",
                     f"/artifact/quest-other/{self.token()}/index.html",
                     f"/artifact/quest-demo/{self.token()}/../meta.json",
                     "/artifact/quest-demo/index.html"):
            with self.subTest(path=path):
                result = self.get(path, authed=False)
                self.assertEqual(result["status"], 404)
                self.assertEqual(result["body"], b"")

    def test_sdk_is_public_and_sandboxed(self) -> None:
        result = self.get("/artifact-sdk/sq-artifact.js", authed=False)
        self.assertEqual(result["status"], 200)
        self.assertIn(b"SQArtifact", result["body"])
        self.assertTrue(result["headers"]["Content-Security-Policy"].startswith("sandbox"))

    def test_artifact_api_needs_the_cookie(self) -> None:
        self.assertEqual(self.get("/api/quest/quest-demo/artifact", authed=False)["status"], 403)
        view = self.get("/api/quest/quest-demo/artifact")
        self.assertEqual(view["status"], 200)
        self.assertEqual(view["json"]["kind"], "default")
        self.assertEqual(view["json"]["frame_url"], f"/artifact/quest-demo/{self.token()}/index.html")
        self.assertEqual(self.get("/api/quest/quest-demo/artifact/data")["status"], 400)
        self.assertEqual(self.get("/api/quest/quest-missing/artifact")["status"], 404)

    def test_data_endpoint_serves_declared_data(self) -> None:
        _custom(self.quest / "artifact", scopes=("data",))
        result = self.get("/api/quest/quest-demo/artifact/data")
        self.assertEqual((result["status"], result["json"]), (200, {"data": {"rows": [1, 2]}}))

    def test_quest_detail_carries_the_artifact_view(self) -> None:
        detail = self.server.build_quest_detail("quest-demo")
        self.assertEqual(detail["artifact"]["kind"], "default")
        self.assertEqual(detail["artifact"]["title"], "Quest replay")

    def test_the_replay_switch_turns_artifacts_off(self) -> None:
        with patch.object(self.server, "_dotenv", return_value="0"):
            self.assertIsNone(self.server.build_quest_detail("quest-demo")["artifact"])
            self.assertEqual(self.get(f"/artifact/quest-demo/{self.token()}/index.html",
                                      authed=False)["status"], 404)
            self.assertEqual(self.get("/api/quest/quest-demo/artifact")["status"], 404)
            self.assertEqual(self.get("/artifact-sdk/sq-artifact.js", authed=False)["body"], b"")

    def test_run_history_reads_legacy_string_targets(self) -> None:
        rows = [
            {"ts": "2026-12-03T13:35:10Z", "event": "gate_dispatch_tokens", "backend": "codex",
             "targets": "quest-demo", "wall_sec": 3},
            {"ts": "2026-12-03T13:36:10Z", "event": "gate_dispatch_tokens", "targets": ["quest-demo"],
             "exit": 0, "cost_usd": 0.1},
            {"ts": "2026-12-03T13:37:10Z", "event": "gate_dispatch_failure", "targets": "quest-demo",
             "exit_code": 1},
        ]
        (self.ws / "state").mkdir(exist_ok=True)
        (self.ws / "state" / "run-log.ndjson").write_text("\n".join(json.dumps(r) for r in rows) + "\n")
        runs = self.server.build_history()["runs"]
        self.assertTrue(all(r["targets"] == ["quest-demo"] for r in runs))
        by_ts = {r["ts"]: r for r in runs}
        self.assertIsNone(by_ts["2026-12-03T13:35:10Z"]["ok"])  # no exit recorded: unknown
        self.assertTrue(by_ts["2026-12-03T13:36:10Z"]["ok"])

    def test_dashboard_page_may_frame_same_origin_only(self) -> None:
        csp = self.server._csp_html("n")
        self.assertIn("frame-src 'self'", csp)
        self.assertIn("frame-ancestors 'none'", csp)


if __name__ == "__main__":
    unittest.main()
