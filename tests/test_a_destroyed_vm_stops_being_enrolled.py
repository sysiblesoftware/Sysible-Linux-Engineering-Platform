"""Sixteen Controller records for eight machines, half of them dead.

    "Why are there duplicates?"

The run history is the whole story: #185-189 built eight VMs and enrolled them,
#190 was a destroy ON ITS OWN, and #191-194 was an apply with no destroy. The
destroy removed the machines from the hypervisor and from SLEP's inventory and
told the Controller nothing, so those eight agents stayed enrolled; the rebuild
came up on fresh DHCP leases and enrolled as eight MORE.

A destroyed VM cannot disenroll itself. disenroll_agent.sh runs ON the host and
authenticates with the agent secret from its state file; both went with the disk.

Nor can the Controller deduplicate it away. _find_supersedable_agent() adopts a
stale record instead of creating a duplicate, but requires the IP to match --
deliberately, because hostname and IP arrive in an UNAUTHENTICATED request body,
so adopting on hostname alone would let anyone holding a fresh enroll token
seize another host's record. Loosening that is a revocation bypass, not a fix.

So the side that destroyed the machine tells the Controller, over the
authenticated admin API it already holds a key for.

Run: pytest tests/test_a_destroyed_vm_stops_being_enrolled.py
"""
import pytest

import backend.app as appmod
import backend.controller_import as ci
import backend.db as db


CTRL = {"name": "Sysible Labs Controller", "base_url": "https://c.example", "api_key": "k"}


def _agent(name, ip, hid, source="agent"):
    return {"name": name, "address": ip, "source": source,
            "variables": {"sysible_host_id": hid}}


@pytest.fixture
def ctl(monkeypatch):
    """A Controller holding BOTH sets: the dead run and the live one."""
    state = {"deleted": [], "hosts": [
        _agent("arch-lab-1", "192.168.100.25", "dead-a1"),    # destroyed run
        _agent("arch-lab-1", "192.168.100.86", "live-a1"),    # current run
        _agent("arch-lab-2", "192.168.100.40", "dead-a2"),
        _agent("rocky-lab-1", "192.168.100.213", "dead-r1"),
        _agent("sysible-virt", "192.168.8.212", "the-hypervisor"),
        _agent("someone-elses-box", "10.0.0.9", "not-ours"),
        _agent("arch-lab-2", "192.168.100.144", "ssh-record", source="ssh"),
    ]}
    monkeypatch.setattr(appmod, "_resolve_enroll_controller", lambda pid, cid=None: ({}, CTRL))
    monkeypatch.setattr(appmod, "_controller_call", lambda ctrl, fn: fn(""))
    monkeypatch.setattr(ci, "fetch_hosts", lambda base, key, cert_pem="": {"hosts": state["hosts"]})

    def _del(base, key, hid, cert_pem=""):
        if hid not in [h["variables"]["sysible_host_id"] for h in state["hosts"]]:
            return False
        state["deleted"].append(hid)
        return True
    monkeypatch.setattr(ci, "delete_agent", _del)
    return state


def test_the_destroyed_vms_are_removed(ctl):
    """THE REPORTED BUG. The dead run's records go."""
    n = appmod._disenroll_infra_hosts(1, ["arch-lab-1", "arch-lab-2", "rocky-lab-1"])
    assert n == 4, ctl["deleted"]
    assert set(ctl["deleted"]) == {"dead-a1", "live-a1", "dead-a2", "dead-r1"}


def test_nothing_outside_the_given_names_is_touched(ctl):
    """Deleting a Controller record is destructive and outward-facing. The rule
    is "a name this project built, or nothing" -- never a prefix, never an
    address, never a guess."""
    appmod._disenroll_infra_hosts(1, ["arch-lab-1"])
    # EXACTLY the two records named arch-lab-1, and nothing else. Asserting a
    # couple of specific survivors is not enough: a prefix match on "arch" keeps
    # the hypervisor and a stranger's box while still taking arch-lab-2, and
    # that mutation walked straight through the first version of this test.
    assert sorted(ctl["deleted"]) == ["dead-a1", "live-a1"], ctl["deleted"]


def test_an_ssh_managed_host_is_never_deleted(ctl):
    """Somebody registered that one by hand over SSH; it is not an agent this
    project enrolled, even where the name matches."""
    appmod._disenroll_infra_hosts(1, ["arch-lab-2"])
    assert "ssh-record" not in ctl["deleted"], ctl["deleted"]
    assert "dead-a2" in ctl["deleted"]


def test_an_empty_name_list_deletes_nothing(ctl):
    """A destroy that recorded no machines must not be read as "delete
    everything" -- the exact shape of mistake that emptied an inventory while
    six VMs were running."""
    assert appmod._disenroll_infra_hosts(1, []) == 0
    assert appmod._disenroll_infra_hosts(1, ["", "  ", None]) == 0
    assert ctl["deleted"] == []


def test_an_unreachable_controller_does_not_fail_the_destroy(ctl, monkeypatch):
    """The machines are already gone. A destroy is not a failed destroy because
    the Controller could not be reached -- it says so and moves on."""
    def _boom(*a, **k):
        raise RuntimeError("connection refused")
    monkeypatch.setattr(ci, "fetch_hosts", _boom)
    said = []
    assert appmod._disenroll_infra_hosts(1, ["arch-lab-1"], emit=said.append) == 0
    assert any("still enrolled" in m or "could not ask" in m for m in said), said


def test_one_failed_delete_does_not_stop_the_rest(ctl, monkeypatch):
    real = ci.delete_agent

    def _flaky(base, key, hid, cert_pem=""):
        if hid == "dead-a1":
            raise RuntimeError("HTTP 500")
        return real(base, key, hid, cert_pem=cert_pem)
    monkeypatch.setattr(ci, "delete_agent", _flaky)
    said = []
    n = appmod._disenroll_infra_hosts(1, ["arch-lab-1", "arch-lab-2"], emit=said.append)
    assert n == 2 and "dead-a2" in ctl["deleted"]
    assert any("arch-lab-1" in m and "still enrolled" in m for m in said), said


# ------------------------------------------------- scoping, and the wiring

def test_a_shared_inventory_yields_no_names(client, monkeypatch):
    """Same refusal _reconcile_project_inventory makes, for the same reason:
    when another infra project also targets the inventory, a name in it is not
    evidence that THIS project built the machine -- and here that would mean
    deleting someone else's Controller record."""
    pid = client.post("/infra", json={"name": "A", "provider": "libvirt",
                                      "options": {"count": 1, "base_image": "x"}}).json()["project_id"]
    iid = db.create_inventory("shared", source="infra", project_id=pid)
    db.set_infra_inventory(pid, iid)
    db.upsert_host(iid, "vm-1", "10.0.0.5", source="infra")
    assert [h["name"] for h in appmod._infra_inventory_hosts(pid)] == ["vm-1"]
    monkeypatch.setattr(db, "infra_projects_for_inventory", lambda i: [pid, pid + 99])
    assert appmod._infra_inventory_hosts(pid) == []


def test_a_hand_added_host_is_not_claimed_as_ours(client):
    """source='infra' only. Somebody typed the other one in."""
    pid = client.post("/infra", json={"name": "B", "provider": "libvirt",
                                      "options": {"count": 1, "base_image": "x"}}).json()["project_id"]
    iid = db.create_inventory("mine", source="infra", project_id=pid)
    db.set_infra_inventory(pid, iid)
    db.upsert_host(iid, "built-1", "10.0.0.5", source="infra")
    db.upsert_host(iid, "typed-in", "10.0.0.6", source="manual")
    assert [h["name"] for h in appmod._infra_inventory_hosts(pid)] == ["built-1"]


def test_the_destroy_reads_the_names_before_it_empties_the_inventory():
    """THE ORDERING IS THE SCOPING. The inventory is where the names come from,
    and the reconcile below empties it -- read them after and there is nothing
    to disenroll."""
    from backend.runners import terraform_runner as tr
    src = open(tr.__file__.replace(".pyc", ".py")).read()
    i = src.index("_app._infra_inventory_hosts(")
    j = src.index("_app._reconcile_project_inventory(", i)
    assert j > i, "the inventory is emptied before the names are read"
    assert "_disenroll_infra_hosts(" in src[i:j], src[i:j]
