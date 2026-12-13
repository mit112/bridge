"""The `bridge` CLI: the only Bridge surface a Claude session touches.

It speaks HTTP to the panel and never opens the database. Two properties matter
more than anything else here:

**`bridge handoff` exits zero on every server-failure mode.** A session must
never fail because the panel is down. Under the manual-`bridge serve` uptime
model the panel is usually down, so spooling is the normal path and not an edge
case. The only non-zero exits are local usage errors detected *before* any
network attempt, where nothing can have been lost because nothing was captured.

**`bridge next` prints the prompt and nothing else**, so `claude "$(bridge next)"`
works. No banner, no log line, not even a trailing newline — anything else ends
up inside the prompt the next session receives.

**`bridge launch` is the deliberate opposite of `bridge handoff`: it exits 1 on
every server-failure mode and never spools.** That reads like an inconsistency
until you see why. A handoff that cannot reach the panel has *captured* something
the session is about to throw away, so it must be kept at any cost. A launch that
cannot reach the panel has lost nothing — the user can run `claude` themselves —
and a spooled launch would fire whenever the panel next boots, which is worse
than never firing: a session appearing hours later, in some other context, on a
prompt that has since been done by hand. So a launch either happens now or fails
loudly.

**`bridge resume` is the only command that becomes the session.** Every other
launch path asks the panel to spawn somewhere else — a new Terminal window, or
`claude --bg`. `resume` asks the panel to record the launch and hand back argv,
then `execv`s it in the terminal the user is already sitting in. The panel stays
the authority on what runs; this process just stops being itself.

This uses `urllib` from the stdlib rather than `httpx`. The plan allowed one
dependency; none is needed. It keeps the end-of-session path free of import cost
and means the command cannot fail because a virtualenv is missing a package.
"""

import argparse
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path

from bridge import __version__, auth as auth_token_mod, configure_logging, spool
from bridge.config import ConfigError, load
from bridge.models import Handoff

TIMEOUT = 2.0


def _base(cfg) -> str:
    return f"http://127.0.0.1:{cfg.port}"


class UnverifiedPanel(Exception):
    """The listener on the panel's port did not prove possession of the
    token file (or did not answer at all).

    Raised by `_verify_panel` and caught by callers exactly like a
    connection failure: `handoff` spools (unreachable-equivalent), `launch`/
    `resume` fail loud before claiming anything. Raising a dedicated type --
    rather than returning a status -- is what keeps a squatter's garbage
    HMAC from being mistaken for a reachable panel's refusal."""


def _verify_panel(base: str, token: str, timeout: float) -> None:
    """Prove the listener holds the token file, BEFORE sending it anything.

    A fresh nonce per call: the panel answers `HMAC(token, nonce)` and this
    client constant-time-verifies it. A squatter without the file cannot
    forge the answer, so the long-lived bearer is never harvested by an
    impostor listening on the port. Raises `UnverifiedPanel` on any failure
    (wrong HMAC, bad status, timeout, malformed body) -- fail closed.
    """
    import secrets as _secrets

    nonce = _secrets.token_urlsafe(24)
    probe_data = json.dumps({"nonce": nonce}).encode("utf-8")
    probe_req = urllib.request.Request(
        f"{base}/api/auth-probe", data=probe_data, method="POST",
        headers={"Content-Type": "application/json"})
    # Carry the underlying reason on the exception (`__cause__` via `from`)
    # so callers can isinstance-check `ConnectionRefusedError` -- the one
    # outcome proving nothing is listening -- instead of matching message
    # text. `_defer_index_to_server` relies on exactly this distinction.
    try:
        with urllib.request.urlopen(probe_req, timeout=timeout) as resp:
            raw = resp.read()
            status = resp.status
    except urllib.error.URLError as exc:
        reason = exc.reason if isinstance(exc.reason, BaseException) else exc
        raise UnverifiedPanel(f"auth probe failed: {exc}") from reason
    except Exception as exc:  # noqa: BLE001 - any other failure is unverified
        raise UnverifiedPanel(f"auth probe failed: {exc}") from exc
    if status != 200:
        raise UnverifiedPanel(f"auth probe returned {status}")
    try:
        body = json.loads(raw or b"{}")
    except ValueError as exc:
        raise UnverifiedPanel("auth probe returned malformed JSON") from exc
    expected = auth_token_mod.probe_hmac(token, nonce)
    presented = body.get("hmac") if isinstance(body, dict) else None
    if not isinstance(presented, str) or not _secrets.compare_digest(presented, expected):
        raise UnverifiedPanel("auth probe HMAC mismatch")


def _request(method: str, url: str, payload=None, timeout: float = TIMEOUT):
    """Return `(status, body)` for any HTTP reply.

    Only connection-level failures raise, so a 5xx and a refused connection are
    handled by the same branch in the caller without one masquerading as the
    other.

    Credential-bearing calls run the verify-then-send funnel first: prove
    the listener holds the token file (`_verify_panel`), THEN attach the
    bearer. A failed verification raises `UnverifiedPanel` -- callers treat
    it as panel-down (handoff spools; launch/resume fail loud before
    claiming), never as a payload refusal.
    """
    data = None
    headers = {}
    # The panel's token (read from the file, never minted client-side -- see
    # `auth.read_token`): without it every route 401s, and a 401 handoff
    # would spool-retry forever instead of landing. Absent file (no panel
    # has ever run here) simply sends no header, preserving the
    # spool-on-unreachable contract below.
    token = auth_token_mod.read_token()
    if token:
        # Verify-then-send: the base is the scheme+host+port of `url`.
        from urllib.parse import urlsplit

        parts = urlsplit(url)
        base = f"{parts.scheme}://{parts.netloc}"
        _verify_panel(base, token, timeout)
        headers["Authorization"] = f"Bearer {token}"
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
            return resp.status, (json.loads(raw) if raw else None)
    except urllib.error.HTTPError as exc:
        raw = exc.read()
        try:
            return exc.code, (json.loads(raw) if raw else None)
        except ValueError:
            return exc.code, None


def _read_prompt(prompt_file: str) -> str:
    """`-` means stdin. The prompt is never interpolated into argv or a shell
    string: it contains quotes, backticks, newlines and `$`."""
    if prompt_file == "-":
        return sys.stdin.read()
    return Path(prompt_file).read_text(encoding="utf-8")


def _reject(h: Handoff, cfg, status: int, body) -> int:
    """Park a payload the server refused, and say so loudly. Always zero.

    `rejected/` is deliberately not `bad/`: `bad/` holds files Bridge itself
    could not parse, and this one parsed fine -- it is the *server* that would
    not have it. Neither directory is ever drained, so the prompt survives for
    a human without ever being retried into a refusal.
    """
    # Rendered here rather than through `_detail`, which quotes only a string
    # `detail`: a 422 -- the likeliest refusal -- carries pydantic's list of
    # field errors, and that is exactly the part worth showing.
    raw = body.get("detail") if isinstance(body, dict) else None
    if raw is None:
        detail = f"HTTP {status}"
    else:
        detail = raw if isinstance(raw, str) else json.dumps(raw)
    try:
        path = spool.write_rejected(h, cfg.spool_dir)
        where = f"the payload is at {path}"
    except Exception as exc:  # noqa: BLE001 - nowhere to put it; print it instead
        where = f"could not save the payload ({exc}); it follows:\n{h.next_prompt}"
    print(f"bridge handoff: the panel REFUSED this handoff: {detail}\n"
          f"bridge handoff: nothing was queued and it will not be retried; {where}",
          file=sys.stderr)
    return 0


GIT = "/usr/bin/git"


def _git_fingerprint(project: str) -> dict:
    """The repo state this handoff is being written against.

    Captured HERE, in the project directory, at the moment of capture. The
    server cannot do this: a handoff routinely spools while the panel is down
    and drains hours later, so a fingerprint taken at ingest would describe the
    repo as it was when the panel next booted -- exactly the drift the
    fingerprint exists to distinguish from.

    Every failure yields a missing key rather than an exception. `bridge
    handoff` must never fail because of Bridge, and a handoff is the one thing
    stored here that cannot be regenerated; no fingerprint is worth that.
    """
    def out(*args: str) -> str | None:
        try:
            # `-c core.fsmonitor=false`, as in `gitprobe._git` and for the
            # same reason: this probe runs inside whatever repo the user
            # names, and `git status` would otherwise EXECUTE a repo-local
            # `core.fsmonitor` program on every `bridge handoff`. `-c`
            # outranks repo and included config alike; fsmonitor only
            # speeds the index up, so the fingerprint is identical with
            # it off.
            proc = subprocess.run(
                [GIT, "-c", "core.fsmonitor=false", *args], cwd=project,
                capture_output=True, text=True, timeout=2.0)
        except (OSError, subprocess.SubprocessError):
            return None
        return proc.stdout.strip() if proc.returncode == 0 else None

    if out("rev-parse", "--is-inside-work-tree") != "true":
        return {}
    fp: dict = {
        "created_branch": out("rev-parse", "--abbrev-ref", "HEAD"),
        "created_head": out("rev-parse", "HEAD"),
    }
    porcelain = out("status", "--porcelain")
    if porcelain is not None:
        fp["created_dirty"] = len([ln for ln in porcelain.splitlines() if ln.strip()])
    counts = out("rev-list", "--left-right", "--count", "@{u}...HEAD")
    if counts and "\t" in counts:
        # `<behind>\t<ahead>`; only ahead is kept. "Committed but not pushed"
        # is the claim a handoff most often gets wrong about itself.
        try:
            fp["created_ahead"] = int(counts.split("\t")[1])
        except ValueError:
            pass
    return {k: v for k, v in fp.items() if v is not None}


def cmd_handoff(args, cfg) -> int:
    try:
        prompt = _read_prompt(args.prompt_file)
    except OSError as exc:
        print(f"bridge handoff: cannot read prompt: {exc}", file=sys.stderr)
        return 2
    if not prompt.strip():
        # A local usage error, not a server failure. Exiting zero here would
        # report success for a handoff that recorded nothing.
        print("bridge handoff: refusing to record an empty prompt", file=sys.stderr)
        return 2

    project_path = args.project or os.getcwd()
    try:
        fingerprint = _git_fingerprint(project_path)
    except Exception:  # noqa: BLE001 - belt and braces; see `_git_fingerprint`
        fingerprint = {}

    h = Handoff(
        id=str(uuid.uuid4()),
        project_path=project_path,
        next_prompt=prompt,
        source_session_id=args.session_id,
        summary=args.summary,
        suggested_model=args.model,
        suggested_effort=args.effort,
        created_at=int(time.time()),
        parent_handoff_id=args.closes,
        parent_outcome=args.outcome,
        kind=args.kind,
        **fingerprint,
    )

    reason = None
    try:
        status, body = _request(
            "POST", f"{_base(cfg)}/api/handoff",
            {
                "id": h.id, "project_path": h.project_path,
                "next_prompt": h.next_prompt, "session_id": h.source_session_id,
                "summary": h.summary, "suggested_model": h.suggested_model,
                "suggested_effort": h.suggested_effort, "created_at": h.created_at,
                "created_branch": h.created_branch, "created_head": h.created_head,
                "created_dirty": h.created_dirty, "created_ahead": h.created_ahead,
                "parent_handoff_id": h.parent_handoff_id,
                "parent_outcome": h.parent_outcome, "kind": h.kind,
            },
        )
        if 200 <= status < 300:
            if isinstance(body, dict) and body.get("journaled") is False:
                # Queued in the panel's database but not in its journal, so
                # the row is live yet unrebuildable: a database loss would
                # lose this prompt with nothing left to replay (the spool
                # only replays what reached `drained/`). A plain "queued"
                # here would claim a durability the write never achieved --
                # the same false success `schedule.js` warns about -- so
                # this replaces that line, loudly. Still exit zero: a
                # session must never fail because of Bridge, and the row
                # IS queued and launchable; the warning is the surfacing.
                print(f"bridge: handoff {h.id} for {h.project_path} is "
                      "queued, but not saved durably — a database reset "
                      "could lose it",
                      file=sys.stderr)
                return 0
            print(f"bridge: handoff {h.id} queued for {h.project_path}",
                  file=sys.stderr)
            return 0
        if 400 <= status < 500 and status not in (401, 403):
            # The server understood this request and refused it, so re-sending
            # the identical bytes at every boot forever is not a recovery, it
            # is a permanent poison pill at the head of the spool. The payload
            # is still written down -- under `rejected/`, where nothing drains
            # it -- and the server's own words go to stderr, which lands in the
            # transcript so the session can see why. Still exit zero: a session
            # must never fail because of Bridge.
            #
            # 401/403 are carved out: an auth refusal means "this install's
            # token file and the panel disagree" (a half-finished upgrade),
            # not "this payload is bad". Parking it in `rejected/` would lose
            # queue membership for bytes the boot drain can ingest with no
            # HTTP at all (`spool.drain` writes straight to the store, and
            # `HandoffIn` validation quarantines genuinely bad payloads
            # there) -- so it falls through and spools for retry, exactly as
            # an unreachable panel does. Payload refusals (422) keep the
            # poison-pill park above.
            return _reject(h, cfg, status, body)
        # A 5xx is the server failing, not refusing, so it spools and retries
        # exactly as an unreachable panel does.
        reason = f"server returned {status}"
    except Exception as exc:  # noqa: BLE001 - refused, timed out, DNS, anything; UnverifiedPanel (squatter) spools here too
        reason = f"{type(exc).__name__}: {exc}"

    try:
        path = spool.write(h, cfg.spool_dir)
    except Exception as exc:  # noqa: BLE001
        # Nowhere left to put it, so put it where the session can still see it:
        # stderr lands in the transcript. Still exit zero.
        print(f"bridge: panel unreachable ({reason}) AND spooling failed ({exc}).\n"
              f"bridge: the prompt follows so it is not lost:\n{prompt}",
              file=sys.stderr)
        return 0
    print(f"bridge: panel unreachable ({reason}); spooled to {path}", file=sys.stderr)
    return 0


def cmd_next(args, cfg) -> int:
    project = args.project or os.getcwd()
    query = urllib.parse.urlencode({"project_path": project})
    try:
        status, body = _request("GET", f"{_base(cfg)}/api/handoff?{query}")
    except Exception as exc:  # noqa: BLE001
        print(f"bridge next: panel unreachable ({type(exc).__name__}: {exc})",
              file=sys.stderr)
        return 1
    if status == 204 or not body:
        # Non-zero with empty stdout, so `claude "$(bridge next)"` cannot
        # silently open a session on an empty prompt.
        print(f"bridge next: nothing queued for {project}", file=sys.stderr)
        return 1
    # Exactly the prompt. No newline is added: a trailing byte here becomes a
    # trailing byte in the next session's prompt.
    sys.stdout.write(body["next_prompt"])
    return 0


def cmd_origin(args, cfg) -> int:
    """Print the id of the handoff this session was launched from.

    **Stdout is exactly the id and nothing else**, for the same reason
    `bridge next` prints exactly the prompt: it is meant to be substituted --
    `bridge handoff --closes "$(bridge origin)"` -- and a banner on stdout ends
    up inside the value. Everything human goes to stderr.

    Exit 1 with empty stdout when the session did not come from a handoff,
    which is the ordinary case: most sessions are started by hand. That is not
    an error worth reporting loudly, so the caller is expected to ignore it.
    """
    session_id = args.session_id or os.environ.get("CLAUDE_CODE_SESSION_ID")
    if not session_id:
        print("bridge origin: no session id; pass --session-id or set "
              "CLAUDE_CODE_SESSION_ID", file=sys.stderr)
        return 2

    query = urllib.parse.urlencode({"session_id": session_id})
    try:
        status, body = _request("GET", f"{_base(cfg)}/api/origin?{query}")
    except Exception as exc:  # noqa: BLE001
        print(f"bridge origin: panel unreachable "
              f"({type(exc).__name__}: {exc})", file=sys.stderr)
        return 1
    if status == 204 or not body:
        print(f"bridge origin: session {session_id[:8]} did not come from a "
              f"queued handoff", file=sys.stderr)
        return 1

    print(f"bridge: this session continues {body.get('summary') or 'a handoff'}",
          file=sys.stderr)
    sys.stdout.write(body["id"])
    return 0


def _detail(body) -> str:
    """The server's own words, when it gave any. FastAPI's `detail` is a string
    for an `HTTPException` and a list for a 422, so only a string is quoted."""
    if isinstance(body, dict) and isinstance(body.get("detail"), str):
        return f": {body['detail']}"
    return ""


def cmd_launch(args, cfg) -> int:
    """Ask the panel to spawn a session. This module never spawns one itself and
    never imports `bridge.launcher`: the server is the only process that writes
    the `launches` row, so it must also be the one that spawns."""
    # `--dangerously-skip-permissions` is spelled the way `claude` spells it so
    # muscle memory transfers, and resolves to the one enum value it means. The
    # explicit flag wins over `--permission-mode` only by being the more
    # emphatic of the two; asking for both and disagreeing is a user error worth
    # naming rather than silently resolving.
    permission_mode = args.permission_mode
    if args.dangerously_skip_permissions:
        if permission_mode and permission_mode != "bypassPermissions":
            print(
                "bridge launch: --dangerously-skip-permissions contradicts "
                f"--permission-mode {permission_mode}; pick one",
                file=sys.stderr,
            )
            return 2
        permission_mode = "bypassPermissions"

    if args.prompt_file and args.handoff:
        print(
            "bridge launch: --prompt-file contradicts --handoff; pick one",
            file=sys.stderr,
        )
        return 2

    project = args.project or os.getcwd()
    payload = {
        "project_path": project,
        "mode": args.mode,
        "model": args.model,
        "effort": args.effort,
        "permission_mode": permission_mode,
    }
    if args.prompt_file:
        try:
            prompt = _read_prompt(args.prompt_file)
        except OSError as exc:
            print(f"bridge launch: cannot read prompt: {exc}", file=sys.stderr)
            return 2
        if not prompt.strip():
            print("bridge launch: refusing to launch an empty prompt",
                  file=sys.stderr)
            return 2
        payload["prompt"] = prompt
    elif args.handoff:
        # An explicit target: no prompt is read, so this launches exactly the
        # queued handoff the caller named rather than whatever the server
        # would otherwise have to guess.
        payload["handoff_id"] = args.handoff
    else:
        # The server no longer auto-picks -- that fallback was removed -- so
        # the one auto-pick left lives here, and only for the unambiguous case.
        query = urllib.parse.urlencode({"project_path": project})
        try:
            status, body = _request("GET", f"{_base(cfg)}/api/handoffs?{query}")
        except Exception as exc:  # noqa: BLE001
            print(f"bridge launch: panel unreachable "
                  f"({type(exc).__name__}: {exc}); nothing was launched",
                  file=sys.stderr)
            return 1
        if not 200 <= status < 300:
            print(f"bridge launch: server returned {status}{_detail(body)}",
                  file=sys.stderr)
            return 1
        handoffs = body or []
        if len(handoffs) == 0:
            print(f"bridge launch: nothing queued for {project}; pass a prompt "
                  f"(--prompt-file) or a handoff (--handoff)", file=sys.stderr)
            return 2
        if len(handoffs) > 1:
            print("bridge launch: multiple handoffs queued; choose one with "
                  "--handoff <id>:", file=sys.stderr)
            for h in handoffs:
                print(f"  {h['id']}: {h['summary']}", file=sys.stderr)
            return 2
        payload["handoff_id"] = handoffs[0]["id"]
    # Otherwise no `prompt` key at all, rather than an empty one: the server holds
    # the queued handoff already, so round-tripping it through the client would
    # only add a way for the two to disagree about what got launched.

    try:
        status, body = _request("POST", f"{_base(cfg)}/api/launch", payload)
    except Exception as exc:  # noqa: BLE001 - refused, timed out, DNS, anything
        print(f"bridge launch: panel unreachable "
              f"({type(exc).__name__}: {exc}); nothing was launched",
              file=sys.stderr)
        return 1
    if not 200 <= status < 300:
        print(f"bridge launch: server returned {status}{_detail(body)}",
              file=sys.stderr)
        return 1

    result = body or {}
    if result.get("outcome") != "started":
        # A launch failure is a 200 with `outcome='failed'` so the panel's UI can
        # show the error next to the prompt. Here it is still a failed launch.
        print(f"bridge launch: {result.get('error') or 'nothing was launched'}",
              file=sys.stderr)
        return 1
    # stderr, like `handoff`: nothing should ever parse this command's stdout.
    print(f"bridge: launched {args.mode} session "
          f"{result.get('session_id') or result.get('launch_id')}",
          file=sys.stderr)
    if result.get("note"):
        # The launch started, so this is not a failure exit -- but a note the
        # panel attached (a journal failure above all) used to be dropped
        # here, so a consumed-but-unjournalled handoff looked exactly like a
        # durable one. Print it whole rather than filtering for one cause:
        # every note is non-fatal news the caller would otherwise never see.
        print(f"bridge launch: note: {result['note']}", file=sys.stderr)
    return 0


def cmd_resume(args, cfg) -> int:
    """Run this project's newest queued handoff in THIS terminal.

    The one command that execs rather than asking the panel to spawn. `bridge
    launch` opens a NEW Terminal window, which is the wrong answer when the
    caller is already sitting in one -- and it refuses outright when several
    handoffs are queued, which is the normal state of a project worked on more
    than once. `resume` takes the newest and goes: several queued handoffs is
    not an ambiguity to refuse here, because picking the newest is precisely
    what was asked for.

    The panel still owns every decision -- which handoff, what argv, and the
    `launches` row correlating the two -- so this process only checks what it is
    about to exec and then becomes it.

    Exits like `launch`, loudly and never spooling, for the same reason: a
    resume that cannot reach the panel has lost nothing.
    """
    import shutil

    project = args.project or os.getcwd()

    # Resolved BEFORE anything is claimed. `claude` missing from PATH is the one
    # likely failure on this path, and discovering it after the POST would mean
    # the handoff is already consumed for a session that can never start.
    if shutil.which("claude") is None:
        print("bridge resume: claude is not on PATH; nothing was claimed",
              file=sys.stderr)
        return 1

    query = urllib.parse.urlencode({"project_path": project})
    try:
        status, body = _request("GET", f"{_base(cfg)}/api/handoffs?{query}")
    except Exception as exc:  # noqa: BLE001 - refused, timed out, DNS, anything
        print(f"bridge resume: panel unreachable "
              f"({type(exc).__name__}: {exc}); nothing was resumed",
              file=sys.stderr)
        return 1
    if not 200 <= status < 300:
        print(f"bridge resume: server returned {status}{_detail(body)}",
              file=sys.stderr)
        return 1

    handoffs = body or []
    if not handoffs:
        print(f"bridge resume: nothing queued for {project}", file=sys.stderr)
        return 2
    h = handoffs[0]  # newest first, per `store.queued_handoffs`

    payload = {
        "project_path": project,
        "mode": "exec",
        "handoff_id": h["id"],
        # The authoring session's suggestions are the default -- which is what
        # `suggested_model`/`suggested_effort` were captured for in the first
        # place. An explicit flag still wins.
        "model": args.model or h.get("suggested_model"),
        "effort": args.effort or h.get("suggested_effort"),
        "permission_mode": args.permission_mode,
    }
    try:
        status, body = _request("POST", f"{_base(cfg)}/api/launch", payload)
    except Exception as exc:  # noqa: BLE001
        print(f"bridge resume: panel unreachable "
              f"({type(exc).__name__}: {exc}); nothing was resumed",
              file=sys.stderr)
        return 1
    if not 200 <= status < 300:
        print(f"bridge resume: server returned {status}{_detail(body)}",
              file=sys.stderr)
        return 1

    result = body or {}
    if result.get("outcome") != "started":
        print(f"bridge resume: {result.get('error') or 'nothing was resumed'}",
              file=sys.stderr)
        return 1

    # Past this point the handoff is CONSUMED, so every remaining failure has to
    # put the prompt somewhere the user can still reach it -- the same
    # last-resort contract `handoff` applies when spooling itself fails.
    prompt = result.get("prompt") or h.get("next_prompt") or ""
    argv = result.get("argv") or []
    if result.get("note"):
        # Same dropped-note hole as `cmd_launch`, but here every later line
        # is either this banner, the invalid-argv refusal below, or the exec
        # itself -- so a consumed-but-unjournalled handoff would otherwise
        # resume (or be refused) in total silence about the resurrection
        # risk it now carries. Before the pin check below, so the refused
        # path says it too: on that path nothing execs, and this stderr line
        # is the only place the note could ever appear.
        print(f"bridge resume: note: {result['note']}", file=sys.stderr)
    # The argv[0] pin: argv[0] must BE this machine's `claude` (`which`),
    # realpath-equal -- not merely an executable file named `claude`, which
    # a port-squatter impersonating the panel could plant anywhere and have
    # `execv` run in the user's terminal. realpath on both sides so a
    # symlink to the real binary passes and a bare "claude" (resolved
    # against the caller's PATH, which the panel cannot see) does not. The
    # handoff is already consumed, so a mismatch refuses with the
    # prompt-follows contract, never losing it.
    _pinned = shutil.which("claude")
    if (not argv or not isinstance(argv[0], str)
            or _pinned is None
            or os.path.realpath(argv[0]) != os.path.realpath(_pinned)):
        print(f"bridge resume: the panel returned an argv whose executable is "
              f"not this machine's claude: {argv[:1]}\n"
              f"bridge resume: the handoff was already consumed, so the prompt "
              f"follows and is not lost:\n{prompt}", file=sys.stderr)
        return 1
    # Shape legs (the pin proved identity, but the argv must still be a
    # well-formed list of strings pointing at an executable file).
    # NOTE: there is deliberately no basename leg -- a pin-passing symlink
    # whose own name is not `claude` is the real binary and must exec.
    if not (isinstance(argv, list) and len(argv) >= 2
            and all(isinstance(a, str) for a in argv)
            and os.access(argv[0], os.X_OK)):
        print(f"bridge resume: the panel returned an argv this command will "
              f"not exec: {argv[:1]}\n"
              f"bridge resume: the handoff was already consumed, so the prompt "
              f"follows and is not lost:\n{prompt}", file=sys.stderr)
        return 1
    summary = h.get("summary") or "no summary"
    print(f"bridge: resuming handoff {h['id']} ({summary})", file=sys.stderr)
    try:
        os.execv(argv[0], argv)
    except OSError as exc:
        print(f"bridge resume: exec failed ({exc}); the handoff was already "
              f"consumed, so the prompt follows and is not lost:\n{prompt}",
              file=sys.stderr)
        return 1
    # Unreachable: `execv` either replaces this process or raises. Present so a
    # reader does not have to prove that to themselves.
    return 0


def cmd_status(args, cfg) -> int:
    project = args.project or os.getcwd()
    # The spool count is local, so status still says something useful offline.
    pending = spool.pending_count(cfg.spool_dir)
    query = urllib.parse.urlencode({"project_path": project})
    try:
        status, body = _request("GET", f"{_base(cfg)}/api/handoff?{query}")
        panel = "up"
    except Exception:  # noqa: BLE001
        status, body, panel = None, None, "down"

    from bridge import update
    _sha = update.installed_sha()
    print(f"version: {__version__}")
    print(f"build:   {(_sha[:12] if _sha else 'dev')} ({update.install_method()})")
    print(f"project: {project}")
    print(f"panel:   {panel} ({_base(cfg)})")
    print(f"spooled: {pending} awaiting drain")
    if panel == "up":
        if status == 204 or not body:
            print("queued:  nothing")
        else:
            summary = body.get("summary") or "(no summary)"
            print(f"queued:  {summary}")
    return 0


def cmd_open(args, cfg) -> int:
    # Opens the BOOTSTRAP URL, not the bare panel: a fresh browser has no
    # cookie, and the bare URL would land on the sign-in page with no way
    # forward. The token rides the fragment the panel's exchange consumes.
    url = _bootstrap_url(cfg)
    try:
        subprocess.run(["/usr/bin/open", url], check=False)
    except OSError as exc:
        print(f"bridge open: {exc}; the panel is at {url}", file=sys.stderr)
        return 1
    return 0


def _bootstrap_url(cfg) -> str:
    """The one-time sign-in URL, token in the FRAGMENT (never sent to the
    server as a query, so access logs cannot record it). Shared by
    `bridge auth-url`'s print and `--open`."""
    token = auth_token_mod.read_or_create_token()
    return f"{_base(cfg)}/bootstrap#{token}"


def cmd_auth_url(args, cfg) -> int:
    """Print (and optionally open) the bootstrap URL.

    The recovery path for an expired cookie: the sign-in page names this
    command instead of printing the token, so recovering never means
    spelunking `~/.bridge/` by hand. The URL is printed to STDOUT (it is the
    command's whole output, like `bridge next`'s prompt) and nothing else is
    written there."""
    url = _bootstrap_url(cfg)
    if getattr(args, "open", False):
        try:
            subprocess.run(["/usr/bin/open", url], check=False)
        except OSError as exc:
            print(f"bridge auth-url: {exc}", file=sys.stderr)
            return 1
    print(url)
    return 0


def cmd_update(args, cfg) -> int:
    """Resolve the SHA the check surfaced (or the remote HEAD) and install it.

    Prints to stderr like `handoff`/`launch`: nothing parses this stdout."""
    from bridge import update

    # The one-shot `dev.bridge.updater` LaunchAgent invokes
    # `bridge update --sha <sha> --via-launchagent`. That flag selects the
    # panel-side flow (`run_update_via_launchagent`): reinstall, re-bootstrap the
    # panel plist from the new interpreter path so launchd relaunches the NEW
    # code, and write the reconnect-state file the banner polls. Plain
    # `run_update` below reinstalls but never restarts, so a managed panel would
    # keep serving the old code -- which is the whole reason this mode is
    # separate. Terminal `bridge update` (no flag) stays in-process on purpose:
    # it is not the live panel process, it is not the one-click critical path,
    # and the running LaunchAgent (if any) is restarted only by the async
    # endpoint or a manual relaunch.
    if getattr(args, "via_launchagent", False):
        if not getattr(args, "sha", None):
            print("bridge update: --via-launchagent requires --sha", file=sys.stderr)
            return 2
        result = update.run_update_via_launchagent(args.sha)
        if result.ok:
            print(f"bridge: updated to {args.sha[:12]} (log: {result.log_path})",
                  file=sys.stderr)
            return 0
        print(f"bridge update: FAILED: {result.error} (log: {result.log_path})",
              file=sys.stderr)
        return 1

    installed = update.installed_sha()
    # Honor a pinned `--sha` directly and skip both the panel query and the
    # network resolve, but still refuse a no-op below.
    target = getattr(args, "sha", None)
    # Prefer the SHA the panel already surfaced so the CLI and button install the
    # SAME commit; fall back to a fresh resolve when the panel is down.
    if target is None:
        try:
            status, body = _request("GET", f"{_base(cfg)}/api/diagnostics")
            if 200 <= status < 300 and isinstance(body, dict):
                upd = body.get("update") or {}
                if upd.get("state") == "behind" and upd.get("latest_sha"):
                    target = upd["latest_sha"]
        except Exception:  # noqa: BLE001 - panel down is fine; resolve directly
            pass
    if target is None:
        target = update.resolve_remote_sha()
    if target is None:
        print("bridge update: could not determine the latest commit "
              "(network error?); nothing was changed", file=sys.stderr)
        return 1
    if target == installed:
        print(f"bridge update: already up to date ({target[:12]})",
              file=sys.stderr)
        return 0

    print(f"bridge update: {(installed or 'dev')[:12]} -> {target[:12]} ...",
          file=sys.stderr)
    result = update.run_update(target)
    if result.ok:
        print(f"bridge: updated to {target[:12]} (log: {result.log_path})",
              file=sys.stderr)
        return 0
    print(f"bridge update: FAILED: {result.error} (log: {result.log_path})",
          file=sys.stderr)
    return 1


def cmd_diagnose(args, cfg) -> int:
    """A read-only snapshot for a bug report: versions, resolved config, the
    LaunchAgent's state and the tail of the serve log. Imported lazily so the
    handoff path never pays for `platform`/`subprocess` it does not use."""
    from bridge import diagnose

    print(diagnose.render(cfg, log_lines=args.lines))
    return 0


class _VersionAction(argparse.Action):
    """`--version`, resolved only when it is asked for.

    It carries the build SHA and install method so a bug report names the exact
    commit, and working out the method spawns `uv tool dir`. Every command
    builds this parser -- `handoff` and `next` included -- so computing the
    string up front, as argparse's own `version` action requires, made the
    end-of-session path pay for a subprocess and `bridge.update`'s imports.
    """

    def __init__(self, option_strings, dest=argparse.SUPPRESS,
                 default=argparse.SUPPRESS, help="show the version and exit"):
        super().__init__(option_strings, dest=dest, default=default, nargs=0,
                         help=help)

    def __call__(self, parser, namespace, values, option_string=None):
        from bridge import update

        sha = update.installed_sha()
        print(f"bridge {__version__} "
              f"({sha[:12] if sha else 'dev'} {update.install_method()})")
        parser.exit()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="bridge",
        description="Bridge: a local control panel and CLI for Claude Code projects.",
    )
    parser.add_argument("--version", action=_VersionAction)
    sub = parser.add_subparsers(dest="cmd")

    h = sub.add_parser("handoff", help="record a next-session prompt")
    h.add_argument("--summary")
    h.add_argument("--prompt-file", required=True,
                   help="path to the prompt, or - for stdin")
    h.add_argument("--project")
    h.add_argument("--session-id")
    h.add_argument("--model")
    h.add_argument("--effort")
    h.add_argument("--closes",
                   help="the handoff id this session continues; see "
                        "`bridge origin`")
    h.add_argument("--outcome", choices=("done", "partial", "dropped"),
                   help="what became of the handoff named by --closes")
    h.add_argument("--kind", choices=("next", "blocked", "parked"),
                   default="next",
                   help="next: the real continuation (default); blocked: needs "
                        "a human first; parked: deliberately deferred")

    la = sub.add_parser("launch", help="launch the queued prompt as a session")
    la.add_argument("--project")
    la.add_argument("--mode", choices=("terminal", "background"),
                    default="terminal")
    la.add_argument("--model")
    la.add_argument("--effort")
    # Choices restated rather than imported: this module never imports
    # `bridge.launcher` (the server is the only process that spawns), and the
    # server revalidates against `launcher.PERMISSION_MODES` regardless, so the
    # duplication buys a local `--help` without weakening the real gate.
    la.add_argument("--permission-mode",
                    choices=("acceptEdits", "auto", "bypassPermissions",
                             "manual", "dontAsk", "plan"))
    la.add_argument("--dangerously-skip-permissions", action="store_true",
                    help="alias for --permission-mode bypassPermissions")
    la.add_argument("--prompt-file",
                    help="path to a prompt, or - for stdin; optional -- with "
                         "neither this nor --handoff, launches the project's "
                         "sole queued handoff, or lists choices if several")
    la.add_argument("--handoff",
                    help="launch this queued handoff by id")

    r = sub.add_parser(
        "resume",
        help="run this project's newest queued handoff in this terminal",
    )
    r.add_argument("--project")
    r.add_argument("--model")
    r.add_argument("--effort")
    # Restated rather than imported, exactly as `launch`'s copy is, and gated
    # again server-side against `launcher.PERMISSION_MODES`.
    r.add_argument("--permission-mode",
                   choices=("acceptEdits", "auto", "bypassPermissions",
                            "manual", "dontAsk", "plan"))

    o = sub.add_parser(
        "origin",
        help="print the id of the handoff this session was launched from",
    )
    o.add_argument("--session-id",
                   help="defaults to $CLAUDE_CODE_SESSION_ID")

    n = sub.add_parser("next", help="print the queued prompt to stdout")
    n.add_argument("--project")

    s = sub.add_parser("status", help="show panel and handoff state")
    s.add_argument("--project")

    up = sub.add_parser("update", help="update Bridge to the latest main HEAD")
    up.add_argument("--sha", help="install this exact commit (used by the "
                                  "one-shot LaunchAgent updater)")
    # Hidden: the one-shot updater LaunchAgent passes this to select the
    # panel-side flow (install + re-bootstrap the panel plist + write the
    # reconnect-state file) instead of a plain in-process reinstall.
    up.add_argument("--via-launchagent", action="store_true",
                    help=argparse.SUPPRESS)

    d = sub.add_parser("diagnose",
                       help="print a read-only diagnostics snapshot")
    d.add_argument("--lines", type=int, default=40,
                   help="how many trailing lines of serve.log to show")

    sub.add_parser("open", help="open the panel in a browser")

    au = sub.add_parser(
        "auth-url", help="print the one-time sign-in URL for this browser")
    au.add_argument("--open", action="store_true",
                    help="also open it in the default browser")

    su = sub.add_parser("setup", help="interactive first-time setup")
    su.add_argument("--launchd-only", action="store_true",
                    help="regenerate and reinstall only the LaunchAgent plist")
    su.add_argument("--uninstall", action="store_true",
                    help="remove the LaunchAgent and optionally ~/.bridge/")

    # Accepted here so `bridge index` and `bridge serve` work, but handled by
    # bridge.__main__ and imported lazily: those open the database, and this
    # module must not.
    lazy_help = {
        "index": "scan Claude Code transcripts into the database",
        "serve": "start the panel (blocks; Ctrl-C to stop)",
        "backfill": "import stray HANDOFF.md / NEXT-SESSION.md files",
    }
    for name in ("index", "serve", "backfill"):
        p = sub.add_parser(name, help=lazy_help[name])
        p.add_argument("--projects-dir")
        p.add_argument("--db")
        p.add_argument("--spool-dir")
        if name == "backfill":
            p.add_argument("--write", action="store_true")
            p.add_argument("--dry-run", action="store_true")
    return parser


HANDLERS = {
    "handoff": cmd_handoff,
    "launch": cmd_launch,
    "resume": cmd_resume,
    "origin": cmd_origin,
    "next": cmd_next,
    "status": cmd_status,
    "update": cmd_update,
    "diagnose": cmd_diagnose,
    "open": cmd_open,
    "auth-url": cmd_auth_url,
}


def _run_setup(args) -> int:
    from bridge.setup import run_launchd_only, run_setup, run_uninstall

    if args.uninstall:
        return run_uninstall()
    if args.launchd_only:
        return run_launchd_only()
    return run_setup()


def main(argv: list[str] | None = None) -> int:
    configure_logging()
    parser = build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return exc.code if isinstance(exc.code, int) else 2

    if args.cmd in ("index", "serve", "backfill"):
        # Lazy: importing this pulls in sqlite3 and the store, and the handoff
        # path must stay free of both.
        from bridge.__main__ import run_db_command

        return run_db_command(argv)

    handler = HANDLERS.get(args.cmd)
    if handler is None:
        if args.cmd == "setup":
            return _run_setup(args)
        parser.print_usage(sys.stderr)
        return 2
    # `ConfigError` already says exactly what is wrong (which key, which file,
    # what was found). Letting it propagate turned `BRIDGE_PORT=oops bridge
    # status` -- a plain typo, and the first thing a new user does after reading
    # the env-var table -- into a twelve-frame traceback that reads like a crash
    # in Bridge rather than a mistake in the shell.
    try:
        cfg = load()
    except ConfigError as exc:
        print(f"bridge: {exc}", file=sys.stderr)
        return 2
    return handler(args, cfg)


if __name__ == "__main__":
    raise SystemExit(main())
