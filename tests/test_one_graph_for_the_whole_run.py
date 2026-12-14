"""One graph for the whole run, in each step's own words.

REPORTED against the run visualizer, with a screenshot of the Terraform step's
machine fan-out -- four machines branching off a server icon, two building, two
planned:

    "This graph should be applied to all steps in the pipeline and be unified"

It existed for exactly as long as Terraform was the step you were looking at. The
moment the sequence moved on to building an inventory, configuring the machines
and enrolling them, the four machines vanished and each later step drew something
of its own in its own shape -- a text line, a host grid, a row list.

So the fleet is computed from the WHOLE sequence and drawn once: the nodes stay
put from the first step to the last, and what changes as you select a step is what
each node SAYS. Asked which vocabulary to use, the operator chose each step's own
-- Terraform goes on saying created/building/planned, Ansible goes on saying
ok/changed/failed/unreachable -- so the legend follows the step rather than
flattening into one neutral set that would mean slightly the wrong thing in both.

The logic is a pure module with no imports (webgui/frontend/src/fleet.js) so it
can be tested without a browser. This project has no JavaScript test runner and
adding one to test a graph is the wrong trade, so these drive it with node, over
real parser output rather than hand-built models.

Run: pytest tests/test_one_graph_for_the_whole_run.py
"""
import io
import json
import os
import re
import shutil
import subprocess

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
SRC = os.path.join(os.path.dirname(HERE), "webgui", "frontend", "src")
FLEET = os.path.join(SRC, "fleet.js")
PARSE = os.path.join(SRC, "runParse.js")

pytestmark = pytest.mark.skipif(shutil.which("node") is None,
                                reason="node is not installed")

# Shaped exactly like terraform's own output, because the point is to exercise the
# real parser: two machines, one mid-build with a slow volume, one not started.
# Shaped exactly like terraform's own output, because the point is to exercise the
# real parser. FOUR machines, two of them mid-build and two not started -- and the
# later steps below know only two of them. That asymmetry is load-bearing: with a
# fleet every step already knew in full, "build the fleet from the whole sequence"
# and "build it from the selected step" produce the same list, and a test over it
# proves nothing. (It did: the mutation survived.)
TF_APPLY = """
Terraform will perform the following actions:

  # libvirt_domain.vm_arch[0] will be created
  + resource "libvirt_domain" "vm_arch" {
      + name = "arch-1"
    }

  # libvirt_volume.disk_arch[0] will be created
  + resource "libvirt_volume" "disk_arch" {
      + name = "arch-1.qcow2"
    }

  # libvirt_domain.vm_rocky[0] will be created
  + resource "libvirt_domain" "vm_rocky" {
      + name = "rocky-1"
    }

  # libvirt_domain.vm_suse[0] will be created
  + resource "libvirt_domain" "vm_suse" {
      + name = "suse-1"
    }

  # libvirt_domain.vm_ubuntu[0] will be created
  + resource "libvirt_domain" "vm_ubuntu" {
      + name = "ubuntu-1"
    }

Plan: 5 to add, 0 to change, 0 to destroy.
libvirt_volume.disk_arch[0]: Creating...
libvirt_volume.disk_arch[0]: Still creating... [1m0s elapsed]
libvirt_domain.vm_rocky[0]: Creating...
libvirt_domain.vm_rocky[0]: Still creating... [1m0s elapsed]
"""

TF_DESTROY = """
  # libvirt_domain.vm_arch[0] will be destroyed
  - resource "libvirt_domain" "vm_arch" {
      - name = "arch-1"
    }
Plan: 0 to add, 0 to change, 1 to destroy.
libvirt_domain.vm_arch[0]: Destroying...
libvirt_domain.vm_arch[0]: Destruction complete after 2s
"""

# Two of Terraform's four, plus a host Terraform never made (an inventory can name
# machines this project did not create). "aaa-extra" sorts BEFORE every Terraform
# name on purpose: first-seen order has to survive, and sorting the fleet
# alphabetically would move it to the front. Without a name like that, Terraform's
# own order is already alphabetical-by-group and a sort is invisible. (It was.)
ANSIBLE = """
PLAY [all] *********************************************************************

TASK [Gathering Facts] *********************************************************
ok: [arch-1]
ok: [aaa-extra]

TASK [Install nginx] ***********************************************************
changed: [arch-1]
fatal: [rocky-1]: FAILED! => {"msg": "no package"}
"""

ENROLL = """
== SLEP run #29 · enroll VMs into Controller ==
✓ arch-1 192.168.1.10 — registered
✗ rocky-1 192.168.1.11 — agent did not come up
Enrolled 1/2 into https://controller.example.
== finished: exit code 0 ==
"""

INVENTORY_OK = 'Built inventory "infra-1" (#4) with 2 host(s).\n'


# One machine with a cloud-init disk, one without. Real providers differ like
# this (a VM booted from a prepared image needs no cloud-init volume), and a
# column per component has to say "this machine has none" rather than "not yet".
TF_MIXED = """
  # libvirt_volume.disk_web[0] will be created
  + resource "libvirt_volume" "disk_web" {
      + name = "web-1.qcow2"
    }
  # libvirt_cloudinit_disk.ci_web[0] will be created
  + resource "libvirt_cloudinit_disk" "ci_web" {
      + name = "web-1-init.iso"
    }
  # libvirt_domain.vm_web[0] will be created
  + resource "libvirt_domain" "vm_web" {
      + name = "web-1"
    }
  # libvirt_volume.disk_db[0] will be created
  + resource "libvirt_volume" "disk_db" {
      + name = "db-1.qcow2"
    }
  # libvirt_domain.vm_db[0] will be created
  + resource "libvirt_domain" "vm_db" {
      + name = "db-1"
    }
Plan: 5 to add, 0 to change, 0 to destroy.
libvirt_volume.disk_web[0]: Creating...
libvirt_volume.disk_web[0]: Creation complete after 9s
libvirt_cloudinit_disk.ci_web[0]: Creating...
libvirt_cloudinit_disk.ci_web[0]: Creation complete after 1s
libvirt_domain.vm_web[0]: Creating...
libvirt_domain.vm_web[0]: Creation complete after 3s
libvirt_volume.disk_db[0]: Creating...
libvirt_volume.disk_db[0]: Still creating... [1m20s elapsed]
"""

def _node(expr, setup=""):
    """Evaluate a JS expression against fleet.js + runParse.js, return its JSON."""
    code = (
        f"import * as F from {json.dumps(FLEET)};\n"
        f"import * as P from {json.dumps(PARSE)};\n"
        f"const TF_APPLY = {json.dumps(TF_APPLY)};\n"
        f"const TF_DESTROY = {json.dumps(TF_DESTROY)};\n"
        f"const ANSIBLE = {json.dumps(ANSIBLE)};\n"
        f"const ENROLL = {json.dumps(ENROLL)};\n"
        f"const INVENTORY_OK = {json.dumps(INVENTORY_OK)};\n"
        f"const TF_MIXED = {json.dumps(TF_MIXED)};\n"
        "const tf = P.parseRun('terraform', TF_APPLY);\n"
        "const tfd = P.parseRun('terraform', TF_DESTROY);\n"
        "const ans = P.parseRun('ansible', ANSIBLE);\n"
        "const enr = P.parseRun('enroll', ENROLL);\n"
        "const inv = P.parseRun('inventory', INVENTORY_OK);\n"
        "const SEQ = [{engine:'terraform', model:tf}, {engine:'inventory', model:inv},"
        " {engine:'ansible', model:ans}, {engine:'enroll', model:enr}];\n"
        f"{setup}\n"
        f"process.stdout.write(JSON.stringify({expr}));\n"
    )
    r = subprocess.run(["node", "--input-type=module", "-e", code],
                       capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stderr
    return json.loads(r.stdout)


# ---- the fleet is the whole sequence, not the selected step -----------------
def test_the_fleet_is_every_machine_the_sequence_touches():
    """Terraform's four AND the one only Ansible knows -- the union, not the
    selected step's own list."""
    assert _node("F.fleetFrom(SEQ)") == ["arch-1", "rocky-1", "suse-1", "ubuntu-1", "aaa-extra"]


def test_terraforms_order_wins_not_the_alphabet():
    """The machines come out in the order the sequence met them. Sorting by name
    would reshuffle the graph between steps, which is the opposite of unified --
    and would put "aaa-extra", which only Ansible knows, above the machines
    Terraform built first."""
    got = _node("F.fleetFrom(SEQ)")
    assert got[0] == "arch-1", got
    assert got[-1] == "aaa-extra", got
    assert got != sorted(got), "the fleet came out alphabetical"


def test_a_machine_is_still_on_the_graph_while_ansible_configures_it():
    """THE REPORT. Selecting the Ansible step used to lose the fan-out entirely --
    and suse-1/ubuntu-1, which Ansible's own log never mentions, have to be on it."""
    nodes = _node("F.fleetView(SEQ, 'ansible', ans).nodes")
    assert [n["name"] for n in nodes] == ["arch-1", "rocky-1", "suse-1", "ubuntu-1", "aaa-extra"]


def test_every_step_draws_the_same_machines():
    got = _node("SEQ.map((s) => F.fleetView(SEQ, s.engine, s.model).nodes.map((n) => n.name))")
    assert got == [["arch-1", "rocky-1", "suse-1", "ubuntu-1", "aaa-extra"]] * 4, got


def test_a_host_the_play_has_not_reached_is_pending_not_missing():
    """suse-1 exists (Terraform planned it) and Ansible has said nothing about it.
    That is "pending", not absent -- dropping it is how the graph used to shrink
    as the run went on."""
    nodes = {n["name"]: n for n in _node("F.fleetView(SEQ, 'ansible', ans).nodes")}
    assert nodes["suse-1"]["status"] == "pending", nodes["suse-1"]
    assert nodes["suse-1"]["word"] == "pending"


# ---- each step keeps its own words ------------------------------------------
def test_terraform_still_says_created_and_building():
    nodes = {n["name"]: n for n in _node("F.fleetView(SEQ, 'terraform', tf).nodes")}
    assert nodes["arch-1"]["word"] == "building", nodes["arch-1"]
    assert "1m0s" in nodes["arch-1"]["detail"], nodes["arch-1"]
    assert nodes["rocky-1"]["word"] == "building", nodes["rocky-1"]
    assert nodes["suse-1"]["word"] == "planned", nodes["suse-1"]


def test_a_teardown_says_destroyed_not_created():
    n = _node("F.nodeState('terraform', tfd, 'arch-1')")
    assert n["word"] == "destroyed", n
    legend = _node("F.legendFor('terraform', tfd)")
    assert [l["label"] for l in legend][:2] == ["destroyed", "destroying"], legend


def test_ansible_still_says_ok_changed_and_failed():
    nodes = {n["name"]: n for n in _node("F.fleetView(SEQ, 'ansible', ans).nodes")}
    assert nodes["arch-1"]["word"] == "changed", nodes["arch-1"]
    assert nodes["rocky-1"]["word"] == "failed", nodes["rocky-1"]
    assert "1 ok" in nodes["arch-1"]["detail"], nodes["arch-1"]


def test_enroll_says_enrolled_and_why_it_did_not():
    nodes = {n["name"]: n for n in _node("F.fleetView(SEQ, 'enroll', enr).nodes")}
    assert nodes["arch-1"]["word"] == "enrolled", nodes["arch-1"]
    assert nodes["arch-1"]["detail"] == "192.168.1.10"
    assert nodes["rocky-1"]["word"] == "failed"
    assert "agent did not come up" in nodes["rocky-1"]["detail"]


def test_the_legend_follows_the_step():
    """The operator chose each step's own vocabulary over one neutral set, so the
    legend has to change with the step -- and must never be Ansible's words over
    Terraform's nodes."""
    tf = [l["label"] for l in _node("F.legendFor('terraform', tf)")]
    ans = [l["label"] for l in _node("F.legendFor('ansible', ans)")]
    assert tf[:4] == ["created", "building", "planned", "error"], tf
    # Terraform now draws a column per COMPONENT, so a machine can have no
    # component of a kind at all -- the legend has to name that state too.
    assert "not part of this machine" in tf, tf
    assert "unreachable" in ans and "changed" in ans, ans
    assert tf != ans


def test_the_colours_are_the_ones_the_visualizer_already_used():
    """A unified graph that recoloured every step would read as a redesign of
    something that was not reported as wrong."""
    assert _node("F.TF_COLOR.complete") == "var(--ok,#63c869)"
    assert _node("F.HOST_COLOR.unreachable") == "#c678dd"


# ---- the pieces it is built from --------------------------------------------
def test_machines_keep_their_real_names():
    assert _node("F.machinesOf(tf).map(F.machineLabel)") == ["arch-1", "rocky-1", "suse-1", "ubuntu-1"]


def test_two_vm_groups_do_not_collapse_on_a_shared_index():
    """vm_arch[0] and vm_rocky[0] are two machines, not one."""
    assert len(_node("F.machinesOf(tf)")) == 4


def test_shared_infrastructure_is_not_a_machine():
    """A network or a base volume has no index, so it is not a node on the fleet."""
    got = _node("F.machinesOf(P.parseRun('terraform', "
                "'  # libvirt_network.net will be created\\n'))")
    assert got == [], got


def test_an_empty_sequence_is_an_empty_fleet():
    assert _node("F.fleetFrom([])") == []
    assert _node("F.fleetFrom(null)") == []


def test_a_step_with_nothing_parsed_yet_says_waiting():
    n = _node("F.nodeState('terraform', null, 'arch-1')")
    assert n["status"] == "waiting", n


# ---- wired once, and only once ----------------------------------------------
def _read(*parts):
    return open(os.path.join(SRC, *parts), encoding="utf-8").read()
def test_the_terraform_step_no_longer_draws_its_own_fan_out():
    """It drew the only one there was; leaving it would put two of the same
    diagram on the page the moment the shared one appeared above it."""
    viz = _read("views", "RunViz.jsx")
    # To the next TOP-LEVEL function of any kind. Slicing on "\nfunction " alone
    # ran to end-of-file, because TerraformViz is the last plain `function` and
    # FleetFlow below it is an `export function` -- so the test read FleetFlow's
    # own flow box as Terraform's and failed on the fix it was written to check.
    body = viz[viz.index("function TerraformViz("):]
    nxt = re.search(r"\n(?:export )?function ", body[1:])
    body = body[:nxt.start() + 1] if nxt else body
    assert "viz-flow-box" not in body, \
        "TerraformViz still draws a flow box of its own"
def test_the_logic_stays_testable_without_a_browser():
    """fleet.js must not grow a React import: these tests drive it with node, and
    the day it imports a component they stop being able to."""
    src = _read("fleet.js")
    # An import STATEMENT, not the word: the module's own header explains that it
    # has no imports, and a substring test fails on its own documentation.
    bad = re.findall(r"^\s*import\s", src, re.M)
    assert not bad, f"fleet.js has grown an import; it has to stay pure: {bad}"
    assert "from 'react'" not in src, "fleet.js reaches for React"
def test_the_graph_scales_down_to_the_pane():
    """Reported as "on a small screen the slep visual isn't good, I can't see
    anything": the drawing is laid out 460 wide inside a scrolling box, so a
    narrower pane showed a slice of it behind a horizontal scrollbar.

    Measured in Chromium after the change: a 320px viewport renders the svg at
    270px with no horizontal scroll, and a 900px one leaves it at 460 rather than
    blowing a 12px label up to 23px.
    """
    viz = _read("views", "RunViz.jsx")
    assert 'className="viz-flow fleet-svg"' in viz, "the fleet svg has no class to size"
    assert 'preserveAspectRatio="xMinYMid meet"' in viz, viz[:0]
    css = _read("styles.css")
    rule = css[css.index(".fleet-svg{"):css.index("}", css.index(".fleet-svg{"))]
    assert "max-width:100%" in rule, rule
    assert "height:auto" in rule, \
        "a width that shrinks while height stands still is a distorted graph"


# ---- the detail graph is at the top too, not inside a column ----------------
def test_a_stage_block_draws_no_graph():
    """Reported against the one-graph screen: "why is the smaller graphic the one
    with ALL the run steps? That should be at the top. The individual pipeline
    items don't need a graph."

    The host x task matrix is the richest picture in the console and it was
    rendering at about a third of the width of the fan-out above it, inside the
    Ansible column. AnsibleViz keeps its host cards and draws nothing.
    """
    viz = _read("views", "RunViz.jsx")
    body = viz[viz.index("function AnsibleViz("):]
    nxt = re.search(r"\n(?:export )?function ", body[1:])
    body = body[:nxt.start() + 1] if nxt else body
    assert "viz-flow-box" not in body, "AnsibleViz still draws a graph of its own"
    assert "HostReachFlow" not in body, "AnsibleViz still draws the matrix inline"
    assert "viz-grid" in body, "and it lost its host cards with it"


# ========================================================================
# ONE GRAPHIC, STEPS AS COLUMNS.
#
# The fleet fan-out and the per-task matrix were two boxes stacked on each
# other. Once the detail was made to follow the run rather than the selection,
# they could be about two different steps at once -- a fan-out of Enroll above a
# task matrix of Ansible -- with nothing on screen saying so:
#
#     "Why are there 2 graphics? And why does the bottom one start with the
#      ansible run"
#
# and the upper box was a single pipeline item's graph, which had already been
# ruled out ("The individual pipeline items don't need a graph").
#
# So: one grid. Rows are machines, columns are the run's steps in order, the
# Ansible step spreads into one column per task, and selecting a step highlights
# its columns instead of redrawing anything. Each cell still carries its own
# step's word -- Terraform says created/building/planned, Enroll says
# enrolled/failed/waiting -- because one neutral vocabulary means slightly the
# wrong thing in all of them.
# ========================================================================
def test_every_step_of_the_run_is_a_column():
    """The literal ask. Four steps in, four steps represented."""
    got = _node("F.runGrid(SEQ, []).cols.map((c) => c.group)")
    assert got[0] == "Terraform"
    assert "Inventory" in got and "Ansible" in got and "Enroll" in got
    # ...and in the run's order, not alphabetical or grouped by engine.
    first = [g for i, g in enumerate(got) if i == 0 or got[i - 1] != g]
    assert first == ["Terraform", "Inventory", "Ansible", "Enroll"], first


def test_the_ansible_step_spreads_into_one_column_per_task():
    n = _node("P.parseRun('ansible', ANSIBLE).tasks")
    cols = _node("F.runGrid(SEQ, []).cols.filter((c) => c.kind === 'task').length")
    assert cols == n and n > 1, (cols, n)
    # and the column is named by the task, not by the step
    names = _node("F.runGrid(SEQ, []).cols.filter((c) => c.kind === 'task').map((c) => c.label)")
    assert names[0] and names[0] != "Ansible"


def test_a_step_with_nothing_to_break_down_is_still_exactly_one_column():
    """Inventory and Enroll get one column each -- not none.

    A step that vanished until it reported would make the graphic change width as
    the pipeline advanced. These two have no sub-steps to show: the inventory step
    logs a count and nothing per host, and enroll logs one line per machine, which
    IS the per-host cell. Terraform is no longer in this list -- it has real
    sub-steps and now draws one column each; see the component tests below.
    """
    kinds = _node("F.runGrid(SEQ, []).cols.filter((c) => c.kind === 'stage').map((c) => c.group)")
    assert sorted(kinds) == ["Enroll", "Inventory"], kinds


def test_terraform_draws_a_column_per_component():
    """The report: "the whole pipeline should be displayed from start to finish",
    clarified as "not just the playbooks, terraform, controller enrollment
    inventory enrollment etc".

    A VM is a disk, a cloud-init image, a NIC and the domain -- built in that
    order, and a build that stalls stalls on one of them. One dot for all four
    threw that away.
    """
    labels = _node("F.runGrid([{engine:'terraform', model: tf}], []).cols.map((c) => c.label)")
    assert labels, "terraform contributed no columns at all"
    assert "machine" in labels, labels
    for l in labels:
        assert l != "Terraform", \
            f"terraform is still one undifferentiated column: {labels}"


def test_the_components_are_in_dependency_order():
    """cloud-init, then the disk, then the NIC, then the machine.

    THIS USED TO ASSERT disk FIRST, and it was wrong in the way that matters:
    the row reads left to right as a sequence, so a live run lit the MIDDLE dot
    while the one to its left still said "planned", and it looked broken.
    Reported twice.

    The order is the dependency order, and the generated HCL settles it
    (backend/infra.py):

        libvirt_cloudinit_disk.ci   pool + a file -- NO volume dependency
        libvirt_volume.disk         base_volume_id -> waits for the shared base
        libvirt_domain.vm           references both -> waits for those two

    So cloud-init has nothing to wait for and finishes first. The per-machine
    disk is a copy-on-write clone that cannot start until the shared base image
    has downloaded -- and THAT is the slow step people see, which has its own row
    under SHARED INFRASTRUCTURE rather than this one. The old comment said
    "almost always the disk, while the base image copies", which is those two
    confused for each other.

    Sorted by name these would read cloud-init, disk, machine, NIC: the NIC and
    the machine would still be wrong, so this is not alphabetical by accident.
    """
    got = _node("F.terraformComps({resources:{"
                "'libvirt_domain.vm_a[0]':{status:'planned'},"
                "'libvirt_network_interface.nic_a[0]':{status:'planned'},"
                "'libvirt_volume.disk_a[0]':{status:'planned'},"
                "'libvirt_cloudinit_disk.ci_a[0]':{status:'planned'}}})")
    assert got == ["cloud-init", "disk", "NIC", "machine"], got


def test_the_grid_and_the_cards_cannot_disagree_about_the_order():
    """RunViz.jsx kept its own copy of the order object, so the columns and the
    per-machine cards were free to drift -- and while the order was wrong, it was
    wrong in both places at once. One definition now, imported."""
    src = io.open(os.path.join(SRC, "views", "RunViz.jsx"), encoding="utf-8").read()
    assert "TF_COMP_ORDER" in src, "the cards no longer use the shared order"
    assert not re.search(r"compOrder\s*=\s*\{", src), \
        "a second hardcoded component order is back in RunViz.jsx"


def test_a_machine_without_a_component_is_not_called_pending():
    """Not every machine has every component. "not yet" about something that is
    never coming is the same lie the grey terraform dots told."""
    cells = _node(
        "F.runGrid([{engine:'terraform', model: P.parseRun('terraform', TF_MIXED)}], [])"
        ".rows.map((r) => ({name: r.name, words: r.cells.map((c) => c.word)}))")
    byname = {r["name"]: r["words"] for r in cells}
    assert "none" in byname.get("db-1", []), byname
    assert "none" not in byname.get("web-1", []), byname


def test_the_machines_come_from_the_whole_sequence_not_one_step():
    """The original decision, still load-bearing: a machine Terraform created
    must stay on the graphic while Ansible configures it, and be on it already
    (waiting) before Ansible reaches it."""
    whole = _node("F.runGrid(SEQ, []).fleet")
    one = _node("F.runGrid([SEQ[3]], []).fleet")
    assert len(whole) > len(one), (whole, one)
    assert "aaa-extra" not in one and "aaa-extra" in _node("F.runGrid(SEQ, ['aaa-extra']).fleet")


def test_every_machine_has_a_cell_for_every_column():
    g = _node("(() => { const g = F.runGrid(SEQ, []);"
              " return { c: g.cols.length, r: g.rows.map((r) => r.cells.length) } })()")
    assert set(g["r"]) == {g["c"]}, g
    assert len(g["r"]) == len(_node("F.runGrid(SEQ, []).fleet"))


def test_each_cell_keeps_its_own_steps_word():
    """Not one neutral vocabulary. Terraform's cell says what Terraform says."""
    words = _node("F.runGrid(SEQ, []).rows[0].cells.map((c) => c.step + ':' + c.word)")
    steps = {w.split(":")[0] for w in words}
    assert {"Terraform", "Enroll"} <= steps, steps
    tf = next(w for w in words if w.startswith("Terraform:"))
    assert tf.split(":")[1] in ("created", "building", "planned", "error", "destroyed", "waiting"), tf
    en = next(w for w in words if w.startswith("Enroll:"))
    assert en.split(":")[1] in ("enrolled", "failed", "waiting", "not enrolled"), en


def test_a_host_that_died_mid_play_does_not_show_hopeful_dots_after_it():
    """Once a host fails, the tasks it never reached are "didn't run", not
    pending. Thirty grey dots after a dead host reads as "still going"."""
    setup = ("const M = { tasks: 4, taskList: [{name:'a'},{name:'b'},{name:'c'},{name:'d'}],"
             " hostTasks: { h: ['ok','failed'] }, hosts: { h: { last: 'failed' } }, recap: 1 };\n")
    assert _node("F.effectiveTasks(M, 'h', true)", setup) == ["ok", "failed", "notrun", "notrun"]
    # and a run still in flight leaves the unreached ones pending, not notrun
    setup2 = ("const M = { tasks: 3, hostTasks: { h: ['ok'] }, hosts: { h: { last: 'ok' } } };\n")
    assert _node("F.effectiveTasks(M, 'h', false)", setup2) == ["ok", "pending", "pending"]


def test_the_view_draws_the_grid_once_and_nothing_else():
    """One box. The two it replaced must not still be rendered next to it."""
    runs = _read("views", "Runs.jsx")
    assert runs.count("<RunGrid") == 1, runs.count("<RunGrid")
    assert "<FleetFlow" not in runs and "<StepDetailFlow" not in runs
    # and the dead components are gone from the module, not merely unused
    viz = _read("views", "RunViz.jsx")
    assert "function FleetFlow(" not in viz
    assert "function StepDetailFlow(" not in viz
    assert "function HostReachFlow(" not in viz


def test_the_grid_is_handed_the_whole_sequence_not_the_selected_step():
    """If the view passed the selected stage, selecting Enroll would again draw
    a graphic of Enroll alone -- the regression this replaces."""
    runs = _read("views", "Runs.jsx")
    i = runs.index("<RunGrid")
    tag = runs[i:i + 220]
    assert "stages={fleet.stageList}" in tag, tag
    assert "selectedStep=" in tag, tag


def test_selecting_a_step_highlights_its_columns_rather_than_redrawing():
    viz = _read("views", "RunViz.jsx")
    i = viz.index("export function RunGrid(")
    body = viz[i:]
    assert "selectedStep" in body
    # a highlight, not a filter: every column is still drawn
    assert "cols.map(" in body
    assert "fillOpacity" in body


def test_the_grid_sizes_to_the_pane():
    viz = _read("views", "RunViz.jsx")
    i = viz.index("export function RunGrid(")
    body = viz[i:]
    assert "flow-resize flow-fit" in body
    assert "fleet-svg" in body and "preserveAspectRatio" in body


def test_the_zoom_belongs_to_the_grid_it_controls():
    viz = _read("views", "RunViz.jsx")
    i = viz.index("export function RunGrid(")
    body = viz[i:]
    assert "useState(1)" in body and "zoom-ctl" in body
    # hooks before the early return, or React #310 unmounts the console
    assert body.index("useState(1)") < body.index("return null")


# ------------------------------------------------------------------------
# AND IT HAS TO BE THERE FROM THE FIRST SECOND.
#
# "The graphic is not showing up for about 10 seconds into the run."
#
# RunGrid bailed on `!rows.length || !cols.length`. rows comes from the MACHINES,
# and for the first seconds of a run there are none: Terraform has not yet
# printed a resource name the parser can read, and seedHosts arrives from a
# separate inventory fetch that a terraform-first run may not even have an
# inventory_id for. So the entire graphic was absent until the first machine
# appeared, then popped in.
#
# The run's SHAPE is known the instant it is launched. Draw it then, and let the
# machines fill in underneath. An empty fleet is a state to show, not a reason to
# show nothing. (This was visible in the very first test run of runGrid -- "cols
# 4 rows 0" -- and read past.)
# ------------------------------------------------------------------------
def test_a_freshly_launched_run_already_has_its_columns():
    """Nothing logged, no inventory yet: the steps are still known."""
    setup = ("const FRESH = [{engine:'terraform',model:null},{engine:'inventory',model:null},"
             "{engine:'ansible',model:null},{engine:'enroll',model:null}];\n")
    g = _node("(() => { const g = F.runGrid(FRESH, []);"
              " return { cols: g.cols.map((c) => c.group), rows: g.rows.length } })()", setup)
    assert g["cols"] == ["Terraform", "Inventory", "Ansible", "Enroll"], g
    assert g["rows"] == 0, "no machines yet — that is the state this test is about"


def test_the_graphic_is_not_withheld_just_because_the_fleet_is_empty():
    """The early return must test the COLUMNS, not the rows. Testing rows is
    exactly the ten-second gap."""
    viz = _read("views", "RunViz.jsx")
    i = viz.index("export function RunGrid(")
    body = viz[i:i + 2600]
    assert "if (!cols.length) return null" in body, body[:400]
    assert "!rows.length ||" not in body, \
        "RunGrid still bails on an empty fleet — the graphic will vanish at launch again"


def test_an_empty_fleet_says_which_empty_it_is():
    """"waiting" while it runs and "no machines" once it has ended are different
    facts, and an operator watching a launch needs to know which one they have.

    THIS TEST PASSED WHILE THAT WAS BROKEN. It used to assert the source contained
    `ENDED.has(status)` and called that "it can tell the two apart" -- but ENDED is
    the why-it-ended set, failed/canceled/error, with no 'success' in it. A run
    that finished FINE fell through to "waiting for the first machine...", which is
    what got reported. Asserting that an identifier appears says nothing about what
    it contains.

    It now names the right set, and the behaviour it was always claiming to cover
    is checked by rendering, over every status, in
    tests/test_the_empty_run_graphic_reads_on_both_themes.py.
    """
    viz = _read("views", "RunViz.jsx")
    i = viz.index("export function RunGrid(")
    body = viz[i:]
    assert "waiting for the first machine" in body
    assert "no machines" in body
    assert "ENDED_STEP.has(status)" in body, \
        "it cannot tell the two apart without a set that includes success"


def test_the_empty_grid_still_has_a_body_to_draw_in():
    """n is 0 then, and a height of 0 * rowH collapses the box to its header.

    Reads the WHOLE function, not its first 3000 characters. The window was
    arbitrary, and adding comments above bodyH pushed the line it looks for out
    of range -- so the test failed over a change that did not touch it, and
    the only way to "fix" that would have been to write less explanation.
    """
    viz = _read("views", "RunViz.jsx")
    i = viz.index("export function RunGrid(")
    nxt = viz.find("\nexport function ", i + 1)
    body = viz[i:nxt if nxt > i else len(viz)]
    assert "const bodyH" in body, "bodyH moved out of RunGrid; fix this test"
    assert "(n || 1)" in body, "bodyH collapses when there are no rows"


# ------------------------------------------------------------------------
# "WHAT'S WITH THE DISCOLORATION? ... the terraform and other grey dots need
#  some kind of label or something. Right now I don't know what that grey means."
#
# Two faults in one screenshot, one of them a plain wrong answer.
#
# THE GREY WAS A LIE. nodeState falls back to "waiting" whenever a step's log does
# not mention a machine. That is right while the step runs and wrong the instant
# it ends -- and a `terraform apply` that changed nothing ("Applied +0 ~0 -0", the
# VMs already matched the declaration) names NO resources, so every machine came
# out grey under a legend reading "not yet", for a step whose own tile said
# Success. The step had finished and touched nothing, which is a normal outcome
# and a different fact from "not started".
#
# THE DISCOLOURATION was the selected-step highlight: a translucent slab across
# the whole plot at 0.07 opacity, which over the themed background reads as the
# graphic having discoloured, and which dimmed the angled labels drawn inside it.
# ------------------------------------------------------------------------
def test_a_finished_step_that_changed_nothing_does_not_say_waiting():
    """The exact reported case: terraform apply, success, zero resource changes."""
    setup = ("const DONE = [{engine:'terraform', model:{resources:[]}, status:'success'}];\n")
    cell = _node("F.runGrid(DONE, ['vm-a']).rows[0].cells[0]", setup)
    assert cell["status"] == "nochange", cell
    assert cell["word"] == "no change", cell
    assert "without changing this machine" in cell["detail"], cell


def test_a_step_that_has_not_ended_still_says_waiting():
    """The fallback is still right while a step is running or queued -- that is
    the state the word was always for."""
    for st in ("", "queued", "running"):
        setup = f"const S = [{{engine:'terraform', model:{{resources:[]}}, status:'{st}'}}];\n"
        cell = _node("F.runGrid(S, ['vm-a']).rows[0].cells[0]", setup)
        assert cell["status"] == "waiting", (st, cell)


def test_every_ended_status_counts_as_ended():
    """A failed or canceled step has also stopped: leaving those as "waiting"
    would keep the wrong word for the two cases where it matters most."""
    for st in ("success", "failed", "canceled", "cancelled", "error"):
        setup = f"const S = [{{engine:'terraform', model:{{resources:[]}}, status:'{st}'}}];\n"
        assert _node("F.runGrid(S, ['vm-a']).rows[0].cells[0].status", setup) == "nochange", st


def test_no_change_is_not_the_same_colour_as_not_yet():
    """THE WHOLE POINT. A new state drawn in the pending grey is no fix at all --
    it is the same indistinguishable dot with a different name behind it."""
    nochange = _node("F.HOST_COLOR.nochange")
    assert nochange != _node("F.HOST_COLOR.pending")
    assert nochange != _node("F.HOST_COLOR.skipped")
    # It is a success, so it carries the ok colour, drawn as a ring.
    assert nochange == _node("F.HOST_COLOR.ok")
    assert sorted(_node("[...F.HOLLOW]")) == ["absent", "nochange", "notrun"]
    # Same rule for every hollow state, not just the one that prompted it: a
    # machine with no component of a kind must not be drawn in the pending grey
    # either. It first was, and this test caught it.
    absent = _node("F.HOST_COLOR.absent")
    assert absent != _node("F.HOST_COLOR.pending"), \
        "absent reuses the pending colour -- the same dot with a new name"
    assert absent != nochange and absent != _node("F.HOST_COLOR.notrun")


def test_the_legend_names_every_state_the_grid_can_draw():
    """A dot whose colour is not in the legend is the complaint this answers."""
    viz = _read("views", "RunViz.jsx")
    i = viz.index("export function RunGrid(")
    legend = viz[i:viz.index("flow-resize", i)]
    for word in ("done", "changed", "failed", "unreachable", "not yet", "no change"):
        assert word in legend, word
    # The apostrophe is an HTML entity in the source (&rsquo;), not the glyph.
    assert "didn&rsquo;t run" in legend or "didn\u2019t run" in legend
    # The hollow grey dot, which had no entry at all and is the one that prompts
    # the question -- a destroy of a group whose VMs were never built draws it on
    # every column but cloud-init. Asked about verbatim: "Why does the destroy
    # look like this".
    assert "not part of this machine" in legend, legend
    assert "HOST_COLOR.absent" in legend, (
        "the legend swatch is a copy of the colour, not the colour the dot uses")


def test_the_selected_step_is_marked_by_a_rule_not_a_wash():
    """A translucent slab over the plot reads as discolouration and dims the
    labels inside it."""
    viz = _read("views", "RunViz.jsx")
    i = viz.index("export function RunGrid(")
    body = viz[i:]
    # The highlight rect must not be a big translucent area any more.
    # `.*?` with re.S, NOT [^/]*: the rect contains "dotGap / 2", so a class that
    # excludes "/" stops inside the attribute list and matches nothing. Fourth
    # time this exact shape has bitten in one day -- stop excluding characters
    # that legitimately appear in what you are matching.
    m = re.search(r"\{on && \(\s*<rect(.*?)/>", body, re.S)
    assert m, "the selected-step marker is gone"
    rect = m.group(1)
    assert "fillOpacity" not in rect, rect
    assert "height={2" in rect or "height={3" in rect, rect
    assert "H - groupH" not in rect, "the marker still spans the whole plot"
