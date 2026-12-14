"""Choose the target Python at the moment you press Run, not in the inventory.

Asked for as "I should be able to choose the python version from all instance of
ansible runs."

It could already be said in three places -- per built VM ("Python for Ansible"
in Build infrastructure), per host (the Vars cell) and per group (Group
variables) -- and in none of them at run time. So trying a different interpreter
meant editing the inventory, running, and editing it back, and the edit outlived
the experiment whenever you forgot the last step.

IT GOES OUT AS AN EXTRA VAR, which is the highest-precedence source Ansible
takes a variable from. That is what makes this an override rather than a fourth
competing setting: whatever the inventory says, this wins, for this run only,
and nothing is left behind afterwards.

Which is also why the ORDER matters. Among extra vars Ansible takes the last one
given, and the run's options used to be added BEFORE the `-e @file`s carrying
the Variables box, the vault and the become password. A stale
ansible_python_interpreter in the Variables box would then have silently
outranked the field the operator had just filled in.

Run: pytest tests/test_a_run_can_choose_the_python_on_the_targets.py
"""
import pathlib
import sys

import pytest

sys.path.insert(0, ".")
from backend.runners.ansible_runner import build_options    # noqa: E402

HERE = pathlib.Path(__file__).resolve().parent
RUNNER = (HERE.parent / "backend" / "runners" / "ansible_runner.py").read_text()
APP = (HERE.parent / "backend" / "app.py").read_text()
IDE = (HERE.parent / "webgui" / "frontend" / "src" / "views" / "Ide.jsx").read_text()


# --- the option -------------------------------------------------------------

def test_it_becomes_an_extra_var():
    argv, notes, err = build_options(
        {"python_interpreter": "/usr/local/bin/python3-sysible"})
    assert err == ""
    assert argv == ["-e", "ansible_python_interpreter=/usr/local/bin/python3-sysible"]
    assert any("python3-sysible" in n for n in notes), \
        "the run log must say which interpreter it was told to use"


def test_an_empty_value_changes_nothing():
    """Blank must leave Ansible's own discovery alone, not force anything."""
    for blank in ("", "   ", None):
        argv, notes, err = build_options({"python_interpreter": blank})
        assert (argv, err) == ([], ""), blank
        assert not any("interpreter" in n for n in notes)


def test_a_python_too_old_is_refused_here_too():
    argv, _, err = build_options({"python_interpreter": "/usr/bin/python3.6"})
    assert argv == []
    assert "future feature annotations" in err, err


@pytest.mark.parametrize("bad", [
    "rm -rf /",
    "/usr/bin/python3.12; curl evil",
    "/usr/bin/python3.12 --flag",
    "$(which python3)",
    "/usr/bin/py thon3",
])
def test_a_value_that_is_not_a_path_is_refused(bad):
    argv, _, err = build_options({"python_interpreter": bad})
    assert argv == [] and err, bad


@pytest.mark.parametrize("good", [
    "/usr/local/bin/python3-sysible",
    "/usr/bin/python3.12",
    "/opt/py/bin/python3",
    "python3",
])
def test_a_plain_path_is_accepted(good):
    argv, _, err = build_options({"python_interpreter": good})
    assert err == "", err
    assert argv == ["-e", "ansible_python_interpreter=" + good]


# --- precedence -------------------------------------------------------------

def test_the_run_option_outranks_the_variables_box():
    """opt_argv must be appended AFTER every `-e @file`, or the box wins."""
    last_file = max(RUNNER.rfind('cmd += ["-e", "@" + str(evfile)]'),
                    RUNNER.rfind('cmd += ["-e", "@" + str(vfile)]'),
                    RUNNER.rfind('cmd += ["-e", "@" + str(sfile)]'),
                    RUNNER.rfind('cmd += ["-e", "@" + str(bfile)]'))
    opt = RUNNER.rfind("cmd += opt_argv")
    assert last_file > 0 and opt > 0
    assert opt > last_file, (
        "the run's own -e must come last; added before the @files, a stale "
        "ansible_python_interpreter in the Variables box outranks it")


def test_the_options_are_still_added_exactly_once():
    assert RUNNER.count("cmd += opt_argv") == 1


# --- every way a run starts -------------------------------------------------

def test_the_run_endpoint_passes_it_through():
    block = APP.split("job_opts={", 1)[1][:900]
    assert "python_interpreter" in block


def test_a_pipeline_step_passes_it_through():
    block = APP.split("_step_opts = {k: s[k] for k in", 1)[1][:400]
    assert "python_interpreter" in block, \
        "a playbook run from a pipeline step is an ansible run too"


def test_the_run_dialog_offers_it():
    assert "python_interpreter:" in IDE, "the dialog must send the field"
    assert "setPyInterp" in IDE
    assert "Python on the targets" in IDE
    # It must not silently force a value when the operator left it blank.
    assert "pyInterp.trim()" in IDE


def test_the_dialog_opens_the_options_panel_when_one_is_set():
    """A re-run that carries the value must not hide it behind a closed panel."""
    block = IDE.split("const [optsOpen, setOptsOpen]", 1)[1][:300]
    assert "ini.python_interpreter" in block
