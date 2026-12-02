"""A project runs one thing at a time.

Observed in the Runs list:

    #31-35  terraform → terraform → inventory → ansible → enroll   destroy   running
    #30     terraform                                              apply     running

An apply and a five-step sequence ending in destroy, on the SAME project, 25
seconds apart. Both drive terraform against one terraform.tfstate in one workdir.
The best case is a lock fight; the realistic case is a state file describing VMs
that no longer exist, or VMs it has forgotten, after which neither apply nor
destroy can put it right without hand-editing.

It is also a great deal of machine at once -- two terraform runs, four cloud-inits
and the platform's own containers -- which is how a 2-core host stops answering.

Nothing enforced this at all. The guard is per PROJECT, because two unrelated
projects share no state and running them together is the point of the product.
"""
import pytest

import backend.app as appmod
import backend.db as db


def test_queued_counts_as_active_not_just_running():
    """_dispatch_pipeline creates every step's run up front so the sequence is
    visible immediately, so a pipeline mid-flight has ONE running step and the rest
    queued. A guard that looked only for "running" would let a second launch in
    beside it -- which is the exact shape of the screenshot above."""
    assert set(db.ACTIVE_RUN_STATES) == {"queued", "running"}, db.ACTIVE_RUN_STATES


def test_an_active_run_blocks_a_new_run(monkeypatch):
    monkeypatch.setattr(db, "active_run_for_project",
                        lambda pid: {"id": 30, "kind": "terraform", "target": "apply",
                                     "status": "running", "group_id": ""})
    with pytest.raises(appmod.HTTPException) as e:
        appmod._assert_no_active_run(1)
    assert e.value.status_code == 409
    assert "#30" in e.value.detail and "terraform apply" in e.value.detail


def test_the_refusal_says_how_to_clear_it(monkeypatch):
    """A 409 that does not say what to do is a dead end."""
    monkeypatch.setattr(db, "active_run_for_project",
                        lambda pid: {"id": 30, "kind": "terraform", "target": "apply",
                                     "status": "running", "group_id": ""})
    with pytest.raises(appmod.HTTPException) as e:
        appmod._assert_no_active_run(1)
    assert "stop it" in e.value.detail.lower(), e.value.detail
    assert "state" in e.value.detail.lower(), "the reason it matters is not stated"


def test_a_sequence_is_named_as_a_sequence(monkeypatch):
    """"Run #31 is still queued" is baffling when the operator launched one
    pipeline; saying it belongs to a sequence is what makes it make sense."""
    monkeypatch.setattr(db, "active_run_for_project",
                        lambda pid: {"id": 31, "kind": "terraform", "target": "destroy",
                                     "status": "queued", "group_id": "abc123"})
    with pytest.raises(appmod.HTTPException) as e:
        appmod._assert_no_active_run(1)
    assert "sequence" in e.value.detail, e.value.detail


def test_no_active_run_is_silent(monkeypatch):
    monkeypatch.setattr(db, "active_run_for_project", lambda pid: None)
    appmod._assert_no_active_run(1)      # must not raise


def test_both_launch_paths_are_guarded():
    """A single run and a pipeline are separate entry points: _dispatch_pipeline
    builds its run rows itself rather than going through _dispatch_run, so guarding
    one would leave the other open -- and the observed collision was one of each."""
    import re
    from pathlib import Path
    src = (Path(__file__).resolve().parents[1] / "backend" / "app.py").read_text(encoding="utf-8")
    src = re.sub(r'""".*?"""', '""', src, flags=re.S)
    src = re.sub(r"(?<!['\"])#.*$", "", src, flags=re.M)
    for name in ("_dispatch_run", "_dispatch_pipeline"):
        i = src.index(f"def {name}(")
        body = src[i:src.index("\ndef ", i + 10)]
        assert "_assert_no_active_run(" in body, f"{name} does not check for an active run"


def test_the_guard_is_scoped_to_the_project():
    """Not the installation. Two projects share no state, and running them at the
    same time is the point of the product."""
    import inspect
    src = inspect.getsource(db.active_run_for_project)
    assert "project_id=?" in src, "the active-run query is not scoped to one project"


def test_a_finished_run_does_not_block(monkeypatch):
    """Only queued/running block. success/failed/canceled must not, or a project
    would be wedged forever by its own history."""
    import inspect
    src = inspect.getsource(db.active_run_for_project)
    for dead in ("success", "failed", "canceled"):
        assert f"'{dead}'" not in src, f"{dead} runs would block new work"


# ----------------------------------------------------------- smaller VMs

def _memory_field(provider: str) -> dict:
    from backend import infra
    for o in infra.provider_schema()[provider]["options"]:
        if o.get("key") == "memory":
            return o
    raise AssertionError(f"{provider} has no memory field")


def test_a_libvirt_vm_can_be_asked_for_under_a_gigabyte():
    """Four VMs at the 2048 default is 8GB asked of a host that may have 4 -- and a
    lab hypervisor is often the box running SLOP itself. These cloud images boot and
    complete cloud-init in 512MB."""
    choices = _memory_field("libvirt")["choices"]
    assert "512" in choices and "768" in choices, choices


def test_the_smaller_sizes_come_first():
    """A select is read in order; 512 after 16384 is a size nobody finds."""
    choices = _memory_field("libvirt")["choices"]
    assert choices == sorted(choices, key=int), choices


def test_the_default_is_unchanged():
    """Deliberate. Adding smaller options lets an operator choose one; silently
    shrinking every NEW project's VMs is a different decision, and not one to make
    on their behalf while they are debugging a host."""
    assert _memory_field("libvirt")["default"] == "2048"


# -------------------------------------------- the query itself, against a real DB
#
# Every guard test above monkeypatches active_run_for_project, so none of them
# exercise the SQL. That is exactly how a sibling fix shipped broken earlier today:
# its unit tests stubbed the very call whose return shape was wrong, and the
# integration test is what caught it. So one test drives the real route against a
# real database.

def test_a_queued_run_in_the_database_really_blocks_the_route(client):
    pid = client.post("/infra", json={"name": "conc1", "provider": "libvirt",
                                      "options": {"count": 1, "name_prefix": "web"}}).json()["project_id"]
    rid = db.create_run(pid, "terraform", "apply", created_by="t")   # left 'queued'
    r = client.post("/runs", json={"project_id": pid, "kind": "terraform", "target": "destroy"})
    assert r.status_code == 409, (r.status_code, r.text)
    assert f"#{rid}" in r.json()["detail"], r.json()


def test_the_project_is_free_again_once_the_run_finishes(client):
    pid = client.post("/infra", json={"name": "conc2", "provider": "libvirt",
                                      "options": {"count": 1, "name_prefix": "web"}}).json()["project_id"]
    rid = db.create_run(pid, "terraform", "apply", created_by="t")
    db.set_run_status(rid, "success", finished=1)
    assert db.active_run_for_project(pid) is None, "a finished run still blocks the project"


def test_another_project_is_not_blocked(client):
    """The query is scoped with project_id=?; this proves it rather than reading it."""
    a = client.post("/infra", json={"name": "conc3", "provider": "libvirt",
                                    "options": {"count": 1, "name_prefix": "web"}}).json()["project_id"]
    b = client.post("/infra", json={"name": "conc4", "provider": "libvirt",
                                    "options": {"count": 1, "name_prefix": "web"}}).json()["project_id"]
    db.create_run(a, "terraform", "apply", created_by="t")
    assert db.active_run_for_project(a) is not None
    assert db.active_run_for_project(b) is None, "an unrelated project was blocked too"


# ------------------------------------------------- the sentence has to be a sentence

@pytest.mark.parametrize("group_id,status", [("", "running"), ("g1", "queued"), ("g1", "running")])
def test_the_refusal_reads_as_english(monkeypatch, group_id, status):
    """The first version spliced a fragment into one sentence and produced

        Run #1 (terraform apply) is still queued of a running sequence on this project.

    which is the first thing the operator reads about the refusal. Built per case
    now, so each combination is a sentence rather than a template that happens to
    fit one of them."""
    monkeypatch.setattr(db, "active_run_for_project",
                        lambda pid: {"id": 1, "kind": "terraform", "target": "apply",
                                     "status": status, "group_id": group_id})
    with pytest.raises(appmod.HTTPException) as e:
        appmod._assert_no_active_run(1)
    d = e.value.detail
    for bad in ("queued of a", "running of a", "of a running sequence"):
        assert bad not in d, f"ungrammatical: {d}"
    assert d.startswith("Run #1 (terraform apply) is "), d
    assert ".." not in d and " ," not in d and ", then start this. " not in d.replace(
        "Runs, then start this. ", ""), d


def test_a_sequence_and_a_lone_run_are_described_differently(monkeypatch):
    """A queued step of a live sequence and a lone queued run need different advice:
    one is waited out, the other is stopped."""
    def detail(group_id):
        monkeypatch.setattr(db, "active_run_for_project",
                            lambda pid: {"id": 7, "kind": "ansible", "target": "site.yml",
                                         "status": "queued", "group_id": group_id})
        with pytest.raises(appmod.HTTPException) as e:
            appmod._assert_no_active_run(1)
        return e.value.detail
    seq, lone = detail("g1"), detail("")
    assert "sequence" in seq and "stops them all" in seq, seq
    assert "sequence" not in lone, lone
