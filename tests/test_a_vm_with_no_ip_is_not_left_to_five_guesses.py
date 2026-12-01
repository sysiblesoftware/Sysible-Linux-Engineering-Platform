"""A lease timeout points at the diagnostic built for it.

The dmacvicar provider ends a failed apply with five numbered questions:

    couldn't retrieve IP address of domain id: e3afd6a6-...
    1) is the domain running properly?
    2) has the network interface an IP address?
    3) Networking issues on your libvirt setup?
    4) is DHCP enabled on this Domain's network?
    5) if you use bridge network, the domain should have the pkg qemu-agent installed

Every one of them is about networking, and the cause frequently is not. The
generated domain's serial console is a pty, which is not retained -- but qemu's
own stderr IS kept for every started domain in /var/log/libvirt/qemu/<name>.log,
and that is where a real cause such as "Could not open ...qcow2: Permission
denied" sits while the operator is being sent to inspect DHCP, bridges and the
guest agent.

SLEP already had the diagnostic that reads precisely that -- state, lease, qemu
log, security denial -- and the run log never mentioned it. Reported after a real
apply left three VMs created, started and address-less, with those five questions
and no hint that the answer was one click away.
"""
import re
from pathlib import Path

import pytest

from backend.runners import terraform_runner as tr

HERE = Path(__file__).resolve().parents[1]
RUNNER_SRC = (HERE / "backend" / "runners" / "terraform_runner.py").read_text(encoding="utf-8")
HV_VIEW = (HERE / "webgui" / "frontend" / "src" / "views" / "Hypervisors.jsx").read_text(encoding="utf-8")

# Copied verbatim from a real failing run (SLEP run #16).
REAL_ERROR = (
    "Error: couldn't retrieve IP address of domain id: "
    "e3afd6a6-a817-400b-8707-22ed984d4491. Please check following: \n"
    "1) is the domain running properly? \n"
)

HOST_CPU_TF = 'resource "libvirt_domain" "vm_ubuntu" {\n  cpu {\n    mode = "host-passthrough"\n  }\n}\n'


def _code(src: str) -> str:
    """Source with comments and docstrings dropped, so no assertion here can be
    satisfied by prose describing the behaviour instead of the behaviour."""
    src = re.sub(r'""".*?"""', '""', src, flags=re.S)
    src = re.sub(r"(?<!['\"])#.*$", "", src, flags=re.M)
    return src


# --------------------------------------------------------------------- the trigger

def test_the_signature_matches_what_the_provider_actually_prints():
    """Asserted against the real error text, not against the phrasing I remember."""
    assert any(sig in REAL_ERROR for sig in tr._NO_IP_ERR), tr._NO_IP_ERR


def test_the_guidance_is_emitted_only_after_every_self_heal_has_run(monkeypatch):
    """A retry that succeeded must not print advice about a failure that is over,
    so the emit has to sit after the -refresh=false retry, not beside the error."""
    src = _code(RUNNER_SRC)
    i_retry = src.index("rc = run_action(upgrade=False, refresh=False)")
    i_emit = src.index("for _ln in _no_ip_guidance(")  # the CALL, not the def
    assert i_emit > i_retry, "the pointer is printed before the last self-heal retry"
    m = re.search(r"if rc != 0 and action == \"apply\" and _log_has\(_NO_IP_ERR\)", src)
    assert m, "the pointer is not gated on a failed apply carrying the signature"


# --------------------------------------------------------------------- what it says

def test_it_names_the_qemu_log_the_provider_never_reads(monkeypatch):
    monkeypatch.setattr(tr.db, "project_dir", lambda pid: Path("/nonexistent"))
    text = "\n".join(tr._no_ip_guidance(1))
    assert "/var/log/libvirt/qemu/" in text, text


def test_it_names_the_diagnostic_the_operator_should_click(monkeypatch):
    monkeypatch.setattr(tr.db, "project_dir", lambda pid: Path("/nonexistent"))
    text = "\n".join(tr._no_ip_guidance(1))
    assert "Why did a VM get no IP?" in text, text
    assert "Check storage permissions" in text, text


def test_the_button_it_names_still_exists_under_that_name():
    """The run log tells the operator to click something by name. Rename the action
    and the advice becomes a wild goose chase, so the two are pinned together."""
    for label in ("Why did a VM get no IP?", "Check storage permissions", "Fix permissions"):
        assert label in HV_VIEW, f"the run log points at “{label}”, which no longer exists in the UI"


def test_it_says_the_diagnostic_changes_nothing(monkeypatch):
    """An operator staring at a half-built project will not run a suggested action
    that might make it worse. The read-only part is the reason they will click."""
    monkeypatch.setattr(tr.db, "project_dir", lambda pid: Path("/nonexistent"))
    text = "\n".join(tr._no_ip_guidance(1))
    assert "changes nothing" in text.lower(), text


# ------------------------------------------------------------------ what it excludes

def test_the_host_cpu_is_reported_as_already_ruled_out(tmp_path, monkeypatch):
    (tmp_path / "main.tf").write_text(HOST_CPU_TF)
    monkeypatch.setattr(tr.db, "project_dir", lambda pid: tmp_path)
    out = " ".join(tr._no_ip_already_excluded(1))
    assert "host CPU" in out, out
    assert "glibc" in out, out


def test_an_emulated_cpu_is_not_claimed_to_be_ruled_out(tmp_path, monkeypatch):
    """The exclusion must be read from the file, not assumed. A project generated
    before host-passthrough is exactly the one where this IS the cause."""
    (tmp_path / "main.tf").write_text('resource "libvirt_domain" "vm_ubuntu" {\n}\n')
    monkeypatch.setattr(tr.db, "project_dir", lambda pid: tmp_path)
    out = " ".join(tr._no_ip_already_excluded(1))
    assert "host CPU" not in out, out


def test_a_leftover_guest_agent_is_not_claimed_to_be_ruled_out(tmp_path, monkeypatch):
    (tmp_path / "main.tf").write_text(HOST_CPU_TF.replace("  cpu {", "  qemu_agent = true\n  cpu {"))
    monkeypatch.setattr(tr.db, "project_dir", lambda pid: tmp_path)
    out = " ".join(tr._no_ip_already_excluded(1))
    assert "guest agent" not in out, out
    assert "host CPU" in out, "the other exclusion was dropped along with it"


def test_no_terraform_on_disk_claims_nothing(monkeypatch):
    monkeypatch.setattr(tr.db, "project_dir", lambda pid: Path("/nonexistent"))
    assert tr._no_ip_already_excluded(1) == []


def test_the_guidance_still_stands_alone_without_exclusions(monkeypatch):
    """An unreadable main.tf must not cost the operator the pointer itself."""
    monkeypatch.setattr(tr.db, "project_dir", lambda pid: Path("/nonexistent"))
    lines = tr._no_ip_guidance(1)
    assert len(lines) >= 6
    assert "Why did a VM get no IP?" in "\n".join(lines)
