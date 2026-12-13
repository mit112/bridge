import json
import socket
import threading
import time

import pytest

from bridge import schedspool
from bridge.__main__ import _shutdown_scheduler, main
from bridge.models import ScheduledRun
from bridge.store import Store

DEMO = "/Users/you/dev/demo"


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


def test_index_subcommand_runs_and_reports(tmp_path, capsys, monkeypatch):
    # A closed port, so `index` takes the "no panel is running" branch rather
    # than deferring to whatever happens to be serving on 8787 on this machine.
    monkeypatch.setenv("BRIDGE_PORT", str(closed_port()))
    projects = tmp_path / "projects"
    (projects / "-Users-you-dev-demo").mkdir(parents=True)
    code = main(["index", "--projects-dir", str(projects),
                 "--db", str(tmp_path / "b.db"),
                 "--spool-dir", str(tmp_path / "spool")])
    assert code == 0
    assert "files_seen" in capsys.readouterr().out


def test_unknown_subcommand_is_an_error(tmp_path):
    assert main(["nonsense"]) == 2


@pytest.fixture
def serve_cfg(tmp_path, monkeypatch):
    """A `serve` whose uvicorn never runs, over a throwaway `~/.bridge`.

    `main` has no `--launches-dir`, so the config is replaced wholesale. That is
    also the point of the exercise: without it the autouse guard fires, because
    a `serve` under test would otherwise garbage-collect the developer's real
    prompt files.
    """
    from bridge import __main__ as entry
    from bridge.config import load

    launches = tmp_path / "launches"
    launches.mkdir()
    cfg = load({"db_path": tmp_path / "s.db", "spool_dir": tmp_path / "spool",
                "launches_dir": launches,
                "claude_projects_dir": tmp_path / "projects",
                # A closed port, so an `index` run through this fixture takes
                # the "no panel is running" branch rather than deferring to
                # whatever happens to be serving on 8787 on this machine.
                "port": closed_port()})
    monkeypatch.setattr(entry, "load", lambda overrides: cfg)
    served = []
    monkeypatch.setattr("uvicorn.run", lambda app, **kw: served.append(kw))
    return launches, served


def test_serve_collects_stale_prompt_files_before_it_starts(serve_cfg):
    """The only recurring event under the manual-`bridge serve` uptime model.

    Nothing called `gc_prompt_files`, so `~/.bridge/launches` grew forever. It
    is deliberately NOT called from `create_app`: the suite builds apps directly
    with configs that still point `launches_dir` at the real `~/.bridge`, so a
    boot-time collector there would delete real provenance during tests.
    """
    launches, served = serve_cfg
    stale = launches / "old.prompt"
    stale.write_text("what ran two months ago")
    old = time.time() - 20 * 86400
    import os
    os.utime(stale, (old, old))
    fresh = launches / "new.prompt"
    fresh.write_text("what ran this morning")

    assert main(["serve"]) == 0
    assert served, "uvicorn must still be reached"
    assert not stale.exists(), "20 days is past the 14-day policy"
    assert fresh.exists(), "a live prompt file is provenance, not litter"


def test_an_uncollectable_launches_dir_does_not_stop_the_panel(serve_cfg,
                                                               monkeypatch):
    """Housekeeping is never the reason the panel refuses to start.

    Same policy as the boot drain, and the same reason: the collector is a
    convenience and the server is the point.
    """
    launches, served = serve_cfg
    from bridge import launcher

    def boom(*a, **k):
        raise OSError("launches dir is unreadable")

    monkeypatch.setattr(launcher, "gc_prompt_files", boom)
    assert main(["serve"]) == 0
    assert served, "the failure must not have reached uvicorn"


def test_serve_prunes_finished_scheduled_runs_past_the_retention_window(serve_cfg,
                                                                        tmp_path):
    """Startup is the only housekeeping event this process has -- the same
    reason `gc_prompt_files` lives here -- so it is where finished scheduled
    runs are reaped. Only finished ones: an ancient `pending` job is still a
    launch the panel owes you.
    """
    from bridge.models import ScheduledRun
    from bridge.store import SCHEDULED_RUN_RETENTION_DAYS, Store, now_epoch

    s = Store(tmp_path / "s.db")
    for jid in ("ancient", "recent"):
        s.create_scheduled_run(ScheduledRun(
            id=jid, project_path="/p", prompt="x", mode="terminal",
            scheduled_for=1000, created_at=1000))
        s.claim_specific(jid)
        s.finish_scheduled_run(jid, status="fired")
    s.create_scheduled_run(ScheduledRun(
        id="ancient-pending", project_path="/p", prompt="x", mode="terminal",
        scheduled_for=1000, created_at=1000))
    long_ago = now_epoch() - (SCHEDULED_RUN_RETENTION_DAYS + 1) * 86400
    s.conn.execute("UPDATE scheduled_runs SET completed_at=? WHERE id='ancient'",
                   (long_ago,))
    s.conn.commit()
    s.close()

    assert main(["serve"]) == 0

    s = Store(tmp_path / "s.db")
    assert s.get_scheduled_run("ancient") is None
    assert s.get_scheduled_run("recent") is not None
    assert s.get_scheduled_run("ancient-pending") is not None
    s.close()


def test_serve_journals_the_runs_it_prunes(serve_cfg, tmp_path):
    """Without this record, replay resurrects every run retention ever reaped."""
    store = Store(tmp_path / "s.db")
    store.create_scheduled_run(ScheduledRun(
        id="old", project_path=DEMO, prompt="p", mode="background",
        scheduled_for=100, created_at=100, status="fired",
    ))
    store.conn.execute(
        "UPDATE scheduled_runs SET completed_at=? WHERE id=?", (100, "old")
    )
    store.conn.commit()
    store.close()

    assert main(["serve"]) == 0

    records = list((tmp_path / "spool" / "schedules").glob("old.*.status.json"))
    assert len(records) == 1
    assert json.loads(records[0].read_text())["status"] == "pruned"


def test_serve_rebuilds_the_journal_into_an_empty_database(serve_cfg, tmp_path):
    """`rm bridge.db` is only safe if something replays the journal, and while a
    panel is up that cannot be `bridge index`: it defers to `/api/refresh`,
    which reindexes transcripts and nothing else. Under the LaunchAgent a panel
    is always up, so the boot is the one place recovery can happen.

    A handoff still sitting in the outbox must not get in the way. The boot
    drain ingests it, and replay only ever runs into an EMPTY table -- so a
    drain that ran first would shut recovery out for good.
    """
    from bridge import spool
    from bridge.models import Handoff

    spool_dir = tmp_path / "spool"
    spool.journal(Handoff(id="journaled", project_path=DEMO, next_prompt="old",
                          created_at=100), spool_dir)
    spool.write(Handoff(id="spooled", project_path=DEMO, next_prompt="new",
                        created_at=200), spool_dir)
    schedspool.journal(
        ScheduledRun(id="owed", project_path=DEMO, prompt="p", mode="background",
                     scheduled_for=2_000_000_000, created_at=100),
        spool_dir,
    )

    assert main(["serve"]) == 0

    s = Store(tmp_path / "s.db")
    assert s.get_handoff("journaled")["next_prompt"] == "old"
    assert s.get_handoff("spooled")["next_prompt"] == "new"
    assert s.get_scheduled_run("owed")["status"] == "pending"
    s.close()


def _crashed_mid_launch(tmp_path):
    """A handoff claimed by a launch whose process died before recording an
    outcome: the handoff `launching`, the launch `pending`, the creation
    journaled exactly as a live POST would have left it."""
    from bridge import spool
    from bridge.models import Handoff, Launch

    h = Handoff(id="h1", project_path=DEMO, next_prompt="run me", created_at=100)
    spool.journal(h, tmp_path / "spool")
    store = Store(tmp_path / "s.db")
    pid = store.upsert_project(DEMO, "demo")
    store.create_handoff(h, pid)
    assert store.claim_queued_handoff("h1", pid) is not None
    store.create_launch(Launch(id="l1", project_id=pid, mode="terminal",
                               prompt="run me", handoff_id="h1"))
    store.close()


def _drop_database(tmp_path):
    for suffix in ("", "-wal", "-shm"):
        (tmp_path / f"s.db{suffix}").unlink(missing_ok=True)


def test_a_handoff_reconciled_at_boot_stays_reconciled_through_a_database_loss(
    serve_cfg, tmp_path
):
    """Boot marks a crashed launch's handoff `indeterminate` -- a session may
    or may not have started. Without a journal record of that, the rebuild
    after `rm bridge.db` finds only the creation record and puts a prompt that
    may already have run back in the queue."""
    _crashed_mid_launch(tmp_path)

    assert main(["serve"]) == 0
    _drop_database(tmp_path)
    assert main(["serve"]) == 0      # the boot replay rebuilds the table

    s = Store(tmp_path / "s.db")
    assert s.get_handoff("h1")["status"] == "indeterminate"
    s.close()


def test_a_crashed_launch_whose_reconcile_cannot_be_journalled_is_left_alone(
    serve_cfg, tmp_path, monkeypatch
):
    """Same policy as the scheduled runs: flip only what was journalled. Left
    `pending`, the next boot tries again."""
    from bridge import spool

    _crashed_mid_launch(tmp_path)

    def boom(*a, **kw):
        raise OSError("disk full")

    monkeypatch.setattr(spool, "journal_status", boom)
    assert main(["serve"]) == 0

    s = Store(tmp_path / "s.db")
    assert s.get_handoff("h1")["status"] == "launching"
    assert s.pending_launch_ids() == ["l1"]
    s.close()


def test_index_replays_the_schedule_journal(serve_cfg, tmp_path, capsys):
    schedspool.journal(
        ScheduledRun(
            id="j1", project_path=DEMO, prompt="p", mode="background",
            scheduled_for=2_000_000_000, created_at=100,
        ),
        tmp_path / "spool",
    )

    assert main(["index"]) == 0

    stats = json.loads(capsys.readouterr().out)
    assert stats["schedules_rebuilt"] == 1


def test_a_run_whose_prune_cannot_be_journalled_is_not_deleted(
    serve_cfg, tmp_path, monkeypatch
):
    """Deleting without the marker is what lets replay resurrect history."""
    store = Store(tmp_path / "s.db")
    store.create_scheduled_run(ScheduledRun(
        id="old", project_path=DEMO, prompt="p", mode="background",
        scheduled_for=100, created_at=100, status="fired",
    ))
    store.conn.execute(
        "UPDATE scheduled_runs SET completed_at=? WHERE id=?", (100, "old")
    )
    store.conn.commit()
    store.close()

    def boom(*a, **kw):
        raise OSError("disk full")

    monkeypatch.setattr(schedspool, "journal_status", boom)
    assert main(["serve"]) == 0

    survivor = Store(tmp_path / "s.db")
    try:
        assert survivor.get_scheduled_run("old") is not None
    finally:
        survivor.close()


class _FakeThread:
    """A `threading.Thread` double whose `is_alive()` is set by the test,
    independent of whether `join()` actually blocked -- what makes a
    30-second-timeout race exercisable without waiting 30 real seconds."""

    def __init__(self, alive: bool):
        self._alive = alive
        self.joined_with: float | None = None

    def join(self, timeout=None):
        self.joined_with = timeout

    def is_alive(self):
        return self._alive


class _FakeStore:
    def __init__(self):
        self.closed = False

    def close(self):
        self.closed = True


def test_shutdown_does_not_close_the_store_while_the_thread_is_still_alive():
    """A tick mid-launch when the join times out must not have its connection
    yanked out from under it. `join_timeout` is set tiny here -- not the real
    30s -- since this is exercising the guard, not the timeout duration."""
    stop = threading.Event()
    t = _FakeThread(alive=True)
    store = _FakeStore()

    _shutdown_scheduler(stop, t, store, join_timeout=0.01)

    assert stop.is_set()
    assert t.joined_with == 0.01
    assert not store.closed, "closing while the thread is alive is the race"


def test_shutdown_closes_the_store_once_the_thread_has_terminated():
    stop = threading.Event()
    t = _FakeThread(alive=False)
    store = _FakeStore()

    _shutdown_scheduler(stop, t, store, join_timeout=0.01)

    assert store.closed


def test_shutdown_waits_for_refresh_worker_before_closing_store():
    stop = threading.Event()
    scheduler_thread = _FakeThread(alive=False)
    refresh_thread = _FakeThread(alive=True)
    store = _FakeStore()

    _shutdown_scheduler(
        stop, scheduler_thread, store, refresh_thread=refresh_thread, join_timeout=0.01
    )

    assert not store.closed
    assert refresh_thread.joined_with == 0.01


def test_shutdown_does_not_close_the_store_while_the_watcher_is_still_alive():
    """A watcher-triggered `run_once()` reindex still mid-flight after the
    watcher's own join timeout must not have the store closed under it --
    the same race as the scheduler/refresh guard, extended to the watcher."""
    stop = threading.Event()
    t = _FakeThread(alive=False)
    refresh_thread = _FakeThread(alive=False)
    watcher = _FakeThread(alive=True)
    store = _FakeStore()

    _shutdown_scheduler(
        stop, t, store, refresh_thread=refresh_thread, watcher=watcher,
        join_timeout=0.01,
    )

    assert not store.closed, "closing while the watcher is alive is the race"


def test_shutdown_closes_the_store_once_scheduler_refresh_and_watcher_all_stopped():
    stop = threading.Event()
    t = _FakeThread(alive=False)
    refresh_thread = _FakeThread(alive=False)
    watcher = _FakeThread(alive=False)
    store = _FakeStore()

    _shutdown_scheduler(
        stop, t, store, refresh_thread=refresh_thread, watcher=watcher,
        join_timeout=0.01,
    )

    assert store.closed


def test_serve_starts_the_in_process_refresh_worker(serve_cfg, monkeypatch):
    from bridge import __main__ as entry

    calls = []

    class FakeCoordinator:
        def __init__(self, store, cfg, on_change=None):
            calls.append((store, cfg))

        def run_periodic(self, stop):
            calls.append(stop)
            stop.wait(0.01)

        def run_once(self):
            pass

    monkeypatch.setattr(entry, "RefreshCoordinator", FakeCoordinator)
    assert main(["serve"]) == 0
    assert len(calls) == 2
    assert isinstance(calls[1], threading.Event)


def test_serve_starts_the_update_checker_on_its_own_thread(serve_cfg, monkeypatch):
    """The checker must run on a thread separate from the 15s refresh loop --
    a hung `git ls-remote` must never stall indexing or shutdown. Confirmed
    here by checking the update thread's `run_periodic` is a *different*
    bound method than the refresh coordinator's."""
    from bridge import __main__ as entry

    seen = {}
    real_thread = entry.threading.Thread

    def spy(*a, **kw):
        target = kw.get("target")
        owner = getattr(target, "__self__", None)
        if owner is not None and type(owner).__name__ == "UpdateChecker":
            seen["update_checker"] = owner
            seen["stop_event"] = kw.get("args", ())[0] if kw.get("args") else None
        return real_thread(*a, **kw)

    monkeypatch.setattr(entry.threading, "Thread", spy)
    assert main(["serve"]) == 0
    assert "update_checker" in seen, "UpdateChecker.run_periodic must run on its own thread"
    assert isinstance(seen["stop_event"], threading.Event)


def test_serve_respects_update_check_disabled(tmp_path, monkeypatch):
    """`Config.update_check_enabled=False` must construct a disabled checker
    -- no network call is ever made by the worker thread."""
    from dataclasses import replace

    from bridge import __main__ as entry
    from bridge.config import load

    launches = tmp_path / "launches"
    launches.mkdir()
    cfg = load({"db_path": tmp_path / "s.db", "spool_dir": tmp_path / "spool",
                "launches_dir": launches,
                "claude_projects_dir": tmp_path / "projects"})
    disabled_cfg = replace(cfg, update_check_enabled=False)
    monkeypatch.setattr(entry, "load", lambda overrides: disabled_cfg)
    monkeypatch.setattr("uvicorn.run", lambda app, **kw: None)

    seen = {}
    real_init = entry.UpdateChecker.__init__

    def spy_init(self, *a, **kw):
        seen["enabled"] = kw.get("enabled")
        real_init(self, *a, **kw)

    monkeypatch.setattr(entry.UpdateChecker, "__init__", spy_init)

    assert main(["serve"]) == 0
    assert seen["enabled"] is False


# --- `bridge index` must never become a second writer -----------------------


def test_index_defers_to_a_running_panel_instead_of_opening_the_database(
    tmp_path, monkeypatch, capsys
):
    """`bridge serve` is the sole writer.

    `index` opened its own `Store` unconditionally, so running it while the
    panel was up put two writer processes on one database, racing the
    read-modify-write updates the indexer makes to `sessions`. A panel that
    answers gets asked to do the work instead -- and the database file must not
    even be created here, which is what proves no second connection was opened.
    """
    from http.server import BaseHTTPRequestHandler, HTTPServer

    posts = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            posts.append(self.path)
            if self.path.split("?", 1)[0] == "/api/auth-probe":
                # Verified panel: answer the probe with the correct HMAC (the
                # funnel sends it before /api/refresh now).
                import bridge.auth as _auth

                length = int(self.headers.get("Content-Length", 0))
                nonce = json.loads(self.rfile.read(length) or b"{}").get("nonce", "")
                token = _auth.read_or_create_token()
                body = json.dumps(
                    {"hmac": _auth.probe_hmac(token, nonce)}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            body = json.dumps(
                {"refresh": {"stats": {"files_seen": 7, "files_scanned": 3}}}
            ).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setenv("BRIDGE_PORT", str(server.server_address[1]))
    db = tmp_path / "never-opened.db"
    # Mint the token BEFORE the client probes: `read_token` is read-only, so
    # a first probe would verify against "" and fail closed.
    import bridge.auth as _auth_main

    _auth_main.read_or_create_token()
    try:
        code = main(["index", "--projects-dir", str(tmp_path / "projects"),
                     "--db", str(db), "--spool-dir", str(tmp_path / "spool")])
    finally:
        server.shutdown()
        server.server_close()

    assert code == 0
    assert posts == ["/api/auth-probe", "/api/refresh"]
    assert not db.exists(), "index opened the database despite a live panel"
    out = capsys.readouterr()
    assert json.loads(out.out)["files_seen"] == 7
    assert "asked it to reindex" in out.err


def test_index_still_indexes_locally_when_no_panel_answers(tmp_path, monkeypatch):
    """The fallback has to stay: with no server there is no second writer."""
    monkeypatch.setenv("BRIDGE_PORT", str(closed_port()))
    projects = tmp_path / "projects"
    (projects / "-Users-you-dev-demo").mkdir(parents=True)
    db = tmp_path / "local.db"

    code = main(["index", "--projects-dir", str(projects), "--db", str(db),
                 "--spool-dir", str(tmp_path / "spool")])

    assert code == 0
    assert db.exists(), "index must open the database when nothing is serving"


# --- `bridge serve` must refuse a second writer before the boot reconcile ---
#
# The boot sequence after `Store()` -- journal replay, journaling an
# `indeterminate` flip of every stray `launching`/`pending` row, prune --
# used to run before uvicorn bound the port. A second `serve` on the same
# port therefore flipped the FIRST panel's in-flight rows, journaled the
# flip, and only then died on the bind; the first panel's finish lost the
# rowcount race. The singleton lock must precede all of it, Store()
# construction included (SCHEMA + additive ALTERs are writes too).


def test_a_second_serve_is_refused_before_it_touches_the_database(
    serve_cfg, tmp_path, capsys
):
    """Lock held (a live first panel) -> second serve exits 2, and the
    in-flight rows it would have reconciled are byte-for-byte untouched:
    no flip, no indeterminate journal record, uvicorn never reached."""
    from bridge import __main__ as entry
    from bridge.config import load
    from bridge.models import Handoff, Launch

    # Same sentinel the boot reconcile targets: a launch claimed by a
    # process that died (or, here, a panel still mid-flight).
    h = Handoff(id="h1", project_path=DEMO, next_prompt="run me", created_at=100)
    store = Store(tmp_path / "s.db")
    pid = store.upsert_project(DEMO, "demo")
    store.create_handoff(h, pid)
    assert store.claim_queued_handoff("h1", pid) is not None
    store.create_launch(Launch(id="l1", project_id=pid, mode="terminal",
                               prompt="run me", handoff_id="h1"))
    store.close()

    # The "first panel": the lock held for this database, port irrelevant.
    cfg = load({"db_path": tmp_path / "s.db", "spool_dir": tmp_path / "spool",
                "launches_dir": tmp_path / "launches",
                "claude_projects_dir": tmp_path / "projects"})
    lock_fd = entry._acquire_serve_lock(cfg)
    assert lock_fd is not None
    try:
        code = main(["serve"])
    finally:
        entry._release_serve_lock(lock_fd)

    assert code == 2
    assert "already running" in capsys.readouterr().err
    _, served = serve_cfg
    assert not served, "a refused serve must never reach uvicorn"

    s = Store(tmp_path / "s.db")
    assert s.get_handoff("h1")["status"] == "launching", \
        "the second serve flipped the first panel's in-flight row"
    assert s.pending_launch_ids() == ["l1"]
    s.close()
    assert not list((tmp_path / "spool").rglob("*.status.json")), \
        "the second serve journaled an indeterminate flip it never owned"


def test_serve_lock_is_scoped_to_the_database_not_the_port(tmp_path):
    """Two panels on two ports sharing one DB is the same corruption; the
    lockfile lives beside the DB, so the port never enters it."""
    from bridge import __main__ as entry
    from bridge.config import load

    base = {"db_path": tmp_path / "s.db", "spool_dir": tmp_path / "spool"}
    first = load({**base, "port": closed_port()})
    second = load({**base, "port": closed_port()})
    assert first.port != second.port

    fd = entry._acquire_serve_lock(first)
    assert fd is not None
    try:
        assert entry._acquire_serve_lock(second) is None, \
            "a different port must not admit a second writer to the same DB"
    finally:
        entry._release_serve_lock(fd)


def test_serve_lock_is_free_again_once_released(tmp_path):
    """flock semantics: closing the fd drops the lock. This is what makes a
    crashed panel restartable with no stale-lockfile handling."""
    from bridge import __main__ as entry
    from bridge.config import load

    cfg = load({"db_path": tmp_path / "s.db", "spool_dir": tmp_path / "spool"})
    fd = entry._acquire_serve_lock(cfg)
    assert fd is not None
    entry._release_serve_lock(fd)
    fd2 = entry._acquire_serve_lock(cfg)
    assert fd2 is not None
    entry._release_serve_lock(fd2)


def test_serve_releases_the_lock_when_it_exits(serve_cfg, tmp_path):
    """A serve that ran and shut down cleanly must not bar the next one."""
    from bridge import __main__ as entry
    from bridge.config import load

    assert main(["serve"]) == 0
    cfg = load({"db_path": tmp_path / "s.db", "spool_dir": tmp_path / "spool"})
    fd = entry._acquire_serve_lock(cfg)
    assert fd is not None, "the lock leaked past a clean serve exit"
    entry._release_serve_lock(fd)


# --- `bridge backfill` must never become a second writer either -------------
#
# `backfill.run` journals each handoff and then ingests it through the
# Store; there is no spool-only slice to leave running, and the panel has
# no backfill endpoint. While a panel answers, backfill refuses with
# guidance; only a refused connection (provably nothing listening) allows
# the local Store path. Same fail-closed rule as `index`.


def _answering_panel(monkeypatch):
    """A stub HTTP server on an ephemeral port, pointed at by BRIDGE_PORT."""
    from http.server import BaseHTTPRequestHandler, HTTPServer

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"ok")

        def do_POST(self):
            # The probe: answer with a correct HMAC so the funnel verifies
            # this stub as a panel (it then carries the bearer to GET /).
            import bridge.auth as _auth

            length = int(self.headers.get("Content-Length", 0))
            nonce = json.loads(self.rfile.read(length) or b"{}").get("nonce", "")
            token = _auth.read_or_create_token()
            body = json.dumps(
                {"hmac": _auth.probe_hmac(token, nonce)}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setenv("BRIDGE_PORT", str(server.server_address[1]))
    import bridge.auth as _auth_bp

    _auth_bp.read_or_create_token()
    return server


def test_backfill_does_not_open_the_database_while_a_panel_answers(
    tmp_path, monkeypatch, capsys
):
    server = _answering_panel(monkeypatch)
    db = tmp_path / "never-opened.db"
    try:
        code = main(["backfill", "--db", str(db),
                     "--spool-dir", str(tmp_path / "spool")])
    finally:
        server.shutdown()
        server.server_close()

    assert code == 2
    assert not db.exists(), "backfill opened the database despite a live panel"
    assert "stop the panel" in capsys.readouterr().err


def test_backfill_still_runs_locally_when_no_panel_answers(tmp_path, monkeypatch):
    monkeypatch.setenv("BRIDGE_PORT", str(closed_port()))
    db = tmp_path / "local.db"
    code = main(["backfill", "--db", str(db),
                 "--spool-dir", str(tmp_path / "spool"),
                 "--projects-dir", str(tmp_path / "projects")])
    assert code == 0
    assert db.exists(), "backfill must open the database when nothing is serving"


def test_backfill_fails_closed_when_the_panel_port_does_not_answer_cleanly(
    tmp_path, monkeypatch, capsys
):
    """A timeout reads as 'unknown', not 'down': opening the database anyway
    is precisely the second writer this exists to prevent."""
    import urllib.error

    from bridge import __main__ as entry

    def boom(*a, **kw):
        raise urllib.error.URLError(TimeoutError("timed out"))

    monkeypatch.setattr(entry.urllib.request, "urlopen", boom)
    monkeypatch.setenv("BRIDGE_PORT", str(closed_port()))
    db = tmp_path / "never-opened.db"

    code = main(["backfill", "--db", str(db),
                 "--spool-dir", str(tmp_path / "spool")])

    assert code == 2
    assert not db.exists(), "backfill opened the database on an unclean probe"
    assert "second writer" in capsys.readouterr().err
