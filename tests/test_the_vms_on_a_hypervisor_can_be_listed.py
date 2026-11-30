"""`POST /infra/list-vms` existed and nothing called it.

Found by the QA sweep's reachability pass. No view, no test, no doc mentioned it
anywhere in the tree — its own docstring said it was for "the Create form", and
the Create form did not use it. An endpoint nothing calls is not a feature; it is
surface, and this one is an authenticated POST that hands a URI to virsh.

It was worth keeping rather than deleting. "What is already running on this
host" is the first question anyone asks of a hypervisor, and the Hypervisors view
is where hypervisors now live — so it is wired up there instead.

Why it was stranded is worth recording, because it is a shape that will recur.
The hypervisor routes come in two families that take DIFFERENT arguments:

    SSH-based       hypervisor_id   provision, permissions, fix-permissions,
                                    why-no-ip  — they sudo over SSH
    virsh-over-URI  uri             networks, volumes, pool-start, net-start,
                                    list-vms   — they talk to libvirtd

The Manage modal was built around the first family, so its one `run()` helper
sends a `hypervisor_id` body. list-vms needs a `uri`, so it could not simply be
added to the ACTIONS table and was quietly left out. The stored hypervisor row
carries `uri` as a NOT NULL column, so the fix is to send that.

The reachability assertion here is deliberately about the VIEW, not about a
string appearing in the bundle: a path can reach api() through a variable, a
concatenation or a template hole, and a matcher that misses those cries wolf —
the first version of the sweep that found this reported 22 reachable routes as
missing, every one a false alarm.
"""
import pathlib
import re
import shutil
from unittest import mock

import pytest

VIEW = (pathlib.Path(__file__).resolve().parents[1]
        / "webgui" / "frontend" / "src" / "views" / "Hypervisors.jsx")


# ---- it is reachable -------------------------------------------------------
def test_the_hypervisors_view_calls_it():
    src = VIEW.read_text(encoding="utf-8")
    assert "infra/list-vms" in src, (
        "nothing in the Hypervisors view calls /infra/list-vms — it is an "
        "endpoint with no caller again")
    m = re.search(r"api\('infra/list-vms',\s*\{[^}]*json:\s*\{([^}]*)\}", src)
    assert m, "the call does not look like a POST with a json body:\n%s" % src[:0]
    assert "uri" in m.group(1), (
        "the call sends %r — list-vms resolves a libvirt URI, not an SSH target, "
        "so a hypervisor_id body would 400" % m.group(1).strip())


def test_the_button_is_offered_to_a_reader_too():
    """It is read-only (`virsh --readonly list --all`). Hiding it behind the
    writable check would make the one safe action the hardest to reach."""
    src = VIEW.read_text(encoding="utf-8")
    btn = src[src.index("listVms"):]
    chunk = btn[:btn.index("ACTIONS.filter")]
    assert "writable" not in chunk, (
        "the VMs button is gated on write access, but it changes nothing")


def test_it_needs_no_password():
    """The other actions sudo over SSH and take the password field. This one
    goes over the connection URI, and saying so stops an operator thinking they
    have to type a password to answer a read-only question."""
    src = VIEW.read_text(encoding="utf-8")
    chunk = src[src.index("listVms"):src.index("const run =")]
    assert "password" not in chunk, "the VMs call sends a password it does not need"


# ---- it works --------------------------------------------------------------
def _virsh(stdout, rc=0):
    return mock.Mock(returncode=rc, stdout=stdout, stderr="")


LIST_OUTPUT = """ Id   Name        State
----------------------------------
 1    ubuntu-1    running
 -    rocky-1     shut off
"""


def test_it_returns_the_domains_and_their_states(client):
    with mock.patch.object(shutil, "which", return_value="/usr/bin/virsh"), \
         mock.patch("backend.app.subprocess.run", return_value=_virsh(LIST_OUTPUT)):
        r = client.post("/infra/list-vms", json={"uri": "qemu:///system"})
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["ok"] is True, d
    assert {v["name"]: v["state"] for v in d["vms"]} == {
        "ubuntu-1": "running", "rocky-1": "shut off"}, d["vms"]


def test_it_asks_libvirt_read_only(client):
    """It must never be able to change anything: the whole reason it is offered
    without a write check."""
    with mock.patch.object(shutil, "which", return_value="/usr/bin/virsh"), \
         mock.patch("backend.app.subprocess.run", return_value=_virsh(LIST_OUTPUT)) as run:
        client.post("/infra/list-vms", json={"uri": "qemu:///system"})
    argv = run.call_args[0][0]
    assert "--readonly" in argv, "virsh is not called read-only: %s" % argv
    assert argv[0] == "virsh" and "list" in argv, argv
    assert not any(isinstance(a, str) and ";" in a for a in argv), (
        "something is being passed through a shell: %s" % argv)


def test_a_hostile_uri_is_refused_before_virsh_runs(client):
    """The same guard its siblings use. An unreachable endpoint is also an
    unexercised one, which is why this was worth asserting on the way in."""
    with mock.patch("backend.app.subprocess.run") as run:
        r = client.post("/infra/list-vms",
                        json={"uri": "qemu+ssh://h/system?command=/bin/sh"})
    assert r.status_code == 400, r.text
    assert not run.called, "virsh ran despite the URI being refused"


def test_a_hypervisor_that_cannot_be_reached_says_so_rather_than_failing(client):
    """An unreachable host is the ordinary case (laptop asleep, VPN down) and
    should read as an answer, not as a crash."""
    with mock.patch.object(shutil, "which", return_value="/usr/bin/virsh"), \
         mock.patch("backend.app.subprocess.run",
                    return_value=mock.Mock(returncode=1, stdout="",
                                           stderr="failed to connect to the hypervisor")):
        r = client.post("/infra/list-vms", json={"uri": "qemu+ssh://nope/system"})
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["ok"] is False and d["vms"] == []
    assert "connect" in d["output"]
