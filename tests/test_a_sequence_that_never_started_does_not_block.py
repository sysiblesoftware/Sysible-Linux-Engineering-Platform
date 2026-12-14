"""A sequence that never started must not block the project for ever.

REPORTED, with a screenshot of the pipeline editor refusing to launch:

    Run #1 (terraform apply) is a queued step of a sequence that is still in
    flight on this project. SLEP runs one at a time per project: wait for the
    sequence to finish, or stop it under Runs -- stopping any of its steps stops
    them all.

Run #1. The first run the project ever had, queued, with nothing executing it --
and the advice could not work: there was no sequence to wait for and stopping it
changed nothing a launch would notice.

Three ways a project could reach that state, all fixed here:

  1. _dispatch_pipeline wrote run rows as it validated, and its worker thread
     starts at the END. A sequence refused on step 3 therefore left rows for
     steps 1 and 2 queued with nothing that would ever run them. The request
     returned an error, so it looked like nothing had happened.

  2. The worker had no finally. A step that RAISED (rather than recording a
     failed run) took the thread with it and left every later step queued.

  3. The only thing that finished such rows was the startup sweep, so the one
     way out was to restart SLEP -- which an operator has no way to know.

The guard now clears a row nothing is executing instead of refusing on account of
it, and a run is "being executed" only if THIS process says so: the backend is one
uvicorn process with no --workers, so a row it does not recognise belongs to
nothing.
"""
import time

import pytest

import backend.app as appmod
import backend.db as db


def _backdate(rid: int, seconds: int):
    """Make a row older than the abandonment threshold."""
    with db._connect() as c:
        c.execute("UPDATE runs SET created=? WHERE id=?",
                  (int(time.time()) - seconds, rid))


def _old():
    return appmod._ABANDONED_AFTER_SECONDS + 5


@pytest.fixture
def pid(client):
    r = client.post("/infra", json={"name": "blk" + str(int(time.time() * 1000) % 100000),
                                    "provider": "libvirt",
                                    "options": {"count": 1, "name_prefix": "web"}})
    return r.json()["project_id"]


@pytest.fixture(autouse=True)
def _clean_registry():
    yield
    appmod._LIVE_RUNS.clear()


# ---- 1. a refused sequence leaves the project exactly as it found it --------
def test_a_pipeline_refused_part_way_writes_no_rows(client, pid, monkeypatch):
    before = len(db.list_runs(pid))
    calls = {"n": 0}
    real = appmod._assert_runnable_playbook

    def refuse_the_second(project, kind, target):
        calls["n"] += 1
        if calls["n"] == 2:
            raise appmod.HTTPException(status_code=400, detail="step 2 is not runnable")
        return real(project, kind, target)

    monkeypatch.setattr(appmod, "_assert_runnable_playbook", refuse_the_second)
    r = client.post("/pipelines/run", json={
        "project_id": pid,
        "steps": [{"kind": "terraform", "target": "apply"},
                  {"kind": "terraform", "target": "destroy"}]})
    assert r.status_code == 400, r.text
    assert calls["n"] >= 2, "the second step was never reached; the test proves nothing"
    assert len(db.list_runs(pid)) == before, \
        "a refused pipeline left run rows behind"


def test_and_the_project_can_still_be_launched(client, pid, monkeypatch):
    calls = {"n": 0}
    real = appmod._assert_runnable_playbook

    def refuse_the_second(project, kind, target):
        calls["n"] += 1
        if calls["n"] == 2:
            raise appmod.HTTPException(status_code=400, detail="step 2 is not runnable")
        return real(project, kind, target)

    monkeypatch.setattr(appmod, "_assert_runnable_playbook", refuse_the_second)
    client.post("/pipelines/run", json={
        "project_id": pid,
        "steps": [{"kind": "terraform", "target": "apply"},
                  {"kind": "terraform", "target": "destroy"}]})
    # THE POINT. Before this, that refusal was permanent.
    appmod._assert_no_active_run(pid)      # must not raise


# ---- 2. a row nothing is executing is cleared, not obeyed -------------------
def test_a_stale_queued_row_does_not_block(client, pid):
    rid = db.create_run(pid, "terraform", "apply", created_by="t")
    _backdate(rid, _old())
    appmod._assert_no_active_run(pid)      # must not raise
    assert db.get_run(rid)["status"] == "failed", \
        "the row that was blocking the project is still in flight"


def test_the_whole_sequence_is_cleared_not_one_step(client, pid):
    """Leaving four queued siblings behind blocks the project just as well."""
    gid = "abandoned-group"
    rids = [db.create_run(pid, "terraform", "apply", created_by="t", group_id=gid)
            for _ in range(4)]
    for r in rids:
        _backdate(r, _old())
    appmod._assert_no_active_run(pid)
    for r in rids:
        assert db.get_run(r)["status"] == "failed", f"#{r} was left in flight"


def test_the_log_says_what_happened_to_it(client, pid):
    """A run that silently turns red teaches the operator nothing."""
    rid = db.create_run(pid, "terraform", "apply", created_by="t")
    _backdate(rid, _old())
    appmod._assert_no_active_run(pid)
    text = db.run_log_path(rid).read_text()
    assert "abandoned" in text.lower(), text


# ---- 3. and a run that IS live still blocks, which is the whole guard -------
def test_a_live_run_still_blocks_however_old(client, pid):
    rid = db.create_run(pid, "terraform", "apply", created_by="t")
    db.set_run_status(rid, "running", started=1)
    _backdate(rid, _old() * 100)
    appmod._remember_runs([rid])
    with pytest.raises(appmod.HTTPException) as e:
        appmod._assert_no_active_run(pid)
    assert e.value.status_code == 409
    assert db.get_run(rid)["status"] == "running", "a live run was finished by the guard"


def test_a_brand_new_row_still_blocks(client, pid):
    """The race window: a run joins the registry microseconds after its row is
    written, but not in the same transaction. A row younger than the threshold is
    given the benefit of the doubt -- finishing someone's live run is far worse
    than a refusal that clears itself a minute later."""
    rid = db.create_run(pid, "terraform", "apply", created_by="t")
    with pytest.raises(appmod.HTTPException) as e:
        appmod._assert_no_active_run(pid)
    assert e.value.status_code == 409
    assert db.get_run(rid)["status"] == "queued"


def test_a_row_that_cannot_be_dated_is_never_abandoned():
    """No timestamp, no age, no verdict."""
    assert appmod._is_abandoned({"id": 1}) is False
    assert appmod._is_abandoned({"id": 1, "created": 0}) is False


def test_a_remembered_run_is_forgotten_again(client, pid):
    rid = db.create_run(pid, "terraform", "apply", created_by="t")
    _backdate(rid, _old())
    appmod._remember_runs([rid])
    assert appmod._is_abandoned(db.get_run(rid)) is False
    appmod._forget_runs([rid])
    assert appmod._is_abandoned(db.get_run(rid)) is True


# ---- 4. a worker that dies leaves nothing queued ----------------------------
def test_a_step_that_raises_does_not_strand_the_rest(client, pid, monkeypatch):
    """The runner raising -- rather than recording a failed run -- used to take
    the thread with it and leave every later step queued for ever."""
    def explode(kind):
        def _boom(run_id):
            raise RuntimeError("the runner threw")
        return _boom

    monkeypatch.setattr(appmod, "_runner_for", explode)
    r = client.post("/pipelines/run", json={
        "project_id": pid, "stop_on_failure": False,
        "steps": [{"kind": "terraform", "target": "apply"},
                  {"kind": "terraform", "target": "destroy"}]})
    assert r.status_code == 200, r.text
    rids = r.json()["run_ids"]
    deadline = time.time() + 20
    while time.time() < deadline:
        if all((db.get_run(i) or {}).get("status") not in db.ACTIVE_RUN_STATES
               for i in rids):
            break
        time.sleep(0.05)
    for i in rids:
        assert db.get_run(i)["status"] not in db.ACTIVE_RUN_STATES, \
            f"#{i} was left in flight by a worker that died"
    # And the project is launchable again straight away.
    appmod._assert_no_active_run(pid)
