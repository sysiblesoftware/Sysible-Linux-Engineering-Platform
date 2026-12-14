"""A saved hypervisor can remember WHICH secret holds its sudo password.

    "there's no way to save the sudo password"
    "there is no password options here"

Both reports, and the file's own header answers the first one flatly:

    NO PASSWORD IS SAVED. SLEP's managed key is the way in; a password is typed
    at the moment it is needed [...] Saving one would create a store of SSH
    passwords to operator-chosen hosts, which is a much bigger thing than saving
    some typing.

That reasoning is sound and it stays. What the operator is actually asking for is
not a password store -- SLEP already has one, called Secrets -- it is to stop
retyping the same thing into the same host every time. So the hypervisor record
remembers a POINTER: `secrets.NAME`. The secret itself never leaves the Secrets
store, the hypervisors table holds a name, and a literal typed into that field is
refused rather than quietly written down.

WHO MAY DO WHAT, which is the part worth being careful about.

_hypervisor_ssh_target restricts a stored secret given IN A REQUEST to a system
admin, because there the operator chooses the host AND the secret in one go --
point it at a machine you control and read the plaintext off the wire. A secret
SAVED ON A RECORD is a different act: an administrator chose this secret for this
host in advance, the record is org-guarded, and the operator merely runs one of
the host's own jobs. That is ordinary credential delegation, and treating it as
the oracle case would make the feature useless. So:

  * saving a sudo_secret needs the system admin role (same authority as using
    one in a request -- otherwise an operator could save what they cannot use)
  * using what is already saved needs only the right to act on that hypervisor
  * a request that carries its own password is unchanged, gate and all
"""
import pytest


def _mk(client, **kw):
    body = {"name": "hv1", "uri": "qemu+ssh://root@10.0.0.9/system",
            "host": "10.0.0.9", "username": "root"}
    body.update(kw)
    return client.post("/hypervisors", json=body)


def test_a_reference_can_be_saved_on_the_record(client):
    r = _mk(client, sudo_secret="secrets.sudo")
    assert r.status_code == 200, r.text
    assert r.json()["sudo_secret"] == "secrets.sudo", \
        "the record did not keep the reference it was given"


def test_a_literal_password_never_reaches_the_hypervisors_table(client):
    """THE WHOLE POINT, and it is about the TABLE, not about the form.

    This used to refuse a typed password with a 400. The operator's answer was
    "This says optional but requires a secret name. Plaintext password should be
    able to be used", and they were right -- so one is accepted now and filed
    under Secrets, with the reference stored here.

    What must not change is the row: if `sudo_secret` ever holds the password
    itself, the platform has grown the store of SSH passwords its own file
    header says it will not have.
    """
    r = _mk(client, sudo_secret="hunter2")
    assert r.status_code == 200, r.text
    saved = r.json()["sudo_secret"]
    assert saved != "hunter2", \
        "a literal password was written into the hypervisors table"
    assert saved.startswith("secrets."), \
        f"expected a reference to a saved secret, got {saved!r}"


def test_the_reference_survives_an_edit(client):
    hid = _mk(client).json()["id"]
    r = client.patch(f"/hypervisors/{hid}", json={"sudo_secret": "secrets.sudo"})
    assert r.status_code == 200, r.text
    assert client.get("/hypervisors").json()["hypervisors"][0]["sudo_secret"] == "secrets.sudo"


def test_it_can_be_cleared(client):
    hid = _mk(client, sudo_secret="secrets.sudo").json()["id"]
    r = client.patch(f"/hypervisors/{hid}", json={"sudo_secret": ""})
    assert r.status_code == 200, r.text
    # BY ID. Reading hypervisors[0] made this pass or fail on what an earlier
    # test in the file had left in the store.
    row = next(h for h in client.get("/hypervisors").json()["hypervisors"] if h["id"] == hid)
    assert row["sudo_secret"] == "", "the reference could not be removed"


def _password_reaching_the_host(client, monkeypatch, body):
    """Run a real request through the real validator and report the password it
    handed to SSH.

    Through the API, NOT by calling _hypervisor_ssh_target with a stub request:
    that function authenticates, and a hand-made request object just earns a 401
    that proves nothing about the feature."""
    from backend import app as A
    seen = {}

    def fake_run(host, ssh_user, port, pw, script, env_prefix="", timeout=600):
        seen["pw"] = pw
        return True, "ok", ""
    monkeypatch.setattr(A, "_run_on_hypervisor", fake_run)
    r = client.post("/infra/hypervisor-check", json=body)
    assert r.status_code == 200, r.text
    return seen.get("pw")


def test_the_saved_secret_is_used_when_the_request_carries_no_password(client, monkeypatch):
    """What the feature is FOR: the operator stops retyping."""
    from backend import db, vault
    db.upsert_secret("sudo", vault.encrypt("REAL-PW"), org_id=None)
    hid = _mk(client, sudo_secret="secrets.sudo").json()["id"]
    pw = _password_reaching_the_host(client, monkeypatch, {"hypervisor_id": hid})
    assert pw == "REAL-PW", \
        "the record's saved secret was not used, so the operator still has to type it"


def test_the_request_password_still_wins_over_the_saved_one(client, monkeypatch):
    """A typed password must override, or there is no way to use another account
    for one call."""
    from backend import db, vault
    db.upsert_secret("sudo", vault.encrypt("SAVED"), org_id=None)
    hid = _mk(client, sudo_secret="secrets.sudo").json()["id"]
    pw = _password_reaching_the_host(
        client, monkeypatch, {"hypervisor_id": hid, "password": "typed-one"})
    assert pw == "typed-one", "the saved secret overrode the password just typed"


def test_a_host_with_no_saved_secret_is_unchanged(client, monkeypatch):
    """The ordinary case must not acquire a password from nowhere."""
    hid = _mk(client).json()["id"]
    pw = _password_reaching_the_host(client, monkeypatch, {"hypervisor_id": hid})
    assert pw == "", "a hypervisor with no saved secret handed SSH something anyway"
