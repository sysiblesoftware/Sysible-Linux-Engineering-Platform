""""Test this host" has to mean Ansible can run, not just that SSH answers.

REPORTED as a run that died on its first task:

    [ERROR]: Task failed: Action failed: The following modules failed to
    execute: ansible.legacy.setup.

with the real cause four levels down in module_stdout:

    from __future__ import annotations
    SyntaxError: future feature annotations is not defined

The interpreter Ansible discovered was older than 3.7 and could not PARSE the
module, let alone run it. "Test this host" had already called that host
reachable, because all it ever did was `echo SLEP_CONN_OK` -- it proved SSH and
nothing else, which is exactly the half of the question that was not in doubt.

So the probe now also reports the interpreter Ansible WOULD DISCOVER and its
version, in the same round trip, and a host that answers SSH but cannot run a
module is counted apart and called NOT READY rather than folded into "reachable".

Two things it must get right, and both are checked here rather than assumed:

  * The SAME candidate list, in the SAME order, as ansible-core's own
    INTERPRETER_PYTHON_FALLBACK -- newest pythonX.Y first, /usr/bin/python3 and
    bare python3 last. That order is the whole story of the reported host: it sat
    on /usr/bin/python3 (3.6) only because no python3.9..3.14 existed, and moved
    to /usr/bin/python3.12 the moment python312 was installed, with nothing
    pointed at it. A check that just read /usr/bin/python3 would have reported an
    interpreter Ansible would not have chosen.

  * The list is READ FROM THE INSTALLED ansible-core, not hardcoded, because it
    is version-specific: 2.16 went down to python3.6, 2.21 stops at python3.9.
    A frozen copy would drift away from the ansible actually running the jobs.

Run: pytest tests/test_test_this_host_checks_ansible_can_actually_run.py
"""
import os
import subprocess
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from backend.keydist import (   # noqa: E402
    _FALLBACK_DEFAULT, _probe_script, interpreter_candidates, python_verdict,
    read_probe, supported_floor,
)

# ansible-core 2.21's documented default, which is also the shipped fallback.
CORE_221 = ["python3.14", "python3.13", "python3.12", "python3.11", "python3.10",
            "python3.9", "/usr/bin/python3", "python3"]
# ansible-core 2.16's, kept to prove the floor is derived and not frozen.
CORE_216 = ["python3.12", "python3.11", "python3.10", "python3.9", "python3.8",
            "python3.7", "python3.6", "/usr/bin/python3", "python3"]


def test_the_fallback_matches_ansibles_documented_order():
    assert _FALLBACK_DEFAULT == CORE_221
    # Newest first and the generic names last -- the property that matters.
    versioned = [c for c in _FALLBACK_DEFAULT if c.startswith("python3.")]
    assert versioned == sorted(versioned, key=lambda c: int(c.split(".")[1]),
                               reverse=True), "the list is not newest-first"
    assert _FALLBACK_DEFAULT[-2:] == ["/usr/bin/python3", "python3"], \
        "the generic fallbacks are not last, so a check would prefer them too early"


def test_the_candidates_come_from_the_installed_core_or_fall_back():
    cands = interpreter_candidates()
    assert cands, "no candidates at all"
    assert all(isinstance(c, str) for c in cands)
    # With no ansible-config on this machine it must still answer usefully.
    assert any(c.startswith("python3.") or c.endswith("python3") for c in cands)


def test_the_floor_is_derived_from_the_list_not_frozen():
    assert supported_floor(CORE_221) == (3, 9)
    assert supported_floor(CORE_216) == (3, 6), \
        "the floor is hardcoded instead of read from the list"
    # Absolute paths count too, and an empty/garbage list still yields something.
    assert supported_floor(["/usr/bin/python3.11", "python3"]) == (3, 11)
    assert supported_floor([]) == (3, 9)
    assert supported_floor(["python3", "/usr/bin/python3"]) == (3, 9)


def test_the_reported_host_is_called_not_ready():
    path, ver = read_probe("SLEP_CONN_OK\nSLEP_PY /usr/bin/python3 3.6")
    verdict, said = python_verdict(path, ver, (3, 9))
    assert verdict == "old"
    assert "3.6" in said and "3.9" in said, f"it names neither version: {said}"
    assert "Gathering Facts" in said, "it does not say what will actually break"


def test_the_same_host_passes_once_a_newer_python_is_installed():
    path, ver = read_probe("SLEP_CONN_OK\nSLEP_PY /usr/bin/python3.12 3.12")
    verdict, said = python_verdict(path, ver, (3, 9))
    assert verdict == "ok"
    assert "3.12" in said


def test_a_host_with_no_interpreter_is_not_ready():
    verdict, said = python_verdict(*read_probe("SLEP_CONN_OK\nSLEP_PY none none"),
                                   (3, 9))
    assert verdict == "none"
    assert "no Python" in said and "3.9" in said


def test_an_unreadable_version_is_not_quietly_called_ok():
    verdict, _ = python_verdict(*read_probe("SLEP_PY /usr/bin/python3 banana"), (3, 9))
    assert verdict == "unknown", "an unparsable version passed as ready"


def test_a_probe_that_never_ran_is_not_called_ready():
    verdict, _ = python_verdict(*read_probe(""), (3, 9))
    assert verdict == "none"


def test_a_version_exactly_at_the_floor_is_ready():
    # rocky-1 is on 3.9 with a floor of 3.9. Off-by-one here would condemn a
    # host that works.
    verdict, _ = python_verdict("/usr/bin/python3.9", (3, 9), (3, 9))
    assert verdict == "ok"


def test_an_injected_candidate_is_dropped():
    # interpreter_candidates parses ansible-config output; a value carrying shell
    # metacharacters must never reach a command built for the target.
    script = _probe_script(["python3.12", "x; rm -rf /", "$(id)", "a`id`b"])
    # Check the WHOLE script, not the text before the first ';' -- splitting on ';'
    # guarantees the slice contains no ';', so that version of this test passed
    # with the sanitiser removed.
    for bad in ("rm -rf", "$(id)", "`id`"):
        assert bad not in script, f"{bad!r} survived into the probe"
    assert "python3.12" in script, "the sanitiser dropped a legitimate candidate"


@pytest.mark.skipif(not os.path.exists("/bin/sh"), reason="needs a POSIX shell")
def test_the_probe_picks_the_first_candidate_that_exists(tmp_path):
    """Run the real generated script, not a model of it.

    Two fake interpreters on PATH; the script must take the one listed FIRST,
    which is how Ansible behaves and why the reported host changed interpreter
    without being reconfigured.
    """
    for name, ver in (("python9.9", "9.9"), ("python9.8", "9.8")):
        f = tmp_path / name
        f.write_text(f"#!/bin/sh\necho {ver}\n")
        f.chmod(0o755)
    env = dict(os.environ, PATH=f"{tmp_path}:{os.environ.get('PATH', '')}")

    r = subprocess.run(["/bin/sh", "-c", _probe_script(["python9.9", "python9.8"])],
                       capture_output=True, text=True, env=env, timeout=60)
    assert r.returncode == 0, r.stderr
    assert "SLEP_CONN_OK" in r.stdout, "the probe stopped reporting SSH reachability"
    path, ver = read_probe(r.stdout)
    assert ver == (9, 9), f"took the wrong candidate: {path} {ver}"

    # Reverse the order and it must follow the order, not the version number.
    r2 = subprocess.run(["/bin/sh", "-c", _probe_script(["python9.8", "python9.9"])],
                        capture_output=True, text=True, env=env, timeout=60)
    assert read_probe(r2.stdout)[1] == (9, 8), "the list order is not respected"


@pytest.mark.skipif(not os.path.exists("/bin/sh"), reason="needs a POSIX shell")
def test_the_probe_skips_a_candidate_that_cannot_report_a_version(tmp_path):
    # A name that exists but is not a working interpreter must not win -- that is
    # the shape of a broken python3 symlink.
    broken = tmp_path / "python9.9"
    broken.write_text("#!/bin/sh\nexit 1\n")
    broken.chmod(0o755)
    good = tmp_path / "python9.8"
    good.write_text("#!/bin/sh\necho 9.8\n")
    good.chmod(0o755)
    env = dict(os.environ, PATH=f"{tmp_path}:{os.environ.get('PATH', '')}")
    r = subprocess.run(["/bin/sh", "-c", _probe_script(["python9.9", "python9.8"])],
                       capture_output=True, text=True, env=env, timeout=60)
    assert read_probe(r.stdout)[1] == (9, 8), \
        "a candidate that cannot report a version was accepted"


@pytest.mark.skipif(not os.path.exists("/bin/sh"), reason="needs a POSIX shell")
def test_the_probe_skips_a_candidate_that_fails_while_printing(tmp_path):
    """Prints a version AND exits non-zero -- the one case `|| continue` alone catches.

    The later `[ -n "$v" ]` guard covers a candidate that prints nothing, so the
    two guards look redundant and a mutation removing either survives the test
    above. They part company here: without `|| continue` this interpreter's
    output is believed even though it failed, and a host is called ready on the
    word of a broken python.
    """
    liar = tmp_path / "python9.9"
    liar.write_text("#!/bin/sh\necho 9.9\nexit 1\n")
    liar.chmod(0o755)
    good = tmp_path / "python9.8"
    good.write_text("#!/bin/sh\necho 9.8\n")
    good.chmod(0o755)
    env = dict(os.environ, PATH=f"{tmp_path}:{os.environ.get('PATH', '')}")
    r = subprocess.run(["/bin/sh", "-c", _probe_script(["python9.9", "python9.8"])],
                       capture_output=True, text=True, env=env, timeout=60)
    assert read_probe(r.stdout)[1] == (9, 8), \
        "a candidate that printed a version but exited non-zero was believed"


@pytest.mark.skipif(not os.path.exists("/bin/sh"), reason="needs a POSIX shell")
def test_the_probe_says_none_when_nothing_matches():
    r = subprocess.run(["/bin/sh", "-c", _probe_script(["python9.99-absent"])],
                       capture_output=True, text=True, timeout=60)
    assert "SLEP_CONN_OK" in r.stdout
    # The explicit line, not just the absence of a match: read_probe returns
    # (None, None) for "reported none" AND for "reported nothing", so asserting
    # only on it passed even with the report removed.
    assert "SLEP_PY none none" in r.stdout, \
        f"the probe did not say it found nothing: {r.stdout!r}"
    assert read_probe(r.stdout) == (None, None)


def test_a_reachable_but_unready_host_is_counted_apart():
    """The summary must not call a host that fails every task a success.

    Source-level because the loop needs live SSH, but what it pins is the thing
    that was wrong before: one bucket, and "reachable" standing in for "ready".
    """
    src = open(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                            "backend", "keydist.py"), encoding="utf-8").read()
    body = src[src.index("def _run_test("):]
    assert "notready.append(" in body, \
        "nothing is ever put in the unready bucket -- grepping for the NAME alone " \
        "passed with the append deleted, because the declaration still matched"
    assert "NOT READY" in body, "the summary does not flag unready hosts"
    assert 'emit(f"   ✓ {h[\'name\']} ({target}) — reachable; {said}")' in body, \
        "a ready host no longer reports which interpreter it will use"
