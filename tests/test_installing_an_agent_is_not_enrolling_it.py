"""Enrolment is only enrolment once the Controller says so.

The enroll step reported this:

    ✓ ubuntu-1 192.168.122.133 — agent installed — self-enrolling
    ✓ rocky-1  192.168.122.47  — agent installed — self-enrolling
    ✓ arch-1   192.168.122.200 — agent installed — self-enrolling
    ✓ suse-1   192.168.122.168 — agent installed — self-enrolling

    Enrolled 4/4 into Sysible Controller.
    == finished: exit code 0 ==

while the Controller's own dashboard read "0 agents enrolled". Four ticks, a
success summary and a zero exit code for work that had not happened.

The cause is in one line:

    ok = r.returncode == 0 and "SLEP_AGENT_OK" in (r.stdout or "")

That is the exit status of the INSTALLER. The agent registers with the Controller
afterwards, over the network, on its own schedule -- so "it worked" and "it
installed and then never registered" are the same value here. The summary then
printed the word "Enrolled" over a count of installations.

The fix asks the Controller. fetch_hosts() reads its /agents endpoint, which is
the same list the dashboard's counter comes from, so this check cannot disagree
with what the operator is looking at.
"""
import re
from pathlib import Path

import pytest

import backend.app as appmod

APP_SRC = (Path(__file__).resolve().parents[1] / "backend" / "app.py").read_text(encoding="utf-8")


@pytest.fixture(autouse=True)
def _fast(monkeypatch):
    """Keep the poll from actually waiting."""
    monkeypatch.setattr(appmod, "_ENROLL_CONFIRM_SECONDS", 0.2)
    monkeypatch.setattr(appmod, "_ENROLL_POLL_SECONDS", 0.01)


CTRL = {"name": "Sysible Controller", "base_url": "https://ctrl.lan", "api_key": "k"}


def _controller_returning(hosts, monkeypatch, calls=None):
    """Stub the Controller with fetch_hosts' REAL return shape.

    These tests first stubbed a bare list, because fetch_hosts' docstring said it
    returned "a normalized, importable list". It does not -- it returns
    {"hosts": [...], "errors": [...]} -- so the code under test iterated the dict,
    read every agent as the string "hosts" and confirmed nothing, while all eleven
    of these passed. The integration test in test_infra.py is what caught it. A
    stub of the wrong shape is worse than no test, so the shape is pinned here.
    """
    def fake(ctrl, fn):
        if calls is not None:
            calls.append(1)
        return {"hosts": hosts, "errors": []}
    monkeypatch.setattr(appmod, "_controller_call", fake)


def _results():
    return [
        {"name": "ubuntu-1", "ip": "192.168.122.133", "ok": True, "detail": "agent installed — self-enrolling"},
        {"name": "rocky-1", "ip": "192.168.122.47", "ok": True, "detail": "agent installed — self-enrolling"},
    ]


def test_a_host_the_controller_lists_is_enrolled(monkeypatch):
    _controller_returning([
        {"name": "ubuntu-1", "address": "192.168.122.133", "source": "agent"},
        {"name": "rocky-1", "address": "192.168.122.47", "source": "agent"},
    ], monkeypatch)
    rs = _results()
    appmod._confirm_enrolled(CTRL, rs)
    assert all(r["ok"] and r.get("enrolled") for r in rs), rs
    assert all("enrolled" in r["detail"] for r in rs), rs


def test_a_host_the_controller_does_not_list_is_not_enrolled(monkeypatch):
    """The reported bug, exactly: the installer succeeded and nothing registered."""
    _controller_returning([], monkeypatch)
    rs = _results()
    appmod._confirm_enrolled(CTRL, rs)
    assert not any(r["ok"] for r in rs), rs
    for r in rs:
        assert "does not list it" in r["detail"], r["detail"]
        assert "sysible-agent" in r["detail"], "no way to find out why: " + r["detail"]


def test_the_word_self_enrolling_never_survives_to_the_log(monkeypatch):
    """It describes an intention, not an outcome, and it was sitting next to a tick."""
    _controller_returning([], monkeypatch)
    rs = _results()
    appmod._confirm_enrolled(CTRL, rs)
    assert not any("self-enrolling" in r["detail"] for r in rs), rs


def test_a_host_is_matched_by_address_when_its_name_differs(monkeypatch):
    """An agent registers under the hostname the guest believes it has, which is
    not always the name Terraform gave the domain."""
    _controller_returning([
        {"name": "ubuntu", "address": "192.168.122.133", "source": "agent"},
    ], monkeypatch)
    rs = [_results()[0]]
    appmod._confirm_enrolled(CTRL, rs)
    assert rs[0]["ok"] and rs[0]["enrolled"], rs


def test_an_ssh_transport_host_does_not_count_as_an_enrolled_agent(monkeypatch):
    """fetch_hosts returns both kinds. A host registered as an SSH target is not an
    agent, and counting it would recreate the bug for anyone using both."""
    _controller_returning([
        {"name": "ubuntu-1", "address": "192.168.122.133", "source": "ssh"},
    ], monkeypatch)
    rs = [_results()[0]]
    appmod._confirm_enrolled(CTRL, rs)
    assert not rs[0]["ok"], rs


def test_an_unreachable_controller_is_reported_not_assumed_good(monkeypatch):
    def boom(ctrl, fn):
        raise RuntimeError("connection refused")
    monkeypatch.setattr(appmod, "_controller_call", boom)
    rs = [_results()[0]]
    appmod._confirm_enrolled(CTRL, rs)
    assert not rs[0]["ok"], rs
    assert "connection refused" in rs[0]["detail"], rs[0]["detail"]


def test_nothing_installed_means_nothing_to_confirm(monkeypatch):
    """No Controller call at all when every install already failed."""
    calls = []
    _controller_returning([], monkeypatch, calls)
    rs = [{"name": "x", "ip": "1.2.3.4", "ok": False, "detail": "ssh refused"}]
    appmod._confirm_enrolled(CTRL, rs)
    assert calls == [], "polled the Controller with nothing installed"
    assert rs[0]["detail"] == "ssh refused", "an install failure was overwritten"


def test_the_poll_stops_as_soon_as_everything_is_confirmed(monkeypatch):
    """Otherwise every successful enrolment pays the full timeout."""
    calls = []
    _controller_returning([
        {"name": "ubuntu-1", "address": "192.168.122.133", "source": "agent"},
        {"name": "rocky-1", "address": "192.168.122.47", "source": "agent"},
    ], monkeypatch, calls)
    monkeypatch.setattr(appmod, "_ENROLL_CONFIRM_SECONDS", 60)
    appmod._confirm_enrolled(CTRL, _results())
    assert len(calls) == 1, f"polled {len(calls)} times when the first answer was complete"


# ------------------------------------------------------------------ the report

def test_the_counts_are_recomputed_after_verification():
    """`enrolled` must be derived from the verified results, not from the installer
    tally it used to be."""
    src = re.sub(r'""".*?"""', '""', APP_SRC, flags=re.S)
    fn = src.index("def _enroll_infra_agents(")
    body = src[fn:fn + 4000]
    # The CALL, not its punctuation. Matching the exact argument list broke the
    # day the verification learned to ask the host why it had not registered and
    # grew a bastion/keyfile to ask over -- which is a better check, failing a
    # test written to protect a weaker one.
    assert "_confirm_enrolled(ctrl, results" in body, "the agent path never verifies"
    assert re.search(r'"enrolled":\s*sum\(1 for r in results if r\.get\("ok"\)\)', body), \
        "enrolled is still the installer count"
    assert '"installed": ok_n' in body, "the installer count is no longer reported at all"


def test_the_summary_distinguishes_installed_from_enrolled():
    src = re.sub(r'""".*?"""', '""', APP_SRC, flags=re.S)
    src = re.sub(r"(?<!['\"])#.*$", "", src, flags=re.M)
    assert "had the agent installed" in src, \
        "the summary never separates installs from enrolments"


def test_the_ssh_transport_path_was_left_alone():
    """_enroll_infra_hosts registers hosts through the Controller's API synchronously
    -- its count is already a fact, and wrapping it in a poll would be noise."""
    src = APP_SRC
    fn = src.index("def _enroll_infra_hosts(")
    body = src[fn:src.index("def ", fn + 10)]
    assert "_confirm_enrolled" not in body, \
        "the synchronous SSH-registration path grew an asynchronous confirmation"


def test_a_bare_list_is_still_accepted(monkeypatch):
    """Defensive: if fetch_hosts ever does become the list its docstring claimed,
    confirmation must not start silently failing again."""
    monkeypatch.setattr(appmod, "_controller_call", lambda ctrl, fn: [
        {"name": "ubuntu-1", "address": "192.168.122.133", "source": "agent"},
    ])
    rs = [_results()[0]]
    appmod._confirm_enrolled(CTRL, rs)
    assert rs[0]["ok"], rs


def test_the_dict_shape_is_what_fetch_hosts_really_returns():
    """Pin the contract at its source, so the stub above cannot drift from it."""
    src = (Path(__file__).resolve().parents[1] / "backend" / "controller_import.py").read_text(encoding="utf-8")
    fn = src.index("def fetch_hosts(")
    body = src[fn:src.index("\n@", fn)] if "\n@" in src[fn:] else src[fn:fn + 3000]
    assert 'return {"hosts": out, "errors": errors}' in body, \
        "fetch_hosts' return shape changed -- _confirm_enrolled unwraps it"
