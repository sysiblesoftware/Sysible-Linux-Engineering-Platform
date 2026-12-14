"""Destroying a VM left it in the inventory for ever.

DIAGNOSED BY THE USER, on run #123, after two fixes that had not reached it:

    "It's doing it again. My guess is it's because when you do a terraform
     destroy the vms aren't taken out of the inventory"

Correct, and it is the whole of it. `_build_infra_inventory` upserts the
applied VMs and NOTHING ANYWHERE removed one -- `delete_host` had exactly one
caller in the codebase, the manual DELETE endpoint. So:

  * eight lab VMs were built and written into an inventory,
  * `terraform destroy` removed them from the hypervisor and from state,
  * the inventory went on listing all eight,
  * and the next pipeline's Ansible step tried to reach every one of them.

A run that built ONE machine reported 8/9 failed and cancelled its Enroll step,
so the machine that did build was never registered — because of eight that no
longer existed.

An apply has the same hole from the other end: drop a group's count from 2 to 1
and the second VM is gone from terraform and immortal here. One cause, so one
fix -- the inventory is reconciled against terraform's output, not appended to.

Two things are deliberately NOT pruned, and both have a test:
a host somebody typed in by hand, and anything at all in an inventory shared
with another infrastructure project, whose contents this project's plan does
not describe.

Run: pytest tests/test_destroyed_vms_come_out_of_the_inventory.py
"""
import pytest

import backend.app as appmod
import backend.db as db


def _out(*names):
    """A terraform output listing these VMs."""
    rows = ",".join('{"name":"%s","ip":"10.0.0.%d","user":"admin"}' % (n, 10 + i)
                    for i, n in enumerate(names))
    class Out:
        returncode = 0
        stdout = '{"sysible_hosts":{"value":[%s]}}' % rows
        stderr = ""
    return Out


@pytest.fixture
def lab(client, monkeypatch):
    """A project that has applied eight VMs into its own inventory."""
    eight = ("arch-lab-1", "arch-lab-2", "rocky-lab-1", "rocky-lab-2",
             "suse-lab-1", "suse-lab-2", "ubuntu-lab-1", "ubuntu-lab-2")
    monkeypatch.setattr(appmod.subprocess, "run", lambda *a, **k: _out(*eight)())
    pid = client.post("/infra", json={"name": "Sysible Labs", "provider": "libvirt",
                                      "options": {"count": 8, "base_image": "x"}}
                      ).json()["project_id"]
    iid, _name, n = appmod._autobuild_infra_inventory(pid)
    assert n == 8
    return {"pid": pid, "iid": iid, "eight": eight, "mp": monkeypatch}


def _names(client, iid):
    return {h["name"] for h in client.get(f"/inventories/{iid}/hosts").json()["hosts"]}


def test_a_destroy_empties_the_inventory(client, lab):
    """THE BUG. Everything terraform built here is gone, so none of it stays."""
    said = []
    gone = appmod._reconcile_project_inventory(lab["pid"], [], emit=said.append)
    assert sorted(gone) == sorted(lab["eight"])
    assert _names(client, lab["iid"]) == set(), (
        "the destroyed machines are still in the inventory, and the next "
        "Ansible step will try to reach all of them")
    assert said and "no longer exist" in " ".join(said), (
        f"machines were removed without saying so: {said}")


def test_an_apply_that_drops_a_vm_removes_the_orphan(client, lab):
    """The same hole from the other end: count 8 -> 2 leaves six immortal."""
    lab["mp"].setattr(appmod.subprocess, "run",
                      lambda *a, **k: _out("arch-lab-1", "arch-lab-2")())
    iid, _name, n = appmod._autobuild_infra_inventory(lab["pid"])
    assert iid == lab["iid"] and n == 2
    assert _names(client, iid) == {"arch-lab-1", "arch-lab-2"}, (
        "VMs removed from the spec are still listed")


def test_a_host_somebody_typed_in_is_never_pruned(client, lab):
    """terraform has no opinion about a host it did not create."""
    client.post(f"/inventories/{lab['iid']}/hosts",
                json={"name": "bare-metal-1", "address": "10.9.9.9", "user": "admin"})
    appmod._reconcile_project_inventory(lab["pid"], [])
    assert _names(client, lab["iid"]) == {"bare-metal-1"}, (
        "a manually added host was deleted by a terraform destroy")


def test_a_shared_inventory_is_left_alone(client, lab):
    """Another infra project writes here too, so this plan is not the truth."""
    other = client.post("/infra", json={"name": "Other", "provider": "libvirt",
                                        "options": {"count": 1, "base_image": "x"}}
                        ).json()["project_id"]
    db.set_infra_inventory(other, lab["iid"])
    said = []
    gone = appmod._reconcile_project_inventory(lab["pid"], [], emit=said.append)
    assert gone == []
    assert _names(client, lab["iid"]) == set(lab["eight"]), (
        "a shared inventory was pruned on one project's say-so")
    assert said and "shared" in " ".join(said), (
        f"it declined to prune without saying why: {said}")


def test_the_live_machines_survive_their_own_rebuild(client, lab):
    """Reconciling must not delete the VMs that were just written in."""
    appmod._autobuild_infra_inventory(lab["pid"])          # same eight again
    assert _names(client, lab["iid"]) == set(lab["eight"])


def test_the_destroy_runner_actually_calls_it(client, lab):
    """The wiring. A reconcile nothing invokes fixes nothing.

    Checked structurally because driving the real runner here would need a
    terraform binary: the call must sit inside the destroy branch AND under the
    success check, or a failed destroy would empty the inventory of machines
    that are still running.
    """
    from pathlib import Path
    src = (Path(__file__).resolve().parents[1] / "backend" / "runners"
           / "terraform_runner.py").read_text(encoding="utf-8")
    # THE WHOLE BRANCH, not a byte count. This read src[i:i + 1200] and broke the
    # moment anything was added above the call -- a test that fails because a
    # comment grew teaches nothing and trains you to widen the window. Slice to
    # the end of the run instead, which is the one line that always follows.
    i = src.index('if action == "destroy":')
    block = src[i:src.index('== finished: exit code', i)]
    assert "_reconcile_project_inventory" in block, (
        "a successful destroy does not take its machines out of the inventory")
    assert block.index("if rc == 0:") < block.index("_reconcile_project_inventory"), (
        "the inventory is pruned without checking the destroy succeeded — a "
        "failed destroy would un-list machines that are still running")
