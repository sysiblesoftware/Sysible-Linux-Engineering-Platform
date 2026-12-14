"""A field that invites `secrets.NAME` must not star it out.

Reported as: "there's no way to save the sudo password and if I use secrets.sudo
it **** stars it out so I can't see what I'm typing".

The masking was never protecting anything. `secrets.sudo` is the NAME of a
secret, not the secret -- the entire point of typing it instead of the password
is that it is safe to have on screen, and it is the one thing you have to be able
to read to check you typed it right. Two fields said "or secrets.NAME" in their
own label and then hid what you typed.

So SecretInput shows a reference in clear, masks a literal password, and offers a
toggle either way -- because whoever is typing a real password is also the person
who needs to know whether caps lock is on.

The rule asserted here is the general one, not a list of the fields that were
wrong when this was written: ANY input that advertises a reference must go
through SecretInput. A literal-only field (a login password, a pasted token) is
none of this test's business and stays masked.

Run: pytest apps/slep/tests/test_a_secret_reference_is_not_a_secret.py
"""
import io
import os
import re

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
SRC = os.path.join(os.path.dirname(HERE), "webgui", "frontend", "src")
VIEWS = os.path.join(SRC, "views")

ADVERTISES_REF = re.compile(r"secrets\.NAME|secrets\.[a-z_]+|vault\.[a-z_]+", re.I)


def _jsx():
    for name in sorted(os.listdir(VIEWS)):
        if name.endswith(".jsx"):
            yield name, io.open(os.path.join(VIEWS, name), encoding="utf-8").read()


def test_no_field_invites_a_reference_and_then_hides_it():
    """The bug, as a rule. A <input type="password"> whose own label or
    placeholder mentions secrets./vault. is telling the operator to type
    something it will not let them read."""
    bad = []
    for name, src in _jsx():
        # Each masked input, with the line before it -- a label often sits there.
        for m in re.finditer(r'(?:.*\n)?.*<input[^>]*type="password"[^>]*>', src):
            chunk = m.group(0)
            if ADVERTISES_REF.search(chunk):
                line = src[:m.start()].count("\n") + 1
                bad.append(f"{name}:{line}")
    assert not bad, (
        "these fields invite a secrets./vault. reference and then mask it: "
        + ", ".join(bad))


def test_secret_input_shows_a_reference_and_masks_a_password():
    """The component's whole reason for existing, read off its source: the input
    type follows what the value IS, not one fixed choice."""
    ui = io.open(os.path.join(SRC, "ui.jsx"), encoding="utf-8").read()
    assert "export function SecretInput" in ui, "SecretInput is gone"
    assert "isSecretRef(value)" in ui, "the default does not depend on the value"
    assert "type={visible ? 'text' : 'password'}" in ui, \
        "the input type is fixed rather than following the value"


def test_the_operator_can_override_either_way():
    """A literal password still has to be readable on demand -- caps lock -- and
    a reference still has to be hideable over somebody's shoulder."""
    ui = io.open(os.path.join(SRC, "ui.jsx"), encoding="utf-8").read()
    assert "const [override, setOverride] = useState(null)" in ui, \
        "there is no explicit override, so the default cannot be changed"
    assert "override === null ? isSecretRef(value) : override" in ui, \
        "an override does not win over the default"


@pytest.mark.parametrize("value,is_ref", [
    ("secrets.sudo", True), ("vault.kvm_pw", True), ("SECRETS.Sudo", True),
    ("hunter2", False), ("", False), ("my.password", False),
])
def test_what_counts_as_a_reference(value, is_ref):
    """Pinned because the regex decides whether a real password gets shown on
    screen by default, which is the one way this change could do harm."""
    ui = io.open(os.path.join(SRC, "ui.jsx"), encoding="utf-8").read()
    m = re.search(r"export const SECRET_REF = /(.+)/([a-z]*)", ui)
    assert m, "SECRET_REF is not where the test expects it"
    pat, flags = m.group(1).replace("\\\\.", r"\."), m.group(2)
    rx = re.compile(pat, re.I if "i" in flags else 0)
    assert bool(rx.match(value.strip())) is is_ref, (value, pat)
