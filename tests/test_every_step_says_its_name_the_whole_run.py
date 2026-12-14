"""The Ansible step had no name on the graphic until it had run several tasks.

    "Why aren't all the step showing? There's nothing for ansible yet"
    "Now it's showing but it should show from the start"

A step's name was drawn as a band over its columns ONLY when it spanned more
than one -- on the reasoning that a one-column step is named by its own angled
column label. True for Inventory and Enroll, whose column label IS the step
name. False for Ansible, whose columns are TASK names: with one task parsed the
graphic showed a column reading "Find a usable Python, ins…" and said "Ansible"
nowhere at all. The step had already run that task on six machines.

So the band is drawn when the step's columns do not already carry its name,
rather than when it happens to be wide. A one-column band is ~24px, which
truncates "Ansible" to "Ans…", so a band may also use the title-row space of a
neighbour that draws no band of its own -- bounded by the nearest neighbour that
does, and taken symmetrically, since the title is centre-anchored.

Run: pytest tests/test_every_step_says_its_name_the_whole_run.py
"""
import json
import re

import pytest

from jsxrender import AVAILABLE, SKIP_REASON, render_jsx, src

pytestmark = pytest.mark.skipif(not AVAILABLE, reason=SKIP_REASON)

_TMP = [None]


@pytest.fixture(autouse=True)
def _tmp(tmp_path):
    _TMP[0] = tmp_path


def _tf(*slugs):
    out = []
    for s in slugs:
        for i in (0, 1):
            for kind, res, nm in (
                    ("libvirt_cloudinit_disk", "ci_%s" % s, "%s-%d-ci.iso" % (s, i + 1)),
                    ("libvirt_volume", "disk_%s" % s, "%s-%d.qcow2" % (s, i + 1)),
                    ("libvirt_domain", "vm_%s" % s, "%s-%d" % (s, i + 1))):
                out += ['  # %s.%s[%d] will be created' % (kind, res, i),
                        '  + resource "%s" "%s" {' % (kind, res),
                        '      + name = "%s"' % nm, '    }']
    return "\n".join(out)


TF = _tf("arch_lab", "rocky_lab")

#: One task parsed -- the moment that was reported. The column is named after
#: the task, so nothing else on the graphic can say which step it belongs to.
ONE_TASK = """PLAY [all] *********************************************************************

TASK [Find a usable Python, installing one if the image has none] **************
ok: [arch-lab-1]
"""

FOUR_TASKS = ONE_TASK + "".join("""
TASK [%s] **********************************************************************
ok: [arch-lab-1]
""" % t for t in ("Say what each host ended up with", "Gathering Facts", "Ping the host"))


def _render(stages, selected=3):
    out, err = render_jsx(
        "import { renderToStaticMarkup } from 'react-dom/server'\n"
        "import { parseTerraform, parseAnsible } from %s\n"
        "import { RunGrid } from %s\n"
        "const inp = JSON.parse(process.argv[2])\n"
        "const stages = inp.map((s) => ({ engine: s.engine, status: s.status,\n"
        "  model: s.log !== undefined ? parseTerraform(s.log)\n"
        "       : s.ansible !== undefined ? parseAnsible(s.ansible) : s.model }))\n"
        "process.stdout.write(renderToStaticMarkup(\n"
        "  <RunGrid stages={stages} selectedIndex={%d} status='running' />))\n"
        % (src("runParse.js"), src("views", "RunViz.jsx"), selected),
        _TMP[0], argv=(json.dumps(stages),))
    assert err is None, f"RunGrid threw:\n{err}"
    return out


def _texts(html):
    return [t for t in re.findall(r"<text[^>]*>([^<]*)", html) if t]


def _pipeline(ansible_log):
    """The saved sysible-virt pipeline: destroy, apply, inventory, ansible, enroll."""
    return [{"engine": "terraform", "status": "success", "log": TF},
            {"engine": "terraform", "status": "success", "log": TF},
            {"engine": "inventory", "status": "success", "model": None},
            {"engine": "ansible", "status": "running", "ansible": ansible_log},
            {"engine": "enroll", "status": "pending", "model": None}]


# ------------------------------------------------- named from the start

@pytest.mark.parametrize("phase,log", [
    ("before it has run anything", ""),
    ("after ONE task -- the reported case", ONE_TASK),
    ("once it has several", FOUR_TASKS),
])
def test_the_ansible_step_says_its_name_at_every_point_in_the_run(phase, log):
    """"it should show from the start". Not once it is wide enough."""
    assert "Ansible" in _texts(_render(_pipeline(log))), phase


@pytest.mark.parametrize("log", ["", ONE_TASK, FOUR_TASKS])
def test_every_step_in_the_pipeline_is_named(log):
    """Five steps, five names, whatever the run has reached."""
    got = _texts(_render(_pipeline(log)))
    for want in ("Terraform 1", "Terraform 2", "Inventory", "Ansible", "Enroll"):
        assert want in got, (want, got)


def test_a_step_named_by_its_own_column_is_not_named_twice():
    """Why the band was suppressed in the first place: Inventory's column label
    IS "Inventory", and drawing the band too put two copies 24px apart."""
    got = _texts(_render(_pipeline(ONE_TASK)))
    for word in ("Inventory", "Enroll"):
        assert got.count(word) == 1, (word, got)


def test_the_task_name_is_still_shown(): 
    """The band names the step; the column still names the task. Replacing one
    with the other would trade a known complaint for its mirror image."""
    got = _texts(_render(_pipeline(ONE_TASK)))
    assert any(t.startswith("Find a usable Python") for t in got), got


# -------------------------------------------- the band stays in its lane

def test_a_narrow_band_borrows_room_only_from_an_unlabelled_neighbour():
    """A one-column band is ~24px and truncates "Ansible" to "Ans…". It may use
    the title-row space of a neighbour that draws no band -- but never of one
    that does, or two step names would overlap into each other.

    Here Terraform and Ansible are adjacent and BOTH want a band, so neither can
    borrow and both must truncate. That is the correct outcome: there is
    genuinely no room, and the full name stays on the tooltip."""
    tight = [{"engine": "terraform", "status": "success",
              "log": "\n".join(['  # libvirt_domain.vm_a[0] will be created',
                                '  + resource "libvirt_domain" "vm_a" {',
                                '      + name = "a-1"', '    }'])},
             {"engine": "ansible", "status": "running", "ansible": ONE_TASK}]
    got = _texts(_render(tight, selected=1))
    assert "Ansible" not in got, "borrowed room from a neighbour that needs its own"
    assert any(t.startswith("Ans") and t.endswith("…") for t in got), got
    assert any("<title>Ansible</title>" in _render(tight, selected=1) for _ in (0,)), (
        "the full name must still be on the tooltip")
