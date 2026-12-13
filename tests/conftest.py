import json
from pathlib import Path

import pytest

REAL_BRIDGE_DIR = Path.home() / ".bridge"


# Every directory-taking public writer in `spool`/`schedspool`/`launcher`,
# plus the two spool helpers whose directory is a bare argument the
# signature-keyed enumeration cannot see (`fsync_dir(directory)`,
# `check_record_id(stem)`). `never_touch_the_real_bridge_dir` wraps each of
# these so a call aimed at the real `~/.bridge` fails loudly instead of
# writing there, and `test_launch_gate.py::
# test_every_directory_taking_writer_is_guarded` re-derives this set by
# inspection so the next writer added to either journal module — the way
# `write_rejected` was, and shipped unguarded — fails there instead of in
# a user's real spool.
GUARDED_WRITERS = frozenset({
    ("spool", "write"), ("spool", "write_rejected"), ("spool", "journal"),
    ("spool", "journal_status"), ("spool", "drain"),
    ("spool", "rebuild_if_empty"), ("spool", "pending"),
    ("spool", "pending_count"), ("spool", "fsync_dir"),
    ("spool", "check_record_id"),
    ("schedspool", "journal"), ("schedspool", "journal_status"),
    ("schedspool", "rebuild_if_empty"),
    ("launcher", "write_prompt_file"), ("launcher", "gc_prompt_files"),
})

# The guard message names the `Config` field a test should override. Every
# writer above takes its directory as a named field except the two spool
# helpers, whose caller is `spool` itself — `_atomic_write` and
# `launcher.write_prompt_file` — so naming a field there would point the
# reader at an override their call site does not have.
GUARD_OVERRIDE = {("spool", "fsync_dir"): "spool_dir",
                  ("spool", "check_record_id"): "spool_dir"}


class RealSessionSpawned(BaseException):
    """A test reached the real process-spawn path. Deliberately not `Exception`.

    Same reason as `RealBridgeDirTouched` below: `scheduler.tick` catches every
    `Exception` per job, so a guard that raised one would be swallowed and the
    job quietly recorded `indeterminate` while the test looked green.
    """


class RealBridgeDirTouched(BaseException):
    """Deliberately not an `Exception`.

    The boot drain is wrapped in a broad `except` so a broken spool cannot stop
    the panel from starting, and that swallowed this guard when it raised
    `AssertionError` — the guard reported nothing while the test drained the real
    spool. Inheriting from `BaseException` puts it out of reach of any
    well-behaved catch-all.
    """


def jline(**kw) -> str:
    return json.dumps(kw) + "\n"


def launch_by_session(store, session_id: str):
    """The launch-to-session join, read straight from the table.

    `Store` carries no query for this: nothing the panel renders looks a launch
    up by session id, so the method that used to live here was dead code. The
    correlation itself is the thing Phase 3 is most careful about, so the tests
    that assert it do the SELECT here rather than infer the answer from a row's
    position in `store.launches()` -- a launch that linked to the WRONG session
    would still be in position 0.
    """
    return store.conn.execute(
        "SELECT * FROM launches WHERE session_id=?", (session_id,)
    ).fetchone()


@pytest.fixture(autouse=True)
def home_is_a_tmp_dir(tmp_path, monkeypatch):
    """Point `Path.home()` and `$HOME` at a per-test directory, for every test.

    The guards below each name one path they refuse. That only works for a path
    somebody remembered to list: `Config`'s defaults for `claude_projects_dir`,
    `session_meta_dir` and `discovery_paths` were on nobody's list, so a test
    that overrode `db_path` and `spool_dir` and nothing else -- the ordinary
    shape of a `_cfg()` helper -- wrote `session-meta/s1.json` straight into the
    developer's real `~/.claude/usage-data/session-meta`. Redirecting home makes
    the whole suite hermetic by construction rather than by enumeration, so a
    home-derived default added later is covered without anyone editing this
    file.

    `$HOME` and the `Path.home()` attribute both, because they are two
    independent readers: `os.path.expanduser` consults the env var, while a
    `Path.home()` call goes through the classmethod. Module-level constants that
    already froze a real home at import time (`agents.SESSIONS_DIR`,
    `sessionmeta.DEFAULT_META_DIR`) are out of reach here and keep their own
    guards.
    """
    # Not `tmp_path / "home"`: several tests build their own subprocess HOME
    # under that exact name with a bare `mkdir()`, and colliding with them would
    # turn this guard into a FileExistsError in unrelated tests.
    fake_home = tmp_path / "hermetic-home"
    fake_home.mkdir(exist_ok=True)
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))
    return fake_home


@pytest.fixture(autouse=True)
def testclient_is_authenticated(monkeypatch):
    """Give every `TestClient` a valid session by driving the REAL bootstrap
    exchange once, centrally -- the loopback fixture's precedent.

    `create_app`'s seam defaults to the token file, so an unauthenticated
    client now 401s everywhere. Rather than threading a credential through
    ~40 call sites (or worse, injecting a bypass seam production doesn't
    have), this fixture wraps `TestClient.__init__` to perform the fragment
    exchange against the just-built app and carry the cookie the exchange
    mints -- the same path a user's browser takes. A test that wants the
    unauthenticated gate itself clears the jar after construction (see
    `_cold_client` in `tests/test_auth.py`): ONE authentication mechanism,
    audited once, with the cold case declared where it is owned.
    """

    from fastapi.testclient import TestClient

    original = TestClient.__init__

    def authenticated_by_default(self, app, *args, **kwargs):
        kwargs.setdefault("base_url", "http://127.0.0.1")
        original(self, app, *args, **kwargs)
        try:
            from bridge import auth as _auth

            token = _auth.read_or_create_token()
            # Fragment flow (B2): bare GET, then POST the token in the body.
            # The signed-credential fallback via `?token=` is deleted.
            self.get("/bootstrap", follow_redirects=False)
            self.post("/bootstrap", data={"token": token},
                      follow_redirects=False)
        except Exception:  # noqa: BLE001 - a failed exchange must not break
            # app construction for tests that never hit a route; the route
            # tests themselves will fail loudly on the 401 if this broke.
            pass

    monkeypatch.setattr(TestClient, "__init__", authenticated_by_default)
    return


@pytest.fixture(autouse=True)
def testclient_addresses_the_panel_over_loopback(monkeypatch):
    """Give every `TestClient` a loopback `base_url` instead of `testserver`.

    `_loopback_host_only` refuses any request whose `Host` is not a loopback
    literal, because that header is the only thing separating a real local page
    from a DNS-rebound attacker page. Starlette's default `base_url` is
    `http://testserver`, which is neither -- so without this the suite would
    address the app over a hostname no real client ever uses, and every route
    test would 403.

    Patched here rather than at the ~40 `TestClient(...)` call sites so that a
    test added later inherits it: a fixture someone forgets to pass is exactly
    how the guards above earned their autouse.

    A test that wants to exercise the check itself passes `Host` explicitly on
    the request, which overrides the header this base_url produces.
    """
    from fastapi.testclient import TestClient

    original = TestClient.__init__

    def loopback_by_default(self, app, *args, **kwargs):
        kwargs.setdefault("base_url", "http://127.0.0.1")
        original(self, app, *args, **kwargs)

    monkeypatch.setattr(TestClient, "__init__", loopback_by_default)


@pytest.fixture(autouse=True)
def never_touch_the_real_bridge_dir(tmp_path, monkeypatch):
    """Refuse any spool or launcher operation against the user's real `~/.bridge`.

    `create_app` drains the spool on boot, and a drain MOVES files out of it. A
    fixture that overrides `db_path` but forgets `spool_dir` would therefore
    quietly consume real, unrecoverable handoffs — the one kind of data in
    Bridge that cannot be rebuilt from transcripts. Guarding here is what makes
    that a loud failure instead of a silent one, rather than trusting every
    present and future fixture to remember.

    Phase 3 adds `~/.bridge/launches`, and a launch WRITES there, so the same
    guard covers the launcher's directory-taking entry points. Both modules are
    guarded by one fixture on purpose: a second autouse guard would be one more
    thing to forget to extend.

    `bridge.update` joins the same guard for the same reason, just with a
    different shape of default: `create_app` builds a default `UpdateChecker`
    whenever a test omits `update_checker=`, and that checker's `__init__`
    reads `~/.bridge/update/state.json` through `_update_dir()` on every
    construction -- no directory argument for the `guarded()` wrapper above to
    inspect, since `_update_dir()` takes none. Redirected directly instead,
    the same way `guarded_claude_settings_path` and
    `never_read_the_real_session_registry` below redirect their own
    no-argument reads.
    """
    from bridge import launcher, schedspool, spool, update

    def guarded(module_name, name, orig, override):
        def wrapper(*args, **kwargs):
            for value in (*args, *kwargs.values()):
                if isinstance(value, (str, Path)):
                    p = Path(value)
                    if p == REAL_BRIDGE_DIR or REAL_BRIDGE_DIR in p.parents:
                        raise RealBridgeDirTouched(
                            f"{module_name}.{name}() was called with the real path "
                            f"{p}. Pass {override}=tmp_path/'{override.split('_')[0]}'"
                            " in this test's Config."
                        )
            return orig(*args, **kwargs)

        return wrapper

    # Every spool/schedspool/launcher entry point that takes a directory
    # belongs in `GUARDED_WRITERS` above. `journal_status` is Phase 3's and
    # was added to this set with it; `write_rejected` arrived later without
    # an entry, so a refused-handoff write aimed at the real spool would
    # have gone through unguarded. The completeness test in
    # test_launch_gate.py re-derives the set by inspection so the next
    # omission fails there. The launcher's writers take `launches_dir`
    # rather than a `Config` precisely so this guard can see the path: an
    # argument-inspecting wrapper cannot look inside a dataclass.
    # `launch()` calls both through the module global, so patching here
    # intercepts the internal calls too.
    modules = {"spool": spool, "schedspool": schedspool, "launcher": launcher}
    for module_name, name in sorted(GUARDED_WRITERS):
        module = modules[module_name]
        override = GUARD_OVERRIDE.get(
            (module_name, name),
            "launches_dir" if module_name == "launcher" else "spool_dir",
        )
        monkeypatch.setattr(
            module, name,
            guarded(module_name, name, getattr(module, name), override),
        )

    # `_update_dir()` is a bare global lookup at every call site
    # (`_lock_path`, `_state_path`), so redirecting the module attribute here
    # reaches all of them -- unlike `resolve_fn` below, nothing has already
    # bound the pre-patch function object.
    update_dir = tmp_path / "bridge-update"
    update_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(update, "_update_dir", lambda: update_dir)

    # `UpdateChecker.__init__(self, *, ..., resolve_fn=resolve_remote_sha)`
    # binds that default to the real function OBJECT at class-definition
    # time, once, at import. Monkeypatching the module attribute
    # `update.resolve_remote_sha` (as the individual `bridge update` CLI
    # tests already do for `cmd_update`'s own direct call) would never reach
    # this bound default -- every checker built without an explicit
    # `resolve_fn=` kwarg, including `create_app`'s default and `serve`'s
    # enabled worker thread, would still shell out to a real `git ls-remote`
    # against GitHub. Wrapping `__init__` to fill in a network-free stand-in
    # only when the caller omitted `resolve_fn` closes that gap without
    # disturbing any test that passes its own. `None` is the fail-closed
    # answer `resolve_remote_sha` itself gives on any failure, so a checker
    # built this way settles on "stale"/"unknown", never a false "behind".
    real_update_checker_init = update.UpdateChecker.__init__

    def hermetic_update_checker_init(self, *args, **kwargs):
        kwargs.setdefault("resolve_fn", lambda **_: None)
        real_update_checker_init(self, *args, **kwargs)

    monkeypatch.setattr(update.UpdateChecker, "__init__",
                        hermetic_update_checker_init)


def fake_launch_fn(store, cfg, spec, handoff_id=None, **kwargs):
    """The innocent double for the default wiring. Returns a started result,
    so a route test that fires a launch route through a default-configured
    app sees the request answered — never a real spawn. It is the only
    thing a `create_app` under test is ever wired with unless the test says
    otherwise: the app factory refuses to build without an explicit
    `launch_fn`, and every call site in the suite passes this (or its own
    steering double) — there is no per-test fixture to remember, which is
    the point. It records nothing: a call log that grew forever and was
    read nowhere only pretended a test could assert on it."""
    from bridge import launcher

    return launcher.LaunchResult(launch_id="fake-launch", outcome="started")


@pytest.fixture(autouse=True)
def never_spawn_a_real_session(monkeypatch):
    """Refuse the uninjected form of `launcher.launch` in every test.

    `create_app`, `scheduler.tick` and `run_scheduler` all require an
    explicit `launch_fn` now, so the real spawner is unreachable through
    them by omission. What remains reachable is the function itself: a
    test that calls `launcher.launch(...)` without substituting `run=`
    defaults to `subprocess.run`, which shells out to `/usr/bin/osascript`
    (terminal mode) or to the real `claude` binary (background mode —
    `fake_claude` tests pass no `run=` at all, relying on the fake binary
    on PATH).

    The refusal keys on `run` being omitted/None AND (mode is terminal OR
    the resolved `claude` does not lie under a tmp dir). Terminal mode is
    refused unconditionally when `run` is omitted, tmp-claude or not:
    terminal mode spawns the absolute `/usr/bin/osascript`, which ignores
    this process's PATH entirely — the fake `claude` is only embedded in
    the AppleScript string and resolves in Terminal's own shell, not the
    test's — so a tmp `which("claude")` proves nothing there and the
    uninjected form would open a real Terminal window running a real
    session. The tmp-claude seam is only meaningful for the modes that
    spawn the resolved binary directly (background) or spawn nothing at
    all (exec), and it stays open for those: that is exactly the shape
    the `fake_claude` fixture produces. An explicit `run=` double
    (`recorder(...)` in test_launcher.py) never reaches the check.

    The refusal is `RealSessionSpawned`, a `BaseException`, because
    `scheduler.tick` swallows every `Exception` per job: an ordinary error
    here would be recorded as `indeterminate` and the suite would stay
    green while a session spawned.
    """
    from bridge import launcher

    real_launch = launcher.launch

    def guarded_launch(*args, **kwargs):
        if kwargs.get("run") is None:
            # `launch(store, cfg, spec, ...)` — spec is positional slot 2,
            # or the `spec=` kwarg. No spec at all means the real call
            # would fail on its own signature before spawning, but this
            # guard fails closed anyway: `LaunchSpec.mode` defaults to
            # "terminal", so an unidentifiable mode is treated as terminal.
            spec = kwargs.get("spec", args[2] if len(args) > 2 else None)
            mode = getattr(spec, "mode", "terminal")
            which = kwargs.get("which") or launcher.shutil.which
            try:
                resolved = which("claude")
            except Exception:  # noqa: BLE001 - the real launch will refuse properly
                resolved = None
            # Both roots appear in canonical (/private/…) and symlink
            # (/var/folders, /tmp) spellings: on macOS `/tmp` → `/private/tmp`
            # and `/var` → `/private/var`, and `which`/tmp_path resolution
            # can hand back either. `/tmp/` alone never prefix-matches the
            # canonical `/private/tmp/…`, which is where pytest's tmp_path
            # lands when TMPDIR is unset (falsify's scrubbed env, `env -i`).
            under_tmp = bool(
                resolved
                and resolved.startswith(
                    ("/private/var/folders/", "/private/tmp/", "/tmp/", "/var/folders/")
                )
            )
            if mode == "terminal" or not under_tmp:
                raise RealSessionSpawned(
                    "launcher.launch() was called with no injected run= and "
                    f"mode={mode!r} — the real subprocess.run would shell "
                    "out to /usr/bin/osascript (terminal) or to the resolved "
                    "claude. Pass run=<recording double>; the "
                    "fake-claude-on-PATH seam covers background/exec only, "
                    "since terminal mode spawns the absolute osascript and "
                    "resolves claude in Terminal's shell, not this PATH."
                )
        return real_launch(*args, **kwargs)

    monkeypatch.setattr(launcher, "launch", guarded_launch)


@pytest.fixture(autouse=True)
def guarded_claude_settings_path(tmp_path, monkeypatch):
    """Refuse `GET /settings`'s default read of the real `~/.claude/settings.json`.

    `build_settings(cfg)` only resolves that real path when `settings_path` is
    omitted (`settings_view.py:96-97`), and the route added in Task 5.2 calls
    it exactly that way -- so without this guard every test that hits `GET
    /settings` would read whatever hooks the developer's own machine happens
    to have installed. That is the same non-hermetic-default hazard
    `never_touch_the_real_bridge_dir` above already refuses for the
    spool/launcher paths, just one layer up: there is no directory argument to
    inspect here, only a function that reaches for a real path when told
    nothing else.

    `api.py` imports the function by name (`from bridge.settings_view import
    build_settings`), so the reference that actually matters at the route's
    call site lives on `bridge.api`, not `bridge.settings_view` -- patching
    the latter would leave the route's already-bound global untouched.

    Returns the stand-in path substituted whenever `settings_path` is
    omitted, so a test that wants to exercise a specific hook_status can
    write its fixture JSON there and still exercise the *route's* real
    default-path code path rather than passing `settings_path` itself.
    """
    import bridge.api as api_module

    stand_in = tmp_path / "guarded-unused-claude-settings.json"
    orig = api_module.build_settings

    def guarded(cfg, *, settings_path=None):
        if settings_path is None:
            settings_path = stand_in
        return orig(cfg, settings_path=settings_path)

    monkeypatch.setattr(api_module, "build_settings", guarded)
    return stand_in


@pytest.fixture(autouse=True)
def never_read_the_real_config_file(tmp_path, monkeypatch):
    """Point `config.load` at a file that does not exist, for every test.

    The guard above cannot cover this one: it inspects the arguments a function
    was called with, and reading `~/.bridge/config.toml` is a bare read inside
    `load()` that takes no path at all. Without this fixture every one of the
    ~90 `load(...)` calls in the suite would inherit whichever aliases the
    developer happens to have declared -- an alias whose key matched a fixture's
    `cwd` would quietly change what a test indexes, and the suite would pass or
    fail depending on the machine. Tests that want a config file set
    `BRIDGE_CONFIG` themselves.
    """
    monkeypatch.setenv("BRIDGE_CONFIG", str(tmp_path / "no-such-config.toml"))


@pytest.fixture(autouse=True)
def never_read_the_real_session_registry(tmp_path, monkeypatch):
    """Point the liveness sensor at an empty directory for every test.

    `agents.probe` defaults to `~/.claude/sessions`, so without this the suite
    reads whatever Claude sessions happen to be running on the developer's
    machine: results would differ between a laptop with three sessions open and
    CI with none, and a card could gain a live band nobody put there.

    An empty *existing* directory, not a missing one, because those mean
    different things -- missing is `unavailable`, empty is "nothing running" --
    and "nothing running" is the neutral default a test should start from.
    Tests that care pass `agents_fn` explicitly.
    """
    from bridge import agents

    empty = tmp_path / "empty-sessions"
    empty.mkdir(exist_ok=True)
    monkeypatch.setattr(agents, "SESSIONS_DIR", empty)
    # `probe` holds its reading for a second, and that slot is module state
    # that would otherwise survive into the next test -- a slower, weirder
    # version of the cross-test leak this fixture exists to prevent.
    agents.reset_probe_cache()


@pytest.fixture
def write_transcript(tmp_path):
    """Write JSONL lines to a file and return its path."""

    def _write(name: str, lines: list[str]) -> Path:
        p = tmp_path / name
        p.write_text("".join(lines))
        return p

    return _write


@pytest.fixture
def normal_session():
    """A realistic minimal session: title, two turns, usage, cwd, branch."""
    sid = "11111111-1111-1111-1111-111111111111"
    return sid, [
        jline(type="last-prompt", leafUuid="a", sessionId=sid),
        jline(
            type="user", sessionId=sid, isSidechain=False,
            timestamp="2026-07-30T10:00:00.000Z",
            cwd="/Users/you/dev/demo", gitBranch="main",
            message={"role": "user", "content": "do the thing"},
        ),
        jline(
            type="assistant", sessionId=sid, isSidechain=False,
            timestamp="2026-07-30T10:00:05.000Z",
            cwd="/Users/you/dev/demo", gitBranch="main", effort="high",
            message={
                "role": "assistant", "model": "claude-opus-5",
                "usage": {
                    "input_tokens": 10, "output_tokens": 20,
                    "cache_creation_input_tokens": 30,
                    "cache_read_input_tokens": 40,
                },
            },
        ),
        jline(type="ai-title", sessionId=sid, aiTitle="Do the thing"),
        jline(type="last-prompt", sessionId=sid, lastPrompt="do the thing again"),
    ]
