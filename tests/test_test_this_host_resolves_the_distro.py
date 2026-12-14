""""Test this host" went green on a host Prepare would refuse.

The readiness check printed the raw os-release ID and never resolved it:

    S os ok "$OSID (like $OSLIKE)"

So an unsupported distribution passed the check, and the operator found out
only after clicking Prepare, which exits 11 with "Unrecognised distribution".
A readiness check that cannot predict the step it is checking is decoration.

It now runs the SAME family mapping the prepare script runs -- one copy,
_FAMILY_SH, shared by both, with family_for() as the Python mirror. Three
copies of a case statement is how two of them drift.

The verdict is deliberately not a flat fail, because the check serves two
jobs. SLEP cannot INSTALL libvirt on a distro it has no package list for, but
it does not have to: a host that already has libvirt is perfectly usable, and
failing it would turn a working hand-built hypervisor red for a step it does
not need. So: family known -> ok; unknown but virsh present -> ok, said
plainly; unknown and no virsh -> failed, with the message Prepare would give.

These tests RUN the shell against a fake /etc/os-release rather than reading
the source for substrings -- the previous version of this step would have
passed any such reading.

Run: pytest tests/test_test_this_host_resolves_the_distro.py
"""
import os
import pathlib
import re
import subprocess

import pytest

import backend.hypervisor as h


def _os_step(tmp_path, os_release, with_virsh=False):
    """Run just the os step of CHECK_SH and return (status, detail)."""
    i = h.CHECK_SH.index("OSID=''; OSLIKE=''")
    j = h.CHECK_SH.index("# Both halves, because they fail", i)
    osrel = tmp_path / "os-release"
    osrel.write_text(os_release)
    b = tmp_path / "bin"
    b.mkdir(exist_ok=True)
    for t in ("sh", "printf", "sed", "tr", "head", "echo"):
        for src in ("/bin/" + t, "/usr/bin/" + t):
            if os.path.exists(src) and not (b / t).exists():
                (b / t).symlink_to(src)
                break
    if with_virsh:
        v = b / "virsh"
        v.write_text("#!/bin/sh\nexit 0\n")
        v.chmod(0o755)
    script = ("S() { printf 'SYSIBLE_STEP|%s|%s|%s\\n' \"$1\" \"$2\" \"$3\"; }\nset -u\n"
              + h.CHECK_SH[i:j].replace("/etc/os-release", str(osrel)))
    r = subprocess.run(["sh", "-c", script], capture_output=True, text=True,
                       env={"PATH": str(b)}, timeout=60)
    assert r.returncode == 0, r.stderr
    m = re.search(r"SYSIBLE_STEP\|os\|(\w+)\|(.*)", r.stdout)
    assert m, r.stdout + r.stderr
    return m.group(1), m.group(2)


@pytest.mark.parametrize("label,osrel,fam", [
    ("Arch", 'ID=arch\n', "arch"),
    ("Manjaro", 'ID=manjaro\nID_LIKE=arch\n', "arch"),
    # Not listed anywhere in SLEP: it reaches arch through ID_LIKE alone.
    ("EndeavourOS", 'ID=endeavouros\nID_LIKE=arch\n', "arch"),
    ("Ubuntu", 'ID=ubuntu\nID_LIKE=debian\n', "debian"),
    ("openSUSE Leap", 'ID="opensuse-leap"\nID_LIKE="suse opensuse"\n', "suse"),
    ("Rocky", 'ID="rocky"\nID_LIKE="rhel centos fedora"\n', "rhel"),
])
def test_a_supported_distro_resolves_to_its_family(tmp_path, label, osrel, fam):
    status, detail = _os_step(tmp_path, osrel)
    assert status == "ok", (label, detail)
    assert detail.endswith("-> " + fam), (label, detail)


def test_an_unpreparable_host_fails_the_check(tmp_path):
    """THE REPORTED GAP. It used to print "gentoo" and call that ok."""
    status, detail = _os_step(tmp_path, 'ID=gentoo\n')
    assert status == "failed", detail
    assert "Unrecognised distribution" in detail, detail


def test_the_failure_says_the_same_thing_prepare_would(tmp_path):
    """Two different wordings for one condition is two bugs to chase."""
    _, detail = _os_step(tmp_path, 'ID=gentoo\n')
    assert "install qemu-kvm, libvirt and virtinst on it by hand" in detail, detail
    assert "Unrecognised distribution" in h.PROVISION_SH


def test_a_hand_built_hypervisor_is_not_failed_for_its_distro(tmp_path):
    """SLEP cannot install packages here, and does not need to -- libvirt is
    already present, and the libvirt/vms steps decide whether it is usable.
    Failing it would turn a working hypervisor red for a step it never runs."""
    status, detail = _os_step(tmp_path, 'ID=gentoo\n', with_virsh=True)
    assert status == "ok", detail
    assert "libvirt is already here" in detail, detail


def test_no_os_release_is_still_reported(tmp_path):
    """Unchanged behaviour, kept because the branch moved. The path in the
    message reads as the temp file here -- the harness rewrites /etc/os-release
    throughout the script, message text included -- so match on the wording."""
    status, detail = _os_step(tmp_path, "")
    assert status == "failed", detail
    assert "os-release" in detail and "package family" in detail, detail


# ----------------------------------------------- one mapping, not three

def test_both_scripts_use_the_one_shared_mapping():
    """The check and the prepare script must never disagree about what SLEP
    supports -- which is exactly what they did while each had its own idea."""
    assert h._FAMILY_SH in h.PROVISION_SH
    assert h._FAMILY_SH in h.CHECK_SH
    assert h.PROVISION_SH.count("fam=arch") == 1, "a second copy has appeared"


@pytest.mark.parametrize("fam", h.FAMILIES)
def test_the_python_mirror_agrees_with_the_shell(fam):
    """family_for() is tested on its own elsewhere; this pins it to the shell
    that actually runs, so the mirror cannot drift from the original."""
    assert f"fam={fam}" in h._FAMILY_SH, fam


def test_the_check_hands_the_mapping_the_names_it_reads():
    """_FAMILY_SH reads ID/ID_LIKE; the check reads os-release with sed into
    OSID/OSLIKE rather than sourcing a file it is only inspecting. Without the
    bridge the mapping sees nothing and every distro is unrecognised -- which
    is how the first version of this change behaved."""
    assert 'ID="$OSID"; ID_LIKE="$OSLIKE"' in h.CHECK_SH
