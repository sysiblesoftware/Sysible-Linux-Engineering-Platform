"""Regenerating a spec rebuilt every VM with no password on it.

REPORTED straight after a destroy-and-recreate: "The passwords aren't working
that were set aren't working for any of the VMs", with the generated
cloud-config attached. It said everything:

    lock_passwd: true
    ssh_pwauth: false

and no `chpasswd` line anywhere in the setup script. No password had been
applied at all.

WHY. The wizard's options are persisted so an Edit can pre-fill and regenerate
-- minus the password, deliberately, because a secret has no business sitting in
options_json. So the Edit form comes back with that box empty, and a regenerate
generated a spec with no password: lock_passwd true, password SSH off, no
chpasswd. Nothing warned, and the operator found out at the login prompt of
eight freshly built machines.

SLEP had the password the whole time. It is kept encrypted (and/or as a Vault
reference) exactly so Fix SSH and the reachability check can log in later. It
simply was not consulted on the path that rebuilds the machines.

It is now reused when the operator types no new one, which is what "regenerate
this spec" means. Typing a new one still wins, and a project that never had one
still gets none.

Run: pytest tests/test_a_rebuild_keeps_the_login_password.py
"""
import pytest
import yaml


PW = "s3cret-lab-pw"


def _spec(**over):
    body = {"provider": "libvirt", "name": "pwtest",
            "options": {"count": 1, "base_image": "http://x/img.qcow2",
                        "ssh_user": "admin", "name_prefix": "pw"}}
    body["options"].update(over.pop("options", {}))
    body.update(over)
    return body


def _cloudinit_of(client, pid):
    """The generated cloud-init for a project, read back through the API."""
    r = client.get(f"/projects/{pid}/file", params={"path": "cloudinit.cfg"})
    assert r.status_code == 200, r.text
    return r.json()["content"]


def _password_state(ci):
    """(lock_passwd, ssh_pwauth, has_chpasswd) as cloud-init will see them."""
    doc = yaml.safe_load(ci)
    user = [u for u in doc["users"] if isinstance(u, dict)][0]
    script = doc["write_files"][0]["content"]
    return user.get("lock_passwd"), doc.get("ssh_pwauth"), ("chpasswd" in script)


@pytest.fixture()
def built(client):
    r = client.post("/infra", json=_spec(options={"ssh_password": PW}))
    assert r.status_code == 200, r.text
    return r.json()


def test_a_password_given_at_build_time_is_applied(built, client):
    """Baseline: without this the regression test below proves nothing."""
    lock, pwauth, chpasswd = _password_state(_cloudinit_of(client, built["project_id"]))
    assert lock is False
    assert pwauth is True
    assert chpasswd


def test_regenerating_without_retyping_it_keeps_the_password(built, client):
    """THE REPORTED BUG. The Edit form cannot pre-fill a secret, so a regenerate
    arrives with no password and used to produce VMs with none."""
    r = client.post("/infra", json=_spec(
        project_id=built["project_id"], regenerate=True))
    assert r.status_code == 200, r.text
    lock, pwauth, chpasswd = _password_state(_cloudinit_of(client, built["project_id"]))
    assert lock is False, "the rebuilt VMs have a locked password"
    assert pwauth is True, "password SSH is off on the rebuilt VMs"
    assert chpasswd, "nothing sets the password on the rebuilt VMs"


def test_a_new_password_still_wins(built, client):
    r = client.post("/infra", json=_spec(
        project_id=built["project_id"], regenerate=True,
        options={"ssh_password": "a-different-one"}))
    assert r.status_code == 200, r.text
    ci = _cloudinit_of(client, built["project_id"])
    lock, pwauth, chpasswd = _password_state(ci)
    assert (lock, pwauth, chpasswd) == (False, True, True)


def test_a_project_that_never_had_one_still_gets_none(client):
    """The reuse must not invent a password where the operator wanted none."""
    r = client.post("/infra", json=_spec())
    assert r.status_code == 200, r.text
    pid = r.json()["project_id"]
    r = client.post("/infra", json=_spec(project_id=pid, regenerate=True))
    assert r.status_code == 200, r.text
    lock, pwauth, chpasswd = _password_state(_cloudinit_of(client, pid))
    assert lock is True
    assert pwauth is False
    assert not chpasswd


def test_the_password_is_never_written_into_the_stored_options(built, client):
    """The reason the form cannot pre-fill it, and that must stay true."""
    import backend.db as db
    meta = db.get_infra(built["project_id"]) or {}
    assert PW not in (meta.get("options_json") or "")
