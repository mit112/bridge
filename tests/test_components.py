"""Shared Jinja component macros: rendered directly (not through a route),
since `_components.html` has no route of its own -- later tasks import these
macros into `overview.html`/`project.html`/`schedule.html`.
"""

from pathlib import Path

from jinja2 import Environment, FileSystemLoader

from bridge.api import register_template_filters
from bridge.overview import ProjectSummary, ScheduleRow

TPL = Path(__file__).resolve().parent.parent / "src" / "bridge" / "templates"


def _module():
    env = Environment(loader=FileSystemLoader(str(TPL)), autoescape=True)
    register_template_filters(env)
    return env.get_template("_components.html").module


def _summary(**overrides):
    fields = dict(
        project_id=7,
        name="Demo",
        path="/x/demo",
        status_word="queued",
        branch="main",
        # An ok probe: the row's dirty/remote facts are only claims when a
        # repo was actually probed (see the git_status guards below).
        git_status="ok",
        dirty_count=3,
        last_session_title="Did work",
        last_session_age_seconds=7200,
        tokens_today=1000,
        tokens_5h=500,
        pinned=False,
    )
    fields.update(overrides)
    return ProjectSummary(**fields)


def test_project_summary_row_emits_required_hooks():
    html = _module().project_summary_row(_summary())
    assert "/project/7" in html
    assert "Open project" in html
    assert html.count("Open project") == 1
    assert "<code" in html
    assert "/x/demo" in html
    assert "queued" in html
    assert "main" in html
    assert "3 dirty" in html
    assert "Did work" in html
    assert "2h" in html  # last_session_age_seconds=7200 -> compact duration


def test_project_summary_row_clamps_negative_age_to_zero():
    # `last_session_age_seconds` should already be floored by overview.py, but
    # the macro clamps too: never render "-2m ago" if a negative value ever
    # reaches this template.
    html = _module().project_summary_row(_summary(last_session_age_seconds=-120))
    assert "0m" in html
    assert "-2m" not in html
    assert "-" not in html.split("Did work")[1].split("</span>")[0]


def test_project_summary_row_omits_dirty_when_clean():
    html = _module().project_summary_row(_summary(dirty_count=0))
    assert "dirty" not in html


def test_project_summary_row_remote_never_reads_synced_for_an_unprobed_repo():
    """The Remote column used to fall through to "Synced" whenever ahead and
    behind were both falsy -- which is also exactly what a failed probe
    carries, so a repo Bridge could not read was certified synced. Only an
    `ok` probe may say anything about divergence."""
    for status, dirty in (("unavailable", 0), ("not_a_repo", 0), ("ok", 0)):
        html = _module().project_summary_row(
            _summary(git_status=status, dirty_count=dirty, ahead=None, behind=None),
            show_remote=True,
        )
        remote = html.split("project-row__remote", 1)[1].split("</span>", 1)[0]
        if status == "ok":
            assert "Synced" in remote, remote
        else:
            assert "Synced" not in remote, (status, remote)
            assert "—" in remote, (status, remote)


def test_project_summary_row_behind_still_wins_over_ahead_on_ok():
    html = _module().project_summary_row(
        _summary(git_status="ok", behind=3, ahead=1), show_remote=True,
    )
    assert "3 behind" in html
    assert "Synced" not in html


def test_project_summary_row_dirty_chip_requires_an_ok_probe():
    """A hand-built row carrying a dirty count on a non-ok status must not
    render a dirty claim the probe never made."""
    html = _module().project_summary_row(
        _summary(git_status="unavailable", dirty_count=5)
    )
    assert "5 dirty" not in html
    html = _module().project_summary_row(_summary(git_status="ok", dirty_count=5))
    assert "5 dirty" in html


def test_project_summary_row_escapes_untrusted_fields():
    html = _module().project_summary_row(
        _summary(name="<script>alert(1)</script>", path="/x/<b>demo</b>")
    )
    assert "<script>" not in html
    assert "&lt;script&gt;" in html


def test_status_pill_emits_state_word_and_class():
    html = _module().status_pill("running")
    assert "running" in html
    assert 'class="pill pill--running"' in html


def test_every_scheduled_status_has_a_defined_pill_colour():
    """`schedule_row` renders `pill pill--<status>` straight off a run's status
    word (and the Overview's "Up next" does the same for `pending`), so any
    scheduled status without a matching rule in app.css renders an invisible,
    uncoloured pill -- text on the card surface. Guards every status the
    scheduler can write, derived from the schedule_view vocabulary so a new
    status can't be added without a colour."""
    from bridge.schedule_view import ACTIVE_STATUSES, ATTENTION_STATUSES

    css = (
        Path(__file__).resolve().parent.parent
        / "src" / "bridge" / "static" / "app.css"
    ).read_text()
    # The quiet terminal states that reach a pill but are neither active nor
    # attention-worthy; `superseded`/`cancelled` come off store transitions.
    quiet = ("cancelled", "superseded")
    for status in (*ACTIVE_STATUSES, *ATTENTION_STATUSES, *quiet):
        assert f".pill--{status}" in css, (
            f"scheduled status {status!r} has no pill--{status} rule in app.css; "
            f"it would render as an uncoloured pill"
        )


def test_empty_state_emits_message_and_class():
    html = _module().empty_state("No projects yet")
    assert 'class="empty"' in html
    assert "No projects yet" in html


def test_history_table_shell_wraps_caller_with_scroll_region():
    env = Environment(loader=FileSystemLoader(str(TPL)), autoescape=True)
    register_template_filters(env)
    tpl = env.from_string(
        '{% import "_components.html" as c %}'
        '{% call c.history_table_shell("Sessions table") %}'
        "<table><caption>Sessions</caption></table>"
        "{% endcall %}"
    )
    html = tpl.render()
    assert 'class="table-scroll"' in html
    assert 'tabindex="0"' in html
    assert 'role="region"' in html
    assert 'aria-label="Sessions table"' in html
    assert "<table>" in html
    assert "<caption>Sessions</caption>" in html


def test_schedule_row_noninteractive_by_default():
    row = ScheduleRow(
        id="s1",
        project_id=7,
        project_name="Demo",
        prompt_preview="go",
        scheduled_for=1735700000,
        status="pending",
        error=None,
        scheduled_for_utc="2025-01-01 00:00 UTC",
        scheduled_for_iso="2025-01-01T00:00:00+00:00",
    )
    html = _module().schedule_row(row)
    assert 'data-scheduled-for="1735700000"' in html
    # The pre-JS/no-JS fallback is the readable UTC string with a machine
    # `datetime`, not the bare epoch int.
    assert 'datetime="2025-01-01T00:00:00+00:00"' in html
    assert "2025-01-01 00:00 UTC" in html
    assert html.count("1735700000") == 1  # only inside data-scheduled-for
    assert "Demo" in html
    assert "pending" in html
    assert "data-scheduled-run-now" not in html
    assert "data-scheduled-cancel" not in html


def test_schedule_row_omits_datetime_attr_when_iso_missing():
    # `scheduled_for_iso=None` is the out-of-range-epoch fallback
    # `_schedule_time_fields` returns; the `datetime` attribute must not be
    # emitted at all rather than rendering `datetime="None"`.
    row = ScheduleRow(
        id="s0",
        project_id=7,
        project_name="Demo",
        prompt_preview="go",
        scheduled_for=1735700000,
        status="pending",
        error=None,
        scheduled_for_utc="1735700000",
        scheduled_for_iso=None,
    )
    html = _module().schedule_row(row)
    assert "datetime=" not in html


def test_schedule_row_renders_error_when_present():
    row = ScheduleRow(
        id="s2",
        project_id=7,
        project_name="Demo",
        prompt_preview="go",
        scheduled_for=1735700000,
        status="failed",
        error="boom",
        scheduled_for_utc="2025-01-01 00:00 UTC",
        scheduled_for_iso="2025-01-01T00:00:00+00:00",
    )
    html = _module().schedule_row(row)
    assert "boom" in html
    assert "failed" in html


def test_schedule_row_interactive_pending_shows_run_now_edit_cancel():
    row = ScheduleRow(
        id="s3",
        project_id=7,
        project_name="Demo",
        prompt_preview="go",
        scheduled_for=1735700000,
        status="pending",
        error=None,
        scheduled_for_utc="2025-01-01 00:00 UTC",
        scheduled_for_iso="2025-01-01T00:00:00+00:00",
        mode="terminal",
    )
    html = _module().schedule_row(row, interactive=True)
    assert 'data-scheduled-job="s3"' in html
    assert 'data-scheduled-run-now="s3"' in html
    assert 'data-scheduled-edit-toggle="s3"' in html
    assert 'aria-expanded="false"' in html
    assert 'aria-controls="scheduled-edit-s3"' in html
    assert 'data-scheduled-cancel="s3"' in html
    assert 'data-scheduled-edit-panel="s3"' in html
    assert 'data-scheduled-edit-when="s3"' in html
    assert 'data-scheduled-edit-save="s3"' in html
    assert 'data-scheduled-state' in html
    assert 'data-scheduled-status="s3"' in html
    assert "terminal" in html
    # A `pending` row is never retryable, regardless of what a caller sets.
    assert "data-scheduled-retry=" not in html


def test_schedule_row_edit_controls_survive_the_live_morph():
    """The Edit toggle's aria-expanded and its panel's `hidden` are client-owned
    (schedule.js flips them on click), but the server always renders them
    collapsed. The live morph re-syncs both attributes to the server default, so
    without data-live-preserve on BOTH nodes an SSE refresh silently re-hides an
    open edit panel AND inverts the toggle (schedule.js reads aria-expanded to
    decide direction, so the next click would re-open instead of close)."""
    row = ScheduleRow(
        id="s3",
        project_id=7,
        project_name="Demo",
        prompt_preview="go",
        scheduled_for=1735700000,
        status="pending",
        error=None,
        scheduled_for_utc="2025-01-01 00:00 UTC",
        scheduled_for_iso="2025-01-01T00:00:00+00:00",
        mode="terminal",
    )
    html = _module().schedule_row(row, interactive=True)

    toggle_start = html.index("data-scheduled-edit-toggle")
    toggle_tag = html[html.rindex("<", 0, toggle_start):html.index(">", toggle_start)]
    assert "data-live-preserve" in toggle_tag, (
        "the Edit toggle must keep its aria-expanded across a morph"
    )
    panel_start = html.index("data-scheduled-edit-panel")
    panel_tag = html[html.rindex("<", 0, panel_start):html.index(">", panel_start)]
    assert "data-live-preserve" in panel_tag, (
        "the edit panel must keep its open state across a morph"
    )


def test_schedule_row_interactive_launching_omits_run_now_edit_and_cancel():
    """A `launching` row is already claimed: `run-now`, `patch_schedule`, and
    `delete_schedule` all 409 on it, so Run now, Edit and Cancel would be dead
    controls. None of them render -- only the row itself and its status."""
    row = ScheduleRow(
        id="s4",
        project_id=7,
        project_name="Demo",
        prompt_preview="go",
        scheduled_for=1735700000,
        status="launching",
        error=None,
        scheduled_for_utc="2025-01-01 00:00 UTC",
        scheduled_for_iso="2025-01-01T00:00:00+00:00",
    )
    html = _module().schedule_row(row, interactive=True)
    assert 'data-scheduled-job="s4"' in html, "the row itself still renders"
    assert "data-scheduled-run-now" not in html
    assert "data-scheduled-edit-toggle" not in html
    assert "data-scheduled-cancel" not in html


def test_schedule_row_interactive_terminal_retryable_shows_retry_with_label():
    row = ScheduleRow(
        id="s5",
        project_id=7,
        project_name="Demo",
        prompt_preview="go",
        scheduled_for=1735700000,
        status="failed",
        error="boom",
        scheduled_for_utc="2025-01-01 00:00 UTC",
        scheduled_for_iso="2025-01-01T00:00:00+00:00",
        retryable=True,
    )
    html = _module().schedule_row(row, interactive=True)
    assert 'data-scheduled-retry="s5"' in html
    assert 'aria-label="Retry Demo run scheduled for 2025-01-01 00:00 UTC"' in html
    assert 'data-scheduled-retry-label="Retry Demo run scheduled for 2025-01-01 00:00 UTC"' in html
    assert 'data-scheduled-error' in html
    assert "data-scheduled-run-now" not in html
    assert "data-scheduled-cancel" not in html


def test_schedule_row_interactive_terminal_non_retryable_omits_retry():
    row = ScheduleRow(
        id="s6",
        project_id=7,
        project_name="Demo",
        prompt_preview="go",
        scheduled_for=1735700000,
        status="cancelled",
        error=None,
        scheduled_for_utc="2025-01-01 00:00 UTC",
        scheduled_for_iso="2025-01-01T00:00:00+00:00",
        retryable=False,
    )
    html = _module().schedule_row(row, interactive=True)
    assert "data-scheduled-retry=" not in html


def test_schedule_row_renders_what_will_run_in_words():
    """A scheduled row used to show only time/project/status/mode/error --
    nothing that said what the run would DO. The preview, summary and
    model/effort now render as text beside the status (never colour-alone),
    and a run authored from a handoff links back to it."""
    row = ScheduleRow(
        id="s9", project_id=7, project_name="Demo",
        prompt_preview="refactor the thing",
        prompt="refactor the thing end to end",
        summary="Cleanup pass",
        model="claude-opus-5", effort="high",
        scheduled_for=1735700000, status="pending", error=None,
        scheduled_for_utc="2025-01-01 00:00 UTC",
        scheduled_for_iso="2025-01-01T00:00:00+00:00",
        mode="terminal", source_handoff_id="h9",
    )
    html = _module().schedule_row(row, interactive=True)
    # The visible text is the preview itself, not just its title: a row whose
    # preview span renders empty (title only) shows nothing that will run.
    assert 'data-scheduled-prompt-preview title="refactor the thing">refactor the thing<' in html
    assert "Cleanup pass" in html
    assert "claude-opus-5" in html and "high" in html
    assert 'href="/project/7?tab=handoffs"' in html
    assert "from handoff" in html


def test_schedule_row_permission_renders_only_when_the_run_carries_one():
    """Permission is display-only here: shown when a run already carries one
    (authored through the API), never invented for a run that does not."""
    base = dict(
        id="s10", project_id=7, project_name="Demo", prompt_preview="go",
        scheduled_for=1735700000, status="pending", error=None,
        scheduled_for_utc="2025-01-01 00:00 UTC",
        scheduled_for_iso="2025-01-01T00:00:00+00:00", mode="terminal",
    )
    plain = _module().schedule_row(ScheduleRow(**base), interactive=True)
    assert "acceptEdits" not in plain
    armed = _module().schedule_row(
        ScheduleRow(**base, permission_mode="acceptEdits"), interactive=True,
    )
    assert "acceptEdits" in armed


def test_schedule_row_edit_panel_carries_every_editable_field_labelled():
    """The panel used to offer only the datetime, while `SchedulePatch`
    accepts prompt/model/effort/mode too -- so a pending run's contents
    could not be fixed from the panel at all. Every control is labelled,
    the prompt starts at the run's full stored text, and there is still no
    permission control (a separate decision; display is not editing)."""
    row = ScheduleRow(
        id="s11", project_id=7, project_name="Demo",
        prompt_preview="go", prompt="the full stored prompt",
        model="claude-opus-5", effort="high",
        scheduled_for=1735700000, status="pending", error=None,
        scheduled_for_utc="2025-01-01 00:00 UTC",
        scheduled_for_iso="2025-01-01T00:00:00+00:00", mode="background",
    )
    html = _module().schedule_row(row, interactive=True)
    for hook in (
        "data-scheduled-edit-when",
        "data-scheduled-edit-mode",
        "data-scheduled-edit-prompt",
        "data-scheduled-edit-model",
        "data-scheduled-edit-effort",
    ):
        assert f'{hook}="s11"' in html, hook
    for label in ("Run at", "Mode", "Prompt", "Model", "Effort"):
        assert f">{label}</label>" in html, label
    assert "the full stored prompt" in html
    assert 'value="claude-opus-5"' in html
    assert 'value="high"' in html
    assert '<option value="background" selected>background</option>' in html
    assert "data-scheduled-edit-perm" not in html
    assert "scheduled-edit-s11-perm" not in html


def test_schedule_row_is_keyed_on_its_id_for_the_live_morph():
    """Same reason the handoff section carries a key: this row's edit panel and
    toggle are `data-live-preserve`, so morph.js's positional fallback for an
    unkeyed child would leave one run's open editor attached to another run's
    id after the schedule list changes underneath an open page."""
    row = ScheduleRow(
        id="s3",
        project_id=7,
        project_name="Demo",
        prompt_preview="go",
        scheduled_for=1735700000,
        status="pending",
        error=None,
        scheduled_for_utc="2025-01-01 00:00 UTC",
        scheduled_for_iso="2025-01-01T00:00:00+00:00",
        mode="terminal",
    )
    assert 'data-key="s3"' in _module().schedule_row(row, interactive=True)
