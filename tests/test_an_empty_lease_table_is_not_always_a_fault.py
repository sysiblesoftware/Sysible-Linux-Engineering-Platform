"""A bridged network has no DHCP leases, and that is not a VM fault.

REPORTED by pasting an apply that died on:

    Error: couldn't retrieve IP address of domain id: 5a6e34da-...
    1) is the domain running properly?  ... 5) if you use bridge network, the
    domain should have the pkg qemu-agent installed
    context deadline exceeded

with SLEP's own annotation underneath, which said:

    Already ruled out by this project's own Terraform:
      • no VM forces address detection through the QEMU guest agent, so the DHCP
        lease is being read the way it should be

THAT IS BACKWARDS. libvirt runs dnsmasq only for a network it ROUTES --
nat, route, isolated. For <forward mode='bridge'/> the VMs sit on the host LAN,
the LAN's own DHCP server answers them, and libvirt's lease table stays empty
FOREVER, for a completely healthy VM holding a completely good address. There,
the only way to read the address is the QEMU guest agent -- so a project that
does not ask for the agent and waits for a lease can never finish, and libvirt's
own suggestion (5) says exactly that.

So the absence of qemu_agent was not a cause eliminated. On this one kind of
network it IS the cause, and it was being printed under the word "ruled out".

Two things said the wrong thing about the same emptiness:

  * the run log, above
  * "Why did a VM get no IP?", which read a missing lease as "it booted and never
    asked for an address. Look at the guest, not the hypervisor" -- sending the
    operator to search a guest that is fine

The diagnostic now asks the host what kind of network it is (net-dumpxml, in the
session it already holds -- one more virsh in an existing connection, not another
ssh; this host bans six failed logins) and says which of the two situations this
is. The run log stops ruling the cause out and names the one command that settles
it, because whether the network is bridged is a fact about the HOST that the
Terraform cannot see.

Run: pytest tests/test_an_empty_lease_table_is_not_always_a_fault.py
"""
import os
import re

import pytest

from backend import hypervisor
from backend.runners import terraform_runner as T


# ---------------------------------------------------------------- the run log

def _project(tmp_path, monkeypatch, main_tf, variables_tf=""):
    (tmp_path / "main.tf").write_text(main_tf)
    if variables_tf:
        (tmp_path / "variables.tf").write_text(variables_tf)
    monkeypatch.setattr(T.db, "project_dir", lambda pid: tmp_path)
    return 1


NAT_WAIT = """
resource "libvirt_domain" "vm" {
  cpu { mode = "host-passthrough" }
  network_interface {
    network_name   = var.network
    wait_for_lease = true
  }
}
"""

BRIDGE_AGENT = """
resource "libvirt_domain" "vm" {
  cpu { mode = "host-passthrough" }
  qemu_agent = true  # sysible:net_mode=bridge
  network_interface {
    network_name   = var.network
    wait_for_lease = true
  }
}
"""

VARS = 'variable "network" {\n  type    = string\n  default = "homelab"\n}\n'


def test_the_missing_agent_is_no_longer_called_a_rule_out(tmp_path, monkeypatch):
    pid = _project(tmp_path, monkeypatch, NAT_WAIT, VARS)
    ruled = T._no_ip_already_excluded(pid)
    joined = " ".join(ruled).lower()
    assert "guest agent" not in joined, (
        "the absence of the guest agent is still printed as a cause ruled out, "
        f"and on a bridged network it is the cause: {ruled}")


def test_the_bridged_case_is_raised_as_a_candidate(tmp_path, monkeypatch):
    pid = _project(tmp_path, monkeypatch, NAT_WAIT, VARS)
    said = " ".join(T._no_ip_worth_checking(pid)).lower()
    assert "bridge" in said, f"the bridged network is never mentioned: {said}"
    assert "net-dumpxml" in said, \
        "it does not say how to settle it on the host"


def test_it_names_the_project_s_own_network(tmp_path, monkeypatch):
    pid = _project(tmp_path, monkeypatch, NAT_WAIT, VARS)
    said = " ".join(T._no_ip_worth_checking(pid))
    assert "homelab" in said, \
        f"the operator has to guess which network it means: {said}"


def test_a_project_already_using_the_agent_is_not_lectured(tmp_path, monkeypatch):
    pid = _project(tmp_path, monkeypatch, BRIDGE_AGENT, VARS)
    assert T._no_ip_worth_checking(pid) == [], \
        "a bridge-mode project is being told to switch to bridge mode"


def test_the_real_rule_out_survives(tmp_path, monkeypatch):
    pid = _project(tmp_path, monkeypatch, NAT_WAIT, VARS)
    assert any("host CPU" in r for r in T._no_ip_already_excluded(pid)), \
        "host-passthrough genuinely does exclude the emulated-CPU abort"


def test_the_guidance_carries_both_sections(tmp_path, monkeypatch):
    pid = _project(tmp_path, monkeypatch, NAT_WAIT, VARS)
    text = "\n".join(T._no_ip_guidance(pid))
    assert "Worth checking FIRST" in text and "Already ruled out" in text, text


# ------------------------------------------------------------- the diagnostic

def test_the_diagnostic_asks_what_kind_of_network_it_is():
    sh = hypervisor.WHY_NO_IP_SH
    assert "net-dumpxml" in sh, (
        "the diagnostic still reads an empty lease table without ever asking "
        "whether that network HAS leases")
    assert sh.count("net-dumpxml") == 1, \
        "one lookup, in the session already open -- six failed logins get this host banned"


def test_a_bridged_network_stops_the_guest_being_blamed():
    sh = hypervisor.WHY_NO_IP_SH
    i = sh.index('S lease failed "$d ($mac) is running but has no lease')
    before = sh[max(0, i - 900):i]
    assert 'NETLEASES' in before, \
        "the 'look at the guest' verdict is still unconditional"
    assert 'NETLEASES" = no' in before or "NETLEASES\" = no" in before, \
        "there is no branch for a network that keeps no leases"


def test_the_new_step_has_a_label():
    assert "netmode" in hypervisor.BOOT_STEP_LABELS, \
        "the step would render as the raw key 'netmode' at an operator"
    assert hypervisor.BOOT_STEP_LABELS["netmode"].strip(), "the label is empty"


def test_every_step_the_script_emits_has_a_label():
    """The gap that once rendered 'fixed_vols' at an operator."""
    keys = set(re.findall(r"\bS ([a-z_]+) (?:ok|failed)\b", hypervisor.WHY_NO_IP_SH))
    missing = keys - set(hypervisor.BOOT_STEP_LABELS)
    assert not missing, f"steps with no label: {sorted(missing)}"


# ------------------------------------------- and WHICH domain is missing a CPU

MIXED = '''
resource "libvirt_domain" "vm_ubuntu_lab" {
  cpu { mode = "host-passthrough" }
  network_interface { network_name = var.network
    wait_for_lease = true }
}
resource "libvirt_domain" "vm_arch_lab" {
  network_interface { network_name = var.network
    wait_for_lease = true }
}
'''


def test_one_domain_with_the_cpu_does_not_clear_the_others(tmp_path, monkeypatch):
    """REPORTED as "ONly 1 died", on libvirt_domain.vm_arch_lab[0], with the run
    log saying the host CPU was already ruled out.

    `"host-passthrough" in text` reads the WHOLE main.tf, and in groups mode that
    file holds one resource per group. One domain carrying the CPU printed "the
    VMs are given the host CPU" as a cause ELIMINATED while the domain that
    actually failed had no cpu block at all. The migration guard had exactly this
    bug and was fixed per-domain; this second copy of the same question was left
    reading the whole file.
    """
    pid = _project(tmp_path, monkeypatch, MIXED, VARS)
    ruled = " ".join(T._no_ip_already_excluded(pid)).lower()
    assert "host cpu" not in ruled, (
        "a file where one domain has the CPU still clears every domain: " + ruled)


def test_the_domain_without_a_cpu_is_named(tmp_path, monkeypatch):
    pid = _project(tmp_path, monkeypatch, MIXED, VARS)
    said = " ".join(T._no_ip_worth_checking(pid))
    assert "vm_arch_lab" in said, f"it does not say which VM is short a CPU: {said}"
    assert "vm_ubuntu_lab" not in said, \
        f"the domain that HAS a cpu block is being named as missing one: {said}"


def test_the_cpu_finding_comes_before_the_network_one(tmp_path, monkeypatch):
    """It explains one VM failing out of several; no network cause does."""
    pid = _project(tmp_path, monkeypatch, MIXED, VARS)
    said = T._no_ip_worth_checking(pid)
    assert "cpu block" in said[0].lower(), f"the CPU finding is not first: {said}"


def test_a_file_where_every_domain_has_the_cpu_is_still_cleared(tmp_path, monkeypatch):
    every = MIXED.replace(
        'resource "libvirt_domain" "vm_arch_lab" {',
        'resource "libvirt_domain" "vm_arch_lab" {\n  cpu { mode = "host-passthrough" }')
    pid = _project(tmp_path, monkeypatch, every, VARS)
    assert any("host CPU" in r for r in T._no_ip_already_excluded(pid)), \
        "a project that really does give every VM the host CPU lost its rule-out"
    assert not any("cpu block" in c.lower() for c in T._no_ip_worth_checking(pid)), \
        "a correct project is being told a domain is short a CPU"


def test_it_says_how_to_confirm_the_cpu_from_the_domain(tmp_path, monkeypatch):
    """This test used to require the opposite, and was wrong.

    It asserted the guidance point at `grep x86-64-v2 /var/log/libvirt/qemu/
    <vm>.log` as the thing that "names this outright". An operator ran exactly
    that, got nothing, and we both read it as the CPU being ruled out. It was
    not: the glibc abort prints on the guest CONSOLE, which this generator makes
    a pty and does not retain, so that grep can only ever find what qemu itself
    said -- an empty result means nothing was captured.

    The domain's own definition is the answer, and it was conclusive the moment
    it was looked at: -cpu host in the qemu command line, which is exactly what
    <cpu mode='host-passthrough'/> renders to."""
    pid = _project(tmp_path, monkeypatch, MIXED, VARS)
    said = " ".join(T._no_ip_worth_checking(pid))
    assert "dumpxml" in said and "-cpu host" in said, \
        f"it does not point at the definition, which is what settles it: {said}"


# ---------------------------------- a slow boot is not a failure, and reads as one

def test_the_timeout_question_is_asked_first(tmp_path, monkeypatch):
    """REPORTED twice off one host. First: one of two Arch VMs had no address,
    its twin sat in the lease table at 192.168.100.90 with five others. Second:
    both Arch VMs timed out at "Still creating... [4m50s elapsed]" against a
    five-minute wait, while ubuntu, suse and rocky succeeded.

    Their qemu logs were clean, both domains were RUNNING, both had their
    cloud-init ISO attached, and -cpu host in the command line confirmed the CPU
    was passed through. Nothing had failed. Eight VMs with one vCPU each, booting
    at once, on the image that does the most work on first boot.

    A VM still booting when the wait expires is indistinguishable, in this error,
    from one that failed -- and the remedy is the opposite of debugging the
    guest. One command settles it, so it is asked first."""
    pid = _project(tmp_path, monkeypatch, NAT_WAIT, VARS)
    first = T._no_ip_worth_checking(pid)[0].lower()
    assert "now" in first and "net-dhcp-leases" in first, \
        f"the cheapest check is not the first thing offered: {first}"
    assert "timeout" in first or "wait ran out" in first, \
        f"it does not name what that would mean: {first}"


def test_a_missing_cpu_block_still_outranks_it(tmp_path, monkeypatch):
    """A domain with no CPU block does not boot at all, so no amount of waiting
    would have helped -- that has to come first when it applies."""
    pid = _project(tmp_path, monkeypatch, MIXED, VARS)
    assert "cpu block" in T._no_ip_worth_checking(pid)[0].lower()


def test_it_no_longer_offers_the_qemu_grep_as_proof(tmp_path, monkeypatch):
    """The grep was offered as the way to confirm the CPU abort. It is not: the
    abort prints on the guest CONSOLE, which this generator makes a pty and does
    not retain, so an empty grep means nothing was captured -- not that nothing
    happened. Acting on that reading cost a round trip here."""
    pid = _project(tmp_path, monkeypatch, MIXED, VARS)
    said = " ".join(T._no_ip_worth_checking(pid))
    assert "dumpxml" in said, \
        "it does not offer the check that actually settles the CPU question"
    assert "proves nothing" in said or "not retained" in said, \
        f"it still presents qemu's stderr as evidence either way: {said}"
