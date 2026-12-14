"""The admin gate on a host password must not depend on how the secret is spelled.

_hypervisor_ssh_target guards the five hypervisor-over-SSH endpoints, and its own
comment states the reason plainly:

    Defense in depth: a Vault plaintext resolved here is offered as the SSH
    password to an operator-CHOSEN external host -- a cross-org decryption oracle
    in the wrong hands. Restrict Vault refs to a system admin and audit-log the
    secret name.

It decided both things -- the 403 and the audit record -- from _secret_ref_name(),
while the plaintext was produced by a DIFFERENT function, _resolve_secret_ref().
The two did not accept the same spellings:

    _resolve_secret_ref   vault.N   {{ vault.N }}   $vault.N
                          secrets.N {{ secrets.N }} $secrets.N   and a BARE name
    _secret_ref_name      vault.N   {{ vault.N }}   $vault.N

So `secrets.sudo` -- the spelling the field's own placeholder tells the operator
to type, and the one the console has shown since Variable Vault was renamed to
Secrets -- returned '' from the gate and the real plaintext from the resolver.
Any operator could therefore decrypt a stored secret onto a host of their
choosing, with no 403 and no audit line, by using the documented spelling. A bare
secret name did the same.

Verified against a real store before the fix, not reasoned about:

    'vault.sudo'     decrypts=True  admin-gate-applies=True
    'secrets.sudo'   decrypts=True  admin-gate-applies=False   <-- BYPASS
    '{{ secrets.sudo }}' decrypts=True  admin-gate-applies=False   <-- BYPASS
    'sudo'           decrypts=True  admin-gate-applies=False   <-- BYPASS

The fix is structural, not another regex: the gate now keys off whether a stored
secret was ACTUALLY resolved, reported by the resolver itself. One function
decides both, so the two can never disagree about what counts as a secret again.
"""
import os
import sys

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))


@pytest.fixture
def appmod(client):
    from backend import app as appmod
    return appmod


def _store(appmod, name, plaintext):
    from backend import db, vault
    db.upsert_secret(name, vault.encrypt(plaintext), org_id=None)


SPELLINGS = ["vault.sudo", "{{ vault.sudo }}", "$vault.sudo",
             "secrets.sudo", "{{ secrets.sudo }}", "$secrets.sudo",
             "sudo"]


@pytest.mark.parametrize("spelling", SPELLINGS)
def test_every_spelling_that_decrypts_is_also_gated(client, appmod, spelling):
    """THE BYPASS. If a spelling yields the plaintext, it must also be the kind
    of value the gate recognises -- otherwise the restriction is decoration."""
    _store(appmod, "sudo", "REAL-SUDO-PASSWORD")
    plaintext, used = appmod._resolve_secret_ref_named(spelling, org_ids=None)
    assert plaintext == "REAL-SUDO-PASSWORD", f"{spelling!r} no longer resolves"
    assert used == "sudo", (
        f"{spelling!r} decrypts a stored secret but the resolver does not report "
        f"it as one, so the admin gate and the audit log never fire")


def test_a_literal_password_is_not_treated_as_a_secret(client, appmod):
    """The other half. Gating a literal would 403 every ordinary operator typing
    an ordinary password, which is the opposite failure."""
    _store(appmod, "sudo", "REAL-SUDO-PASSWORD")
    plaintext, used = appmod._resolve_secret_ref_named("hunter2", org_ids=None)
    assert plaintext == "hunter2", "a literal password stopped being passed through"
    assert used == "", "a literal password is being reported as a stored secret"


def test_a_typo_in_a_reference_is_not_sent_as_a_password(client, appmod):
    """`secrets.typpo` must not reach the host as the eleven characters the
    operator typed. Pre-existing behaviour, pinned because the refactor touches
    exactly this branch."""
    plaintext, used = appmod._resolve_secret_ref_named("secrets.typpo", org_ids=None)
    assert plaintext == "", "a mistyped secret name is sent to the host as a literal"
    assert used == "", "a name that matched nothing is reported as a resolved secret"


def test_the_old_resolver_still_answers_the_same(client, appmod):
    """_resolve_secret_ref has a dozen callers; it must keep returning exactly
    the plaintext it did, so this is a refactor and not a behaviour change."""
    _store(appmod, "sudo", "REAL-SUDO-PASSWORD")
    for s in SPELLINGS:
        assert appmod._resolve_secret_ref(s, org_ids=None) == "REAL-SUDO-PASSWORD", s
    assert appmod._resolve_secret_ref("hunter2", org_ids=None) == "hunter2"
    assert appmod._resolve_secret_ref("", org_ids=None) == ""


@pytest.mark.parametrize("spelling", ["secrets.sudo", "{{ secrets.sudo }}", "$secrets.sudo"])
def test_a_secrets_reference_is_remembered_as_a_reference(client, appmod, spelling):
    """The quieter half of the same mismatch. Two call sites persist
    _secret_ref_name() so a later reachability check can re-resolve the password.
    With 'secrets.' unrecognised they stored '', and the reference the operator
    gave was simply forgotten."""
    assert appmod._secret_ref_name(spelling) == "sudo", (
        f"{spelling!r} is not recognised as a reference, so it is not remembered "
        f"as one -- a later 'Fix SSH' has nothing to re-resolve")


def test_the_gate_and_the_resolver_cannot_drift_again():
    """WHY THIS BUG EXISTED. Two functions, each with its own regex, deciding two
    halves of one question. The gate must not carry a second, independent idea of
    what a secret reference looks like."""
    import inspect
    import io as _io
    import tokenize
    from backend import app as appmod
    src = inspect.getsource(appmod._hypervisor_ssh_target)
    # WHOLE TOKENS, not substrings, and code rather than prose. Two traps this
    # codebase has hit repeatedly, both of which this guard walked into while
    # being written: an earlier version tripped on the comment that explains the
    # bug, and the version after that tripped because `_resolve_secret_ref_named`
    # CONTAINS `_secret_ref_name` as a substring. Tokenizing settles both.
    names = {t.string for t in tokenize.generate_tokens(_io.StringIO(src).readline)
             if t.type == tokenize.NAME}
    assert "_resolve_secret_ref_named" in names, \
        "the gate no longer asks the resolver what it actually resolved"
    assert "_secret_ref_name" not in names, (
        "the gate is back to deciding from the spelling rather than from whether "
        "a secret was really used")
