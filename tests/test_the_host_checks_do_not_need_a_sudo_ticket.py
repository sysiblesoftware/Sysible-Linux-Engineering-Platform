"""Every host script must send the password with each sudo, not ride a ticket.

REPORTED as "slep hypervisor sudo passwords don't seem to be working", and the
step list said it exactly:

    ok  Administrative access   sudo accepted
    ok  Identify the distribution
    ok  CPU virtualisation
    X   Install KVM and libvirt  sudo: a password is required

The validate proved the password was right and the very next sudo refused it.
The pattern was `sudo -S -v` once, wipe the password, then `sudo -n` for every
call after -- which depends on a cached sudo ticket whose keying in a TTY-less
ssh session varies with tty_tickets, with whether a terminal exists at all, and
with the sudo version. Nothing here can tell which applied on somebody else's
host, so the dependency is removed rather than diagnosed.

PROVISION_SH was fixed and the SHARED PREAMBLE was not, so storage permissions,
fix permissions and why-no-IP went on failing the same way for another round.
That is what this file is really guarding: the fix has to hold in every script,
not in the one that was reported.
"""
import pytest

from backend import hypervisor as H

SCRIPTS = {
    "PROVISION_SH": H.PROVISION_SH,
    "_PREAMBLE_SH": H._PREAMBLE_SH,
    "WHY_NO_IP_SH": H.WHY_NO_IP_SH,
    "CHECK_SH": H.CHECK_SH,
}


@pytest.mark.parametrize("name", sorted(SCRIPTS))
def test_no_script_relies_on_a_cached_sudo_ticket(name):
    src = SCRIPTS[name]
    assert "SUDO='sudo -n'" not in src, (
        f"{name} still sets SUDO to `sudo -n`, so every privileged step after the "
        "first depends on a ticket that a non-interactive ssh session may not keep")


@pytest.mark.parametrize("name", sorted(SCRIPTS))
def test_every_script_passes_the_password_to_each_sudo(name):
    src = SCRIPTS[name]
    assert "_sudo() { printf '%s\\n' \"$SUDOPW\" | sudo -S -p '' \"$@\"; }" in src, (
        f"{name} has no _sudo helper, so it cannot be giving the password to each call")


@pytest.mark.parametrize("name", ["PROVISION_SH", "_PREAMBLE_SH", "WHY_NO_IP_SH"])
def test_the_password_is_not_wiped_before_the_work(name):
    """`SUDOPW=''` immediately after validating is the bug itself: it throws away
    the only thing the later sudo calls could have used."""
    src = SCRIPTS[name]
    head = src.split("_sudo()", 1)[0]
    assert "SUDOPW=''" in head, f"{name} never initialises SUDOPW"
    # After the helper is defined, the password must survive until the end.
    body = src.split("_sudo()", 1)[1]
    first_wipe = body.find("SUDOPW=''")
    if first_wipe != -1:
        tail = body[first_wipe:]
        assert "sudo" not in tail.replace("SUDOPW", ""), (
            f"{name} wipes SUDOPW while sudo calls still follow it")


def test_the_vm_process_probe_also_carries_the_password():
    """as_qemu's unprivileged branch ran `sudo -n -u ... -g ...` on the same
    ticket, so the storage probe failed for the same reason the steps did."""
    assert "_sudo -u \"$QU\" -g \"$QG\"" in H._QEMU_ID_SH, (
        "as_qemu still uses a ticket-dependent sudo to become the VM process")


# ---------------------------------------------------------------------------
# THE COST OF PUTTING THE PASSWORD ON STDIN
# ---------------------------------------------------------------------------
# Sending the password to each sudo removed the ticket dependency and introduced
# a quieter failure in its place: sudo's stdin is now spoken for, so
#
#     printf '%s\n' "$rule" | $SUDO tee -a "$FILE"
#
# loses its input entirely. sudo consumes the password line, tee reads EOF and
# writes nothing, and every exit status in the pipeline is still 0. The apparmor
# rule stopped being written the moment the shared preamble changed, and three of
# the four scripts had no test that would notice, because the tests that execute
# these scripts need apparmor on the machine running them and skip everywhere
# else. CI caught it; nothing local did.
#
# Demonstrated rather than assumed: with a stub sudo that consumes one line of
# stdin and execs the rest, the pipeline above writes 0 bytes.

import re as _re


@pytest.mark.parametrize("name", sorted(SCRIPTS))
def test_no_script_pipes_data_into_a_privileged_command(name):
    """The data has to be an ARGUMENT, with the redirection inside the privileged
    shell -- see _append_root."""
    # SHELL COMMENTS ARE NOT CODE. The preamble now explains this very hazard in
    # a comment that contains the offending pattern verbatim, so matching the raw
    # text fails on the explanation rather than on anything executable. That is
    # the third time today a check has matched prose instead of code in this
    # tree; it is cheaper to strip comments than to keep rewording them.
    offenders = [l.strip() for l in SCRIPTS[name].split("\n")
                 if not l.lstrip().startswith("#")
                 and _re.search(r"(?<!\|)\|\s*\$SUDO\b", l)]
    assert not offenders, (
        f"{name} pipes data into $SUDO, which now eats stdin for the password, so "
        f"the command receives nothing:\n  " + "\n  ".join(offenders))


def test_appending_as_root_keeps_the_text_out_of_stdin():
    assert "_append_root()" in H._PREAMBLE_SH, (
        "there is no safe way to append to a root-owned file, so the next one "
        "written will be a pipe into $SUDO again")
    body = H._REPAIR_BODY
    assert "_append_root /etc/libvirt/qemu.conf" in body, "qemu.conf is not appended safely"
    assert body.count('_append_root "$ABS') == 2, (
        "the apparmor rule is not written through the safe helper")


def test_appending_still_works_when_running_as_root():
    """SUDO is empty for a root session, and calling _sudo there would invoke a
    sudo that need not even be installed."""
    assert 'if [ -z "$SUDO" ]; then' in H._PREAMBLE_SH, (
        "_append_root always goes through sudo, including as root")
