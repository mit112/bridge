import logging
import os
import sqlite3
import stat
import threading
from datetime import datetime, timezone
from pathlib import Path

import pytest

from bridge import store as bridge_store
from bridge.models import Handoff, Launch, ScheduledRun, SessionRecord
from bridge.store import WORKED_TOKENS, Store, to_epoch
from tests.conftest import launch_by_session

DEMO = "/Users/you/dev/demo"


@pytest.fixture
def store(tmp_path):
    s = Store(tmp_path / "sub" / "t.db")
    yield s
    s.close()


def rec(sid="s1", **kw):
    base = dict(
        session_id=sid, transcript_path=f"/t/{sid}.jsonl",
        project_path="/Users/you/dev/demo", title="T",
        started_at="2026-07-30T10:00:00.000Z", ended_at="2026-07-30T11:00:00.000Z",
        model="claude-opus-5", effort="high", git_branch="main",
        user_msgs=1, assistant_msgs=2, tokens_in=5, tokens_out=6,
    )
    base.update(kw)
    return SessionRecord(**base)


def handoff(hid="h1", **kw):
    base = dict(
        id=hid, project_path="/Users/you/dev/demo",
        next_prompt="pick up where this left off", summary="did some work",
        source_session_id="sess-1", suggested_model="claude-opus-5",
        suggested_effort="high", created_at=1000,
    )
    base.update(kw)
    return Handoff(**base)


# Pre-assigned session ids, in the lowercase 8-4-4-4-12 form `claude` validates.
SID_A = "aaaaaaaa-1111-4111-8111-111111111111"
SID_B = "bbbbbbbb-2222-4222-8222-222222222222"


def launch(project_id, lid="l1", **kw):
    base = dict(
        id=lid, project_id=project_id, mode="terminal", prompt="do the thing",
        handoff_id="h1", session_id=SID_A, model="claude-opus-5", effort="high",
        launched_at=2000,
    )
    base.update(kw)
    return Launch(**base)


def _job(store, sid="j1", scheduled_for=1000, **kw):
    from bridge.models import ScheduledRun
    job = ScheduledRun(id=sid, project_path="/p", prompt="go", mode="background",
                       scheduled_for=scheduled_for, created_at=500, **kw)
    return store.create_scheduled_run(job)


def test_claim_one_due_claims_exactly_one_pending_job_at_or_before_now(store):
    _job(store, "a", scheduled_for=1000)
    _job(store, "b", scheduled_for=2000)          # future
    row = store.claim_one_due(now=1500)
    assert row["id"] == "a" and row["status"] == "launching" and row["claimed_at"] == 1500
    assert store.claim_one_due(now=1500) is None    # b is future; a already launching


def test_claim_one_due_is_a_single_winner_under_a_repeat_claim(store):
    _job(store, "a", scheduled_for=1000)
    assert store.claim_one_due(now=1500)["id"] == "a"
    assert store.claim_one_due(now=1500) is None     # already launching, not re-claimed


def test_a_contended_claim_on_one_row_has_exactly_one_winner(store):
    """Two callers arriving together on the SAME row: one claims it, one gets None.

    The sequential tests above call the claim twice from one thread, which only
    proves the row is no longer `pending` the second time. The claim that
    ARCHITECTURE's Durability section actually makes -- a run-now cannot
    double-fire -- is about contention: the scheduler tick thread and an HTTP
    run-now share one `Store`, so both can be inside `claim_specific` for the
    same id at once. What makes that safe is `WHERE ... AND status='pending'`
    plus the rowcount check; without them both callers read a claimed row back
    and the job fires twice.
    """
    _job(store, "a", scheduled_for=1000)
    gate = threading.Barrier(4)
    claims: list = []
    errors: list[Exception] = []

    def racer():
        try:
            gate.wait(timeout=5)      # nobody claims until everybody is here
            claims.append(store.claim_specific("a"))
        except Exception as e:        # noqa: BLE001
            errors.append(e)

    threads = [threading.Thread(target=racer) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10)
        assert not t.is_alive(), "a claiming thread never finished"

    assert errors == []
    winners = [c for c in claims if c is not None]
    assert len(winners) == 1, f"{len(winners)} callers claimed the same run"
    assert winners[0]["status"] == "launching"
    # And the scheduler tick cannot pick up what run-now already took.
    assert store.claim_one_due(now=1500) is None


def test_claim_one_due_fires_a_job_due_exactly_at_now(store):
    _job(store, "a", scheduled_for=1500)      # due exactly at `now`
    row = store.claim_one_due(now=1500)
    assert row is not None and row["id"] == "a"   # `<=`, not `<`: due-now must fire


def test_finish_requires_a_prior_launching_and_records_terminal_fields(store):
    _job(store, "a", scheduled_for=1000)
    store.claim_one_due(now=1500)
    store.finish_scheduled_run("a", status="fired", launch_id="L1", fired_at=1600)
    r = store.get_scheduled_run("a")
    assert r["status"] == "fired" and r["launch_id"] == "L1" and r["fired_at"] == 1600
    assert r["completed_at"] is not None


def test_edit_and_cancel_only_touch_pending(store):
    _job(store, "a", scheduled_for=1000)
    assert store.edit_pending("a", prompt="new", scheduled_for=1200) is True
    assert store.get_scheduled_run("a")["prompt"] == "new"
    store.claim_one_due(now=1500)
    assert store.edit_pending("a", prompt="later") is False   # launching, immutable
    assert store.cancel_pending("a") is False


def test_cancel_pending_marks_cancelled(store):
    _job(store, "a", scheduled_for=1000)
    assert store.cancel_pending("a") is True
    assert store.get_scheduled_run("a")["status"] == "cancelled"
    assert store.claim_one_due(now=1500) is None              # cancelled never claimed


def test_unclaim_returns_a_launching_job_to_pending(store):
    _job(store, "a", scheduled_for=1000)
    store.claim_one_due(now=1500)                             # leaves it 'launching'
    assert store.unclaim("a") is True
    row = store.get_scheduled_run("a")
    assert row["status"] == "pending"
    assert row["claimed_at"] is None
    # And genuinely re-claimable, not just relabelled.
    assert store.claim_one_due(now=1500)["id"] == "a"


def test_unclaim_of_a_non_launching_row_is_a_no_op(store):
    _job(store, "a", scheduled_for=1000)                      # still 'pending'
    assert store.unclaim("a") is False
    assert store.get_scheduled_run("a")["status"] == "pending"


def test_reconcile_launching_flips_strays_to_indeterminate(store):
    _job(store, "a", scheduled_for=1000)
    store.claim_one_due(now=1500)                             # leaves it 'launching'
    assert store.reconcile_launching(9000, ["a"]) == 1
    assert store.get_scheduled_run("a")["status"] == "indeterminate"


def test_prunable_ids_names_the_rows_a_prune_would_delete(store):
    _terminal(store, "old-failed")
    store.conn.execute(
        "UPDATE scheduled_runs SET completed_at=100 WHERE id='old-failed'"
    )
    _job(store, "old-pending", scheduled_for=100)

    assert store.prunable_scheduled_run_ids(before_epoch=1000) == ["old-failed"]
    # Naming them must not delete them -- the caller journals in between.
    assert store.get_scheduled_run("old-failed") is not None


def test_prunable_ids_is_empty_when_nothing_is_old_enough(store):
    assert store.prunable_scheduled_run_ids(before_epoch=1000) == []


def test_prune_deletes_exactly_the_ids_it_is_given(store):
    _terminal(store, "a")
    _terminal(store, "b")

    assert store.prune_scheduled_runs(["a"]) == 1
    assert store.get_scheduled_run("a") is None
    assert store.get_scheduled_run("b") is not None


def test_prune_of_an_empty_list_touches_nothing(store):
    _terminal(store, "a")

    assert store.prune_scheduled_runs([]) == 0
    assert store.get_scheduled_run("a") is not None


def test_launching_ids_names_the_strays_reconcile_would_flip(store):
    _job(store, "a", scheduled_for=1000)
    store.claim_one_due(now=1500)

    assert store.launching_scheduled_run_ids() == ["a"]
    assert store.get_scheduled_run("a")["status"] == "launching"


# --- Codex review finding #4: a stray 'pending' launch (and any handoff it
#     claimed) must be reconcilable at boot, mirroring scheduled runs -------


def test_pending_launch_ids_names_the_strays_reconcile_would_flip(store):
    pid = store.upsert_project("/d", "d")
    # left at its default outcome='pending'
    store.create_launch(launch(pid, "l1", handoff_id=None))

    assert store.pending_launch_ids() == ["l1"]


def test_reconcile_pending_launches_flips_the_launch_and_its_claimed_handoff(store):
    pid = store.upsert_project("/d", "d")
    store.create_handoff(handoff("h1"), pid)
    assert store.claim_queued_handoff("h1", pid) is not None  # -> 'launching'
    store.create_launch(launch(pid, "l1", handoff_id="h1"))

    assert store.reconcile_pending_launches(["l1"]) == 1

    assert store.conn.execute("SELECT outcome FROM launches WHERE id=?", ("l1",)).fetchone()["outcome"] == "indeterminate"
    assert store.get_handoff("h1")["status"] == "indeterminate"


def test_reconcile_pending_launches_leaves_a_handoff_free_launch_alone(store):
    """A launch with no handoff_id (`bridge launch` given a bare prompt) has
    nothing to reconcile beyond its own outcome -- the handoff-side UPDATE
    must be skipped rather than matching every row with `status='launching'`
    across every project."""
    pid = store.upsert_project("/d", "d")
    store.create_launch(launch(pid, "l1", handoff_id=None))

    assert store.reconcile_pending_launches(["l1"]) == 1
    assert store.conn.execute("SELECT outcome FROM launches WHERE id=?", ("l1",)).fetchone()["outcome"] == "indeterminate"


def test_reconcile_pending_launches_of_an_empty_list_touches_nothing(store):
    pid = store.upsert_project("/d", "d")
    store.create_launch(launch(pid, "l1", handoff_id=None))

    assert store.reconcile_pending_launches([]) == 0
    assert store.conn.execute("SELECT outcome FROM launches WHERE id=?", ("l1",)).fetchone()["outcome"] == "pending"


def test_a_missed_run_can_be_retried(store):
    """Without this a replayed job is a dead end: retry rejects it and run-now
    requires `pending`, leaving the user to retype the schedule."""
    job = ScheduledRun(
        id="m1", project_path=DEMO, prompt="p", mode="background",
        scheduled_for=100, created_at=100, status="missed",
    )
    store.create_scheduled_run(job)

    row = store.retry_terminal("m1", new_id="m2")

    assert row is not None
    assert row["status"] == "launching"
    assert row["retry_of"] == "m1"


def test_claim_specific_claims_a_pending_job_by_id(store):
    _job(store, "a", scheduled_for=9999)                      # far future
    assert store.claim_specific("a")["status"] == "launching"
    assert store.claim_specific("a") is None                 # not pending anymore


def test_finish_scheduled_run_is_a_noop_when_not_launching(store):
    _job(store, "a", scheduled_for=1000)
    assert store.cancel_pending("a") is True                 # status is now 'cancelled'
    store.finish_scheduled_run("a", status="fired", launch_id="L1", fired_at=1600)
    r = store.get_scheduled_run("a")
    assert r["status"] == "cancelled"
    assert r["launch_id"] is None
    assert r["fired_at"] is None


def _terminal(store, sid, status="failed", **kw):
    """Drive a job all the way to a terminal status the honest way."""
    _job(store, sid, **kw)
    store.claim_specific(sid)
    store.finish_scheduled_run(sid, status=status, error="boom")
    return sid


def test_retry_terminal_copies_a_failed_job_into_a_new_claimed_row(store):
    """The whole point of the endpoint: `source_handoff_id` survives the retry.

    The panel's old retry POSTed `/api/launch` with no handoff at all, so a
    schedule created FROM a handoff could be retried successfully and still
    leave the original handoff sitting queued forever.
    """
    _terminal(store, "a", source_handoff_id="h1", summary="s", model="m",
              effort="high", permission_mode="acceptEdits")
    row = store.retry_terminal("a", new_id="a-retry", now=7000)
    assert row is not None
    assert row["id"] == "a-retry"
    assert row["retry_of"] == "a"
    assert row["source_handoff_id"] == "h1"
    assert row["status"] == "launching" and row["claimed_at"] == 7000
    # Claimed at creation, so `_fire_claimed_job` can take it with no second
    # transition -- and `scheduled_for` is now, because it is firing now.
    assert row["scheduled_for"] == 7000 and row["created_at"] == 7000
    for column in ("project_path", "prompt", "summary", "model", "effort",
                   "mode", "permission_mode"):
        assert row[column] == store.get_scheduled_run("a")[column]
    # The failure itself is history, not something a retry overwrites.
    original = store.get_scheduled_run("a")
    assert original["status"] == "failed" and original["error"] == "boom"


def test_retry_terminal_also_recovers_an_indeterminate_job(store):
    """A crash-stranded job is never auto-retried, so a manual one is the
    only recovery path it has."""
    _job(store, "a", scheduled_for=1000)
    store.claim_one_due(now=1500)
    store.reconcile_launching(9000, store.launching_scheduled_run_ids())
    assert store.get_scheduled_run("a")["status"] == "indeterminate"
    assert store.retry_terminal("a", new_id="a2", now=9500) is not None


@pytest.mark.parametrize("prepare", [
    lambda s: _job(s, "a"),                                   # pending
    lambda s: (_job(s, "a"), s.claim_specific("a")),          # launching
    lambda s: _terminal(s, "a", status="fired"),              # already succeeded
    lambda s: (_job(s, "a"), s.cancel_pending("a")),          # dismissed on purpose
])
def test_retry_terminal_refuses_anything_but_a_failed_or_indeterminate_job(store, prepare):
    prepare(store)
    assert store.retry_terminal("a", new_id="a2", now=7000) is None
    assert store.get_scheduled_run("a2") is None


def test_retry_terminal_refuses_a_second_retry_of_the_same_job(store):
    """Two tabs, or a double click that outran the button's own disable, must
    not produce two launches from one failure."""
    _terminal(store, "a")
    assert store.retry_terminal("a", new_id="a2", now=7000) is not None
    assert store.retry_terminal("a", new_id="a3", now=7001) is None
    assert store.get_scheduled_run("a3") is None


def test_a_retry_that_failed_can_itself_be_retried(store):
    """One retry per row, chained -- the row a user sees failing is always the
    newest one, and that is the one its Retry button names."""
    _terminal(store, "a")
    store.retry_terminal("a", new_id="a2", now=7000)
    store.finish_scheduled_run("a2", status="failed", error="again")
    row = store.retry_terminal("a2", new_id="a3", now=7100)
    assert row is not None and row["retry_of"] == "a2"


def test_retry_terminal_is_none_for_an_id_nothing_ever_created(store):
    assert store.retry_terminal("nope", new_id="x", now=7000) is None


def test_scheduled_runs_pages_without_losing_the_active_first_order(store):
    for i in range(5):
        _job(store, f"j{i}", scheduled_for=1000 + i)
    store.claim_specific("j4")
    store.finish_scheduled_run("j4", status="fired")

    everything = [r["id"] for r in store.scheduled_runs()]
    assert everything[-1] == "j4"                       # terminal sinks to the end
    assert [r["id"] for r in store.scheduled_runs(limit=2)] == everything[:2]
    assert [r["id"] for r in store.scheduled_runs(limit=2, offset=2)] == everything[2:4]
    # An offset with no limit is the rest of the list, not an empty page.
    assert [r["id"] for r in store.scheduled_runs(offset=3)] == everything[3:]
    assert store.count_scheduled_runs() == 5
    assert store.count_scheduled_runs(status="fired") == 1


def test_prune_scheduled_runs_deletes_only_old_terminal_rows(store):
    _terminal(store, "old-failed")
    store.conn.execute("UPDATE scheduled_runs SET completed_at=100 WHERE id='old-failed'")
    _job(store, "old-pending", scheduled_for=100)         # ancient, but still due
    _job(store, "claimed", scheduled_for=100)
    store.claim_specific("claimed")                        # launching: in flight
    _terminal(store, "recent-failed")                      # completed_at = now

    ids = store.prunable_scheduled_run_ids(before_epoch=1000)
    assert store.prune_scheduled_runs(ids) == 1
    assert store.get_scheduled_run("old-failed") is None
    for survivor in ("old-pending", "claimed", "recent-failed"):
        assert store.get_scheduled_run(survivor) is not None


def test_prune_scheduled_runs_reaps_cancelled_rows_too(store):
    _job(store, "a")
    store.cancel_pending("a")
    store.conn.execute("UPDATE scheduled_runs SET completed_at=100 WHERE id='a'")
    ids = store.prunable_scheduled_run_ids(before_epoch=1000)
    assert store.prune_scheduled_runs(ids) == 1


def test_pragmas_are_set(store):
    assert store.conn.execute("pragma journal_mode").fetchone()[0].lower() == "wal"
    assert store.conn.execute("pragma foreign_keys").fetchone()[0] == 1
    assert store.conn.execute("pragma busy_timeout").fetchone()[0] == 5000


def test_archive_missing_sets_status_and_stamps_when_we_acted(store):
    pid = store.upsert_project("/gone/for/good", "gone")
    store.archive_missing(pid, at=1_780_000_000)
    row = store.get_project(pid)
    assert row["status"] == "archived"
    assert row["missing_archived_at"] == 1_780_000_000


def test_creates_parent_directory(tmp_path):
    s = Store(tmp_path / "deep" / "nested" / "b.db")
    assert (tmp_path / "deep" / "nested" / "b.db").exists()
    s.close()


# --- Codex review finding #12: the data directory and its files must not be
#     world-readable ---------------------------------------------------------
#
# A fresh store previously left its directory at the default umask (0755)
# and its db/-wal/-shm files at 0644 -- all of them readable by every other
# local account, despite carrying complete handoff and schedule prompt text.


def _mode(path) -> int:
    return stat.S_IMODE(os.stat(path).st_mode)


def test_a_fresh_store_locks_down_its_directory_and_database_file(tmp_path):
    db_path = tmp_path / "sub" / "b.db"
    s = Store(db_path)
    try:
        assert _mode(db_path.parent) == 0o700
        assert _mode(db_path) == 0o600
    finally:
        s.close()


def test_wal_and_shm_sidecars_are_also_locked_down(tmp_path):
    db_path = tmp_path / "sub" / "b.db"
    s = Store(db_path)
    try:
        for suffix in ("-wal", "-shm"):
            sidecar = db_path.with_name(db_path.name + suffix)
            assert sidecar.exists(), f"expected WAL mode to create {sidecar.name}"
            assert _mode(sidecar) == 0o600
    finally:
        s.close()


def test_reopening_an_existing_store_corrects_permissions_left_by_an_older_version(
    tmp_path,
):
    """A pre-fix install left its directory and file at the default umask;
    the fix must correct them on the very next open, not only on first
    creation."""
    db_path = tmp_path / "sub" / "b.db"
    s = Store(db_path)
    s.close()
    os.chmod(db_path.parent, 0o755)
    os.chmod(db_path, 0o644)

    s2 = Store(db_path)
    try:
        assert _mode(db_path.parent) == 0o700
        assert _mode(db_path) == 0o600
    finally:
        s2.close()


def test_upsert_project_is_idempotent(store):
    a = store.upsert_project("/Users/you/dev/demo", "demo")
    b = store.upsert_project("/Users/you/dev/demo", "demo")
    assert a == b
    assert len(store.projects()) == 1


def test_hidden_projects_excluded_by_default(store):
    pid = store.upsert_project("/x", "x")
    store.set_project_status(pid, "hidden")
    assert store.projects() == []
    assert len(store.projects(include_hidden=True)) == 1


def test_upsert_session_updates_every_mutable_column(store):
    """Every column in the ON CONFLICT clause must actually update.

    Dropping any single column from the clause must fail this test.
    """
    pid = store.upsert_project("/Users/you/dev/demo", "demo")
    store.upsert_session(rec(), pid)

    updated = rec(
        title="Updated", started_at="2026-07-31T01:00:00.000Z",
        ended_at="2026-07-31T02:00:00.000Z", model="claude-sonnet-5",
        effort="low", git_branch="feature", user_msgs=7, assistant_msgs=9,
        last_prompt="next thing", tokens_in=11, tokens_out=22,
        tokens_cache_create=33, tokens_cache_read=44, sidechain_tokens=55,
        interrupted=True, transcript_path="/t/moved.jsonl",
    )
    store.upsert_session(updated, pid)

    rows = store.sessions(pid)
    assert len(rows) == 1
    row = rows[0]
    for column, expected in [
        ("title", "Updated"),
        ("started_at", "2026-07-31T01:00:00.000Z"),
        ("ended_at", "2026-07-31T02:00:00.000Z"),
        ("model", "claude-sonnet-5"),
        ("effort", "low"),
        ("git_branch", "feature"),
        ("user_msgs", 7),
        ("assistant_msgs", 9),
        ("last_prompt", "next thing"),
        ("tokens_in", 11),
        ("tokens_out", 22),
        ("tokens_cache_create", 33),
        ("tokens_cache_read", 44),
        ("sidechain_tokens", 55),
        ("interrupted", 1),
        ("transcript_path", "/t/moved.jsonl"),
    ]:
        assert row[column] == expected, column
    assert row["ended_epoch"] == to_epoch("2026-07-31T02:00:00.000Z")


def test_latest_session_is_most_recent_by_ended_at(store):
    pid = store.upsert_project("/d", "d")
    store.upsert_session(rec("old", ended_at="2026-07-01T00:00:00.000Z"), pid)
    store.upsert_session(rec("new", ended_at="2026-07-30T00:00:00.000Z"), pid)
    assert store.latest_session(pid)["id"] == "new"


def test_scan_state_roundtrip(store):
    assert store.get_scan_state("/t/a.jsonl") is None
    store.set_scan_state("/t/a.jsonl", 100, 1.5, 90, "s1")
    row = store.get_scan_state("/t/a.jsonl")
    assert (row["size"], row["parsed_offset"], row["session_id"]) == (100, 90, "s1")
    store.set_scan_state("/t/a.jsonl", 200, 2.5, 190, "s1")
    assert store.get_scan_state("/t/a.jsonl")["parsed_offset"] == 190


def test_token_totals_respects_since(store):
    pid = store.upsert_project("/d", "d")
    store.upsert_session(rec("a", ended_at="2026-07-30T10:00:00.000Z",
                             tokens_in=10, tokens_out=10), pid)
    store.upsert_session(rec("b", ended_at="2026-01-01T00:00:00.000Z",
                             tokens_in=99, tokens_out=99), pid)
    store.upsert_session(rec("c", ended_at="2026-07-30T00:00:00.000Z",
                             tokens_in=3, tokens_out=4), pid)
    # 2026-07-30T00:00:00Z == 1785369600
    # 20 from "a" + 7 from "c" sitting exactly on the cutoff (>= is inclusive)
    assert store.token_totals(pid, 1785369600) == 27


def test_concurrent_writers_do_not_error_or_lose_rows(tmp_path):
    """Concurrent writers across connections neither error nor lose rows.

    This exercises real thread interleaving and row-count integrity. It does
    NOT isolate `journal_mode=WAL` or `PRAGMA busy_timeout`: Python's
    `sqlite3.connect(timeout=...)` supplies an equivalent busy-retry, so this
    test passes with both PRAGMAs removed. Their values are asserted directly
    in test_pragmas_are_set instead.
    """
    db = tmp_path / "c.db"
    main = Store(db)
    pid = main.upsert_project("/d", "d")
    errors: list[Exception] = []
    barrier = threading.Barrier(4)

    def worker(n: int):
        s = Store(db)
        try:
            barrier.wait()  # All four threads start simultaneously
            for i in range(20):
                s.upsert_session(rec(f"s{n}-{i}"), pid)
        except Exception as e:  # noqa: BLE001
            errors.append(e)
        finally:
            s.close()

    threads = [threading.Thread(target=worker, args=(n,)) for n in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10)
        assert not t.is_alive(), "a writer thread never finished"
    assert errors == []
    assert len(main.sessions(pid, limit=1000)) == 80
    main.close()


def test_reopen_preserves_data(tmp_path):
    """Reopening an existing DB replays SCHEMA idempotently without loss."""
    db = tmp_path / "m.db"
    s = Store(db)
    pid = s.upsert_project("/d", "d")
    s.upsert_session(rec(), pid)
    s.close()
    s2 = Store(db)
    assert len(s2.sessions(pid)) == 1
    s2.close()


def test_additive_column_migration_is_idempotent(tmp_path, monkeypatch):
    """A newly appended column must apply once and survive later opens.

    SQLite has no ADD COLUMN IF NOT EXISTS, so a naive schema replay would
    raise `duplicate column name` on the second open. This is the test that
    makes the spec's additive-migration doctrine real.
    """
    import bridge.store as store_mod

    db = tmp_path / "mig.db"
    s = Store(db)
    pid = s.upsert_project("/d", "d")
    s.upsert_session(rec(), pid)
    s.close()

    monkeypatch.setattr(
        store_mod, "COLUMN_MIGRATIONS", {"sessions": {"note": "TEXT"}}
    )

    s2 = Store(db)  # applies the ALTER
    cols = {r["name"] for r in s2.conn.execute("PRAGMA table_info(sessions)")}
    assert "note" in cols
    assert len(s2.sessions(pid)) == 1  # data preserved
    s2.close()

    s3 = Store(db)  # must NOT raise "duplicate column name"
    assert len(s3.sessions(pid)) == 1
    s3.close()


def test_transaction_rolls_back_on_error(store):
    """A failed transaction must leave neither write applied."""
    pid = store.upsert_project("/d", "d")
    try:
        with store.transaction():
            store.set_scan_state("/t/x.jsonl", 100, 1.0, 50, "sx")
            store.upsert_session(rec("sx"), pid)
            raise RuntimeError("boom")
    except RuntimeError:
        pass
    assert store.get_scan_state("/t/x.jsonl") is None
    assert store.sessions(pid) == []


def test_transaction_commits_both_writes(store):
    pid = store.upsert_project("/d", "d")
    with store.transaction():
        store.set_scan_state("/t/y.jsonl", 100, 1.0, 50, "sy")
        store.upsert_session(rec("sy"), pid)
    assert store.get_scan_state("/t/y.jsonl")["parsed_offset"] == 50
    assert len(store.sessions(pid)) == 1


def test_alias_map_round_trips_what_was_set(store):
    store.set_alias("/old/a", "/new/a")
    store.set_alias("/old/b", "/new/b")
    assert store.alias_map() == {"/old/a": "/new/a", "/old/b": "/new/b"}


def test_alias_map_is_empty_before_anything_is_seeded(store):
    assert store.alias_map() == {}


def test_reseeding_an_alias_replaces_its_target(store):
    """Seeding runs on every index, so the same alias is written repeatedly.
    It must update in place rather than raising on the primary key."""
    store.set_alias("/old/a", "/new/a")
    store.set_alias("/old/a", "/newer/a")
    assert store.alias_map() == {"/old/a": "/newer/a"}


# --- Codex review finding #14: an alias added AFTER the first index must
#     still merge what is already there -----------------------------------
#
# `set_alias` used to only write the alias row. Seeding it BEFORE the first
# index (the common case: config declares a move up front) works because
# nothing has been attributed to the old path yet -- but an alias added
# LATER left the old project's sessions, handoffs, and launches exactly
# where they were, since an unchanged transcript is never re-scanned to
# notice the alias exists now. The old, now-orphaned card stayed forever.


def test_an_alias_added_after_indexing_merges_the_existing_project(store):
    old_pid = store.upsert_project("/old/path", "path")
    store.upsert_session(rec("s1", project_path="/old/path"), old_pid)
    store.create_handoff(handoff("h1", project_path="/old/path"), old_pid)
    store.create_launch(launch(old_pid, "l1", handoff_id="h1"))

    store.set_alias("/old/path", "/new/path")

    projects = store.projects()
    assert [p["path"] for p in projects] == ["/new/path"]
    new_pid = projects[0]["id"]
    assert {s["id"] for s in store.sessions(new_pid)} == {"s1"}
    assert {h["id"] for h in store.handoffs(new_pid)} == {"h1"}
    assert {l["id"] for l in store.launches(new_pid)} == {"l1"}
    # The old row is gone outright, not just emptied -- nothing left to
    # render as a second, orphaned card.
    assert store.project_by_path("/old/path") is None


def test_an_alias_added_after_indexing_creates_the_canonical_project_if_new(store):
    """The canonical path may never have been indexed at all yet (a project
    renamed to a path Claude has not been reopened under) -- the merge must
    still create it rather than assuming it already exists."""
    old_pid = store.upsert_project("/old/path", "path")
    store.upsert_session(rec("s1", project_path="/old/path"), old_pid)

    store.set_alias("/old/path", "/brand/new/path")

    projects = store.projects()
    assert [p["path"] for p in projects] == ["/brand/new/path"]
    assert {s["id"] for s in store.sessions(projects[0]["id"])} == {"s1"}


def test_set_alias_before_any_indexing_is_a_no_op_beyond_the_alias_itself(store):
    """The common case (config declares a move up front): no project row
    exists yet for the alias path, so there is nothing to merge."""
    store.set_alias("/old/path", "/new/path")
    assert store.projects() == []
    assert store.alias_map() == {"/old/path": "/new/path"}


def test_second_handoff_supersedes_the_first_and_both_survive(store):
    """A card shows exactly one next step, but nothing is thrown away."""
    pid = store.upsert_project("/d", "d")
    store.create_handoff(handoff("h1", created_at=100), pid)
    store.create_handoff(handoff("h2", created_at=200), pid)

    assert store.queued_handoff(pid)["id"] == "h2"
    assert store.get_handoff("h1")["status"] == "superseded"
    assert {r["id"] for r in store.handoffs(pid)} == {"h1", "h2"}
    queued = [r["id"] for r in store.handoffs(pid) if r["status"] == "queued"]
    assert queued == ["h2"], "exactly one handoff may be queued per project"


def test_supersede_and_insert_are_atomic(store):
    """If the insert fails, the previous handoff must still be queued.

    Superseding outside the transaction would leave the project with its old
    prompt retired and no new one queued — worse than either outcome alone. A
    NOT NULL violation on next_prompt stands in for any insert failure.
    """
    pid = store.upsert_project("/d", "d")
    store.create_handoff(handoff("h1"), pid)

    with pytest.raises(sqlite3.IntegrityError):
        store.create_handoff(handoff("h2", next_prompt=None), pid)

    still_queued = store.queued_handoff(pid)
    assert still_queued is not None, (
        "rollback left the project with nothing queued: the supersede committed "
        "without the insert"
    )
    assert still_queued["id"] == "h1"
    assert store.get_handoff("h1")["status"] == "queued"
    assert store.get_handoff("h2") is None


def test_reinserting_the_queued_handoff_does_not_supersede_itself(store):
    """The re-drain case. Without the `id<>?` guard, ingesting the same spool
    file twice supersedes the row it is re-inserting and the project ends up
    with nothing queued — silently losing the prompt it was protecting."""
    pid = store.upsert_project("/d", "d")
    store.create_handoff(handoff("h1"), pid)
    store.create_handoff(handoff("h1"), pid)

    assert store.queued_handoff(pid) is not None
    assert store.queued_handoff(pid)["id"] == "h1"
    assert len(store.handoffs(pid)) == 1


def test_reinserting_a_consumed_handoff_does_not_resurrect_it(store):
    pid = store.upsert_project("/d", "d")
    store.create_handoff(handoff("h1"), pid)
    store.set_handoff_status("h1", "consumed")
    store.create_handoff(handoff("h1"), pid)
    assert store.get_handoff("h1")["status"] == "consumed"
    assert store.queued_handoff(pid) is None


def test_two_sessions_coexist(store):
    """Two sessions on one project each keep their own queued handoff."""
    pid = store.upsert_project("/proj/a", "a")
    store.create_handoff(
        handoff("h1", project_path="/proj/a", next_prompt="plan",
                source_session_id="sess-1"), pid)
    store.create_handoff(
        handoff("h2", project_path="/proj/a", next_prompt="ui",
                source_session_id="sess-2"), pid)
    ids = {r["id"] for r in store.queued_handoffs(pid)}
    assert ids == {"h1", "h2"}


def test_same_session_supersedes(store):
    pid = store.upsert_project("/proj/a", "a")
    store.create_handoff(
        handoff("h1", project_path="/proj/a", next_prompt="v1",
                source_session_id="sess-1"), pid)
    store.create_handoff(
        handoff("h2", project_path="/proj/a", next_prompt="v2",
                source_session_id="sess-1"), pid)
    rows = store.queued_handoffs(pid)
    assert [r["id"] for r in rows] == ["h2"]
    assert store.get_handoff("h1")["status"] == "superseded"


def test_null_session_never_supersedes(store):
    pid = store.upsert_project("/proj/a", "a")
    store.create_handoff(
        handoff("h1", project_path="/proj/a", next_prompt="a",
                source_session_id=None), pid)
    store.create_handoff(
        handoff("h2", project_path="/proj/a", next_prompt="b",
                source_session_id=None), pid)
    ids = {r["id"] for r in store.queued_handoffs(pid)}
    assert ids == {"h1", "h2"}


def test_redrain_is_idempotent_and_leaves_siblings(store):
    """Re-inserting an already-queued handoff (spool re-drain) must not
    supersede a sibling from another session."""
    pid = store.upsert_project("/proj/a", "a")
    h = handoff("h1", project_path="/proj/a", next_prompt="plan",
                source_session_id="sess-1")
    store.create_handoff(h, pid)
    store.create_handoff(
        handoff("h2", project_path="/proj/a", next_prompt="ui",
                source_session_id="sess-2"), pid)
    store.create_handoff(h, pid)  # re-drain of h1
    ids = {r["id"] for r in store.queued_handoffs(pid)}
    assert ids == {"h1", "h2"}


def test_handoffs_are_scoped_to_their_project(store):
    a = store.upsert_project("/a", "a")
    b = store.upsert_project("/b", "b")
    store.create_handoff(handoff("ha", project_path="/a"), a)
    store.create_handoff(handoff("hb", project_path="/b"), b)
    # Queueing for one project must not supersede another's.
    assert store.queued_handoff(a)["id"] == "ha"
    assert store.queued_handoff(b)["id"] == "hb"


# --- `overtaken`: has a later session actually DONE WORK since this prompt
# --- was written? Supersession is scoped to the source session, so a session
# --- started outside Bridge leaves its predecessor's handoff queued forever;
# --- this is the computed signal that says so, and it never writes a status.
# ---
# --- The rule used to be "any session STARTED since". That marked every row on
# --- a busy project, the newest included, because 94% of the sessions on this
# --- machine are one-message glances. Now a later session has to have written a
# --- handoff of its own, or to have cost `WORKED_TOKENS` of real traffic.


def _iso(epoch: int) -> str:
    """The ISO shape a transcript writes, which is what `started_at` stores."""
    return datetime.fromtimestamp(epoch, timezone.utc).isoformat().replace(
        "+00:00", "Z"
    )


def _worked(sid: str, started: int, **kw) -> SessionRecord:
    """A later session that plainly did work: over the token threshold."""
    return rec(sid, started_at=_iso(started),
               tokens_in=WORKED_TOKENS, tokens_out=0, **kw)


def _glance(sid: str, started: int, **kw) -> SessionRecord:
    """Opened, one question, closed. `rec`'s defaults are already this shape
    (1 user message, 11 tokens); the epoch is what varies."""
    return rec(sid, started_at=_iso(started), **kw)


def test_a_substantive_later_session_overtakes_a_handoff(store):
    pid = store.upsert_project("/proj/a", "a")
    store.create_handoff(
        handoff("h1", project_path="/proj/a", source_session_id="sess-1",
                created_at=1_000_000), pid)
    store.upsert_session(_worked("later", 1_000_060), pid)

    assert store.queued_handoffs(pid)[0]["overtaken"] == 1


def test_a_later_session_that_did_nothing_does_not_overtake(store):
    """The change of rule, stated as a test.

    A session that opened, asked one question and closed did not move the
    project, and the prompt saved before it is still the next thing to do. The
    old rule marked this handoff purely because a process started.
    """
    pid = store.upsert_project("/proj/a", "a")
    store.create_handoff(
        handoff("h1", project_path="/proj/a", source_session_id="sess-1",
                created_at=1_000_000), pid)
    store.upsert_session(_glance("aborted", 1_000_060), pid)

    assert store.queued_handoffs(pid)[0]["overtaken"] == 0


def test_the_token_threshold_is_the_boundary_it_says_it_is(store):
    """One token either side of `WORKED_TOKENS`, so the constant is what the
    query reads rather than a number that happens to agree with it."""
    pid = store.upsert_project("/proj/a", "a")
    store.create_handoff(
        handoff("h1", project_path="/proj/a", source_session_id="sess-1",
                created_at=1_000_000), pid)
    store.upsert_session(
        rec("under", started_at=_iso(1_000_060),
            tokens_in=WORKED_TOKENS - 2, tokens_out=1), pid)
    assert store.queued_handoffs(pid)[0]["overtaken"] == 0

    store.upsert_session(
        rec("over", started_at=_iso(1_000_070),
            tokens_in=WORKED_TOKENS - 1, tokens_out=1), pid)
    assert store.queued_handoffs(pid)[0]["overtaken"] == 1


def test_a_later_session_that_wrote_its_own_handoff_overtakes_however_cheap(store):
    """Writing a handoff is a session declaring it reached a real boundary.

    That is definitive whatever it cost, so it is its own clause: this session
    is under the token threshold and still overtakes. Its OWN handoff is not
    overtaken by it -- the session started before it wrote it.
    """
    pid = store.upsert_project("/proj/a", "a")
    store.create_handoff(
        handoff("old", project_path="/proj/a", source_session_id="sess-1",
                created_at=1_000_000), pid)
    store.upsert_session(_glance("boundary", 1_000_500), pid)
    store.create_handoff(
        handoff("its-own", project_path="/proj/a",
                source_session_id="boundary", created_at=1_001_000), pid)

    by_id = {r["id"]: r["overtaken"] for r in store.queued_handoffs(pid)}

    assert by_id == {"old": 1, "its-own": 0}


def test_the_rule_still_discriminates_with_no_session_meta_present(store):
    """`~/.claude/usage-data/session-meta` is empty on the real machine, and
    ARCHITECTURE calls the source "Optional, incomplete". A rule that leaned on
    it would mark nothing at all -- the opposite failure, and invisible in a
    test that populates the meta files itself. Nothing in this module reads
    that directory: both clauses live in `sessions` and `handoffs`, and they
    still separate a glance from real work with no meta anywhere on disk.
    """
    imports = [
        line for line in Path(bridge_store.__file__)
        .read_text(encoding="utf-8").splitlines()
        if line.startswith(("import ", "from "))
    ]
    assert not [line for line in imports if "sessionmeta" in line]

    pid = store.upsert_project("/proj/a", "a")
    store.create_handoff(
        handoff("glanced-at", project_path="/proj/a", source_session_id="s0",
                created_at=1_000_000), pid)
    store.upsert_session(_glance("nothing", 1_000_100), pid)
    store.create_handoff(
        handoff("worked-on", project_path="/proj/a", source_session_id="s1",
                created_at=1_000_200), pid)
    store.upsert_session(_worked("something", 1_000_300), pid)

    by_id = {r["id"]: r["overtaken"] for r in store.queued_handoffs(pid)}

    assert by_id == {"glanced-at": 1, "worked-on": 1}
    # ...and it is the WORK that decided it, not the passage of sessions: drop
    # the working session and both rows go back to full weight.
    store.conn.execute("DELETE FROM sessions WHERE id='something'")
    assert {r["overtaken"] for r in store.queued_handoffs(pid)} == {0}


def test_the_newest_handoff_is_not_privileged_by_ordering(store):
    """Freshness falls out of the evidence, not out of the sort.

    The project's NEWEST queued handoff -- the one nothing has been written
    after -- is judged on exactly the same evidence as any other row. A glance
    after it leaves it at full weight (the old rule marked it); a session that
    did work overtakes it (a rule that spared row one on principle would not).
    """
    pid = store.upsert_project("/proj/a", "a")
    store.create_handoff(
        handoff("newest", project_path="/proj/a", source_session_id="s0",
                created_at=1_000_000), pid)
    assert [r["id"] for r in store.queued_handoffs(pid)] == ["newest"]

    store.upsert_session(_glance("just-looked", 1_000_100), pid)
    assert store.queued_handoffs(pid)[0]["overtaken"] == 0

    store.upsert_session(_worked("did-work", 1_000_200), pid)
    assert store.queued_handoffs(pid)[0]["overtaken"] == 1


def test_a_session_started_before_the_handoff_does_not_overtake_it(store):
    """The direction of the comparison is half the predicate.

    The handoff's OWN source session started before the prompt was written --
    that is the normal case for every handoff ever captured, and it is a
    working session by definition, so a reversed or unanchored comparison would
    badge every row on the panel as overtaken.
    """
    pid = store.upsert_project("/proj/a", "a")
    store.upsert_session(_worked("sess-1", 999_000), pid)
    store.create_handoff(
        handoff("h1", project_path="/proj/a", source_session_id="sess-1",
                created_at=1_000_000), pid)

    assert store.queued_handoffs(pid)[0]["overtaken"] == 0


def test_a_handoff_with_no_session_at_all_is_not_overtaken(store):
    pid = store.upsert_project("/proj/a", "a")
    store.create_handoff(
        handoff("h1", project_path="/proj/a", source_session_id=None,
                created_at=1_000_000), pid)

    assert store.queued_handoffs(pid)[0]["overtaken"] == 0


def test_overtaken_is_decided_per_handoff_not_per_project(store):
    """One working session between two handoffs marks the older one and only it.

    A project-level "has anything worked lately" flag would mark both, which is
    the failure that makes the signal useless: the newest handoff was written
    AFTER that session started and is exactly the one still worth running.
    """
    pid = store.upsert_project("/proj/a", "a")
    store.create_handoff(
        handoff("old", project_path="/proj/a", source_session_id="sess-1",
                created_at=1_000_000), pid)
    store.upsert_session(_worked("between", 1_000_500), pid)
    store.create_handoff(
        handoff("new", project_path="/proj/a", source_session_id="sess-2",
                created_at=1_001_000), pid)

    by_id = {r["id"]: r["overtaken"] for r in store.queued_handoffs(pid)}

    assert by_id == {"old": 1, "new": 0}


def test_overtaken_ignores_another_projects_sessions(store):
    pid = store.upsert_project("/proj/a", "a")
    other = store.upsert_project("/proj/b", "b")
    store.create_handoff(
        handoff("h1", project_path="/proj/a", source_session_id="sess-1",
                created_at=1_000_000), pid)
    store.upsert_session(_worked("elsewhere", 1_000_060), other)

    assert store.queued_handoffs(pid)[0]["overtaken"] == 0


def test_overtaken_leaves_the_stored_status_alone(store):
    """A presentation signal, not a state transition: Dismiss is still the only
    thing that retires a handoff, so the row stays `queued` and stays listed."""
    pid = store.upsert_project("/proj/a", "a")
    store.create_handoff(
        handoff("h1", project_path="/proj/a", source_session_id="sess-1",
                created_at=1_000_000), pid)
    store.upsert_session(_worked("later", 1_000_060), pid)

    rows = store.queued_handoffs(pid)
    assert [r["id"] for r in rows] == ["h1"]
    assert rows[0]["overtaken"] == 1
    assert store.get_handoff("h1")["status"] == "queued"


def test_an_unparseable_started_at_never_overtakes_a_handoff(store):
    """`started_at` is a transcript-supplied string; `strftime` returns NULL for
    anything it cannot read, and NULL must fail the comparison rather than
    badge the handoff on a timestamp nobody could parse."""
    pid = store.upsert_project("/proj/a", "a")
    store.create_handoff(
        handoff("h1", project_path="/proj/a", source_session_id="sess-1",
                created_at=1_000_000), pid)
    store.upsert_session(
        rec("broken", started_at="not a timestamp",
            tokens_in=WORKED_TOKENS, tokens_out=0), pid)
    store.upsert_session(
        rec("missing", started_at=None,
            tokens_in=WORKED_TOKENS, tokens_out=0), pid)

    assert store.queued_handoffs(pid)[0]["overtaken"] == 0


def test_consumed_at_is_stamped_only_by_the_consumed_transition(store):
    pid = store.upsert_project("/d", "d")
    store.create_handoff(handoff("h1"), pid)
    store.set_handoff_status("h1", "dismissed")
    assert store.get_handoff("h1")["consumed_at"] is None
    store.set_handoff_status("h1", "consumed")
    stamped = store.get_handoff("h1")["consumed_at"]
    assert stamped is not None
    store.set_handoff_status("h1", "queued")  # must not clear the stamp
    assert store.get_handoff("h1")["consumed_at"] == stamped


def test_update_handoff_kind_changes_only_the_kind(store):
    """The panel's kind PATCH needs a write that touches nothing else.

    `set_handoff_status` stamps `consumed_at` on the consumed transition; a
    kind change is not a status change, so reusing it would either stamp a
    queued row as consumed or leave the kind unrecorded. This primitive must
    move `kind` alone -- prompt, status and `consumed_at` all survive it.
    """
    pid = store.upsert_project("/d", "d")
    store.create_handoff(handoff("h1", next_prompt="keep me", kind="next"), pid)
    before = dict(store.get_handoff("h1"))

    store.update_handoff_kind("h1", "blocked")

    row = store.get_handoff("h1")
    assert row["kind"] == "blocked"
    assert row["next_prompt"] == before["next_prompt"]
    assert row["status"] == before["status"]
    assert row["consumed_at"] is None
    assert row["consumed_at"] == before["consumed_at"]

    # And back: `next` is a real value again, not a reset to NULL.
    store.update_handoff_kind("h1", "next")
    assert store.get_handoff("h1")["kind"] == "next"


def test_set_handoff_status_with_expect_loses_the_race_instead_of_clobbering(
    store, caplog
):
    """A dismiss that lands while a spawn is in flight must win.

    `launch()` claims a handoff to `launching` and `_started` consumes it, so
    without the guard a panel dismiss between those two points is silently
    overwritten with `consumed`. The write is discarded, not raised -- the
    session really is running -- but it must be logged.
    """
    pid = store.upsert_project("/d", "d")
    store.create_handoff(handoff("h1"), pid)
    store.set_handoff_status("h1", "dismissed")

    with caplog.at_level(logging.WARNING):
        store.set_handoff_status("h1", "consumed", expect="launching")

    assert store.get_handoff("h1")["status"] == "dismissed"
    assert store.get_handoff("h1")["consumed_at"] is None
    assert "write discarded" in caplog.text

    # The same call against the state it expects still lands.
    store.claim_queued_handoff("h1", pid)  # no-op: not queued
    store.set_handoff_status("h1", "queued")
    assert store.claim_queued_handoff("h1", pid) is not None
    store.set_handoff_status("h1", "consumed", expect="launching")
    assert store.get_handoff("h1")["status"] == "consumed"


def test_a_handoff_requires_a_real_project(store):
    """The FK is enforced, so a handoff can never dangle off a missing project."""
    with pytest.raises(sqlite3.IntegrityError):
        store.create_handoff(handoff("h1"), 424242)


def test_upsert_project_does_not_reset_an_existing_status(store):
    """Re-indexing upserts every project it sees, so an archived project must
    survive the upsert. This is what makes a status set from outside the
    config's archive list durable."""
    pid = store.upsert_project("/d", "d")
    store.set_project_status(pid, "archived")
    assert store.upsert_project("/d", "d") == pid
    assert store.get_project(pid)["status"] == "archived"


# --- Phase 3: the launcher ---------------------------------------------------


def test_a_launch_round_trips_and_is_found_by_its_session_id(store):
    """The terminal-mode path: the id is pre-assigned, so the row is the join.

    Two launches exist so the join has to *select* rather than return the only
    row there is.
    """
    pid = store.upsert_project("/d", "d")
    store.create_handoff(handoff("h1"), pid)
    store.create_launch(launch(pid, "l1"))
    store.create_launch(launch(pid, "l2", session_id=SID_B, launched_at=3000))

    row = launch_by_session(store, SID_A)
    assert row["id"] == "l1"
    assert (row["project_id"], row["handoff_id"], row["mode"]) == (pid, "h1", "terminal")
    assert (row["model"], row["effort"]) == ("claude-opus-5", "high")
    assert row["prompt"] == "do the thing"
    assert row["launched_at"] == 2000
    assert row["outcome"] == "pending", "the row is written before the spawn"

    store.set_launch_outcome("l1", "started")
    assert launch_by_session(store, SID_A)["outcome"] == "started"
    assert launch_by_session(store, SID_B)["outcome"] == "pending", "one row moved"
    assert [r["id"] for r in store.launches(pid)] == ["l2", "l1"]


def test_sessions_page_by_offset_and_expose_a_project_scoped_total(store):
    pid = store.upsert_project("/d", "d")
    other = store.upsert_project("/e", "e")
    store.upsert_session(rec(sid="stray", ended_at="2026-07-30T09:00:00.000Z"), other)
    for i in range(5):
        store.upsert_session(rec(sid=f"s{i}", ended_at=f"2026-07-30T1{i}:00:00.000Z"), pid)

    newest_first = [f"s{i}" for i in range(4, -1, -1)]
    assert [r["id"] for r in store.sessions(pid, limit=2)] == newest_first[:2]
    assert [r["id"] for r in store.sessions(pid, limit=2, offset=2)] == newest_first[2:4]
    assert [r["id"] for r in store.sessions(pid, limit=2, offset=4)] == newest_first[4:]
    # A page past the end is empty, never an error, and the total is unaffected.
    assert store.sessions(pid, limit=2, offset=10) == []
    assert store.count_sessions(pid) == 5  # the stray in `other` is not counted


def test_handoffs_page_by_offset_and_expose_a_total(store):
    pid = store.upsert_project("/d", "d")
    for i in range(5):
        store.create_handoff(
            handoff(hid=f"h{i}", source_session_id=f"sess-{i}", created_at=1000 + i), pid
        )

    newest_first = [f"h{i}" for i in range(4, -1, -1)]
    assert [r["id"] for r in store.handoffs(pid, limit=2)] == newest_first[:2]
    assert [r["id"] for r in store.handoffs(pid, limit=2, offset=2)] == newest_first[2:4]
    assert store.handoffs(pid, limit=2, offset=10) == []
    assert store.count_handoffs(pid) == 5


def test_launches_page_by_offset_and_expose_a_total(store):
    pid = store.upsert_project("/d", "d")
    store.create_handoff(handoff("h1"), pid)
    for i in range(5):
        store.create_launch(
            launch(pid, lid=f"l{i}", session_id=None, launched_at=2000 + i)
        )

    newest_first = [f"l{i}" for i in range(4, -1, -1)]
    assert [r["id"] for r in store.launches(pid, limit=2)] == newest_first[:2]
    assert [r["id"] for r in store.launches(pid, limit=2, offset=2)] == newest_first[2:4]
    assert store.launches(pid, limit=2, offset=10) == []
    assert store.count_launches(pid) == 5


# --- server-side sort + table-local filter (P2 detail-table controls) --------
# Sorting is server-side by necessity: the history tables are paged, so a
# client reorder of the visible slice would misorder every row past the cap.
# `?sort=` values come from a per-table WHITELIST -- an unknown key falls back
# to the default column and can never reach the SQL, so no raw column name is
# ever interpolated.


def test_sessions_sort_by_a_whitelisted_column_in_either_direction(store):
    pid = store.upsert_project("/d", "d")
    # `lo` ended most recently but carries the fewest tokens; `hi` is the
    # reverse -- so the token sort has to disagree with the default ended sort
    # for the assertions to mean anything.
    store.upsert_session(
        rec(sid="lo", tokens_in=1, tokens_out=1, ended_at="2026-07-30T12:00:00.000Z"),
        pid,
    )
    store.upsert_session(
        rec(sid="hi", tokens_in=90, tokens_out=9, ended_at="2026-07-30T10:00:00.000Z"),
        pid,
    )
    assert [r["id"] for r in store.sessions(pid)] == ["lo", "hi"]  # default: ended desc
    assert [r["id"] for r in store.sessions(pid, sort="tokens", direction="desc")] == [
        "hi", "lo",
    ]
    assert [r["id"] for r in store.sessions(pid, sort="tokens", direction="asc")] == [
        "lo", "hi",
    ]


def test_an_unknown_sort_key_falls_back_to_the_default_column(store):
    pid = store.upsert_project("/d", "d")
    store.upsert_session(rec(sid="a", ended_at="2026-07-30T12:00:00.000Z"), pid)
    store.upsert_session(rec(sid="b", ended_at="2026-07-30T10:00:00.000Z"), pid)
    # A hand-typed or hostile key is neither honoured nor interpolated: it
    # simply renders the default ended-desc order.
    assert [r["id"] for r in store.sessions(pid, sort="tokens); DROP TABLE sessions--")] == [
        "a", "b",
    ]


def test_sessions_filter_by_model_narrows_rows_and_total_with_stable_facets(store):
    pid = store.upsert_project("/d", "d")
    store.upsert_session(rec(sid="a", model="claude-opus-5"), pid)
    store.upsert_session(rec(sid="b", model="claude-sonnet-5"), pid)
    store.upsert_session(rec(sid="c", model="claude-opus-5"), pid)
    store.upsert_session(rec(sid="d", model=None), pid)

    assert store.count_sessions(pid) == 4
    assert store.count_sessions(pid, model="claude-opus-5") == 2
    assert {r["id"] for r in store.sessions(pid, model="claude-opus-5")} == {"a", "c"}
    # Facets are over the whole set (never the current slice), a null model is
    # not an offerable facet, and the order is stable (by name).
    assert store.session_model_facets(pid) == [
        ("claude-opus-5", 2),
        ("claude-sonnet-5", 1),
    ]


def test_handoffs_filter_by_status_with_facets_over_the_unfiltered_set(store):
    pid = store.upsert_project("/d", "d")
    for i in range(4):
        store.create_handoff(
            handoff(hid=f"h{i}", source_session_id=f"s{i}", created_at=1000 + i), pid
        )
    store.set_handoff_status("h0", "consumed")
    store.set_handoff_status("h1", "consumed")

    assert store.count_handoffs(pid) == 4
    assert store.count_handoffs(pid, status="consumed") == 2
    assert {r["id"] for r in store.handoffs(pid, status="queued")} == {"h2", "h3"}
    assert store.handoff_status_facets(pid) == [("consumed", 2), ("queued", 2)]


def test_launches_filter_by_outcome_with_facets_and_a_column_sort(store):
    pid = store.upsert_project("/d", "d")
    store.create_launch(launch(
        pid, "l1", handoff_id=None, session_id=None,
        outcome="started", mode="terminal", launched_at=2001,
    ))
    store.create_launch(launch(
        pid, "l2", handoff_id=None, session_id=None,
        outcome="error", mode="background", launched_at=2002,
    ))
    store.create_launch(launch(
        pid, "l3", handoff_id=None, session_id=None,
        outcome="started", mode="terminal", launched_at=2003,
    ))

    assert store.count_launches(pid) == 3
    assert store.count_launches(pid, outcome="started") == 2
    assert {r["id"] for r in store.launches(pid, outcome="started")} == {"l1", "l3"}
    assert store.launch_outcome_facets(pid) == [("error", 1), ("started", 2)]
    # mode asc puts the one `background` row ahead of the two `terminal` rows.
    assert store.launches(pid, sort="mode", direction="asc")[0]["id"] == "l2"


def test_a_launch_needs_no_handoff_behind_it(store):
    """An ad-hoc prompt typed into the panel has no queued handoff to consume."""
    pid = store.upsert_project("/d", "d")
    store.create_launch(launch(pid, "l1", handoff_id=None))
    assert launch_by_session(store, SID_A)["handoff_id"] is None


def test_a_launch_cannot_reference_a_handoff_that_does_not_exist(store):
    """The FK is enforced, so `launches.handoff_id` can never dangle."""
    pid = store.upsert_project("/d", "d")
    with pytest.raises(sqlite3.IntegrityError):
        store.create_launch(launch(pid, "l1", handoff_id="no-such-handoff"))


def test_set_launch_session_fills_in_both_ids_after_a_background_spawn(store):
    """`claude --bg` mints its own id, so the row starts with neither.

    A NOT NULL `session_id` would force a placeholder here, and a placeholder in
    a correlation key is how a launch joins to the wrong session.
    """
    pid = store.upsert_project("/d", "d")
    store.create_launch(
        launch(pid, "l1", mode="background", session_id=None, handoff_id=None)
    )
    row = store.launches(pid)[0]
    assert (row["session_id"], row["short_id"]) == (None, None)
    assert launch_by_session(store, SID_A) is None

    store.set_launch_session("l1", SID_A, SID_A[:8])
    row = launch_by_session(store, SID_A)
    assert row["id"] == "l1"
    assert row["short_id"] == "aaaaaaaa"


# --- Phase 4 Task 6: the seven-day token series ------------------------------

SERIES_NOW = 1785600000


def _iso(epoch: int) -> str:
    from datetime import datetime, timezone

    return (datetime.fromtimestamp(epoch, timezone.utc)
            .strftime("%Y-%m-%dT%H:%M:%S.000Z"))


def _sess(store, pid, sid, ended_epoch, tokens_in=0, tokens_out=0, **kw):
    store.upsert_session(
        SessionRecord(session_id=sid, transcript_path=f"/t/{sid}",
                      ended_at=_iso(ended_epoch),
                      tokens_in=tokens_in, tokens_out=tokens_out, **kw),
        pid,
    )


def test_token_series_returns_one_bucket_per_day_oldest_first(store):
    pid = store.upsert_project("/p/series", "series")
    _sess(store, pid, "t-today-a", SERIES_NOW - 100, tokens_in=100, tokens_out=100)
    _sess(store, pid, "t-today-b", SERIES_NOW - 200, tokens_in=50, tokens_out=50)
    _sess(store, pid, "t-3ago", SERIES_NOW - 3 * 86400 - 100, tokens_in=25, tokens_out=25)

    series = store.token_series(pid, days=7, now=SERIES_NOW)

    assert len(series) == 7
    assert series[-1] == 300   # today is last
    assert series[3] == 50     # three days ago
    assert series[0] == 0      # no activity that day, present as a zero


# --- index_runs: the newest-row read and the cap that bounds the table ---
#
# `latest_index_run` used to scan the whole table into a temp B-tree on every
# call (diagnostics, dashboard, refresh, shell freshness all read it), and
# `record_index_run` appended forever, so the read degraded linearly with
# uptime and never self-healed. The composite index makes the read a walk to
# the first index entry; the cap keeps the pile -- and the walk -- bounded.


def _seed_index_runs(store, n, ran_at0=1_700_000_000):
    """Bulk-seed raw runs, bypassing `record_index_run`'s prune on purpose:
    this is the pile an existing install carries before the cap exists."""
    with store.transaction():
        store.conn.executemany(
            "INSERT INTO index_runs (ran_at, files_seen, files_scanned, "
            "lines_parsed, parse_errors, sessions_upserted, duration_ms) "
            "VALUES (?,?,?,?,?,?,?)",
            [(ran_at0 + i, 10, 5, 100, 0, 3, 42) for i in range(n)],
        )


def _index_run_count(store):
    return store.conn.execute("SELECT COUNT(*) FROM index_runs").fetchone()[0]


def _latest_plan(store):
    return " ".join(
        r["detail"] for r in store.conn.execute(
            "EXPLAIN QUERY PLAN SELECT * FROM index_runs "
            "ORDER BY ran_at DESC, id DESC LIMIT 1"))


def test_latest_index_run_uses_the_composite_index_not_a_scan(store):
    """The plan is the contract: without idx_index_runs_ran the read is a
    full SCAN plus a temp B-tree sort under the global Store lock, measured
    at 16ms on 200k rows here and 165ms at 2.1M rows on the dev machine."""
    _seed_index_runs(store, 300)
    plan = _latest_plan(store)
    # SQLite words a backward index walk "SCAN ... USING INDEX ..."; the two
    # tells of the old plan are the missing index and the temp B-tree sort.
    assert "USING INDEX idx_index_runs_ran" in plan, plan
    assert "USE TEMP B-TREE FOR ORDER BY" not in plan, plan


def test_record_index_run_prunes_to_the_cap(store):
    """One record after a pile exists brings the table back to the cap --
    which is also how an existing install heals on upgrade, with no startup
    housekeeping event to depend on."""
    store.index_run_cap = 100
    _seed_index_runs(store, 250)
    assert _index_run_count(store) == 250  # the raw seed really exceeded the cap

    store.record_index_run({}, ran_at=1_700_000_999, duration_ms=1)

    assert _index_run_count(store) == 100
    latest = store.latest_index_run()
    assert latest["ran_at"] == 1_700_000_999


def test_the_cap_keeps_the_newest_rows_not_the_oldest(store):
    """`ORDER BY ran_at DESC, id DESC` in the keep-list is what makes this a
    newest-N cap; an ASC slip would keep the first N and diagnostics would
    report a fossil as the latest run forever."""
    store.index_run_cap = 50
    _seed_index_runs(store, 120)
    store.record_index_run({"parse_errors": 7}, ran_at=1_700_000_999,
                           duration_ms=1)

    kept = [r["ran_at"] for r in store.conn.execute(
        "SELECT ran_at FROM index_runs ORDER BY ran_at ASC")]
    assert kept[0] == 1_700_000_000 + 71  # 120 seeded + 1 recorded - 50 kept
    assert kept[-1] == 1_700_000_999
    assert store.latest_index_run()["parse_errors"] == 7


def test_latest_index_run_breaks_ran_at_ties_by_id(store):
    """Two runs in the same second: the later insert wins. This is the
    semantics the composite index preserves -- `ORDER BY id DESC` alone
    would agree here but diverge if `ran_at` ever went non-monotonic, which
    is why the index is on (ran_at, id) and not on id."""
    store.record_index_run({"parse_errors": 1}, ran_at=500, duration_ms=1)
    store.record_index_run({"parse_errors": 2}, ran_at=500, duration_ms=1)
    assert store.latest_index_run()["parse_errors"] == 2


def test_token_series_pads_a_project_with_no_activity_at_all(store):
    pid = store.upsert_project("/p/quiet", "quiet")
    assert store.token_series(pid, days=7, now=SERIES_NOW) == [0] * 7


def test_token_series_excludes_activity_older_than_the_window(store):
    pid = store.upsert_project("/p/old", "old")
    _sess(store, pid, "t-old", SERIES_NOW - 30 * 86400, tokens_in=999, tokens_out=999)
    assert store.token_series(pid, days=7, now=SERIES_NOW) == [0] * 7


def test_token_series_does_not_leak_another_project_s_burn(store):
    mine = store.upsert_project("/p/mine", "mine")
    theirs = store.upsert_project("/p/theirs", "theirs")
    _sess(store, theirs, "t-theirs", SERIES_NOW - 100, tokens_in=500, tokens_out=500)
    assert store.token_series(mine, days=7, now=SERIES_NOW) == [0] * 7


def test_the_series_uses_the_same_token_definition_as_the_burn_text(store):
    """The sparkline sits inches from `token_totals`'s "23k today".

    `token_totals` sums tokens_in + tokens_out only. A series that also summed
    the cache columns would draw a line whose shape contradicts the number
    printed beside it, and nothing would ever flag it.
    """
    pid = store.upsert_project("/p/defn", "defn")
    _sess(store, pid, "t-defn", SERIES_NOW - 100, tokens_in=10, tokens_out=5,
          tokens_cache_create=1000, tokens_cache_read=2000)

    assert store.token_series(pid, days=1, now=SERIES_NOW)[-1] == 15
    assert (store.token_series(pid, days=1, now=SERIES_NOW)[-1]
            == store.token_totals(pid, SERIES_NOW - 86400))
