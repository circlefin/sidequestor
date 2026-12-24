"""Install the dashboard as a small macOS app that opens it in a Chrome app window.

The app is an AppleScript applet. On every launch it reads the workspace's current
dashboard URL, so a port change does not break it, and opens that URL with Chrome's
``--app`` flag: its own window, without tabs or an address bar. The app icon comes
from the workspace theme logo (``theme/branding.json``) or the packaged Sidequestor
mark. Everything here is best effort: a failure returns a message and never stops
setup.
"""

from __future__ import annotations

import hashlib
import importlib.util
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from .dashboard import read_dashboard_port
from .native import RUNTIME_ROOT
from .workspace import Workspace, file_lock

CHROME_APP = "Google Chrome"
DEFAULT_LOGO = RUNTIME_ROOT / "yaas-triage" / "assets" / "sidequestor-mark.png"
ICON_SIZES = (16, 32, 128, 256, 512)
# sed program the launcher runs on dashboard-url.txt: print the port only when the
# whole line is a plain loopback URL, so a value like http://127.0.0.1:1@host/ is ignored.
PORT_SED = r"s#^http://(127\.0\.0\.1|localhost):([0-9]{1,5})/?$#\2#p"
LSREGISTER = ("/System/Library/Frameworks/CoreServices.framework/Frameworks/"
              "LaunchServices.framework/Support/lsregister")
_TOOLS = ("osacompile", "sips", "iconutil", "plutil", "codesign")


class DashboardAppError(RuntimeError):
    """The app could not be installed; the message says why, in plain words."""


def _run(command: list[str], **kwargs) -> subprocess.CompletedProcess:
    return subprocess.run(command, check=False, capture_output=True, text=True, **kwargs)


def applications_dir() -> Path:
    configured = os.environ.get("SIDEQUESTOR_APPLICATIONS_DIR")
    return Path(configured).expanduser() if configured else Path.home() / "Applications"


MARKER = "sidequestor-instance"
# Fingerprint of the logo the icon was built from; the heartbeat compares it to the
# current theme logo and rebuilds the app when they differ.
ICON_SOURCE = "sidequestor-icon-source"


def _label(workspace: Workspace) -> str:
    return re.sub(r"[^\w .()-]", "", workspace.display_name or "").strip()


def _candidate_names(workspace: Workspace) -> list[str]:
    label = _label(workspace)
    ident = re.sub(r"[^\w]", "", workspace.instance_id) or "instance"
    base = f"Sidequestor ({label})" if label else "Sidequestor"
    prefix = f"{label} " if label else ""
    return [base, f"Sidequestor ({prefix}{ident[:12]})", f"Sidequestor ({prefix}{ident})"]


def _owner(app: Path) -> str | None:
    """Return the instance ID recorded inside an app this module built, else None."""
    try:
        return (app / "Contents" / "Resources" / MARKER).read_text().strip() or None
    except OSError:
        return None


def app_path(workspace: Workspace) -> Path:
    """This workspace's app: the friendly name unless another app already holds it.

    Workspaces can share a display name, so the instance ID breaks the tie and the
    marker inside each app decides which one belongs to whom.
    """
    paths = [applications_dir() / f"{name}.app" for name in _candidate_names(workspace)]
    for path in paths:
        if _owner(path) == workspace.instance_id:
            return path
    for path in paths:
        if not path.exists() and not path.is_symlink():
            return path
    return paths[-1]


def app_name(workspace: Workspace) -> str:
    return app_path(workspace).stem


def _load_theme_module():
    path = RUNTIME_ROOT / "yaas-triage" / "dashboard_theme.py"
    spec = importlib.util.spec_from_file_location("sidequestor_dashboard_theme", path)
    if spec is None or spec.loader is None:
        return None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def theme_logo(workspace: Workspace) -> tuple[bytes, str] | None:
    """Return (image bytes, suffix) for the workspace theme logo, if one is set.

    Reuses the dashboard's own theme reader so the same path and symlink rules apply.
    """
    try:
        theme = _load_theme_module()
        if theme is None:
            return None
        url = theme.read_branding(workspace.root).get("logo")
        if not url:
            return None
        status, _content_type, body = theme.read_theme(workspace.root, url)
    except Exception:  # A broken theme must never break setup.
        return None
    if status != 200 or not body:
        return None
    return body, Path(url).suffix.lower()


def _logo_source(workspace: Workspace) -> tuple[bytes, str, bool]:
    """Return (bytes, suffix, is_theme) for the logo the icon should use now."""
    logo = theme_logo(workspace)
    if logo is not None:
        return logo[0], logo[1], True
    return DEFAULT_LOGO.read_bytes(), ".png", False


def _fingerprint(body: bytes, is_theme: bool) -> str:
    return ("theme:" if is_theme else "default:") + hashlib.sha256(body).hexdigest()


def logo_fingerprint(workspace: Workspace) -> str:
    body, _suffix, is_theme = _logo_source(workspace)
    return _fingerprint(body, is_theme)


def _default_fingerprint() -> str:
    return _fingerprint(DEFAULT_LOGO.read_bytes(), False)


def _recorded_fingerprints(app: Path) -> tuple[str, str] | None:
    """Return (requested, built): the logo asked for, and the one the icon came from.

    They differ only when a theme logo could not be converted and the mark was used.
    """
    try:
        lines = (app / "Contents" / "Resources" / ICON_SOURCE).read_text().split()
    except OSError:
        return None
    return (lines[0], lines[1]) if len(lines) == 2 else None


def _icon_is_current(app: Path, workspace: Workspace) -> bool:
    recorded = _recorded_fingerprints(app)
    if recorded is None or recorded[0] != logo_fingerprint(workspace):
        return False
    # Same request. If it fell back to the packaged mark, a newer mark still counts.
    return not recorded[1].startswith("default:") or recorded[1] == _default_fingerprint()


def installed_app(workspace: Workspace) -> Path | None:
    """This workspace's app, only if one exists that this workspace made."""
    for name in _candidate_names(workspace):
        path = applications_dir() / f"{name}.app"
        if _owner(path) == workspace.instance_id and not path.is_symlink():
            return path
    return None


def refresh_dashboard_app(workspace: Workspace) -> Path | None:
    """Rebuild this workspace's app when the theme logo changed; return it if rebuilt.

    Called quietly from the heartbeat. Never creates an app that was not installed,
    and does nothing while the dashboard is down (the next heartbeat retries).
    """
    if installed_app(workspace) is None:  # Cheap common case, no lock.
        return None
    try:
        with _apps_lock():
            # Decide again under the lock: an uninstall or install may have just run.
            app = installed_app(workspace)
            if app is None or _icon_is_current(app, workspace):
                return None
            port = read_dashboard_port(workspace)
            if port is None or preflight() is not None:
                return None
            return _install(workspace, port)
    except OSError as exc:
        raise DashboardAppError(f"Could not write the app: {exc}") from exc


def _applescript(workspace: Workspace, fallback_port: int) -> str:
    url_file = str(workspace.state / "dashboard-url.txt")

    def literal(value: str) -> str:
        return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'

    # At launch, take only the port from the saved URL, and only when the whole URL is
    # a plain loopback address; the window always opens http://127.0.0.1:<port>/.
    return f"""set urlFile to {literal(url_file)}
set dashboardPort to {literal(str(fallback_port))}
try
\tset savedPort to do shell script "/usr/bin/sed -nE " & quoted form of {literal(PORT_SED)} & " " & quoted form of urlFile
\tif savedPort is not "" then
\t\tset portNumber to savedPort as integer
\t\tif portNumber > 0 and portNumber < 65536 then set dashboardPort to savedPort
\tend if
end try
set dashboardURL to "http://127.0.0.1:" & dashboardPort & "/"
do shell script "/usr/bin/open -na " & quoted form of {literal(CHROME_APP)} & " --args --app=" & quoted form of dashboardURL
"""


def _check(result: subprocess.CompletedProcess, step: str) -> None:
    if result.returncode:
        detail = (result.stderr or result.stdout or "").strip().splitlines()
        raise DashboardAppError(f"{step} failed" + (f": {detail[-1]}" if detail else ""))


def _image_size(path: Path) -> tuple[int, int]:
    result = _run(["sips", "-g", "pixelWidth", "-g", "pixelHeight", str(path)])
    _check(result, "Reading the logo size")
    width = re.search(r"pixelWidth:\s*(\d+)", result.stdout)
    height = re.search(r"pixelHeight:\s*(\d+)", result.stdout)
    if not width or not height:
        raise DashboardAppError("Reading the logo size failed")
    return int(width.group(1)), int(height.group(1))


def build_icns(source: Path, output: Path, work: Path) -> None:
    """Turn any image sips can read into a macOS .icns, padding it to a square first."""
    square = work / "square.png"
    _check(_run(["sips", "-s", "format", "png", str(source), "--out", str(square)]),
           "Converting the logo to PNG")
    width, height = _image_size(square)
    if width != height:
        side = max(width, height)
        _check(_run(["sips", "--padToHeightWidth", str(side), str(side), str(square)]),
               "Padding the logo to a square")
    iconset = work / "icon.iconset"
    iconset.mkdir()
    for size in ICON_SIZES:
        for scale, suffix in ((1, ""), (2, "@2x")):
            pixels = size * scale
            target = iconset / f"icon_{size}x{size}{suffix}.png"
            _check(_run(["sips", "-z", str(pixels), str(pixels), str(square), "--out", str(target)]),
                   "Resizing the logo")
    _check(_run(["iconutil", "-c", "icns", str(iconset), "-o", str(output)]), "Building the app icon")


def _apply_icon(app: Path, icns: Path) -> None:
    resources = app / "Contents" / "Resources"
    shutil.copyfile(icns, resources / "applet.icns")
    # Newer osacompile output also carries the default icon in Assets.car, named by
    # CFBundleIconName, which Finder prefers over applet.icns. Drop both.
    (resources / "Assets.car").unlink(missing_ok=True)
    _run(["plutil", "-remove", "CFBundleIconName", str(app / "Contents" / "Info.plist")])


def preflight() -> str | None:
    """Return why the app cannot be installed on this machine, or None if it can."""
    if sys.platform != "darwin":
        return "The dashboard app is only available on macOS."
    missing = [tool for tool in _TOOLS if shutil.which(tool) is None]
    if missing:
        return "Missing macOS tools: " + ", ".join(missing) + "."
    if _run(["open", "-Ra", CHROME_APP]).returncode:
        return "Google Chrome is not installed."
    return None


def install_dashboard_app(workspace: Workspace) -> Path:
    """Build or rebuild the dashboard app; return its path or raise DashboardAppError."""
    reason = preflight()
    if reason:
        raise DashboardAppError(reason)
    port = read_dashboard_port(workspace)
    if port is None:
        raise DashboardAppError("The dashboard is not running yet. Run sq start, then try again.")
    try:
        with _apps_lock():
            return _install(workspace, port)
    except OSError as exc:
        raise DashboardAppError(f"Could not write the app: {exc}") from exc


def _apps_lock():
    """One install or uninstall at a time, so path choice and the swap stay consistent."""
    return file_lock(Path(tempfile.gettempdir()) / f"sidequestor-dashboard-app-{os.getuid()}.lock")


def _install(workspace: Workspace, port: int) -> Path:
    target = app_path(workspace)
    owner = _owner(target)
    if (target.exists() or target.is_symlink()) and owner != workspace.instance_id:
        raise DashboardAppError(f"{target} already exists and was not made by this workspace. "
                                "Move or rename it, then try again.")
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="sq-dashboard-app-") as temp:
        work = Path(temp)
        script = work / "launcher.applescript"
        script.write_text(_applescript(workspace, port))
        staged = work / target.name
        _check(_run(["osacompile", "-o", str(staged), str(script)]), "Building the app")
        icns = work / "icon.icns"
        body, suffix, is_theme = _logo_source(workspace)
        requested = _fingerprint(body, is_theme)
        built = False
        if is_theme:
            source = work / f"theme-logo{suffix}"
            source.write_bytes(body)
            try:
                (work / "theme").mkdir()
                build_icns(source, icns, work / "theme")
                built = True
            except DashboardAppError:
                built = False  # Fall back to the packaged mark below.
        if not built:
            build_icns(DEFAULT_LOGO, icns, work)
        built_from = requested if built else _default_fingerprint()
        _apply_icon(staged, icns)
        resources = staged / "Contents" / "Resources"
        (resources / MARKER).write_text(workspace.instance_id + "\n")
        # Record what was asked for and what was used: a broken theme logo is then not
        # retried every heartbeat, but a newer packaged mark still gets picked up.
        (resources / ICON_SOURCE).write_text(f"{requested}\n{built_from}\n")
        # Editing Resources invalidates osacompile's ad-hoc signature; sign again.
        _check(_run(["codesign", "--force", "--deep", "--sign", "-", str(staged)]), "Signing the app")
        _replace(staged, target)
    _run(["touch", str(target)])
    # Ask Launch Services to re-read the bundle so Finder shows the new icon. Best effort:
    # a pinned Dock tile can still need an unpin and re-pin.
    if Path(LSREGISTER).exists():
        _run([LSREGISTER, "-f", str(target)])
    return target


def _replace(staged: Path, target: Path) -> None:
    """Swap the new app in; on failure put the previous one back, or keep it beside."""
    backup = target.with_name(f".{target.name}.previous-{os.getpid()}")
    had_previous = target.exists()
    if had_previous:
        shutil.move(str(target), str(backup))  # Same folder, so this is a rename.
    try:
        shutil.move(str(staged), str(target))
    except OSError as exc:
        if had_previous:
            try:
                if target.exists():
                    shutil.rmtree(target)
                os.rename(backup, target)
            except OSError:
                raise DashboardAppError(
                    f"Could not install the new app ({exc}); the previous app is kept at {backup}"
                ) from exc
        raise
    if had_previous:
        shutil.rmtree(backup, ignore_errors=True)


def uninstall_dashboard_app(workspace: Workspace) -> Path | None:
    """Remove this workspace's app; never touch an app another workspace or person made."""
    with _apps_lock():
        target = installed_app(workspace)
        if target is not None:
            shutil.rmtree(target)
        return target


def main(argv: list[str] | None = None) -> int:
    """``python -m sidequestor.dashboard_app --refresh WORKSPACE``, used by the heartbeat.

    Always exits 0: a refresh is cosmetic and must never look like an outage.
    """
    args = sys.argv[1:] if argv is None else argv
    if len(args) != 2 or args[0] != "--refresh":
        print("usage: python -m sidequestor.dashboard_app --refresh WORKSPACE", file=sys.stderr)
        return 2
    if sys.platform != "darwin":
        return 0
    try:
        from .workspace import load_workspace
        rebuilt = refresh_dashboard_app(load_workspace(args[1]))
    except Exception as exc:  # Cosmetic; report and move on.
        print(f"dashboard app refresh skipped: {exc}", file=sys.stderr)
        return 0
    if rebuilt is not None:
        print(f"dashboard app icon refreshed: {rebuilt}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
