"""Offline checks for the public one-command bootstrap.

Every external command is a stub in a private bin directory; nothing is downloaded
or installed, and Homebrew is hidden unless a test supplies its own stub.
"""

import os
import subprocess
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "install.sh"
CIRCLE_TEMPLATE = ROOT / "install-circle.sh.in"


class InstallScriptTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="sidequestor-install-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.home = self.root / "home"
        self.home.mkdir()
        self.bin = self.root / "bin"
        self.bin.mkdir()
        self.log = self.root / "calls"
        self.env = {key: value for key, value in os.environ.items()
                    if not key.startswith(("SIDEQUESTOR_", "YAAS_", "OPENAI_", "ANTHROPIC_", "CODEX_",
                                           "CLAUDE_CODE_", "HOMEBREW_"))}
        self.env.update(HOME=str(self.home), XDG_CONFIG_HOME=str(self.home / ".config"),
                        TEST_BIN=str(self.bin), TEST_LOG=str(self.log),
                        HOMEBREW_PREFIX=str(self.root / "no-homebrew"),
                        PATH=f"{self.bin}:/usr/bin:/bin")
        self.command("uv", """#!/bin/sh
if [ "$1 $2 $3" = "tool dir --bin" ]; then printf '%s\\n' "$TEST_BIN"; exit 0; fi
printf 'uv %s\\n' "$*" >> "$TEST_LOG"
if [ "$1 $2" = "tool install" ]; then cp "$TEST_BIN/sq.template" "$TEST_BIN/sq"; chmod +x "$TEST_BIN/sq"; fi
""")
        self.command("sq.template", """#!/bin/sh
if [ "$1 $2" = "setup --help" ]; then
    [ -n "${TEST_OLD_SQ:-}" ] || printf 'setup [--non-interactive] [--accept-defaults]\\n'
    exit 0
fi
printf 'sq %s\\n' "$*" >> "$TEST_LOG"
if [ "$1" = init ]; then mkdir -p "$2/.yaas"; : > "$2/.yaas/instance.json"; printf '%s' "${TEST_INIT_ENV:-}" > "$2/.env"; fi
""")
        # Downloads fail unless a test opts in; the Cursor installer is the only stubbed URL.
        self.command("curl", """#!/bin/sh
printf 'curl %s\\n' "$*" >> "$TEST_LOG"
url=""; out=""
while [ "$#" -gt 0 ]; do
    case "$1" in -o) out=$2; shift 2 ;; -*) shift ;; *) url=$1; shift ;; esac
done
if [ "$url" = https://cursor.com/install ] && [ -n "${TEST_ALLOW_CURSOR:-}" ]; then
    printf '#!/bin/sh\\nmkdir -p "$HOME/.local/bin"\\nprintf "#!/bin/sh\\\\necho Logged in\\\\n" > "$HOME/.local/bin/cursor-agent"\\nchmod +x "$HOME/.local/bin/cursor-agent"\\n' > "$out"
    exit 0
fi
exit 99
""")
        for tool in ("jq", "openssl"):
            self.command(tool, "#!/bin/sh\nexit 0\n")

    def command(self, name, body):
        path = self.bin / name
        path.write_text(body)
        path.chmod(0o755)

    def run_installer(self, *args):
        return subprocess.run(["sh", str(SCRIPT), *args], env=self.env, capture_output=True,
                              text=True, stdin=subprocess.DEVNULL)

    def calls(self):
        return self.log.read_text().splitlines() if self.log.exists() else []

    def register_workspace(self):
        (self.home / ".config/yaas").mkdir(parents=True)
        (self.home / ".config/yaas/instances.json").write_text("[]")
        self.command("sq", (self.bin / "sq.template").read_text())

    def add_node(self):
        self.command("node", "#!/bin/sh\nexit 0\n")
        self.command("npm", """#!/bin/sh
printf 'npm %s\\n' "$*" >> "$TEST_LOG"
if [ "$1 $2" = "prefix -g" ]; then printf '%s\\n' "$TEST_BIN/../npm-global"; exit 0; fi
if [ "$1 $2 $3" = "install -g @openai/codex" ]; then
    printf '#!/bin/sh\\nprintf "codex %%s\\\\n" "$*" >> "$TEST_LOG"\\nexit 0\\n' > "$TEST_BIN/codex"; chmod +x "$TEST_BIN/codex"
fi
if [ "$1 $2 $3" = "install -g @anthropic-ai/claude-code" ]; then
    printf '#!/bin/sh\\necho "{\\\\"loggedIn\\\\": true}"\\n' > "$TEST_BIN/claude"; chmod +x "$TEST_BIN/claude"
fi
""")

    def write_slack_app(self, body=None):
        path = self.root / "slack-app.env"
        path.write_text(body if body is not None else (
            "# Slack app identifiers (not secrets)\n"
            "SLACK_APP_ID=ATEST123\n"
            "SLACK_CLIENT_ID=\"12345.67890\"\n"
            "export SLACK_WORKSPACE_NAME=Fixture\n"
            "SLACK_WORKSPACE_DOMAIN=fixture.example\n"))
        return path

    # --- Backward-compatible paths -------------------------------------------------

    def test_fresh_install_creates_only_default_workspace(self):
        result = self.run_installer()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((self.home / "sidequestor/.yaas/instance.json").exists())
        workspace = self.home / "sidequestor"
        self.assertEqual(self.calls(), [
            "uv python install 3.11",
            "uv tool install --python 3.11 sidequestor",
            "uv tool update-shell",
            f"sq init {workspace}",
            f"sq --workspace {workspace} setup",
            f"sq --workspace {workspace} start",
            f"sq --workspace {workspace} doctor",
            f"sq --workspace {workspace} dashboard",
        ])
        self.assertIn("sq onboard --slack", result.stdout)

    def test_registered_user_does_not_get_second_workspace(self):
        self.register_workspace()
        result = self.run_installer()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse((self.home / "sidequestor").exists())
        self.assertEqual(self.calls(), ["sq setup", "sq start", "sq doctor", "sq dashboard"])

    def test_rerun_is_idempotent(self):
        first = self.run_installer()
        self.assertEqual(first.returncode, 0, first.stderr)
        self.log.unlink()
        second = self.run_installer()
        self.assertEqual(second.returncode, 0, second.stderr)
        workspace = self.home / "sidequestor"
        self.assertIn("Using your existing Sidequestor installation", second.stdout)
        self.assertIn(f"Using your existing workspace at {workspace}", second.stdout)
        self.assertFalse(any(call.startswith(("uv ", "sq init")) for call in self.calls()))

    def test_upgrade_flag_upgrades_existing_installation_only_when_asked(self):
        self.command("sq", (self.bin / "sq.template").read_text())
        result = self.run_installer("--upgrade")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.calls()[0], "sq upgrade --yes")

    def test_doctor_problems_do_not_stop_the_installer(self):
        self.command("sq", (self.bin / "sq.template").read_text().replace(
            "if [ \"$1\" = init ]", "[ \"$3\" = doctor ] && exit 1\nif [ \"$1\" = init ]"))
        result = self.run_installer()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("sq doctor reported problems", result.stdout)

    def test_supplied_slack_metadata_is_seeded_once_without_overwriting(self):
        self.env.update(SIDEQUESTOR_INSTALL_SLACK_APP_ID="ATEST123",
                        SIDEQUESTOR_INSTALL_SLACK_CLIENT_ID="12345.67890",
                        SIDEQUESTOR_INSTALL_SLACK_WORKSPACE_NAME="Fixture",
                        SIDEQUESTOR_INSTALL_SLACK_WORKSPACE_DOMAIN="fixture.example")
        first = self.run_installer()
        self.assertEqual(first.returncode, 0, first.stderr)
        second = self.run_installer()
        self.assertEqual(second.returncode, 0, second.stderr)
        env_file = self.home / "sidequestor/.env"
        self.assertEqual(env_file.read_text().count("SLACK_APP_ID=ATEST123"), 1)
        self.assertEqual(env_file.read_text().count("SLACK_CLIENT_ID=12345.67890"), 1)
        self.assertEqual(oct(env_file.stat().st_mode & 0o777), "0o600")
        # Legacy variables without --agent keep today's plain, interactive setup.
        self.assertIn(f"sq --workspace {self.home / 'sidequestor'} setup", self.calls())

        self.env["SIDEQUESTOR_INSTALL_SLACK_APP_ID"] = "AOTHER123"
        changed = self.run_installer()
        self.assertNotEqual(changed.returncode, 0)
        self.assertIn("Existing SLACK_APP_ID differs", changed.stderr)
        self.assertIn("SLACK_APP_ID=ATEST123", env_file.read_text())

    def test_unrendered_circle_placeholders_are_rejected(self):
        self.env.update(SIDEQUESTOR_INSTALL_SLACK_APP_ID="@SLACK_APP_ID@",
                        SIDEQUESTOR_INSTALL_SLACK_CLIENT_ID="1.2",
                        SIDEQUESTOR_INSTALL_SLACK_WORKSPACE_NAME="Fixture",
                        SIDEQUESTOR_INSTALL_SLACK_WORKSPACE_DOMAIN="fixture.example")
        result = self.run_installer()
        self.assertEqual(result.returncode, 1)
        self.assertIn("Invalid SLACK_APP_ID", result.stderr)
        self.assertEqual(self.calls(), [])

    # --- --slack-app ----------------------------------------------------------------

    def test_slack_app_file_fills_template_placeholders_once(self):
        self.env["TEST_INIT_ENV"] = "SIDEQUESTOR_AGENT=codex\nSLACK_APP_ID=\nSLACK_CLIENT_ID=\n"
        slack_app = self.write_slack_app()
        for _ in range(2):
            result = self.run_installer("--slack-app", str(slack_app))
            self.assertEqual(result.returncode, 0, result.stderr)
        content = (self.home / "sidequestor/.env").read_text()
        self.assertEqual(content.splitlines(), [
            "SIDEQUESTOR_AGENT=codex",
            "SLACK_APP_ID=ATEST123",
            "SLACK_CLIENT_ID=12345.67890",
            "SLACK_WORKSPACE_NAME=Fixture",
            "SLACK_WORKSPACE_DOMAIN=fixture.example",
        ])
        self.assertNotIn("ATEST123", result.stdout + result.stderr)

    def test_slack_app_file_conflicts_change_nothing(self):
        self.env["TEST_INIT_ENV"] = "SLACK_WORKSPACE_DOMAIN=other.example\n"
        result = self.run_installer("--slack-app", str(self.write_slack_app()))
        self.assertEqual(result.returncode, 1)
        self.assertIn("Existing SLACK_WORKSPACE_DOMAIN differs", result.stderr)
        self.assertEqual((self.home / "sidequestor/.env").read_text(), "SLACK_WORKSPACE_DOMAIN=other.example\n")
        self.assertFalse(any("setup" in call for call in self.calls()))

    def test_slack_app_file_must_agree_with_legacy_variables(self):
        self.env["SIDEQUESTOR_INSTALL_SLACK_APP_ID"] = "AOTHER123"
        result = self.run_installer("--slack-app", str(self.write_slack_app()))
        self.assertEqual(result.returncode, 1)
        self.assertIn("differs from SIDEQUESTOR_INSTALL_SLACK_APP_ID", result.stderr)
        self.assertEqual(self.calls(), [])

    def test_slack_app_file_rejects_secrets_without_echoing_them(self):
        slack_app = self.write_slack_app("SLACK_APP_ID=ATEST123\nSLACK_CLIENT_SECRET=hunter2-secret\n")
        result = self.run_installer("--slack-app", str(slack_app))
        self.assertEqual(result.returncode, 1)
        self.assertIn("unsupported key", result.stderr)
        self.assertNotIn("hunter2", result.stdout + result.stderr)
        self.assertEqual(self.calls(), [])

    def test_incomplete_or_missing_slack_app_file_fails_before_installing(self):
        incomplete = self.run_installer("--slack-app", str(self.write_slack_app("SLACK_APP_ID=A1\n")))
        self.assertEqual(incomplete.returncode, 1)
        self.assertIn("Slack Client ID is missing", incomplete.stderr)
        missing = self.run_installer("--slack-app", str(self.root / "nope.env"))
        self.assertEqual(missing.returncode, 1)
        self.assertIn("not found", missing.stderr)
        self.assertEqual(self.calls(), [])

    def test_registered_workspace_receives_slack_app_through_setup_flags(self):
        self.register_workspace()
        result = self.run_installer("--slack-app", str(self.write_slack_app()))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse((self.home / "sidequestor").exists())
        self.assertEqual(self.calls()[0],
                         "sq setup --slack-app-id ATEST123 --slack-client-id 12345.67890 "
                         "--slack-workspace-name Fixture --slack-workspace-domain fixture.example")

    def test_old_sq_on_registered_workspace_keeps_plain_setup(self):
        self.register_workspace()
        self.env.update(TEST_OLD_SQ="1", SIDEQUESTOR_INSTALL_SLACK_APP_ID="ATEST123",
                        SIDEQUESTOR_INSTALL_SLACK_CLIENT_ID="12345.67890",
                        SIDEQUESTOR_INSTALL_SLACK_WORKSPACE_NAME="Fixture",
                        SIDEQUESTOR_INSTALL_SLACK_WORKSPACE_DOMAIN="fixture.example")
        result = self.run_installer()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.calls(), ["sq setup", "sq start", "sq doctor", "sq dashboard"])
        self.assertIn("too old", result.stdout)

    def test_slack_workspace_name_may_contain_spaces(self):
        body = ("SLACK_APP_ID=ATEST123\nSLACK_CLIENT_ID=12345.67890\n"
                "SLACK_WORKSPACE_NAME=Acme Corp\nSLACK_WORKSPACE_DOMAIN=acme\n")
        self.env["TEST_INIT_ENV"] = "SLACK_WORKSPACE_NAME=\n"
        for _ in range(2):
            result = self.run_installer("--slack-app", str(self.write_slack_app(body)))
            self.assertEqual(result.returncode, 0, result.stderr)
        content = (self.home / "sidequestor/.env").read_text()
        self.assertEqual(content.count("SLACK_WORKSPACE_NAME="), 1)
        self.assertIn('SLACK_WORKSPACE_NAME="Acme Corp"\n', content)
        sourced = subprocess.run(["bash", "-c", f"set -a; . '{self.home / 'sidequestor/.env'}'; "
                                  'printf %s "$SLACK_WORKSPACE_NAME"'], capture_output=True, text=True)
        self.assertEqual(sourced.stdout, "Acme Corp")

        # Registered workspaces receive it as a single setup argument.
        self.log.unlink()
        self.register_workspace()
        self.command("sq", (self.bin / "sq.template").read_text().replace(
            "printf 'sq %s\\n' \"$*\"", "for a in \"$@\"; do printf '[%s]' \"$a\"; done >> \"$TEST_LOG\"; echo >> \"$TEST_LOG\""))
        result = self.run_installer("--slack-app", str(self.write_slack_app(body)))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("[--slack-workspace-name][Acme Corp]", self.calls()[0])

    def test_invalid_workspace_names_are_still_rejected(self):
        for name in (" Leading", "Bad;name", "$(id)"):
            with self.subTest(name=name):
                body = f"SLACK_APP_ID=A1\nSLACK_CLIENT_ID=1.2\nSLACK_WORKSPACE_NAME={name}\nSLACK_WORKSPACE_DOMAIN=d\n"
                result = self.run_installer("--slack-app", str(self.write_slack_app(body)))
                self.assertEqual(result.returncode, 1)
                self.assertIn("Invalid SLACK_WORKSPACE_NAME", result.stderr)

    def test_old_sq_on_registered_workspace_refuses_to_ignore_slack_app_file(self):
        self.register_workspace()
        self.env["TEST_OLD_SQ"] = "1"
        result = self.run_installer("--slack-app", str(self.write_slack_app()))
        self.assertEqual(result.returncode, 1)
        self.assertIn("--upgrade", result.stderr)
        self.assertEqual(self.calls(), [])

    def test_cli_found_outside_path_is_added_for_setup(self):
        local_bin = self.home / ".local/bin"
        local_bin.mkdir(parents=True)
        (local_bin / "codex").write_text("#!/bin/sh\nexit 0\n")
        (local_bin / "codex").chmod(0o755)
        self.command("sq.template", (self.bin / "sq.template").read_text().replace(
            "printf 'sq %s\\n' \"$*\" >> \"$TEST_LOG\"",
            "printf 'sq %s\\n' \"$*\" >> \"$TEST_LOG\"\n[ \"$3\" = setup ] && printf 'PATH=%s\\n' \"$PATH\" >> \"$TEST_LOG\""))
        result = self.run_installer("--agent", "codex")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(f"{local_bin} is not on your shell PATH", result.stdout)
        path_line = next(call for call in self.calls() if call.startswith("PATH="))
        self.assertTrue(path_line.startswith(f"PATH={local_bin}:"))

    def test_old_sq_with_agent_asks_for_upgrade(self):
        self.register_workspace()
        self.add_node()
        self.command("codex", "#!/bin/sh\nexit 0\n")
        self.env["TEST_OLD_SQ"] = "1"
        result = self.run_installer("--agent", "codex")
        self.assertEqual(result.returncode, 1)
        self.assertIn("--upgrade", result.stderr)
        self.assertNotIn("sq setup", self.calls())

    # --- --workspace and passthrough ------------------------------------------------

    def test_explicit_workspace_wins_over_registered_default(self):
        self.register_workspace()
        target = self.root / "work space"
        result = self.run_installer(f"--workspace={target}", "--", "--no-slack", "--accept-defaults")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((target / ".yaas/instance.json").exists())
        self.assertIn(f"sq --workspace {target} setup --no-slack --accept-defaults", self.calls())

    def test_bad_options_fail_before_any_change(self):
        for args, message in ((["--agent", "gemini"], "--agent must be"),
                              (["--frobnicate"], "Unknown option"),
                              (["--workspace"], "needs a value"),
                              (["--slack-app="], "needs a value")):
            with self.subTest(args=args):
                result = self.run_installer(*args)
                self.assertEqual(result.returncode, 1)
                self.assertIn(message, result.stderr)
        self.assertEqual(self.calls(), [])

    def test_help(self):
        result = self.run_installer("--help")
        self.assertEqual(result.returncode, 0)
        self.assertIn("--slack-app FILE", result.stdout)

    # --- --agent --------------------------------------------------------------------

    def test_agent_cli_is_installed_with_npm_and_passed_to_setup(self):
        self.add_node()
        result = self.run_installer("--agent", "codex")
        self.assertEqual(result.returncode, 0, result.stderr)
        calls = self.calls()
        self.assertIn("npm install -g @openai/codex", calls)
        self.assertIn("codex login status", calls)
        workspace = self.home / "sidequestor"
        self.assertIn(f"sq --workspace {workspace} setup --agent codex", calls)

        self.log.unlink()
        again = self.run_installer("--agent", "codex")
        self.assertEqual(again.returncode, 0, again.stderr)
        self.assertNotIn("npm install -g @openai/codex", self.calls())

    def test_agent_and_slack_app_make_setup_non_interactive(self):
        self.add_node()
        result = self.run_installer("--agent", "claude", "--slack-app", str(self.write_slack_app()))
        self.assertEqual(result.returncode, 0, result.stderr)
        workspace = self.home / "sidequestor"
        self.assertIn(f"sq --workspace {workspace} setup --agent claude --slack --accept-defaults",
                      self.calls())
        self.assertIn("SLACK_APP_ID=ATEST123", (workspace / ".env").read_text())

    def test_flags_after_double_dash_win_over_installer_flags(self):
        from sidequestor.setup import parse_setup_args
        self.add_node()
        workspace = self.home / "sidequestor"
        prefix = f"sq --workspace {workspace} setup "
        for forwarded, expected in (
                (["--no-slack"], "--accept-defaults --agent claude --no-slack"),
                (["--slack", "--accept-defaults", "--mac-app"], "--agent claude --slack --accept-defaults --mac-app"),
                (["--accept-defaults"], "--slack --agent claude --accept-defaults"),
                (["--mac-app"], "--slack --accept-defaults --agent claude --mac-app")):
            with self.subTest(forwarded=forwarded):
                if self.log.exists():
                    self.log.unlink()
                result = self.run_installer("--agent", "claude", "--slack-app", str(self.write_slack_app()),
                                            "--", *forwarded)
                self.assertEqual(result.returncode, 0, result.stderr)
                setup = next(call for call in self.calls() if call.startswith(prefix))
                args = setup[len(prefix):].split()
                self.assertEqual(sorted(args), sorted(expected.split()))
                self.assertEqual(args[-len(forwarded):], forwarded)
                # The real sq setup parser accepts what the installer passes.
                _, answers = parse_setup_args(args)
                self.assertEqual(answers.slack, "--no-slack" not in forwarded)
                self.assertTrue(answers.accept_defaults)

    def test_signed_out_agent_prints_login_command_and_stops_before_setup(self):
        self.command("codex", "#!/bin/sh\nprintf 'codex %s\\n' \"$*\" >> \"$TEST_LOG\"\nexit 1\n")
        result = self.run_installer("--agent", "codex")
        self.assertEqual(result.returncode, 3, result.stderr)
        self.assertIn("    codex login", result.stdout)
        self.assertTrue((self.home / "sidequestor/.yaas/instance.json").exists())
        self.assertFalse(any(" setup" in call for call in self.calls()))
        self.assertNotIn("codex login\n", "\n".join(self.calls()) + "\n")  # never logs in itself

    def test_claude_login_is_read_from_auth_status(self):
        self.command("claude", "#!/bin/sh\necho '{\"loggedIn\": false}'\n")
        result = self.run_installer("--agent", "claude")
        self.assertEqual(result.returncode, 3)
        self.assertIn("claude auth login", result.stdout)

    def test_api_key_auth_is_not_treated_as_signed_out(self):
        self.command("codex", "#!/bin/sh\nexit 1\n")
        self.env["OPENAI_API_KEY"] = "test-not-a-real-key"
        result = self.run_installer("--agent", "codex")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Could not confirm", result.stdout)
        self.assertNotIn("test-not-a-real-key", result.stdout + result.stderr)

    def test_missing_node_without_homebrew_prints_homebrew_command(self):
        result = self.run_installer("--agent", "codex")
        self.assertEqual(result.returncode, 1)
        self.assertIn("Homebrew/install", result.stderr)
        self.assertEqual(self.calls(), [])

    def test_missing_node_is_installed_with_homebrew(self):
        prefix = self.root / "homebrew"
        (prefix / "bin").mkdir(parents=True)
        brew = prefix / "bin/brew"
        brew.write_text("""#!/bin/sh
printf 'brew %s\\n' "$*" >> "$TEST_LOG"
if [ "$1 $2" = "install node" ]; then
    printf '#!/bin/sh\\nexit 0\\n' > "$TEST_BIN/node"; chmod +x "$TEST_BIN/node"
    cp "$TEST_BIN/npm.stub" "$TEST_BIN/npm"; chmod +x "$TEST_BIN/npm"
fi
""")
        brew.chmod(0o755)
        self.add_node()
        (self.bin / "npm").rename(self.bin / "npm.stub")
        (self.bin / "node").unlink()
        self.env["HOMEBREW_PREFIX"] = str(prefix)
        result = self.run_installer("--agent", "codex")
        self.assertEqual(result.returncode, 0, result.stderr)
        calls = self.calls()
        self.assertLess(calls.index("brew install node"), calls.index("npm install -g @openai/codex"))

    def test_cursor_cli_uses_its_own_installer(self):
        self.env["TEST_ALLOW_CURSOR"] = "1"
        result = self.run_installer("--agent", "cursor")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((self.home / ".local/bin/cursor-agent").exists())
        self.assertIn("sq --workspace {} setup --agent cursor".format(self.home / "sidequestor"),
                      self.calls())

    # --- Circle template --------------------------------------------------------------

    def test_circle_template_passes_slack_app_file_and_arguments(self):
        rendered = CIRCLE_TEMPLATE.read_text()
        for key in ("SLACK_APP_ID", "SLACK_CLIENT_ID", "SLACK_WORKSPACE_NAME", "SLACK_WORKSPACE_DOMAIN"):
            self.assertIn(f"{key}=@{key}@", rendered)
            rendered = rendered.replace(f"@{key}@", {"SLACK_APP_ID": "ATEST123",
                                                     "SLACK_CLIENT_ID": "12345.67890",
                                                     "SLACK_WORKSPACE_NAME": "Fixture",
                                                     "SLACK_WORKSPACE_DOMAIN": "fixture.example"}[key])
        self.assertNotIn("SIDEQUESTOR_INSTALL_SLACK", rendered)
        circle = self.root / "install-circle.sh"
        circle.write_text(rendered)
        fake_installer = self.root / "fake-install.sh"
        fake_installer.write_text(
            '#!/bin/sh\nprintf "install %s\\n" "$*" >> "$TEST_LOG"\n'
            'while [ "$#" -gt 0 ]; do [ "$1" = --slack-app ] && cat "$2" >> "$TEST_LOG"; shift; done\n')
        self.command("gh", f"#!/bin/sh\ncat {fake_installer}\n")
        result = subprocess.run(["sh", str(circle), "--agent", "codex"], env=self.env,
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        calls = self.calls()
        self.assertTrue(calls[0].startswith("install --slack-app "))
        self.assertTrue(calls[0].endswith(" --agent codex"))
        self.assertIn("SLACK_APP_ID=ATEST123", calls)
        self.assertIn("SLACK_WORKSPACE_DOMAIN=fixture.example", calls)


if __name__ == "__main__":
    unittest.main()
