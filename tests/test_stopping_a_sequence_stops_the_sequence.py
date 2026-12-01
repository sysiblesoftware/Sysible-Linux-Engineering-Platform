"""Stop on a pipeline row stops the pipeline.

The Runs list shows a launched sequence as ONE row -- "#37-41" -- and aims Stop at
the group's FIRST run. cancel_run used to open with:

    if r.get("status") in ("success", "failed", "canceled"):
        return {"status": r["status"]}   # already finished

Steps run in order, so by the time anyone wants to stop a sequence its first step
has usually succeeded. Stop therefore did nothing at all, while a later step kept
running. Reported as "I clicked stop on this run and it didn't work", against a
group whose tooltip read:

    terraform · success
    terraform · running      <- the one that needed stopping
    inventory · queued
    ansible   · queued
    enroll    · canceled

The early return was right about one run and wrong about the group. "Nothing to
stop" is now a fact about the whole sequence.
"""
import pytest

import backend.app as appmod
import backend.db as db


@pytest.fixture
def project(client):
    return client.post("/infra", json={"name": "seqstop", "provider": "libvirt",
                                       "options": {"count": 1, "name_prefix": "web"}}).json()["project_id"]


def _group(pid, states, gid="g1"):
    """Build a launched sequence in the given per-step states. Returns the ids."""
    ids = []
    for kind, target, st in states:
        rid = db.create_run(pid, kind, target, created_by="t", group_id=gid)
        if st != "queued":
            db.set_run_status(rid, st, finished=(1 if st not in ("running",) else None))
        ids.append(rid)
    return ids


REPORTED = [("terraform", "destroy", "success"),
            ("terraform", "apply", "running"),
            ("inventory", "from VMs", "queued"),
            ("ansible", "config.yaml", "queued"),
            ("enroll", "→ Controller", "canceled")]


def test_stopping_the_first_step_stops_the_running_one(client, project):
    """The reported case, exactly: Stop aimed at a succeeded first step."""
    ids = _group(project, REPORTED)
    r = client.post(f"/runs/{ids[0]}/cancel")
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "canceling", r.json()
    assert db.get_run(ids[1])["status"] == "canceled", "the running step was left alone"


def test_the_queued_steps_are_stopped_too(client, project):
    """Otherwise the sequence marches on into the steps after the one you stopped."""
    ids = _group(project, REPORTED)
    client.post(f"/runs/{ids[0]}/cancel")
    for i in (2, 3):
        assert db.get_run(ids[i])["status"] == "canceled", f"step {i} still queued"


def test_the_already_finished_steps_are_not_rewritten(client, project):
    ids = _group(project, REPORTED)
    client.post(f"/runs/{ids[0]}/cancel")
    assert db.get_run(ids[0])["status"] == "success", "a succeeded step was overwritten"
    assert db.get_run(ids[4])["status"] == "canceled"


def test_the_response_names_what_was_stopped(client, project):
    """One click acting on four runs should say so, or the console cannot."""
    ids = _group(project, REPORTED)
    body = client.post(f"/runs/{ids[0]}/cancel").json()
    assert set(body["stopped"]) == {ids[1], ids[2], ids[3]}, body


def test_a_finished_sequence_still_reports_nothing_to_stop(client, project):
    """The early return was not wrong, only wrongly scoped. A sequence with nothing
    in flight must not be touched or reported as canceling."""
    ids = _group(project, [("terraform", "apply", "success"),
                           ("ansible", "site.yml", "failed")])
    body = client.post(f"/runs/{ids[0]}/cancel").json()
    assert body["status"] == "success" and body["stopped"] == [], body
    assert db.get_run(ids[1])["status"] == "failed"


def test_a_single_run_is_unaffected(client, project):
    """A run with no group_id is a group of one -- the old behaviour, preserved."""
    rid = db.create_run(project, "terraform", "apply", created_by="t")
    db.set_run_status(rid, "running", started=1)
    body = client.post(f"/runs/{rid}/cancel").json()
    assert body["status"] == "canceling" and body["stopped"] == [rid], body
    assert db.get_run(rid)["status"] == "canceled"


def test_stopping_from_a_middle_step_also_stops_the_sequence(client, project):
    """The console may aim at any member; all of them mean the same thing."""
    ids = _group(project, REPORTED)
    client.post(f"/runs/{ids[2]}/cancel")
    assert db.get_run(ids[1])["status"] == "canceled"
    assert db.get_run(ids[3])["status"] == "canceled"


def test_the_stop_flag_is_set_for_every_stopped_run(client, project):
    """Marking the row canceled is not enough on its own: the pipeline's thread
    decides whether to start the NEXT step by reading this flag."""
    from backend.runners import _common
    ids = _group(project, REPORTED)
    client.post(f"/runs/{ids[0]}/cancel")
    for i in (1, 2, 3):
        assert _common.is_stopped(ids[i]), f"step {i} was not flagged for the runner"
    for i in (1, 2, 3):
        _common.clear_stop(ids[i])
