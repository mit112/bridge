"""Tests for the `bridge` CLI.

The headline property — `bridge handoff` exits zero when the panel is down — is
tested against a genuinely closed TCP port in a real subprocess. A mocked
transport would prove only that the mock raises what the test told it to.
"""

import json
import socket
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

from bridge import cli, spool
from bridge.config import load

DEMO = "/Users/you/dev/demo"
HOSTILE = (
    'quotes " backticks `whoami` $(echo pwned) ${HOME}\n'
    "newlines and a tab\there\némoji 🌉 <script>\n"
)


def closed_port() -> int:
    """A port with nothing listening, verified rather than assumed."""
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    probe = socket.socket()
    probe.settimeout(0.25)
    assert probe.connect_ex(("127.0.0.1", port)) != 0, f"port {port} is open"
    probe.close()
    return port


@pytest.fixture
def fake_server():
    """A real HTTP server on a real port, with a settable status code.

    `/api/handoffs` (plural, by-path list) and `/api/handoff` (singular) are
    routed separately so a test can assert both that the right GET happened
    and what the POST body carried, rather than one stub answering for both.
    """
    state = {"code": 201, "get_body": None, "posts": [], "gets": [],
             "post_headers": [], "get_headers": [], "probe_body": None,
             "post_body": {"id": "server-side"},
             "handoffs_body": [{"id": "auto-handoff", "summary": "auto-picked"}]}

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            length = int(self.headers.get("Content-Length", 0))
            raw = self.rfile.read(length) or b"{}"
            if self.path.split("?", 1)[0] == "/api/auth-probe":
                # Verify-then-send probe: answer with a CORRECT HMAC unless a
                # test overrode `probe_body` (the squatter case).
                if state["probe_body"] is not None:
                    body = state["probe_body"]
                else:
                    import bridge.auth as _auth

                    nonce = json.loads(raw).get("nonce", "")
                    token = _auth.read_or_create_token()
                    body = {"hmac": _auth.probe_hmac(token, nonce)}
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(json.dumps(body).encode())
                return
            state["post_headers"].append(dict(self.headers))
            state["posts"].append(json.loads(raw))
            self.send_response(state["code"])
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps(state["post_body"]).encode())

        def do_GET(self):
            path = self.path.split("?", 1)[0]
            state["get_headers"].append(dict(self.headers))
            state["gets"].append(path)
            if path == "/api/handoffs":
                # Contract: always 200 with a list, never 204, even when empty.
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(json.dumps(state["handoffs_body"]).encode())
                return
            body = state["get_body"]
            self.send_response(200 if body is not None else 204)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            if body is not None:
                self.wfile.write(json.dumps(body).encode())

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    state["port"] = server.server_address[1]
    yield state
    server.shutdown()
    server.server_close()


def cfg_for(tmp_path, port):
    return load({
        "db_path": tmp_path / "cli.db",
        "spool_dir": tmp_path / "spool",
        "launches_dir": tmp_path / "launches",
        "port": port,
    })


def run_handoff(monkeypatch, tmp_path, port, prompt=HOSTILE, argv=None):
    cfg = cfg_for(tmp_path, port)
    monkeypatch.setattr(cli, "load", lambda overrides=None: cfg)
    monkeypatch.setattr(sys, "stdin", __import__("io").StringIO(prompt))
    code = cli.main(argv or [
        "handoff", "--summary", "a summary", "--prompt-file", "-",
        "--project", DEMO, "--session-id", "sess-1",
    ])
    return code, cfg


# --- the property the whole phase rests on -----------------------------------


def test_handoff_exits_zero_and_spools_against_a_genuinely_closed_port(tmp_path):
    """A session must never fail because the panel is down.

    Run as a real subprocess against a real closed port, with HOME relocated so
    the spool lands in tmp_path.
    """
    port = closed_port()
    home = tmp_path / "home"
    home.mkdir()
    prompt = HOSTILE + "padding " * 2000

    proc = subprocess.run(
        [sys.executable, "-m", "bridge", "handoff", "--summary", "s",
         "--prompt-file", "-", "--project", DEMO, "--session-id", "sess-1"],
        input=prompt, capture_output=True, text=True,
        cwd=str(tmp_path),
        env={"HOME": str(home), "PATH": "/usr/bin:/bin",
             "BRIDGE_PORT": str(port), "PYTHONDONTWRITEBYTECODE": "1"},
    )

    assert proc.returncode == 0, f"stderr:\n{proc.stderr}"
    spooled = list((home / ".bridge" / "spool").glob("*.json"))
    assert len(spooled) == 1, f"expected one spool file, got {spooled}"
    record = json.loads(spooled[0].read_text())
    assert record["next_prompt"] == prompt
    assert record["project_path"] == DEMO
    assert record["source_session_id"] == "sess-1"
    assert record["status"] == "queued"
    assert "spooled to" in proc.stderr


def test_a_500_from_the_server_also_spools_and_exits_zero(monkeypatch, tmp_path,
                                                          fake_server):
    """Catching only connection errors would drop the prompt on a 5xx."""
    fake_server["code"] = 500
    code, cfg = run_handoff(monkeypatch, tmp_path, fake_server["port"])
    assert code == 0
    assert spool.pending_count(cfg.spool_dir) == 1


def test_a_4xx_is_rejected_not_spooled_and_still_exits_zero(
    monkeypatch, tmp_path, fake_server, capsys
):
    """A refusal is not a retry.

    Spooling a payload the server understood and rejected only re-POSTs the
    same bytes at every boot, forever, with the poison pill at the head of the
    queue. The prompt is still written down -- under `rejected/`, which nothing
    drains -- and the server's own words reach stderr, which the session's
    transcript keeps. Exit stays zero: a session must never fail over Bridge.
    """
    fake_server["code"] = 422
    fake_server["post_body"] = {"detail": "next_prompt: field required"}

    code, cfg = run_handoff(monkeypatch, tmp_path, fake_server["port"])

    assert code == 0
    assert spool.pending_count(cfg.spool_dir) == 0
    rejected = list((cfg.spool_dir / "rejected").glob("*.json"))
    assert len(rejected) == 1
    assert json.loads(rejected[0].read_text())["next_prompt"] == HOSTILE
    err = capsys.readouterr().err
    assert "REFUSED" in err
    assert "next_prompt: field required" in err


def test_a_4xx_with_a_list_detail_still_reaches_stderr(
    monkeypatch, tmp_path, fake_server, capsys
):
    """422 is the likeliest refusal and pydantic's `detail` is a LIST, so the
    string-only rendering `bridge launch` uses would have printed nothing."""
    fake_server["code"] = 422
    fake_server["post_body"] = {"detail": [{"loc": ["body", "id"], "msg": "bad id"}]}

    run_handoff(monkeypatch, tmp_path, fake_server["port"])

    assert "bad id" in capsys.readouterr().err


def test_a_2xx_does_not_spool(monkeypatch, tmp_path, fake_server):
    """An accepted handoff must not leave an outbox file behind for a drain to
    re-ingest; the server journals it instead."""
    fake_server["code"] = 201
    code, cfg = run_handoff(monkeypatch, tmp_path, fake_server["port"])
    assert code == 0
    assert spool.pending_count(cfg.spool_dir) == 0
    assert fake_server["posts"][0]["next_prompt"] == HOSTILE
    assert fake_server["posts"][0]["session_id"] == "sess-1"


def test_an_empty_prompt_is_a_usage_error_not_a_silent_success(monkeypatch, tmp_path):
    """Exiting zero here would report success for a handoff recording nothing."""
    code, cfg = run_handoff(monkeypatch, tmp_path, closed_port(), prompt="   \n")
    assert code == 2
    assert spool.pending_count(cfg.spool_dir) == 0


# --- bridge next -------------------------------------------------------------


def test_next_prints_exactly_the_prompt_and_nothing_else(monkeypatch, tmp_path,
                                                         fake_server, capsys):
    """`claude "$(bridge next)"` must not receive a banner or a log line."""
    prompt = HOSTILE + "carry on"
    fake_server["get_body"] = {"id": "h1", "next_prompt": prompt}
    cfg = cfg_for(tmp_path, fake_server["port"])
    monkeypatch.setattr(cli, "load", lambda overrides=None: cfg)

    code = cli.main(["next", "--project", DEMO])

    out = capsys.readouterr()
    assert code == 0
    assert out.out == prompt, "stdout must be the prompt byte for byte"


def test_next_with_nothing_queued_exits_nonzero_and_prints_nothing(
    monkeypatch, tmp_path, fake_server, capsys
):
    """Exit zero here and `claude "$(bridge next)"` opens an empty session."""
    fake_server["get_body"] = None  # 204
    cfg = cfg_for(tmp_path, fake_server["port"])
    monkeypatch.setattr(cli, "load", lambda overrides=None: cfg)

    code = cli.main(["next", "--project", DEMO])

    out = capsys.readouterr()
    assert code != 0
    assert out.out == ""
    assert "nothing queued" in out.err


def test_next_with_the_panel_down_exits_nonzero_and_prints_nothing(
    monkeypatch, tmp_path, capsys
):
    cfg = cfg_for(tmp_path, closed_port())
    monkeypatch.setattr(cli, "load", lambda overrides=None: cfg)
    code = cli.main(["next", "--project", DEMO])
    out = capsys.readouterr()
    assert code != 0
    assert out.out == ""


# --- Phase 3: the launcher ---------------------------------------------------


def run_launch(monkeypatch, tmp_path, port, argv=None, prompt=None):
    cfg = cfg_for(tmp_path, port)
    monkeypatch.setattr(cli, "load", lambda overrides=None: cfg)
    if prompt is not None:
        monkeypatch.setattr(sys, "stdin", __import__("io").StringIO(prompt))
    code = cli.main(argv or ["launch", "--project", DEMO])
    return code, cfg


def started(**extra):
    """What `POST /api/launch` returns for a launch that started."""
    return {"outcome": "started", "session_id": "1234", "launch_id": "l-1", **extra}


def test_launch_exits_one_where_handoff_exits_zero_on_the_same_closed_port(tmp_path):
    """The two commands are deliberately asymmetric, so they are asserted together.

    Same closed port, same HOME, same subprocess machinery: the only difference is
    the subcommand. `handoff` must survive a dead panel because it is holding the
    only copy of something. `launch` must not, because a launch that did not
    happen has lost nothing and a launch deferred to some later boot is worse
    than one that never fired.

    `--handoff` is passed so `launch` reaches the POST (and its unreachable
    handling) directly rather than failing earlier at the GET this task added;
    that GET's own panel-down handling has its own coverage above.
    """
    port = closed_port()
    home = tmp_path / "home"
    home.mkdir()
    env = {"HOME": str(home), "PATH": "/usr/bin:/bin",
           "BRIDGE_PORT": str(port), "PYTHONDONTWRITEBYTECODE": "1"}

    def run(argv, stdin=""):
        return subprocess.run(
            [sys.executable, "-m", "bridge", *argv],
            input=stdin, capture_output=True, text=True,
            cwd=str(tmp_path), env=env,
        )

    launch = run(["launch", "--project", DEMO, "--handoff", "h1"])
    handoff = run(["handoff", "--prompt-file", "-", "--project", DEMO], HOSTILE)

    assert (launch.returncode, handoff.returncode) == (1, 0), (
        "launch must fail loudly and handoff must not fail at all\n"
        f"launch stderr:\n{launch.stderr}\nhandoff stderr:\n{handoff.stderr}"
    )
    assert launch.stdout == ""
    assert "panel unreachable" in launch.stderr


def test_launch_with_neither_flag_and_the_panel_down_exits_one_and_posts_nothing(
    tmp_path
):
    """With no `--prompt-file` and no `--handoff`, target resolution GETs
    `/api/handoffs` before ever reaching the POST this task's other tests
    exercise directly; a genuinely closed port covers that GET's own
    unreachable handling, on a real socket rather than a mocked transport."""
    port = closed_port()
    home = tmp_path / "home"
    home.mkdir()

    proc = subprocess.run(
        [sys.executable, "-m", "bridge", "launch", "--project", DEMO],
        input="", capture_output=True, text=True, cwd=str(tmp_path),
        env={"HOME": str(home), "PATH": "/usr/bin:/bin",
             "BRIDGE_PORT": str(port), "PYTHONDONTWRITEBYTECODE": "1"},
    )

    assert proc.returncode == 1, f"stderr:\n{proc.stderr}"
    assert proc.stdout == ""
    assert "panel unreachable" in proc.stderr
    # The one file a credential READ may leave is the token itself (created
    # by the read, 0600) -- it is credential state, not a queued launch a
    # boot drain could fire. Everything spooled/drained is still forbidden.
    left = [p for p in (home / ".bridge").rglob("*")
            if p.is_file() and p.name != "auth-token"]
    assert left == [], f"a failed launch left files behind: {left}"


def test_a_failed_launch_writes_no_spool_file(tmp_path):
    """A spooled launch would fire at an unpredictable later time. Nothing at all
    must be left behind that a drain could pick up.

    `--handoff` reaches the POST directly, same rationale as above."""
    port = closed_port()
    home = tmp_path / "home"
    home.mkdir()

    proc = subprocess.run(
        [sys.executable, "-m", "bridge", "launch", "--project", DEMO,
         "--handoff", "h1"],
        input="", capture_output=True, text=True, cwd=str(tmp_path),
        env={"HOME": str(home), "PATH": "/usr/bin:/bin",
             "BRIDGE_PORT": str(port), "PYTHONDONTWRITEBYTECODE": "1"},
    )

    assert proc.returncode == 1, f"stderr:\n{proc.stderr}"
    left = [p for p in (home / ".bridge").rglob("*")
            if p.is_file() and p.name != "auth-token"]
    assert left == [], f"a failed launch left files behind: {left}"


def test_launch_posts_the_project_mode_model_and_effort(monkeypatch, tmp_path,
                                                        fake_server):
    fake_server["code"] = 200
    fake_server["post_body"] = started()
    code, _ = run_launch(monkeypatch, tmp_path, fake_server["port"], argv=[
        "launch", "--project", DEMO, "--mode", "background",
        "--model", "opus", "--effort", "xhigh",
    ])
    assert code == 0
    posted = fake_server["posts"][0]
    assert posted["project_path"] == DEMO
    assert posted["mode"] == "background"
    assert posted["model"] == "opus"
    assert posted["effort"] == "xhigh"


def test_launch_with_a_prompt_file_overrides_the_queued_handoff(monkeypatch, tmp_path,
                                                                fake_server):
    """`--prompt-file -` is the escape hatch for launching something other than
    whatever the panel has queued."""
    fake_server["code"] = 200
    fake_server["post_body"] = started()
    code, _ = run_launch(
        monkeypatch, tmp_path, fake_server["port"],
        argv=["launch", "--project", DEMO, "--prompt-file", "-"],
        prompt=HOSTILE,
    )
    assert code == 0
    assert fake_server["posts"][0]["prompt"] == HOSTILE


def test_launching_an_empty_prompt_file_launches_nothing(monkeypatch, tmp_path,
                                                         fake_server):
    """Passing `--prompt-file` is explicit intent, so an empty one cannot fall
    through to the queued handoff the way omitting the flag does. Posting the
    whitespace would spawn a session with no instructions instead."""
    fake_server["code"] = 200
    fake_server["post_body"] = started()
    code, _ = run_launch(
        monkeypatch, tmp_path, fake_server["port"],
        argv=["launch", "--project", DEMO, "--prompt-file", "-"],
        prompt="   \n",
    )
    assert code == 2
    assert fake_server["posts"] == [], "an empty prompt was launched anyway"


def test_launch_without_a_prompt_file_sends_no_prompt_at_all(monkeypatch, tmp_path,
                                                             fake_server):
    """Asserted as an absence, because the client auto-picks the one queued
    handoff by id rather than reading (or round-tripping) its prompt: an
    empty-string prompt would look like a request to launch nothing, and
    echoing the queued prompt back would let the client launch text the panel
    no longer holds.

    This is also the regression test for the bug this task fixes: with no
    `--prompt-file` and no `--handoff`, the CLI used to POST a payload with
    neither key, which now 422s server-side. The fix is client-side: GET the
    project's queued handoffs first and post the one that comes back.
    """
    fake_server["code"] = 200
    fake_server["post_body"] = started()
    fake_server["handoffs_body"] = [{"id": "only-queued", "summary": "s"}]
    code, _ = run_launch(monkeypatch, tmp_path, fake_server["port"])
    assert code == 0
    assert "/api/handoffs" in fake_server["gets"]
    posted = fake_server["posts"][0]
    assert "prompt" not in posted, f"the CLI sent a prompt anyway: {posted}"
    assert posted["handoff_id"] == "only-queued"
    assert posted["mode"] == "terminal", "--mode defaults to terminal"


def test_launch_with_handoff_flag_posts_that_handoff_id_and_no_prompt(
    monkeypatch, tmp_path, fake_server
):
    """`--handoff <id>` is an explicit target, so it skips the GET entirely."""
    fake_server["code"] = 200
    fake_server["post_body"] = started()
    code, _ = run_launch(monkeypatch, tmp_path, fake_server["port"], argv=[
        "launch", "--project", DEMO, "--handoff", "h-explicit",
    ])
    assert code == 0
    assert "/api/handoffs" not in fake_server["gets"]
    posted = fake_server["posts"][0]
    assert posted["handoff_id"] == "h-explicit"
    assert "prompt" not in posted


def test_launch_with_nothing_queued_client_side_exits_two_and_posts_nothing(
    monkeypatch, tmp_path, fake_server, capsys
):
    """The server no longer auto-picks and no longer answers this case at all
    (Task 3 made it a 422), so the client must catch an empty project before
    ever POSTing."""
    fake_server["handoffs_body"] = []
    code, _ = run_launch(monkeypatch, tmp_path, fake_server["port"])
    out = capsys.readouterr()
    assert code == 2
    assert fake_server["posts"] == []
    assert "nothing queued" in out.err


def test_launch_with_multiple_queued_handoffs_lists_them_and_posts_nothing(
    monkeypatch, tmp_path, fake_server, capsys
):
    """Grabbing one at random would fire whichever happened to be newest
    instead of the one the caller meant, so a project with several queued
    handoffs must refuse and name them rather than guess."""
    fake_server["handoffs_body"] = [
        {"id": "h1", "summary": "first summary"},
        {"id": "h2", "summary": "second summary"},
    ]
    code, _ = run_launch(monkeypatch, tmp_path, fake_server["port"])
    out = capsys.readouterr()
    assert code == 2
    assert fake_server["posts"] == []
    assert "h1" in out.err and "first summary" in out.err
    assert "h2" in out.err and "second summary" in out.err
    assert "--handoff" in out.err


def test_launch_with_both_prompt_file_and_handoff_is_a_usage_error(
    monkeypatch, tmp_path, fake_server, capsys
):
    """Two explicit targets that might disagree is a user error worth naming,
    caught before any HTTP is attempted."""
    code, _ = run_launch(
        monkeypatch, tmp_path, fake_server["port"],
        argv=["launch", "--project", DEMO, "--prompt-file", "-",
              "--handoff", "h1"],
        prompt=HOSTILE,
    )
    out = capsys.readouterr()
    assert code == 2
    assert "pick one" in out.err
    assert fake_server["posts"] == []
    assert fake_server["gets"] == []


@pytest.mark.parametrize("code_and_body", [
    (409, {"detail": "spawn refused"}),
    (200, {"outcome": "failed", "error": "spawn failed",
           "session_id": None, "launch_id": "l-1"}),
], ids=["refused-outright", "reported-as-a-failed-outcome"])
def test_launch_that_reaches_the_server_and_fails_exits_nonzero_and_says_why(
    monkeypatch, tmp_path, fake_server, capsys, code_and_body
):
    """Matching `bridge next`: a launch that does not start is a non-zero exit
    with a message. `--handoff` is passed explicitly so this exercises the
    generic POST-failure handling on its own, independent of target
    resolution (covered separately above).

    Both shapes the API can express this in are covered — a refusal, and the
    200-with-`outcome='failed'` the panel needs in order to show the error beside
    the prompt — because either way the CLI must fail and must repeat the
    server's own words rather than inventing a guess.
    """
    fake_server["code"], fake_server["post_body"] = code_and_body
    code, _ = run_launch(monkeypatch, tmp_path, fake_server["port"], argv=[
        "launch", "--project", DEMO, "--handoff", "h1",
    ])
    out = capsys.readouterr()
    assert code == 1
    assert out.out == ""
    assert "spawn" in out.err


# --- structure ---------------------------------------------------------------


def test_the_cli_never_loads_a_database_module():
    """Asserted by observation, not by reading imports: the CLI must not reach
    the database even transitively. Deterministic, unlike a timing test.

    `bridge.launcher` is held to the same rule from Phase 3 on. The server is the
    sole spawner as well as the sole writer, so importing the launcher here would
    both slow the end-of-session path down and invite a future `bridge launch`
    that spawns client-side, leaving no `launches` row behind it.
    """
    probe = (
        "import bridge.cli, sys;"
        "print('sqlite3' in sys.modules, 'bridge.store' in sys.modules,"
        " 'bridge.launcher' in sys.modules)"
    )
    proc = subprocess.run(
        [sys.executable, "-c", probe], capture_output=True, text=True,
        env={"PATH": "/usr/bin:/bin", "PYTHONDONTWRITEBYTECODE": "1",
             "HOME": str(Path.home())},
    )
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip() == "False False False", (
        f"the CLI loaded a database or launcher module: {proc.stdout.strip()}"
    )


# --- Phase 4 Task 2: permission modes ----------------------------------------


def test_launch_posts_no_permission_mode_by_default(monkeypatch, tmp_path,
                                                    fake_server):
    """The default must be absent, not a benign-looking value."""
    fake_server["code"] = 200
    fake_server["post_body"] = started()
    code, _ = run_launch(monkeypatch, tmp_path, fake_server["port"], argv=[
        "launch", "--project", DEMO,
    ])
    assert code == 0
    assert fake_server["posts"][0]["permission_mode"] is None


def test_launch_posts_the_requested_permission_mode(monkeypatch, tmp_path,
                                                    fake_server):
    fake_server["code"] = 200
    fake_server["post_body"] = started()
    code, _ = run_launch(monkeypatch, tmp_path, fake_server["port"], argv=[
        "launch", "--project", DEMO, "--permission-mode", "plan",
    ])
    assert code == 0
    assert fake_server["posts"][0]["permission_mode"] == "plan"


def test_the_dangerous_alias_resolves_to_the_one_mode_it_means(monkeypatch,
                                                               tmp_path,
                                                               fake_server):
    """Spelled the way `claude` spells it so muscle memory transfers, but the
    wire carries the enum value -- there is no second code path for it."""
    fake_server["code"] = 200
    fake_server["post_body"] = started()
    code, _ = run_launch(monkeypatch, tmp_path, fake_server["port"], argv=[
        "launch", "--project", DEMO, "--dangerously-skip-permissions",
    ])
    assert code == 0
    assert fake_server["posts"][0]["permission_mode"] == "bypassPermissions"


def test_asking_for_two_contradictory_permission_modes_launches_nothing(
        monkeypatch, tmp_path, fake_server):
    """Silently picking a winner would run a session under a mode the user did
    not unambiguously ask for. Refuse instead, before anything is posted."""
    fake_server["code"] = 200
    fake_server["post_body"] = started()
    code, _ = run_launch(monkeypatch, tmp_path, fake_server["port"], argv=[
        "launch", "--project", DEMO, "--permission-mode", "plan",
        "--dangerously-skip-permissions",
    ])
    assert code == 2
    assert fake_server["posts"] == [], "a contradictory launch still posted"


def test_the_cli_refuses_a_mode_the_binary_does_not_accept(monkeypatch, tmp_path,
                                                           fake_server):
    """argparse rejects it locally, so `default` -- which belongs to
    settings.json's `permissions.defaultMode`, not to this flag -- cannot reach
    the server and fail the spawn."""
    code, _ = run_launch(monkeypatch, tmp_path, fake_server["port"], argv=[
        "launch", "--project", DEMO, "--permission-mode", "default",
    ])
    assert code != 0
    assert fake_server["posts"] == []


# --- `bridge resume`: the one command that becomes the session ---------------
#
# Everything else here asserts what got POSTed. These also have to assert what
# got EXEC'd, because that is where this command differs: `launch` hands off to
# the panel and returns, `resume` replaces itself with `claude`. `os.execv` is
# stubbed in every test below -- a real one would end the test run.


@pytest.fixture
def fake_claude_bin(tmp_path, monkeypatch):
    """A real executable really named `claude`, because the resume pin checks both.

    A stub returning a plausible-looking string would pass a test that asserts
    the argv and prove nothing about the guard, which is the only part of this
    command doing safety work.
    """
    exe = tmp_path / "claude"
    exe.write_text("#!/bin/sh\nexit 0\n")
    exe.chmod(0o755)
    monkeypatch.setattr("shutil.which", lambda name: str(exe) if name == "claude" else None)
    return exe


@pytest.fixture
def execs(monkeypatch):
    """Records `os.execv` instead of performing it."""
    calls = []
    monkeypatch.setattr(cli.os, "execv", lambda path, argv: calls.append((path, argv)))
    return calls


def run_resume(monkeypatch, tmp_path, port, argv=None):
    cfg = cfg_for(tmp_path, port)
    monkeypatch.setattr(cli, "load", lambda overrides=None: cfg)
    return cli.main(argv or ["resume", "--project", DEMO]), cfg


def test_resume_takes_the_newest_where_launch_refuses_to_choose(
    monkeypatch, tmp_path, fake_server, fake_claude_bin, execs
):
    """The whole reason this command exists. `launch` refuses a project with
    several queued handoffs and makes the caller name an id -- correct there,
    because it cannot know which one was meant. `resume` was asked for "the
    latest", so several queued is not an ambiguity: it is the normal case, and
    `queued_handoffs` already returns newest first."""
    fake_server["code"] = 200
    fake_server["handoffs_body"] = [
        {"id": "newest", "summary": "most recent"},
        {"id": "older", "summary": "earlier"},
    ]
    fake_server["post_body"] = started(
        argv=[str(fake_claude_bin), "--session-id", "x", "go"], prompt="go")

    code, _ = run_resume(monkeypatch, tmp_path, fake_server["port"])

    assert code == 0
    posted = fake_server["posts"][0]
    assert posted["handoff_id"] == "newest"
    assert posted["mode"] == "exec", "resume must never ask the panel to spawn"


def test_resume_execs_exactly_the_argv_the_panel_returned(
    monkeypatch, tmp_path, fake_server, fake_claude_bin, execs
):
    """The panel stays the authority on how a session is constructed; this
    process only becomes it. An argv assembled client-side would be a second
    place that decides what a launch runs."""
    argv = [str(fake_claude_bin), "--session-id",
            "0f9c2b1a-1111-4222-8333-444455556666", "--model", "opus", "go"]
    fake_server["code"] = 200
    fake_server["post_body"] = started(argv=argv, prompt="go")

    code, _ = run_resume(monkeypatch, tmp_path, fake_server["port"])

    assert code == 0
    assert execs == [(str(fake_claude_bin), argv)]


def test_resume_defaults_to_the_handoffs_suggestions_and_an_explicit_flag_wins(
    monkeypatch, tmp_path, fake_server, fake_claude_bin, execs
):
    """`suggested_model`/`suggested_effort` were captured for exactly this, and
    nothing read them on the CLI path before."""
    fake_server["code"] = 200
    fake_server["handoffs_body"] = [{"id": "h", "summary": "s",
                                     "suggested_model": "opus",
                                     "suggested_effort": "high"}]
    fake_server["post_body"] = started(argv=[str(fake_claude_bin), "go"],
                                       prompt="go")

    run_resume(monkeypatch, tmp_path, fake_server["port"])
    assert fake_server["posts"][0]["model"] == "opus"
    assert fake_server["posts"][0]["effort"] == "high"

    fake_server["posts"].clear()
    run_resume(monkeypatch, tmp_path, fake_server["port"],
               argv=["resume", "--project", DEMO, "--model", "sonnet"])
    assert fake_server["posts"][0]["model"] == "sonnet"
    assert fake_server["posts"][0]["effort"] == "high", "effort still defaults"


def test_resume_checks_claude_is_on_path_before_claiming_anything(
    monkeypatch, tmp_path, fake_server, capsys
):
    """Ordering, not just the refusal. Discovering a missing `claude` AFTER the
    POST would leave the handoff consumed for a session that can never start,
    so the check has to happen before a single request goes out."""
    monkeypatch.setattr("shutil.which", lambda name: None)

    code, _ = run_resume(monkeypatch, tmp_path, fake_server["port"])

    assert code == 1
    assert fake_server["posts"] == [], "it claimed a handoff it could not run"
    assert fake_server["gets"] == [], "it did not even need to ask"
    assert "not on PATH" in capsys.readouterr().err


def test_launch_prints_the_panels_note_instead_of_dropping_it(
    monkeypatch, tmp_path, fake_server, capsys
):
    """`note` reaches the JSON response but nothing read it, so a launch that
    consumed its handoff without journalling that consumption announced
    exactly like a durable one. Repeating it is the surfacing -- still a
    success exit, because the session did start."""
    note = ("status journal failed: OSError('disk full'); the consumed status "
            "was NOT journalled — if the database is lost this already-run "
            "prompt may reappear as queued")
    fake_server["code"] = 200
    fake_server["post_body"] = started(note=note)
    code, _ = run_launch(monkeypatch, tmp_path, fake_server["port"], argv=[
        "launch", "--project", DEMO, "--handoff", "h1",
    ])
    out = capsys.readouterr()
    assert code == 0
    assert "bridge launch: note: " in out.err
    assert note in out.err


def test_resume_prints_the_panels_note_before_it_execs(
    monkeypatch, tmp_path, fake_server, fake_claude_bin, execs, capsys
):
    """The resume twin: every line after this point is the banner or the
    exec itself, so a dropped note would resume in silence about the
    resurrection risk the handoff now carries."""
    note = ("status journal failed: OSError('disk full'); the consumed status "
            "was NOT journalled — if the database is lost this already-run "
            "prompt may reappear as queued")
    fake_server["code"] = 200
    fake_server["post_body"] = started(
        argv=[str(fake_claude_bin), "--session-id", "x", "go"], prompt="go",
        note=note)
    code, _ = run_resume(monkeypatch, tmp_path, fake_server["port"])
    out = capsys.readouterr()
    assert code == 0
    assert execs == [(str(fake_claude_bin),
                      [str(fake_claude_bin), "--session-id", "x", "go"])]
    assert "resuming handoff" in out.err
    assert "bridge resume: note: " in out.err
    assert note in out.err


def test_resume_will_not_exec_an_argv_that_is_not_claude(
    monkeypatch, tmp_path, fake_server, fake_claude_bin, execs, capsys
):
    """The guard, tested against something that would otherwise run. By this
    point the handoff is consumed, so refusing has to also put the prompt where
    the user can still reach it -- the same last-resort contract `handoff`
    applies when spooling fails."""
    fake_server["code"] = 200
    fake_server["post_body"] = started(argv=["/bin/sh", "-c", "echo pwned"],
                                       prompt="the prompt that must survive")

    code, _ = run_resume(monkeypatch, tmp_path, fake_server["port"])

    assert code == 1
    assert execs == [], "it exec'd something that was not claude"
    assert "the prompt that must survive" in capsys.readouterr().err


def test_resume_refuses_a_pin_passing_argv_with_no_arguments(
    monkeypatch, tmp_path, fake_server, fake_claude_bin, execs, capsys
):
    """The shape-leg twin: argv[0] IS the pinned binary (the fixture's
    `which("claude")`), so the realpath pin passes -- but argv has no
    arguments (`len < 2`), and the shape leg after the pin must still
    refuse. Without this test the shape-leg mutant in
    `tools/mutations/resume-exec.json` is unobservable: the `/bin/sh` case
    above is refused by the pin first and never reaches the shape leg.
    Under that mutant the len-1 argv passes shape, `execv` is called, and
    `execs == []` below fails."""
    fake_server["code"] = 200
    fake_server["post_body"] = started(
        argv=[str(fake_claude_bin)],
        prompt="the prompt must survive the shape refusal")

    code, _ = run_resume(monkeypatch, tmp_path, fake_server["port"])

    assert code == 1
    assert execs == [], "it exec'd a pin-passing argv with no arguments"
    assert "the prompt must survive the shape refusal" in capsys.readouterr().err


def test_resume_prints_the_panels_note_even_when_the_argv_is_refused(
    monkeypatch, tmp_path, fake_server, fake_claude_bin, execs, capsys
):
    """N1 twin of `test_resume_prints_the_panels_note_before_it_execs`: the
    consumed handoff's unjournalled note must survive the invalid-argv
    refusal too. The refusal message already prints the prompt, but the note
    names the durability that was lost -- and on this path nothing execs, so
    this stderr line is the only place it could ever appear."""
    note = ("status journal failed: OSError('disk full'); the consumed status "
            "was NOT journalled — if the database is lost this already-run "
            "prompt may reappear as queued")
    fake_server["code"] = 200
    fake_server["post_body"] = started(
        argv=["/bin/sh", "-c", "echo pwned"], prompt="the prompt that must survive",
        note=note)

    code, _ = run_resume(monkeypatch, tmp_path, fake_server["port"])

    assert code == 1
    assert execs == []
    out = capsys.readouterr().err
    assert "bridge resume: note: " in out
    assert note in out
    assert "the prompt that must survive" in out


def test_resume_with_nothing_queued_exits_two_and_posts_nothing(
    monkeypatch, tmp_path, fake_server, fake_claude_bin, execs, capsys
):
    fake_server["handoffs_body"] = []

    code, _ = run_resume(monkeypatch, tmp_path, fake_server["port"])

    assert code == 2
    assert fake_server["posts"] == []
    assert execs == []
    assert "nothing queued" in capsys.readouterr().err


def test_resume_exits_one_and_execs_nothing_when_the_panel_is_down(
    monkeypatch, tmp_path, fake_claude_bin, execs, capsys
):
    """Like `launch` and unlike `handoff`: loud, and never spooled. A resume
    that could not reach the panel has lost nothing."""
    code, cfg = run_resume(monkeypatch, tmp_path, closed_port())

    assert code == 1
    assert execs == []
    assert not list(Path(cfg.spool_dir).glob("*.json")) if Path(cfg.spool_dir).is_dir() else True


# --- the git fingerprint is captured where the repo actually is --------------


def git_repo(tmp_path) -> Path:
    """A real repo with one real commit. `_git_fingerprint` shells out to the
    real `git`, so a fake would test the parsing and none of the invocation."""
    repo = tmp_path / "repo"
    repo.mkdir()
    env = {"PATH": "/usr/bin:/bin", "HOME": str(tmp_path),
           "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@e",
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@e"}
    def git(*args):
        subprocess.run(["/usr/bin/git", *args], cwd=repo, env=env, check=True,
                       capture_output=True)
    git("init", "-q", "-b", "feat/x")
    (repo / "f.txt").write_text("hi\n")
    git("add", "f.txt")
    git("commit", "-qm", "first")
    return repo


def test_handoff_captures_the_branch_and_head_it_was_written_against(
    monkeypatch, tmp_path, fake_server
):
    """Captured client-side, in the project directory. The server cannot do
    this: a handoff routinely spools while the panel is down and drains hours
    later, when the repo is somewhere else entirely."""
    repo = git_repo(tmp_path)
    head = subprocess.run(["/usr/bin/git", "rev-parse", "HEAD"], cwd=repo,
                          capture_output=True, text=True).stdout.strip()

    run_handoff(monkeypatch, tmp_path, fake_server["port"], argv=[
        "handoff", "--summary", "s", "--prompt-file", "-", "--project", str(repo),
    ])

    posted = fake_server["posts"][0]
    assert posted["created_branch"] == "feat/x"
    assert posted["created_head"] == head
    assert posted["created_dirty"] == 0


def test_handoff_counts_uncommitted_files_at_capture_time(
    monkeypatch, tmp_path, fake_server
):
    repo = git_repo(tmp_path)
    (repo / "f.txt").write_text("changed\n")
    (repo / "new.txt").write_text("new\n")

    run_handoff(monkeypatch, tmp_path, fake_server["port"], argv=[
        "handoff", "--summary", "s", "--prompt-file", "-", "--project", str(repo),
    ])

    assert fake_server["posts"][0]["created_dirty"] == 2


def test_handoff_warns_loudly_when_the_panel_did_not_journal_it(
    monkeypatch, tmp_path, fake_server, capsys
):
    """A 201 with `journaled: false` means the row exists but nothing can
    rebuild it: `rebuild_if_empty` replays only `drained/` records, and the
    swallow in `post_handoff` means no file ever landed there.

    The CLI used to print the same plain "queued" line as the journalled
    case, so a session reported success for a capture a database loss would
    silently erase. It still exits zero -- a session must never fail because
    of Bridge, and the row IS queued and launchable -- but the line must
    replace "queued", not accompany it: `/handoff` treats a stderr claiming
    queued as Done, and this is not a durability that has been achieved.
    """
    fake_server["code"] = 201
    fake_server["post_body"] = {"id": "x", "project_id": 1, "journaled": False}
    code, _ = run_handoff(monkeypatch, tmp_path, fake_server["port"])
    out = capsys.readouterr()
    assert code == 0
    assert "queued for" not in out.err
    assert "not saved durably" in out.err
    assert "database reset could lose it" in out.err


def test_handoff_outside_a_git_repo_records_no_fingerprint_and_still_succeeds(
    monkeypatch, tmp_path, fake_server
):
    """Roughly half of all tracked project paths are not repos. None of them are
    a reason to fail a capture, and none of them may produce a fingerprint that
    `drift` would then compare against something."""
    plain = tmp_path / "not-a-repo"
    plain.mkdir()

    code, _ = run_handoff(monkeypatch, tmp_path, fake_server["port"], argv=[
        "handoff", "--summary", "s", "--prompt-file", "-", "--project", str(plain),
    ])

    assert code == 0
    posted = fake_server["posts"][0]
    assert posted["created_branch"] is None and posted["created_head"] is None


def test_the_fingerprint_probe_degrades_rather_than_raising(monkeypatch, tmp_path):
    """Asserted on `_git_fingerprint` directly, not through `cmd_handoff`.

    `cmd_handoff` wraps the call in a catch-all, so a probe that raised would
    still produce a successful capture -- and a test routed through it passes
    with this handler deleted, proving only that the outer net exists. The
    handler here is what keeps ONE failing git command from discarding the
    other three."""
    monkeypatch.setattr(cli, "GIT", "/nonexistent/git")
    repo = tmp_path / "anywhere"
    repo.mkdir()

    assert cli._git_fingerprint(str(repo)) == {}


def test_a_broken_git_never_fails_a_capture(monkeypatch, tmp_path, fake_server):
    """The whole point of the surrounding try/except. `bridge handoff` holds the
    only copy of something the session is about to throw away, so no probe may
    ever be the reason it does not get written down."""
    monkeypatch.setattr(cli, "GIT", "/nonexistent/git")

    code, _ = run_handoff(monkeypatch, tmp_path, fake_server["port"])

    assert code == 0
    assert fake_server["posts"][0]["created_head"] is None


# --- `bridge origin`: stdout is the id, and only the id ----------------------


def run_origin(monkeypatch, tmp_path, port, argv=None):
    cfg = cfg_for(tmp_path, port)
    monkeypatch.setattr(cli, "load", lambda overrides=None: cfg)
    return cli.main(argv or ["origin", "--session-id", "sess-abc"]), cfg


def test_origin_prints_exactly_the_id_on_stdout(monkeypatch, tmp_path,
                                                fake_server, capsys):
    """Meant to be substituted -- `--closes "$(bridge origin)"` -- so a banner
    on stdout ends up inside the value. Same discipline as `bridge next`."""
    fake_server["get_body"] = {"id": "h-parent", "summary": "Built the CLI"}

    code, _ = run_origin(monkeypatch, tmp_path, fake_server["port"])

    out = capsys.readouterr()
    assert code == 0
    assert out.out == "h-parent", f"stdout was not just the id: {out.out!r}"
    assert "Built the CLI" in out.err, "the human half still gets reported"


def test_origin_exits_one_with_empty_stdout_for_a_hand_started_session(
    monkeypatch, tmp_path, fake_server, capsys
):
    """The ordinary case. `$(bridge origin)` must come back empty rather than
    with an apology that would then be passed as a handoff id."""
    fake_server["get_body"] = None  # the stub answers 204

    code, _ = run_origin(monkeypatch, tmp_path, fake_server["port"])

    out = capsys.readouterr()
    assert code == 1
    assert out.out == ""


def test_origin_falls_back_to_the_session_id_in_the_environment(
    monkeypatch, tmp_path, fake_server, capsys
):
    """The skill runs inside a session that knows its own id only as
    `$CLAUDE_CODE_SESSION_ID`."""
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "sess-from-env")
    fake_server["get_body"] = {"id": "h1", "summary": "s"}

    run_origin(monkeypatch, tmp_path, fake_server["port"], argv=["origin"])

    # Discriminating on its own: with the fallback gone, `origin` with no
    # `--session-id` is a usage error that exits 2 and prints nothing.
    assert capsys.readouterr().out == "h1"


def test_origin_without_any_session_id_is_a_usage_error(
    monkeypatch, tmp_path, fake_server, capsys
):
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID", raising=False)

    code, _ = run_origin(monkeypatch, tmp_path, fake_server["port"],
                         argv=["origin"])

    assert code == 2
    assert fake_server["gets"] == []


def test_handoff_posts_the_thread_it_closes(monkeypatch, tmp_path, fake_server):
    """`--closes` and `--outcome` are what make a pile of prompts a history."""
    run_handoff(monkeypatch, tmp_path, fake_server["port"], argv=[
        "handoff", "--summary", "s", "--prompt-file", "-", "--project", DEMO,
        "--closes", "h-parent", "--outcome", "partial",
    ])

    posted = fake_server["posts"][0]
    assert posted["parent_handoff_id"] == "h-parent"
    assert posted["parent_outcome"] == "partial"


def test_an_unknown_outcome_is_rejected_before_anything_is_posted(
    monkeypatch, tmp_path, fake_server
):
    """argparse `choices` refuses locally, so a typo cannot reach the panel and
    cannot become a category nothing counts."""
    cfg = cfg_for(tmp_path, fake_server["port"])
    monkeypatch.setattr(cli, "load", lambda overrides=None: cfg)

    # `main` converts argparse's SystemExit into a return code rather than
    # letting it escape, so this asserts the code, not the exception.
    code = cli.main(["handoff", "--summary", "s", "--prompt-file", "-",
                     "--project", DEMO, "--closes", "p", "--outcome", "mostly"])

    assert code == 2
    assert fake_server["posts"] == []


# --- auth: header carriage and the 401/403 spool carve-out --------------------
#
# A 401 here means "this install's token file and the panel disagree" (a
# half-finished upgrade), not "this payload is bad". Parking such a payload in
# `rejected/` -- which nothing ever drains -- would lose queue membership for
# bytes the boot drain could ingest without any HTTP at all (`spool.drain`
# writes straight to the store). So 401/403 spool-retry like an unreachable
# panel, while 422 keeps the `_reject` poison-pill park above.


@pytest.mark.parametrize("status", [401, 403])
def test_an_auth_refusal_spools_for_retry_instead_of_parking(
    monkeypatch, tmp_path, fake_server, status
):
    fake_server["code"] = status
    fake_server["post_body"] = {"detail": "authentication required"}
    code, cfg = run_handoff(monkeypatch, tmp_path, fake_server["port"])
    assert code == 0
    assert spool.pending_count(cfg.spool_dir) == 1
    rejected = list((cfg.spool_dir / "rejected").glob("*.json")) \
        if (cfg.spool_dir / "rejected").is_dir() else []
    assert rejected == []


def test_handoff_carries_the_auth_token_bearer(monkeypatch, tmp_path, fake_server):
    from bridge import auth

    token = auth.read_or_create_token()
    fake_server["code"] = 201
    code, _ = run_handoff(monkeypatch, tmp_path, fake_server["port"])
    assert code == 0
    assert fake_server["post_headers"][0].get("Authorization") == f"Bearer {token}"


def test_resume_refuses_a_different_executable_also_named_claude(
    monkeypatch, tmp_path, fake_server, fake_claude_bin, execs, capsys
):
    """The pin's basename/shape legs pass here; a port-squatter's binary is also named
    `claude` and also executable. The realpath pin against `which("claude")`
    is what distinguishes them, and a refusal-after-claim must print the
    prompt."""
    impostor = tmp_path / "elsewhere" / "claude"
    impostor.parent.mkdir(parents=True, exist_ok=True)
    impostor.write_text("#!/bin/sh\nexit 0\n")
    impostor.chmod(0o755)
    fake_server["code"] = 200
    fake_server["post_body"] = started(
        argv=[str(impostor), "--session-id", "x", "go"],
        prompt="the prompt must survive the pin refusal")
    # fake_claude_bin already pinned shutil.which("claude") to its own bin.
    code, _ = run_resume(monkeypatch, tmp_path, fake_server["port"])
    assert code == 1
    assert execs == []
    assert "the prompt must survive the pin refusal" in capsys.readouterr().err


def test_resume_refuses_a_bare_claude_argv0(
    monkeypatch, tmp_path, fake_server, fake_claude_bin, execs, capsys
):
    """A bare "claude" resolves against whatever PATH the CALLER has, which
    the panel cannot see -- it must not equal `which("claude")` here."""
    fake_server["code"] = 200
    fake_server["post_body"] = started(
        argv=["claude", "--session-id", "x", "go"],
        prompt="the prompt must survive the bare-name refusal")
    monkeypatch.setattr(cli.os, "access", lambda p, m: True)
    code, _ = run_resume(monkeypatch, tmp_path, fake_server["port"])
    assert code == 1
    assert execs == []
    assert "the prompt must survive the bare-name refusal" in capsys.readouterr().err


def test_a_squatter_with_a_garbage_probe_hmac_gets_no_bearer_and_no_launch(
    monkeypatch, tmp_path, fake_server, fake_claude_bin, execs, capsys
):
    """Verify-then-send: the fake server answers the probe with garbage, so
    `resume` must refuse BEFORE any launch POST -- zero `/api/launch` hits,
    zero exec, handoff unconsumed. The bearer is never sent to a listener
    that did not prove possession of the token file."""
    import bridge.auth as _auth

    _auth.read_or_create_token()
    fake_server["code"] = 200
    fake_server["probe_body"] = {"hmac": "0" * 64}
    code, _ = run_resume(monkeypatch, tmp_path, fake_server["port"])
    assert code == 1
    assert fake_server["posts"] == [], "a launch POST reached an unverified listener"
    assert execs == []
    err = capsys.readouterr().err
    assert "panel unreachable" in err and "UnverifiedPanel" in err, err


def test_a_squatter_probe_failure_spools_a_handoff(
    monkeypatch, tmp_path, fake_server, capsys
):
    """Handoff's spool contract under the probe: an unverified listener is
    panel-down-equivalent -- exit 0, spooled for boot drain, never parked."""
    import bridge.auth as _auth

    _auth.read_or_create_token()
    fake_server["code"] = 201
    fake_server["probe_body"] = {"hmac": "f" * 64}
    code, cfg = run_handoff(monkeypatch, tmp_path, fake_server["port"])
    assert code == 0
    assert spool.pending_count(cfg.spool_dir) == 1
    assert fake_server["posts"] == [], "the handoff POST reached an unverified listener"


def test_resume_accepts_a_symlink_to_the_pinned_claude(
    monkeypatch, tmp_path, fake_server, fake_claude_bin, execs
):
    """realpath equality, not string equality: a symlink to the real binary is
    the real binary."""
    link = tmp_path / "claude-link"
    link.symlink_to(fake_claude_bin)
    argv = [str(link), "--session-id", "x", "go"]
    fake_server["code"] = 200
    fake_server["post_body"] = started(argv=argv, prompt="go")
    code, _ = run_resume(monkeypatch, tmp_path, fake_server["port"])
    assert code == 0
    assert execs == [(str(link), argv)]
