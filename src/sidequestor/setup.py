"""Interactive, non-destructive workspace onboarding."""

from __future__ import annotations

import argparse
import json
import re
import shlex
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

from .dashboard import wait_for_dashboard_url
from .job_path import find_agent, resolve_job_path
from .launchd import LaunchdLifecycleError, install_production
from .native import RUNTIME_ROOT
from .onboarding import find_quest as find_onboarding_quest
from .onboarding import run_onboard
from .quest_terminal import QuestTerminalError
from .resources import sync_resources
from .workspace import Workspace, set_default_workspace, workspace_command
from .setup_worker import setup_worker
from .setup_output import section, subsection, note, command, bold


_PLACEHOLDERS = {None, "", "<set>", "CHANGE_ME", "TODO"}
_BACKENDS = {"claude", "codex", "cursor"}
_CLI_PACKAGES = {"codex": "@openai/codex", "claude": "@anthropic-ai/claude-code"}
_MODEL_DEFAULTS = {
    "claude": "claude-opus-5-5",
    "codex": "gpt-6.1-sol",
    "cursor": "",
}
_ENV_LINE = re.compile(r"^(?P<key>[A-Za-z_][A-Za-z0-9_]*)=(?P<value>.*)$")
_INTERACTIVE_INSTRUCTIONS = (
    "Before acting on a triage dispatch, read `.yaas/engine/current/OPERATING.md`.\n"
    "Engine-managed skills are installed under `.yaas/engine/current/skills/`."
)


def _value(lines: list[str], key: str) -> str | None:
    for line in lines:
        match = _ENV_LINE.match(line)
        if match and match.group("key") == key:
            value = match.group("value").strip()
            if len(value) >= 2 and value[0] == value[-1] == '"':
                value = value[1:-1]
            return value
    return None


def _set_missing(lines: list[str], values: dict[str, str], replace=frozenset()) -> list[str]:
    """Fill empty or placeholder keys; keys in ``replace`` also overwrite saved values."""
    result = list(lines)
    positions = {}
    for index, line in enumerate(result):
        match = _ENV_LINE.match(line)
        if match and match.group("key") not in positions:
            positions[match.group("key")] = index
    for key, value in values.items():
        rendered = f"{key}={shlex.quote(value) if value else ''}\n"
        index = positions.get(key)
        if index is not None:
            current = _value(result, key)
            if current not in _PLACEHOLDERS and key not in replace:
                continue
            result[index] = rendered
        else:
            if result and not result[-1].endswith("\n"):
                result[-1] += "\n"
            if result and result[-1].strip():
                result.append("\n")
            result.append(rendered)
    return result


_SETTING_VALUE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/@+-]*$")
_SLACK_VALUE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 ._-]*$")
_OPEN_IN = ("codex", "claude", "cursor", "terminal")
_ONBOARDING = ("slack", "terminal", "later")


@dataclass
class SetupAnswers:
    """Answers supplied as `sq setup` flags instead of at the interactive prompts.

    None means "not supplied": the saved value is kept, or the prompt is shown.
    """

    accept_defaults: bool = False
    agent: str | None = None
    model: str | None = None
    effort: str | None = None
    permission_mode: str | None = None
    slack: bool | None = None
    slack_app_id: str | None = None
    slack_client_id: str | None = None
    slack_workspace_name: str | None = None
    slack_workspace_domain: str | None = None
    claude_slack_app: bool = False
    dashboard_app: str | None = None
    install_cli: bool | None = None
    update_cli: bool | None = None
    onboarding: str | None = None
    mac_app: bool | None = None


# First tokens that select the setup wizard (rather than --manifest, --production, ...).
WIZARD_FLAGS = frozenset({
    "--non-interactive", "--accept-defaults", "--agent", "--model", "--effort",
    "--permission-mode", "--slack", "--no-slack", "--slack-app-id", "--slack-client-id",
    "--slack-workspace-name", "--slack-workspace-domain", "--claude-slack-app",
    "--dashboard-app", "--install-cli", "--no-install-cli", "--update-cli", "--no-update-cli",
    "--onboarding", "--mac-app", "--no-mac-app",
})

SETUP_FLAGS_HELP = (
    "       sidequestor [--workspace PATH] setup [--non-interactive] [--accept-defaults]\n"
    "           [--agent claude|codex|cursor] [--model MODEL] [--effort EFFORT] [--permission-mode MODE]\n"
    "           [--slack|--no-slack] [--slack-app-id ID --slack-client-id ID | --claude-slack-app]\n"
    "           [--slack-workspace-name NAME] [--slack-workspace-domain DOMAIN]\n"
    "           [--dashboard-app codex|claude|cursor|terminal] [--install-cli|--no-install-cli]\n"
    "           [--update-cli|--no-update-cli] [--onboarding slack|terminal|later]\n"
    "           [--mac-app|--no-mac-app]\n"
    "       Each flag answers one wizard prompt. --accept-defaults takes the default for any\n"
    "       prompt no flag answers. Slack OAuth and the agent CLI login stay in the browser."
)


def is_wizard_args(args: list[str]) -> bool:
    return not args or args[0].split("=", 1)[0] in WIZARD_FLAGS


def parse_setup_args(args: list[str]) -> tuple[bool, SetupAnswers]:
    """Parse wizard flags; return (interactive, answers)."""
    parser = argparse.ArgumentParser(prog="sidequestor setup", add_help=False)
    parser.add_argument("--non-interactive", action="store_true")
    parser.add_argument("--accept-defaults", action="store_true")
    parser.add_argument("--agent", choices=sorted(_BACKENDS))
    parser.add_argument("--model")
    parser.add_argument("--effort")
    parser.add_argument("--permission-mode")
    slack = parser.add_mutually_exclusive_group()
    slack.add_argument("--slack", dest="slack", action="store_const", const=True)
    slack.add_argument("--no-slack", dest="slack", action="store_const", const=False)
    parser.add_argument("--slack-app-id")
    parser.add_argument("--slack-client-id")
    parser.add_argument("--slack-workspace-name")
    parser.add_argument("--slack-workspace-domain")
    parser.add_argument("--claude-slack-app", action="store_true")
    parser.add_argument("--dashboard-app", choices=_OPEN_IN)
    install = parser.add_mutually_exclusive_group()
    install.add_argument("--install-cli", dest="install_cli", action="store_const", const=True)
    install.add_argument("--no-install-cli", dest="install_cli", action="store_const", const=False)
    update = parser.add_mutually_exclusive_group()
    update.add_argument("--update-cli", dest="update_cli", action="store_const", const=True)
    update.add_argument("--no-update-cli", dest="update_cli", action="store_const", const=False)
    parser.add_argument("--onboarding", choices=_ONBOARDING)
    mac_app = parser.add_mutually_exclusive_group()
    mac_app.add_argument("--mac-app", dest="mac_app", action="store_const", const=True)
    mac_app.add_argument("--no-mac-app", dest="mac_app", action="store_const", const=False)
    values = parser.parse_args(args)
    for name in ("model", "effort", "permission_mode"):
        value = getattr(values, name)
        # An empty model keeps Cursor's own default; everything else must be a plain token.
        if value is not None and not (value == "" and name == "model") and not _SETTING_VALUE.match(value):
            parser.error(f"--{name.replace('_', '-')} has unsupported characters")
    for name in ("slack_app_id", "slack_client_id", "slack_workspace_name", "slack_workspace_domain"):
        value = getattr(values, name)
        if value is not None and not _SLACK_VALUE.match(value):
            parser.error(f"--{name.replace('_', '-')} has unsupported characters")
    if values.claude_slack_app and (values.slack_app_id or values.slack_client_id):
        parser.error("--claude-slack-app cannot be combined with --slack-app-id or --slack-client-id")
    if values.claude_slack_app and values.slack is False:
        parser.error("--claude-slack-app cannot be combined with --no-slack")
    if values.non_interactive and values.onboarding in {"slack", "terminal"}:
        parser.error("--non-interactive does not start onboarding; run sq onboard afterwards")
    answers = SetupAnswers(**{key: value for key, value in vars(values).items()
                              if key != "non_interactive"})
    return not values.non_interactive, answers


def _ask(input_fn, text: str, flag: str | None):
    try:
        return input_fn(text)
    except EOFError:
        hint = f"Pass {flag}" if flag else "Pass the matching flag"
        raise SystemExit(f"\nsetup needs an answer but has no terminal input. {hint}, "
                         "or --accept-defaults (see sq setup --help).") from None


def _prompt(label: str, default: str, *, input_fn=input, flag: str | None = None) -> str:
    suffix = f" [{default}]" if default else ""
    answer = _ask(input_fn, f"  {bold(label)}{suffix}: ", flag).strip()
    return answer or default


def _yes_no(label: str, default: bool, *, input_fn=input, flag: str | None = None) -> bool:
    suffix = "Y/n" if default else "y/N"
    answer = _ask(input_fn, f"  {bold(label)} [{suffix}]: ", flag).strip().lower()
    if not answer:
        return default
    return answer in {"y", "yes"}


def _defaults_input(_prompt_text: str) -> str:
    return ""


def configured_agent(workspace: Workspace) -> str:
    """Return the selected backend without changing workspace state."""
    return _value(workspace.env_file.read_text().splitlines(), "SIDEQUESTOR_AGENT") or "codex"


def print_worker_instructions(agent: str) -> None:
    """Print optional interactive guidance without touching user-owned files."""
    filename = "AGENTS.md"
    print()
    print(f"Optional: give your interactive sessions the same context, via {filename}.")
    print(f"Paste this in yourself when you want it — {filename} is yours and Sidequestor never touches it:")
    print("---")
    print(_INTERACTIVE_INSTRUCTIONS)
    print("---")


_SLACK_KEYS = ("SLACK_APP_ID", "SLACK_CLIENT_ID", "SLACK_WORKSPACE_NAME", "SLACK_WORKSPACE_DOMAIN")
_SLACK_FLAGS = {
    "SLACK_APP_ID": "--slack-app-id",
    "SLACK_CLIENT_ID": "--slack-client-id",
    "SLACK_WORKSPACE_NAME": "--slack-workspace-name",
    "SLACK_WORKSPACE_DOMAIN": "--slack-workspace-domain",
}


def provision_env(workspace: Workspace, *, input_fn=input, interactive: bool = True,
                  answers: SetupAnswers | None = None) -> tuple[dict[str, str], bool]:
    """Copy the template once and fill only empty/placeholder values.

    Flag answers in ``answers`` take the place of prompts. Worker and dashboard flags
    replace a saved value (the person asked for it explicitly); Slack app flags never
    replace a different saved app, because its token belongs to that app.
    """
    answers = answers or SetupAnswers()
    if answers.accept_defaults:
        input_fn = _defaults_input
    example = workspace.root / ".env.example"
    env_file = workspace.env_file
    if not example.exists():
        sync_resources(workspace)
    created_env = not env_file.exists()
    if created_env:
        env_file.write_text(example.read_text())
        env_file.chmod(0o600)
    lines = env_file.read_text().splitlines(keepends=True)
    if created_env:
        lines = [line for line in lines if not line.startswith("SIDEQUESTOR_OPEN_IN=")]

    existing = {key: _value(lines, key) for key in (
        "SIDEQUESTOR_CHECKER_CONNECTORS", "SIDEQUESTOR_SLACK_CHECKERS_ENABLED", "SIDEQUESTOR_AGENT",
        "SIDEQUESTOR_CLAUDE_MODEL", "SIDEQUESTOR_CODEX_MODEL", "SIDEQUESTOR_CURSOR_MODEL",
        "SIDEQUESTOR_CLAUDE_EFFORT", "SIDEQUESTOR_CODEX_EFFORT",
        "SIDEQUESTOR_CLAUDE_PERMISSION_MODE", "SIDEQUESTOR_CODEX_PERMISSION_MODE",
        "SIDEQUESTOR_CURSOR_PERMISSION_MODE", "SIDEQUESTOR_OPEN_IN", *_SLACK_KEYS,
    )}
    values: dict[str, str] = {}
    replace: set[str] = set()

    def chosen(key: str, value: str) -> None:
        current = existing.get(key)
        values[key] = value
        if current not in _PLACEHOLDERS and current != value:
            replace.add(key)
            note(f"{key}: {current or '(empty)'} -> {value or '(empty)'} (from setup flag)")

    connectors = existing["SIDEQUESTOR_CHECKER_CONNECTORS"] or "slack,email,github,jira"
    slack_selected = "slack" in {value.strip() for value in connectors.split(",")}
    slack_enabled = existing["SIDEQUESTOR_SLACK_CHECKERS_ENABLED"]
    if answers.slack is not None:
        if answers.slack and not slack_selected:
            raise SystemExit("--slack needs slack in SIDEQUESTOR_CHECKER_CONNECTORS")
        enabled = answers.slack
        chosen("SIDEQUESTOR_SLACK_CHECKERS_ENABLED", "1" if enabled else "0")
    elif slack_enabled in _PLACEHOLDERS:
        enabled = False
        if slack_selected:
            enabled = _yes_no(
                "Do you want costless local Slack checking", True, input_fn=input_fn,
                flag="--slack or --no-slack",
            ) if interactive else False
            values["SIDEQUESTOR_SLACK_CHECKERS_ENABLED"] = "1" if enabled else "0"
    else:
        enabled = slack_selected and slack_enabled == "1"
        if interactive:
            note(f"Slack checking: {'enabled' if enabled else 'disabled'} (saved setting)")

    agent = existing["SIDEQUESTOR_AGENT"]
    if answers.agent:
        agent = answers.agent
        chosen("SIDEQUESTOR_AGENT", agent)
        if interactive:
            note(f"Worker: {agent} (setup flag)")
    elif agent in _PLACEHOLDERS:
        agent = _prompt("Worker backend (claude, codex, or cursor)", "codex", input_fn=input_fn,
                        flag="--agent") if interactive else "codex"
        if agent not in _BACKENDS:
            raise SystemExit("worker backend must be claude, codex, or cursor")
        values["SIDEQUESTOR_AGENT"] = agent
    else:
        if interactive:
            note(f"Worker: {agent} (saved setting)")
    if agent not in _BACKENDS:
        raise SystemExit("worker backend must be claude, codex, or cursor")

    model_key = f"SIDEQUESTOR_{agent.upper()}_MODEL"
    model_default = _MODEL_DEFAULTS[agent]
    model = existing.get(model_key)
    if answers.model is not None:
        if not answers.model and agent != "cursor":
            raise SystemExit("--model cannot be empty for the claude or codex worker")
        chosen(model_key, answers.model)
    elif model in _PLACEHOLDERS:
        prompt = "Worker model (blank uses Cursor's default)" if agent == "cursor" else "Worker model"
        model = _prompt(prompt, model_default, input_fn=input_fn,
                        flag="--model") if interactive else model_default
        if model:
            values[model_key] = model

    # Cursor has no reasoning-effort flag exposed by Sidequestor.
    if agent != "cursor":
        effort_key = f"SIDEQUESTOR_{agent.upper()}_EFFORT"
        effort = existing.get(effort_key)
        if answers.effort is not None:
            chosen(effort_key, answers.effort)
        elif effort in _PLACEHOLDERS:
            effort = _prompt("Reasoning effort", "high", input_fn=input_fn,
                             flag="--effort") if interactive else "high"
            values[effort_key] = effort
    elif answers.effort is not None:
        note("--effort is ignored for the cursor worker.")

    permission_key = f"SIDEQUESTOR_{agent.upper()}_PERMISSION_MODE"
    permission = existing.get(permission_key)
    if answers.permission_mode is not None:
        chosen(permission_key, answers.permission_mode)
    elif permission in _PLACEHOLDERS:
        # Kept as the default because restricted modes block helper scripts headless
        # workers must run. Cursor's bypass mode also disables its sandbox.
        note("Worker permission default is bypassPermissions: workers may run shell, file and "
              "network actions without approval while reading untrusted Slack, email "
              "and GitHub text. Cursor bypass mode also disables its sandbox. Use it only in a "
              "workspace where that behavior is acceptable.")
        permission = _prompt("Worker permission mode", "bypassPermissions", input_fn=input_fn,
                             flag="--permission-mode") if interactive else "bypassPermissions"
        values[permission_key] = permission

    # Slack app identifiers from flags fill missing values and must agree with saved ones.
    supplied = {
        "SLACK_APP_ID": answers.slack_app_id,
        "SLACK_CLIENT_ID": answers.slack_client_id,
        "SLACK_WORKSPACE_NAME": answers.slack_workspace_name,
        "SLACK_WORKSPACE_DOMAIN": answers.slack_workspace_domain,
    }
    if answers.claude_slack_app:
        if agent != "claude":
            raise SystemExit("--claude-slack-app requires the claude worker (--agent claude)")
        config = json.loads((RUNTIME_ROOT / "yaas-triage/setup/yaas-app-config.json").read_text())
        supplied["SLACK_APP_ID"] = config["claude_app"]["app_id"]
        supplied["SLACK_CLIENT_ID"] = config["claude_app"]["client_id"]
    for key, value in supplied.items():
        if value is None:
            continue
        current = existing[key]
        if current not in _PLACEHOLDERS and current != value:
            raise SystemExit(f"{key} is already set to a different value in {env_file}. Setup never "
                             "replaces a saved Slack app; edit .env yourself to switch apps.")
        if current in _PLACEHOLDERS:
            values[key] = value

    def slack_missing(key: str) -> bool:
        return existing[key] in _PLACEHOLDERS and key not in values

    if interactive:
        section("2. Slack connection")
    if enabled:
        if interactive:
            note("Slack setup saves your answers automatically; no configuration-file editing is needed.")
            subsection("Recommended: a workspace-owned Sidequestor app")
            note("Use a custom Sidequestor app for the full supported feature set, including "
                 "profile/status operations and DND lookup. Your workspace controls its "
                 "permissions and approval.", indent=4)
            if any(slack_missing(key) for key in ("SLACK_APP_ID", "SLACK_CLIENT_ID")):
                print()
                note("1. Open https://api.slack.com/apps and choose Create New App, "
                     "then From an app manifest.", indent=4)
                note("2. Get the manifest in another terminal:", indent=4)
                command(workspace_command(workspace, "setup", "--manifest"), indent=6)
                note("3. Install the app, then copy App ID and Client ID from Basic Information.", indent=4)
            if agent == "claude":
                subsection("Alternative: Claude's app for core functionality")
                note("Claude's existing app is sufficient for basic checks, messages, replies "
                     "and reactions. It does not provide profile/status operations or DND lookup.", indent=4)
                note("The Claude app must be installed and approved in your workspace. "
                     "Its permissions are controlled by the provider and may change.", indent=4)
                if all(slack_missing(key) for key in ("SLACK_APP_ID", "SLACK_CLIENT_ID")):
                    note("To use it, press Enter at BOTH identifier prompts below "
                         "(or pass --claude-slack-app). Otherwise, enter both identifiers "
                         "for your custom Sidequestor app.", indent=4)
            print()
        # Both answers must be explicitly left blank to choose Claude's app.
        if agent == "claude" and interactive and all(slack_missing(key)
                                                      for key in ("SLACK_APP_ID", "SLACK_CLIENT_ID")):
            if answers.accept_defaults:
                raise SystemExit("--accept-defaults does not pick a Slack app. Pass --slack-app-id and "
                                 "--slack-client-id, --claude-slack-app, or --no-slack.")
            config = json.loads((RUNTIME_ROOT / "yaas-triage/setup/yaas-app-config.json").read_text())
            claude_app = config["claude_app"]
            app_id = _prompt(f"Slack App ID (Enter for Claude: {claude_app['app_id']})", "",
                             input_fn=input_fn, flag="--slack-app-id or --claude-slack-app")
            client_id = _prompt(f"Slack Client ID (Enter for Claude: {claude_app['client_id']})", "",
                                input_fn=input_fn, flag="--slack-client-id or --claude-slack-app")
            if not app_id and not client_id:
                app_id, client_id = claude_app["app_id"], claude_app["client_id"]
                note("Using Claude's Slack app. Each user authorizes separately; "
                      "workspace approval may be required.")
            elif not app_id or not client_id:
                missing = "SLACK_APP_ID" if not app_id else "SLACK_CLIENT_ID"
                raise SystemExit(f"{missing} is required for a custom Slack app; "
                                 "leave both identifiers blank to use Claude's app")
            values.update(SLACK_APP_ID=app_id, SLACK_CLIENT_ID=client_id)
        for key in _SLACK_KEYS:
            if not slack_missing(key):
                continue
            if not interactive:
                raise SystemExit(f"{key} is required when Slack checking is enabled "
                                 f"(pass {_SLACK_FLAGS[key]})")
            labels = {
                "SLACK_APP_ID": "Slack App ID",
                "SLACK_CLIENT_ID": "Slack Client ID",
                "SLACK_WORKSPACE_NAME": "Slack workspace name (for example, Circle)",
                "SLACK_WORKSPACE_DOMAIN": "Slack workspace domain (the name before .slack.com, for example, circle)",
            }
            value = _prompt(labels[key], "", input_fn=input_fn, flag=_SLACK_FLAGS[key])
            if not value:
                raise SystemExit(f"{key} is required when Slack checking is enabled "
                                 f"(pass {_SLACK_FLAGS[key]})")
            values[key] = value

    # Dashboard desktop links are independent of the headless worker backend.
    open_in = existing["SIDEQUESTOR_OPEN_IN"]
    if answers.dashboard_app:
        chosen("SIDEQUESTOR_OPEN_IN", answers.dashboard_app)
    elif interactive and open_in in _PLACEHOLDERS:
        note("Choose the app opened by dashboard links; this does not change the worker.")
        open_in = _prompt("Dashboard app (codex, claude, cursor, or terminal)", agent,
                          input_fn=input_fn, flag="--dashboard-app").lower()
        if open_in not in _OPEN_IN:
            raise SystemExit("dashboard app must be codex, claude, cursor, or terminal")
        values["SIDEQUESTOR_OPEN_IN"] = open_in
    elif interactive:
        note(f"Dashboard app: {open_in} (saved setting)")

    updated = _set_missing(lines, values, replace)
    changed = updated != lines
    if changed:
        env_file.write_text("".join(updated))
        env_file.chmod(0o600)
    return values, changed


def check_worker_clis(workspace: Workspace, executable: Path, *, agent: str, input_fn=input,
                      interactive: bool = True, install_cli: bool | None = None) -> bool:
    """Report Codex and Claude CLIs, plus Cursor when selected.

    ``install_cli`` answers the install prompt: True installs only the selected worker's
    missing CLI, False installs nothing, None asks (interactive only).
    """
    def wants_install(name: str, package: str) -> bool:
        if install_cli is not None:
            return install_cli and name == agent
        return interactive and _yes_no(f"Install {name} CLI with npm ({package})", False,
                                       input_fn=input_fn, flag="--install-cli or --no-install-cli")

    selected_available = True
    job_path = resolve_job_path(workspace, executable)
    names = (*_CLI_PACKAGES, *(("cursor",) if agent == "cursor" else ()))
    for name in names:
        package = _CLI_PACKAGES.get(name)
        label = "Cursor" if name == "cursor" else name
        binary = find_agent(name, job_path.value)
        if binary:
            note(f"{label} CLI: installed ({binary})")
            continue
        note(f"{label} CLI: missing from the background-job PATH")
        install_succeeded = False
        if package and agent != "cursor" and wants_install(name, package):
            npm = shutil.which("npm", path=job_path.value) or shutil.which("npm")
            if not npm:
                print(f"npm is unavailable. Install Node.js and run: npm install -g {package}")
            else:
                try:
                    result = subprocess.run([npm, "install", "-g", package], cwd=workspace.root,
                                            check=False)
                except OSError as exc:
                    print(f"{name} CLI installation failed: {exc}")
                else:
                    if result.returncode:
                        print(f"{name} CLI installation failed (exit {result.returncode}).")
                    else:
                        install_succeeded = True
                        job_path = resolve_job_path(workspace, executable)
                        binary = find_agent(name, job_path.value)
                        if binary:
                            print(f"{name} CLI: installed ({binary})")
                        else:
                            try:
                                prefix = subprocess.run([npm, "prefix", "-g"], cwd=workspace.root,
                                                        capture_output=True, text=True, check=False)
                            except OSError:
                                pass
                            else:
                                if prefix.returncode == 0 and prefix.stdout.strip():
                                    print(f"npm installed {name}, but {prefix.stdout.strip()}/bin is not on"
                                          " the background-job PATH.")
        if not binary:
            if package and not install_succeeded:
                print(f"To install {name} later: npm install -g {package}")
            if name == agent:
                selected_available = False
                print(f"Selected worker CLI ({name}) is required before setup can start jobs."
                      " Set SIDEQUESTOR_PATH in .env if it is installed outside the job PATH.")
    return selected_available


def offer_onboarding(workspace: Workspace, *, slack_ready: bool, input_fn=input,
                     start=run_onboard, choice: str | None = None) -> int:
    """Offer guided onboarding once setup is live; never start it without an answer.

    ``choice`` is the --onboarding flag's answer and replaces the prompt.
    """
    existing = find_onboarding_quest(workspace, include_closed=True)
    if existing is not None:
        print(f"Onboarding already exists ({existing.name}). Use `sq onboard` to check or resume it.")
        return 0
    default = "slack" if slack_ready else "terminal"
    if choice is None:
        print()
        print("Guided onboarding reviews your setup, drafts your AGENTS.md and skills, and proposes "
              "quests, asking before each change. It can set up a private Slack channel so you "
              "can talk to Sidequestor without using the terminal.")
    while True:
        if choice is not None:
            answer = choice
            if answer == "slack" and not slack_ready:
                print("Slack checkers are disabled, so onboarding cannot start in Slack. "
                      "Start it later with `sq onboard --terminal`.")
                return 1
        else:
            answer = _prompt("Start guided onboarding in [slack], [terminal], or [later]",
                             default, input_fn=input_fn, flag="--onboarding").lower()
        if answer == "slack" and not slack_ready:
            print(f"Slack checkers are disabled. Choose terminal or later; enable Slack with {workspace_command(workspace, 'setup')} first.")
            continue
        if answer in {"slack", "terminal", "later"}:
            break
        print("Please answer slack, terminal, or later.")
    if answer == "later":
        print("Start it any time with `sq onboard --slack` or `sq onboard --terminal`.")
        return 0
    try:
        return start(workspace, answer)
    except QuestTerminalError as exc:
        print(f"Onboarding could not start: {exc}")
        return 1


def offer_dashboard_app(workspace: Workspace, *, input_fn=input, choice: bool | None = None) -> bool:
    """Offer the Mac dashboard app. Never fails setup; returns True if installed.

    ``choice`` is the --mac-app/--no-mac-app answer and replaces the prompt.
    """
    if choice is False:
        note(f"Skipped the Mac dashboard app. Run {workspace_command(workspace, 'dashboard', 'app')} any time to add it.")
        return False
    try:
        from . import dashboard_app
        if dashboard_app.preflight() is not None:
            return False
        name = dashboard_app.app_name(workspace)
    except Exception:  # The offer is optional; nothing here may stop setup.
        return False
    install = choice if choice is not None else _yes_no(
        f"Install the dashboard as a Mac app ({name})?", True, input_fn=input_fn,
        flag="--mac-app or --no-mac-app")
    if not install:
        note(f"Skipped. Run {workspace_command(workspace, 'dashboard', 'app')} any time to add it.")
        return False
    try:
        path = dashboard_app.install_dashboard_app(workspace)
    except Exception as exc:  # DashboardAppError, or anything unexpected.
        note(f"Could not install the dashboard app: {exc}")
        note(f"Setup continues. Retry with {workspace_command(workspace, 'dashboard', 'app')}.")
        return False
    note(f"Dashboard app: {path}")
    return True


def run_setup(workspace: Workspace, executable: Path, *, input_fn=input, interactive: bool = True,
              start_onboarding=run_onboard, answers: SetupAnswers | None = None) -> int:
    answers = answers or SetupAnswers()
    sync_resources(workspace)
    if interactive:
        section("1. Workspace settings")
    provision_env(workspace, input_fn=input_fn, interactive=interactive, answers=answers)
    if answers.accept_defaults:
        input_fn = _defaults_input
    env_lines = workspace.env_file.read_text().splitlines()
    agent = _value(env_lines, "SIDEQUESTOR_AGENT") or "codex"
    connectors = _value(env_lines, "SIDEQUESTOR_CHECKER_CONNECTORS") or "slack,email,github,jira"
    enabled = (
        "slack" in {value.strip() for value in connectors.split(",")}
        and _value(env_lines, "SIDEQUESTOR_SLACK_CHECKERS_ENABLED") == "1"
    )
    if interactive and enabled:
        note("Setup will open a fresh Slack authorization flow for the selected app, "
             "even if an existing token still works.")
        note("Review the permissions in your browser. Existing credentials are replaced "
             "only after a successful authorization.")
        script = RUNTIME_ROOT / "yaas-triage" / "setup" / "setup.sh"
        oauth_args = ["--oauth-only", *(["--no-pause"] if answers.accept_defaults else [])]
        result = subprocess.run(["bash", str(script), "--workspace", str(workspace.root), *oauth_args],
                                cwd=workspace.root)
        if result.returncode:
            return result.returncode
    elif interactive:
        note("Slack checking is disabled; skipping Slack authorization.")
    if interactive:
        section("3. Worker CLI and account")
    install_cli = answers.install_cli
    if install_cli is None and answers.accept_defaults:
        install_cli = False
    if not check_worker_clis(workspace, executable, agent=agent, input_fn=input_fn,
                             interactive=interactive, install_cli=install_cli):
        return 1
    update_cli = answers.update_cli
    if update_cli is None and answers.accept_defaults:
        update_cli = False
    if not setup_worker(workspace, executable, interactive=interactive, input_fn=input_fn,
                        update_cli=update_cli):
        print(f"Setup is incomplete. Rerun {workspace_command(workspace, 'setup')} to continue; existing jobs and settings were preserved.")
        return 1
    if interactive:
        section("4. Start Sidequestor")
    set_default_workspace(workspace)
    try:
        manifest = install_production(workspace, executable, replace_runtime=True)
    except LaunchdLifecycleError as exc:
        print(str(exc))
        print(f"Setup is incomplete. Rerun {workspace_command(workspace, 'setup')} after resolving it; settings were saved.")
        return 1
    note(f"Sidequestor is running. Instance: {workspace.instance_id}")
    for name, job in manifest["jobs"].items():
        note(f"{name}: {job['label']}")
    url = wait_for_dashboard_url(workspace)
    note(f"Dashboard: {url}" if url else "Dashboard is still starting. Run sq dashboard url to check.")
    mac_app = answers.mac_app
    if mac_app is None and (answers.accept_defaults or not interactive):
        mac_app = False  # An optional install only happens when asked for.
    if url and (interactive or mac_app):
        offer_dashboard_app(workspace, input_fn=input_fn, choice=mac_app)
    if interactive:
        section("5. Optional onboarding")
        print_worker_instructions(agent)
        # Last, because the terminal choice replaces this process with the agent.
        choice = answers.onboarding
        if choice is None and answers.accept_defaults:
            choice = "later"  # Never hand the terminal to an agent without an explicit answer.
        return offer_onboarding(workspace, slack_ready=enabled, input_fn=input_fn,
                                start=start_onboarding, choice=choice)
    return 0
