"""python3-sysible pointed at the interpreter it exists to avoid.

REPORTED from a live run, with the inventory variable set CORRECTLY:

    fatal: [suse-lab-1]: ... "module_stdout": "... from __future__ import
      annotations ... SyntaxError: future feature annotations is not defined"

and, in the same run, for every other image:

    [WARNING]: Host 'rocky-lab-1' is using the discovered Python interpreter at
    '/usr/bin/python3.9' ...

The absent warning on the SUSE hosts is the evidence: no discovery happened
there, so they DID have ansible_python_interpreter set -- and it still resolved
to a 3.6.

The symlink loop ended with a bare `/usr/bin/python3` fallback and linked
whatever was there. On Leap that is 3.6. So when the zypper install of
python311/312/313 earlier in cloud-init failed, the link was created pointing at
exactly the interpreter the link exists to avoid: a name that looks right,
resolving to one that cannot parse a module. And that install's output went to
/dev/null, so nothing anywhere recorded why it failed.

Two changes, and the second depends on the first:

  * THE LINK IS ONLY MADE IF THE INTERPRETER CAN RUN A MODULE -- asked of the
    interpreter itself, not inferred from its filename. When nothing qualifies
    there is no link, and the run fails as "The module interpreter ... was not
    found", which is true, names the file, and already has its own help text.

  * BUILT VMs NOW DEFAULT to that path. Asked for as "I can only put the
    environment variables into the inventory after the VMs have been created so
    I can't put it in during the build phase. Can we default to python3-sysible
    so we don't hit a problem?" -- safe ONLY because of the change above. While
    the link fell back to /usr/bin/python3 this default would have GUARANTEED
    the 3.6 failure on Leap rather than risked it.

Run: pytest tests/test_a_built_vm_gets_a_python_that_works.py
"""
import os
import pathlib
import re
import stat
import subprocess

import pytest

import sys
sys.path.insert(0, ".")
from backend import infra    # noqa: E402

APP_SRC = (pathlib.Path(__file__).resolve().parents[1] / "backend" / "app.py").read_text()


def _cloudinit():
    return infra.generate("libvirt", {"count": 1, "base_image": "x",
                                      "ssh_user": "clouduser"},
                          managed_key="ssh-ed25519 AAAAK managed")["cloudinit.cfg"]


def _link_command(ci):
    """The real runcmd line that creates the symlink, out of the real cloud-init."""
    for line in ci.splitlines():
        if "python3-sysible" in line and "ln -sf" in line:
            return line.strip().lstrip("-").strip().strip('"\'')
    raise AssertionError("no symlink line in the generated cloud-init")


# --- the behaviour, executed ------------------------------------------------

def _sandbox(tmp_path, versions):
    """Fake /usr/bin/python3* that answer sys.version_info like the real ones."""
    binr = tmp_path / "bin"
    binr.mkdir(exist_ok=True)
    for name, (maj, mnr) in versions.items():
        p = binr / name
        p.write_text("#!/bin/sh\nexec %s -c 'import sys; raise SystemExit("
                     "0 if (%d, %d) >= (3, 9) else 1)'\n"
                     % (sys.executable, maj, mnr))
        p.chmod(p.stat().st_mode | stat.S_IEXEC)
    return binr


def _run_link(tmp_path, versions):
    cmd = _link_command(_cloudinit())
    binr = _sandbox(tmp_path, versions)
    local = tmp_path / "local"
    cmd = cmd.replace("/usr/local/bin", str(local)).replace("/usr/bin", str(binr))
    cmd = cmd.replace("/var/log/sysible-python.log", str(tmp_path / "py.log"))
    subprocess.run(["sh", "-c", cmd], check=False, timeout=60,
                   capture_output=True, text=True)
    link = local / "python3-sysible"
    return os.readlink(link) if link.is_symlink() else None


def test_a_leap_vm_with_only_python36_gets_no_link(tmp_path):
    """THE REPORTED BUG. A link to 3.6 is worse than no link: it looks right."""
    assert _run_link(tmp_path, {"python3": (3, 6), "python3.6": (3, 6)}) is None


def test_once_a_modern_python_is_installed_the_link_points_at_it(tmp_path):
    got = _run_link(tmp_path, {"python3": (3, 6), "python3.6": (3, 6),
                               "python3.11": (3, 11)})
    assert got and got.endswith("python3.11"), got


def test_it_takes_the_newest_available(tmp_path):
    got = _run_link(tmp_path, {"python3": (3, 6), "python3.11": (3, 11),
                               "python3.13": (3, 13)})
    assert got and got.endswith("python3.13"), got


def test_a_plain_python3_is_used_when_it_is_new_enough(tmp_path):
    """Ubuntu/Arch/Rocky: /usr/bin/python3 is modern and must still be linked."""
    got = _run_link(tmp_path, {"python3": (3, 12)})
    assert got and got.endswith("python3"), got


def test_a_stale_link_is_replaced_not_kept(tmp_path):
    """Re-running cloud-init on an image that once had a bad link must clear it."""
    cmd = _link_command(_cloudinit())
    assert "rm -f" in cmd, cmd


def test_the_version_is_asked_of_the_interpreter_not_the_filename(tmp_path):
    cmd = _link_command(_cloudinit())
    assert "version_info" in cmd, \
        "a filename is a claim; only the interpreter knows what it is"


# --- the install that feeds it ---------------------------------------------

def test_the_python_install_no_longer_discards_why_it_failed():
    ci = _cloudinit()
    line = [l for l in ci.splitlines() if "python311" in l]
    assert len(line) == 1, line
    # `command -v zypper >/dev/null` is a legitimate guard; it is the INSTALL
    # whose output must survive, since its silent failure breaks every later run.
    assert not re.search(r"zypper[^;]*install[^;]*/dev/null", line[0]), line[0]
    assert "sysible-python.log" in line[0]


def test_the_install_does_not_pass_a_redundant_flag():
    """--non-interactive already answers prompts; a zypper that rejects -y
    fails the whole install for nothing."""
    line = [l for l in _cloudinit().splitlines() if "python311" in l][0]
    assert not re.search(r"install\s+-y\b", line), line


# --- the default ------------------------------------------------------------

def test_the_path_is_one_constant_shared_by_both_sides():
    assert infra.SYSIBLE_PYTHON == "/usr/local/bin/python3-sysible"
    assert infra.SYSIBLE_PYTHON in _cloudinit(), \
        "the default must name the path cloud-init actually creates"


def test_built_vms_default_to_it():
    block = APP_SRC.split('hvars = {"ansible_user": huser}', 1)[1][:900]
    assert "infra.SYSIBLE_PYTHON" in block
    assert "else:" in block, "a for/else, so it applies only when no group matched"


def test_an_explicit_group_value_still_wins():
    got = infra.python_interpreters({"groups": [
        {"name": "suse", "python_interpreter": "/usr/bin/python3.11"}]})
    assert got == {"suse": "/usr/bin/python3.11"}


def test_discover_opts_out_and_never_reaches_an_inventory():
    assert infra.INTERPRETER_DISCOVER == "discover"
    got = infra.python_interpreters({"groups": [
        {"name": "suse", "python_interpreter": "discover"}]})
    assert got == {"suse": "discover"}, "it is stored like any other value"
    block = APP_SRC.split('hvars = {"ansible_user": huser}', 1)[1][:900]
    assert "INTERPRETER_DISCOVER" in block, "...and filtered out at import"


def test_the_field_says_what_blank_now_means():
    help_text = infra._PY_INTERP["help"] if hasattr(infra, "_PY_INTERP") else ""
    if not help_text:
        src = (pathlib.Path(__file__).resolve().parents[1]
               / "backend" / "infra.py").read_text()
        i = src.index('"key": "python_interpreter"')
        help_text = src[i:i + 900]
    assert "python3-sysible" in help_text
    assert "discover" in help_text


# --- the install actually retries -------------------------------------------
#
# These EXECUTE the generated line against a fake zypper rather than grepping
# it, because the thing that failed in the field was behaviour, not wording.

def _install_command(ci):
    return [l for l in ci.splitlines() if "python311" in l][0].strip().lstrip("-").strip().strip('"\'')


def _run_install(tmp_path, zypper_script):
    """Run the real install line with a fake zypper. Returns the log text.

    PATH IS THE SANDBOX ALONE. This machine has a real python3.11, and the
    line's guard correctly skips when a modern python is already present -- with
    the inherited PATH the whole block is a no-op and every assertion below
    passes vacuously. The fake therefore uses only shell builtins and marker
    files; coreutils are not on this PATH either.
    """
    binr = tmp_path / "bin"
    binr.mkdir(exist_ok=True)
    (binr / "sleep").write_text("#!/bin/sh\nexit 0\n")
    (binr / "sleep").chmod(0o755)
    z = binr / "zypper"
    z.write_text(zypper_script.replace("@TMP@", str(tmp_path)))
    z.chmod(0o755)
    log = tmp_path / "py.log"
    cmd = _install_command(_cloudinit()).replace(
        "/var/log/sysible-python.log", str(log))
    subprocess.run(["/bin/sh", "-c", cmd], env={"PATH": str(binr), "HOME": str(tmp_path)},
                   timeout=180, capture_output=True, text=True)
    return log.read_text() if log.exists() else ""


ALWAYS_FAILS = '#!/bin/sh\ncase "$*" in *refresh*|*lr*) exit 0;; esac\nexit 104\n'
ONLY_311 = ('#!/bin/sh\ncase "$*" in *refresh*|*lr*) exit 0;; '
            '*python311*) exit 0;; esac\nexit 104\n')
NETWORK_DOWN_AT_FIRST = '''#!/bin/sh
case "$*" in *refresh*|*lr*) exit 0;; esac
if   [ ! -e @TMP@/m1 ]; then : > @TMP@/m1
elif [ ! -e @TMP@/m2 ]; then : > @TMP@/m2
elif [ ! -e @TMP@/m3 ]; then : > @TMP@/m3
else
  case "$*" in *python311*) exit 0;; esac
  exit 104
fi
exit 4
'''


def test_the_sandbox_is_really_exercising_the_install(tmp_path):
    """Guard the guard: if the block were skipped, every test below is vacuous."""
    assert "zypper install" in _run_install(tmp_path, ALWAYS_FAILS)


def test_it_installs_the_newest_name_the_repos_have(tmp_path):
    log = _run_install(tmp_path, ONLY_311)
    assert "sysible: installed python311" in log
    # ...and stops there rather than grinding through two more attempts.
    assert "attempt 2" not in log, log


def test_it_recovers_when_the_network_is_not_up_at_first_boot(tmp_path):
    """The whole point of retrying: a NAT/DHCP race must not cost the VM its
    interpreter for the life of the machine."""
    log = _run_install(tmp_path, NETWORK_DOWN_AT_FIRST)
    assert "sysible: installed python311" in log, log


def test_a_total_failure_is_recorded_with_the_repo_list(tmp_path):
    """What was missing in the field: any record at all of why it failed."""
    log = _run_install(tmp_path, ALWAYS_FAILS)
    assert "sysible: installed" not in log
    assert log.count("attempt") >= 3, "it must actually retry"
    assert "zypper" in log


# --- ordering: the link must exist before anything slow runs ----------------

def _script():
    import yaml
    return yaml.safe_load(_cloudinit())["write_files"][0]["content"].splitlines()


def test_the_link_is_made_before_the_package_installs():
    """REPORTED as ubuntu-lab-1/-2 failing with

        /bin/sh: 1: /usr/local/bin/python3-sysible: not found

    while arch and rocky were fine. The link was created at the END of the
    setup script, after the cross-distro installs of sshd and
    qemu-guest-agent. On Ubuntu that is `apt-get update && apt-get install`,
    which at first boot contends with unattended-upgrades for the dpkg lock and
    can take minutes -- and Terraform reports a VM as soon as SSH answers, so
    Ansible could arrive while the script was still inside apt.

    Harmless while nothing depended on the link (Ubuntu used Ansible's own
    discovery). Making the link the DEFAULT interpreter turned that latent
    ordering bug into a failed run, which is how it was found.
    """
    lines = _script()
    def first(pred):
        return next(i for i, l in enumerate(lines) if pred(l))
    link = first(lambda l: "ln -sf" in l and "python3-sysible" in l)
    for pkg in ("openssh-server", "qemu-guest-agent", "python311"):
        inst = first(lambda l, p=pkg: p in l and "command -v" in l or
                     (p == "python311" and p in l))
        assert link < inst, (
            f"the link is created after the {pkg} install; a slow package step "
            f"leaves the VM without an interpreter while Ansible is already "
            f"connecting (link at {link}, install at {inst})")


def test_it_links_again_after_the_suse_install():
    """SUSE is the one image where a better interpreter appears LATER, so the
    early pass has to be repeated once the package is in."""
    lines = _script()
    link_at = [i for i, l in enumerate(lines)
               if "ln -sf" in l and "python3-sysible" in l]
    zypper_at = [i for i, l in enumerate(lines) if "python311" in l][0]
    assert len(link_at) == 2, link_at
    assert link_at[0] < zypper_at < link_at[1], (link_at, zypper_at)


def test_both_passes_are_the_same_command():
    """One constant, so a fix to the detection cannot reach only one of them."""
    lines = [l.strip() for l in _script()
             if "ln -sf" in l and "python3-sysible" in l]
    assert lines[0] == lines[1], lines


@pytest.mark.parametrize("shell", ["/bin/bash", "/usr/bin/dash"])
def test_the_setup_script_parses_in_both_shells(tmp_path, shell):
    """Ubuntu's /bin/sh is dash, the others' is bash -- and the reported error
    came back as `/bin/sh: 1: ...`, which is dash's own format."""
    if not os.path.exists(shell):
        pytest.skip(f"{shell} not installed here")
    import yaml
    sh = tmp_path / "setup.sh"
    sh.write_text(yaml.safe_load(_cloudinit())["write_files"][0]["content"])
    r = subprocess.run([shell, "-n", str(sh)], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
