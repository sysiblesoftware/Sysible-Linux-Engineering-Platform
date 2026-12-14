"""The run graphic could not say which step a run was on.

REPORTED against a build of eight VMs: "This graphic isn't as defined as it
could be. I'm not sure what step it's on."

Four separate faults, all of them about the same thing -- the picture knew more
than it drew.

1. `busy` HAS BEEN COMPUTED PER CELL FOR AS LONG AS fleet.js HAS EXISTED AND WAS
   NEVER DRAWN. nodeState() returned it for whole-step columns; the per-column
   cells (a Terraform component, an Ansible task) did not even set it. So a step
   in progress and a step that finished having changed something were the same
   amber dot.

2. THE LEGEND SAID SO OUT LOUD: one swatch, labelled "changed / in progress".
   TF_COLOR['in-progress'] and HOST_COLOR.changed are both #e0a83b. Two states,
   one colour, by construction.

3. THE SELECTED STEP WAS MATCHED BY NAME (`g.group === selectedStep`). A
   pipeline that runs Terraform twice has two steps called "Terraform", so the
   one marker that says "you are looking at this step" lit up both.

4. AND BOTH BANDS READ "Terraform", over two identical sets of columns
   (cloud-init, disk, machine), with nothing to tell them apart.

Nothing anywhere said, in words, what was running.

Run: pytest tests/test_the_run_graphic_says_what_step_it_is_on.py
"""
import json

import pytest

from jsxrender import AVAILABLE, SKIP_REASON, render_jsx, src

pytestmark = pytest.mark.skipif(not AVAILABLE, reason=SKIP_REASON)


def _render(stages, selected_index=-1):
    """RunGrid as HTML, from hand-built stage models (no log parsing)."""
    html, err = render_jsx(
        "import { renderToStaticMarkup } from 'react-dom/server'\n"
        "import { RunGrid } from %s\n"
        "const stages = JSON.parse(process.argv[2])\n"
        "const sel = Number(process.argv[3])\n"
        "process.stdout.write(renderToStaticMarkup("
        "  <RunGrid stages={stages} selectedIndex={sel} status='running' />))\n"
        % src("views", "RunViz.jsx"),
        _TMP[0], argv=(json.dumps(stages), str(selected_index)))
    assert err is None, f"RunGrid threw:\n{err}"
    return html


_TMP = [None]


@pytest.fixture(autouse=True)
def _tmp(tmp_path):
    _TMP[0] = tmp_path


# The model shape is Terraform's own: resources keyed by ADDRESS, which is what
# machinesOf() groups into machines and compKind() reads the component from.
# Built by hand rather than parsed from a log, so a test says what state it
# means instead of hoping a sample log still produces it.
_ADDR = {"cloud-init": "libvirt_cloudinit_disk", "disk": "libvirt_volume",
         "machine": "libvirt_domain"}


def _tf(machines):
    """A terraform model from [(group, idx, {component: status})]."""
    res = {}
    for group, idx, comps in machines:
        for kind, status in comps.items():
            res[f"{_ADDR[kind]}.vm_{group}[{idx}]"] = {"status": status}
    return {"engine": "terraform", "status": "running", "model": {"resources": res}}


BUILDING = _tf([("web", 0, {"cloud-init": "complete", "disk": "in-progress"}),
                ("web", 1, {"cloud-init": "complete", "disk": "complete"})])
DONE = _tf([("web", 0, {"cloud-init": "complete", "disk": "complete"})])


# --- 1 + 2: running is drawn, and is not the same as changed ---------------

def test_a_step_in_progress_is_drawn_differently_from_one_that_changed():
    html = _render([BUILDING])
    assert "<animate" in html, (
        "nothing marks the cell that is running; `busy` is computed and thrown "
        "away, so in-progress and changed are the same amber dot")


def test_the_legend_no_longer_calls_them_the_same_thing():
    html = _render([BUILDING])
    assert "changed / in progress" not in html
    assert "running now" in html


def test_a_finished_run_pulses_nothing():
    assert "<animate" not in _render([DONE])


# --- the sentence ----------------------------------------------------------

def test_it_says_in_words_which_step_is_running():
    """The reported complaint, answered directly."""
    html = _render([BUILDING])
    assert "flow-now" in html
    assert "disk" in html


def test_it_claims_nothing_when_nothing_is_running():
    assert "flow-now" not in _render([DONE])


# --- 3 + 4: two steps of the same engine are told apart --------------------

def test_two_terraform_steps_are_numbered():
    html = _render([BUILDING, BUILDING])
    assert "Terraform 1" in html and "Terraform 2" in html


def test_a_single_step_is_not_numbered():
    """The common run must not grow noise to fix the uncommon one."""
    html = _render([BUILDING])
    assert "Terraform 1" not in html


def test_selecting_the_second_step_does_not_also_mark_the_first():
    """Matched by name, BOTH Terraform bands lit up at once."""
    import re
    html = _render([BUILDING, BUILDING], selected_index=1)
    bars = re.findall(r'<rect[^>]*fill="var\(--accent\)"', html)
    assert len(bars) == 1, f"{len(bars)} steps marked as selected, expected 1"


# --- the labels sit over the columns they name -----------------------------

def test_a_label_has_no_horizontal_drift_from_its_column():
    """REPORTED as "the graphic doesn't line up with the steps".

    Labels were drawn at -40 with textAnchor="start", so each one BEGAN at its
    column and ran up and to the RIGHT -- the words sat over the next column's
    dots. Anchoring the end on the column instead only moved the drift to the
    left, where a long task name reaches into the machine node.

    Any angle but vertical trades one ambiguity for another. At -90 there is no
    horizontal component to get wrong.
    """
    import re
    html = _render([BUILDING])
    rots = re.findall(r"rotate\((-?\d+)\s", html)
    assert rots, "no rotated labels at all"
    assert set(rots) == {"-90"}, f"labels are drawn at {set(rots)}, not vertical"


def test_the_labels_run_up_from_the_axis_not_down():
    """With rotate(-90) an END anchor sends the text DOWN over the dots."""
    import re
    html = _render([BUILDING])
    block = html[html.index("rotate(-90"):]
    before = html[:html.index("rotate(-90")]
    anchor = before.rfind('text-anchor="')
    assert before[anchor:anchor + 25].startswith('text-anchor="start"'), \
        "a vertical label anchored at the end runs down into the plot"
    assert block


def test_many_columns_still_get_labels():
    """A vertical label is one font-height wide, so it fits columns an angled
    one could not. The old cutoff hid EVERY label past 18 columns -- and a run
    with two Terraform steps and eleven tasks is 19."""
    wide = _tf([("web", i, {"cloud-init": "complete", "disk": "complete",
                            "machine": "complete"}) for i in range(2)])
    html = _render([wide] * 7)          # 21 columns
    assert "columns &mdash; hover" not in html and "columns — hover" not in html, \
        "the graphic dropped its labels instead of drawing them"
    assert "cloud-init" in html


def test_a_narrow_step_band_is_shortened_to_fit_its_columns():
    """Numbering a repeated step made the titles wider than the columns they
    sit over, and two neighbours ran together into "TerraformTerraform 2".

    THIS TEST FIRST CHECKED THAT THE TWO NAMES DID NOT CONCATENATE IN THE
    MARKUP, which they never would: SVG <text> elements stay separate however
    much they overlap on screen. Removing the fix left it green. It now checks
    the behaviour -- a title too wide for its band is shortened, and the full
    name stays on the tooltip.
    """
    import re
    html = _render([BUILDING, BUILDING])          # two 2-column Terraform bands
    drawn = re.findall(r"<text[^>]*text-anchor=\"middle\"[^>]*>([^<]*)<", html)
    assert drawn, "no band titles drawn at all"
    assert any("\u2026" in d for d in drawn), (
        f"a band title was drawn at full width over a 2-column group: {drawn}")
    # ...and nothing is lost: the whole name is still reachable.
    assert "Terraform 1" in html and "Terraform 2" in html


def test_a_wide_band_is_not_shortened_for_no_reason():
    """A step with room for its name must keep it."""
    import re
    wide = _tf([("web", 0, {"cloud-init": "complete", "disk": "complete",
                            "machine": "complete"})])
    html = _render([wide])
    drawn = re.findall(r"<text[^>]*text-anchor=\"middle\"[^>]*>([^<]*)<", html)
    assert "Terraform" in drawn, drawn
