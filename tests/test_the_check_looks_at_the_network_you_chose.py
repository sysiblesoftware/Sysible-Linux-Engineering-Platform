"""Test this host must check the network the hypervisor is SET to, not "default".

REPORTED, with a screenshot of the host card reading
`network homelab · pool default`:

    "Why is this trying to find a default network. I have designated the network"

    ✗ Not ready yet: Default network
    ✗ Default network   no default network -- VMs will have nothing to attach to

The readiness check ran `virsh net-info default`, hard-coded, and
infra_hypervisor_check handed the script no network or pool at all -- unlike
infra/test-hypervisor beside it, which has always posted {uri, network, pool}.

So an operator who had designated `homelab` was told their host was NOT READY
because a network they had deliberately not used was missing. The verdict was
about a different network from the one the VMs would attach to, and the machine
was fine.

The pool was asked the same way and only looked right because this host's pool
happens to be called `default`.
"""
import re

import pytest


def _mk(client, **kw):
    body = {"name": "hv1", "uri": "qemu+ssh://root@10.0.0.9/system",
            "host": "10.0.0.9", "username": "root"}
    body.update(kw)
    return client.post("/hypervisors", json=body)


def test_the_script_does_not_hard_code_the_network_name():
    from backend import hypervisor
    body = hypervisor.CHECK_SH
    hard = re.findall(r"net-info\s+default\b", body)
    assert not hard, (
        f"CHECK_SH still runs `virsh net-info default` ({len(hard)}x) -- a host "
        f"whose network is called anything else is reported as not ready")
    # The name reaches virsh through a local, so follow the data rather than
    # pinning one spelling: the caller's variable must feed the local, and the
    # local must be what net-info is asked about.
    assert re.search(r'_NET="\$\{SYSIBLE_NET:-default\}"', body), \
        "the check does not take the network from what the caller passed"
    assert re.search(r'net-info\s+"\$_NET"', body), \
        "net-info is not asked about the network the caller passed"


def test_the_script_does_not_hard_code_the_pool_name():
    from backend import hypervisor
    assert not re.findall(r"pool-info\s+default\b", hypervisor.CHECK_SH), \
        "CHECK_SH still runs `virsh pool-info default`"
    assert re.search(r'_POOL="\$\{SYSIBLE_POOL:-default\}"', hypervisor.CHECK_SH), \
        "the check does not take the pool from what the caller passed"
    assert re.search(r'pool-info\s+"\$_POOL"', hypervisor.CHECK_SH), \
        "pool-info is not asked about the pool the caller passed"


def test_it_still_works_for_a_host_that_really_does_use_default():
    """The fallback matters: a record saved before the network field existed, or
    one left empty, must keep checking `default` rather than checking nothing."""
    from backend import hypervisor
    assert ":-default}" in hypervisor.CHECK_SH, \
        "there is no fallback, so a record with no network checks an empty name"


def test_the_labels_do_not_say_default_when_it_is_not(client, monkeypatch):
    """The step label read "Default network" whatever network was checked."""
    from backend import hypervisor
    assert hypervisor.STEP_LABELS["network"] != "Default network", \
        'the step is still labelled "Default network" regardless of the name'
    assert hypervisor.STEP_LABELS["pool"] != "Default storage pool", \
        'the step is still labelled "Default storage pool" regardless of the name'


def test_the_endpoint_hands_the_hosts_own_network_to_the_check(client, monkeypatch):
    """The whole bug in one assertion: the check must be told which network."""
    from backend import app as A
    seen = {}

    def fake_run(host, ssh_user, port, pw, script, env_prefix="", timeout=600):
        seen["env"] = env_prefix
        return True, '{"ok": true, "steps": []}', ""
    monkeypatch.setattr(A, "_run_on_hypervisor", fake_run)
    hid = _mk(client, network="homelab", pool="tank").json()["id"]
    r = client.post("/infra/hypervisor-check", json={"hypervisor_id": hid})
    assert r.status_code == 200, r.text
    env = seen.get("env", "")
    assert "homelab" in env, (
        f"the check was run with no mention of the host's network: {env!r}")
    assert "tank" in env, (
        f"the check was run with no mention of the host's pool: {env!r}")


def test_a_network_name_cannot_smuggle_shell_into_the_script(client, monkeypatch):
    """env_prefix is PREPENDED to the script as shell assignments, so a name
    carrying a quote would end the assignment and run whatever follows -- on a
    remote host, as root, over SSH."""
    from backend import app as A
    seen = {}

    def fake_run(host, ssh_user, port, pw, script, env_prefix="", timeout=600):
        seen["env"] = env_prefix
        return True, '{"ok": true, "steps": []}', ""
    monkeypatch.setattr(A, "_run_on_hypervisor", fake_run)
    hid = _mk(client).json()["id"]
    from backend import db
    db.update_hypervisor(hid, network="a'; touch /tmp/pwned; '")
    r = client.post("/infra/hypervisor-check", json={"hypervisor_id": hid})
    assert r.status_code in (200, 400), r.text
    if r.status_code != 200:
        return                      # refused outright is also a safe answer
    env = seen.get("env", "")
    line = next(l for l in env.splitlines() if l.startswith("SYSIBLE_NET="))
    value = line[len("SYSIBLE_NET="):]
    # ONE SINGLE-QUOTED WORD. Asserting the dangerous TEXT is absent would be
    # wrong -- it is still in there, as data, which is the point. What must hold
    # is that it cannot escape the quotes: every interior quote appears only as
    # the '\'' sequence, so the shell sees one word and runs none of it.
    assert value.startswith("'") and value.endswith("'"), \
        f"the network name is not a quoted word: {value!r}"
    assert "'" not in value[1:-1].replace("'\\''", ""), \
        f"an unescaped quote in the network name ends the assignment early: {value!r}"
