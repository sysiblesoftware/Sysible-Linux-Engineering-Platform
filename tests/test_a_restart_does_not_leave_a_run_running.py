"""A run cannot outlive the process that was executing it.

    "I accidently ran an update while SLEP was running and now it's stuck.
     I clicked stop on this run and it didn't work"

Both halves are the same cause. A run is driven by a thread of the backend
process, its child registered in an IN-MEMORY dict, and the stop flag is an
in-memory set. `sysiblectl update` recreated the container, so:

  * the thread executing the run was gone, and nothing was left to notice;
  * the row stayed "running" for ever, because only that thread ever writes a
    terminal status;
  * the stop flag came back empty and had no thread to be read by, so the Stop
    button could not do anything at all.

Worse in combination with the one-run-at-a-time guard: active_run_for_project()
counts exactly these rows, so ONE interrupted run would have blocked every future
run on that project permanently. The guard and this sweep have to ship together,
which is why this test file exists alongside that one.

Safe because the backend is a single uvicorn process with no --workers (see
apps/slep/deploy/entrypoint.sh): nothing else executes runs, so at startup a row
still in flight is by definition orphaned.
"""
from pathlib import Path

import pytest

import backend.app as appmod
import backend.db as db


def test_a_running_row_is_finished_at_startup(client):
    pid = client.post("/infra", json={"name": "orph1", "provider": "libvirt",
                                      "options": {"count": 1, "name_prefix": "web"}}).json()["project_id"]
    rid = db.create_run(pid, "terraform", "destroy", created_by="t")
    db.set_run_status(rid, "running", started=1)

    # `in`, not `==`. The database is shared across this session, so an earlier
    # test file can leave an active row of its own and the exact-list assertion
    # then fails on a sweep that did its job -- which is the test reporting the
    # ORDER it ran in rather than the behaviour. (It did: [3, 4] == [4].) The
    # companion test below is what proves the sweep leaves finished runs alone.
    assert rid in db.reconcile_orphaned_runs()
    assert db.get_run(rid)["status"] == "failed"


def test_a_queued_row_is_finished_too(client):
    """A pipeline queues every step up front, so an interrupted sequence leaves one
    running step and several queued ones -- all of them orphans."""
    pid = client.post("/infra", json={"name": "orph2", "provider": "libvirt",
                                      "options": {"count": 1, "name_prefix": "web"}}).json()["project_id"]
    rid = db.create_run(pid, "ansible", "site.yml", created_by="t")   # stays 'queued'
    assert rid in db.reconcile_orphaned_runs()
    assert db.get_run(rid)["status"] == "failed"


def test_a_finished_run_is_left_exactly_alone(client):
    """An orphan MUST be present as well.

    The first version of this test created only the finished run -- and the sweep
    short-circuits on `if ids`, so with nothing orphaned the UPDATE never ran and
    its WHERE clause was never exercised. Mutating that clause to match every row
    left all seven tests passing. A finished run beside a genuine orphan is what
    actually puts the clause under test.
    """
    pid = client.post("/infra", json={"name": "orph3", "provider": "libvirt",
                                      "options": {"count": 1, "name_prefix": "web"}}).json()["project_id"]
    done = db.create_run(pid, "terraform", "apply", created_by="t")
    db.set_run_status(done, "success", finished=5)
    canceled = db.create_run(pid, "ansible", "site.yml", created_by="t")
    db.set_run_status(canceled, "canceled", finished=6)
    orphan = db.create_run(pid, "terraform", "destroy", created_by="t")
    db.set_run_status(orphan, "running", started=1)

    swept = db.reconcile_orphaned_runs()
    assert swept == [orphan], swept
    r = db.get_run(done)
    assert r["status"] == "success" and r["finished"] == 5, r
    assert db.get_run(canceled)["status"] == "canceled", db.get_run(canceled)


def test_the_project_is_usable_again_afterwards(client):
    """The whole point. Without this, one interrupted run plus the concurrency
    guard is a project nobody can ever run anything on again."""
    pid = client.post("/infra", json={"name": "orph4", "provider": "libvirt",
                                      "options": {"count": 1, "name_prefix": "web"}}).json()["project_id"]
    rid = db.create_run(pid, "terraform", "destroy", created_by="t")
    db.set_run_status(rid, "running", started=1)
    assert db.active_run_for_project(pid) is not None, "precondition: the project is blocked"
    db.reconcile_orphaned_runs()
    assert db.active_run_for_project(pid) is None, \
        "an interrupted run still blocks the project; the guard is now a permanent wedge"


def test_it_is_wired_to_startup():
    """A sweep nobody calls is a sweep that does not happen."""
    import re
    src = (Path(__file__).resolve().parents[1] / "backend" / "app.py").read_text(encoding="utf-8")
    src_nc = re.sub(r'""".*?"""', '""', src, flags=re.S)
    m = re.search(r'@app\.on_event\("startup"\)\s*\ndef\s+(\w+)\(\):(.{0,900})', src_nc, re.S)
    assert m, "no startup handler at all"
    found = False
    for m in re.finditer(r'@app\.on_event\("startup"\)\s*\ndef\s+\w+\(\):(.{0,900})', src_nc, re.S):
        if "reconcile_orphaned_runs()" in m.group(1):
            found = True
    assert found, "reconcile_orphaned_runs is never called from a startup handler"


def test_startup_never_stops_the_service(monkeypatch):
    """A failing sweep must not keep SLEP from booting -- that would turn a cosmetic
    bookkeeping problem into an outage."""
    def boom():
        raise RuntimeError("database is locked")
    monkeypatch.setattr(db, "reconcile_orphaned_runs", boom)
    appmod._finish_runs_orphaned_by_a_restart()      # must not raise


def test_the_run_log_says_what_happened(client):
    """A run that simply goes red with no explanation is the next support question."""
    pid = client.post("/infra", json={"name": "orph5", "provider": "libvirt",
                                      "options": {"count": 1, "name_prefix": "web"}}).json()["project_id"]
    rid = db.create_run(pid, "terraform", "destroy", created_by="t")
    db.set_run_status(rid, "running", started=1)
    appmod._finish_runs_orphaned_by_a_restart()
    text = db.run_log_path(rid).read_text()
    assert "interrupted" in text and "restarted" in text, text[-400:]
    assert "Re-run it" in text, text[-400:]
    assert "an update, a crash, or a host reboot" in text, \
        "the note does not say what could have caused it: " + text[-400:]
