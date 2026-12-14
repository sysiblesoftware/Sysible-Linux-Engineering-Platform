"""Five minutes is not long enough for a first boot, and it is the only budget.

ASKED, after two failed applies on one host: "Is the hypervisor dhcp error
fixable from slep like part of the prepare this hypervisor?"

Not from prepare -- that configures the HOST, and the host was correct. The
answer is here, in what SLEP generates.

WHAT THE HOST SAID. Arch VMs failed at "Still creating... [4m50s elapsed]" while
ubuntu, suse and rocky succeeded. Both Arch domains were RUNNING. Their qemu
logs had no errors at all: the disk opened, arch-lab-1-ci.iso was attached, and
the command line carried `-cpu host` -- which is what <cpu mode='host-passthrough'/>
renders to, so the CPU abort was ruled out from the domain itself. Nothing had
failed. Eight VMs with `-smp 1` each, booting at once, and the slowest image
crossed five minutes.

WHY FIVE. `wait_for_lease = true` blocks the create until the VM appears in
libvirt's lease table, and the deadline for that is the RESOURCE CREATE TIMEOUT:

    libvirt/resource_libvirt_domain.go
        Timeouts: &schema.ResourceTimeout{
            Create: schema.DefaultTimeout(5 * time.Minute),
        }
    libvirt/domain.go  (waitForStateDomainLeaseDone)
        Timeout: rd.Timeout(schema.TimeoutCreate)

Five minutes covers define, start, boot, cloud-init AND DHCP between them. The
context wrapping the whole create derives from the same value and starts
earlier, which is why the error reads "context deadline exceeded" rather than
"timeout while waiting for state".

`timeouts { create = ... }` is the only lever on this line, and the provider
documents it NOWHERE -- website/docs/r/domain.html.markdown describes
wait_for_lease without mentioning a duration. `create` is also the only key the
resource accepts; it declares no Update or Delete, so `update` or `delete` here
would fail validation.

This applies because the generator pins ~> 0.7.0. The 0.9.x rewrite drops both
`wait_for_lease` and the timeouts block for a per-interface
`wait_for_ip { timeout = ... }`; moving there is a config rewrite, not a bump,
so a test pins the pin.

Run: pytest tests/test_a_slow_first_boot_is_not_a_failure.py
"""
import re

import pytest

from backend import infra

SINGLE = {"count": 1, "name_prefix": "web", "ssh_user": "ubuntu"}
GROUPS = {"ssh_user": "ubuntu",
          "groups": [{"name": "arch", "count": 2}, {"name": "ubuntu", "count": 2}]}


def _main(spec):
    return infra.generate("libvirt", dict(spec), "")["main.tf"]


def _domains(text):
    return [b for b in re.split(r'(?=resource "libvirt_domain")', text)
            if b.startswith('resource "libvirt_domain"')]


def test_the_pin_is_still_the_line_that_has_this_knob():
    """0.9.x has no timeouts block at all. If the pin moves, this file is wrong."""
    assert 'version = "~> 0.7.0"' in _main(SINGLE), \
        "the libvirt provider pin moved; timeouts{create} may no longer exist"


@pytest.mark.parametrize("spec,name", [(SINGLE, "single"), (GROUPS, "groups")])
def test_every_domain_gets_more_than_five_minutes(spec, name):
    doms = _domains(_main(spec))
    assert doms, f"no libvirt_domain generated for {name}"
    for d in doms:
        m = re.search(r'create\s*=\s*"(\d+)m"', d)
        assert m, f"a {name} domain has no create timeout:\n{d[:400]}"
        assert int(m.group(1)) > 5, \
            f"a {name} domain still gets the provider's 5-minute default"


def test_only_create_is_set():
    """The resource declares no Update or Delete timeout; either would fail
    validation and break every apply."""
    for d in _domains(_main(GROUPS)):
        block = re.search(r'timeouts\s*\{[^}]*\}', d, re.S)
        assert block, d[:300]
        assert "update" not in block.group(0) and "delete" not in block.group(0), \
            f"an unsupported timeout key was generated: {block.group(0)}"


def test_the_operator_can_change_it():
    out = _main({**SINGLE, "boot_wait": "30"})
    assert 'create = "30m"' in out, out[-600:]


def test_a_nonsense_value_cannot_generate_broken_hcl():
    for bad in ("", "abc", None, "-4", "99999"):
        out = _main({**SINGLE, "boot_wait": bad})
        m = re.search(r'create\s*=\s*"(\d+)m"', out)
        assert m, f"boot_wait={bad!r} produced no usable timeout"
        assert 5 <= int(m.group(1)) <= 120, f"boot_wait={bad!r} -> {m.group(1)}m"


def test_it_is_offered_in_the_wizard():
    keys = [o["key"] for o in infra.PROVIDERS["libvirt"]["options"]]
    assert "boot_wait" in keys, "the setting exists but nothing can reach it"


# ------------------------------------------- and projects that already exist

EXISTING = '''resource "libvirt_domain" "vm_arch" {
  count     = 2
  cpu { mode = "host-passthrough" }
  cloudinit = libvirt_cloudinit_disk.ci_arch[count.index].id
}

resource "libvirt_domain" "vm_ubuntu" {
  count     = 2
  cpu { mode = "host-passthrough" }
  cloudinit = libvirt_cloudinit_disk.ci_ubuntu[count.index].id
}
'''


def test_an_existing_project_is_migrated():
    """Re-rendering cannot help a project whose main.tf is already written."""
    out, notes = infra.migrate_libvirt_main_tf(EXISTING)
    doms = _domains(out)
    assert len(doms) == 2
    for d in doms:
        assert re.search(r'create\s*=\s*"(\d+)m"', d), f"not migrated:\n{d}"
    assert any("boot" in n and "address" in n for n in notes), notes


def test_every_domain_is_migrated_not_just_the_first():
    """The CPU guard had exactly this bug: a whole-file check patched one
    resource and abandoned the rest, in the mode where there is one per group."""
    out, _ = infra.migrate_libvirt_main_tf(EXISTING)
    assert out.count("timeouts") == 2, \
        "groups mode has a resource per group; all of them need it"


def test_migrating_twice_changes_nothing():
    once, _ = infra.migrate_libvirt_main_tf(EXISTING)
    twice, notes = infra.migrate_libvirt_main_tf(once)
    assert twice == once and notes == [], notes


def test_a_domain_that_already_has_one_keeps_it():
    hand_set = EXISTING.replace(
        'cloudinit = libvirt_cloudinit_disk.ci_arch[count.index].id',
        'cloudinit = libvirt_cloudinit_disk.ci_arch[count.index].id\n'
        '  timeouts { create = "45m" }')
    out, _ = infra.migrate_libvirt_main_tf(hand_set)
    assert 'create = "45m"' in out, "an operator's own value was overwritten"
    assert out.count('create = "45m"') == 1
