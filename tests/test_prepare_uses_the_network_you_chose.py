"""Preparing a host must build the network and pool THAT HOST IS SET TO.

REPORTED, with the hypervisor's own card reading "network homelab / pool
default" one line above the run that said:

    ✗ Network: No active 'default' network. Either define one on the host, or
      point the project at a bridge instead.

and, from the check on the same screen minutes earlier, "network 'homelab' is
active". The operator's follow-up was two words: "I choose homelab".

WHAT WAS WRONG. There are two scripts. CHECK_SH was taught to read SYSIBLE_NET
and SYSIBLE_POOL when this was first reported ("Why is this trying to find a
default network. I have designated the network"). PROVISION_SH -- the one that
does the work -- still had `default` written into all thirteen of its virsh
calls, and neither provision endpoint passed the names at all. So the check
passed on homelab and the prepare failed on default, on the same host, in the
same panel.

AND ONE THING THAT CANNOT BE DONE. When the chosen network is missing, prepare
used to define libvirt's stock /usr/share/libvirt/networks/default.xml. virsh
net-define takes the name from inside the file, so that can only ever produce a
network called `default` -- it cannot create `homelab`, and on a host that
wanted homelab it would quietly add a second network nobody asked for. That
branch is now reached only when `default` is what was actually chosen;
otherwise the step fails and says so in the operator's own words.

These RUN the script against a fake virsh rather than reading it. The bug that
shipped was a name inside a shell string, which reads fine.

Run: pytest tests/test_prepare_uses_the_network_you_chose.py
"""
import os
import subprocess
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__))), "backend"))
import hypervisor  # noqa: E402

VIRSH = r"""#!/bin/sh
# Every call is recorded. What exists is whatever EXISTING lists.
echo "$@" >> "$VIRSH_LOG"
cmd=""; name=""
for a in "$@"; do
  case "$a" in
    -c|qemu:///system) ;;
    *) if [ -z "$cmd" ]; then cmd="$a"; elif [ -z "$name" ]; then name="$a"; fi ;;
  esac
done
case "$cmd" in
  net-info|net-start|net-autostart|pool-info|pool-start|pool-build|pool-autostart)
    for e in $EXISTING; do
      if [ "$e" = "$name" ]; then
        printf 'Name:        %s\nActive:      yes\nState:       running\n' "$name"
        exit 0
      fi
    done
    exit 1 ;;
  version) echo "Running hypervisor: QEMU 8.2.2"; exit 0 ;;
esac
exit 0
"""

TRUE = "#!/bin/sh\nexit 0\n"

# This container has no /dev/kvm and no vmx/svm, and the script -- correctly --
# refuses to prepare such a host and exits 12 before it ever reaches the network.
# Only the one probe is answered; everything else is the real grep.
GREP = r"""#!/bin/sh
case "$*" in *"(vmx|svm)"*) exit 0 ;; esac
exec /usr/bin/grep "$@"
"""
# `-v` is the script's "can I sudo at all" probe, and it is the FIRST thing it
# runs: answer it wrong and everything below exits 10 with an empty log, which
# looks exactly like the feature being broken.
SUDO = ('#!/bin/sh\n'
        'while [ "$1" = "-S" ] || [ "$1" = "-p" ] || [ "$1" = "" ]; do shift; done\n'
        '[ "$1" = "-v" ] && exit 0\n'
        'exec "$@"\n')


def _run(tmp_path, existing, net="homelab", pool="homelab-pool",
         agent_user="", me="slepuser"):
    """Run the real PROVISION_SH with a fake virsh. Returns (steps, virsh log)."""
    binp = tmp_path / "bin"
    binp.mkdir()
    (binp / "virsh").write_text(VIRSH)
    (binp / "sudo").write_text(SUDO)
    (binp / "grep").write_text(GREP)
    for n in ("service", "rc-service", "rc-update",
              "apt-get", "dnf", "yum", "zypper", "pacman", "apk", "virt-install"):
        (binp / n).write_text(TRUE)
    # systemctl is asked what the Sysible agent runs as; usermod records every
    # account it is told to add to a group, and getent/id answer for them.
    (binp / "systemctl").write_text(
        '#!/bin/sh\n'
        'case "$*" in *"-p User"*sysible-agent*) printf "%s\\n" "${AGENT_USER:-}";; esac\n'
        'exit 0\n')
    (binp / "usermod").write_text(
        '#!/bin/sh\necho "usermod $*" >> "$VIRSH_LOG"\nexit 0\n')
    (binp / "getent").write_text(
        '#!/bin/sh\n'
        '[ "$1" = group ] && case "$2" in libvirt|kvm) exit 0;; *) exit 2;; esac\n'
        'exec /usr/bin/getent "$@"\n')
    (binp / "id").write_text(
        '#!/bin/sh\n'
        'case "$1" in\n'
        '  -un) echo "${ME:-slepuser}"; exit 0;;\n'
        '  -u) if [ -n "$2" ]; then [ "$2" = "${AGENT_USER:-}" ] && { echo 4242; exit 0; }; exit 1; fi\n'
        '      echo "${MEUID:-1000}"; exit 0;;\n'
        'esac\nexit 0\n')
    for f in binp.iterdir():
        os.chmod(f, 0o755)
    log = tmp_path / "virsh.log"
    log.write_text("")
    env = dict(os.environ,
               PATH=f"{binp}:/usr/bin:/bin", VIRSH_LOG=str(log),
               EXISTING=existing, SYSIBLE_NET=net, SYSIBLE_POOL=pool,
               AGENT_USER=agent_user, ME=me)
    r = subprocess.run(["bash", "-c", hypervisor.PROVISION_SH], env=env,
                       capture_output=True, text=True, timeout=180,
                       stdin=subprocess.DEVNULL)
    steps = {}
    for line in r.stdout.splitlines():
        if line.startswith(hypervisor.MARK + "|"):
            p = line.split("|", 3)
            if len(p) >= 4:
                steps[p[1]] = (p[2], p[3])
    assert steps, f"the script emitted no steps at all:\n{r.stdout}\n{r.stderr}"
    return steps, log.read_text()


def test_it_asks_about_the_network_that_was_chosen(tmp_path):
    steps, log = _run(tmp_path, existing="homelab homelab-pool")
    assert "net-info homelab" in log, \
        f"prepare never looked at homelab. It ran:\n{log}"
    assert "net-info default" not in log, (
        "prepare still asks the host about 'default' on a hypervisor set to "
        f"homelab -- this is the reported bug:\n{log}")


def test_the_chosen_network_being_up_is_a_pass(tmp_path):
    steps, _ = _run(tmp_path, existing="homelab homelab-pool")
    status, detail = steps["network"]
    assert status == "ok", f"homelab is active and prepare still failed: {detail}"
    assert "homelab" in detail, f"the step does not name the network: {detail}"


def test_the_chosen_pool_being_up_is_a_pass(tmp_path):
    steps, log = _run(tmp_path, existing="homelab homelab-pool")
    assert "pool-info default" not in log, f"prepare still builds 'default':\n{log}"
    status, detail = steps["pool"]
    assert status == "ok" and "homelab-pool" in detail, detail


def test_a_missing_network_is_named_not_replaced(tmp_path):
    # The host has no homelab. It must say so about HOMELAB, and it must not
    # define the stock default.xml, which could only ever create 'default'.
    steps, log = _run(tmp_path, existing="homelab-pool")
    status, detail = steps["network"]
    assert status == "failed"
    assert "homelab" in detail, \
        f"the failure does not name the network the operator chose: {detail}"
    assert "net-define" not in log, (
        "prepare tried to define libvirt's stock network on a host that asked "
        f"for homelab -- net-define takes the name from the XML:\n{log}")


STOCK = ("/usr/share/libvirt/networks/default.xml",
         "/usr/share/libvirt/networks/default-network.xml")


def test_a_host_that_really_uses_default_is_unchanged(tmp_path):
    """The ordinary case must keep behaving exactly as it did."""
    steps, log = _run(tmp_path, existing="", net="default", pool="default")
    assert steps["network"][0] == "failed"
    assert "No active 'default' network" in steps["network"][1], \
        f"the wording for a real default host changed: {steps['network'][1]}"
    assert "net-info default" in log
    if any(os.path.exists(x) for x in STOCK):
        # libvirt's stock XML is installed here, so the define branch is live
        # and must still be taken -- for 'default', and only for 'default'.
        assert "net-define" in log, \
            f"a host set to 'default' no longer gets libvirt's stock network:\n{log}"


def test_both_provision_endpoints_pass_the_names():
    """A perfect script that is never told the names is the same bug."""
    app = open(os.path.join(os.path.dirname(os.path.dirname(
        os.path.abspath(__file__))), "backend", "app.py"), encoding="utf-8").read()
    calls = [i for i in range(len(app)) if app.startswith("hypervisor.PROVISION_SH", i)]
    assert len(calls) == 2, f"expected two provision call sites, found {len(calls)}"
    for i in calls:
        window = app[max(0, i - 400):i + 400]
        assert "SYSIBLE_NET=" in window and "SYSIBLE_POOL=" in window, (
            "a provision call site does not hand the host's own names to the "
            "script:\n" + window)


# ------------------------------- and the OTHER account that needs libvirt

def test_the_sysible_agent_is_added_to_the_libvirt_group(tmp_path):
    """REPORTED from the Controller console's Virtual Machines tab, on a host
    SLEP had already prepared successfully:

        error: failed to connect to the hypervisor
        error: authentication unavailable: no polkit agent available to
               authenticate action 'org.libvirt.unix.manage'

    "it ran as admin who wasn't in that group ... That should be a slep
    hypervisor create function to put that user in that group."

    Prepare granted libvirt access to `$me` -- the account SLEP arrives as over
    SSH -- and to nothing else. The Controller's agent runs as whatever account
    it was installed under, and libvirt refers anyone who is neither root nor in
    the group to polkit, which a dispatched command cannot answer. One machine,
    a working hypervisor for SLEP and a dead tab for the Controller."""
    steps, log = _run(tmp_path, existing="homelab homelab-pool", agent_user="admin")
    assert "usermod -aG libvirt admin" in log, \
        f"the agent's account was never added:\n{log}"
    step = steps.get("agent")
    assert step and step[0] == "ok", f"nothing reported it: {steps}"
    assert "admin" in step[1] and "restart" in step[1].lower(), (
        "a long-lived process keeps the groups it started with, so the step has "
        f"to say it must be restarted: {step[1]}")


def test_the_ssh_account_is_still_added(tmp_path):
    steps, log = _run(tmp_path, existing="homelab homelab-pool", agent_user="admin")
    assert "usermod -aG libvirt slepuser" in log, \
        f"the account SLEP logs in as lost its grant:\n{log}"
    assert steps["group"][0] == "ok"


def test_a_host_with_no_agent_reports_nothing(tmp_path):
    steps, log = _run(tmp_path, existing="homelab homelab-pool", agent_user="")
    assert "agent" not in steps, \
        f"a host with no Sysible agent got a step about one: {steps.get('agent')}"


def test_the_same_account_is_not_done_twice(tmp_path):
    steps, log = _run(tmp_path, existing="homelab homelab-pool",
                      agent_user="slepuser", me="slepuser")
    assert "agent" not in steps, \
        "the agent step fired for the account SLEP had already handled"
    assert log.count("usermod -aG libvirt slepuser") == 1, log


def test_an_agent_running_as_root_is_left_alone(tmp_path):
    steps, log = _run(tmp_path, existing="homelab homelab-pool", agent_user="root")
    assert "agent" not in steps, "root needs no group, and was given a step anyway"
    assert "usermod -aG libvirt root" not in log, log
