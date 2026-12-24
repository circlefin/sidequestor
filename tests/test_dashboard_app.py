from __future__ import annotations

import io
import json
import os
import subprocess
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from sidequestor import dashboard_app, setup
from sidequestor.workspace import init_workspace


class FakeTools:
    """Stand-ins for osacompile, sips, iconutil, plutil, codesign and open."""

    def __init__(self, *, size=(64, 64), fail: str | None = None,
                 fail_first: str | None = None) -> None:
        self.calls: list[list[str]] = []
        self.size = size
        self.fail = fail
        self.fail_first = fail_first
        self.sources: list[bytes] = []

    def __call__(self, command, **_kwargs):
        self.calls.append(list(command))
        tool = command[0]
        if tool == self.fail:
            return subprocess.CompletedProcess(command, 1, "", f"{tool} broke")
        if tool == self.fail_first:
            self.fail_first = None
            return subprocess.CompletedProcess(command, 1, "", f"{tool} broke once")
        if tool == "osacompile":
            app = Path(command[2])
            resources = app / "Contents" / "Resources"
            resources.mkdir(parents=True)
            (resources / "applet.icns").write_bytes(b"default")
            (resources / "Assets.car").write_bytes(b"car")
            (app / "Contents" / "Info.plist").write_text("plist")
            (resources / "script.txt").write_text(Path(command[3]).read_text())
        elif tool == "sips" and "-g" in command:
            return subprocess.CompletedProcess(
                command, 0, f"  pixelWidth: {self.size[0]}\n  pixelHeight: {self.size[1]}\n", "")
        elif tool == "sips" and "--out" in command:
            source = Path(command[command.index("--out") - 1])
            if "format" in command:
                self.sources.append(source.read_bytes())
            Path(command[command.index("--out") + 1]).write_bytes(b"png")
        elif tool == "iconutil":
            Path(command[command.index("-o") + 1]).write_bytes(b"icns")
        return subprocess.CompletedProcess(command, 0, "", "")


class _AppFixture(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        self.apps = root / "Applications"
        patcher = patch.dict(os.environ, {
            "SIDEQUESTOR_APPLICATIONS_DIR": str(self.apps),
            "SIDEQUESTOR_CONFIG_HOME": str(root / "config"),
        })
        patcher.start()
        self.addCleanup(patcher.stop)
        self.workspace = init_workspace(root / "work", "Work")
        self.workspace.state.mkdir(parents=True, exist_ok=True)
        (self.workspace.state / "dashboard-url.txt").write_text("http://127.0.0.1:8877/\n")
        for name, value in (("preflight", None),):
            p = patch.object(dashboard_app, name, return_value=value)
            p.start()
            self.addCleanup(p.stop)

    def _install(self, tools: FakeTools) -> Path:
        with patch.object(dashboard_app, "_run", tools):
            return dashboard_app.install_dashboard_app(self.workspace)

    def _set_theme_logo(self, body: bytes = b"theme-logo") -> None:
        theme = self.workspace.root / "theme"
        (theme / "assets").mkdir(parents=True)
        (theme / "assets" / "logo.png").write_bytes(body)
        (theme / "branding.json").write_text(json.dumps({"logo": "assets/logo.png"}))


class DashboardAppTest(_AppFixture):
    def test_app_is_named_after_workspace(self):
        self.assertEqual(dashboard_app.app_path(self.workspace), self.apps / "Sidequestor (Work).app")

    def test_install_uses_packaged_mark_without_theme(self):
        tools = FakeTools()
        path = self._install(tools)
        self.assertTrue(path.is_dir())
        self.assertEqual(tools.sources, [dashboard_app.DEFAULT_LOGO.read_bytes()])
        resources = path / "Contents" / "Resources"
        self.assertEqual((resources / "applet.icns").read_bytes(), b"icns")
        self.assertFalse((resources / "Assets.car").exists())
        self.assertIn(["codesign", "--force", "--deep", "--sign", "-", str(self.temp_staged(tools))],
                      tools.calls)

    def temp_staged(self, tools: FakeTools) -> str:
        return next(call[2] for call in tools.calls if call[0] == "osacompile")

    def test_install_prefers_theme_logo(self):
        self._set_theme_logo(b"my-logo")
        tools = FakeTools()
        self._install(tools)
        self.assertEqual(tools.sources, [b"my-logo"])

    def test_broken_theme_logo_falls_back_to_packaged_mark(self):
        self._set_theme_logo(b"my-logo")
        tools = FakeTools()
        calls = {"n": 0}
        real = tools.__call__

        def flaky(command, **kwargs):
            if command[0] == "iconutil":
                calls["n"] += 1
                if calls["n"] == 1:
                    return subprocess.CompletedProcess(command, 1, "", "bad image")
            return real(command, **kwargs)

        with patch.object(dashboard_app, "_run", flaky):
            path = dashboard_app.install_dashboard_app(self.workspace)
        self.assertEqual(tools.sources, [b"my-logo", dashboard_app.DEFAULT_LOGO.read_bytes()])
        self.assertTrue(path.is_dir())

    def test_non_square_logo_is_padded(self):
        tools = FakeTools(size=(200, 100))
        self._install(tools)
        self.assertTrue(any("--padToHeightWidth" in call and "200" in call for call in tools.calls))

    def test_launcher_reads_current_port_and_opens_chrome_app_window(self):
        path = self._install(FakeTools())
        script = (path / "Contents" / "Resources" / "script.txt").read_text()
        self.assertIn(str(self.workspace.state / "dashboard-url.txt"), script)
        self.assertIn('set dashboardPort to "8877"', script)
        self.assertIn('"http://127.0.0.1:" & dashboardPort', script)
        self.assertIn('"Google Chrome"', script)
        self.assertIn("--app=", script)

    def test_launcher_port_filter_accepts_only_plain_loopback_urls(self):
        cases = {
            "http://127.0.0.1:8877/\n": "8877",
            "http://localhost:9000\n": "9000",
            "http://127.0.0.1:8877@evil.example/\n": "",
            "http://evil.example:8877/\n": "",
            "https://127.0.0.1:8877/\n": "",
            "http://127.0.0.1:8877/x\n": "",
        }
        for text, expected in cases.items():
            url_file = Path(self.temp.name) / "url.txt"
            url_file.write_text(text)
            result = subprocess.run(["sed", "-nE", dashboard_app.PORT_SED, str(url_file)],
                                    capture_output=True, text=True, check=True)
            self.assertEqual(result.stdout.strip(), expected, text)

    def test_app_records_its_workspace(self):
        path = self._install(FakeTools())
        self.assertEqual(dashboard_app._owner(path), self.workspace.instance_id)

    def test_same_display_name_gets_its_own_app(self):
        first = self._install(FakeTools())
        other = init_workspace(Path(self.temp.name) / "other" / "work", "Work")
        other.state.mkdir(parents=True, exist_ok=True)
        (other.state / "dashboard-url.txt").write_text("http://127.0.0.1:8878/\n")
        with patch.object(dashboard_app, "_run", FakeTools()):
            second = dashboard_app.install_dashboard_app(other)
        self.assertNotEqual(first, second)
        self.assertEqual(dashboard_app._owner(first), self.workspace.instance_id)
        self.assertEqual(dashboard_app._owner(second), other.instance_id)
        self.assertEqual(dashboard_app.uninstall_dashboard_app(other), second)
        self.assertTrue(first.exists())

    def test_refuses_to_replace_an_app_it_did_not_make(self):
        names = dashboard_app._candidate_names(self.workspace)
        for name in names:
            (self.apps / f"{name}.app" / "Contents").mkdir(parents=True)
        with self.assertRaisesRegex(dashboard_app.DashboardAppError, "not made by this workspace"):
            self._install(FakeTools())
        self.assertIsNone(dashboard_app.uninstall_dashboard_app(self.workspace))
        for name in names:
            self.assertTrue((self.apps / f"{name}.app" / "Contents").is_dir())

    def test_foreign_app_with_friendly_name_is_left_alone(self):
        foreign = self.apps / f"{dashboard_app._candidate_names(self.workspace)[0]}.app"
        (foreign / "Contents").mkdir(parents=True)
        path = self._install(FakeTools())
        self.assertNotEqual(path, foreign)
        self.assertTrue((foreign / "Contents").is_dir())

    def test_failed_swap_restores_previous_app(self):
        path = self._install(FakeTools())
        (path / "keep").write_text("old")
        real_move = dashboard_app.shutil.move

        def move(src, dst):
            if str(src).endswith(path.name) and "sq-dashboard-app-" in str(src):
                raise OSError("disk full")
            return real_move(src, dst)

        with patch.object(dashboard_app.shutil, "move", move), \
                self.assertRaisesRegex(dashboard_app.DashboardAppError, "disk full"):
            self._install(FakeTools())
        self.assertEqual((path / "keep").read_text(), "old")

    def test_failed_restore_keeps_previous_app_beside_target(self):
        path = self._install(FakeTools())
        (path / "keep").write_text("old")
        real_move = dashboard_app.shutil.move

        def move(src, dst):
            if "sq-dashboard-app-" in str(src):
                raise OSError("disk full")
            return real_move(src, dst)

        with patch.object(dashboard_app.shutil, "move", move), \
                patch.object(dashboard_app.os, "rename", side_effect=OSError("busy")), \
                self.assertRaisesRegex(dashboard_app.DashboardAppError, "previous app is kept"):
            self._install(FakeTools())
        kept = [p for p in self.apps.iterdir() if p.name.startswith(f".{path.name}.previous-")]
        self.assertEqual(len(kept), 1)
        self.assertEqual((kept[0] / "keep").read_text(), "old")

    def test_successful_reinstall_leaves_no_backup(self):
        self._install(FakeTools())
        self._install(FakeTools())
        self.assertEqual([p.name for p in self.apps.iterdir() if p.name.startswith(".")], [])

    def test_unwritable_applications_dir_is_a_clean_error(self):
        with patch.object(Path, "mkdir", side_effect=PermissionError("denied")), \
                self.assertRaisesRegex(dashboard_app.DashboardAppError, "denied"):
            self._install(FakeTools())

    def test_reinstall_replaces_existing_app(self):
        path = self._install(FakeTools())
        (path / "stale").write_text("x")
        self._install(FakeTools())
        self.assertFalse((path / "stale").exists())

    def test_requires_running_dashboard(self):
        (self.workspace.state / "dashboard-url.txt").unlink()
        with self.assertRaisesRegex(dashboard_app.DashboardAppError, "not running"):
            self._install(FakeTools())

    def test_build_failure_raises_and_leaves_no_app(self):
        with self.assertRaisesRegex(dashboard_app.DashboardAppError, "Building the app failed"):
            self._install(FakeTools(fail="osacompile"))
        self.assertFalse(dashboard_app.app_path(self.workspace).exists())

    def test_uninstall(self):
        path = self._install(FakeTools())
        self.assertEqual(dashboard_app.uninstall_dashboard_app(self.workspace), path)
        self.assertFalse(path.exists())
        self.assertIsNone(dashboard_app.uninstall_dashboard_app(self.workspace))


class RefreshTest(_AppFixture):
    """The heartbeat's quiet rebuild when the theme logo changes."""

    def _refresh(self, tools=None):
        with patch.object(dashboard_app, "_run", tools or FakeTools()):
            return dashboard_app.refresh_dashboard_app(self.workspace)

    def test_records_requested_and_built_logo(self):
        path = self._install(FakeTools())
        requested, built = dashboard_app._recorded_fingerprints(path)
        self.assertEqual(requested, dashboard_app.logo_fingerprint(self.workspace))
        self.assertEqual(built, requested)
        self.assertTrue(requested.startswith("default:"))

    def test_newer_default_mark_is_picked_up_behind_a_broken_theme_logo(self):
        self._set_theme_logo(b"broken")
        self._install(FakeTools(fail_first="iconutil"))
        self.assertIsNone(self._refresh())  # Broken logo, nothing new: settled.
        new_mark = Path(self.temp.name) / "mark.png"
        new_mark.write_bytes(b"new-mark")
        with patch.object(dashboard_app, "DEFAULT_LOGO", new_mark):
            tools = FakeTools(fail_first="iconutil")
            self.assertIsNotNone(self._refresh(tools))
            self.assertIn(b"new-mark", tools.sources)
            self.assertIsNone(self._refresh(FakeTools(fail_first="iconutil")))

    def test_uninstall_just_before_lock_is_not_undone(self):
        path = self._install(FakeTools())
        self._set_theme_logo(b"new-logo")
        real_lock = dashboard_app._apps_lock

        def lock_after_uninstall():
            dashboard_app.shutil.rmtree(path)  # Uninstall wins the race.
            return real_lock()

        tools = FakeTools()
        with patch.object(dashboard_app, "_apps_lock", lock_after_uninstall):
            self.assertIsNone(self._refresh(tools))
        self.assertFalse(path.exists())
        self.assertEqual(tools.calls, [])

    def test_rebuild_reregisters_with_launch_services(self):
        fake = Path(self.temp.name) / "lsregister"
        fake.write_text("")
        tools = FakeTools()
        with patch.object(dashboard_app, "LSREGISTER", str(fake)):
            path = self._install(tools)
        self.assertIn([str(fake), "-f", str(path)], tools.calls)

    def test_no_app_means_no_refresh(self):
        tools = FakeTools()
        self.assertIsNone(self._refresh(tools))
        self.assertEqual(tools.calls, [])
        self.assertFalse(self.apps.exists())

    def test_unchanged_logo_does_nothing(self):
        self._install(FakeTools())
        tools = FakeTools()
        self.assertIsNone(self._refresh(tools))
        self.assertEqual(tools.calls, [])

    def test_new_theme_logo_rebuilds(self):
        path = self._install(FakeTools())
        self._set_theme_logo(b"new-logo")
        tools = FakeTools()
        self.assertEqual(self._refresh(tools), path)
        self.assertEqual(tools.sources, [b"new-logo"])
        self.assertIsNone(self._refresh())  # Settled until the next change.

    def test_broken_theme_logo_is_not_rebuilt_every_heartbeat(self):
        self._install(FakeTools())
        self._set_theme_logo(b"broken")
        self.assertIsNotNone(self._refresh(FakeTools(fail_first="iconutil")))
        self.assertIsNone(self._refresh(FakeTools(fail_first="iconutil")))

    def test_dashboard_down_waits_for_next_heartbeat(self):
        self._install(FakeTools())
        self._set_theme_logo(b"new-logo")
        (self.workspace.state / "dashboard-url.txt").unlink()
        tools = FakeTools()
        self.assertIsNone(self._refresh(tools))
        self.assertEqual(tools.calls, [])

    def test_other_workspace_app_is_not_refreshed(self):
        foreign = self.apps / f"{dashboard_app._candidate_names(self.workspace)[0]}.app"
        (foreign / "Contents" / "Resources").mkdir(parents=True)
        (foreign / "Contents" / "Resources" / dashboard_app.MARKER).write_text("someone-else")
        self.assertIsNone(self._refresh())
        self.assertEqual(dashboard_app._owner(foreign), "someone-else")

    def test_main_always_exits_zero(self):
        err = io.StringIO()
        with patch.object(dashboard_app.sys, "platform", "darwin"), \
                patch.object(dashboard_app, "refresh_dashboard_app", side_effect=RuntimeError("x")), \
                redirect_stderr(err):
            self.assertEqual(dashboard_app.main(["--refresh", str(self.workspace.root)]), 0)
        self.assertIn("skipped", err.getvalue())
        self.assertEqual(dashboard_app.main(["--bogus"]), 2)

    def test_heartbeat_runs_refresh_in_background(self):
        script = (dashboard_app.RUNTIME_ROOT / "yaas-triage" / "ops" / "heartbeat-loop.sh").read_text()
        self.assertIn('-m sidequestor.dashboard_app --refresh "$WORKSPACE_ROOT"', script)
        self.assertIn('APP_PID=$!', script)


class PreflightTest(unittest.TestCase):
    def test_non_macos_is_unsupported(self):
        with patch.object(dashboard_app.sys, "platform", "linux"):
            self.assertIn("macOS", dashboard_app.preflight())

    def test_missing_chrome(self):
        with patch.object(dashboard_app.sys, "platform", "darwin"), \
                patch.object(dashboard_app.shutil, "which", return_value="/usr/bin/x"), \
                patch.object(dashboard_app, "_run",
                             return_value=subprocess.CompletedProcess([], 1, "", "")):
            self.assertIn("Chrome", dashboard_app.preflight())


class SetupOfferTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        with patch.dict(os.environ, {"SIDEQUESTOR_CONFIG_HOME": str(Path(self.temp.name) / "c")}):
            self.workspace = init_workspace(Path(self.temp.name) / "w", "W")

    def _offer(self, answer, *, preflight=None, install=None, choice=None):
        installs = []

        def fake_install(workspace):
            installs.append(workspace)
            if isinstance(install, Exception):
                raise install
            return Path("/Applications/x.app")

        out = io.StringIO()
        with patch.object(dashboard_app, "preflight", return_value=preflight), \
                patch.object(dashboard_app, "install_dashboard_app", fake_install), \
                redirect_stdout(out):
            result = setup.offer_dashboard_app(self.workspace, input_fn=answer, choice=choice)
        return result, installs, out.getvalue()

    def test_default_yes_installs(self):
        result, installs, _ = self._offer(lambda _p: "")
        self.assertTrue(result)
        self.assertEqual(len(installs), 1)

    def test_no_skips_with_hint(self):
        result, installs, out = self._offer(lambda _p: "n")
        self.assertFalse(result)
        self.assertEqual(installs, [])
        self.assertIn("dashboard app", out)

    def test_unsupported_machine_is_silent(self):
        result, installs, out = self._offer("y", preflight="Google Chrome is not installed.")
        self.assertFalse(result)
        self.assertEqual((installs, out), ([], ""))

    def test_unexpected_error_does_not_fail_setup(self):
        result, _, out = self._offer(lambda _p: "y", install=PermissionError("denied"))
        self.assertFalse(result)
        self.assertIn("Setup continues", out)

    def test_preflight_crash_does_not_fail_setup(self):
        with patch.object(dashboard_app, "preflight", side_effect=OSError("boom")):
            self.assertFalse(setup.offer_dashboard_app(self.workspace, input_fn=lambda _p: "y"))

    def test_mac_app_flag_installs_without_prompting(self):
        def no_prompt(prompt):
            raise AssertionError(f"unexpected prompt: {prompt}")
        result, installs, _ = self._offer(no_prompt, choice=True)
        self.assertTrue(result)
        self.assertEqual(len(installs), 1)

    def test_no_mac_app_flag_skips_without_prompting_or_checking(self):
        def no_prompt(prompt):
            raise AssertionError(f"unexpected prompt: {prompt}")
        with patch.object(dashboard_app, "preflight", side_effect=AssertionError("checked")):
            out = io.StringIO()
            with redirect_stdout(out):
                result = setup.offer_dashboard_app(self.workspace, input_fn=no_prompt, choice=False)
        self.assertFalse(result)
        self.assertIn("dashboard app", out.getvalue())

    def test_install_failure_does_not_fail_setup(self):
        result, _, out = self._offer(lambda _p: "y", install=dashboard_app.DashboardAppError("boom"))
        self.assertFalse(result)
        self.assertIn("Setup continues", out)


class CliTest(unittest.TestCase):
    def test_bad_app_action_is_rejected(self):
        from sidequestor import cli
        with tempfile.TemporaryDirectory() as temp, \
                patch.dict(os.environ, {"SIDEQUESTOR_CONFIG_HOME": str(Path(temp) / "c")}):
            workspace = init_workspace(Path(temp) / "w", "W")
            with self.assertRaisesRegex(SystemExit, "usage: sq dashboard app"):
                cli._cmd_dashboard(workspace, ["app", "bogus"])

    def test_install_error_returns_1(self):
        from sidequestor import cli
        with tempfile.TemporaryDirectory() as temp, \
                patch.dict(os.environ, {"SIDEQUESTOR_CONFIG_HOME": str(Path(temp) / "c")}), \
                patch.object(dashboard_app, "install_dashboard_app",
                             side_effect=dashboard_app.DashboardAppError("nope")):
            workspace = init_workspace(Path(temp) / "w", "W")
            err = io.StringIO()
            with redirect_stderr(err):
                self.assertEqual(cli._cmd_dashboard(workspace, ["app"]), 1)
            self.assertIn("nope", err.getvalue())


if __name__ == "__main__":
    unittest.main()
