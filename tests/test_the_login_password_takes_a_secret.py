"""The VM login password field takes `secrets.NAME`, and shows it.

REPORTED, pointing at Build infrastructure's "Login password (optional —
enables password SSH)":

    "This field doesn't accept secrets"

The SERVER has accepted them all along: it resolves the reference and hashes the
result into the VM's cloud-init. The FIELD gave no sign of it. Its spec says
type: "password", which the panel rendered as a plain masked input, so typing a
NAME produced the same row of dots as typing a password, with nothing on screen
saying the spelling was allowed. The identical complaint had already been made
once, about the sudo field: "if I use secrets.sudo it **** stars it out so I
can't see what I'm typing".

A reference is a NAME, not a secret. It is safe on screen and it is the one
thing you must be able to read to check you typed it right. SecretInput shows a
reference in clear, masks a literal, and offers a toggle either way -- so this
renders through it, and the help says the spelling works.

AND A SILENT ONE, found on the way. `secrets.typo` resolves to '' on purpose --
so a mistake is never baked into cloud-init as the literal text `secrets.typo` --
and generation then built the spec with no password at all. Password SSH
silently off, nothing said, and the operator finds out at a login prompt. The
project-settings path has refused that for a while; generation had not.

Run: pytest tests/test_the_login_password_takes_a_secret.py
"""
import os

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
APP = os.path.dirname(HERE)
PANEL = os.path.join(APP, "webgui", "frontend", "src", "views", "Infrastructure.jsx")


@pytest.fixture(scope="module")
def panel():
    with open(PANEL, encoding="utf-8") as fh:
        return fh.read()


def test_the_field_is_not_a_bare_masked_box(panel):
    i = panel.index("o.type === 'select'")
    block = panel[i:i + 2600]
    assert "SecretInput" in block, (
        "a password-typed spec field still renders as a plain masked input, so a "
        "secrets.NAME typed into it is invisible:\n" + block[:600])
    assert "type={o.type === 'number' ? 'number' : o.type === 'password' ? 'password' : 'text'}" \
        not in panel, "the old masked-input branch is still there"


def test_the_help_says_the_spelling_is_allowed():
    from backend import infra
    assert "secrets.NAME" in infra._SSH_PASSWORD["help"], (
        "nothing tells the operator a reference works here: "
        + infra._SSH_PASSWORD["help"])


def _generate(client, name, password):
    return client.post("/infra", json={
        "name": name, "provider": "libvirt",
        "options": {"ssh_user": "ubuntu", "ssh_password": password,
                    "count": 1, "name_prefix": "web", "environment": "dev"}})


def _cloudinit(client, pid):
    r = client.get(f"/projects/{pid}/file?path=cloudinit.cfg")
    assert r.status_code == 200, r.text
    return r.json()["content"]


def test_a_reference_reaches_cloud_init_as_the_real_password(client):
    """End to end: the secret's VALUE is what gets hashed, not its name."""
    client.post("/vault", json={"name": "vm_login_pw", "value": "RealPassw0rd"})
    r = _generate(client, "pw-ref-proj", "secrets.vm_login_pw")
    assert r.status_code == 200, r.text
    ci = _cloudinit(client, r.json()["project_id"])
    assert "secrets.vm_login_pw" not in ci, \
        "the reference itself was baked into cloud-init"
    assert "RealPassw0rd" not in ci, \
        "the password went into cloud-init in the clear -- it must be hashed"
    assert "$6$" in ci, f"no SHA-512 hash in the cloud-init:\n{ci[:400]}"


def test_a_reference_to_nothing_is_refused_not_ignored(client):
    r = _generate(client, "pw-typo-proj", "secrets.no_such_secret")
    assert r.status_code == 400, (
        "a reference naming no secret was accepted; the VM would be built with "
        f"password SSH silently off. Got {r.status_code}: {r.text[:300]}")
    assert "no_such_secret" in r.text, \
        f"the refusal does not name what was missing: {r.text[:300]}"


def test_a_literal_password_still_works(client):
    r = _generate(client, "pw-literal-proj", "PlainPassw0rd")
    assert r.status_code == 200, r.text
    ci = _cloudinit(client, r.json()["project_id"])
    assert "PlainPassw0rd" not in ci, "a literal went into cloud-init unhashed"
    assert "$6$" in ci


def test_no_password_at_all_is_still_fine(client):
    assert _generate(client, "pw-none-proj", "").status_code == 200
