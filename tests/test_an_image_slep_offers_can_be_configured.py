"""Every image in SLEP's catalog must be one SLEP can actually configure.

openSUSE Leap 15.6 is in CLOUD_IMAGES, and SLEP built it, reached it over SSH,
added it to the inventory -- and then could not run a single task on it:

    suse-1 : ok=0  changed=0  unreachable=0  failed=1
    SyntaxError: future feature annotations is not defined

ansible-core's module preamble is `from __future__ import annotations`, which
needs Python 3.7+. Leap ships /usr/bin/python3 = 3.6. On the same run Ansible
discovered python3.14 on Arch, 3.12 on Ubuntu and 3.9 on Rocky and fell back to
bare python3 only on SUSE, because no versioned interpreter existed there to
find -- which is also the proof that installing one is enough.

Underneath it was a second gap with the same cause: the cloud-init setup script
knew apt-get, dnf and yum and not zypper, so on an openSUSE image EVERY install
in it silently did nothing. "unreachable=0" is why that went unnoticed -- the
image happens to ship sshd, so the VM was reachable and merely useless.
"""
import pathlib
import subprocess
import tempfile

import pytest
import yaml

from backend import infra


@pytest.fixture(scope="module")
def script() -> str:
    """The setup script as it is really delivered: rendered, parsed back out of
    the cloud-config. Asserting against the Python source would not prove the YAML
    survived, and a cloud-config that does not parse breaks every VM."""
    ci = infra._cloudinit("sysible", ["ssh-ed25519 AAAATEST k@h"], hashed_password="$6$a$b")
    doc = yaml.safe_load(ci)
    assert isinstance(doc, dict), "the rendered cloud-config is not a YAML mapping"
    for wf in doc.get("write_files", []):
        if str(wf.get("path", "")).endswith("slep-setup.sh"):
            return wf["content"]
    pytest.fail("no slep-setup.sh in the rendered cloud-config")


def test_the_setup_script_is_valid_shell(script):
    """It runs as root at first boot on every VM SLEP builds. A syntax error here
    is four broken VMs and no obvious reason why."""
    d = tempfile.mkdtemp()
    f = pathlib.Path(d, "s.sh")
    f.write_text(script)
    r = subprocess.run(["sh", "-n", str(f)], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr


@pytest.mark.parametrize("pkg", ["openssh-server", "qemu-guest-agent"])
def test_zypper_installs_what_apt_and_dnf_install(script, pkg):
    """The gap that made an openSUSE VM a no-op."""
    assert f"zypper --non-interactive install -y {pkg}" in script, script[:0] or pkg


def test_every_install_chain_that_knows_apt_also_knows_zypper(script):
    """Catches the NEXT package added to this script with the old three-way chain."""
    for line in script.split("\n"):
        if "apt-get install" in line and "dnf install" in line:
            assert "zypper" in line, "an install chain still skips openSUSE:\n" + line.strip()[:300]


def test_a_modern_python_is_installed_where_zypper_exists(script):
    assert "zypper" in script and "python311" in script, \
        "nothing installs an interpreter Ansible's modules can run on"
    line = [l for l in script.split("\n") if "python311" in l]
    assert line, "no python install line"
    assert "command -v zypper" in line[0], \
        "the SUSE python packages are attempted on non-SUSE images too: " + line[0][:200]


def test_the_system_python3_is_never_repointed(script):
    """cloud-init is itself executing on /usr/bin/python3 while this runs, and
    Leap's own tooling expects 3.6 there. Swapping it mid-boot is a way to break
    the very script doing the swapping."""
    for bad in ("ln -sf", "update-alternatives", "alternatives --set"):
        for line in script.split("\n"):
            if bad in line and "python" in line:
                pytest.fail(f"the setup script repoints the system python: {line.strip()[:200]}")


def test_arch_is_deliberately_not_given_pacman(script):
    """`pacman -Sy <pkg>` without a full upgrade is a partial upgrade, which Arch
    documents as unsupported and which can leave the VM unbootable. Arch's cloud
    image already ships sshd and the guest agent -- the run that exposed the SUSE
    problem had arch-1 at ok=7 -- so there is nothing to install and no reason to
    take that risk at first boot. Asserted so nobody "completes the set" later."""
    assert "pacman" not in script, \
        "pacman appeared in the first-boot script; see this test for why that is a trap"
