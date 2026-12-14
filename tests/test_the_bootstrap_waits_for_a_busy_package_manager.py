"""The bootstrap fought cloud-init for the package manager and lost.

REPORTED on run #154, the first run where the bootstrap reached every host.
Six passed. SUSE failed, and for the first time said exactly why:

    waiting for cloud-init to finish first boot
    cloud-init still running after 5 minutes; carrying on
    no usable python on this host; installing one
    System management is locked by the application with pid 1465 (zypper).
    Close this application before trying again.          [x4]
    FAILED: no Python >= 3.9 is available on this host

Four faults, all in this one script, all mine.

1. FIVE MINUTES WAS A NUMBER WITH NOTHING BEHIND IT. On SUSE, cloud-init is
   installing python311, openssh and qemu-guest-agent on first boot; that takes
   longer than five minutes on a slow mirror.

2. "CARRYING ON" WAS THE WRONG MOVE. If cloud-init is still running then it is
   holding the package manager lock, so giving up on the wait does not get the
   work done sooner — it guarantees a collision with the process doing the
   work. The wait is now 20 minutes and says how long it has been.

3. A HELD LOCK WAS TREATED AS A MISSING PACKAGE. Three installs fired back to
   back, each refused by the lock, and the script concluded the package was not
   available. Every package manager refuses while another holds the lock and
   the right answer is to wait for it.

4. THE FAILURE MESSAGE WAS WRONG. "No Python >= 3.9 is available on this host"
   on a host that was installing Python at that moment. That sentence sent a
   day of debugging at the image, the repositories and the interpreter floor.

These run the REAL script out of _BOOTSTRAP_PLAY against fake tools, because
the previous three attempts at this were all verified by reading.

Run: pytest tests/test_the_bootstrap_waits_for_a_busy_package_manager.py
"""
import os
import shutil
import subprocess
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__))), "backend"))
import infra  # noqa: E402

DASH = shutil.which("dash") or shutil.which("sh")
pytestmark = pytest.mark.skipif(not DASH, reason="needs a POSIX shell")


def _script(bindir):
    """The real bootstrap script, with one substitution: the absolute
    /usr/bin/pythonX paths `pick` searches become the sandbox, so the test can
    decide whether an interpreter exists. Nothing else is changed — the
    waiting, the lock detection, the retry and every message are as shipped."""
    play = infra._BOOTSTRAP_PLAY
    body = play.split("ansible.builtin.raw: |\n", 1)[1].split("\n      register:")[0]
    s = "\n".join(l[8:] if l.startswith(" " * 8) else l for l in body.splitlines())
    assert "/usr/bin/python3.11" in s, "the candidate list moved; fix this test"
    return s.replace("/usr/bin/", bindir + "/").replace(
        "/usr/local/bin", bindir + "/local")


def _tool(bindir, name, body):
    p = os.path.join(bindir, name)
    with open(p, "w", encoding="utf-8") as fh:
        fh.write("#!/bin/sh\n" + body)
    os.chmod(p, 0o755)


@pytest.fixture
def box(tmp_path):
    """A host with no usable Python and a package manager that is busy."""
    b = tmp_path / "bin"
    b.mkdir()
    (tmp_path / "bin" / "local").mkdir()
    # THE SANDBOX IS THE WHOLE PATH. Only the coreutils the script needs are
    # linked in. With the system PATH appended, a test with no zypper fake fell
    # through to the HOST machine`s real apt-get and ran it for twenty-five
    # seconds — so "no package manager here" was never actually tested, and a
    # host package manager was being driven by a unit test. The same leak made
    # the interpreter checks pass vacuously this morning.
    for t in ("grep", "sleep", "mkdir", "ln", "cat", "chmod", "rm"):
        src_path = shutil.which(t)
        assert src_path, f"{t} is needed to run the bootstrap script"
        os.symlink(src_path, os.path.join(str(b), t))
    return {"bin": str(b), "tmp": tmp_path}


def _run(box, env=None):
    e = dict(os.environ, SLEP_PM_RETRY_SLEEP="0")
    e.update(env or {})
    e["PATH"] = box["bin"]          # nothing from this machine leaks in
    f = os.path.join(box["tmp"], "boot.sh")
    with open(f, "w", encoding="utf-8") as fh:
        fh.write(_script(box["bin"]))
    r = subprocess.run([DASH, f], capture_output=True, text=True, env=e, timeout=180)
    return r.returncode, r.stdout + r.stderr


LOCKED = ("echo 'System management is locked by the application with pid 1465 (zypper).'\n"
          "echo 'Close this application before trying again.'\n"
          "exit 1\n")


def test_it_waits_for_the_lock_instead_of_calling_python_unavailable(box):
    """THE BUG. zypper is held for the first few tries, then frees up."""
    # HELD FOR TWO FULL CYCLES. One cycle is four zypper calls -- refresh, then
    # python313/312/311 -- so a fake that frees up after three lets the FIRST
    # install_python() succeed and the retry never runs. The first draft of this
    # did exactly that and reported the code broken when it was the fake.
    _tool(box["bin"], "zypper", f"""
n=$(cat {box['bin']}/n 2>/dev/null || echo 0); n=$((n+1)); echo $n > {box['bin']}/n
if [ $n -le 8 ]; then
{LOCKED}fi
printf '#!/bin/sh\\nif [ "$1" = "-c" ]; then exit 0; fi\\n' > {box['bin']}/python3.11
chmod 755 {box['bin']}/python3.11
exit 0
""")
    rc, out = _run(box)
    assert "the package manager is busy; waiting for it to finish" in out, out
    assert rc == 0, out
    assert "python3-sysible -> " in out, out
    assert "no Python >= 3.9 is available" not in out, (
        "a held lock is still being reported as a missing package")


def test_a_lock_that_never_clears_says_that_is_what_happened(box):
    """The message must name the lock, not blame the image."""
    _tool(box["bin"], "zypper", LOCKED)
    rc, out = _run(box)
    assert rc == 1
    assert "stayed locked by another process" in out, out
    assert "cloud-init" in out, "it does not say what usually holds it"
    assert "no Python >= 3.9 is available on this host" not in out, (
        "still the sentence that sent a day of debugging at the wrong thing")


def test_a_host_with_no_package_manager_still_says_the_honest_thing(box):
    """No lock was involved, so the old message is the correct one here."""
    rc, out = _run(box)
    assert rc == 1
    assert "no Python >= 3.9 is available on this host" in out, out
    assert "stayed locked" not in out


def test_it_waits_for_cloud_init_rather_than_carrying_on(box):
    """Running cloud-init means a held lock, so the wait is the whole point."""
    _tool(box["bin"], "cloud-init", f"""
n=$(cat {box['bin']}/ci 2>/dev/null || echo 0); n=$((n+1)); echo $n > {box['bin']}/ci
if [ $n -lt 3 ]; then echo 'status: running'; else echo 'status: done'; fi
""")
    _tool(box["bin"], "zypper", f"""
printf '#!/bin/sh\\nif [ "$1" = "-c" ]; then exit 0; fi\\n' > {box['bin']}/python3.11
chmod 755 {box['bin']}/python3.11
exit 0
""")
    rc, out = _run(box)
    assert "waiting for cloud-init to finish first boot" in out, out
    assert "carrying on" not in out, (
        "it still gives up on cloud-init and walks into the lock it holds")
    assert rc == 0 and "python3-sysible -> " in out, out


def test_an_interpreter_already_there_is_used_without_touching_the_manager(box):
    """No install, no waiting, no package manager involved at all."""
    _tool(box["bin"], "python3.12", 'if [ "$1" = "-c" ]; then exit 0; fi\n')
    _tool(box["bin"], "zypper", "echo 'zypper must not be called'; exit 1\n")
    rc, out = _run(box)
    assert rc == 0, out
    assert "python3.12" in out and "installing one" not in out, out


def test_the_script_survives_ansibles_tokeniser(box):
    """An apostrophe anywhere in it stopped the whole playbook loading once."""
    import shlex
    shlex.split(_script(box["bin"]))


def test_the_cloud_init_wait_outlasts_a_slow_first_boot(box):
    """Fault 1 was a bare number, and a bare number can drift back.

    The wait has to outlast what cloud-init actually does on a SUSE first boot:
    refresh the repositories and install python311, openssh and
    qemu-guest-agent. Five minutes did not, and no test noticed because a fake
    cloud-init finishes whenever the fake says so — the loop bound is never
    reached. So read the bound.
    """
    import re
    s = _script(box["bin"])
    m = re.search(r"while \[ \$i -lt (\d+) \]", s)
    assert m, "the cloud-init wait loop moved; fix this test"
    iterations = int(m.group(1))
    sleep = int(re.search(r"sleep (\d+)\n", s).group(1))
    minutes = iterations * sleep / 60
    assert minutes >= 20, (
        f"the bootstrap gives up on cloud-init after {minutes:g} minutes. "
        f"While cloud-init runs it HOLDS the package manager lock, so giving "
        f"up early does not start the work sooner — it walks into the lock. "
        f"Run #154 failed at exactly 5.")
