"""`sq setup` flags answer every wizard prompt, so a desktop agent can run setup."""

import json
import os
import subprocess
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from sidequestor import cli
from sidequestor.native import RUNTIME_ROOT
from sidequestor.setup import (SetupAnswers, check_worker_clis, is_wizard_args, offer_onboarding,
                               parse_setup_args, provision_env, run_setup)
from sidequestor.setup_worker import setup_worker
from sidequestor.workspace import init_workspace


def no_prompt(prompt):
    raise AssertionError(f"unexpected prompt: {prompt}")


def closed_stdin(_prompt):
    raise EOFError


class ParseSetupArgsTests(unittest.TestCase):
    def test_wizard_detection_keeps_existing_actions(self):
        self.assertTrue(is_wizard_args([]))
        self.assertTrue(is_wizard_args(["--non-interactive"]))
        self.assertTrue(is_wizard_args(["--agent", "codex"]))
        self.assertTrue(is_wizard_args(["--agent=codex"]))
        for args in (["--manifest"], ["--instructions"], ["--select-workspace"],
                     ["--production", "install"], ["install"], ["--render-only"]):
            self.assertFalse(is_wizard_args(args), args)

    def test_every_prompt_has_a_flag(self):
        interactive, answers = parse_setup_args([
            "--agent", "claude", "--model", "claude-sonnet-5-5", "--effort", "medium",
            "--permission-mode", "acceptEdits", "--slack", "--slack-app-id", "A1",
            "--slack-client-id", "1.2", "--slack-workspace-name", "Acme Corp",
            "--slack-workspace-domain", "acme", "--dashboard-app", "terminal", "--install-cli",
            "--no-update-cli", "--onboarding", "later", "--mac-app", "--accept-defaults"])
        self.assertTrue(interactive)
        self.assertEqual(answers, SetupAnswers(
            accept_defaults=True, agent="claude", model="claude-sonnet-5-5", effort="medium",
            permission_mode="acceptEdits", slack=True, slack_app_id="A1", slack_client_id="1.2",
            slack_workspace_name="Acme Corp", slack_workspace_domain="acme",
            dashboard_app="terminal", install_cli=True, update_cli=False, onboarding="later",
            mac_app=True))
        self.assertIs(parse_setup_args(["--no-mac-app"])[1].mac_app, False)
        self.assertEqual(parse_setup_args(["--non-interactive"]), (False, SetupAnswers()))

    def test_invalid_flags_are_rejected(self):
        for args in (["--agent", "gemini"], ["--dashboard-app", "vim"], ["--slack", "--no-slack"],
                     ["--model", "x\ny"], ["--slack-app-id", "A1\nSLACK_X=1"], ["--effort", "$(id)"],
                     ["--claude-slack-app", "--slack-app-id", "A1"],
                     ["--claude-slack-app", "--no-slack"],
                     ["--non-interactive", "--onboarding", "terminal"], ["--agent"],
                     ["--mac-app", "--no-mac-app"]):
            with self.subTest(args=args), redirect_stderr(StringIO()), self.assertRaises(SystemExit):
                parse_setup_args(args)


class SetupFlagTests(unittest.TestCase):
    def setUp(self):
        self.config_home = tempfile.TemporaryDirectory(prefix="sidequestor-config-")
        self.addCleanup(self.config_home.cleanup)
        patcher = patch.dict(os.environ, {"YAAS_CONFIG_HOME": self.config_home.name})
        patcher.start()
        self.addCleanup(patcher.stop)
        raw = tempfile.TemporaryDirectory()
        self.addCleanup(raw.cleanup)
        self.workspace = init_workspace(raw.name)

    def provision(self, args, *, input_fn=no_prompt, env=None):
        if env is not None:
            self.workspace.env_file.write_text(env)
        interactive, answers = parse_setup_args(args)
        with redirect_stdout(StringIO()) as output:
            provision_env(self.workspace, input_fn=input_fn, interactive=interactive, answers=answers)
        return output.getvalue()

    def env_text(self):
        return self.workspace.env_file.read_text()

    def test_flags_answer_every_provisioning_prompt(self):
        self.provision(["--agent", "codex", "--model", "gpt-test", "--effort", "medium",
                        "--permission-mode", "acceptEdits", "--slack", "--slack-app-id", "A1",
                        "--slack-client-id", "1.2", "--slack-workspace-name", "Acme Corp",
                        "--slack-workspace-domain", "acme", "--dashboard-app", "terminal"])
        content = self.env_text()
        for line in ("SIDEQUESTOR_AGENT=codex", "SIDEQUESTOR_CODEX_MODEL=gpt-test",
                     "SIDEQUESTOR_CODEX_EFFORT=medium", "SIDEQUESTOR_CODEX_PERMISSION_MODE=acceptEdits",
                     "SIDEQUESTOR_SLACK_CHECKERS_ENABLED=1", "SLACK_APP_ID=A1", "SLACK_CLIENT_ID=1.2",
                     "SLACK_WORKSPACE_NAME='Acme Corp'", "SLACK_WORKSPACE_DOMAIN=acme",
                     "SIDEQUESTOR_OPEN_IN=terminal"):
            self.assertIn(line + "\n", content)
        self.assertEqual(oct(self.workspace.env_file.stat().st_mode & 0o777), "0o600")

    def test_non_interactive_flags_fill_slack_values_it_used_to_require(self):
        self.provision(["--non-interactive", "--slack", "--slack-app-id", "A1", "--slack-client-id", "1.2",
                        "--slack-workspace-name", "Acme", "--slack-workspace-domain", "acme"],
                       input_fn=no_prompt, env="")
        self.assertIn("SIDEQUESTOR_SLACK_CHECKERS_ENABLED=1\n", self.env_text())
        self.assertIn("SIDEQUESTOR_AGENT=codex\n", self.env_text())
        with self.assertRaisesRegex(SystemExit, "pass --slack-workspace-name"):
            self.provision(["--non-interactive", "--slack", "--slack-app-id", "A1", "--slack-client-id", "1.2"],
                           env="")

    def test_accept_defaults_never_prompts_and_uses_interactive_defaults(self):
        output = self.provision(["--accept-defaults", "--no-slack"], input_fn=no_prompt, env="")
        content = self.env_text()
        for line in ("SIDEQUESTOR_SLACK_CHECKERS_ENABLED=0", "SIDEQUESTOR_AGENT=codex",
                     "SIDEQUESTOR_CODEX_MODEL=gpt-6.1-sol", "SIDEQUESTOR_CODEX_EFFORT=high",
                     "SIDEQUESTOR_CODEX_PERMISSION_MODE=bypassPermissions", "SIDEQUESTOR_OPEN_IN=codex"):
            self.assertIn(line + "\n", content)
        self.assertIn("without approval", output)  # the bypass risk is still announced

    def test_accept_defaults_does_not_choose_claudes_slack_app_silently(self):
        with self.assertRaisesRegex(SystemExit, "--claude-slack-app"):
            self.provision(["--accept-defaults", "--agent", "claude", "--slack"], env="")
        self.assertEqual(self.env_text(), "")

    def test_claude_slack_app_flag_selects_claudes_identifiers(self):
        claude_app = json.loads((RUNTIME_ROOT / "yaas-triage/setup/yaas-app-config.json").read_text())["claude_app"]
        self.provision(["--accept-defaults", "--agent", "claude", "--slack", "--claude-slack-app",
                        "--slack-workspace-name", "Acme", "--slack-workspace-domain", "acme"], env="")
        self.assertIn(f"SLACK_APP_ID={claude_app['app_id']}\n", self.env_text())
        self.assertIn(f"SLACK_CLIENT_ID={claude_app['client_id']}\n", self.env_text())
        with self.assertRaisesRegex(SystemExit, "requires the claude worker"):
            self.provision(["--accept-defaults", "--agent", "codex", "--claude-slack-app"], env="")

    def test_worker_flags_replace_saved_values_and_say_so(self):
        saved = ("SIDEQUESTOR_AGENT=codex\nSIDEQUESTOR_SLACK_CHECKERS_ENABLED=0\nSIDEQUESTOR_CLAUDE_MODEL=old\n"
                 "SIDEQUESTOR_CLAUDE_EFFORT=high\nSIDEQUESTOR_CLAUDE_PERMISSION_MODE=bypassPermissions\n"
                 "SIDEQUESTOR_OPEN_IN=codex\nCUSTOM=keep\n")
        output = self.provision(["--agent", "claude", "--model", "new", "--dashboard-app", "claude"], env=saved)
        content = self.env_text()
        self.assertIn("SIDEQUESTOR_AGENT=claude\n", content)
        self.assertIn("SIDEQUESTOR_CLAUDE_MODEL=new\n", content)
        self.assertIn("SIDEQUESTOR_OPEN_IN=claude\n", content)
        self.assertIn("CUSTOM=keep\n", content)
        self.assertEqual(content.count("SIDEQUESTOR_AGENT="), 1)
        self.assertIn("SIDEQUESTOR_AGENT: codex -> claude", output)
        # The same flags again change nothing.
        before = self.env_text()
        self.provision(["--agent", "claude", "--model", "new", "--dashboard-app", "claude"])
        self.assertEqual(self.env_text(), before)

    def test_slack_app_flags_never_replace_a_different_saved_app(self):
        saved = "SIDEQUESTOR_AGENT=codex\nSIDEQUESTOR_SLACK_CHECKERS_ENABLED=0\nSLACK_APP_ID=AOLD\nSLACK_CLIENT_ID=\n"
        with self.assertRaisesRegex(SystemExit, "SLACK_APP_ID is already set"):
            self.provision(["--non-interactive", "--slack-app-id", "ANEW", "--slack-client-id", "1.2"], env=saved)
        self.assertEqual(self.env_text(), saved)
        self.provision(["--non-interactive", "--slack-app-id", "AOLD", "--slack-client-id", "1.2"], env=saved)
        self.assertIn("SLACK_APP_ID=AOLD\nSLACK_CLIENT_ID=1.2\n", self.env_text())

    def test_slack_flag_requires_the_slack_connector(self):
        with self.assertRaisesRegex(SystemExit, "SIDEQUESTOR_CHECKER_CONNECTORS"):
            self.provision(["--slack"], env="SIDEQUESTOR_CHECKER_CONNECTORS=email\n")

    def test_empty_model_is_only_for_cursor(self):
        self.provision(["--non-interactive", "--agent", "cursor", "--model", ""],
                       env="SIDEQUESTOR_CURSOR_MODEL=composer\nSIDEQUESTOR_SLACK_CHECKERS_ENABLED=0\n")
        self.assertIn("SIDEQUESTOR_CURSOR_MODEL=\n", self.env_text())
        with self.assertRaisesRegex(SystemExit, "cannot be empty"):
            self.provision(["--non-interactive", "--agent", "codex", "--model", ""])

    def test_missing_answer_without_terminal_names_the_flag(self):
        with self.assertRaisesRegex(SystemExit, "Pass --slack or --no-slack"):
            self.provision([], input_fn=closed_stdin, env="")
        with self.assertRaisesRegex(SystemExit, "Pass --dashboard-app"):
            self.provision(["--agent", "codex", "--no-slack", "--model", "m", "--effort", "high",
                            "--permission-mode", "bypassPermissions"], input_fn=closed_stdin, env="")

    def test_install_cli_flag_installs_only_the_selected_cli_without_prompting(self):
        found = {"codex": None, "claude": None}

        def install(command, **_kwargs):
            found["codex"] = "/bin/codex"
            return SimpleNamespace(returncode=0)

        with patch("sidequestor.setup.resolve_job_path", return_value=SimpleNamespace(value="/bin")), \
             patch("sidequestor.setup.find_agent", side_effect=lambda name, _path: found[name]), \
             patch("sidequestor.setup.shutil.which", return_value="/bin/npm"), \
             patch("sidequestor.setup.subprocess.run", side_effect=install) as run, \
             redirect_stdout(StringIO()):
            ready = check_worker_clis(self.workspace, Path("/python"), agent="codex", input_fn=no_prompt,
                                      install_cli=True)
        self.assertTrue(ready)
        run.assert_called_once_with(["/bin/npm", "install", "-g", "@openai/codex"],
                                    cwd=self.workspace.root, check=False)
        with patch("sidequestor.setup.resolve_job_path", return_value=SimpleNamespace(value="/bin")), \
             patch("sidequestor.setup.find_agent", return_value=None), \
             patch("sidequestor.setup.subprocess.run") as run, redirect_stdout(StringIO()):
            ready = check_worker_clis(self.workspace, Path("/python"), agent="codex", input_fn=no_prompt,
                                      install_cli=False)
        self.assertFalse(ready)
        run.assert_not_called()

    def test_update_cli_flag_replaces_the_update_prompt(self):
        path = SimpleNamespace(agent="codex", agent_binary="/codex")
        for update_cli in (False, True):
            with self.subTest(update_cli=update_cli), \
                 patch("sidequestor.setup_worker.worker_environment", return_value=(path, {"PATH": "/bin"})), \
                 patch("sidequestor.setup_worker.invoke",
                       return_value=subprocess.CompletedProcess([], 0, "codex 1.0", "")), \
                 patch("sidequestor.setup_worker.update_command", return_value=None) as update, \
                 patch("sidequestor.launchd.production_status", return_value={}), \
                 patch("sidequestor.setup_worker.auth_check", return_value="stop here"), \
                 patch("sidequestor.setup_worker.save_state"), \
                 redirect_stdout(StringIO()):
                self.assertFalse(setup_worker(self.workspace, Path("/python"), interactive=True,
                                              input_fn=no_prompt, update_cli=update_cli))
                self.assertEqual(update.called, update_cli)

    def test_onboarding_flag_replaces_the_prompt(self):
        started = []
        with patch("sidequestor.setup.find_onboarding_quest", return_value=None), redirect_stdout(StringIO()):
            self.assertEqual(offer_onboarding(self.workspace, slack_ready=True, input_fn=no_prompt,
                                              start=lambda *a: started.append(a) or 0, choice="later"), 0)
            self.assertEqual(started, [])
            offer_onboarding(self.workspace, slack_ready=True, input_fn=no_prompt,
                             start=lambda ws, mode: started.append(mode) or 0, choice="slack")
            self.assertEqual(started, ["slack"])
            self.assertEqual(offer_onboarding(self.workspace, slack_ready=False, input_fn=no_prompt,
                                              start=lambda *a: 0, choice="slack"), 1)

    def test_run_setup_with_accept_defaults_asks_nothing_and_postpones_onboarding(self):
        self.workspace.env_file.write_text("")
        _, answers = parse_setup_args(["--accept-defaults", "--agent", "codex", "--no-slack"])
        offers = []
        with patch("sidequestor.setup.check_worker_clis", return_value=True) as check, \
             patch("sidequestor.setup.setup_worker", return_value=True) as worker, \
             patch("sidequestor.setup.set_default_workspace"), \
             patch("sidequestor.setup.install_production", return_value={"jobs": {}}), \
             patch("sidequestor.setup.wait_for_dashboard_url", return_value="http://localhost:8877"), \
             patch("sidequestor.setup.offer_onboarding",
                   side_effect=lambda *a, **k: offers.append(k["choice"]) or 0), \
             patch("sidequestor.setup.offer_dashboard_app") as mac_app, \
             patch("sidequestor.setup.subprocess.run") as oauth, \
             redirect_stdout(StringIO()):
            result = run_setup(self.workspace, Path("/python"), input_fn=no_prompt, answers=answers)
        self.assertEqual(result, 0)
        oauth.assert_not_called()
        self.assertIs(check.call_args.kwargs["install_cli"], False)
        self.assertIs(worker.call_args.kwargs["update_cli"], False)
        self.assertIs(mac_app.call_args.kwargs["choice"], False)  # optional install only on request
        self.assertEqual(offers, ["later"])

    def test_start_failure_is_a_message_not_a_traceback(self):
        from sidequestor.launchd import LaunchdLifecycleError
        self.workspace.env_file.write_text("")
        _, answers = parse_setup_args(["--accept-defaults", "--agent", "codex", "--no-slack"])
        out = StringIO()
        with patch("sidequestor.setup.check_worker_clis", return_value=True), \
             patch("sidequestor.setup.setup_worker", return_value=True), \
             patch("sidequestor.setup.set_default_workspace"), \
             patch("sidequestor.setup.install_production",
                   side_effect=LaunchdLifecycleError("Dashboard port 8877 is occupied.")), \
             patch("sidequestor.setup.wait_for_dashboard_url") as wait, \
             patch("sidequestor.setup.subprocess.run"), \
             redirect_stdout(out):
            result = run_setup(self.workspace, Path("/python"), input_fn=no_prompt, answers=answers)
        self.assertEqual(result, 1)
        self.assertIn("Dashboard port 8877 is occupied.", out.getvalue())
        self.assertIn("Setup is incomplete", out.getvalue())
        wait.assert_not_called()

    def _run_quiet_setup(self, args, interactive_expected):
        self.workspace.env_file.write_text("")
        interactive, answers = parse_setup_args(args)
        self.assertIs(interactive, interactive_expected)
        with patch("sidequestor.setup.check_worker_clis", return_value=True), \
             patch("sidequestor.setup.setup_worker", return_value=True), \
             patch("sidequestor.setup.set_default_workspace"), \
             patch("sidequestor.setup.install_production", return_value={"jobs": {}}), \
             patch("sidequestor.setup.wait_for_dashboard_url", return_value="http://localhost:8877"), \
             patch("sidequestor.setup.offer_onboarding", return_value=0), \
             patch("sidequestor.setup.offer_dashboard_app") as mac_app, \
             patch("sidequestor.setup.subprocess.run"), \
             redirect_stdout(StringIO()):
            self.assertEqual(run_setup(self.workspace, Path("/python"), input_fn=no_prompt,
                                       interactive=interactive, answers=answers), 0)
        return mac_app

    def test_non_interactive_mac_app_flag_still_installs(self):
        mac_app = self._run_quiet_setup(
            ["--non-interactive", "--agent", "codex", "--no-slack", "--mac-app"], False)
        self.assertIs(mac_app.call_args.kwargs["choice"], True)

    def test_non_interactive_without_mac_app_flag_never_offers(self):
        mac_app = self._run_quiet_setup(["--non-interactive", "--agent", "codex", "--no-slack"], False)
        mac_app.assert_not_called()

    def test_accept_defaults_skips_the_slack_authorization_pause(self):
        for flags, expected in ((["--accept-defaults"], True), ([], False)):
            with self.subTest(flags=flags):
                self.workspace.env_file.write_text(
                    "SIDEQUESTOR_AGENT=codex\nSIDEQUESTOR_CHECKER_CONNECTORS=slack\n"
                    "SIDEQUESTOR_SLACK_CHECKERS_ENABLED=1\n")
                _, answers = parse_setup_args(flags)
                with patch("sidequestor.setup.provision_env"), \
                     patch("sidequestor.setup.subprocess.run", return_value=SimpleNamespace(returncode=5)) as oauth, \
                     redirect_stdout(StringIO()):
                    self.assertEqual(run_setup(self.workspace, Path("/python"), answers=answers), 5)
                self.assertEqual("--no-pause" in oauth.call_args.args[0], expected)

    def test_cli_passes_flags_to_run_setup_and_rejects_bad_flags_early(self):
        with patch("sidequestor.cli.run_setup", return_value=0) as setup, \
             patch("sidequestor.launchd.start_executable", return_value=Path(os.path.abspath(cli.sys.executable))), \
             redirect_stdout(StringIO()):
            code = cli.main(["--workspace", str(self.workspace.root), "setup", "--non-interactive",
                             "--agent", "claude", "--no-slack"])
        self.assertEqual(code, 0)
        self.assertFalse(setup.call_args.kwargs["interactive"])
        self.assertEqual(setup.call_args.kwargs["answers"].agent, "claude")
        with patch("sidequestor.cli._workspace") as select, redirect_stderr(StringIO()), \
             self.assertRaises(SystemExit):
            cli.main(["--workspace", str(self.workspace.root), "setup", "--agent", "gemini"])
        select.assert_not_called()


if __name__ == "__main__":
    unittest.main()
