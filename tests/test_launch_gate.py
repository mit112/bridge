"""The gate that keeps the real launcher unreachable from tests by default.

"No test may spawn a real session" used to rest on convention alone:
`create_app(store, cfg)` defaulted `launch_fn` to the real `launcher.launch`,
so dozens of route tests were one POST away from opening a real Terminal
window — safe only because none of them ever posted a launch route. These
tests pin the mechanical version: the app factory and the scheduler refuse
to build without an explicit `launch_fn`, and the one function that can
spawn refuses the uninjected form outright.
"""

import inspect
import subprocess

import pytest

from bridge import launcher, scheduler, schedspool, spool
from bridge.api import create_app
from bridge.config import load
from bridge.launcher import LaunchSpec
from bridge.models import Handoff, ScheduledRun
from bridge.store import Store
from tests.conftest import (
    GUARDED_WRITERS,
    REAL_BRIDGE_DIR,
    RealBridgeDirTouched,
    RealSessionSpawned,
)


def _store_cfg(tmp_path):
    cfg = load({
        "db_path": tmp_path / "g.db",
        "spool_dir": tmp_path / "spool",
        "launches_dir": tmp_path / "launches",
    })
    return Store(cfg.db_path), cfg


def test_create_app_refuses_to_build_without_an_explicit_launch_fn(tmp_path):
    """The old default made the real spawner reachable by omission: any test
    that built `create_app(store, cfg)` and happened to post a launch route
    would open a real Terminal window. Requiring the argument turns that
    accident into a TypeError at construction, naming the missing piece."""
    store, cfg = _store_cfg(tmp_path)
    try:
        with pytest.raises(TypeError, match="launch_fn"):
            create_app(store, cfg)
    finally:
        store.close()


def test_the_scheduler_refuses_to_run_without_an_explicit_launch_fn():
    """`tick`/`run_scheduler` defaulted the same way. A tick test that forgot
    its double would claim a due job and fire the real launcher at it."""
    for fn in (scheduler.tick, scheduler.run_scheduler):
        param = inspect.signature(fn).parameters["launch_fn"]
        assert param.default is inspect.Parameter.empty, (
            f"{fn.__name__} must require launch_fn explicitly; a default of "
            "launcher.launch makes the real spawner reachable by omission"
        )


def test_the_real_launcher_without_an_injected_runner_is_refused(tmp_path):
    """Background mode with no `run=` shells out to the real `claude` binary
    resolved from PATH. The tripwire must refuse that form — while the fake
    binary here is a path that does not exist, so this test is safe to run
    against the pre-gate code as well: there it simply returns a failed
    result instead of raising, which is the red this test exists to show."""
    store, cfg = _store_cfg(tmp_path)
    try:
        with pytest.raises(RealSessionSpawned):
            launcher.launch(
                store, cfg,
                LaunchSpec(project_path=str(tmp_path), prompt="go",
                           mode="background"),
                which=lambda _n: "/opt/fake bin/claude",
            )
    finally:
        store.close()


def test_the_terminal_launcher_without_an_injected_runner_is_refused(tmp_path):
    """Terminal mode with no `run=` shells out to `/usr/bin/osascript`, which
    opens a real Terminal window. Same refusal, and the reason the injection
    seam exists at all."""
    store, cfg = _store_cfg(tmp_path)
    try:
        with pytest.raises(RealSessionSpawned):
            launcher.launch(
                store, cfg,
                LaunchSpec(project_path=str(tmp_path), prompt="go",
                           mode="terminal"),
                which=lambda _n: "/opt/fake bin/claude",
            )
    finally:
        store.close()


def test_terminal_mode_with_a_tmp_claude_and_no_runner_is_still_refused(
    tmp_path, monkeypatch
):
    """Reviewer-verified hole: terminal mode + fake `claude` on PATH + no
    `run=` reached the real `/usr/bin/osascript`. Terminal mode spawns the
    absolute osascript path, which ignores this process's PATH — the tmp
    `claude` the guard used to accept is only embedded in the AppleScript
    string and resolves in Terminal's shell, so under-tmp proved nothing
    and the uninjected form would open a real window with a real session.

    The spawn sink is patched to a recorder so this test is safe to run
    against the pre-fix predicate as well: there the recorder sees the
    osascript attempt and the assertion below fails, instead of a real
    Terminal window opening. With the fix the tripwire raises before any
    spawn, so the recorder must stay untouched."""
    store, cfg = _store_cfg(tmp_path)
    spawned = []

    def fake_subprocess_run(argv, **kwargs):
        spawned.append(list(argv))
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    # The sink `launch` falls back to when no `run=` is injected. Patching
    # it (rather than `launcher.launch`'s own `run` parameter) is what keeps
    # the red run safe: the pre-fix code path executes exactly as production
    # would, only the process it would exec is now a recorder.
    monkeypatch.setattr(launcher.subprocess, "run", fake_subprocess_run)
    tmp_claude = str(tmp_path / "fakebin" / "claude")
    try:
        with pytest.raises(RealSessionSpawned):
            launcher.launch(
                store, cfg,
                LaunchSpec(project_path=str(tmp_path), prompt="go",
                           mode="terminal"),
                which=lambda _n: tmp_claude,
            )
    finally:
        store.close()
    assert spawned == [], (
        "terminal mode with no injected run= reached the spawn sink "
        f"({spawned}); a tmp claude must not license the absolute "
        "/usr/bin/osascript spawn"
    )


def test_background_mode_with_a_tmp_claude_and_no_runner_is_allowed(
    tmp_path, monkeypatch
):
    """The negative control for the clause above: background mode spawns the
    RESOLVED binary directly, so fake-claude-on-PATH is a real seam there
    (the `fake_claude` fixture's load-bearing shape). The tripwire must let
    it through — a guard that refused its own seam would be refused in turn
    by every fake-claude launcher test.

    The sink is patched to a recorder for the same reason as above: prove
    the launch reached the spawn (background argv, not osascript) without
    ever executing a real binary."""
    store, cfg = _store_cfg(tmp_path)
    spawned = []

    def fake_subprocess_run(argv, **kwargs):
        spawned.append(list(argv))
        return subprocess.CompletedProcess(
            argv, 0, stdout="backgrounded · deadbeef\n", stderr=""
        )

    monkeypatch.setattr(launcher.subprocess, "run", fake_subprocess_run)
    tmp_claude = str(tmp_path / "fakebin" / "claude")
    try:
        result = launcher.launch(
            store, cfg,
            LaunchSpec(project_path=str(tmp_path), prompt="go",
                       mode="background"),
            which=lambda _n: tmp_claude,
        )
    finally:
        store.close()
    assert result.outcome == "started", result.error
    assert spawned and spawned[0][0] == tmp_claude and "--bg" in spawned[0], (
        "background mode with a tmp claude should have spawned the resolved "
        f"fake binary, saw {spawned}"
    )


def test_background_mode_with_a_private_tmp_claude_and_no_runner_is_allowed(
    tmp_path, monkeypatch
):
    """Regression for the canonical-spelling hole in the tripwire's tmp
    allowlist: with TMPDIR unset (falsify's scrubbed env, `env -i`), pytest's
    tmp_path resolves under /private/tmp/… — macOS's canonical tmp root —
    while the allowlist carried only the symlink spelling "/tmp/…", which
    never prefix-matches the canonical path. The uninjected background
    launch was then refused with RealSessionSpawned on unmutated code, and
    falsify reported it as CONTROL-FAILED (readable as a survivor).

    `which` is pinned to the canonical prefix here rather than derived from
    tmp_path, so the test discriminates the allowlist itself in any env.
    Reverting "/private/tmp/" from the prefix tuple turns this red."""
    store, cfg = _store_cfg(tmp_path)
    spawned = []

    def fake_subprocess_run(argv, **kwargs):
        spawned.append(list(argv))
        return subprocess.CompletedProcess(
            argv, 0, stdout="backgrounded · deadbeef\n", stderr=""
        )

    monkeypatch.setattr(launcher.subprocess, "run", fake_subprocess_run)
    canonical_tmp_claude = "/private/tmp/pytest-of-x/fakebin/claude"
    try:
        result = launcher.launch(
            store, cfg,
            LaunchSpec(project_path=str(tmp_path), prompt="go",
                       mode="background"),
            which=lambda _n: canonical_tmp_claude,
        )
    finally:
        store.close()
    assert result.outcome == "started", result.error
    assert spawned and spawned[0][0] == canonical_tmp_claude and "--bg" in spawned[0], (
        "background mode with a /private/tmp claude should have spawned the "
        f"resolved fake binary, saw {spawned}"
    )


def test_an_injected_runner_still_reaches_the_real_launcher(tmp_path):
    """The control: the documented seam stays open. A test that substitutes
    `run=` records the osascript argv instead of executing it, so the
    tripwire must let the real `launch` body run — a guard that refused its
    own seam would be refused in turn by every launcher test."""
    store, cfg = _store_cfg(tmp_path)
    calls = []

    def run(argv, **kwargs):
        calls.append(list(argv))
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    try:
        result = launcher.launch(
            store, cfg,
            LaunchSpec(project_path=str(tmp_path), prompt="go",
                       mode="terminal"),
            run=run,
            which=lambda _n: "/opt/fake bin/claude",
        )
    finally:
        store.close()
    assert result.outcome == "started"
    assert calls and calls[0][0] == "/usr/bin/osascript", (
        "the recording runner should have seen the osascript argv"
    )


# --- the real-`~/.bridge` guard, completeness --------------------------------
#
# `conftest`'s guard wraps a hand-named tuple of directory-taking writers.
# `spool.write_rejected` was missing from it, so a CLI test that reached the
# refused-handoff path with the real spool dir would have written there
# silently — the exact failure the guard exists to make loud. These tests
# pin both the fix and the completeness property, so the next writer added
# to either module fails here instead of shipping unguarded.


def _dir_taking_writers(module):
    """Public functions of `module` whose signature names a directory."""
    out = {}
    for name, fn in inspect.getmembers(module, inspect.isfunction):
        if name.startswith("_") or fn.__module__ != module.__name__:
            continue
        params = inspect.signature(fn).parameters
        if "spool_dir" in params or "launches_dir" in params:
            out[name] = fn
    return out


def test_every_directory_taking_writer_is_guarded():
    """A writer missing from the guard tuple is not guarded at all, and the
    omission is invisible until a test has already written to the real spool.
    Enumerating the modules by inspection is what makes the next such writer
    fail here rather than in review."""
    for module_name, module in (
        ("spool", spool), ("schedspool", schedspool), ("launcher", launcher)
    ):
        for name in _dir_taking_writers(module):
            assert (module_name, name) in GUARDED_WRITERS, (
                f"{module_name}.{name} takes a directory but is not in "
                "conftest's GUARDED_WRITERS — add it there, or a test "
                "calling it with the real ~/.bridge will write there "
                "silently"
            )


def test_guard_covers_writers_that_do_not_take_a_directory():
    """`fsync_dir`/`check_record_id` take a bare `directory`/`stem`: no
    `spool_dir` param to key on, but a real-bridge path passed as the
    directory must still be refused, and the id check must refuse a path."""
    for fn_name in ("fsync_dir", "check_record_id"):
        assert ("spool", fn_name) in GUARDED_WRITERS, (
            f"spool.{fn_name} is not covered by the conftest guard"
        )


def test_write_rejected_is_refused_at_the_real_spool_dir(tmp_path):
    """The behavioural half: the writer that was missing actually refuses,
    with the same loud `BaseException` as every guarded sibling."""
    h = Handoff(id="h-rejected", project_path="/p", next_prompt="do it")
    with pytest.raises(RealBridgeDirTouched):
        spool.write_rejected(h, REAL_BRIDGE_DIR)


def test_write_rejected_writes_under_a_tmp_spool_dir(tmp_path):
    """The control, so the refusal above cannot be a blanket ban on the
    function: under a tmp spool dir it does its ordinary job."""
    h = Handoff(id="h-rejected", project_path="/p", next_prompt="do it")
    out = spool.write_rejected(h, tmp_path / "spool")
    assert out == tmp_path / "spool" / "rejected" / "h-rejected.json"
    assert out.exists()


def test_the_spool_helpers_are_refused_at_the_real_bridge_dir(tmp_path):
    """`fsync_dir`/`check_record_id` were membership-only in GUARDED_WRITERS
    (named, never exercised): the completeness tests above would pass even
    if the wrapped guard stopped firing for them. Behavioural half, in the
    same shape as the `write_rejected` pair below — refusal at the real
    dir, ordinary work under tmp."""
    with pytest.raises(RealBridgeDirTouched):
        spool.fsync_dir(REAL_BRIDGE_DIR)
    with pytest.raises(RealBridgeDirTouched):
        spool.check_record_id(str(REAL_BRIDGE_DIR))

    spool.fsync_dir(tmp_path)  # a real fsync of a tmp dir: harmless, proves no blanket ban
    spool.check_record_id("abc-123")  # an ordinary stem passes untouched


def test_scheduled_run_journal_is_refused_at_the_real_spool_dir(tmp_path):
    """`schedspool.journal` has no spool-dir-shaped hole either: same guard,
    same refusal, exercised so the completeness test's enumeration is backed
    by a behavioural check on the other module."""
    job = ScheduledRun(
        id="j1", project_path="/p", prompt="go", mode="background",
        scheduled_for=1000, created_at=500,
    )
    with pytest.raises(RealBridgeDirTouched):
        schedspool.journal(job, REAL_BRIDGE_DIR)
