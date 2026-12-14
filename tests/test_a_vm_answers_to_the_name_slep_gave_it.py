"""A VM enrolled under a different name from the one SLEP knows it by.

REPORTED after a successful enrolment, looking at the Controller's host list:

    "The enrollment worked but the hostname isn't there"

Three hosts: "sysible", "sysible" and "sysible-virt". The machine the project
had just built was called app-1 everywhere SLEP looked — the libvirt domain,
the disk, the cloud-init ISO, the sysible_hosts output, the inventory — and it
booted up calling itself "sysible". The agent reports the OS hostname
(EnrollRequest.hostname), so that is the name the Controller shows.

TWO FAULTS, ONE SYMPTOM.

1. THE DEFAULT WAS A CONSTANT. `hostname` defaulted to the literal "sysible",
   while every other name came from name_prefix. So a VM did not merely have
   the wrong name, it had the SAME wrong name as every other single-VM project
   on the installation — which is why two rows in that list read "sysible".

2. A SINGLE VM WAS NOT NUMBERED:

       local-hostname: ${var.vm_count > 1 ? "${var.hostname}-${n}" : var.hostname}

   while sysible_hosts always called it "<name_prefix>-1". So at count=1 there
   was NO value of the Hostname field that made the two agree: set it to "app"
   and the OS says "app" while the inventory says "app-1". Not a preference —
   the names could not be made to match.

Groups mode never had either problem: there the group name IS the hostname and
is always suffixed.

Run: pytest tests/test_a_vm_answers_to_the_name_slep_gave_it.py
"""
import os
import re
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__))), "backend"))
import infra  # noqa: E402

BASE = {"ssh_user": "admin", "pool": "default", "network": "homelab",
        "base_image": "https://example.invalid/s.qcow2", "name_prefix": "app"}


def _rendered(**over):
    return infra._render_libvirt({**BASE, **over}, ["ssh-ed25519 AAAA"])


def _var(variables_tf, name):
    return re.search(r'default\s*=\s*"([^"]*)"',
                     variables_tf.split('variable "%s"' % name)[1]).group(1)


def _os_names(files, count):
    """The local-hostname each VM boots with, resolved like terraform would."""
    main = files["main.tf"]
    tpl = re.search(r"local-hostname: ([^\\]*)", main).group(1)
    host = _var(files["variables.tf"], "hostname")
    return [tpl.replace("${var.hostname}", host)
               .replace("${count.index + 1}", str(i + 1)) for i in range(count)]


def _inventory_names(files, count):
    """The names sysible_hosts exports — what the inventory and Controller use."""
    prefix = _var(files["variables.tf"], "name_prefix")
    assert '"${var.name_prefix}-${i + 1}"' in files["outputs.tf"]
    return ["%s-%d" % (prefix, i + 1) for i in range(count)]


@pytest.mark.parametrize("count", [1, 2, 5])
def test_the_os_hostname_is_the_name_the_inventory_uses(count):
    """THE WHOLE POINT. One machine, one name, wherever you look at it."""
    f = _rendered(count=count)
    assert _os_names(f, count) == _inventory_names(f, count), (
        "the VM boots under a different name from the one SLEP enrols and "
        "inventories it by — the Controller then lists a host nobody can match "
        "to the machine that was built")


def test_a_single_vm_is_numbered_like_every_other():
    """count=1 was the case that could not be made to agree."""
    f = _rendered(count=1)
    assert _os_names(f, 1) == ["app-1"], (
        "a single VM still boots with the bare name, so it can never match "
        "app-1")


def test_the_default_hostname_follows_the_name_prefix_not_a_constant():
    """A constant default is a collision generator, not a default."""
    assert _var(_rendered()["variables.tf"], "hostname") == "app"
    assert _var(_rendered(name_prefix="db")["variables.tf"], "hostname") == "db"
    for spec in ({}, {"hostname": ""}, {"hostname": "   "}):
        assert _var(_rendered(**spec)["variables.tf"], "hostname") == "app"


def test_two_projects_no_longer_build_machines_with_the_same_name():
    """Exactly what the Controller's list showed: two hosts called "sysible"."""
    a = _os_names(_rendered(count=1, name_prefix="app"), 1)
    b = _os_names(_rendered(count=1, name_prefix="web"), 1)
    assert a == ["app-1"] and b == ["web-1"]
    assert not set(a) & set(b), "two different projects built the same hostname"


def test_an_explicit_hostname_is_still_honoured():
    """The field still renames the machines — it is a default, not a lock."""
    f = _rendered(count=2, hostname="web")
    assert _os_names(f, 2) == ["web-1", "web-2"]


def test_an_old_spec_that_stored_sysible_still_works_and_is_numbered():
    """Projects created before this carry hostname="sysible" in their spec.

    It is still honoured — overriding somebody's stored value would be a
    different kind of wrong — but it is numbered now, so two such projects no
    longer produce two machines with one name.
    """
    f = _rendered(count=1, hostname="sysible")
    assert _os_names(f, 1) == ["sysible-1"]


def test_groups_mode_is_unchanged():
    """It already did this correctly and must not be disturbed."""
    f = infra._render_libvirt(
        {**BASE, "groups": [{"name": "suse-lab", "count": 2, "memory": 2048,
                             "vcpu": 2, "disk_size": 20,
                             "base_image": "https://example.invalid/s.qcow2"}]},
        ["ssh-ed25519 AAAA"])
    assert "local-hostname: suse-lab-${count.index + 1}" in f["main.tf"]
