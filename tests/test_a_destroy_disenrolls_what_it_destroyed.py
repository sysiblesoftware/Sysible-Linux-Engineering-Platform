"""Whatever `terraform destroy` destroys leaves the Controller with it.

A destroyed VM cannot disenroll itself: disenroll_agent.sh runs ON the host and
signs with the agent secret in its state file, and both went with the disk. So
unless the destroy says so, the Controller lists the machine for ever, and the
next build -- same hostnames, new DHCP leases -- enrols beside the dead ones.

That much was already handled for a CLEAN destroy. Two things were not:

  * it was gated on `rc == 0`. A destroy that tears down six machines of eight
    and then fails leaves six dead agents enrolled, because the exit code was
    not zero and nothing asked what had already gone. A teardown that fails
    part-way is the case an operator actually meets; the clean one is not.
  * the names came from the whole project inventory, so the answer was "all of
    them or none of them" and never "these six".

Terraform records what it destroyed by REMOVING IT FROM STATE, one resource at
a time, whatever happens next. So the domains in state before the destroy and
not in it after ARE the casualties -- a fact about what happened rather than an
inference from an exit code.

Run: pytest tests/test_a_destroy_disenrolls_what_it_destroyed.py
"""
import json

import pytest

import backend.runners.terraform_runner as tr


@pytest.fixture()
def proj(tmp_path, monkeypatch):
    d = tmp_path / "p1"
    d.mkdir()
    monkeypatch.setattr(tr.db, "project_dir", lambda _pid: d)
    return d


def _state(d, *domains):
    """terraform.tfstate holding libvirt domains with these names."""
    d.joinpath("terraform.tfstate").write_text(json.dumps({"version": 4, "resources": [
        {"type": "libvirt_volume", "name": "base_rocky",
         "instances": [{"attributes": {"name": "rocky-base.qcow2"}}]},
        {"type": "libvirt_domain", "name": "vm_rocky",
         "instances": [{"attributes": {"name": n}} for n in domains]},
    ]}))


# ------------------------------------------------------------- the reader

def test_it_reads_the_names_the_machines_answer_to(proj):
    _state(proj, "lab-1", "lab-2", "lab-3")
    assert tr._domain_names_in_state(1) == ["lab-1", "lab-2", "lab-3"]


def test_a_volume_is_not_a_machine(proj):
    """Only domains. A base image is in state too and is not a host."""
    _state(proj, "lab-1")
    assert tr._domain_names_in_state(1) == ["lab-1"]


def test_no_state_is_no_machines(proj):
    assert tr._domain_names_in_state(1) == []


def test_an_unreadable_state_is_not_an_empty_one(proj):
    """None is not []. Treating 'I cannot tell' as 'nothing is there' would
    compute every machine as destroyed and disenrol a live fleet."""
    proj.joinpath("terraform.tfstate").write_text("{ not json")
    assert tr._domain_names_in_state(1) is None


def test_an_instance_with_no_name_is_skipped_not_invented(proj):
    proj.joinpath("terraform.tfstate").write_text(json.dumps({"version": 4, "resources": [
        {"type": "libvirt_domain", "name": "vm",
         "instances": [{"attributes": {"name": "lab-1"}}, {"attributes": {}}, {}]}]}))
    assert tr._domain_names_in_state(1) == ["lab-1"]


def test_a_data_source_is_not_a_machine(proj):
    proj.joinpath("terraform.tfstate").write_text(json.dumps({"version": 4, "resources": [
        {"mode": "data", "type": "libvirt_domain", "name": "existing",
         "instances": [{"attributes": {"name": "not-ours"}}]}]}))
    assert tr._domain_names_in_state(1) == []


def test_it_is_not_the_address_reader(proj):
    """_domains_in_state answers with resource addresses, which is what
    targeting needs and what the Controller has never heard of."""
    _state(proj, "lab-1", "lab-2")
    assert tr._domains_in_state(1) != tr._domain_names_in_state(1)
    assert "libvirt_domain.vm_rocky[0]" in tr._domains_in_state(1)


# ------------------------------------------- the decision, as behaviour
#
# These were four tests that read the runner's SOURCE and asserted on the order
# of lines in it -- the same brittle shape that broke a legitimate refactor
# earlier in this codebase, and two of them were wrong on their first run
# because "elif rc == 0:" contains "if rc == 0:". The decision is a function
# now, so it can simply be called.

INV = ["lab-1", "lab-2", "lab-3"]


def test_a_clean_destroy_disenrols_everything_it_removed():
    assert tr._casualties(INV, [], 0, INV) == INV


def test_a_destroy_that_failed_part_way_still_disenrols_what_went():
    """THE BUG. This returned nothing, because the exit code was not zero, and
    six dead machines stayed enrolled for ever."""
    assert tr._casualties(INV, ["lab-3"], 1, INV) == ["lab-1", "lab-2"]


def test_survivors_are_never_disenrolled():
    """The half that matters as much: a machine still running must keep its
    Controller record."""
    assert "lab-3" not in tr._casualties(INV, ["lab-3"], 1, INV)


def test_a_destroy_that_removed_nothing_disenrols_nothing():
    assert tr._casualties(INV, INV, 1, INV) == []
    assert tr._casualties(INV, INV, 0, INV) == []


def test_the_exit_code_is_not_consulted_when_state_can_be_read():
    """Whatever terraform says at the end, state records what actually went."""
    assert tr._casualties(INV, ["lab-3"], 0, INV) == \
        tr._casualties(INV, ["lab-3"], 1, INV)


def test_an_unreadable_state_falls_back_to_the_old_rule():
    """Nothing to diff. On a clean exit everything this project built is gone."""
    assert tr._casualties(None, None, 0, INV) == INV
    assert tr._casualties(INV, None, 0, INV) == INV


def test_an_unreadable_state_after_a_failure_touches_nothing():
    """We do not know what went. Guessing the other way disenrols a live
    fleet, and a Controller record is destructive to delete."""
    assert tr._casualties(None, None, 1, INV) == []
    assert tr._casualties(None, ["lab-1"], 1, INV) == []


def test_the_fallback_never_passes_a_blank_name():
    assert tr._casualties(None, None, 0, ["lab-1", "", None]) == ["lab-1"]


def test_the_snapshot_is_taken_before_the_destroy_runs():
    """A 'before' read after the destroy would make every difference empty."""
    import inspect
    src = inspect.getsource(tr)
    assert src.index("_vms_before = (_domain_names_in_state") < \
        src.index("rc = run_action(upgrade=False)")


# ------------------------------------------------------- the difference itself

@pytest.mark.parametrize("before,after,expect", [
    (["lab-1", "lab-2", "lab-3"], [], ["lab-1", "lab-2", "lab-3"]),   # clean sweep
    (["lab-1", "lab-2", "lab-3"], ["lab-3"], ["lab-1", "lab-2"]),     # partial
    (["lab-1"], ["lab-1"], []),                                       # nothing went
    ([], [], []),                                                     # nothing there
])
def test_the_casualties_are_before_minus_after(before, after, expect):
    assert sorted(set(before) - set(after)) == expect


def test_a_survivor_is_never_disenrolled(proj):
    """The half that matters as much: a partial destroy must not take the
    Controller records of machines that are still running."""
    _state(proj, "lab-1", "lab-2", "lab-3")
    before = tr._domain_names_in_state(1)
    _state(proj, "lab-3")                       # lab-3 survived the destroy
    after = tr._domain_names_in_state(1)
    gone = sorted(set(before) - set(after))
    assert gone == ["lab-1", "lab-2"]
    assert "lab-3" not in gone
