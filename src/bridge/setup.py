"""Interactive setup for Bridge — one command to go from nothing to running.

`bridge setup` walks a new user through every choice that matters, generates
the config file and LaunchAgent plist with live-resolved paths, copies the
/handoff slash command, and optionally bootstraps the LaunchAgent.

`bridge setup --launchd-only` regenerates just the plist (useful after a
package update if the venv path changed).

`bridge setup --uninstall` tears down the LaunchAgent and offers to remove
~/.bridge/.
"""

from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import sys
import textwrap
import time
import urllib.error
import urllib.request
from pathlib import Path

HOME = Path.home()
BRIDGE_DIR = HOME / ".bridge"
CLAUDE_COMMANDS_DIR = HOME / ".claude" / "commands"
HANDOFF_SRC = "commands/handoff.md"
HANDOFF_DEST = CLAUDE_COMMANDS_DIR / "handoff.md"
LAUNCHD_LABEL = "dev.bridge.panel"
LAUNCHD_PLIST_NAME = f"{LAUNCHD_LABEL}.plist"

# The one-shot self-updater runs under its OWN label, deliberately NOT a child
# of the panel job: the panel restart (`kickstart -k dev.bridge.panel`) would
# otherwise kill the updater mid-install.
UPDATER_LABEL = "dev.bridge.updater"
UPDATER_PLIST_NAME = f"{UPDATER_LABEL}.plist"

# Bridge shipped under the author's personal reverse-DNS label before it was
# public. Renaming the constant alone would strand that agent: it stays loaded
# under the old label, races the new one for the port, and `--uninstall` reports
# "nothing to remove" while it keeps restarting. So both paths clear the old
# labels too. Absent labels boot out non-zero, which is ignored.
LEGACY_LAUNCHD_LABELS = ("com.mitsheth.bridge-panel",)
LAUNCHD_PLIST_PATH = BRIDGE_DIR / LAUNCHD_PLIST_NAME
LAUNCHD_AGENTS_DIR = HOME / "Library" / "LaunchAgents"
CONFIG_PATH = BRIDGE_DIR / "config.toml"
DEFAULT_PORT = 8787

def _xml_escape(s: str) -> str:
    """Escape special characters for XML text content."""
    return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;").replace("'", "&apos;")


def _toml_str(s: str) -> str:
    """Escape a string for a TOML basic string."""
    return s.replace("\\", "\\\\").replace('"', '\\"')

# Directories we scan for git repos during interactive setup.
COMMON_PROJECT_ROOTS = ["~/dev", "~/projects", "~/src", "~/code", "~/git"]


def _banner(text: str) -> None:
    print(f"\n  {text}")


def _ok(text: str) -> None:
    print(f"  ✓  {text}")


def _info(text: str) -> None:
    print(f"  ℹ  {text}")


def _warn(text: str) -> None:
    print(f"  ⚠  {text}")


def _ask(prompt: str, default: str | None = None) -> str:
    suffix = f" [{default}]" if default else ""
    try:
        answer = input(f"  ?  {prompt}{suffix}: ").strip()
    except (EOFError, KeyboardInterrupt):
        # Non-zero: `bridge setup < /dev/null` hits EOF on the first prompt and
        # configures nothing, so exiting 0 reports success for an install that
        # did not happen -- which any scripted or CI invocation then believes.
        print("\n  Setup cancelled.")
        sys.exit(1)
    if not answer and default is not None:
        return default
    return answer


def _ask_yn(prompt: str, default: bool = True) -> bool:
    yn = "Y/n" if default else "y/N"
    suffix = f" [{yn}]"
    try:
        answer = input(f"  ?  {prompt}{suffix}: ").strip().lower()
    except (EOFError, KeyboardInterrupt):
        # Non-zero: `bridge setup < /dev/null` hits EOF on the first prompt and
        # configures nothing, so exiting 0 reports success for an install that
        # did not happen -- which any scripted or CI invocation then believes.
        print("\n  Setup cancelled.")
        sys.exit(1)
    if not answer:
        return default
    return answer in ("y", "yes")


def _git_repos_in(dir_path: Path) -> list[Path]:
    """Direct children of `dir_path` that are git repos."""
    if not dir_path.is_dir():
        return []
    return sorted(
        p for p in dir_path.iterdir() if p.is_dir() and (p / ".git").exists()
    )


def _resolve_claude_path() -> str | None:
    """Find `claude` on the user's PATH. Returns the directory containing it."""
    claude = shutil.which("claude")
    if claude is None:
        return None
    return str(Path(claude).parent)


def _port_is_free(port: int, host: str = "127.0.0.1") -> bool:
    """True if nothing is listening on `host:port`."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        try:
            s.bind((host, port))
            return True
        except OSError:
            return False


def _find_free_port(start: int = DEFAULT_PORT, attempts: int = 20) -> int:
    """Find the first free port starting from `start`."""
    for port in range(start, start + attempts):
        if _port_is_free(port):
            return port
    return start  # fallback


def _configured_port() -> int | None:
    """The port a prior `bridge setup` recorded in config.toml, or None.

    Read straight from the file (not `config.load`) so a re-run can recover the
    user's chosen port before any other step runs, and so a malformed or
    portless config degrades to None rather than raising.
    """
    from bridge.config import config_path

    cfg_path = config_path()
    if not cfg_path.exists():
        return None
    try:
        import tomllib

        data = tomllib.loads(cfg_path.read_text(encoding="utf-8"))
    except Exception:
        return None
    port = data.get("port")
    return port if isinstance(port, int) else None


def _bridge_is_serving(port: int, host: str = "127.0.0.1", timeout: float = 0.5) -> bool:
    """True if the process holding `host:port` is a Bridge panel.

    A prior install's LaunchAgent keeps the panel running, so on a re-run the
    configured port reads as "in use" when it is simply our own instance. Probe
    Bridge's diagnostics endpoint to tell "my own panel" apart from "another app
    grabbed the port" — only the former should be kept idempotently.
    """
    # Verify-then-send via the shared funnel (`cli._verify_panel`): without
    # the probe this would send the bearer to any listener on the port --
    # squatter included -- and without the bearer the gated panel answers
    # 401 and this probe misreads our own panel as a foreign app. An
    # unverified listener is simply "not serving" here, the existing
    # fail-closed reading.
    from bridge import auth as auth_token_mod
    from bridge.cli import _verify_panel

    token = auth_token_mod.read_token()
    if not token:
        return False
    try:
        _verify_panel(f"http://{host}:{port}", token, timeout)
    except Exception:  # noqa: BLE001 - unverified is not-serving here
        return False
    headers = {"Authorization": f"Bearer {token}"}
    url = f"http://{host}:{port}/api/diagnostics"
    req = urllib.request.Request(url, headers=headers, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310
            if resp.status != 200:
                return False
            data = json.load(resp)
    except (urllib.error.URLError, OSError, ValueError, TimeoutError):
        return False
    # Keys unique to Bridge's diagnostics payload; a generic JSON responder on
    # the port will not carry both.
    return isinstance(data, dict) and "live_source" in data and "spool_depth" in data


# ── Step: discover project roots ────────────────────────────────────────────


def _step_discovery() -> list[str]:
    """Scan common directories for git repos, let the user pick which to use.

    Returns the list of directory paths the user confirmed.
    """
    _banner("Project directories")

    # Scan all common roots
    found: dict[str, list[Path]] = {}
    for raw in COMMON_PROJECT_ROOTS:
        d = Path(raw).expanduser()
        repos = _git_repos_in(d)
        if repos:
            found[str(d)] = repos

    if not found:
        _info("No git repos found under common directories (~/dev, ~/projects, etc.).")
        custom = _ask("Enter a directory to scan for projects", str(HOME))
        d = Path(custom).expanduser()
        repos = _git_repos_in(d)
        if repos:
            found[str(d)] = repos
        else:
            _warn(f"No git repos found in {d}. You can add paths later in {CONFIG_PATH}.")
            return []

    # Present findings
    print()
    for dir_path, repos in found.items():
        print(f"  {dir_path}/  ({len(repos)} repo{'s' if len(repos) != 1 else ''})")
        # Show up to 5 repo names
        for r in repos[:5]:
            print(f"    - {r.name}")
        if len(repos) > 5:
            print(f"    ... and {len(repos) - 5} more")

    print()
    confirmed = []
    for dir_path in found:
        if _ask_yn(f"Include {dir_path}/?", default=True):
            confirmed.append(dir_path)

    if not confirmed:
        _info("No directories selected. You can add paths later in the config file.")
        _info(f"  {CONFIG_PATH}")
        return []

    # Allow adding a custom path
    while True:
        custom = _ask("Add another directory, or press Enter to continue")
        if not custom:
            break
        d = Path(custom).expanduser()
        if not d.is_dir():
            _warn(f"{d} does not exist or is not a directory.")
            continue
        repos = _git_repos_in(d)
        if not repos:
            _warn(f"No git repos found directly in {d}.")
        confirmed.append(str(d))

    return confirmed


# ── Step: port ──────────────────────────────────────────────────────────────


def _step_port(configured_port: int | None = None) -> int:
    """Confirm the port. Prefer the port a prior run recorded; if that port is
    taken, offer alternatives.

    Re-running setup against our own running panel must be idempotent: the
    prior install's LaunchAgent keeps the panel up, so the configured port
    reads as "in use" when it is simply our own instance. Keep it in that case,
    and only offer to migrate when some *other* process holds the port —
    migrating silently would rewrite config.toml + the plist and break every
    hook and bookmark pinned to the original port.
    """
    _banner("Port")
    preferred = configured_port if configured_port is not None else DEFAULT_PORT

    if _port_is_free(preferred):
        _ok(f"Port {preferred} is available.")
        return preferred

    if _bridge_is_serving(preferred):
        _ok(f"Bridge is already running on port {preferred} — keeping it.")
        return preferred

    _warn(f"Port {preferred} is in use.")
    alt = _find_free_port(preferred + 1)
    answer = _ask(f"Use port {alt} instead?", str(alt))
    try:
        return int(answer)
    except ValueError:
        _warn(f"Invalid port number, using {alt}.")
        return alt


# ── Step: LaunchAgent ───────────────────────────────────────────────────────


def _launchd_path(claude_dir: str | None) -> str:
    """The PATH a Bridge launchd job needs, since launchd hands out a minimal one.

    The panel spawns `claude`; the one-shot updater invokes `uv`/`brew`/`bridge`
    by bare name -- both need the user's real bin dirs spelled out. Shared by the
    two plist generators so their PATH can never silently drift apart.
    `claude_dir` is prepended when known (only the panel needs it).
    """
    path_parts = []
    if claude_dir:
        path_parts.append(claude_dir)
    # Add common locations
    for d in [
        str(HOME / ".local" / "bin"),
        "/opt/homebrew/bin",
        "/usr/local/bin",
        "/usr/bin",
        "/bin",
        "/usr/sbin",
        "/sbin",
    ]:
        if Path(d).is_dir() and d not in path_parts:
            path_parts.append(d)
    return ":".join(path_parts)


def _generate_plist(python_path: str, port: int, claude_dir: str | None) -> str:
    """Generate the LaunchAgent plist XML with live-resolved paths.

    Args:
        python_path: Absolute path to the Python interpreter that runs bridge.
        port: The port the server will listen on.
        claude_dir: Directory containing the `claude` binary, or None.
    """
    # Build PATH: include claude's directory plus standard system dirs.
    path_str = _launchd_path(claude_dir)

    # Escape XML special chars in paths
    log_path = str(BRIDGE_DIR / "serve.log")
    esc = _xml_escape

    return textwrap.dedent(f"""\
    <?xml version="1.0" encoding="UTF-8"?>
    <!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
    <plist version="1.0">
    <dict>
        <key>Label</key>
        <string>{LAUNCHD_LABEL}</string>

        <key>ProgramArguments</key>
        <array>
            <string>{esc(python_path)}</string>
            <string>-m</string>
            <string>bridge</string>
            <string>serve</string>
        </array>

        <!-- `bridge serve` works from any directory when installed as a
             package; the home directory is a safe fallback. -->
        <key>WorkingDirectory</key>
        <string>{esc(str(HOME))}</string>

        <!-- launchd hands out a minimal PATH. Include the directories that
             contain `claude` so the panel can launch sessions. -->
        <key>EnvironmentVariables</key>
        <dict>
            <key>PATH</key>
            <string>{esc(path_str)}</string>
            <key>BRIDGE_PORT</key>
            <string>{port}</string>
        </dict>

        <!-- Start at login and keep it up. -->
        <key>RunAtLoad</key>
        <true/>

        <key>KeepAlive</key>
        <true/>

        <!-- If the port is taken, uvicorn exits; bound retries to 10s. -->
        <key>ThrottleInterval</key>
        <integer>10</integer>

        <key>StandardOutPath</key>
        <string>{esc(log_path)}</string>

        <key>StandardErrorPath</key>
        <string>{esc(log_path)}</string>
    </dict>
    </plist>""")


def generate_updater_plist(python_path: str, target_sha: str) -> str:
    """A ONE-SHOT LaunchAgent that runs `bridge update` for an exact SHA.

    Distinct label and no KeepAlive: it is deliberately NOT a child of the panel
    job, because `kickstart -k dev.bridge.panel` during the restart would kill
    the updater mid-flight if it were. RunAtLoad fires it once on bootstrap; it
    exits and stays exited."""
    esc = _xml_escape
    log_path = str(BRIDGE_DIR / "update.log")
    # launchd hands out a minimal PATH, so a detached updater invoking `uv`,
    # `brew`, and `bridge` by bare name would find none of them. Same PATH block
    # (and construction) as the panel plist, so the two cannot drift apart.
    path_str = _launchd_path(None)
    return textwrap.dedent(f"""\
    <?xml version="1.0" encoding="UTF-8"?>
    <!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
    <plist version="1.0">
    <dict>
        <key>Label</key>
        <string>{UPDATER_LABEL}</string>
        <key>ProgramArguments</key>
        <array>
            <string>{esc(python_path)}</string>
            <string>-m</string>
            <string>bridge</string>
            <string>update</string>
            <string>--sha</string>
            <string>{esc(target_sha)}</string>
            <string>--via-launchagent</string>
        </array>
        <key>EnvironmentVariables</key>
        <dict>
            <key>PATH</key>
            <string>{esc(path_str)}</string>
        </dict>
        <key>RunAtLoad</key>
        <true/>
        <key>StandardOutPath</key>
        <string>{esc(log_path)}</string>
        <key>StandardErrorPath</key>
        <string>{esc(log_path)}</string>
    </dict>
    </plist>""")


def bootstrap_updater(target_sha: str) -> bool:
    """Write and bootstrap the one-shot updater job."""
    dest = LAUNCHD_AGENTS_DIR / UPDATER_PLIST_NAME
    uid = os.getuid()
    try:
        LAUNCHD_AGENTS_DIR.mkdir(parents=True, exist_ok=True)
        dest.write_text(generate_updater_plist(sys.executable, target_sha),
                        encoding="utf-8")
    except OSError:
        return False
    # Best-effort bootout of a prior run, then bootstrap fresh.
    subprocess.run(["launchctl", "bootout", f"gui/{uid}/{UPDATER_LABEL}"],
                   check=False, capture_output=True, text=True)
    proc = subprocess.run(["launchctl", "bootstrap", f"gui/{uid}", str(dest)],
                          check=False, capture_output=True, text=True)
    return proc.returncode == 0


def _wait_until_unloaded(uid: int, timeout: float = 5.0) -> None:
    """Block until launchd no longer knows the label, or `timeout` elapses.

    `launchctl print` exits non-zero once the service is fully unloaded, which
    is the signal a following `bootstrap` needs. Returning after the timeout
    rather than raising keeps this best-effort: a stuck bootout should not stop
    us from attempting the bootstrap and surfacing its own error.
    """
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        probe = subprocess.run(
            ["launchctl", "print", f"gui/{uid}/{LAUNCHD_LABEL}"],
            check=False, capture_output=True, text=True,
        )
        if probe.returncode != 0:
            return
        time.sleep(0.1)


def _install_launchd(plist_path: str) -> bool:
    """Copy the plist to ~/Library/LaunchAgents and bootstrap it.

    Returns True on success.
    """
    dest = LAUNCHD_AGENTS_DIR / LAUNCHD_PLIST_NAME
    try:
        LAUNCHD_AGENTS_DIR.mkdir(parents=True, exist_ok=True)
        shutil.copy2(plist_path, dest)
    except OSError as exc:
        _warn(f"Could not copy plist to {dest}: {exc}")
        return False

    uid = os.getuid()
    # An agent from a previous label would otherwise stay loaded and hold the
    # port against the one we are about to bootstrap.
    _remove_legacy_agents()
    # Boot out any already-loaded instance first. `bootstrap` fails with EIO
    # ("Input/output error", error 5) against a label that is already loaded,
    # which is the normal state for `--launchd-only` (regenerating the plist of
    # an agent that is already running). Best-effort: on a fresh install nothing
    # is loaded and this returns non-zero, which is fine and ignored.
    subprocess.run(
        ["launchctl", "bootout", f"gui/{uid}/{LAUNCHD_LABEL}"],
        check=False, capture_output=True, text=True,
    )
    # `bootout` is asynchronous: it returns before the job has finished exiting,
    # and an immediate `bootstrap` races the still-dying service and hits the
    # same EIO. Wait until the label is actually gone before bootstrapping.
    _wait_until_unloaded(uid)
    # Bootstrap
    try:
        subprocess.run(
            ["launchctl", "bootstrap", f"gui/{uid}", str(dest)],
            check=True, capture_output=True, text=True,
        )
    except subprocess.CalledProcessError as exc:
        _warn(f"launchctl bootstrap failed: {exc.stderr.strip()}")
        _info(f"The plist was copied to {dest}.")
        _info(f"To start manually: launchctl bootstrap gui/$(id -u) {dest}")
        return False

    return True


def _remove_legacy_agents() -> bool:
    """Bootout and delete any agent installed under a previous label.

    Called from install as well as uninstall: installing the new label while the
    old one is still loaded leaves two panels bootstrapped against one port, and
    the loser crash-restarts forever under `KeepAlive`.
    """
    removed = False
    uid = os.getuid()
    for label in LEGACY_LAUNCHD_LABELS:
        stale = LAUNCHD_AGENTS_DIR / f"{label}.plist"
        # Gated on the plist existing so the common case -- every install and
        # uninstall from here on, on machines that never saw the old label --
        # costs no subprocess at all.
        if not stale.exists():
            continue
        subprocess.run(
            ["launchctl", "bootout", f"gui/{uid}/{label}"],
            check=False, capture_output=True, text=True,
        )
        try:
            stale.unlink()
            _ok(f"Removed the previous LaunchAgent at {stale}")
            removed = True
        except OSError as exc:
            _warn(f"Could not remove {stale}: {exc}")
    return removed


def _uninstall_launchd() -> bool:
    """Bootout and remove the LaunchAgent. Returns True if anything was done."""
    legacy_removed = _remove_legacy_agents()
    dest = LAUNCHD_AGENTS_DIR / LAUNCHD_PLIST_NAME
    if not dest.exists():
        if not legacy_removed:
            _info("No LaunchAgent installed — nothing to remove.")
        return legacy_removed

    # Bootout
    try:
        uid = os.getuid()
        subprocess.run(
            ["launchctl", "bootout", f"gui/{uid}/{LAUNCHD_LABEL}"],
            check=False, capture_output=True, text=True,
        )
    except Exception:
        pass  # Already not loaded

    try:
        dest.unlink()
        _ok(f"Removed {dest}")
    except OSError as exc:
        _warn(f"Could not remove {dest}: {exc}")
        return False

    return True


def _step_launchd(python_path: str, port: int) -> bool:
    """Offer to install the LaunchAgent. Returns True if installed."""
    _banner("LaunchAgent")
    print(textwrap.dedent("""\
      Bridge runs as a background agent (not a daemon): it reads ~/.claude
      and spawns Terminal windows, so it needs the logged-in GUI session.

      Installing the LaunchAgent means:
        - Bridge starts automatically when you log in
        - It restarts if it crashes
        - Claude Code hooks (Notification, SessionStart, SessionEnd)
          can reach it at any time

      Without the LaunchAgent, you need to run `bridge serve` manually
      each time you want the panel."""))
    print()

    if not _ask_yn("Install the LaunchAgent?", default=True):
        _info("Skipping LaunchAgent. Run `bridge serve` manually when you want the panel.")
        return False

    claude_dir = _resolve_claude_path()
    if claude_dir is None:
        _warn("`claude` not found on PATH — session launching may fail.")
        _info("Make sure `claude` is on PATH before launching sessions from Bridge.")

    plist_xml = _generate_plist(python_path, port, claude_dir)
    try:
        BRIDGE_DIR.mkdir(parents=True, exist_ok=True)
        LAUNCHD_PLIST_PATH.write_text(plist_xml, encoding="utf-8")
    except OSError as exc:
        _warn(f"Could not write plist: {exc}")
        return False

    if _install_launchd(str(LAUNCHD_PLIST_PATH)):
        _ok("LaunchAgent installed and started.")
        return True
    return False


# ── Step: handoff command ───────────────────────────────────────────────────


def _step_handoff() -> bool:
    """Offer to copy the /handoff slash command. Returns True if installed."""
    _banner("Handoff command")
    print(textwrap.dedent("""\
      `/handoff` is a Claude Code slash command that captures a summary
      and next-session prompt at the end of a session. Bridge reads it
      and shows it on the project card so the next session starts
      exactly where this one left off."""))
    print()

    if not _ask_yn("Install the /handoff slash command?", default=True):
        _info("Skipping. You can install it later by running `bridge setup` again.")
        return False

    # Read the bundled handoff.md
    try:
        from importlib.resources import files as resource_files

        src = resource_files("bridge") / HANDOFF_SRC
        content = src.read_text(encoding="utf-8")
    except Exception:
        # Fallback: try relative to this file (for editable installs)
        try:
            src = Path(__file__).resolve().parent.parent.parent / "commands" / "handoff.md"
            content = src.read_text(encoding="utf-8")
        except Exception:
            _warn("Could not find the handoff command file. Bridge may not be fully installed.")
            _info("The file should be at commands/handoff.md in the Bridge repository.")
            return False

    # Write to ~/.claude/commands/
    try:
        CLAUDE_COMMANDS_DIR.mkdir(parents=True, exist_ok=True)
        if HANDOFF_DEST.exists():
            if not _ask_yn(f"{HANDOFF_DEST} already exists. Overwrite?", default=False):
                _info(f"Leaving existing {HANDOFF_DEST} unchanged.")
                return True
        HANDOFF_DEST.write_text(content, encoding="utf-8")
        _ok(f"Installed /handoff: {HANDOFF_DEST}")
        return True
    except OSError as exc:
        _warn(f"Could not write {HANDOFF_DEST}: {exc}")
        return False


# ── Step: config file ───────────────────────────────────────────────────────


def _generate_config(discovery_paths: list[str], port: int) -> str:
    """Generate a config.toml with the user's choices."""
    lines = [
        "# Bridge configuration — generated by `bridge setup`.",
        "# Edit this file to add aliases, adjust stale detection, or change discovery paths.",
        "",
    ]

    # `port` is a top-level key, so it must precede every `[table]` header: a
    # bare key written after `[discovery]` would be parsed as `discovery.port`.
    # Stored here so `bridge setup --launchd-only` can recover it without the
    # user having to remember it.
    lines.append("# Port the panel listens on.")
    lines.append(f"port = {port}")
    lines.append("")

    if discovery_paths:
        lines.append("[discovery]")
        quoted = ", ".join(f'"{_toml_str(p)}"' for p in discovery_paths)
        lines.append(f"paths = [{quoted}]")
        lines.append("")

    lines.extend([
        "# ── Aliases ─────────────────────────────────────────────────────────────",
        "# Map old project paths to current ones so a project moved or renamed",
        "# still shows as a single card.",
        "#",
        "# [aliases]",
        '# "/Users/you/old-path" = "/Users/you/new-path"',
        "",
        "# ── Archived ────────────────────────────────────────────────────────────",
        "# Paths to archive on first indexing (hide from the main list).",
        "#",
        "# [archived]",
        "# paths = []",
        "",
        "# ── Stale detection ─────────────────────────────────────────────────────",
        "# Hours after which an uncommitted change becomes 'stale'.",
        "#",
        "# [stale]",
        "# hours = 12",
        "",
    ])

    return "\n".join(lines)


def _print_update_privacy_note() -> None:
    """State the one network call Bridge makes and how to turn it off."""
    _banner("Update checks")
    print(textwrap.dedent(f"""\
      Bridge checks for updates by asking GitHub for the latest commit on
      `main` (`git ls-remote`). It stores NO GitHub token and sends no data
      about you. Updates install the exact commit surfaced -- never a floating
      ref -- and always offer `bridge update` as a copy-able fallback.

      To turn update checks off, add to {CONFIG_PATH}:

        [update]
        enabled = false"""))
    print()


def _step_config(discovery_paths: list[str], port: int) -> bool:
    """Write the config file. Returns True on success."""
    _banner("Config")
    try:
        BRIDGE_DIR.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        _warn(f"Could not create {BRIDGE_DIR}: {exc}")
        return False

    if CONFIG_PATH.exists():
        if not _ask_yn(f"{CONFIG_PATH} already exists. Overwrite?", default=False):
            _info(f"Leaving existing {CONFIG_PATH} unchanged.")
            _info("You may want to add [discovery] paths manually.")
            return True

    content = _generate_config(discovery_paths, port)
    try:
        CONFIG_PATH.write_text(content, encoding="utf-8")
        _ok(f"Wrote {CONFIG_PATH}")
        return True
    except OSError as exc:
        _warn(f"Could not write {CONFIG_PATH}: {exc}")
        return False


# ── Entry points ─────────────────────────────────────────────────────────────


def run_setup() -> int:
    """Interactive one-shot setup. Returns exit code."""
    print()
    print("  ╔══════════════════════════════════════════╗")
    print("  ║        Bridge — Claude Code Panel        ║")
    print("  ╚══════════════════════════════════════════╝")
    print()
    print("  This will set up Bridge for your machine. It will:")
    print("    • Find your project directories")
    print("    • Pick a port for the web panel")
    print("    • Optionally install a background agent")
    print("    • Optionally install the /handoff slash command")
    print()
    print("  Press Ctrl-C at any time to cancel.")
    print()

    # 1. Discover project roots
    discovery_paths = _step_discovery()

    # 2. Choose port — prefer the port a prior run recorded so re-running
    #    against our own running panel keeps it rather than migrating.
    port = _step_port(_configured_port())

    # 3. Write config
    _step_config(discovery_paths, port)

    # 3b. Privacy note: the one network call Bridge makes, and the opt-out.
    _print_update_privacy_note()

    # 4. LaunchAgent (generates plist with live paths)
    python_path = sys.executable
    installed_launchd = _step_launchd(python_path, port)

    # 5. Handoff command
    _step_handoff()

    # Summary
    _banner("Done!")
    print()
    print(f"  Config:      {CONFIG_PATH}")
    print(f"  Panel:       http://127.0.0.1:{port}")
    if installed_launchd:
        print(f"  Agent:       running ({LAUNCHD_PLIST_PATH})")
    else:
        print("  Agent:       not installed (run `bridge serve` manually)")
    print()
    print("  Next steps:")
    print("    1. Run `bridge index` to scan your Claude Code transcripts")
    print(f"    2. Open http://127.0.0.1:{port}")
    print()
    print("  To uninstall later: bridge setup --uninstall")
    print()

    return 0


def run_launchd_only(assume_yes: bool = False) -> int:
    """Regenerate and reinstall just the LaunchAgent plist.

    `assume_yes=True` skips the interactive reinstall prompt. The one-shot
    self-updater re-bootstraps the panel plist from a launchd job, where there
    is no tty: `_ask_yn` would hit EOF and `sys.exit(1)`, killing the update
    flow before the reconnect-state file is written. The headless caller passes
    `assume_yes=True` so the reinstall always runs and never prompts."""
    # Port precedence matches `config.load`: BRIDGE_PORT (validated) wins, then
    # the port config.toml recorded, then the default. Routing the env var
    # through `_env_port` means a typo fails with a clear ConfigError here too,
    # not the raw ValueError `int()` used to raise.
    from bridge.config import _env_port

    port = _env_port() or _configured_port() or DEFAULT_PORT
    python_path = sys.executable
    claude_dir = _resolve_claude_path()

    _banner("Regenerating LaunchAgent plist")
    plist_xml = _generate_plist(python_path, port, claude_dir)
    try:
        BRIDGE_DIR.mkdir(parents=True, exist_ok=True)
        LAUNCHD_PLIST_PATH.write_text(plist_xml, encoding="utf-8")
    except OSError as exc:
        _warn(f"Could not write plist: {exc}")
        return 1

    _ok(f"Wrote {LAUNCHD_PLIST_PATH}")

    if assume_yes or _ask_yn("Reinstall the LaunchAgent now?", default=True):
        if _install_launchd(str(LAUNCHD_PLIST_PATH)):
            _ok("LaunchAgent reinstalled and running.")
        else:
            return 1
    return 0


def run_uninstall() -> int:
    """Remove the LaunchAgent and optionally ~/.bridge/."""
    print()
    print("  Uninstalling Bridge...")
    print()

    _uninstall_launchd()

    if BRIDGE_DIR.exists():
        if _ask_yn(f"Remove {BRIDGE_DIR}/ and all Bridge data?", default=False):
            try:
                shutil.rmtree(BRIDGE_DIR)
                _ok(f"Removed {BRIDGE_DIR}/")
            except OSError as exc:
                _warn(f"Could not fully remove {BRIDGE_DIR}: {exc}")
        else:
            _info(f"Keeping {BRIDGE_DIR}/ — your data is preserved.")
    else:
        _info(f"{BRIDGE_DIR}/ does not exist — nothing to clean up.")

    # Check for handoff command
    if HANDOFF_DEST.exists():
        if _ask_yn(f"Remove {HANDOFF_DEST}?", default=True):
            try:
                HANDOFF_DEST.unlink()
                _ok(f"Removed {HANDOFF_DEST}")
            except OSError as exc:
                _warn(f"Could not remove {HANDOFF_DEST}: {exc}")

    print()
    print("  Bridge has been uninstalled.")
    print("  To reinstall: bridge setup")
    print()
    return 0
