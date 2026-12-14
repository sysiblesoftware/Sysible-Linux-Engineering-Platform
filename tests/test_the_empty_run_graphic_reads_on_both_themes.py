"""The run graphic's empty state: placed with the fleet, legible, and truthful.

REPORTED against a `terraform destroy` over an empty project -- the log read
"No changes. No objects need to be destroyed." and "Destroy complete! Resources:
0 destroyed.", and the panel said "waiting for the first machine...":

    "The placement of waiting for the first machine is bad and the font is
     unreadable on the dark template"

Three separate faults behind two sentences.

WORDING. The run had FINISHED, successfully, with nothing to destroy, and the
graphic said it was waiting. The wording switched on RunViz's `ENDED`, which is
the why-it-ended set -- failed/canceled/error -- and has no 'success' in it,
because it exists to decide whether to show a failure panel. A run that ended
*well* is still ended. It now switches on fleet.js's ENDED_STEP.

COLOUR. fill="var(--text-faint)". No such variable: the stylesheet defines
--faint. An unknown var() with NO FALLBACK makes the property invalid at
computed-value time, and SVG `fill` then falls back to its INITIAL value, which
is black -- which is why it read fine on the light theme and was invisible on the
dark one. That one typo decides a colour in a way nothing warns about, so the
last test here refuses ANY undefined var() without a fallback across the whole
frontend. It found two more on its first run: Infrastructure.jsx drew two panels
with `border: 1px solid var(--border)`, and an invalid var in a `border`
shorthand voids the whole declaration, so border-style landed on `none` and those
borders were simply absent in both themes.

PLACEMENT. The text sat at the dot column's x and 28px below the header, while
the server icon it belongs to is at x=46 and vertically centred -- so it floated
up and to the right of everything, against the first step's column rule. It now
sits at the machine node's own x and the icon's own y.

Run: pytest tests/test_the_empty_run_graphic_reads_on_both_themes.py
"""
import os
import pathlib
import re

import pytest

from jsxrender import AVAILABLE, SKIP_REASON, SRC, render_jsx, src

pytestmark = pytest.mark.skipif(not AVAILABLE, reason=SKIP_REASON)

# The reporter's run, from their log pane: a destroy with nothing to destroy.
EMPTY_DESTROY = """Initializing the backend...
Terraform has been successfully initialized!
No changes. No objects need to be destroyed.

Either you have not created any objects yet or the existing objects were
already deleted outside of Terraform.

Destroy complete! Resources: 0 destroyed.
"""

ONE_MACHINE = """  # libvirt_domain.vm_arch[0] will be created
  + resource "libvirt_domain" "vm_arch" {
      + name = "arch-1"
    }
Plan: 1 to add, 0 to change, 0 to destroy.
libvirt_domain.vm_arch[0]: Creating...
libvirt_domain.vm_arch[0]: Creation complete after 3s
Apply complete! Resources: 1 added, 0 changed, 0 destroyed.
"""


def _grid(text, status, tmp_path):
    html, err = render_jsx(
        "import { renderToStaticMarkup } from 'react-dom/server'\n"
        "import { RunGrid } from %s\n"
        "import { parseRun } from %s\n"
        "const text = process.argv[2], status = process.argv[3]\n"
        "const model = parseRun('terraform', text)\n"
        "process.stdout.write(renderToStaticMarkup("
        "  <RunGrid stages={[{engine:'terraform', model, status}]} status={status} />))\n"
        % (src("views", "RunViz.jsx"), src("runParse.js")),
        tmp_path, argv=(text, status))
    assert err is None, f"RunGrid threw:\n{err}"
    return html


def _empty_text(html):
    """The empty-state <text> element, located by its own attribute."""
    m = re.search(r'<text[^>]*dominant-baseline="middle"[^>]*>([^<]*)</text>', html)
    return m.group(0) if m else None


def test_a_finished_run_with_no_machines_does_not_say_waiting(tmp_path):
    # The report. The destroy succeeded; nothing was waiting for anything.
    el = _empty_text(_grid(EMPTY_DESTROY, "success", tmp_path))
    assert el, "the empty state did not render"
    assert "waiting" not in el, f"a finished run still says waiting: {el}"
    assert "no machines" in el


@pytest.mark.parametrize("status", ["failed", "canceled", "error"])
def test_a_run_that_ended_badly_also_stops_waiting(status, tmp_path):
    el = _empty_text(_grid(EMPTY_DESTROY, status, tmp_path))
    assert el and "waiting" not in el, f"{status} still says waiting: {el}"


@pytest.mark.parametrize("status", ["running", "queued", "pending"])
def test_a_run_still_going_does_say_waiting(status, tmp_path):
    # The other half: don't trade one wrong word for another. A run in flight
    # with no machines yet IS waiting for the first one.
    el = _empty_text(_grid(EMPTY_DESTROY, status, tmp_path))
    assert el and "waiting for the first machine" in el, \
        f"{status} should still be waiting: {el}"


def test_the_empty_state_sits_where_the_first_machine_would(tmp_path):
    """x is the machine node's x and y is the server icon's y.

    Checked against the real machine row in the SAME graphic rather than against
    numbers copied out of the source -- those would just restate the code.
    """
    empty = _empty_text(_grid(EMPTY_DESTROY, "success", tmp_path))
    assert empty
    ex = float(re.search(r'x="([\d.]+)"', empty).group(1))
    ey = float(re.search(r'y="([\d.]+)"', empty).group(1))

    filled = _grid(ONE_MACHINE, "success", tmp_path)
    # The machine node: the filled circle at the end of the branch from the icon.
    node = re.search(r'<circle cx="([\d.]+)" cy="([\d.]+)" r="4"', filled)
    assert node, "no machine node to compare against"
    # x only, across renders: the machine column's x does not depend on how many
    # header bands a run has.
    assert ex == float(node.group(1)), \
        f"empty text at x={ex} but a machine sits at x={node.group(1)}"

    # y must be compared WITHIN THE SAME RENDER. It was read off the filled
    # graphic, and the moment Terraform started drawing a column per component
    # that graphic grew a taller header, moved its icon, and failed a test about
    # the empty one. cy depends on the header height; the x above does not.
    icon = re.search(r'<rect x="31" y="([\d.]+)" width="30" height="28"',
                     _grid(EMPTY_DESTROY, "success", tmp_path))
    assert icon, "no server icon in the empty graphic to compare against"
    assert ey == float(icon.group(1)) + 14, \
        f"empty text at y={ey} is not level with the icon at y={icon.group(1)}+14"


def test_the_empty_state_is_not_painted_with_an_unknown_variable(tmp_path):
    el = _empty_text(_grid(EMPTY_DESTROY, "success", tmp_path))
    assert el
    fill = re.search(r'fill="([^"]*)"', el)
    assert fill, f"the empty state has no fill at all: {el}"
    value = fill.group(1)
    css = pathlib.Path(os.path.join(SRC, "styles.css")).read_text(encoding="utf-8")
    defined = set(re.findall(r"(--[a-z0-9-]+)\s*:", css))
    for m in re.finditer(r"var\((--[a-z0-9-]+)\s*(,)?", value):
        assert m.group(1) in defined or m.group(2), (
            f"fill uses var({m.group(1)}), which the stylesheet does not define, "
            "with no fallback -- SVG fill then falls back to BLACK")


def test_a_dot_tooltip_carries_its_text(tmp_path):
    # Guards the <title> content the legend points people at: every tooltip has
    # text, and at least one carries the step's own word. It does NOT pin the
    # multi-child-vs-template-string form -- a real browser renders both the same,
    # so there is nothing there for a user to see, and a mutation swapping one for
    # the other walks through this test by design rather than by oversight.
    html = _grid(ONE_MACHINE, "success", tmp_path)
    titles = re.findall(r"<title>([^<]*)</title>", html)
    assert titles, "no tooltips at all"
    assert all(t.strip() for t in titles), f"an empty tooltip: {titles}"
    assert any("created" in t for t in titles), \
        f"no tooltip carries the step's own word: {titles}"


def test_no_view_uses_a_css_variable_the_stylesheet_does_not_define():
    """The bug class, not just this bug.

    `var(--text-faint)` cost a legible label on one theme; `var(--border)` cost
    two panels their borders on both. Nothing warns: an unknown custom property
    is valid CSS until it is substituted, and then the property quietly becomes
    its initial value -- black for a fill, `none` for a border-style.
    """
    css = pathlib.Path(os.path.join(SRC, "styles.css")).read_text(encoding="utf-8")
    defined = set(re.findall(r"(--[a-z0-9-]+)\s*:", css))
    assert len(defined) > 10, "styles.css parsed to almost no variables"

    root = pathlib.Path(SRC)
    offenders = []
    for f in sorted(list(root.rglob("*.jsx")) + list(root.rglob("*.js"))):
        if "node_modules" in f.parts or "dist" in f.parts:
            continue
        txt = f.read_text(encoding="utf-8")
        for m in re.finditer(r"var\((--[a-z0-9-]+)\s*(,)?", txt):
            if m.group(1) in defined or m.group(2):
                continue
            line_start = txt.rfind("\n", 0, m.start()) + 1
            if txt[line_start:m.start()].lstrip().startswith(("//", "*")):
                continue        # prose in a comment, not a value
            offenders.append(
                f"{f.relative_to(root)}:{txt[:m.start()].count(chr(10)) + 1} "
                f"var({m.group(1)})")
    assert not offenders, (
        "undefined CSS variable with no fallback:\n  " + "\n  ".join(offenders))
