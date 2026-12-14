"""Provisioning SUSE and configuring it through a pipeline has to work.

Said plainly after three rebuilds: "Makes no sense if I can't provision suse
boxes and configure them through a pipeline."

It did not work, and the individual bugs were not the reason -- the DESIGN was.
Making a Leap VM usable depended on a zypper install succeeding at first boot,
inside cloud-init, where a failure is silent, lands on no screen, and is
discovered one playbook run later. Every fix to it cost a rebuild to test.

So the work moves to where it can be seen: a playbook, shipped with every
infrastructure project, meant to be the pipeline's FIRST step.

WHY A PLAYBOOK AND NOT A BUILDING BLOCK. Ansible ships Python modules to the
target and ansible-core 2.21 needs Python >= 3.9 there. Leap ships
/usr/bin/python3 = 3.6, so the IMPLICIT FACT GATHERING fails before the first
task of the operator's playbook. A task snippet can never fix that: by the time
a task could run, gathering has already failed. It has to be its own play with
gather_facts off.

WHY raw. Its action plugin calls _low_level_execute_command and ships no module
at all, so it runs on a host where nothing else can.

WHY NOT set_fact. A fact does not survive into the next pipeline step, which is
a separate ansible-playbook invocation. The play makes the PATH exist instead --
the path each built VM's inventory row already points at.

Run: pytest tests/test_a_pipeline_can_bootstrap_an_image_ansible_cannot_run_on.py
"""
import os
import pathlib
import stat
import subprocess
import sys

import pytest
import yaml

sys.path.insert(0, ".")
from backend import infra    # noqa: E402


def _files():
    return infra.generate("libvirt", {"count": 1, "base_image": "x",
                                      "ssh_user": "admin"}, managed_key="k")


def _play():
    return yaml.safe_load(_files()["bootstrap-python.yml"])[0]


def _raw():
    return _play()["tasks"][0]["ansible.builtin.raw"]


# --- it is shipped, and it is shaped right ---------------------------------

def test_every_infrastructure_project_ships_it():
    assert "bootstrap-python.yml" in _files()


@pytest.mark.parametrize("provider", ["libvirt"])
def test_it_is_valid_yaml_with_one_play(provider):
    doc = yaml.safe_load(_files()["bootstrap-python.yml"])
    assert isinstance(doc, list) and len(doc) == 1


def test_fact_gathering_is_off():
    """Gathering IS the thing that fails on the image this exists for."""
    assert _play()["gather_facts"] is False


def test_it_targets_every_host_and_escalates():
    play = _play()
    assert play["hosts"] == "all"
    assert play["become"] is True


def test_the_first_task_ships_no_module():
    """Only raw can run on a host whose interpreter cannot parse a module."""
    assert "ansible.builtin.raw" in _play()["tasks"][0]


def test_it_does_not_rely_on_a_fact_surviving_the_step():
    """set_fact would be lost: the next pipeline step is a separate
    ansible-playbook run. The PATH is what has to exist."""
    body = _files()["bootstrap-python.yml"]
    assert "set_fact" not in body
    assert "/usr/local/bin/python3-sysible" in body


def test_the_package_managers_error_is_not_swallowed():
    """The whole point of moving this out of cloud-init."""
    raw = _raw()
    for mgr in ("zypper --non-interactive install",
                "apt-get install", "dnf install", "yum install"):
        line = [l for l in raw.splitlines() if mgr in l]
        assert line, mgr
        assert ">/dev/null" not in line[0], (
            f"{mgr} hides its own error, which is what made this invisible "
            f"for three rebuilds: {line[0]}")


# --- the shell actually works ----------------------------------------------

@pytest.mark.parametrize("shell", ["/bin/bash", "/usr/bin/dash"])
def test_the_shell_parses_in_both_shells(tmp_path, shell):
    if not os.path.exists(shell):
        pytest.skip(f"{shell} not installed here")
    f = tmp_path / "b.sh"
    f.write_text(_raw())
    r = subprocess.run([shell, "-n", str(f)], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr


def _run(tmp_path, versions, with_installer=False):
    """Run the bootstrap with fake interpreters and no package manager."""
    binr = tmp_path / "bin"
    binr.mkdir(exist_ok=True)
    for name, (maj, mnr) in versions.items():
        f = binr / name
        f.write_text("#!/bin/sh\nexec %s -c 'import sys; raise SystemExit("
                     "0 if (%d, %d) >= (3, 9) else 1)'\n"
                     % (sys.executable, maj, mnr))
        f.chmod(f.stat().st_mode | stat.S_IEXEC)
    # Shadow the real package managers so a test can never reach out to one,
    # while still leaving coreutils on PATH -- without them `mkdir` and `ln`
    # are not found and the script cannot do its job. (That is how the missing
    # verification below was found: it reported success with no link made.)
    for mgr in ("zypper", "apt-get", "dnf", "yum"):
        f = binr / mgr
        f.write_text("#!/bin/sh\necho 'no package manager in this test' >&2\nexit 1\n")
        f.chmod(f.stat().st_mode | stat.S_IEXEC)
    local = tmp_path / "local"
    cmd = _raw().replace("/usr/bin/", str(binr) + "/").replace(
        "/usr/local/bin", str(local))
    r = subprocess.run(["/bin/sh", "-c", cmd], capture_output=True, text=True,
                       env={"PATH": str(binr) + ":/usr/bin:/bin",
                            "HOME": str(tmp_path)}, timeout=120)
    link = local / "python3-sysible"
    return r, (os.readlink(link) if link.is_symlink() else None)


def test_it_links_the_newest_usable_interpreter(tmp_path):
    r, link = _run(tmp_path, {"python3": (3, 6), "python3.11": (3, 11),
                              "python3.12": (3, 12)})
    assert r.returncode == 0, r.stderr
    assert link and link.endswith("python3.12"), (link, r.stdout)


def test_it_fails_loudly_when_nothing_can_be_made_to_work(tmp_path):
    """A host that cannot run modules must turn the STEP red, with a sentence
    that says so -- not leave a broken link for a later run to trip over."""
    r, link = _run(tmp_path, {"python3": (3, 6)})
    assert r.returncode != 0
    assert "FAILED" in r.stdout
    assert "3.9" in r.stdout
    assert link is None, "a link must not be left pointing at an unusable python"


def test_leap_s_own_case_is_the_one_that_fails_without_a_package(tmp_path):
    """3.6 is exactly what openSUSE Leap ships as /usr/bin/python3."""
    r, _ = _run(tmp_path, {"python3": (3, 6), "python3.6": (3, 6)})
    assert r.returncode != 0
    assert "installing one" in r.stdout


def test_it_does_not_report_success_when_the_link_was_not_made(tmp_path):
    """It did exactly that, and the harness caught it.

    `ln -sf` was followed by an unconditional `echo python3-sysible -> ...`, so
    on a host where the link could not be created the task printed success and
    exited 0 -- a host reported as prepared that no later step can run a module
    on. That is the precise failure shape this playbook exists to end, reproduced
    inside the fix for it.
    """
    binr = tmp_path / "bin"
    binr.mkdir(exist_ok=True)
    # A usable interpreter, so the run gets as far as linking.
    f = binr / "python3.12"
    f.write_text("#!/bin/sh\nexit 0\n")
    f.chmod(f.stat().st_mode | stat.S_IEXEC)
    # ...and an `ln` that refuses.
    bad = binr / "ln"
    bad.write_text("#!/bin/sh\necho 'ln: cannot create link' >&2\nexit 1\n")
    bad.chmod(bad.stat().st_mode | stat.S_IEXEC)
    local = tmp_path / "local"
    cmd = _raw().replace("/usr/bin/", str(binr) + "/").replace(
        "/usr/local/bin", str(local))
    r = subprocess.run(["/bin/sh", "-c", cmd], capture_output=True, text=True,
                       env={"PATH": str(binr) + ":/usr/bin:/bin",
                            "HOME": str(tmp_path)}, timeout=120)
    assert r.returncode != 0, (
        "the task reported success with no interpreter linked: " + r.stdout)
    assert "FAILED" in r.stdout, r.stdout
    assert not (local / "python3-sysible").exists()


# --- it is built into what SLEP scaffolds, not left to be wired up ----------

def _scaffolded():
    return infra.scaffold("configure", "Sysible Labs")[1]


def test_the_scaffolded_playbook_imports_the_bootstrap_before_its_own_play():
    """Asked directly: "make it to where the bootstrap play is automatically
    imported into new projects".

    import_playbook, not a copy of the play: bootstrap-python.yml already ships
    with every infrastructure project, so there is ONE copy on disk. Fixing it
    fixes every playbook that imports it.

    It has to be an IMPORT and not a task, because gather_facts is per-play and
    gathering is the thing that fails on the image this exists for -- a task
    could never run early enough.
    """
    doc = yaml.safe_load(_scaffolded())
    assert len(doc) == 2, doc
    assert doc[0] == {"ansible.builtin.import_playbook": "bootstrap-python.yml"}
    assert doc[1]["gather_facts"] is True
    assert "Configure" in doc[1]["name"]


def test_the_import_comes_first():
    """After the operator's play it would be useless: the play would already
    have failed gathering facts."""
    body = _scaffolded()
    assert body.index("import_playbook") < body.index("- name: Configure")


def test_the_scaffold_still_fills_in_the_project_name():
    assert "Sysible Labs" in _scaffolded()


def test_there_is_only_one_copy_of_the_play_on_disk():
    """The scaffold must not inline it as well -- two spellings is two things
    to fix next time."""
    body = _scaffolded()
    assert "ansible.builtin.raw" not in body, \
        "the scaffold inlines the bootstrap instead of importing it"
    assert "bootstrap-python.yml" in body


def test_the_file_it_imports_is_one_this_project_actually_has():
    """An import of a file that does not ship is a playbook that cannot run."""
    name = yaml.safe_load(_scaffolded())[0]["ansible.builtin.import_playbook"]
    assert name in _files(), sorted(_files())


def test_the_configure_play_targets_hosts_and_escalates():
    play = yaml.safe_load(_scaffolded())[1]
    assert play["hosts"] == "all"
    assert play["become"] is True


# --- a NEW project gets it without being asked ------------------------------

def _spec(**over):
    body = {"provider": "libvirt", "name": "bootstraptest",
            "options": {"count": 1, "base_image": "http://x/i.qcow2",
                        "ssh_user": "admin", "name_prefix": "bt"}}
    body.update(over)
    return body


def _file(client, pid, path):
    r = client.get(f"/projects/{pid}/file", params={"path": path})
    return r.json()["content"] if r.status_code == 200 else None


def test_a_new_infrastructure_project_arrives_with_both_files(client):
    """"built VMs" and "a playbook that can configure them" should arrive
    together, and that playbook should already import the bootstrap."""
    r = client.post("/infra", json=_spec())
    assert r.status_code == 200, r.text
    pid = r.json()["project_id"]
    assert _file(client, pid, "bootstrap-python.yml"), "the bootstrap did not ship"
    cfg = _file(client, pid, "configure.yml")
    assert cfg, "a new project got no starter playbook"
    assert "import_playbook: bootstrap-python.yml" in cfg


def test_a_regenerate_never_overwrites_the_operators_playbook(client):
    """By then the playbook is their work. `files` is SLEP's to rewrite; this
    is not."""
    r = client.post("/infra", json=_spec(name="bootstraptest2"))
    pid = r.json()["project_id"]
    mine = "---\n- name: MINE\n  hosts: all\n  tasks: []\n"
    r = client.put(f"/projects/{pid}/file",
                   json={"path": "configure.yml", "content": mine})
    assert r.status_code == 200, r.text
    r = client.post("/infra", json=_spec(name="bootstraptest2",
                                         project_id=pid, regenerate=True))
    assert r.status_code == 200, r.text
    assert _file(client, pid, "configure.yml") == mine, \
        "a regenerate overwrote the operator's playbook"


# --- it waits for first boot before deciding the host has no python --------

def test_it_waits_for_cloud_init_before_looking():
    """PROVEN BY THE OPERATOR, not guessed.

    The first run after a build failed on both SUSE hosts with
    "/usr/local/bin/python3-sysible: No such file or directory", and "rerun
    failed" succeeded minutes later with nothing changed in between. zypper was
    never failing -- nobody was waiting for it.

    Terraform reports a VM as soon as SSH answers, and cloud-init is still
    running then. On openSUSE the interpreter does not exist until
    `zypper install python311` has finished, which is the slowest thing in the
    whole first boot. Ubuntu passed the same run because its fix is one `ln`.
    """
    raw = _raw()
    assert "cloud-init status" in raw
    assert raw.index("cloud-init status") < raw.index("pick()"), \
        "the wait must come before the detection it exists to protect"


def test_the_wait_is_bounded_and_never_fatal():
    """A host with no cloud-init, or a wedged one, must still be diagnosed
    rather than hanging the step for ever.

    This used to assert `-lt 60` and the words "carrying on" -- the FIVE MINUTE
    bound, which run #154 proved too short. While cloud-init runs it holds the
    package manager lock, so giving up early does not start the work sooner, it
    walks into the lock; SUSE failed with "System management is locked by the
    application with pid 1465 (zypper)". The length now lives in
    test_the_bootstrap_waits_for_a_busy_package_manager.py, which asserts a
    MINIMUM rather than an exact number. What belongs here is the shape:
    bounded, skippable, and not fatal.

    Comments are stripped first. "carrying on" still appears in the script --
    in the comment explaining why it was wrong -- so the old assertion passed
    on its own documentation, which is no assertion at all.
    """
    raw = _raw()
    code = "\n".join(l for l in raw.splitlines() if not l.lstrip().startswith("#"))
    assert "command -v cloud-init" in code, "a host without cloud-init must skip it"
    import re
    m = re.search(r"while \[ \$i -lt (\d+) \]", code)
    assert m, "the wait is not bounded -- a wedged cloud-init would hang the step"
    assert "sleep 5" in code
    # Not fatal: the loop falls through to the interpreter search. If it exited,
    # a host whose cloud-init never settles could never be bootstrapped at all.
    after = code.split("done", 1)[1].split("pick()", 1)[0]
    assert "exit" not in after, (
        f"a cloud-init that never settles now kills the step:\n{after}")


def _run_with_cloud_init(tmp_path, statuses):
    """Run the bootstrap with a fake cloud-init that reports `statuses` in turn."""
    binr = tmp_path / "bin"
    binr.mkdir(exist_ok=True)
    (binr / "sleep").write_text("#!/bin/sh\nexit 0\n")
    (binr / "sleep").chmod(0o755)
    # A counter in files, so the fake needs nothing but shell builtins.
    arms = "\n".join(
        'if [ ! -e %s/c%d ]; then : > %s/c%d; echo "%s"; exit 0; fi'
        % (tmp_path, i, tmp_path, i, st) for i, st in enumerate(statuses))
    (binr / "cloud-init").write_text("#!/bin/sh\n%s\necho 'status: done'\n" % arms)
    (binr / "cloud-init").chmod(0o755)
    f = binr / "python3.12"
    f.write_text("#!/bin/sh\nexit 0\n")
    f.chmod(0o755)
    local = tmp_path / "local"
    cmd = _raw().replace("/usr/bin/", str(binr) + "/").replace(
        "/usr/local/bin", str(local))
    return subprocess.run(["/bin/sh", "-c", cmd], capture_output=True, text=True,
                          env={"PATH": str(binr) + ":/usr/bin:/bin",
                               "HOME": str(tmp_path)}, timeout=120)


def test_it_proceeds_once_cloud_init_reports_done(tmp_path):
    r = _run_with_cloud_init(tmp_path, ["status: running", "status: running"])
    assert r.returncode == 0, r.stderr
    assert "waiting for cloud-init" in r.stdout, r.stdout
    assert "python3-sysible ->" in r.stdout, r.stdout


def test_a_cloud_init_that_errored_is_not_waited_on_for_ever(tmp_path):
    """`error` and `disabled` are terminal: there is nothing more coming."""
    r = _run_with_cloud_init(tmp_path, ["status: error"])
    assert r.returncode == 0, r.stderr
    assert "carrying on" not in r.stdout, r.stdout


# --- ANSIBLE has to be able to load the task, not just YAML and sh ----------

def test_ansible_can_split_the_raw_arguments():
    """THE LAYER THAT WAS NEVER TESTED, and the one that broke.

    Reported from a live run:

        [ERROR]: Error loading tasks: failed at splitting arguments, either an
        unbalanced jinja2 block or quotes

    `raw` takes _raw_params, and Ansible tokenises that with split_args before
    the task can run. A single apostrophe in a COMMENT inside the script --
    "the package manager's own error" -- is an unbalanced quote to that
    splitter, so the whole playbook failed to load. Nothing on the host was
    wrong; the task never reached it.

    Three layers had tests and all three passed: the YAML parsed, bash parsed
    it, dash parsed it. Ansible's own tokeniser was the one layer nothing
    exercised, and it is the one that runs first.

    shlex is that tokeniser's shape -- quote balance -- and needs no ansible
    installed to run here.
    """
    import shlex
    shlex.split(_raw())          # raises ValueError on an unbalanced quote


def test_the_shipped_script_carries_no_apostrophes():
    """Said as a rule rather than left to shlex, because this is the specific
    character that did it and a future comment will reach for it again."""
    for i, line in enumerate(_raw().splitlines(), 1):
        if line.lstrip().startswith("#"):
            assert "'" not in line, f"line {i} has an apostrophe in a comment: {line.strip()}"


def test_every_quote_in_the_script_is_balanced():
    raw = _raw()
    assert raw.count("'") % 2 == 0, "odd number of single quotes"
    assert raw.count('"') % 2 == 0, "odd number of double quotes"


def test_the_scaffolded_and_shipped_copies_split_too():
    """The runner, the project copy and the scaffold all ship this text."""
    import shlex
    import yaml as _y
    for body in (infra.bootstrap_playbook(), _files()["bootstrap-python.yml"]):
        task = _y.safe_load(body)[0]["tasks"][0]["ansible.builtin.raw"]
        shlex.split(task)
