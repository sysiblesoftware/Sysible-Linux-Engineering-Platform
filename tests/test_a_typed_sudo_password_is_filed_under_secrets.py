"""The sudo password field takes a PASSWORD, and the record still holds none.

REPORTED, with a screenshot of Add hypervisor showing the field labelled
"Sudo password (optional) — the name of a saved secret", a typed value, and a
red refusal under it:

    "This says optional but requires a secret name. Plaintext password should be
     able to be used"

Both halves of that are right. "Optional" beside a hard refusal is a
contradiction, and the only way through was to abandon the dialog, go to
Secrets, add the password there, come back and type its name.

The refusal existed for a real reason -- the hypervisors table must not become a
store of SSH passwords -- but refusing was the wrong way to get it. A typed
password is now encrypted into Secrets under a name made from the host, and the
record keeps the reference. The operator types a password into a field that asks
for one; the row still holds a pointer.

WHAT THESE PIN
  * a typed password is accepted, and the ROW gets a reference, never the password
  * the password is really in Secrets, and really encrypted
  * the name is derived from the host, so it can be found again
  * it never overwrites an unrelated secret that happens to share the name
  * changing this host's password REPLACES its own secret rather than piling up
  * a secrets.NAME reference still works and creates nothing
  * clearing it still works
  * the value is never echoed back by the API

Run: pytest tests/test_a_typed_sudo_password_is_filed_under_secrets.py
"""
import pytest


def _mk(client, **kw):
    # The store is shared across the tests in this file, so each one brings its
    # own host name -- otherwise the derived secret name is already taken by
    # whatever ran first and every assertion about it depends on test order.
    body = {"name": "sysible-virt", "uri": "qemu+ssh://user@192.168.8.212/system",
            "host": "192.168.8.212", "username": "user"}
    body.update(kw)
    return client.post("/hypervisors", json=body)


def _names(client):
    return [s["name"] for s in client.get("/vault").json()["secrets"]]


def test_a_typed_password_is_accepted(client):
    r = _mk(client, sudo_secret="hunter2")
    assert r.status_code == 200, r.text


def test_the_row_holds_a_reference_not_the_password(client):
    saved = _mk(client, sudo_secret="hunter2").json()["sudo_secret"]
    assert saved.startswith("secrets."), saved
    assert "hunter2" not in saved


def test_the_name_comes_from_the_host(client):
    saved = _mk(client, name="kvm-one", sudo_secret="hunter2").json()["sudo_secret"]
    assert saved == "secrets.sudo_kvm_one", (
        "the operator has to be able to find this again under Secrets, so the "
        f"name must say which host it belongs to: {saved}")


def test_the_password_is_really_in_secrets(client):
    _mk(client, name="kvm-two", sudo_secret="hunter2")
    assert "sudo_kvm_two" in _names(client), \
        "the record points at a secret that was never created"


def test_it_is_encrypted_at_rest_like_any_other_secret(client):
    from backend import db
    _mk(client, sudo_secret="hunter2")
    blobs = db.all_secret_ciphertexts(None)
    assert blobs, "no secret was stored at all"
    for b in blobs:
        assert "hunter2" not in str(b), \
            "the sudo password is sitting in the store as plain text"


def test_the_api_never_echoes_the_password(client):
    r = _mk(client, sudo_secret="hunter2")
    assert "hunter2" not in r.text
    assert "hunter2" not in client.get("/hypervisors").text
    assert "hunter2" not in client.get("/vault").text


def test_a_reference_still_works_and_creates_nothing(client):
    before = set(_names(client))
    saved = _mk(client, sudo_secret="secrets.service_account_password").json()["sudo_secret"]
    assert saved == "secrets.service_account_password"
    assert set(_names(client)) == before, \
        "naming an existing secret should not manufacture another one"


def test_an_unrelated_secret_of_the_same_name_is_not_overwritten(client):
    client.post("/vault", json={"name": "sudo_kvm_three", "value": "SOMETHING ELSE"})
    saved = _mk(client, name="kvm-three", sudo_secret="hunter2").json()["sudo_secret"]
    assert saved != "secrets.sudo_kvm_three", \
        "it took a name that was already in use and overwrote someone's secret"
    assert saved.startswith("secrets.sudo_kvm_three_"), saved


def test_changing_this_hosts_password_replaces_its_own_secret(client):
    """Otherwise every password change leaves sudo_x_2, _3, _4 behind."""
    hid = _mk(client, name="kvm-four", sudo_secret="hunter2").json()["id"]
    first = next(h for h in client.get("/hypervisors").json()["hypervisors"]
                 if h["id"] == hid)["sudo_secret"]
    assert first == "secrets.sudo_kvm_four", first
    r = client.patch(f"/hypervisors/{hid}", json={"sudo_secret": "hunter3"})
    assert r.status_code == 200, r.text
    assert r.json()["sudo_secret"] == first, (
        "changing the password made a second secret instead of replacing this "
        f"host's own: {first} -> {r.json()['sudo_secret']}")
    assert len([n for n in _names(client) if n.startswith("sudo_kvm_four")]) == 1


def test_clearing_it_still_works(client):
    hid = _mk(client, sudo_secret="hunter2").json()["id"]
    r = client.patch(f"/hypervisors/{hid}", json={"sudo_secret": ""})
    assert r.status_code == 200, r.text
    row = next(h for h in client.get("/hypervisors").json()["hypervisors"] if h["id"] == hid)
    assert row["sudo_secret"] == ""


def test_a_host_whose_name_is_all_punctuation_still_gets_a_valid_name(client):
    """The name becomes an Ansible variable, so it cannot start with a digit or
    contain anything but letters, digits and underscore."""
    import re
    saved = _mk(client, name="9 ... !", sudo_secret="hunter2").json()["sudo_secret"]
    name = saved.split(".", 1)[1]
    assert re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", name), \
        f"{name!r} is not a usable secret name"
