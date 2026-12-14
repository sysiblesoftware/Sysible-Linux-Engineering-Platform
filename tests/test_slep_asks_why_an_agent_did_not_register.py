"""When an agent does not register, ask the host — don't ask the operator.

REPORTED, after four VMs were built and configured:

    ✗ ubuntu-1 192.168.122.58 — agent installed, but Sysible Controller still
      does not list it after 120s - check `systemctl status sysible-agent` and
      its journal on the host
    ... the same for rocky-1, arch-1 and suse-1
    Enrolled 0/4 into Sysible Controller.

with the operator's own guess attached: "The web portal isn't turning on maybe or
the agent bundle isn't". That guess is the point. The message was true and it was
the end of SLEP's help -- four hosts, one sentence each, and a manual SSH session
per host to find out which of three faults it was.

SLEP installed the bundle over SSH seconds earlier and still holds the key and the
jump host, so it can take its own advice. It asks the host three things, which
separate the three faults:

    unit=       the service is not running at all
    controller= it is running, aimed somewhere it cannot reach -- or at the
                bundle's 127.0.0.1 default, which on a VM is the VM
    reach=      the address is right and nothing answers on it

Run: pytest tests/test_slep_asks_why_an_agent_did_not_register.py
"""
import os
import shutil
import subprocess
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from backend import keydist  # noqa: E402

PROBE = keydist.AGENT_DIAGNOSE_REMOTE


def _fake_host(tmp_path, *, unit="active", enabled="enabled", url="https://10.0.0.5:9000",
               curl_out="200", journal="Dec 02 12:00:00 vm sysible-agent[1]: started"):
    """A directory of fakes that make the probe run as if on a real VM."""
    b = tmp_path / "bin"
    b.mkdir(exist_ok=True)
    (b / "systemctl").write_text(
        f'#!/bin/sh\ncase "$1" in is-active) echo "{unit}";; is-enabled) echo "{enabled}";; esac\n')
    env = tmp_path / "agent.env"
    env.write_text(f"SYSIBLE_CONTROLLER={url}\n" if url else "")
    # sudo -n: sed reads our env file wherever the probe looks, journalctl is faked.
    (b / "sudo").write_text(
        '#!/bin/sh\n[ "$1" = "-n" ] && shift\n'
        f'case "$1" in sed) shift; exec sed "$@" {env} ;; journalctl) exec journalctl "$@" ;; esac\n'
        'exec "$@"\n')
    (b / "journalctl").write_text(f'#!/bin/sh\nprintf "%s\\n" "{journal}"\n')
    (b / "curl").write_text(f'#!/bin/sh\nprintf "%s" "{curl_out}"\n')
    for f in ("systemctl", "sudo", "journalctl", "curl"):
        (b / f).chmod(0o755)
    return b


def _run_probe(tmp_path, **kw):
    b = _fake_host(tmp_path, **kw)
    r = subprocess.run(["sh", "-c", PROBE], capture_output=True, text=True, timeout=60,
                       env={"PATH": f"{b}:/usr/bin:/bin"})
    assert r.returncode == 0, r.stderr
    return keydist.read_diagnosis(r.stdout)


# ---- the probe is a shell script, so run it ---------------------------------
def test_the_probe_is_valid_shell():
    """Quoting a $( ) with a "$VAR" inside it inside a "…" is exactly the kind of
    string that parses in a comment and not in a shell."""
    r = subprocess.run(["sh", "-n"], input=PROBE, capture_output=True, text=True)
    assert r.returncode == 0, r.stderr


@pytest.mark.skipif(shutil.which("sh") is None, reason="no sh")
def test_a_healthy_host_reports_as_healthy(tmp_path):
    d = _run_probe(tmp_path)
    assert d["unit"] == "active", d
    assert d["controller"] == "https://10.0.0.5:9000", d
    assert d["reach"].startswith("200"), d
    assert d["journal"], d


def test_a_healthy_host_gets_no_verdict(tmp_path):
    """Running, aimed somewhere real, answering: SLEP has nothing to add and must
    not invent a fault to fill the line."""
    assert keydist.diagnosis_sentence(_run_probe(tmp_path)) == ""


# ---- the three faults -------------------------------------------------------
def test_a_service_that_is_not_running_is_named(tmp_path):
    d = _run_probe(tmp_path, unit="failed")
    said = keydist.diagnosis_sentence(d)
    assert "failed" in said and "not running" in said, said


def test_an_agent_with_no_controller_address_is_named(tmp_path):
    d = _run_probe(tmp_path, url="")
    said = keydist.diagnosis_sentence(d)
    assert "sysible_agent.env" in said, said


@pytest.mark.parametrize("url", ["https://127.0.0.1:9000", "http://localhost:9000"])
def test_an_agent_pointed_at_itself_is_named(tmp_path, url):
    """The bundle's own default. On a VM it means the Controller's configured
    address never reached the bundle, and the agent is calling itself."""
    d = _run_probe(tmp_path, url=url)
    said = keydist.diagnosis_sentence(d)
    assert "the VM itself" in said, said


def test_an_address_nothing_answers_on_is_named(tmp_path):
    d = _run_probe(tmp_path, curl_out="curl: (7) Failed to connect to 10.0.0.5 port 9000")
    said = keydist.diagnosis_sentence(d)
    assert "cannot reach" in said and "10.0.0.5" in said, said


def test_a_silent_port_is_named(tmp_path):
    """curl prints 000 and nothing else when the connection never completes."""
    d = _run_probe(tmp_path, curl_out="000")
    said = keydist.diagnosis_sentence(d)
    assert "nothing answered" in said, said


# ---- reading it -------------------------------------------------------------
def test_output_without_the_markers_is_no_answer():
    """An SSH failure, or a shell that died before it started. Saying nothing is
    right; reporting fields never read is not."""
    assert keydist.read_diagnosis("Permission denied (publickey).") == {}
    assert keydist.read_diagnosis("") == {}
    assert keydist.diagnosis_sentence({}) == ""


def test_the_journal_is_kept_and_bounded(tmp_path):
    b = _fake_host(tmp_path)
    (b / "journalctl").write_text(
        '#!/bin/sh\ni=1; while [ $i -le 40 ]; do echo "line $i"; i=$((i+1)); done\n')
    (b / "journalctl").chmod(0o755)
    r = subprocess.run(["sh", "-c", PROBE], capture_output=True, text=True,
                       env={"PATH": f"{b}:/usr/bin:/bin"}, timeout=60)
    d = keydist.read_diagnosis(r.stdout)
    assert 0 < len(d["journal"]) <= 12, len(d.get("journal") or [])


def test_the_probe_needs_a_key_like_every_other_remote():
    assert keydist.agent_diagnose_cmd("", "root@10.0.0.9", "") is None
    cmd = keydist.agent_diagnose_cmd("", "root@10.0.0.9", "/data/ssh/slep_ed25519")
    assert cmd[0] == "ssh" and "root@10.0.0.9" in cmd


def test_sudo_is_never_allowed_to_prompt():
    """A prompt here hangs the run, once per failed host."""
    assert "sudo -n" in PROBE
    assert "sudo " not in PROBE.replace("sudo -n", "")


# ---- and it reaches the line the operator reads -----------------------------
def _unenrolled(monkeypatch, diag=None, boom=False):
    import backend.app as appmod
    monkeypatch.setattr(appmod, "_ENROLL_CONFIRM_SECONDS", 0)
    monkeypatch.setattr(appmod, "_controller_call", lambda ctrl, fn: {"hosts": []})
    if boom:
        # The REAL probe against an ssh that explodes, not a stub that raises in
        # its place: the guard being tested is inside _ask_why_not_enrolled, so a
        # raising stub tests the stub and nothing else. (It did.)
        def _b(*a, **k):
            raise OSError("ssh exploded")
        monkeypatch.setattr(appmod.subprocess, "run", _b)
    elif diag is not None:
        monkeypatch.setattr(appmod, "_ask_why_not_enrolled", lambda b, k, r: diag)
    results = [{"name": "ubuntu-1", "ip": "192.168.122.58", "ok": True, "user": "sysible"}]
    appmod._confirm_enrolled({"name": "Sysible Controller"}, results,
                             bastion="", keyfile="/data/ssh/slep_ed25519")
    return results[0]


def test_the_verdict_replaces_go_and_look_yourself(monkeypatch):
    r = _unenrolled(monkeypatch, {"unit": "failed", "controller": "https://10.0.0.5:9000"})
    assert "not running" in r["detail"], r["detail"]
    assert "check `systemctl" not in r["detail"], \
        "it still tells the operator to do what it just did"


def test_the_evidence_is_kept_for_the_log(monkeypatch):
    """The verdict goes on the host's line; the lines it was read from go under
    it, because a verdict with no evidence is the thing nobody can check."""
    diag = {"unit": "active", "controller": "https://10.0.0.5:9000", "reach": "000",
            "journal": ["connection refused"]}
    r = _unenrolled(monkeypatch, diag)
    assert r["diag"]["journal"] == ["connection refused"]


def test_an_inconclusive_probe_leaves_the_old_advice(monkeypatch):
    """Saying nothing useful is not a licence to say nothing at all."""
    r = _unenrolled(monkeypatch, {})
    assert "systemctl status sysible-agent" in r["detail"], r["detail"]


def test_a_probe_that_explodes_does_not_fail_the_enrolment(monkeypatch):
    r = _unenrolled(monkeypatch, boom=True)
    assert r["ok"] is False
    assert "still does not list it" in r["detail"], r["detail"]


def test_an_enrolled_host_is_never_probed(monkeypatch):
    """One SSH round trip per FAILED host, never per host."""
    import backend.app as appmod
    calls = []
    monkeypatch.setattr(appmod, "_ENROLL_CONFIRM_SECONDS", 0)
    # source="agent" is load-bearing: _confirm_enrolled counts AGENT records only,
    # so a host listed any other way is not an enrolment and the probe should still
    # run. Without it this test watched the host fail to enrol and called that
    # "never probed".
    monkeypatch.setattr(appmod, "_controller_call",
                        lambda ctrl, fn: {"hosts": [{"name": "ubuntu-1", "source": "agent"}]})
    monkeypatch.setattr(appmod, "_ask_why_not_enrolled",
                        lambda b, k, r: calls.append(r) or {})
    results = [{"name": "ubuntu-1", "ip": "192.168.122.58", "ok": True, "user": "sysible"}]
    appmod._confirm_enrolled({"name": "C"}, results, bastion="", keyfile="/k")
    assert results[0]["ok"] is True
    assert calls == [], "a host that enrolled was probed anyway"
