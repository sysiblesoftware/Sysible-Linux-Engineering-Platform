"""A pipeline step that takes this project's machines out of the Controller.

A destroy already disenrols what it destroyed, read out of terraform state. That
is automatic and it cannot reach everything:

  * machines destroyed OUTSIDE SLEP -- virsh, or a terraform run from somebody's
    own shell -- which nothing in a SLEP run ever sees;
  * decommissioning without tearing anything down: handing the machines to
    another team, or retiring the Controller rather than the hosts;
  * doing it deliberately and in order, as a step you can see in the pipeline,
    rather than as a side effect of a destroy exiting zero.

So: a 'decom' pseudo-step, the counterpart to 'enroll'.

ORDER IS THE TRAP, and the step says so instead of leaving it to be found. A
decom placed after a successful destroy finds nothing: the destroy empties the
project's inventory, and has already disenrolled what it removed. Put it BEFORE
the destroy.

Run: pytest tests/test_a_pipeline_can_decommission.py
"""
import re

import pytest

import backend.app as app_mod


# ------------------------------------------------ it is a step at all

def test_decom_is_a_pseudo_step():
    """Pseudo: no engine runner and no target to pick."""
    assert "decom" in app_mod._PSEUDO_STEPS


def test_it_has_a_runner_wired_to_the_worker():
    import inspect
    src = inspect.getsource(app_mod)
    assert "def _run_decom_step(" in src
    assert 'elif kind == "decom":' in src, "the worker never dispatches it"


def test_it_carries_a_controller_like_enroll_does():
    import inspect
    src = inspect.getsource(app_mod)
    assert 'kind in ("enroll", "decom")' in src, \
        "a decom step cannot be pointed at a Controller"


def test_the_disenroll_helper_can_be_pointed_at_one():
    import inspect
    sig = inspect.signature(app_mod._disenroll_infra_hosts)
    assert "controller_id" in sig.parameters
    assert sig.parameters["controller_id"].default is None, \
        "the terraform runner calls this without one and must keep working"


# ------------------------------------------------ what it does when it runs

class _Rec:
    """Capture what the step writes and what it asked to be removed."""
    def __init__(self):
        self.status = []
        self.removed = None
        self.controller_id = "unset"


@pytest.fixture()
def step(tmp_path, monkeypatch):
    rec = _Rec()
    log = tmp_path / "run.log"
    monkeypatch.setattr(app_mod.db, "run_log_path", lambda _rid: log)
    monkeypatch.setattr(app_mod.db, "set_run_status",
                        lambda rid, st, **kw: rec.status.append(st))
    monkeypatch.setattr(app_mod.db, "log_audit", lambda *a, **k: None)

    def _disenroll(pid, names, emit=None, controller_id=None):
        rec.removed = list(names)
        rec.controller_id = controller_id
        if emit:
            emit(f"-- SLEP: removed {len(names)} destroyed VM(s) from Controller A")
        return len(names)
    monkeypatch.setattr(app_mod, "_disenroll_infra_hosts", _disenroll)
    rec.log = log
    return rec


def _run(rec, hosts, monkeypatch, controller_id=None):
    monkeypatch.setattr(app_mod, "_infra_inventory_hosts", lambda _pid: hosts)
    ok = app_mod._run_decom_step(1, {"id": 1, "name": "lab"}, "tester",
                                 controller_id=controller_id)
    return ok, rec.log.read_text()


def test_it_removes_the_machines_this_project_recorded(step, monkeypatch):
    ok, text = _run(step, [{"name": "lab-1"}, {"name": "lab-2"}], monkeypatch)
    assert ok is True
    assert step.removed == ["lab-1", "lab-2"]
    assert step.status[-1] == "success"
    assert "lab-1" in text and "Removed 2 of 2" in text


def test_it_names_them_before_removing_them(step, monkeypatch):
    """A destructive, outward-facing step says what it is about to touch."""
    _, text = _run(step, [{"name": "lab-1"}, {"name": "lab-2"}], monkeypatch)
    assert text.index("lab-1") < text.index("Removed 2 of 2")
    assert "2 machine(s) to remove" in text


def test_it_passes_the_controller_picked_on_the_step(step, monkeypatch):
    _run(step, [{"name": "lab-1"}], monkeypatch, controller_id=7)
    assert step.controller_id == 7


def test_a_nameless_inventory_row_is_not_passed_on(step, monkeypatch):
    _run(step, [{"name": "lab-1"}, {"name": ""}, {}], monkeypatch)
    assert step.removed == ["lab-1"]


# ------------------------------------------------ nothing to do is not failure

def test_nothing_to_remove_is_a_success(step, monkeypatch):
    """A pipeline ending in decom must not go red for being run twice, or on a
    project whose machines are already gone."""
    ok, text = _run(step, [], monkeypatch)
    assert ok is True
    assert step.status[-1] == "success"
    assert "== finished: exit code 0 ==" in text


def test_an_empty_run_explains_the_order_rather_than_just_saying_nothing(step, monkeypatch):
    """THE TRAP. A decom after a successful destroy finds an empty inventory,
    and 'nothing to do' with no reason reads as a broken step."""
    _, text = _run(step, [], monkeypatch)
    assert "BEFORE" in text and "destroy" in text.lower()


def test_it_never_raises_out_of_the_pipeline(step, monkeypatch):
    """A step that throws takes the worker thread with it."""
    monkeypatch.setattr(app_mod, "_disenroll_infra_hosts",
                        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("controller down")))
    ok, text = _run(step, [{"name": "lab-1"}], monkeypatch)
    assert ok is False
    assert step.status[-1] == "failed"
    assert "controller down" in text


def test_an_unreadable_inventory_fails_rather_than_removing_nothing_quietly(step, monkeypatch):
    monkeypatch.setattr(app_mod, "_infra_inventory_hosts",
                        lambda _pid: (_ for _ in ()).throw(RuntimeError("no such project")))
    ok = app_mod._run_decom_step(1, {"id": 1, "name": "lab"}, "tester")
    assert ok is False
    assert step.status[-1] == "failed"


def test_a_partial_removal_says_why_the_rest_stayed(step, monkeypatch):
    monkeypatch.setattr(app_mod, "_disenroll_infra_hosts",
                        lambda pid, names, emit=None, controller_id=None: 1)
    _, text = _run(step, [{"name": "lab-1"}, {"name": "lab-2"}], monkeypatch)
    assert "Removed 1 of 2" in text
    assert "SSH-managed host is not SLEP" in text


# ------------------------------------------------ the console offers it

SRC = __import__("pathlib").Path(__file__).resolve().parents[1] / "webgui" / "frontend" / "src"

# The JSX ROW for a decom step, not merely the first mention of the kind. Two
# earlier versions of these tests sliced from `ide.index("st.kind === 'decom'")`
# and caught the `controller_id:` and `hosts:` payload lines instead, which sit
# above it -- passing or failing for reasons that had nothing to do with the row.
_ROW_ANCHOR = ": st.kind === 'decom'\n            ? (<>"


def _decom_row(ide: str) -> str:
    assert ide.count(_ROW_ANCHOR) == 1, "the decom row is not where this expects it"
    return ide[ide.index(_ROW_ANCHOR):][:2200]


def test_the_pipeline_dialog_offers_the_step():
    ide = (SRC / "views" / "Ide.jsx").read_text(encoding="utf-8")
    assert '<option value="decom">' in ide, "the step cannot be added from the console"
    assert "defTarget" in ide and "'decom' ? '← Controller'" in ide, \
        "picking decom would leave the row's target as a playbook name"


def test_the_console_warns_about_the_order():
    ide = (SRC / "views" / "Ide.jsx").read_text(encoding="utf-8")
    # The JSX ROW, not the first mention -- `controller_id:` names the kind
    # earlier in the file and sliced from there the warning is out of range.
    row = _decom_row(ide)
    assert "before" in row.lower() and "destroy" in row.lower(), \
        "nothing tells the operator where to put it"


def test_the_run_graphic_does_not_draw_it_as_an_ansible_play():
    """It reaches no hosts and runs no tasks. Falling through to the Ansible
    view drew an empty ok/changed grid, which is how the enroll step got its
    own view too."""
    rv = (SRC / "views" / "RunViz.jsx").read_text(encoding="utf-8")
    assert "if (engine === 'decom')" in rv
    parse = (SRC / "runParse.js").read_text(encoding="utf-8")
    assert "engine === 'decom'" in parse, "the log is parsed as an Ansible play"


# ------------------------------------------- the explicit list

def test_a_named_list_is_what_gets_removed(step, monkeypatch):
    """The point of the step. A machine destroyed outside SLEP was never in this
    project's inventory, so reading the inventory could not reach it."""
    monkeypatch.setattr(app_mod, "_infra_inventory_hosts",
                        lambda _pid: [{"name": "from-inventory"}])
    app_mod._run_decom_step(1, {"id": 1, "name": "lab"}, "tester",
                            hosts="gone-1\ngone-2")
    assert step.removed == ["gone-1", "gone-2"]
    assert "from-inventory" not in (step.removed or [])


@pytest.mark.parametrize("raw,expect", [
    ("a\nb\nc", ["a", "b", "c"]),
    ("a, b,c", ["a", "b", "c"]),
    ("  a   b  ", ["a", "b"]),
    ("a\n\n b , b \n a", ["a", "b"]),          # duplicates dropped, order kept
    (["a", " b ", "", None], ["a", "b"]),
    ("", []),
    (None, []),
])
def test_the_list_is_read_the_way_a_person_types_it(raw, expect):
    """One per line, or commas, or spaces, in any mixture. Duplicates go,
    because the names are shown back before anything is deleted and the same
    name twice reads as two machines."""
    assert app_mod._decom_names(raw) == expect


def test_a_blank_list_falls_back_to_this_project_and_says_so(step, monkeypatch):
    """The common case needs no typing -- but "I removed eight machines" must
    never be a surprise."""
    _, text = _run(step, [{"name": "lab-1"}], monkeypatch)
    assert step.removed == ["lab-1"]
    assert "No machines named on this step" in text


def test_a_named_list_does_not_read_the_inventory_at_all(step, monkeypatch):
    def _boom(_pid):
        raise AssertionError("the inventory was read despite an explicit list")
    monkeypatch.setattr(app_mod, "_infra_inventory_hosts", _boom)
    app_mod._run_decom_step(1, {"id": 1, "name": "lab"}, "tester", hosts="gone-1")
    assert step.removed == ["gone-1"]


def test_the_list_survives_the_trip_from_the_pipeline(step, monkeypatch):
    """It is stashed at launch and read by the step, the way a terraform step's
    chosen binary is -- rather than widening a tuple eight call sites unpack."""
    monkeypatch.setattr(app_mod, "_infra_inventory_hosts", lambda _pid: [])
    app_mod.stash_decom_hosts(1, "stashed-1, stashed-2")
    app_mod._run_decom_step(1, {"id": 1, "name": "lab"}, "tester")
    assert step.removed == ["stashed-1", "stashed-2"]


def test_the_stash_does_not_leak_when_the_step_was_given_a_list(step, monkeypatch):
    monkeypatch.setattr(app_mod, "_infra_inventory_hosts", lambda _pid: [])
    app_mod.stash_decom_hosts(1, "stashed-1")
    app_mod._run_decom_step(1, {"id": 1, "name": "lab"}, "tester", hosts="direct-1")
    assert step.removed == ["direct-1"]
    assert 1 not in app_mod._DECOM_HOSTS, "the stashed list was left behind"


def test_the_console_offers_a_box_to_type_them_in():
    ide = (SRC / "views" / "Ide.jsx").read_text(encoding="utf-8")
    row = _decom_row(ide)
    assert "st.hosts" in row, "no way to name hosts on the step"
    assert "blank" in row.lower(), "nothing says what leaving it empty does"
