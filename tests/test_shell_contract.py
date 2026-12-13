"""The architectural rules a content swap depends on, asserted against the source.

These enforce the RULE rather than simulating its consequences: a file that
captures a DOM node at module scope is broken after the first swap no matter what
any behavioural test happens to exercise. Cheap, fast, and impossible to satisfy
with a vacuous stub.
"""

import re
from pathlib import Path

import pytest

STATIC = Path(__file__).resolve().parent.parent / "src" / "bridge" / "static"
TEMPLATES = Path(__file__).resolve().parent.parent / "src" / "bridge" / "templates"

# Derived from the directory, not hand-listed: the old 9-entry literal
# silently omitted morph.js and update.js, so the module-scope-capture and
# selector-parse checks below never ran on them. `shell.js`/`router.js` are
# the registry itself, not page scripts — they stay named exclusions, and
# the test below asserts the excluded set is still exactly those two, so a
# new file cannot drift out of coverage unnoticed.
SHELL_EXCLUSIONS = frozenset({"router.js", "shell.js"})

PAGE_SCRIPTS = sorted(
    p.name for p in STATIC.glob("*.js") if p.name not in SHELL_EXCLUSIONS
)

def test_derived_page_scripts_cover_every_js_file_except_the_shell():
    """The derivation above is only worth having if it cannot drift: every
    .js file in static/ is either in PAGE_SCRIPTS or is one of the two named
    shell exclusions. Adding a file updates PAGE_SCRIPTS automatically;
    adding an exclusion requires changing SHELL_EXCLUSIONS *and* this
    assertion, which is what makes the next morph.js-shaped omission loud."""
    on_disk = {p.name for p in STATIC.glob("*.js")}
    assert set(PAGE_SCRIPTS) == on_disk - SHELL_EXCLUSIONS, (
        f"PAGE_SCRIPTS drifted from static/: covered={sorted(PAGE_SCRIPTS)}, "
        f"on disk={sorted(on_disk)}, exclusions={sorted(SHELL_EXCLUSIONS)}. "
        "Either the derivation is wrong or a new shell file needs naming in "
        "SHELL_EXCLUSIONS deliberately."
    )
    assert SHELL_EXCLUSIONS == {"router.js", "shell.js"}, (
        "the shell exclusions changed — router.js/shell.js are the registry "
        "itself; any other file added here stops being checked for "
        "module-scope capture and selector parseability"
    )
    assert {"morph.js", "update.js"} <= set(PAGE_SCRIPTS), (
        "morph.js/update.js must be in the derived set — they were the "
        "omission this derivation exists to prevent"
    )


# update.js captures its banner nodes at module scope DELIBERATELY: the
# banner is server-rendered in the persistent shell, OUTSIDE .shell__body,
# so no swap ever detaches it — the same reason shell.js's own
# document.documentElement capture is safe. It is the one named exemption
# from the module-scope-capture rule; everything else in PAGE_SCRIPTS is
# checked.
CAPTURE_EXEMPTIONS = frozenset({"update.js"})


def source(name: str) -> str:
    """Source with comments stripped.

    Stripping is not cosmetic: these files document themselves using the exact
    identifiers under test, and a previous test in this repo passed because its
    regex matched the PROSE of a comment rather than the code.
    """
    text = (STATIC / name).read_text()
    text = re.sub(r"/\*.*?\*/", "", text, flags=re.S)
    return re.sub(r"^\s*//.*$", "", text, flags=re.M)


@pytest.mark.parametrize("name", PAGE_SCRIPTS)
def test_no_domcontentloaded_outside_the_router(name):
    """DOMContentLoaded fires once per DOCUMENT, and there is now one document.

    schedule.js bound its timezone painting to it, so every scheduled time would
    render in raw UTC on any page reached by a swap.
    """
    # No shell.js/router.js branch: PAGE_SCRIPTS excludes them by
    # construction (SHELL_EXCLUSIONS), so this parametrize can never hand
    # one to this test — the branch that skipped them was dead.
    assert "DOMContentLoaded" not in source(name), (
        f"{name} binds DOMContentLoaded, which fires once per document -- it will "
        f"never fire again after the first swap. Register a bridgePage.onEnter hook."
    )


@pytest.mark.parametrize("name", PAGE_SCRIPTS)
def test_no_module_scope_dom_capture(name):
    """A node captured at load is detached forever after the first swap.

    Catches two spellings of the same bug: a module-scope `const`/`let`/`var`
    initialized directly from `document.querySelector(All)?`/`getElementById`,
    OR initialized from a call to a same-file helper whose ENTIRE body is
    nothing but `return document.<lookup>(...)`. live.js's real violation is
    the second spelling: `function query(selector) { return
    document.querySelector(selector); }` plus, at module scope, `const
    initialStrip = query("[data-freshness-strip]");` -- a direct-only check
    cannot see through that one level of indirection, but the node it
    captures is exactly as detached after the first swap either way.

    Deliberately narrow so it does not flag every module-scope call: a helper
    only counts if its body is PURELY a DOM-lookup forward, so live.js's own
    `connect()` (which opens an `EventSource` and does a great deal more) is
    correctly left alone, and a future router.js's `new Set(["/", "/projects",
    ...])` is a literal array of URL strings passed to the built-in `Set`, not
    a call to any same-file DOM-lookup wrapper -- neither is this rule's
    concern, and neither is flagged.
    """
    if not (STATIC / name).exists():
        pytest.skip("router.js lands in task 9")
    if name in CAPTURE_EXEMPTIONS:
        pytest.skip(
            f"{name} captures shell-chrome nodes outside .shell__body by "
            "design (see CAPTURE_EXEMPTIONS); the exemption is named so a "
            "page script cannot quietly join it"
        )
    text = source(name)

    dom_lookup = r"document\.(?:querySelector|querySelectorAll|getElementById)\b"
    wrapper_names = re.findall(
        rf"^function\s+(\w+)\s*\([^)]*\)\s*\{{\s*return\s+{dom_lookup}\s*\([^;]*;\s*\}}\s*$",
        text, re.M,
    )
    alternatives = [dom_lookup] + [rf"\b{re.escape(n)}\s*\(" for n in wrapper_names]
    pattern = re.compile(
        r"^(?:const|let|var)\s+(\w+)\s*=\s*[^;]*?(?:" + "|".join(alternatives) + r")",
        re.M,
    )
    hits = pattern.findall(text)
    assert not hits, (
        f"{name} captures a DOM node at module scope ({hits}). That node is "
        f"detached after the first content swap. Look it up inside the handler "
        f"or inside a bridgePage.onEnter hook instead."
    )


@pytest.mark.parametrize(
    "name", ["settings.js", "schedule.js", "projects.js", "launch.js", "live.js",
             "liverefresh.js"]
)
def test_per_page_behaviour_is_registered_on_the_registry(name):
    assert "bridgePage.onEnter" in source(name), (
        f"{name} has per-page-view setup that must re-run after a swap, but "
        f"registers no bridgePage.onEnter hook."
    )


def test_launch_flushes_pending_edits_before_the_swap():
    """Removing a focused node does not fire focusout in ANY browser.

    launch.js saves an edited handoff prompt on focusout. A full document
    navigation fires it; detaching the node does not. Without an onLeave flush
    the user's edit is silently discarded -- and the prompt is the one thing
    Bridge cannot rebuild from transcripts.
    """
    assert "bridgePage.onLeave" in source("launch.js"), (
        "launch.js registers no onLeave hook, so a prompt edited and then "
        "navigated away from is lost with no PATCH and no warning"
    )


def test_no_template_overrides_the_scripts_block():
    """The script-injection path is gone; nothing may reintroduce it.

    A swap never evaluates `{% block scripts %}`, so a page whose JS arrives that
    way is simply inert. settings.js was the only user and now loads from base.
    """
    offenders = [
        p.name for p in TEMPLATES.glob("*.html")
        if p.name != "base.html" and "block scripts" in p.read_text()
    ]
    assert offenders == [], (
        f"{offenders} override the scripts block, which a content swap never "
        f"evaluates -- that page's JS would never run. Load it from base.html."
    )


def test_router_intercepts_the_sidebar_destinations_and_the_project_workspace():
    """The workspace has a fragment mode now, so the router swaps it -- and its
    tabs and the history tables' sort/filter/pager, which all share the
    /project/{id} path -- instead of tearing down the shell on every click. The
    five sidebar destinations stay swappable, and the workspace match is scoped
    to a numeric id so it can never widen to some other /project/... subpath.
    """
    text = source("router.js")
    assert "SWAPPABLE" in text
    for path in ('"/"', '"/projects"', '"/schedule"', '"/diagnostics"', '"/settings"'):
        assert path in text
    # The workspace path is matched by a numeric-id regex, not added to the Set
    # (comments are stripped by `source`, so this sees only real code).
    assert "WORKSPACE_PATH" in text
    assert r"\/project\/" in text


def test_router_lands_a_swap_at_the_top_without_a_focus_scroll():
    """A swap must land at the top of the page like a real navigation.

    At >=1024px `.shell__body` -- not the window -- is the scroll container (the
    shell is a fixed 100vh cage), so `window.scrollTo(0,0)` alone is a no-op
    there; and focusing a `#main` taller than the viewport scrolls that
    container to pin #main's top, pushing the page header out of view. The
    router must therefore focus with `preventScroll` and reset the
    `.shell__body` scroll position itself. `source` strips comments, so these
    tokens are asserted against real code. Reproduced in situ: without the fix a
    filter/tab swap while scrolled down lands `.shell__body` at ~139px (the
    page-head height) instead of 0.
    """
    text = source("router.js")
    # The exact token, not the bare identifier: `preventScroll: false` contains
    # "preventScroll" and would have passed while doing the opposite.
    assert "preventScroll: true" in text, (
        "focus() without preventScroll scrolls the tall #main's top to the top "
        "of the .shell__body container, hiding the page header after a swap"
    )
    assert ".scrollTop = 0" in text, (
        "the router must reset the .shell__body scroll container to the top; "
        "window.scrollTo(0,0) is a no-op against it at >=1024px"
    )


def test_router_falls_back_to_a_normal_navigation():
    text = source("router.js")
    assert "location.assign" in text, (
        "the router must fall back to a real navigation on any failure, or a "
        "server error leaves the user on a page whose link did nothing"
    )


def test_router_awaits_the_leave_flush_before_swapping():
    """Carried finding from Task 6, resolved here: a leave hook's async flush
    (launch.js's prompt save) must settle before the swap discards the node it
    warns through, or a failed save's warning is lost with nothing left to
    announce through. bridgePage.leave() (Task 1) now returns a promise that
    settles once every hook's own async work has settled; this asserts the
    router actually awaits it rather than firing the swap alongside it.

    tests/test_swap_lifecycle.py::test_a_failed_leave_flush_still_surfaces_its_warning_before_the_swap
    proves the mechanism (bridgePage.leave()'s new contract) behaviourally; this
    is the static check that router.js actually uses it.
    """
    assert "await window.bridgePage.leave()" in source("router.js"), (
        "navigate() must await bridgePage.leave() before fetching the fragment, "
        "or a leave hook's pending flush can lose its warning to the swap"
    )


def test_settings_js_is_loaded_from_base():
    """An actual `<script src>` tag, not just the filename anywhere in the file.

    base.html's own FOUC-guard comment says (in prose) that it duplicates
    "settings.js's own apply logic" -- a substring check on the raw file would
    pass on that sentence alone without settings.js ever being loaded. Requiring
    the literal tag text is what tells the two apart.
    """
    assert '<script src="/static/settings.js"' in (TEMPLATES / "base.html").read_text()


def test_every_selector_is_one_the_harness_can_parse():
    """Keeps the layer-3 harness honest about the code it claims to model.

    minidom.js supports tag/class/id/attribute parts and descendant combinators.
    If a source file starts using `>`, `+`, `~` or `:pseudo`, the harness would
    silently mis-model it -- so that is a failure here, not a surprise there.
    """
    literal = re.compile(r"""querySelector(?:All)?\(\s*["'`]([^"'`]+)["'`]""")
    unsupported = re.compile(r"[>+~]|::?[a-z-]+\(?")
    bad = []
    for name in PAGE_SCRIPTS:
        if not (STATIC / name).exists():
            continue
        for sel in literal.findall(source(name)):
            if unsupported.search(sel):
                bad.append((name, sel))
    assert bad == [], (
        f"selector forms the mini-DOM cannot parse: {bad}. Either simplify the "
        f"selector or teach tests/js/minidom.js the form -- do not leave the "
        f"harness silently mis-modelling the code under test."
    )


def test_router_exposes_the_fragment_parser_for_reuse():
    """liverefresh.js reuses router.js's parser instead of shipping a second one."""
    text = source("router.js")
    assert "window.bridgeFragment" in text, (
        "router.js must expose its fragment parser as window.bridgeFragment "
        "so the live-refresh controller can reuse it"
    )


def test_update_banner_scaffold_and_copy_command_ship_in_base():
    """The banner's scaffold is server-rendered (hidden) on every page load,
    not injected by JS -- so it is present in the raw HTML even before
    update.js ever runs, exactly like `test_settings_js_is_loaded_from_base`
    checks a literal `<script src>` tag rather than a filename anywhere in the
    file. Mirrors this module's own read-the-template convention rather than
    the `client`-fixture, request-driven style used elsewhere in the suite
    (e.g. tests/test_update_token.py) -- this file asserts against source,
    never against a live app.
    """
    html = (TEMPLATES / "base.html").read_text()
    assert 'id="update-banner"' in html            # present but hidden until behind
    assert "bridge update" in html                  # copy-able fallback command
    # The auth packet deleted the scrapable meta token: the button rides the
    # HttpOnly cookie, so no secret reaches the JS layer at all.
    assert 'name="bridge-update-token"' not in html
    assert '<script src="/static/update.js"' in html


def test_the_narrow_nav_is_collapsed_by_default_and_only_when_js_can_reopen_it():
    """Below 1024px the nav used to render fully expanded above the content on
    every load, with a "Menu" button beside the already-open menu it claimed to
    control.

    Pinned in CSS and in the server-rendered markup because that is where the
    default lives -- shell.js only handles the click. Three halves have to
    agree or the disclosure is broken in a way no JS test would show: the
    stylesheet collapses the nav below 1024px, the button ships
    `aria-expanded="false"` (the state that rule reads), and the collapse is
    gated on `data-js` so a load without JS -- where nothing could reopen it --
    keeps the nav visible.
    """
    css = (STATIC / "app.css").read_text()
    base = (TEMPLATES / "base.html").read_text()

    blocks = [b for b in css.split("@media") if b.lstrip().startswith("(max-width: 1023px)")]
    collapse = [b for b in blocks if ".sidebar__nav" in b and "display: none" in b]
    assert collapse, (
        "app.css has no max-width:1023px rule collapsing .sidebar__nav, so the "
        "narrow nav still renders open above the content on every load"
    )
    rule = collapse[0]
    assert '.menu-toggle[aria-expanded="false"]' in rule, (
        "the collapse must key off the button's own aria-expanded, or the "
        "button and what is on screen can disagree"
    )
    assert "[data-js]" in rule, (
        "an ungated collapse hides the nav on a no-JS load with nothing able "
        "to bring it back"
    )

    assert "setAttribute('data-js'" in base, (
        "nothing sets the data-js the collapse is gated on, so the nav is "
        "never collapsed at all"
    )
    button = base[base.index('class="menu-toggle"'):]
    button = button[:button.index(">")]
    assert 'aria-expanded="false"' in button, (
        "the Menu button ships expanded over a nav CSS has collapsed"
    )


def test_no_template_comment_still_claims_navigation_is_a_full_page_load():
    """Both claims predate the persistent shell and are now wrong.

    `swappable()` keys on `url.pathname` alone, so `/schedule?view=history`
    is intercepted and fragment-swapped exactly like a sidebar destination --
    schedule.html's tabs are not "full page loads, not client routing", and
    base.html's head comment cannot justify persisting `bridge.nav` on the
    grounds that "every nav click is a full page load". A comment that
    contradicts the router is how the next reader reasons their way into a
    real bug, so the stale wording is asserted gone.
    """
    stale = {
        "schedule.html": "Full page loads, not client routing",
        "base.html": "every nav click is a full page load",
    }
    for name, phrase in stale.items():
        assert phrase not in (TEMPLATES / name).read_text(), (
            f"{name} still says {phrase!r}, but router.js swaps that navigation"
        )
