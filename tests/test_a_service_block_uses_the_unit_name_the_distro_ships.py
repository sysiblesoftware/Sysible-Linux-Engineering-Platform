"""A building block must name the unit the host actually has.

Found while adding the apt refresh to "NTP / chrony": the block installed the
package and then started `chronyd`, which does not exist on Debian or Ubuntu.
The package is called chrony on every distro the platform ships images for, so
the install succeeded and only the service task failed --

    Could not find the requested service chronyd: host

-- which reads like the install silently did nothing.

Verified from the distributions' own package file lists rather than recalled:

  packages.ubuntu.com/noble/amd64/chrony/filelist
      systemd/system/chrony.service, systemd/system/chrony-wait.service
      -- and NO chronyd.service.
  Arch renamed its unit chrony -> chronyd in 3.1-2 (bugs.archlinux.org/task/55324),
  and RHEL, Fedora and SUSE all use upstream's chronyd.service.

So the split is Debian-family on one side and everyone else on the other, which
is a thing to template, not to pick. This is a well-trodden mistake rather than
an obscure one: the same hardcoding is what made cloud-init restart the wrong
service (bugzilla.redhat.com/2552941) and ipa-client-install fail on a
non-existent chrony.service (launchpad.net/bugs/1966181).

The matching trap for openssh is left deliberately alone and is NOT asserted
here: `ansible.builtin.service: name: sshd` appears in "Full playbook skeleton",
where Ubuntu ships ssh.service and only gains the sshd alias once the unit is
enabled. It is an unreachable handler in a syntax example -- nothing in the
skeleton notifies it -- and swapping sshd for ssh would simply move the trap to
RHEL. If that handler ever becomes reachable, it needs the same treatment.
"""
import json
import os
import re
import shutil
import subprocess

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
SRC = os.path.join(os.path.dirname(HERE), "webgui", "frontend", "src")
SNIPPETS = os.path.join(SRC, "ansibleSnippets.js")

pytestmark = pytest.mark.skipif(shutil.which("node") is None,
                                reason="node is not installed")

# Units whose name differs between the Debian family and everyone else. A block
# naming one of these flatly is wrong on one side of that line no matter which
# spelling it picks.
SPLIT_UNITS = {
    "chronyd": "chrony",      # Debian/Ubuntu ship chrony.service
    "chrony": "chronyd",      # RHEL/SUSE/Arch ship chronyd.service
}


def _all_items():
    code = (
        f"import * as S from {json.dumps(SNIPPETS)};\n"
        "process.stdout.write(JSON.stringify("
        "{play: S.PLAY_GROUPS, task: S.SNIPPET_GROUPS}));\n"
    )
    r = subprocess.run(["node", "--input-type=module", "-e", code],
                       capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stderr
    g = json.loads(r.stdout)
    return [(grp["group"], it)
            for coll in (g["play"], g["task"])
            for grp in coll for it in grp["items"]]


def _named(name):
    for _, it in _all_items():
        if it["name"] == name:
            return it
    raise AssertionError(f"the {name!r} building block is gone")


def test_the_chrony_block_does_not_hardcode_one_familys_unit_name():
    """THE BUG. Starting chronyd on Ubuntu fails after the install succeeded."""
    y = _named("NTP / chrony")["yaml"]
    service = re.search(r"service:.*?name:\s*(.+)", y, re.S)
    assert service, "the chrony block no longer starts a service at all"
    name = service.group(1).splitlines()[0].strip()
    assert "{{" in name and "chrony" in name and "chronyd" in name, (
        f"the chrony block starts {name} flatly. Debian and Ubuntu ship the "
        "unit as chrony.service and RHEL, SUSE and Arch as chronyd.service, so "
        "one hardcoded name is always wrong on one of them -- and the package "
        "installs fine either way, so the failure looks unrelated to the name.")


def test_the_chrony_block_tells_the_reader_why_it_is_templated():
    """A ternary in a YAML file reads like someone being clever unless it says
    what it is for. The next person to tidy this up needs the reason."""
    y = _named("NTP / chrony")["yaml"]
    assert "chrony.service" in y and "chronyd.service" in y, (
        "nothing in the block explains that the unit name differs by distro, so "
        "the template looks like noise and invites being simplified back into "
        "the bug")


def test_no_block_starts_a_split_named_unit_without_templating_it():
    """THE CLASS, for the next block that starts one of these daemons."""
    offenders = []
    for grp, it in _all_items():
        y = it["yaml"]
        for task in re.finditer(r"(?:ansible\.builtin\.)?(?:service|systemd|"
                                r"systemd_service):\s*\{?\s*name:\s*([^,\n}]+)", y):
            name = task.group(1).strip().strip('"\'')
            if name in SPLIT_UNITS:
                offenders.append(f"{grp} / {it['name']}: name: {name} "
                                 f"(the other half calls it {SPLIT_UNITS[name]})")
    assert not offenders, (
        "blocks naming a unit whose name differs between the Debian family and "
        "the rest, with no template to choose:\n  " + "\n  ".join(offenders))
