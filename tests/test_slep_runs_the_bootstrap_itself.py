"""SLEP runs the bootstrap; the operator does not have to wire it up.

REPORTED with a run graphic showing both SUSE hosts red at "Gathering Facts"
and purple for every task after it: "What are you talking about? suse failed
even with bootstrap".

The bootstrap had not run. runParse.js accumulates tasks ACROSS plays --
taskList.push() with no per-play reset -- so the bootstrap's two tasks would
have been columns before "Gathering Facts", and the first Ansible column was
"Gathering Facts". That is how you could tell, and no operator should have to.

Twice now the fix has depended on a playbook being wired up correctly, and
twice it was not: once as a file shipped with the project that nothing
referred to, once as a scaffold that only reaches NEW projects. So SLEP runs it
itself.

ansible-playbook takes playbooks with nargs='+' and runs them in order
(ansible/cli/playbook.py), so this needs no change to anything the operator
owns, and the command line SLEP prints above every run shows plainly whether it
happened.

Run: pytest tests/test_slep_runs_the_bootstrap_itself.py
"""
import sys

import pytest
import yaml

sys.path.insert(0, ".")
from backend import infra                                  # noqa: E402
from backend.runners import ansible_runner as ar           # noqa: E402

SRC = __import__("pathlib").Path(
    "backend/runners/ansible_runner.py").read_text()


# --- one source for the play ------------------------------------------------

def test_the_runner_runs_the_same_play_the_project_ships():
    """Three copies that could disagree would be three things to fix."""
    assert infra.bootstrap_playbook() == infra._BOOTSTRAP_YML
    assert yaml.safe_load(infra.bootstrap_playbook())[0]["gather_facts"] is False


def test_it_is_prepended_not_appended():
    """After the operator's playbook it would be useless -- that playbook has
    already failed gathering facts."""
    i = SRC.index("cmd = [\"ansible-playbook\"")
    line = SRC[i:SRC.index("\n", i)]
    assert "*boot_argv, str(playbook)" in line, line


def test_it_is_on_by_default():
    assert 'opts.get("bootstrap_python", True)' in SRC


# --- it does not double up --------------------------------------------------

def test_a_playbook_that_already_imports_it_is_left_alone(tmp_path):
    p = tmp_path / "configure.yml"
    p.write_text("---\n- ansible.builtin.import_playbook: bootstrap-python.yml\n"
                 "- name: Configure\n  hosts: all\n  tasks: []\n")
    assert ar._has_bootstrap(p) is True


def test_a_playbook_with_the_play_pasted_in_is_left_alone(tmp_path):
    p = tmp_path / "site.yml"
    p.write_text(infra.bootstrap_playbook())
    assert ar._has_bootstrap(p) is True


def test_an_ordinary_playbook_gets_it(tmp_path):
    p = tmp_path / "site.yml"
    p.write_text("---\n- name: Configure hosts\n  hosts: all\n  tasks: []\n")
    assert ar._has_bootstrap(p) is False


def test_an_unreadable_playbook_does_not_stop_the_run(tmp_path):
    """This check must never be the reason a run fails to start."""
    assert ar._has_bootstrap(tmp_path / "gone.yml") is False


# --- the operator can see it, and turn it off -------------------------------

def test_the_run_says_it_happened():
    assert "preparing interpreters first" in SRC


def test_the_dialog_and_the_api_both_carry_it():
    app = __import__("pathlib").Path("backend/app.py").read_text()
    ide = __import__("pathlib").Path(
        "webgui/frontend/src/views/Ide.jsx").read_text()
    assert '"bootstrap_python"' in app or "'bootstrap_python'" in app
    assert "bootstrap_python" in ide
    assert "setBootstrapPy" in ide


def test_a_pipeline_step_carries_it_too():
    app = __import__("pathlib").Path("backend/app.py").read_text()
    block = app.split("_step_opts = {k: s[k] for k in", 1)[1][:400]
    assert "bootstrap_python" in block
