"""One project built one VM and the run configured nine, eight of them corpses.

REPORTED on run #116, then again after a first fix that did not reach it:

    "It didn't enroll because the other vms failed. You're not fixing this"

The project "Suse" built ONE machine. Terraform: Success. Inventory: Success.
Ansible: 8/9 Failed. Enroll: "Canceled before it registered anything". The one
machine that built, configured and was ready to register never registered --
because of eight machines in a different project's lab, most of them destroyed.

HOW THE EIGHT GOT THERE: the pipeline editor defaulted a new step's inventory
to the first one on the whole installation, the auto-inventory step read that
as the operator's intent, and wrote the new VM in beside them.

WHY FIXING THE EDITOR WAS NOT ENOUGH -- the point of this file. By then the
wrong answer was in the database twice:

  * the pipeline's Ansible step had inventory_id = 1 SAVED on it, and
  * _build_infra_inventory had PINNED 1 onto the project's infra row
    (`db.set_infra_inventory`) the first time it resolved.

A default in the UI cannot reach either. The project was welded to the other
lab's inventory: updating SLEP, re-running, even clearing the step would all
have resolved straight back to 1 through the pin.

So the rule is enforced in the backend, under anything a stored value can say:
a project's VMs go in that project's own inventory (or an unowned one), never
in another project's. A bad pin is replaced on the way through, and a step
pointing somewhere this project may not write is repointed and SAID SO.

Run: pytest tests/test_a_projects_vms_stay_in_that_projects_inventory.py
"""
import pytest

import backend.app as appmod
import backend.db as db


class _Applied:
    """terraform output for one VM."""
    returncode = 0
    stdout = ('{"sysible_hosts":{"value":[{"name":"app-1",'
              '"ip":"192.168.100.88","user":"admin"}]}}')
    stderr = ""


@pytest.fixture
def lab(client, monkeypatch):
    """Run #116's shape: an old lab project with 8 hosts, and a new one-VM project."""
    monkeypatch.setattr(appmod.subprocess, "run", lambda *a, **k: _Applied())
    old = client.post("/projects", json={"name": "Sysible Labs"}).json()
    old_inv = client.post("/inventories", json={"name": "Sysible Labs",
                                                "project_id": old["id"]}).json()
    for n in ("arch-lab-1", "arch-lab-2", "rocky-lab-1", "rocky-lab-2",
              "suse-lab-1", "suse-lab-2", "ubuntu-lab-1", "ubuntu-lab-2"):
        client.post(f"/inventories/{old_inv['id']}/hosts",
                    json={"name": n, "address": "192.168.100.60", "user": "admin"})
    new = client.post("/infra", json={
        "name": "Suse", "provider": "libvirt",
        "options": {"count": 1, "base_image": "x"}}).json()["project_id"]
    return {"old_inv": old_inv["id"], "pid": new}


def _hosts(client, iid):
    return {h["name"] for h in client.get(f"/inventories/{iid}/hosts").json()["hosts"]}


def test_a_pinned_foreign_inventory_does_not_survive(client, lab):
    """THE WELD. The infra row already points at the other project's inventory.

    This is the state run #116 left behind, and the state a UI default cannot
    reach. The next build has to reject the pin and replace it.
    """
    db.set_infra_inventory(lab["pid"], lab["old_inv"])
    project, meta = db.get_project(lab["pid"]), db.get_infra(lab["pid"])
    iid, name, n = appmod._build_infra_inventory(project, meta)

    assert iid != lab["old_inv"], (
        "the VMs went into the other project's inventory again — the pin "
        "outlived the fix and the project is still welded to it")
    assert n == 1 and _hosts(client, iid) == {"app-1"}
    assert "app-1" not in _hosts(client, lab["old_inv"]), (
        "the new VM was written into the other project's inventory")
    # The bad pin is gone, not merely bypassed this once.
    assert db.get_infra(lab["pid"])["inventory_id"] == iid


def test_the_other_projects_hosts_are_not_dragged_in(client, lab):
    """What the run actually did: nine machines targeted, eight of them corpses."""
    db.set_infra_inventory(lab["pid"], lab["old_inv"])
    project, meta = db.get_project(lab["pid"]), db.get_infra(lab["pid"])
    iid, _name, _n = appmod._build_infra_inventory(project, meta)
    assert _hosts(client, iid) == {"app-1"}, (
        "the step would configure machines this project never built")
    assert len(_hosts(client, lab["old_inv"])) == 8      # untouched, still theirs


def test_a_saved_step_pointing_at_a_foreign_inventory_is_repointed(client, lab):
    """The OTHER stored copy: inventory_id saved on the pipeline's Ansible step.

    _autobuild_infra_inventory used to treat any step naming an inventory as
    intent, and only back-filled steps that named NONE — so a step saved with
    the wrong one was honoured and never corrected.
    """
    gid = "grp-116"
    tf = db.create_run(lab["pid"], "terraform", "apply", group_id=gid)
    ans = db.create_run(lab["pid"], "ansible", "site.yml",
                        inventory_id=lab["old_inv"], group_id=gid)
    said = []
    built = appmod._autobuild_infra_inventory(
        lab["pid"], run=db.get_run(tf), emit=said.append)
    assert built is not None
    iid, name, n = built
    assert iid != lab["old_inv"] and n == 1
    assert db.get_run(ans)["inventory_id"] == iid, (
        "the Ansible step still targets the other project's inventory, so the "
        "run would configure its hosts and fail on all of them")
    # And it is not silent: a step the operator can see configured was changed.
    assert said and "another project" in " ".join(said), (
        f"the step was repointed without saying so: {said}")


def test_a_step_naming_this_projects_own_inventory_is_left_alone(client, lab):
    """Not "always overrule the step" — a legitimate choice must still win."""
    project, meta = db.get_project(lab["pid"]), db.get_infra(lab["pid"])
    mine = client.post("/inventories", json={"name": "Suse extra",
                                             "project_id": lab["pid"]}).json()["id"]
    gid = "grp-ok"
    tf = db.create_run(lab["pid"], "terraform", "apply", group_id=gid)
    ans = db.create_run(lab["pid"], "ansible", "site.yml",
                        inventory_id=mine, group_id=gid)
    said = []
    iid, _name, _n = appmod._autobuild_infra_inventory(
        lab["pid"], run=db.get_run(tf), emit=said.append)
    assert iid == mine, "the project's own chosen inventory was overruled"
    assert db.get_run(ans)["inventory_id"] == mine
    assert not said, f"nothing was ignored, so nothing should be reported: {said}"


def test_an_unowned_inventory_is_still_allowed(client, lab):
    """A shared inventory belonging to no project stays usable.

    `POST /inventories` with no project_id makes one, and pointing infra at it
    is an existing, documented workflow. The rule is about CROSSING INTO
    another project, not about owning everything.
    """
    loose = client.post("/inventories", json={"name": "Dev"}).json()["id"]
    assert db.get_inventory(loose)["project_id"] is None
    db.set_infra_inventory(lab["pid"], loose)
    project, meta = db.get_project(lab["pid"]), db.get_infra(lab["pid"])
    iid, _name, n = appmod._build_infra_inventory(project, meta)
    assert iid == loose and n == 1


def test_a_later_valid_step_decides_where_the_vms_go(client, lab):
    """Two downstream steps: one foreign, one this project's own.

    The foreign one must not merely be rejected -- it must not CONSUME the
    choice. Reject it inside _build_infra_inventory only, and the target falls
    through to "get-or-create <name> (VMs)", so the VMs land in a third
    inventory while the legitimate step still points at its own and finds
    nothing. Both steps succeed at targeting different, wrong things.

    (This is why the `usable()` filter sits on the target pick as well as on
    the build: without this case the filter looks redundant and deleting it
    leaves every other test in this file green.)
    """
    mine = client.post("/inventories", json={"name": "Suse chosen",
                                             "project_id": lab["pid"]}).json()["id"]
    gid = "grp-two"
    tf = db.create_run(lab["pid"], "terraform", "apply", group_id=gid)
    bad = db.create_run(lab["pid"], "ansible", "first.yml",
                        inventory_id=lab["old_inv"], group_id=gid)
    good = db.create_run(lab["pid"], "ansible", "second.yml",
                         inventory_id=mine, group_id=gid)
    iid, _name, n = appmod._autobuild_infra_inventory(
        lab["pid"], run=db.get_run(tf), emit=lambda _m: None)

    assert iid == mine, (
        "the VMs went somewhere neither step chose — the foreign inventory "
        "consumed the pick before the legitimate one was considered")
    assert n == 1 and _hosts(client, mine) == {"app-1"}
    assert db.get_run(bad)["inventory_id"] == mine     # repointed off the stranger
    assert db.get_run(good)["inventory_id"] == mine    # left where it was
