"""A group count of 0 silently built one VM anyway.

REPORTED while trying to get a SUSE build far enough to reach Ansible. Run #112
died in `terraform apply` on ubuntu's and rocky's base images -- four
multi-gigabyte downloads and eight cloud-init ISOs all queue on ONE lock, the
provider's per-storage-pool mutex (cloudinit_def.go:68 takes the same lock as
the volumes), and the SDK's 20-minute deadline is already running while a
resource waits its turn. SUSE itself built fine; it was never reached by
Ansible because six machines nobody needed for that test were in the way.

The obvious move -- set the other three groups to 0 and run SUSE alone -- did
nothing, because the generator read the count as:

    n = max(1, int(g.get("count", 1) or 1))

The form took the 0, the HCL came out with one VM in that group regardless, and
the only way to leave a distro out was to DELETE the group and retype its image,
memory and disk settings afterwards.

Blank still means 1. "Not set" and "none" are different answers.

Run: pytest tests/test_a_group_set_to_zero_builds_none_of_it.py
"""
import io
import re
import sys
import os

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__))), "backend"))
import infra  # noqa: E402

try:
    import hcl2
except ImportError:                                  # not a project dependency
    hcl2 = None


def _group(name, count, **kw):
    g = {"name": name, "count": count, "memory": 2048, "vcpu": 2, "disk_size": 20,
         "base_image": f"https://example.invalid/{name}.qcow2"}
    g.update(kw)
    return g


def _spec(groups):
    return {"ssh_user": "admin", "pool": "default", "network": "homelab",
            "groups": groups}


# The lab from run #112, with everything but SUSE turned off.
LAB = [_group("arch-lab", 0), _group("rocky-lab", 0),
       _group("suse-lab", 2), _group("ubuntu-lab", 0)]


def _render(groups):
    return infra._render_libvirt(_spec(groups), ["ssh-ed25519 AAAA"])


def test_a_zeroed_group_generates_nothing_at_all():
    """Not one resource, and not an entry in sysible_hosts either."""
    f = _render(LAB)
    main, out = f["main.tf"], f["outputs.tf"]
    for off in ("arch", "rocky", "ubuntu"):
        assert off not in main, (
            f"{off} is set to 0 and still has resources in main.tf")
        assert off not in out, (
            f"{off} is set to 0 and is still listed in sysible_hosts -- the "
            f"inventory would wait for machines that were never built")
    assert "vm_suse_lab" in main and "vm_suse_lab" in out


def test_the_group_that_is_left_builds_exactly_what_was_asked():
    f = _render(LAB)
    assert "count     = 2" in f["main.tf"] or "count = 2" in f["main.tf"]
    kinds = sorted(set(re.findall(r'^resource "(\S+)" "(\S+)"', f["main.tf"], re.M)))
    assert kinds == [("libvirt_cloudinit_disk", "ci_suse_lab"),
                     ("libvirt_domain", "vm_suse_lab"),
                     ("libvirt_volume", "base_suse_lab"),
                     ("libvirt_volume", "disk_suse_lab")], kinds


def test_a_blank_count_still_means_one():
    """"Not set" is not "none". An older spec has no count key at all."""
    for missing in ({}, {"count": None}, {"count": ""}):
        g = _group("solo", 1)
        g.pop("count")
        g.update(missing)
        main = _render([g])["main.tf"]
        assert "vm_solo" in main, f"a group with {missing!r} built nothing"


def test_zeroing_a_group_does_not_rename_its_neighbours():
    """Slugs must not shift, or terraform rebuilds machines that did not change.

    The skip happens AFTER the slug bookkeeping for exactly this reason. Slugs
    are only ever CONTESTED when two group names slugify the same -- that is
    what the `while slug in seen` loop is for -- so a zeroed group has to go on
    holding its slug even though it builds nothing. Give it up and the next
    group with that name slides from `lab_2` to `lab`: terraform sees an address
    it has no state for, and destroys and rebuilds machines that did not change.

    The first draft of this test used the four lab groups, whose names are all
    distinct, so the collision loop never ran and the whole invariant could be
    deleted with the test still green.
    """
    clash = [_group("lab", 0), _group("lab", 2)]
    main = _render(clash)["main.tf"]
    assert "vm_lab_2" in main, (
        "the live group was renamed when the group before it -- which shares "
        "its name -- was zeroed; terraform would destroy and rebuild it")
    # Same name whether or not the first group is turned off.
    assert "vm_lab_2" in _render([_group("lab", 2), _group("lab", 2)])["main.tf"]
    # And the untouched four-distinct-name case still holds.
    for addr in ("vm_suse_lab", "disk_suse_lab", "ci_suse_lab", "base_suse_lab"):
        assert addr in _render(LAB)["main.tf"]


def test_turning_everything_off_is_refused_in_words():
    """Zero resources plus `concat()` with no arguments is not valid HCL.

    Generated anyway, terraform fails at init with a parse error and the
    operator has to work out that they turned everything off.
    """
    with pytest.raises(ValueError, match="nothing to create"):
        _render([dict(g, count=0) for g in LAB])


@pytest.mark.skipif(hcl2 is None, reason="needs python-hcl2")
def test_what_comes_out_is_still_valid_hcl():
    """A one-group project takes a different path through the concat()."""
    for label, groups in (("suse only", LAB),
                          ("all four", [dict(g, count=2) for g in LAB]),
                          ("single group", [_group("solo", 1)])):
        f = _render(groups)
        for fn in ("main.tf", "variables.tf", "outputs.tf"):
            try:
                hcl2.load(io.StringIO(f[fn]))
            except Exception as e:                   # noqa: BLE001
                raise AssertionError(f"{label}: {fn} is not valid HCL: {e}")
