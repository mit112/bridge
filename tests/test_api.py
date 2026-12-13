import asyncio
import json
import re
import tempfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from bridge import launcher, spool
from bridge.api import create_app
from bridge.config import load
from bridge.models import GitState, Handoff, Launch, ScheduledRun, SessionRecord
from bridge.notify import ChangeNotifier
from bridge.registry import resolve_project
from bridge.refresh import RefreshCoordinator, RefreshStatus
from bridge.store import Store, now_epoch
from tests.conftest import fake_launch_fn

# A REAL directory, not an illustrative absolute path. Reindex auto-archives any
# project whose path has vanished, so a fictional `/Users/you/dev/demo` drops out
# of `card_order` the moment a test POSTs `/api/refresh` -- which is what made
# the snapshot assertion depend on the developer's own ~/.claude corpus being
# non-empty instead of on this fixture. Session-scoped and left behind on exit;
# it is a few empty directories under the system temp dir.
DEMO = str(Path(tempfile.mkdtemp(prefix="bridge-tests-")) / "dev" / "demo")
Path(DEMO).mkdir(parents=True)


@pytest.fixture
def client(tmp_path):
    # `claude_projects_dir` is the one hermeticity seam conftest's autouse guards
    # do not cover, and `POST /api/refresh` reindexes through it. Left at its
    # default this fixture reads the developer's REAL ~/.claude/projects: the
    # snapshot test then passed only because that corpus happens to be non-empty
    # (and took 62s instead of 4s doing it), while failing outright on a clean
    # machine or in CI. Empty and temporary is the honest default.
    projects_dir = tmp_path / "claude-projects"
    projects_dir.mkdir()
    # A real directory on disk, because reindex auto-archives any project whose
    # path has vanished -- which would empty `card_order` and make the snapshot
    # assertion below vacuous rather than merely wrong.
    cfg = load({"db_path": tmp_path / "a.db", "spool_dir": tmp_path / "spool",
                "claude_projects_dir": projects_dir})
    store = Store(cfg.db_path)
    pid = store.upsert_project(DEMO, "demo")
    store.upsert_session(
        SessionRecord(session_id="s1", transcript_path="/t/s1.jsonl",
                      project_path=DEMO,
                      title="Did the work", ended_at="2026-07-30T10:00:00.000Z",
                      model="claude-opus-5", effort="high", tokens_in=5,
                      tokens_out=5),
        pid,
    )
    app = create_app(store, cfg, launch_fn=fake_launch_fn)
    yield TestClient(app), store, pid
    store.close()


def test_projects_endpoint_lists_projects(client):
    c, _, _ = client
    r = c.get("/api/projects")
    assert r.status_code == 200
    body = r.json()
    assert body[0]["name"] == "demo"


def test_dashboard_renders_project_and_title(client):
    c, _, _ = client
    r = c.get("/")
    assert r.status_code == 200
    assert "demo" in r.text
    assert "Did the work" in r.text


def test_overview_renders_stable_freshness_and_total_hooks(client):
    """`data-cards-list` (the full reorderable card list) and the per-project
    git/burn/sparkline leaves retired with the mega-dashboard's per-project
    cards -- Overview has none of them (spec:Milestone-2's calm-Overview
    requirement; see `test_workspace_current_tab_carries_the_live_git_and_burn_leaf_hooks`
    below for where they render now). `data-generated-at`/`data-generation`
    also drop: `OverviewModel` deliberately carries only
    `totals`/`freshness`/`diagnostics_alert` off the envelope, not its raw
    generation-tracking fields."""
    c, _, _ = client
    html = c.get("/").text
    assert 'data-freshness-strip' in html
    assert 'data-dashboard-refresh>Refresh</button>' in html
    # 8 in the metrics list inside the collapsed <details>, plus the 6 visible
    # command-strip cells -- which used to carry no hook at all and so froze
    # at their page-load values while the hidden twins updated.
    assert html.count('data-dashboard-total=') == 14
    assert 'data-index-at=' in html
    assert 'data-server=' in html


def test_dashboard_renders_with_zero_projects(tmp_path):
    cfg = load({"db_path": tmp_path / "empty.db", "spool_dir": tmp_path / "spool"})
    store = Store(cfg.db_path)
    c = TestClient(create_app(store, cfg, launch_fn=fake_launch_fn))
    r = c.get("/")
    assert r.status_code == 200
    store.close()


def test_project_detail_renders(client):
    c, _, pid = client
    r = c.get(f"/project/{pid}")
    assert r.status_code == 200
    assert "Did the work" in r.text


def test_project_detail_explains_empty_history_and_the_current_window(client):
    """History lives on its own tab now (spec:Milestone-3): the Current tab
    never carries table markup, so each empty state is read off the tab it
    actually belongs to."""
    c, store, pid = client
    empty_id = store.upsert_project("/Users/you/dev/empty", "empty")
    assert "No handoffs recorded." in c.get(f"/project/{empty_id}?tab=handoffs").text
    assert "No launches recorded." in c.get(f"/project/{empty_id}?tab=launches").text
    assert "No indexed sessions." in c.get(f"/project/{empty_id}?tab=sessions").text

    # The populated tab states the real total, not a bare "up to 50" cap.
    assert "Showing 1–1 of 1" in c.get(f"/project/{pid}?tab=sessions").text


def test_html_pages_have_one_page_heading_home_navigation_and_metadata(client):
    c, _, pid = client
    for path in ("/", f"/project/{pid}", "/diagnostics"):
        html = c.get(path).text
        assert len(re.findall(r"<h1\b", html)) == 1, path
        assert '<a class="sidebar__brand" href="/">Bridge</a>' in html
        assert '<meta name="description"' in html
        assert '<link rel="icon" href="/static/favicon.svg"' in html
    assert c.get("/static/favicon.svg").status_code == 200


def test_static_assets_carry_a_short_revalidating_cache_control(client):
    """No `Cache-Control` at all means no freshness lifetime, so the browser
    re-requests the render-blocking stylesheet on EVERY navigation. It must be
    short and revalidating, though: these URLs are unversioned and hand-edited,
    so a long or `immutable` age would strand Mit's own CSS edits."""
    c, _, _ = client
    r = c.get("/static/app.css")
    assert r.status_code == 200
    cache_control = r.headers["cache-control"]
    assert "must-revalidate" in cache_control
    assert "immutable" not in cache_control
    max_age = int(re.search(r"max-age=(\d+)", cache_control).group(1))
    assert 0 < max_age <= 300


def test_static_fonts_are_cached_longer_than_the_editable_stylesheet(client):
    """A woff2's content never changes -- a new weight is a new filename -- so
    it can outlive the CSS's max-age without risking a stale hit. Still
    revalidatable, never `immutable`."""
    c, _, _ = client
    font = c.get("/static/fonts/atkinson-hyperlegible-next-regular-400.woff2")
    assert font.status_code == 200
    css_max_age = int(re.search(
        r"max-age=(\d+)", c.get("/static/app.css").headers["cache-control"]).group(1))
    font_cache_control = font.headers["cache-control"]
    assert "must-revalidate" in font_cache_control
    assert "immutable" not in font_cache_control
    assert int(re.search(r"max-age=(\d+)", font_cache_control).group(1)) > css_max_age


def test_static_revalidation_replies_carry_the_cache_control_too(client):
    """A 304 that answers without one re-arms the header-less loop on the very
    next navigation, undoing the whole point."""
    c, _, _ = client
    etag = c.get("/static/app.css").headers["etag"]
    r = c.get("/static/app.css", headers={"If-None-Match": etag})
    assert r.status_code == 304
    assert "max-age" in r.headers["cache-control"]


def test_first_paint_font_faces_are_preloaded(client):
    """The stylesheet is what discovers the fonts, so without a preload each
    face waits on a 95KB render-blocking download before it even starts."""
    c, _, _ = client
    html = c.get("/").text
    for face in ("atkinson-hyperlegible-next-regular-400",
                 "ibm-plex-mono-regular-400",
                 "young-serif-regular-400"):
        assert (f'<link rel="preload" href="/static/fonts/{face}.woff2" '
                'as="font" type="font/woff2" crossorigin>') in html, face
    # Faces that may not appear on the first screen stay unpreloaded: an unused
    # preload spends bandwidth ahead of the ones that are used, and warns.
    for unused in ("atkinson-hyperlegible-next-bold-700",
                   "ibm-plex-mono-semibold-600", "fraunces-italic-400"):
        assert f'rel="preload" href="/static/fonts/{unused}' not in html, unused


def test_project_and_diagnostics_tables_are_keyboard_scroll_regions(client):
    c, store, pid = client
    store.record_index_run({"parse_errors": 0, "files_seen": 1},
                           ran_at=1, duration_ms=1)
    project = c.get(f"/project/{pid}?tab=sessions").text
    diagnostics = c.get("/diagnostics").text
    assert 'class="table-scroll" tabindex="0" role="region"' in project
    assert 'aria-label="Indexed sessions table"' in project
    assert diagnostics.count('class="table-scroll" tabindex="0" role="region"') == 3
    assert 'aria-label="Runtime table"' in diagnostics
    assert 'aria-label="Indexing table"' in diagnostics
    assert 'aria-label="Storage table"' in diagnostics
    # The flat table this replaced showed "Sessions upserted"; the regroup
    # must not drop a previously-visible fact.
    assert "Sessions upserted" in diagnostics


def test_pin_control_has_a_persistent_visible_label(client):
    c, _, pid = client
    html = c.get(f"/project/{pid}").text
    button = re.search(r"<button[^>]*data-project-pin.*?</button>", html, re.S)
    assert button
    assert ">Pin</button>" in button.group(0)
    assert "📌" not in button.group(0)


def test_editable_surfaces_are_marked_live_preserve(client):
    c, _, pid = client
    html = c.get(f"/project/{pid}").text
    assert "data-compose-prompt" in html
    # Every compose/handoff textarea the user can type into is protected from a
    # background morph clobbering an in-progress draft.
    assert 'data-live-preserve' in html, (
        "the compose/handoff editing surfaces must carry data-live-preserve"
    )


def test_author_css_cannot_override_hidden_disclosures():
    css = (
        Path(__file__).resolve().parent.parent
        / "src" / "bridge" / "static" / "app.css"
    ).read_text()
    assert "[hidden] { display: none !important; }" in css


def test_unknown_project_returns_404(client):
    c, _, _ = client
    assert c.get("/project/99999").status_code == 404


# --- Phase 5: the detail page pays for the probes that already ran -----------


def test_the_project_page_shows_the_cached_git_log(client):
    """spec:394 -- recent git log on the detail page, fed by the `git_cache`
    the card build already wrote. `behind` and the last-commit fields are
    probed on every card build and were rendered nowhere; this collects them.
    The route only READS the cache -- no new probe on the detail path."""
    c, store, pid = client
    store.put_git_cache(
        pid,
        GitState(
            status="ok", branch="main", dirty_count=2, ahead=1, behind=3,
            last_commit_summary="Wire the detail git log",
            last_commit_at=1_780_000_000,
        ),
        probed_at=1_780_000_500,
    )

    html = c.get(f"/project/{pid}").text

    assert "Wire the detail git log" in html, "last commit summary is shown"
    assert "3 behind" in html, "the behind count finally renders somewhere"
    assert "main" in html


def test_the_project_page_breaks_down_session_tokens_including_sidechain(client):
    """spec:395 -- per-session token breakdown with sidechain subtotals. The
    cache and sidechain columns are already on the row (`SELECT *`); only the
    template was throwing them away."""
    c, store, pid = client
    store.upsert_session(
        SessionRecord(
            session_id="s-tok", transcript_path="/t/s-tok.jsonl",
            project_path="/Users/you/dev/demo", title="Token session",
            ended_at="2026-07-31T10:00:00.000Z",
            tokens_in=1200, tokens_out=800,
            tokens_cache_create=5000, tokens_cache_read=9000,
            sidechain_tokens=3000,
        ),
        pid,
    )

    html = c.get(f"/project/{pid}?tab=sessions").text

    assert "3k sidechain" in html, "the sidechain subtotal renders"
    assert "cache 5kw/9kr" in html, "cache create/read subtotals render"


def test_refresh_returns_full_dashboard_snapshot(client):
    c, _, pid = client
    r = c.post("/api/refresh")
    assert r.status_code == 200
    body = r.json()
    assert body["schema"] == 1
    assert body["kind"] == "snapshot"
    assert body["refresh"]["attempted"] is True
    assert body["refresh"]["completed"] is True
    assert "files_seen" in body["refresh"]["stats"]
    assert body["topbar"]["projects"] == len(body["card_order"])
    assert body["card_order"]
    assert all(str(project_id) in body["cards"] for project_id in body["card_order"])


def test_refresh_failure_returns_unavailable_snapshot_with_last_card_values(
    tmp_path,
):
    cfg = load({"db_path": tmp_path / "failed.db", "spool_dir": tmp_path / "spool"})
    store = Store(cfg.db_path)
    pid = store.upsert_project("/p/kept", "kept")
    store.record_index_run({"files_seen": 1}, ran_at=100, duration_ms=1)

    def fail(*_):
        raise RuntimeError("scanner offline")

    coordinator = RefreshCoordinator(store, cfg, fail)
    client = TestClient(create_app(store, cfg, launch_fn=fake_launch_fn, refresh_coordinator=coordinator))
    body = client.post("/api/refresh").json()

    assert body["refresh"]["completed"] is False
    assert body["refresh"]["error"] == "scanner offline"
    assert body["freshness"]["server"] == "unavailable"
    assert body["freshness"]["index_at"] == 100
    assert body["card_order"] == [pid]
    assert body["refresh"]["stats"] is None
    store.close()


def test_stale_project_shows_warning_glyph_and_text(tmp_path):
    """Status must not be conveyed by color alone (WCAG 2.2 AA)."""
    from bridge.models import GitState

    import bridge.cards as cards_mod

    cfg = load({"db_path": tmp_path / "s.db", "spool_dir": tmp_path / "spool", "stale_hours": 1})
    store = Store(cfg.db_path)
    pid = store.upsert_project("/Users/you/dev/stalerepo", "stalerepo")
    store.upsert_session(
        SessionRecord(session_id="s9", transcript_path="/t/s9",
                      project_path="/Users/you/dev/stalerepo", title="Old work",
                      ended_at="2026-07-30T10:00:00.000Z"),
        pid,
    )
    orig = cards_mod.gitprobe.probe
    cards_mod.gitprobe.probe = lambda p: GitState(
        status="ok", branch="main", dirty_count=47, oldest_uncommitted_at=1
    )
    try:
        c = TestClient(create_app(store, cfg, launch_fn=fake_launch_fn))
        text = c.get("/").text
        # `47 dirty` was `_card.html`'s wording; the Overview attention ladder
        # (`bridge.overview._attention_from_cards`) uses its own summary text
        # for the same fact -- still a word, never colour alone.
        assert "47 uncommitted changes" in text
        assert "Needs review" in text
        assert "uncommitted" in text.lower()
    finally:
        cards_mod.gitprobe.probe = orig
        store.close()


def test_not_a_repo_does_not_render_a_false_warning_on_overview(tmp_path):
    """The per-project `not a git repo` neutral note lived in `_card.html`,
    which retired with the mega-dashboard; Overview's `project_summary_row`
    carries no git-status word at all for a non-actionable state. What must
    still hold on Overview is the WCAG-relevant half of the old contract: a
    project with nothing wrong must never render a false alarm glyph."""
    from bridge.models import GitState

    import bridge.cards as cards_mod

    cfg = load({"db_path": tmp_path / "n.db", "spool_dir": tmp_path / "spool"})
    store = Store(cfg.db_path)
    pid = store.upsert_project("/Users/you/dev/plain", "plain")
    store.upsert_session(
        SessionRecord(session_id="s10", transcript_path="/t/s10",
                      project_path="/Users/you/dev/plain", title="Work",
                      ended_at="2026-07-30T10:00:00.000Z"),
        pid,
    )
    orig = cards_mod.gitprobe.probe
    cards_mod.gitprobe.probe = lambda p: GitState(status="not_a_repo")
    try:
        text = TestClient(create_app(store, cfg, launch_fn=fake_launch_fn)).get("/").text
        assert "plain" in text
        assert "⚠" not in text
    finally:
        cards_mod.gitprobe.probe = orig
        store.close()


def test_tokens_shown_as_absolute_not_percentage(client):
    c, _, _ = client
    text = c.get("/").text
    assert "% of" not in text  # no fabricated denominator
    assert "today" in text.lower()


def test_concurrent_requests_do_not_error(tmp_path):
    """FastAPI dispatches sync routes to a threadpool sharing one connection.

    Without a lock this fails almost every request with
    sqlite3.InterfaceError / 'NoneType' is not subscriptable.
    """
    import threading

    cfg = load({"db_path": tmp_path / "conc.db", "spool_dir": tmp_path / "spool"})
    store = Store(cfg.db_path)
    for n in range(12):
        pid = store.upsert_project(f"/p/{n}", f"p{n}")
        store.upsert_session(
            SessionRecord(session_id=f"s{n}", transcript_path=f"/t/{n}",
                          project_path=f"/p/{n}", title=f"t{n}",
                          ended_at="2026-07-30T10:00:00.000Z",
                          tokens_in=5, tokens_out=5),
            pid,
        )
    client = TestClient(create_app(store, cfg, launch_fn=fake_launch_fn))
    codes: list[int] = []
    errors: list[Exception] = []
    barrier = threading.Barrier(16)

    def hit():
        try:
            barrier.wait()
            for _ in range(6):
                codes.append(client.get("/").status_code)
        except Exception as e:   # noqa: BLE001
            errors.append(e)

    threads = [threading.Thread(target=hit) for _ in range(16)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    store.close()
    assert errors == [], errors[:3]
    assert codes and all(c == 200 for c in codes), sorted(set(codes))


def test_concurrent_mixed_routes_do_not_error(tmp_path):
    """Smoke test, NOT a gate: measured detection is 10/20.

    GET /project/{id} once used store.conn directly, bypassing the lock, which
    both crashed and returned 404 for rows that exist. Reintroducing that bug
    fails this test only about half the time — the interleaving is timing
    dependent and cannot be forced from Python threads. It never fails on
    correct code (0/5), so it is kept as a cheap smoke check; the deterministic
    guard for this bug class is
    test_no_module_outside_store_touches_the_raw_connection.
    """
    import threading

    cfg = load({"db_path": tmp_path / "mixed.db", "spool_dir": tmp_path / "spool"})
    store = Store(cfg.db_path)
    pids = []
    for n in range(10):
        pid = store.upsert_project(f"/p/{n}", f"p{n}")
        pids.append(pid)
        store.upsert_session(
            SessionRecord(session_id=f"s{n}", transcript_path=f"/t/{n}",
                          project_path=f"/p/{n}", title=f"t{n}",
                          ended_at="2026-07-30T10:00:00.000Z",
                          tokens_in=5, tokens_out=5),
            pid,
        )
    client = TestClient(create_app(store, cfg, launch_fn=fake_launch_fn))
    codes: list[int] = []
    errors: list[Exception] = []
    barrier = threading.Barrier(16)

    def hit(i: int):
        try:
            barrier.wait()
            for n in range(6):
                codes.append(client.get("/").status_code)
                codes.append(client.get(f"/project/{pids[(i + n) % len(pids)]}").status_code)
        except Exception as e:  # noqa: BLE001
            errors.append(e)

    threads = [threading.Thread(target=hit, args=(i,)) for i in range(16)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    store.close()
    assert errors == [], errors[:3]
    # A 404 here would mean an interleaved cursor lost a row that exists.
    assert codes and all(c == 200 for c in codes), sorted(set(codes))


def test_no_module_outside_store_touches_the_raw_connection():
    """The lock lives inside Store's methods, so any `.conn` use elsewhere
    bypasses it. The concurrency tests below catch that race only about half
    the time; this catches it every time, and it is what actually failed when
    the first fix left three call sites in api.py and indexer.py unconverted.
    """
    from pathlib import Path

    src = Path(__file__).resolve().parent.parent / "src" / "bridge"
    offenders = {
        f.name: [
            f"{n}: {line.strip()}"
            for n, line in enumerate(f.read_text().splitlines(), 1)
            if ".conn" in line
        ]
        for f in sorted(src.glob("*.py"))
        if f.name != "store.py"
    }
    offenders = {k: v for k, v in offenders.items() if v}
    assert offenders == {}, f"raw connection access outside store.py: {offenders}"


# --- Phase 2: handoff routes -------------------------------------------------


HOSTILE_PROMPT = (
    'quotes " and \' and backticks `whoami`\n'
    "shell substitution $(echo pwned) and ${HOME}\n"
    "a windows path C:\\Users\\x and a tab\there\n"
    "unicode: émoji 🌉 and markup <script>alert(1)</script>\n"
)


@pytest.fixture
def handoff_app(tmp_path):
    cfg = load({"db_path": tmp_path / "h.db", "spool_dir": tmp_path / "spool"})
    store = Store(cfg.db_path)
    yield TestClient(create_app(store, cfg, launch_fn=fake_launch_fn)), store, cfg
    store.close()


def body(hid="h1", path=DEMO, prompt="carry on from here", **kw):
    b = dict(
        id=hid, project_path=path, next_prompt=prompt, session_id="sess-1",
        summary="a summary", suggested_model="claude-opus-5",
        suggested_effort="high",
    )
    b.update(kw)
    return b


def test_post_from_an_aliased_path_attaches_to_the_canonical_project(handoff_app):
    """A handoff from an old ~/Documents cwd must not re-split merged history."""
    c, store, _ = handoff_app
    store.set_alias("/Users/you/Documents/projectX", "/Users/you/dev/projectX")

    r = c.post("/api/handoff", json=body(path="/Users/you/Documents/projectX"))

    assert r.status_code == 201
    assert store.project_by_path("/Users/you/Documents/projectX") is None
    canonical = store.project_by_path("/Users/you/dev/projectX")
    assert canonical is not None
    assert r.json()["project_id"] == canonical["id"]
    assert c.get(f"/api/handoff/{canonical['id']}").json()["id"] == "h1"


def test_post_from_a_path_with_no_project_row_creates_one(handoff_app):
    """Capturing a handoff must never 404 because the project is unindexed."""
    c, store, _ = handoff_app
    r = c.post("/api/handoff", json=body(path="/Users/you/dev/brand-new"))
    assert r.status_code == 201
    row = store.project_by_path("/Users/you/dev/brand-new")
    assert row is not None
    assert row["name"] == "brand-new"


def test_post_to_an_archived_project_restores_it(handoff_app):
    """A handoff is proof the project is alive again; leaving it archived hides the prompt.

    The indexer archives a project the first run it sees the directory gone --
    after a machine reset, every project is gone until it is restored -- and
    deliberately never un-archives it. A later `/handoff` from that directory
    then 201s, queues, and is invisible: the dashboard lists only active
    projects, so the prompt sits under a card the user cannot see.
    """
    c, store, _ = handoff_app
    pid = store.upsert_project("/Users/you/dev/reset-then-restored", "reset-then-restored")
    store.archive_missing(pid, at=1_000)

    r = c.post("/api/handoff", json=body(path="/Users/you/dev/reset-then-restored"))

    assert r.status_code == 201
    assert r.json()["project_id"] == pid
    assert store.get_project(pid)["status"] == "active"
    assert [dict(p)["id"] for p in store.projects()] == [pid]


def test_posting_a_handoff_id_that_carries_path_meaning_is_refused(handoff_app):
    """Refused at the edge, so nothing is stored at all.

    The id becomes the journal file's stem, so `..` in it would aim an
    accepted handoff outside the spool. `spool` refuses it too, but that alone
    is not enough: `post_handoff` swallows a journal failure by design, so
    the request would still 201 with `journaled: false` and leave a row in
    the database that no journal can rebuild -- reachable, and deletable
    only by hand. Rejecting at the edge keeps the failure where nothing was
    accepted at all, a 422 with nothing stored."""
    c, store, cfg = handoff_app

    r = c.post("/api/handoff", json=body("../../pwn"))

    assert r.status_code == 422
    assert store.project_by_path(DEMO) is None
    assert not (cfg.spool_dir.parent.parent / "pwn.json").exists()


def test_posting_the_same_id_twice_yields_one_row(handoff_app):
    """A spool drain and a live POST of the same handoff cannot both insert."""
    c, store, _ = handoff_app
    first = c.post("/api/handoff", json=body("dup"))
    second = c.post("/api/handoff", json=body("dup", prompt="a different prompt"))

    assert first.status_code == 201
    assert second.status_code == 201
    pid = first.json()["project_id"]
    assert len(store.handoffs(pid)) == 1
    assert store.queued_handoff(pid)["next_prompt"] == "carry on from here"


def test_a_hostile_prompt_round_trips_byte_for_byte(handoff_app):
    """Prompts contain quotes, backticks, newlines and `$(...)`, and are large."""
    c, _, _ = handoff_app
    prompt = HOSTILE_PROMPT + "padding " * 5000
    assert len(prompt) > 40_000

    pid = c.post("/api/handoff", json=body(prompt=prompt)).json()["project_id"]
    got = c.get(f"/api/handoff/{pid}").json()["next_prompt"]

    assert got == prompt
    assert len(got) == len(prompt)


def test_boot_drain_ingests_a_spooled_handoff_before_serving(tmp_path):
    cfg = load({"db_path": tmp_path / "b.db", "spool_dir": tmp_path / "spool"})
    spool.write(
        Handoff(id="spooled", project_path=DEMO, next_prompt="from the spool",
                created_at=5),
        cfg.spool_dir,
    )
    store = Store(cfg.db_path)

    c = TestClient(create_app(store, cfg, launch_fn=fake_launch_fn))

    pid = store.project_by_path(DEMO)["id"]
    assert c.get(f"/api/handoff/{pid}").json()["id"] == "spooled"
    assert spool.pending_count(cfg.spool_dir) == 0
    store.close()


def test_an_unreadable_spool_does_not_stop_the_panel_from_starting(tmp_path, monkeypatch):
    """A session must never lose the panel because the spool is broken."""
    cfg = load({"db_path": tmp_path / "u.db", "spool_dir": tmp_path / "spool"})
    store = Store(cfg.db_path)

    def unreadable(*args, **kwargs):
        raise OSError("permission denied")

    monkeypatch.setattr(spool, "drain", unreadable)
    app = create_app(store, cfg, launch_fn=fake_launch_fn)

    assert TestClient(app).get("/").status_code == 200
    assert "error" in app.state.boot_drain
    store.close()


def test_get_returns_204_when_nothing_is_queued(handoff_app):
    c, store, _ = handoff_app
    pid = store.upsert_project(DEMO, "demo")
    r = c.get(f"/api/handoff/{pid}")
    assert r.status_code == 204
    assert r.content == b""


def test_handoffs_plural_returns_all(handoff_app):
    """Several handoffs stay queued per project; the panel needs the whole
    stack, not just the newest -- that's still `GET /api/handoff`'s job."""
    c, _, _ = handoff_app
    c.post("/api/handoff", json=body("h1", path="/proj/a", prompt="plan", session_id="s1"))
    c.post("/api/handoff", json=body("h2", path="/proj/a", prompt="ui", session_id="s2"))

    r = c.get("/api/handoffs", params={"project_path": "/proj/a"})

    assert r.status_code == 200
    assert {h["id"] for h in r.json()} == {"h1", "h2"}


def test_handoffs_plural_empty_is_empty_list(handoff_app):
    """[] rather than 204, so the client renders 'nothing queued' without
    special-casing a no-content status."""
    c, _, _ = handoff_app

    r = c.get("/api/handoffs", params={"project_path": "/proj/none"})

    assert r.status_code == 200
    assert r.json() == []


def test_handoffs_plural_by_project_id_returns_all(handoff_app):
    """The `/{project_id}` sibling of the plural route, mirroring the
    singular `GET /api/handoff/{project_id}`."""
    c, store, _ = handoff_app
    pid = c.post("/api/handoff", json=body("h1", session_id="s1")).json()["project_id"]
    c.post("/api/handoff", json=body("h2", session_id="s2"))

    r = c.get(f"/api/handoffs/{pid}")

    assert r.status_code == 200
    assert {h["id"] for h in r.json()} == {"h1", "h2"}


def test_patch_sets_status_and_rejects_unknown_ids_and_statuses(handoff_app):
    c, _, _ = handoff_app
    pid = c.post("/api/handoff", json=body("h1")).json()["project_id"]

    r = c.patch("/api/handoff/h1", json={"status": "consumed"})
    assert r.status_code == 200
    assert r.json()["status"] == "consumed"
    assert c.get(f"/api/handoff/{pid}").status_code == 204

    assert c.patch("/api/handoff/nope", json={"status": "consumed"}).status_code == 404
    assert c.patch("/api/handoff/h1", json={"status": "banana"}).status_code == 422


def test_patch_refuses_to_move_a_consumed_handoff_back_to_queued(handoff_app):
    """A terminal handoff is done. Re-queueing one would put a prompt the user
    already ran back at the top of the card, ready to be launched a second
    time -- the exact failure `schedspool`'s `missed` rule refuses elsewhere."""
    c, store, _ = handoff_app
    c.post("/api/handoff", json=body("h1"))
    c.patch("/api/handoff/h1", json={"status": "consumed"})

    r = c.patch("/api/handoff/h1", json={"status": "queued"})

    assert r.status_code == 409
    assert "consumed" in r.json()["detail"]
    assert store.get_handoff("h1")["status"] == "consumed"
    assert c.patch("/api/handoff/h1", json={"status": "dismissed"}).status_code == 409


def test_patch_refuses_to_edit_the_prompt_of_a_dismissed_handoff(handoff_app):
    """The text must keep matching what a launch could still run. Rewriting a
    dismissed row's prompt leaves a card whose bytes nothing ever agreed to."""
    c, store, _ = handoff_app
    c.post("/api/handoff", json=body("h1", prompt="original"))
    c.patch("/api/handoff/h1", json={"status": "dismissed"})

    r = c.patch("/api/handoff/h1", json={"next_prompt": "rewritten"})

    assert r.status_code == 409
    assert store.get_handoff("h1")["next_prompt"] == "original"


def test_patch_still_accepts_both_edits_on_a_queued_handoff(handoff_app):
    """The 409 guard above must not cost the ordinary path anything."""
    c, store, _ = handoff_app
    c.post("/api/handoff", json=body("h1", prompt="original"))

    r = c.patch(
        "/api/handoff/h1", json={"next_prompt": "edited", "status": "dismissed"}
    )

    assert r.status_code == 200
    assert store.get_handoff("h1")["next_prompt"] == "edited"
    assert store.get_handoff("h1")["status"] == "dismissed"


def test_a_live_post_is_journaled_so_the_database_stays_disposable(tmp_path):
    """A live POST never passes through the outbox.

    If the server did not journal it, the journal would only ever hold handoffs
    captured while the panel was *down*, and `rm ~/.bridge/bridge.db` would lose
    every one captured while it was up. That is the invariant this phase is
    supposed to preserve, so it is asserted end to end.
    """
    cfg = load({"db_path": tmp_path / "j.db", "spool_dir": tmp_path / "spool"})
    store = Store(cfg.db_path)
    c = TestClient(create_app(store, cfg, launch_fn=fake_launch_fn))

    r = c.post("/api/handoff", json=body("live", prompt="captured while up"))
    assert r.json()["journaled"] is True
    assert (cfg.spool_dir / "drained" / "live.json").exists()
    # It goes straight to the journal, not the outbox: nothing is left pending.
    assert spool.pending_count(cfg.spool_dir) == 0
    store.close()

    cfg.db_path.unlink()
    for suffix in ("-wal", "-shm"):
        Path(str(cfg.db_path) + suffix).unlink(missing_ok=True)

    store2 = Store(cfg.db_path)
    assert store2.handoff_count() == 0
    assert spool.rebuild_if_empty(store2, cfg.spool_dir).drained == 1
    pid = store2.project_by_path(DEMO)["id"]
    assert store2.queued_handoff(pid)["next_prompt"] == "captured while up"
    store2.close()


def test_the_git_fingerprint_survives_a_database_loss(tmp_path):
    """The named failure mode of the whole feature, and the reason
    `create_handoff`'s INSERT had to grow four columns rather than only the
    POST path.

    The journal is what survives `rm ~/.bridge/bridge.db`. A fingerprint that
    reached the database but not the rebuild would disappear on the one
    operation that is supposed to restore it -- and only for handoffs written
    before the rebuild, which is the hardest possible shape to notice.
    """
    cfg = load({"db_path": tmp_path / "fp.db", "spool_dir": tmp_path / "spool"})
    store = Store(cfg.db_path)
    c = TestClient(create_app(store, cfg, launch_fn=fake_launch_fn))
    c.post("/api/handoff", json=body("fp", prompt="carry on", **FP))
    store.close()

    cfg.db_path.unlink()
    for suffix in ("-wal", "-shm"):
        Path(str(cfg.db_path) + suffix).unlink(missing_ok=True)

    store2 = Store(cfg.db_path)
    assert spool.rebuild_if_empty(store2, cfg.spool_dir).drained == 1
    row = store2.get_handoff("fp")
    assert row["created_branch"] == FP["created_branch"]
    assert row["created_head"] == FP["created_head"]
    assert row["created_dirty"] == 3
    assert row["created_ahead"] == 20
    store2.close()


def test_an_edited_prompt_keeps_the_rest_of_its_record_through_a_database_loss(tmp_path):
    """An edit re-journals the handoff over its own creation record -- the same
    `drained/<id>.json` -- so whatever the edit leaves out of that record, the
    rebuild never sees. It once left out every field added after the edit path
    was written: the fingerprint, the thread link, and the kind, so a `blocked`
    handoff came back from `rm bridge.db` as an ordinary `next`."""
    cfg = load({"db_path": tmp_path / "ed.db", "spool_dir": tmp_path / "spool"})
    store = Store(cfg.db_path)
    c = TestClient(create_app(store, cfg, launch_fn=fake_launch_fn))
    c.post("/api/handoff", json=body(
        "ed", prompt="first draft", kind="blocked",
        parent_handoff_id="p1", parent_outcome="partial", **FP,
    ))
    assert c.patch("/api/handoff/ed", json={"next_prompt": "second draft"}).status_code == 200
    store.close()

    cfg.db_path.unlink()
    for suffix in ("-wal", "-shm"):
        Path(str(cfg.db_path) + suffix).unlink(missing_ok=True)

    store2 = Store(cfg.db_path)
    assert spool.rebuild_if_empty(store2, cfg.spool_dir).drained == 1
    row = store2.get_handoff("ed")
    assert row["next_prompt"] == "second draft"
    assert row["kind"] == "blocked"
    assert (row["parent_handoff_id"], row["parent_outcome"]) == ("p1", "partial")
    assert row["created_branch"] == FP["created_branch"]
    assert row["created_head"] == FP["created_head"]
    assert (row["created_dirty"], row["created_ahead"]) == (3, 20)
    store2.close()


# --- the thread: which handoff a session came from, and what became of it ----


def test_origin_finds_the_handoff_a_session_was_launched_from(handoff_app):
    """A session launched from a handoff receives that handoff's TEXT and
    nothing else -- no id, no provenance. Without this it cannot report back on
    the thing it was asked to do, because it cannot name it."""
    c, store, _ = handoff_app
    pid = c.post("/api/handoff", json=body("h1")).json()["project_id"]
    store.create_launch(Launch(id="l1", project_id=pid, handoff_id="h1",
                               session_id="sess-abc", mode="terminal",
                               prompt="p", launched_at=10))

    r = c.get("/api/origin", params={"session_id": "sess-abc"})

    assert r.status_code == 200
    assert r.json()["id"] == "h1"


def test_origin_is_204_for_a_session_nobody_launched(handoff_app):
    """The ordinary case: most sessions are started by hand. Not an error."""
    c, _, _ = handoff_app
    assert c.get("/api/origin", params={"session_id": "nope"}).status_code == 204


def test_origin_matches_a_background_launch_by_its_short_id(handoff_app):
    """`claude --bg` mints its own session id and prints only an 8-hex handle,
    so the row exists under `short_id` before it exists under `session_id`. A
    session asking early must still find itself."""
    c, store, _ = handoff_app
    pid = c.post("/api/handoff", json=body("h1")).json()["project_id"]
    store.create_launch(Launch(id="l1", project_id=pid, handoff_id="h1",
                               session_id=None, mode="background",
                               prompt="p", launched_at=10))
    store.set_launch_session("l1", None, "deadbeef")

    r = c.get("/api/origin", params={"session_id": "deadbeef-1111-4222-8333-444455556666"})

    assert r.status_code == 200
    assert r.json()["id"] == "h1"


def test_origin_returns_the_most_recent_launch_of_a_relaunched_session(handoff_app):
    """One session id can appear on more than one launch row. The newest is the
    one that produced the session now asking."""
    c, store, _ = handoff_app
    pid = c.post("/api/handoff", json=body("old")).json()["project_id"]
    c.post("/api/handoff", json=body("new", session_id="sess-2"))
    for lid, hid, at in (("l1", "old", 10), ("l2", "new", 99)):
        store.create_launch(Launch(id=lid, project_id=pid, handoff_id=hid,
                                   session_id="sess-abc", mode="terminal",
                                   prompt="p", launched_at=at))

    assert c.get("/api/origin", params={"session_id": "sess-abc"}
                 ).json()["id"] == "new"


def test_a_handoff_records_the_thread_it_continues(handoff_app):
    """Both fields land on the CHILD. The parent row is never written to, so a
    thread costs no cross-row update and no second journal record type."""
    c, store, _ = handoff_app
    c.post("/api/handoff", json=body("parent"))

    c.post("/api/handoff", json=body("child", session_id="sess-2",
                                     parent_handoff_id="parent",
                                     parent_outcome="partial"))

    child = store.get_handoff("child")
    assert child["parent_handoff_id"] == "parent"
    assert child["parent_outcome"] == "partial"
    assert store.get_handoff("parent")["status"] == "queued", "parent untouched"


def test_an_outcome_with_no_handoff_to_judge_is_refused(handoff_app):
    """A verdict that cannot be attached to what it judged is not storable data,
    and 422 at the edge beats a row nothing can ever interpret."""
    c, _, _ = handoff_app
    r = c.post("/api/handoff", json=body("h1", parent_outcome="done"))
    assert r.status_code == 422


def test_an_unknown_outcome_is_refused(handoff_app):
    """A closed set, unlike model/effort. A typo'd fourth value would render as
    itself and silently become a category nothing counts."""
    c, _, _ = handoff_app
    r = c.post("/api/handoff", json=body("h1", parent_handoff_id="p",
                                         parent_outcome="mostly"))
    assert r.status_code == 422


def test_the_thread_survives_a_database_loss(tmp_path):
    """Same rebuild path the fingerprint takes, for the same reason: the journal
    is what `rm ~/.bridge/bridge.db` leaves behind, and a thread that vanished
    there would take every verdict in the project's history with it."""
    cfg = load({"db_path": tmp_path / "t.db", "spool_dir": tmp_path / "spool"})
    store = Store(cfg.db_path)
    c = TestClient(create_app(store, cfg, launch_fn=fake_launch_fn))
    c.post("/api/handoff", json=body("parent"))
    c.post("/api/handoff", json=body("child", session_id="s2",
                                     parent_handoff_id="parent",
                                     parent_outcome="done"))
    store.close()

    cfg.db_path.unlink()
    for suffix in ("-wal", "-shm"):
        Path(str(cfg.db_path) + suffix).unlink(missing_ok=True)

    store2 = Store(cfg.db_path)
    spool.rebuild_if_empty(store2, cfg.spool_dir)
    child = store2.get_handoff("child")
    assert child["parent_handoff_id"] == "parent"
    assert child["parent_outcome"] == "done"
    store2.close()


def test_the_history_row_carries_its_parents_summary(handoff_app):
    """So the history table names the thread without a query per row."""
    c, store, _ = handoff_app
    pid = c.post("/api/handoff", json=body("parent", summary="Built the CLI")
                 ).json()["project_id"]
    c.post("/api/handoff", json=body("child", session_id="s2",
                                     parent_handoff_id="parent",
                                     parent_outcome="done"))

    rows = {r["id"]: r for r in store.handoffs(pid)}
    assert rows["child"]["parent_summary"] == "Built the CLI"
    assert rows["parent"]["parent_summary"] is None


def test_a_dangling_parent_pointer_still_renders_its_row(handoff_app):
    """The pointer is deliberately not a foreign key: a pruned parent must leave
    a thread that renders unnamed, not a row that cannot be read."""
    c, store, _ = handoff_app
    pid = c.post("/api/handoff", json=body("child", parent_handoff_id="gone",
                                           parent_outcome="dropped")
                 ).json()["project_id"]

    row = store.handoffs(pid)[0]
    assert row["parent_handoff_id"] == "gone"
    assert row["parent_summary"] is None


def test_a_queued_prompt_is_html_escaped_on_the_card(handoff_app):
    """A prompt is arbitrary text and routinely contains markup.

    The raw prompt (and the Copy button that targets it) render on the
    Project workspace's Current tab now -- Overview's attention item shows
    only the handoff's `summary`, never the full prompt text."""
    c, _, _ = handoff_app
    prompt = "before <script>alert('xss')</script> after"
    pid = c.post("/api/handoff", json=body("h1", prompt=prompt)).json()["project_id"]

    html = c.get(f"/project/{pid}?tab=current").text

    assert "<script>alert(" not in html, "the prompt was rendered as live markup"
    assert "&lt;script&gt;alert(" in html
    assert "Copy prompt" in html


def test_the_card_shows_the_handoff_and_a_labelled_copy_affordance(handoff_app):
    c, _, _ = handoff_app
    pid = c.post(
        "/api/handoff", json=body("h1", prompt="carry on from here")
    ).json()["project_id"]

    html = c.get(f"/project/{pid}?tab=current").text

    assert "Queued handoff" in html
    assert "a summary" in html
    # The button says what it does, and the confirmation is a live region so it
    # is announced without moving focus.
    assert ">Copy prompt<" in html
    # Asserted on the copy span itself, not on the page: the card renders three
    # status lines, so a bare `role="status"` substring stays true after the
    # copy confirmation loses its live region entirely.
    copy_status = re.search(r'<span[^>]*data-copy-status="handoff-h1"[^>]*>', html)
    assert copy_status, "no copy-confirmation element on the card"
    assert 'role="status"' in copy_status.group(0)
    assert 'aria-live="polite"' in copy_status.group(0)
    assert 'data-copy-target="handoff-h1"' in html
    assert 'id="handoff-h1"' in html


def test_a_card_with_no_handoff_shows_no_empty_affordance(client):
    """No orphan Copy button, no empty block, on the majority of cards."""
    c, _, pid = client
    html = c.get(f"/project/{pid}?tab=current").text
    assert "Next step queued" not in html
    assert "Copy prompt" not in html
    assert "data-copy-target" not in html


def test_the_project_page_lists_past_handoffs_with_their_status(handoff_app):
    c, store, _ = handoff_app
    pid = c.post("/api/handoff", json=body("old", prompt="first")).json()["project_id"]
    c.post("/api/handoff", json=body("new", prompt="second"))

    html = c.get(f"/project/{pid}?tab=handoffs").text

    assert "<caption>Handoffs</caption>" in html
    assert "superseded" in html
    assert "queued" in html


# --- Phase 3: the launcher ---------------------------------------------------

SESSION_ID = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"


def recording_launcher(result=None):
    """A `launch_fn` double that records its calls.

    Assign `.result` to steer it: a `LaunchResult` is returned, an exception is
    raised, which is the difference between a spawn that failed and a launch that
    was refused before anything was recorded.

    Every test below passes one of these. `create_app`'s default is the real
    `launcher.launch`, which shells out to `/usr/bin/osascript` and would open a
    real Terminal window running a real, token-burning session -- so this is not
    testability polish, it is what makes it impossible for a route test to spawn
    anything by accident.

    It reproduces the two side effects of a real launch that the routes are held
    to: `launch()` resolves the project through the alias table, and a *started*
    launch consumes its handoff. Task 3's tests prove the real launcher does both;
    without them here a route test could pass while asserting nothing.
    """
    calls: list[tuple] = []

    def launch_fn(store, cfg, spec, handoff_id=None, **kwargs):
        calls.append((spec, handoff_id))
        if isinstance(launch_fn.result, Exception):
            # A `LaunchError` refuses the launch before any row exists, so this
            # returns nothing and writes nothing, exactly as the real one does.
            raise launch_fn.result
        resolve_project(store, spec.project_path)
        if launch_fn.result.outcome == "started" and handoff_id:
            store.set_handoff_status(handoff_id, "consumed")
        return launch_fn.result

    launch_fn.calls = calls
    launch_fn.result = result or launcher.LaunchResult(
        launch_id="l1", outcome="started", session_id=SESSION_ID,
        short_id=SESSION_ID[:8],
    )
    return launch_fn


@pytest.fixture
def launch_app(tmp_path):
    """An app wired to a recording launch double.

    `launches_dir` is overridden alongside `spool_dir` even though nothing here
    spawns: `conftest`'s autouse guard raises `RealBridgeDirTouched` -- a
    `BaseException`, so no catch-all can swallow it -- the moment a launcher
    writer sees the real `~/.bridge`, and a fixture that forgot the override would
    litter the user's own launches directory.
    """
    cfg = load({
        "db_path": tmp_path / "l.db",
        "spool_dir": tmp_path / "spool",
        "launches_dir": tmp_path / "launches",
    })
    store = Store(cfg.db_path)
    fake = recording_launcher()
    yield TestClient(create_app(store, cfg, launch_fn=fake)), store, cfg, fake
    store.close()


def test_a_launch_from_an_aliased_path_attaches_to_the_canonical_project(launch_app):
    """A ▶ pressed on an old ~/Documents path must not re-split merged history.

    The launch sends an explicit handoff_id but no prompt, so `fire()` still has
    to resolve the project path's alias itself for the spec it hands the
    launcher -- which is the resolution being asserted. The handoff carries no
    summary and the alias's directory name differs from the canonical one, so
    the launch title also proves `post_launch` resolves the alias itself for
    its own title default, rather than using the raw, un-resolved path.
    """
    c, store, _, fake = launch_app
    store.set_alias("/Users/you/Documents/old-name", "/Users/you/dev/projectX")
    c.post("/api/handoff", json=body("h1", path="/Users/you/dev/projectX", summary=None))

    r = c.post("/api/launch",
               json={"project_path": "/Users/you/Documents/old-name",
                     "handoff_id": "h1"})

    assert r.status_code == 200, r.text
    assert r.json()["outcome"] == "started"
    assert r.json()["handoff_id"] == "h1"
    assert store.project_by_path("/Users/you/Documents/old-name") is None
    assert store.project_by_path("/Users/you/dev/projectX") is not None
    # `fire()` resolves the alias itself (Task 2), so the spec it hands the
    # launcher already carries the canonical path -- a real terminal launch
    # `cd`s into `spec.project_path` directly, and `cd`-ing into the OLD path
    # here would try to enter a directory that no longer exists.
    spec, handoff_id = fake.calls[0]
    assert spec.project_path == "/Users/you/dev/projectX"
    assert handoff_id == "h1"
    # And the title falls back to the *canonical* project name, not the raw
    # alias -- `post_launch` must resolve the alias itself for this default.
    assert spec.title == "projectX"


def test_a_failed_launch_is_a_200_carrying_the_error_and_the_prompt(launch_app):
    """The panel needs both in one response to show one and copy the other."""
    c, _, _, fake = launch_app
    c.post("/api/handoff", json=body("h1", prompt="carry on from here"))
    fake.result = launcher.LaunchResult(
        launch_id="l9", outcome="failed", error="/usr/bin/osascript exited 1: boom"
    )

    r = c.post("/api/launch", json={"project_path": DEMO, "handoff_id": "h1"})

    assert r.status_code == 200, r.text
    got = r.json()
    assert got["outcome"] == "failed"
    assert got["error"], "a failed launch must say why"
    assert got["prompt"] == "carry on from here"  # the clipboard fallback
    assert got["session_id"] is None
    # And the prompt is still queued, so the user is never stuck.
    assert c.get("/api/handoff", params={"project_path": DEMO}).json()["id"] == "h1"


def test_patch_next_prompt_changes_the_queued_text_and_leaves_it_queued(launch_app):
    """An inline edit persists, and editing is not consuming."""
    c, _, cfg, _ = launch_app
    pid = c.post("/api/handoff",
                 json=body("h1", prompt="the old plan")).json()["project_id"]

    r = c.patch("/api/handoff/h1", json={"next_prompt": "the edited plan"})

    assert r.status_code == 200, r.text
    assert r.json()["next_prompt"] == "the edited plan"
    assert r.json()["status"] == "queued"
    got = c.get(f"/api/handoff/{pid}").json()
    assert got["next_prompt"] == "the edited plan"
    assert got["status"] == "queued"
    # Re-journalled, so `rm ~/.bridge/bridge.db` restores the edit and not the
    # text it replaced.
    journal = json.loads(
        (cfg.spool_dir / "drained" / "h1.json").read_text(encoding="utf-8")
    )
    assert journal["next_prompt"] == "the edited plan"


def test_a_hostile_edited_prompt_round_trips_byte_for_byte(launch_app):
    """The Phase 2 assertion for POST, applied to the edit path."""
    c, _, _, _ = launch_app
    prompt = HOSTILE_PROMPT + "padding " * 5000
    assert len(prompt) > 40_000
    pid = c.post("/api/handoff",
                 json=body("h1", prompt="short")).json()["project_id"]

    assert c.patch("/api/handoff/h1", json={"next_prompt": prompt}).status_code == 200

    got = c.get(f"/api/handoff/{pid}").json()["next_prompt"]
    assert got == prompt
    assert len(got) == len(prompt)


def test_a_kind_only_patch_journals_and_persists_the_new_kind(launch_app):
    """The panel's park/block control PATCHes kind alone -- that body must be
    a real edit, not the empty-PATCH 422 and not a silent no-op."""
    c, store, cfg, _ = launch_app
    pid = c.post("/api/handoff",
                 json=body("h1", prompt="carry on from here")).json()["project_id"]

    r = c.patch("/api/handoff/h1", json={"kind": "blocked"})

    assert r.status_code == 200, r.text
    assert r.json()["kind"] == "blocked"
    assert r.json()["status"] == "queued"
    assert c.get(f"/api/handoff/{pid}").json()["kind"] == "blocked"
    assert store.get_handoff("h1")["kind"] == "blocked"
    journal = json.loads(
        (cfg.spool_dir / "drained" / "h1.json").read_text(encoding="utf-8")
    )
    assert journal["kind"] == "blocked"


def test_a_posted_kind_survives_a_rebuild_into_an_empty_database(tmp_path):
    """POST-level, deliberately: the creation record journals the kind the
    CLI named, and the ingest persists it (`kind=body.kind` at POST,
    `h.kind or "next"` at insert). Overview tests queue rows through a store
    helper that never reaches either line, so they cannot defend this path --
    only a POST followed by a database loss can."""
    cfg = load({"db_path": tmp_path / "ed.db", "spool_dir": tmp_path / "spool"})
    store = Store(cfg.db_path)
    c = TestClient(create_app(store, cfg, launch_fn=fake_launch_fn))
    assert c.post("/api/handoff",
                  json=body("posted", prompt="posted blocked", kind="blocked")
                  ).status_code == 201
    store.close()

    cfg.db_path.unlink()
    for suffix in ("", "-wal", "-shm"):
        Path(str(cfg.db_path) + suffix).unlink(missing_ok=True)

    store2 = Store(cfg.db_path)
    assert spool.rebuild_if_empty(store2, cfg.spool_dir).drained == 1
    row = store2.get_handoff("posted")
    assert row["kind"] == "blocked"
    assert row["next_prompt"] == "posted blocked"
    store2.close()


def test_a_kind_change_survives_a_rebuild_into_an_empty_database(tmp_path):
    """The journal-forgetting-the-kind trap, end to end.

    A changed kind has to reach the journal record that a rebuild reads --
    rebuilt from the WHOLE row, never a hand-picked field list, which is the
    list that once silently dropped the fingerprint, the thread and the kind
    when the prompt edit re-journalled. Change the kind through the API, lose
    the database, and an empty store rebuilt from the spool must come back
    with the new kind (and the prompt it never touched).
    """
    cfg = load({"db_path": tmp_path / "ed.db", "spool_dir": tmp_path / "spool"})
    store = Store(cfg.db_path)
    c = TestClient(create_app(store, cfg, launch_fn=fake_launch_fn))
    c.post("/api/handoff", json=body("ed", prompt="first draft", kind="next"))
    assert c.patch("/api/handoff/ed", json={"kind": "parked"}).status_code == 200
    store.close()

    cfg.db_path.unlink()
    for suffix in ("-wal", "-shm"):
        Path(str(cfg.db_path) + suffix).unlink(missing_ok=True)

    store2 = Store(cfg.db_path)
    assert spool.rebuild_if_empty(store2, cfg.spool_dir).drained == 1
    row = store2.get_handoff("ed")
    assert row["kind"] == "parked"
    assert row["next_prompt"] == "first draft"
    assert row["status"] == "queued"
    store2.close()


def test_a_kind_only_patch_does_not_rewrite_the_prompt(launch_app):
    """Kind and prompt are independent columns edited through one PATCH: a
    kind-only body must leave the prompt bytes exactly as authored, in the row
    and in the journal record that replaces the creation record."""
    c, store, cfg, _ = launch_app
    c.post("/api/handoff", json=body("h1", prompt="the exact authored bytes"))

    assert c.patch("/api/handoff/h1", json={"kind": "parked"}).status_code == 200

    assert store.get_handoff("h1")["next_prompt"] == "the exact authored bytes"
    journal = json.loads(
        (cfg.spool_dir / "drained" / "h1.json").read_text(encoding="utf-8")
    )
    assert journal["next_prompt"] == "the exact authored bytes"
    assert journal["kind"] == "parked"


def test_a_prompt_only_patch_does_not_reset_the_kind(launch_app):
    """The other direction: re-journalling a prompt edit builds the record
    from the whole row, so a previously set kind rides along instead of being
    reset to whatever the edit path assumed."""
    c, store, cfg, _ = launch_app
    c.post("/api/handoff", json=body("h1", prompt="original", kind="blocked"))

    assert c.patch("/api/handoff/h1",
                   json={"next_prompt": "edited"}).status_code == 200

    assert store.get_handoff("h1")["next_prompt"] == "edited"
    assert store.get_handoff("h1")["kind"] == "blocked"
    journal = json.loads(
        (cfg.spool_dir / "drained" / "h1.json").read_text(encoding="utf-8")
    )
    assert journal["next_prompt"] == "edited"
    assert journal["kind"] == "blocked"


def test_a_combined_prompt_and_kind_patch_journals_once_carrying_both(launch_app):
    """A body carrying BOTH edits must be journalled ONCE, carrying both.

    Two sequential journals would let the second overwrite the first in the
    replaced record (`<id>.json` holds one creation record, replaced
    wholesale), so the rebuild would resurrect whichever edit lost the race
    between the two writes.
    """
    c, store, cfg, _ = launch_app
    c.post("/api/handoff", json=body("h1", prompt="original", kind="next"))

    r = c.patch("/api/handoff/h1",
                json={"next_prompt": "edited", "kind": "parked"})

    assert r.status_code == 200, r.text
    row = store.get_handoff("h1")
    assert row["next_prompt"] == "edited"
    assert row["kind"] == "parked"
    journal = json.loads(
        (cfg.spool_dir / "drained" / "h1.json").read_text(encoding="utf-8")
    )
    assert journal["next_prompt"] == "edited"
    assert journal["kind"] == "parked"
    # And the FILE is the record the rebuild reads, not the row: a rebuild
    # into an empty database must carry both edits, or a two-journal
    # implementation that overwrote the first edit passes on the row alone.
    store.close()
    for suffix in ("", "-wal", "-shm"):
        Path(str(cfg.db_path) + suffix).unlink(missing_ok=True)
    store2 = Store(cfg.db_path)
    assert spool.rebuild_if_empty(store2, cfg.spool_dir).drained == 1
    rebuilt = store2.get_handoff("h1")
    assert rebuilt["next_prompt"] == "edited"
    assert rebuilt["kind"] == "parked"
    store2.close()


def test_a_kind_patch_on_a_dismissed_handoff_is_409_and_changes_nothing(launch_app):
    """The queued-only guard covers kind too: a handoff dismissed in another
    tab (or consumed by a launch) between render and click must not quietly
    become blocked/parked -- it is no longer queued, and its kind is part of
    what a rebuild must restore faithfully."""
    c, store, cfg, _ = launch_app
    c.post("/api/handoff", json=body("h1", prompt="original", kind="next"))
    assert c.patch("/api/handoff/h1", json={"status": "dismissed"}).status_code == 200

    r = c.patch("/api/handoff/h1", json={"kind": "blocked"})

    assert r.status_code == 409
    row = store.get_handoff("h1")
    assert row["kind"] == "next"
    assert row["status"] == "dismissed"
    assert row["next_prompt"] == "original"
    journal = json.loads(
        (cfg.spool_dir / "drained" / "h1.json").read_text(encoding="utf-8")
    )
    assert journal["kind"] == "next"


def test_an_unknown_kind_is_422_and_never_persisted(launch_app):
    """`kind` is a closed set (`HandoffKind`), refused at the edge like an
    unknown status -- a typo'd fourth value would render as itself and quietly
    become a category nothing ranks."""
    c, store, _, _ = launch_app
    c.post("/api/handoff", json=body("h1", kind="next"))

    r = c.patch("/api/handoff/h1", json={"kind": "banana"})

    assert r.status_code == 422
    assert store.get_handoff("h1")["kind"] == "next"


def test_a_prompt_patch_journal_failure_leaves_the_row_untouched(
    launch_app, monkeypatch
):
    """Failure injection, prompt branch (`patch-journal-order.json` pre-proof).

    `patch_handoff` does not catch a journal failure (unlike `post_handoff`,
    which must never cost the user the prompt): the OSError propagates AND
    the row keeps the pre-PATCH prompt AND the journal file still holds the
    original. Under the order-swap mutant (store write before journal) the
    row assertion FAILS -- that discrimination is the whole point of writing
    this test; the happy-path rebuild tests pass under a swap.
    """
    c, store, cfg, _ = launch_app
    c.post("/api/handoff", json=body("h1", prompt="original"))
    before = (cfg.spool_dir / "drained" / "h1.json").read_text(encoding="utf-8")

    def boom(*a, **kw):
        raise OSError("disk full")

    monkeypatch.setattr(spool, "journal", boom)
    try:
        with pytest.raises(OSError):
            c.patch("/api/handoff/h1", json={"next_prompt": "edited"})
    finally:
        monkeypatch.undo()

    row = store.get_handoff("h1")
    assert row["next_prompt"] == "original"
    assert row["status"] == "queued"
    assert (cfg.spool_dir / "drained" / "h1.json").read_text(encoding="utf-8") == before


def test_a_status_patch_journal_failure_leaves_the_row_untouched(
    launch_app, monkeypatch
):
    """Failure injection, status branch: journal_status raises, the PATCH
    surfaces it, and the row stays queued -- under the swap mutant the status
    would already be `dismissed` when the raise lands."""
    c, store, _, _ = launch_app
    c.post("/api/handoff", json=body("h1", prompt="original"))

    def boom(*a, **kw):
        raise OSError("disk full")

    monkeypatch.setattr(spool, "journal_status", boom)
    try:
        with pytest.raises(OSError):
            c.patch("/api/handoff/h1", json={"status": "dismissed"})
    finally:
        monkeypatch.undo()

    row = store.get_handoff("h1")
    assert row["status"] == "queued"
    assert row["next_prompt"] == "original"


def test_a_kind_and_prompt_patch_journal_failure_leaves_both_unchanged(
    launch_app, monkeypatch
):
    """Failure injection, the combined branch: ONE journal covers both
    edits, so a failure there leaves prompt AND kind at their pre-PATCH
    values in the row and in the journal record."""
    c, store, cfg, _ = launch_app
    c.post("/api/handoff", json=body("h1", prompt="original", kind="next"))

    def boom(*a, **kw):
        raise OSError("disk full")

    monkeypatch.setattr(spool, "journal", boom)
    try:
        with pytest.raises(OSError):
            c.patch("/api/handoff/h1",
                    json={"next_prompt": "edited", "kind": "blocked"})
    finally:
        monkeypatch.undo()

    row = store.get_handoff("h1")
    assert row["next_prompt"] == "original"
    assert row["kind"] == "next"
    assert row["status"] == "queued"
    journal = json.loads(
        (cfg.spool_dir / "drained" / "h1.json").read_text(encoding="utf-8")
    )
    assert journal["next_prompt"] == "original"
    assert journal["kind"] == "next"


def test_a_launching_handoff_refuses_every_edit(launch_app):
    """A claimed (mid-spawn) row is `launching`, not `queued`: prompt,
    status AND kind PATCHes all 409 and the row is untouched.

    `launching` is not even in `HandoffStatus` -- only
    `claim_queued_handoff` sets it -- which is why the guard-widening mutant
    (`status not in (queued, launching)`) survived without a test naming
    this state (`patch-queued-guard.json` 1B)."""
    c, store, _, _ = launch_app
    pid = c.post("/api/handoff",
                 json=body("h1", prompt="original", kind="next")).json()["project_id"]
    claimed = store.claim_queued_handoff("h1", pid)
    assert claimed is not None
    assert store.get_handoff("h1")["status"] == "launching"

    for payload in ({"next_prompt": "edited"}, {"status": "dismissed"},
                    {"kind": "blocked"}):
        r = c.patch("/api/handoff/h1", json=payload)
        assert r.status_code == 409, payload

    row = store.get_handoff("h1")
    assert row["status"] == "launching"
    assert row["next_prompt"] == "original"
    assert row["kind"] == "next"


def test_a_kind_patch_journal_failure_leaves_the_row_untouched(
    launch_app, monkeypatch
):
    """The kind branch is journal-then-write, like the prompt branch: a
    journal failure must surface with the row untouched, never leave a
    saved edit the journal has never heard of (the journal is what survives
    `rm ~/.bridge/bridge.db`). This is the injection test the order-swap
    mutant needs -- the happy-path rebuild test passes under a swap."""
    c, store, _, _ = launch_app
    c.post("/api/handoff", json=body("h1", prompt="original", kind="next"))

    def boom(*a, **kw):
        raise OSError("disk full")

    monkeypatch.setattr(spool, "journal", boom)
    try:
        with pytest.raises(OSError):
            c.patch("/api/handoff/h1", json={"kind": "blocked"})
    finally:
        monkeypatch.undo()

    row = store.get_handoff("h1")
    assert row["kind"] == "next"
    assert row["next_prompt"] == "original"
    assert row["status"] == "queued"


def test_a_patch_with_neither_field_is_422_not_a_silent_no_op(launch_app):
    """Two optional fields alone would make `PATCH {}` a 200 that did nothing."""
    c, store, _, _ = launch_app
    c.post("/api/handoff", json=body("h1", prompt="unchanged"))

    assert c.patch("/api/handoff/h1", json={}).status_code == 422
    assert c.patch("/api/handoff/h1",
                   json={"status": None, "next_prompt": None}).status_code == 422

    row = store.get_handoff("h1")
    assert row["next_prompt"] == "unchanged"
    assert row["status"] == "queued"


def test_a_successful_launch_consumes_the_handoff(launch_app):
    """Otherwise the card keeps offering a prompt that is already running."""
    c, _, _, fake = launch_app
    pid = c.post("/api/handoff", json=body("h1")).json()["project_id"]

    assert c.post("/api/launch", json={"project_path": DEMO, "handoff_id": "h1"}
                  ).json()["outcome"] == "started"

    assert c.get(f"/api/handoff/{pid}").status_code == 204
    # Consumption and its journal record are the launcher's, which is why the id
    # reaching it matters more here than the status write itself.
    assert fake.calls[0][1] == "h1"


# --- the fingerprint, and the drift it makes visible -------------------------


FP = {"created_branch": "feat/x", "created_head": "672c726" + "a" * 33,
      "created_dirty": 3, "created_ahead": 20}


def test_a_handoffs_git_fingerprint_is_stored_and_read_back(handoff_app):
    """Captured CLI-side at authoring time, so the server's only job is to not
    lose it between the POST and the row."""
    c, store, _ = handoff_app
    c.post("/api/handoff", json=body("h1", **FP))

    row = store.get_handoff("h1")
    assert row["created_branch"] == FP["created_branch"]
    assert row["created_head"] == FP["created_head"]
    assert row["created_dirty"] == 3
    assert row["created_ahead"] == 20


def test_a_handoff_posted_without_a_fingerprint_is_still_accepted(handoff_app):
    """An older `bridge` on the same machine posts exactly this body, and a
    handoff must never be refused over a field that did not exist when the
    client shipped."""
    c, store, _ = handoff_app
    assert c.post("/api/handoff", json=body("h1")).status_code == 201
    assert store.get_handoff("h1")["created_head"] is None


def test_a_drifted_handoff_launches_with_a_preamble_naming_what_moved(launch_app):
    """The prompt states a branch and a commit as fact. When the panel can see
    that both have moved, the next session is told so in the bytes it receives
    -- a badge on a card it will never look at is not where that belongs."""
    c, store, _, fake = launch_app
    pid = c.post("/api/handoff", json=body("h1", prompt="carry on", **FP)
                 ).json()["project_id"]
    store.put_git_cache(
        pid, GitState(status="ok", branch="main", head="efb7759" + "b" * 33), 1000)

    c.post("/api/launch", json={"project_path": DEMO, "handoff_id": "h1"})

    ran = fake.calls[0][0].prompt
    assert ran.startswith("[bridge]")
    assert "feat/x" in ran and "main" in ran
    assert ran.endswith("carry on"), "the authored prompt must survive verbatim"


def test_an_undrifted_handoff_launches_the_authored_bytes_untouched(launch_app):
    """The counterpart that makes the test above mean something. A repo that has
    not moved must add nothing at all -- a preamble on every launch would be
    noise the next session learns to skip, which costs it the one time it is
    real."""
    c, store, _, fake = launch_app
    same = GitState(status="ok", branch=FP["created_branch"], head=FP["created_head"])
    pid = c.post("/api/handoff", json=body("h1", prompt="carry on", **FP)
                 ).json()["project_id"]
    store.put_git_cache(pid, same, 1000)

    c.post("/api/launch", json={"project_path": DEMO, "handoff_id": "h1"})

    assert fake.calls[0][0].prompt == "carry on"


def test_a_handoff_with_no_fingerprint_never_gets_a_preamble(launch_app):
    """Silence, not a guess: nothing was recorded to compare, so the repo may
    have moved a hundred commits and Bridge has no standing to say."""
    c, store, _, fake = launch_app
    pid = c.post("/api/handoff", json=body("h1", prompt="carry on")
                 ).json()["project_id"]
    store.put_git_cache(
        pid, GitState(status="ok", branch="main", head="e" * 40), 1000)

    c.post("/api/launch", json={"project_path": DEMO, "handoff_id": "h1"})

    assert fake.calls[0][0].prompt == "carry on"


def test_an_unreadable_repo_adds_no_preamble(launch_app):
    """A cache miss is not evidence of stillness either, and a launch must never
    block on a fresh `git` call in a repo that is slow or gone."""
    c, _, _, fake = launch_app
    c.post("/api/handoff", json=body("h1", prompt="carry on", **FP))

    c.post("/api/launch", json={"project_path": DEMO, "handoff_id": "h1"})

    assert fake.calls[0][0].prompt == "carry on"


def test_an_edited_prompt_still_gets_the_drift_preamble(launch_app):
    """The panel's Run-now posts the textarea's bytes alongside the handoff id.
    An edit changes the instruction, not the premise: it is still this handoff,
    and the tree it was written against has still moved."""
    c, store, _, fake = launch_app
    pid = c.post("/api/handoff", json=body("h1", prompt="original", **FP)
                 ).json()["project_id"]
    store.put_git_cache(
        pid, GitState(status="ok", branch="main", head="e" * 40), 1000)

    c.post("/api/launch", json={"project_path": DEMO, "handoff_id": "h1",
                                "prompt": "edited on the card"})

    assert fake.calls[0][0].prompt.endswith("edited on the card")
    assert fake.calls[0][0].prompt.startswith("[bridge]")


def test_a_launch_with_no_handoff_at_all_gets_no_preamble(launch_app):
    """An ad-hoc prompt has no fingerprint and no premise to have rotted."""
    c, _, _, fake = launch_app
    c.post("/api/launch", json={"project_path": DEMO, "prompt": "just run this"})

    assert fake.calls[0][0].prompt == "just run this"


def test_a_launch_with_an_explicit_handoff_id_and_no_prompt_uses_its_next_prompt(launch_app):
    """`bridge launch` sends a handoff_id but no prompt; this pins that contract.

    A project may have several queued handoffs, so the id must be explicit --
    unlike the old fallback, the route no longer guesses which one to run.
    """
    c, _, _, fake = launch_app
    c.post("/api/handoff", json=body("h1", prompt="carry on from here"))

    r = c.post("/api/launch", json={"project_path": DEMO, "handoff_id": "h1",
                                    "mode": "background",
                                    "model": "opus", "effort": "high"})

    assert r.status_code == 200, r.text
    spec, handoff_id = fake.calls[0]
    assert spec.prompt == "carry on from here"
    assert handoff_id == "h1"
    assert (spec.mode, spec.model, spec.effort) == ("background", "opus", "high")
    assert spec.title == "a summary"  # defaulted from the handoff's summary
    assert spec.session_id is None  # minted by the launcher, never by the client


def test_a_launch_with_nothing_queued_and_no_prompt_is_a_clear_error(launch_app):
    """Not a 500, and not an empty session either."""
    c, store, _, fake = launch_app
    store.upsert_project(DEMO, "demo")

    r = c.post("/api/launch", json={"project_path": DEMO})

    assert r.status_code == 422
    assert "queued" in r.json()["detail"].lower()
    assert fake.calls == [], "a refused launch must not reach the launcher"

    # Same answer for a project that was never indexed, and the refusal does not
    # bring its row into existence on the way out.
    unknown = "/Users/you/dev/never-indexed"
    assert c.post("/api/launch", json={"project_path": unknown}).status_code == 422
    assert store.project_by_path(unknown) is None


def test_launch_without_prompt_or_handoff_is_422(launch_app):
    """A project may have several queued handoffs; grabbing an arbitrary one
    would fire the wrong prompt, so both omitted is refused rather than
    guessed."""
    c, _, _, fake = launch_app
    c.post("/api/handoff", json=body("h1"))

    r = c.post("/api/launch", json={"project_path": DEMO})

    assert r.status_code == 422
    assert fake.calls == [], "a refused launch must not reach the launcher"


def test_launch_with_explicit_handoff_fires_that_one(launch_app):
    """An explicit handoff_id fires exactly that handoff, leaving any other
    queued handoffs for the same project untouched."""
    c, _, _, fake = launch_app
    c.post("/api/handoff", json=body("h1", prompt="plan", session_id="s1"))
    c.post("/api/handoff", json=body("h2", prompt="ui", session_id="s2"))

    r = c.post("/api/launch", json={"project_path": DEMO, "handoff_id": "h1"})

    assert r.status_code == 200, r.text
    assert r.json()["outcome"] == "started"
    assert fake.calls[0][1] == "h1"
    # h1 consumed, h2 still queued.
    remaining = c.get("/api/handoffs", params={"project_path": DEMO}).json()
    assert {h["id"] for h in remaining} == {"h2"}


def test_a_refused_launch_is_422_where_a_failed_spawn_is_200(launch_app):
    """A `LaunchError` is raised *before* the `launches` row exists.

    So there is no launch id and no outcome to report, and answering
    `200 {outcome: 'failed'}` would describe a launch the database does not have.
    A failed *spawn* is the other side of that line and stays a 200, above.
    """
    c, store, _, fake = launch_app
    pid = c.post("/api/handoff", json=body("h1")).json()["project_id"]
    fake.result = launcher.LaunchError("claude is not on PATH; cannot launch a session")

    r = c.post("/api/launch", json={"project_path": DEMO, "handoff_id": "h1"})

    assert r.status_code == 422
    assert "not on PATH" in r.json()["detail"]
    # Nothing recorded, and nothing consumed.
    assert store.launches(pid) == []
    assert c.get(f"/api/handoff/{pid}").json()["id"] == "h1"


def test_a_launch_naming_an_unknown_handoff_is_404_not_a_foreign_key_500(launch_app):
    """`launches.handoff_id` has a foreign key, so this must be caught up front."""
    c, _, _, fake = launch_app

    r = c.post("/api/launch", json={"project_path": DEMO, "prompt": "ad hoc",
                                    "handoff_id": "never-existed"})

    assert r.status_code == 404
    assert fake.calls == []


def test_an_unknown_mode_is_422_and_never_reaches_the_launcher(launch_app):
    c, _, _, fake = launch_app
    c.post("/api/handoff", json=body("h1"))

    r = c.post("/api/launch",
               json={"project_path": DEMO, "handoff_id": "h1", "mode": "tmux"})

    assert r.status_code == 422
    assert fake.calls == []
    # And the default is terminal, so the CLI and the card can both omit it.
    c.post("/api/launch", json={"project_path": DEMO, "handoff_id": "h1"})
    assert fake.calls[0][0].mode == "terminal"


def test_fire_resolves_alias_and_passes_the_snapshot_to_launch_fn(client, tmp_path):
    """The scheduler calls `firing.fire` directly, with no route in front of it
    to resolve the alias table first -- so `fire` has to do that resolution
    itself before building the `LaunchSpec` the launcher receives.
    """
    from bridge import firing

    _, store, _ = client
    cfg = load({"db_path": tmp_path / "fire.db", "spool_dir": tmp_path / "spool"})
    store.set_alias("/old/path", "/Users/you/dev/demo")
    calls = []

    def fake_launch(store, cfg, spec, handoff_id=None, **kwargs):
        calls.append(spec)
        return launcher.LaunchResult("L1", "started")

    result = firing.fire(
        store, cfg,
        project_path="/old/path",
        prompt="scheduled prompt",
        mode="terminal",
        model=None,
        effort=None,
        permission_mode="acceptEdits",
        title="scheduled",
        handoff_id=None,
        launch_fn=fake_launch,
    )

    assert result.outcome == "started"
    assert calls[0].project_path == "/Users/you/dev/demo"  # alias resolved
    assert calls[0].mode == "terminal"
    assert calls[0].permission_mode == "acceptEdits"


# --- Phase 3: the launch band on the card ------------------------------------


def test_the_editable_prompt_is_html_escaped_in_the_textarea(launch_app):
    """A textarea escapes differently from a <pre>, so this is its own test.

    An unescaped `</textarea>` closes the field early and everything after it
    becomes live markup in the document — the same injection the <pre> test
    covers, through a hole that test cannot see.
    """
    c, _, _, _ = launch_app
    prompt = "before </textarea><script>alert('xss')</script> after"
    pid = c.post("/api/handoff", json=body("h1", prompt=prompt)).json()["project_id"]

    html = c.get(f"/project/{pid}?tab=current").text

    assert "</textarea><script>" not in html, "the prompt closed its own field"
    assert "&lt;/textarea&gt;&lt;script&gt;" in html
    # Balanced, not a fixed count: the compose box adds a second, always-empty
    # textarea to every workspace, so the number that matters is that every
    # opened field was also closed -- an unescaped `</textarea>` in the prompt
    # would leave one dangling open (or one bare close with nothing to match).
    assert html.count("<textarea") == html.count("</textarea>"), (
        "every opened field must also be closed"
    )


def test_both_launch_selects_are_labelled_and_preselect_the_suggestion(launch_app):
    c, _, _, _ = launch_app
    pid = c.post(
        "/api/handoff",
        json=body("h1", suggested_model="sonnet", suggested_effort="xhigh"),
    ).json()["project_id"]

    html = c.get(f"/project/{pid}?tab=current").text
    lid = "launch-h1"

    assert f'<label class="launch__label" for="{lid}-model">Model</label>' in html
    assert f'<label class="launch__label" for="{lid}-effort">Effort</label>' in html
    assert f'id="{lid}-model"' in html
    assert f'id="{lid}-effort"' in html
    # The value is what reaches `--model`; the label is what a human reads.
    # Emitting the label as the value would send `--model "sonnet — latest
    # (Sonnet 5)"` and fail the launch.
    assert '<option value="sonnet" selected>sonnet — latest (Sonnet 5)</option>' in html
    assert '<option value="xhigh" selected>xhigh</option>' in html
    # Three selects now: model, effort, permissions. The permission select is
    # always preselected on its first option, which is the no-flag one. Scoped
    # to the launch band itself -- Task 5's compose box and schedule forms add
    # their own preselected "terminal" mode options elsewhere on the page,
    # which is not what this assertion is about.
    band = re.search(rf'<p class="launch" data-launch="{lid}".*?</p>', html, re.S)
    assert band, "the launch band itself must be present"
    assert band.group(0).count(" selected>") == 3, "one preselection per select, no more"
    assert '<option value="" selected>Ask as usual</option>' in html


def test_a_suggestion_the_config_does_not_list_is_still_preselected(launch_app):
    """The suggestion comes from a real session's model string, which need not be
    one of the configured short names. Dropping it would silently launch a
    different model than the one being suggested."""
    c, _, _, _ = launch_app
    # Deliberately NOT `body()`'s default: Phase 4 added `claude-opus-5` to the
    # catalog, so the old default silently stopped being off-catalog and this
    # test stopped testing the prepend. Pin a value the catalog does not list.
    off_catalog = "claude-opus-4-2"
    pid = c.post(
        "/api/handoff", json=body("h1", suggested_model=off_catalog)
    ).json()["project_id"]
    assert off_catalog not in [m.value for m in load({}).models]

    html = c.get(f"/project/{pid}?tab=current").text

    assert f'<option value="{off_catalog}" selected>{off_catalog}</option>' in html
    assert 'id="launch-h1-model"' in html


def test_with_no_suggestion_the_first_catalog_entry_is_selected(launch_app):
    """Without an explicit `selected` the browser silently picks option one
    anyway, so the preselection becomes invisible rather than absent — and a
    later reorder of the catalog would change what launches with no warning.
    """
    c, store, _, _ = launch_app
    pid = store.upsert_project("/Users/you/dev/nohandoff", "nohandoff")

    html = c.get(f"/project/{pid}?tab=current").text

    first = load({}).models[0]
    assert (
        f'<option value="{first.value}" selected>{first.label}</option>' in html
    )


def test_two_cards_produce_no_duplicate_element_id(launch_app):
    """Ids are keyed off `project_id`; keying them off the handoff id would emit
    a bare prefix when nothing is queued and collide with any other
    project-id-keyed id on the page. The mega-dashboard's two-cards-on-one-page
    version of this check retired with it -- only one project's workspace ever
    renders per page now -- but the Current tab still renders launch-band,
    compose-box, and handoff ids together on that ONE page, which is where an
    id collision would show up."""
    c, _, _, _ = launch_app
    pid = c.post("/api/handoff", json=body("h1", path=DEMO)).json()["project_id"]

    html = c.get(f"/project/{pid}?tab=current").text

    ids = re.findall(r'\sid="([^"]+)"', html)
    assert len(ids) == len(set(ids)), f"duplicate ids: {sorted(ids)}"
    assert len([i for i in ids if i.startswith("launch-")]) == 3, (
        "three selects on the launch band"
    )


def test_a_card_with_no_queued_handoff_still_renders_a_launch_band(launch_app):
    """Nothing queued is not the same as nothing to launch."""
    c, store, _, _ = launch_app
    pid = store.upsert_project("/Users/you/dev/quiet", "quiet")

    html = c.get(f"/project/{pid}?tab=current").text

    assert f'data-launch="launch-{pid}"' in html
    # With nothing queued, this band is the SINGLE launch surface: it owns the
    # one model/effort/permission picker and its primary button posts the
    # compose textarea (`data-launch-prompt` -> the ad hoc prompt). The compose
    # box therefore renders no launch picker or Run-now of its own here -- that
    # second picker was the duplicate selector the workspace used to show. (The
    # compose box only carries its own picker when it is the collapsed
    # "Start a different session" surface, i.e. when a handoff IS queued.)
    assert f'id="launch-{pid}-model"' in html
    assert f'data-launch-prompt="compose-{pid}"' in html
    assert f'data-compose-launch="compose-{pid}"' not in html
    assert f'id="compose-{pid}-model"' not in html
    assert f'data-launch-status="launch-{pid}"' in html
    # ...and no queued-handoff artifacts. The compose box's own textarea is
    # unrelated and expected to be present on every card, handoff or not.
    assert "Next step queued" not in html
    assert "data-prompt-handoff" not in html
    assert "data-copy-target" not in html
    assert "data-launch-handoff" not in html


def test_every_new_control_is_labelled_and_none_leaves_the_tab_order(launch_app):
    """Keyboard operability asserted structurally rather than by hand."""
    c, _, _, _ = launch_app
    pid = c.post("/api/handoff", json=body("h1")).json()["project_id"]

    html = c.get(f"/project/{pid}?tab=current").text

    # `<main id="main" tabindex="-1">` is the one deliberate exception: it is
    # the skip link's landmark target, not a control, and WCAG's own
    # technique for a programmatically-focusable landmark (SCR29) is to give
    # it tabindex="-1" rather than pull it into the tab order. The continuation
    # panel's `data-handoff-focus-fallback` (tabindex="-1") is the same
    # technique for the same reason: it is the landmark launch.js's dismiss
    # handlers move focus to before hiding the clicked button, never a tab
    # stop. Every OTHER tabindex="-1" would still be a control silently pulled
    # out of the flow, so the count is exactly two and both are named.
    assert html.count('tabindex="-1"') == 2
    assert '<main id="main" tabindex="-1">' in html
    assert html.count("data-handoff-focus-fallback") == 1
    labelled = set(re.findall(r'<label[^>]*\sfor="([^"]+)"', html))
    fields = re.findall(r"<(?:select|textarea)\b[^>]*>", html)
    # Three launch-band selects and the handoff's own prompt field, plus
    # Task 5's compose box (its prompt field, its own three launch selects --
    # fix round 2 gave it its own model/effort/permission controls -- and its
    # own mode select) and the handoff's "Schedule…" reveal (one more mode
    # select), plus the park/block kind select inside the keyed section.
    assert len(fields) == 11, "six launch selects, two mode selects, two prompts, one kind select"
    for tag in fields:
        ident = re.search(r'\sid="([^"]+)"', tag)
        assert (ident and ident.group(1) in labelled) or "aria-label=" in tag, tag
    # The workspace's primary launch button carries its own visible text
    # ("Continue in Terminal"/"Start session") plus an explicit aria-label
    # naming the project, unlike the dashboard's icon-only ▶ this superseded.
    assert re.search(
        r'<button[^>]*data-launch-button[^>]*aria-label="Continue a session for [^"]+"',
        html,
    )
    # The launch status is a live region with a key of its own, so it and the
    # copy status cannot overwrite each other.
    assert 'data-launch-status="launch-' in html
    assert "data-copy-status=" in html


def test_the_project_page_lists_launch_history_with_its_linked_session(launch_app):
    """Task 7 added the table; the route never passed `launches`, so it was inert."""
    c, store, _, _ = launch_app
    pid = store.upsert_project(DEMO, "demo")
    store.upsert_session(
        SessionRecord(session_id=SESSION_ID, transcript_path="/t/launched.jsonl",
                      title="Launched work", ended_at="2026-07-30T10:00:00.000Z"),
        pid,
    )
    store.create_launch(
        Launch(id="l-linked", project_id=pid, mode="terminal", model="opus",
               effort="xhigh", prompt="go", session_id=SESSION_ID,
               launched_at=2000, outcome="started")
    )
    store.create_launch(
        Launch(id="l-orphan", project_id=pid, mode="background", model="sonnet",
               effort="low", prompt="go too", launched_at=1000, outcome="started")
    )

    html = c.get(f"/project/{pid}?tab=launches").text

    assert "<caption>Launches</caption>" in html
    assert "terminal" in html
    assert "background" in html
    assert "opus/xhigh" in html
    assert "sonnet/low" in html
    assert "started" in html
    assert "Launched work" in html, "the linked session is shown as its own title"
    # A launch whose session never appeared is not an error; it stays visible.
    assert "no session yet" in html


# --- Phase 4 Task 2: permission modes ----------------------------------------


def test_a_launch_with_no_permission_mode_reaches_the_spec_as_none(launch_app):
    """The default must survive the whole way to the LaunchSpec, not be
    reconstituted into a benign-looking mode somewhere in the middle."""
    c, _, _, launch_fn = launch_app
    c.post("/api/handoff", json=body("h1"))
    c.post("/api/launch", json={"project_path": DEMO, "handoff_id": "h1"})
    spec, _ = launch_fn.calls[-1]
    assert spec.permission_mode is None


def test_the_requested_permission_mode_reaches_the_spec_verbatim(launch_app):
    c, _, _, launch_fn = launch_app
    c.post("/api/handoff", json=body("h1"))
    c.post("/api/launch",
           json={"project_path": DEMO, "handoff_id": "h1",
                 "permission_mode": "bypassPermissions"})
    spec, _ = launch_fn.calls[-1]
    assert spec.permission_mode == "bypassPermissions"


def test_an_unknown_permission_mode_is_refused_before_anything_is_launched(launch_app):
    """422 at the edge, and -- the part that matters -- no launch recorded.

    The body carries a prompt on purpose. Without one the route 422s for a
    wholly different reason ("supply a prompt or a handoff_id") and never
    reaches the launcher either way, so the status code and the call count
    both hold whether or not `permission_mode` is validated at all -- the
    assertions pass against an edge with no validator on it. The prompt makes
    this the only thing left that can refuse the request, and the detail check
    pins WHICH field did the refusing.
    """
    c, _, _, launch_fn = launch_app
    c.post("/api/handoff", json=body("h1"))
    before = len(launch_fn.calls)
    response = c.post("/api/launch",
                      json={"project_path": DEMO, "prompt": "carry on",
                            "permission_mode": "yolo"})
    assert response.status_code == 422
    assert "permission_mode" in response.text
    assert len(launch_fn.calls) == before, "a refused mode still spawned something"


def test_no_handoff_field_can_arm_a_permission_mode(launch_app):
    """A handoff may suggest a model and an effort. It must never be able to
    suggest a permission mode: an authored brief that could pre-arm a bypass is
    exactly the sticky default the design forbids.
    """
    c, _, _, _ = launch_app
    pid = c.post("/api/handoff", json=body("h1")).json()["project_id"]
    html = c.get(f"/project/{pid}?tab=current").text

    # The rendered select always lands on the no-flag option, whatever the
    # handoff says, and the dangerous option is never the selected one.
    assert '<option value="" selected>Ask as usual</option>' in html
    assert 'value="bypassPermissions" class="launch__option--danger">' in html
    assert '"bypassPermissions" selected' not in html
    # And the field is not among the things a handoff can carry at all.
    from bridge.schemas import HandoffIn

    assert not any("permission" in f for f in HandoffIn.model_fields)


def test_the_permission_select_is_labelled_and_marked_dangerous(launch_app):
    c, _, _, _ = launch_app
    pid = c.post("/api/handoff", json=body("h1")).json()["project_id"]
    html = c.get(f"/project/{pid}?tab=current").text
    assert re.search(r'<label[^>]*for="launch-h1-perm">Permissions</label>', html)
    # Colour is never the only signal: the option says so in words.
    assert "SKIP ALL CHECKS" in html


# --- Phase 4 Task 4: the last good git state renders with its age ------------


def test_a_stale_git_probe_renders_the_last_good_state_and_its_age(tmp_path):
    """Rendered rather than asserted on the dataclass, because the filter
    choice is the bug: `ago` takes an ISO-8601 string and `cached_at` is an
    epoch int, so the wrong one either raises or renders nonsense.

    The Project workspace never live-probes git at all (`build_workspace`
    passes `build_cards` an always-`unavailable` `probe_fn` and reads
    `store.get_git_cache` directly instead, per
    `test_workspace_never_live_probes_git`) -- so this seeds the cache the
    same way `test_the_project_page_shows_the_cached_git_log` does, rather
    than monkeypatching a probe the route no longer calls."""
    from bridge.models import GitState

    cfg = load({"db_path": tmp_path / "g.db", "spool_dir": tmp_path / "spool"})
    store = Store(cfg.db_path)
    pid = store.upsert_project("/Users/you/dev/cached", "cached")
    store.upsert_session(
        SessionRecord(session_id="s-cached", transcript_path="/t/s-cached",
                      title="Work", ended_at="2026-07-30T10:00:00.000Z"),
        pid,
    )
    store.put_git_cache(
        pid, GitState(status="ok", branch="cached-branch"), probed_at=1_780_000_000,
    )

    c = TestClient(create_app(store, cfg, launch_fn=fake_launch_fn))
    text = c.get(f"/project/{pid}").text

    assert "cached-branch" in text, "the last good branch was not shown"
    assert "Connected" in text
    assert "Indexed" in text
    assert "ago" in text
    store.close()


# --- Phase 4 Task 7: diagnostics ---------------------------------------------


def test_diagnostics_survives_never_having_indexed(client):
    """A fresh install has no runs; the route must answer, not 500."""
    c, _, _ = client
    r = c.get("/api/diagnostics")
    assert r.status_code == 200
    assert r.json()["last_index"] is None
    assert r.json()["parse_errors"] == 0


def test_an_index_run_is_recorded_so_diagnostics_has_something_to_read(client):
    c, _, _ = client
    c.post("/api/refresh")
    body = c.get("/api/diagnostics").json()
    assert body["last_index"] is not None
    assert body["last_index"]["duration_ms"] >= 0


def test_diagnostics_reports_parse_errors_from_the_last_run(client):
    c, store, _ = client
    store.record_index_run({"parse_errors": 3, "files_seen": 9},
                           ran_at=100, duration_ms=5)
    assert c.get("/api/diagnostics").json()["parse_errors"] == 3


def test_diagnostics_reads_the_LATEST_run_not_the_first(client):
    c, store, _ = client
    store.record_index_run({"parse_errors": 7}, ran_at=100, duration_ms=1)
    store.record_index_run({"parse_errors": 0}, ran_at=200, duration_ms=1)
    assert c.get("/api/diagnostics").json()["parse_errors"] == 0


def test_diagnostics_counts_undrained_spool_files(tmp_path):
    cfg = load({"db_path": tmp_path / "d.db", "spool_dir": tmp_path / "spool"})
    store = Store(cfg.db_path)
    c = TestClient(create_app(store, cfg, launch_fn=fake_launch_fn))
    # The live outbox IS `spool_dir`; `drained/` and `bad/` sit under it.
    cfg.spool_dir.mkdir(parents=True, exist_ok=True)
    (cfg.spool_dir / "x.json").write_text("{}")
    assert c.get("/api/diagnostics").json()["spool_depth"] == 1
    store.close()


def test_drained_spool_files_are_not_counted_as_depth(tmp_path):
    """`spool/drained/` is history, not backlog. Counting it makes the depth
    grow forever and permanently claim a backlog that was drained."""
    cfg = load({"db_path": tmp_path / "d2.db", "spool_dir": tmp_path / "spool"})
    store = Store(cfg.db_path)
    c = TestClient(create_app(store, cfg, launch_fn=fake_launch_fn))
    (cfg.spool_dir / "drained").mkdir(parents=True, exist_ok=True)
    (cfg.spool_dir / "drained" / "x.json").write_text("{}")
    assert c.get("/api/diagnostics").json()["spool_depth"] == 0
    store.close()


def test_diagnostics_records_which_sensor_answered_and_what_version(client):
    """When the schema next drifts this is the difference between a diagnosis
    and a bisect."""
    body = client[0].get("/api/diagnostics").json()
    assert body["live_source"] in ("registry", "subprocess", "none")
    assert "claude_version" in body


def test_diagnostics_reports_the_bridge_version(client):
    """The runtime version belongs in the payload so a bug report can name the
    build rather than a guess at it."""
    from bridge import __version__

    assert client[0].get("/api/diagnostics").json()["version"] == __version__


def test_diagnostics_counts_only_still_queued_handoffs(client):
    c, store, pid = client
    store.create_handoff(Handoff(id="dq1", project_path=DEMO,
                                 next_prompt="p", created_at=1), pid)
    assert c.get("/api/diagnostics").json()["queued_handoffs"] == 1
    store.set_handoff_status("dq1", "consumed")
    assert c.get("/api/diagnostics").json()["queued_handoffs"] == 0


def test_the_header_links_to_diagnostics_only_when_something_is_wrong(client):
    """A permanent link would train the eye to ignore it.

    Both branches assert the `hidden` state explicitly: checking only that
    `data-diagnostics-alert` appears in the markup cannot tell an
    always-hidden (or always-shown) header apart from one that actually
    tracks health, since the hook renders unconditionally either way.
    """
    c, store, _ = client
    store.record_index_run({"parse_errors": 0}, ran_at=1, duration_ms=1)
    healthy_body = c.get("/").text
    assert "data-diagnostics-alert" in healthy_body
    assert re.search(r'data-diagnostics-alert\s+hidden', healthy_body)

    store.record_index_run({"parse_errors": 2}, ran_at=2, duration_ms=1)
    degraded_body = c.get("/").text
    assert "data-diagnostics-alert" in degraded_body
    assert not re.search(r'data-diagnostics-alert\s+hidden', degraded_body), (
        "the alert must actually show once something is wrong, not just exist"
    )
    assert re.search(r'data-diagnostics-alert[^>]*>\s*⚠', degraded_body)


def test_the_diagnostics_page_says_healthy_when_nothing_is_wrong(client):
    """The negative half of the pair; see the positive half below.

    `/` computes its own header alert in `dashboard.full_update` -- a second
    copy of the same three conditions -- so nothing on the Overview reaches
    `diagnostics.needs_attention` at all. This page is the only surface that
    does, which is why both halves of the pair are asserted here rather than
    on the header.

    A `needs_attention` hardwired to True makes every page shout, and a page
    that always shouts carries no signal: a clean index has to say so in
    words, not merely fail to say the opposite.
    """
    c, store, _ = client
    store.record_index_run({"parse_errors": 0}, ran_at=1, duration_ms=1)
    text = c.get("/diagnostics").text
    assert "Bridge is healthy" in text
    assert "Bridge needs attention" not in text


def test_the_diagnostics_page_says_needs_attention_when_something_is_wrong(client):
    """The positive half. A `needs_attention` hardwired to False leaves the
    page reporting a healthy Bridge while the index is dropping lines."""
    c, store, _ = client
    store.record_index_run({"parse_errors": 2}, ran_at=2, duration_ms=1)
    text = c.get("/diagnostics").text
    assert "⚠ Bridge needs attention" in text
    assert "Bridge is healthy" not in text


def test_the_diagnostics_page_renders_and_says_so_in_words(client):
    c, store, _ = client
    store.record_index_run({"parse_errors": 2, "files_seen": 4},
                           ran_at=2, duration_ms=7)
    text = c.get("/diagnostics").text
    assert "Diagnostics" in text
    assert "Parse errors" in text
    # Status is never colour alone.
    assert "needs attention" in text


def test_a_diagnostics_write_failure_cannot_fail_an_index(client, monkeypatch):
    """Indexing is the one thing that must always work.

    The status code alone proves nothing: `RefreshCoordinator.run_once`
    swallows any exception out of `reindex` so a refresh can never kill
    `serve`, so `/api/refresh` answers 200 whether the scan completed or blew
    up. What separates the two is the payload the panel actually renders --
    a completed refresh with real stats and an `available` server, versus a
    freshness strip that goes `unavailable` with an error under it while the
    scan it is describing in fact succeeded.
    """
    c, store, _ = client

    def boom(*a, **k):
        raise RuntimeError("diagnostics exploded")

    monkeypatch.setattr(store, "record_index_run", boom)
    response = c.post("/api/refresh")
    assert response.status_code == 200
    payload = response.json()
    assert payload["refresh"]["completed"] is True
    assert payload["refresh"]["error"] is None
    assert payload["refresh"]["stats"] is not None, "the index reports no stats"
    assert payload["freshness"]["server"] == "available"


def test_diagnostics_reports_terminal_agents_as_not_running(tmp_path, monkeypatch):
    """A background agent that is `done` occupies nothing. Counting it would
    inflate "running sessions" forever after the work finished."""
    from bridge import agents
    from bridge.models import AgentsState, LiveSession

    def fake_probe(*a, **k):
        return AgentsState(status="ok", source="registry", sessions=[
            LiveSession(session_id="aaaaaaaa-0000-0000-0000-000000000001",
                        cwd="/p", kind="background", status="done"),
            LiveSession(session_id="aaaaaaaa-0000-0000-0000-000000000002",
                        cwd="/p", kind="background", status="working"),
        ])

    monkeypatch.setattr(agents, "probe", fake_probe)
    cfg = load({"db_path": tmp_path / "t.db", "spool_dir": tmp_path / "spool"})
    store = Store(cfg.db_path)
    c = TestClient(create_app(store, cfg, launch_fn=fake_launch_fn))
    assert c.get("/api/diagnostics").json()["running_sessions"] == 1
    store.close()


# --- Task 4.3: Diagnostics recomposition -------------------------------------


def test_diagnostics_healthy_state_keeps_three_fact_sections(client):
    """A healthy page keeps the facts, but does not manufacture a redundant
    empty alert section above them."""
    c, _, _ = client
    html = c.get("/diagnostics").text
    assert len(re.findall(r"<h1\b", html)) == 1
    for heading in ("Runtime", "Indexing", "Storage"):
        assert f">{heading}<" in html
    assert ">Needs attention<" not in html


def test_diagnostics_healthy_state_says_so_and_keeps_facts_quiet(client):
    """Nothing is wrong in the default fixture (no index run, no spool
    backlog, live sensor answering) -- the page must say so in words and must
    not render any risk-styled attention cards."""
    c, _, _ = client
    html = c.get("/diagnostics").text
    assert "Bridge is healthy" in html
    assert "card--risk" not in html
    assert "Nothing needs attention" not in html


def test_diagnostics_parse_errors_surface_under_needs_attention_with_cause_and_action(client):
    c, store, _ = client
    store.record_index_run({"parse_errors": 3, "files_seen": 9},
                           ran_at=100, duration_ms=5)
    html = c.get("/diagnostics").text
    assert "Bridge needs attention" in html
    assert "needs attention" in html  # status is never colour alone
    attention_at = html.index(">Needs attention<")
    cause_at = html.index("3 line(s) in session files failed to parse")
    action_at = html.index("Re-run indexing")
    assert attention_at < cause_at < action_at
    assert 'card--risk' in html


def test_diagnostics_spool_backlog_surfaces_under_needs_attention(tmp_path):
    cfg = load({"db_path": tmp_path / "d3.db", "spool_dir": tmp_path / "spool"})
    store = Store(cfg.db_path)
    c = TestClient(create_app(store, cfg, launch_fn=fake_launch_fn))
    # After app creation: `create_app` drains any spool files present at boot,
    # so a file written first would already be gone by request time.
    cfg.spool_dir.mkdir(parents=True, exist_ok=True)
    (cfg.spool_dir / "x.json").write_text("{}")
    html = c.get("/diagnostics").text
    assert "1 handoff file(s) are queued in the spool" in html
    assert "the spool is drained when `bridge serve` starts" in html
    store.close()


def test_diagnostics_unavailable_liveness_surfaces_under_needs_attention(tmp_path, monkeypatch):
    from bridge import agents
    from bridge.models import AgentsState

    def fake_probe(*a, **k):
        return AgentsState(status="unavailable", source="registry", sessions=[])

    monkeypatch.setattr(agents, "probe", fake_probe)
    cfg = load({"db_path": tmp_path / "d4.db", "spool_dir": tmp_path / "spool"})
    store = Store(cfg.db_path)
    c = TestClient(create_app(store, cfg, launch_fn=fake_launch_fn))
    html = c.get("/diagnostics").text
    assert "registry sensor could not determine" in html
    assert "Check that Claude Code" in html
    store.close()


def test_diagnostics_banner_and_needs_attention_section_share_one_source_of_truth(client):
    """`_needs_attention` (drives both the dashboard's `data-diagnostics-alert`
    and this page's top banner) must never disagree with the "Needs
    attention" section about whether something is wrong -- they are two
    views of the same list, not two copies of the same three conditions."""
    c, store, _ = client

    healthy_dashboard = c.get("/").text
    healthy_diag = c.get("/diagnostics").text
    assert re.search(r'data-diagnostics-alert\s+hidden', healthy_dashboard)
    assert "Bridge is healthy" in healthy_diag
    assert "Bridge needs attention" not in healthy_diag
    assert "Nothing needs attention." not in healthy_diag

    store.record_index_run({"parse_errors": 1}, ran_at=1, duration_ms=1)
    degraded_dashboard = c.get("/").text
    degraded_diag = c.get("/diagnostics").text
    assert "data-diagnostics-alert" in degraded_dashboard
    assert not re.search(r'data-diagnostics-alert\s+hidden', degraded_dashboard)
    assert "Bridge needs attention" in degraded_diag
    assert "Nothing needs attention." not in degraded_diag
    assert "Parse errors during indexing" in degraded_diag


def test_diagnostics_attention_items_render_in_a_fixed_order_when_all_fire_together(
    tmp_path, monkeypatch
):
    """Parse errors, spool backlog, and an unavailable liveness sensor can all
    be true at once; the section must list them in the same fixed order
    every time (parse errors -> spool -> liveness), not whatever order a
    future edit happens to append conditions in."""
    from bridge import agents
    from bridge.models import AgentsState

    def fake_probe(*a, **k):
        return AgentsState(status="unavailable", source="registry", sessions=[])

    monkeypatch.setattr(agents, "probe", fake_probe)
    cfg = load({"db_path": tmp_path / "d5.db", "spool_dir": tmp_path / "spool"})
    store = Store(cfg.db_path)
    store.record_index_run({"parse_errors": 2}, ran_at=1, duration_ms=1)
    c = TestClient(create_app(store, cfg, launch_fn=fake_launch_fn))
    cfg.spool_dir.mkdir(parents=True, exist_ok=True)
    (cfg.spool_dir / "x.json").write_text("{}")

    html = c.get("/diagnostics").text
    parse_at = html.index("Parse errors during indexing")
    spool_at = html.index("Handoffs stuck in the spool")
    live_at = html.index("Liveness sensor unavailable")
    assert parse_at < spool_at < live_at
    store.close()


# --- Phase 4 Task 8: SSE -----------------------------------------------------


def _frames(text: str) -> list[tuple[str, dict]]:
    out = []
    for block in text.split("\n\n"):
        if not block.strip() or block.startswith(":"):
            continue
        name, data = None, None
        for line in block.splitlines():
            if line.startswith("event: "):
                name = line[len("event: "):]
            elif line.startswith("data: "):
                data = json.loads(line[len("data: "):])
        if name:
            out.append((name, data))
    return out


def _wait_for_sse_connections(app, expected: int, timeout: float = 20.0) -> None:
    """Block until `expected` SSE connections are registered on the server.

    The condition is the counter the cap itself reads, so a test that waits on
    it is waiting for the exact state under test rather than for a duration.
    """
    import time as _time

    deadline = _time.monotonic() + timeout
    while _time.monotonic() < deadline:
        if app.state.sse_connections["n"] >= expected:
            return
        _time.sleep(0.01)
    raise AssertionError(
        f"only {app.state.sse_connections['n']} of {expected} SSE connections "
        "ever registered -- the endpoint could not even start them"
    )


def test_events_opens_with_a_full_snapshot_in_sse_frame_format(client):
    c, _, _ = client
    with c.stream("GET", "/events?max_ticks=1&interval=0") as response:
        assert response.headers["content-type"].startswith("text/event-stream")
        assert response.headers["x-accel-buffering"] == "no"
        body = "".join(response.iter_text())

    assert body.startswith("event: snapshot\n")
    # The trailing BLANK line terminates the frame. With a single "\n" the
    # browser buffers forever and no event ever fires, with no error anywhere.
    assert body.endswith("\n\n")
    name, payload = _frames(body)[0]
    assert name == "snapshot"
    assert payload["schema"] == 1
    assert payload["kind"] == "snapshot"
    assert "topbar" in payload
    assert "cards" in payload


def test_sse_emits_full_update_after_periodic_generation(tmp_path):
    cfg = load({"db_path": tmp_path / "generation.db", "spool_dir": tmp_path / "spool"})
    store = Store(cfg.db_path)
    store.upsert_project("/p/generation", "generation")

    class GenerationSequence:
        def __init__(self):
            self.calls = 0

        def status_snapshot(self):
            self.calls += 1
            generation = 1 if self.calls >= 3 else 0
            return RefreshStatus(generation=generation, index_at=100 + generation)

    c = TestClient(create_app(store, cfg, launch_fn=fake_launch_fn, refresh_coordinator=GenerationSequence()))
    with c.stream("GET", "/events?max_ticks=2&interval=0") as response:
        frames = _frames("".join(response.iter_text()))

    assert [name for name, _ in frames] == ["snapshot", "update"]
    assert frames[1][1]["kind"] == "snapshot"
    assert frames[1][1]["generation"] == 1
    store.close()


def test_every_reconnect_begins_with_a_snapshot_so_no_replay_is_needed(client):
    """This is why there is no Last-Event-ID handling to write."""
    c, _, _ = client
    for _ in range(2):
        with c.stream("GET", "/events?max_ticks=1&interval=0") as r:
            assert _frames("".join(r.iter_text()))[0][0] == "snapshot"


def test_an_unchanged_tick_emits_nothing_after_the_snapshot(client):
    c, _, _ = client
    with c.stream("GET", "/events?max_ticks=4&interval=0") as r:
        frames = _frames("".join(r.iter_text()))
    assert [n for n, _ in frames] == ["snapshot"], "a quiet server still emitted"


def test_sse_emits_on_a_queued_count_change_with_no_generation_bump(tmp_path, monkeypatch):
    """Codex review finding #8: creating a queued handoff bumps the notifier
    but never `generation` (that only advances on a reindex), so the stream's
    `live_patch` branch is the only path that could ever notice it -- and
    without `topbar.queued` in `live_signature`, that branch saw no
    difference at all. Creating a handoff for real between ticks would work
    too, but there is no hook to run it exactly between tick 1 and tick 2 of
    a single streamed response; stubbing the exact rows `_envelope`'s count reads
    isolates the signature comparison itself from that plumbing problem.
    (`topbar.queued` counts the PROJECTS holding queued handoffs now, so what
    is stubbed is the per-project handoff list the cards are built from, not a
    store-wide handoff tally.)"""
    cfg = load({"db_path": tmp_path / "queued.db", "spool_dir": tmp_path / "spool"})
    store = Store(cfg.db_path)
    store.upsert_project("/p/queued", "queued")
    builds = {"n": 0}

    def queued_handoffs(_project_id):
        builds["n"] += 1
        return [] if builds["n"] == 1 else [
            # `overtaken` too: the real `queued_handoffs` selects it, and a
            # stub that omits it makes `cards._handoffs` raise rather than
            # exercise the signature comparison this test is about.
            {"id": "h1", "next_prompt": "go", "status": "queued",
             "overtaken": 0},
        ]

    monkeypatch.setattr(store, "queued_handoffs", queued_handoffs)

    c = TestClient(create_app(store, cfg, launch_fn=fake_launch_fn))
    with c.stream("GET", "/events?max_ticks=2&interval=0") as r:
        frames = _frames("".join(r.iter_text()))
    store.close()

    assert [n for n, _ in frames] == ["snapshot", "update"], (
        "a queued-count change with no generation bump never reached the wire"
    )
    assert frames[1][1]["topbar"]["queued"] == 1


def test_a_capped_stream_ends_with_a_named_refresh_rather_than_running_forever(client):
    """`max_ticks` is a BACKSTOP, not the thing under test.

    Without it, a build that has lost the time cap streams forever at
    interval=0 and this test hangs instead of failing -- which is exactly what
    it did under mutation, taking the falsifier down with it. With the backstop
    the cap is still what produces the `refresh`, and its absence fails fast.
    """
    c, _, _ = client
    with c.stream("GET", "/events?interval=0&max_seconds=0&max_ticks=5") as r:
        frames = _frames("".join(r.iter_text()))
    assert [n for n, _ in frames] == ["snapshot", "refresh"]


def test_a_delta_carries_a_tombstone_when_a_session_ends(tmp_path, monkeypatch):
    """The planned payload could say "busy" but had no way to say "gone", so a
    card kept its live band until the page was reloaded."""
    from bridge import agents
    from bridge.models import AgentsState, LiveSession

    cfg = load({"db_path": tmp_path / "sse.db", "spool_dir": tmp_path / "spool"})
    store = Store(cfg.db_path)
    store.upsert_project("/p/gone", "gone")
    states = [
        AgentsState(status="ok", sessions=[LiveSession(
            session_id="aaaaaaaa-0000-0000-0000-000000000001", cwd="/p/gone",
            kind="interactive", status="busy", started_at=5)]),
        AgentsState(status="ok", sessions=[]),
    ]
    monkeypatch.setattr(agents, "probe", lambda *a, **k: states.pop(0) if states
                        else AgentsState(status="ok", sessions=[]))
    c = TestClient(create_app(store, cfg, launch_fn=fake_launch_fn))
    with c.stream("GET", "/events?max_ticks=2&interval=0") as r:
        frames = _frames("".join(r.iter_text()))
    store.close()

    assert [n for n, _ in frames] == ["snapshot", "update"]
    assert frames[0][1]["cards"]["1"]["live"]["status"] == "busy"
    assert frames[1][1]["cards"]["1"]["live"]["available"] is False


def test_a_single_sample_busy_to_idle_flap_never_reaches_the_wire(
    tmp_path, monkeypatch
):
    """The hysteresis has to sit in `_live_snapshot`, not only in `build_cards`.

    `LivenessDebouncer` exists so a session that goes quiet for one sample does
    not flicker the card. It was applied on the render path alone, so the SSE
    path re-emitted every flap the render was busy suppressing: the card held
    "running" while a delta told the client "idle", and the two disagreed on the
    same page. `interval=0` puts all three ticks inside the 1.5 s hold.
    """
    from bridge import agents, api
    from bridge.models import AgentsState, LiveSession

    cfg = load({"db_path": tmp_path / "flap.db", "spool_dir": tmp_path / "spool"})
    store = Store(cfg.db_path)
    store.upsert_project("/p/flap", "flap")

    def session(status):
        return AgentsState(status="ok", sessions=[LiveSession(
            session_id="aaaaaaaa-0000-0000-0000-000000000001", cwd="/p/flap",
            kind="interactive", status=status, started_at=5)])

    states = [session("busy"), session("idle"), session("idle")]
    monkeypatch.setattr(agents, "probe",
                        lambda *a, **k: states.pop(0) if states else session("idle"))
    # All three ticks pinned inside the hold, the mirror of the sibling test
    # below, which pins the clock to put the third tick OUTSIDE it. `interval=0`
    # alone is not enough: `now_epoch()` is whole seconds, so three real ticks
    # on a loaded machine can span two second-boundaries, expire the hold, and
    # emit the very delta this asserts never appears. Being fast enough is not
    # the property under test.
    clock = iter([1000, 1000, 1000])
    monkeypatch.setattr(api, "now_epoch", lambda: next(clock, 1000))

    c = TestClient(create_app(store, cfg, launch_fn=fake_launch_fn))
    with c.stream("GET", "/events?max_ticks=3&interval=0") as r:
        frames = _frames("".join(r.iter_text()))
    store.close()

    assert frames[0][1]["cards"]["1"]["live"]["status"] == "busy"
    assert [n for n, _ in frames] == ["snapshot"], (
        "the idle samples are inside the hold, so nothing changed to report"
    )


def test_the_hold_releases_so_idle_is_delayed_and_not_suppressed(
    tmp_path, monkeypatch
):
    """The other half of the hysteresis, and the worse failure of the two.

    Debouncing the wire payload buys a permanent lie if the hold never expires:
    a finished session would sit at "running" until the page was reloaded, which
    is the state the tombstone work existed to eliminate. The clock is what
    separates a 1.5 s delay from a stuck card, so it is asserted directly.
    """
    from bridge import agents, api
    from bridge.models import AgentsState, LiveSession

    cfg = load({"db_path": tmp_path / "hold.db", "spool_dir": tmp_path / "spool"})
    store = Store(cfg.db_path)
    store.upsert_project("/p/hold", "hold")

    def session(status):
        return AgentsState(status="ok", sessions=[LiveSession(
            session_id="aaaaaaaa-0000-0000-0000-000000000003", cwd="/p/hold",
            kind="interactive", status=status, started_at=5)])

    states = [session("busy"), session("idle"), session("idle")]
    monkeypatch.setattr(agents, "probe",
                        lambda *a, **k: states.pop(0) if states else session("idle"))
    # Two samples inside the 1.5 s hold, the third well outside it.
    clock = iter([1000, 1000, 1010])
    monkeypatch.setattr(api, "now_epoch", lambda: next(clock, 1010))

    c = TestClient(create_app(store, cfg, launch_fn=fake_launch_fn))
    with c.stream("GET", "/events?max_ticks=3&interval=0") as r:
        frames = _frames("".join(r.iter_text()))
    store.close()

    assert [n for n, _ in frames] == ["snapshot", "update"], (
        "one delta, on the tick after the hold expired -- not two, and not none"
    )
    assert frames[0][1]["cards"]["1"]["live"]["status"] == "busy"
    assert frames[1][1]["cards"]["1"]["live"]["status"] == "idle"



def test_the_wire_payload_keys_unattributed_sessions_by_their_own_cwd(
    tmp_path, monkeypatch
):
    """Supersedes an earlier decision to exclude them, whose two reasons no
    longer hold.

    It excluded them because "a session in no registered project has no card to
    patch" and keying by cwd would make the client hunt for a band that does not
    exist, "or, worse, find an unrelated one". The dashboard now renders those
    bands itself, so the first is false; and an unattributed cwd cannot equal
    any card's `data-live-parent`, because `by_project` only puts a session in the
    bucket after it has failed both an exact and a prefix match against every
    registered path — so the second cannot happen either.

    What the exclusion did cost was real: the topbar counts these sessions as
    running, so the count and the cards disagreed with nothing to explain it.
    """
    from bridge import agents
    from bridge.models import AgentsState, LiveSession

    cfg = load({"db_path": tmp_path / "un.db", "spool_dir": tmp_path / "spool"})
    store = Store(cfg.db_path)
    store.upsert_project("/p/real", "real")
    monkeypatch.setattr(agents, "probe", lambda *a, **k: AgentsState(
        status="ok", sessions=[
            LiveSession(session_id="aaaaaaaa-0000-0000-0000-000000000001",
                        cwd="/p/real", kind="interactive", status="busy"),
            LiveSession(session_id="aaaaaaaa-0000-0000-0000-000000000002",
                        cwd="/somewhere/unregistered", kind="interactive",
                        status="busy"),
        ]))
    c = TestClient(create_app(store, cfg, launch_fn=fake_launch_fn))
    with c.stream("GET", "/events?max_ticks=1&interval=0") as r:
        payload = _frames("".join(r.iter_text()))[0][1]
    store.close()

    assert payload["cards"]["1"]["live"]["status"] == "busy"
    assert payload["unattributed"] == [{
        "path": "/somewhere/unregistered", "status": "busy", "started_at": 0,
    }]


def test_the_stream_never_holds_the_store_lock_while_it_sleeps(client, monkeypatch):
    """The deterministic guard for the worst regression in this phase.

    The timing test below is a smoke check only, and it cannot see this:
    TestClient consumes a streaming body by PULLING, so between frames the
    generator is parked on its yield and has not reached the sleep at all. A
    concurrent request therefore never overlaps the sleep, and the assertion
    passes even when the lock is held across it.

    So the property is asserted where it lives instead. `Store._lock` is an
    RLock, which the owning thread can re-acquire freely -- the check has to
    come from a different thread or it proves nothing.
    """
    import threading
    import types

    c, store, _ = client
    free_during_sleep = []

    async def probing_sleep(_seconds):
        got = []

        def try_acquire():
            acquired = store._lock.acquire(blocking=False)
            got.append(acquired)
            if acquired:
                store._lock.release()  # RLock: released by its owning thread

        thread = threading.Thread(target=try_acquire)
        thread.start()
        thread.join()
        free_during_sleep.append(bool(got and got[0]))

    # The rebuild floor is an `await asyncio.sleep` now. Swap the module object
    # api.py holds rather than `asyncio.sleep` itself, so the probe cannot leak
    # into anything else running on the same loop.
    monkeypatch.setattr("bridge.api.asyncio", types.SimpleNamespace(sleep=probing_sleep))
    with c.stream("GET", "/events?max_ticks=3&interval=0") as r:
        "".join(r.iter_text())

    assert free_during_sleep, "the stream never slept, so nothing was proved"
    assert all(free_during_sleep), (
        "the store lock was held across the stream's sleep: every other route "
        "would block while a tab is open"
    )


def test_an_open_stream_does_not_block_other_requests(client):
    """The store is ONE connection behind ONE lock. A stream that holds it
    across its sleep freezes the entire panel."""
    import time as _time

    c, _, _ = client
    with c.stream("GET", "/events?max_ticks=3&interval=0.4") as response:
        chunks = response.iter_text()
        # Pull the first frame. Without this the generator is still parked on
        # its opening yield and has not reached the sleep at all, so the
        # assertion below passes even when the sleep holds the lock -- which is
        # exactly how this test let that mutation survive.
        next(chunks)
        start = _time.monotonic()
        assert c.get("/api/projects").status_code == 200
        elapsed = _time.monotonic() - start
    assert elapsed < 0.3, f"a request waited {elapsed:.2f}s behind the stream"


def test_the_stream_never_writes(client):
    """`/events` reads. It must not index, launch, or write."""
    c, store, _ = client
    before = store.latest_index_run()
    with c.stream("GET", "/events?max_ticks=2&interval=0") as r:
        "".join(r.iter_text())
    after = store.latest_index_run()
    assert (before is None) == (after is None)


def test_events_emits_promptly_on_a_bump_without_waiting_the_fallback(
    tmp_path, monkeypatch
):
    """The SSE loop must WAKE on a `notifier.bump()`, not merely poll fast
    enough to look that way. `interval` here is a 5 s fallback -- if the loop
    were still sleeping through it instead of waiting on the notifier, this
    stream would take on the order of 5 s. It has to finish in a small
    fraction of that instead.
    """
    import threading
    import time as _time

    from bridge import agents
    from bridge.models import AgentsState, LiveSession
    from bridge.notify import ChangeNotifier

    cfg = load({"db_path": tmp_path / "push.db", "spool_dir": tmp_path / "spool"})
    store = Store(cfg.db_path)
    store.upsert_project("/p/push", "push")

    # First probe is empty; every probe after the bump reports a live session,
    # so the second tick's live_signature differs and an "update" frame is
    # forced to emit -- proving the wake actually reached a rebuilt tick.
    busy = AgentsState(status="ok", sessions=[LiveSession(
        session_id="aaaaaaaa-0000-0000-0000-000000000009", cwd="/p/push",
        kind="interactive", status="busy", started_at=5)])
    remaining = [AgentsState(status="ok", sessions=[])]
    monkeypatch.setattr(
        agents, "probe", lambda *a, **k: remaining.pop(0) if remaining else busy
    )

    notifier = ChangeNotifier()
    c = TestClient(create_app(store, cfg, launch_fn=fake_launch_fn, notifier=notifier))

    def bump_soon():
        _time.sleep(0.05)
        notifier.bump()

    thread = threading.Thread(target=bump_soon)
    thread.start()
    started = _time.monotonic()
    with c.stream("GET", "/events?max_ticks=2&interval=5&floor=0") as r:
        frames = _frames("".join(r.iter_text()))
    elapsed = _time.monotonic() - started
    thread.join()
    store.close()

    assert [name for name, _ in frames] == ["snapshot", "update"]
    assert elapsed < 1.0, (
        f"push took {elapsed:.2f}s -- looks like it waited the 5s fallback"
    )


def test_events_still_emits_on_the_fallback_timeout_with_no_bump(client):
    """With no bump, the loop must still wake on the fallback timeout rather
    than hang forever waiting on the notifier."""
    import time as _time

    c, _, _ = client
    started = _time.monotonic()
    with c.stream(
        "GET", "/events?interval=0.05&floor=0&max_seconds=0.15&max_ticks=50"
    ) as r:
        frames = _frames("".join(r.iter_text()))
    elapsed = _time.monotonic() - started

    assert [name for name, _ in frames][-1] == "refresh"
    assert elapsed < 2.0, "the stream hung waiting on the notifier fallback"


def test_the_sse_connection_counter_returns_to_zero_after_streams_close(client):
    """`_sse_connections` is decremented in a `finally`, so a closed stream
    must always free its slot -- including one that never drains to its own
    completion. Left leaking, the cap (32 connections) would eventually 503
    every new tab with nothing visibly still open to explain it.
    """
    c, _, _ = client

    # More sequential opens than the cap. Each one fully drains its bounded
    # stream and closes before the next opens; if the counter leaked instead
    # of returning to 0, one of these 40 would 503.
    for i in range(40):
        with c.stream("GET", "/events?max_ticks=1&interval=0") as r:
            assert r.status_code == 200, f"open #{i} was rejected -- counter leaked"
            "".join(r.iter_text())

    # A mid-stream disconnect must free its slot too: pull one frame and walk
    # away without draining the rest, the way a closed browser tab would.
    with c.stream("GET", "/events?interval=0&floor=0&max_seconds=2") as r:
        assert r.status_code == 200
        next(r.iter_text())

    # The slot from the abandoned stream above must still be free.
    with c.stream("GET", "/events?max_ticks=1&interval=0") as r:
        assert r.status_code == 200, "the aborted stream's slot was never freed"
        "".join(r.iter_text())


def test_past_the_connection_cap_returns_503_without_leaking_a_slot(client):
    """Past `MAX_SSE_CONNECTIONS` the endpoint must reject with 503 -- and the
    rejected request must NOT increment the counter, or a storm of refused
    connections would itself exhaust the cap for everyone else.
    """
    import threading

    from bridge.api import MAX_SSE_CONNECTIONS

    c, _, _ = client

    # Hold the cap open concurrently. `TestClient` buffers a streaming response
    # to completion before it returns anything to the caller, so the client
    # side offers no "my slot is taken" signal to wait on -- which is why the
    # previous version of this test slept 0.5s and hoped. Wait on the SERVER's
    # own counter instead: the barrier is the exact condition under test, so
    # this is deterministic rather than timed.
    #
    # Each holder parks on the notifier (30s is a runaway guard, not a
    # cadence); `max_ticks=2` means one bump ends it, and the releaser below
    # keeps bumping until every holder is gone.
    def hold():
        c.get("/events?interval=30&floor=0&max_ticks=2")

    threads = [threading.Thread(target=hold) for _ in range(MAX_SSE_CONNECTIONS)]
    for t in threads:
        t.start()

    done = threading.Event()

    def release():
        while not done.wait(0.05):
            c.app.state.notifier.bump()

    releaser = threading.Thread(target=release, daemon=True)
    try:
        _wait_for_sse_connections(c.app, MAX_SSE_CONNECTIONS)

        over_cap = c.get("/events?max_ticks=1&interval=0")
        assert over_cap.status_code == 503
        assert over_cap.json() == {"detail": "too many live connections"}
    finally:
        releaser.start()
    for t in threads:
        t.join(timeout=20)
        assert not t.is_alive(), "a held-open stream never finished"
    done.set()

    # The rejected request must not have taken a slot: once the holders
    # have closed, a fresh request succeeds again.
    with c.stream("GET", "/events?max_ticks=1&interval=0") as r:
        assert r.status_code == 200, "the 503 leaked a slot from the counter"
        "".join(r.iter_text())


def test_open_sse_streams_do_not_pin_the_shared_threadpool(client):
    """An idle SSE connection must cost an awaited future, not a worker thread.

    Every other route in this app is a sync `def`, which Starlette dispatches
    through anyio's ONE shared threadpool. A sync `/events` generator parked in
    the notifier wait holds a token of that pool for the life of the browser
    tab, so a handful of open tabs starves ordinary page loads outright.

    The pool is shrunk to 2 tokens and 8 streams are opened, every one of them
    parked on the notifier with a 30s fallback. Under the sync generator two
    parked streams own the entire pool for those 30s and everything else --
    the other six streams, and any ordinary request -- queues behind them, so
    the failure mode is "never returns" and every wait below is a deadline
    rather than a timing margin.
    """
    import threading

    import anyio.to_thread

    c, _, _ = client
    tokens, streams = 2, 8

    async def shrink():
        anyio.to_thread.current_default_thread_limiter().total_tokens = tokens

    # The connection counter is incremented before the first build, so it says
    # nothing about whether a stream got far enough to PARK. Count snapshots
    # instead: `full_update` runs exactly once per stream, on its way into the
    # wait. Only when all eight have run is the pool in its steady state.
    builder = c.app.state.dashboard_builder
    real_full_update = builder.full_update
    built = threading.Semaphore(0)

    def counting_full_update():
        try:
            return real_full_update()
        finally:
            built.release()

    # A `with`-entered client keeps ONE portal, so every request in this test
    # shares a single event loop and therefore a single threadpool -- exactly
    # the production shape. The bare fixture client spins a fresh portal per
    # request, which would give each connection its own private pool and make
    # the whole test vacuous.
    builder.full_update = counting_full_update
    with TestClient(c.app) as live:
        live.portal.call(shrink)

        def hold():
            live.get("/events?interval=30&floor=0&max_ticks=2")

        holders = [threading.Thread(target=hold) for _ in range(streams)]
        for t in holders:
            t.start()

        done = threading.Event()

        def release():
            while not done.wait(0.05):
                live.app.state.notifier.bump()

        releaser = threading.Thread(target=release, daemon=True)
        try:
            for i in range(streams):
                assert built.acquire(timeout=15), (
                    f"only {i} of {streams} streams ever built a snapshot -- "
                    "already-parked streams are holding the whole threadpool"
                )

            ordinary = {}

            def plain_request():
                ordinary["status"] = live.get("/api/projects").status_code

            asker = threading.Thread(target=plain_request)
            asker.start()
            asker.join(timeout=15)
            assert not asker.is_alive(), (
                "an ordinary GET never returned while SSE streams were open: "
                "the streams are holding the shared threadpool"
            )
            assert ordinary["status"] == 200
        finally:
            releaser.start()
        for t in holders:
            t.join(timeout=20)
            assert not t.is_alive(), "a held-open stream never finished"
        done.set()
    builder.full_update = real_full_update


def test_live_js_never_touches_the_prompt_textarea():
    """The handoff prompt is the only state Bridge cannot rebuild."""
    source = (Path(__file__).resolve().parent.parent / "src" / "bridge"
              / "static" / "live.js").read_text()
    assert "data-prompt-handoff" not in source
    assert ".value" not in source
    assert ".innerHTML" not in source        # no subtree replacement
    assert "location.reload" not in source
    # No replay handling: `lastEventId` is the EventSource property a
    # replay design would have to read, and every reconnect already opens
    # with a full snapshot. Asserted on the API name, not on the prose --
    # the header is named in a comment explaining why it is absent.
    assert "lastEventId" not in source


def test_live_js_handles_snapshot_update_and_refresh_events():
    source = (Path(__file__).resolve().parent.parent / "src" / "bridge"
              / "static" / "live.js").read_text()
    for name in ("snapshot", "update", "refresh"):
        assert f'"{name}"' in source


# --- PATCH /api/projects/{id}: hide, archive, restore -------------------------


def test_hiding_a_project_removes_it_from_the_dashboard(client):
    c, store, pid = client
    assert "demo" in c.get("/").text

    r = c.patch(f"/api/projects/{pid}", json={"status": "hidden"})
    assert r.status_code == 200
    assert r.json()["status"] == "hidden"

    body = c.get("/").text
    assert "demo" not in body, "the hidden project still renders on the overview"
    assert [p["name"] for p in c.get("/api/projects").json()] == []


def test_a_hidden_project_is_still_listed_so_it_can_be_restored(client):
    """Hiding must not be a one-way door.

    The hidden-projects list moved to `/projects` with the mega-dashboard's
    retirement; `store.projects()` whitelists `active`, so without this list
    nothing in the panel could name a hidden project again.
    """
    c, _, pid = client
    c.patch(f"/api/projects/{pid}", json={"status": "hidden"})

    body = c.get("/projects").text
    assert f'data-hidden-project="{pid}"' in body
    assert f'data-project-restore="{pid}"' in body
    # The word, so a project archived by config.toml is distinguishable from one
    # hidden here -- which is the only thing that explains why it vanished.
    assert re.search(
        rf'data-hidden-project="{pid}".*?<span class="card__note">hidden</span>',
        body, re.S,
    )


def test_restoring_a_project_brings_its_card_back(client):
    c, _, pid = client
    c.patch(f"/api/projects/{pid}", json={"status": "hidden"})

    r = c.patch(f"/api/projects/{pid}", json={"status": "active"})
    assert r.status_code == 200
    assert r.json()["status"] == "active"

    assert "demo" in c.get("/").text
    assert f'data-hidden-project="{pid}"' not in c.get("/projects").text


def test_an_archived_project_is_listed_as_archived_not_as_hidden(client):
    c, _, pid = client
    c.patch(f"/api/projects/{pid}", json={"status": "archived"})
    assert re.search(
        rf'data-hidden-project="{pid}".*?<span class="card__note">archived</span>',
        c.get("/projects").text, re.S,
    )


def test_patching_an_unknown_project_is_404_not_a_silent_success(client):
    """`set_project_status` is a bare UPDATE with no rowcount check.

    Without the existence check this is a 200 that changed nothing, which at the
    far end of a `fetch()` is indistinguishable from a hide that worked.
    """
    c, _, _ = client
    r = c.patch("/api/projects/99999", json={"status": "hidden"})
    assert r.status_code == 404
    assert r.json()["detail"] == "unknown project"


def test_an_unknown_status_is_refused(client):
    """The vocabulary is a Literal, so a typo cannot invent a status that
    `Store.projects` would then filter out forever."""
    c, _, pid = client
    assert c.patch(f"/api/projects/{pid}", json={"status": "hiden"}).status_code == 422


def test_a_project_patch_with_neither_field_is_422_not_a_silent_no_op(client):
    c, _, pid = client
    assert c.patch(f"/api/projects/{pid}", json={}).status_code == 422


def test_every_card_offers_a_hide_control(client):
    """The card row action moved to `/projects` with the mega-dashboard's
    retirement; `test_get_projects_returns_200_with_search_filters_and_rows`
    (test_projects_route.py) already covers the row hooks generally -- this
    keeps the narrower `data-project-status` report-target assertion."""
    c, _, pid = client
    body = c.get("/projects").text
    assert f'data-project-hide="{pid}"' in body
    # The row the client removes on success, and the region it reports into if
    # the PATCH fails.
    assert f'data-project-card="{pid}"' in body
    assert f'data-project-status="{pid}"' in body


def test_the_hidden_list_is_rendered_even_when_empty(client):
    """The hidden-projects list moved to `/projects` with the mega-dashboard's
    retirement. It must include only projects `store` actually marked
    hidden/archived -- never an active one that is still showing its own
    row on the same page."""
    c, _, pid = client
    body = c.get("/projects").text
    assert "data-hidden-projects" in body
    assert "data-hidden-list" in body
    assert f'data-hidden-project="{pid}"' not in body, (
        "an active project must never appear in the hidden list"
    )


def test_projects_js_never_reloads_over_a_half_typed_prompt():
    """`launch.js` saves on `focusout`, so clicking Hide puts a PATCH in flight
    that a reload would race, losing the one thing Bridge cannot rebuild."""
    source = (Path(__file__).resolve().parent.parent / "src" / "bridge"
              / "static" / "projects.js").read_text()
    assert "location.reload" not in source
    assert ".innerHTML" not in source


# --- The topbar's global state ------------------------------------------------


def _iso_now() -> str:
    """Inside the 5h window, so the session counts toward the burn rate.

    The fixture's own session is dated two days back on purpose, which is what
    makes the totals below attributable to exactly the row each test adds.
    """
    from datetime import datetime, timezone

    return (datetime.fromtimestamp(now_epoch(), tz=timezone.utc)
            .strftime("%Y-%m-%dT%H:%M:%S.000Z"))


def test_the_topbar_reports_a_burn_rate_over_the_measured_window(client):
    """Tokens per hour across the 5h window, divided by the window's own length.

    A rate, not a share: the plan publishes no total, so there is no
    denominator a percentage could use.
    """
    c, store, pid = client
    store.upsert_session(
        SessionRecord(session_id="burn", transcript_path="/t/burn.jsonl",
                      project_path=DEMO, ended_at=_iso_now(),
                      tokens_in=30_000, tokens_out=20_000),
        pid,
    )
    body = c.get("/").text
    assert re.search(r"<dt>burn</dt><dd[^>]*>10k/h</dd>", body), (
        "50k over the 5h window is 10k/h"
    )
    assert "% of" not in body            # still no fabricated denominator
    assert "<meter" not in body          # and no gauge implying one


def test_the_topbar_counts_running_projects_and_captions_the_sessions(
    client, monkeypatch
):
    """`running` is a count of PROJECTS, and the sessions behind it are the
    caption -- not the headline.

    Three sessions live in ONE project here. The old topbar read that as
    "Running 2" (non-terminal sessions) while the Projects page read the same
    state as "Running 1", which is the mixed-unit bug: two surfaces answering
    two different questions under one word. Both counts must still be non-zero
    and different from each other, so a topbar hardcoded to either number
    fails.
    """
    from bridge import agents
    from bridge.models import AgentsState, LiveSession

    c, store, pid = client
    store.upsert_project("/p/busy", "busy-project")
    # A SECOND queued project, so `queued` (2) and `running` (1) cannot be
    # confused for each other: swapping the two expressions has to fail here.
    other = store.upsert_project("/p/queued-too", "queued-too")
    store.create_handoff(Handoff(
        id="h-other", project_path="/p/queued-too", next_prompt="go",
        status="queued",
    ), other)

    def live(*_a, **_kw):
        return AgentsState(status="ok", sessions=[
            LiveSession(session_id="a", cwd="/p/busy", kind="interactive",
                        status="busy"),
            LiveSession(session_id="b", cwd="/p/busy", kind="interactive",
                        status="idle"),
            # Terminal, so it is running for nobody and must not be counted.
            LiveSession(session_id="c", cwd="/p/busy", kind="background",
                        status="done"),
        ])

    monkeypatch.setattr(agents, "probe", live)

    store.create_handoff(Handoff(
        id="h-top", project_path=DEMO, next_prompt="go", status="queued",
    ), pid)
    body = c.get("/").text
    assert re.search(r"<dt>queued</dt><dd[^>]*>2</dd>", body)
    assert re.search(r"<dt>running</dt><dd[^>]*>1</dd>", body)
    assert '<span class="command-cell__sub card__note" data-dashboard-sub="running">2 sessions</span>' in body


def test_the_topbar_says_never_rather_than_leaving_the_index_time_blank(client):
    """An empty cell reads as a rendering fault; a fresh install genuinely has
    not indexed yet."""
    c, _, _ = client
    assert re.search(r"<dt>indexed</dt><dd[^>]*>never</dd>", c.get("/").text)


def test_the_topbar_reports_the_last_index_time_once_there_is_one(client):
    c, store, _ = client
    store.record_index_run({"files_seen": 1}, ran_at=now_epoch(), duration_ms=1)
    assert re.search(r"<dt>indexed</dt><dd[^>]*>0m</dd>", c.get("/").text)


# --- Live sessions with no project row ----------------------------------------


def _live_elsewhere(monkeypatch, *cwds):
    """A probe reporting busy sessions in directories with no project row."""
    from bridge import agents
    from bridge.models import AgentsState, LiveSession

    monkeypatch.setattr(agents, "probe", lambda *a, **k: AgentsState(
        status="ok",
        sessions=[LiveSession(session_id=f"u{i}", cwd=c, kind="interactive",
                              status="busy", started_at=1_785_000_000 + i)
                  for i, c in enumerate(cwds)],
    ))


def test_a_session_outside_any_project_is_not_dropped_from_the_stream(
    client, monkeypatch
):
    """`agents.py:300` says these must not be lost, and both consumers lost
    them: the stream skipped the bucket and `build_cards` only ever looks up
    exact project paths."""
    c, _, _ = client
    _live_elsewhere(monkeypatch, "/Users/you/scratch")

    frames = c.get("/events?max_ticks=1&interval=0").text
    assert "/Users/you/scratch" in frames, (
        "the session vanished from the live stream entirely"
    )


def test_the_unattributed_block_holds_the_same_status_the_cards_do(
    tmp_path, monkeypatch
):
    """One debouncer, shared across every consumer of `agents.probe()`.

    The unattributed-session HTML block ("Running outside any project") this
    test originally exercised retired from `/` with the mega-dashboard's
    per-project cards and has no replacement page (Task 2.3 explicitly drops
    unattributed rendering from Overview). What must still hold is the
    hysteresis itself: the topbar's running count -- fed by the SAME
    debouncer instance `dashboard_builder` shares across every request --
    must not flap on a single busy-to-idle sample inside the hold.
    """
    from bridge import agents
    from bridge.models import AgentsState, LiveSession

    cfg = load({"db_path": tmp_path / "un2.db", "spool_dir": tmp_path / "spool"})
    store = Store(cfg.db_path)

    def state(status):
        return AgentsState(status="ok", sessions=[LiveSession(
            session_id="aaaaaaaa-0000-0000-0000-000000000002",
            cwd="/somewhere/unregistered", kind="interactive", status=status)])

    states = [state("busy"), state("idle")]
    monkeypatch.setattr(agents, "probe",
                        lambda *a, **k: states.pop(0) if states else state("idle"))
    c = TestClient(create_app(store, cfg, launch_fn=fake_launch_fn))
    first = c.get("/").text
    second = c.get("/").text
    store.close()

    # A session in an unregistered directory is no longer a share of any
    # project count -- it has its own line -- so that line is where the
    # hysteresis is now observable.
    note = "1 session running in a directory Bridge has no project for."
    assert note in first
    assert note in second, (
        "the sensor said idle once, inside the hold, so running must still count it"
    )


def test_two_sessions_in_the_same_directory_report_the_newest(client, monkeypatch):
    """The mega-dashboard's own HTML rendering of this dedup retired with its
    per-card surface; `bridge.dashboard._unattributed` still feeds the SSE
    snapshot's `unattributed` list, which must still report exactly one entry
    for the directory, not one per session sharing it."""
    c, _, _ = client
    _live_elsewhere(monkeypatch, "/Users/you/scratch", "/Users/you/scratch")

    with c.stream("GET", "/events?max_ticks=1&interval=0") as r:
        payload = _frames("".join(r.iter_text()))[0][1]

    matches = [u for u in payload["unattributed"] if u["path"] == "/Users/you/scratch"]
    assert len(matches) == 1


def test_a_session_outside_any_project_is_shown_with_its_directory(
    client, monkeypatch
):
    """The unattributed-session HTML detail panel retired from `/` with the
    mega-dashboard's per-card surface (Task 2.3); the SSE snapshot's
    `unattributed` list -- and the topbar's running count, which already
    included these sessions -- must still name the directory."""
    c, _, _ = client
    _live_elsewhere(monkeypatch, "/Users/you/scratch")

    with c.stream("GET", "/events?max_ticks=1&interval=0") as r:
        payload = _frames("".join(r.iter_text()))[0][1]

    assert any(u["path"] == "/Users/you/scratch" for u in payload["unattributed"])
    # And it must NOT inflate a project count: Overview said "Running 5" off
    # the session list while Projects said 1, because sessions in directories
    # that are not registered projects were counted as running projects.
    html = c.get("/").text
    assert re.search(r"<dt>running</dt><dd[^>]*>0</dd>", html)
    assert "1 session running in a directory Bridge has no project for." in html


def test_a_session_inside_a_project_stays_on_its_card(client, monkeypatch):
    """The bucket must not swallow attributed sessions. The per-card live
    band moved to the Project workspace's Current tab with the mega-dashboard's
    retirement."""
    c, _, pid = client
    _live_elsewhere(monkeypatch, DEMO)

    body = c.get(f"/project/{pid}?tab=current").text
    assert "Running outside any project" not in body
    assert f'data-live-parent="{DEMO}"' in body


# --- Pin ----------------------------------------------------------------------


def test_a_pinned_project_sorts_above_a_queued_handoff(tmp_path):
    """Pin promotes within Recent projects now, but never outranks the
    Overview attention ladder: a project already surfacing because of a
    queued handoff (or a running session, or a stale git state) still needs
    to be read first, whatever else the user has pinned. This supersedes the
    mega-dashboard's decision (pin outranks everything) with the redesign's
    own -- attention items are inferred urgency, and a mere pin does not
    manufacture any -- while still proving the pin itself takes effect."""
    cfg = load({"db_path": tmp_path / "pin.db", "spool_dir": tmp_path / "spool"})
    store = Store(cfg.db_path)
    quiet = store.upsert_project("/p/quiet", "quiet")
    store.upsert_project("/p/other", "other")
    busy = store.upsert_project("/p/busy", "busy")
    store.create_handoff(Handoff(
        id="h-pin", project_path="/p/busy", next_prompt="go", status="queued",
    ), busy)

    c = TestClient(create_app(store, cfg, launch_fn=fake_launch_fn))
    body = c.get("/").text
    assert body.index(">busy<") < body.index(">quiet<"), "the handoff should lead"
    # Unpinned, `other`/`quiet` fall back to alphabetical order in Recent.
    assert body.index(">other<") < body.index(">quiet<")

    assert c.patch(f"/api/projects/{quiet}", json={"pinned": True}).status_code == 200
    body = c.get("/").text
    assert body.index(">busy<") < body.index(">quiet<"), (
        "pinning must not let a quiet project outrank a project that still "
        "needs attention"
    )
    assert body.index(">quiet<") < body.index(">other<"), (
        "the pinned project did not outrank its unpinned neighbour in Recent"
    )
    store.close()


def test_pinning_and_hiding_are_independent(client):
    """A caller changing one must not have to restate the other."""
    c, store, pid = client
    c.patch(f"/api/projects/{pid}", json={"pinned": True})
    r = c.patch(f"/api/projects/{pid}", json={"status": "hidden"})
    assert r.json()["pinned"] == 1, "hiding cleared the pin"
    r = c.patch(f"/api/projects/{pid}", json={"pinned": False})
    assert r.json()["status"] == "hidden", "unpinning restored it to the dashboard"


def test_the_card_reports_its_pin_state_to_assistive_technology(client):
    c, _, pid = client
    body = c.get("/projects").text
    assert f'data-project-pin="{pid}"' in body
    assert re.search(rf'data-project-pin="{pid}"[^>]*aria-pressed="false"', body)
    c.patch(f"/api/projects/{pid}", json={"pinned": True})
    assert re.search(
        rf'data-project-pin="{pid}"[^>]*aria-pressed="true"', c.get("/projects").text
    )


def test_the_dashboard_probes_liveness_exactly_once(client, monkeypatch):
    """Three probes would observe three different instants and put three
    disagreeing pictures of what is running on one page."""
    from bridge import agents
    from bridge.models import AgentsState

    calls = []
    monkeypatch.setattr(agents, "probe", lambda *a, **k: (
        calls.append(1), AgentsState(status="ok", sessions=[])
    )[1])

    c, _, _ = client
    assert c.get("/").status_code == 200
    assert len(calls) == 1, f"probed {len(calls)} times"


def test_a_failing_sensor_renders_the_dashboard_instead_of_500ing(client, monkeypatch):
    """build_cards guards its own probe, so hoisting the call out had to carry
    the guard with it."""
    from bridge import agents

    def boom(*a, **k):
        raise OSError("sensor down")

    monkeypatch.setattr(agents, "probe", boom)
    c, _, _ = client
    r = c.get("/")
    assert r.status_code == 200
    assert "demo" in r.text


# --- Phase 6: /api/schedule ---------------------------------------------------


def test_schedule_create_list_and_cancel(client):
    c, store, _ = client
    r = c.post("/api/schedule", json={"project_path": "/Users/you/dev/demo",
        "prompt": "do it", "scheduled_for": 1000, "mode": "background"})
    assert r.status_code == 201
    jid = r.json()["id"]
    assert any(j["id"] == jid for j in c.get("/api/schedule").json())
    assert c.delete(f"/api/schedule/{jid}").status_code == 200
    assert store.get_scheduled_run(jid)["status"] == "cancelled"


def test_schedule_edit_is_pending_only(client):
    c, store, _ = client
    jid = c.post("/api/schedule", json={"project_path": "/Users/you/dev/demo",
        "prompt": "x", "scheduled_for": 1000, "mode": "background"}).json()["id"]
    assert c.patch(f"/api/schedule/{jid}", json={"prompt": "y"}).status_code == 200
    store.claim_one_due(now=2000)                      # now 'launching'
    assert c.patch(f"/api/schedule/{jid}", json={"prompt": "z"}).status_code == 409


def test_run_now_claims_and_fires_via_fire(launch_app):
    # launch_app injects a launch_fn double (no real spawn); see existing launch tests
    c, store, _, launch_fn = launch_app
    jid = c.post("/api/schedule", json={"project_path": DEMO, "prompt": "go",
        "scheduled_for": 9_000_000_000, "mode": "background"}).json()["id"]
    r = c.post(f"/api/schedule/{jid}/run-now")
    assert r.status_code == 200
    assert store.get_scheduled_run(jid)["status"] in ("fired", "failed")
    assert c.post(f"/api/schedule/{jid}/run-now").status_code == 409   # not pending anymore


def test_run_now_records_indeterminate_on_an_unexpected_exception(launch_app):
    """A non-`LaunchError` exception out of `fire()` -- a bug, or a
    `sqlite3.IntegrityError` from a handoff deleted between schedule and fire
    -- must not 500 `run-now` or leave the row stuck `launching`.
    `indeterminate` is terminal: the claim already happened, so the row
    really might have spawned, but it must never be auto-retried."""
    c, store, _, fake = launch_app
    jid = c.post("/api/schedule", json={"project_path": DEMO, "prompt": "go",
        "scheduled_for": 9_000_000_000, "mode": "background"}).json()["id"]
    fake.result = RuntimeError("boom")

    r = c.post(f"/api/schedule/{jid}/run-now")

    assert r.status_code == 200
    row = store.get_scheduled_run(jid)
    assert row["status"] == "indeterminate"
    assert "boom" in row["error"]


def test_schedule_rejects_bad_mode_and_prompt(client):
    c, _, _ = client
    assert c.post("/api/schedule", json={"project_path": DEMO, "prompt": "x",
        "scheduled_for": 1000, "mode": "nope"}).status_code == 422
    assert c.post("/api/schedule", json={"project_path": DEMO, "prompt": "a\x00b",
        "scheduled_for": 1000, "mode": "background"}).status_code == 422


def test_schedule_rejects_exec_mode_even_though_launch_accepts_it(client):
    """The narrowing that keeps `SCHEDULABLE_MODES` a real distinction. `exec`
    returns argv for a caller to run in its own terminal; at the scheduled
    moment there is no such caller, so accepting it here would consume a handoff
    and record a `started` launch for a session running nowhere."""
    c, _, _ = client
    assert c.post("/api/schedule", json={"project_path": DEMO, "prompt": "x",
        "scheduled_for": 1000, "mode": "exec"}).status_code == 422


def test_schedule_create_rejects_an_unknown_source_handoff(client):
    """Mirrors `post_launch`'s check for `handoff_id`: a made-up id must 404
    at creation, before a row exists, rather than only failing at fire time."""
    c, store, _ = client
    r = c.post("/api/schedule", json={"project_path": DEMO, "prompt": "go",
        "scheduled_for": 1000, "mode": "background",
        "source_handoff_id": "no-such-handoff"})
    assert r.status_code == 404
    assert store.scheduled_runs() == []


def test_schedule_create_rejects_a_handoff_from_a_different_project(client):
    """Codex review finding #3: an id that EXISTS but belongs to a different
    project must not be scheduled under this one -- it would fire a foreign
    prompt under this project's path once the schedule actually ran. Whether
    it is still queued at fire time is a separate, later check (the atomic
    claim inside `launcher.launch()`); this one is only ownership."""
    c, store, _ = client
    other_path = str(Path(DEMO).parent / "a-different-project")
    c.post("/api/handoff", json=body("h1", path=other_path))

    r = c.post("/api/schedule", json={"project_path": DEMO, "prompt": "go",
        "scheduled_for": 1000, "mode": "background",
        "source_handoff_id": "h1"})

    assert r.status_code == 404
    assert store.scheduled_runs() == []
    # The handoff itself is untouched -- still queued, under its own project.
    assert store.get_handoff("h1")["status"] == "queued"


def test_schedule_from_a_handoff_inherits_its_suggested_model_and_effort(client):
    """The panel's schedule form carries only when + mode, so a schedule
    authored from a queued handoff used to lose that handoff's suggested
    model/effort and fire at the CLI defaults instead. Mirrors
    `bridge resume` (`args.model or h["suggested_model"]`): the suggestion
    is the default, the row carries it, and an explicit body value wins.
    Permission is never copied -- a handoff has none to copy."""
    c, store, _ = client
    c.post("/api/handoff", json=body(
        "h1", suggested_model="claude-opus-5", suggested_effort="high",
    ))

    r = c.post("/api/schedule", json={
        "project_path": DEMO, "prompt": "go", "scheduled_for": 1000,
        "mode": "background", "source_handoff_id": "h1",
    })
    assert r.status_code == 201
    assert r.json()["model"] == "claude-opus-5"
    assert r.json()["effort"] == "high"
    assert r.json()["permission_mode"] is None
    stored = store.get_scheduled_run(r.json()["id"])
    assert stored["model"] == "claude-opus-5"
    assert stored["effort"] == "high"

    explicit = c.post("/api/schedule", json={
        "project_path": DEMO, "prompt": "go", "scheduled_for": 1000,
        "mode": "background", "source_handoff_id": "h1",
        "model": "sonnet", "effort": "low",
    })
    assert explicit.status_code == 201
    assert explicit.json()["model"] == "sonnet"
    assert explicit.json()["effort"] == "low"


def test_schedule_without_a_source_handoff_keeps_null_model_and_effort(client):
    """No source handoff means nothing was suggested: the row keeps its
    NULLs rather than gaining a fabricated default."""
    c, store, _ = client
    r = c.post("/api/schedule", json={
        "project_path": DEMO, "prompt": "go", "scheduled_for": 1000,
        "mode": "background",
    })
    assert r.status_code == 201
    assert r.json()["model"] is None
    assert r.json()["effort"] is None
    stored = store.get_scheduled_run(r.json()["id"])
    assert stored["model"] is None and stored["effort"] is None


def test_schedule_create_rejects_an_out_of_range_scheduled_for(client):
    c, store, _ = client
    r = c.post("/api/schedule", json={"project_path": DEMO, "prompt": "go",
        "scheduled_for": 10**20, "mode": "background"})
    assert r.status_code == 422
    assert store.scheduled_runs() == []


def test_patch_schedule_rejects_a_blank_prompt(client):
    """schedule.js refuses a blank prompt client-side; the server must not
    accept through the API what the panel refuses -- a whitespace-only PATCH
    would otherwise overwrite a good prompt with nothing a 3am run could
    act on, leaving the row untouched here."""
    c, store, _ = client
    jid = c.post("/api/schedule", json={"project_path": DEMO, "prompt": "x",
        "scheduled_for": 1000, "mode": "background"}).json()["id"]

    for blank in ("", "   ", " \t\n"):
        r = c.patch(f"/api/schedule/{jid}", json={"prompt": blank})
        assert r.status_code == 422, blank
        assert store.get_scheduled_run(jid)["prompt"] == "x"


def test_schedule_create_rejects_a_blank_prompt(client):
    """Same refusal at the create edge (`ScheduleIn` shares the validator):
    a blank-prompt schedule must never come into existence."""
    c, store, _ = client
    for blank in ("", "   "):
        r = c.post("/api/schedule", json={"project_path": DEMO, "prompt": blank,
            "scheduled_for": 1000, "mode": "background"})
        assert r.status_code == 422, blank
    assert store.scheduled_runs() == []


def test_patch_schedule_rejects_an_explicit_null_on_a_required_field(client):
    """`{"prompt": null}` is INCLUDED by `model_dump(exclude_unset=True)`
    because the key was present, unlike an omitted field. Writing that `None`
    into a NOT NULL column would 500; it must 422 instead, leaving the row
    untouched."""
    c, store, _ = client
    jid = c.post("/api/schedule", json={"project_path": DEMO, "prompt": "x",
        "scheduled_for": 1000, "mode": "background"}).json()["id"]

    r = c.patch(f"/api/schedule/{jid}", json={"prompt": None})

    assert r.status_code == 422
    assert store.get_scheduled_run(jid)["prompt"] == "x"


def test_patch_schedule_still_allows_an_omitted_field(client):
    c, store, _ = client
    jid = c.post("/api/schedule", json={"project_path": DEMO, "prompt": "x",
        "scheduled_for": 1000, "mode": "background"}).json()["id"]

    r = c.patch(f"/api/schedule/{jid}", json={"model": "opus"})

    assert r.status_code == 200
    assert r.json()["prompt"] == "x"
    assert r.json()["model"] == "opus"


def test_the_schedule_page_renders_despite_a_row_with_an_extreme_scheduled_for(client):
    """`ScheduleIn` refuses this at creation, but a row seeded before that
    check existed -- or straight through the store -- must still degrade
    gracefully rather than 500 the page. The scheduled-runs detail this row
    exercises moved to `/schedule` with the mega-dashboard's retirement."""
    c, store, _ = client
    # SQLite's INTEGER column tops out around 9.2e18, so this must be an
    # epoch that fits the column yet still overflows `datetime.fromtimestamp`
    # (year 33658) -- the case a row seeded before `ScheduleIn`'s bound
    # existed could actually carry.
    store.create_scheduled_run(ScheduledRun(
        id="sched-extreme", project_path=DEMO, prompt="x",
        mode="background", scheduled_for=999_999_999_999, created_at=1000,
    ))

    r = c.get("/schedule")

    assert r.status_code == 200
    assert 'data-scheduled-job="sched-extreme"' in r.text


def test_a_launching_scheduled_row_does_not_offer_run_now(client):
    """`run-now` claims a `pending` row; a `launching` one is already claimed,
    so the control there only ever produces a 409."""
    c, store, _ = client
    store.create_scheduled_run(ScheduledRun(
        id="sched-launching", project_path=DEMO, prompt="x",
        mode="terminal", scheduled_for=9_000_000_000, created_at=1000,
    ))
    store.claim_specific("sched-launching")

    body = c.get("/schedule").text

    assert 'data-scheduled-job="sched-launching"' in body
    assert 'data-scheduled-run-now="sched-launching"' not in body


def test_run_now_on_unknown_id_is_404(client):
    c, _, _ = client
    assert c.post("/api/schedule/nope/run-now").status_code == 404


def test_patch_and_delete_on_unknown_id_is_404(client):
    c, _, _ = client
    assert c.patch("/api/schedule/nope", json={"prompt": "y"}).status_code == 404
    assert c.delete("/api/schedule/nope").status_code == 404


def test_run_now_fires_through_fire_with_the_row_snapshot(launch_app):
    """The shared `_fire_claimed_job` tail must call `fire()` with the claimed
    row's own prompt/mode/handoff, not values reconstructed elsewhere."""
    c, store, _, fake = launch_app
    jid = c.post("/api/schedule", json={"project_path": DEMO, "prompt": "scheduled prompt",
        "scheduled_for": 9_000_000_000, "mode": "background",
        "permission_mode": "bypassPermissions"}).json()["id"]

    r = c.post(f"/api/schedule/{jid}/run-now")

    assert r.status_code == 200
    spec, handoff_id = fake.calls[-1]
    assert spec.prompt == "scheduled prompt"
    assert spec.mode == "background"
    assert spec.permission_mode == "bypassPermissions"
    assert handoff_id is None
    assert r.json().get("note") is None  # the fake warns about nothing: no note rides along
    row = store.get_scheduled_run(jid)
    assert row["status"] == "fired"
    assert row["launch_id"] == fake.result.launch_id


def test_run_now_records_failure_when_the_launcher_raises(launch_app):
    c, store, _, fake = launch_app
    jid = c.post("/api/schedule", json={"project_path": DEMO, "prompt": "go",
        "scheduled_for": 9_000_000_000, "mode": "background"}).json()["id"]
    fake.result = launcher.LaunchError("no claude on PATH")

    r = c.post(f"/api/schedule/{jid}/run-now")

    assert r.status_code == 200
    row = store.get_scheduled_run(jid)
    assert row["status"] == "failed"
    assert row["error"] == "no claude on PATH"


def test_run_now_records_failure_when_the_launcher_returns_one(launch_app):
    """Distinct from the `LaunchError`-raised path above: here `launch_fn`
    returns normally with `outcome=='failed'` (a spawn that was attempted and
    failed, not one refused before anything ran). Nothing previously drove
    this branch of `_fire_claimed_job`, so an inverted or collapsed
    `result.outcome == "started"` check would still pass the whole suite."""
    c, store, _, fake = launch_app
    jid = c.post("/api/schedule", json={"project_path": DEMO, "prompt": "go",
        "scheduled_for": 9_000_000_000, "mode": "background"}).json()["id"]
    fake.result = launcher.LaunchResult("L9", "failed", error="spawn boom")

    r = c.post(f"/api/schedule/{jid}/run-now")

    assert r.status_code == 200
    row = store.get_scheduled_run(jid)
    assert row["status"] == "failed"
    assert row["launch_id"] == "L9"
    assert row["error"] == "spawn boom"


# --- Task 4: journalling at the API call sites --------------------------------


def test_creating_a_schedule_journals_it(client, tmp_path):
    c, _, _ = client
    r = c.post("/api/schedule", json={
        "project_path": DEMO, "prompt": "p", "mode": "background",
        "scheduled_for": 2_000_000_000,
    })

    assert r.status_code == 201
    assert r.json()["journaled"] is True
    sid = r.json()["id"]
    assert (tmp_path / "spool" / "schedules" / f"{sid}.json").exists()


def test_cancelling_a_schedule_journals_the_status(client, tmp_path):
    c, _, _ = client
    sid = c.post("/api/schedule", json={
        "project_path": DEMO, "prompt": "p", "mode": "background",
        "scheduled_for": 2_000_000_000,
    }).json()["id"]

    c.delete(f"/api/schedule/{sid}")

    records = list((tmp_path / "spool" / "schedules").glob(f"{sid}.*.status.json"))
    assert len(records) == 1
    assert json.loads(records[0].read_text())["status"] == "cancelled"


def test_editing_a_schedule_rejournals_the_new_prompt(client, tmp_path):
    c, _, _ = client
    sid = c.post("/api/schedule", json={
        "project_path": DEMO, "prompt": "original", "mode": "background",
        "scheduled_for": 2_000_000_000,
    }).json()["id"]

    c.patch(f"/api/schedule/{sid}", json={"prompt": "edited"})

    record = tmp_path / "spool" / "schedules" / f"{sid}.json"
    assert json.loads(record.read_text())["prompt"] == "edited"


def test_a_journal_failure_does_not_cost_the_user_the_handoff(handoff_app, monkeypatch):
    """201 with `journaled: false` and the row ingested -- matching
    `POST /api/schedule`.

    The contract is deliberate in both places: a filesystem problem must
    never cost the user the prompt they just authored, so the failure is
    reported rather than raised. What makes it safe is the surfacing, not
    the swallowing: the flag reaches the caller (the CLI prints its loud
    warning; `schedule.js` announces) and the server logs the exception, so
    nobody mistakes the row for a rebuildable one. The row existing without
    its journal record -- and so being unrecoverable after a database loss
    -- is the accepted cost of never losing a live capture.
    """
    from bridge import spool as spool_module

    c, store, cfg = handoff_app

    def boom(*a, **kw):
        raise OSError("disk full")

    monkeypatch.setattr(spool_module, "journal", boom)

    r = c.post("/api/handoff", json=body("unjournalled"))

    assert r.status_code == 201
    assert r.json()["journaled"] is False
    assert r.json()["id"] == "unjournalled"
    # Ingested despite the failed journal -- the prompt is not lost -- but
    # no record reached `drained/`, so a rebuild cannot restore it. Both
    # halves are the contract, not just the first.
    assert store.get_handoff("unjournalled") is not None
    assert not (cfg.spool_dir / "drained" / "unjournalled.json").exists()


def test_a_journal_failure_does_not_cost_the_user_the_schedule(client, monkeypatch):
    """Reported, not raised -- matching `POST /api/handoff`."""
    from bridge import schedspool

    c, _, _ = client

    def boom(*a, **kw):
        raise OSError("disk full")

    monkeypatch.setattr(schedspool, "journal", boom)

    r = c.post("/api/schedule", json={
        "project_path": DEMO, "prompt": "p", "mode": "background",
        "scheduled_for": 2_000_000_000,
    })

    assert r.status_code == 201
    assert r.json()["journaled"] is False


def test_a_scheduled_fire_logs_the_launch_note(launch_app, monkeypatch, caplog):
    """The background scheduler discards the fire result outright, so for
    THAT caller the log line is the only surface a note has, and it belongs
    in `firing`. Interactive callers get the note twice over: logged here,
    and carried in the `run-now` response body, where the panel announces
    it -- a fired row alone reads as cleanly durable however the launch
    actually went, consumption journal failure included. The note is
    response-only: it is never stored on the row."""
    import logging

    c, store, _, fake = launch_app
    jid = c.post("/api/schedule", json={"project_path": DEMO, "prompt": "go",
        "scheduled_for": 9_000_000_000, "mode": "background"}).json()["id"]
    fake.result = launcher.LaunchResult(
        "L9", "started",
        note="status journal failed: OSError('disk full'); the consumed "
             "status was NOT journalled")

    with caplog.at_level(logging.WARNING, logger="bridge.firing"):
        r = c.post(f"/api/schedule/{jid}/run-now")

    assert r.status_code == 200
    assert store.get_scheduled_run(jid)["status"] == "fired"
    assert "started with a note" in caplog.text
    assert "NOT journalled" in caplog.text
    assert r.json()["note"] == ("status journal failed: OSError('disk full'); "
                                "the consumed status was NOT journalled")
    assert "note" not in store.get_scheduled_run(jid).keys()


def test_running_a_schedule_now_journals_the_claim_before_firing(
    launch_app, tmp_path, monkeypatch
):
    """Use the `launch_app` fixture, not `client` -- this one actually fires.

    The claim and terminal writes both call `now_epoch()`, which is
    second-resolution, and the fake launcher fires synchronously -- so within
    one real test they land in the same second and, per `journal_status`'s
    documented collision tradeoff, the second write clobbers the first
    on-disk file. A monotonically increasing clock is substituted so the two
    records land in distinct files, which is what lets this test observe both
    without asserting anything about wall-clock timing.
    """
    from bridge import firing as firing_module

    ticks = iter(range(2_000_000_100, 2_000_000_200))
    monkeypatch.setattr(firing_module, "now_epoch", lambda: next(ticks))

    c, _, _, _fake = launch_app
    sid = c.post("/api/schedule", json={
        "project_path": DEMO, "prompt": "p", "mode": "background",
        "scheduled_for": 2_000_000_000,
    }).json()["id"]

    c.post(f"/api/schedule/{sid}/run-now")

    statuses = [
        json.loads(p.read_text())["status"]
        for p in (tmp_path / "spool" / "schedules").glob(f"{sid}.*.status.json")
    ]
    assert "launching" in statuses
    assert "fired" in statuses


def test_a_claim_that_cannot_be_journalled_does_not_fire(launch_app, monkeypatch):
    """The one journal failure that must abort: firing without the claim record
    is the duplicate-launch scenario this whole change exists to close.

    The row goes back to `pending`, not `failed` -- `failed` is terminal, so a
    job still scheduled for the future would never fire again over what is
    very likely a transient filesystem hiccup. Unclaiming costs nothing
    fire() hadn't already been skipped for: run-now (or the scheduler's own
    next tick, if this job's time has not yet come) can claim it again.
    """
    from bridge import schedspool

    c, _, _, fake = launch_app
    sid = c.post("/api/schedule", json={
        "project_path": DEMO, "prompt": "p", "mode": "background",
        "scheduled_for": 2_000_000_000,
    }).json()["id"]

    def boom(*a, **kw):
        raise OSError("disk full")

    monkeypatch.setattr(schedspool, "journal_status", boom)

    r = c.post(f"/api/schedule/{sid}/run-now")

    assert r.json()["status"] == "pending"
    assert fake.calls == []
    # And it is genuinely retryable, not just labelled that way: the next
    # attempt (journaling fixed) claims and fires it normally.
    monkeypatch.setattr(schedspool, "journal_status", lambda *a, **kw: None)
    retry = c.post(f"/api/schedule/{sid}/run-now")
    assert retry.json()["status"] == "fired"
    assert len(fake.calls) == 1


# --- Task 5: the Scheduled panel section --------------------------------------


def test_the_topbar_scheduled_count_reflects_a_pending_job(client):
    """The scheduled-runs detail itself moved to `/schedule` with the
    mega-dashboard's retirement; the topbar count stays on `/`."""
    c, store, _ = client
    store.create_scheduled_run(ScheduledRun(
        id="sched-1", project_path=DEMO, prompt="do the thing",
        mode="background", scheduled_for=9_000_000_000,
    ))

    body = c.get("/").text

    assert re.search(r"<dt>scheduled</dt><dd[^>]*data-topbar-scheduled[^>]*>1</dd>", body)


def test_the_schedule_page_shows_a_pending_job(client):
    """Server-rendered from `store.scheduled_runs()`, like every other
    section: the job must be visible without any JS having run."""
    c, store, _ = client
    store.create_scheduled_run(ScheduledRun(
        id="sched-1", project_path=DEMO, prompt="do the thing",
        mode="background", scheduled_for=9_000_000_000,
    ))

    body = c.get("/schedule").text

    assert 'data-scheduled-job="sched-1"' in body
    assert "demo" in body  # the job's project is named, not just its id
    assert "background" in body


def test_the_topbar_scheduled_count_is_zero_with_nothing_pending(client):
    c, _, _ = client

    body = c.get("/").text

    assert re.search(r"<dt>scheduled</dt><dd[^>]*data-topbar-scheduled[^>]*>0</dd>", body)


def test_the_schedule_page_states_explicitly_when_nothing_is_pending(client):
    """The dedicated page states the empty agenda once and points back to the
    project surface where scheduling actually begins."""
    c, _, _ = client

    body = c.get("/schedule").text

    assert "Nothing scheduled yet" in body
    assert "Schedule work from a project" in body


def test_the_schedule_page_offers_edit_cancel_and_run_now_on_a_pending_job(client):
    c, store, _ = client
    store.create_scheduled_run(ScheduledRun(
        id="sched-2", project_path=DEMO, prompt="do it later",
        mode="terminal", scheduled_for=9_000_000_000,
    ))

    body = c.get("/schedule").text

    assert 'data-scheduled-cancel="sched-2"' in body
    assert 'data-scheduled-run-now="sched-2"' in body
    assert 'data-scheduled-edit-toggle="sched-2"' in body


def test_the_scheduled_section_offers_a_retry_affordance_on_a_failed_job(client):
    c, store, _ = client
    store.create_scheduled_run(ScheduledRun(
        id="sched-3", project_path=DEMO, prompt="it blew up",
        mode="terminal", scheduled_for=1000,
    ))
    store.claim_one_due(now=2000)
    store.finish_scheduled_run("sched-3", status="failed", error="no claude on PATH")

    body = c.get("/schedule").text

    assert 'data-scheduled-retry="sched-3"' in body
    assert 'data-scheduled-job="sched-3"' in body
    assert "scheduled__job--failed" in body


def test_the_topbar_scheduled_count_excludes_a_cancelled_job(client):
    c, store, _ = client
    store.create_scheduled_run(ScheduledRun(
        id="sched-4", project_path=DEMO, prompt="never mind",
        mode="terminal", scheduled_for=9_000_000_000,
    ))
    store.cancel_pending("sched-4")

    body = c.get("/").text

    assert re.search(r"<dt>scheduled</dt><dd[^>]*data-topbar-scheduled[^>]*>0</dd>", body)


def test_a_cancelled_schedule_does_not_appear_in_the_upcoming_schedule_view(client):
    c, store, _ = client
    store.create_scheduled_run(ScheduledRun(
        id="sched-4", project_path=DEMO, prompt="never mind",
        mode="terminal", scheduled_for=9_000_000_000,
    ))
    store.cancel_pending("sched-4")

    body = c.get("/schedule").text

    assert 'data-scheduled-job="sched-4"' not in body


# --- Follow-up 1 & 2: a retry that keeps the handoff it came from -------------


def _failed_schedule_from_a_handoff(c, store, fake, hid="h-retry"):
    """A schedule born from a queued handoff, fired, and failed."""
    c.post("/api/handoff", json={
        "id": hid, "project_path": DEMO, "next_prompt": "carry on",
    })
    jid = c.post("/api/schedule", json={
        "project_path": DEMO, "prompt": "carry on", "mode": "background",
        "scheduled_for": 9_000_000_000, "source_handoff_id": hid,
    }).json()["id"]
    fake.result = launcher.LaunchError("no claude on PATH")
    c.post(f"/api/schedule/{jid}/run-now")
    assert store.get_scheduled_run(jid)["status"] == "failed"
    fake.result = launcher.LaunchResult("L-retry", "started")
    return jid, hid


def test_retry_refires_a_failed_schedule_with_its_handoff_still_attached(launch_app):
    """The bug this endpoint exists for: the panel's old retry POSTed
    `/api/launch` with no `handoff_id`, so the retry succeeded and the original
    handoff stayed queued forever. `launch_fn` is a double here, so the
    consumption itself never runs -- what is asserted is the contract that
    drives it: the handoff id reaches the launcher.
    """
    c, store, _, fake = launch_app
    jid, hid = _failed_schedule_from_a_handoff(c, store, fake)

    r = c.post(f"/api/schedule/{jid}/retry")

    assert r.status_code == 200
    _spec, handoff_id = fake.calls[-1]
    assert handoff_id == hid
    new = r.json()
    assert new["id"] != jid
    assert new["retry_of"] == jid
    assert new["source_handoff_id"] == hid
    assert new["status"] == "fired"
    assert new["launch_id"] == "L-retry"
    assert new.get("note") is None  # the fake warns about nothing: no note rides along
    # The original keeps its failure: a retry is a new row, not a rewrite.
    assert store.get_scheduled_run(jid)["status"] == "failed"


def test_retry_response_carries_the_launch_note(launch_app):
    """The retry twin of `test_a_scheduled_fire_logs_the_launch_note`: a
    `note` on the retried fire -- above all a failed handoff-status journal,
    where consumption reached the database but not the journal -- must reach
    the panel in the response body, or "✓ Retried" claims a durability the
    write never achieved. Response-only, like `run-now`'s: never stored."""
    c, store, _, fake = launch_app
    jid, hid = _failed_schedule_from_a_handoff(c, store, fake)
    fake.result = launcher.LaunchResult(
        "L-retry-note", "started",
        note="status journal failed: OSError('disk full'); the consumed "
             "status was NOT journalled")

    r = c.post(f"/api/schedule/{jid}/retry")

    assert r.status_code == 200
    assert r.json()["status"] == "fired"
    assert r.json()["note"] == ("status journal failed: OSError('disk full'); "
                                "the consumed status was NOT journalled")
    assert "note" not in store.get_scheduled_run(r.json()["id"]).keys()


def test_retry_recovers_an_indeterminate_job(launch_app):
    """A crash-stranded row is never auto-retried, so without this it had no
    recovery path at all -- `run-now` is gated to `pending`."""
    c, store, _, fake = launch_app
    jid = c.post("/api/schedule", json={"project_path": DEMO, "prompt": "go",
        "scheduled_for": 9_000_000_000, "mode": "background"}).json()["id"]
    store.claim_specific(jid)
    store.reconcile_launching(9_000_000_001, store.launching_scheduled_run_ids())

    r = c.post(f"/api/schedule/{jid}/retry")

    assert r.status_code == 200
    assert r.json()["status"] == "fired"


def test_retry_on_an_unknown_id_is_404(client):
    c, _, _ = client
    assert c.post("/api/schedule/nope/retry").status_code == 404


@pytest.mark.parametrize("status", ["pending", "launching", "fired", "cancelled"])
def test_retry_of_a_job_that_is_not_failed_or_indeterminate_is_409(launch_app, status):
    c, store, _, _ = launch_app
    jid = c.post("/api/schedule", json={"project_path": DEMO, "prompt": "go",
        "scheduled_for": 9_000_000_000, "mode": "background"}).json()["id"]
    if status == "launching":
        store.claim_specific(jid)
    elif status == "cancelled":
        store.cancel_pending(jid)
    elif status == "fired":
        c.post(f"/api/schedule/{jid}/run-now")

    r = c.post(f"/api/schedule/{jid}/retry")

    assert r.status_code == 409
    assert store.count_scheduled_runs() == 1      # nothing new was created


def test_a_second_retry_of_the_same_failure_is_409(launch_app):
    c, store, _, fake = launch_app
    jid, _ = _failed_schedule_from_a_handoff(c, store, fake)
    assert c.post(f"/api/schedule/{jid}/retry").status_code == 200

    assert c.post(f"/api/schedule/{jid}/retry").status_code == 409
    assert store.count_scheduled_runs() == 2      # the original and one retry


def test_the_schedule_page_offers_a_retry_affordance_on_an_indeterminate_job(client):
    c, store, _ = client
    store.create_scheduled_run(ScheduledRun(
        id="sched-ind", project_path=DEMO, prompt="did it spawn?",
        mode="terminal", scheduled_for=1000,
    ))
    store.claim_specific("sched-ind")
    store.reconcile_launching(2000, store.launching_scheduled_run_ids())

    body = c.get("/schedule").text

    assert 'data-scheduled-retry="sched-ind"' in body


def test_the_schedule_page_offers_a_retry_affordance_on_a_missed_job(client):
    c, store, _ = client
    store.create_scheduled_run(ScheduledRun(
        id="sched-missed", project_path=DEMO, prompt="did it spawn?",
        mode="terminal", scheduled_for=1000, status="missed",
    ))

    body = c.get("/schedule").text

    assert 'data-scheduled-retry="sched-missed"' in body


def test_a_job_that_has_already_been_retried_offers_no_second_retry_button(client):
    """The server refuses it, so the panel must not render a control whose only
    possible outcome is a 409."""
    c, store, _ = client
    store.create_scheduled_run(ScheduledRun(
        id="sched-done", project_path=DEMO, prompt="x", mode="terminal",
        scheduled_for=1000,
    ))
    store.claim_specific("sched-done")
    store.finish_scheduled_run("sched-done", status="failed", error="boom")
    store.retry_terminal("sched-done", new_id="sched-done-2", now=3000)

    # `sched-done` is retried now, so `/schedule`'s "upcoming" view (Attention/
    # Pending/Launching) no longer shows it at all -- History is where a
    # retried terminal row remains visible without a control that could only
    # 409.
    body = c.get("/schedule?view=history").text

    assert 'data-scheduled-job="sched-done"' in body
    assert 'data-scheduled-retry="sched-done"' not in body
    assert 'data-scheduled-retry="sched-done-2"' not in body   # still launching


def test_the_retry_button_carries_only_the_id_it_retries(client):
    """The server owns the prompt, mode, model and permission now. Shipping
    them back down as `data-retry-*` attributes plus a hidden textarea was what
    let the panel launch a schedule while forgetting its handoff."""
    c, store, _ = client
    store.create_scheduled_run(ScheduledRun(
        id="sched-lean", project_path=DEMO, prompt="secret prompt",
        mode="terminal", scheduled_for=1000,
    ))
    store.claim_specific("sched-lean")
    store.finish_scheduled_run("sched-lean", status="failed", error="boom")

    body = c.get("/schedule").text

    assert 'data-scheduled-retry="sched-lean"' in body
    assert "data-retry-path" not in body
    assert "data-scheduled-retry-prompt" not in body
    # Named per row rather than a bare "Retry": once the finished history fills
    # up, twenty of these are twenty identical entries in a button list. The
    # row carries the same label so `settleRow` can name the one it builds.
    assert 'aria-label="Retry demo run scheduled for' in body
    assert 'data-scheduled-retry-label="Retry demo run scheduled for' in body


# --- Follow-up 3: retention and pagination ------------------------------------


def test_get_schedule_pages_and_reports_the_total(client):
    c, store, _ = client
    for i in range(5):
        store.create_scheduled_run(ScheduledRun(
            id=f"p{i}", project_path=DEMO, prompt="x", mode="terminal",
            scheduled_for=1000 + i,
        ))

    page = c.get("/api/schedule", params={"limit": 2, "offset": 1})

    assert page.status_code == 200
    assert [j["id"] for j in page.json()] == ["p1", "p2"]
    assert page.headers["x-total-count"] == "5"
    assert len(c.get("/api/schedule").json()) == 5      # unpaged is still everything


def test_get_schedule_refuses_a_nonsense_page(client):
    c, _, _ = client
    assert c.get("/api/schedule", params={"limit": 0}).status_code == 422
    assert c.get("/api/schedule", params={"offset": -1}).status_code == 422


# The mega-dashboard's own retention cap (`DASHBOARD_TERMINAL_SCHEDULES`) and
# its "N older ... see the full history" note retired with it: `/schedule`'s
# History view (test_schedule_route.py) replaced the cap+note with real
# Previous/Next pagination over the full row set, already covered by
# test_history_view_paginates_terminal_rows_with_total and
# test_history_out_of_range_page_returns_empty_without_raising there, so the
# three tests that pinned the old cap's behaviour (caps-terminal-rows,
# never-holds-back-an-active-job, says-nothing-when-none-held-back) are
# removed rather than retargeted -- there is no "held back" concept left to
# assert on a page that pages through everything.


def test_an_unrenderable_scheduled_for_omits_the_datetime_attribute(client):
    """`datetime="None"` is not a valid machine-readable date, and an invalid
    one is worse than none at all for anything parsing the page."""
    c, store, _ = client
    store.create_scheduled_run(ScheduledRun(
        id="sched-extreme-2", project_path=DEMO, prompt="x", mode="background",
        scheduled_for=999_999_999_999, created_at=1000,
    ))

    body = c.get("/schedule").text

    assert 'data-scheduled-job="sched-extreme-2"' in body
    assert 'datetime="None"' not in body


def test_the_no_handoff_compose_box_schedules_here_and_launches_via_the_band(client):
    """With nothing queued the compose box owns the ad hoc prompt and its own
    Schedule affordance, while the single launch band below is what launches
    that prompt -- so the box renders no Run-now/launch picker of its own. That
    duplicate model/effort/permission selector was the inconsistency the
    no-handoff workspace used to show."""
    c, _, pid = client

    body = c.get(f"/project/{pid}?tab=current").text

    cid = f"compose-{pid}"
    # Always present: the compose box and its schedule affordance.
    assert f'id="{cid}"' in body
    assert f'data-schedule-toggle="schedule-{cid}"' in body
    assert "datetime-local" in body
    # The band below is the single launch surface and posts this textarea; the
    # compose box carries no Run-now or launch picker of its own in this case.
    assert f'data-launch-prompt="{cid}"' in body
    assert f'data-compose-run="{cid}"' not in body
    assert f'id="{cid}-model"' not in body


def test_a_queued_handoff_offers_its_own_schedule_affordance(client):
    c, _, pid = client
    c.post("/api/handoff", json={
        "id": "h-sched", "project_path": DEMO, "next_prompt": "next step",
    })

    body = c.get(f"/project/{pid}?tab=current").text

    assert 'data-schedule-toggle="schedule-handoff-h-sched"' in body
    assert 'data-schedule-handoff="h-sched"' in body


def test_card_schedule_form_markup_has_one_template_authority():
    """The macro itself moved to `_launch.html` (Task 3.3's extraction), the
    one place `_card.html` and `_workspace_current.html` both call into --
    the authority this test guards is unchanged, only its address is."""
    template = (
        Path(__file__).resolve().parent.parent
        / "src" / "bridge" / "templates" / "_launch.html"
    ).read_text()
    assert template.count('<div class="schedule-form"') == 1


# --- Phase 7 Task 2: session-meta enrichment on the detail page --------------


def _write_meta(cfg, session_id, **fields):
    d = cfg.session_meta_dir
    d.mkdir(parents=True, exist_ok=True)
    import json as _json
    body = {"session_id": session_id}
    body.update(fields)
    (d / f"{session_id}.json").write_text(_json.dumps(body), encoding="utf-8")


def test_detail_page_shows_session_meta_activity_when_present(tmp_path):
    cfg = load({"db_path": tmp_path / "a.db", "spool_dir": tmp_path / "spool",
                "session_meta_dir": tmp_path / "meta"})
    store = Store(cfg.db_path)
    pid = store.upsert_project("/Users/you/dev/demo", "demo")
    store.upsert_session(
        SessionRecord(session_id="s1", transcript_path="/t/s1.jsonl",
                      project_path="/Users/you/dev/demo", title="Worked",
                      ended_at="2026-07-30T10:00:00.000Z", tokens_in=5, tokens_out=5),
        pid)
    _write_meta(cfg, "s1", files_modified=3, lines_added=120, lines_removed=40,
                git_commits=2, git_pushes=1, duration_minutes=45,
                uses_task_agent=True, uses_mcp=True, uses_web_search=True)

    html = TestClient(create_app(store, cfg, launch_fn=fake_launch_fn)).get(f"/project/{pid}?tab=sessions").text

    assert "3 files" in html
    assert "+120" in html and "40" in html
    assert "2 commits" in html and "1 push" in html
    assert "45m" in html
    assert "agent" in html and "mcp" in html and "web" in html
    store.close()


def test_detail_page_omits_token_fields_from_meta(tmp_path):
    # Constraint 1: a meta file's token numbers must never reach the page.
    cfg = load({"db_path": tmp_path / "a.db", "spool_dir": tmp_path / "spool",
                "session_meta_dir": tmp_path / "meta"})
    store = Store(cfg.db_path)
    pid = store.upsert_project("/Users/you/dev/demo", "demo")
    store.upsert_session(
        SessionRecord(session_id="s1", transcript_path="/t/s1.jsonl",
                      project_path="/Users/you/dev/demo", title="Worked",
                      ended_at="2026-07-30T10:00:00.000Z", tokens_in=5, tokens_out=5),
        pid)
    _write_meta(cfg, "s1", input_tokens=99999, output_tokens=88888, files_modified=1)

    html = TestClient(create_app(store, cfg, launch_fn=fake_launch_fn)).get(f"/project/{pid}?tab=sessions").text

    assert "99999" not in html and "88888" not in html
    store.close()


def test_detail_page_is_unchanged_when_meta_dir_is_empty(tmp_path):
    cfg = load({"db_path": tmp_path / "a.db", "spool_dir": tmp_path / "spool",
                "session_meta_dir": tmp_path / "meta"})  # never created
    store = Store(cfg.db_path)
    pid = store.upsert_project("/Users/you/dev/demo", "demo")
    store.upsert_session(
        SessionRecord(session_id="s1", transcript_path="/t/s1.jsonl",
                      project_path="/Users/you/dev/demo", title="Worked",
                      ended_at="2026-07-30T10:00:00.000Z", tokens_in=5, tokens_out=5),
        pid)

    r = TestClient(create_app(store, cfg, launch_fn=fake_launch_fn)).get(f"/project/{pid}?tab=sessions")

    assert r.status_code == 200
    assert "Worked" in r.text
    store.close()


def test_detail_page_survives_malformed_meta(tmp_path):
    cfg = load({"db_path": tmp_path / "a.db", "spool_dir": tmp_path / "spool",
                "session_meta_dir": tmp_path / "meta"})
    store = Store(cfg.db_path)
    pid = store.upsert_project("/Users/you/dev/demo", "demo")
    store.upsert_session(
        SessionRecord(session_id="s1", transcript_path="/t/s1.jsonl",
                      project_path="/Users/you/dev/demo", title="Worked",
                      ended_at="2026-07-30T10:00:00.000Z", tokens_in=5, tokens_out=5),
        pid)
    (tmp_path / "meta").mkdir(parents=True)
    (tmp_path / "meta" / "s1.json").write_text("{broken", encoding="utf-8")

    r = TestClient(create_app(store, cfg, launch_fn=fake_launch_fn)).get(f"/project/{pid}?tab=sessions")

    assert r.status_code == 200
    store.close()


def test_detail_page_hides_zero_activity_meta(tmp_path):
    # A meta file that records a pure Q&A session renders no activity.
    cfg = load({"db_path": tmp_path / "a.db", "spool_dir": tmp_path / "spool",
                "session_meta_dir": tmp_path / "meta"})
    store = Store(cfg.db_path)
    pid = store.upsert_project("/Users/you/dev/demo", "demo")
    store.upsert_session(
        SessionRecord(session_id="s1", transcript_path="/t/s1.jsonl",
                      project_path="/Users/you/dev/demo", title="Worked",
                      ended_at="2026-07-30T10:00:00.000Z", tokens_in=5, tokens_out=5),
        pid)
    _write_meta(cfg, "s1")  # session_id only, all facts zero

    html = TestClient(create_app(store, cfg, launch_fn=fake_launch_fn)).get(f"/project/{pid}?tab=sessions").text

    assert "files" not in html.split("<table")[-1] or "0 files" not in html
    store.close()


# --- a missing page is a page, a missing API resource is JSON ----------------


def test_an_unknown_page_url_answers_with_a_page(client):
    """A person who mistypes a URL, or follows a bookmark to a project that has
    since been hidden, used to land on `{"detail":"Not Found"}` rendered as
    raw text with no shell, no nav, and no way back except the Back button."""
    c, _, _ = client

    r = c.get("/no-such-page")

    assert r.status_code == 404
    assert r.headers["content-type"].startswith("text/html")
    assert "<title>Not found — Bridge" in r.text
    # The shell came with it, so the nav out is right there.
    assert 'href="/projects"' in r.text
    assert '<nav aria-label="Primary"' in r.text


def test_an_unknown_project_page_answers_with_a_page_too(client):
    c, _, _ = client

    r = c.get("/project/99999")

    assert r.status_code == 404
    assert r.headers["content-type"].startswith("text/html")
    assert "Not found" in r.text


def test_the_api_keeps_its_json_detail_contract(client):
    """The split is on the path, not on `Accept`: everything under `/api/` has
    clients (the CLI, the panel's own fetches) that parse `detail`, and
    dressing those 404s up as HTML would break them silently."""
    c, _, _ = client

    for path, body in (("/api/handoff/nope", {"status": "consumed"}),
                       ("/api/schedule/nope", {"prompt": "y"})):
        r = c.patch(path, json=body)
        assert r.status_code == 404, path
        assert r.headers["content-type"].startswith("application/json"), path
        assert r.json()["detail"], path


# --- cross-origin writes ------------------------------------------------------


def test_a_cross_origin_post_is_refused(client):
    """127.0.0.1 keeps other machines out; it does not keep out a page already
    open in this machine's browser. `/api/refresh` takes no body and needs no
    readable response to have done its work, which is precisely the shape a
    cross-origin `<form method=post>` can reach."""
    c, _, _ = client

    r = c.post("/api/refresh", headers={"Origin": "https://evil.example"})

    assert r.status_code == 403
    assert r.json()["detail"] == "cross-origin write refused"


@pytest.mark.parametrize("path", [
    "/api/refresh", "/api/schedule/nope/run-now", "/api/schedule/nope/retry",
])
def test_every_body_less_post_refuses_a_cross_origin_caller(client, path):
    """The three POSTs that need no body at all. `run-now`/`retry` answer 404
    for the made-up id when the check passes, so a 403 here is the check
    firing and not the route simply rejecting the id."""
    c, _, _ = client

    assert c.post(path).status_code != 403
    assert c.post(path, headers={"Origin": "http://attacker.test"}).status_code == 403


def test_the_panels_own_origin_is_allowed(client):
    """The panel's own fetches send `Origin` on every POST, so a check that
    only compared against a hardcoded host would break the Refresh button."""
    c, _, _ = client

    r = c.post("/api/refresh", headers={"Origin": "http://127.0.0.1"})

    assert r.status_code == 200


def test_an_absent_origin_is_still_allowed(client):
    """The CLI and Claude Code's hook dispatcher are server-side HTTP clients
    and send no `Origin` at all. Refusing those would take the hooks offline,
    and hooks are the ONLY route to a `needs_input` state."""
    c, _, _ = client

    assert c.post("/api/refresh").status_code == 200
    assert c.post("/api/hooks", json={
        "hook_event_name": "Notification", "cwd": DEMO, "session_id": "s1",
    }).status_code == 200


def test_a_cross_origin_read_is_still_served(client):
    """GET is excluded deliberately: every one of Bridge's is a read, and a
    browser will not hand the response to the other origin anyway."""
    c, _, _ = client

    assert c.get("/", headers={"Origin": "https://evil.example"}).status_code == 200


# --- DNS rebinding -----------------------------------------------------------


def test_a_rebound_host_cannot_write(client):
    """The Origin check alone is defeated when the attacker owns the hostname.

    Point `evil.example` at 127.0.0.1, get the user to open
    `http://evil.example:8787/`, and the browser now sends
    `Origin: http://evil.example:8787` AND `Host: evil.example:8787`. They
    agree, so an Origin-vs-Host comparison passes and the page is same-origin
    for every purpose -- including `POST /api/launch` with
    `permission_mode: bypassPermissions`. Host must be pinned to a loopback
    literal, which an attacker cannot make the browser send for their own page.
    """
    c, _, _ = client

    r = c.post("/api/refresh", headers={
        "Host": "evil.example:8787", "Origin": "http://evil.example:8787",
    })

    assert r.status_code == 403
    assert r.json()["detail"] == "non-loopback host refused"


def test_a_rebound_host_cannot_read_either(client):
    """Reads matter as much as writes here: once rebinding makes the page
    same-origin, the browser hands it every response body -- every project
    path, transcript excerpt, and queued prompt. So the check covers GET."""
    c, _, _ = client

    assert c.get("/api/projects", headers={"Host": "evil.example"}).status_code == 403
    assert c.get("/", headers={"Host": "evil.example"}).status_code == 403


def test_a_request_with_no_host_header_is_refused(client):
    """Absent is not loopback.

    The check read the one header it exists to inspect and, finding it missing,
    allowed the request -- so anything that could omit `Host` was exempt from
    the guard entirely. HTTP/1.0 does not require the header and a raw socket
    need not send it; every sibling check in `api.py` fails closed, and so must
    this one.
    """
    c, _, _ = client

    # Driven as raw ASGI rather than through the test client: httpx fills in a
    # `Host` from the URL on the way out, so no HTTP client in this suite can
    # produce the request being defended against. The scope below is what the
    # server hands the app when the header genuinely is not there.
    scope = {
        "type": "http", "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.0", "method": "GET", "scheme": "http",
        "path": "/api/projects", "raw_path": b"/api/projects",
        "query_string": b"", "root_path": "", "headers": [],
        "client": ("127.0.0.1", 54321), "server": ("127.0.0.1", 8787),
    }
    sent = []

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):
        sent.append(message)

    asyncio.run(c.app(scope, receive, send))

    start = next(m for m in sent if m["type"] == "http.response.start")
    assert start["status"] == 403
    body = b"".join(m.get("body", b"") for m in sent
                    if m["type"] == "http.response.body")
    assert json.loads(body)["detail"] == "non-loopback host refused"


@pytest.mark.parametrize("host", [
    "127.0.0.1", "127.0.0.1:8787", "localhost", "localhost:8787",
    "[::1]", "[::1]:8787",
])
def test_every_loopback_spelling_is_allowed(client, host):
    """`bridge open`, the hooks, and the CLI all address 127.0.0.1, but a user
    who types `localhost:8787` must not be locked out of their own panel."""
    c, _, _ = client

    assert c.get("/api/projects", headers={"Host": host}).status_code == 200


def test_a_hostname_that_merely_contains_a_loopback_name_is_refused(client):
    """Guards a substring check: `localhost.evil.example` is not localhost."""
    c, _, _ = client

    for host in ("localhost.evil.example", "127.0.0.1.evil.example",
                 "notlocalhost", "evil.example:127.0.0.1"):
        assert c.get("/", headers={"Host": host}).status_code == 403, host


def test_responses_forbid_content_type_sniffing(client):
    """Bridge renders user-controlled text (launch prompts, transcript
    excerpts, project paths) and answers errors as JSON; a body a browser
    re-decides is HTML is the ordinary way either becomes script."""
    c, _, _ = client

    for path in ("/", "/api/projects", "/static/app.css"):
        assert c.get(path).headers["x-content-type-options"] == "nosniff", path


# --- in-process writes wake the SSE stream -----------------------------------
#
# Every user write that changes state must bump `app.state.notifier` so a
# connected `/events` stream wakes instantly rather than waiting out its
# fallback poll. `/api/refresh` is deliberately NOT tested here for a bump of
# its own: it goes through `refresh_coordinator.run_once()`, which already
# bumps via Task 2's `on_change` hook, so asserting a second explicit bump
# there would just be testing a redundant call.

@pytest.fixture
def app_with_notifier_client(tmp_path):
    """A plain app (no launcher involved) wired to a notifier the test can
    inspect, for handlers that never spawn a session."""
    cfg = load({"db_path": tmp_path / "n.db", "spool_dir": tmp_path / "spool"})
    store = Store(cfg.db_path)
    notifier = ChangeNotifier()
    app = create_app(store, cfg, launch_fn=fake_launch_fn, notifier=notifier)
    yield TestClient(app), notifier
    store.close()


@pytest.fixture
def launch_app_with_notifier(tmp_path):
    """`launch_app`'s recording-launcher double, but with an inspectable
    notifier, for the handlers that go through `fire`/`launch_fn`."""
    cfg = load({
        "db_path": tmp_path / "ln.db",
        "spool_dir": tmp_path / "spool",
        "launches_dir": tmp_path / "launches",
    })
    store = Store(cfg.db_path)
    fake = recording_launcher()
    notifier = ChangeNotifier()
    app = create_app(store, cfg, launch_fn=fake, notifier=notifier)
    yield TestClient(app), store, cfg, fake, notifier
    store.close()


def test_posting_a_hook_bumps_the_notifier(app_with_notifier_client):
    client, n = app_with_notifier_client
    before = n.revision
    client.post("/api/hooks", json={"hook_event_name": "Notification"})
    assert n.revision > before


def test_creating_a_handoff_bumps_the_notifier(app_with_notifier_client):
    client, n = app_with_notifier_client
    before = n.revision
    r = client.post("/api/handoff", json={
        "id": "h1", "project_path": DEMO, "next_prompt": "do the thing",
    })
    assert r.status_code == 201
    assert n.revision > before


def test_patching_a_handoff_bumps_the_notifier(app_with_notifier_client):
    client, n = app_with_notifier_client
    client.post("/api/handoff", json={
        "id": "h2", "project_path": DEMO, "next_prompt": "do the thing",
    })
    before = n.revision
    r = client.patch("/api/handoff/h2", json={"status": "dismissed"})
    assert r.status_code == 200
    assert n.revision > before


def test_launch_bumps_the_notifier(launch_app_with_notifier):
    client, store, cfg, fake, n = launch_app_with_notifier
    before = n.revision
    r = client.post("/api/launch", json={
        "project_path": DEMO, "prompt": "do the thing",
    })
    assert r.status_code == 200
    assert n.revision > before


def test_creating_a_schedule_bumps_the_notifier(launch_app_with_notifier):
    client, store, cfg, fake, n = launch_app_with_notifier
    before = n.revision
    r = client.post("/api/schedule", json={
        "project_path": DEMO, "prompt": "scheduled prompt",
        "scheduled_for": 9_000_000_000,
    })
    assert r.status_code == 201
    assert n.revision > before


def test_run_now_bumps_the_notifier(launch_app_with_notifier):
    client, store, cfg, fake, n = launch_app_with_notifier
    jid = client.post("/api/schedule", json={
        "project_path": DEMO, "prompt": "go",
        "scheduled_for": 9_000_000_000, "mode": "background",
    }).json()["id"]
    before = n.revision

    r = client.post(f"/api/schedule/{jid}/run-now")

    assert r.status_code == 200
    assert n.revision > before


def test_retry_bumps_the_notifier(launch_app_with_notifier):
    client, store, cfg, fake, n = launch_app_with_notifier
    jid = client.post("/api/schedule", json={
        "project_path": DEMO, "prompt": "go",
        "scheduled_for": 9_000_000_000, "mode": "background",
    }).json()["id"]
    fake.result = launcher.LaunchError("no claude on PATH")
    client.post(f"/api/schedule/{jid}/run-now")
    before = n.revision

    r = client.post(f"/api/schedule/{jid}/retry")

    assert r.status_code == 200
    assert n.revision > before


def test_cancelling_a_schedule_bumps_the_notifier(launch_app_with_notifier):
    client, store, cfg, fake, n = launch_app_with_notifier
    jid = client.post("/api/schedule", json={
        "project_path": DEMO, "prompt": "go",
        "scheduled_for": 9_000_000_000, "mode": "background",
    }).json()["id"]
    before = n.revision

    r = client.delete(f"/api/schedule/{jid}")

    assert r.status_code == 200
    assert n.revision > before
