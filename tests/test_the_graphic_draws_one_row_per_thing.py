"""The run graphic invented machines and hid the one that was holding it up.

TWO REPORTS, one cause: the rows were built from whatever string a step
happened to know, not from the resources themselves.

1. "Went to run the original pipeline and 12 VMs are being provisioned not 8"

   Eight machines, twelve rows. Four of them were named after cloud-init ISOs:
   rocky-lab-1-ci.iso, rocky-lab-2-ci.iso, ubuntu-lab-1-ci.iso,
   ubuntu-lab-2-ci.iso. machinesOf() named a machine after ANY component that
   had a name when the domain resource had none, and a cloud-init disk's name
   is a filename. Rocky and ubuntu were exactly the groups whose VMs had never
   been built, so the destroy step had only their ISOs to work with and
   labelled them accordingly; the apply step knew them as rocky-lab-1. The
   fleet dedupes by label, so each one became two rows.

2. "This isn't being reflected" — the step panel listing SHARED INFRASTRUCTURE
   with base_rocky_lab still building, beside a graphic with no sign of it.

   A base image is a resource with its own lifecycle and it is routinely the
   slowest thing in a run. It has no [N], so it is not a machine and had no row
   and no column. A build standing still for ten minutes on an image that is
   downloading looked like a build standing still for no reason.

Rows are reconciled on IDENTITY now -- a machine is its group and index, a
shared resource is its address -- and labels are only what gets drawn.

Run: pytest tests/test_the_graphic_draws_one_row_per_thing.py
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


def _plan(kind, res, name):
    return ['  # %s.%s will be created' % (kind, res),
            '  + resource "%s" "%s" {' % (kind, res),
            '      + name = "%s"' % name, '    }']


def _group(slug, pretty, n=2):
    out = _plan("libvirt_volume", "base_" + slug, pretty + "-base.qcow2")
    for i in range(n):
        out += _plan("libvirt_cloudinit_disk", "ci_%s[%d]" % (slug, i),
                     "%s-%d-ci.iso" % (pretty, i + 1))
        out += _plan("libvirt_volume", "disk_%s[%d]" % (slug, i),
                     "%s-%d.qcow2" % (pretty, i + 1))
        out += _plan("libvirt_domain", "vm_%s[%d]" % (slug, i),
                     "%s-%d" % (pretty, i + 1))
    return out


# Run #146 mid-flight: suse's base image is in, rocky's is still downloading.
APPLY = "\n".join(
    _group("rocky_lab", "rocky-lab") + _group("suse_lab", "suse-lab") + [
        "libvirt_volume.base_suse_lab: Creation complete after 1m15s [id=x]",
        "libvirt_volume.base_rocky_lab: Still creating... [5m40s elapsed]",
        "libvirt_cloudinit_disk.ci_rocky_lab[0]: Still creating... [5m40s elapsed]",
    ])

# The destroy that ran before it. Rocky's VMs never existed (their base image
# timed out in an earlier run), so only their ISOs were there to remove.
DESTROY = "\n".join(
    [l for i in (0, 1)
     for l in _plan("libvirt_cloudinit_disk", "ci_rocky_lab[%d]" % i,
                    "rocky-lab-%d-ci.iso" % (i + 1))]
    + ["libvirt_cloudinit_disk.ci_rocky_lab[%d]: Destruction complete after 0s" % i
       for i in (0, 1)])


def _grid(stages):
    out, err = render_jsx(
        "import { parseTerraform, parseAnsible } from %s\n"
        "import { runGrid } from %s\n"
        "const inp = JSON.parse(process.argv[2])\n"
        "const stages = inp.map((s) => ({ engine: s.engine, status: s.status,\n"
        "  model: s.log !== undefined ? parseTerraform(s.log)\n"
        "       : s.ansible !== undefined ? parseAnsible(s.ansible) : s.model }))\n"
        "const g = runGrid(stages)\n"
        "process.stdout.write(JSON.stringify({\n"
        "  cols: g.cols.map((c) => c.label),\n"
        "  rows: g.rows.map((r) => ({ name: r.name,\n"
        "    cells: r.cells.map((c) => ({ word: c.word, status: c.status,\n"
        "                                 detail: c.detail })) })) }))\n"
        % (src("runParse.js"), src("fleet.js")),
        _TMP[0], argv=(json.dumps(stages),))
    assert err is None, f"runGrid threw:\n{err}"
    return json.loads(out)


def _names(g):
    return [r["name"] for r in g["rows"]]


def _cell(g, row, col):
    i = g["cols"].index(col)
    return next(r for r in g["rows"] if r["name"] == row)["cells"][i]


# ------------------------------------------ a qcow2 is not a machine

def test_no_row_is_drawn_for_a_base_image():
    """Rows are MACHINES. Reported, in capitals: "WHY IS THIS STILL SHOWING
    QCOWS? ... IT MAKES NO SENSE."

    Base images briefly had rows of their own, as an answer to the step panel
    listing SHARED INFRASTRUCTURE while the graphic showed nothing of it. That
    was the wrong answer: it put four disk files in a list of machines and made
    the header read "12 machine(s)" for eight machines. What the operator needs
    is on the machine that is held up, not beside it.
    """
    g = _grid([{"engine": "terraform", "status": "running", "log": APPLY}])
    assert not [n for n in _names(g) if n.endswith(".qcow2")], _names(g)
    assert sorted(_names(g)) == ["rocky-lab-1", "rocky-lab-2",
                                 "suse-lab-1", "suse-lab-2"], _names(g)


def test_the_header_counts_machines_and_the_drawing_agrees():
    """Reported, in capitals: "WHY DOES IT SAY 12 MACHINES? A QCOW IS NOT A
    MACHINE." Eight machines and four base images read as "12 machine(s)".

    Through RunGrid to the markup, because the model being right is not the
    picture: four machines, four drawn labels, header says four. The base image
    appears once -- in the tooltip of the machines it is holding up.
    """
    out, err = render_jsx(
        "import { renderToStaticMarkup } from 'react-dom/server'\n"
        "import { parseTerraform } from %s\n"
        "import { RunGrid } from %s\n"
        "const model = parseTerraform(process.argv[2])\n"
        "process.stdout.write(renderToStaticMarkup(\n"
        "  <RunGrid stages={[{ engine: 'terraform', status: 'running', model }]}\n"
        "           selectedIndex={0} status='running' />))\n"
        % (src("runParse.js"), src("views", "RunViz.jsx")),
        _TMP[0], argv=(APPLY,))
    assert err is None, f"RunGrid threw:\n{err}"
    assert "<b>4 machine(s) · 1 step(s)</b>" in out, (
        "the header is counting something that is not a machine: "
        + str(re.findall(r"<b>[^<]*</b>", out)))
    drawn = sorted(re.findall(r"<text[^>]*ui-monospace[^>]*>([^<]*)</text>", out))
    assert drawn == ["rocky-lab-1", "rocky-lab-2", "suse-lab-1", "suse-lab-2"], drawn
    assert out.count("rocky-lab-base.qcow2") and all(
        "waiting for rocky-lab-base.qcow2" in out[m.start() - 60:m.end()]
        for m in re.finditer(r"rocky-lab-base\.qcow2", out)), (
        "the base image is drawn as something other than a machine's reason for waiting")


def test_a_machine_says_which_base_image_it_is_waiting_for():
    """The original complaint, answered where it belongs.

    rocky's base image is still downloading and suse's is in. A build standing
    still for ten minutes has to say why, on the machine standing still.
    """
    g = _grid([{"engine": "terraform", "status": "running", "log": APPLY}])
    c = _cell(g, "rocky-lab-1", "disk")
    assert "waiting for rocky-lab-base.qcow2" in c["detail"], c
    assert "5m40s" in c["detail"], f"it does not say how long: {c['detail']}"


def test_a_machine_whose_base_image_is_ready_says_nothing_about_it():
    """Only the ones actually held up. Otherwise it is noise on every row."""
    g = _grid([{"engine": "terraform", "status": "running", "log": APPLY}])
    assert "waiting for" not in _cell(g, "suse-lab-1", "disk")["detail"]


def test_a_failure_still_wins_over_something_merely_slow():
    """Failure is the more important thing to say, and must not be replaced.

    This needs a group with TWO shared resources, one failed and one still
    going -- SLEP's generator emits exactly one per group (the base image), so
    the state only arises in a hand-edited main.tf, which the IDE invites. Here
    the base image has failed while a network the operator added is still
    coming up. The machine says it is blocked, not that it is waiting.
    """
    log = APPLY + "\n".join(
        _plan("libvirt_network", "net_rocky_lab", "rocky-lab-net") + [
            "libvirt_network.net_rocky_lab: Still creating... [10s elapsed]",
            "",
            "Error: context deadline exceeded",
            "",
            "  with libvirt_volume.base_rocky_lab,",
            '  on main.tf line 17, in resource "libvirt_volume" "base_rocky_lab" {',
            "",
        ])
    g = _grid([{"engine": "terraform", "status": "failed", "log": log}])
    c = _cell(g, "rocky-lab-1", "disk")
    assert c["word"] == "blocked", c
    assert "failed" in c["detail"] and "waiting for" not in c["detail"], c


# --------------------------------------------------- one machine, one row

def test_eight_machines_draw_eight_rows():
    """THE REPORT. Two steps, one of which knows a group only by its ISOs."""
    g = _grid([{"engine": "terraform", "status": "success", "log": DESTROY},
               {"engine": "terraform", "status": "failed", "log": APPLY}])
    machines = [n for n in _names(g) if not n.endswith("base.qcow2")]
    assert machines == ["rocky-lab-1", "rocky-lab-2",
                        "suse-lab-1", "suse-lab-2"], machines


def test_no_row_is_ever_named_after_an_iso():
    g = _grid([{"engine": "terraform", "status": "success", "log": DESTROY},
               {"engine": "terraform", "status": "failed", "log": APPLY}])
    assert not [n for n in _names(g) if n.endswith("-ci.iso")], (
        "a cloud-init ISO is being drawn as though it were a machine")


def test_the_real_name_wins_even_when_only_one_step_knows_it():
    """Order must not decide it: the domain's name wins from either side.

    The Ansible columns match hosts by this name, so a row left under a
    derived label would stop lining up with the play that configures it.
    """
    for stages in ([DESTROY, APPLY], [APPLY, DESTROY]):
        g = _grid([{"engine": "terraform", "status": "success", "log": l}
                   for l in stages])
        assert "rocky-lab-1" in _names(g), stages.index(APPLY)


def test_a_machine_with_no_name_anywhere_still_gets_one_stable_row():
    """Hand-written terraform need not name its domains."""
    log = "\n".join([
        "libvirt_domain.vm_web[0]: Creating...",
        "libvirt_cloudinit_disk.ci_web[0]: Creation complete after 1s [id=x]"])
    g = _grid([{"engine": "terraform", "status": "running", "log": log},
               {"engine": "terraform", "status": "running", "log": log}])
    assert len(g["rows"]) == 1, _names(g)
    assert not g["rows"][0]["name"].endswith(".iso")


# --------------------------------------------------------- no regressions

# REAL ansible output. The first version of the test below hand-built a model
# with `hostTasks` set and `hosts` empty -- and namesOf() reads `hosts`, so it
# produced NO host names, no row was ever created for one, and the merge it
# claimed to check was never exercised. It passed while the shipped graphic drew
# every machine twice. Parsed output cannot be wrong about its own shape.
ANSIBLE_LOG = """PLAY [Configure the lab] *******************************************************

TASK [Gathering Facts] *********************************************************
ok: [rocky-lab-1]
ok: [rocky-lab-2]

TASK [Ping the host] ***********************************************************
ok: [rocky-lab-1]
ok: [rocky-lab-2]

PLAY RECAP *********************************************************************
rocky-lab-1                : ok=2    changed=0    unreachable=0    failed=0
rocky-lab-2                : ok=2    changed=0    unreachable=0    failed=0
"""


def test_ansible_hosts_land_on_the_machine_terraform_built():
    """THE SECOND REPORT: "now it's doing 20 machines".

    Eight machines drawn twice -- once from the build, once from the play that
    configured them -- because machines were keyed by identity and hosts by
    name, two namespaces that could never meet.
    """
    g = _grid([
        {"engine": "terraform", "status": "success", "log": APPLY},
        {"engine": "ansible", "status": "success", "ansible": ANSIBLE_LOG},
    ])
    for host in ("rocky-lab-1", "rocky-lab-2"):
        assert _names(g).count(host) == 1, (
            f"{host} is drawn twice: once as the machine Terraform built and "
            f"once as the host Ansible configured. {_names(g)}")
    # And the Ansible column really is on that one row, not on a second one.
    assert _cell(g, "rocky-lab-1", "Ping the host")["status"] == "ok"
    # The machine columns are on the SAME row. "notrun" rather than "planned"
    # because that Terraform step has ENDED and the domain never completed --
    # the rule that stops a finished step saying "not yet". Asserting "planned"
    # here was my mistake, not the code's.
    assert _cell(g, "rocky-lab-1", "machine")["status"] == "notrun"
    assert _cell(g, "rocky-lab-1", "cloud-init")["status"] == "notrun"


def test_a_host_ansible_knows_but_terraform_never_built_still_gets_a_row():
    """The merge must not swallow hosts that have no machine of their own."""
    g = _grid([
        {"engine": "terraform", "status": "success", "log": APPLY},
        {"engine": "ansible", "status": "success",
         "ansible": ANSIBLE_LOG.replace("rocky-lab-1", "bare-metal-7")},
    ])
    assert "bare-metal-7" in _names(g), _names(g)


# ------------------------- what a row is called when the VM was never built

#: The destroy the operator asked about: six VMs removed, and rocky's two
#: cloud-init ISOs with nothing else, because run #175 died on rocky's base
#: image before any rocky disk or domain existed.
def _destroyed(kind, res, name):
    return ['  # %s.%s will be destroyed' % (kind, res),
            '  - resource "%s" "%s" {' % (kind, res),
            '      - name = "%s" -> null' % name, '    }']


DESTROY_175 = "\n".join(
    [l for i in (0, 1)
     for l in _destroyed("libvirt_cloudinit_disk", "ci_rocky_lab[%d]" % i,
                         "rocky-lab-%d-ci.iso" % (i + 1))]
    + [l for g in ("arch", "suse") for i in (0, 1) for l in
       (_destroyed("libvirt_cloudinit_disk", "ci_%s_lab[%d]" % (g, i),
                   "%s-lab-%d-ci.iso" % (g, i + 1))
        + _destroyed("libvirt_domain", "vm_%s_lab[%d]" % (g, i),
                     "%s-lab-%d" % (g, i + 1)))])


def test_a_vm_that_only_left_an_iso_is_still_called_by_its_name():
    """Reported: "Why does the destroy look like this" -- six rows of hostnames
    and two reading "rocky_lab #1", the internal terraform slug.

    Those two VMs never existed, so the only thing to destroy was their
    cloud-init ISO, and naming a machine after its ISO is the mistake that drew
    twelve rows for eight machines. But the hostname is IN the filename: SLEP
    writes it as "<hostname>-ci.iso", so rocky-lab-1-ci.iso is rocky-lab-1."""
    g = _grid([{"engine": "terraform", "status": "success", "log": DESTROY_175}])
    assert sorted(_names(g)) == ["arch-lab-1", "arch-lab-2", "rocky-lab-1",
                                 "rocky-lab-2", "suse-lab-1", "suse-lab-2"], _names(g)


def test_the_iso_filename_is_never_the_row_label():
    """The twelve-rows bug, which this must not reintroduce: the LABEL is the
    hostname, never the filename."""
    g = _grid([{"engine": "terraform", "status": "success", "log": DESTROY_175}])
    assert not [n for n in _names(g) if n.endswith(".iso")], _names(g)


def test_a_name_is_only_read_out_of_something_shaped_like_an_iso():
    """The guard. Without the -ci.iso suffix there is no known format to read,
    and stripping a suffix off an arbitrary filename is how the label became a
    filename in the first place."""
    log = "\n".join(_destroyed("libvirt_cloudinit_disk", "ci_rocky_lab[0]",
                               "rocky-lab-seed.img"))
    assert _names(_grid([{"engine": "terraform", "status": "success", "log": log}])) \
        == ["rocky-lab #1"], _names(_grid([{"engine": "terraform", "status": "success", "log": log}]))


def test_the_last_resort_label_is_not_an_internal_slug():
    """"rocky_lab #1" put terraform's own identifier on screen next to six real
    hostnames. If there is nothing to read a name from, at least spell it the way
    every other row is spelled."""
    log = "\n".join(_destroyed("libvirt_cloudinit_disk", "ci_rocky_lab[0]",
                               "rocky-lab-seed.img"))
    assert "_" not in _names(_grid([{"engine": "terraform", "status": "success",
                                     "log": log}]))[0]
