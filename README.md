# Bridge

[![CI](https://github.com/mit112/bridge/actions/workflows/ci.yml/badge.svg)](https://github.com/mit112/bridge/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![Python 3.13](https://img.shields.io/badge/python-3.13-blue.svg)](https://www.python.org/downloads/release/python-3130/)

![Bridge panel showing project cards with git status, handoff prompts, and live session state](docs/images/bridge-panel.png)

Running several Claude Code sessions across several project directories loses
the thread fast: which repo is mid-session, which one has a next step queued,
which one has uncommitted changes sitting stale. Bridge is a local dashboard
that answers those questions at a glance and gives every project a place to
keep its next-session prompt, so picking up a session is a click instead of a
memory exercise.

**macOS only.** Bridge uses `osascript` to spawn Terminal windows and runs as a
LaunchAgent. There is no Linux or Windows support.

## Quick start

```bash
# 1. Install
uv tool install git+https://github.com/mit112/bridge

# 2. Set up (interactive — takes ~1 minute)
bridge setup

# 3. Index your transcripts
bridge index

# 4. Open the panel
bridge open
```

### Or install with Homebrew

```bash
brew tap mit112/bridge
brew install --HEAD bridge
```

Bridge has no tagged releases, so the formula only supports `--HEAD` — it
builds from `main`, same as the `uv tool install` path above. `bridge update`
detects a Homebrew install and runs `brew upgrade --fetch-HEAD mit112/bridge/bridge`
for you instead of the `uv` path. Note that a plain `brew upgrade` will **not**
advance Bridge — always use `bridge update` (or `brew upgrade --fetch-HEAD`).

**Rollback is not supported on the Homebrew path.** If an update leaves Bridge
broken, reinstall via `uv` instead:

```bash
brew uninstall bridge
uv tool install git+https://github.com/mit112/bridge
```

`bridge setup` walks you through everything: it finds your project directories,
picks a port, optionally installs the `/handoff` slash command, and optionally
sets up a LaunchAgent so the panel stays running.

## What you get

- **Dashboard** at http://127.0.0.1:8787 — every Claude Code project as a card
  showing git branch/dirtiness, last session, token usage sparklines, and live
  session status
- **Handoff loop** — end a session with `/handoff` to capture a summary and
  next-session prompt; launch it from the card with one click
- **Launch bar** — pick model, effort, and permission mode per launch
- **Live updates** — SSE-pushed liveness, git state, and diagnostics
- **Scheduled runs** — set a time and Bridge launches the session for you
- **Self-updating** — the panel tells you when it's behind `main`; one click
  or `bridge update` installs it

## Staying up to date

Bridge tracks `main`. It checks for updates by asking GitHub for the latest
commit with `git ls-remote` — no GitHub token is collected or stored, and no
data about you is sent. When a newer commit is available the panel shows an
"update available" banner (`<from-sha> → <to-sha>`); click **Update now**, or
run:

```bash
bridge update
```

Either path installs the **exact** commit the check surfaced — never a
floating ref. What "installs" means depends on how Bridge is running:

- **`uv tool install`**: `bridge update` reinstalls that exact SHA and
  verifies a freshly launched process reports it, rolling back to the
  previous SHA on mismatch.
- **Homebrew (`--HEAD`)**: `bridge update` runs
  `brew upgrade --fetch-HEAD mit112/bridge/bridge`; there's no rollback, so a
  mismatch prints the manual recovery command instead.
- **Managed LaunchAgent** (installed via `bridge setup`): a one-shot updater
  job does the install and then restarts the panel itself, so the panel comes
  back on the new code without you doing anything.
- **Plain `bridge serve`** (no LaunchAgent): the install happens, but nothing
  restarts the running process for you — restart it by hand (`Ctrl-C`, then
  `bridge serve` again) to pick up the new code.

To disable update checks entirely, add to `~/.bridge/config.toml`:

```toml
[update]
enabled = false
```

`bridge setup` prints this same note during first-time setup.

## Prerequisites

- macOS (Bridge uses `osascript` and LaunchAgents)
- Python ≥ 3.13
- [uv](https://docs.astral.sh/uv/) (for `uv tool install`)
- [Claude Code](https://claude.ai/code) (`claude` on your PATH)

## Install from source (for contributors)

```bash
git clone https://github.com/mit112/bridge.git
cd bridge
uv sync --extra dev
uv run bridge setup
```

`uv sync` does not put `.venv/bin` on your PATH, so use `uv run bridge …` (or
activate the venv) when working from a clone.

## The handoff loop

End a Claude Code session by running `/handoff`. It composes a summary and a
next-session prompt and records them against the current project. `bridge next`
prints the prompt back, so `claude "$(bridge next)"` opens the next session on it.

`bridge setup` installs the slash command for you (`~/.claude/commands/handoff.md`).
To install it manually, from a clone of this repo:

```bash
mkdir -p ~/.claude/commands
cp commands/handoff.md ~/.claude/commands/handoff.md
```

The handoff is durable: if the panel is down, `bridge handoff` spools the prompt
to `~/.bridge/spool/` and the server ingests it on the next boot.

### What a handoff records about its repo

At capture time the CLI stamps the branch, HEAD, uncommitted-file count and
ahead-of-upstream count into the handoff. Days later, when the prompt says "on
`feat/x` at `672c726`" and neither is true any more, the card says so:

```
Repo moved — written against feat/x @ 672c726; the repo is now at main @ efb7759
```

The same sentence is prepended to the prompt a drifted handoff launches, so the
next session is told its premise moved rather than reading a stale one as fact.
Nothing is recorded outside a git repo, and nothing is claimed when the panel
cannot read the repo — absence is never reported as "nothing changed".

### Threads

A session launched from a handoff can ask which one:

```bash
bridge origin            # prints that handoff's id, and nothing else
```

and report back on it when it writes its own:

```bash
bridge handoff --closes <id> --outcome done|partial|dropped ...
```

The project's Handoffs tab then shows a history rather than a pile.

### Kinds

```bash
bridge handoff --kind next      # the real continuation (default)
bridge handoff --kind blocked   # needs a person before anything can proceed
bridge handoff --kind parked    # a real idea, deliberately deferred
```

A `blocked` handoff gets its own entry on the Overview — *Blocked on you* —
instead of sitting in a queue labelled "ready to continue". A project whose only
queued work is `parked` asks for nothing at all.

## Launching a session

Press ▶ on a card to open the queued prompt as a real session in a new Terminal
window, with the model and effort chosen beside the button. From the shell:

```bash
bridge launch [--project P] [--mode terminal|background] [--model M] [--effort E]
```

### Resuming in the terminal you are already in

`bridge launch` spawns elsewhere — a new Terminal window, or `claude --bg` — and
refuses when several handoffs are queued. When you are already sitting in a
terminal in the project directory:

```bash
cd ~/dev/myproject && bridge resume
```

takes the **newest** queued handoff, records the launch, and `exec`s `claude`
right there in that window. Model and effort default to whatever the authoring
session suggested; `--model`, `--effort` and `--permission-mode` override them.

## Configuration

`~/.bridge/config.toml` (created by `bridge setup`, optional):

```toml
# Directories to scan one level deep for git repos.
# Bridge auto-discovers these during `bridge index`.
[discovery]
paths = ["~/dev", "~/work"]

# Map old project paths to current ones so a moved project
# still shows as a single card.
[aliases]
"/Users/you/old-path" = "/Users/you/new-path"

# Paths to archive on first indexing (hide from the main list).
[archived]
paths = ["~/dev/retired-project"]

# Hours after which an uncommitted change becomes "stale".
[stale]
hours = 12

# Port the panel listens on (default 8787).
# BRIDGE_PORT env var takes precedence over this.
port = 8787
```

### Environment variables

| Variable | Default | Description |
|---|---|---|
| `BRIDGE_PORT` | `8787` | Port the panel listens on |
| `BRIDGE_CONFIG` | `~/.bridge/config.toml` | Path to the config file |
| `BRIDGE_LOG_LEVEL` | `INFO` | Log threshold (e.g. `DEBUG`) for the panel and CLI |

## CLI reference

```
bridge handoff   Record a next-session prompt
bridge launch    Launch the queued prompt as a session (new Terminal window)
bridge resume    Run the newest queued handoff in THIS terminal
bridge next      Print the queued prompt to stdout
bridge origin    Print the id of the handoff this session was launched from
bridge status    Show panel and handoff state
bridge open      Open the panel in a browser
bridge setup     Interactive first-time setup
bridge index     Scan Claude Code transcripts
bridge serve     Start the panel manually
bridge backfill  Import stray HANDOFF.md / NEXT-SESSION.md files
bridge diagnose  Print version, config, and serve.log tail for bug reports
```

`bridge --version` prints the version with its build SHA and install method.

## Scope and safety

**Bridge never writes to a project repository, and all git access is read-only.**
Outside your repos it writes its own data under `~/.bridge/`, plus exactly the
setup files you approve when prompted: `~/.claude/commands/handoff.md` (the
slash command) and `~/Library/LaunchAgents/` (the LaunchAgent). Both are removed
by `bridge setup --uninstall`.

Bridge binds to `127.0.0.1` and requires **loopback token authentication**
(`~/.bridge/auth-token`, 0600; `bridge auth-url` prints the one-time sign-in
URL the first time you open the panel). Anything running as you on this machine
can read that file and drive the panel, including starting a Claude Code
session — the token stops other users, sandboxed apps, and port-squatters, not
same-user processes. Requests are refused unless the `Host` header is a
loopback literal, which is what stops a hostile web page from reaching the
panel through a rebound DNS name. Don't expose the port to a network or put it
behind a reverse proxy.

### Live session status (optional)

Session liveness — the "working now" / "needs input" states — comes from Claude
Code hooks, and **`bridge setup` does not install these**; add them by hand.
`/settings` in the panel shows whether they are installed and prints the exact
JSON for your port. In `~/.claude/settings.json`, give `Notification`,
`SessionStart`, and `SessionEnd` each an entry like this under `"hooks"` (or add
the inner handler to an event's existing list):

```json
"Notification": [{"hooks": [{"type": "http", "url": "http://127.0.0.1:8787/api/hooks", "timeout": 2}]}]
```

and add that same URL to `allowedHttpHookUrls`. The `timeout: 2` is why a
stopped Bridge costs nothing — the connection is refused immediately.
Everything else in the panel works without hooks.

## Troubleshooting

Start with `bridge diagnose` — it prints the version, resolved config, the
LaunchAgent state, and the tail of `serve.log` in one report to paste into a bug
report (`--lines N` shows more of the log):

```bash
bridge diagnose
```

The panel logs to `~/.bridge/serve.log`. For more detail, raise the level and
restart the panel:

```bash
BRIDGE_LOG_LEVEL=DEBUG bridge serve
```

## Uninstall

```bash
bridge setup --uninstall
```

This removes the LaunchAgent. You'll be asked whether to delete `~/.bridge/`
(all your Bridge data) and the `/handoff` slash command.

## Test

```bash
make check
```

`make check` is the gate: it runs the whole suite and propagates the exit code.
`uv run pytest` does the same thing when you want pytest's own flags.

A slice of the suite (`test_morph.py`, `test_static_js.py`,
`test_swap_lifecycle.py`, `test_liverefresh.py`, `test_shell_contract.py`)
exercises the client-side JavaScript by running it under [Node](https://nodejs.org/)
against a small hand-rolled DOM. It self-skips when `node` is not on your
PATH — a skip, not a failure — so install Node to run that part locally; CI
installs it explicitly rather than relying on the runner image happening to
have it.

## License

MIT — see [LICENSE](LICENSE).

The bundled webfonts (Atkinson Hyperlegible Next, Fraunces, IBM Plex Mono,
Young Serif) are **not** MIT: each is under the SIL Open Font License 1.1, with
its license text and full provenance in
[`src/bridge/static/fonts/`](src/bridge/static/fonts/).
