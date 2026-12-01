"""A mistyped address must be named as a typo, not reported as a DNS failure.

REPORTED, with the address plainly visible in the message and nobody reading it:

    ssh: Could not resolve hostname 172..16.100.138: Name or service not known

Note the doubled dot. The charset check the address went through accepts dots
freely, so a slipped keystroke was legal, reached ssh, and came back as a
name-resolution error -- which reads as "DNS is broken" or "that host is gone"
about an address that was simply wrong. The operator corrected the IP, got the
identical message, and reported it as the error not clearing: "This error isn't
resolving when I correct the IP".

An empty label cannot be resolved by anything, so it is a typo with certainty and
is worth saying so about. The same goes for a string of digits and dots that is
not a valid IPv4 address: no host name ends in an all-numeric label, so it was
meant to be an address and is not one.

The check has to run BEFORE the connection, which is what the stub here proves:
a refused address must never reach ssh at all.
"""
import pytest


@pytest.fixture()
def no_ssh(monkeypatch):
    """Nothing in this file may open a connection. Also records whether the code
    TRIED to -- a validation that runs after the ssh attempt would still return
    400 and would still be the bug."""
    import backend.app as A
    calls = []

    def _stub(*a, **k):
        calls.append(a)
        return False, "", "stubbed: no connection was attempted"

    monkeypatch.setattr(A, "_run_on_hypervisor", _stub)
    return calls


# Each of these is refusable with certainty, without asking the network.
BAD = [
    "172..16.100.138",   # the reported one
    "10..0.0.1",
    ".10.0.0.1",
    "10.0.0.1.",
    "10.0.0",            # three octets
    "10.0.0.1.5",        # five
    "999.1.1.1",
    "10.0.0.256",
    # NAMES, not addresses. These are what the empty-label rule is really for:
    # the dotted-quad rule below only looks at strings of digits and dots, so
    # without this check a mistyped host NAME still went all the way to ssh.
    # Caught by reverting the empty-label check and finding only one test noticed.
    "kvm..example.com",
    ".example.com",
    "kvm1.example.com.",
]

# These must still be accepted: real names, real addresses, and IPv6 in both the
# bracketed and bare spellings. IPv6 separates with ':' and '::', never '..'.
GOOD = ["10.0.0.5", "192.168.1.20", "kvm1.example.com", "kvm-1", "[fe80::1]", "2001:db8::1"]


@pytest.mark.parametrize("host", BAD)
def test_a_malformed_address_is_refused_before_any_connection(client, no_ssh, host):
    r = client.post("/infra/hypervisor-check",
                    json={"host": host, "user": "root", "password": "x"})
    assert r.status_code == 400, (
        f"{host} was accepted (HTTP {r.status_code}) and handed to ssh, which can only "
        f"report it as a name that will not resolve: {r.text[:200]}")
    assert not no_ssh, f"{host} reached the ssh runner before it was validated"
    detail = r.json().get("detail") or ""
    assert host in detail, (
        f"the refusal does not quote the address, so it does not show the typo: {detail!r}")


def test_the_reported_address_is_called_a_typo_not_a_lookup_failure(client, no_ssh):
    r = client.post("/infra/hypervisor-check",
                    json={"host": "172..16.100.138", "user": "root", "password": "x"})
    detail = (r.json().get("detail") or "").lower()
    assert "empty part" in detail or "typo" in detail, (
        f"the message does not say what is actually wrong with it: {detail!r}")
    assert "resolve" not in detail, (
        "the refusal still talks about resolving the name, which is the vocabulary "
        f"that sent an operator to check DNS: {detail!r}")


@pytest.mark.parametrize("host", GOOD)
def test_a_usable_address_is_still_accepted(client, no_ssh, host):
    r = client.post("/infra/hypervisor-check",
                    json={"host": host, "user": "root", "password": "x"})
    assert r.status_code == 200, (
        f"{host} is a usable address and was refused: {r.text[:200]}")
    assert no_ssh, f"{host} was accepted but never handed to the ssh runner"
