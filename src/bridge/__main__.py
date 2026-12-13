"""Entry point: `python -m bridge <cmd>`.

`main` delegates to the CLI so `python -m bridge` and the `bridge` console script
accept the same commands. `run_db_command` holds the two that open the database;
the CLI imports it lazily so its own handoff path stays database-free.
"""

import argparse
import fcntl
import json
import logging
import os
import sys
import threading
import urllib.error
import urllib.request
from dataclasses import asdict
from pathlib import Path

from bridge import auth as auth_token_mod, configure_logging, schedspool, spool
from bridge.config import load
from bridge.indexer import indexed_dirs, reindex
from bridge.notify import ChangeNotifier
from bridge.refresh import RefreshCoordinator
from bridge.store import SCHEDULED_RUN_RETENTION_DAYS, Store, now_epoch
from bridge.update import UpdateChecker
from bridge.watcher import FileWatcher

log = logging.getLogger(__name__)

# Generous: this waits on a full reindex, not a ping. A refused connection --
# the "no panel is running" case -- fails immediately and never reaches it.
SERVER_INDEX_TIMEOUT = 300.0

# Short, unlike the index timeout above: this only asks whether anything
# answers, it does not wait for work. A slow panel that misses the deadline
# reads as "unknown" and fails closed -- refused, not opened around.
PANEL_PROBE_TIMEOUT = 5.0


# Sentinel for "nothing is listening" (connection refused): the one outcome
# that proves no panel holds the port, so `bridge index` may open its own
# database. Distinct from unverified (something answered but did not prove
# possession) which must fail closed as a second writer would corrupt.
_NO_PANEL = object()


def _verified_panel_headers(cfg) -> dict | str | object:
    """Bearer headers AFTER the verify-then-send probe.

    Shared by both inventoried probes (`_defer_index_to_server`'s refresh
    and `_panel_answers`): sending the long-lived bearer to an unverified
    listener would hand it to a squatter. `cli._verify_panel` is the funnel
    -- imported lazily, as this module already imports `cli.main` lazily, so
    the serve path pays no import cost for it. Returns:
      * a headers dict -- verified panel, send the bearer;
      * `_NO_PANEL` -- connection refused, nothing listening (the ONLY
        outcome that lets `bridge index` open its own database);
      * None -- unverified (something answered without proving possession,
        or no token file exists to verify against): fail closed unchanged.
    """
    from bridge.cli import UnverifiedPanel, _verify_panel

    token = auth_token_mod.read_token()
    if not token:
        # No file: a panel that had ever run would have created it. Still
        # probe (with an empty expectation) purely to distinguish refused
        # (nothing listening -- `_NO_PANEL`) from answered (something is
        # there but unverifiable -- None, fail closed). The empty token can
        # never verify, so this branch can only ever return those two.
        token = ""
    try:
        _verify_panel(f"http://127.0.0.1:{cfg.port}", token, PANEL_PROBE_TIMEOUT)
    except UnverifiedPanel as exc:
        # isinstance, not message-matching: `_verify_panel` chains the
        # URLError reason as `__cause__`, and ConnectionRefusedError is the
        # one outcome proving nothing is listening.
        if isinstance(exc.__cause__, ConnectionRefusedError):
            return _NO_PANEL
        return None
    except Exception:  # noqa: BLE001 - any other probe failure is unverified
        return None
    if not token:
        return None
    return {"Authorization": f"Bearer {token}"}


def _defer_index_to_server(cfg) -> dict | None:
    """Ask a running panel to reindex; None when there is no panel to ask.

    `bridge serve` is the sole writer, and `bridge index` opened its own `Store`
    unconditionally -- so running the two at once put two writer processes on
    one database, racing read-modify-write updates on `sessions`. There is
    already an endpoint that does exactly this work inside the writer, so the
    fix is to use it.

    Only a refused connection means "nothing is listening". Every other outcome
    -- an HTTP error, a timeout, an unreadable body -- means something answered
    on the panel's port, and opening the database anyway would be precisely the
    second writer this exists to prevent. Those fail closed.
    """
    url = f"http://127.0.0.1:{cfg.port}/api/refresh"
    # Verify-then-send (see `_verified_panel_headers`): without the probe the
    # bearer would go to any listener on the port, squatter included.
    headers = _verified_panel_headers(cfg)
    if headers is _NO_PANEL:
        return None  # nothing listening: caller opens its own database
    if headers is None:
        print(f"bridge index: the panel on port {cfg.port} could not be "
              "verified; not opening the database as a second writer",
              file=sys.stderr)
        return {}
    req = urllib.request.Request(url, data=b"", method="POST", headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=SERVER_INDEX_TIMEOUT) as resp:
            raw = resp.read()
    except urllib.error.HTTPError as exc:
        print(f"bridge index: the panel on port {cfg.port} refused the refresh "
              f"({exc.code}); not opening the database as a second writer",
              file=sys.stderr)
        return {}
    except urllib.error.URLError as exc:
        if isinstance(exc.reason, ConnectionRefusedError):
            return None
        print(f"bridge index: could not reach the panel on port {cfg.port} "
              f"({exc.reason}); not opening the database as a second writer",
              file=sys.stderr)
        return {}
    except OSError as exc:  # a timeout, most likely: something IS listening
        print(f"bridge index: the panel on port {cfg.port} did not answer "
              f"({exc}); not opening the database as a second writer",
              file=sys.stderr)
        return {}

    print(f"bridge index: a panel is serving on port {cfg.port}; asked it to "
          "reindex instead of opening the database here", file=sys.stderr)
    try:
        body = json.loads(raw or b"{}")
    except ValueError:
        return {}
    return (body.get("refresh") or {}).get("stats") or {}


def _panel_answers(cfg) -> bool | None:
    """Whether something answers on the panel's port: True, False, or None.

    `False` only on a refused connection -- the one outcome that proves
    nothing is listening. `None` is the fail-closed middle: something
    answered, or did not answer cleanly enough to prove otherwise. Mirrors
    `_defer_index_to_server`'s rule, for commands that have no panel endpoint
    to delegate to and can only refuse.
    """
    url = f"http://127.0.0.1:{cfg.port}/"
    # Verify-then-send, same funnel as `_defer_index_to_server`. A failed
    # verification reports None (unknown, fail-closed) rather than sending
    # the bearer to an unverified listener; the HTTPError-as-up rule below
    # is unchanged for the verified case. Connection-refused stays False.
    headers = _verified_panel_headers(cfg)
    if headers is _NO_PANEL:
        return False
    if headers is None:
        return None
    req = urllib.request.Request(url, method="GET", headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=PANEL_PROBE_TIMEOUT) as resp:
            resp.read(1)
        return True
    except urllib.error.HTTPError:
        return True
    except urllib.error.URLError as exc:
        if isinstance(exc.reason, ConnectionRefusedError):
            return False
        return None
    except OSError:
        return None


def _refuse_backfill_while_panel_up(cfg) -> bool:
    """Refuse `backfill` before the Store opens, when a panel is up.

    `backfill.run` journals each handoff and then ingests it through the
    Store -- there is no separable spool-only path to leave running -- and
    the panel has no backfill endpoint to delegate to, so while a panel
    answers the only sole-writer-safe answers are refuse-with-guidance or
    nothing at all. Returns True when the caller must not open the Store.
    """
    answers = _panel_answers(cfg)
    if answers is False:
        return False
    if answers is True:
        print(f"bridge backfill: a panel is serving on port {cfg.port}; "
              "backfill writes through the database the panel owns, so stop "
              "the panel and re-run backfill locally",
              file=sys.stderr)
    else:
        print(f"bridge backfill: could not confirm no panel is serving on "
              f"port {cfg.port}; not opening the database as a second writer",
              file=sys.stderr)
    return True


def _serve_lock_path(cfg) -> Path:
    # Beside the database, not beside the config file: the lock guards the
    # database, so every serve pointed at the same DB serialises on the same
    # file whatever port or config file it was launched with.
    return cfg.db_path.parent / "serve.lock"


def _acquire_serve_lock(cfg) -> int | None:
    """A non-blocking exclusive flock on the serve lockfile, or None if held.

    Mirrors `update._acquire_lock`. The flock is the lock, not the file's
    existence: the kernel releases it when the holder's fd closes or the
    process dies, so there is no stale pidfile to misread and no unlink
    race to reason about. The file is therefore left in place on exit.
    """
    path = _serve_lock_path(cfg)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(path), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(fd)
        return None
    return fd


def _release_serve_lock(fd: int) -> None:
    try:
        fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def run_db_command(argv: list[str] | None = None) -> int:
    configure_logging()
    parser = argparse.ArgumentParser(prog="bridge")
    sub = parser.add_subparsers(dest="cmd")
    for name in ("index", "serve", "backfill"):
        p = sub.add_parser(name)
        p.add_argument("--projects-dir")
        p.add_argument("--db")
        p.add_argument("--spool-dir")
        if name == "backfill":
            # --dry-run is the default; writing must be asked for explicitly.
            p.add_argument("--write", action="store_true")
            p.add_argument("--dry-run", action="store_true")

    try:
        args = parser.parse_args(argv)
    except SystemExit as e:
        return e.code if isinstance(e.code, int) else 2

    if args.cmd not in ("index", "serve", "backfill"):
        parser.print_usage(sys.stderr)
        return 2

    overrides: dict = {}
    if args.projects_dir:
        overrides["claude_projects_dir"] = Path(args.projects_dir)
    if args.db:
        overrides["db_path"] = Path(args.db)
    if args.spool_dir:
        overrides["spool_dir"] = Path(args.spool_dir)
    cfg = load(overrides)

    # Before the `Store` is opened, not after: opening it at all is the thing
    # being avoided.
    if args.cmd == "index":
        served = _defer_index_to_server(cfg)
        if served is not None:
            print(json.dumps(served, indent=2))
            return 0

    if args.cmd == "backfill" and _refuse_backfill_while_panel_up(cfg):
        return 2

    # Held for the whole serve, and taken BEFORE the Store is constructed:
    # Store() itself executes SCHEMA and the additive COLUMN_MIGRATIONS
    # ALTERs, so it is already a write, and the boot sequence after it --
    # journal replay into an empty table, reconcile/prune of stray
    # launching rows, the scheduler/refresh threads -- all mutate state a
    # live panel may have in flight. A second `serve` that reached
    # uvicorn's bind would fail only there, after journaling an
    # `indeterminate` flip of the first panel's rows; the lock refuses it
    # here, before any of that. Scoped to the database's directory, so a
    # second panel on a different port sharing this DB is refused too --
    # the corruption is in the DB, not the port. The fd is released on
    # every exit path below; a hard kill needs no cleanup because the
    # kernel drops the flock with the process.
    serve_lock_fd: int | None = None
    if args.cmd == "serve":
        serve_lock_fd = _acquire_serve_lock(cfg)
        if serve_lock_fd is None:
            print(f"bridge serve: a panel is already running for database "
                  f"{cfg.db_path} (lock {_serve_lock_path(cfg)}); refusing "
                  "to start a second writer", file=sys.stderr)
            return 2

    try:
        return _run_db_command_with_store(args, cfg)
    finally:
        if serve_lock_fd is not None:
            _release_serve_lock(serve_lock_fd)


def _run_db_command_with_store(args, cfg) -> int:
    store = Store(cfg.db_path)

    if args.cmd == "index":
        def progress(done: int, total: int) -> None:
            if done % 250 == 0 or done == total:
                print(f"  {done}/{total} files", file=sys.stderr)

        stats = asdict(reindex(store, cfg, progress=progress))
        # After database loss the retained journal is the only copy of any
        # handoff, so indexing is where recovery happens. Guarded on an empty
        # table, so a routine index never resurrects a consumed handoff.
        stats["handoffs_rebuilt"] = spool.rebuild_if_empty(store, cfg.spool_dir).drained
        stats["schedules_rebuilt"] = schedspool.rebuild_if_empty(
            store, cfg.spool_dir, now_epoch()
        ).restored
        print(json.dumps(stats, indent=2))
        store.close()
        return 0

    if args.cmd == "backfill":
        from bridge import backfill

        stats = backfill.run(store, cfg, write=args.write and not args.dry_run)
        print(json.dumps(asdict(stats), indent=2))
        store.close()
        return 0

    import uvicorn

    from bridge import launcher, scheduler
    from bridge.api import create_app

    # Recovery before anything else touches the authored tables. After
    # `rm bridge.db` the journal is the only copy of every handoff and schedule,
    # and while a panel is up `bridge index` cannot replay it: it defers to
    # `/api/refresh`, which reindexes transcripts and nothing else. Under the
    # LaunchAgent a panel is always up, so this boot is where recovery happens.
    # First, too, because replay only ever runs into an EMPTY table: the boot
    # drain in `create_app` would ingest a spooled handoff and shut it out.
    # `OSError` only, matching that drain: an unreadable spool must not stop
    # the panel, and a programming error must still be loud.
    try:
        spool.rebuild_if_empty(store, cfg.spool_dir)
        schedspool.rebuild_if_empty(store, cfg.spool_dir, now_epoch())
    except OSError:
        log.exception("journal rebuild failed; serving without it")

    # Collect stale prompt files here rather than in `create_app`. A manual
    # `bridge serve` is the only recurring event this process has -- there is no
    # background loop to hang it off -- and the suite builds apps directly with
    # configs that still point `launches_dir` at the real `~/.bridge`, so a
    # collector inside `create_app` would delete real provenance under test.
    #
    # `OSError` only, matching the boot drain: an unreadable directory must not
    # stop the panel, but a programming error in the collector must still be
    # loud. Called through the module so the suite's guard can see the path.
    try:
        launcher.gc_prompt_files(cfg.launches_dir)
    except OSError:
        pass

    # Any row still `launching` here was claimed by a process that never got
    # to record a terminal status -- almost always this same command, killed
    # between claim and finish on its previous run. Reconciling before the
    # scheduler thread starts means the first tick never finds a stray row it
    # could double-fire.
    #
    # Journal before flipping, and flip only what was journalled. An unjournalled
    # row must be LEFT `launching`: a future job claimed by run-now, flipped
    # without its record and then lost to a database failure, replays as
    # `pending` and fires a second time -- the exact hole this change closes.
    # Left alone, the next boot reconciles it again.
    reconcilable = []
    for run_id in store.launching_scheduled_run_ids():
        try:
            schedspool.journal_status(
                run_id, "indeterminate", now_epoch(), cfg.spool_dir
            )
        except OSError:
            log.exception("failed to journal reconcile of %r; leaving it", run_id)
            continue
        reconcilable.append(run_id)
    stray = store.reconcile_launching(now_epoch(), reconcilable)
    if stray:
        log.info("reconciled %d stray 'launching' scheduled run(s)", stray)

    # A launch row still `pending` at boot belongs to a process that died
    # before recording an outcome; the spawn may or may not have happened, so
    # it can only ever be marked `indeterminate`, never silently retried. The
    # launch row itself is derived data, but a handoff it claimed is not: it is
    # journalled, so the same journal-then-flip rule as the scheduled runs
    # above applies. Flipped without its record, the next rebuild would put a
    # prompt that may already have run back in the queue.
    stray_ids = store.pending_launch_ids()
    claimed = store.claimed_handoffs(stray_ids)
    reconcilable_launches = []
    for launch_id in stray_ids:
        handoff_id = claimed.get(launch_id)
        if handoff_id is not None:
            try:
                spool.journal_status(
                    handoff_id, "indeterminate", now_epoch(), cfg.spool_dir
                )
            except OSError:
                log.exception(
                    "failed to journal reconcile of handoff %r; leaving it",
                    handoff_id,
                )
                continue
        reconcilable_launches.append(launch_id)
    stray_launches = store.reconcile_pending_launches(reconcilable_launches)
    if stray_launches:
        log.info("reconciled %d stray 'pending' launch(es)", stray_launches)

    # Same policy as `gc_prompt_files` above, for the same reason: startup is
    # the only recurring event this process has. Finished runs only -- the
    # store's own guard -- so nothing still owed a launch is ever reaped.
    #
    # Journal before deleting, and skip any row we could not journal. Without
    # the `pruned` record the row is gone from the database but still a creation
    # record on disk, and the next rebuild brings it back. Retention can wait a
    # boot; journal integrity cannot.
    reapable = []
    for run_id in store.prunable_scheduled_run_ids(
        now_epoch() - SCHEDULED_RUN_RETENTION_DAYS * 86400
    ):
        try:
            schedspool.journal_status(run_id, "pruned", now_epoch(), cfg.spool_dir)
        except OSError:
            log.exception("failed to journal prune of %r; leaving it", run_id)
            continue
        reapable.append(run_id)
    reaped = store.prune_scheduled_runs(reapable)
    if reaped:
        log.info("pruned %d finished scheduled run(s)", reaped)

    # The scheduler is a thread, not a second process, so it shares this same
    # `Store` connection rather than opening its own -- one sole writer, same
    # as the request handlers. It belongs here and not in `create_app`: the
    # suite builds apps directly for route tests, and none of them may spawn a
    # background thread that claims and fires real scheduled runs.
    stop = threading.Event()
    notifier = ChangeNotifier()
    refresh_coordinator = RefreshCoordinator(store, cfg, on_change=notifier.bump)
    refresh_thread = threading.Thread(
        target=refresh_coordinator.run_periodic, args=(stop,), daemon=True
    )
    refresh_thread.start()
    # A watcher that fails to start (e.g. the platform's file-events backend is
    # unavailable) must not stop the server -- the periodic refresh thread
    # above still covers changes, just on its ~15s interval instead of instantly.
    watcher = FileWatcher(
        cfg.claude_projects_dir,
        on_change=refresh_coordinator.run_once,
        # Only the directories `reindex` actually reads: a change anywhere else
        # fires a full rescan that cannot find anything. See `indexed_dirs`.
        watch_dir=indexed_dirs(cfg.claude_projects_dir),
    )
    try:
        watcher.start()
    except Exception:  # noqa: BLE001 - the periodic refresh still covers changes
        log.exception("file watcher failed to start; falling back to periodic reindex")
    t = threading.Thread(
        target=scheduler.run_scheduler,
        args=(store, cfg, stop, launcher.launch),
        daemon=True,
    )
    t.start()

    # On its OWN thread, separate from the 15s refresh loop: `git ls-remote`
    # can hang on a bad network, and that must never stall indexing or
    # shutdown -- see `UpdateChecker`'s docstring.
    update_checker = UpdateChecker(enabled=cfg.update_check_enabled)
    update_thread = threading.Thread(
        target=update_checker.run_periodic, args=(stop,), daemon=True
    )
    update_thread.start()

    try:
        uvicorn.run(
            create_app(store, cfg, launch_fn=launcher.launch,
                       refresh_coordinator=refresh_coordinator,
                       notifier=notifier, update_checker=update_checker),
            host="127.0.0.1", port=cfg.port,
        )
    finally:
        watcher.stop()
        # `update_thread` shares `stop` with the scheduler/refresh threads, but
        # `_shutdown_scheduler` (which sets it) hasn't run yet -- set it here
        # too so this join can actually observe the signal instead of just
        # blocking for the full timeout. A bounded join keeps shutdown from
        # waiting on a mid-flight `git ls-remote`; the thread is a daemon, so
        # the process still exits even if this times out.
        stop.set()
        update_thread.join(timeout=5.0)
        _shutdown_scheduler(stop, t, store, refresh_thread, watcher=watcher)
    return 0


def _shutdown_scheduler(
    stop: threading.Event, t: threading.Thread, store: Store,
    refresh_thread: threading.Thread | None = None,
    watcher: FileWatcher | None = None,
    join_timeout: float = 30.0,
) -> None:
    """Stop the scheduler thread, then close the store -- but only once the
    thread has actually stopped touching it.

    A tick can be mid-launch (a `create_launch` INSERT, a `finish_scheduled_run`
    UPDATE) when the timeout expires; closing the connection out from under it
    then turns a clean shutdown into a closed-connection error on that tick. If
    the thread is still alive after `join_timeout` -- a hung launch -- skip the
    close entirely: the daemon dies with the process, and WAL durability does
    not require an explicit `close()`.

    The watcher's own `stop()` (join + timeout) is expected to have already
    been called by the caller before this runs -- it is not repeated here.
    But a watcher-triggered `run_once()` reindex can still be mid-flight if
    that join timed out, so its liveness joins the same guard: `store.close()`
    must wait on the watcher too, or a reindex still touching the store races
    the close.
    """
    stop.set()
    t.join(timeout=join_timeout)
    if refresh_thread is not None:
        refresh_thread.join(timeout=join_timeout)
    if (
        not t.is_alive()
        and (refresh_thread is None or not refresh_thread.is_alive())
        and (watcher is None or not watcher.is_alive())
    ):
        store.close()


def main(argv: list[str] | None = None) -> int:
    from bridge.cli import main as cli_main

    return cli_main(argv)


if __name__ == "__main__":
    raise SystemExit(main())
