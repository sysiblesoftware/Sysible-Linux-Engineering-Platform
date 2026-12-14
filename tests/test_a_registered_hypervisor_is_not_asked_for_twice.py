"""A saved hypervisor brings its own credentials into Build infrastructure.

REPORTED, with a screenshot of the wizard's Hypervisor connection panel, a saved
host selected and the lines below it reading "Using sysible-virt at
user@192.168.8.212 / Its address and SSH user come from that record":

    "I shouldn't have to enter this information if the hypervisor was already
     registered"

And they were not being asked for most of it: address, SSH user, network and
pool were all already filled from the record. The password was the one field
still demanded a second time, with "Install key with password" disabled until it
was typed.

WHAT WAS ACTUALLY WRONG. The server has done the right thing all along --
_hypervisor_ssh_target falls back to the record's own sudo_secret when it is
handed a hypervisor_id and no password. The WIZARD never sent the id. So the
fallback could not fire, and the only way to satisfy the button was by hand.

So the id goes with the request, and the form stops rendering an empty password
box beside a saved secret -- the same shape as the host card, and for the same
second reason: an empty type=password input is a thing to fill in AND a thing a
browser can fill in for you, and the typed value wins over the saved one.

Run: pytest tests/test_a_registered_hypervisor_is_not_asked_for_twice.py
"""
import os
import re

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
WIZARD = os.path.join(os.path.dirname(HERE), "webgui", "frontend", "src",
                      "views", "Infrastructure.jsx")


@pytest.fixture(scope="module")
def wizard():
    with open(WIZARD, encoding="utf-8") as fh:
        return fh.read()


# TWO components call this endpoint. The other is the "Prepare jump host" modal,
# which parses its host out of a RUN record and has no hypervisor row to draw on,
# so there is nothing for it to reuse -- these are about the wizard, which is the
# last of the two in the file.
def _wizard_install(src):
    """The install-hypervisor-key request the Build-infrastructure wizard sends."""
    i = src.rindex("infra/install-hypervisor-key")
    return src[i:i + 500]


def test_the_wizard_sends_the_record_id(wizard):
    body = _wizard_install(wizard)
    assert "hypervisor_id" in body, (
        "the install-key request carries no hypervisor_id, so the server cannot "
        "fall back to the record's own secret:\n" + body)


def test_the_button_is_not_held_hostage_by_an_empty_box(wizard):
    i = wizard.rindex("infra/install-hypervisor-key")
    before = wizard[max(0, i - 700):i]
    m = re.search(r"disabled=\{([^}]*installing[^}]*)\}", before)
    assert m, "could not find the install button's disabled rule:\n" + before
    rule = m.group(1)
    assert "!pw &&" in rule or "!pw)" not in rule, (
        "the button still requires a typed password outright, so a registered "
        f"hypervisor with a saved secret cannot use it: {rule}")
    assert "hvSecret" in rule, \
        f"the rule does not consider the record's own secret: {rule}"


def test_no_empty_password_box_beside_a_saved_secret(wizard):
    assert "hvSecret && !pwOverride" in wizard, (
        "the wizard renders the password field unconditionally; beside a saved "
        "secret that box is both busywork and an autofill target whose value "
        "beats the record")


def test_the_other_caller_is_not_an_autofill_target_either(wizard):
    """The jump-host modal has nothing to reuse, but its box is still a box a
    browser will fill from stored credentials if asked nicely enough."""
    assert 'autoComplete="off"' not in wizard, (
        "autocomplete=off is advisory and widely ignored for type=password; "
        "new-password is the value browsers honour")


def test_the_record_is_resolved_in_one_place(wizard):
    assert wizard.count("const hvRecord =") == 1 and "const hvSecret =" in wizard, \
        "the chosen record should be worked out once, not re-derived per field"


# --------------------------------------------------- and the server half of it

def _mk(client, **kw):
    body = {"name": "wizard-hv", "uri": "qemu+ssh://user@10.0.0.21/system",
            "host": "10.0.0.21", "username": "user"}
    body.update(kw)
    return client.post("/hypervisors", json=body)


def test_the_saved_secret_is_what_reaches_the_host(client, monkeypatch):
    """The fallback the wizard was not using. Through the API, with the real
    validator in the path -- a hand-made request object just earns a 401."""
    from backend import app as A
    client.post("/vault", json={"name": "wizard_pw", "value": "s3kr1t"})
    hid = _mk(client, sudo_secret="secrets.wizard_pw").json()["id"]

    seen = {}

    def fake_run(host, ssh_user, port, pw, script, env_prefix="", timeout=600):
        seen["pw"] = pw
        return True, "ok", ""
    monkeypatch.setattr(A, "_run_on_hypervisor", fake_run)

    r = client.post("/infra/hypervisor-check", json={"hypervisor_id": hid})
    assert r.status_code == 200, r.text
    assert seen.get("pw") == "s3kr1t", (
        "the record's own secret did not reach the host when no password was "
        f"typed: {seen.get('pw')!r}")


def test_a_typed_password_still_overrides_the_record(client, monkeypatch):
    from backend import app as A
    client.post("/vault", json={"name": "wizard_pw2", "value": "s3kr1t"})
    hid = _mk(client, name="wizard-hv2", sudo_secret="secrets.wizard_pw2").json()["id"]

    seen = {}

    def fake_run(host, ssh_user, port, pw, script, env_prefix="", timeout=600):
        seen["pw"] = pw
        return True, "ok", ""
    monkeypatch.setattr(A, "_run_on_hypervisor", fake_run)

    r = client.post("/infra/hypervisor-check",
                    json={"hypervisor_id": hid, "password": "typed-once"})
    assert r.status_code == 200, r.text
    assert seen.get("pw") == "typed-once", \
        "an explicit one-time password must still win over the record"
