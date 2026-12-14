"""Run #175: six VMs came up, one base image timed out, and SLEP threw the lot away.

    "This has gotten so old"

The log says it all, and none of it is about SUSE:

  * Terraform started exactly TEN resources at once -- the default -parallelism.
  * The four base images finished strictly one after another: suse 4m15s, arch
    13m5s, ubuntu 18m0s. That is one lock being handed on, not four parallel
    downloads.
  * base_rocky_lab was last. Its 20-minute clock started at t=0 with the other
    nine; it got the lock at 18m0s; it died at 20m, "context deadline exceeded".
  * Every cloud-init ISO -- 4 KB files -- reported "Creation complete after
    20m27s", all at the same instant, the moment the lock came free.

Cause, confirmed in the provider source (v0.7.6): resource_libvirt_volume.go
locks client.poolMutexKV on the POOL for the whole create and holds it while the
image downloads; cloudinit_def.go takes the same lock. Every volume and every
ISO in pool "default" is serialized no matter what terraform does. And
libvirt_volume declares no Timeouts block, so the 20 minutes is the SDK default
and starts when terraform INVOKES the create -- not when it wins the lock.

Then the second failure, which is worse, because it was a lie: six VMs were
running and SLEP deleted the inventory saying "the apply failed before any VM
came up". It checked whether the INVENTORY was empty. The inventory is filled by
a later step, and that step is cancelled when the apply fails, so it is always
empty here. The state is what knows.

Run: pytest tests/test_a_slow_base_image_does_not_eat_everyone_elses_clock.py
"""
import json

import pytest

import backend.db as db
import backend.runners.terraform_runner as tr


# ---------------------------------------------------- one lock, one clock

def test_the_apply_chooses_its_parallelism_from_the_work_ahead():
    """Ten creates sharing one pool lock means nine of them burn their own
    deadline queueing, so the first build runs one at a time.

    THE FIRST VERSION OF THIS FIX PINNED IT AT ONE FOR EVER, and this test
    asserted that. It was wrong in the other direction: domains do not take the
    pool lock and each waits ~35s for a DHCP lease, so a hundred of them in
    series is an hour where ten at a time is six minutes. The flag has to be a
    decision -- see _apply_parallelism and
    tests/test_a_build_does_not_redownload_what_it_already_has.py."""
    src = tr.__file__.replace(".pyc", ".py")
    with open(src) as fh:
        text = fh.read()
    i = text.index('elif action == "apply":')
    j = text.index("else:  # destroy", i)
    apply_cmd = text[i:j]
    assert "_apply_parallelism(" in apply_cmd, (
        "the apply no longer decides its parallelism at all")
    assert '"-parallelism=1"' not in apply_cmd, (
        "pinned back at one: that is an hour of domains in series at 100 VMs")
    assert "-parallelism={" in apply_cmd, apply_cmd


def test_a_plan_is_not_slowed_down_for_no_reason():
    """plan creates nothing, so it has no lock to contend for and nothing to gain."""
    src = tr.__file__.replace(".pyc", ".py")
    with open(src) as fh:
        text = fh.read()
    i = text.index('if action == "plan":')
    j = text.index('elif action == "apply":', i)
    assert "parallelism" not in text[i:j], text[i:j]


# ------------------------------------- saying what the deadline actually was

#: Verbatim from run #175.
DEADLINE_LOG = """libvirt_domain.vm_arch_lab[1]: Creation complete after 38s [id=a45e0dbb]

Error: context deadline exceeded

  with libvirt_volume.base_rocky_lab,
  on main.tf line 167, in resource "libvirt_volume" "base_rocky_lab":
 167: resource "libvirt_volume" "base_rocky_lab" {

"""

MAIN_TF = '''resource "libvirt_volume" "base_rocky_lab" {
  name   = "rocky-lab-base.qcow2"
  pool   = "default"
  source = "https://download.rockylinux.org/pub/rocky/9/images/x86_64/Rocky-9-GenericCloud-Base.latest.x86_64.qcow2"
  format = "qcow2"
}
'''


@pytest.fixture
def proj(tmp_path, monkeypatch):
    (tmp_path / "main.tf").write_text(MAIN_TF)
    log = tmp_path / "run.log"
    log.write_text(DEADLINE_LOG)
    monkeypatch.setattr(db, "project_dir", lambda pid: tmp_path)
    return {"log": log, "dir": tmp_path}


def _prose(lines):
    """The guidance as the operator reads it: log-pane prefixes off, unwrapped."""
    import re
    return re.sub(r"\s+", " ", " ".join(l.lstrip("- ").strip() for l in lines)).strip()


def test_the_deadline_is_explained_not_just_printed(proj):
    said = "\n".join(tr._deadline_guidance(1, proj["log"]))
    assert "20-minute" in said, said
    assert "libvirt_volume.base_rocky_lab" in said, said


def test_it_names_the_image_that_was_downloading(proj):
    """'context deadline exceeded' names no subject at all. The operator cannot
    tell from it which of four images died, or what it was fetching."""
    said = "\n".join(tr._deadline_guidance(1, proj["log"]))
    assert "download.rockylinux.org" in said, said


def test_it_says_the_limit_cannot_be_raised_in_the_config(proj):
    """Because the first thing anyone does is go looking for the setting, and
    libvirt_volume has none -- the provider declares no timeouts block."""
    # Read as prose, not as bytes: these lines are hard-wrapped for the log pane,
    # so the phrase legitimately straddles a line break.
    said = _prose(tr._deadline_guidance(1, proj["log"]))
    assert "declares no timeouts block on libvirt_volume" in said, said
    assert "no setting in main.tf can raise it" in said, said


def test_a_log_without_a_volume_deadline_says_nothing(proj):
    proj["log"].write_text("Error: couldn't retrieve IP address of domain\n")
    assert tr._deadline_guidance(1, proj["log"]) == []


# ------------------------------------ the inventory of six running machines

def _state(dirpath, domains, broken=False, absent=False):
    """A terraform.tfstate holding these domain instances."""
    f = dirpath / "terraform.tfstate"
    if absent:
        if f.exists():
            f.unlink()
        return f
    if broken:
        f.write_text("{ this is not json")
        return f
    res = [{"type": "libvirt_domain", "name": n,
            "instances": [{"index_key": i} for i in range(c)]} for n, c in domains]
    res.append({"type": "libvirt_volume", "name": "base_suse_lab",
                "instances": [{"index_key": None}]})
    f.write_text(json.dumps({"version": 4, "resources": res}))
    return f


#: Run #175's state: the six domains that reported "Creation complete". rocky has
#: none -- its base image died, so its disks and VMs were never reached.
SIX_UP = [("vm_arch_lab", 2), ("vm_suse_lab", 2), ("vm_ubuntu_lab", 2)]


@pytest.fixture
def infra(client, monkeypatch, tmp_path):
    """A libvirt project with an EMPTY infra inventory -- what a failed apply
    always leaves behind, because the step that fills it is cancelled."""
    pid = client.post("/infra", json={"name": "Sysible Labs", "provider": "libvirt",
                                      "options": {"count": 8, "base_image": "x"}}
                      ).json()["project_id"]
    iid = db.create_inventory("Sysible Labs (VMs)", source="infra", project_id=pid)
    db.set_infra_inventory(pid, iid)
    assert db.list_hosts(iid) == []
    monkeypatch.setattr(db, "project_dir", lambda p: tmp_path)
    return {"pid": pid, "iid": iid, "said": [], "dir": tmp_path}


def _run(infra):
    return tr._cleanup_empty_infra_inventory(infra["pid"], infra["said"].append)


def test_the_state_reports_every_vm_that_came_up(infra):
    _state(infra["dir"], SIX_UP)
    assert sorted(tr._domains_in_state(infra["pid"])) == [
        'libvirt_domain.vm_arch_lab[0]', 'libvirt_domain.vm_arch_lab[1]',
        'libvirt_domain.vm_suse_lab[0]', 'libvirt_domain.vm_suse_lab[1]',
        'libvirt_domain.vm_ubuntu_lab[0]', 'libvirt_domain.vm_ubuntu_lab[1]']


def test_a_partial_apply_keeps_the_inventory(infra):
    """THE REPORTED BUG. Six VMs were up and the inventory was deleted anyway."""
    _state(infra["dir"], SIX_UP)
    assert _run(infra) is False
    assert db.get_inventory(infra["iid"]), "the inventory of six running VMs was deleted"


def test_it_does_not_claim_no_vm_came_up_when_six_did(infra):
    _state(infra["dir"], SIX_UP)
    _run(infra)
    said = "\n".join(infra["said"])
    assert "before any VM came up" not in said, said
    assert "6 VM(s) did come up" in said, said


def test_it_says_how_to_take_the_running_vms_in(infra):
    """Keeping an empty inventory is half an answer -- the VMs still have to get
    into it, and the step that would have done that was cancelled."""
    _state(infra["dir"], SIX_UP)
    _run(infra)
    assert "\u2192 Inventory" in "\n".join(infra["said"]), infra["said"]


def test_an_apply_that_built_nothing_still_drops_the_inventory(infra):
    """The original behaviour, which was right for the case it was written for:
    state exists, holds volumes, holds no VM."""
    _state(infra["dir"], [])
    assert _run(infra) is True
    assert not db.get_inventory(infra["iid"])


def test_an_apply_that_never_wrote_state_drops_it_too(infra):
    """No state file at all: terraform writes state the moment it makes anything,
    so this really is 'nothing was built' -- a failure at init or plan."""
    _state(infra["dir"], [], absent=True)
    assert _run(infra) is True
    assert not db.get_inventory(infra["iid"])


def test_an_unreadable_state_is_not_read_as_an_empty_one(infra):
    """A state file that will not parse says NOTHING about what is running.
    Deleting on that is run #175's mistake in a different coat: acting on an
    absence of evidence."""
    _state(infra["dir"], [], broken=True)
    assert _run(infra) is False
    assert db.get_inventory(infra["iid"]), "deleted an inventory without knowing what was running"
    assert "could not be read" in "\n".join(infra["said"]), infra["said"]
