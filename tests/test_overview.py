import dataclasses
import re
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

import bridge.api as api_mod
import bridge.cards as cards_mod
from bridge import agents
from bridge.agents import AgentsState
from bridge.api import create_app
from bridge.config import load
from bridge.models import GitState, Handoff, LiveSession, ScheduledRun, SessionRecord
from bridge.cards import build_cards
from bridge.overview import (
    RECENT_LIMIT,
    UP_NEXT_LIMIT,
    _attention_from_cards,
    build_overview,
)
from bridge.store import Store
from tests.conftest import fake_launch_fn


def _cfg(tmp_path):
    return load({"db_path": tmp_path / "overview.db", "spool_dir": tmp_path / "spool"})


def _ended(minutes_ago: int) -> str:
    return (datetime.now(timezone.utc) - timedelta(minutes=minutes_ago)).isoformat()


def test_attention_ladder_orders_kinds_and_pins_correct_hrefs(tmp_path):
    """Ladder ordering (handoff -> running -> stale -> schedule_failure) and
    the exact context-sensitive primary action for each kind, including the
    exact interpolated project id -- a mutation that swapped hrefs or ids
    must fail this."""
    cfg = _cfg(tmp_path)
    store = Store(cfg.db_path)
    now = 10_000

    handoff_id = store.upsert_project("/p/handoff", "handoff-project")
    store.create_handoff(Handoff(
        id="h1", project_path="/p/handoff", next_prompt="keep going",
        summary="finish the thing", created_at=now,
    ), handoff_id)

    running_id = store.upsert_project("/p/running", "running-project")

    stale_id = store.upsert_project("/p/stale", "stale-project")

    store.upsert_project("/p/failure-target", "failure-target")
    store.restore_scheduled_run(ScheduledRun(
        id="run-failed", project_path="/p/failure-target", prompt="do the thing",
        mode="interactive", scheduled_for=now - 100, created_at=now - 200,
        status="failed", completed_at=now - 50, error="boom",
    ))

    def probe(path: str) -> GitState:
        if path == "/p/stale":
            return GitState(
                status="ok", branch="main", dirty_count=3,
                oldest_uncommitted_at=now - 100 * 3600,
            )
        return GitState(status="ok", branch="main", dirty_count=0)

    def agents_fn() -> AgentsState:
        return AgentsState(status="ok", sessions=[LiveSession(
            session_id="live-1", cwd="/p/running", kind="interactive", status="busy",
        )])

    model = build_overview(store, cfg, now=now, probe_fn=probe, agents_fn=agents_fn)

    kinds = [item.kind for item in model.attention]
    assert kinds == ["handoff", "running", "stale"]
    # Three PROJECTS need a human; the failed run is counted as a run.
    assert model.attention_total == 3
    assert model.schedule_failures == 1

    handoff_item, running_item, stale_item = model.attention

    assert handoff_item.project_id == handoff_id
    assert handoff_item.primary_action.label == "Continue in Terminal"
    assert handoff_item.primary_action.href == f"/project/{handoff_id}?tab=current"
    assert model.attention[0].meta["path"] == "/p/handoff"  # hero renders a path footer

    assert running_item.project_id == running_id
    assert running_item.primary_action.label == "Open project"
    assert running_item.primary_action.href == f"/project/{running_id}"

    assert stale_item.project_id == stale_id
    assert stale_item.primary_action.label == "Review project state"
    assert stale_item.primary_action.href == f"/project/{stale_id}"

    store.close()


def test_attention_is_bounded_without_repeating_omitted_risks_as_recent(tmp_path):
    """Removing the cap recreates the multi-screen card wall; deriving Recent
    from only the displayed slice repeats omitted stale projects as if quiet."""
    cfg = _cfg(tmp_path)
    store = Store(cfg.db_path)
    now = 100_000
    expected_limit = 3
    for i in range(expected_limit + 2):
        store.upsert_project(f"/p/stale-{i}", f"stale-{i}")
    quiet_id = store.upsert_project("/p/quiet", "quiet")

    def probe(path: str) -> GitState:
        if path.startswith("/p/stale-"):
            return GitState(
                status="ok", branch="main", dirty_count=1,
                oldest_uncommitted_at=now - 100 * 3600,
            )
        return GitState(status="ok", branch="main", dirty_count=0)

    model = build_overview(
        store, cfg, now=now, probe_fn=probe,
        agents_fn=lambda: AgentsState(status="ok", sessions=[]),
    )

    assert len(model.attention) == expected_limit
    assert model.attention_total == expected_limit + 2
    assert [item.title for item in model.attention] == [
        f"stale-{i}" for i in range(expected_limit)
    ]
    assert [row.project_id for row in model.recent] == [quiet_id]
    store.close()


def test_schedule_failure_excludes_already_retried_originals(tmp_path):
    cfg = _cfg(tmp_path)
    store = Store(cfg.db_path)
    now = 10_000
    store.upsert_project("/p/retried", "retried-project")
    store.upsert_project("/p/unretried", "unretried-project")

    # The original failure: its status stays "failed" forever once retried.
    store.restore_scheduled_run(ScheduledRun(
        id="orig", project_path="/p/retried", prompt="p", mode="interactive",
        scheduled_for=now - 500, created_at=now - 600, status="failed",
        completed_at=now - 400, error="boom",
    ))
    # The retry: a fresh row that references the original via `retry_of`.
    store.restore_scheduled_run(ScheduledRun(
        id="retry-1", project_path="/p/retried", prompt="p", mode="interactive",
        scheduled_for=now + 100, created_at=now - 300, status="pending",
        retry_of="orig",
    ))
    # A genuinely unretried failure must still surface.
    store.restore_scheduled_run(ScheduledRun(
        id="unretried", project_path="/p/unretried", prompt="p",
        mode="interactive", scheduled_for=now - 500, created_at=now - 600,
        status="failed", completed_at=now - 350, error="oops",
    ))

    model = build_overview(
        store, cfg, now=now,
        probe_fn=lambda path: GitState(status="ok", branch="main"),
        agents_fn=lambda: AgentsState(status="ok", sessions=[]),
    )

    failure_run_ids = [item.meta["run_id"] for item in model.attention
                       if item.kind == "schedule_failure"]
    assert failure_run_ids == ["unretried"]

    store.close()


def test_schedule_failures_keep_true_total_and_show_newest_three_first(tmp_path):
    cfg = _cfg(tmp_path)
    store = Store(cfg.db_path)
    now = 10_000
    completed_ats = [100, 500, 300, 700, 200, 600, 400]
    for i, completed_at in enumerate(completed_ats):
        path = f"/p/fail{i}"
        store.upsert_project(path, f"fail-project-{i}")
        store.restore_scheduled_run(ScheduledRun(
            id=f"fail-{i}", project_path=path, prompt="p", mode="interactive",
            scheduled_for=now - 1000, created_at=now - 1000, status="failed",
            completed_at=completed_at, error="boom",
        ))

    model = build_overview(
        store, cfg, now=now,
        probe_fn=lambda path: GitState(status="ok", branch="main"),
        agents_fn=lambda: AgentsState(status="ok", sessions=[]),
    )

    failures = [item for item in model.attention if item.kind == "schedule_failure"]
    assert len(failures) == 3
    assert model.schedule_failures == len(completed_ats)
    assert model.attention_total == 0  # a failed run is a run, not a project
    completed_order = [item.meta["run_id"] for item in failures]
    expected_order = [
        f"fail-{i}" for i, _ in sorted(
            enumerate(completed_ats), key=lambda p: p[1], reverse=True,
        )
    ][:3]
    assert completed_order == expected_order
    assert all(item.primary_action.label == "Review scheduled run" for item in failures)
    assert all(item.primary_action.href == "/schedule" for item in failures)

    store.close()


def test_recent_excludes_projects_already_in_attention(tmp_path):
    cfg = _cfg(tmp_path)
    store = Store(cfg.db_path)
    now = 10_000
    handoff_id = store.upsert_project("/p/handoff", "handoff-project")
    store.create_handoff(Handoff(
        id="h1", project_path="/p/handoff", next_prompt="keep going", created_at=now,
    ), handoff_id)
    store.upsert_project("/p/quiet1", "quiet-1")
    store.upsert_project("/p/quiet2", "quiet-2")

    model = build_overview(
        store, cfg, now=now,
        probe_fn=lambda path: GitState(status="ok", branch="main"),
        agents_fn=lambda: AgentsState(status="ok", sessions=[]),
    )

    assert handoff_id in [item.project_id for item in model.attention]
    assert handoff_id not in [row.project_id for row in model.recent]

    store.close()


def test_recent_truncates_to_limit_and_pin_sorts_first(tmp_path):
    cfg = _cfg(tmp_path)
    store = Store(cfg.db_path)
    now = 10_000

    pinned_id = store.upsert_project("/p/pinned", "pinned")
    store.set_project_pinned(pinned_id, True)
    store.upsert_session(SessionRecord(
        session_id="s-pinned", transcript_path="/t/pinned", ended_at=_ended(5),
    ), pinned_id)

    for i in range(6):
        store.upsert_project(f"/p/quiet{i}", f"quiet-{i}")

    model = build_overview(
        store, cfg, now=now,
        probe_fn=lambda path: GitState(status="ok", branch="main"),
        agents_fn=lambda: AgentsState(status="ok", sessions=[]),
    )

    # 7 quiet/pinned projects seeded, none of them attention-worthy; `recent`
    # still truncates to RECENT_LIMIT.
    assert len(model.recent) == RECENT_LIMIT
    assert model.recent[0].project_id == pinned_id
    assert model.recent[0].pinned is True
    assert model.recent[0].status_word == "recent"

    store.close()


def test_up_next_is_chronological_and_truncated(tmp_path):
    cfg = _cfg(tmp_path)
    store = Store(cfg.db_path)
    now = 10_000
    store.upsert_project("/p/sched", "sched-project")
    for i, offset in enumerate([400, 100, 300, 200]):
        store.create_scheduled_run(ScheduledRun(
            id=f"pending-{i}", project_path="/p/sched", prompt="p",
            mode="interactive", scheduled_for=now + offset, created_at=now,
        ))

    model = build_overview(
        store, cfg, now=now,
        probe_fn=lambda path: GitState(status="ok", branch="main"),
        agents_fn=lambda: AgentsState(status="ok", sessions=[]),
    )

    assert len(model.up_next) == UP_NEXT_LIMIT
    assert [row.scheduled_for for row in model.up_next] == sorted(
        row.scheduled_for for row in model.up_next
    )
    assert model.up_next[0].scheduled_for == now + 100
    # `<time>`'s pre-JS/no-JS fallback: a readable UTC string plus an ISO
    # `datetime` attribute, not the bare epoch int a screen reader or a
    # JS-disabled load would otherwise see.
    assert model.up_next[0].scheduled_for_utc
    assert "UTC" in model.up_next[0].scheduled_for_utc
    assert model.up_next[0].scheduled_for_iso is not None

    store.close()


def test_last_session_age_floors_at_zero_under_clock_skew(tmp_path):
    """A poll/write race or clock skew can put a session's `ended_at` at or
    after the `now` Overview is built with; `last_session_age_seconds` must
    floor at 0 rather than go negative (which would render as "-2m ago")."""
    cfg = _cfg(tmp_path)
    store = Store(cfg.db_path)
    now = 10_000

    project_id = store.upsert_project("/p/skewed", "skewed-project")
    store.upsert_session(SessionRecord(
        session_id="s-skewed", transcript_path="/t/skewed", ended_at=_ended(5),
    ), project_id)

    model = build_overview(
        store, cfg, now=now,
        probe_fn=lambda path: GitState(status="ok", branch="main"),
        agents_fn=lambda: AgentsState(status="ok", sessions=[]),
    )

    # `_ended(5)` is five minutes before *real* wall-clock time, whose epoch
    # is far larger than this test's artificial `now=10_000` -- exactly the
    # "ended >= now" skew this guards against.
    assert len(model.recent) == 1
    assert model.recent[0].last_session_age_seconds == 0

    store.close()


def test_totals_freshness_and_diagnostics_reuse_dashboard_envelope(tmp_path):
    cfg = _cfg(tmp_path)
    store = Store(cfg.db_path)
    now = 10_000
    store.upsert_project("/p/only", "only-project")
    store.record_index_run({"parse_errors": 0}, ran_at=now - 10, duration_ms=1)

    model = build_overview(
        store, cfg, now=now,
        probe_fn=lambda path: GitState(status="ok", branch="main"),
        agents_fn=lambda: AgentsState(status="ok", sessions=[]),
    )

    assert model.freshness["server"] == "available"
    assert model.freshness["index_at"] == now - 10
    assert model.totals["projects"] == 1
    assert model.diagnostics_alert is False

    store.close()


def test_no_handoff_or_schedule_failure_yields_empty_attention(tmp_path):
    cfg = _cfg(tmp_path)
    store = Store(cfg.db_path)
    now = 10_000
    store.upsert_project("/p/quiet", "quiet-project")

    model = build_overview(
        store, cfg, now=now,
        probe_fn=lambda path: GitState(status="ok", branch="main"),
        agents_fn=lambda: AgentsState(status="ok", sessions=[]),
    )

    assert model.attention == []

    store.close()


def test_attention_emits_one_item_per_project_carrying_the_handoff_count(tmp_path):
    """A project with six queued handoffs contributed six items to the ladder,
    so the page headlined "17 items" where Projects said 9 projects for the
    same state. One entry per project, with the magnitude on it."""
    cfg = _cfg(tmp_path)
    store = Store(cfg.db_path)
    now = 10_000

    pid = store.upsert_project("/proj/a", "project-a")
    store.create_handoff(Handoff(
        id="h1", project_path="/proj/a", next_prompt="plan",
        summary="Planned", source_session_id="s1", created_at=now,
    ), pid)
    store.create_handoff(Handoff(
        id="h2", project_path="/proj/a", next_prompt="ui",
        summary="UI work", source_session_id="s2", created_at=now,
    ), pid)

    cards = build_cards(
        store, cfg,
        probe_fn=lambda path: GitState(status="ok", branch="main"),
        agents_fn=lambda: AgentsState(status="ok", sessions=[]),
    )
    items = _attention_from_cards(cards)
    handoff_items = [i for i in items if i.kind == "handoff"]
    assert len(handoff_items) == 1
    assert handoff_items[0].project_id == pid
    assert handoff_items[0].meta["handoff_count"] == 2

    store.close()


def _live_cards(tmp_path, cfg, status: str):
    store = Store(cfg.db_path)
    store.upsert_project("/p/live", "live-project")
    cards = build_cards(
        store, cfg,
        probe_fn=lambda path: GitState(status="ok", branch="main"),
        agents_fn=lambda: AgentsState(status="ok", sessions=[LiveSession(
            session_id="live-1", cwd="/p/live", kind="interactive", status=status,
        )]),
    )
    return store, cards


@pytest.mark.parametrize("status,kind,summary", [
    ("busy", "running", "Session busy"),
    ("working", "running", "Session working"),
    ("needs_input", "session_input", "Waiting for your input"),
    ("blocked", "session_input", "Waiting for your input"),
    ("failed", "session_failed", "Session failed"),
    ("errored", "session_failed", "Session failed"),
])
def test_live_attention_kind_follows_the_session_status(tmp_path, status, kind,
                                                        summary):
    """The pill is `kind`-derived, so a `kind` picked off `card.live is not
    None` asserts activity the status may contradict -- the shipped bug rendered
    "Working now" directly above "Session idle". Every non-quiet status must map
    to a kind whose label agrees with its own summary line.
    """
    cfg = _cfg(tmp_path)
    store, cards = _live_cards(tmp_path, cfg, status)

    item, = _attention_from_cards(cards)

    assert item.kind == kind
    assert item.summary == summary
    assert item.meta["live_status"] == status

    store.close()


@pytest.mark.parametrize("status", ["idle", "unknown", "something-new"])
def test_a_quiet_live_session_is_not_an_attention_item(tmp_path, status):
    """A live record is not a claim of live work. `agents.normalize_status`
    round-trips unrecognised values verbatim and `LIVE_PRIORITY_DEFAULT` already
    ranks them WITH idle, so anything that is not recognisably active belongs in
    `recent`, not in the count the page headlines as needing a human.
    """
    cfg = _cfg(tmp_path)
    store, cards = _live_cards(tmp_path, cfg, status)

    assert _attention_from_cards(cards) == []

    store.close()


def test_a_quiet_live_session_is_not_counted_or_hidden_from_recent(tmp_path):
    """`attention_total` headlines the page ("N items need your attention") and
    `recent` is filtered by whatever attention claimed, so a miscounted idle
    session both inflates the headline and vanishes from the list it belongs in.
    """
    cfg = _cfg(tmp_path)
    store = Store(cfg.db_path)
    store.upsert_project("/p/live", "live-project")

    model = build_overview(
        store, cfg, now=10_000,
        probe_fn=lambda path: GitState(status="ok", branch="main"),
        agents_fn=lambda: AgentsState(status="ok", sessions=[LiveSession(
            session_id="live-1", cwd="/p/live", kind="interactive", status="idle",
        )]),
    )

    assert model.attention == []
    assert model.attention_total == 0
    assert [row.name for row in model.recent] == ["live-project"]

    store.close()


def test_up_next_names_a_scheduled_run_whose_project_is_gone(tmp_path):
    """`project_name` is `str | None` and the row macro renders it unguarded, so
    a run whose project no longer resolves printed the literal "None" as the
    project name. The path is always known, so its leaf is a real answer.
    """
    cfg = _cfg(tmp_path)
    store = Store(cfg.db_path)
    store.restore_scheduled_run(ScheduledRun(
        id="run-orphan", project_path="/p/archived-thing", prompt="do the thing",
        mode="interactive", scheduled_for=10_100, created_at=10_000,
        status="pending",
    ))

    model = build_overview(
        store, cfg, now=10_000,
        probe_fn=lambda path: GitState(status="ok", branch="main"),
        agents_fn=lambda: AgentsState(status="ok", sessions=[]),
    )

    row, = model.up_next
    assert row.project_id is None
    assert row.project_name == "archived-thing"

    store.close()


# --- Route: GET / renders the calm Overview (Task 2.3) -----------------------


def _route_client(tmp_path, name="route"):
    cfg = load({"db_path": tmp_path / f"{name}.db", "spool_dir": tmp_path / "spool"})
    store = Store(cfg.db_path)
    return TestClient(create_app(store, cfg, launch_fn=fake_launch_fn)), store, cfg


def test_overview_route_has_no_textarea_or_launch_selectors(tmp_path):
    """The compose/launch/handoff surface belongs to the Project workspace now
    (spec:Milestone-2's calm-Overview requirement); `/` must carry none of it."""
    c, store, _ = _route_client(tmp_path)
    store.upsert_project("/p/quiet", "quiet-project")

    html = c.get("/").text

    assert html.count("<textarea") == 0
    assert "data-launch-model" not in html
    assert "data-compose-prompt" not in html
    store.close()


def test_overview_route_shows_attention_recent_link_and_freshness(tmp_path):
    c, store, _ = _route_client(tmp_path)
    pid = store.upsert_project("/p/handoff", "handoff-project")
    store.create_handoff(Handoff(
        id="h1", project_path="/p/handoff", next_prompt="keep going", created_at=1,
    ), pid)

    html = c.get("/").text

    assert ">Needs attention<" in html
    assert "Continue in Terminal" in html
    assert f'href="/project/{pid}?tab=current"' in html
    assert '<a href="/projects">View all projects</a>' in html
    assert "data-freshness-strip" in html
    assert re.search(r'data-freshness-state="\w+"', html)
    assert 'data-dashboard-refresh>Refresh</button>' in html
    store.close()


def test_overview_route_renders_command_strip_with_hot_and_cold_branches(tmp_path):
    """The six-cell command strip is server-rendered on every load. One queued
    handoff makes attention_total == 1 (with running == 0 and no real git repo
    behind the seeded path, so dirty == 0 too) -- exactly the state that
    exercises both sides of the is-hot/is-live conditional: attention lights
    up, running does not."""
    c, store, _ = _route_client(tmp_path)
    pid = store.upsert_project("/p/handoff", "handoff-project")
    store.create_handoff(Handoff(
        id="h1", project_path="/p/handoff", next_prompt="keep going", created_at=1,
    ), pid)

    html = c.get("/").text

    assert 'class="overview-command-strip"' in html
    for label in ("Running", "Needs attention", "Queued", "Dirty trees", "Scheduled", "Projects"):
        assert label in html

    assert re.search(
        r'<div class="overview-command-strip" role="group" aria-label="[^"]*">',
        html,
    )

    # The CLASS, not the bare word: both cells now always carry
    # `data-cell-flag` (live.js reads the class name off it), so matching on
    # "is-hot" alone would pass whatever the conditional decided.
    assert 'class="command-cell is-hot"' in html
    assert 'class="command-cell is-live"' not in html

    assert re.search(
        r'class="command-cell is-hot" data-cell-flag="is-hot">\s*'
        r'<span class="command-cell__num" data-dashboard-total="attention">1</span>',
        html,
    )
    store.close()


# Mutually distinct and none of them 0/1, so no cell can borrow another cell's
# number and still look right. Order is the strip's own source order. The third
# element is the `data-dashboard-total` hook live.js patches through: a cell
# whose hook names a different total than its label would update, on the first
# SSE tick, into a number that contradicts the word beside it.
COMMAND_STRIP_CELLS = (
    (7, "Running", "running"),
    (11, "Needs attention", "attention"),
    (13, "Queued", "queued"),
    (17, "Dirty trees", "dirty"),
    (19, "Scheduled runs", "scheduled"),
    (23, "Projects", "projects"),
)


def test_command_strip_binds_every_label_to_its_own_total(tmp_path, monkeypatch):
    """Pins WHICH total lands in WHICH cell.

    A naturally seeded Overview produces totals of 0, 1, 1, 0, 0, 1 -- every
    value is shared with at least one other cell, so swapping two of the six
    template expressions (`totals.dirty` for `totals.projects`, say) leaves the
    whole suite green while the strip reports the wrong numbers. Six mutually
    distinct values, each asserted immediately beside its own label, is what
    makes that swap fail.

    Injected rather than seeded: `dirty` counts cards with a dirty worktree and
    `running` counts live agent sessions, so a route-level fixture cannot set
    either to an arbitrary number without a real dirty git repo and a real
    running agent. Everything else on the page still renders from the real
    store -- only the six numerals are substituted.
    """
    c, store, _ = _route_client(tmp_path)
    pid = store.upsert_project("/p/strip", "strip-project")
    store.create_handoff(Handoff(
        id="h1", project_path="/p/strip", next_prompt="keep going", created_at=1,
    ), pid)
    real_build_overview = api_mod.build_overview

    def with_distinct_totals(*args, **kwargs):
        model = real_build_overview(*args, **kwargs)
        attention_total, = [v for v, label, _ in COMMAND_STRIP_CELLS
                            if label == "Needs attention"]
        return dataclasses.replace(
            model,
            attention_total=attention_total,
            totals={**model.totals, "running": 7, "queued": 13, "dirty": 17,
                    "scheduled": 19, "projects": 23},
        )

    monkeypatch.setattr(api_mod, "build_overview", with_distinct_totals)

    html = c.get("/").text

    for value, label, hook in COMMAND_STRIP_CELLS:
        assert re.search(
            rf'<span class="command-cell__num" data-dashboard-total="{hook}">'
            rf'{value}</span>\s*'
            rf'<span class="command-cell__label">{label}</span>',
            html,
        ), f'the "{label}" cell did not render {value} under data-dashboard-total="{hook}"'
    store.close()


def test_overview_route_uses_compact_primary_and_secondary_composition(tmp_path):
    """The approved stage is one focal object plus at most two compact cards.

    Rendering every attention item as an equal row recreates the pre-approved
    wall even when the model is bounded, so source structure is part of the
    regression contract here.
    """
    c, store, _ = _route_client(tmp_path)
    for index in range(5):
        path = f"/p/handoff-{index}"
        pid = store.upsert_project(path, f"handoff-project-{index}")
        store.upsert_session(SessionRecord(
            session_id=f"s{index}", transcript_path=f"/t/s{index}",
            title=f"Narrative next step {index}", ended_at=_ended(index + 1),
        ), pid)
        store.create_handoff(Handoff(
            id=f"h{index}", project_path=path, next_prompt="keep going",
            source_session_id=f"s{index}", summary=f"Finish queued work {index}",
            created_at=index + 1,
        ), pid)

    html = c.get("/").text

    assert html.count('class="attention-primary ') == 1
    assert html.count('class="attention-secondary ') == 2
    assert 'class="overview-attention-stage"' in html
    assert 'class="overview-lower-grid"' in html
    attention = html[html.index('<section class="overview-attention"'):]
    attention = attention[:attention.index('<section class="overview-lower-grid"')]
    assert '<a href="/projects">View all projects</a>' in attention
    assert '<a href="/schedule">Open schedule</a>' in attention
    assert attention.index("Narrative next step 0") < attention.index("Continue in Terminal")
    assert html.index('class="overview-attention-stage"') < html.index(
        'class="overview-lower-grid"'
    )
    store.close()


def test_secondary_card_pluralises_its_changed_file_count(tmp_path, monkeypatch):
    """The secondary card's footer hardcoded "files changed", so a project with
    exactly one uncommitted file read "1 files changed" on the landing page."""
    c, store, _ = _route_client(tmp_path, name="plural")
    monkeypatch.setattr(agents, "probe",
                        lambda *a, **k: AgentsState(status="ok", sessions=[]))
    monkeypatch.setattr(cards_mod.gitprobe, "probe", lambda p: GitState(
        status="ok", branch="main", dirty_count=1, oldest_uncommitted_at=1,
    ))
    pid = store.upsert_project("/p/hero", "hero-project")
    store.create_handoff(Handoff(
        id="h1", project_path="/p/hero", next_prompt="keep going", created_at=1,
    ), pid)
    store.upsert_project("/p/one-change", "one-change-project")

    html = c.get("/").text

    assert "1 file changed" in html
    assert "1 files changed" not in html
    # Same card, one line apart -- "change(s)" next to a correctly pluralised
    # count reads as an oversight rather than a style.
    assert "1 uncommitted change" in html
    assert "change(s)" not in html
    store.close()


def _hero(html: str) -> str:
    """The `.attention-primary` article only -- scoping every hero assertion to
    it keeps a secondary mini-card's markup from satisfying one by accident."""
    hero = html[html.index('<article class="attention-primary '):]
    return hero[:hero.index("</article>")]


def _hero_actions(html: str) -> str:
    hero = _hero(html)
    actions = hero[hero.index('<div class="attention-primary__actions">'):]
    return actions[:actions.index("</div>")]


def _seed_hero(store, monkeypatch, kind: str) -> None:
    """Make `kind` the hero by seeding only what that kind needs.

    The ladder is handoff -> running -> stale -> schedule_failure, so seeding a
    single project in exactly one of those states puts that kind first. Both
    sensors are pinned for every case, so a real live session or a real git
    tree on the machine running the suite cannot promote a different kind.
    """
    live_status = {"running": "busy", "session_input": "needs_input",
                   "session_failed": "failed"}.get(kind)
    live = [LiveSession(session_id="live-1", cwd="/p/hero", kind="interactive",
                        status=live_status)] if live_status else []
    monkeypatch.setattr(agents, "probe",
                        lambda *a, **k: AgentsState(status="ok", sessions=live))
    git = (GitState(status="ok", branch="main", dirty_count=3,
                    oldest_uncommitted_at=1) if kind == "stale"
           else GitState(status="ok", branch="main", dirty_count=0))
    monkeypatch.setattr(cards_mod.gitprobe, "probe", lambda p: git)

    pid = store.upsert_project("/p/hero", "hero-project")
    if kind == "handoff":
        store.create_handoff(Handoff(
            id="h1", project_path="/p/hero", next_prompt="keep going",
            created_at=1,
        ), pid)
    elif kind == "schedule_failure":
        store.restore_scheduled_run(ScheduledRun(
            id="run-failed", project_path="/p/hero", prompt="do the thing",
            mode="interactive", scheduled_for=1, created_at=1, status="failed",
            completed_at=2, error="boom",
        ))


@pytest.mark.parametrize("kind,cls,label,slug", [
    ("handoff", "st-attention", "Ready to continue", "queued"),
    ("running", "st-run", "Working now", "running"),
    ("session_input", "st-attention", "Needs input", "needs input"),
    ("session_failed", "st-risk", "Failed", "session failed"),
    ("stale", "st-review", "Needs review", "stale"),
    ("schedule_failure", "st-risk", "Failed", "failed"),
])
def test_every_attention_kind_carries_all_three_status_cues(tmp_path, monkeypatch,
                                                            kind, cls, label, slug):
    """Status is never colour-only (WCAG 1.4.1), so each kind must render all
    three cues: the status-colour class (which now tints the kicker word rather
    than a card top-border bar), the pill's words, and the mono slug. Nothing else in the suite reads `overview.html`'s `status_map`
    literal, so a one-character typo in a class value (`st-reviw`) would fall
    through every `.attention-primary--st-*` rule and paint no status colour at
    all -- silently dropping a cue while the suite stayed green. Each cue is a
    separate assertion so the failure names which one was lost.
    """
    c, store, _ = _route_client(tmp_path, name=f"cues-{kind}")
    _seed_hero(store, monkeypatch, kind)

    hero = _hero(c.get("/").text)

    assert f'attention-primary--{cls}"' in hero, f"{kind}: no colour cue (card class)"
    assert f'class="pill pill--{cls}">{label}<' in hero, f"{kind}: no text cue (pill)"
    assert f'class="attention-kicker__slug">{slug}<' in hero, f"{kind}: no slug cue"
    store.close()


@pytest.mark.parametrize("kind", ["handoff", "running", "session_input",
                                  "session_failed", "stale", "schedule_failure"])
def test_every_attention_kind_gives_the_hero_a_path_footer(tmp_path, monkeypatch, kind):
    """`overview.html` renders the hero's dotted path footer only `{% if
    primary.meta.path %}`, so a kind that leaves `path` out of its meta drops
    the footer with no other symptom -- and `schedule_failure` was that kind.
    A schedule failure reaches the hero slot whenever nothing else needs a
    human, which is exactly the state in which its path matters most.

    Parametrized over every kind rather than only the one that regressed:
    the template reads a single key, and nothing else in the suite would notice
    a fifth kind repeating the same omission.
    """
    c, store, _ = _route_client(tmp_path, name=f"path-{kind}")
    _seed_hero(store, monkeypatch, kind)

    hero = _hero(c.get("/").text)

    assert '<p class="attention-primary__path">/p/hero</p>' in hero, \
        f"{kind}: hero rendered no path footer"
    store.close()


def test_handoff_hero_ghost_action_is_not_a_duplicate_of_the_primary(tmp_path):
    """One primary action per view, and the ghost beside it must go somewhere
    else. A handoff's own `primary_action` is already `?tab=current`
    (`overview.py`'s handoff branch), so pointing the ghost at
    `primary_action.href` -- or at the generic `?tab=current` fallback -- makes
    it a second button to the identical URL: two controls, one destination,
    which is exactly the redundant twin the spec forbids.
    """
    c, store, _ = _route_client(tmp_path)
    pid = store.upsert_project("/p/handoff", "handoff-project")
    store.create_handoff(Handoff(
        id="h1", project_path="/p/handoff", next_prompt="keep going", created_at=1,
    ), pid)

    actions = _hero_actions(c.get("/").text)
    hrefs = re.findall(r'<a class="btn[^"]*" href="([^"]+)"', actions)

    assert len(hrefs) == 2, f"hero should offer a primary and one ghost: {hrefs}"
    assert len(set(hrefs)) == 2, f"ghost duplicates the primary's href: {hrefs}"
    assert f"/project/{pid}?tab=current" in hrefs
    assert f"/project/{pid}" in hrefs
    assert actions.count("btn--primary") == 1
    store.close()


def test_running_hero_keeps_its_working_tree_without_a_last_activity_row(tmp_path,
                                                                        monkeypatch):
    """A running item's `meta` carries `branch`/`dirty_count` but never a
    `created_at` (`overview.py`'s running branch), so guarding the branch and
    dirty count behind a "Last activity" timestamp silently drops both from the
    hero -- the facts the retired `.attention-primary__meta` strip always
    showed. They belong to their own labelled row: calling a branch name "Last
    activity" would be a lie, and a live session has no ended-at to report.
    """
    monkeypatch.setattr(agents, "probe", lambda *a, **k: AgentsState(
        status="ok", sessions=[LiveSession(
            session_id="live-1", cwd="/p/running", kind="interactive",
            status="busy",
        )],
    ))
    monkeypatch.setattr(cards_mod.gitprobe, "probe", lambda p: GitState(
        status="ok", branch="feature/almanac", dirty_count=4,
    ))

    c, store, _ = _route_client(tmp_path)
    store.upsert_project("/p/running", "running-project")

    hero = _hero(c.get("/").text)

    assert "<dt>Working tree</dt>" in hero
    assert "feature/almanac · 4 dirty" in hero
    assert "<dt>Last activity</dt>" not in hero
    assert "<dt>Waiting on</dt>" not in hero
    store.close()


def test_working_tree_row_separates_branch_and_dirty_only_when_it_has_both(tmp_path,
                                                                          monkeypatch):
    """The row is built from two independently-absent facts, so the separator
    has to belong to the pair rather than to either half. A stray leading or
    trailing ` · ` -- or a literal `None` from an unguarded null branch, which
    `GitState.branch` permits -- is the failure mode."""
    monkeypatch.setattr(agents, "probe", lambda *a, **k: AgentsState(
        status="ok", sessions=[LiveSession(
            session_id="live-1", cwd="/p/running", kind="interactive",
            status="busy",
        )],
    ))

    cases = [
        ("both", "feature/almanac", 4, "feature/almanac · 4 dirty"),
        ("branch-only", "feature/almanac", 0, "feature/almanac"),
        ("dirty-only", None, 4, "4 dirty"),
    ]
    for name, branch, dirty, expected in cases:
        monkeypatch.setattr(cards_mod.gitprobe, "probe", lambda p, branch=branch,
                            dirty=dirty: GitState(
            status="ok", branch=branch, dirty_count=dirty,
        ))
        c, store, _ = _route_client(tmp_path, name=f"tree-{name}")
        store.upsert_project("/p/running", "running-project")

        hero = _hero(c.get("/").text)
        row = re.search(r"<dt>Working tree</dt>\s*<dd>(.*?)</dd>", hero, re.S)

        assert row is not None, f"{name}: no working-tree row"
        assert row.group(1).strip() == expected, f"{name}: {row.group(1)!r}"
        assert "None" not in row.group(1), f"{name}: null branch leaked"
        store.close()


def test_overview_route_keeps_freshness_strip_and_total_hooks_for_live_js(tmp_path):
    c, store, _ = _route_client(tmp_path)
    store.upsert_project("/p/quiet", "quiet-project")

    html = c.get("/").text

    assert "data-freshness-strip" in html
    assert html.count("data-dashboard-total=") == 14
    assert len(re.findall(r"<dd[^>]+data-dashboard-total=", html)) == 8
    # Every visible command-strip number carries the hook too, or live.js
    # patches only the copy nobody can see.
    assert len(re.findall(
        r'<span class="command-cell__num" data-dashboard-total=', html)) == 6
    assert "data-diagnostics-alert" in html
    store.close()


# --- Readability: one connection readout, and no all-"Recent" pill column ---


def test_overview_does_not_repeat_the_sidebars_connection_readout(tmp_path):
    """The page header showed "Connected · 3s ago" directly above a sidebar
    already saying Connected/Indexed. The strip and both its leaves stay in the
    DOM -- live.js patches them by hook, and the label is the `role="status"`
    region that announces a connection state changing -- but the words come off
    the screen. The Refresh button and its own status region stay visible.
    """
    c, store, _ = _route_client(tmp_path)
    html = c.get("/").text
    store.close()

    for hook in ("data-freshness-label", "data-freshness-age"):
        leaf = html[html.rindex("<span", 0, html.index(hook)):]
        leaf = leaf[:leaf.index(">")]
        assert "visually-hidden" in leaf, f"{hook} is still on screen: {leaf}"
    assert "data-freshness-strip" in html      # live.js still finds the strip
    assert "data-dashboard-refresh>Refresh</button>" in html
    assert "data-refresh-status" in html


def test_the_recent_projects_rows_carry_no_status_pill(tmp_path):
    """Every project with a real state -- queued, running, uncommitted, a
    failed run -- is an attention item and excluded from `recent`, so the pill
    here only ever read "Recent" or "Idle": a column of the same word."""
    c, store, cfg = _route_client(tmp_path)
    pid = store.upsert_project("/p/quiet", "quiet")
    store.upsert_session(SessionRecord(
        session_id="s-quiet", transcript_path="/t/s-quiet", title="Did work",
        ended_at="2026-07-30T10:00:00.000Z"), pid)
    html = c.get("/").text
    store.close()

    recent = html[html.index('class="projects-list"'):]
    assert "/p/quiet" in recent, "the row under test did not render"
    assert 'class="pill' not in recent, "the rows still carry a status pill"


# --- the freshness strip reads the app's real coordinator -------------------


def _failing_coordinator(store, cfg):
    """A coordinator that has actually run, and failed, so its status says so."""
    from bridge.refresh import RefreshCoordinator

    def boom(_store, _cfg):
        raise RuntimeError("index is on fire")

    coordinator = RefreshCoordinator(store, cfg, reindex_fn=boom)
    coordinator.run_once()
    assert coordinator.status_snapshot().server == "unavailable"
    return coordinator


def test_the_overview_freshness_reports_a_coordinator_that_has_failed(tmp_path):
    cfg = _cfg(tmp_path)
    store = Store(cfg.db_path)

    model = build_overview(
        store, cfg, live_state=AgentsState(status="ok", sessions=[]), cards=[],
        now=10_000, coordinator=_failing_coordinator(store, cfg),
    )

    assert model.freshness["server"] == "unavailable"
    store.close()


def test_the_dashboard_route_hands_the_overview_its_own_coordinator(tmp_path):
    """A throwaway coordinator has never run, so it can only ever say
    "available" -- the Overview strip would read "connected" on exactly the
    page where the sidebar, which reads `app.state.refresh_coordinator`, says
    the server is unavailable.

    An index run is recorded first so a throwaway coordinator would have an
    `index_at` and render "connected": without it "unavailable" is what a
    never-indexed store yields anyway, and the assertion would hold against
    the bug.
    """
    cfg = _cfg(tmp_path)
    store = Store(cfg.db_path)
    store.record_index_run({}, ran_at=int(datetime.now(timezone.utc).timestamp()),
                           duration_ms=1)
    coordinator = _failing_coordinator(store, cfg)

    app = create_app(store, cfg, launch_fn=fake_launch_fn, refresh_coordinator=coordinator)
    with TestClient(app) as client:
        body = client.get("/").text

    strip = body.split('data-freshness-strip', 1)[1][:400]
    assert 'data-freshness-state="unavailable"' in strip, strip
    store.close()


# --- One count vocabulary (audit plan §3.1) ----------------------------------


def _mixed_units_store(cfg):
    """One project holding three queued handoffs AND a live session, one
    project with only a live session, one quiet project.

    The exact state the surfaces disagreed about: Overview counted the
    handoffs (3) where Projects counted the project (1), and Overview counted
    registry sessions (2) where Projects counted the projects rendered as
    running (1 -- the handoff project renders as queued).
    """
    store = Store(cfg.db_path)
    busy_id = store.upsert_project("/p/busy", "busy-project")
    for i in range(3):
        store.create_handoff(Handoff(
            id=f"h{i}", project_path="/p/busy", next_prompt="go",
            source_session_id=f"s{i}", created_at=1000 + i,
        ), busy_id)
    store.upsert_project("/p/running", "running-project")
    store.upsert_project("/p/quiet", "quiet-project")
    return store


def _mixed_units_agents():
    return AgentsState(status="ok", sessions=[
        LiveSession(session_id="l1", cwd="/p/busy", kind="interactive",
                    status="busy"),
        LiveSession(session_id="l2", cwd="/p/running", kind="interactive",
                    status="busy"),
    ])


def test_overview_and_projects_report_the_same_number_for_the_same_concept(tmp_path):
    """Every headline count is a count of PROJECTS, on both surfaces.

    Overview read "Queued 10 / Running 5 / Needs attention 17" (handoffs,
    registry sessions, ladder items) while Projects read "Queued 10 /
    Running 1 / Needs attention 9" for the same state. Asserted as equalities
    between the two models AND against literals: the equality alone would let
    both sides drift into the same wrong unit together.
    """
    from bridge.projects_view import build_projects

    cfg = _cfg(tmp_path)
    store = _mixed_units_store(cfg)
    probe = lambda _path: GitState(status="ok", branch="main")  # noqa: E731

    overview = build_overview(store, cfg, now=10_000, probe_fn=probe,
                              agents_fn=_mixed_units_agents)
    projects = build_projects(store, cfg, probe_fn=probe,
                              agents_fn=_mixed_units_agents)

    assert overview.totals["queued"] == projects.counts["queued"] == 1
    assert overview.totals["running"] == projects.counts["running"] == 1
    assert overview.attention_total == projects.counts["needs_attention"] == 2
    assert overview.totals["projects"] == projects.counts["all"] == 3
    # The magnitudes that used to BE the headlines survive as secondary text.
    assert overview.totals["queued_handoffs"] == 3
    assert overview.totals["running_sessions"] == 2
    store.close()


def test_the_ladder_renders_exactly_the_number_the_headline_claims(tmp_path):
    """"17 items need your attention" over a ladder that can only ever produce
    9 project entries is a headline the page cannot honour."""
    cfg = _cfg(tmp_path)
    store = _mixed_units_store(cfg)
    probe = lambda _path: GitState(status="ok", branch="main")  # noqa: E731

    model = build_overview(store, cfg, now=10_000, probe_fn=probe,
                           agents_fn=_mixed_units_agents)
    ladder = _attention_from_cards(build_cards(
        store, cfg, probe_fn=probe, agents_fn=_mixed_units_agents,
    ))

    assert len(ladder) == model.attention_total == 2
    store.close()


def test_a_session_outside_any_project_never_inflates_the_running_count(tmp_path):
    """Overview said "Running 5" because it counted registry sessions --
    including ones in directories that are not registered projects at all.
    Those get their own line, with their own unit named."""
    from bridge.overview import count_captions, count_summary

    cfg = _cfg(tmp_path)
    store = Store(cfg.db_path)
    store.upsert_project("/p/real", "real-project")
    live = AgentsState(status="ok", sessions=[
        LiveSession(session_id="a", cwd="/p/real", kind="interactive",
                    status="busy"),
        LiveSession(session_id="b", cwd="/nowhere/one", kind="interactive",
                    status="busy"),
        LiveSession(session_id="c", cwd="/nowhere/two", kind="interactive",
                    status="busy"),
    ])
    cards = build_cards(
        store, cfg, probe_fn=lambda _p: GitState(status="ok", branch="main"),
        agents_fn=lambda: live,
    )

    totals = count_summary(store, cards, live)

    assert totals["running"] == 1
    assert totals["running_sessions"] == 1
    assert totals["unattributed_sessions"] == 2
    assert count_captions(totals)["unattributed"] == (
        "2 sessions running in directories Bridge has no project for."
    )
    store.close()


def test_a_session_in_a_project_subdirectory_is_not_called_unregistered(tmp_path):
    """`build_cards` attributes a session started in a SUBDIRECTORY to that
    project (`agents.by_project`), so counting it as homeless here would
    report work the panel is already showing on a card."""
    from bridge.overview import count_summary

    cfg = _cfg(tmp_path)
    store = Store(cfg.db_path)
    store.upsert_project("/p/real", "real-project")
    live = AgentsState(status="ok", sessions=[LiveSession(
        session_id="a", cwd="/p/real/sub/dir", kind="interactive", status="busy",
    )])
    cards = build_cards(
        store, cfg, probe_fn=lambda _p: GitState(status="ok", branch="main"),
        agents_fn=lambda: live,
    )

    totals = count_summary(store, cards, live)

    assert totals["unattributed_sessions"] == 0
    assert totals["running_sessions"] == 1
    assert totals["running"] == 1
    store.close()


def test_a_caption_appears_only_where_the_second_magnitude_differs():
    """A tile whose secondary magnitude equals its headline must not repeat it
    -- "1 project, 1 handoff" is noise in a 120px cell."""
    from bridge.overview import count_captions

    same = {"running": 2, "running_sessions": 2, "queued": 2,
            "queued_handoffs": 2, "schedule_failures": 0,
            "unattributed_sessions": 0}
    assert count_captions(same) == {
        "running": "", "queued": "", "attention": "", "unattributed": "",
    }

    captions = count_captions({**same, "running_sessions": 5,
                               "queued_handoffs": 10, "schedule_failures": 1})
    assert captions["running"] == "5 sessions"
    assert captions["queued"] == "10 handoffs"
    assert captions["attention"] == "1 failed run"


def test_the_overview_headline_counts_projects_and_the_tile_agrees(tmp_path):
    """The lede said "N items" -- a unit no other surface used, and one three
    queued handoffs on a single project inflated by three."""
    c, store, _ = _route_client(tmp_path, "headline")
    pid = store.upsert_project("/p/busy", "busy-project")
    for i in range(3):
        store.create_handoff(Handoff(
            id=f"h{i}", project_path="/p/busy", next_prompt="go",
            source_session_id=f"s{i}", created_at=1 + i,
        ), pid)

    html = c.get("/").text

    assert "1 project needs your attention" in html
    assert "3 items need your attention" not in html
    assert 'data-dashboard-total="attention">1</span>' in html, (
        "the tile must carry the same number the headline claims"
    )
    # The handoffs are not lost -- they are the Queued tile's secondary text.
    assert ('<span class="command-cell__sub card__note" '
            'data-dashboard-sub="queued">3 handoffs</span>') in html
    store.close()


def test_the_overview_states_the_truncation_and_links_to_the_full_list(tmp_path):
    """The ladder is sliced to ATTENTION_LIMIT and said so nowhere: three cards
    under a headline of 17, with no way to reach the other fourteen."""
    c, store, _ = _route_client(tmp_path, "truncation")
    for i in range(5):
        path = f"/p/queued-{i}"
        pid = store.upsert_project(path, f"queued-{i}")
        store.create_handoff(Handoff(
            id=f"h{i}", project_path=path, next_prompt="go", created_at=1 + i,
        ), pid)

    html = c.get("/").text

    assert "Showing 3 of 5" in html
    assert 'href="/projects?filter=needs_attention"' in html
    store.close()


# --- handoff kinds: the inbox ------------------------------------------------


NO_GIT = GitState(status="not_a_repo")


def _kind_store(tmp_path):
    return Store(tmp_path / "overview.db")


def _queue(store, path, hid, *, kind=None, created_at=100):
    pid = store.upsert_project(path, "p")
    store.create_handoff(
        Handoff(id=hid, project_path=path, next_prompt="go",
                summary=f"summary for {hid}", kind=kind, created_at=created_at),
        pid,
    )
    return pid


def _first(store, tmp_path):
    model = build_overview(store, _cfg(tmp_path), probe_fn=lambda p: NO_GIT)
    return model.attention[0] if model.attention else None


def test_a_blocked_handoff_is_a_different_ask_not_a_different_style(tmp_path):
    """`handoff` means a session can carry this on. `blocked_handoff` means
    nothing can proceed until a person does something. Rendering them alike is
    what leaves a decision needing a human sitting in a queue labelled
    'ready to continue'."""
    store = _kind_store(tmp_path)
    _queue(store, str(tmp_path), "h", kind="blocked")

    item = _first(store, tmp_path)

    assert item.kind == "blocked_handoff"
    assert item.primary_action.label == "See what is needed"
    assert item.meta["kind"] == "blocked"
    store.close()


def test_an_ordinary_handoff_is_unchanged_by_kinds(tmp_path):
    """The counterpart that stops the test above from passing on everything."""
    store = _kind_store(tmp_path)
    _queue(store, str(tmp_path), "h", kind="next")

    item = _first(store, tmp_path)

    assert item.kind == "handoff"
    assert item.primary_action.label == "Continue in Terminal"
    store.close()


def test_a_handoff_captured_before_kinds_existed_reads_as_next(tmp_path):
    """NULL is not a fourth category. Every handoff written before this column
    was a `next`, because nothing else existed to be."""
    store = _kind_store(tmp_path)
    _queue(store, str(tmp_path), "h")
    store.conn.execute("UPDATE handoffs SET kind=NULL WHERE id='h'")

    assert _first(store, tmp_path).kind == "handoff"
    store.close()


def test_a_legacy_null_kind_outranks_parked_rather_than_sorting_below_it(tmp_path):
    """`kind == "handoff"` is decided by one equality check, so a single-handoff
    test passes whatever `KIND_RANK` says about None -- it never gets sorted
    against anything. This is the one that makes NULL's rank load-bearing:
    ranked below `parked`, a legacy handoff would lose the entry to work that
    was explicitly deferred."""
    store = _kind_store(tmp_path)
    path = str(tmp_path)
    _queue(store, path, "legacy", created_at=100)
    store.conn.execute("UPDATE handoffs SET kind=NULL WHERE id='legacy'")
    _queue(store, path, "parked-one", kind="parked", created_at=999)

    assert _first(store, tmp_path).meta["handoff_id"] == "legacy"
    store.close()


def test_a_project_whose_only_queued_work_is_parked_asks_for_nothing(tmp_path):
    """Parked was deferred on purpose. A project sitting in the attention list
    that nobody intends to act on is how the list stops being read at all."""
    store = _kind_store(tmp_path)
    _queue(store, str(tmp_path), "h", kind="parked")

    assert _first(store, tmp_path) is None
    store.close()


def test_a_parked_only_project_is_not_counted_as_needing_attention(tmp_path):
    """The tile, the Projects chip and the ladder are the same number by
    construction -- so the project the ladder leaves out cannot be counted by
    the tile it headlines. Counting it put "1" above an empty list."""
    store = _kind_store(tmp_path)
    _queue(store, str(tmp_path), "h", kind="parked")

    model = build_overview(store, _cfg(tmp_path), probe_fn=lambda p: NO_GIT)

    assert model.attention == []
    assert model.totals["attention"] == 0
    assert [r.needs_attention for r in model.recent] == [False]
    store.close()


def test_blocked_outranks_next_even_when_next_is_newer(tmp_path):
    """`queued_handoffs` is newest-first, so without the ranking the freshest
    prompt always wins -- and the one item that cannot be resolved by starting
    a session would be the one hidden behind it."""
    store = _kind_store(tmp_path)
    path = str(tmp_path)
    _queue(store, path, "blocked-one", kind="blocked", created_at=100)
    _queue(store, path, "next-one", kind="next", created_at=999)

    item = _first(store, tmp_path)

    assert item.meta["handoff_id"] == "blocked-one"
    assert item.meta["handoff_count"] == 2, "the others are still a magnitude"
    store.close()


def test_a_parked_handoff_never_outranks_real_work(tmp_path):
    store = _kind_store(tmp_path)
    path = str(tmp_path)
    _queue(store, path, "parked-one", kind="parked", created_at=999)
    _queue(store, path, "next-one", kind="next", created_at=100)

    assert _first(store, tmp_path).meta["handoff_id"] == "next-one"
    store.close()
