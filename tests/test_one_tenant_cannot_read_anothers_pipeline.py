""""GET /pipelines/runs/{group_id}" had no org check at all.

GET /runs/{run_id} goes through _guard_run, which loads the run's project and
enforces its org. GET /pipelines/runs/{group_id} returns THE SAME ROWS and did
neither: any signed-in identity, in any organization, could read another
tenant's whole pipeline -- the project, the playbooks, the hosts each step
targeted, every step's status, and extra_vars masked only by ROLE.

That last part is the sharp edge. _mask_extra_vars hides values from a VIEWER
and shows them in full to an operator, and the role it consults is the caller's
GLOBAL role, not their standing in the project's org. So an operator in their
own org read another tenant's variables in clear -- and extra_vars is exactly
where someone types a value they should have put in the vault.

group_id is secrets.token_hex(8), so this was never enumerable. But an
unguessable identifier is not authorization: the id is returned on every run
row, sits in the console URL, and lands in logs and audit entries.

This is the same defect as test_one_tenant_cannot_reach_anothers_inventory.py,
one surface over, which is why the structural test below walks the route table
for EVERY /pipelines/ and /runs/ route rather than naming the two that exist.
"""
import itertools
import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

APP = Path(__file__).resolve().parents[1] / "backend" / "app.py"
_SEQ = itertools.count(1)


def _login(username, password):
    from backend.app import app
    c = TestClient(app)
    tok = c.post("/login", json={"username": username, "password": password}).json()["token"]
    c.headers.update({"Authorization": f"Bearer {tok}"})
    return c


def test_every_run_and_pipeline_route_is_org_scoped():
    """Structural, and deliberately so: it covers the next such route the day it
    is added, which is how this one got in while its neighbour was guarded."""
    src = APP.read_text()
    blocks = re.split(r"\n(?=@app\.(?:get|post|put|patch|delete)\()", src)
    missing = []
    for b in blocks:
        m = re.match(r'@app\.(get|post|put|patch|delete)\("([^"]+)"', b)
        if not m:
            continue
        path = m.group(2)
        if "{" not in path:
            continue
        if not (path.startswith("/runs/") or path.startswith("/pipelines/")):
            continue
        if not re.search(r"_guard_run\(|_guard_object_org\(|_require_org\(|_guard_project\(", b):
            missing.append(f"{m.group(1).upper()} {path}")
    assert missing == [], missing


@pytest.fixture()
def other_tenant(client):
    """A pipeline in another org, plus an operator with no access to that org.

    Named uniquely: the `client` fixture is session-scoped, so a second test
    reusing a name gets a duplicate error instead of the 403 it was checking.
    """
    n = next(_SEQ)
    who, pw = f"pipe-outsider{n}", f"pipe-outsider-pw-{n}0"
    acme = client.post("/organizations", json={"name": f"Pipe Tenancy {n}"}).json()
    proj = client.post("/projects", json={"name": f"pipe-proj-{n}",
                                          "org_id": acme["id"]}).json()
    inv = client.post("/inventories", json={"name": f"pipe-inv-{n}",
                                            "project_id": proj["id"],
                                            "org_id": acme["id"]}).json()
    client.post(f"/inventories/{inv['id']}/hosts",
                json={"name": f"pipe-db-{n}", "address": "10.8.8.8"})
    # A real launched pipeline, so the group id is one the product minted.
    import backend.db as db
    root = db.project_dir(proj["id"])
    (root / "site.yml").write_text("- hosts: all\n  tasks: []\n")
    r = client.post("/pipelines/run", json={
        "project_id": proj["id"],
        "stop_on_failure": True,
        "steps": [{"kind": "ansible", "target": "site.yml",
                   "inventory_id": inv["id"],
                   "extra_vars": {"db_password": "hunter2-in-the-wrong-box"}}],
    })
    assert r.status_code == 200, r.text
    gid = r.json()["group_id"]
    client.post("/users", json={"username": who, "password": pw, "role": "operator"})
    return {"org": acme, "gid": gid, "who": who, "pw": pw,
            "outsider": _login(who, pw)}


class TestAnOutsiderIsRefused:
    def test_the_pipeline_cannot_be_read_from_another_org(self, other_tenant):
        r = other_tenant["outsider"].get("/pipelines/runs/%s" % other_tenant["gid"])
        assert r.status_code in (403, 404), \
            "another tenant's pipeline was served: %s" % r.text[:300]

    def test_the_extra_vars_do_not_leak_even_on_a_refusal(self, other_tenant):
        """The value is the thing that must not travel, whatever the status."""
        r = other_tenant["outsider"].get("/pipelines/runs/%s" % other_tenant["gid"])
        assert "hunter2-in-the-wrong-box" not in r.text

    def test_an_unknown_group_is_a_404_not_an_empty_list(self, other_tenant):
        """An empty 200 would confirm whether a group id exists."""
        r = other_tenant["outsider"].get("/pipelines/runs/deadbeefdeadbeef")
        assert r.status_code == 404, r.text


class TestTheTenantItselfIsNotLockedOut:
    """A guard that refuses everyone is an outage, not a fix."""

    def test_a_member_of_that_org_can_read_it(self, client, other_tenant):
        org = other_tenant["org"]["id"]
        client.post("/organizations/%d/members" % org,
                    json={"username": other_tenant["who"], "role": "operator"})
        member = _login(other_tenant["who"], other_tenant["pw"])
        r = member.get("/pipelines/runs/%s" % other_tenant["gid"])
        assert r.status_code == 200, r.text
        assert r.json()["runs"], "the sequence strip would be empty"

    def test_the_system_admin_still_sees_it(self, client, other_tenant):
        r = client.get("/pipelines/runs/%s" % other_tenant["gid"])
        assert r.status_code == 200, r.text
        assert len(r.json()["runs"]) == 1
