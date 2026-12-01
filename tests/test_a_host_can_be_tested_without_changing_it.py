"""There was no way to ask a host whether it is actually a hypervisor.

REPORTED as "there's no way to test the hypervisor from here". The question an
operator has is not "can I open a TCP connection" but "is this a working
hypervisor, and if not, which part is missing" -- so the check reports the same
chain Prepare builds, step by step, and the first failing line is the answer.

It must change NOTHING. A test you cannot safely run on a production hypervisor,
or on a host before preparing it, is not a test.
"""
import pytest

from backend import hypervisor as H

# Anything that installs, enables, starts, defines or builds. Note the trailing
# context on the virsh ones: `pool-info` and `net-info` are reads and must stay.
FORBIDDEN = [
    "apt-get install", "apt install", "dnf install", "yum install", "zypper install",
    "pacman -S", "apk add",
    "systemctl start", "systemctl enable", "systemctl restart",
    "pool-define", "pool-build", "pool-start", "pool-autostart",
    "net-define", "net-start", "net-autostart",
    "usermod", "modprobe", "chmod", "chown", "setfacl",
]


@pytest.mark.parametrize("bad", FORBIDDEN)
def test_the_check_changes_nothing_on_the_host(bad):
    assert bad not in H.CHECK_SH, (
        f"CHECK_SH contains {bad!r}, so 'Test this host' is not read-only and "
        "cannot be offered for a production hypervisor")


def test_it_reports_the_whole_chain_prepare_builds():
    """Each of these is a separate reason a host cannot run a VM, with a different
    fix. Collapsing them into one verdict is what made the old flow unreadable."""
    for key in ("ssh", "sudo", "os", "virt", "libvirt", "pool", "network", "vms"):
        assert f"S {key} " in H.CHECK_SH, f"the check never reports a {key!r} step"


def test_sudo_failing_does_not_end_the_check():
    """Most of what it looks at needs no root, and a check that stops at the first
    missing privilege answers less than was asked. PROVISION_SH exits 10 there;
    this one must not."""
    assert "exit 10" not in H.CHECK_SH, (
        "the check aborts when sudo is refused, so a host with a wrong password "
        "reports nothing about its CPU, its libvirt or its network")


def test_every_step_key_has_a_name_an_operator_can_read():
    """PERM_STEP_LABELS was once defined, tested, and never actually reached
    parse_steps -- so the UI showed raw keys like "fixed_vols"."""
    table = dict(H.STEP_LABELS)
    table.update(H.CHECK_STEP_LABELS)
    for key in ("ssh", "sudo", "os", "virt", "libvirt", "pool", "network", "vms"):
        assert key in table, f"{key!r} would render as its raw key"
        assert table[key] != key, f"{key!r} has no readable label"


def test_the_endpoint_parses_the_steps_and_names_what_is_missing(client, monkeypatch):
    import backend.app as A
    out = "\n".join([
        "SYSIBLE_STEP|ssh|ok|reached kvm1 as sysible",
        "SYSIBLE_STEP|sudo|ok|password accepted",
        "SYSIBLE_STEP|virt|ok|hardware virtualisation present",
        "SYSIBLE_STEP|libvirt|failed|libvirtd is not answering",
    ])
    monkeypatch.setattr(A, "_run_on_hypervisor", lambda *a, **k: (True, out, ""))
    r = client.post("/infra/hypervisor-check",
                    json={"host": "10.0.0.5", "user": "root", "password": "x"})
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["ok"] is False
    assert [s["step"] for s in d["steps"]] == ["ssh", "sudo", "virt", "libvirt"]
    assert d["steps"][0]["label"] == "Reach the host", d["steps"][0]
    assert "libvirt daemon" in d["output"], (
        f"the verdict does not name the step that stopped it: {d['output']!r}")


def test_a_host_that_passes_everything_is_said_to_be_working(client, monkeypatch):
    import backend.app as A
    out = "\n".join([
        "SYSIBLE_STEP|ssh|ok|reached kvm1",
        "SYSIBLE_STEP|libvirt|ok|answering",
        "SYSIBLE_STEP|pool|ok|default pool is running",
        "SYSIBLE_STEP|network|ok|default network is active",
    ])
    monkeypatch.setattr(A, "_run_on_hypervisor", lambda *a, **k: (True, out, ""))
    r = client.post("/infra/hypervisor-check",
                    json={"host": "10.0.0.5", "user": "root", "password": "x"})
    d = r.json()
    assert d["ok"] is True, d
    assert "working" in d["output"].lower(), d["output"]
