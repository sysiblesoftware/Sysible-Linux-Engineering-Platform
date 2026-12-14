"""A dialog must not save something different from what it is displaying.

Reported as "SLEP isn't saving the found network. the network/pool should
homelab but says default".

THE MECHANISM, because it is invisible and will come back otherwise. A
controlled <select> whose `value` is not among its <option>s does not render
blank -- the browser paints the FIRST option, and React leaves the state alone
because onChange only fires when somebody picks something. So:

    saved network  = "default"      (what the record holds)
    host offers    = ["homelab"]    (what Refresh found)
    on screen      = "homelab"      (the first option)
    what Save sent = "default"      (the state, untouched)

The operator reads the screen, presses Save, and the record keeps the old value.
Nothing errors. Infrastructure.jsx already guarded against this -- `value={
list.some(x => x.name === cur) ? cur : ''}` -- and Hypervisors.jsx did not, which
is the whole bug.

Run: pytest apps/slep/tests/test_the_hypervisor_dialog_saves_what_it_shows.py
"""
import io
import os
import re

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
VIEWS = os.path.join(os.path.dirname(HERE), "webgui", "frontend", "src", "views")


def _src(name):
    return io.open(os.path.join(VIEWS, name), encoding="utf-8").read()


# Every <select> in these dialogs that is driven by a discovered list.
GUARDED = (
    ("Hypervisors.jsx", "nets", "network"),
    ("Hypervisors.jsx", "pools", "pool"),
)


@pytest.mark.parametrize("fname,listname,field", GUARDED)
def test_a_select_cannot_show_a_value_the_form_does_not_hold(fname, listname, field):
    """The guard, stated as the invariant rather than as a string match on one
    spelling: the select's value must be filtered through a membership test on
    the list that supplies its options."""
    src = _src(fname)
    pattern = re.compile(
        r"value=\{%s\.some\(\(?\w+\)? *=> *\w+\.name === %s\) *\? *%s *: *''\}"
        % (listname, field, field))
    assert pattern.search(src), (
        f"{fname}: the {field} select is not guarded, so it can paint one name "
        f"while the form holds another")


def test_the_refresh_adopts_the_only_candidate_the_host_has():
    """With one network on the host and a saved value that is not it, there is
    nothing to choose between -- and leaving the old value is how the save came
    to disagree with the screen."""
    src = _src("Hypervisors.jsx")
    assert "const adopt = (found, cur, setter)" in src, "nothing reconciles the lists"
    assert "if (found.length === 1) setter(found[0].name)" in src, \
        "a sole candidate is not adopted"
    for call in ("adopt(foundNets, network, setNetwork)", "adopt(foundPools, pool, setPool)"):
        assert call in src, f"the refresh does not reconcile: {call}"


def test_a_value_the_host_does_not_have_is_shown_as_such():
    """When there are several candidates and none matches, adopting one would be
    a guess. Saying so is not."""
    src = _src("Hypervisors.jsx")
    assert "not on this host" in src, \
        "a stale value is silently blank rather than explained"


def test_the_other_dialog_still_has_the_guard_it_always_had():
    """Infrastructure.jsx is where the correct pattern came from. If it ever
    loses it, the same bug reappears in the other half of the product."""
    src = _src("Infrastructure.jsx")
    assert re.search(r"value=\{list\.some\(\(x\) => x\.name === cur\) \? cur : ''\}", src), \
        "Infrastructure.jsx lost the membership guard"
