"""A Terraform step that failed drew eight green rows.

REPORTED against run #112 -- a build of eight VMs whose `terraform apply` ended
`exit code 1`, under a step card that said "Failed", over a graphic in which
nothing was red:

    "And why is it not getting to ansible and erroring on terraform but not
    showing any red on it"

Not getting to Ansible is correct -- the step failed and the pipeline stops.
The green is three separate faults, all of them the picture knowing less than
the log:

1. parseTerraform SET ONE GLOBAL FLAG AND NOTHING ELSE. `errored = true`, and
   not one resource was ever given `status: 'error'`. The grid has had a red
   for that status since it was written (TF_COLOR.error, a legend entry, a word)
   and it could not be reached from any log, however badly the apply went.
   Terraform names the resource two lines below the message, on the
   "  with <addr>," line, which nothing read.

2. THE RESOURCES THAT FAILED HAVE NO CELL OF THEIR OWN. Both failures in #112
   were base images -- libvirt_volume.base_ubuntu_lab and base_rocky_lab. Those
   addresses carry no [N], so MACHINE_ADDR rejects them and they are shared
   infrastructure, not a machine. Fixing (1) alone leaves run #112 fully green:
   the eight machines are each perfectly fine, and the two things that broke
   are not on the grid. A shared failure has to reach the machines it blocked.

3. "PLANNED" ON A STEP THAT IS OVER. ubuntu's and rocky's disks and domains
   never started, and sat in the pending grey that means "not yet" -- on a run
   that had already stopped. effectiveTasks() stopped telling exactly this lie
   about Ansible tasks; the Terraform cells still told it.

The fixture is run #112's own output, cut down but not altered.

Run: pytest tests/test_a_failed_terraform_step_is_red_on_the_machines_it_stopped.py
"""
import json

import pytest

from jsxrender import AVAILABLE, SKIP_REASON, render_jsx, src

pytestmark = pytest.mark.skipif(not AVAILABLE, reason=SKIP_REASON)

_TMP = [None]


@pytest.fixture(autouse=True)
def _tmp(tmp_path):
    _TMP[0] = tmp_path


# Run #112, cut to two groups: suse, which built, and ubuntu, whose base image
# timed out. Every line below is as terraform printed it.
RUN_112 = """\
  # libvirt_cloudinit_disk.ci_ubuntu_lab[0] will be created
  + resource "libvirt_cloudinit_disk" "ci_ubuntu_lab" {
      + name      = "ubuntu-lab-1-ci.iso"
    }
  # libvirt_volume.disk_ubuntu_lab[0] will be created
  + resource "libvirt_volume" "disk_ubuntu_lab" {
      + name           = "ubuntu-lab-1.qcow2"
    }
  # libvirt_domain.vm_ubuntu_lab[0] will be created
  + resource "libvirt_domain" "vm_ubuntu_lab" {
      + name        = "ubuntu-lab-1"
    }
  # libvirt_volume.base_ubuntu_lab will be created
  + resource "libvirt_volume" "base_ubuntu_lab" {
      + name   = "ubuntu-lab-base.qcow2"
    }
  # libvirt_cloudinit_disk.ci_suse_lab[0] will be created
  + resource "libvirt_cloudinit_disk" "ci_suse_lab" {
      + name      = "suse-lab-1-ci.iso"
    }
  # libvirt_volume.disk_suse_lab[0] will be created
  + resource "libvirt_volume" "disk_suse_lab" {
      + name           = "suse-lab-1.qcow2"
    }
  # libvirt_domain.vm_suse_lab[0] will be created
  + resource "libvirt_domain" "vm_suse_lab" {
      + name        = "suse-lab-1"
    }
  # libvirt_volume.base_suse_lab will be created
  + resource "libvirt_volume" "base_suse_lab" {
      + name   = "suse-lab-base.qcow2"
    }
Plan: 28 to add, 0 to change, 0 to destroy.
libvirt_volume.base_ubuntu_lab: Creating...
libvirt_volume.base_suse_lab: Creating...
libvirt_cloudinit_disk.ci_ubuntu_lab[0]: Creating...
libvirt_cloudinit_disk.ci_suse_lab[0]: Creating...
libvirt_volume.base_ubuntu_lab: Still creating... [23m0s elapsed]
libvirt_volume.base_suse_lab: Creation complete after 12m49s [id=/var/lib/libvirt/images/suse-lab-base.qcow2]
libvirt_cloudinit_disk.ci_ubuntu_lab[0]: Creation complete after 23m2s [id=/var/lib/libvirt/images/ubuntu-lab-1-ci.iso;a2d5404d]
libvirt_cloudinit_disk.ci_suse_lab[0]: Creation complete after 23m3s [id=/var/lib/libvirt/images/suse-lab-1-ci.iso;63eadeff]
libvirt_volume.disk_suse_lab[0]: Creation complete after 3s [id=/var/lib/libvirt/images/suse-lab-1.qcow2]
libvirt_domain.vm_suse_lab[0]: Creating...
libvirt_domain.vm_suse_lab[0]: Creation complete after 26s [id=2e8a4c0c-ca61-4860-b154-1c51e8cb3333]

Error: context deadline exceeded

  with libvirt_volume.base_ubuntu_lab,
  on main.tf line 17, in resource "libvirt_volume" "base_ubuntu_lab":
  17: resource "libvirt_volume" "base_ubuntu_lab" {

"""


def _model(log):
    """parseTerraform's model for a log, as plain data."""
    out, err = render_jsx(
        "import { parseTerraform } from %s\n"
        "process.stdout.write(JSON.stringify(parseTerraform(process.argv[2])))\n"
        % src("runParse.js"), _TMP[0], argv=(log,))
    assert err is None, f"parseTerraform threw:\n{err}"
    return json.loads(out)


def _cells(log, status="failed"):
    """{machine: {component: word}} and {machine: {component: status}} from runGrid."""
    out, err = render_jsx(
        "import { parseTerraform } from %s\n"
        "import { runGrid } from %s\n"
        "const model = parseTerraform(process.argv[2])\n"
        "const g = runGrid([{ engine: 'terraform', status: process.argv[3], model }])\n"
        "const words = {}, states = {}, details = {}\n"
        "for (const r of g.rows) {\n"
        "  words[r.name] = {}; states[r.name] = {}; details[r.name] = {}\n"
        "  r.cells.forEach((c, i) => { words[r.name][g.cols[i].label] = c.word;"
        "    states[r.name][g.cols[i].label] = c.status;"
        "    details[r.name][g.cols[i].label] = c.detail })\n"
        "}\n"
        "process.stdout.write(JSON.stringify({ words, states, details }))\n"
        % (src("runParse.js"), src("fleet.js")), _TMP[0], argv=(log, status))
    assert err is None, f"runGrid threw:\n{err}"
    return json.loads(out)


def test_the_resource_terraform_named_is_marked_failed():
    """The "  with <addr>," line is what says WHICH resource broke."""
    m = _model(RUN_112)
    assert m["errored"] is True
    base = m["resources"]["libvirt_volume.base_ubuntu_lab"]
    assert base["status"] == "error", (
        "the resource terraform named under 'Error:' is still not marked failed; "
        "a global errored flag colours nothing")
    assert base["error"] == "context deadline exceeded"
    # And the error is reported as a list, so a failure belonging to no machine
    # (a network, a pool) can still be shown somewhere.
    assert {"message": "context deadline exceeded",
            "addr": "libvirt_volume.base_ubuntu_lab"} in m["errors"]


def test_a_resource_that_finished_is_not_dragged_down_with_it():
    """Only the named resource fails. The other base image built fine."""
    m = _model(RUN_112)
    assert m["resources"]["libvirt_volume.base_suse_lab"]["status"] == "complete"


def test_a_warning_does_not_mark_its_resource_failed():
    """A Warning block has the same "  with <addr>," shape as an Error block.

    This only bites when an error block carries NO address of its own -- a
    provider-level failure, which many are. Its message is then still pending
    when the next Warning's "  with" line arrives, and without a branch that
    drops it on `Warning:`, a perfectly healthy resource goes red with someone
    else's error on it.

    The first draft of this test appended the warning after an error that DID
    name a resource, so the message had already been consumed and the test
    passed with the guard deleted. It proved nothing.
    """
    log = (RUN_112.split("\nError:")[0]
           + "\nError: Provider produced inconsistent final plan\n"
             "\nWarning: Deprecated attribute\n\n"
             "  with libvirt_volume.base_suse_lab,\n"
             "  on main.tf line 40, in resource \"libvirt_volume\" \"base_suse_lab\":\n")
    m = _model(log)
    assert m["resources"]["libvirt_volume.base_suse_lab"]["status"] == "complete", (
        "a warning claimed the un-addressed error above it and turned a "
        "healthy volume red")
    # The error itself is still recorded -- it just belongs to no resource.
    assert m["errors"][-1] == {
        "message": "Provider produced inconsistent final plan", "addr": None}


def test_a_failed_base_image_turns_its_own_machines_red():
    """The failure was shared infrastructure; the damage is to its machines.

    base_ubuntu_lab has no cell of its own, so if it does not reach
    ubuntu-lab-1 the graphic stays green under a step card that says Failed --
    which is exactly what run #112 drew.
    """
    g = _cells(RUN_112)
    assert g["states"]["ubuntu-lab-1"]["disk"] == "error", (
        "ubuntu-lab-1's disk is still not red: its base image failed and the "
        "disk was never created")
    assert g["states"]["ubuntu-lab-1"]["machine"] == "error"
    assert g["words"]["ubuntu-lab-1"]["disk"] == "blocked"
    # And it says WHAT blocked it -- the resource that actually failed, by name,
    # with terraform's own message. "error" on its own sends you back to the log.
    assert g["details"]["ubuntu-lab-1"]["disk"] == (
        "libvirt_volume.base_ubuntu_lab failed: context deadline exceeded")


def test_what_did_get_built_stays_green():
    """A blocked group must not spread. suse built; so did ubuntu's cloud-init."""
    g = _cells(RUN_112)
    for comp in ("cloud-init", "disk", "machine"):
        assert g["states"]["suse-lab-1"][comp] == "complete", (
            f"suse-lab-1's {comp} built and must not be coloured by ubuntu's failure")
    assert g["states"]["ubuntu-lab-1"]["cloud-init"] == "complete", (
        "ubuntu-lab-1's cloud-init ISO completed in 23m2s -- only what came "
        "after the base image is blocked")


# A failure that blocks NO group: the network is shared but carries no group
# suffix, so blockedGroups() cannot reach ubuntu-lab-1 and the cells it left
# unstarted are only caught by the "this step is over" rule. Without a fixture
# like this one, that rule can be deleted and RUN_112 still comes out right --
# its pending cells are all claimed by the blocked-group rule instead.
NETWORK_FAILED = RUN_112.split("\nError:")[0] + """
Error: error creating libvirt network: network is already in use

  with libvirt_network.homelab,
  on main.tf line 4, in resource "libvirt_network" "homelab":
  4: resource "libvirt_network" "homelab" {

"""


def test_nothing_still_reads_planned_once_the_step_is_over():
    """"Planned" on a finished step means "still to come", and nothing is."""
    for name, log in (("base image", RUN_112), ("network", NETWORK_FAILED)):
        g = _cells(log)
        still = [(h, c) for h, row in g["words"].items()
                 for c, w in row.items() if w == "planned"]
        assert not still, (
            f"{name} failure: a step that has ended still shows cells as "
            f"planned: {still}")


def test_a_component_the_step_never_reached_says_so():
    """Not merely "not planned" -- it has to say which it is.

    ubuntu-lab-1's domain never started and nothing shared to its group failed,
    so there is no blocker to name. The honest word is that it did not run.
    """
    g = _cells(NETWORK_FAILED)
    assert g["states"]["ubuntu-lab-1"]["machine"] == "notrun", (
        "a component the failed step never reached is not 'planned' and not "
        "'error' -- it never ran")
    assert g["words"]["ubuntu-lab-1"]["machine"] == "didn\u2019t run"


def test_a_step_still_running_keeps_saying_planned():
    """The converse. Mid-run, a resource that has not started IS still to come.

    Without this the fix would just rename the pending state and lose the
    distinction it was added to draw.
    """
    g = _cells(RUN_112.split("\nError:")[0], status="running")
    assert g["words"]["ubuntu-lab-1"]["machine"] == "planned", (
        "a run still in flight must keep saying planned for what has not started")


def test_the_red_reaches_the_drawn_graphic():
    """Through RunGrid to the SVG -- the model being right is not the picture."""
    out, err = render_jsx(
        "import { renderToStaticMarkup } from 'react-dom/server'\n"
        "import { parseTerraform } from %s\n"
        "import { RunGrid } from %s\n"
        "const model = parseTerraform(process.argv[2])\n"
        "process.stdout.write(renderToStaticMarkup(\n"
        "  <RunGrid stages={[{ engine: 'terraform', status: 'failed', model }]}\n"
        "           selectedIndex={0} status='failed' />))\n"
        % (src("runParse.js"), src("views", "RunViz.jsx")),
        _TMP[0], argv=(RUN_112,))
    assert err is None, f"RunGrid threw:\n{err}"
    assert 'var(--err,#e5534b)' in out, (
        "the failed step drew no red dot at all -- the complaint, exactly")
    assert "disk: blocked (libvirt_volume.base_ubuntu_lab failed: " \
           "context deadline exceeded)" in out, (
        "hovering the red dot does not say what failed")
