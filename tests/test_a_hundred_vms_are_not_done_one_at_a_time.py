"""Every "do this to each VM" loop in SLEP was a plain `for`.

    "There is no reason that this shouldn't work and shouldn't be scaleable to
     100 VMs"

Each turn of those loops is a subprocess that waits on the network, so the cost
is wall-clock per host and it is invisible until the fleet is big:

  * _enroll_infra_agents: a Controller round-trip for a one-time bundle plus an
    SSH agent install, 180-second timeout, per VM, in series. A hundred VMs at
    fifteen seconds each is twenty-five minutes; one unreachable VM cost three
    minutes before the next was even tried.
  * _verify_infra_key_access: an SSH probe with a 30-second timeout per VM, and
    it runs four passes while the VMs boot. A hundred VMs that are still coming
    up is up to fifty minutes for ONE of those passes.
  * ansible --forks: left at ansible's own default of 5, so a hundred VMs
    configure in twenty waves -- in a file whose own comment calls 5 "a
    1970s-polite number on a fleet".

Run: pytest tests/test_a_hundred_vms_are_not_done_one_at_a_time.py
"""
import time

import pytest

import backend.app as appmod


# -------------------------------------------------- the helper they all use

def test_results_come_back_in_input_order():
    """Not completion order. These results are printed as a per-host verdict and
    zipped back against the host list, so out-of-order would attach the wrong
    line to the wrong machine -- a worse failure than being slow."""
    def slow_for_the_first(n):
        time.sleep(0.25 if n == 0 else 0.01)
        return n
    assert appmod._per_host(range(6), slow_for_the_first) == [0, 1, 2, 3, 4, 5]


def test_the_work_actually_overlaps():
    """THE WHOLE POINT, and the one thing a structural test cannot show. Ten
    quarter-second waits take a quarter of a second together and two and a half
    seconds in series."""
    t0 = time.monotonic()
    appmod._per_host(range(10), lambda _: time.sleep(0.25))
    assert time.monotonic() - t0 < 1.2, "still serial"


def test_one_bad_host_does_not_take_the_others_with_it():
    """A VM that is unreachable, or whose bundle fetch throws, must come back as
    that VM's result -- not as an exception that loses the other ninety-nine."""
    out = appmod._per_host([1, 0, 2], lambda x: 10 // x)
    assert out[0] == 10 and out[2] == 5
    assert isinstance(out[1], ZeroDivisionError), out


def test_it_is_bounded():
    """Each worker holds an SSH process and its file handles on the SLEP
    container, and the enrolment workers each ask the Controller for a bundle.
    A hundred at once trades one scaling problem for another."""
    seen, lock = [], __import__("threading").Lock()
    live = [0]

    def watch(_):
        with lock:
            live[0] += 1
            seen.append(live[0])
        time.sleep(0.05)
        with lock:
            live[0] -= 1
    appmod._per_host(range(60), watch)
    assert max(seen) <= appmod._PER_HOST_WORKERS, max(seen)


def test_a_single_host_does_not_start_a_pool():
    """The common case in a lab. No threads, and an exception still contained."""
    assert appmod._per_host([3], lambda x: x + 1) == [4]
    assert isinstance(appmod._per_host([0], lambda x: 1 // x)[0], ZeroDivisionError)


def test_nothing_to_do_is_not_an_error():
    assert appmod._per_host([], lambda x: x) == []


# ------------------------------------- the two loops that were the problem

def _src(fn):
    import inspect
    return inspect.getsource(fn)


def test_enrolment_runs_many_vms_at_once():
    src = _src(appmod._enroll_infra_agents)
    assert "_per_host(" in src, "enrolment is a serial loop again"
    assert "for h in hosts:" not in src, src[src.index("hosts ="):][:400]


def test_enrolment_still_reports_one_result_per_vm_in_order():
    """The results list is the enrol step's output: name, ip, ok, detail, in the
    order the VMs are listed. Parallelism must not scramble or drop a row."""
    src = _src(appmod._enroll_infra_agents)
    assert "zip(hosts, _per_host(hosts, _enroll_one))" in src, src


def test_the_ssh_probe_runs_many_vms_at_once():
    src = _src(appmod._verify_infra_key_access)
    assert "_per_host(pending, reachable)" in src, (
        "the reachability pass is serial again -- 30s per still-booting VM")


def test_the_straggler_key_install_runs_many_vms_at_once():
    src = _src(appmod._verify_infra_key_access)
    assert "_per_host(list(pending), _fix)" in src, src
