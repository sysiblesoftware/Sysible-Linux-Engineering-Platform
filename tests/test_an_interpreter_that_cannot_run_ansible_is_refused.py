"""The field that exists to fix this failure accepted the value that causes it.

REPORTED from a live run, for the second time:

    TASK [Gathering Facts] ***
    fatal: [suse-lab-1]: FAILED! => {... "module_stdout": "  File
      \"...AnsiballZ_setup.py\", line 3\r\n    from __future__ import annotations
      \r\n    ^\r\nSyntaxError: future feature annotations is not defined\r\n" ...}

"Python for Ansible" in Build infrastructure exists precisely because openSUSE
Leap ships 3.6 as /usr/bin/python3, and its own help text names this SyntaxError.
The field then accepted `/usr/bin/python3.6` -- forcing the interpreter that
cannot work, and defeating Ansible's discovery, which walks
INTERPRETER_PYTHON_FALLBACK newest-first and would have found a usable one.

Every module Ansible ships begins with `from __future__ import annotations`,
which needs Python 3.7+, so on such a host EVERY task dies this way, with the
cause four levels inside a JSON blob.

The floor is read from the INSTALLED ansible-core rather than hardcoded, for the
reason interpreter_candidates() already gives: 2.16 went down to python3.6 and
2.21 stops at python3.9, so a literal would quietly disagree with the ansible
actually running the playbooks.

Run: pytest tests/test_an_interpreter_that_cannot_run_ansible_is_refused.py
"""
import sys

import pytest

sys.path.insert(0, ".")
from backend import keydist    # noqa: E402


# --- the rule ---------------------------------------------------------------

def test_the_floor_comes_from_the_installed_ansible():
    floor = keydist.interpreter_floor()
    assert isinstance(floor, tuple) and len(floor) == 2
    assert floor >= (3, 6), floor
    # It must agree with the list ansible itself walks, not with a literal here.
    versioned = [c for c in keydist.interpreter_candidates() if "." in c]
    if versioned:
        lowest = min(tuple(int(n) for n in c.rsplit("python", 1)[1].split("."))
                     for c in versioned)
        assert floor == lowest, (floor, lowest)


def test_the_reported_value_is_refused():
    why = keydist.explain_bad_interpreter("/usr/bin/python3.6")
    assert why
    assert "3.7+" in why
    assert "future feature annotations" in why


def test_the_refusal_says_what_to_do_instead():
    why = keydist.explain_bad_interpreter("/usr/bin/python3.6")
    assert "empty" in why, "leaving it blank is the fix that needs nothing installed"
    assert "python3-sysible" in why


@pytest.mark.parametrize("path", [
    "/usr/bin/python3.11",
    "/usr/bin/python3.12",
    "python3.9",
])
def test_a_usable_interpreter_is_allowed(path):
    assert keydist.explain_bad_interpreter(path) == ""


@pytest.mark.parametrize("path", [
    "",
    "   ",
    "/usr/bin/python3",
    "/usr/local/bin/python3-sysible",
    "/opt/weird/bin/mypython",
])
def test_a_path_that_names_no_version_is_not_judged(path):
    """What is actually on the host is the readiness check's question."""
    assert keydist.explain_bad_interpreter(path) == ""


def test_python_two_is_refused_and_not_called_two_point_zero(path=None):
    why = keydist.explain_bad_interpreter("/usr/bin/python2")
    assert why
    assert "Python 2 " in why
    assert "2.0" not in why, "python2 carries no minor; 2.0 names nothing"


# --- the three places that write it ----------------------------------------

def _app_src():
    with open("backend/app.py", encoding="utf-8") as fh:
        return fh.read()


def test_the_inventory_editors_validate_it():
    """_sanitize_host_vars backs BOTH the host Vars cell and Group variables."""
    src = _app_src()
    block = src.split("def _sanitize_host_vars", 1)[1][:2000]
    assert "ansible_python_interpreter" in block
    assert "explain_bad_interpreter" in block


def test_the_build_infrastructure_field_validates_it():
    src = _app_src()
    block = src.split("db.set_infra_options(pid", 1)[0][-900:]
    assert "explain_bad_interpreter" in block, \
        "the form that writes the value must refuse one that cannot work"
    assert "python_interpreters(" in block, \
        "read it through the same function that assigns it, so the two cannot drift"
