import json, shutil, subprocess
from pathlib import Path
import pytest

ROOT = Path(__file__).resolve().parent.parent
STATIC = ROOT / "src" / "bridge" / "static"
MINIDOM = Path(__file__).resolve().parent / "js" / "minidom.js"
NODE_CANDIDATES = ("/opt/homebrew/bin/node", "/usr/local/bin/node", "/usr/bin/node")

def _node():
    found = shutil.which("node")
    return found or next((p for p in NODE_CANDIDATES if Path(p).exists()), None)


# A node harness that hangs must fail the run, not hang it. These finish in
# well under a second; the cap only ever fires on a genuinely wedged process.
NODE_TIMEOUT_S = 60

pytestmark = pytest.mark.skipif(_node() is None, reason="node is not installed")

def _run(body: str, tmp_path):
    script = tmp_path / "case.js"
    script.write_text(
        f'const {{ makeDocument, load, report }} = require({json.dumps(str(MINIDOM))});\n'
        f'makeDocument(null);\n'
        f'load({json.dumps(str(STATIC / "morph.js"))});\n'
        f'{body}\n'
    )
    proc = subprocess.run([_node(), str(script)], capture_output=True, text=True, timeout=NODE_TIMEOUT_S)
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)

# Helper prelude available to every case body.
PRELUDE = """
function make(tag, attrs, text) {
  const el = document.createElement(tag);
  for (const k of Object.keys(attrs || {})) el.setAttribute(k, attrs[k]);
  if (text != null) el.textContent = text;
  return el;
}
"""

def test_updates_a_leaf_text_and_reports_the_change(tmp_path):
    got = _run(PRELUDE + """
        const live = make("div"); live.append(make("span", { id: "s" }, "old"));
        const inc  = make("div"); inc.append(make("span", { id: "s" }, "new"));
        const changed = [];
        window.bridgeMorph(live, inc, { onChange: (el) => changed.push(el.getAttribute("id")) });
        report({ text: live.children[0].textContent, changed });
    """, tmp_path)
    assert got["text"] == "new"
    assert got["changed"] == ["s"]

def test_syncs_attributes_adding_updating_and_removing(tmp_path):
    got = _run(PRELUDE + """
        const live = make("div", { id: "d", class: "a", stale: "1" });
        const inc  = make("div", { id: "d", class: "b" });
        window.bridgeMorph(live, inc, {});
        report({ cls: live.getAttribute("class"), stale: live.getAttribute("stale") });
    """, tmp_path)
    assert got["cls"] == "b"
    assert got["stale"] is None

def test_reuses_keyed_rows_and_reorders_without_rebuilding(tmp_path):
    got = _run(PRELUDE + """
        const live = make("ul");
        const a = make("li", { id: "a" }, "A"); const b = make("li", { id: "b" }, "B");
        live.append(a); live.append(b);
        const inc = make("ul");
        inc.append(make("li", { id: "b" }, "B")); inc.append(make("li", { id: "a" }, "A2"));
        window.bridgeMorph(live, inc, {});
        report({
          order: live.children.map((c) => c.getAttribute("id")),
          survivedB: live.children[0] === b,   // identity retained
          survivedA: live.children[1] === a,
          aText: live.children[1].textContent,
        });
    """, tmp_path)
    assert got["order"] == ["b", "a"]
    assert got["survivedB"] is True and got["survivedA"] is True
    assert got["aText"] == "A2"

def test_adds_new_rows_and_removes_dropped_rows(tmp_path):
    got = _run(PRELUDE + """
        const live = make("ul"); live.append(make("li", { id: "a" }, "A"));
        const inc = make("ul");
        inc.append(make("li", { id: "a" }, "A")); inc.append(make("li", { id: "c" }, "C"));
        window.bridgeMorph(live, inc, {});
        report({ order: live.children.map((c) => c.getAttribute("id")) });
    """, tmp_path)
    assert got["order"] == ["a", "c"]

# --- Codex review finding #7: mixed content and branch-to-leaf updates ------
#
# The old algorithm reconciled `.children` (elements only), so any direct
# text node sharing a parent with an element -- `<p>Handoff saved
# <time>...</time></p>` in `_workspace_current.html`, `<p><strong>Next:
# </strong> ...</p>` in `diagnostics.html` -- was invisible to it. Cloning a
# brand-new such node dropped the leading text; morphing an EXISTING one
# never touched trailing text at all, since only the element sibling
# (`<time>`/`<strong>`) got reconciled.


def test_a_freshly_cloned_mixed_content_node_keeps_its_leading_text(tmp_path):
    """The create path: this parent does not exist in `live` yet, so it goes
    through `cloneInto`, not `morphNode`."""
    got = _run(PRELUDE + """
        const live = make("div");
        const inc = make("div");
        const p = document.createElement("p");
        p.append(document.createTextNode("Handoff saved"));
        p.append(make("time", {}, "3m ago"));
        inc.append(p);
        window.bridgeMorph(live, inc, {});
        report({ text: live.children[0].textContent });
    """, tmp_path)
    assert got["text"] == "Handoff saved3m ago"


def test_morphing_an_existing_mixed_content_node_updates_trailing_text(tmp_path):
    """The update path: `<strong>Next:</strong> old` already exists in `live`;
    only the text AFTER the element changes. The old code never inspected
    that text node at all, so it stayed stale forever."""
    got = _run(PRELUDE + """
        function mixedNode(trailing) {
          const p = document.createElement("p");
          p.append(make("strong", {}, "Next:"));
          p.append(document.createTextNode(" " + trailing));
          return p;
        }
        const live = make("div"); live.append(mixedNode("old action"));
        const inc = make("div"); inc.append(mixedNode("new action"));
        window.bridgeMorph(live, inc, {});
        report({ text: live.children[0].textContent });
    """, tmp_path)
    assert got["text"] == "Next: new action"


def test_a_branch_becoming_a_leaf_keeps_the_incoming_text(tmp_path):
    """A live node with an element child becomes text-only server-side. The
    old code only set text when `live` ALREADY had zero children -- checked
    before the element was removed -- so this case always failed that check
    and the node ended up empty instead of holding the new text."""
    got = _run(PRELUDE + """
        const live = make("div");
        const p = document.createElement("p");
        p.append(make("time", {}, "x"));
        live.append(p);
        const inc = make("div");
        inc.append(make("p", {}, "just text now"));
        window.bridgeMorph(live, inc, {});
        report({
          text: live.children[0].textContent,
          childElements: live.children[0].children.length,
        });
    """, tmp_path)
    assert got["text"] == "just text now"
    assert got["childElements"] == 0


def test_a_leaf_becoming_a_branch_keeps_the_incoming_element(tmp_path):
    """The reverse transition, for symmetry: a live text-only node gains an
    element child server-side."""
    got = _run(PRELUDE + """
        const live = make("div"); live.append(make("p", {}, "just text"));
        const inc = make("div");
        const p = document.createElement("p");
        p.append(make("time", { id: "t" }, "now"));
        inc.append(p);
        window.bridgeMorph(live, inc, {});
        report({
          text: live.children[0].textContent,
          childId: live.children[0].children[0] &&
            live.children[0].children[0].getAttribute("id"),
        });
    """, tmp_path)
    assert got["text"] == "now"
    assert got["childId"] == "t"


def test_ignored_node_is_neither_morphed_nor_removed(tmp_path):
    got = _run(PRELUDE + """
        const live = make("form");
        const t = make("textarea", { id: "t" }, "user typing");
        t.setAttribute("data-live-preserve", "");
        live.append(t);
        const inc = make("form");
        inc.append(make("textarea", { id: "t" }, "SERVER VALUE"));  // would clobber
        const ignore = (el) => el.hasAttribute && el.hasAttribute("data-live-preserve");
        window.bridgeMorph(live, inc, { ignore });
        report({ kept: live.children.length === 1 && live.children[0] === t,
                 text: live.children[0].textContent });
    """, tmp_path)
    assert got["kept"] is True
    assert got["text"] == "user typing", "an ignored node must not be morphed"


# --- C7: a replaced handoff must not be morphed into the old section ---------
#
# The workspace renders each queued handoff as one <section>, with the prompt
# <textarea> (and the <details> wrapping it) marked `data-live-preserve` so an
# in-flight edit survives a live refresh. Those markers also stop the morph
# walk -- so an unkeyed section matched by POSITION kept the OLD textarea (id,
# `data-prompt-handoff`, and text) under the NEW handoff's title, and Save
# PATCHed a row the user was no longer looking at.

HANDOFF_PRELUDE = PRELUDE + """
// The shape _launch.html renders: a keyed section whose prompt subtree is
// preserved from the morph.
function handoffSection(id, prompt) {
  const section = make("section", { "data-key": id, "data-handoff-section": id });
  const details = make("details", { class: "handoff__edit", "data-live-preserve": "" });
  const textarea = make("textarea", {
    id: "handoff-" + id, "data-prompt-handoff": id, "data-live-preserve": "",
  }, prompt);
  details.append(textarea);
  section.append(make("h2", {}, "title " + id));
  section.append(details);
  return section;
}
// liverefresh.js's own ignoreNode, which is what makes this the real case.
const ignore = (el) => Boolean(el.hasAttribute && el.hasAttribute("data-live-preserve"));
"""


def test_a_different_handoff_id_replaces_the_preserved_prompt_subtree(tmp_path):
    got = _run(HANDOFF_PRELUDE + """
        const live = make("div"); live.append(handoffSection("h1", "old prompt"));
        const inc = make("div"); inc.append(handoffSection("h2", "new prompt"));
        window.bridgeMorph(live, inc, { ignore });
        const ta = live.querySelector("[data-prompt-handoff]");
        report({
          sections: live.children.map((el) => el.getAttribute("data-handoff-section")),
          handoff: ta.getAttribute("data-prompt-handoff"),
          text: ta.textContent,
        });
    """, tmp_path)
    assert got["sections"] == ["h2"]
    assert got["handoff"] == "h2", (
        "the prompt editor still points at the handoff that is no longer on "
        "screen -- saving would PATCH the wrong row"
    )
    assert got["text"] == "new prompt"


def test_an_unkeyed_handoff_section_reproduces_the_stale_prompt_editor(tmp_path):
    """The negative control for the test above: strip the key and the exact
    bug comes back, so the assertion there is measuring the key and not some
    other property of the morph."""
    got = _run(HANDOFF_PRELUDE + """
        function unkeyed(id, prompt) {
          const s = handoffSection(id, prompt); s.removeAttribute("data-key"); return s;
        }
        const live = make("div"); live.append(unkeyed("h1", "old prompt"));
        const inc = make("div"); inc.append(unkeyed("h2", "new prompt"));
        window.bridgeMorph(live, inc, { ignore });
        const ta = live.querySelector("[data-prompt-handoff]");
        report({ handoff: ta.getAttribute("data-prompt-handoff"), text: ta.textContent });
    """, tmp_path)
    assert got["handoff"] == "h1"
    assert got["text"] == "old prompt"


def test_a_different_handoff_id_replaces_the_preserved_kind_select(tmp_path):
    """The kind-select twin of the prompt test above, and the proof the
    placement verdict needs: `data-live-preserve` on a select INSIDE the
    keyed section is safe because a different handoff id is a different node
    -- morph.js clones it wholesale (morph.js:98) and removes the old
    preserved subtree with the old section (morph.js:109-110). The visible
    select after the morph must carry h2's id and h2's server value, never
    h1's preserved pick. (The unkeyed shape that WOULD freeze h1's id is
    `test_an_unkeyed_handoff_section_reproduces_the_stale_prompt_editor`
    above -- the negative control, cited rather than duplicated.)"""
    prelude = HANDOFF_PRELUDE + """
    function handoffWithKind(id, prompt, kind) {
      const section = handoffSection(id, prompt);
      const sel = make("select", {
        id: "handoff-" + id + "-kind", "data-handoff-kind": id,
        "data-live-preserve": "",
      });
      // The browser sets a select's value from its `selected` option while
      // parsing; morph's cloneInto copies attributes only, so the harness
      // models the parsed value explicitly (clone-vs-parse is not the trap
      // under test -- identity of the surviving node is).
      sel.value = kind;
      section.append(sel);
      return section;
    }
    """
    got = _run(prelude + """
        const live = make("div");
        const liveSection = handoffWithKind("h1", "old prompt", "parked");
        liveSection.querySelector("[data-handoff-kind]").value = "blocked";
        live.append(liveSection);
        const inc = make("div"); inc.append(handoffWithKind("h2", "new prompt", "next"));
        window.bridgeMorph(live, inc, { ignore });
        const sel = live.querySelector("[data-handoff-kind]");
        report({
          sections: live.children.map((el) => el.getAttribute("data-handoff-section")),
          handoff: sel.getAttribute("data-handoff-kind"),
          value: sel.value,
          selected: sel.querySelector && sel.querySelector("option[selected]") ? sel.querySelector("option[selected]").getAttribute("value") : null,
        });
    """, tmp_path)
    assert got["sections"] == ["h2"]
    assert got["handoff"] == "h2", (
        "the kind select still points at the handoff that is no longer on "
        "screen -- changing it would PATCH the wrong row"
    )
    # The load-bearing assert is the identity above. The value is secondary
    # and harness-inherent: morph's cloneInto copies attributes only, so a
    # cloned select's modelled `.value` is "" where a browser parse would
    # have set it from the `selected` option -- hence `next` or "" here,
    # never h1's preserved "blocked".
    assert got["value"] in ("next", ""), (
        "the visible select shows the OLD handoff's preserved pick instead "
        "of the new handoff's server value"
    )
    assert got["value"] != "blocked"


def test_the_same_handoff_id_still_keeps_an_in_flight_kind_pick(tmp_path):
    """Same id, same node: the user's not-yet-saved pick survives a morph,
    exactly like an in-flight prompt edit -- the preserve marker's whole job."""
    prelude = HANDOFF_PRELUDE + """
    function handoffWithKind(id, prompt, kind) {
      const section = handoffSection(id, prompt);
      const sel = make("select", {
        id: "handoff-" + id + "-kind", "data-handoff-kind": id,
        "data-live-preserve": "",
      });
      sel.value = kind;
      section.append(sel);
      return section;
    }
    """
    got = _run(prelude + """
        const live = make("div");
        const liveSection = handoffWithKind("h1", "prompt", "blocked");
        live.append(liveSection);
        const inc = make("div"); inc.append(handoffWithKind("h1", "SERVER", "next"));
        window.bridgeMorph(live, inc, { ignore });
        const sel = live.querySelector("[data-handoff-kind]");
        report({ handoff: sel.getAttribute("data-handoff-kind"), value: sel.value });
    """, tmp_path)
    assert got["handoff"] == "h1"
    assert got["value"] == "blocked"


def test_the_same_handoff_id_still_keeps_an_in_flight_edit(tmp_path):
    """The other half of the contract: a same-id node keeps preserve semantics,
    so a live refresh never clobbers text the user is typing."""
    got = _run(HANDOFF_PRELUDE + """
        const live = make("div"); live.append(handoffSection("h1", "user typing"));
        const inc = make("div"); inc.append(handoffSection("h1", "SERVER VALUE"));
        window.bridgeMorph(live, inc, { ignore });
        const ta = live.querySelector("[data-prompt-handoff]");
        report({ handoff: ta.getAttribute("data-prompt-handoff"), text: ta.textContent });
    """, tmp_path)
    assert got["handoff"] == "h1"
    assert got["text"] == "user typing"
