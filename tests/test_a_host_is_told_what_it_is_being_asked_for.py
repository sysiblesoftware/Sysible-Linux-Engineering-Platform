"""Say the arithmetic before the download, not after the swapping.

A four-distro project planned four VMs at SLEP's 2048MB default against a host
with 4096MB -- 8GB asked of 4 -- then downloaded four cloud images, built them and
never mentioned it. Reported as "massive cpu and memory spikes with slop running
tasks. I have 4gb of memory and 2 cores is that normal?".

It is worse than plain overcommit: in a lab the hypervisor is frequently the very
box running SLOP, so the platform's own containers are inside that budget too.

There was no capacity check of any kind -- no MemTotal, no free, no nproc
anywhere in hypervisor.py or infra.py. `virsh nodeinfo` reports both the host's
memory and its core count, it is already how SLEP reads the host architecture,
and it works for local and remote connections alike.
"""
from pathlib import Path

import pytest

from backend.runners import terraform_runner as tr

NODEINFO = """CPU model:           x86_64
CPU(s):              2
CPU frequency:       2800 MHz
CPU socket(s):       1
Core(s) per socket:  2
Thread(s) per core:  1
NUMA cell(s):        1
Memory size:         4194304 KiB
"""

# One domain per image, literal count and memory -- the multi-image shape.
FOUR_DISTROS = "".join(
    f'resource "libvirt_domain" "vm_{n}" {{\n  count     = 1\n'
    f'  memory    = 2048\n  vcpu      = 1\n}}\n\n'
    for n in ("ubuntu", "rocky", "arch", "suse"))

# One domain, count and memory from variables -- the single-image shape.
ONE_IMAGE = ('resource "libvirt_domain" "vm" {\n  count     = var.vm_count\n'
             '  memory    = var.memory\n  vcpu      = var.vcpu\n}\n')
ONE_IMAGE_VARS = ('variable "vm_count" {\n  default = 3\n}\n'
                  'variable "memory" {\n  default = 1024\n}\n'
                  'variable "vcpu" {\n  default = 2\n}\n')


def _project(tmp_path, main_tf, variables_tf="", monkeypatch=None):
    (tmp_path / "main.tf").write_text(main_tf)
    if variables_tf:
        (tmp_path / "variables.tf").write_text(variables_tf)
    monkeypatch.setattr(tr.db, "project_dir", lambda pid: tmp_path)
    return 1


# --------------------------------------------------------------- the arithmetic

def test_a_domain_per_image_is_summed_not_read_once(tmp_path, monkeypatch):
    """The whole bug: four blocks of 2048 is 8192, not 2048. Reading one `memory`
    variable would have reported a quarter of the real demand."""
    pid = _project(tmp_path, FOUR_DISTROS, monkeypatch=monkeypatch)
    vms, mem, cpu = tr._requested_footprint(pid)
    assert (vms, mem, cpu) == (4, 8192, 4), (vms, mem, cpu)


def test_variables_are_resolved_for_the_single_image_shape(tmp_path, monkeypatch):
    """count = var.vm_count, memory = var.memory -- resolved from variables.tf."""
    pid = _project(tmp_path, ONE_IMAGE, ONE_IMAGE_VARS, monkeypatch=monkeypatch)
    vms, mem, cpu = tr._requested_footprint(pid)
    assert (vms, mem, cpu) == (3, 3072, 6), (vms, mem, cpu)


def test_a_project_with_no_terraform_asks_for_nothing(tmp_path, monkeypatch):
    monkeypatch.setattr(tr.db, "project_dir", lambda pid: tmp_path / "nope")
    assert tr._requested_footprint(1) == (0, 0, 0)


# --------------------------------------------------------------- reading the host

def test_capacity_comes_from_nodeinfo(monkeypatch):
    class P:
        returncode = 0
        stdout = NODEINFO
        stderr = ""
    monkeypatch.setattr(tr.shutil, "which", lambda b: "/usr/bin/virsh")
    monkeypatch.setattr(tr.subprocess, "run", lambda *a, **k: P())
    assert tr.libvirt_node_capacity("qemu+ssh://h/system") == (2, 4096)


@pytest.mark.parametrize("rc,out", [(1, ""), (0, "nothing useful")])
def test_an_unreadable_host_reports_dont_know(monkeypatch, rc, out):
    """0 means unknown, and a host that merely cannot be probed is not a host known
    to be too small."""
    class P:
        returncode = rc
        stdout = out
        stderr = ""
    monkeypatch.setattr(tr.shutil, "which", lambda b: "/usr/bin/virsh")
    monkeypatch.setattr(tr.subprocess, "run", lambda *a, **k: P())
    cpus, mem = tr.libvirt_node_capacity("qemu+ssh://h/system")
    assert mem == 0


def test_capacity_goes_through_the_managed_key(monkeypatch):
    """Same reason every other virsh call does: without keyfile=/no_tty= on the URI
    this probe is three password prompts against the hypervisor's fail2ban."""
    seen = {}
    class P:
        returncode = 0
        stdout = NODEINFO
        stderr = ""
    monkeypatch.setattr(tr.shutil, "which", lambda b: "/usr/bin/virsh")
    monkeypatch.setattr(tr.subprocess, "run", lambda cmd, **k: (seen.update(cmd=cmd), P())[1])
    monkeypatch.setattr(tr.keydist, "libvirt_uri", lambda u: u + "?keyfile=/k&no_tty=1")
    tr.libvirt_node_capacity("qemu+ssh://h/system")
    assert "keyfile=/k" in " ".join(seen["cmd"]), seen["cmd"]


# --------------------------------------------------------------- what it says

def _emitted(tmp_path, monkeypatch, main_tf, host=(2, 4096), variables_tf=""):
    pid = _project(tmp_path, main_tf, variables_tf, monkeypatch=monkeypatch)
    monkeypatch.setattr(tr, "_libvirt_uri_for", lambda p: "qemu+ssh://h/system")
    monkeypatch.setattr(tr, "libvirt_node_capacity", lambda u: host)
    lines = []
    tr._warn_if_host_too_small(pid, lines.append)
    return "\n".join(lines)


def test_the_warning_states_both_numbers(tmp_path, monkeypatch):
    out = _emitted(tmp_path, monkeypatch, FOUR_DISTROS)
    assert "8192" in out and "4096" in out, out
    assert "4 VM(s)" in out, out


def test_the_warning_names_the_remedy(tmp_path, monkeypatch):
    out = _emitted(tmp_path, monkeypatch, FOUR_DISTROS)
    assert "Edit VMs" in out, out
    assert "swap" in out.lower(), "the symptom the operator will actually see is unstated"


def test_a_host_that_fits_is_not_warned_about(tmp_path, monkeypatch):
    out = _emitted(tmp_path, monkeypatch, FOUR_DISTROS, host=(8, 16384))
    assert "8192" in out, "the footprint should still be reported"
    assert "!!" not in out, "a host with room was warned anyway: " + out


def test_an_unknown_host_says_nothing_at_all(tmp_path, monkeypatch):
    out = _emitted(tmp_path, monkeypatch, FOUR_DISTROS, host=(0, 0))
    assert out == "", out


def test_cpu_oversubscription_is_noted_but_not_alarming(tmp_path, monkeypatch):
    """Unlike memory, CPU overcommit only slows VMs down -- saying "!!" about it
    would train the operator to ignore the marker that matters."""
    out = _emitted(tmp_path, monkeypatch, FOUR_DISTROS, host=(1, 16384))
    assert "vCPU" in out, out
    assert "!!" not in out, out


# --------------------------------------------------------------- where it runs

def test_it_runs_before_the_base_image_download():
    """After the download it is a post-mortem. The existing cloud-init-ISO and KVM
    preflights are there for the same reason, and this must join them, not follow
    terraform."""
    src = (Path(__file__).resolve().parents[1] / "backend" / "runners"
           / "terraform_runner.py").read_text(encoding="utf-8")
    i_warn = src.index("_warn_if_host_too_small(run[")
    i_kvm = src.index("libvirt_acceleration(", src.index('if action == "apply":'))
    i_apply = src.index('cmd = [tool, "apply"')
    assert i_warn < i_apply, "the capacity check runs after terraform has started"
    assert i_warn < i_kvm, "it should sit with the other preflights"


def test_it_can_never_block_an_apply():
    """Advisory. A broken probe must not be able to stop a build that would work."""
    import re
    src = (Path(__file__).resolve().parents[1] / "backend" / "runners"
           / "terraform_runner.py").read_text(encoding="utf-8")
    i = src.index("_warn_if_host_too_small(run[")
    window = src[max(0, i - 200):i + 200]
    assert "try:" in window and "except" in window, \
        "the capacity check is not wrapped; a probe failure could fail the run"
    body = src[src.index("def _warn_if_host_too_small("):src.index("def _auto_destroy_after_cancel(")]
    assert "set_run_status" not in body and "return False" not in body, \
        "the capacity check can fail a run"
