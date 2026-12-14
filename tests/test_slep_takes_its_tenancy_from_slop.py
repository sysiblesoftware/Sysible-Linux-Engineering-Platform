"""SLOP decides who is in which organization. SLEP stops deciding it twice.

SLEP grew organizations, teams and team_members; SLOP's IdP grew organizations,
groups and org-scoped grants. Neither could see the other, so a platform
administrator who put somebody in a tenant in SLOP Administration changed nothing
in SLEP, and the org dimension of SLOP's grants resolved to no access at all
because nothing ever asked for it.

/auth/verify now answers "which organizations, at what role, for this app", the
gateway stamps it as X-Sysible-Orgs beside the identity it already asserts, and
SLEP matches those NAMES to its own organizations. Names, not ids: two databases
will never agree on numbering, and keeping SLEP's own ids means no project, run,
inventory, credential, template or schedule row is renumbered by this change.

THE THREE STATES, which is where this is easy to get wrong:

    header absent   nothing asserted -- a standalone SLEP, or a gateway not yet
                    carrying it. Fall back to teams, or a half-finished upgrade
                    locks every tenant out of their own projects.
    header "-"      asserted, and the answer is none. Honour it, or a user whose
                    grant was revoked in SLOP keeps working off a stale local
                    team row.
    header pairs    asserted membership, and it is authoritative.

Run: pytest tests/test_slep_takes_its_tenancy_from_slop.py
"""
import pytest
from fastapi.testclient import TestClient

import backend.app as app_mod
import backend.db as db
from backend.app import app

SECRET = "shared-gateway-secret-abc123"


@pytest.fixture()
def gw(client):
    return TestClient(app)


@pytest.fixture()
def trust_on(monkeypatch):
    monkeypatch.setattr(app_mod, "_TRUST_GATEWAY_AUTH", True)
    monkeypatch.setattr(app_mod, "_SSO_SHARED_SECRET", SECRET)


@pytest.fixture()
def orgs(client):
    """Two SLEP organizations, and the ids they keep."""
    made = {}
    for name in ("TenantA", "TenantB"):
        existing = [o for o in db.list_orgs() if o["name"] == name]
        made[name] = existing[0]["id"] if existing else db.create_org(name, name.lower())
    return made


def _req(user="sso-op", role="operator", orgs=None, auth=SECRET):
    """A fake request carrying exactly what the gateway would stamp."""
    h = {"x-sysible-user": user, "x-sysible-role": role}
    if auth is not None:
        h["x-sysible-auth"] = auth
    if orgs is not None:
        h["x-sysible-orgs"] = orgs

    class _R:
        headers = h
    return _R()


# --------------------------------------------------------------- the decoder

def test_nothing_asserted_is_not_the_same_as_asserted_nothing():
    assert app_mod._decode_org_roles(None) is None
    assert app_mod._decode_org_roles("") is None
    assert app_mod._decode_org_roles("   ") is None
    assert app_mod._decode_org_roles("-") == {}


def test_pairs_decode_with_their_names_intact():
    got = app_mod._decode_org_roles("Ac%2Cme%3D1=operator,%C3%9Cmlaut=auditor")
    assert got == {"Ac,me=1": "operator", "Ümlaut": "auditor"}


def test_an_unparsable_pair_is_dropped_not_fatal():
    """The identity is already proven; refusing the whole session over one bad
    name turns a cosmetic fault into an outage."""
    assert app_mod._decode_org_roles("good=operator,rubbish,bad=notarole") == \
        {"good": "operator"}


def test_a_role_slep_does_not_know_is_not_invented():
    assert app_mod._decode_org_roles("x=root") == {}


# ------------------------------------------------------- names become SLEP ids

def test_an_asserted_name_maps_to_slep_s_own_id(trust_on, orgs):
    got = app_mod._asserted_org_roles(_req(orgs="TenantA=operator"))
    assert got == {orgs["TenantA"]: "operator"}


def test_a_tenant_slop_knows_and_slep_does_not_grants_nothing(trust_on, orgs):
    got = app_mod._asserted_org_roles(_req(orgs="TenantA=operator,Nowhere=superuser"))
    assert got == {orgs["TenantA"]: "operator"}


@pytest.mark.parametrize("slop,slep", [("superuser", "admin"),
                                       ("operator", "operator"),
                                       ("auditor", "viewer")])
def test_each_slop_role_lands_on_the_slep_role_it_means(trust_on, orgs, slop, slep):
    got = app_mod._asserted_org_roles(_req(orgs=f"TenantB={slop}"))
    assert got == {orgs["TenantB"]: slep}


# ------------------------------------------------------------- the three states

def test_no_assertion_falls_back_to_slep_s_own_teams(trust_on, orgs):
    """A standalone SLEP, or a gateway not yet carrying the header. Falling back
    is what stops a half-finished upgrade locking every tenant out."""
    assert app_mod._asserted_org_roles(_req(orgs=None)) is None


def test_asserted_none_is_honoured_rather_than_fallen_back_from(trust_on, orgs):
    """A membership revoked in SLOP must not keep working off a stale team row."""
    assert app_mod._asserted_org_roles(_req(orgs="-")) == {}


def test_an_unverified_header_asserts_nothing(trust_on, orgs):
    """The tenancy rides on the same proof as the identity. Without the shared
    secret it is a string a client sent."""
    assert app_mod._asserted_org_roles(_req(orgs="TenantA=superuser", auth=None)) is None
    assert app_mod._asserted_org_roles(_req(orgs="TenantA=superuser", auth="wrong")) is None


def test_trust_off_asserts_nothing(monkeypatch, orgs):
    monkeypatch.setattr(app_mod, "_TRUST_GATEWAY_AUTH", False)
    assert app_mod._asserted_org_roles(_req(orgs="TenantA=superuser")) is None


# ------------------------------------------------- and the guards actually use it
#
# These three once read the source of the two guards and asserted that the call
# to _asserted_org_roles appeared before the call to the local table. That
# pinned the ORDER OF TWO LINES, so collapsing both guards onto one shared
# source -- which is what stopped /me and /organizations disagreeing with them
# -- broke the tests while making the code more correct. Precedence is a
# behaviour: plant a local row that says the opposite and see which one wins.

def test_the_guard_lets_the_assertion_beat_a_conflicting_local_row(gw, stale_local_row):
    """`tenant-op` is a TenantB ADMIN in SLEP's own tables -- enough to delete
    that tenant's teams -- and is not asserted into TenantB at all."""
    b = stale_local_row["TenantB"]
    r = gw.get(f"/organizations/{b}/members", headers=_hdrs("TenantA=operator"))
    assert r.status_code == 403, \
        f"a stale local admin row got into TenantB: {r.status_code} {r.text}"


def test_the_visible_set_lets_the_assertion_beat_a_conflicting_local_row(
        gw, two_tenants, trust_on):
    """Same precedence, on the listing filter rather than the guard."""
    db.set_org_member(two_tenants["TenantB"], "tenant-op", "admin")
    r = gw.get("/projects", headers=_hdrs("TenantA=operator"))
    assert r.status_code == 200, r.text
    ids = {p["id"] for p in r.json()["projects"]}
    assert two_tenants["b"] not in ids, "a stale local row widened the visible set"
    assert two_tenants["a"] in ids


# ------------------------------------------------------------------ end to end
#
# The decoder and the mapping are machinery; this is the behaviour. A user the
# gateway places in one tenant must see that tenant's projects through the real
# route, and must not reach the other one's by guessing an id.

@pytest.fixture()
def two_tenants(client, orgs):
    """Created through the real API while the bearer session still works -- it
    must be built BEFORE trust_on, which switches SLEP to SSO-only and refuses
    a SLEP-issued token outright. Hence the argument order in every test below."""
    a = client.post("/projects", json={"name": "a-proj", "org_id": orgs["TenantA"]})
    b = client.post("/projects", json={"name": "b-proj", "org_id": orgs["TenantB"]})
    assert a.status_code in (200, 201), a.text
    assert b.status_code in (200, 201), b.text
    return {"a": a.json()["id"], "b": b.json()["id"], **orgs}


def _hdrs(orgs_hdr, user="tenant-op", role="operator"):
    h = {"X-Sysible-User": user, "X-Sysible-Role": role, "X-Sysible-Auth": SECRET}
    if orgs_hdr is not None:
        h["X-Sysible-Orgs"] = orgs_hdr
    return h


def test_a_user_placed_in_one_tenant_sees_only_that_tenant(gw, two_tenants, trust_on):
    r = gw.get("/projects", headers=_hdrs("TenantA=operator"))
    assert r.status_code == 200, r.text
    ids = {p["id"] for p in r.json()["projects"]}
    assert two_tenants["a"] in ids
    assert two_tenants["b"] not in ids, "the other tenant's project is listed"


def test_the_other_tenants_project_cannot_be_opened_by_id(gw, two_tenants, trust_on):
    r = gw.get(f"/projects/{two_tenants['b']}", headers=_hdrs("TenantA=operator"))
    assert r.status_code == 403, r.text


def test_its_own_tenants_project_opens(gw, two_tenants, trust_on):
    r = gw.get(f"/projects/{two_tenants['a']}", headers=_hdrs("TenantA=operator"))
    assert r.status_code == 200, r.text


def test_a_revoked_membership_closes_the_door_at_once(gw, two_tenants, trust_on):
    """The header says none. Nothing may be inherited from a local team row --
    this is the whole reason "asserted none" is spelled differently from
    "nothing asserted"."""
    r = gw.get(f"/projects/{two_tenants['a']}", headers=_hdrs("-"))
    assert r.status_code == 403, r.text
    assert gw.get("/projects", headers=_hdrs("-")).json()["projects"] == []


def test_an_auditor_in_a_tenant_may_look_and_not_touch(gw, two_tenants, trust_on):
    pid = two_tenants["a"]
    assert gw.get(f"/projects/{pid}", headers=_hdrs("TenantA=auditor", role="auditor")
                  ).status_code == 200
    assert gw.delete(f"/projects/{pid}", headers=_hdrs("TenantA=auditor", role="auditor")
                     ).status_code == 403


def test_a_platform_superuser_is_not_scoped_by_tenant(gw, two_tenants, trust_on):
    r = gw.get("/projects", headers=_hdrs("-", user="plat-su", role="superuser"))
    ids = {p["id"] for p in r.json()["projects"]}
    assert {two_tenants["a"], two_tenants["b"]} <= ids, r.text


# ------------------- the console is shown exactly what the guard will admit
#
# Patching the two guards was not enough. /me and GET /organizations built the
# console's org list from db.orgs_for_user and db.effective_org_role DIRECTLY,
# so with a stale local row they listed an organization -- with a role on it --
# that every route inside it then refused with 403, and with no local row they
# listed nothing while the project list happily returned that tenant's work.
# Both now read _org_roles_for_caller, the single source the guards read.

@pytest.fixture()
def stale_local_row(gw, orgs, trust_on):
    """`tenant-op` is really a TenantB admin in SLEP's own tables.

    Exactly what a migration leaves behind: true here, not true in SLOP any
    more. One request first, so provisioning has made the admins row that
    org membership is keyed on.
    """
    gw.get("/me", headers=_hdrs("TenantA=operator"))
    assert db.get_admin("tenant-op") is not None, "provisioning did not run"
    db.set_org_member(orgs["TenantB"], "tenant-op", "admin")
    assert any(m["username"] == "tenant-op" for m in db.list_org_members(orgs["TenantB"]))
    return orgs


def test_the_org_list_drops_a_tenant_slop_no_longer_asserts(gw, stale_local_row):
    r = gw.get("/organizations", headers=_hdrs("TenantA=operator"))
    assert r.status_code == 200, r.text
    listed = {o["name"]: o["role"] for o in r.json()["organizations"]}
    assert listed == {"TenantA": "operator"}, \
        "the console offered a tenant the guard refuses"


def test_me_drops_it_too(gw, stale_local_row):
    r = gw.get("/me", headers=_hdrs("TenantA=operator"))
    assert r.status_code == 200, r.text
    assert {o["name"] for o in r.json()["organizations"]} == {"TenantA"}


def test_nothing_is_listed_when_the_assertion_is_none(gw, stale_local_row):
    """The revoked user. A stale TenantB row must not resurrect the tenant."""
    for path in ("/me", "/organizations"):
        r = gw.get(path, headers=_hdrs("-"))
        assert r.status_code == 200, r.text
        assert r.json()["organizations"] == [], f"{path} listed an org"


def test_an_asserted_tenant_is_listed_without_any_local_row(gw, orgs, trust_on):
    """The other direction: asserted into TenantA, no SLEP membership at all.
    The org list was empty here while /projects returned TenantA's projects."""
    r = gw.get("/organizations", headers=_hdrs("TenantA=operator", user="brand-new"))
    assert r.status_code == 200, r.text
    assert [o["name"] for o in r.json()["organizations"]] == ["TenantA"]


def test_every_org_the_console_lists_can_actually_be_opened(gw, stale_local_row):
    """The invariant, stated once: list it, then open it. No disagreement."""
    hdrs = _hdrs("TenantA=operator,TenantB=auditor")
    for o in gw.get("/organizations", headers=hdrs).json()["organizations"]:
        r = gw.get(f"/organizations/{o['id']}/members", headers=hdrs)
        assert r.status_code == 200, \
            f"{o['name']} was listed at role {o['role']} and then refused: {r.text}"


def test_the_fallback_still_lists_a_local_org_when_nothing_is_asserted(gw, stale_local_row):
    """And the fallback is untouched: no header, so the local row is the truth."""
    h = {"X-Sysible-User": "tenant-op", "X-Sysible-Role": "operator",
         "X-Sysible-Auth": SECRET}
    r = gw.get("/organizations", headers=h)
    assert r.status_code == 200, r.text
    assert "TenantB" in {o["name"] for o in r.json()["organizations"]}


# ------------------------------------------------- the console is told which

def test_me_says_where_its_tenancy_came_from(gw, orgs, trust_on):
    asserted = gw.get("/me", headers=_hdrs("TenantA=operator")).json()
    assert asserted["tenancy"] == "slop"
    none_at_all = gw.get("/me", headers=_hdrs("-")).json()
    assert none_at_all["tenancy"] == "slop", "asserted none is still SLOP deciding"
    h = {"X-Sysible-User": "tenant-op", "X-Sysible-Role": "operator",
         "X-Sysible-Auth": SECRET}
    assert gw.get("/me", headers=h).json()["tenancy"] == "local"


# ------------------------------------------- the two old maps and the new one

def test_the_slop_org_role_map_is_the_two_old_halves_composed():
    """_SLOP_ORG_ROLE is a short-circuit: the gateway already maps a SLOP role
    to a SLEP tier (_GATEWAY_ROLE_MAP), and provisioning maps that tier to an
    org role (_SSO_ORG_ROLE). Edit any one of the three and a tenant silently
    changes role, so pin the composition rather than the table.

    This is why _SSO_ORG_ROLE is keyed on "viewer" and not "auditor", which
    looks like a missing SLOP role and is not one.
    """
    assert set(app_mod._SLOP_ORG_ROLE) == set(app_mod._GATEWAY_ROLE_MAP), \
        "both are keyed on the SLOP role names the IdP sends (idp/app.py ROLES)"
    for slop_role, org_role in app_mod._SLOP_ORG_ROLE.items():
        slep_tier = app_mod._GATEWAY_ROLE_MAP[slop_role]
        assert org_role == app_mod._SSO_ORG_ROLE[slep_tier], (
            f"{slop_role} -> {slep_tier} -> {app_mod._SSO_ORG_ROLE[slep_tier]}, "
            f"but _SLOP_ORG_ROLE says {org_role}")


# --------------------------------------- and the console says the same thing
#
# The Organizations panel stated the old authority in as many words: "Roles come
# from teams and nowhere else, so this list is a view -- add someone to a team
# below to give them access." Under SLOP that is the opposite of the truth, and
# it is the sentence an administrator would act on. These pin the copy against
# the backend, because a wrong instruction here costs more than a wrong colour.

from pathlib import Path  # noqa: E402

SRC = Path(__file__).resolve().parents[1] / "webgui" / "frontend" / "src"


def test_the_console_is_told_which_authority_is_in_force():
    """/me carries it, api.js keeps it, App.jsx sets it from the /me it already
    fetches. A chain of three, so name all three."""
    api_js = (SRC / "api.js").read_text(encoding="utf-8")
    assert "slopDecidesOrgs" in api_js and "setTenancy" in api_js
    app_jsx = (SRC / "App.jsx").read_text(encoding="utf-8")
    assert "setTenancy(me.tenancy" in app_jsx, \
        "App.jsx fetches /me but never records which authority answered"


def test_the_members_panel_does_not_claim_teams_decide_when_slop_does():
    """The claim may still be made -- it is true standalone -- but only inside
    a branch that has checked."""
    jsx = (SRC / "views" / "Organizations.jsx").read_text(encoding="utf-8")
    claim = "Roles come from teams and"
    assert claim in jsx, "the standalone wording went missing"
    assert "slopOrgs" in jsx, "the panel never asks who is deciding"
    before = jsx[:jsx.index(claim)]
    assert before.rindex("slopOrgs") > before.rindex("<div className=\"muted\""), \
        "the teams claim is made unconditionally"


def test_the_panel_points_at_administration_when_slop_decides():
    jsx = (SRC / "views" / "Organizations.jsx").read_text(encoding="utf-8")
    assert "Sysible Administration" in jsx, \
        "nothing tells the administrator where membership is actually set"


def test_the_built_bundle_carries_the_new_copy():
    """The console ships built: a source-only fix reaches nobody. Check the
    bundle index.html actually SERVES, not merely the newest file on disk --
    a stale dist can hold both."""
    import re
    dist = SRC.parent / "dist"
    if not (dist / "index.html").exists():
        pytest.skip("webgui/frontend/dist not built in this checkout")
    served = re.findall(r"assets/index-[A-Za-z0-9_-]+\.js",
                        (dist / "index.html").read_text(encoding="utf-8"))
    assert len(served) == 1, f"expected one entry bundle, found {served}"
    bundle = dist / served[0]
    assert bundle.exists(), f"index.html serves {served[0]}, which is not there"
    assert "Sysible Administration" in bundle.read_text(encoding="utf-8",
                                                        errors="replace"), \
        f"{bundle.name} predates the copy change -- rebuild the frontend"
