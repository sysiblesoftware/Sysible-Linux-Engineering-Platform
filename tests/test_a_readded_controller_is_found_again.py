"""Deleting a Controller and re-adding it left every Enroll step broken.

REPORTED on run #134. Terraform, Inventory and the whole Ansible play were
green — every task, on the one machine the project builds. Then:

    !! The saved Controller was removed — pick a Controller to enroll into.

    "Now it's not finding my controller even though I deleted it and re-added
     it with the same name"

Same name, same URL, same machine. What changed was the row id, and two places
had the old one written down: the project's infra row, and the saved pipeline's
Enroll step.

_resolve_enroll_controller cleared the first and refused on the second. The
step's id arrives as the `controller_id` argument — the operator's explicit
pick — so a value that no longer resolved was treated as a decision, and the
fallback the function's own docstring promises ("when none is set it falls back
to the project's stored/only Controller") was never reached. The run then
failed identically on every attempt, including after reconnecting, because
nothing about reconnecting changes what the step has saved.

A dangling id is not a choice. It is checked against what exists before it is
honoured, and with exactly one Controller connected there is nothing to choose
between — refusing there is asking a question that has one answer.

Run: pytest tests/test_a_readded_controller_is_found_again.py
"""
import pytest

import backend.app as appmod
import backend.db as db


@pytest.fixture
def proj(client):
    """An infra project, and a Controller it was enrolled into.

    The `client` fixture is session-scoped, so one database serves the whole
    suite and Controllers created by other files are still there. These tests
    turn on HOW MANY are connected, so the slate is cleared at both ends --
    without it the count is whatever ran first and the assertions drift.
    """
    for c in db.list_controllers():
        db.delete_controller(c["id"])
    pid = client.post("/infra", json={"name": "Suse", "provider": "libvirt",
                                      "options": {"count": 1, "base_image": "x"}}
                      ).json()["project_id"]
    cid = db.create_controller("Sysible Controller", "https://192.168.8.247:9000",
                               "k-old", tls_cert="")
    db.set_infra_controller(pid, cid)
    yield {"pid": pid, "old": cid}
    for c in db.list_controllers():
        db.delete_controller(c["id"])


def _readd(name="Sysible Controller"):
    """What the operator did: delete it, connect it again under the same name."""
    return db.create_controller(name, "https://192.168.8.247:9000", "k-new", tls_cert="")


def test_the_step_still_naming_the_deleted_controller_finds_the_new_one(proj):
    """THE BUG. The pipeline step carries the old id; it must not be obeyed."""
    db.delete_controller(proj["old"])
    new = _readd()
    # controller_id is what the SAVED STEP sends — the id that no longer exists.
    _meta, ctrl = appmod._resolve_enroll_controller(proj["pid"],
                                                    controller_id=proj["old"])
    assert ctrl["id"] == new, (
        "the Enroll step still refuses: it names a Controller that was deleted, "
        "and that is being read as the operator's choice rather than as a stale "
        "pointer")


def test_the_project_remembers_the_one_it_actually_used(proj):
    """So the next run resolves directly instead of falling back again."""
    db.delete_controller(proj["old"])
    new = _readd()
    appmod._resolve_enroll_controller(proj["pid"], controller_id=proj["old"])
    assert db.get_infra(proj["pid"])["controller_id"] == new


def test_a_dangling_id_on_the_project_row_is_also_survivable(proj):
    """The other stored copy, with no step involved."""
    db.delete_controller(proj["old"])
    new = _readd()
    _meta, ctrl = appmod._resolve_enroll_controller(proj["pid"])
    assert ctrl["id"] == new


def test_a_controller_that_is_actually_picked_still_wins(proj):
    """Not "always guess" — a live, explicit choice is still obeyed."""
    other = db.create_controller("Second", "https://10.0.0.9:9000", "k2", tls_cert="")
    _meta, ctrl = appmod._resolve_enroll_controller(proj["pid"], controller_id=other)
    assert ctrl["id"] == other
    assert db.get_infra(proj["pid"])["controller_id"] == other


def test_several_controllers_and_a_dead_pointer_still_asks(proj):
    """With a real choice to make, guessing would be the wrong kind of helpful."""
    db.delete_controller(proj["old"])
    _readd("One")
    _readd("Two")
    with pytest.raises(Exception) as e:
        appmod._resolve_enroll_controller(proj["pid"], controller_id=proj["old"])
    detail = str(getattr(e.value, "detail", e.value))
    assert "pick" in detail.lower(), detail
    assert "more than one" in detail.lower(), (
        f"it must say WHY it cannot decide, not just refuse: {detail}")


def test_no_controller_at_all_says_to_connect_one(proj):
    """The genuinely empty case must not read as 'you deleted something'."""
    db.delete_controller(proj["old"])
    with pytest.raises(Exception) as e:
        appmod._resolve_enroll_controller(proj["pid"], controller_id=proj["old"])
    detail = str(getattr(e.value, "detail", e.value))
    assert "No Controller is connected" in detail, detail
