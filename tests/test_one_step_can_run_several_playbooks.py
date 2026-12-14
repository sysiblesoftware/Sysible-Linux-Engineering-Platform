"""One Ansible step can run several playbooks, without a row each.

REPORTED against the Run pipeline dialog, with a screenshot of a five-step
sequence whose steps 3 and 4 were both Ansible and differed only in the
filename -- each restating the engine, the inventory and the credential:

    "There should definitely be a way to run several playbooks in the same
     pipeline without having to this"

A step row may now carry `targets`, and it expands into ONE RUN PER PLAYBOOK,
sharing that row's inventory, credential and options.

THE OTHER DESIGN WAS REJECTED ON PURPOSE. `ansible-playbook a.yml b.yml` in one
invocation is what Ansible does natively and would have been less code, but it
collapses the two playbooks into a single run: one row, one log, one column in
the run graphic, one pass/fail. Asked which was wanted, the operator chose a run
each -- the same thing the repeated rows produced. So only the typing goes away;
everything downstream sees exactly what it saw before.

`target` still carries the FIRST playbook. _validate_steps requires a non-empty
target, saved pipelines are stored verbatim and may be read by a build that
predates `targets`, and the run row itself is keyed on it -- so leaving it set
means nothing had to learn a new shape to keep working.

Run: pytest tests/test_one_step_can_run_several_playbooks.py
"""
import time

import pytest

import backend.app as appmod
import backend.db as db
from backend.app import _step_targets


@pytest.fixture
def pid(client):
    r = client.post("/infra", json={"name": "multi" + str(int(time.time() * 1000) % 100000),
                                    "provider": "libvirt",
                                    "options": {"count": 1, "name_prefix": "web"}})
    return r.json()["project_id"]


@pytest.fixture(autouse=True)
def _anything_is_a_playbook(monkeypatch):
    # The expansion is what is under test, not whether the files exist on disk.
    monkeypatch.setattr(appmod, "_assert_runnable_playbook", lambda *a, **k: None)


@pytest.fixture(autouse=True)
def _clean_registry():
    yield
    appmod._LIVE_RUNS.clear()


# ---- the expansion itself --------------------------------------------------
def test_several_playbooks_expand_in_order():
    assert _step_targets({"target": "config.yaml",
                          "targets": ["config.yaml", "users.yml"]}, "ansible") \
        == ["config.yaml", "users.yml"]


def test_one_playbook_is_unchanged():
    assert _step_targets({"target": "site.yml"}, "ansible") == ["site.yml"]


def test_a_repeated_playbook_is_not_run_twice():
    # Two identical rows were possible before and merely wasteful; a duplicate
    # inside ONE row is a slip, and running it twice is never what was meant.
    assert _step_targets({"targets": ["a.yml", "a.yml", "b.yml"]}, "ansible") \
        == ["a.yml", "b.yml"]


def test_blank_entries_are_dropped():
    # The "+ playbook" button appends an empty row; leaving one unfilled must not
    # queue a run with no target.
    assert _step_targets({"target": "a.yml", "targets": ["a.yml", "", "   "]},
                         "ansible") == ["a.yml"]


def test_an_empty_list_falls_back_to_the_single_target():
    assert _step_targets({"target": "a.yml", "targets": []}, "ansible") == ["a.yml"]


@pytest.mark.parametrize("kind", ["terraform", "molecule", "inventory", "enroll"])
def test_only_ansible_expands(kind):
    """A stray `targets` must not turn one terraform apply into several.

    The dialog only offers this for Ansible, but a saved pipeline is stored
    verbatim and hand-edited JSON reaches the same code path.
    """
    got = _step_targets({"target": "apply", "targets": ["x", "y"]}, kind)
    assert got == ["apply"], f"{kind} expanded into {got}"


# ---- end to end, through the dispatcher ------------------------------------
def test_a_two_playbook_step_queues_two_runs(client, pid):
    r = client.post("/pipelines/run", json={
        "project_id": pid, "stop_on_failure": True,
        "steps": [{"kind": "ansible", "target": "config.yaml",
                   "targets": ["config.yaml", "users.yml"]}]})
    assert r.status_code == 200, r.text
    ids = r.json()["run_ids"]
    assert len(ids) == 2, f"one row per playbook expected, got {len(ids)}"
    rows = [db.get_run(i) for i in ids]
    assert [x["target"] for x in rows] == ["config.yaml", "users.yml"]
    assert all(x["kind"] == "ansible" for x in rows)
    # One sequence, so the graphic still draws them as one run.
    assert len({x["group_id"] for x in rows}) == 1


def test_the_expanded_runs_share_the_rows_inventory_and_credential(client, pid):
    inv = client.post("/inventories", json={"name": "multi-inv" + str(int(time.time() * 1000) % 100000)})
    iid = inv.json()["id"]
    r = client.post("/pipelines/run", json={
        "project_id": pid, "stop_on_failure": True,
        "steps": [{"kind": "ansible", "target": "a.yml", "targets": ["a.yml", "b.yml"],
                   "inventory_id": iid}]})
    assert r.status_code == 200, r.text
    rows = [db.get_run(i) for i in r.json()["run_ids"]]
    assert len(rows) == 2
    assert all(x["inventory_id"] == iid for x in rows), \
        "the second playbook did not inherit the row's inventory"


def test_a_single_playbook_step_still_queues_one_run(client, pid):
    r = client.post("/pipelines/run", json={
        "project_id": pid, "stop_on_failure": True,
        "steps": [{"kind": "ansible", "target": "only.yml"}]})
    assert r.status_code == 200, r.text
    assert len(r.json()["run_ids"]) == 1


def test_a_sequence_mixes_expanded_and_plain_steps(client, pid):
    r = client.post("/pipelines/run", json={
        "project_id": pid, "stop_on_failure": True,
        "steps": [{"kind": "terraform", "target": "apply", "tool": "tofu"},
                  {"kind": "ansible", "target": "a.yml", "targets": ["a.yml", "b.yml"]}]})
    assert r.status_code == 200, r.text
    rows = [db.get_run(i) for i in r.json()["run_ids"]]
    assert [x["target"] for x in rows] == ["apply", "a.yml", "b.yml"], \
        "the expansion broke the order of the sequence"


# ---- the dialog ------------------------------------------------------------
def _ide():
    import os
    here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    return open(os.path.join(here, "webgui", "frontend", "src", "views", "Ide.jsx"),
                encoding="utf-8").read()


def test_the_dialog_offers_more_than_one_playbook():
    src = _ide()
    assert "function PlaybookTargets(" in src, "the step row cannot take a second playbook"
    assert "＋ playbook" in src, "there is no way to add one"


def test_the_dialog_writes_both_target_and_targets():
    # target alone would lose the extra playbooks; targets alone would trip
    # _validate_steps, which requires a non-empty target.
    src = _ide()
    at = src.index("<PlaybookTargets")
    block = src[at:at + 400]
    assert "targets: l" in block and "target: l[0]" in block, \
        f"the row does not write both forms: {block[:200]}"


def test_only_ansible_rows_get_the_multi_picker():
    # Molecule shares the file picker and the backend does not expand it, so
    # offering it there would promise something that never happens.
    src = _ide()
    at = src.index("<PlaybookTargets")
    before = src[max(0, at - 200):at]
    assert "st.kind === 'ansible'" in before, \
        "the multi-playbook picker is not gated to Ansible"
