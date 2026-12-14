"""A crash in one view must cost you that view, not the whole console.

REPORTED TWICE, and both times the console was not broken -- one view was:
"The update killed the slep UI again", and then, after the cache fix,
"you didn't fix slep ui when trying to view runs".

REACT 18 UNMOUNTS THE ENTIRE TREE when a render throws and nothing catches it.
SLEP had no error boundary anywhere, in any file. So an exception in any view
left an empty #root: no rail, no navigation, no message, just the themed
background. Three consequences, all of them bad:

  * every crash looks identical, and looks like the whole product is down,
  * the operator cannot navigate away from the broken page,
  * NOBODY CAN SEE WHAT THREW. Not from the screen, and not from a bug report
    either -- there is nothing to copy. Two rounds of this were spent
    reproducing a crash that the page itself could have named.

The routed view now renders inside ViewBoundary: a throw costs that one view,
says what happened, attaches the error and component stack to a copy button, and
leaves the rail usable.

Verified in Chromium with a component that throws: the shell survives, the
heading reads "This view stopped", the real message is on the page, and both
Copy details and Reload are present.
"""
import re
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parents[1] / "webgui" / "frontend" / "src"
BOUND = (SRC / "ViewBoundary.jsx").read_text(encoding="utf-8")
APP = (SRC / "App.jsx").read_text(encoding="utf-8")


def test_a_boundary_exists_at_all():
    """The whole fault was that there was none."""
    assert "getDerivedStateFromError" in BOUND
    assert "componentDidCatch" in BOUND


def test_the_routed_view_is_inside_it():
    assert "<ViewBoundary" in APP and "</ViewBoundary>" in APP
    i, j = APP.index("<ViewBoundary"), APP.index("</ViewBoundary>")
    wrapped = APP[i:j]
    # Everything the switch can render has to be inside, including the run log --
    # the view this was reported against.
    for view in ("<RunLog", "<Runs ", "<Schedules", "<Pipelines"):
        assert view in wrapped, f"{view} renders outside the boundary"
    # ...and nothing the switch renders may appear BEFORE the boundary opens,
    # which is what "outside" actually looks like when someone moves a view out.
    before = APP[:i]
    for view in ("<RunLog", "<Runs ", "<Schedules", "<Pipelines"):
        assert view not in before, f"{view} is rendered before the boundary opens"


def test_it_resets_on_navigation():
    """Without a key, one crash leaves the panel up for every view visited after
    it -- which looks exactly like the whole console being broken, the thing this
    exists to stop."""
    # The whole LINE, not a [^}]* group: the key contains `${runId}`, so a lazy
    # group stops at that nested brace and sees almost nothing. That mistake was
    # made three times in one day in this repo's tests -- on FileResponse(...),
    # on app.mount("/assets", str(...)), and here -- and each time it reported
    # correct code as broken or let a mutation live. Match statements, not
    # fragments, whenever the thing being matched can nest its own delimiter.
    line = next((l for l in APP.splitlines() if "<ViewBoundary" in l and "key=" in l), "")
    assert line, "the boundary is not keyed"
    assert "runId" in line and "view" in line, line


def test_the_error_is_shown_not_swallowed():
    """A boundary that renders a bare apology is only marginally better than a
    blank page: it still cannot be reported.

    Checks the RENDERED element, not merely that the string appears somewhere in
    the file -- `detail` mentions err.message too, so a file-wide search passes
    even when the page shows "Something went wrong." (It did.)"""
    m = re.search(r'<code[^>]*>\s*\{([^<]*)\}\s*</code>', BOUND, re.S)
    assert m, "the error is not rendered in a code element any more"
    shown = m.group(1)
    assert "err" in shown and "message" in shown, shown
    assert "componentStack" in BOUND


def test_the_detail_can_be_copied():
    """So the operator can send it. Two rounds were spent reproducing a crash
    nobody could read."""
    assert "CopyButton" in BOUND
    m = re.search(r"const detail = \[(.*?)\]\.join", BOUND, re.S)
    assert m, "there is no assembled detail to copy"
    body = m.group(1)
    for want in ("view:", "build:", "error:", "component stack"):
        assert want in body, want


def test_it_says_the_platform_is_still_running():
    """A blank console reads as "everything is down". It is a page fault, and the
    runs on the fleet are untouched -- say so, or the next step is someone
    restarting things that were fine."""
    assert "rest of the console still works" in BOUND
    assert "this is the page, not" in BOUND


def test_the_boundary_is_a_class():
    """Hooks cannot catch render errors; only a class component can. A function
    component with a try/catch would compile, do nothing, and look like a fix."""
    assert re.search(r"class ViewBoundary extends React\.Component", BOUND)
