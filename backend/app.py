"""SLEP backend API (FastAPI, :9100).

The single service the console talks to: admin auth, projects + their files (the
IDE reads/writes real files on disk), credentials, inventories (incl. import from
a Sysible Controller), and runs (launch an engine on a background thread and tail
its log). SQLite-backed, no external services — the "less of a hassle than AAP"
promise starts here.

Auth is intentionally lightweight for the MVP: a first-run setup creates the
admin, login returns an in-memory session token the console sends as a bearer.
Good enough to gate the API; hardening (durable sessions, lockout) mirrors
Controller later.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
from urllib.parse import unquote
import secrets
import subprocess
import sys
import threading
import time
from pathlib import Path

from contextlib import asynccontextmanager

from fastapi import Body, Depends, FastAPI, HTTPException, Query, Request
from fastapi.responses import PlainTextResponse, StreamingResponse

from . import (build_info, controller_import, db, engines, galaxy, gitops, hypervisor, infra, keydist,
               notifications, policy, projcfg, surveys, vault)
from .runners import ansible_runner, molecule_runner, terraform_runner

# Engine name -> runner.launch(run_id). Each runs to completion on a thread.
#
# SALT IS NOT HERE ANY MORE, AND THAT IS DELIBERATE. Configuration state moved
# out of SLEP into Sysible Baseline, which drives Salt directly and reacts to
# its event bus. SLEP builds and provisions things; Baseline keeps them in the
# state they were built to.
#
# A project or schedule created before that move still has kind='salt' in the
# database. Those rows are LEFT ALONE rather than deleted — they carry an
# operator's target, inventory and history — and _refuse_removed_engine below
# turns a launch into a run that fails with an explanation instead of a
# KeyError in a background thread, where nobody would ever see it.
RUNNERS = {
    "ansible": ansible_runner.launch,
    "terraform": terraform_runner.launch,
    # Not a fourth language — a verb on the Ansible content already in the
    # project: converge a role against a throwaway instance and prove it is
    # idempotent before it reaches the fleet.
    "molecule": molecule_runner.launch,
}


REMOVED_ENGINES = {
    "salt": ("Salt moved to Sysible Baseline. SLEP no longer runs Salt states: "
             "configuration state is Baseline's job, and it drives Salt directly "
             "with its own event-driven follow-up. This project's target and "
             "history are kept here, but it cannot be run from SLEP — recreate "
             "it in Baseline."),
}


def _refuse_removed_engine(run_id, kind):
    """Fail a run for an engine SLEP no longer has, with a reason in its log.

    Not a KeyError: launches happen on a background thread, so an unhandled one
    leaves the run wedged in 'running' forever with an empty log. An operator
    whose nightly schedule quietly stopped working deserves a line saying what
    happened and where the capability went.
    """
    why = REMOVED_ENGINES.get(kind, f"SLEP has no engine named {kind!r}.")
    try:
        with open(db.run_log_path(run_id), "a", encoding="utf-8") as fh:
            fh.write(f"[slep] {why}\n")
    except OSError:                                          # pragma: no cover
        pass
    db.set_run_status(run_id, "failed", exit_code=1, finished=int(time.time()))


def _runner_for(kind):
    """The launch callable for `kind`, or a refusal for an engine we removed."""
    fn = RUNNERS.get(kind)
    if fn is not None:
        return fn
    return lambda run_id: _refuse_removed_engine(run_id, kind)


_scheduler_stop = threading.Event()


def _scheduler_loop():
    """Fire due schedules. Polls every 30s; each due schedule launches its saved
    run and advances to the next slot. Resilient — one bad schedule never stops
    the loop. Runs in the backend process (where the runners live)."""
    while not _scheduler_stop.wait(30):
        try:
            for s in db.due_schedules():
                try:
                    project = db.get_project(s["project_id"])
                    if not project:
                        db.delete_schedule(s["id"])
                        continue
                    actor = f"schedule:{s.get('name') or s['id']}"
                    if s["kind"] == "template":
                        # target holds the template id — one definition, fired
                        # the same way the console fires it.
                        run_id = _launch_template(int(s["target"]), actor)
                    elif s["kind"] == "pipeline":
                        # target holds the saved pipeline id — fire the whole sequence.
                        pl = db.get_pipeline(int(s["target"]))
                        if not pl:
                            db.mark_schedule_fired(s["id"], 0, status="error")
                            continue
                        run_ids, _gid = _dispatch_pipeline(project, pl["steps"], actor,
                                                           stop_on_failure=pl["stop_on_failure"])
                        run_id = run_ids[0] if run_ids else 0
                    else:
                        run_id = _dispatch_run(project, s["kind"], s["target"], s.get("inventory_id"),
                                               s.get("credential_id"), s.get("extra_vars") or {}, actor)
                    db.mark_schedule_fired(s["id"], run_id)
                    db.log_audit("schedule_fired", "system",
                                 f"schedule '{s.get('name') or s['id']}' → run #{run_id}")
                except Exception:  # noqa: BLE001 — never let one schedule stall the loop
                    db.mark_schedule_fired(s["id"], 0, status="error")
        except Exception:  # noqa: BLE001
            pass


@asynccontextmanager
async def lifespan(_app):
    db.init_db()
    engines.ensure_path()   # pick up any previously one-click-installed engines
    # Keep the 'SLEP managed key' credential matching the on-disk managed key, so a
    # run authenticates with exactly the key baked into the VMs (they can diverge if
    # the key was regenerated after the credential was created → Permission denied).
    try:
        keydist.sync_managed_credential()
    except Exception:  # noqa: BLE001
        pass
    t = threading.Thread(target=_scheduler_loop, daemon=True)
    t.start()
    yield
    _scheduler_stop.set()


app = FastAPI(title="Sysible Linux Engineering Platform", version="0.1.0", lifespan=lifespan)

_SESSION_TTL = 12 * 3600

# RBAC: viewer (read-only) < operator (author + run) < superuser (manage users).
ROLE_RANK = {"viewer": 1, "operator": 2, "superuser": 3}
ROLES = set(ROLE_RANK)

# Login throttle knobs (mirrors Controller): 10 failures in 15 min → 10-min lock,
# keyed per-username and stored durably so a restart can't clear a lockout.
_LOGIN_MAX_FAILURES = 10
_LOGIN_WINDOW_S = 15 * 60
_LOGIN_LOCKOUT_S = 10 * 60
# A SECOND throttle keyed on the source IP, to catch credential-spraying across many
# usernames from one host (which the per-username throttle alone can't see). Threshold
# is deliberately high (5×) so shared-NAT users behind one IP aren't locked out by a
# neighbour's typos — only sustained spraying trips it. Same durable store.
_LOGIN_IP_MAX_FAILURES = 50


# ------------------------------------------------------------------ auth utils
# PBKDF2-HMAC-SHA256. Hashes are stored as "<iters>$<hexdigest>" so the cost can
# rise over time and old hashes upgrade transparently on next login. A bare digest
# (no "$") is a legacy 200k hash.
_PBKDF2_ITERS = 600_000
_LEGACY_ITERS = 200_000


def _pbkdf2(password: str, salt: str, iters: int) -> str:
    return hashlib.pbkdf2_hmac("sha256", password.encode(), salt.encode(), iters).hex()


def _hash_password(password: str, salt: str | None = None):
    salt = salt or secrets.token_hex(16)
    return f"{_PBKDF2_ITERS}${_pbkdf2(password, salt, _PBKDF2_ITERS)}", salt


def _parse_hash(stored: str):
    if "$" in stored:
        it, _, dig = stored.partition("$")
        try:
            return int(it), dig
        except ValueError:
            return _LEGACY_ITERS, stored
    return _LEGACY_ITERS, stored


def _check_password(password: str, pw_hash: str, salt: str) -> bool:
    iters, digest = _parse_hash(pw_hash)
    ok = secrets.compare_digest(_pbkdf2(password, salt, iters), digest)
    # Burn the shortfall so a legacy (200k) verify costs the same wall-time as a
    # current (600k) one — no timing signal distinguishes account cost tiers.
    if iters < _PBKDF2_ITERS:
        _pbkdf2(password, salt, _PBKDF2_ITERS - iters)
    return ok


def _needs_rehash(pw_hash: str) -> bool:
    iters, _ = _parse_hash(pw_hash)
    return iters < _PBKDF2_ITERS


# A throwaway decoy hash so a login for an UNKNOWN username costs the same PBKDF2
# time as a real one — closes the username-enumeration timing oracle.
_DECOY_HASH, _DECOY_SALT = _hash_password(secrets.token_hex(16))


def _new_session(user: str, role: str) -> str:
    token = secrets.token_urlsafe(32)
    db.create_admin_token(token, user, role, time.time() + _SESSION_TTL)
    return token


def _bearer(request: Request) -> str:
    auth = request.headers.get("authorization", "")
    return auth[7:].strip() if auth.lower().startswith("bearer ") else ""


# ------------------------------------------------------ SLOP SSO gateway trust
# "Trust the gateway's asserted identity" mode. When SLEP runs behind the SLOP
# single-sign-on gateway, an upstream Caddy reverse proxy authenticates the browser
# and injects identity headers (X-Sysible-User / X-Sysible-Role) plus a shared-secret
# header (X-Sysible-Auth) that proves the request actually transited the gateway.
#
# The trust boundary is the shared SECRET, not the source IP: identity headers are
# honored only when trust mode is on AND X-Sysible-Auth equals the configured secret.
# That holds regardless of container network topology (IPs the app can't vouch for).
# OFF by default → standalone SLEP never looks at these headers and is unchanged.
_TRUST_GATEWAY_AUTH = os.environ.get("SLEP_TRUST_GATEWAY_AUTH", "0") == "1"
_SSO_SHARED_SECRET = os.environ.get("SYSIBLE_SSO_SHARED_SECRET", "")

# Map the shared SSO role vocabulary {superuser, operator, auditor} onto SLEP's own
# tiers (viewer < operator < superuser). An auditor is read-only → viewer; an unknown
# or empty role degrades safely to viewer (least privilege).
_GATEWAY_ROLE_MAP = {"superuser": "superuser", "operator": "operator", "auditor": "viewer"}

# Fail closed: trust mode with no configured secret would mean honoring UNVERIFIED
# identity headers — any client could then assert any user/role. Refuse to trust them
# and say so loudly, once, at import/startup.
if _TRUST_GATEWAY_AUTH and not _SSO_SHARED_SECRET:
    print("WARNING: SLEP_TRUST_GATEWAY_AUTH=1 but SYSIBLE_SSO_SHARED_SECRET is empty — "
          "gateway identity headers will NOT be trusted (fail-closed).", file=sys.stderr)


def _gateway_identity(request: Request) -> dict | None:
    """The identity asserted by the SLOP gateway, or None when it must not be trusted.

    Returns {"user", "role"} ONLY when trust mode is on, a shared secret is configured,
    X-Sysible-Auth matches it (constant-time compare), and X-Sysible-User is present.
    A missing or wrong X-Sysible-Auth returns None so the caller falls through to the
    normal bearer path — a spoofed identity header is simply ignored, never an error."""
    if not _TRUST_GATEWAY_AUTH or not _SSO_SHARED_SECRET:
        return None
    if not secrets.compare_digest(request.headers.get("x-sysible-auth", ""), _SSO_SHARED_SECRET):
        return None
    user = (request.headers.get("x-sysible-user") or "").strip()
    if not user:
        return None
    role = _GATEWAY_ROLE_MAP.get((request.headers.get("x-sysible-role") or "").strip().lower(), "viewer")
    return {"user": user, "role": role,
            "orgs": _decode_org_roles(request.headers.get("x-sysible-orgs"))}


# SLOP IS THE AUTHORITY ON WHO IS IN WHICH ORGANIZATION.
#
# SLEP grew its own organizations, teams and team_members, and SLOP's IdP grew
# organizations, groups and org-scoped grants, and the two never met: SLEP asked
# its own tables, and the IdP's org dimension was computed nowhere and carried
# nowhere (a grant scoped to an organization resolved to no access at all). Two
# models of the same thing, one of them inert.
#
# /auth/verify now answers "which organizations, at what role" for this app, and
# the gateway stamps it beside the identity -- same assertion, same shared
# secret, no second round trip and no second trust boundary. SLEP matches those
# names to its OWN organizations and keeps its own ids, so no project, run,
# inventory, credential, template or schedule row is renumbered.
#
# THREE STATES, and conflating any two of them breaks something:
#
#   header absent   nothing asserted -- a standalone SLEP, or a gateway not yet
#                   carrying it. Fall back to teams, or a partial upgrade locks
#                   every tenant out of their own projects.
#   header "-"      asserted, and the answer is none. Honour it: this user holds
#                   no org-bearing grant and must not inherit one from a stale
#                   local team row.
#   header pairs    asserted membership. Authoritative.
_ORGS_NONE = "-"


def _decode_org_roles(raw):
    """{org name: SLOP role} from the stamped header, or None when none was sent.

    None is "nothing asserted"; {} is "asserted, and the answer is none". A
    malformed pair is dropped rather than failing the request -- the identity
    itself is already proven, and refusing a whole session over one unparsable
    name would turn a cosmetic fault into an outage."""
    if raw is None:
        return None
    raw = raw.strip()
    if not raw:
        return None
    if raw == _ORGS_NONE:
        return {}
    out = {}
    for pair in raw.split(","):
        name, sep, role = pair.partition("=")
        if not sep:
            continue
        try:
            name, role = unquote(name.strip()), unquote(role.strip()).lower()
        except Exception:  # noqa: BLE001
            continue
        if name and role in _SLOP_ORG_ROLE:
            out[name] = role
    return out


# A SLOP role, as the IdP spells it, to the org role SLEP enforces. The chain
# already existed in two halves (_GATEWAY_ROLE_MAP then _SSO_ORG_ROLE); this is
# the two composed, written down once so they cannot drift.
_SLOP_ORG_ROLE = {"superuser": "admin", "operator": "operator", "auditor": "viewer"}


def _asserted_org_roles(request: Request):
    """{SLEP org id: org role} from the gateway's assertion, or None when it
    asserted nothing. Names the gateway sends that this SLEP does not have are
    ignored -- a tenant that exists in SLOP and not here grants nothing here."""
    ident = _gateway_identity(request)
    if not ident or ident.get("orgs") is None:
        return None
    by_name = {str(o["name"]): o["id"] for o in db.list_orgs()}
    out = {}
    for name, slop_role in (ident["orgs"] or {}).items():
        oid = by_name.get(name)
        if oid is not None:
            out[oid] = _SLOP_ORG_ROLE[slop_role]
    return out


# SLEP's own tiers → the org role a provisioned SSO user gets in the Default org.
# Mirrors what POST /users does for a locally created account.
_SSO_ORG_ROLE = {"superuser": "admin", "operator": "operator", "viewer": "viewer"}


def _ensure_sso_account(user: str, role: str) -> None:
    """Give a gateway-asserted identity a local row and a home org, once.

    SLOP owns identity, but SLEP's tenancy is keyed on a username that exists
    HERE: the local fallback in _org_roles_for_caller reads db.orgs_for_user,
    the org-member route refuses a
    username with no `admins` row ("No such user."), and the console's member
    picker is filled from GET /users. With nothing provisioned, an SSO operator
    or auditor signed in successfully and found every list empty, with no way for
    a superuser to grant them anything. The Controller solved the same problem
    with ensure_sso_account; this is SLEP's.

    Strictly additive, because it runs on every request:

      * no `admins` row → create one at the mapped tier with an UNUSABLE random
        password (the row is for membership and for the user list, never a second
        way in — and if SSO is later switched off it cannot be signed into), and
        enrol it in the Default org at the matching org role, exactly as POST
        /users does for a local account;
      * a row that already exists is left completely alone — role, password and
        org grants. A SLEP set up standalone and later put behind SLOP has both
        defaulting to the name `admin`, and realigning that row would demote a
        local superuser on the strength of an asserted role. Under SSO the row's
        role is not consulted anyway: _resolve_identity returns the GATEWAY role.

    The caller must already have verified the shared secret.
    """
    if db.get_admin(user) is not None:
        return
    try:
        pw_hash, salt = _hash_password(secrets.token_urlsafe(32))
        db.add_admin(user, pw_hash, salt, role=role)
        db.set_org_member(db.default_org_id(), user, _SSO_ORG_ROLE.get(role, "viewer"))
        db.log_audit("sso_account_provisioned", user, f"role={role} (via SLOP SSO)")
    except Exception as e:  # noqa: BLE001
        # Never fail a request over provisioning: a race (two requests for a
        # first-seen user) or a malformed name should degrade to the old
        # behaviour, not 500 the console.
        print(f"WARNING: could not provision SSO account {user!r}: {e}", file=sys.stderr)


def _sso_only() -> bool:
    """True when SLOP is the identity authority for this instance.

    SLEP's API is published on its own port, so anything it still accepts locally
    is a second front door the gateway never sees: a SLEP-issued bearer token
    would keep working there after the user signed out of SLOP, and a SLEP-local
    account is one SLOP Administration does not manage. Under SSO there is
    exactly one identity source — the gateway.
    """
    return bool(_TRUST_GATEWAY_AUTH and _SSO_SHARED_SECRET)


def _resolve_identity(request: Request) -> dict | None:
    """The caller's identity from either source, or None if unauthenticated. A
    gateway-asserted identity (trusted only via the shared secret) takes precedence
    over a SLEP bearer token. Never raises — callers decide how to react."""
    ident = _gateway_identity(request)
    if ident:
        _ensure_sso_account(ident["user"], ident["role"])
        return ident
    if _sso_only():
        # No gateway assertion on THIS request while SLOP owns identity: do not
        # fall back to a SLEP-issued token. That fallback is what let a token
        # outlive a SLOP sign-out and what made SLEP reachable directly on its
        # published port with a credential the platform never issued.
        return None
    sess = db.resolve_admin_token(_bearer(request))
    if sess:
        return {"user": sess["username"], "role": sess["role"]}
    return None


def _session_or_401(request: Request) -> dict:
    ident = _resolve_identity(request)
    if not ident:
        raise HTTPException(status_code=401, detail="Not authenticated.")
    return ident


def current_user(request: Request) -> str:
    return _session_or_401(request)["user"]


def require_role(min_role: str):
    """Dependency: require at least `min_role`. Returns the acting username."""
    floor = ROLE_RANK[min_role]

    def dep(request: Request) -> str:
        s = _session_or_401(request)
        if ROLE_RANK.get(s.get("role", "viewer"), 1) < floor:
            raise HTTPException(status_code=403, detail=f"Requires the {min_role} role or higher.")
        return s["user"]
    return dep


require_operator = require_role("operator")
require_superuser = require_role("superuser")

# Per-org RBAC. Org roles mirror the global tiers, ranked so the highest wins.
_ORG_RANK = {"viewer": 1, "operator": 2, "admin": 3}


def _is_system_admin(role: str) -> bool:
    """The global superuser is the system administrator: full access to every
    org, and the only role that manages orgs, teams and users."""
    return role == "superuser"


def _org_roles_for_caller(request: Request):
    """{org id: role} for the caller -- every org at 'admin' for a system admin.

    THE ONE PLACE any route may learn this. The console's org list and the
    guard that admits a request must come from the same answer, or the console
    offers an organization that every route inside it then refuses: /me and
    /organizations once read the local tables directly while the guards read
    the assertion, and a user asserted out of an org still saw it listed, with
    a role, from a team row nothing honoured any more.
    """
    s = _session_or_401(request)
    if _is_system_admin(s["role"]):
        return {o["id"]: "admin" for o in db.list_orgs()}
    asserted = _asserted_org_roles(request)
    if asserted is not None:
        return dict(asserted)
    local = {}
    for oid in db.orgs_for_user(s["user"]):
        role = db.effective_org_role(s["user"], oid)
        if role:
            local[oid] = role
    return local


def _visible_org_ids(request: Request):
    """Org ids the caller may see, or None for a system admin (meaning all).

    None is 'unscoped', which is not the same as the empty list: see list_runs.
    """
    s = _session_or_401(request)
    if _is_system_admin(s["role"]):
        return None
    return sorted(_org_roles_for_caller(request))


def _effective_org_role(request: Request, org_id: int):
    """The caller's effective role in an org, or None if they have no access."""
    return _org_roles_for_caller(request).get(org_id)


def _tenancy_source(request: Request) -> str:
    """'slop' when the gateway asserted this caller's organizations, 'local'
    when SLEP fell back to its own org members and teams.

    The console has to say which, because under 'slop' the members and teams
    tables are not consulted: an administrator who adds someone to a team and
    is told nothing would watch the grant do nothing at all.
    """
    return "local" if _asserted_org_roles(request) is None else "slop"


def _require_org(request: Request, org_id, min_role: str = "operator") -> str:
    """Ensure the caller has at least `min_role` in the org — 404 if the org is
    unknown, 403 if they lack the role. Returns the acting username."""
    if not org_id or not db.get_org(org_id):
        raise HTTPException(status_code=404, detail="Organization not found.")
    role = _effective_org_role(request, org_id)
    if not role or _ORG_RANK[role] < _ORG_RANK[min_role]:
        raise HTTPException(status_code=403,
                            detail=f"Requires the {min_role} role in this organization.")
    return _session_or_401(request)["user"]


def _guard_project(request: Request, project_id, min_role: str = "operator"):
    """Ensure the caller may act on this project's organization, and return the project
    row. 404 when the project doesn't exist. Legacy projects with no org_id (pre-
    tenancy) fall back to a global role check so old installs keep working. This is the
    single choke point that stops one tenant reaching another's project (files, git,
    infra, runs) by guessing an id."""
    p = db.get_project(project_id)
    if not p:
        raise HTTPException(status_code=404, detail="Project not found.")
    org_id = p.get("org_id")
    if org_id:
        _require_org(request, org_id, min_role)
    else:
        # No org on the row — require the equivalent GLOBAL role (backward compat).
        need = {"viewer": "viewer", "operator": "operator", "admin": "operator"}[min_role]
        s = _session_or_401(request)
        if ROLE_RANK.get(s.get("role", "viewer"), 1) < ROLE_RANK[need]:
            raise HTTPException(status_code=403, detail=f"Requires the {need} role.")
    return p


def _coerce_org_id(v):
    """A body-supplied org_id → a positive int, or the Default org when absent. Rejects
    a non-integer so a string can't land in an org_id column and silently break the
    org-scoped IN(...) filters (which compare integers)."""
    if v in (None, "", 0):
        return db.default_org_id()
    try:
        return int(v)
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="org_id must be an integer.")


def _guard_inventory(request: Request, iid, min_role: str = "operator"):
    """Load an inventory and enforce access to its org. Returns the inventory row."""
    inv = db.get_inventory(iid)
    if not inv:
        raise HTTPException(status_code=404, detail="Inventory not found.")
    _guard_object_org(request, inv.get("org_id"), min_role)
    return inv


def _guard_object_org(request: Request, org_id, min_role: str = "operator"):
    """Org guard for a resource identified by its own org_id (inventory, credential,
    run's project, …). Legacy NULL org falls back to the global role check."""
    if org_id:
        _require_org(request, org_id, min_role)
        return
    need = {"viewer": "viewer", "operator": "operator", "admin": "operator"}[min_role]
    s = _session_or_401(request)
    if ROLE_RANK.get(s.get("role", "viewer"), 1) < ROLE_RANK[need]:
        raise HTTPException(status_code=403, detail=f"Requires the {need} role.")


def _mask_extra_vars(row, role):
    """A run row's extra_vars may hold a secret an operator typed into the Variables
    box. Viewers see the var KEYS but masked VALUES; operator+ see them in full.
    (The designated secret channel is the vault — {{ vault.NAME }} — not extra_vars.)"""
    if not row or ROLE_RANK.get(role, 1) >= ROLE_RANK["operator"]:
        return row
    r = dict(row)
    try:
        ev = json.loads(r.get("extra_vars") or "{}")
        if isinstance(ev, dict) and ev:
            r["extra_vars"] = json.dumps({k: "***" for k in ev})
    except (TypeError, ValueError):
        r["extra_vars"] = "{}"
    return r


# Blanket read-only guard for viewers: they may only issue GETs. Superuser/operator
# distinctions are enforced per-route with require_superuser above. Auth endpoints
# are exempt so a viewer can still log in/out.
_WRITE_METHODS = {"POST", "PUT", "PATCH", "DELETE"}
_AUTH_PATHS = {"/login", "/logout", "/setup"}


@app.middleware("http")
async def viewer_read_only(request: Request, call_next):
    if request.method in _WRITE_METHODS and request.url.path not in _AUTH_PATHS:
        # Resolve via the SAME helper as _session_or_401 so a gateway-asserted role is
        # enforced identically to a bearer role: a gateway 'viewer' (auditor) stays
        # read-only, while a gateway 'operator'/'superuser' is allowed through to write.
        s = _resolve_identity(request)
        if s and ROLE_RANK.get(s.get("role", "viewer"), 1) < ROLE_RANK["operator"]:
            from fastapi.responses import JSONResponse
            return JSONResponse({"detail": "Your role is read-only (viewer)."}, status_code=403)
    return await call_next(request)


# Bound request bodies so an unbounded upload can't exhaust memory (the file-write
# routes accept arbitrary content). 16 MiB default, overridable.
_MAX_REQUEST_BYTES = int(os.environ.get("SLEP_MAX_REQUEST_BYTES", str(16 * 1024 * 1024)))


class _BodyLimitASGI:
    """Enforce the max request-body size on BOTH the declared Content-Length AND the
    actual bytes streamed. A middleware that only checks Content-Length is bypassable
    with `Transfer-Encoding: chunked` (no Content-Length header), letting an attacker
    stream an unbounded body — a memory/disk DoS. This pure-ASGI middleware reads the
    body up to the cap: once it exceeds, it returns 413 WITHOUT invoking the app; within
    the cap it replays the buffered body to the app. Buffering is bounded by the cap
    (default 16 MiB), so it can't be starved, and it never hangs — it just waits for the
    body the app would read anyway."""

    def __init__(self, app, max_bytes: int):
        self.app = app
        self.max_bytes = max_bytes

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        # Fast path: an honest, oversized Content-Length is rejected before reading.
        for k, v in scope.get("headers") or []:
            if k == b"content-length" and v.isdigit() and int(v) > self.max_bytes:
                return await self._too_large(scope, send)

        # Read the body, bounded by the cap. Stop the instant it exceeds — the
        # remaining (attacker) bytes are never buffered.
        body = bytearray()
        more_body = True
        while more_body:
            message = await receive()
            if message.get("type") == "http.disconnect":
                return
            body += message.get("body", b"")
            more_body = message.get("more_body", False)
            if len(body) > self.max_bytes:
                return await self._too_large(scope, send)

        # Under the cap: replay the buffered body to the app as a single message.
        sent = False

        async def replay_receive():
            nonlocal sent
            if not sent:
                sent = True
                return {"type": "http.request", "body": bytes(body), "more_body": False}
            return await receive()   # subsequent reads (e.g. disconnect) pass through

        await self.app(scope, replay_receive, send)

    async def _too_large(self, scope, send):
        from starlette.responses import JSONResponse
        # Drive the response with a no-op receive — the body is irrelevant now.
        async def _noop_receive():
            return {"type": "http.request", "body": b"", "more_body": False}
        await JSONResponse({"detail": "Request body too large."}, status_code=413)(scope, _noop_receive, send)


app.add_middleware(_BodyLimitASGI, max_bytes=_MAX_REQUEST_BYTES)


# Defense-in-depth response headers. The backend is a JSON API, so it can run the
# strictest CSP (default-src 'none'); the console BFF serves the SPA with its own.
@app.middleware("http")
async def security_headers(request: Request, call_next):
    resp = await call_next(request)
    resp.headers.setdefault("X-Content-Type-Options", "nosniff")
    resp.headers.setdefault("X-Frame-Options", "DENY")
    resp.headers.setdefault("Referrer-Policy", "no-referrer")
    resp.headers.setdefault("Content-Security-Policy", "default-src 'none'; frame-ancestors 'none'")
    resp.headers.setdefault("Cache-Control", "no-store")
    if request.url.scheme == "https":
        resp.headers.setdefault("Strict-Transport-Security", "max-age=63072000; includeSubDomains")
    return resp


# ------------------------------------------------------------------ health/setup
@app.get("/version")
def version_route(user: str = Depends(current_user)):
    """Which SLEP this is, and what it is running.

    Two questions, both unanswerable from SLEP's screens before this, and both of
    which cost an evening: "I updated and my fix isn't here" (it had shipped four
    days earlier; nothing could tell a stale image from a current one), and "where
    is my project's main.tf" (a Terraform apply was quoting real line numbers while
    the container being inspected had an empty /data/projects -- two SLEPs, and no
    screen on either said so).

    So this reports the INSTANCE as well as the build: the data directory actually
    in use and how many projects are in it. Any signed-in user may read it: it is
    the answer to "am I looking at the right console", which is not a privileged
    question, and it discloses no secret. The Controller's equivalent is superuser
    -only because it returns an absolute install path on a fleet manager; SLEP's
    data_dir is the path an operator is already typing into docker exec."""
    return build_info.info()


@app.get("/healthz")
def healthz():
    # `sso` is what the console reads before rendering anything. Without it, a
    # 401 plus admins==0 looked like a fresh install, and the SPA offered a
    # "Create the first administrator" wizard to whoever opened the page — on an
    # instance where accounts are managed in SLOP Administration.
    return {"status": "ok", "admins": db.count_admins(), "sso": _sso_only()}


@app.post("/setup")
def setup(body: dict = Body(...)):
    """First-run: create the initial admin. Refused once an admin exists, and
    refused outright when SLOP owns identity.

    The 409 below was the only guard, and under SSO it never armed: SLEP created
    no local row for an SSO user, so count_admins() stayed 0 for ever. Any
    signed-in SLOP user — an auditor included — could plant a SLEP-local
    superuser that SLOP Administration can neither see nor revoke. Inert while
    SSO holds, live the moment the trust flag or the shared secret is lost, and
    that loss is a documented real event (deploy/sysiblectl exists partly to
    recover from it). Accounts are provisioned by _ensure_sso_account now, so
    there is also no first administrator left to create in this mode.
    """
    if _sso_only():
        raise HTTPException(
            status_code=403,
            detail="SLEP has no first-run setup — sign in at the Sysible Linux "
                   "Operations Platform. Accounts are managed in SLOP Administration.")
    if db.count_admins() > 0:
        raise HTTPException(status_code=409, detail="Setup already complete.")
    user = str(body.get("username") or "").strip()
    pw = str(body.get("password") or "")
    if not user:
        raise HTTPException(status_code=400, detail="Username is required.")
    ok, msg = policy.validate_password(pw)
    if not ok:
        raise HTTPException(status_code=400, detail=msg)
    pw_hash, salt = _hash_password(pw)
    db.add_admin(user, pw_hash, salt, role="superuser")
    db.log_audit("setup", user, "first administrator created")
    return {"status": "created", "username": user, "role": "superuser",
            "token": _new_session(user, "superuser")}


def _login_source_ip(request: Request) -> str:
    """The source IP for the per-IP login throttle.

    Take the RIGHTMOST X-Forwarded-For hop: the header is client-appendable, so
    anything to the LEFT is whatever the client itself put there — rotate it and
    every guess gets a fresh bucket, or forge a victim's address and grief them.
    The rightmost entry is the one our own infrastructure wrote. Standalone (no
    XFF at all), use the direct peer. Matches the SLOP IdP's _client_ip, so the
    whole platform derives the client the same, spoofing-resistant way.

    That is only sound because the console BFF — the only thing that talks to
    this backend — now OVERWRITES the header with exactly one value it vouches
    for (the gateway-appended browser address behind SLOP, its own socket peer
    standalone). It used to forward the client's header through untouched, which
    made this read attacker-controlled on a standalone install; see
    tests/test_the_login_throttle_cannot_be_dodged_by_a_header.py."""
    xff = (request.headers.get("x-forwarded-for") or "").split(",")[-1].strip()
    if xff:
        return xff
    return request.client.host if request.client else ""


@app.post("/login")
def login(request: Request, body: dict = Body(...)):
    if _sso_only():
        # SLEP has no login of its own here — SLOP is the identity authority and
        # its administration owns every account. Refusing before the password
        # check also means a SLEP-local credential cannot be probed on the
        # published port.
        db.log_audit("login_refused_sso", str(body.get("username") or "").strip(),
                     "local login disabled: SLOP owns identity")
        raise HTTPException(
            status_code=403,
            detail="SLEP has no separate login — sign in at the Sysible Linux "
                   "Operations Platform. Accounts are managed in SLOP Administration.")
    user = str(body.get("username") or "").strip()
    pw = str(body.get("password") or "")
    throttle_key = user or "(empty)"
    ip = _login_source_ip(request)
    ip_key = f"ip:{ip}" if ip else ""

    locked = db.login_throttle_locked_for(throttle_key) or (ip_key and db.login_throttle_locked_for(ip_key))
    if locked:
        db.log_audit("login_throttled", user, f"locked {locked}s (ip={ip})")
        raise HTTPException(status_code=429,
                            detail=f"Too many failed attempts. Try again in about "
                                   f"{max(1, locked // 60)} minute(s).")

    row = db.get_admin(user)
    if row is not None:
        valid = _check_password(pw, row["pw_hash"], row["salt"])
    else:
        # Decoy verify so an unknown username costs the same as a real one.
        _check_password(pw, _DECOY_HASH, _DECOY_SALT)
        valid = False

    if not valid:
        db.login_throttle_record_failure(throttle_key, _LOGIN_WINDOW_S,
                                         _LOGIN_MAX_FAILURES, _LOGIN_LOCKOUT_S)
        if ip_key:
            db.login_throttle_record_failure(ip_key, _LOGIN_WINDOW_S,
                                             _LOGIN_IP_MAX_FAILURES, _LOGIN_LOCKOUT_S)
        db.log_audit("login_failed", user, "invalid username or password")
        raise HTTPException(status_code=401, detail="Invalid username or password.")

    # Transparently upgrade a legacy/under-cost hash now that we hold the plaintext.
    if _needs_rehash(row["pw_hash"]):
        try:
            nh, ns = _hash_password(pw)
            db.set_admin_password(user, nh, ns, must_change=row.get("must_change_password", 0))
        except Exception:
            pass

    db.login_throttle_clear(throttle_key)
    if ip_key:
        db.login_throttle_clear(ip_key)
    role = row.get("role") or "operator"
    db.log_audit("login", user, f"role={role}")
    return {"status": "ok", "username": user, "role": role,
            "token": _new_session(user, role),
            "must_change_password": bool(row.get("must_change_password"))}


@app.post("/logout")
def logout(request: Request):
    db.delete_admin_token(_bearer(request))
    return {"status": "ok"}


@app.get("/me")
def me(request: Request):
    s = _session_or_401(request)
    sysadmin = _is_system_admin(s["role"])
    mine = _org_roles_for_caller(request)
    orgs = []
    for o in db.list_orgs():
        if o["id"] in mine:
            orgs.append({**o, "role": mine[o["id"]]})
    return {"username": s["user"], "role": s.get("role", "operator"),
            "system_admin": sysadmin, "organizations": orgs,
            "tenancy": _tenancy_source(request)}


# ---------------------------------------------------------------- Organizations
def _valid_org_role(r: str) -> str:
    if r not in ("admin", "operator", "viewer"):
        raise HTTPException(status_code=422, detail="role must be admin, operator or viewer")
    return r


@app.get("/organizations")
def organizations(request: Request):
    """Orgs the caller can see (all for a system admin), each with their role."""
    mine = _org_roles_for_caller(request)
    out = []
    for o in db.list_orgs():
        role = mine.get(o["id"])
        if not role:
            continue
        out.append({**o, "role": role,
                    "members": len(db.list_org_members(o["id"])),
                    "teams": len(db.list_teams(o["id"]))})
    return {"organizations": out}


@app.post("/organizations")
def create_organization(request: Request, body: dict = Body(...),
                        user: str = Depends(require_superuser)):
    """Create an organization (system admin only)."""
    name = str(body.get("name") or "").strip()
    if not name:
        raise HTTPException(status_code=422, detail="name is required")
    slug = _slugify(str(body.get("slug") or name))
    if db.get_org_by_slug(slug):
        raise HTTPException(status_code=409, detail="An organization with that slug already exists.")
    oid = db.create_org(name, slug, str(body.get("description") or ""))
    db.log_audit("org_created", user, f"{name} (#{oid})")
    return {"id": oid, "name": name, "slug": slug}


@app.get("/organizations/{oid}")
def organization(oid: int, request: Request):
    role = _effective_org_role(request, oid)
    o = db.get_org(oid)
    if not o or not role:
        raise HTTPException(status_code=404, detail="Organization not found.")
    return {**o, "role": role}


@app.put("/organizations/{oid}")
def update_organization(oid: int, request: Request, body: dict = Body(...)):
    user = _require_org(request, oid, "admin")
    db.update_org(oid, name=body.get("name"), description=body.get("description"))
    db.log_audit("org_updated", user, f"#{oid}")
    return {"ok": True}


@app.delete("/organizations/{oid}")
def delete_organization(oid: int, request: Request, user: str = Depends(require_superuser)):
    o = db.get_org(oid)
    if not o:
        raise HTTPException(status_code=404, detail="Organization not found.")
    if o["slug"] == "default":
        raise HTTPException(status_code=400, detail="The Default organization can't be deleted.")
    db.delete_org(oid)
    db.log_audit("org_deleted", user, f"{o['name']} (#{oid})")
    return {"ok": True}


@app.get("/organizations/{oid}/members")
def org_members(oid: int, request: Request):
    _require_org(request, oid, "viewer")
    return {"members": db.list_org_members(oid)}


@app.post("/organizations/{oid}/members")
def set_org_member(oid: int, request: Request, body: dict = Body(...)):
    actor = _require_org(request, oid, "admin")
    username = str(body.get("username") or "").strip()
    if not username or not db.get_admin(username):
        raise HTTPException(status_code=404, detail="No such user.")
    role = _valid_org_role(str(body.get("role") or "viewer"))
    db.set_org_member(oid, username, role)
    db.log_audit("org_member_set", actor, f"{username}={role} in #{oid}")
    return {"ok": True}


@app.delete("/organizations/{oid}/members/{username}")
def remove_org_member(oid: int, username: str, request: Request):
    actor = _require_org(request, oid, "admin")
    db.remove_org_member(oid, username)
    db.log_audit("org_member_removed", actor, f"{username} from #{oid}")
    return {"ok": True}


# ---------------------------------------------------------------- Teams
@app.get("/organizations/{oid}/teams")
def org_teams(oid: int, request: Request):
    _require_org(request, oid, "viewer")
    return {"teams": [{**t, "members": len(db.list_team_members(t["id"]))}
                      for t in db.list_teams(oid)]}


@app.post("/organizations/{oid}/teams")
def create_org_team(oid: int, request: Request, body: dict = Body(...)):
    actor = _require_org(request, oid, "admin")
    name = str(body.get("name") or "").strip()
    if not name:
        raise HTTPException(status_code=422, detail="name is required")
    role = _valid_org_role(str(body.get("org_role") or "viewer"))
    tid = db.create_team(oid, name, role)
    db.log_audit("team_created", actor, f"{name} ({role}) in #{oid}")
    return {"id": tid, "name": name, "org_role": role}


@app.put("/teams/{tid}")
def update_team_route(tid: int, request: Request, body: dict = Body(...)):
    t = db.get_team(tid)
    if not t:
        raise HTTPException(status_code=404, detail="Team not found.")
    actor = _require_org(request, t["org_id"], "admin")
    role = body.get("org_role")
    if role is not None:
        _valid_org_role(role)
    db.update_team(tid, name=body.get("name"), org_role=role)
    db.log_audit("team_updated", actor, f"#{tid}")
    return {"ok": True}


@app.delete("/teams/{tid}")
def delete_team_route(tid: int, request: Request):
    t = db.get_team(tid)
    if not t:
        raise HTTPException(status_code=404, detail="Team not found.")
    actor = _require_org(request, t["org_id"], "admin")
    db.delete_team(tid)
    db.log_audit("team_deleted", actor, f"{t['name']} (#{tid})")
    return {"ok": True}


@app.get("/teams/{tid}/members")
def team_members(tid: int, request: Request):
    t = db.get_team(tid)
    if not t:
        raise HTTPException(status_code=404, detail="Team not found.")
    _require_org(request, t["org_id"], "viewer")
    return {"members": db.list_team_members(tid)}


@app.post("/teams/{tid}/members")
def add_team_member_route(tid: int, request: Request, body: dict = Body(...)):
    t = db.get_team(tid)
    if not t:
        raise HTTPException(status_code=404, detail="Team not found.")
    actor = _require_org(request, t["org_id"], "admin")
    username = str(body.get("username") or "").strip()
    if not username or not db.get_admin(username):
        raise HTTPException(status_code=404, detail="No such user.")
    db.add_team_member(tid, username)
    db.log_audit("team_member_added", actor, f"{username} to team #{tid}")
    return {"ok": True}


@app.delete("/teams/{tid}/members/{username}")
def remove_team_member_route(tid: int, username: str, request: Request):
    t = db.get_team(tid)
    if not t:
        raise HTTPException(status_code=404, detail="Team not found.")
    actor = _require_org(request, t["org_id"], "admin")
    db.remove_team_member(tid, username)
    db.log_audit("team_member_removed", actor, f"{username} from team #{tid}")
    return {"ok": True}


@app.get("/audit")
def audit(limit: int = 100, since_id: int = 0, user: str = Depends(require_superuser)):
    """Tamper-evident activity/audit feed (superuser). Newest first."""
    return {"entries": db.list_audit(limit=limit, since_id=since_id)}


@app.get("/audit/verify")
def audit_verify(user: str = Depends(require_superuser)):
    """Recompute the audit hash-chain and report whether it's intact."""
    return db.verify_audit_chain()


# ------------------------------------------------------------------ projects
def _slugify(name: str) -> str:
    s = "".join(c.lower() if c.isalnum() else "-" for c in name).strip("-")
    while "--" in s:
        s = s.replace("--", "-")
    return s or "project"


@app.get("/projects")
def projects(request: Request, user: str = Depends(current_user)):
    rows = db.list_projects(_visible_org_ids(request))
    # Flag which projects are Create-Infrastructure projects (and their provider), so
    # the UI can surface the infra lifecycle actions on those rows / in the IDE
    # without a second round-trip per project.
    infra_by_pid = {i["project_id"]: i for i in db.list_infra()}
    for p in rows:
        meta = infra_by_pid.get(p["id"])
        p["is_infra"] = bool(meta)
        p["infra_provider"] = (meta or {}).get("provider") or ""
    return {"projects": rows}


@app.post("/projects")
def create_project(request: Request, body: dict = Body(...), user: str = Depends(current_user)):
    name = str(body.get("name") or "").strip()
    if not name:
        raise HTTPException(status_code=400, detail="Project name is required.")
    # A sub-project inherits its parent's org; a top-level project takes org_id.
    parent_id = body.get("parent_id")
    if parent_id:
        parent = db.get_project(parent_id)
        if not parent:
            raise HTTPException(status_code=404, detail="Parent project not found.")
        org_id = parent.get("org_id") or db.default_org_id()
    else:
        org_id = _coerce_org_id(body.get("org_id"))
    _require_org(request, org_id, "operator")
    base = _slugify(name)
    slug, n = base, 1
    while any(p["slug"] == slug for p in db.list_projects()):   # slug is globally unique
        n += 1
        slug = f"{base}-{n}"
    pid = db.create_project(name, slug, str(body.get("description") or ""),
                            str(body.get("scm_url") or ""), str(body.get("scm_branch") or ""),
                            org_id=org_id, parent_id=parent_id or None)
    # Optionally seed the project by cloning a git repo into its (empty) workdir.
    clone_url = str(body.get("clone_url") or "").strip()
    if clone_url:
        try:
            gitops.clone(pid, clone_url, str(body.get("git_token") or ""))
        except gitops.GitError as e:
            db.delete_project(pid)
            import shutil
            shutil.rmtree(db.project_dir(pid), ignore_errors=True)
            raise HTTPException(status_code=400, detail=f"Clone failed: {e}")
        db.log_audit("project_cloned", user, f"{name} ← {clone_url}")
    return db.get_project(pid)


@app.get("/projects/{pid}")
def get_project(pid: int, request: Request, user: str = Depends(current_user)):
    return _guard_project(request, pid, "viewer")


@app.patch("/projects/{pid}")
def move_project(pid: int, request: Request, body: dict = Body(...), user: str = Depends(current_user)):
    """Re-parent a project (organize it into a folder / sub-project tree).
    parent_id null makes it top-level. The new parent must be in the same org."""
    p = db.get_project(pid)
    if not p:
        raise HTTPException(status_code=404, detail="Project not found.")
    _require_org(request, p.get("org_id") or db.default_org_id(), "operator")
    if "parent_id" in body:
        new_parent = body.get("parent_id")
        if new_parent:
            parent = db.get_project(new_parent)
            if not parent:
                raise HTTPException(status_code=404, detail="Parent project not found.")
            if (parent.get("org_id") or db.default_org_id()) != (p.get("org_id") or db.default_org_id()):
                raise HTTPException(status_code=400, detail="A project can only nest under one in the same organization.")
        try:
            db.set_project_parent(pid, new_parent or None)
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))
        db.log_audit("project_moved", user, f"#{pid} → parent {new_parent or 'top-level'}")
    return db.get_project(pid)


@app.delete("/projects/{pid}")
def delete_project(pid: int, request: Request, user: str = Depends(current_user)):
    _guard_project(request, pid, "operator")
    db.delete_project(pid)
    return {"status": "deleted"}


# ------------------------------------------------------------------ project files (IDE)
def _safe_path(pid: int, rel: str) -> Path:
    """Resolve `rel` inside project `pid`, or refuse.

    Containment itself was already right: resolve() collapses `..` and follows
    symlinks before the check, so neither `../../etc/passwd` nor a symlink
    planted in the project gets out.

    What it did NOT refuse was the project root ITSELF, and every caller trusted
    it. `DELETE /projects/{pid}/file?path=` resolved to the root, delete_path saw
    a directory and called shutil.rmtree on it: the whole working tree, .git and
    its history included, removed -- and answered `200 {"status":"deleted"}`.
    `path=.` and `path=a/..` did the same. db.project_dir() then recreates the
    empty directory on the next request, so the project still appears to exist.
    Total silent data loss from a request that reads like a no-op, available to
    an operator and to any UI bug that sends an empty string.

    No route has a legitimate reason to target the root -- the rest are
    read/write/create/rename of something INSIDE it -- so the root is refused
    here, once, rather than guarded at five call sites.

    The same absence of validation turned three other inputs into unhandled
    500s: `PUT path=.` (IsADirectoryError), rename with an empty `from`
    (OSError EINVAL) and any path containing a NUL byte (ValueError, raised by
    pathlib before the comparison ran).
    """
    root = db.project_dir(pid).resolve()
    rel = rel or ""
    if "\x00" in rel:
        # pathlib raises ValueError on a NUL byte, which escapes as a 500.
        raise HTTPException(status_code=400, detail="Path contains a null byte.")
    try:
        target = (root / rel.lstrip("/")).resolve()
    except (ValueError, OSError):
        raise HTTPException(status_code=400, detail="That path cannot be read.")
    if target == root:
        raise HTTPException(
            status_code=400,
            detail="That is the project directory itself, not a file in it. "
                   "Delete the project from the project list instead.")
    if root not in target.parents:
        raise HTTPException(status_code=400, detail="Path escapes the project directory.")
    return target


def _tree(root: Path):
    """Return a sorted list of {path, type} relative to root (dirs first)."""
    out = []
    for p in sorted(root.rglob("*"), key=lambda x: (str(x.parent), not x.is_dir(), x.name)):
        if any(part in (".git", "__pycache__") for part in p.parts):
            continue
        out.append({"path": str(p.relative_to(root)), "type": "dir" if p.is_dir() else "file"})
    return out


@app.get("/projects/{pid}/files")
def list_files(pid: int, request: Request, user: str = Depends(current_user)):
    _guard_project(request, pid, "viewer")
    return {"files": _tree(db.project_dir(pid).resolve())}


# Directories whose contents are never the operator's own work: version-control
# internals, provider plugins (.terraform alone can be hundreds of megabytes of
# vendored Go binaries), caches and dependency trees. Searching them buries the
# three real hits in ten thousand.
_SEARCH_SKIP_DIRS = {".git", ".terraform", "__pycache__", "node_modules",
                     ".venv", "venv", ".tox", ".mypy_cache", ".pytest_cache",
                     ".ruff_cache", "dist", "build", ".idea", ".vscode"}
# A file this big is generated, vendored or a blob, not something anyone wants to
# read a matching line out of.
_SEARCH_MAX_BYTES = 2 * 1024 * 1024
_SEARCH_MAX_MATCHES = 500
_SEARCH_MAX_LINE = 400          # a minified bundle is one 2MB "line"


@app.get("/projects/{pid}/search")
def search_project(pid: int, request: Request, q: str = Query(...),
                   regex: bool = Query(False), case: bool = Query(False),
                   user: str = Depends(current_user)):
    """Find a string in every file of a project — the IDE's Ctrl-F across the tree.

    Until now the only way to find where a variable was set was to open each file
    and look. The file tree told you what existed; nothing told you what was in it.

    Plain substring by default. `regex` is opt-in because an operator typing a bare
    `.` or `*` into a search box means the character, not the metacharacter, and
    getting every line of every file back is not a search result.

    Binary files, .git, .terraform, node_modules and the other vendored trees are
    skipped: searching them buries three real hits in ten thousand. Results are
    capped and say so, so a one-letter query returns a usable page instead of
    streaming the whole project back."""
    _guard_project(request, pid, "viewer")
    # Strip newlines only: leading and trailing SPACES can be the point of a search
    # (indentation, trailing whitespace). A query that is nothing but whitespace is
    # an empty box, though, and returning every indented line is not a result --
    # regex mode covers a deliberate `\s{3}`.
    q = (q or "").strip("\n")
    if not q.strip():
        raise HTTPException(status_code=400, detail="Nothing to search for.")
    if len(q) > 500:
        raise HTTPException(status_code=400, detail="That search is too long.")
    if regex:
        try:
            pat = re.compile(q, 0 if case else re.IGNORECASE)
        except re.error as e:
            raise HTTPException(status_code=400, detail=f"That regular expression isn't valid: {e}")
    else:
        pat = re.compile(re.escape(q), 0 if case else re.IGNORECASE)

    root = db.project_dir(pid).resolve()
    matches, scanned, skipped = [], 0, 0
    truncated = False
    for p in sorted(root.rglob("*")):
        if truncated:
            break
        if not p.is_file() or p.is_symlink():
            continue
        if any(part in _SEARCH_SKIP_DIRS for part in p.relative_to(root).parts):
            continue
        try:
            if p.stat().st_size > _SEARCH_MAX_BYTES:
                skipped += 1
                continue
            text = p.read_text()
        except (OSError, UnicodeDecodeError):
            skipped += 1          # binary, unreadable, or vanished mid-walk
            continue
        scanned += 1
        rel = str(p.relative_to(root))
        for n, line in enumerate(text.splitlines(), 1):
            m = pat.search(line)
            if not m:
                continue
            if len(matches) >= _SEARCH_MAX_MATCHES:
                truncated = True
                break
            # Keep the line short enough to render, but keep the MATCH in view: a
            # hit at column 900 of a long line must not be cut off the right edge.
            start = 0
            if len(line) > _SEARCH_MAX_LINE and m.start() > _SEARCH_MAX_LINE // 2:
                start = m.start() - _SEARCH_MAX_LINE // 2
            matches.append({"path": rel, "line": n,
                            "text": line[start:start + _SEARCH_MAX_LINE],
                            "col": m.start() - start, "len": max(1, m.end() - m.start()),
                            "clipped": start > 0})
    return {"query": q, "regex": bool(regex), "case": bool(case),
            "matches": matches, "files_searched": scanned, "files_skipped": skipped,
            "truncated": truncated,
            "files_with_matches": len({m["path"] for m in matches})}


@app.get("/projects/{pid}/file")
def read_file(pid: int, request: Request, path: str = Query(...), user: str = Depends(current_user)):
    _guard_project(request, pid, "viewer")
    target = _safe_path(pid, path)
    if not target.is_file():
        raise HTTPException(status_code=404, detail="File not found.")
    try:
        return {"path": path, "content": target.read_text()}
    except UnicodeDecodeError:
        raise HTTPException(status_code=415, detail="Not a text file.")


@app.put("/projects/{pid}/file")
def write_file(pid: int, request: Request, body: dict = Body(...), user: str = Depends(current_user)):
    _guard_project(request, pid, "operator")
    path = str(body.get("path") or "").strip()
    if not path:
        raise HTTPException(status_code=400, detail="path is required.")
    target = _safe_path(pid, path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(body.get("content") or "")
    db.touch_project(pid)
    return {"status": "saved", "path": path}


@app.post("/projects/{pid}/file")
def create_path(pid: int, request: Request, body: dict = Body(...), user: str = Depends(current_user)):
    """Create a file or a directory (type=dir). An optional `content` seeds a new
    file with starter text (e.g. a Terraform / Ansible template) — only
    applied when the file doesn't already exist, so it never clobbers."""
    _guard_project(request, pid, "operator")
    path = str(body.get("path") or "").strip()
    if not path:
        raise HTTPException(status_code=400, detail="path is required.")
    target = _safe_path(pid, path)
    if body.get("type") == "dir":
        target.mkdir(parents=True, exist_ok=True)
    else:
        target.parent.mkdir(parents=True, exist_ok=True)
        if not target.exists():
            target.write_text(str(body.get("content") or ""))
    db.touch_project(pid)
    return {"status": "created", "path": path}


# ------------------------------------------------------------------ ansible.cfg
# A project's configuration is a real ansible.cfg on disk (git-committable, read
# by ansible-playbook at run time). These give the console a first-class handle
# on it — create from a SLEP-tuned template, read, and validate-on-save.
@app.get("/projects/{pid}/config")
def get_config(pid: int, request: Request, user: str = Depends(current_user)):
    _guard_project(request, pid, "viewer")
    return projcfg.read(pid)


@app.post("/projects/{pid}/config/default")
def create_default_config(pid: int, request: Request, user: str = Depends(current_user)):
    """Create ansible.cfg from the starter template if it doesn't exist yet."""
    _guard_project(request, pid, "operator")
    db.log_audit("config_default", user, f"project:{pid}")
    return projcfg.ensure_default(pid)


@app.put("/projects/{pid}/config")
def put_config(pid: int, request: Request, body: dict = Body(...), user: str = Depends(current_user)):
    _guard_project(request, pid, "operator")
    try:
        return projcfg.write(pid, str(body.get("content") or ""))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=f"Invalid ansible.cfg: {e}")


# ------------------------------------------------------------------ git ops
def _git(fn):
    try:
        return fn()
    except gitops.GitError as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.get("/projects/{pid}/git/status")
def git_status(pid: int, request: Request, user: str = Depends(current_user)):
    _guard_project(request, pid, "viewer")
    return _git(lambda: gitops.status(pid))


@app.post("/projects/{pid}/git/init")
def git_init(pid: int, request: Request, user: str = Depends(current_user)):
    _guard_project(request, pid, "operator")
    db.log_audit("git_init", user, f"project:{pid}")
    return _git(lambda: gitops.init(pid))


@app.post("/projects/{pid}/git/commit")
def git_commit(pid: int, request: Request, body: dict = Body(...), user: str = Depends(current_user)):
    _guard_project(request, pid, "operator")
    paths = body.get("paths")
    return _git(lambda: gitops.commit(pid, str(body.get("message") or ""),
                                      paths=list(paths) if isinstance(paths, list) else None))


@app.get("/projects/{pid}/git/log")
def git_log(pid: int, request: Request, user: str = Depends(current_user)):
    _guard_project(request, pid, "viewer")
    return {"commits": _git(lambda: gitops.log(pid))}


@app.get("/projects/{pid}/git/diff", response_class=PlainTextResponse)
def git_diff(pid: int, request: Request, path: str | None = None, staged: bool = False, user: str = Depends(current_user)):
    _guard_project(request, pid, "viewer")
    return PlainTextResponse(_git(lambda: gitops.diff(pid, path=path, staged=staged)))


@app.get("/projects/{pid}/git/branches")
def git_branches(pid: int, request: Request, user: str = Depends(current_user)):
    _guard_project(request, pid, "viewer")
    return {"branches": _git(lambda: gitops.branches(pid))}


@app.post("/projects/{pid}/git/checkout")
def git_checkout(pid: int, request: Request, body: dict = Body(...), user: str = Depends(current_user)):
    _guard_project(request, pid, "operator")
    return _git(lambda: gitops.checkout(pid, str(body.get("branch") or ""), create=bool(body.get("create"))))


@app.post("/projects/{pid}/git/remote")
def git_remote(pid: int, request: Request, body: dict = Body(...), user: str = Depends(current_user)):
    """Set the remote URL and (optionally) an encrypted push/pull token."""
    _guard_project(request, pid, "operator")
    if "url" in body:
        gitops.set_remote(pid, str(body.get("url") or ""))
    if "token" in body:
        tok = str(body.get("token") or "")
        db.set_project_scm(pid, git_token=vault.encrypt(tok) if tok else "")
    return _git(lambda: gitops.status(pid))


@app.post("/projects/{pid}/git/push")
def git_push(pid: int, request: Request, user: str = Depends(current_user)):
    _guard_project(request, pid, "operator")
    db.log_audit("git_push", user, f"project:{pid}")
    return _git(lambda: gitops.push(pid))


@app.post("/projects/{pid}/git/pull")
def git_pull(pid: int, request: Request, user: str = Depends(current_user)):
    _guard_project(request, pid, "operator")
    db.log_audit("git_pull", user, f"project:{pid}")
    return _git(lambda: gitops.pull(pid))


@app.post("/projects/{pid}/file/rename")
def rename_path(pid: int, request: Request, body: dict = Body(...), user: str = Depends(current_user)):
    """Rename/move a file or directory within the project (both paths are
    confined to the project dir by _safe_path)."""
    _guard_project(request, pid, "operator")
    src = _safe_path(pid, str(body.get("from") or "").strip())
    dst = _safe_path(pid, str(body.get("to") or "").strip())
    if not str(body.get("to") or "").strip():
        raise HTTPException(status_code=400, detail="A new name is required.")
    if not src.exists():
        raise HTTPException(status_code=404, detail="File not found.")
    if dst.exists():
        raise HTTPException(status_code=409, detail="A file with that name already exists.")
    dst.parent.mkdir(parents=True, exist_ok=True)
    src.rename(dst)
    db.touch_project(pid)
    return {"status": "renamed", "path": str(body.get("to")).strip()}


@app.delete("/projects/{pid}/file")
def delete_path(pid: int, request: Request, path: str = Query(...), user: str = Depends(current_user)):
    import shutil
    _guard_project(request, pid, "operator")
    target = _safe_path(pid, path)
    if target.is_dir():
        shutil.rmtree(target, ignore_errors=True)
    elif target.exists():
        target.unlink()
    db.touch_project(pid)
    return {"status": "deleted", "path": path}


# ------------------------------------------------------------------ credentials
@app.get("/credentials")
def credentials(request: Request, user: str = Depends(current_user)):
    return {"credentials": db.list_credentials(org_ids=_visible_org_ids(request))}


@app.post("/credentials")
def create_credential(request: Request, body: dict = Body(...), user: str = Depends(current_user)):
    name = str(body.get("name") or "").strip()
    if not name:
        raise HTTPException(status_code=400, detail="Credential name is required.")
    uname = str(body.get("username") or "").strip()
    if uname and not _valid_user(uname):
        # The username becomes an ssh `user@host` target and an inventory ansible_user;
        # a leading '-' or a shell metacharacter would be an option/injection vector.
        raise HTTPException(status_code=400, detail="Invalid username — use letters, digits, . _ - (no spaces or leading '-').")
    org_id = _coerce_org_id(body.get("org_id"))
    _require_org(request, org_id, "operator")
    # The SSH key / cloud secret and the sudo/become password are encrypted at rest
    # by the db layer — pass them as plaintext.
    cid = db.create_credential(
        name, kind=str(body.get("kind") or "ssh"),
        username=uname, secret=str(body.get("secret") or ""),
        become_secret=str(body.get("become_password") or ""), org_id=org_id,
    )
    return db.get_credential(cid)


@app.patch("/credentials/{cid}")
def update_credential(cid: int, request: Request, body: dict = Body(...), user: str = Depends(current_user)):
    """Set or clear a credential's sudo/become password (encrypted at rest). Lets
    the auto-created 'SLEP managed key' carry the sudo password for `become` tasks."""
    cred = db.get_credential(cid)
    if not cred:
        raise HTTPException(status_code=404, detail="Credential not found.")
    _guard_object_org(request, cred.get("org_id"), "operator")
    if "become_password" in body:
        db.set_credential_become(cid, str(body.get("become_password") or ""))   # encrypted at rest by db
    return db.get_credential(cid)


@app.delete("/credentials/{cid}")
def delete_credential(cid: int, request: Request, user: str = Depends(current_user)):
    cred = db.get_credential(cid)
    if not cred:
        raise HTTPException(status_code=404, detail="Credential not found.")
    _guard_object_org(request, cred.get("org_id"), "operator")
    db.delete_credential(cid)
    return {"status": "deleted"}


# ------------------------------------------------------------------ vault (secrets)
@app.get("/vault")
def vault_list(request: Request, user: str = Depends(require_operator)):
    """Secret names only — values are encrypted and never returned. Scoped to the
    caller's orgs so one tenant can't enumerate another's secret names."""
    return {"secrets": db.list_secrets(_visible_org_ids(request))}


@app.post("/vault")
def vault_set(request: Request, body: dict = Body(...), user: str = Depends(require_operator)):
    """Create or replace a secret. `name` is referenced from playbooks as
    {{ vault.NAME }}; the value is encrypted at rest and never returned."""
    name = str(body.get("name") or "").strip()
    value = body.get("value")
    if not name:
        raise HTTPException(status_code=400, detail="Secret name is required.")
    if value is None or value == "":
        raise HTTPException(status_code=400, detail="Secret value is required.")
    # Ansible var names: letters/digits/underscore, not starting with a digit.
    if not re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", name):
        raise HTTPException(status_code=400,
                            detail="Name must be a valid variable: letters/digits/underscore, no leading digit.")
    org_id = _coerce_org_id(body.get("org_id"))
    _require_org(request, org_id, "operator")
    # Secret identity is ORG-SCOPED (UNIQUE(org_id, name)): the upsert matches on
    # (org_id, name) and only ever writes a row in `org_id`, where the caller was just
    # verified operator. A same-named secret in ANOTHER org is a separate row and is
    # never touched — so a viewer/outsider can't poison another tenant's value by name
    # (the earlier upsert-by-name + viewer-role bypass). No cross-org name enumeration.
    sid = db.upsert_secret(name, vault.encrypt(str(value)), org_id=org_id)
    return {"status": "ok", "id": sid, "name": name}


@app.delete("/vault/{sid}")
def vault_delete(sid: int, request: Request, user: str = Depends(require_operator)):
    org_id = db.get_secret_org(sid)
    if org_id:
        _require_org(request, org_id, "operator")
    db.delete_secret(sid)
    return {"status": "deleted"}


# ------------------------------------------------------------------ jump hosts
@app.get("/jump-hosts")
def jump_hosts_list(request: Request, user: str = Depends(current_user)):
    """Reusable SSH jump hosts (bastions), scoped to the caller's orgs. Each carries a
    `bastion` (user@host[:port]) and `prepared` (epoch the managed key was installed)."""
    return {"jump_hosts": db.list_jump_hosts(_visible_org_ids(request))}


@app.post("/jump-hosts")
def jump_hosts_create(request: Request, body: dict = Body(...), user: str = Depends(require_operator)):
    """Define a named jump host. host/user are validated to the same safe charset as a
    project bastion (they end up in an ssh ProxyCommand)."""
    name = str(body.get("name") or "").strip()
    host = str(body.get("host") or "").strip()
    ssh_user = str(body.get("username") or "root").strip() or "root"
    port = body.get("port") or 22
    if not name:
        raise HTTPException(status_code=400, detail="A name is required.")
    if not _valid_host(host):
        raise HTTPException(status_code=400, detail="Invalid host — a hostname, IPv4, or [IPv6], no spaces or special characters.")
    if not _valid_user(ssh_user):
        raise HTTPException(status_code=400, detail="Invalid username — letters, digits, . _ - (no leading '-').")
    try:
        port = int(port)
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="Port must be a number.")
    if not (0 < port <= 65535):
        raise HTTPException(status_code=400, detail="Port must be 1–65535.")
    org_id = _coerce_org_id(body.get("org_id"))
    _require_org(request, org_id, "operator")
    jid = db.create_jump_host(name, host, ssh_user, port, org_id=org_id)
    db.log_audit("jump_host_created", user, f"#{jid} {ssh_user}@{host}:{port}")
    return db.get_jump_host(jid)


@app.delete("/jump-hosts/{jid}")
def jump_hosts_delete(jid: int, request: Request, user: str = Depends(require_operator)):
    jh = db.get_jump_host(jid)
    if not jh:
        raise HTTPException(status_code=404, detail="Jump host not found.")
    _guard_object_org(request, jh.get("org_id"), "operator")
    db.delete_jump_host(jid)
    return {"status": "deleted"}


@app.post("/jump-hosts/{jid}/prepare")
def jump_hosts_prepare(jid: int, request: Request, body: dict = Body(default={}), user: str = Depends(require_operator)):
    """Install SLEP's managed key on this jump host with a one-time password, so runs
    hop through it with the key. Reuses the hypervisor-key install; marks the jump host
    prepared on success."""
    jh = db.get_jump_host(jid)
    if not jh:
        raise HTTPException(status_code=404, detail="Jump host not found.")
    _guard_object_org(request, jh.get("org_id"), "operator")
    result = infra_install_hypervisor_key(
        body={"host": jh["host"], "user": jh["username"], "port": str(jh["port"]),
              "password": str((body or {}).get("password") or "")}, user=user)
    if isinstance(result, dict) and result.get("ok"):
        db.set_jump_host_prepared(jid)
    return result


# ------------------------------------------------------------------ hypervisors
# A hypervisor is a HOST. It was only ever configurable from inside the
# Build-infrastructure wizard -- pick the libvirt provider, then pick "Remote KVM
# host over SSH", and only then did the buttons that install libvirt, fix the
# storage permissions and explain a failed boot appear. Nothing in the rail said
# hypervisors existed, so "I don't see a hypervisor option" is what an operator
# with four KVM hosts actually reports, and every project re-typed the same host,
# user and URI by hand.
def _hv_or_404(request: Request, hid: int, level: str = "operator"):
    hv = db.get_hypervisor(hid)
    if not hv:
        raise HTTPException(status_code=404, detail="Hypervisor not found.")
    _guard_object_org(request, hv.get("org_id"), level)
    return hv


@app.get("/hypervisors")
def hypervisors_list(request: Request, user: str = Depends(current_user)):
    """The KVM hosts this platform knows, scoped to the caller's organizations."""
    return {"hypervisors": db.list_hypervisors(_visible_org_ids(request))}


def _vault_name_for_hypervisor(request: Request, hv_name: str, org_id,
                               current: str) -> str:
    """A free, valid Ansible variable name to file this host's sudo password under.

    Derived from the hypervisor's own name so the operator can find it again
    under Secrets without being told what it was called. `sysible-virt` becomes
    `sudo_sysible_virt`.

    It never OVERWRITES someone else's secret: a name already in use gets a
    numeric suffix, unless the one in use is this very hypervisor's own, which is
    the ordinary case of changing a password and must replace it.
    """
    slug = re.sub(r"[^A-Za-z0-9]+", "_", hv_name or "").strip("_").lower()
    slug = slug or "hypervisor"
    if slug[0].isdigit():
        slug = "h_" + slug
    base = ("sudo_" + slug)[:48]
    taken = {sec["name"] for sec in db.list_secrets(_visible_org_ids(request))}
    if base not in taken or base == _secret_ref_name(current or ""):
        return base
    for n in range(2, 200):
        if f"{base}_{n}" not in taken:
            return f"{base}_{n}"
    raise HTTPException(status_code=400,
                        detail="Could not find a free name under Secrets for this "
                               "host's sudo password. Tidy up the sudo_* secrets, "
                               "or name one here yourself as secrets.NAME.")


def _validate_sudo_secret(request: Request, value, hv_name: str = "",
                          org_id=None, current: str = "") -> str:
    """What gets stored in the hypervisor's `sudo_secret` column: always a
    POINTER, `secrets.NAME`, whichever of the two things the operator typed.

    Originally this REFUSED a typed password outright, to stop the hypervisor
    record becoming a store of SSH passwords. The record still never holds one --
    but refusing was the wrong way to get there, and the form said so to its own
    operator:

        "This says optional but requires a secret name. Plaintext password
         should be able to be used"

    which is exactly right. The field was labelled optional and then rejected
    everything except one spelling, and the remedy was to leave the dialog, go to
    Secrets, add it there, come back, and type its name.

    So a typed password is now accepted and PUT WHERE PASSWORDS GO: encrypted
    into Secrets under a name derived from this host, with the reference saved on
    the record. The property that mattered is kept -- nothing in the hypervisors
    table is a password, and the value is encrypted at rest with the same key as
    every other secret -- and the operator simply types a password into a field
    that asks for one.

    A `secrets.NAME` reference still works and is still stored as given; nothing
    is created for it.

    Either way needs the system admin role: the same authority
    _hypervisor_ssh_target demands to USE a stored secret in a request. Letting
    an operator save what they could not use would just be a confusing 403 later.
    """
    raw = infra._one_line(str(value or "")).strip()
    if not raw:
        return ""                       # clearing it is always allowed
    if not _is_system_admin(_session_or_401(request)["role"]):
        raise HTTPException(
            status_code=403,
            detail="Only a system administrator may attach a sudo password to a hypervisor.")
    if _secret_ref_name(raw):
        return raw
    # A PASSWORD, not a reference. File it under Secrets and keep the pointer.
    _require_org(request, org_id, "operator")
    name = _vault_name_for_hypervisor(request, hv_name, org_id, current)
    db.upsert_secret(name, vault.encrypt(raw), org_id=org_id)
    db.log_audit("hypervisor_sudo_secret_saved",
                 _session_or_401(request).get("user") or "",
                 f"{hv_name or 'hypervisor'} -> secrets.{name}")
    return f"secrets.{name}"


@app.post("/hypervisors")
def hypervisors_create(request: Request, body: dict = Body(...),
                       user: str = Depends(require_operator)):
    """Save a hypervisor. The URI is validated by the same allow-list that guards
    every `virsh -c` call, because this one is stored and handed to virsh later --
    by which time nobody is looking at the form it came from."""
    name = str(body.get("name") or "").strip()
    if not name:
        raise HTTPException(status_code=400, detail="A name is required.")
    uri = _validate_libvirt_uri(body.get("uri"))
    host = str(body.get("host") or "").strip()
    ssh_user = str(body.get("username") or "root").strip() or "root"
    port = body.get("port") or 22
    # host is optional: qemu:///system is the SLEP host itself and has no SSH target.
    # The specific reason, not the generic one: "Invalid host" over a doubled dot
    # tells the operator nothing they can act on, and this is the field where the
    # typo is actually visible.
    if host and _host_problem(host):
        raise HTTPException(status_code=400, detail=_host_problem(host))
    if not _valid_user(ssh_user):
        raise HTTPException(status_code=400,
                            detail="Invalid username — letters, digits, . _ - (no leading '-').")
    try:
        port = int(port)
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="Port must be a number.")
    if not (0 < port <= 65535):
        raise HTTPException(status_code=400, detail="Port must be 1–65535.")
    org_id = _coerce_org_id(body.get("org_id"))
    _require_org(request, org_id, "operator")
    hid = db.create_hypervisor(
        name, uri, host=host, username=ssh_user, port=port,
        network=infra._one_line(str(body.get("network") or "default")).strip() or "default",
        pool=infra._one_line(str(body.get("pool") or "default")).strip() or "default",
        sudo_secret=_validate_sudo_secret(request, body.get("sudo_secret"),
                                          hv_name=name, org_id=org_id),
        org_id=org_id)
    db.log_audit("hypervisor_created", user, f"#{hid} {name} {uri}")
    return db.get_hypervisor(hid)


@app.patch("/hypervisors/{hid}")
def hypervisors_update(hid: int, request: Request, body: dict = Body(...),
                       user: str = Depends(require_operator)):
    _hv_or_404(request, hid)
    fields = {}
    if "name" in body:
        name = str(body.get("name") or "").strip()
        if not name:
            raise HTTPException(status_code=400, detail="A name is required.")
        fields["name"] = name
    if "uri" in body:
        fields["uri"] = _validate_libvirt_uri(body.get("uri"))
    if "host" in body:
        host = str(body.get("host") or "").strip()
        if host and _host_problem(host):
            raise HTTPException(status_code=400, detail=_host_problem(host))
        fields["host"] = host
    if "username" in body:
        ssh_user = str(body.get("username") or "root").strip() or "root"
        if not _valid_user(ssh_user):
            raise HTTPException(status_code=400, detail="Invalid username.")
        fields["username"] = ssh_user
    if "port" in body:
        try:
            port = int(body.get("port") or 22)
        except (TypeError, ValueError):
            raise HTTPException(status_code=400, detail="Port must be a number.")
        if not (0 < port <= 65535):
            raise HTTPException(status_code=400, detail="Port must be 1–65535.")
        fields["port"] = port
    for key in ("network", "pool"):
        if key in body:
            fields[key] = infra._one_line(str(body.get(key) or "default")).strip() or "default"
    if "sudo_secret" in body:
        _cur = _hv_or_404(request, hid)
        fields["sudo_secret"] = _validate_sudo_secret(
            request, body.get("sudo_secret"),
            hv_name=fields.get("name") or _cur.get("name") or "",
            org_id=_cur.get("org_id"),
            # The name already in use by THIS host, so changing its password
            # replaces that secret instead of leaving sudo_x_2, _3, _4 behind.
            current=_cur.get("sudo_secret") or "")
    if "org_id" in body:
        org_id = _coerce_org_id(body.get("org_id"))
        _require_org(request, org_id, "operator")
        fields["org_id"] = org_id
    db.update_hypervisor(hid, **fields)
    db.log_audit("hypervisor_updated", user, f"#{hid} {','.join(sorted(fields))}")
    return db.get_hypervisor(hid)


@app.delete("/hypervisors/{hid}")
def hypervisors_delete(hid: int, request: Request, user: str = Depends(require_operator)):
    """Forget a hypervisor. Nothing on the host is touched and no project changes:
    a project's URI is baked into its own variables.tf, so an apply keeps working
    against a host that is no longer listed here."""
    hv = _hv_or_404(request, hid)
    db.delete_hypervisor(hid)
    db.log_audit("hypervisor_deleted", user, f"#{hid} {hv.get('name')}")
    return {"status": "deleted"}


# ------------------------------------------------------------------ users (RBAC admin)
@app.get("/users")
def users_list(user: str = Depends(require_superuser)):
    return {"users": db.list_admins(), "roles": sorted(ROLES, key=lambda r: ROLE_RANK[r])}


@app.post("/users")
def users_create(body: dict = Body(...), acting: str = Depends(require_superuser)):
    name = str(body.get("username") or "").strip()
    pw = str(body.get("password") or "")
    role = str(body.get("role") or "operator")
    if not name:
        raise HTTPException(status_code=400, detail="Username is required.")
    if role not in ROLES:
        raise HTTPException(status_code=400, detail=f"Role must be one of: {', '.join(ROLES)}.")
    ok, msg = policy.validate_password(pw)
    if not ok:
        raise HTTPException(status_code=400, detail=msg)
    if db.get_admin(name):
        raise HTTPException(status_code=409, detail="That username already exists.")
    pw_hash, salt = _hash_password(pw)
    db.add_admin(name, pw_hash, salt, role=role)
    # Enroll the new user in the Default org with the org-role matching their
    # system role, so a fresh operator/viewer can work immediately (a superuser
    # is a system admin and sees every org regardless).
    org_role = "admin" if role == "superuser" else ("viewer" if role == "viewer" else "operator")
    db.set_org_member(db.default_org_id(), name, org_role)
    db.log_audit("user_created", acting, f"{name} (role={role})")
    return {"status": "created", "username": name, "role": role}


@app.patch("/users/{username}")
def users_update(username: str, body: dict = Body(...), acting: str = Depends(require_superuser)):
    """Change a user's role and/or reset their password. Guards against removing
    the last superuser."""
    row = db.get_admin(username)
    if not row:
        raise HTTPException(status_code=404, detail="User not found.")
    if "role" in body:
        role = str(body.get("role") or "")
        if role not in ROLES:
            raise HTTPException(status_code=400, detail=f"Role must be one of: {', '.join(ROLES)}.")
        if row.get("role") == "superuser" and role != "superuser" and db.count_superusers() <= 1:
            raise HTTPException(status_code=400, detail="Can't demote the last superuser.")
        if role != row.get("role"):
            db.set_admin_role(username, role)
            # Live sessions carry the old role — drop them so the change is immediate.
            db.delete_admin_tokens_for_user(username)
            db.log_audit("user_role_changed", acting, f"{username}: {row.get('role')} -> {role}")
    if body.get("password"):
        pw = str(body.get("password"))
        ok, msg = policy.validate_password(pw)
        if not ok:
            raise HTTPException(status_code=400, detail=msg)
        pw_hash, salt = _hash_password(pw)
        db.set_admin_password(username, pw_hash, salt)
        # A password reset revokes existing sessions (forces re-auth).
        db.delete_admin_tokens_for_user(username)
        db.log_audit("user_password_reset", acting, username)
    r = db.get_admin(username)
    return {"status": "ok", "username": r["username"], "role": r.get("role")}


@app.delete("/users/{username}")
def users_delete(username: str, acting: str = Depends(require_superuser)):
    row = db.get_admin(username)
    if not row:
        raise HTTPException(status_code=404, detail="User not found.")
    if username == acting:
        raise HTTPException(status_code=400, detail="You can't delete your own account.")
    if row.get("role") == "superuser" and db.count_superusers() <= 1:
        raise HTTPException(status_code=400, detail="Can't delete the last superuser.")
    db.delete_admin(username)
    db.delete_admin_tokens_for_user(username)
    db.log_audit("user_deleted", acting, username)
    return {"status": "deleted"}


# ------------------------------------------------------------------ inventories & hosts
@app.get("/inventories")
def inventories(request: Request, project_id: int | None = None, user: str = Depends(current_user)):
    return {"inventories": db.list_inventories(project_id, org_ids=_visible_org_ids(request))}


# A host is a hostname, an IPv4, or a bracketed IPv6. A user is a Unix/SSH login
# name. These charsets deliberately exclude spaces, quotes, newlines, and every shell
# metacharacter ($ ` ; | & ( ) < > \ etc.) and forbid a leading '-' — so a value that
# reaches an ssh argument, an ssh ProxyCommand string (which ssh re-tokenises through
# /bin/sh) or an INI inventory line can never inject an
# option or a command. Validation happens at the INPUT boundary; renderers re-check.
_RE_HOST = re.compile(r"^(?:\[[0-9A-Fa-f:]+\]|[A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?)\Z")
_RE_USER = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9._-]*\Z")
# Bare IPv6, unbracketed: at least one ':' and nothing but hex and colons. Used to
# tell "that is an IPv6 address written without brackets" from "that is nonsense",
# which are different messages and, for the SSH path, different outcomes.
_RE_IPV6_BARE = re.compile(r"^[0-9A-Fa-f:]*:[0-9A-Fa-f:]*\Z")


def _host_problem(s: str, allow_bare_ipv6: bool = False) -> str:
    """'' if this address is usable, else why not -- in words that name the typo.

    ONE RULE, ONE PLACE. The charset check accepts "172..16.100.138": it starts
    alphanumeric, ends alphanumeric, and dots are legal in between. So a slipped
    keystroke was a valid address to every validator here, it SAVED, and every
    action against the record then failed with

        ssh: Could not resolve hostname 172..16.100.138: Name or service not known

    which reads as DNS being broken rather than as a typo. Reported twice: once as
    the error not clearing when the IP was corrected, and again as "there's no way
    to put in a password" -- the operator reaching for a credential because
    nothing on screen said the address was the problem. The first fix added the
    empty-label rule to the SSH-action validator ONLY, so the record could still
    be saved with an address no action could ever use.

    THE ONE PLACE THE TWO CALLERS LEGITIMATELY DIFFER is bare IPv6.
    `ssh 2001:db8::1` is valid and the action endpoints hand the host straight to
    ssh, so they pass allow_bare_ipv6=True. The SAVE path embeds it in
    qemu+ssh://HOST/system, where a bare IPv6 cannot be told from a host:port --
    which is what brackets are for -- so it keeps requiring [2001:db8::1].
    Collapsing that difference away was wrong, and this says so rather than
    quietly tightening the action path.
    """
    if not s:
        return "A host is required."
    # EMPTY LABELS FIRST. _RE_HOST rejects a leading or trailing dot too, but with
    # the generic message -- and "Invalid host" over a stray dot tells the operator
    # nothing they can act on. The specific reason has to win.
    if ".." in s or s.startswith(".") or s.endswith("."):
        return (f"{s} is not a usable address — it has an empty part "
                f"(a doubled or stray dot). Check it for a typo.")
    if _RE_IPV6_BARE.fullmatch(s):
        if allow_bare_ipv6:
            return ""
        return (f"Write an IPv6 address in brackets — [{s}] — so it can go into a "
                f"connection URI without being read as host:port.")
    if s.startswith("-") or not _RE_HOST.fullmatch(s):
        return "Invalid host — a hostname, IPv4, or [IPv6], no spaces."
    # All digits and dots means an IPv4 address was intended: no host name can end
    # in an all-numeric label.
    if re.fullmatch(r"[0-9.]+", s):
        parts = s.split(".")
        if len(parts) != 4 or any(not p.isdigit() or int(p) > 255 for p in parts):
            return (f"{s} is not a valid IP address. An IPv4 address is four "
                    f"numbers from 0 to 255, separated by single dots.")
    return ""


def _valid_host(s: str) -> bool:
    return not _host_problem(s)


def _valid_user(s: str) -> bool:
    return bool(s) and not s.startswith("-") and bool(_RE_USER.fullmatch(s))


def _validate_base_image_url(url: str) -> None:
    """A libvirt base_image is fetched by Terraform (the libvirt provider) on the SLEP
    host at apply time — from a URL, or a path relative to the project. Block the two
    ways that turns into host-file disclosure or SSRF: an absolute/traversal LOCAL path
    (e.g. /data/vault.key, ../x), and any non-http(s) scheme or an http(s) URL that
    resolves to a loopback/link-local/metadata address. A bare relative name (a pool
    image like jammy.qcow2) is left alone."""
    import ipaddress
    import socket
    from urllib.parse import urlparse
    s = (url or "").strip()
    if "://" not in s:
        # A local/relative reference — block absolute paths and traversal, which the
        # provider would read straight off the SLEP host's filesystem.
        if s.startswith("/") or ".." in s.split("/"):
            raise HTTPException(status_code=400,
                                detail="Base image must be an http(s) URL or a pool image name, not a local file path.")
        return
    u = urlparse(s)
    if u.scheme not in ("http", "https"):
        raise HTTPException(status_code=400,
                            detail="Base image must be an http(s) URL (file:// and other schemes are not allowed).")
    host = u.hostname or ""
    if not host:
        raise HTTPException(status_code=400, detail="Invalid base image URL.")
    try:
        infos = socket.getaddrinfo(host, None)
    except socket.gaierror:
        return  # let terraform surface the DNS error
    for info in infos:
        try:
            ip = ipaddress.ip_address(info[4][0])
        except ValueError:
            continue
        if ip.is_loopback or ip.is_link_local or ip.is_unspecified or ip.is_multicast or ip.is_reserved:
            raise HTTPException(status_code=400,
                                detail=f"Refusing a base image URL that resolves to {ip} (loopback/link-local/metadata).")


def _hypervisor_arch(uri: str) -> str:
    """The machine architecture a libvirt hypervisor actually runs, via nodeinfo.

    NOT platform.machine(). SLEP drives remote hypervisors over qemu+ssh:// and
    qemu+tls://, so the SLEP host's own architecture says nothing at all about
    where the VM will run -- the whole point of asking is that the two differ.

    Read-only, short timeout, and returns "" for every kind of don't-know:
    virsh not installed, host unreachable, output in an unexpected shape.
    Callers MUST treat "" as unknown and let the operator through, because a
    hypervisor that merely cannot be probed right now is not a hypervisor that
    is known to be wrong.
    """
    import re
    import shutil
    if not uri or not shutil.which("virsh"):
        return ""
    try:
        p = subprocess.run(["virsh", "-c", keydist.libvirt_uri(uri), "--readonly", "nodeinfo"],
                           capture_output=True, text=True, timeout=20)
    except Exception:  # noqa: BLE001 — unreachable/timed out is "unknown", not an error
        return ""
    if p.returncode != 0:
        return ""
    m = re.search(r"^CPU model:\s*(\S+)", p.stdout, re.M)
    return infra.normalize_arch(m.group(1) if m else "")


def _reject_mismatched_image_arch(options: dict) -> None:
    """Refuse a cloud image built for a different machine than the hypervisor.

    A cloud image is a disk image for ONE architecture. Handing an x86_64 image
    to an aarch64 hypervisor (or the reverse) produces a domain that is created,
    starts, and then simply never boots: no console output, no installer, no
    error from the download, and nothing anywhere that names the architecture.
    It looks exactly like a broken image or a bad network.

    Nothing checked this before. The catalog offered was x86_64-only while the
    hypervisor URI -- which is what says where the VM runs, and may be a remote
    machine of any architecture -- was never consulted.

    Fails closed only on a mismatch it is SURE of: both the image URL and the
    hypervisor have to state an architecture, and they have to disagree. An
    unprobeable hypervisor or a URL with no arch token in it is allowed
    through, so this cannot break a working setup.
    """
    uri = str(options.get("uri") or "").strip()
    if not uri:
        return
    urls = [str(options.get("base_image") or "").strip()]
    if isinstance(options.get("groups"), list):
        urls += [str((g or {}).get("base_image") or "").strip() for g in options["groups"]]
    wanted = {infra.image_arch(u) for u in urls if u}
    wanted.discard("")
    if not wanted:
        return                      # no image states an arch; nothing to contradict
    host = _hypervisor_arch(uri)
    if not host:
        return                      # cannot be probed, so not known to be wrong
    bad = sorted(a for a in wanted if a != host)
    if not bad:
        return                      # every stated arch matches the hypervisor
    raise HTTPException(
        status_code=400,
        detail=(f"The hypervisor at {uri} is {host}, but "
                f"{'an image' if len(bad) == 1 else 'images'} built for "
                f"{', '.join(bad)} {'was' if len(bad) == 1 else 'were'} chosen. "
                f"A {bad[0]} disk image cannot boot on {host}: the VM would be "
                f"created and then never boot, with nothing to say why. Pick a "
                f"{host} image, or point the URI at a {bad[0]} hypervisor."))


def _validate_bastion(bastion: str) -> str:
    """A jump host is `[user@]host[:port]`. Strictly validate each part: the user and
    host against a safe charset (no shell metacharacters, spaces, or leading '-') and
    the port as 1–65535. This value is later interpolated into an ssh ProxyCommand
    string that ssh runs via /bin/sh, so anything looser is a remote-code-execution
    vector on the SLEP host. Returns the (unchanged) value, or '' when empty."""
    import ipaddress
    b = (bastion or "").strip()
    if not b:
        return ""
    user = ""
    rest = b
    if "@" in rest:
        user, rest = rest.split("@", 1)
        if not _valid_user(user):
            raise HTTPException(status_code=400, detail="Invalid jump-host username — use letters, digits, . _ -")
    host = rest
    port = ""
    m = re.fullmatch(r"(.+):(\d+)", rest)
    if m:
        host, port = m.group(1), m.group(2)
    if port and not (0 < int(port) <= 65535):
        raise HTTPException(status_code=400, detail="Invalid jump-host port.")
    # The SPECIFIC reason, the same as every other address field. This endpoint
    # had its own octet check further down producing "not a valid IP"; once
    # _host_problem learned that rule, the generic message above started firing
    # first and the jump host was the one place left saying less than it knew.
    # A bare IPv6 is allowed here: `rest` is split on :<port> above and the host
    # is handed to ssh, not embedded in a URI.
    _hp = _host_problem(host, allow_bare_ipv6=True)
    if _hp:
        raise HTTPException(
            status_code=400,
            detail=("Invalid jump-host address — " + _hp
                    if _hp.startswith("Invalid host") else _hp))
    if re.fullmatch(r"\d+(\.\d+){3}", host):
        try:
            ipaddress.ip_address(host)
        except ValueError:
            raise HTTPException(status_code=400,
                                detail=f"“{host}” is not a valid IP address — each part must be 0–255. Check the jump host.")
    return b


def _safe_bastion(bastion: str) -> str:
    """Validate a bastion DERIVED from an untrusted source (a libvirt URI, a scraped
    .tf file) the way _validate_bastion validates operator input, but DROP it (return
    '') on failure instead of raising — these are best-effort/background paths where a
    bad value must never be stored or woven into an ssh ProxyCommand, but shouldn't
    500 the request either. Belt-and-suspenders with the ProxyCommand quoting."""
    try:
        return _validate_bastion(bastion)
    except HTTPException:
        return ""


@app.post("/inventories")
def create_inventory(request: Request, body: dict = Body(...), user: str = Depends(current_user)):
    name = str(body.get("name") or "").strip()
    if not name:
        raise HTTPException(status_code=400, detail="Inventory name is required.")
    # Inherit the project's org when attached, else the body's org_id / Default.
    pid = body.get("project_id")
    if pid:
        proj = db.get_project(pid)
        if not proj:
            raise HTTPException(status_code=404, detail="Project not found.")
        org_id = proj.get("org_id") or db.default_org_id()
    else:
        org_id = _coerce_org_id(body.get("org_id"))
    _require_org(request, org_id, "operator")
    # Get-or-create within a project: an inventory with this exact name already
    # there is returned as-is, so a double-submit (or re-adding the same name)
    # can't produce two identical inventories.
    if pid:
        dup = db.find_inventory_by_name(pid, name)
        if dup:
            return db.get_inventory(dup["id"])
    iid = db.create_inventory(name, project_id=pid,
                              source=str(body.get("source") or "manual"),
                              bastion=_validate_bastion(str(body.get("bastion") or "")),
                              org_id=org_id,
                              environment=str(body.get("environment") or "").strip())
    return db.get_inventory(iid)


@app.patch("/inventories/{iid}")
def update_inventory(iid: int, request: Request, body: dict = Body(...), user: str = Depends(current_user)):
    """Update an inventory's SSH jump host (bastion) and/or environment. Empty
    string clears either."""
    # Org guard: without it, any operator could repoint another tenant's inventory's
    # jump host (redirecting their runs through an attacker-chosen bastion).
    _guard_inventory(request, iid, "operator")
    if "bastion" in body:
        db.set_inventory_bastion(iid, _validate_bastion(str(body.get("bastion") or "")))
    if "environment" in body:
        db.set_inventory_environment(iid, str(body.get("environment") or "").strip())
    return db.get_inventory(iid)


@app.delete("/inventories/{iid}")
def delete_inventory(iid: int, request: Request, user: str = Depends(current_user)):
    _guard_inventory(request, iid, "operator")
    db.delete_inventory(iid)
    return {"status": "deleted"}


@app.get("/inventories/{iid}/hosts")
def inventory_hosts(iid: int, request: Request, user: str = Depends(current_user)):
    _guard_inventory(request, iid, "viewer")
    return {"hosts": db.list_hosts(iid)}


@app.post("/inventories/{iid}/hosts")
def add_host(iid: int, request: Request, body: dict = Body(...), user: str = Depends(current_user)):
    _guard_inventory(request, iid, "operator")
    name = str(body.get("name") or "").strip()
    address = str(body.get("address") or "").strip() or name
    if not name:
        raise HTTPException(status_code=400, detail="Host name is required.")
    # The address flows into ssh args and an INI inventory line
    # value — reject anything that isn't a plain hostname/IP so it can't inject an
    # ssh option, an ansible connection var, or a roster directive.
    if not _valid_host(address):
        raise HTTPException(status_code=400,
                            detail="Invalid host address — use a hostname, IPv4, or [IPv6], no spaces or special characters.")
    variables = _sanitize_host_vars(body.get("variables") or {})
    hid = db.add_host(iid, name, address, groups=str(body.get("groups") or ""),
                      variables=variables)
    return {"status": "added", "id": hid}


def _sanitize_host_vars(variables) -> dict:
    """Host variables can become inventory/roster connection settings (ansible_user,
    ansible_ssh_common_args, …). Reject a control-char/newline value (INI/YAML
    injection) and require plain-identifier keys. A connection-identity value
    (ansible_user / ansible_host) must also pass the strict host/user charset."""
    if not isinstance(variables, dict):
        raise HTTPException(status_code=400, detail="Host variables must be an object.")
    out = {}
    for k, v in variables.items():
        ks = str(k)
        if not re.fullmatch(r"[A-Za-z0-9_]+", ks):
            raise HTTPException(status_code=400, detail=f"Invalid variable name “{ks}” — use letters, digits, underscore.")
        vs = str(v)
        if any(ord(c) < 32 for c in vs):
            raise HTTPException(status_code=400, detail=f"Variable “{ks}” contains a control character or newline.")
        if ks == "ansible_user" and vs and not _valid_user(vs):
            raise HTTPException(status_code=400, detail="ansible_user must be a plain username (letters, digits, . _ -).")
        if ks == "ansible_host" and vs and not _valid_host(vs):
            raise HTTPException(status_code=400, detail="ansible_host must be a hostname or IP.")
        if ks == "ansible_python_interpreter" and vs:
            # Refuse a version that cannot run a module at all. Accepting it
            # meant the run failed on EVERY task, with the reason four levels
            # down inside module_stdout.
            why = keydist.explain_bad_interpreter(vs)
            if why:
                raise HTTPException(status_code=400, detail=why)
        out[ks] = v
    return out


@app.patch("/hosts/{hid}")
def update_host(hid: int, request: Request, body: dict = Body(...),
                user: str = Depends(current_user)):
    """Change a host's Ansible groups.

    Asked for as "I should also be able to add inventory groups like I would in a
    regular inventory file in ansible [suse] etc". The renderer has always
    supported it -- _render_inventory splits `groups` on commas and writes a
    section per group -- but there was no way to CHANGE a host once it existed:
    the API had add and delete and nothing in between. So a host's groups were
    whatever they were at creation, and for a VM this platform builds that is one
    environment tag.

    Names are sanitised by the same function the renderer uses, so what is stored
    is exactly what will appear between the brackets; an INI group name cannot
    hold a space or a bracket, and silently writing one would break the whole
    inventory rather than just that host.
    """
    host = db.get_host(hid)
    if not host:
        raise HTTPException(status_code=404, detail="Host not found.")
    _guard_inventory(request, host.get("inventory_id"), "operator")
    changed = {}
    if "groups" in body:
        raw = str(body.get("groups") or "")
        clean = ",".join(
            ansible_runner._ansible_group(g) for g in raw.split(",") if g.strip())
        db.set_host_groups(hid, clean)
        db.log_audit("host_groups_set", user, f"#{hid} {host.get('name')} -> {clean or '(none)'}")
        changed["groups"] = clean
    # Host variables. The column and the renderer that writes them onto the host
    # line both predate this; what was missing was any way to set them after the
    # host existed, which is what made SLEP's own advice for an old interpreter
    # ("set this host variable on the host in its inventory") impossible to
    # follow. Validated by the same function POST /hosts uses, so a value that
    # cannot sit in an INI inventory is refused here rather than silently dropped
    # by the renderer later.
    if "variables" in body:
        vars_clean = _sanitize_host_vars(body.get("variables") or {})
        db.set_host_variables(hid, vars_clean)
        db.log_audit("host_vars_set", user,
                     f"#{hid} {host.get('name')} -> {sorted(vars_clean)}")
        changed["variables"] = vars_clean
    if changed:
        return {"status": "updated", **changed}
    return {"status": "unchanged", "groups": host.get("groups") or "",
            "variables": host.get("variables") or {}}


@app.get("/inventories/{iid}/group-vars")
def list_group_vars(iid: int, request: Request, user: str = Depends(current_user)):
    """{group: {var: value}} for this inventory, rendered as [<group>:vars]."""
    _guard_inventory(request, iid, "viewer")
    return {"group_vars": db.get_group_vars(iid)}


@app.put("/inventories/{iid}/group-vars/{group}")
def set_group_vars(iid: int, group: str, request: Request, body: dict = Body(...),
                   user: str = Depends(current_user)):
    """Set one group's Ansible variables; an empty object clears them.

    This is the level the reported problem actually lives at. An interpreter path
    is true of every SUSE VM in the inventory, not of one of them, and the
    Build-infrastructure field that could express it only reaches VMs SLEP builds
    -- so for a plain playbook run there was nowhere to say it once. Setting it
    per host would have meant repeating one value eight times and remembering to
    do it again for the ninth.

    The group name is sanitised the way the renderer sanitises it, because it is
    written between brackets: a name holding a space or a bracket would break the
    parse of the entire inventory, not just its own group.
    """
    _guard_inventory(request, iid, "operator")
    g = ansible_runner._ansible_group(str(group))
    if not g:
        raise HTTPException(status_code=400, detail="Group name is empty after sanitising.")
    vars_clean = _sanitize_host_vars(body.get("variables") or {})
    db.set_group_vars(iid, g, vars_clean)
    db.log_audit("group_vars_set", user, f"inv#{iid} [{g}] -> {sorted(vars_clean)}")
    return {"status": "updated", "group": g, "variables": vars_clean}


@app.delete("/hosts/{hid}")
def delete_host(hid: int, request: Request, user: str = Depends(current_user)):
    # Resolve host → inventory → org and guard: without this any operator could delete
    # any host in any tenant's inventory by guessing the integer id.
    host = db.get_host(hid)
    if not host:
        raise HTTPException(status_code=404, detail="Host not found.")
    _guard_inventory(request, host.get("inventory_id"), "operator")
    db.delete_host(hid)
    return {"status": "deleted"}


def _controller_call(ctrl: dict, call):
    """Run `call(cert_pem)` against a SAVED Controller, with its pinned certificate.

    A standalone Controller serves a self-signed cert, which changes whenever it
    is rebuilt or moved (container → standalone app, a new host, a regenerated
    cert). Four of the six routes that reach a saved Controller then failed
    permanently with a raw "certificate verify failed: self-signed certificate"
    and no suggested action — Test, the host listing, the environment picker and
    the import. The cure was Disconnect + reconnect, which nothing said.

    On a verification failure the two cases are NOT the same, and treating them
    the same is how the hole got in:

      * NO pinned cert — a Controller connected before pinning existed, or one
        that used to serve a publicly trusted cert. Trust on FIRST use: fetch
        what it is presenting, pin and persist it, retry. That is the same trust
        decision Connect makes, just made later, and it is what enrolment has
        always done here.
      * A pinned cert that no longer matches. Report it, and name the cure.
        Silently re-pinning — which enrolment used to do — hands an on-path
        attacker who can also break the existing connection a re-pin for free,
        and enrolment is the one call that ships a one-time enrollment token to
        a host. A pin that replaces itself on mismatch is not a pin.
        Reconnecting is one click in Controllers and is an operator saying
        "yes, that is the new certificate".

    `ctrl` is mutated in place on a first-use pin, so a multi-host enroll pins
    once rather than per host.
    """
    cert = ctrl.get("tls_cert", "") or ""
    try:
        return call(cert)
    except controller_import.ControllerImportError as e:
        if not controller_import._is_cert_error(e):
            raise
        if cert:
            raise controller_import.ControllerImportError(
                f"The TLS certificate {ctrl.get('name') or ctrl.get('base_url')} is "
                "presenting no longer matches the one SLEP pinned when it was "
                "connected. If you rebuilt or moved the Controller, Disconnect it in "
                "Controllers and connect again to trust the new certificate. If you "
                "did not, the connection may be intercepted — do not reconnect until "
                f"you know why it changed. (Underlying error: {e})") from None
        fresh = controller_import.fetch_server_cert(ctrl["base_url"])
        if not fresh:
            raise
        if ctrl.get("id"):
            db.set_controller_tls_cert(ctrl["id"], fresh)
        ctrl["tls_cert"] = fresh
        return call(fresh)


@app.get("/controllers/{cid}/hosts")
def controller_hosts(cid: int, request: Request, user: str = Depends(current_user)):
    """List a connected Controller's hosts (agents + SSH) WITHOUT importing — the
    console shows this so the operator can pick which hosts go to which inventory."""
    ctrl = db.get_controller(cid, include_key=True)
    if not ctrl:
        raise HTTPException(status_code=404, detail="Controller connection not found.")
    # Org guard: the stored Controller API key is powerful; without this any operator
    # could drive another tenant's Controller key to enumerate that Controller's fleet.
    _guard_object_org(request, ctrl.get("org_id"), "operator")
    try:
        return _controller_call(ctrl, lambda c: controller_import.fetch_hosts(
            ctrl["base_url"], ctrl["api_key"], cert_pem=c))
    except controller_import.ControllerImportError as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.get("/controllers/{cid}/environments")
def controller_environments(cid: int, request: Request, user: str = Depends(current_user)):
    """A connected Controller's defined environments, so the infra build/enroll UI can
    offer "drop the new VMs into this environment". Returns {environments:[names]} — an
    empty list for an older Controller without the route (the picker then just offers
    "unassigned")."""
    ctrl = db.get_controller(cid, include_key=True)
    if not ctrl:
        raise HTTPException(status_code=404, detail="Controller connection not found.")
    _guard_object_org(request, ctrl.get("org_id"), "operator")
    try:
        return {"environments": _controller_call(ctrl, lambda c: controller_import.list_environments(
            ctrl["base_url"], ctrl["api_key"], cert_pem=c))}
    except controller_import.ControllerImportError as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.post("/inventories/{iid}/import-controller")
def import_controller(iid: int, request: Request, body: dict = Body(...), user: str = Depends(current_user)):
    """Import hosts into this inventory from a Controller — either a saved one
    (controller_id) or an ad-hoc controller_url + api_key. Pass `host_names` (a
    list) to import only that selection; omit it to import everything."""
    _guard_inventory(request, iid, "operator")
    cid = body.get("controller_id")
    cert_pem = ""
    if cid:
        ctrl = db.get_controller(int(cid), include_key=True)
        if not ctrl:
            raise HTTPException(status_code=404, detail="Controller connection not found.")
        url, key = ctrl["base_url"], ctrl["api_key"]
        # The pinned cert, same as every sibling call. Without it this route —
        # the only one that actually writes the hosts — fell back to the system
        # CA store and 400'd on the self-signed cert a stock Controller serves,
        # while Connect, Test and the host listing all worked.
        cert_pem = ctrl.get("tls_cert", "")
    else:
        url, key = str(body.get("controller_url") or ""), str(body.get("api_key") or "")
    names = body.get("host_names")
    only = list(names) if isinstance(names, list) else None
    try:
        if cid:
            summary = _controller_call(ctrl, lambda c: controller_import.import_into_inventory(
                iid, url, key, only_names=only, cert_pem=c))
        else:
            summary = controller_import.import_into_inventory(iid, url, key, only_names=only)
    except controller_import.ControllerImportError as e:
        raise HTTPException(status_code=400, detail=str(e))
    if cid:
        db.set_controller_last_import(int(cid))
    return {"status": "ok", **summary}


# ------------------------------------------------------------------ controllers (Connect to Controller)
@app.get("/controllers")
def controllers(request: Request, user: str = Depends(current_user)):
    # First look on a fresh platform install: adopt the Controller that shares
    # this host so the fleet is simply there. Guarded hard inside; a no-op on
    # every later call because a Controller then exists.
    _autoconnect_local_controller(request)
    return {"controllers": db.list_controllers(org_ids=_visible_org_ids(request))}


# Set when an operator deliberately disconnects the Controller that shares this
# host. Without it, a disconnect would be undone by the next page load, which
# reads as the button not working.
_AUTOCONNECT_OPT_OUT = "slep.autoconnect.local.opted_out"


def _same_controller(a: str, b: str) -> bool:
    """Whether two Controller URLs point at the same place, ignoring spelling."""
    def norm(u: str) -> str:
        u = (u or "").strip().rstrip("/").lower()
        for p in ("https://", "http://"):
            if u.startswith(p):
                u = u[len(p):]
                break
        return u
    return bool(a) and bool(b) and norm(a) == norm(b)


def _local_controller_url(request: Request) -> str:
    """Where the Controller is, on a platform install where it shares this host.

    SLEP, the Controller and the gateway all run on one machine behind one front
    door, so making the operator look up and type the Controller's address is
    asking them for something this process can already see. SLOP's installer
    seeds SLEP_CONTROLLER_URL for the first run, before any browser has arrived
    and there is nothing else to go on.

    After that, the address the PORTAL was reached at wins. A seeded value is one
    `ip route get` from install time: the day the host moves to another subnet it
    points at a machine nobody answers at, and a stale saved address is worse
    than none because it fails slowly. Sysible Connect learned this already --
    its seed is explicitly "a starting value only" -- so SLEP follows the same
    rule rather than inventing a second one.

    The Controller publishes its backend API on :9000 of that same host.
    """
    host = (request.headers.get("x-forwarded-host") or request.headers.get("host") or "").strip()
    host = host.split(",")[0].strip()
    if "]" in host:                       # [::1]:443
        host = host.rsplit("]", 1)[0] + "]"
    elif ":" in host:
        host = host.rsplit(":", 1)[0]
    if host and host not in ("localhost", "127.0.0.1", "::1"):
        return f"https://{host}:9000"
    seeded = (os.environ.get("SLEP_CONTROLLER_URL") or "").strip()
    return seeded


def _autoconnect_precheck(request: Request):
    """May this request adopt the Controller sharing this host? (ok, detail)

    PURE AND SEPARATE, deliberately. The network half below has to be wrapped in
    a broad `except` -- it runs on an ordinary page load and must never turn
    "list the Controllers" into an error -- and a broad except over the guards
    as well is how a guard stops working without anything noticing: remove the
    superuser check and the next line raises TypeError, which that handler
    swallows into the same quiet False a refusal produces. Indistinguishable
    from the outside, and three mutation tests duly passed against a version
    with the guards deleted.

    So the decision happens here, where nothing is caught, and the caller does
    only the fallible part inside the handler.

    Returns (True, url) or (False, reason). The reason is a short STABLE CODE,
    not a sentence: tests that matched on prose passed for the wrong reason --
    with the identity check deleted, the role check answered "gateway identity
    role is none, not superuser", which contains the word "identity", so a test
    asserting that substring still passed against a version with the guard gone.

    Every condition has to hold:

      * a gateway-asserted identity, verified against the shared secret in
        constant time, so a forged header cannot reach the key exchange;
      * a SUPERUSER identity -- the Controller refuses its master key to anyone
        else and this must not become the way around that;
      * no earlier deliberate disconnect of this host's own Controller;
      * an address to use at all;
      * that Controller not already registered. Gated on the LOCAL one, not on
        the list being empty: connecting an external Controller first is normal
        and must not stop this host's own from being adopted.
    """
    ident = _gateway_identity(request)
    if not ident:
        return False, "no_identity"
    slop_role = (request.headers.get("x-sysible-role") or "").strip().lower()
    if slop_role != "superuser":
        return False, "not_superuser"
    if db.meta_get(_AUTOCONNECT_OPT_OUT) == "1":
        return False, "opted_out"
    url = _local_controller_url(request)
    if not url:
        return False, "no_address"
    if any(_same_controller(c.get("base_url"), url) for c in db.list_controllers()):
        return False, "already_registered"
    return True, url


def _autoconnect_local_controller(request: Request) -> bool:
    """Register the Controller that shares this host, once, without being asked.

    The flow is: build the infrastructure here, enrol it, then watch it in the
    Controller. Every piece of that already works -- the gateway stamps this
    session's identity, SLEP trades it for the Controller's API key with no
    password (exchange_sso_for_key), and the enrol step fetches a one-time agent
    bundle per host. The only thing missing was a row in `controllers`, so the
    first thing anyone had to do was open the Controller's portal, find its
    address and hand it back to SLEP -- on a machine where both are the same
    host behind the same gateway, sharing the same secret.

    Returns True when it created one.
    """
    ok, detail = _autoconnect_precheck(request)
    if not ok:
        return False
    url, ident = detail, _gateway_identity(request)
    try:
        # Trust-on-first-use, as the manual connect does: an on-prem Controller
        # serves a self-signed cert, so pin what it presents and retry.
        cert_pem = ""

        def _tofu(call):
            nonlocal cert_pem
            try:
                return call(cert_pem)
            except controller_import.ControllerImportError as e:
                if cert_pem or not controller_import._is_cert_error(e):
                    raise
                cert_pem = controller_import.fetch_server_cert(url)
                return call(cert_pem)

        key = _tofu(lambda c: controller_import.exchange_sso_for_key(
            url, ident["user"], "superuser", cert_pem=c))
        if not key:
            return False
        # Fails closed: a key that does not work is not written down.
        _tofu(lambda c: controller_import.test_connection(url, key, cert_pem=c))
        db.create_controller("Sysible Controller", url, key, tls_cert=cert_pem)
        db.log_audit("controller_autoconnected", ident["user"],
                     f"adopted the Controller sharing this host ({url}) using the platform "
                     f"sign-in; no password or API key was entered")
        return True
    except Exception:
        # Only the NETWORK half is here. A Controller that is not up yet, or is
        # not part of this platform, leaves the list empty and the ordinary
        # connect form still works.
        return False


@app.post("/controllers")
def connect_controller(request: Request, body: dict = Body(...), user: str = Depends(require_superuser)):
    """Connect to a Sysible Controller and save it. Two ways to authenticate:

      * username + password — a Controller *superuser* signs in with the same
        credentials they use for the Controller console; SLEP exchanges them for
        the backend API key behind the scenes (POST /auth/api-key). The friendly
        default — no key-hunting.
      * api_key — the raw backend key, for older Controllers or headless setups.

    Either way the resolved key is stored server-side and never returned."""
    name = str(body.get("name") or "").strip()
    url = str(body.get("base_url") or body.get("controller_url") or "").strip()
    key = str(body.get("api_key") or "")
    username = str(body.get("username") or "").strip()
    password = str(body.get("password") or "")
    totp_code = str(body.get("totp_code") or "").strip()
    if not url:
        raise HTTPException(status_code=400, detail="Controller URL is required.")

    # TLS trust-on-first-use: a standalone/on-prem Controller usually serves a SELF-SIGNED
    # cert. Rather than make the operator copy a PEM to the SLEP host, run each call; the
    # first time one fails cert verification, fetch the presented cert, PIN it, and retry
    # verifying against it. The pinned cert is stored with the Controller and used for all
    # later calls (enroll/import), so it's TOFU, not blanket-insecure.
    cert_pem = ""

    # IS THIS A CONTROLLER AT ALL? Asked FIRST, of every https address, before a
    # single request is made.
    #
    # SLEP and the Controller usually sit behind the same SLOP gateway on one
    # address, so the address an operator browses the platform at is the one
    # they type here -- and it reaches the gateway. The gateway routes /auth/*
    # to the SLOP IdP, which 404s, and SLEP's 404 branch then reports that the
    # Controller "predates the feature": a confident, wrong answer that sends
    # them to go and look at the Controller.
    #
    # This check used to live inside the certificate-error branch below, which
    # meant it only ran when the TLS handshake failed first. That was wrong in a
    # way that was about to get worse: a gateway with a REAL certificate --
    # which Administration -> TLS now makes easy -- produces no certificate
    # error at all, so the guard went quiet in exactly the setup it was written
    # for. Asking up front costs one handshake, once, at connect.
    # NB: not named `probe` — that name is taken further down by the connection
    # test whose result is splatted into the response (**probe).
    presented_cert = controller_import.fetch_server_cert_quietly(url)
    if presented_cert:
        wrong_door = controller_import.gateway_instead_of_controller(presented_cert, url)
        if wrong_door:
            raise HTTPException(status_code=400, detail=wrong_door)

    def _tofu(run):
        nonlocal cert_pem
        try:
            return run(cert_pem)
        except controller_import.ControllerImportError as e:
            if cert_pem or not controller_import._is_cert_error(e):
                raise
            cert_pem = controller_import.fetch_server_cert(url)   # pin once, then retry
            return run(cert_pem)

    # SSO path FIRST: if this SLEP session is signed in through the SLOP gateway,
    # carry that login through — relay the gateway-asserted identity + shared secret
    # so the Controller issues its key with NO separate password (SSO users have
    # none). This is what makes "connect" work without re-entering credentials. It
    # falls back to the explicit username/password path below when this session
    # isn't SSO, or the target Controller isn't part of this SLOP (doesn't share the
    # secret), so foreign Controllers still work with real creds.
    if not key:
        sso = _gateway_identity(request)
        if sso:
            slop_role = (request.headers.get("x-sysible-role") or "").strip()
            try:
                key = _tofu(lambda c: controller_import.exchange_sso_for_key(
                    url, sso["user"], slop_role, cert_pem=c))
            except controller_import.ControllerImportError:
                key = ""   # not this SLOP / no SSO support → try entered creds below

    # Username/password path: exchange console creds for the API key.
    if not key and (username or password):
        try:
            key = _tofu(lambda c: controller_import.exchange_credentials_for_key(
                url, username, password, totp_code, cert_pem=c))
        except controller_import.ControllerMFARequired as e:
            # Not an error for the SLEP session — tell the UI to collect a second
            # factor and resubmit. (A 401 here would trip api.js's auto-logout.)
            return {"status": "mfa_required", "detail": str(e)}
        except controller_import.ControllerImportError as e:
            raise HTTPException(status_code=400, detail=str(e))

    if not key:
        raise HTTPException(status_code=400,
                            detail="Provide a Controller superuser username + password, or its backend API key.")
    try:
        probe = _tofu(lambda c: controller_import.test_connection(url, key, cert_pem=c))   # fails closed on a bad key/URL
    except controller_import.ControllerImportError as e:
        raise HTTPException(status_code=400, detail=str(e))
    cid = db.create_controller(name or url, url, key,
                               org_id=_coerce_org_id(body.get("org_id")), tls_cert=cert_pem)
    # Connecting this host's own Controller by hand undoes an earlier disconnect,
    # so it is adopted again on a later fresh start rather than staying opted out
    # for ever on the strength of one click.
    if _same_controller(url, _local_controller_url(request)):
        db.meta_set(_AUTOCONNECT_OPT_OUT, "0")
    out = {"status": "connected", "controller": db.get_controller(cid), **probe}
    if cert_pem:
        out["pinned_cert"] = True   # UI can note SLEP trusted a self-signed cert
    return out


@app.post("/controllers/{cid}/test")
def test_controller(cid: int, user: str = Depends(require_superuser)):
    ctrl = db.get_controller(cid, include_key=True)
    if not ctrl:
        raise HTTPException(status_code=404, detail="Controller connection not found.")
    try:
        return {"status": "ok", **_controller_call(ctrl, lambda c: controller_import.test_connection(
            ctrl["base_url"], ctrl["api_key"], cert_pem=c))}
    except controller_import.ControllerImportError as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.delete("/controllers/{cid}")
def disconnect_controller(request: Request, cid: int, user: str = Depends(require_superuser)):
    # Remember a deliberate disconnect of THIS host's own Controller. It is
    # adopted automatically on first use, so without this the next page load
    # would silently put it back and the button would look broken.
    ctrl = db.get_controller(cid)
    if ctrl and _same_controller(ctrl.get("base_url"), _local_controller_url(request)):
        db.meta_set(_AUTOCONNECT_OPT_OUT, "1")
        db.log_audit("controller_autoconnect_opted_out", user,
                     "disconnected the Controller sharing this host; it will not be "
                     "re-adopted automatically. Connect it again to undo.")
    db.delete_controller(cid)
    return {"status": "disconnected"}


# ------------------------------------------------------------------ runs
def _assert_step_org(project_org, credential_id=None, inventory_id=None):
    """Raise 403 if a run/pipeline step's credential or inventory belongs to a different
    org than the project (or is legacy-unowned, which is allowed). Shared by _dispatch_run
    AND _dispatch_pipeline so a pipeline step can't reference another tenant's secret —
    without this, a pipeline was a hole around the per-run guard (cross-tenant cred theft)."""
    if not project_org:
        return
    if credential_id:
        cred = db.get_credential(int(credential_id))
        corg = cred.get("org_id") if cred else None
        if corg and corg != project_org:
            raise HTTPException(status_code=403, detail="That credential belongs to a different organization.")
    if inventory_id:
        inv = db.get_inventory(int(inventory_id))
        iorg = inv.get("org_id") if inv else None
        if iorg and iorg != project_org:
            raise HTTPException(status_code=403, detail="That inventory belongs to a different organization.")


def _assert_runnable_playbook(project, kind, target):
    """Refuse an Ansible step whose target cannot be a playbook.

    At LAUNCH, where the operator is still looking. The same check from inside
    the runner would be a red run with a parse error in it -- which is how this
    was reported: an Ansible step pointed at main.tf, zero tasks, and a panel
    with nothing to say. The schedule path takes it too, for the same reason
    the template check beside it exists: a bad target discovered at 02:00 is
    discovered by nobody.
    """
    if kind != "ansible":
        return
    from .runners import ansible_runner
    why = ansible_runner.why_not_a_playbook(db.project_dir(project["id"]), target)
    if why:
        raise HTTPException(status_code=400, detail=why)


def _dispatch_run(project, kind, target, inventory_id, credential_id, extra_vars, actor,
                  become_password="", limit="", start_at_task="", tf_tool="",
                  job_opts=None, survey_secrets=None):
    """Create a run row and launch its engine on a background thread. Shared by the
    manual /runs route and the scheduler. Returns the run id. `become_password` is
    a transient per-run sudo password — stashed in memory, never persisted.
    `tf_tool` picks Terraform vs OpenTofu ('terraform' | 'tofu') for terraform runs."""
    _assert_no_active_run(project["id"])
    # Cross-tenant guard (works for every caller, incl. the scheduler): the credential
    # and inventory a run uses must belong to the PROJECT's org (or be legacy-unowned).
    # Otherwise an operator could run their own project with another org's credential
    # (its key/password gets written to disk for the play) — credential theft.
    _assert_step_org(project.get("org_id"), credential_id, inventory_id)
    run_id = db.create_run(
        project["id"], kind, target, inventory_id=inventory_id,
        credential_id=credential_id, extra_vars=extra_vars or {}, created_by=actor,
    )
    if kind == "ansible":
        from .runners import ansible_runner
        if become_password:
            ansible_runner.stash_become(run_id, become_password)
        # The AAP job-template set. Validated in build_options, which REFUSES the
        # run rather than quietly dropping a bad value — a mistyped tag selects no
        # tasks at all and the run "succeeds" having done nothing, which is the
        # worst failure shape on offer.
        opts = {"limit": limit, "start_at_task": start_at_task, **(job_opts or {})}
        if any(opts.values()):
            ansible_runner.stash_opts(run_id, opts)
        # Survey password answers reach the play as extra vars but are NEVER
        # written to the run row — a re-run of this run gets the rest and is
        # asked for the password again, which is the correct behaviour for a
        # secret somebody typed into a form.
        if survey_secrets:
            ansible_runner.stash_secret_vars(run_id, survey_secrets)
    if kind == "terraform" and tf_tool:
        terraform_runner.stash_tool(run_id, tf_tool)
    db.log_audit("run_launched", actor, f"#{run_id} {kind} '{target}' on {project['name']}")

    _runner = _runner_for(kind)

    def _one():
        try:
            _runner(run_id)
        finally:
            # The single-run half of the sequence worker's sweep. A runner that
            # raises instead of recording a failed run used to leave this row
            # "running" with nothing running it -- and one such row refuses every
            # later launch on the project.
            try:
                _r = db.get_run(run_id)
                if _r and _r.get("status") in db.ACTIVE_RUN_STATES:
                    db.set_run_status(run_id, "failed", exit_code=2,
                                      finished=int(time.time()))
                    with db.run_log_path(run_id).open("a") as _log:
                        _log.write("\n== the thread executing this run stopped without "
                                   "finishing it.\n"
                                   "== Recorded as failed rather than left in flight, "
                                   "which would block this project.\n")
            except Exception:  # noqa: BLE001 - the status matters more than the note
                pass
            _forget_runs([run_id])

    # Claimed before the thread starts, never after.
    _remember_runs([run_id])
    threading.Thread(target=_one, daemon=True).start()
    return run_id


# Pipeline steps are the real engines, plus the "inventory" pseudo-step: it has no
# runner of its own — the worker reads the just-applied VMs into the project's
# inventory and points the following Ansible steps at it.
# The pseudo-steps have no engine runner: "inventory" reads applied VMs into the
# project inventory; "enroll" registers them into the project's Controller;
# "decom" takes them back out of it. None of them needs a target.
_PSEUDO_STEPS = ("inventory", "enroll", "decom")


def _step_targets(step, kind) -> list:
    """The playbooks one step runs -- several, for a multi-playbook Ansible step.

    REPORTED against the Run pipeline dialog, which had two Ansible rows differing
    only in the filename, each restating the inventory and the credential:
    "There should definitely be a way to run several playbooks in the same
    pipeline without having to this."

    A step row may now carry `targets`. It expands into ONE RUN PER PLAYBOOK,
    sharing the row's inventory, credential and options -- which is what the
    repeated rows produced, so Runs and the run graphic keep a column, a log and
    a pass/fail per playbook exactly as before. The alternative, one
    `ansible-playbook a.yml b.yml` invocation, would have collapsed all of that
    into a single row.

    `target` still carries the FIRST playbook, so every reader that predates
    `targets` -- the validator, a saved pipeline opened by an older build, the run
    row itself -- keeps working on its own terms instead of seeing an empty
    target.
    """
    if kind == "ansible":
        many = step.get("targets")
        if isinstance(many, (list, tuple)):
            out = []
            for t in many:
                t = str(t or "").strip()
                if t and t not in out:          # a repeat would run it twice
                    out.append(t)
            if out:
                return out
    return [str(step.get("target") or "").strip()]


def _validate_steps(steps):
    if not steps:
        raise HTTPException(status_code=400, detail="A pipeline needs at least one step.")
    for i, s in enumerate(steps, 1):
        kind = s.get("kind")
        if kind == "template":
            # A step that runs a saved template: one definition, not a second copy
            # of the same five fields living inside a pipeline.
            t = db.get_template(int(s["target"])) if str(s.get("target") or "").isdigit() else None
            if not t:
                raise HTTPException(status_code=400,
                                    detail=f"Step {i}: no such job template.")
            blocked = unattended_blockers(t)
            if blocked:
                raise HTTPException(status_code=400, detail=f"Step {i}: {blocked}")
            continue
        if kind not in RUNNERS and kind not in _PSEUDO_STEPS and kind not in REMOVED_ENGINES:
            raise HTTPException(status_code=400, detail=f"Step {i}: unknown engine '{kind}'.")
        if kind not in _PSEUDO_STEPS and not str(s.get("target") or "").strip():
            raise HTTPException(status_code=400, detail=f"Step {i}: a target is required.")


# Saved pipelines are stored verbatim (steps JSON) and readable by ANY authenticated
# user, viewers included, via GET /pipelines — so a saved step must never carry a
# secret. Strip the per-step sudo/become password before persisting: a saved
# pipeline draws its become password from the attached credential (encrypted at
# rest) at run time. Ad-hoc /pipelines/run still passes it transiently (in-memory,
# never stored).
def _strip_saved_pipeline_secrets(steps):
    return [{k: v for k, v in (s or {}).items() if k != "become_password"} for s in (steps or [])]


@app.on_event("startup")
def _finish_runs_orphaned_by_a_restart():
    """A run cannot survive the process that was executing it.

    The backend is one uvicorn process with no --workers, and a run is driven by a
    thread of it whose child is registered in an in-memory dict, so at startup any
    row still "queued" or "running" belongs to a process that is gone. Finishing
    them here is what stops an interrupted update leaving a run "running" for ever
    with a Stop button that cannot work -- and what keeps _assert_no_active_run
    from making that state a permanent block on the project.
    """
    try:
        ids = db.reconcile_orphaned_runs()
    except Exception:  # noqa: BLE001 - never stop the service from starting
        return
    for rid in ids:
        try:
            path = db.run_log_path(rid)
            with path.open("a") as log:
                log.write("\n== interrupted: the SLEP service restarted while this run was in "
                          "flight (an update, a crash, or a host reboot).\n"
                          "== Nothing is executing it any more, so it is recorded as failed "
                          "rather than left running. Re-run it when you are ready.\n")
        except Exception:  # noqa: BLE001 - the status matters; the note is a courtesy
            pass
    if ids:
        try:
            db.log_audit("runs_reconciled", "system",
                         f"{len(ids)} run(s) left in flight by a restart: "
                         + ", ".join(f"#{i}" for i in ids[:20]))
        except Exception:  # noqa: BLE001
            pass


# RUN IDS THIS PROCESS IS ACTUALLY EXECUTING, or has a thread about to execute.
#
# The backend is one uvicorn process with no --workers, so every run genuinely in
# flight was started by THIS process and is in here. A row the database still
# calls queued or running that is NOT in here belongs to nothing: a request that
# failed part-way through creating a sequence, a worker thread that died, a
# restart.
#
# _finish_runs_orphaned_by_a_restart() asks this at startup. Asking it again at
# the moment it matters -- when a run is being refused -- is what stops a project
# sitting blocked until somebody thinks to restart SLEP. Reported twice: "I
# clicked stop on this run and it didn't work", and then a project refusing every
# launch because of "Run #1 (terraform apply) ... a sequence that is still in
# flight" when no sequence was in flight and never had been.
_LIVE_RUNS: set[int] = set()
_LIVE_LOCK = threading.Lock()

# How old an unknown row must be before it is called abandoned. A run joins
# _LIVE_RUNS microseconds after its row is written, but not in the same
# transaction, so a brand-new row from a concurrent request can look unknown for
# an instant. A minute removes that race without locking around it, and costs
# nothing: a block this clears has by definition lasted longer than a minute.
_ABANDONED_AFTER_SECONDS = 60


def _remember_runs(ids) -> None:
    with _LIVE_LOCK:
        _LIVE_RUNS.update(int(i) for i in ids)


def _forget_runs(ids) -> None:
    with _LIVE_LOCK:
        _LIVE_RUNS.difference_update(int(i) for i in ids)


def _is_abandoned(run) -> bool:
    """In flight according to the database, executed by nothing."""
    try:
        rid = int(run["id"])
    except (KeyError, TypeError, ValueError):
        return False
    with _LIVE_LOCK:
        if rid in _LIVE_RUNS:
            return False
    created = int(run.get("created") or 0)
    if not created:
        # No timestamp, no age, no verdict. A row that cannot be dated is never
        # called abandoned -- the cost of being wrong here is finishing somebody
        # else's live run.
        return False
    return (int(time.time()) - created) >= _ABANDONED_AFTER_SECONDS


def _finish_abandoned(run) -> None:
    """Record a run nothing is executing as failed, and say so in its log.

    The whole group, because a sequence's steps stand or fall together: leaving
    four queued siblings behind would block the project just as effectively.
    """
    gid = str(run.get("group_id") or "")
    try:
        members = db.runs_in_group(gid) if gid else [run]
    except Exception:  # noqa: BLE001
        members = [run]
    done = []
    for m in members or [run]:
        if (m or {}).get("status") not in db.ACTIVE_RUN_STATES:
            continue
        try:
            db.set_run_status(m["id"], "failed", exit_code=137, finished=int(time.time()))
            done.append(m["id"])
        except Exception:  # noqa: BLE001
            continue
        try:
            with db.run_log_path(m["id"]).open("a") as log:
                log.write("\n== abandoned: nothing was executing this run.\n"
                          "== The sequence it belongs to never started, or the thread "
                          "driving it is gone.\n"
                          "== Recorded as failed so it stops blocking this project. "
                          "Re-run it when you are ready.\n")
        except Exception:  # noqa: BLE001
            pass
    if done:
        try:
            db.log_audit("runs_abandoned", "system",
                         "nothing was executing: " + ", ".join(f"#{i}" for i in done[:20]))
        except Exception:  # noqa: BLE001
            pass


def _assert_no_active_run(project_id: int) -> None:
    """One run at a time per project.

    Nothing enforced this. A project could have an `apply` and a five-step
    sequence ending in `destroy` running simultaneously -- observed, 25 seconds
    apart -- and both drive terraform against ONE terraform.tfstate in one
    workdir. The best case is a lock fight; the realistic case is a state file
    describing VMs that no longer exist, or VMs the state has forgotten, after
    which neither apply nor destroy can put it right without hand-editing.

    It is also simply a lot of machine: two terraform runs, four cloud-inits and
    the platform's own containers on one host is how a 2-core box stops answering.

    Scoped to the project, not the installation, because two unrelated projects
    share no state and parallelism between them is the point of the product. The
    scheduler shares this path: a schedule that fires while a run is in flight is
    recorded as errored by the loop that calls it, rather than starting a second
    one.
    """
    act = db.active_run_for_project(project_id)
    # A row nothing is executing is not a reason to refuse anything. Cleared
    # here rather than only at startup, because until this existed the only way
    # out of a half-created sequence was to restart SLEP -- and the operator had
    # no way to know that was what it needed. Bounded, so a database that keeps
    # handing back active rows cannot spin.
    _passes = 0
    while act and _passes < 16 and _is_abandoned(act):
        _passes += 1
        _finish_abandoned(act)
        act = db.active_run_for_project(project_id)
    if not act:
        return
    what = " ".join(x for x in (act.get("kind"), act.get("target")) if x).strip()
    # Built per case rather than by splicing a fragment into one sentence. The
    # first version did the latter and produced "Run #1 (terraform apply) is still
    # queued of a running sequence on this project" -- which the operator read
    # before anything else about the refusal.
    if act.get("group_id"):
        lead = (f"Run #{act['id']} ({what}) is a {act['status']} step of a sequence that is "
                f"still in flight on this project.")
        how = ("wait for the sequence to finish, or stop it under Runs — stopping any of its "
               "steps stops them all")
    else:
        lead = f"Run #{act['id']} ({what}) is still {act['status']} on this project."
        how = "wait for it, or stop it under Runs, then start this"
    raise HTTPException(
        status_code=409,
        detail=(f"{lead} SLEP runs one at a time per project: {how}. "
                f"Two Terraform runs on one project share a single state file, so an apply "
                f"and a destroy at once can leave it describing VMs that do not exist."))


def _dispatch_pipeline(project, steps, actor, stop_on_failure=True):
    """Run an ordered list of steps in succession. Every step becomes a normal run
    row (queued up front so the whole sequence is visible immediately), sharing one
    group_id so the visualizer can show the sequence. They execute one after another
    on a single background thread; if a step doesn't succeed and stop_on_failure is
    set, the remaining queued steps are canceled. Returns (run_ids, group_id)."""
    from .runners import ansible_runner
    _assert_no_active_run(project["id"])
    group_id = secrets.token_hex(8)
    prepared = []
    _porg = project.get("org_id")
    # EVERY STEP IS CHECKED BEFORE ANY ROW IS WRITTEN.
    #
    # These checks raise HTTPException, and the worker thread is started at the
    # END of this function -- so a sequence that failed validation on step 3 left
    # rows for steps 1 and 2 sitting in the database as `queued`, with nothing
    # anywhere that would ever execute them. The request returned an error and
    # the operator saw a refusal, which looks like nothing happened.
    #
    # It is not nothing: active_run_for_project() counts a queued row, so from
    # that moment every launch on the project was refused with
    #
    #   Run #1 (terraform apply) is a queued step of a sequence that is still in
    #   flight on this project.
    #
    # about a sequence that had never begun and never would -- and the advice it
    # gave ("wait for the sequence to finish, or stop it under Runs") could not
    # work either. Validate first, write second: a refused pipeline now leaves
    # the project exactly as it found it.
    plan = []
    for s in steps:
        kind = s.get("kind")
        # A template step is EXPANDED here, into exactly the row the step would be
        # if its five fields had been written out longhand — so it joins the
        # pipeline's group, shows up in the queued sequence, and the operator sees
        # one list of runs rather than a pipeline that spawns a stray run.
        if kind == "template":
            r = _resolve_template(int(s["target"]), actor)
            s = {**s, "kind": r["kind"], "target": r["target"],
                 "inventory_id": r["inventory_id"], "credential_id": r["credential_id"],
                 "extra_vars": r["extra_vars"], **r["opts"]}
            kind = r["kind"]
        # Same cross-tenant guard the per-run path enforces: a step must not reference
        # another org's credential/inventory (pipelines bypassed this before).
        _assert_step_org(_porg, s.get("credential_id"), s.get("inventory_id"))
        # AFTER the template expansion above, so a template's resolved playbook
        # is checked rather than the template id that stood in for it.
        # One plan entry per playbook. For every other engine _step_targets gives
        # back the single target, so this loop runs once and behaves as before.
        for one in _step_targets(s, kind):
            _assert_runnable_playbook(project, kind, one)
            target = one or (
                "from VMs" if kind == "inventory" else "→ Controller" if kind == "enroll"
                else "← Controller" if kind == "decom" else "")
            plan.append(({**s, "target": one}, kind, target))

    # ...and only now the rows, every one of which will be executed.
    for s, kind, target in plan:
        rid = db.create_run(
            project["id"], kind, target,
            inventory_id=s.get("inventory_id"), credential_id=s.get("credential_id"),
            extra_vars=s.get("extra_vars") or {}, created_by=actor, group_id=group_id,
        )
        if kind == "ansible":
            if s.get("become_password"):
                ansible_runner.stash_become(rid, str(s["become_password"]))
            _step_opts = {k: s[k] for k in
                          ("limit", "start_at_task", "tags", "skip_tags", "check",
                           "diff", "force_handlers", "verbosity", "idempotence",
                           "forks", "python_interpreter", "bootstrap_python")
                          if s.get(k)}
            if _step_opts:
                ansible_runner.stash_opts(rid, _step_opts)
        if kind == "terraform" and s.get("tool"):
            terraform_runner.stash_tool(rid, str(s["tool"]))
        if kind == "decom" and s.get("hosts"):
            stash_decom_hosts(rid, s["hosts"])
        # Carry the enroll step's chosen Controller + environment (if any) to the worker.
        # decom picks a Controller the same way enroll does; it has no
        # environment, because it is removing a record rather than placing one.
        _cid = s.get("controller_id") if kind in ("enroll", "decom") else None
        _env = s.get("environment") if kind == "enroll" else None
        prepared.append((rid, kind, _cid, _env))

    def worker():
        try:
            _worker_body()
        finally:
            # WHATEVER HAPPENED, NOTHING IS LEFT IN FLIGHT. A step that raises --
            # a runner throwing rather than returning a failed run, a database
            # error, anything unforeseen -- used to take the thread with it and
            # leave every later step `queued` with no executor, which blocks the
            # project permanently and reads exactly like the half-created
            # sequence above.
            for _rid, _k, _c, _e in prepared:
                try:
                    _r = db.get_run(_rid)
                    if _r and _r.get("status") in db.ACTIVE_RUN_STATES:
                        db.set_run_status(_rid, "failed", exit_code=2,
                                          finished=int(time.time()))
                        with db.run_log_path(_rid).open("a") as _log:
                            _log.write("\n== the sequence this step belongs to stopped "
                                       "without running it.\n"
                                       "== Recorded as failed rather than left queued, "
                                       "which would block this project.\n")
                except Exception:  # noqa: BLE001 - the sweep must finish
                    pass
            _forget_runs([_rid for _rid, _k, _c, _e in prepared])

    def _worker_body():
        for i, (rid, kind, cid, env) in enumerate(prepared):
            if kind == "inventory":
                iid = _run_inventory_step(rid, project)
                # Back-fill the inventory just built from the applied VMs into the
                # following Ansible steps that don't already name one, so the
                # sequence can configure/maintain the machines it just created.
                if iid:
                    for rid2, kind2, _cid2, _env2 in prepared[i + 1:]:
                        r2 = db.get_run(rid2)
                        if kind2 == "ansible" and r2 and not r2.get("inventory_id"):
                            db.set_run_inventory(rid2, iid)
            elif kind == "enroll":
                _run_enroll_step(rid, project, actor, controller_id=cid, environment=env)
            elif kind == "decom":
                _run_decom_step(rid, project, actor, controller_id=cid)
            else:
                _runner_for(kind)(rid)    # blocking — runs to completion
            r = db.get_run(rid)
            if stop_on_failure and (not r or r.get("status") != "success"):
                for rid2, _, _, _ in prepared[i + 1:]:
                    db.set_run_status(rid2, "canceled", finished=int(time.time()))
                break

    db.log_audit("pipeline_launched", actor, f"{len(prepared)} steps on {project['name']}")
    # Claimed BEFORE the thread starts, so the window in which these rows exist
    # and look like nobody's is never open.
    _remember_runs([rid for rid, _k, _c, _e in prepared])
    threading.Thread(target=worker, daemon=True).start()
    return [rid for rid, _, _, _ in prepared], group_id


def _run_inventory_step(run_id: int, project) -> int | None:
    """The 'inventory' pseudo-step: read the just-applied VMs into the project's
    infra inventory, writing a normal run log + status so it shows in the sequence
    visualizer. Returns the inventory id on success (for back-filling later steps),
    or None on failure."""
    log_path = db.run_log_path(run_id)
    db.set_run_status(run_id, "running", started=int(time.time()))
    with log_path.open("w", buffering=1) as log:
        def emit(m):
            log.write(m if m.endswith("\n") else m + "\n")

        emit(f"== SLEP run #{run_id} · project '{project['name']}' · build inventory from applied VMs ==")
        meta = db.get_infra(project["id"])
        if not meta:
            emit("!! Not an infrastructure project — nothing to read.")
            db.set_run_status(run_id, "failed", exit_code=2, finished=int(time.time()))
            return None
        try:
            iid, name, n = _build_infra_inventory(project, meta)
        except HTTPException as e:
            emit(f"!! {e.detail}")
            db.set_run_status(run_id, "failed", exit_code=2, finished=int(time.time()))
            return None
        emit(f"Built inventory “{name}” (#{iid}) with {n} host(s).")
        emit("The following Ansible steps in this sequence will target it.")
        emit("\n== finished: exit code 0 ==")
        db.set_run_status(run_id, "success", exit_code=0, finished=int(time.time()))
        return iid


def _run_enroll_step(run_id: int, project, actor: str, controller_id=None, environment=None) -> bool:
    """The 'enroll' pseudo-step: register the project's applied VMs into a
    Controller, writing a normal run log + status so it shows in the sequence
    visualizer. Uses the Controller picked on the step (controller_id); when none
    is set it falls back to the project's stored/only Controller. `environment`
    (optional) is the Controller environment picked on the step, so the VMs enroll
    straight into it. Returns True on success."""
    log_path = db.run_log_path(run_id)
    db.set_run_status(run_id, "running", started=int(time.time()))
    with log_path.open("w", buffering=1) as log:
        def emit(m):
            log.write(m if m.endswith("\n") else m + "\n")

        emit(f"== SLEP run #{run_id} · project '{project['name']}' · enroll VMs into Controller ==")
        try:
            out = _enroll_infra_agents(project["id"], controller_id, environment=environment)
        except HTTPException as e:
            emit(f"!! {e.detail}")
            if "No Controller" in str(e.detail):
                emit("   Set a Controller for this project first (Access), then re-run the sequence.")
            db.set_run_status(run_id, "failed", exit_code=2, finished=int(time.time()))
            return False
        for h in out["results"]:
            emit(f"{'✓' if h['ok'] else '✗'} {h['name']} {h['ip']} — {h['detail']}")
            # What the host itself said, under the host it is about. The one-line
            # verdict is already in the detail above; these are the lines it was
            # read from, because a verdict with no evidence under it is the thing
            # an operator cannot check.
            d = h.get("diag") or {}
            for k in ("unit", "controller", "reach"):
                if d.get(k):
                    emit(f"    {k}: {d[k]}")
            for line in (d.get("journal") or [])[-8:]:
                emit(f"    | {line}")
        emit(f"\nEnrolled {out['enrolled']}/{out['total']} into {out['controller']}.")
        # Print both numbers when they differ, so "installed" can never be read as
        # "enrolled" again. The per-host lines above already say which is which.
        _inst = out.get("installed", out["enrolled"])
        if _inst != out["enrolled"]:
            emit(f"   {_inst}/{out['total']} had the agent installed; "
                 f"{_inst - out['enrolled']} of those have not registered. An agent "
                 f"registers over the network AFTER it is installed, so a successful "
                 f"install is not an enrolment.")
        ok = out["total"] > 0 and out["enrolled"] == out["total"]
        if out["total"] == 0:
            emit("!! No applied hosts to enroll — run Terraform apply earlier in the sequence.")
        db.log_audit("infra_enrolled", actor,
                     f"{out['enrolled']}/{out['total']} into {out['controller']} (pipeline)")
        emit(f"\n== finished: exit code {0 if ok else 1} ==")
        db.set_run_status(run_id, "success" if ok else "failed",
                          exit_code=0 if ok else 1, finished=int(time.time()))
        return ok


# The host list a decom step was given, carried from the pipeline launch to the
# step the way terraform_runner.stash_tool carries a step's chosen binary --
# rather than widening the `prepared` tuple, which eight call sites unpack.
_DECOM_HOSTS: dict = {}


def stash_decom_hosts(run_id: int, hosts) -> None:
    names = _decom_names(hosts)
    if names:
        _DECOM_HOSTS[run_id] = names


def _decom_names(raw) -> list[str]:
    """The host names a decom step was given.

    Typed by a person into a box, so: one per line, or commas, or spaces, in any
    mixture, and a list if the API caller sent one. Order is kept and duplicates
    are dropped, because the list is shown back before anything is deleted and
    the same name twice reads as two machines.
    """
    import re as _re
    if raw is None:
        return []
    items = raw if isinstance(raw, (list, tuple)) else _re.split(r"[\s,]+", str(raw))
    out, seen = [], set()
    for it in items:
        n = str(it or "").strip()
        if n and n.lower() not in seen:
            seen.add(n.lower())
            out.append(n)
    return out


def _run_decom_step(run_id: int, project, actor: str, controller_id=None,
                    hosts=None) -> bool:
    """The 'decom' pseudo-step: take this project's machines OUT of a Controller.

    The counterpart to 'enroll', and asked for because the automatic half cannot
    reach every case. A destroy already disenrols what it destroyed, read out of
    terraform state -- this is for the rest:

      * machines destroyed OUTSIDE SLEP (virsh, a terraform run from somebody's
        own shell), which nothing in a SLEP run ever sees;
      * decommissioning without tearing anything down -- handing the machines
        to another team, or retiring the Controller rather than the hosts;
      * doing it deliberately and IN ORDER, as a step you can see in the
        pipeline, rather than as a side effect of a destroy succeeding.

    ORDER MATTERS, and the log says so rather than leaving it to be deduced: put
    this BEFORE the destroy. A decom after a successful destroy finds nothing,
    because the destroy empties the project's inventory -- and it has already
    disenrolled what it removed, so there is nothing left for this to do either.

    Removes only machines THIS project recorded, by name, exactly as the
    automatic path does -- deleting a Controller record is destructive and
    outward-facing, so the rule stays "a name this project built, or nothing".

    A step that removes nothing because there was nothing to remove is a
    SUCCESS: a pipeline that ends in decom must not go red for being run twice,
    or for being run on a project whose machines were already gone.
    """
    log_path = db.run_log_path(run_id)
    db.set_run_status(run_id, "running", started=int(time.time()))
    with log_path.open("w", buffering=1) as log:
        def emit(m):
            log.write(m if m.endswith("\n") else m + "\n")

        emit(f"== SLEP run #{run_id} · project '{project['name']}' · "
             f"decommission: remove this project's machines from the Controller ==")
        # WHAT IT WAS TOLD TO REMOVE, first. An explicit list is the point of
        # this step: a machine destroyed outside SLEP was never in this
        # project's inventory, so reading the inventory could not reach it --
        # which is the gap the step exists to close.
        # Popped unconditionally, so a step given its list directly does not
        # leave the stashed one behind for ever.
        stashed = _DECOM_HOSTS.pop(run_id, [])
        names = _decom_names(hosts) or stashed
        if names:
            emit(f"Named on this step: {len(names)} machine(s).")
        else:
            # Nothing named: fall back to what this project built, which is the
            # common case and needs no typing. Said out loud, because "I removed
            # eight machines" should never be a surprise.
            emit("No machines named on this step — falling back to the ones this "
                 "project recorded.")
            try:
                inv = _infra_inventory_hosts(project["id"])
            except Exception as e:  # noqa: BLE001
                emit(f"!! Could not read this project's inventory: {e}")
                db.set_run_status(run_id, "failed", exit_code=2,
                                  finished=int(time.time()))
                return False
            names = [h.get("name") for h in inv if h.get("name")]
        if not names:
            emit("Nothing recorded for this project — no machines to decommission.")
            emit("   If a destroy ran earlier in this sequence it has already emptied the "
                 "inventory AND disenrolled what it destroyed, so there is nothing left "
                 "here to do. To decommission deliberately, put this step BEFORE the "
                 "destroy.")
            emit("\n== finished: exit code 0 ==")
            db.set_run_status(run_id, "success", exit_code=0, finished=int(time.time()))
            return True

        emit(f"{len(names)} machine(s) to remove:")
        for n in names:
            emit(f"  · {n}")
        try:
            gone = _disenroll_infra_hosts(project["id"], names, emit=emit,
                                          controller_id=controller_id)
        except Exception as e:  # noqa: BLE001 -- never raise out of a pipeline step
            emit(f"!! {e}")
            db.set_run_status(run_id, "failed", exit_code=2, finished=int(time.time()))
            return False

        emit(f"\nRemoved {gone} of {len(names)} from the Controller.")
        if gone < len(names):
            emit("   The rest were not enrolled there, or are not agent-managed hosts. "
                 "An SSH-managed host is not SLEP's to delete, and is left alone.")
        db.log_audit("infra_decommissioned", actor,
                     f"{gone}/{len(names)} removed from the Controller "
                     f"on {project['name']} (pipeline)")
        emit("\n== finished: exit code 0 ==")
        db.set_run_status(run_id, "success", exit_code=0, finished=int(time.time()))
        return True


@app.post("/pipelines/run")
def run_pipeline_adhoc(request: Request, body: dict = Body(...), user: str = Depends(current_user)):
    """Launch an ad-hoc sequence of runs (create → configure → maintain, or any
    order). Steps run one after another; by default the sequence stops on the first
    failure. Each step is the same shape as a /runs body."""
    project = db.get_project(body.get("project_id")) if body.get("project_id") else None
    if not project:
        raise HTTPException(status_code=404, detail="Project not found.")
    # Operator on the PROJECT's org — without this, any operator could aim an ad-hoc
    # pipeline (e.g. terraform destroy) at another tenant's project.
    _guard_project(request, project["id"], "operator")
    steps = body.get("steps") or []
    _validate_steps(steps)
    run_ids, group_id = _dispatch_pipeline(project, steps, user, stop_on_failure=bool(body.get("stop_on_failure", True)))
    return {"status": "launched", "run_ids": run_ids, "group_id": group_id}


@app.get("/pipelines/runs/{group_id}")
def pipeline_group_runs(group_id: str, request: Request, user: str = Depends(current_user)):
    """The runs of one launched pipeline, in order — powers the sequence strip in
    the run visualizer.

    ORG-SCOPED, like GET /runs/{run_id} beside it. This route returns the SAME
    run rows that one does, and it had no org check at all: any signed-in
    identity, in any organization, could read another tenant's pipeline -- the
    project, the playbooks, the targeted hosts, the status of each step, and
    extra_vars masked only by ROLE, never by membership. A viewer with the
    operator role in their OWN org saw another tenant's variables in full.

    group_id is secrets.token_hex(8), so this was not enumerable -- but an
    unguessable identifier is not authorization, and a group id travels: it is
    returned on every run row, sits in the console URL, and lands in logs and
    audit entries.

    Scoped per run rather than once, because runs_in_group() is not guaranteed
    to be single-org, and an empty result is a 404 rather than an empty list so
    the route cannot be used to confirm a group id exists.
    """
    role = _session_or_401(request)["role"]
    rows = db.runs_in_group(group_id)
    if not rows:
        raise HTTPException(status_code=404, detail="Pipeline not found.")
    for r in rows:
        proj = db.get_project(r["project_id"]) if r.get("project_id") else None
        _guard_object_org(request, (proj or {}).get("org_id"), "viewer")
    return {"runs": [_mask_extra_vars(r, role) for r in rows]}


# ---- saved pipelines (named, re-runnable sequences) ----
@app.get("/projects/{pid}/molecule")
def project_molecule(pid: int, request: Request, user: str = Depends(current_user)):
    """The scenarios this project defines, and whether SLEP can run each.

    `runnable: false` with a reason is the point: a scenario on the docker driver
    is told so here, instead of failing several minutes into a run with "Cannot
    connect to the Docker daemon".
    """
    project = db.get_project(pid)
    if not project:
        raise HTTPException(status_code=404, detail="Project not found.")
    _guard_object_org(request, project.get("org_id"), "viewer")
    return {"scenarios": molecule_runner.scenarios(db.project_dir(pid))}


# ------------------------------------------------------- project content (galaxy)
#
# AAP's "role management" is project sync: install the project's own
# roles/requirements.yml and collections/requirements.yml INTO the project, from
# an ordered list of servers, with a token for private content. SLEP had a
# global five-collection install and nothing else, so a playbook that depended on
# a role simply did not run.
@app.get("/projects/{pid}/content")
def project_content(pid: int, request: Request, user: str = Depends(current_user)):
    project = db.get_project(pid)
    if not project:
        raise HTTPException(status_code=404, detail="Project not found.")
    _guard_object_org(request, project.get("org_id"), "viewer")
    root = db.project_dir(pid)
    return {"requirements": galaxy.requirements(root), "installed": galaxy.installed(root)}


@app.post("/projects/{pid}/content/galaxy")
def project_galaxy_settings(pid: int, request: Request, body: dict = Body(...),
                            user: str = Depends(require_operator)):
    """Point this project at a private Galaxy / Automation Hub.

    The token is encrypted at rest and never returned — same handling as the git
    push token beside it. Sending "" clears it; omitting it leaves it alone, so
    editing the server list does not silently drop the credential."""
    project = db.get_project(pid)
    if not project:
        raise HTTPException(status_code=404, detail="Project not found.")
    _guard_object_org(request, project.get("org_id"))
    servers = body.get("servers")
    if isinstance(servers, list):
        servers = "\n".join(str(x).strip() for x in servers if str(x).strip())
    elif servers is not None:
        servers = str(servers)
    tok = body.get("token")
    db.set_project_scm(
        pid, galaxy_servers=servers,
        galaxy_token=(vault.encrypt(str(tok)) if tok else ("" if tok == "" else None)))
    db.log_audit("galaxy_settings", user, f"project '{project['name']}'")
    return {"status": "saved"}


@app.post("/projects/{pid}/content/sync")
def project_content_sync(pid: int, request: Request, body: dict = Body(default={}),
                         user: str = Depends(require_operator)):
    """Install this project's declared roles and collections.

    Streams into a normal run log, so it is tailed, listed and audited exactly
    like every other thing SLEP does — rather than being a special progress bar
    nobody can find afterwards.
    """
    project = db.get_project(pid)
    if not project:
        raise HTTPException(status_code=404, detail="Project not found.")
    _guard_object_org(request, project.get("org_id"))
    root = db.project_dir(pid)
    try:
        galaxy.sync_commands(root)       # fail fast, before a run row exists
    except galaxy.GalaxyError as e:
        raise HTTPException(status_code=400, detail=str(e))

    force = bool(body.get("force"))
    servers = project.get("galaxy_servers") or []
    if isinstance(servers, str):
        servers = [x.strip() for x in servers.replace(",", "\n").splitlines() if x.strip()]
    token = ""
    if project.get("galaxy_token"):
        try:
            token = vault.decrypt(project["galaxy_token"])
        except Exception:  # noqa: BLE001
            token = ""

    run_id = db.create_run(pid, "galaxy", "requirements.yml", created_by=user)
    log_path = db.run_log_path(run_id)

    def _work():
        db.set_run_status(run_id, "running", started=int(time.time()))
        rc = 1
        try:
            with open(log_path, "a", encoding="utf-8") as fh:
                def emit(line):
                    fh.write(line if line.endswith("\n") else line + "\n")
                    fh.flush()
                emit(f"== SLEP content sync · project '{project['name']}' ==\n")
                rc = galaxy.sync(root, emit, force=force, servers=servers, token=token)
        except Exception as e:  # noqa: BLE001
            try:
                with open(log_path, "a", encoding="utf-8") as fh:
                    fh.write(f"!! sync aborted: {e}\n")
            except OSError:
                pass
        db.set_run_status(run_id, "success" if rc == 0 else "failed",
                          exit_code=rc, finished=int(time.time()))

    threading.Thread(target=_work, name=f"galaxy-sync-{pid}", daemon=True).start()
    db.log_audit("content_sync", user, f"project '{project['name']}'")
    return {"status": "syncing", "run_id": run_id}


# ---------------------------------------------------------------- notifications
def _run_finished(run_id: int, status: str) -> None:
    """Fan a finished run out to whatever is listening. Never raises: db calls
    this with the run already recorded, and a chat server being down must not
    change that."""
    run = db.get_run(run_id)
    if not run:
        return
    project = db.get_project(run.get("project_id")) or {}
    rules = [r for r in db.notifications_for(run.get("project_id"), project.get("org_id"))
             if notifications.wants(r, status)]
    if not rules:
        return
    body = notifications.payload(run, project, base_url=os.environ.get("SLEP_BASE_URL", ""))
    notifications.send_async(rules, body, on_done=lambda rule, ok, detail:
                             db.record_notification(rule["id"], ok, detail))


db.set_run_finished_hook(_run_finished)


@app.get("/notifications")
def list_notification_rules(request: Request, user: str = Depends(require_operator)):
    return {"notifications": db.list_notifications(_visible_org_ids(request))}


def _notif_payload(body: dict, *, require_name: bool) -> dict:
    kind = str(body.get("kind") or "webhook")
    if require_name and not str(body.get("name") or "").strip():
        raise HTTPException(status_code=400, detail="A notification needs a name.")
    out = {k: body[k] for k in ("name", "kind", "project_id", "on_success",
                                "on_failure", "enabled") if k in body}
    if "config" in body or require_name:
        try:
            out["config"] = notifications.validate_config(kind, body.get("config"))
        except notifications.NotificationError as e:
            raise HTTPException(status_code=400, detail=str(e))
    return out


@app.post("/notifications")
def create_notification_rule(request: Request, body: dict = Body(...),
                             user: str = Depends(require_operator)):
    f = _notif_payload(body, require_name=True)
    org = None
    if f.get("project_id"):
        p = db.get_project(f["project_id"])
        if not p:
            raise HTTPException(status_code=404, detail="Project not found.")
        _guard_object_org(request, p.get("org_id"))
        org = p.get("org_id")
    n = db.create_notification(f["name"], f.get("kind") or "webhook", f["config"],
                               f.get("on_success", False), f.get("on_failure", True),
                               f.get("project_id"), org)
    db.log_audit("notification_create", user, f"#{n['id']} '{n['name']}' ({n['kind']})")
    return n


@app.patch("/notifications/{nid}")
def update_notification_rule(nid: int, request: Request, body: dict = Body(...),
                             user: str = Depends(require_operator)):
    cur = db.get_notification(nid)
    if not cur:
        raise HTTPException(status_code=404, detail="Notification not found.")
    _guard_object_org(request, cur.get("org_id"))
    n = db.update_notification(nid, _notif_payload(body, require_name=False))
    db.log_audit("notification_update", user, f"#{nid} '{n['name']}'")
    return n


@app.delete("/notifications/{nid}")
def delete_notification_rule(nid: int, request: Request,
                             user: str = Depends(require_operator)):
    cur = db.get_notification(nid)
    if not cur:
        raise HTTPException(status_code=404, detail="Notification not found.")
    _guard_object_org(request, cur.get("org_id"))
    db.delete_notification(nid)
    db.log_audit("notification_delete", user, f"#{nid} '{cur['name']}'")
    return {"status": "deleted"}


@app.post("/notifications/{nid}/test")
def test_notification_rule(nid: int, request: Request,
                           user: str = Depends(require_operator)):
    """Send one now. A notification nobody has ever tested is a notification you
    find out about during the incident it was supposed to tell you about."""
    rule = db.get_notification(nid, reveal=True)
    if not rule:
        raise HTTPException(status_code=404, detail="Notification not found.")
    _guard_object_org(request, rule.get("org_id"))
    ok, detail = notifications.deliver(rule, {
        "event": "test", "status": "success", "ok": True,
        "text": f"SLEP: test notification from '{rule['name']}'"})
    db.record_notification(nid, ok, detail)
    return {"ok": ok, "detail": detail}


# ---------------------------------------------------------------- job templates
#
# A template is a saved, named automation: project + what to run + where + as
# whom + the author's fixed variables + the option set + a survey. Before this,
# every launch was assembled from scratch and schedules and pipeline steps each
# re-specified the same fields, so one automation existed in three places and
# they drifted apart. It is also the only object that can be handed to someone
# who cannot write a playbook: they see the survey, not the playbook path.
#
# ask_* is what makes it a template rather than a saved form: it names the few
# fields a LAUNCHER may override. Everything else is the author's decision and
# is not negotiable at launch time.
@app.get("/templates")
def list_job_templates(request: Request, project_id: int | None = None,
                       user: str = Depends(current_user)):
    return {"templates": db.list_templates(project_id, _visible_org_ids(request))}


@app.get("/templates/{tid}")
def get_job_template(tid: int, request: Request, user: str = Depends(current_user)):
    t = db.get_template(tid)
    if not t:
        raise HTTPException(status_code=404, detail="Template not found.")
    _guard_object_org(request, t.get("org_id"), "viewer")
    return t


def _template_payload(body: dict, *, require_name: bool) -> dict:
    """The writable fields, with the survey and options validated BEFORE saving.

    A survey that cannot be answered, or an option set that ansible-playbook
    would refuse, must fail here — in front of the author who wrote it — and not
    at 02:00 in front of whoever the schedule runs for.
    """
    from .runners.ansible_runner import build_options
    fields = {k: body.get(k) for k in db._TEMPLATE_FIELDS if k in body}
    # On create the name is required; on edit it is only checked when the edit
    # actually touches it — a PATCH of one field must not have to resend the rest.
    if require_name or "name" in fields:
        if not str(fields.get("name") or "").strip():
            raise HTTPException(status_code=400, detail="A template needs a name.")
    if "survey" in fields:
        try:
            fields["survey"] = surveys.validate_spec(fields["survey"])
        except surveys.SurveyError as e:
            raise HTTPException(status_code=400, detail=str(e))
    if fields.get("job_opts"):
        _argv, _notes, err = build_options(fields["job_opts"])
        if err:
            raise HTTPException(status_code=400, detail=err)
    return fields


@app.post("/templates")
def create_job_template(request: Request, body: dict = Body(...),
                        user: str = Depends(require_operator)):
    project = db.get_project(body.get("project_id"))
    if not project:
        raise HTTPException(status_code=404, detail="Project not found.")
    _guard_object_org(request, project.get("org_id"))
    fields = _template_payload(body, require_name=True)
    t = db.create_template(project["id"], fields, created_by=user,
                           org_id=project.get("org_id"))
    db.log_audit("template_create", user, f"#{t['id']} '{t['name']}' in '{project['name']}'")
    return t


@app.patch("/templates/{tid}")
def update_job_template(tid: int, request: Request, body: dict = Body(...),
                        user: str = Depends(require_operator)):
    cur = db.get_template(tid)
    if not cur:
        raise HTTPException(status_code=404, detail="Template not found.")
    _guard_object_org(request, cur.get("org_id"))
    t = db.update_template(tid, _template_payload(body, require_name=False))
    db.log_audit("template_update", user, f"#{tid} '{t['name']}'")
    return t


@app.delete("/templates/{tid}")
def delete_job_template(tid: int, request: Request, user: str = Depends(require_operator)):
    cur = db.get_template(tid)
    if not cur:
        raise HTTPException(status_code=404, detail="Template not found.")
    _guard_object_org(request, cur.get("org_id"))
    db.delete_template(tid)
    db.log_audit("template_delete", user, f"#{tid} '{cur['name']}'")
    return {"status": "deleted"}


def unattended_blockers(t) -> str:
    """Why this template cannot be fired without a person, or "".

    A schedule and a pipeline step have nobody to ask. A required survey field
    with no default would stop the launch at 02:00, every night, for as long as
    nobody looks — so it is refused when the schedule is SAVED instead.
    """
    unanswerable = [f.get("label") or f["var"] for f in (t.get("survey") or [])
                    if f.get("required") and "default" not in f]
    if unanswerable:
        return (f"'{t['name']}' asks for {', '.join(unanswerable)} when it is launched, "
                f"and an unattended run has nobody to ask. Give those survey fields a "
                f"default, or make them optional.")
    return ""


def _resolve_template(tid: int, actor: str, body=None, request=None) -> dict:
    """A template plus this launch's answers, flattened to run parameters.

    Separate from the dispatch because a pipeline does not dispatch its steps —
    it queues every run row up front so the whole sequence is visible at once,
    then executes them. A template step has to expand into one of those rows, the
    same as if the author had written the step out longhand.

    One resolver for all three callers, so a schedule and a pipeline step get the
    same variable merge, the same ask_* boundary and the same validation the
    console gets — rather than three ways to run the same automation.
    """
    body = body or {}
    t = db.get_template(tid)
    if not t:
        raise HTTPException(status_code=404, detail="Template not found.")
    if request is not None:
        _guard_object_org(request, t.get("org_id"))
    project = db.get_project(t["project_id"])
    if not project:
        raise HTTPException(status_code=404, detail="The template's project is gone.")

    try:
        answers, secret_vars = surveys.validate_answers(t.get("survey"), body.get("answers"))
    except surveys.SurveyError as e:
        raise HTTPException(status_code=400, detail=str(e))

    # The author's vars are the base; survey answers layer on top. A survey can
    # only set variables the survey declares, so it can never reach a var the
    # author pinned here under a different name.
    extra_vars = dict(t.get("extra_vars") or {})
    extra_vars.update(answers)

    # ask_* — and ONLY ask_*. An override for a field the author kept fixed is
    # refused rather than ignored: silently dropping it would run something other
    # than what the launcher asked for, and tell them it was fine.
    inventory_id, credential_id = t.get("inventory_id"), t.get("credential_id")
    opts = dict(t.get("job_opts") or {})
    offered = {"inventory_id": "ask_inventory", "credential_id": "ask_credential",
               "limit": "ask_limit", "tags": "ask_tags"}
    for field, flag in offered.items():
        if body.get(field) in (None, ""):
            continue
        if not t.get(flag):
            raise HTTPException(
                status_code=400,
                detail=f"This template does not let the launcher set {field}. "
                       f"Ask its author to turn on '{flag}'.")
        if field == "inventory_id":
            inventory_id = body[field]
        elif field == "credential_id":
            credential_id = body[field]
        else:
            opts[field] = body[field]

    _assert_step_org(project.get("org_id"), credential_id, inventory_id)
    return {
        "template": t, "project": project,
        "kind": t.get("kind") or "ansible", "target": t.get("target") or "",
        "inventory_id": inventory_id, "credential_id": credential_id,
        "extra_vars": extra_vars, "opts": opts, "secrets": secret_vars,
        "become_password": str(body.get("become_password") or ""),
    }


def _launch_template(tid: int, actor: str, body=None, request=None) -> int:
    r = _resolve_template(tid, actor, body, request)
    opts = dict(r["opts"])
    run_id = _dispatch_run(
        r["project"], r["kind"], r["target"], r["inventory_id"], r["credential_id"],
        r["extra_vars"], actor, become_password=r["become_password"],
        limit=str(opts.pop("limit", "") or ""),
        start_at_task=str(opts.pop("start_at_task", "") or ""),
        job_opts=opts, survey_secrets=r["secrets"],
    )
    db.log_audit("template_launch", actor, f"#{tid} '{r['template']['name']}' -> run #{run_id}")
    return run_id


@app.post("/templates/{tid}/launch")
def launch_job_template(tid: int, request: Request, body: dict = Body(default={}),
                        user: str = Depends(require_operator)):
    """Run a template. The body carries survey answers and the ask_* overrides —
    and nothing else: a field the author did not open is taken from the template,
    not from the request."""
    run_id = _launch_template(tid, user, body, request)
    return {"status": "launched", "run_id": run_id, "template_id": tid}


@app.get("/pipelines")
def list_saved_pipelines(request: Request, user: str = Depends(current_user)):
    vis = _visible_org_ids(request)
    rows = db.list_pipelines()
    if vis is not None:
        allowed = set(vis)
        rows = [pl for pl in rows
                if ((db.get_project(pl["project_id"]) or {}).get("org_id") in allowed
                    or (db.get_project(pl["project_id"]) or {}).get("org_id") is None)]
    return {"pipelines": rows}


@app.post("/pipelines")
def create_saved_pipeline(request: Request, body: dict = Body(...), user: str = Depends(current_user)):
    project = db.get_project(body.get("project_id")) if body.get("project_id") else None
    if not project:
        raise HTTPException(status_code=404, detail="Project not found.")
    _guard_project(request, project["id"], "operator")
    name = str(body.get("name") or "").strip()
    if not name:
        raise HTTPException(status_code=400, detail="A pipeline name is required.")
    steps = body.get("steps") or []
    _validate_steps(steps)
    pid = db.create_pipeline(project["id"], name, _strip_saved_pipeline_secrets(steps), bool(body.get("stop_on_failure", True)))
    db.log_audit("pipeline_saved", user, f"#{pid} '{name}' on {project['name']}")
    return {"pipeline": db.get_pipeline(pid)}


@app.put("/pipelines/{pipeline_id}")
def edit_saved_pipeline(pipeline_id: int, request: Request, body: dict = Body(...), user: str = Depends(current_user)):
    pl = db.get_pipeline(pipeline_id)
    if not pl:
        raise HTTPException(status_code=404, detail="Pipeline not found.")
    _guard_project(request, pl["project_id"], "operator")
    steps = body.get("steps")
    if steps is not None:
        _validate_steps(steps)
        steps = _strip_saved_pipeline_secrets(steps)
    db.update_pipeline(pipeline_id, name=(str(body["name"]).strip() if "name" in body else None),
                       steps=steps, stop_on_failure=body.get("stop_on_failure"))
    return {"pipeline": db.get_pipeline(pipeline_id)}


@app.delete("/pipelines/{pipeline_id}")
def remove_saved_pipeline(pipeline_id: int, request: Request, user: str = Depends(current_user)):
    pl = db.get_pipeline(pipeline_id)
    if not pl:
        raise HTTPException(status_code=404, detail="Pipeline not found.")
    _guard_project(request, pl["project_id"], "operator")
    db.delete_pipeline(pipeline_id)
    return {"status": "deleted"}


@app.post("/pipelines/{pipeline_id}/run")
def run_saved_pipeline(pipeline_id: int, request: Request, user: str = Depends(current_user)):
    pl = db.get_pipeline(pipeline_id)
    if not pl:
        raise HTTPException(status_code=404, detail="Pipeline not found.")
    project = db.get_project(pl["project_id"])
    if not project:
        raise HTTPException(status_code=404, detail="Project not found.")
    _guard_project(request, project["id"], "operator")
    _validate_steps(pl["steps"])
    run_ids, group_id = _dispatch_pipeline(project, pl["steps"], user, stop_on_failure=pl["stop_on_failure"])
    return {"status": "launched", "run_ids": run_ids, "group_id": group_id}


@app.post("/runs")
def launch_run(request: Request, body: dict = Body(...), user: str = Depends(current_user)):
    pid = body.get("project_id")
    project = db.get_project(pid) if pid else None
    if not project:
        raise HTTPException(status_code=404, detail="Project not found.")
    _guard_project(request, pid, "operator")
    kind = str(body.get("kind") or "ansible")
    if kind not in RUNNERS:
        raise HTTPException(status_code=400,
                            detail=f"Unknown engine '{kind}'. One of: {', '.join(RUNNERS)}.")
    target = str(body.get("target") or "").strip()
    if not target:
        # ansible: playbook path · terraform: plan/apply/destroy
        what = {"ansible": "playbook path", "terraform": "action (plan/apply/destroy)",
                }.get(kind, "target")
        raise HTTPException(status_code=400, detail=f"target ({what}) is required.")
    _assert_runnable_playbook(project, kind, target)
    run_id = _dispatch_run(project, kind, target, body.get("inventory_id"),
                           body.get("credential_id"), body.get("extra_vars") or {}, user,
                           become_password=str(body.get("become_password") or ""),
                           limit=str(body.get("limit") or "").strip(),
                           start_at_task=str(body.get("start_at_task") or "").strip(),
                           tf_tool=str(body.get("tool") or "").strip(),
                           job_opts={
                               "tags": str(body.get("tags") or "").strip(),
                               "skip_tags": str(body.get("skip_tags") or "").strip(),
                               "check": bool(body.get("check")),
                               "diff": bool(body.get("diff")),
                               "force_handlers": bool(body.get("force_handlers")),
                               "verbosity": body.get("verbosity") or 0,
                               "forks": body.get("forks") or 0,
                               "idempotence": bool(body.get("idempotence")),
                               "python_interpreter": str(
                                   body.get("python_interpreter") or "").strip(),
                               # Default ON: the whole point is that nothing has
                               # to be wired up for a run to work on an image
                               # Ansible cannot otherwise reach.
                               "bootstrap_python": bool(
                                   body.get("bootstrap_python", True)),
                           })
    return {"status": "launched", "run_id": run_id}


# How many runs /runs returns by default, and the most it will ever return.
# db.list_runs has always capped at 100 and this route accepted no limit at all,
# so a caller asking for more got 100 and no indication it had been truncated —
# SLOP's Visualizer asks for up to 500 and reported nothing in `notes`, so a
# truncated activity feed looked complete.
_RUNS_DEFAULT_LIMIT = 100
_RUNS_MAX_LIMIT = 500


@app.get("/runs")
def runs(request: Request, project_id: int | None = None,
         limit: int = _RUNS_DEFAULT_LIMIT, user: str = Depends(current_user)):
    role = _session_or_401(request)["role"]
    # Bounded: the default keeps every existing caller's behaviour byte for byte,
    # and the ceiling stops one request pulling the whole table.
    limit = max(1, min(int(limit), _RUNS_MAX_LIMIT))
    # Org-scope: only runs whose project is in the caller's visible orgs — otherwise an
    # operator saw every tenant's runs (and their extra_vars, which may hold secrets).
    runs = db.list_runs(project_id, limit=limit, org_ids=_visible_org_ids(request))
    return {"runs": [_mask_extra_vars(r, role) for r in runs], "limit": limit}


def _guard_run(request: Request, run_id: int, min_role: str = "viewer"):
    """Load a run and enforce access to its project's org. Returns the run row."""
    r = db.get_run(run_id)
    if not r:
        raise HTTPException(status_code=404, detail="Run not found.")
    proj = db.get_project(r["project_id"]) if r.get("project_id") else None
    _guard_object_org(request, (proj or {}).get("org_id"), min_role)
    return r


@app.get("/runs/{run_id}")
def get_run(run_id: int, request: Request, user: str = Depends(current_user)):
    r = _guard_run(request, run_id, "viewer")
    return _mask_extra_vars(r, _session_or_401(request)["role"])


@app.get("/runs/{run_id}/log", response_class=PlainTextResponse)
def run_log(run_id: int, request: Request, offset: int = 0, user: str = Depends(current_user)):
    """Return the run log from byte `offset` onward, so the console can poll-tail.
    The X-Log-Next header carries the next offset to request."""
    _guard_run(request, run_id, "viewer")
    p = db.run_log_path(run_id)
    if not p.exists():
        return PlainTextResponse("", headers={"X-Log-Next": "0", "X-Run-Status": "pending"})
    data = p.read_bytes()
    chunk = data[offset:] if 0 <= offset <= len(data) else data
    run = db.get_run(run_id)
    return PlainTextResponse(
        chunk.decode("utf-8", "replace"),
        headers={"X-Log-Next": str(len(data)),
                 "X-Run-Status": (run or {}).get("status", "unknown")},
    )


@app.post("/runs/{run_id}/cancel")
def cancel_run(run_id: int, request: Request, user: str = Depends(require_operator)):
    """Stop an in-flight run -- or the whole sequence it belongs to.

    Kills the engine's child process (its process group, so terraform provider /
    ssh grandchildren go too) and records the run as canceled. A run that hasn't
    started a child yet (queued, or between pipeline steps) is flagged and marked
    canceled directly.

    A PIPELINE IS SEVERAL RUNS AND THE LIST OFFERS ONE BUTTON. The Runs list shows
    a sequence as a single row, "#37-41", and aims Stop at the group's FIRST run.
    This used to begin by returning early when that run was already finished:

        if r.get("status") in ("success", "failed", "canceled"):
            return {"status": r["status"]}   # already finished

    So on a sequence whose first step had succeeded -- the normal case, since the
    steps run in order -- Stop did nothing whatsoever, while a later step went on
    running. Reported as "I clicked stop on this run and it didn't work" against a
    group reading terraform success / terraform RUNNING / inventory queued /
    ansible queued.

    Stopping any member of a group therefore stops every member of it that is
    still in flight, which is what the one button in front of the operator is
    understood to mean. "Nothing to stop" is now answered by the state of the whole
    group rather than of whichever run the row happened to name, and the ids that
    were acted on come back so the console can say what it did.
    """
    # Org guard: without it any operator could cancel another tenant's in-flight run.
    r = _guard_run(request, run_id, "operator")
    from .runners import _common
    # Every run of this launch; a single run is a group of one. Siblings share the
    # project, which _guard_run has already checked.
    gid = str(r.get("group_id") or "")
    members = db.runs_in_group(gid) if gid else [r]
    active = [m for m in members if m.get("status") in db.ACTIVE_RUN_STATES]
    if not active:
        # Genuinely finished -- the whole sequence, not just the row's first step.
        return {"status": r["status"], "stopped": []}
    stopped = []
    for m in active:
        # The flag goes in either way: it is what stops the pipeline's own thread
        # starting the steps that come after this one.
        if not _common.request_stop(m["id"]):
            db.set_run_status(m["id"], "canceled", finished=int(time.time()))
        stopped.append(m["id"])
    db.log_audit("run_canceled", user,
                 f"#{run_id} {r.get('kind')} '{r.get('target')}'"
                 + (f" — stopped {len(stopped)} run(s) of its sequence: "
                    + ", ".join(f"#{i}" for i in stopped) if gid else ""))
    return {"status": "canceling", "stopped": stopped}


@app.post("/runs/{run_id}/rerun")
def rerun_run(run_id: int, request: Request, user: str = Depends(require_operator)):
    """Relaunch a past run with the same engine, target, inventory, credential and
    extra_vars — one-click repeat from the Runs list or a finished run. A transient
    per-run sudo password isn't persisted, so a run that used one falls back to the
    credential's stored become password (or none); everything else is reused as-is.
    Returns the new run id."""
    r = db.get_run(run_id)
    if not r:
        raise HTTPException(status_code=404, detail="Run not found.")
    project = db.get_project(r["project_id"])
    if not project:
        raise HTTPException(status_code=404, detail="The run's project no longer exists.")
    _guard_project(request, project["id"], "operator")
    try:
        extra_vars = json.loads(r.get("extra_vars") or "{}")
    except (TypeError, ValueError):
        extra_vars = {}
    new_id = _dispatch_run(project, r["kind"], r["target"], r.get("inventory_id"),
                           r.get("credential_id"), extra_vars, user)
    db.log_audit("run_rerun", user, f"#{new_id} re-run of #{run_id} ({r.get('kind')} '{r.get('target')}')")
    return {"status": "launched", "run_id": new_id, "rerun_of": run_id}


# ------------------------------------------------------------------ schedules
_CADENCES = {"hourly", "daily", "weekly"}


@app.get("/schedules")
def schedules_list(request: Request, project_id: int | None = None, user: str = Depends(current_user)):
    # Org-scope: only schedules whose project is in the caller's visible orgs — otherwise
    # a viewer read every tenant's schedules (targets, ids, unmasked extra_vars).
    return {"schedules": db.list_schedules(project_id, org_ids=_visible_org_ids(request))}


@app.post("/schedules")
def schedules_create(request: Request, body: dict = Body(...), user: str = Depends(require_operator)):
    pid = body.get("project_id")
    project = db.get_project(pid) if pid else None
    if not project:
        raise HTTPException(status_code=404, detail="Project not found.")
    _guard_project(request, project["id"], "operator")
    kind = str(body.get("kind") or "ansible")
    if kind not in RUNNERS and kind not in ("pipeline", "template"):
        raise HTTPException(status_code=400, detail=f"Unknown engine '{kind}'.")
    target = str(body.get("target") or "").strip()
    if not target:
        raise HTTPException(status_code=400, detail="target is required.")
    # A template schedule stores the template id as its target. Check it exists,
    # and that it can actually run with nobody there: a required survey field
    # with no default would stop the launch at 02:00, every night, silently.
    if kind == "template":
        t = db.get_template(int(target)) if target.isdigit() else None
        if not t:
            raise HTTPException(status_code=400, detail="No such job template.")
        if t["project_id"] != project["id"]:
            raise HTTPException(status_code=400,
                                detail="That template belongs to another project.")
        blocked = unattended_blockers(t)
        if blocked:
            raise HTTPException(status_code=400, detail=blocked)
    # A pipeline schedule stores the saved-pipeline id as its target — check it
    # exists and belongs to the chosen project so the scheduler can fire it.
    if kind == "pipeline":
        try:
            pl = db.get_pipeline(int(target))
        except (TypeError, ValueError):
            pl = None
        if not pl:
            raise HTTPException(status_code=400, detail="Pick a saved pipeline to schedule.")
        if pl["project_id"] != pid:
            raise HTTPException(status_code=400, detail="That pipeline belongs to a different project.")
    # Same reason the template check above exists: a target that cannot run is
    # discovered at 02:00, by nobody, every night.
    _assert_runnable_playbook(project, kind, target)
    cadence = str(body.get("cadence") or "daily")
    if cadence not in _CADENCES:
        raise HTTPException(status_code=400, detail=f"cadence must be one of: {', '.join(_CADENCES)}.")
    sid = db.create_schedule(
        str(body.get("name") or "").strip(), pid, kind, target, cadence,
        str(body.get("at") or "02:00"), int(body.get("weekday") or 0),
        inventory_id=body.get("inventory_id"), credential_id=body.get("credential_id"),
        extra_vars=body.get("extra_vars") or {}, created_by=user)
    db.log_audit("schedule_created", user, f"'{body.get('name') or sid}' {kind} {cadence}")
    return db.get_schedule(sid)


def _guard_schedule(request: Request, sid: int, min_role: str = "operator"):
    """Load a schedule and enforce access to its project's org. Returns the row.
    Without this, an operator in any org could repoint or delete another tenant's
    schedule (tamper with what their scheduler executes) by guessing the id."""
    sched = db.get_schedule(sid)
    if not sched:
        raise HTTPException(status_code=404, detail="Schedule not found.")
    proj = db.get_project(sched["project_id"]) if sched.get("project_id") else None
    _guard_object_org(request, (proj or {}).get("org_id"), min_role)
    return sched


@app.patch("/schedules/{sid}")
def schedules_update(sid: int, request: Request, body: dict = Body(...), user: str = Depends(require_operator)):
    _guard_schedule(request, sid, "operator")
    if "cadence" in body and body["cadence"] not in _CADENCES:
        raise HTTPException(status_code=400, detail=f"cadence must be one of: {', '.join(_CADENCES)}.")
    db.update_schedule(sid, **body)
    return db.get_schedule(sid)


@app.delete("/schedules/{sid}")
def schedules_delete(sid: int, request: Request, user: str = Depends(require_operator)):
    _guard_schedule(request, sid, "operator")
    db.delete_schedule(sid)
    db.log_audit("schedule_deleted", user, str(sid))
    return {"status": "deleted"}


# ------------------------------------------------------------------ health warnings
@app.get("/health-warnings")
def health_warnings(user: str = Depends(current_user)):
    """Surface operational problems the operator should know about — a missing
    engine binary, an unwritable data dir. Empty list = all clear."""
    import shutil
    warnings = []
    # Terraform is satisfied by either `terraform` or OpenTofu's `tofu` (a drop-in).
    engine_bins = (
        (("ansible-playbook",), "Ansible", "ansible-playbook"),
        (("terraform", "tofu"), "Terraform", "terraform or tofu (OpenTofu)"),
    )
    for binaries, engine, shown in engine_bins:
        if not any(shutil.which(b) for b in binaries):
            warnings.append({
                "id": f"engine-{engine.lower()}",
                "severity": "warning",
                "title": f"{engine} is not installed",
                "detail": f"`{shown}` isn't on PATH, so {engine} runs will fail.",
                "hint": f"Install {engine} on the SLEP host (the container image bakes it in).",
            })
    if not any(shutil.which(b) for b in ("mkisofs", "genisoimage", "xorriso")):
        warnings.append({
            "id": "cloudinit-iso",
            "severity": "warning",
            "title": "cloud-init ISO tool missing",
            "detail": "No `mkisofs`/`genisoimage` on PATH — libvirt (KVM) VM builds fail at the "
                      "cloud-init step (the dmacvicar/libvirt provider needs it to build each VM's ISO).",
            "hint": "Install genisoimage on the SLEP host (the container image bakes it in — `slep update`).",
        })
    if not os.access(db.DATA_DIR, os.W_OK):
        warnings.append({
            "id": "data-dir",
            "severity": "critical",
            "title": "Data directory is not writable",
            "detail": f"{db.DATA_DIR} can't be written — runs and project files will fail.",
            "hint": "Check the volume mount and its ownership.",
        })
    return {"warnings": warnings}


# ------------------------------------------------------------------ engines (1-click install)
@app.get("/engines")
def engines_status(user: str = Depends(current_user)):
    """Install state of each automation engine (installed / installing)."""
    return {"engines": engines.status()}


@app.post("/engines/{engine}/install")
def engines_install(engine: str, user: str = Depends(require_superuser)):
    """Kick off a one-click install of a missing engine. Streams to its log."""
    if engine not in engines.ENGINES:
        raise HTTPException(status_code=404, detail="Unknown engine.")
    if engines.is_installed(engine):
        return {"status": "already-installed"}
    engines.start_install(engine)
    db.log_audit("engine_install", user, engine)
    return {"status": "started"}


@app.get("/engines/{engine}/install-log", response_class=PlainTextResponse)
def engines_install_log(engine: str, offset: int = 0, user: str = Depends(current_user)):
    if engine not in engines.ENGINES:
        raise HTTPException(status_code=404, detail="Unknown engine.")
    text, nxt = engines.install_log(engine, offset)
    st = engines.status()[engine]
    install_status = "installed" if st["installed"] else (st["last_status"] or "")
    return PlainTextResponse(text, headers={"X-Log-Next": str(nxt),
                                            "X-Install-Status": install_status})


# ---- Ansible Galaxy collections (one-click install of the modules snippets use)
@app.get("/engines/collections")
def collections_status(user: str = Depends(current_user)):
    """Installed Galaxy collections + the curated 'common' set the task snippets use."""
    return engines.collections_status()


@app.post("/engines/collections/install")
def collections_install(body: dict = Body(default={}), user: str = Depends(require_superuser)):
    """Install Galaxy collections via ansible-galaxy (defaults to the common set).
    Pass {"collections": ["ns.name", ...]} to choose. Streams to the collections log."""
    names = body.get("collections")
    names = list(names) if isinstance(names, list) and names else None
    try:
        engines.start_collections_install(names)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    db.log_audit("collections_install", user, ",".join(names) if names else "common")
    return {"status": "started"}


@app.get("/engines/collections/install-log", response_class=PlainTextResponse)
def collections_install_log(offset: int = 0, user: str = Depends(current_user)):
    text, nxt = engines.collections_install_log(offset)
    st = engines.collections_status()
    install_status = "installing" if st["installing"] else (st["last_status"] or "")
    return PlainTextResponse(text, headers={"X-Log-Next": str(nxt),
                                            "X-Install-Status": install_status})


# ------------------------------------------------------------------ distribute SSH key
@app.get("/keydist/public-key")
def keydist_public_key(user: str = Depends(current_user)):
    """SLEP's managed public key (generated on first use) — shown so an operator
    can also install it by hand if they prefer."""
    try:
        return {"public_key": keydist.ensure_key()}
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/inventories/{iid}/distribute-key")
def keydist_distribute(iid: int, request: Request, body: dict = Body(...),
                       user: str = Depends(require_superuser)):
    """Install SLEP's public key on the inventory's hosts (a selection via
    host_names, or all), authenticating once with the supplied SSH password
    through the inventory's jump host. On success a 'SLEP managed key' credential
    is (re)created for key-based runs. Streams progress to the distribute log.

    The guard is not a tenancy fix here — a system admin is 'admin' in every org
    — but the rule is "every /inventories/{iid} route goes through it", and that
    is the only version of the rule a test can keep true. It also makes an
    unknown inventory a 404 here the way it is everywhere else.
    """
    _guard_inventory(request, iid, "operator")
    names = body.get("host_names")
    only = list(names) if isinstance(names, list) else None
    # Validate the jump host: it is interpolated into an ssh ProxyCommand that /bin/sh
    # runs, so an unvalidated value here is a shell-injection vector (superuser-only, but
    # the inventory path already validates — close the gap).
    bastion = _validate_bastion(str(body.get("bastion") or "").strip())
    try:
        keydist.start_distribute(iid, only, str(body.get("username") or "").strip(),
                                 str(body.get("password") or ""), bastion)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    db.log_audit("keydist", user, f"inventory:{iid}")
    return {"status": "started"}


@app.get("/inventories/{iid}/distribute-key/log", response_class=PlainTextResponse)
def keydist_log(iid: int, request: Request, offset: int = 0,
                user: str = Depends(current_user)):
    # Reading a job log is a viewer action, but only within the inventory's own
    # org: the log names every host and address, the jump host, the credential
    # label and each host's SSH outcome.
    _guard_inventory(request, iid, "viewer")
    text, nxt = keydist.job_log(iid, offset)
    status = "running" if keydist.job_running(iid) else "done"
    return PlainTextResponse(text, headers={"X-Log-Next": str(nxt), "X-Run-Status": status})


@app.post("/inventories/{iid}/prepare-bastion")
def keydist_prepare_bastion(iid: int, request: Request, body: dict = Body(...),
                            user: str = Depends(require_superuser)):
    """Install SLEP's key on the inventory's jump host so the ProxyJump hop is
    key-based. Uses the bastion spec from the body (or the inventory's saved one)."""
    inv = _guard_inventory(request, iid, "operator")
    bastion = _validate_bastion(str(body.get("bastion") or inv.get("bastion") or "").strip())
    try:
        keydist.start_prepare_bastion(iid, bastion, str(body.get("password") or ""))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    db.log_audit("prepare_bastion", user, f"inventory:{iid}")
    return {"status": "started"}


@app.get("/inventories/{iid}/prepare-bastion/log", response_class=PlainTextResponse)
def keydist_prepare_bastion_log(iid: int, request: Request, offset: int = 0,
                                user: str = Depends(current_user)):
    _guard_inventory(request, iid, "viewer")
    key = f"{iid}-bastion"
    text, nxt = keydist.job_log(key, offset)
    status = "running" if keydist.job_running(key) else "done"
    return PlainTextResponse(text, headers={"X-Log-Next": str(nxt), "X-Run-Status": status})


@app.post("/inventories/{iid}/test-connection")
def keydist_test(iid: int, request: Request, body: dict = Body(default={}),
                 user: str = Depends(current_user)):
    """Probe SSH reachability of the inventory's hosts with a chosen credential
    (or the SLEP managed key), through the jump host. Streams a per-host report.

    Operator, not viewer: this opens SSH connections to the fleet. And the
    credential is a SEPARATE id the caller chooses — keydist.start_test loads it
    with include_secret=True and does no org check of its own — so the guard on
    the inventory is not enough on its own.
    """
    _guard_inventory(request, iid, "operator")
    names = body.get("host_names")
    only = list(names) if isinstance(names, list) else None
    cid = body.get("credential_id")
    if cid not in (None, ""):
        cred = db.get_credential(int(cid))
        if not cred:
            raise HTTPException(status_code=404, detail="Credential not found.")
        _guard_object_org(request, cred.get("org_id"), "operator")
    try:
        keydist.start_test(iid, only, cid)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {"status": "started"}


@app.get("/inventories/{iid}/test-connection/log", response_class=PlainTextResponse)
def keydist_test_log(iid: int, request: Request, offset: int = 0,
                     user: str = Depends(current_user)):
    _guard_inventory(request, iid, "viewer")
    key = f"{iid}-test"
    text, nxt = keydist.job_log(key, offset)
    status = "running" if keydist.job_running(key) else "done"
    return PlainTextResponse(text, headers={"X-Log-Next": str(nxt), "X-Run-Status": status})


# ------------------------------------------------------------------ create infrastructure
@app.get("/infra/providers")
def infra_providers(user: str = Depends(current_user)):
    """Provider + VM option menus for the Create Infrastructure wizard, plus a
    catalog of common cloud images to pick from for the base-image download."""
    return {"providers": infra.provider_schema(), "cloud_images": infra.CLOUD_IMAGES}


# Libvirt connection URIs are operator-supplied and handed to virsh / the terraform
# provider. The ssh transport honours params that run an arbitrary local/remote
# binary (command=, netcat=), and an arbitrary scheme/host is an SSRF vector. Allow
# only known qemu transports and reject the exec-capable params (keyfile/no_verify —
# which SLEP itself sets — stay allowed).
_LIBVIRT_URI_SCHEMES = {"qemu", "qemu+ssh", "qemu+tls", "qemu+tcp", "qemu+unix", "qemu+libssh", "qemu+libssh2"}
_LIBVIRT_URI_DENY_PARAMS = {"command", "netcat", "proxy"}


def _validate_libvirt_uri(uri: str) -> str:
    import urllib.parse
    u = str(uri or "").strip()
    if not u:
        raise HTTPException(status_code=400, detail="A hypervisor connection URI is required.")
    scheme = u.split("://", 1)[0].split(":", 1)[0].lower() if "://" in u else u.split(":", 1)[0].lower()
    if scheme not in _LIBVIRT_URI_SCHEMES:
        raise HTTPException(status_code=400,
                            detail=f"Unsupported hypervisor URI scheme '{scheme}'. Use qemu:///system or qemu+ssh:// / qemu+tls:// / qemu+tcp://.")
    parts = urllib.parse.urlsplit(u)
    params = {k.lower() for k, _ in urllib.parse.parse_qsl(parts.query)}
    bad = sorted(params & _LIBVIRT_URI_DENY_PARAMS)
    if bad:
        raise HTTPException(status_code=400,
                            detail=f"Hypervisor URI parameter(s) not allowed (they can run arbitrary commands): {', '.join(bad)}.")
    # The userinfo/host are later woven into an SSH ProxyCommand (the auto-derived
    # bastion) that ssh runs via /bin/sh — charset-validate them with the SAME safe
    # sets as a jump host so a metacharacter (';', '$', '|', space, leading '-') can't
    # survive urlsplit and break out. urlsplit raises on a malformed IPv6/port; treat
    # that as invalid too rather than letting it through.
    try:
        uinfo, host = parts.username, parts.hostname
    except ValueError:
        raise HTTPException(status_code=400, detail="Malformed hypervisor URI.")
    if uinfo and not _valid_user(uinfo):
        raise HTTPException(status_code=400,
                            detail="Invalid user in the hypervisor URI — use letters, digits, . _ - (no shell metacharacters).")
    if host and not _valid_host(host):
        raise HTTPException(status_code=400,
                            detail="Invalid host in the hypervisor URI — use a hostname, IPv4, or [IPv6] (no shell metacharacters).")
    return u


def _bastion_from_libvirt_uri(uri: str) -> str:
    """Derive an SSH jump host (user@host[:port]) from a libvirt qemu+ssh URI.
    Freshly-applied libvirt VMs sit on the hypervisor's private network (e.g. the
    192.168.x NAT), which SLEP — typically a container — can't route to directly.
    But SLEP CAN reach the hypervisor (that's how it drove the apply, and its
    managed key is already installed there), so the hypervisor is the natural
    bastion: Ansible reaches each VM via ProxyJump through it. Returns '' for a
    local (qemu:///system) or non-ssh transport, where no jump is needed."""
    import urllib.parse
    u = str(uri or "").strip()
    if not u.lower().startswith("qemu+ssh"):
        return ""
    parts = urllib.parse.urlsplit(u)
    host = parts.hostname or ""
    if not host:
        return ""
    hostpart = f"{parts.username}@{host}" if parts.username else host
    if parts.port:
        hostpart += f":{parts.port}"
    # Never return a raw URI-derived value: it lands on an inventory as the SSH jump
    # host and is woven into a ProxyCommand ssh runs via /bin/sh. Validate-and-drop so
    # a metacharacter-laden netloc can't become a command-injection sink even if it
    # somehow slipped past _validate_libvirt_uri (e.g. a URI scraped from a .tf file).
    return _safe_bastion(hostpart)


def _project_hypervisor_bastion(project_id: int) -> str:
    """Best-effort: derive the hypervisor SSH jump host for a libvirt infra project
    from the qemu+ssh connection URI baked into its generated Terraform on disk.
    Lets projects created BEFORE auto-jump-host (whose infra row has no stored
    bastion) still reach their VMs through the hypervisor — the URI is right there
    in the project's .tf files. Returns '' for local/non-ssh or a missing URI."""
    import re
    workdir = db.project_dir(project_id)
    for fn in ("variables.tf", "terraform.tfvars", "main.tf"):
        p = workdir / fn
        if not p.exists():
            continue
        try:
            txt = p.read_text()
        except OSError:
            continue
        m = re.search(r'qemu\+ssh://[^\s"\'&]+', txt)
        if m:
            return _bastion_from_libvirt_uri(m.group(0))
    return ""


def _slep_authorized_keys() -> list[str]:
    """The SLEP public keys a run might authenticate with, so we can bake ALL of
    them into a VM's cloud-init and never get 'Permission denied (publickey)' from
    a source mismatch:
      * the on-disk managed public key (what fresh generation bakes), and
      * the public half DERIVED from the 'SLEP managed key' credential — this is
        the exact key a cadence run uses, so baking it guarantees the login matches
        even if the on-disk key and the stored credential ever diverged (e.g. the
        key was regenerated after the credential was created).
    """
    from . import keydist
    try:
        keydist.sync_managed_credential()   # credential ⇄ on-disk key before we bake
    except Exception:  # noqa: BLE001
        pass
    keys = []
    try:
        mk = keydist.public_key() or keydist.ensure_key()
        if mk:
            keys.append(mk.strip())
    except Exception:  # noqa: BLE001
        pass
    try:
        for c in db.list_credentials(include_secret=True):
            if c.get("name") == keydist._CRED_NAME and c.get("secret"):
                pub = _derive_public_key(c["secret"])
                if pub:
                    keys.append(pub.strip())
                break
    except Exception:  # noqa: BLE001
        pass
    seen, out = set(), []
    for k in keys:
        if k and k not in seen:
            seen.add(k)
            out.append(k)
    return out


def _ensure_managed_key_in_cloudinit(project_id: int, emit=None) -> bool:
    """Ensure every SLEP public key (on-disk managed key AND the 'SLEP managed key'
    credential's derived key) is in the project's cloud-init authorized_keys, so
    VMs a (re-)apply creates accept SLEP's default credential. The cloud-init is
    written once at project creation and reused by every apply, so this patches it
    in place (idempotent, best-effort). Returns True if it changed the file."""
    keys = _slep_authorized_keys()
    ci = db.project_dir(project_id) / "cloudinit.cfg"
    if not keys or not ci.exists():
        return False
    try:
        text = ci.read_text()
    except OSError:
        return False
    missing = [k for k in keys if k not in text]
    if not missing:
        return False
    lines, out, i, inserted = text.splitlines(), [], 0, False
    while i < len(lines):
        ln = lines[i]
        out.append(ln)
        if not inserted and ln.strip() == "ssh_authorized_keys:":
            indent = ln[:len(ln) - len(ln.lstrip())]
            for k in missing:
                out.append(f"{indent}  - {k}")
            inserted = True
            if i + 1 < len(lines) and lines[i + 1].strip() == "[]":
                i += 1                      # drop the empty-list placeholder
        i += 1
    if not inserted:
        return False
    ci.write_text("\n".join(out) + ("\n" if text.endswith("\n") else ""))
    if emit:
        emit(f"-- SLEP: added {len(missing)} SLEP key(s) to this project's cloud-init — "
             "VMs this apply (re)creates will accept the default 'SLEP managed key' credential.")
    return True


def _refresh_infra_cloudinit(project_id: int, emit=None, password=None) -> bool:
    """Rebuild a project's cloudinit.cfg with the CURRENT generator — the robust
    setup script that GUARANTEES the login user exists with keys + sudo and sshd is
    up — while preserving every key already baked in and adding SLEP's own keys.

    The cloud-init is written once at project creation and reused by every apply,
    so a project created before these improvements keeps deploying a stale file
    (its `users:` block may be silently ignored by the base image → the account
    SSH connects as has no key → 'Permission denied'). Regenerating on apply brings
    it up to date without recreating the project. Best-effort; returns True if it
    changed the file."""
    import re
    meta = db.get_infra(project_id)
    ci = db.project_dir(project_id) / "cloudinit.cfg"
    if not meta or not ci.exists():
        return False
    try:
        text = ci.read_text()
    except OSError:
        return False
    # Preserve the keys already baked in (deploy / controller / typed), then add
    # SLEP's managed + credential-derived keys.
    keytypes = ("ssh-ed25519 ", "ssh-rsa ", "ecdsa-sha2-", "ssh-dss ", "sk-ssh-", "sk-ecdsa-")
    existing = []
    for ln in text.splitlines():
        s = ln.strip()
        if s.startswith("- "):
            s = s[2:].strip()
        if any(s.startswith(t) for t in keytypes):
            # Drop STALE SLEP-managed keys (comment 'slep-managed'): they're re-added
            # fresh from the CURRENT managed key below. Keeping the old ones is what made
            # the cloud-init accumulate a new slep-managed key on every apply after a key
            # regeneration. Non-SLEP keys (deploy credential, Controller, pasted) stay.
            if s.rstrip().endswith(" slep-managed"):
                continue
            existing.append(s)
    keys = existing + _slep_authorized_keys()
    # Bake the chosen deploy credential's public key too, so that stored credential
    # can log in (set from ⚙ Access). Deduped by _cloudinit.
    dcid = meta.get("deploy_credential_id")
    if dcid:
        cred = db.get_credential(int(dcid), include_secret=True)
        if cred and cred.get("kind") == "ssh":
            dpub = _derive_public_key(cred.get("secret") or "")
            if dpub:
                keys.append(dpub)
    # A literal public key pasted in Access (deduped/sanitised by _cloudinit).
    lit = (meta.get("deploy_public_key") or "").strip()
    if lit:
        keys.append(lit)
    ssh_user = (meta.get("ssh_user") or "").strip()
    if not ssh_user:
        m = re.search(r"name:\s*(\S+)", text)
        ssh_user = m.group(1) if m else "ubuntu"
    # Carry a previously-set password through (stored hashed in the old file),
    # unless the caller supplies a new plaintext one to (re)set. A new password is
    # hashed by _cloudinit; an empty string means "no change" (keep the old hash).
    pw_hash = ""
    m = re.search(r'hashed_passwd:\s*"([^"]+)"', text)
    if m:
        pw_hash = m.group(1)
    new_pw = (password or "").strip()
    if new_pw:
        new = infra._cloudinit(ssh_user, keys, password=new_pw)
    else:
        new = infra._cloudinit(ssh_user, keys, password="", hashed_password=pw_hash)
    if new.strip() == text.strip():
        return False
    ci.write_text(new)
    if emit:
        emit("-- SLEP: rebuilt this project's cloud-init to the current format "
             "(guaranteed local user + keys + sshd) so re-created VMs are reachable.")
    return True


def _libvirt_connect_hint(uri: str, err: str) -> str:
    """Translate a libvirt connection failure into the thing to actually do.

    This matters most against our OWN Server image. Sysible Server installs
    libvirt-daemon-system and qemu-system and enables libvirtd -- so every package
    is already there -- but the default `sysible` account is deliberately NOT in
    the `libvirt` group, because membership is root-equivalent and no shipped
    image should hand that out by default. The result is that pointing SLEP at a
    stock Sysible Server fails on

        error: Failed to connect socket to '/var/run/libvirt/libvirt-sock':
        Permission denied

    which reads as a file-permission problem and is not one. That exact wording
    already cost an evening on the VM disks, so name the cause here rather than
    passing the stderr through and letting it be guessed at a second time.

    Returns a sentence to append, or '' when the error is not one we recognise --
    an unrecognised failure must keep showing its own text, not a wrong guess."""
    import re as _re
    low = (err or "").lower()
    m = _re.match(r"qemu\+ssh://([^@/]+)@", uri or "")
    acct = m.group(1) if m else "the SSH account"
    sock = "libvirt-sock" in low or "libvirt/libvirt" in low

    if sock and "permission denied" in low:
        return (f"\n\nWhat this means: libvirt IS running, but '{acct}' may not talk to it. "
                f"This is not a file-permission problem. The account is not in the `libvirt` "
                f"group — and on Sysible Server that is deliberate: the default account is left "
                f"out because the group is root-equivalent. Fix it with “\U0001F6E0 Make this a "
                f"hypervisor” below, which adds it, or by hand on the host:\n"
                f"    sudo usermod -aG libvirt {acct}\n"
                f"The next SSH session picks up the new group; an open one does not.")
    if sock and ("no such file" in low or "connection refused" in low):
        return ("\n\nWhat this means: nothing is listening on the libvirt socket, so libvirtd is "
                "not installed or not started. “\U0001F6E0 Make this a hypervisor” below installs "
                "it for this host's distribution and starts it.")
    if "polkit" in low:
        return (f"\n\nWhat this means: libvirt wants to authorise '{acct}' interactively, and an "
                f"SSH connection has no desktop to ask. Putting the account in the `libvirt` group "
                f"removes the question:\n    sudo usermod -aG libvirt {acct}")
    if "permission denied (publickey" in low or "permission denied (publickey,password" in low:
        return ("\n\nWhat this means: the host refused SLEP's key, so this never reached libvirt. "
                "Use “\U0001F510 Install key with password” above once, and the URI will carry the "
                "key SLEP installed.")
    if "host key verification failed" in low or "remote host identification has changed" in low:
        return ("\n\nWhat this means: the SLEP host does not trust this host's SSH key (or it "
                "changed). A new key cannot be accepted from here — run `ssh-keyscan -H <host> >> "
                "~/.ssh/known_hosts` as the SLEP service account, or clear the stale entry.")
    if "could not resolve hostname" in low or "name or service not known" in low:
        return ("\n\nWhat this means: the name in the URI does not resolve from the SLEP host. "
                "Use an IP address, or add the host to DNS / /etc/hosts.")
    return ""


@app.post("/infra/test-hypervisor")
def infra_test_hypervisor(body: dict = Body(...), user: str = Depends(current_user)):
    """Probe a libvirt (KVM/QEMU) hypervisor connection before applying — runs a
    read-only `virsh -c <uri> version` so the operator can confirm reachability
    (local qemu:///system, or a remote qemu+ssh://host). When `network`/`pool` are
    given, also verifies those exist and are active — the two most common apply
    blockers (`can't retrieve network 'default'`, missing storage pool) — so they're
    caught in seconds instead of minutes into an apply. Never mutates anything."""
    import re
    import shutil
    uri = _validate_libvirt_uri(body.get("uri"))
    network = str(body.get("network") or "").strip()
    pool = str(body.get("pool") or "").strip()
    if not shutil.which("virsh"):
        return {"ok": False, "output":
                "`virsh` (libvirt-clients) isn't installed on the SLEP host, so the connection can't be "
                "probed here — Terraform apply will still use the URI. Install libvirt-clients to enable this test."}
    # qemu+ssh:// must not wedge waiting for input. That is keydist.libvirt_uri()'s
    # no_tty=1 on the URI below -- NOT anything in this environment. There was a
    # GIT_SSH_COMMAND line here claiming to do it; GIT_SSH_COMMAND is read by git,
    # never by virsh, so nothing set BatchMode and ssh prompted for a password.
    env = dict(os.environ)
    try:
        p = subprocess.run(
            ["virsh", "-c", keydist.libvirt_uri(uri), "--readonly", "version"],
            capture_output=True, text=True, timeout=25, env=env,
        )
        ok = p.returncode == 0
        out = (p.stdout + p.stderr).strip()
        if not ok:
            return {"ok": False,
                    "output": (out or "connection failed") + _libvirt_connect_hint(uri, out)}
        out = out or "connected."
        # Say which machine this hypervisor is, because it decides which cloud
        # images can boot on it and the operator otherwise has no way to see it.
        hv_arch = _hypervisor_arch(uri)
        if hv_arch:
            out += f"\n• architecture: {hv_arch} — cloud images must be built for {hv_arch}"

        def avail_names(listsub):
            try:
                r = subprocess.run(["virsh", "-c", keydist.libvirt_uri(uri), "--readonly", listsub, "--all", "--name"],
                                   capture_output=True, text=True, timeout=20, env=env)
                return [x.strip() for x in r.stdout.split("\n") if x.strip()]
            except Exception:  # noqa: BLE001
                return []

        # Preflight the resources the apply needs: the named network + storage pool
        # must exist and be active, or `libvirt_domain` / `libvirt_volume` fail. On a
        # miss, list what IS available so the operator knows what to use (e.g. this
        # host has 'homelab', not 'default').
        # Note the DIFFERENT liveness fields: `virsh net-info` prints "Active: yes",
        # but `virsh pool-info` prints "State: running" (no Active line) — using one
        # regex for both made every pool read as INACTIVE even when running.
        for label, sub, listsub, name, active_re in (
                ("network", "net-info", "net-list", network, r"Active:\s+yes"),
                ("storage pool", "pool-info", "pool-list", pool, r"State:\s+running")):
            if not name:
                continue
            try:
                c2 = subprocess.run(["virsh", "-c", keydist.libvirt_uri(uri), "--readonly", sub, name],
                                    capture_output=True, text=True, timeout=20, env=env)
            except subprocess.TimeoutExpired:
                out += f"\n• {label} '{name}': check timed out"
                continue
            if c2.returncode != 0:
                avail = avail_names(listsub)
                out += f"\n• {label} '{name}': ✗ MISSING" + (f" — available: {', '.join(avail)}" if avail else " (none defined)")
                ok = False
            elif not re.search(active_re, c2.stdout):
                out += f"\n• {label} '{name}': ✗ defined but INACTIVE — start it (virsh {sub.split('-')[0]}-start {name})"
                ok = False
            else:
                out += f"\n• {label} '{name}': ✓"
        # Hardware virtualisation. The connection, the network and the pool can all
        # be perfect on a host that will only ever run VMs under software emulation
        # -- which looks like a working hypervisor right up to the point the VMs are
        # unusably slow. Say it HERE, when it is cheap to fix, rather than letting
        # the first apply be where it is discovered.
        from .runners.terraform_runner import libvirt_acceleration
        accel, why = libvirt_acceleration(uri)
        if accel == "kvm":
            out += "\n• Hardware virtualisation: ✓ KVM"
        elif accel == "tcg":
            out += ("\n• Hardware virtualisation: ✗ NONE — " + why + ". VMs would run about ten "
                    "times slower, so a build will be refused. If the hypervisor is itself a VM, "
                    "enable nested virtualisation on its host; on bare metal, enable VT-x/AMD-V "
                    "in the firmware.")
            ok = False
        else:
            out += "\n• Hardware virtualisation: could not be checked (" + why + ")"
        return {"ok": ok, "output": out}
    except subprocess.TimeoutExpired:
        return {"ok": False, "output":
                "timed out after 25s — the hypervisor didn't respond. For qemu+ssh:// check SSH reachability "
                "and that the host key is already trusted on the SLEP host (a new key can't be accepted here)."}
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "output": str(e)}


@app.post("/infra/hypervisor-volumes")
def infra_hypervisor_volumes(body: dict = Body(...), user: str = Depends(current_user)):
    """List the storage volumes (disk images) in a pool on a libvirt hypervisor —
    `virsh -c <uri> --readonly vol-list <pool>` — so the Create-Infrastructure
    wizard can offer the images ALREADY on the hypervisor as a dropdown instead of
    typing a name. Read-only; never mutates anything. Returns {ok, volumes, output}."""
    import shutil
    uri = _validate_libvirt_uri(body.get("uri"))
    pool = str(body.get("pool") or "default").strip() or "default"
    if not shutil.which("virsh"):
        return {"ok": False, "volumes": [],
                "output": "`virsh` (libvirt-clients) isn't installed on the SLEP host — type the volume name instead."}
    try:
        # NOTE: no `--name` — older virsh builds reject it on vol-list ("doesn't support
        # option --name"). Parse the default two-column (Name / Path) table instead,
        # which works on every version; the volume name is the first column.
        p = subprocess.run(["virsh", "-c", keydist.libvirt_uri(uri), "--readonly", "vol-list", pool],
                           capture_output=True, text=True, timeout=25, env=dict(os.environ))
    except subprocess.TimeoutExpired:
        return {"ok": False, "volumes": [], "output": "timed out talking to the hypervisor."}
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "volumes": [], "output": str(e)}
    if p.returncode != 0:
        return {"ok": False, "volumes": [], "output": (p.stderr or p.stdout or "vol-list failed").strip()}
    # First column of each data row is the volume name; drop the header + separator.
    vols = []
    for ln in p.stdout.splitlines():
        ln = ln.strip()
        if not ln or ln.startswith("Name") or set(ln) <= set("-"):
            continue
        vols.append(ln.split()[0])
    vols = [v for v in vols if not v.endswith("-ci.iso") and (
        v.endswith((".qcow2", ".img", ".raw", ".qcow", ".vmdk")) or "." not in v)]
    return {"ok": True, "volumes": sorted(vols), "output": f"{len(vols)} image(s) in pool '{pool}'."}


def _looks_like_auth_failure(msg: str) -> bool:
    """Did this virsh failure come from authentication rather than from the host?

    One "Refresh from the host" asks for networks AND pools. With the URI now
    carrying no_tty=1 (keydist.libvirt_uri) neither call can try a password, but a
    host that has not been given SLEP's key still records one refused publickey per
    call -- and the second call cannot possibly succeed when the first was refused
    for credentials. So stop after the first: half the entries in the hypervisor's
    auth log, and the operator reads the real reason instead of two copies of it.

    Only this case is worth short-circuiting on; an unreachable or merely slow host
    may well answer the second call. Shared with the UI's own classifier, which
    decides whether to offer the key install.
    """
    return bool(re.search(r"permission denied|publickey|authentication fail",
                          str(msg or ""), re.I))


@app.post("/infra/hypervisor-networks")
def infra_hypervisor_networks(body: dict = Body(...), user: str = Depends(current_user)):
    """List the virtual networks and storage pools on a libvirt hypervisor (virsh
    net-list / pool-list, --all) so the wizard can offer what ACTUALLY exists as
    dropdowns — the two most common apply blockers are naming a network/pool that
    isn't there (the host calls it 'homelab', not 'default') or one that's defined
    but inactive. Each entry carries {name, active} so the UI can flag and offer to
    start an inactive one. Read-only; never mutates. Returns {ok, networks, pools}."""
    import shutil
    uri = _validate_libvirt_uri(body.get("uri"))
    if not shutil.which("virsh"):
        return {"ok": False, "networks": [], "pools": [],
                "output": "`virsh` (libvirt-clients) isn't installed on the SLEP host — type the names instead."}

    def _list(kind):
        try:
            p = subprocess.run(["virsh", "-c", keydist.libvirt_uri(uri), "--readonly", kind, "--all"],
                               capture_output=True, text=True, timeout=25, env=dict(os.environ))
        except Exception as e:  # noqa: BLE001
            return None, str(e)
        if p.returncode != 0:
            return None, (p.stderr or p.stdout or f"{kind} failed").strip()[:200]
        out = []
        for line in p.stdout.splitlines():
            s = line.strip()
            if not s or s.startswith("Name") or set(s) <= set("- "):
                continue
            parts = s.split()
            if len(parts) < 2:
                continue
            out.append({"name": parts[0], "active": parts[1].lower() == "active"})
        return out, None

    # ONE FAILURE IS ENOUGH. Each virsh call spawns its own ssh, and a host that
    # refuses our credentials refuses them three times (ssh's default
    # NumberOfPasswordPrompts) -- so running pool-list after net-list has already
    # been refused costs SIX failed logins for one click. Sysible Server ships
    # fail2ban with maxretry=5, so a single "Refresh from the host" banned the
    # SLEP host from the hypervisor it manages for an hour. Reported as "I'm
    # banned again" and "is something spamming the server?". It was us.
    nets, nerr = _list("net-list")
    if nets is None and _looks_like_auth_failure(nerr):
        return {"ok": False, "networks": [], "pools": [], "output": nerr}
    pools, perr = _list("pool-list")
    if nets is None and pools is None:
        return {"ok": False, "networks": [], "pools": [], "output": nerr or perr or "couldn't reach the hypervisor."}
    return {"ok": True, "networks": nets or [], "pools": pools or [],
            "output": f"{len(nets or [])} network(s), {len(pools or [])} pool(s)."}


def _virsh_activate(uri: str, kind: str, name: str):
    """Start a defined-but-inactive pool or network, and make it survive a reboot.

    One helper for both because they are the same operation on two object types
    (`virsh pool-start` / `virsh net-start`, then the matching `-autostart`), and
    the pool half shipped alone: a network defined but INACTIVE fails an apply
    exactly as a pool does, and the operator was told nothing and offered nothing.
    `kind` is 'pool' or 'net'; it is never taken from the request."""
    import shutil
    assert kind in ("pool", "net"), kind
    noun = "pool" if kind == "pool" else "network"
    if not name:
        raise HTTPException(status_code=400, detail=f"A {noun} name is required.")
    if not shutil.which("virsh"):
        return {"ok": False, "output": f"`virsh` isn't installed on the SLEP host — run "
                                       f"`virsh {kind}-start {name}` on the hypervisor."}
    try:
        p = subprocess.run(["virsh", "-c", keydist.libvirt_uri(uri), f"{kind}-start", name],
                           capture_output=True, text=True, timeout=25, env=dict(os.environ))
        auto = subprocess.run(["virsh", "-c", keydist.libvirt_uri(uri), f"{kind}-autostart", name],
                              capture_output=True, text=True, timeout=15, env=dict(os.environ))
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "output": str(e)}
    ok = p.returncode == 0 or "already active" in (p.stderr or "").lower()
    if not ok:
        return {"ok": False,
                "output": (p.stderr or p.stdout or f"{kind}-start failed").strip()[:200]}
    # AUTOSTART IS THE HALF THAT SURVIVES A REBOOT, and its exit status used to be
    # discarded -- so an autostart that failed still reported "set to start on boot".
    # The operator loses the pool again at the next hypervisor reboot, having been
    # told that the one-click fix had dealt with exactly that. Report the two halves
    # separately. ok stays True either way: the object IS active, which is what was
    # asked for, and turning a working start into a failure would send the operator
    # to the host to fix something that is already done.
    if auto.returncode == 0:
        return {"ok": True,
                "output": f"\u2713 {noun} '{name}' is active, and set to start on boot."}
    why = (auto.stderr or auto.stdout or "").strip().splitlines()
    return {"ok": True,
            "output": (f"\u2713 {noun} '{name}' is active — but it is NOT set to start on "
                       f"boot, so it will be inactive again after the hypervisor reboots. "
                       f"Run `virsh {kind}-autostart {name}` there."
                       + (f" ({why[0][:160]})" if why else ""))}


@app.post("/infra/hypervisor-pool-start")
def infra_hypervisor_pool_start(body: dict = Body(...), user: str = Depends(require_operator)):
    """Start (activate) a defined-but-inactive storage pool on the hypervisor —
    `virsh pool-start <pool>` — the one-click fix for the 'pool defined but INACTIVE'
    preflight failure, so the operator doesn't have to SSH to the host to run it.
    Also flips autostart on so it survives a hypervisor reboot."""
    return _virsh_activate(_validate_libvirt_uri(body.get("uri")), "pool",
                           infra._one_line(str(body.get("pool") or "")).strip())


@app.post("/infra/hypervisor-net-start")
def infra_hypervisor_net_start(body: dict = Body(...), user: str = Depends(require_operator)):
    """Start (activate) a defined-but-inactive virtual network — the twin of the
    pool fix above, which shipped without it.

    libvirt will not attach an interface to an inactive network, so the apply dies
    on the first domain; and because the wizard's dropdown only appended
    '— inactive' to the option text, an operator who picked the host's real network
    saw nothing wrong and got no button. Same one click, same autostart."""
    return _virsh_activate(_validate_libvirt_uri(body.get("uri")), "net",
                           infra._one_line(str(body.get("network") or "")).strip())


def _virsh_list_domains(uri: str):
    """Read the domains on a libvirt hypervisor (`virsh list --all`). Returns
    (list[{id,name,state}], None) or (None, error_message)."""
    import shutil
    if not shutil.which("virsh"):
        return None, "`virsh` (libvirt-clients) isn't installed on the SLEP host."
    try:
        p = subprocess.run(["virsh", "-c", keydist.libvirt_uri(uri), "--readonly", "list", "--all"],
                           capture_output=True, text=True, timeout=25, env=dict(os.environ))
    except subprocess.TimeoutExpired:
        return None, "timed out after 25s — the hypervisor didn't respond (check it's up and SSH-reachable)."
    except Exception as e:  # noqa: BLE001
        return None, str(e)
    if p.returncode != 0:
        return None, (p.stderr or p.stdout or "virsh failed").strip()[:300]
    doms = []
    for line in p.stdout.splitlines():
        s = line.strip()
        if not s or s.startswith("Id ") or set(s) <= set("- "):
            continue
        parts = s.split()
        if len(parts) < 3:
            continue
        doms.append({"id": parts[0], "name": parts[1], "state": " ".join(parts[2:])})
    return doms, None


def _libvirt_uri_for_project(project_id: int) -> str:
    """Pull the libvirt connection URI baked into a project's variables.tf.

    Re-validate on READ, not just at POST /infra: an operator can later write_file a
    variables.tf with a hostile `qemu+ssh://…?command=…` URI, and a destroy/list sweep
    would otherwise hand it to `virsh -c`. Fail closed (return '') if the on-disk value
    doesn't pass the same allow-list, so the sweep never runs an unvetted URI."""
    import re
    vf = db.project_dir(project_id) / "variables.tf"
    if not vf.exists():
        return ""
    m = re.search(r'variable\s+"uri"\s*\{[^}]*?default\s*=\s*"([^"]*)"', vf.read_text(), re.S)
    uri = m.group(1) if m else ""
    if uri:
        try:
            _validate_libvirt_uri(uri)
        except Exception:  # noqa: BLE001 — tampered/unsafe on-disk uri
            return ""
    return uri


@app.post("/infra/list-vms")
def infra_list_vms(body: dict = Body(...), user: str = Depends(require_operator)):
    """List the domains on a libvirt hypervisor from an ad-hoc URI (the Create form)."""
    uri = _validate_libvirt_uri(body.get("uri"))
    doms, err = _virsh_list_domains(uri)
    return {"ok": err is None, "vms": doms or [], "output": err or ""}


@app.post("/infra/{project_id}/vms")
def infra_project_vms(project_id: int, request: Request, user: str = Depends(require_operator)):
    """List the VMs on the hypervisor this infra project targets (its var.uri) — so
    the operator can see what's actually running without SSHing to the host."""
    _guard_project(request, project_id, "operator")
    if not db.get_project(project_id):
        raise HTTPException(status_code=404, detail="Project not found.")
    uri = _libvirt_uri_for_project(project_id)
    if not uri:
        raise HTTPException(status_code=400, detail="This project has no libvirt connection URI (not a libvirt project?).")
    _validate_libvirt_uri(uri)
    doms, err = _virsh_list_domains(uri)
    return {"ok": err is None, "vms": doms or [], "output": err or "", "uri": uri}


@app.post("/infra/hypervisor-key")
def infra_hypervisor_key(user: str = Depends(require_operator)):
    """Return SLEP's ONE managed SSH key — the same key baked into every VM's
    cloud-init and used for the jump-host hop. There is deliberately a single key
    for everything: install its public half on the hypervisor once (via the returned
    public_key, or the password-install flow) and that one key authenticates the
    `qemu+ssh://…?keyfile=…` hypervisor connection, the ProxyCommand jump to the
    VMs, and the Ansible login on the VMs themselves. One key installed once — no
    per-purpose keys to keep in sync. It lives on the data volume, so it survives
    image rebuilds."""
    try:
        pub = keydist.ensure_key()          # generates the managed pair on first use
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=500, detail=f"Couldn't prepare SLEP's managed key: {e}")
    keyfile = keydist.managed_key_path()
    if not pub or not keyfile:
        raise HTTPException(status_code=500, detail="SLEP's managed key isn't available (ssh-keygen missing?).")
    return {"public_key": pub, "keyfile": keyfile}


def _managed_key_credential_id():
    """Id of the 'SLEP managed key' credential, or None."""
    for c in db.list_credentials():
        if c.get("name") == keydist._CRED_NAME:
            return c["id"]
    return None


@app.get("/infra/managed-key")
def infra_managed_key(user: str = Depends(require_operator)):
    """Describe SLEP's ONE managed key — its public half + fingerprint, whether it
    exists on disk, and whether the matching credential is present. The fingerprint
    lets you tell the CURRENT key from a stale one baked into older VMs (the usual
    cause of 'none of the SLEP keys work': the on-disk key drifted from what's
    deployed)."""
    return {
        "exists": bool(keydist.managed_key_path()),
        "public_key": keydist.public_key(),
        "fingerprint": keydist.fingerprint(),
        "credential_id": _managed_key_credential_id(),
        "path": keydist.managed_key_path(),
    }


@app.post("/infra/managed-key/regenerate")
def infra_managed_key_regenerate(user: str = Depends(require_operator)):
    """RESET SLEP's managed key: mint a brand-new keypair and re-sync the credential
    to it. Use when the deployed key drifted from the on-disk one. The OLD key stops
    working immediately, so afterwards you must re-install the new key on each
    hypervisor (Install key with password) and re-apply so VMs bake it in. Returns
    the new public key + fingerprint."""
    try:
        pub = keydist.regenerate_key()
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=500, detail=f"Couldn't regenerate the key: {e}")
    db.log_audit("managed_key_regenerated", user, "SLEP managed key reset")
    return {"public_key": pub, "fingerprint": keydist.fingerprint(),
            "note": "New key generated. Re-install it on your hypervisor(s) and re-apply so VMs pick it up — "
                    "the previous key no longer authenticates."}


@app.delete("/infra/managed-key")
def infra_managed_key_delete(user: str = Depends(require_operator)):
    """Remove SLEP's managed key entirely — the on-disk keypair AND the 'SLEP managed
    key' credential. SLEP will mint a fresh one the next time it needs a key (e.g. an
    infra apply or a key-install), so this is a clean slate, not a permanent removal.
    Deployed copies (hypervisor authorized_keys, VM cloud-init) are not touched."""
    removed = keydist.remove_key()
    cid = _managed_key_credential_id()
    if cid:
        db.delete_credential(cid)
    db.log_audit("managed_key_removed", user, f"on-disk={removed} credential={'yes' if cid else 'no'}")
    return {"removed": removed, "credential_removed": bool(cid)}


@app.post("/infra/install-hypervisor-key")
def infra_install_hypervisor_key(request: Request, body: dict = Body(...), user: str = Depends(require_operator)):
    """Install SLEP's managed hypervisor public key onto a remote KVM host using a
    one-time SSH password — the missing half of the two-step flow. Key auth to a
    brand-new hypervisor can't work until the key is on it, and installing the key
    the manual way needs SSH that already works: a chicken-and-egg. This breaks it —
    SLEP logs in once with the password (never stored) and appends its key to the
    host's authorized_keys, so every connection after is key-only.

    `password` may be a literal or a Vault variable (`vault.NAME`), so the secret
    doesn't ride in the clear. Requires `sshpass` on the SLEP host; without it we
    return the manual copy command instead of failing silently."""
    import shutil
    # Same validation as every other hypervisor-over-SSH action, including the guard
    # that stops a Vault reference being used as a decryption oracle against an
    # operator-chosen host. One copy, so it cannot be enforced in three places
    # out of four.
    host, ssh_user, port, pw = _hypervisor_ssh_target(request, body, user, "hypervisor_key_vault_pw")
    if not pw:
        raise HTTPException(status_code=400, detail="A password is required to install the key.")
    # ONE key for everything: SLEP's managed key (also baked into VMs + used for the
    # jump hop). Install its public half here so key auth to the hypervisor works.
    keyinfo = infra_hypervisor_key(user=user)   # {public_key, keyfile}
    pub = keyinfo["public_key"]
    keyfile = keyinfo["keyfile"]
    # For qemu+ssh://<user>@host/system to *manage* VMs, the account must reach the
    # system libvirtd socket — i.e. be in the libvirt group (or the connection
    # authenticates but every virsh call is denied). Add the account to the common
    # libvirt/kvm groups via sudo, reading the sudo password from stdin (-S). This
    # makes the login account a working libvirt-management account; harmless/no-op
    # if it's already a member or is root. Group names vary by distro, so try the
    # usual set best-effort. `id` at the end reports the resulting membership.
    install = (
        "umask 077; mkdir -p ~/.ssh; "
        f"grep -qxF '{pub}' ~/.ssh/authorized_keys 2>/dev/null || echo '{pub}' >> ~/.ssh/authorized_keys; "
        "chmod 700 ~/.ssh; chmod 600 ~/.ssh/authorized_keys; "
        "if [ \"$(id -u)\" -ne 0 ]; then "
        "for g in libvirt libvirtd libvirt-qemu kvm; do "
        "getent group \"$g\" >/dev/null 2>&1 && sudo -S -p '' usermod -aG \"$g\" \"$(id -un)\" >/dev/null 2>&1; "
        "done; fi; "
        "id -nG 2>/dev/null | tr ' ' ,")
    if not shutil.which("sshpass"):
        return {"ok": False, "need_manual": True, "public_key": pub, "keyfile": keyfile,
                "output": "`sshpass` isn't installed on the SLEP host, so the password install can't run here. "
                          "Run the copy command shown above once on the hypervisor instead — after that, key auth works."}
    env = dict(os.environ)
    env["SSHPASS"] = pw   # -e reads it from the env, so it never lands in argv/ps
    cmd = ["sshpass", "-e", "ssh", "-p", port,
           "-o", "StrictHostKeyChecking=no", "-o", "UserKnownHostsFile=/dev/null",
           "-o", "PreferredAuthentications=password", "-o", "PubkeyAuthentication=no",
           "-o", "ConnectTimeout=15", "-o", "NumberOfPasswordPrompts=1",
           f"{ssh_user}@{host}", install]
    try:
        # The sudo password goes in on stdin (sudo -S consumes the first line); the
        # SSH password comes from SSHPASS. Two channels, neither on the command line.
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=30, env=env,
                           input=(pw + "\n"))
    except subprocess.TimeoutExpired:
        return {"ok": False, "output": f"Timed out connecting to {ssh_user}@{host}:{port}."}
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "output": f"Couldn't run the install: {e}"}
    if p.returncode == 0:
        db.log_audit("hypervisor_key_installed", user, f"{ssh_user}@{host}:{port}")
        groups = (p.stdout or "").strip().splitlines()[-1] if (p.stdout or "").strip() else ""
        has_libvirt = any(g in groups.split(",") for g in ("libvirt", "libvirtd", "libvirt-qemu")) or ssh_user == "root"
        note = (" The account can reach libvirt." if has_libvirt
                else " ⚠ The account is NOT in a libvirt group yet — qemu+ssh can log in but may not "
                     "manage VMs. Add it on the host: sudo usermod -aG libvirt " + ssh_user + " (then re-login).")
        return {"ok": True, "public_key": pub, "keyfile": keyfile,
                "output": f"✓ SLEP's key is installed on {ssh_user}@{host}, and connections to it now "
                          f"authenticate with that key." + note + " Test the connection."}
    err = (p.stderr or p.stdout or "").strip()
    # Scrub any echo of the password from the returned error, just in case.
    if pw:
        err = err.replace(pw, "***")
    return {"ok": False, "output": err[:400] or "Password install failed (check the user/password)."}


# ---------------------------------------------------------------- hypervisors
#
# Making a plain Linux host into a hypervisor, and keeping its storage usable.
# SLEP drives hypervisors it does not own, and until now it could only *test* a
# connection, *list* what was already there and *start* a pool somebody else had
# defined. A freshly installed host had no pool, no network and usually no libvirt
# at all, and the first sign of it was a Terraform apply dying halfway through.
#
# Nothing here is Debian-specific: hypervisor.py resolves the package family off
# /etc/os-release's ID/ID_LIKE chain, so Linux Mint and Sysible Server reach the
# same package set without being named, and RHEL/SUSE/Arch/Alpine have their own.

def _hypervisor_ssh_target(request: Request, body: dict, user: str, audit_tag: str):
    """Validate the {host,user,port,password} every hypervisor-over-SSH action takes.

    Factored out of infra_install_hypervisor_key: four endpoints need exactly this
    and a copy each is how the Vault-reference guard below ends up enforced in
    three places out of four."""
    import re
    # A SAVED hypervisor may stand in for the four fields. Resolved here, in the
    # one validator all five action endpoints already go through, so picking a
    # host from the new Hypervisors page reaches exactly the same checks as typing
    # it -- including the org guard, which is why it is resolved rather than
    # trusted: an id from one organization must not act on another's host.
    hid = body.get("hypervisor_id")
    if hid not in (None, "", 0, "0"):
        try:
            hv = db.get_hypervisor(int(hid))
        except (TypeError, ValueError):
            raise HTTPException(status_code=400, detail="That hypervisor id looks invalid.")
        if not hv:
            raise HTTPException(status_code=404, detail="Hypervisor not found.")
        _guard_object_org(request, hv.get("org_id"), "operator")
        body = dict(body)
        body.setdefault("host", hv.get("host") or "")
        body.setdefault("user", hv.get("username") or "root")
        body.setdefault("port", str(hv.get("port") or 22))
        # THE SAVED SECRET, when this call brought no password of its own. It is
        # marked as coming from the record, because the two are not the same act:
        # a reference in a REQUEST lets the caller choose the host and the secret
        # together, which is the decryption oracle the admin gate below exists
        # for. One saved on the record was chosen for this host, in advance, by
        # someone who already held that authority -- and the record is org-guarded
        # above. Gating it again would mean an administrator could set it up and
        # nobody could use it.
        if not str(body.get("password") or "").strip() and (hv.get("sudo_secret") or ""):
            body["password"] = hv["sudo_secret"]
            body["_password_from_record"] = True
    host = infra._one_line(str(body.get("host") or "")).strip()
    if host:
        # allow_bare_ipv6: this host goes to ssh as an argument, not into a URI.
        _p = _host_problem(host, allow_bare_ipv6=True)
        if _p:
            raise HTTPException(status_code=400, detail=_p)
    ssh_user = infra._one_line(str(body.get("user") or "root")).strip() or "root"
    if not re.fullmatch(r"[A-Za-z0-9._\-]+", ssh_user):
        raise HTTPException(status_code=400, detail="That SSH user looks invalid.")
    port = str(body.get("port") or "22").strip() or "22"
    if not host:
        raise HTTPException(status_code=400, detail="A host is required.")
    if not port.isdigit():
        raise HTTPException(status_code=400, detail="Port must be a number.")
    raw = str(body.get("password") or "").strip()
    # Defense in depth: a Vault plaintext resolved here is offered as the SSH password
    # to an operator-CHOSEN external host — a cross-org decryption oracle in the wrong
    # hands. Restrict stored secrets to a system admin and audit-log the secret name; a
    # literal password is unchanged (any operator). Resolution is org-scoped besides.
    #
    # ON WHAT WAS RESOLVED, not on how it was spelled. This asked
    # _secret_ref_name(), which knew only `vault.NAME`, while the plaintext came
    # from the resolver, which also takes `secrets.NAME` and a bare name — so the
    # spelling the field's own placeholder recommends skipped both the 403 and the
    # audit line and decrypted anyway. Resolving first and gating on the answer
    # cannot drift: anything that yields a stored secret is a stored secret.
    # The plaintext is discarded by the raise, and nothing has been sent anywhere.
    pw, used_secret = _resolve_secret_ref_named(
        raw, org_ids=_visible_org_ids(request)) if raw else ("", "")
    if used_secret and body.get("_password_from_record"):
        # Still audited -- delegation is not an excuse to stop recording which
        # secret was decrypted for which host.
        db.log_audit(audit_tag, user, f"{used_secret} (saved on hypervisor) → {ssh_user}@{host}:{port}")
    elif used_secret:
        if not _is_system_admin(_session_or_401(request)["role"]):
            raise HTTPException(status_code=403,
                                detail="Only a system administrator may use a stored secret as the "
                                       "password here — enter the host password directly instead.")
        db.log_audit(audit_tag, user, f"{used_secret} → {ssh_user}@{host}:{port}")
    if raw and not pw:
        raise HTTPException(status_code=400,
                            detail=f"Vault variable '{raw}' not found — add it under Secrets first, "
                                   f"or enter the host password directly.")
    return host, ssh_user, port, pw


def _sh_quote(v: str) -> str:
    """One POSIX single-quoted word. env_prefix is PREPENDED to the script as
    shell assignments and the result is run as root on a remote host, so a value
    carrying a quote would close the assignment and execute whatever followed.
    The usual trick: end the quote, an escaped quote, reopen."""
    return "'" + str(v or "").replace("'", "'\\''") + "'"


def _check_names(request: Request, body: dict):
    """(network, pool) for a readiness check: the saved hypervisor's own names,
    overridable per call, falling back to 'default' for a record written before
    those fields existed."""
    net = infra._one_line(str(body.get("network") or "")).strip()
    pool = infra._one_line(str(body.get("pool") or "")).strip()
    hid = body.get("hypervisor_id")
    if (not net or not pool) and hid not in (None, "", 0, "0"):
        try:
            hv = db.get_hypervisor(int(hid)) or {}
        except (TypeError, ValueError):
            hv = {}
        if hv:
            _guard_object_org(request, hv.get("org_id"), "operator")
            net = net or (hv.get("network") or "")
            pool = pool or (hv.get("pool") or "")
    return (net or "default"), (pool or "default")


def _run_on_hypervisor(host: str, ssh_user: str, port: str, pw: str, script: str,
                       env_prefix: str = "", timeout: int = 600):
    """Run a POSIX sh script on a hypervisor over SSH. Returns (ok, stdout, error).

    The password rides on stdin, which the script reads as its first line for sudo —
    never in argv, so it is not in `ps` on the host. Script PARAMETERS come in as
    shell assignments prepended to the script rather than positional args, because
    stdin is already taken by the password and `sh -s` would want it too.

    SLEP's managed key is tried first; sshpass is only used when a password is the
    only way in. Both paths still feed the password to the script for sudo."""
    import shutil
    keyfile = ""
    try:
        keyfile = infra_hypervisor_key(user=ssh_user).get("keyfile") or ""
    except Exception:  # noqa: BLE001 - no managed key yet is not fatal; fall back to the password
        keyfile = ""
    remote = (env_prefix + "\n" + script) if env_prefix else script
    common = ["-p", port, "-o", "StrictHostKeyChecking=no", "-o", "UserKnownHostsFile=/dev/null",
              "-o", "ConnectTimeout=15"]
    attempts = []
    if keyfile and os.path.exists(keyfile):
        attempts.append(["ssh", "-i", keyfile, "-o", "BatchMode=yes",
                         "-o", "PreferredAuthentications=publickey"] + common
                        + [f"{ssh_user}@{host}", remote])
    if pw and shutil.which("sshpass"):
        attempts.append(["sshpass", "-e", "ssh", "-o", "PreferredAuthentications=password",
                         "-o", "PubkeyAuthentication=no", "-o", "NumberOfPasswordPrompts=1"]
                        + common + [f"{ssh_user}@{host}", remote])
    if not attempts:
        return False, "", ("No way in to the host: SLEP has no managed key on it yet and "
                           + ("`sshpass` isn't installed on the SLEP host, so a password can't be used either."
                              if pw else "no password was given. Install SLEP's key first, or supply a password."))
    env = dict(os.environ)
    if pw:
        env["SSHPASS"] = pw
    last = ""
    for cmd in attempts:
        try:
            p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout,
                               env=env, input=(pw + "\n") if pw else "\n")
        except subprocess.TimeoutExpired:
            return False, "", (f"Timed out after {timeout}s on {ssh_user}@{host}:{port}. "
                               "Installing packages on a slow link can take a while — try again, "
                               "or run it on the host directly.")
        except Exception as e:  # noqa: BLE001
            last = f"Couldn't run it: {e}"
            continue
        out = p.stdout or ""
        if hypervisor.MARK in out:
            # The script ran and reported. A non-zero exit just means it stopped at a
            # failed step, which the steps themselves describe far better than rc.
            return True, out, ""
        last = (p.stderr or p.stdout or "").strip()
        if pw:
            last = last.replace(pw, "***")
    return False, "", (last[:400] or "The host didn't run the script (check the user, password and port).")


def _stream_on_hypervisor(host: str, ssh_user: str, port: str, pw: str, script: str,
                          env_prefix: str = "", timeout: int = 900):
    """_run_on_hypervisor's twin, yielding the host's output AS IT ARRIVES.

    The blocking one returns only when the host has finished, which for a provision
    is up to fifteen minutes with nothing whatever on screen -- reported as
    "preparing the host should show some kind of progress bar, terminal or logs or
    something". The script already narrates itself one marker line per step; all
    that was missing was a way for those lines to reach the browser before the end.

    Same auth ladder as the blocking version (managed key first, password second)
    and the same stdin contract. The fallback is visible rather than silent: a
    first attempt that never ran the script says so in the stream, because by then
    its output has already been sent and cannot be taken back.
    """
    import shutil
    keyfile = ""
    try:
        keyfile = infra_hypervisor_key(user=ssh_user).get("keyfile") or ""
    except Exception:  # noqa: BLE001 - no managed key yet is not fatal
        keyfile = ""
    remote = (env_prefix + "\n" + script) if env_prefix else script
    common = ["-p", port, "-o", "StrictHostKeyChecking=no", "-o", "UserKnownHostsFile=/dev/null",
              "-o", "ConnectTimeout=15"]
    attempts = []
    if keyfile and os.path.exists(keyfile):
        attempts.append(["ssh", "-i", keyfile, "-o", "BatchMode=yes",
                         "-o", "PreferredAuthentications=publickey"] + common
                        + [f"{ssh_user}@{host}", remote])
    if pw and shutil.which("sshpass"):
        attempts.append(["sshpass", "-e", "ssh", "-o", "PreferredAuthentications=password",
                         "-o", "PubkeyAuthentication=no", "-o", "NumberOfPasswordPrompts=1"]
                        + common + [f"{ssh_user}@{host}", remote])
    if not attempts:
        yield ("No way in to the host: SLEP has no managed key on it yet and "
               + ("`sshpass` isn't installed on the SLEP host, so a password can't be used either.\n"
                  if pw else "no password was given. Install SLEP's key first, or supply a password.\n"))
        return
    env = dict(os.environ)
    if pw:
        env["SSHPASS"] = pw
    deadline = time.time() + timeout
    for idx, cmd in enumerate(attempts):
        saw_mark = False
        try:
            p = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                 stderr=subprocess.STDOUT, text=True, bufsize=1, env=env)
        except Exception as e:  # noqa: BLE001
            yield f"Couldn't run it: {e}\n"
            continue
        try:
            if p.stdin:
                # The script reads the sudo password as its first line of stdin, so
                # this is written and CLOSED before reading back -- leaving it open
                # would hold a script that waits on EOF.
                p.stdin.write((pw + "\n") if pw else "\n")
                p.stdin.flush()
                p.stdin.close()
            for line in p.stdout or []:
                if pw:
                    line = line.replace(pw, "***")
                if hypervisor.MARK in line:
                    saw_mark = True
                yield line
                if time.time() > deadline:
                    p.kill()
                    yield (f"Timed out after {timeout}s on {ssh_user}@{host}:{port}. "
                           "Installing packages on a slow link can take a while.\n")
                    return
        finally:
            try:
                p.wait(timeout=5)
            except Exception:  # noqa: BLE001
                p.kill()
        if saw_mark:
            return
        if idx + 1 < len(attempts):
            yield "That attempt did not run the script; trying again with the password.\n"
    return


@app.post("/infra/hypervisor-provision-stream")
def infra_hypervisor_provision_stream(request: Request, body: dict = Body(...),
                                      user: str = Depends(require_operator)):
    """Exactly what /infra/hypervisor-provision does, narrated while it happens.

    Same script, same validation, same marker protocol -- the difference is that
    the response is the host's output as a stream rather than a summary after the
    fact, so the browser can show each step as it lands and keep the raw log.

    The caller parses the marker lines; everything else is the log. Kept as a
    SEPARATE endpoint rather than a flag on the other one: the blocking version is
    what every scripted caller and every test already uses, and its contract (one
    JSON object, steps parsed server-side) should not change shape under them."""
    host, ssh_user, port, pw = _hypervisor_ssh_target(request, body, user,
                                                      "hypervisor_provision_vault_pw")
    db.log_audit("hypervisor_provision_started", user, f"{ssh_user}@{host}:{port}")

    def gen():
        import json as _json
        # NDJSON, with the step LABEL resolved here rather than in the browser.
        # The script emits keys; the names for them live in hypervisor.STEP_LABELS
        # and a copy of that table in JavaScript is a second source of truth that
        # would drift the first time a step was added -- which is exactly how
        # PERM_STEP_LABELS once ended up rendering "fixed_vols" at an operator.
        steps = []
        table = dict(hypervisor.STEP_LABELS)
        yield _json.dumps({"type": "log",
                           "text": f"Connecting to {ssh_user}@{host}:{port}"}) + "\n"
        # The SAME names the check uses. Preparing a host for 'default'
        # while the record says 'homelab' is how a correctly configured
        # hypervisor got told it had no network.
        _net, _pool = _check_names(request, body)
        for chunk in _stream_on_hypervisor(
                host, ssh_user, port, pw, hypervisor.PROVISION_SH,
                env_prefix=f"SYSIBLE_NET={_sh_quote(_net)}\nSYSIBLE_POOL={_sh_quote(_pool)}",
                timeout=900):
            for line in chunk.splitlines():
                if line.startswith(hypervisor.MARK + "|"):
                    parts = line.split("|", 3)
                    if len(parts) >= 3:
                        key = parts[1].strip()
                        st = {"type": "step", "step": key,
                              "label": table.get(key, key),
                              "status": parts[2].strip(),
                              "detail": parts[3].strip() if len(parts) > 3 else ""}
                        steps.append(st)
                        yield _json.dumps(st) + "\n"
                        continue
                if line.strip():
                    yield _json.dumps({"type": "log", "text": line}) + "\n"
        failed = [x for x in steps if x["status"] == "failed"]
        if not steps:
            out, ok = "The host reported no steps at all — see the log below.", False
        elif failed:
            out = "Stopped at: " + ", ".join(x["label"] for x in failed)
            ok = False
        else:
            out, ok = "This host is a hypervisor now.", True
        db.log_audit("hypervisor_provisioned", user,
                     f"{ssh_user}@{host}:{port} — {len(steps)} steps, {len(failed)} failed")
        yield _json.dumps({"type": "end", "ok": ok, "output": out}) + "\n"

    # X-Accel-Buffering: the SLOP gateway proxies this, and a proxy that buffers
    # turns a live log back into the fifteen minutes of silence this replaces.
    return StreamingResponse(gen(), media_type="application/x-ndjson",
                             headers={"Cache-Control": "no-store",
                                      "X-Accel-Buffering": "no"})


@app.post("/infra/hypervisor-check")
def infra_hypervisor_check(request: Request, body: dict = Body(...), user: str = Depends(current_user)):
    """Is this host reachable, and is it actually a working hypervisor?

    Read-only from end to end: it installs nothing, starts nothing and defines
    nothing, so it is safe on a production hypervisor and safe to run before
    preparing one. Reports ssh, sudo, the distribution, CPU virtualisation and
    /dev/kvm, libvirtd, the default pool and network, and how many domains are
    defined -- the same chain Prepare builds, so the first failing line names the
    part that is missing.

    Asked for as "there's no way to test the hypervisor from here"."""
    host, ssh_user, port, pw = _hypervisor_ssh_target(request, body, user, "hypervisor_check_vault_pw")
    # THE NAMES THIS HOST IS SET TO. The script used to run `virsh net-info
    # default` with nothing passed in, so an operator who had designated
    # `homelab` was told the host was NOT READY because a network they do not
    # use was missing -- "Why is this trying to find a default network. I have
    # designated the network". infra/test-hypervisor beside it has always posted
    # {uri, network, pool}; this one simply never did.
    net, pool = _check_names(request, body)
    ok, out, err = _run_on_hypervisor(
        host, ssh_user, port, pw, hypervisor.CHECK_SH,
        env_prefix=f"SYSIBLE_NET={_sh_quote(net)}\nSYSIBLE_POOL={_sh_quote(pool)}",
        timeout=120)
    if not ok:
        return {"ok": False, "steps": [], "output": err}
    steps = hypervisor.parse_steps(out, hypervisor.CHECK_STEP_LABELS)
    failed = [s for s in steps if s["status"] == "failed"]
    return {"ok": not failed, "steps": steps,
            "output": ("This host is reachable and working as a hypervisor."
                       if not failed else
                       "Not ready yet: " + ", ".join(s["label"] for s in failed))}


@app.post("/infra/hypervisor-provision")
def infra_hypervisor_provision(request: Request, body: dict = Body(...), user: str = Depends(require_operator)):
    """Make a remote Linux host into a KVM hypervisor, whatever distro it runs.

    Installs qemu-kvm/libvirt/virtinst for the host's package family, starts the
    daemon, puts the SSH account in the libvirt group, and defines + builds +
    autostarts the default storage pool and network. Every step reports on its own,
    so a host that gets five steps in tells you which one stopped it rather than
    collapsing into one wall of output.

    Idempotent: a host that is already a hypervisor reports 'already' throughout.
    Refuses outright on a CPU with no hardware virtualisation — emulated VMs are
    too slow to be worth building, so this says so instead of building one."""
    host, ssh_user, port, pw = _hypervisor_ssh_target(request, body, user, "hypervisor_provision_vault_pw")
    net, pool = _check_names(request, body)
    ok, out, err = _run_on_hypervisor(
        host, ssh_user, port, pw, hypervisor.PROVISION_SH,
        env_prefix=f"SYSIBLE_NET={_sh_quote(net)}\nSYSIBLE_POOL={_sh_quote(pool)}",
        timeout=900)
    if not ok:
        return {"ok": False, "steps": [], "output": err}
    steps = hypervisor.parse_steps(out)
    failed = [s for s in steps if s["status"] == "failed"]
    db.log_audit("hypervisor_provisioned", user,
                 f"{ssh_user}@{host}:{port} — {len(steps)} steps, {len(failed)} failed")
    return {"ok": not failed, "steps": steps,
            "output": ("This host is a hypervisor now." if not failed
                       else "Stopped at: " + ", ".join(s["label"] for s in failed))}


@app.post("/infra/hypervisor-permissions")
def infra_hypervisor_permissions(request: Request, body: dict = Body(...), user: str = Depends(current_user)):
    """Report why a VM can't open its own disk.

    The failure this answers, verbatim from a host:

        qemu-system-x86_64: -blockdev {...,"filename":"/var/lib/libvirt/images/
        arch-base.qcow2","node-name":"libvirt-3-storage","auto-read-only":true,...}:
        Could not open '...arch-base.qcow2': Permission denied

    Note who fails: qemu-system-x86_64, not libvirtd. libvirtd is root and creates
    the files perfectly; the VM process runs unprivileged and has to open its disk's
    ENTIRE backing chain — and every VM here is a copy-on-write clone over one
    shared base image. This probes as that process is really credentialed (its
    qemu.conf user AND only its qemu.conf group, no supplementary groups) instead
    of assuming the file modes mean what they look like."""
    host, ssh_user, port, pw = _hypervisor_ssh_target(request, body, user, "hypervisor_perms_vault_pw")
    pool = infra._one_line(str(body.get("pool_dir") or "/var/lib/libvirt/images")).strip()
    if not pool.startswith("/") or "'" in pool or ".." in pool:
        raise HTTPException(status_code=400, detail="That pool directory looks invalid.")
    ok, out, err = _run_on_hypervisor(host, ssh_user, port, pw, hypervisor.DIAGNOSE_SH,
                                      env_prefix=f"POOLDIR='{pool}'", timeout=120)
    if not ok:
        return {"ok": False, "steps": [], "output": err}
    steps = hypervisor.parse_steps(out, hypervisor.PERM_STEP_LABELS)
    failed = [s for s in steps if s["status"] == "failed"]
    return {"ok": not failed, "steps": steps,
            "output": ("Nothing wrong with the storage permissions on this host."
                       if not failed else "Problems found: " + ", ".join(s["label"] for s in failed))}


@app.post("/infra/hypervisor-fix-permissions")
def infra_hypervisor_fix_permissions(request: Request, body: dict = Body(...), user: str = Depends(require_operator)):
    """Fix the storage permissions the check above reports, on the host.

    Makes the pool directory traversable (o+x — search only, the listing stays
    private, which is what libvirt's own 0711 intends) and every volume readable by
    the group qemu actually runs under. With `remember_owner` set, it also turns
    that off: it is why this breaks AGAIN after working. remember_owner=1 (the
    default) makes libvirt restore a file's original owner when a domain stops, so
    stopping one VM hands the shared base image back to root:root while the others
    still need it. That one needs a libvirt restart, which does not touch running
    VMs — they are separate qemu processes — so it is opt-in and says what it did.

    Every claim is verified by opening the files AS the VM process afterwards, not
    by whether chmod returned 0."""
    host, ssh_user, port, pw = _hypervisor_ssh_target(request, body, user, "hypervisor_fixperms_vault_pw")
    pool = infra._one_line(str(body.get("pool_dir") or "/var/lib/libvirt/images")).strip()
    if not pool.startswith("/") or "'" in pool or ".." in pool:
        raise HTTPException(status_code=400, detail="That pool directory looks invalid.")
    remember = "1" if body.get("set_remember_owner") else "0"
    # AppArmor is ON by default here, unlike remember_owner. On a real host it was
    # THE cause: every file permission was already correct and the kernel refused
    # the open anyway, because the per-domain profile libvirt generates lists a
    # VM's own disks and not the shared backing file underneath them. A button
    # called "Fix permissions" that leaves the actual denial in place is not
    # fixing permissions. The rule added is narrow (read + lock on this pool only)
    # and the step says exactly what was written and where the backup is.
    apparmor = "0" if body.get("fix_apparmor") is False else "1"
    ok, out, err = _run_on_hypervisor(host, ssh_user, port, pw, hypervisor.REPAIR_SH,
                                      env_prefix=(f"POOLDIR='{pool}'\nSET_REMEMBER='{remember}'"
                                                  f"\nFIX_APPARMOR='{apparmor}'"),
                                      timeout=180)
    if not ok:
        return {"ok": False, "steps": [], "output": err}
    steps = hypervisor.parse_steps(out, hypervisor.PERM_STEP_LABELS)
    failed = [s for s in steps if s["status"] == "failed"]
    db.log_audit("hypervisor_perms_fixed", user,
                 f"{ssh_user}@{host}:{port} {pool} remember_owner={remember} apparmor={apparmor} — {len(failed)} failed")
    return {"ok": not failed, "steps": steps,
            "output": ("Storage permissions are correct — verified by opening the volumes as the VM process."
                       if not failed else "Still wrong: " + ", ".join(s["label"] for s in failed))}


@app.post("/infra/hypervisor-why-no-ip")
def infra_hypervisor_why_no_ip(request: Request, body: dict = Body(...), user: str = Depends(current_user)):
    """Say why a VM never got an address, instead of listing five possibilities.

    The failure this answers, verbatim from an apply:

        Error: couldn't retrieve IP address of domain id: 7a1c...
        Please check following: 1) is DHCP enabled ... 2) is there an IP address
        ... 3) ... 4) ... 5) ...

    All five suggestions were wrong. The VM had aborted in glibc before it ever
    brought up a NIC:

        Fatal glibc error: CPU does not support x86-64-v2

    Nothing in SLEP could show that, because the generated domain's serial console
    is a pty and a pty is not retained once the process is gone. What IS retained,
    for every domain that ever started, is /var/log/libvirt/qemu/<name>.log --
    qemu's own stderr. That is also where "Could not open ...qcow2: Permission
    denied" appeared while the UI was still talking about DHCP.

    So this reports, per domain: its state, whether the network has a lease for its
    MAC, the error lines from that log, and any AppArmor/SELinux denial naming it --
    then names the single most likely cause. Strictly read-only; it changes nothing
    on the host."""
    host, ssh_user, port, pw = _hypervisor_ssh_target(request, body, user, "hypervisor_whynoip_vault_pw")
    # The domain name prefix and network come from the spec being edited. Both are
    # interpolated into a single-quoted shell assignment, so they are validated
    # rather than escaped: a quote or a backslash here would end the quoting.
    prefix = infra._one_line(str(body.get("prefix") or "")).strip()
    net = infra._one_line(str(body.get("network") or "default")).strip() or "default"
    for label, val in (("name prefix", prefix), ("network", net)):
        if val and not re.fullmatch(r"[A-Za-z0-9._\-]+", val):
            raise HTTPException(status_code=400, detail=f"That {label} looks invalid.")
    ok, out, err = _run_on_hypervisor(host, ssh_user, port, pw, hypervisor.WHY_NO_IP_SH,
                                      env_prefix=f"PREFIX='{prefix}'\nNET='{net}'", timeout=120)
    if not ok:
        return {"ok": False, "steps": [], "output": err}
    steps = hypervisor.parse_steps(out, hypervisor.BOOT_STEP_LABELS)
    # The hint IS the answer; a red cross on it is the point, not a problem to count.
    hint = next((st for st in steps if st["step"] == "hint"), None)
    failed = [st for st in steps if st["status"] == "failed" and st["step"] != "hint"]
    return {"ok": not failed,
            "steps": steps,
            "output": (hint["detail"] if hint else
                       ("Nothing here explains it." if not failed else
                        "Problems found: " + ", ".join(st["label"] for st in failed)))}


@app.post("/infra/{project_id}/scaffold")
def infra_scaffold(project_id: int, request: Request, body: dict = Body(...), user: str = Depends(current_user)):
    """Scaffold the next cadence stage into an infra project: 'configure' writes a
    starter Ansible playbook — so an operator goes straight from built VMs to
    configuring them. ('maintain' was a Salt state; keeping hosts in that state
    is Sysible Baseline's job now.) Won't overwrite an existing file. Returns
    the path to open in the IDE."""
    _guard_project(request, project_id, "operator")
    project = db.get_project(project_id)
    if not project:
        raise HTTPException(status_code=404, detail="Project not found.")
    try:
        fname, content = infra.scaffold(str(body.get("stage") or ""), project.get("name", ""))
    except ValueError:
        raise HTTPException(status_code=400, detail="stage must be 'configure' or 'maintain'.")
    dest = db.project_dir(project_id) / fname
    created = not dest.exists()
    if created:
        dest.write_text(content)
        db.touch_project(project_id)
    return {"path": fname, "created": created}


def _mask_infra(row: dict) -> dict:
    """Prepare an infra row for the API: never send the stored password ciphertext;
    expose a `has_password` flag instead so the UI can show one is set without
    echoing it back (the Access field stays blank = 'keep unchanged')."""
    if not row:
        return row
    row = dict(row)
    has = bool((row.pop("ssh_password_enc", "") or "").strip() or (row.get("ssh_password_ref") or "").strip())
    row["has_password"] = has
    row["has_options"] = bool((row.pop("options_json", "") or "").strip())   # editable? (don't dump the blob in the list)
    return row


@app.get("/infra")
def infra_list(request: Request, user: str = Depends(current_user)):
    # Scope to the caller's orgs — infra rows carry the project's provider, jump host,
    # controller and ssh_user, which shouldn't leak across tenants (a system admin's
    # _visible_org_ids is None → all).
    vis = _visible_org_ids(request)
    rows = db.list_infra()
    if vis is not None:
        allowed = set(vis)
        rows = [r for r in rows
                if (db.get_project(r["project_id"]) or {}).get("org_id") in allowed
                or (db.get_project(r["project_id"]) or {}).get("org_id") is None]
    return {"infra": [_tf_age(_mask_infra(r)) for r in rows]}


def _tf_age(row: dict) -> dict:
    """Which generator wrote this project's Terraform, and what it is missing.

    A project's .tf is written once at creation and then never touched by an
    update, so a fix to the generator reaches new projects only. Nothing said so,
    and an evening went into a VM that would not boot because its main.tf predated
    the host-passthrough CPU -- which surfaces as the provider timing out on the
    IP address, not as anything resembling a boot problem."""
    row = dict(row)
    row["tf_generator"] = None
    row["tf_current"] = infra.TF_GENERATOR_VERSION
    row["tf_missing"] = []
    try:
        main = db.project_dir(row["project_id"]) / "main.tf"
        if main.is_file():
            v = infra.tf_generator_version(main.read_text())
            row["tf_generator"] = v
            row["tf_missing"] = infra.tf_missing_changes(v)
    except (OSError, UnicodeDecodeError):
        pass    # unreadable .tf must never stop the list rendering
    return row


@app.get("/infra/{project_id}/options")
def infra_options(project_id: int, request: Request, user: str = Depends(current_user)):
    """The stored wizard options for an infra project (no secrets), so an Edit can
    pre-fill the wizard and regenerate. Org-guarded like the rest of the project."""
    _guard_project(request, project_id, "operator")
    meta = db.get_infra(project_id)
    if not meta:
        raise HTTPException(status_code=404, detail="Not an infrastructure project.")
    try:
        opts = json.loads(meta.get("options_json") or "{}")
    except (TypeError, ValueError):
        opts = {}
    return {"provider": meta.get("provider"), "options": opts}


def _resolve_secret_ref_named(value: str, org_ids=None):
    """Resolve a secret reference and say WHICH secret answered: (plaintext, name).

    `name` is non-empty only when a stored secret was really found, whatever
    spelling reached here. That is the whole point of this function existing.

    _hypervisor_ssh_target restricts Vault references to a system admin and
    audit-logs the secret name, because a plaintext resolved there is handed to an
    operator-CHOSEN external host. It used to decide both from _secret_ref_name(),
    which matched `vault.NAME` only, while the plaintext came from this resolver,
    which also accepts `secrets.NAME` and a bare name. So the spelling the console
    itself tells operators to use -- `secrets.sudo` -- skipped the 403 and the
    audit line and still decrypted. Two functions, two regexes, one question.

    Now there is one function and it reports what it did, so a spelling added here
    is gated and audited by construction rather than by remembering to.

    `org_ids` scopes which secrets are visible: a request-driven caller MUST pass the
    caller's authorized orgs (`_visible_org_ids(request)`) so resolution can never
    reach across the tenant boundary — decrypting another org's secret here would be
    a cross-org decryption oracle. None means all orgs (system-internal callers only)."""
    import re
    s = (value or "").strip()
    if not s:
        return "", ""
    # secrets.NAME is what the console shows; vault.NAME is what older setups
    # stored. Both must resolve, or renaming the label would silently break every
    # saved host-password reference.
    m = re.fullmatch(r"\{\{\s*(?:secrets|vault)\.([A-Za-z0-9_.-]+)\s*\}\}", s) \
        or re.fullmatch(r"\$?(?:secrets|vault)\.([A-Za-z0-9_.-]+)", s)
    name = m.group(1) if m else s
    for n, ct in db.all_secret_ciphertexts(org_ids=org_ids):
        if n == name:
            try:
                return vault.decrypt(ct), n
            # A secret that is present but will not decrypt was still an ATTEMPT to
            # use one, so it is reported as such: the caller gets no plaintext and
            # the gate still applies.
            except Exception:  # noqa: BLE001
                return "", n
    # Not a Vault variable — treat the literal, unless it *looked* like a vault ref
    # (then it's a typo'd variable name; don't bake `vault.foo` into cloud-init).
    return ("" if m else s), ""


def _resolve_secret_ref(value: str, org_ids=None) -> str:
    """The plaintext alone, for the callers that do not need to know whether a
    stored secret was involved. Thin wrapper on purpose: one implementation."""
    return _resolve_secret_ref_named(value, org_ids=org_ids)[0]


def _set_infra_login_user(project_id: int, su: str):
    """Set the login user consistently: the infra row, the Terraform output `user`
    (→ inventory ansible_user), and already-built inventory hosts."""
    su = infra._one_line(su or "").strip()
    if not su:
        return
    # The login user is written into cloud-init (a root shell script on the VM), the
    # Terraform output, and the inventory ansible_user — require a plain Unix username.
    if not _valid_user(su):
        raise HTTPException(status_code=400, detail="Invalid login username — use letters, digits, . _ - (no spaces or leading '-').")
    db.set_infra_ssh_user(project_id, su)
    outp = db.project_dir(project_id) / "outputs.tf"
    if outp.exists():
        import re as _re
        try:
            t = outp.read_text()
            t2 = _re.sub(r'(\buser\s*=\s*)"[^"]*"', rf'\1"{su}"', t)
            if t2 != t:
                outp.write_text(t2)
        except OSError:
            pass
    meta = db.get_infra(project_id)
    if meta and meta.get("inventory_id"):
        for h in db.list_hosts(meta["inventory_id"]):
            v = dict(h.get("variables") or {}); v["ansible_user"] = su
            db.upsert_host(meta["inventory_id"], h["name"], h["address"],
                           groups=h.get("groups", ""), variables=v, source=h.get("source", "infra"))


def _infra_secret_org_ids(project_id: int):
    """Scope a project's Vault-ref resolution to the project's OWN org (or None =
    legacy null-org project → all). Binds a stored ssh_password_ref to the tenant that
    owns the project so it can never re-resolve another org's secret of that name."""
    oid = (db.get_project(project_id) or {}).get("org_id")
    return [oid] if oid else None


def _infra_login_password(meta: dict, org_ids=None) -> str:
    """The VMs' login plaintext password for SLEP's own use (Fix SSH / reachability),
    from whatever was stored: the encrypted copy first (covers a literal too), else
    re-resolved from the Vault reference. '' when none was set. `org_ids` scopes the
    Vault-ref resolution to the project's org (see _infra_secret_org_ids)."""
    if not meta:
        return ""
    enc = (meta.get("ssh_password_enc") or "").strip()
    if enc:
        try:
            return vault.decrypt(enc)
        except Exception:  # noqa: BLE001
            pass
    ref = (meta.get("ssh_password_ref") or "").strip()
    return _resolve_secret_ref(f"vault.{ref}", org_ids=org_ids) if ref else ""


def _secret_ref_name(value: str) -> str:
    """The Vault variable NAME if `value` is a vault reference (`vault.NAME`,
    `{{ vault.NAME }}`), else '' — so only a reference (never a literal password) is
    persisted for later re-resolution."""
    import re
    s = (value or "").strip()
    # BOTH LABELS. This matched `vault.` only, while the console has said
    # `secrets.` since the rename — so the two call sites that persist the result
    # stored '' for a secrets.NAME password and simply forgot the reference the
    # operator gave, leaving a later "Fix SSH" nothing to re-resolve.
    m = re.fullmatch(r"\{\{\s*(?:secrets|vault)\.([A-Za-z0-9_.-]+)\s*\}\}", s) \
        or re.fullmatch(r"\$?(?:secrets|vault)\.([A-Za-z0-9_.-]+)", s)
    return m.group(1) if m else ""


def _derive_public_key(private_key: str) -> str:
    """Derive the OpenSSH public key from a private key (`ssh-keygen -y`). Returns ''
    when it can't — no ssh-keygen, a malformed key, or a passphrase-protected one
    (which fails non-interactively). Never writes the key anywhere persistent."""
    import shutil
    import tempfile
    if not private_key or not shutil.which("ssh-keygen"):
        return ""
    with tempfile.TemporaryDirectory() as td:
        p = Path(td) / "k"
        data = (private_key if private_key.endswith("\n") else private_key + "\n").encode()
        # Atomic create at 0600 (never a 0644 window) — mirrors the runners' _write_key.
        fd = os.open(str(p), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            os.write(fd, data)
        finally:
            os.close(fd)
        try:
            r = subprocess.run(["ssh-keygen", "-y", "-f", str(p)],
                               capture_output=True, text=True, timeout=15)
        except Exception:  # noqa: BLE001
            return ""
        return r.stdout.strip() if r.returncode == 0 else ""


def _controller_group(options: dict) -> str:
    """The Controller environment new agents enroll into.

    NOT `environment`, which is the CLOUD RESOURCE TAG that Terraform puts in
    `tags = [var.environment, "slep"]`. Those were one key doing two jobs: the
    build panel had a control for each, both wrote `environment`, and the
    Controller-environment picker won — so choosing a group silently retagged
    the cloud resources, and leaving enrolment off replaced a typed tag with
    the empty string.

    ONE FUNCTION, because there are TWO write paths — set_infra on create and
    set_infra_environment on regenerate — and a test caught them disagreeing:
    the fix went into the second and a freshly created project still stored its
    cloud tag as its Controller group.

    The fallback keeps projects made before the split working. Their single
    `environment` WAS the group, so reading it is right for them and harmless
    for everyone else, who have the explicit key.
    """
    return str((options or {}).get("controller_environment")
               or (options or {}).get("environment", ""))


@app.post("/infra")
def infra_create(request: Request, body: dict = Body(...), user: str = Depends(require_operator)):
    """Generate a Terraform VM project from the wizard selections. A chosen deploy
    SSH credential's public key is baked into the VMs' cloud-init (so SLEP's own
    Ansible can log in), as is a chosen Controller's key (so it can reach them
    after boot); the project is tagged for one-click enroll."""
    name = str(body.get("name") or "").strip()
    provider = str(body.get("provider") or "")
    options = body.get("options") or {}
    controller_id = body.get("controller_id")
    if not name:
        raise HTTPException(status_code=400, detail="A name is required.")
    if provider not in infra.PROVIDERS:
        raise HTTPException(status_code=400, detail=f"Unknown provider '{provider}'.")
    # The libvirt connection URI is baked into the generated Terraform; validate it
    # (scheme allowlist + reject exec-capable params) at the boundary.
    if provider == "libvirt" and str(options.get("uri") or "").strip():
        _validate_libvirt_uri(options.get("uri"))
    # The base_image is a URL Terraform (the libvirt provider) fetches at apply time
    # ON the SLEP host. Reject file:// (local-file disclosure — e.g. the vault key) and
    # internal/metadata hosts (SSRF), allowing only http(s) to a non-internal address.
    if str(options.get("base_image") or "").strip():
        _validate_base_image_url(str(options.get("base_image")).strip())
    # Multi-group libvirt: every group's base_image is fetched at apply time too, so
    # each must pass the same SSRF/file:// allow-list as the single base_image above.
    if provider == "libvirt" and isinstance(options.get("groups"), list):
        for g in options["groups"]:
            bi = str((g or {}).get("base_image") or "").strip()
            if bi:
                _validate_base_image_url(bi)
    # A cloud image is built for one machine architecture, and the hypervisor URI
    # is the only thing that says which machine the VM will run on -- it may be a
    # remote host of a different architecture from SLEP itself. Mismatched, the VM
    # is created and then never boots, silently. Checked here so it is refused in
    # the wizard rather than discovered as a dead domain.
    if provider == "libvirt":
        _reject_mismatched_image_arch(options)

    controller_key = ""
    if controller_id:
        ctrl = db.get_controller(int(controller_id), include_key=True)
        if not ctrl:
            raise HTTPException(status_code=404, detail="Controller not found.")
        try:
            controller_key = _controller_call(ctrl, lambda c: controller_import.get_controller_key(
                ctrl["base_url"], ctrl["api_key"], cert_pem=c))
        except controller_import.ControllerImportError:
            controller_key = ""   # non-fatal: generate anyway, enroll can install the key later

    # Deploy credential: bake the public half of a SLEP SSH credential into the VMs
    # so the same credential you pick for the cadence's Ansible steps can log in.
    deploy_key = ""
    deploy_cred_id = body.get("deploy_credential_id")
    if deploy_cred_id:
        cred = db.get_credential(int(deploy_cred_id), include_secret=True)
        if not cred:
            raise HTTPException(status_code=404, detail="Deploy credential not found.")
        if cred.get("kind") != "ssh":
            raise HTTPException(status_code=400, detail="The deploy credential must be an SSH key credential (not a password/cloud one).")
        deploy_key = _derive_public_key(cred.get("secret") or "")
        if not deploy_key:
            raise HTTPException(status_code=400,
                                detail="Couldn't derive a public key from that credential — it must be an unencrypted SSH private key.")

    # Always bake SLEP's own managed public key into the VMs, so its default
    # "SLEP managed key" credential can log in to a machine it built without any
    # manual key distribution — this is what makes the cadence's Ansible/Salt
    # steps reach the new VMs out of the box.
    try:
        managed_key = keydist.ensure_key()
    except Exception:  # noqa: BLE001 — never block infra creation over this
        managed_key = keydist.public_key()
    # A login password may be given as a Vault variable (`vault.NAME`) so it never
    # rides in the clear — resolve it to plaintext here; _cloudinit hashes it. A
    # literal password is passed through unchanged. Remember a vault REFERENCE (only
    # the name) so a post-apply reachability check can resolve it and distribute the
    # key over the password login.
    pw_ref = ""
    if str(options.get("ssh_password") or "").strip():
        pw_ref = _secret_ref_name(options["ssh_password"])
        options = dict(options)
        options["ssh_password"] = _resolve_secret_ref(options["ssh_password"],
                                                      org_ids=_visible_org_ids(request))
        # SAY SO, rather than building a VM with no password on it. A reference
        # that names no readable secret resolves to '' -- deliberately, so that a
        # typo is never baked into cloud-init as the literal text `secrets.foo`
        # -- and the spec was then generated with the password simply absent.
        # Password SSH silently off, nothing on screen, and the operator finds
        # out at the login prompt. The project-settings path has refused this for
        # a while; generation did not.
        if pw_ref and not options["ssh_password"]:
            raise HTTPException(
                status_code=400,
                detail=f"No secret called '{pw_ref}' could be read, so the login "
                       f"password would be empty and password SSH would be off. "
                       f"Add it under Secrets, or type the password itself.")
    # A REGENERATE MUST NOT SILENTLY DROP THE LOGIN PASSWORD.
    #
    # options_json deliberately never stores ssh_password (see where it is
    # written below), so the Edit form comes back with that box EMPTY. A
    # regenerate then generated cloud-init with `lock_passwd: true`,
    # `ssh_pwauth: false` and no chpasswd line at all -- the VMs were rebuilt
    # with no console login, nothing said so, and the first anyone knew was the
    # login prompt. Reported straight after a destroy-and-recreate: "The
    # passwords ... aren't working for any of the VMs."
    #
    # SLEP HAS THE PASSWORD. It is kept encrypted, and/or as a Vault reference,
    # precisely so Fix SSH and the reachability check can log in later. Reuse it
    # when the operator typed no new one, which is what "regenerate this spec"
    # plainly means -- the alternative is that re-running a wizard quietly
    # changes the security posture of every machine it rebuilds.
    #
    # AFTER the resolution above, never before: _resolve_secret_ref also accepts
    # a BARE NAME, so a literal password that happened to match a secret's name
    # would be swapped for that secret's value on the way through.
    if not str(options.get("ssh_password") or "").strip() and body.get("project_id"):
        _kept_pid = int(body["project_id"])
        _kept_pw = _infra_login_password(db.get_infra(_kept_pid) or {},
                                         _infra_secret_org_ids(_kept_pid))
        if _kept_pw:
            options = dict(options)
            options["ssh_password"] = _kept_pw
    try:
        files = infra.generate(provider, options, controller_key,
                               deploy_key=deploy_key, managed_key=managed_key)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

    # Generate INTO an existing project when project_id is given (the "build infra
    # here" flow from the IDE), else create a new project. Targeting an existing
    # project is refused if it already carries infra (so a wizard can't silently
    # overwrite a live one) — the caller should destroy/clear it first.
    target_pid = body.get("project_id")
    regenerate = bool(body.get("regenerate"))
    is_regen = False
    if target_pid:
        proj = db.get_project(int(target_pid))
        if not proj:
            raise HTTPException(status_code=404, detail="Target project not found.")
        if db.get_infra(int(target_pid)):
            # Editing an existing infra project (e.g. after a destroy, add a VM type):
            # allowed only with an explicit regenerate flag, so a wizard can't silently
            # overwrite a LIVE one. Destroy the VMs first — regenerate rewrites the .tf.
            if not regenerate:
                raise HTTPException(status_code=400, detail="That project is already an infrastructure project.")
            is_regen = True
        pid, slug = int(target_pid), proj["slug"]
    else:
        # New project (unique slug), then write the generated files to its workdir.
        base = _slugify(name)
        slug, n = base, 1
        while any(p["slug"] == slug for p in db.list_projects()):
            n += 1
            slug = f"{base}-{n}"
        pid = db.create_project(name, slug, f"Terraform ({infra.PROVIDERS[provider]['label']}) — built with Create Infrastructure", "", "")
    workdir = db.project_dir(pid)
    workdir.mkdir(parents=True, exist_ok=True)
    for fn, content in files.items():
        (workdir / fn).write_text(content)
    # A NEW project gets its starter playbook straight away, so "built VMs" and
    # "a playbook that can configure them" arrive together -- and that playbook
    # imports bootstrap-python.yml, so an image Ansible cannot otherwise run on
    # works with nothing typed and nothing wired up.
    #
    # NEVER on a regenerate, and never over an existing file: by then the
    # playbook is the operator's own work. `files` above is SLEP's to rewrite;
    # this is not.
    if not db.get_infra(pid):
        try:
            _sfn, _scontent = infra.scaffold("configure", name)
            _sdest = workdir / _sfn
            if not _sdest.exists():
                _sdest.write_text(_scontent)
        except ValueError:      # noqa: BLE001 - a scaffold is a nicety, not the job
            pass
    # Target inventory for the applied VMs: an existing one (inventory_id, e.g. Dev),
    # a new one (inventory_name), or None → a dedicated "<name> (VMs)" is built.
    inv_target = None
    if body.get("inventory_id"):
        if not db.get_inventory(int(body["inventory_id"])):
            raise HTTPException(status_code=404, detail="Target inventory not found.")
        inv_target = int(body["inventory_id"])
    elif str(body.get("inventory_name") or "").strip():
        nm = str(body["inventory_name"]).strip()
        dup = db.find_inventory_by_name(pid, nm)
        inv_target = dup["id"] if dup else db.create_inventory(nm, project_id=pid, source="infra")
    # A libvirt hypervisor reached over SSH is the jump host for its own VMs: they
    # sit on its private NAT network (192.168.x), which SLEP can't route to — but
    # the hypervisor can, and SLEP already logs into it. Record it as the infra's
    # bastion so the built inventory reaches the VMs through it automatically.
    hv_bastion = _bastion_from_libvirt_uri(options.get("uri")) if provider == "libvirt" else ""
    if is_regen:
        # Regenerate = the operator edited the VM definitions. Update only what the
        # regenerated files imply (login user, environment) via targeted setters, and
        # PRESERVE the rest of the infra wiring (controller, inventory, jump host,
        # stored password) — the lossy set_infra would wipe those extra columns.
        db.set_infra_ssh_user(pid, str(options.get("ssh_user", "")))
        db.set_infra_environment(pid, _controller_group(options))
    else:
        db.set_infra(pid, provider, int(controller_id) if controller_id else None,
                     str(options.get("ssh_user", "")), _controller_group(options),
                     inventory_id=inv_target, bastion=hv_bastion)
    # Persist the wizard options (minus the secret) so an Edit can pre-fill + regenerate.
    # Same rule as the inventory editors, read through the same function that
    # decides which VM gets which interpreter -- so the form cannot accept a
    # value the run is guaranteed to die on.
    for _interp in infra.python_interpreters(options or {}).values():
        _why = keydist.explain_bad_interpreter(_interp)
        if _why:
            raise HTTPException(status_code=400, detail=_why)
    _opts_store = {k: v for k, v in (options or {}).items() if k != "ssh_password"}
    db.set_infra_options(pid, json.dumps(_opts_store))
    if pw_ref:
        db.set_infra_ssh_password_ref(pid, pw_ref)
    # Keep the resolved login password (encrypted) so "Fix SSH" / reachability can
    # log in later — literal or vault ref alike.
    _pw_plain = str(options.get("ssh_password") or "").strip()
    if _pw_plain:
        db.set_infra_ssh_password_enc(pid, vault.encrypt(_pw_plain))
    # If the VMs land in an inventory that has no jump host yet, give it the
    # hypervisor as one so Ansible/Salt hop through it (no-op when there's none).
    if hv_bastion and inv_target:
        inv = db.get_inventory(inv_target)
        if inv and not (inv.get("bastion") or "").strip():
            db.set_inventory_bastion(inv_target, hv_bastion)
    db.log_audit("infra_regenerated" if is_regen else "infra_created", user, f"{provider} project '{name}'")
    return {"project_id": pid, "slug": slug, "files": list(files), "provider": provider,
            "inventory_id": inv_target, "regenerated": is_regen}


def _infra_applied_hosts(project_id: int):
    """Read the created VMs from `terraform output` (the sysible_hosts list). Works
    for either terraform or tofu state (both write the same output). Raises
    HTTPException with a clear message when apply hasn't produced hosts yet."""
    import shutil
    workdir = db.project_dir(project_id)
    engines.ensure_path()
    tool = "terraform" if shutil.which("terraform") else ("tofu" if shutil.which("tofu") else "terraform")
    try:
        out = subprocess.run([tool, "output", "-json"], cwd=str(workdir),
                             capture_output=True, text=True, timeout=60)
    except FileNotFoundError:
        raise HTTPException(status_code=400, detail="Terraform/OpenTofu isn't installed — install it, then apply first.")
    if out.returncode != 0:
        raise HTTPException(status_code=400,
                            detail="No outputs yet — run apply first. " + (out.stderr or "").strip()[:200])
    try:
        data = json.loads(out.stdout or "{}")
    except ValueError:
        raise HTTPException(status_code=400, detail="Couldn't parse the Terraform/OpenTofu outputs.")
    hosts = (data.get("sysible_hosts") or {}).get("value") or []
    if not hosts:
        raise HTTPException(status_code=400, detail="No hosts in the outputs (apply may not be complete).")
    return hosts


def _infra_inventory_hosts(project_id: int) -> list:
    """The machines THIS project's own terraform put in its inventory.

    Scoped the same way _reconcile_project_inventory scopes its deletes, and for
    the same reasons:

      * a SHARED inventory returns nothing -- when another infra project also
        targets it, this project's plan does not describe what lives there, and
        a name in it is not evidence that this project built the machine;
      * only source='infra' hosts are returned -- somebody typed the others in
        by hand and terraform has no opinion about them.

    The caller uses this to decide what to delete from the Controller, so being
    narrow is the point: a name that reaches that list is a machine this project
    created and has just destroyed, or it does not go."""
    meta = db.get_infra(project_id) or {}
    iid = meta.get("inventory_id")
    if not iid:
        return []
    if [p for p in db.infra_projects_for_inventory(iid) if p != project_id]:
        return []
    return [h for h in (db.list_hosts(iid) or [])
            if str(h.get("source") or "") == "infra"]


def _reconcile_project_inventory(project_id: int, keep_names, emit=None) -> list:
    """Take out of a project's inventory the VMs terraform no longer has.

    THE INVENTORY WAS APPEND-ONLY. _build_infra_inventory upserts the applied
    VMs and nothing anywhere removed one -- `delete_host` had exactly one
    caller, the manual DELETE endpoint. So a destroy left every machine it had
    just destroyed sitting in the inventory, and the next Ansible step dutifully
    tried to reach eight corpses:

        "My guess is it's because when you do a terraform destroy the vms
         aren't taken out of the inventory"

    Right. An apply has the same hole from the other end -- drop a group's count
    from 2 to 1 and the second VM is gone from terraform and immortal here.

    Two refusals, both deliberate:

      * SHARED INVENTORIES ARE LEFT ALONE. When another infra project also
        targets it, this project's terraform output does not describe what is
        in there, and "not in my output" is not evidence that a machine is gone.
      * MANUALLY ADDED HOSTS ARE LEFT ALONE -- prune_infra_hosts only ever
        touches source='infra'. Somebody typed those in; terraform has no
        opinion about them.
    """
    meta = db.get_infra(project_id) or {}
    iid = meta.get("inventory_id")
    if not iid:
        return []
    others = [p for p in db.infra_projects_for_inventory(iid) if p != project_id]
    if others:
        if emit:
            emit("\n-- SLEP: inventory #%s is shared with %d other infrastructure "
                 "project(s), so stale machines were left in place — this project's "
                 "plan does not describe what else lives there." % (iid, len(others)))
        return []
    gone = db.prune_infra_hosts(iid, keep_names)
    if gone and emit:
        emit("\n-- SLEP: removed %d machine(s) from the inventory that no longer "
             "exist: %s." % (len(gone), ", ".join(gone)))
    return gone


def _project_may_use_inventory(project_id: int, iid) -> bool:
    """May THIS project's VMs be written into inventory `iid`?

    Only into one of its own, or an unowned one. Not into another project's --
    that is a project boundary, and crossing it is how run #116 configured nine
    machines in a project that built one: a new project's Ansible step had been
    defaulted to the first inventory on the installation, the auto-inventory
    step read that as intent, and the new VM was written in beside eight hosts
    from a lab that no longer existed. Ansible then ran against all nine, 8/9
    failed, and Enroll was cancelled -- so the machine that DID build was never
    registered, because of eight it had nothing to do with.

    The UI no longer offers that default, but a UI fix cannot reach a pipeline
    already saved with the wrong inventory_id, nor an infra row already pinned
    to it by an earlier run. Both are stored. So the rule lives here, below
    anything a stored value can say, and the pin is rewritten on the way
    through.
    """
    if not iid:
        return False
    row = db.get_inventory(iid)
    if not row:
        return False
    return row.get("project_id") in (None, project_id)


def _build_infra_inventory(project, meta, target_inventory_id=None, emit=None):
    """Read the applied VMs (sysible_hosts) into an Ansible inventory (created once,
    refreshed on re-run): name → address = ip, ansible_user set, grouped by the
    environment tag. Returns (inventory_id, name, host_count). Raises HTTPException
    (via _infra_applied_hosts) when apply hasn't produced hosts yet. Shared by the
    manual '→ Inventory' action and the pipeline's auto-inventory step.

    Inventory target precedence: an explicit `target_inventory_id` (e.g. the one a
    pipeline's Ansible/Salt step already selected) wins, so the VMs land exactly
    where the next step will look for them; otherwise the infra's configured
    inventory; otherwise a dedicated "<name> (VMs)" inventory for this project."""
    hosts = _infra_applied_hosts(project["id"])
    # Resolve to exactly one inventory, deterministically, so no apply/enroll/
    # pipeline path can ever spin up a second inventory for the same project:
    #   explicit target → the project's pinned infra inventory → any existing
    #   'infra'-sourced inventory → get-or-create the canonical "<name> (VMs)".
    target = target_inventory_id or meta.get("inventory_id")
    if target and _project_may_use_inventory(project["id"], target):
        iid = target
    else:
        inv = db.find_inventory(project["id"], "infra")
        if inv:
            iid = inv["id"]
        else:
            canonical = f"{project['name']} (VMs)"
            existing = db.find_inventory_by_name(project["id"], canonical)
            iid = existing["id"] if existing else db.create_inventory(
                canonical, project_id=project["id"], source="infra")
    # Pin the resolved inventory to the infra project the first time, so subsequent
    # builds go straight down the `target` branch above and never re-create.
    if meta.get("inventory_id") != iid:
        db.set_infra_inventory(project["id"], iid)
    # Reach the VMs through the hypervisor jump host: they're on its private NAT
    # network, which SLEP can't route to directly. Use the stored bastion, or —
    # for projects created before auto-jump-host — derive it from the project's
    # Terraform URI and remember it. Set it on the inventory when it has none.
    hv_bastion = (meta.get("bastion") or "").strip() or _project_hypervisor_bastion(project["id"])
    if hv_bastion:
        if not (meta.get("bastion") or "").strip():
            db.set_infra_bastion(project["id"], hv_bastion)
        inv_row = db.get_inventory(iid)
        if inv_row and not (inv_row.get("bastion") or "").strip():
            db.set_inventory_bastion(iid, hv_bastion)
    # Nest the inventory under the infra's environment (dev/prod/…) when it has one
    # and the inventory doesn't already carry an environment of its own.
    env_tag = (meta.get("environment") or "").strip()
    if env_tag:
        inv_row = db.get_inventory(iid)
        if inv_row and not (inv_row.get("environment") or "").strip():
            db.set_inventory_environment(iid, env_tag)
    group = ansible_runner._ansible_group(meta.get("environment", "")) if meta.get("environment") else ""
    # THE INTERPRETER THE GROUP ASKED FOR, carried onto every VM it made.
    #
    # "I wouldn't be able to do that during the build" -- quite right: these VMs
    # did not exist until the apply, and this inventory is generated from its
    # output, so there was no host to set a variable on until too late. The choice
    # is made on the group beforehand and lands here, where the host row is
    # actually written. Terraform's output carries only name/ip/user, so the VM is
    # matched back to its group by name prefix -- the same prefix the generator
    # built the name from, via one shared function so the two cannot drift.
    try:
        wanted = infra.python_interpreters(json.loads(meta.get("options_json") or "{}"))
    except (ValueError, TypeError):
        wanted = {}
    n = 0
    live = []
    for h in hosts:
        nm, ip = str(h.get("name") or ""), str(h.get("ip") or "")
        huser = str(h.get("user") or meta.get("ssh_user") or "root")
        if not nm or not ip:
            continue
        hvars = {"ansible_user": huser}
        # The group's "Python for Ansible" if it set one, else SLEP's own path.
        # `discover` means the operator explicitly wants Ansible's discovery, so
        # nothing is written. for/else: the default applies only when no group
        # prefix matched this VM at all.
        for prefix, interp in wanted.items():
            if nm == prefix or nm.startswith(prefix + "-"):
                if interp != infra.INTERPRETER_DISCOVER:
                    hvars["ansible_python_interpreter"] = interp
                break
        else:
            hvars["ansible_python_interpreter"] = infra.SYSIBLE_PYTHON
        db.upsert_host(iid, nm, ip, groups=group, variables=hvars, source="infra")
        live.append(nm)
        n += 1
    # Now take out whatever terraform no longer has. Writing the live machines
    # in and leaving the dead ones beside them is how an inventory fills up with
    # the remains of every lab it ever held.
    _reconcile_project_inventory(project["id"], live, emit=emit)
    return iid, db.get_inventory(iid)["name"], n


def _autobuild_infra_inventory(project_id: int, run=None, emit=None):
    """Best-effort: read a project's applied VMs into an inventory. Returns
    (inventory_id, name, host_count), or None when it's not an infra project or
    apply hasn't produced hosts yet. Called automatically by the terraform runner
    after a successful apply so new VMs land in an inventory with no manual step.

    When `run` is part of a pipeline (has a group_id), the VMs are written into the
    inventory the *next* Ansible/Salt step already selected — so "I picked an
    inventory for the Configure step" just works — and any following Ansible/Salt
    steps that didn't name one are back-filled to the same inventory."""
    project = db.get_project(project_id)
    meta = db.get_infra(project_id)
    if not project or not meta:
        return None

    # Downstream steps of this run's pipeline (in order), if any.
    later_steps = []
    if run and run.get("group_id"):
        later_steps = [r for r in db.runs_in_group(run["group_id"])
                       if r.get("id", 0) > run.get("id", 0)
                       and r.get("kind") == "ansible"]

    # If a downstream step already names an inventory THIS PROJECT MAY USE,
    # that's where the operator expects the machines — target it directly
    # instead of the default. One belonging to another project is not intent,
    # whatever put it there.
    usable = lambda r: _project_may_use_inventory(project_id, r.get("inventory_id"))  # noqa: E731
    ignored = [r for r in later_steps if r.get("inventory_id") and not usable(r)]
    target = next((r.get("inventory_id") for r in later_steps if usable(r)), None)

    try:
        iid, name, n = _build_infra_inventory(project, meta, target_inventory_id=target,
                                              emit=emit)
    except HTTPException:
        return None

    # Point any downstream Ansible/Salt step that didn't pick an inventory -- or
    # picked one this project may not write to -- at the one we just populated,
    # so the whole sequence configures these VMs and only these VMs.
    for r in later_steps:
        if not usable(r):
            db.set_run_inventory(r["id"], iid)
    # Say so. Silently retargeting a step the operator can see configured is
    # worse than the bug: they would be left reading a pipeline that says one
    # thing and a run that did another.
    if ignored and emit:
        which = ", ".join(sorted({
            "“%s” (#%s)" % ((db.get_inventory(r["inventory_id"]) or {}).get("name", "?"),
                            r["inventory_id"]) for r in ignored}))
        emit("\n-- SLEP: %s belongs to another project, so this project's VMs were "
             "not written there. Pointed the Ansible step(s) at “%s” (#%s) instead."
             % (which, name, iid))
    return iid, name, n


# ----------------------------------------------------- per-host work, in parallel
#
# Every "do this to each VM" loop here was a plain `for`, and each turn of it is a
# subprocess that waits on the network: an SSH probe (30s timeout), an agent
# install (180s). That is invisible at four VMs and decides the product at a
# hundred -- 100 enrolments at 15s each is 25 minutes in series and about two
# minutes twenty at a time, and a single unreachable host costs its whole timeout
# before the next one is even tried.
#
# Bounded on purpose. Each worker holds an SSH process and its file handles on the
# SLEP container, and the enrolment workers also each ask the Controller for a
# one-time bundle; turning a hundred of those loose at once trades one scaling
# problem for another. The same reasoning caps Ansible's --forks.
_PER_HOST_WORKERS = 20


def _per_host(items, fn, workers: int = _PER_HOST_WORKERS):
    """Run fn over items concurrently, returning results IN INPUT ORDER.

    Order matters: these results are printed as a per-host verdict list and
    zipped back against the host list, so completion order would scramble which
    line belongs to which machine. An exception in fn comes back as the result
    for that item rather than killing the batch -- one unreachable VM must not
    take the other ninety-nine with it."""
    items = list(items)
    if not items:
        return []
    if len(items) == 1:
        try:
            return [fn(items[0])]
        except Exception as e:  # noqa: BLE001
            return [e]
    import concurrent.futures as _cf
    out = [None] * len(items)
    with _cf.ThreadPoolExecutor(max_workers=max(1, min(workers, len(items)))) as ex:
        futs = {ex.submit(fn, it): i for i, it in enumerate(items)}
        for f in _cf.as_completed(futs):
            i = futs[f]
            try:
                out[i] = f.result()
            except Exception as e:  # noqa: BLE001
                out[i] = e
    return out


def _verify_infra_key_access(project_id: int, inventory_id: int, emit) -> None:
    """After apply, confirm SLEP can actually SSH into the new VMs with its managed
    key (through the project's jump host), streaming a per-host verdict into the
    apply log. SLEP bakes its managed key into the VMs' cloud-init, so this should
    pass out of the box — it turns 'the next step failed to connect' into an
    immediate, explicit answer right where the VMs were created. Best-effort and
    log-only: never raises, never fails the apply."""
    try:
        import shutil
        from . import keydist
        key = keydist.managed_key_path()
        if not key:
            return
        inv = db.get_inventory(inventory_id)
        bastion = (inv or {}).get("bastion") or ""
        hosts = db.list_hosts(inventory_id)
        if not hosts:
            return
        pub = keydist.public_key()
        # The stored login password (encrypted, or re-resolved from a Vault ref) lets
        # us install the key over the password login if key auth hasn't taken.
        meta = db.get_infra(project_id) or {}
        password = _infra_login_password(meta, org_ids=_infra_secret_org_ids(project_id))

        def _target(h):
            user = (h.get("variables") or {}).get("ansible_user") or ""
            return (f"{user}@" if user else "") + h["address"]

        def reachable(h):
            cmd = keydist._key_cmd(keydist.hop_for(bastion, h["address"]), key, _target(h), "echo SLEP_OK")
            try:
                r = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
                return r.returncode == 0 and "SLEP_OK" in r.stdout
            except subprocess.TimeoutExpired:
                return False

        def distribute(h):
            # Install SLEP's key over the password login (jump hop still uses the key).
            if not password or not shutil.which("sshpass"):
                return False
            env = dict(os.environ); env["SSHPASS"] = password
            cmd = keydist._pw_cmd("sshpass", keydist.hop_for(bastion, h["address"]),
                                  _target(h), keydist._install_cmd(pub))
            try:
                return subprocess.run(cmd, capture_output=True, text=True, timeout=30, env=env).returncode == 0
            except subprocess.TimeoutExpired:
                return False

        emit("\n-- SLEP: checking SSH to the new VM(s) with the managed key"
             + (f" via jump host {bastion}" if bastion else "") + " …")
        # Retry with backoff — a freshly-applied VM is usually just still booting
        # (cloud-init hasn't finished installing sshd + the key). ~65s across 4 passes.
        good = set()
        pending = list(hosts)
        for i, delay in enumerate((0, 15, 20, 30)):
            if not pending:
                break
            if delay:
                time.sleep(delay)
            # PROBED IN PARALLEL. One at a time, a host that is still booting
            # costs its full 30-second timeout before the next is even tried, so
            # at a hundred VMs a single pass of this loop was up to fifty minutes.
            up = _per_host(pending, reachable)
            good.update(h["name"] for h, ok in zip(pending, up) if ok is True)
            pending = [h for h, ok in zip(pending, up) if ok is not True]
            if pending and i < 3:
                emit(f"   … {len(pending)} not up yet — waiting (VMs may still be booting) …")
        # Last resort: install the key over the password login for the stragglers.
        if pending and password and shutil.which("sshpass"):
            emit(f"-- SLEP: {len(pending)} still unreachable by key — installing SLEP's key over the "
                 f"password login and re-checking …")
            def _fix(h):
                return distribute(h) and reachable(h)
            fixed = _per_host(list(pending), _fix)
            for h, ok in zip(list(pending), fixed):
                if ok is True:
                    good.add(h["name"]); pending.remove(h)
                    emit(f"   ✓ {h['name']} — key installed over the password login, now reachable.")
        elif pending and password and not shutil.which("sshpass"):
            emit("   (couldn't auto-install over password — `sshpass` isn't on the SLEP host.)")
        for h in hosts:
            ok = h["name"] in good
            emit(f"   {'✓' if ok else '✗'} {h['name']} ({_target(h)})"
                 + ("" if ok else " — not reachable with the managed key"))
        n = len(good)
        emit(f"-- SLEP: {n}/{len(hosts)} new VM(s) reachable with the managed key. "
             + ("The cadence's Ansible/Salt steps can log in." if n == len(hosts) else
                "Still-unreachable ones: re-run the Ansible step once they finish booting; if a jump "
                "host is set, run 'Prepare jump host' so the hypervisor trusts SLEP's key; set a login "
                "password (Vault) on the project so SLEP can auto-install the key next time."))
    except Exception:  # noqa: BLE001 — never let a post-apply check fail the apply
        pass


def _distribute_managed_key(project_id: int, emit=None):
    """Install SLEP's CURRENT managed public key onto this project's VMs over their
    PASSWORD login (through the jump host), so a VM built with an older key — the
    classic 'the managed key stops working after it was regenerated' — accepts the
    current one WITHOUT a rebuild. Uses the Vault password reference stored on the
    infra (never a literal). Returns (results, note): results is a list of
    {name, ip, ok, detail}."""
    import shutil
    from . import keydist
    meta = db.get_infra(project_id) or {}
    iid = meta.get("inventory_id")
    hosts = db.list_hosts(iid) if iid else []
    if not hosts:
        return [], "No VMs in this project's inventory yet — apply first, then '→ Inventory'."
    pub = keydist.public_key()
    if not pub:
        return [], "SLEP has no managed key. Reset it under Credentials, then re-apply."
    password = _infra_login_password(meta, org_ids=_infra_secret_org_ids(project_id))
    if not password:
        return [], ("No login password is stored for this project, so SLEP can't log in to install the "
                    "key. Set one (a Vault variable) under ⚙ Access, or re-apply to rebuild the VMs with "
                    "the current key.")
    if not shutil.which("sshpass"):
        return [], "`sshpass` isn't installed on the SLEP host — can't do the password install here."
    bastion = (db.get_inventory(iid) or {}).get("bastion") or ""
    results = []
    for h in hosts:
        u = (h.get("variables") or {}).get("ansible_user") or ""
        target = (f"{u}@" if u else "") + h["address"]
        env = dict(os.environ); env["SSHPASS"] = password
        cmd = keydist._pw_cmd("sshpass", keydist.hop_for(bastion, h["address"]), target, keydist._install_cmd(pub))
        ok, detail = False, ""
        try:
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=30, env=env)
            ok = r.returncode == 0
            detail = "key installed" if ok else keydist._err_line(r, bool(bastion))
        except subprocess.TimeoutExpired:
            detail = "timed out"
        except Exception as e:  # noqa: BLE001
            detail = str(e)
        results.append({"name": h["name"], "ip": h["address"], "ok": ok, "detail": detail})
        if emit:
            emit(f"   {'✓' if ok else '✗'} {h['name']} ({target}) — {detail}")
    return results, ""


@app.post("/infra/{project_id}/distribute-key")
def infra_distribute_key(project_id: int, request: Request, user: str = Depends(require_operator)):
    """Fix 'the SLEP managed key isn't working with the VM' without a rebuild: log in
    to each VM with the stored (Vault) password and install SLEP's CURRENT key. This
    repairs key drift — a VM built with a key that was later regenerated — so the
    next Ansible/Salt run authenticates. Returns per-host results."""
    _guard_project(request, project_id, "operator")
    if not db.get_infra(project_id):
        raise HTTPException(status_code=404, detail="Not an infrastructure project.")
    results, note = _distribute_managed_key(project_id)
    db.log_audit("infra_distribute_key", user, f"project #{project_id}: {sum(1 for r in results if r['ok'])}/{len(results)} ok")
    return {"results": results, "note": note, "installed": sum(1 for r in results if r["ok"]), "total": len(results)}


@app.post("/infra/{project_id}/test-auth")
def infra_test_auth(project_id: int, request: Request, body: dict = Body(default={}), user: str = Depends(require_operator)):
    """Read-only auth probe: does a key or password actually log in to this project's
    VMs THROUGH the jump host? Nothing is changed on the VMs. Pick a method:
      • method='key'      → SLEP's managed key (default) or a stored ssh credential's key
      • method='password' → a typed password, a stored credential's password, or the
                            project's saved (Vault) login password
    Per host it reports ok, a plain-English reason, who you logged in as, and whether
    cloud-init is present — a missing cloud-init is why a baked-in password/key never
    took."""
    _guard_project(request, project_id, "operator")
    import shutil, tempfile
    from . import keydist
    meta = db.get_infra(project_id)
    if not meta:
        raise HTTPException(status_code=404, detail="Not an infrastructure project.")
    iid = meta.get("inventory_id")
    hosts = db.list_hosts(iid) if iid else []
    if not hosts:
        return {"results": [], "note": "No VMs in this project's inventory yet — apply first, then '→ Inventory'."}
    bastion = (db.get_inventory(iid) or {}).get("bastion") or ""
    method = (body.get("method") or "key").strip().lower()
    cred_id = body.get("credential_id")
    cred = db.get_credential(int(cred_id), include_secret=True) if cred_id else None

    keyfile, tmp_key, sshpass, password = "", None, "", ""
    try:
        if method == "key":
            if cred:
                if (cred.get("kind") or "") != "ssh" or not (cred.get("secret") or "").strip():
                    return {"results": [], "note": f"Credential “{cred.get('name')}” has no SSH private key to test."}
                tmp_key = tempfile.NamedTemporaryFile("w", delete=False, prefix="slep-test-", suffix=".key")
                tmp_key.write(cred["secret"] if cred["secret"].endswith("\n") else cred["secret"] + "\n")
                tmp_key.close(); os.chmod(tmp_key.name, 0o600); keyfile = tmp_key.name
            else:
                keyfile = keydist.managed_key_path()
                if not keyfile:
                    return {"results": [], "note": "SLEP has no managed key. Reset it under Credentials, then try again."}
        else:  # password
            if (body.get("password") or "").strip():
                password = body["password"]
            elif cred:
                password = (cred.get("secret") or "")
            else:
                password = _infra_login_password(meta, org_ids=_infra_secret_org_ids(project_id))
            if not password:
                return {"results": [], "note": "No password to test — type one, pick a password credential, or set one under ⚙ Access."}
            sshpass = shutil.which("sshpass") or ""
            if not sshpass:
                return {"results": [], "note": "`sshpass` isn't installed on the SLEP host — can't test a password here."}

        # If there's a jump host, first confirm IT accepts SLEP's managed key. Every
        # per-host probe hops through the jump host with that key, so if the jump host
        # doesn't trust it the probes all fail with a target-blaming message ("tunnel
        # closed") — pointing the operator at the VM when the jump host is the fault.
        # Check it once, up front, and say so plainly.
        if bastion:
            mk = keydist.managed_key_path()
            bcmd = keydist.probe_cmd("", bastion, keyfile=mk) if mk else None
            if bcmd:
                try:
                    br = subprocess.run(bcmd, capture_output=True, text=True, timeout=20)
                    if br.returncode != 0:
                        return {"results": [], "bastion": bastion,
                                "note": (f"The jump host {bastion} isn't accepting SLEP's key, so nothing can hop "
                                         f"through it to the VMs. Run “Prepare jump host” (or check its address/login), "
                                         f"then test again.\n\n({keydist._err_line(br, has_bastion=False)})")}
                except Exception:  # noqa: BLE001 — fall through to per-host probing
                    pass

        results = []
        for h in hosts:
            u = (h.get("variables") or {}).get("ansible_user") or meta.get("ssh_user") or ""
            target = (f"{u}@" if u else "") + h["address"]
            cmd = keydist.probe_cmd(keydist.hop_for(bastion, h["address"]), target, keyfile=keyfile, sshpass=sshpass)
            env = dict(os.environ)
            if sshpass:
                env["SSHPASS"] = password
            ok, detail, who, ci = False, "", "", ""
            try:
                r = subprocess.run(cmd, capture_output=True, text=True, timeout=30, env=env)
                ok = r.returncode == 0 and "SLEP_AUTH_OK" in (r.stdout or "")
                if ok:
                    who, ci = keydist.parse_probe(r.stdout)
                    detail = "authenticated"
                else:
                    detail = keydist._err_line(r, bool(bastion))
            except subprocess.TimeoutExpired:
                detail = "timed out"
            except Exception as e:  # noqa: BLE001
                detail = str(e)
            results.append({"name": h["name"], "ip": h["address"], "target": target,
                            "ok": ok, "detail": detail, "who": who, "cloud_init": ci})
    finally:
        if tmp_key:
            try:
                os.unlink(tmp_key.name)
            except OSError:
                pass

    label = "SLEP managed key" if method == "key" and not cred else \
            (f"credential “{cred['name']}”" if cred else "typed password" if method == "password" else "key")
    n_ok = sum(1 for r in results if r["ok"])
    # When EVERY host refuses login and none of them are 'permission denied' (i.e. the
    # account/sshd isn't even answering), the usual cause is a base image that doesn't
    # run cloud-init — so the account, password and keys SLEP wrote were never applied.
    # The per-host probe can't read cloud-init status without logging in, so surface the
    # hint here rather than leaving the operator with only "tunnel closed".
    note = ""
    if results and n_ok == 0:
        refused = any("refused" in (r.get("detail") or "").lower() or "denied" in (r.get("detail") or "").lower() for r in results)
        if not refused:
            note = ("None of the VMs answered on SSH. If this base image was INSTALLED from an ISO "
                    "(rather than a cloud image), it likely doesn't run cloud-init — so the admin account, "
                    "password and keys SLEP configured were never created and sshd may be off. Rebuild from "
                    "an Ubuntu CLOUD image (a *-cloudimg / .img that runs cloud-init on first boot). To confirm "
                    "on the hypervisor:  sudo virt-cat -d <vm> /var/log/cloud-init.log")
    db.log_audit("infra_test_auth", user, f"project #{project_id} via {label}: {n_ok}/{len(results)} ok")
    return {"results": results, "note": note, "method": method, "label": label, "bastion": bastion,
            "ok": n_ok, "total": len(results)}


_SAFE_ID = re.compile(r"[^A-Za-z0-9_.-]")


def _diag_remote_script(domain: str, vmuser: str) -> str:
    """A read-only shell script run ON the hypervisor to inspect one VM's disk with
    libguestfs (virt-cat) — no VM login needed. Reports domain state, whether cloud-init
    is present and ran, and whether the login account exists with a password."""
    d = _SAFE_ID.sub("", domain)
    u = _SAFE_ID.sub("", vmuser) or "root"
    return (
        f"d='{d}'; u='{u}'; "
        "printf 'STATE='; (virsh domstate \"$d\" 2>/dev/null || sudo -n virsh domstate \"$d\" 2>/dev/null || echo unknown) | head -1; "
        "if ! command -v virt-cat >/dev/null 2>&1; then echo VIRTCAT=missing; exit 0; fi; "
        "vc(){ virt-cat -d \"$d\" \"$1\" 2>/dev/null || sudo -n virt-cat -d \"$d\" \"$1\" 2>/dev/null; }; "
        "if ! vc /etc/hostname >/dev/null 2>&1; then echo ACCESS=denied; exit 0; fi; "
        "if vc /etc/cloud/cloud.cfg >/dev/null 2>&1; then echo CLOUDINIT=present; else echo CLOUDINIT=absent; fi; "
        "if vc /var/lib/cloud/data/result.json >/dev/null 2>&1 || vc /var/lib/cloud/data/status.json >/dev/null 2>&1; then echo RAN=yes; else echo RAN=no; fi; "
        "sl=$(vc /etc/shadow 2>/dev/null | grep \"^$u:\"); "
        "if printf '%s\\n' \"$sl\" | grep -q \"^$u:[$]\"; then echo ACCT=haspass; elif [ -n \"$sl\" ]; then echo ACCT=locked; else echo ACCT=absent; fi; "
        "vc /var/log/cloud-init.log 2>/dev/null | tail -4 | sed 's/^/LOG /'"
    )


def _diag_note(r: dict) -> str:
    """Turn a parsed per-VM diagnosis into one plain-English sentence."""
    if r.get("virtcat") == "missing":
        return "Can't diagnose — install libguestfs-tools on the hypervisor (apt-get install -y libguestfs-tools)."
    if r.get("access") == "denied":
        return "Couldn't read the VM's disk on the hypervisor — the jump-host login needs sudo/root or libvirt access there."
    if r.get("cloud_init") == "absent":
        return "This base image has no cloud-init — so the account, password and keys SLEP configured were never applied. Rebuild from an Ubuntu cloud image."
    if r.get("cloud_init") == "present" and r.get("ran") == "no":
        return "cloud-init is installed but hasn't run — the NoCloud datasource is likely disabled on this image (datasource_list: [None])."
    if r.get("account") == "absent":
        return "cloud-init ran but the login account wasn't created — check the account name matches."
    if r.get("account") == "locked":
        return "The account exists but has no usable password (locked) — key login should work; for password login, set one and re-apply."
    if r.get("account") == "haspass":
        return "cloud-init created the account with a password. If login still fails, the password you're typing differs from the one configured, or sshd isn't up yet."
    return "Inconclusive — see the cloud-init log lines."


@app.post("/infra/{project_id}/diagnose")
def infra_diagnose(project_id: int, request: Request, user: str = Depends(require_operator)):
    """Diagnose why a project's VMs are unreachable WITHOUT logging into them: SSH to
    the hypervisor with SLEP's managed key and read each VM's disk with libguestfs
    (virt-cat) — reporting whether cloud-init is present, whether it ran, and whether
    the login account exists with a password. This is the ground truth behind
    'password rejected at the console' / 'tunnel closed before login'."""
    _guard_project(request, project_id, "operator")
    meta = db.get_infra(project_id)
    if not meta:
        raise HTTPException(status_code=404, detail="Not an infrastructure project.")
    if (meta.get("provider") or "") != "libvirt":
        return {"results": [], "note": "Disk diagnosis is only available for libvirt projects."}
    iid = meta.get("inventory_id")
    hosts = db.list_hosts(iid) if iid else []
    if not hosts:
        return {"results": [], "note": "No VMs in this project's inventory yet — apply first, then '→ Inventory'."}
    bastion = (db.get_inventory(iid) or {}).get("bastion") or _project_hypervisor_bastion(project_id)
    if not bastion:
        return {"results": [], "note": ("No hypervisor SSH host is known for this project. Set the jump host (the "
                                        "hypervisor) under ⚙ Access, then diagnose again.")}
    if not keydist.managed_key_path():
        return {"results": [], "note": "SLEP has no managed key. Reset it under Credentials, then run 'Prepare jump host'."}
    results = []
    for h in hosts:
        vmuser = (h.get("variables") or {}).get("ansible_user") or meta.get("ssh_user") or "root"
        cmd = keydist.run_on_host_cmd(bastion, _diag_remote_script(h["name"], vmuser))
        r = {"name": h["name"], "ip": h["address"], "state": "", "cloud_init": "",
             "ran": "", "account": "", "log": [], "virtcat": "", "access": ""}
        if not cmd:
            r["note"] = "No managed key."; results.append(r); continue
        try:
            p = subprocess.run(cmd, capture_output=True, text=True, timeout=45)
            for ln in (p.stdout or "").splitlines():
                if ln.startswith("STATE="): r["state"] = ln[6:].strip()
                elif ln.startswith("CLOUDINIT="): r["cloud_init"] = ln[10:].strip()
                elif ln.startswith("RAN="): r["ran"] = ln[4:].strip()
                elif ln.startswith("ACCT="): r["account"] = ln[5:].strip()
                elif ln.startswith("VIRTCAT="): r["virtcat"] = ln[8:].strip()
                elif ln.startswith("ACCESS="): r["access"] = ln[7:].strip()
                elif ln.startswith("LOG "): r["log"].append(ln[4:])
            if p.returncode != 0 and not any([r["state"], r["cloud_init"], r["virtcat"], r["access"]]):
                r["note"] = "Couldn't reach the hypervisor over SSH — " + keydist._err_line(p, has_bastion=False)
            else:
                r["note"] = _diag_note(r)
        except subprocess.TimeoutExpired:
            r["note"] = "Timed out reading the VM's disk on the hypervisor."
        except Exception as e:  # noqa: BLE001
            r["note"] = str(e)
        results.append(r)
    db.log_audit("infra_diagnose", user, f"project #{project_id}: {len(results)} VM(s)")
    return {"results": results, "note": "", "bastion": bastion}


@app.post("/infra/{project_id}/inventory")
def infra_to_inventory(project_id: int, request: Request, user: str = Depends(require_operator)):
    """After apply, read the created VMs (sysible_hosts) into a SLEP Ansible
    inventory for this project. Reuses/refreshes the project's infra inventory on
    re-run, so the Configure (Ansible) step can immediately target the new
    machines."""
    _guard_project(request, project_id, "operator")
    project = db.get_project(project_id)
    meta = db.get_infra(project_id)
    if not project or not meta:
        raise HTTPException(status_code=404, detail="Not an infrastructure project.")
    iid, name, n = _build_infra_inventory(project, meta)
    db.log_audit("infra_to_inventory", user, f"{n} host(s) into inventory #{iid}")
    return {"inventory_id": iid, "name": name, "hosts": n}


@app.patch("/infra/{project_id}")
def infra_update(project_id: int, request: Request, body: dict = Body(...), user: str = Depends(require_operator)):
    """Update an infrastructure project's settings. Currently the SSH jump host
    (bastion) used to reach its VMs — designating it here (project level) applies
    it to every inventory the project owns, so you don't have to set it on each
    inventory. Empty clears it. For libvirt this is normally the hypervisor and is
    auto-derived on create; this lets you view/override it."""
    _guard_project(request, project_id, "operator")
    meta = db.get_infra(project_id)
    if not meta:
        raise HTTPException(status_code=404, detail="Not an infrastructure project.")
    if "bastion" in body:
        bastion = _validate_bastion(str(body.get("bastion") or ""))
        db.set_infra_bastion(project_id, bastion)
        # Push it down to the project's inventories so runs/tests hop through it —
        # the whole point of setting it once at the project level.
        for inv in db.list_inventories(project_id=project_id):
            db.set_inventory_bastion(inv["id"], bastion)
        db.log_audit("infra_bastion_set", user, f"project #{project_id} → '{bastion or '(cleared)'}'")
    if "ssh_user" in body:
        # The login user must be ONE value everywhere — the cloud-init that creates
        # the account, the Terraform output that feeds the inventory's ansible_user,
        # and the built inventory. Changing it here keeps all three in step so runs
        # log into the same account the keys were installed on.
        su = infra._one_line(str(body.get("ssh_user") or "")).strip()
        if su:
            _set_infra_login_user(project_id, su)
            _refresh_infra_cloudinit(project_id)   # rebuild so the account it creates matches
            db.log_audit("infra_ssh_user_set", user, f"project #{project_id} → {su}")
    if "ssh_password" in body:
        # Set (or clear) the login user's password and turn ON password SSH, so a
        # VM can be reached even before its key lands. The value may be a Vault
        # variable (`vault.NAME`) so the plaintext never rides in the request or
        # the audit log; it's hashed into the cloud-init, never stored in the clear.
        raw = str(body.get("ssh_password") or "").strip()
        pw = _resolve_secret_ref(raw, org_ids=_visible_org_ids(request)) if raw else ""
        if raw and not pw:
            raise HTTPException(status_code=400,
                                detail=f"Vault variable '{raw}' not found — add it under Secrets first, "
                                       f"or enter a literal password.")
        if pw:
            _refresh_infra_cloudinit(project_id, password=pw)
            # Persist the password so "Fix SSH" / the reachability check can reuse it:
            # the vault REFERENCE (name only) when it's a variable, AND the resolved
            # password ENCRYPTED at rest — so a LITERAL is kept too (encrypted), not
            # thrown away. Both let SLEP log in later; neither stores plaintext.
            db.set_infra_ssh_password_ref(project_id, _secret_ref_name(raw))
            db.set_infra_ssh_password_enc(project_id, vault.encrypt(pw))
            db.log_audit("infra_ssh_password_set", user,
                         f"project #{project_id} ({'vault' if raw != pw else 'literal'})")
    if "login_credential_id" in body:
        # Pick a STORED credential (from the Credentials tab) as the login account —
        # the Controller model, using a credential you made rather than SLEP inventing
        # one. A password credential sets the VM's user+password; an SSH-key credential
        # sets the user + bakes its key. Ansible/Salt then default to this credential.
        v = body.get("login_credential_id")
        lcid = int(v) if v not in (None, "", 0) else None
        if lcid is not None:
            cred = db.get_credential(lcid, include_secret=True)
            if not cred:
                # The picked credential no longer exists (deleted, or a stale id the UI
                # submitted). Give an actionable message rather than a bare 404 that
                # looks like the credential shown in the dropdown is missing.
                raise HTTPException(status_code=400,
                                    detail="That login credential no longer exists — pick another in the dropdown (or choose “Enter a username + password manually”).")
            uname = (cred.get("username") or "").strip()
            if uname:
                _set_infra_login_user(project_id, uname)
            if cred.get("kind") == "ssh_password":
                secret = cred.get("secret") or ""
                db.set_infra_ssh_password_enc(project_id, vault.encrypt(secret))
                db.set_infra_deploy_credential(project_id, None)
                db.set_infra_deploy_public_key(project_id, "")
                _refresh_infra_cloudinit(project_id, password=secret)
            elif cred.get("kind") == "ssh":
                db.set_infra_deploy_credential(project_id, lcid)
                _refresh_infra_cloudinit(project_id)
        db.set_infra_login_credential(project_id, lcid)
        db.log_audit("infra_login_credential_set", user, f"project #{project_id} → {lcid}")
    if "deploy_credential_id" in body or "deploy_public_key" in body:
        # The key baked into the VMs, from EITHER a stored SSH credential (pick from
        # the Credentials tab) OR a literal public key pasted in Access. Setting one
        # clears the other; empty on both falls back to just the SLEP managed key.
        # The key lands in the cloud-init on the rebuild below (re-apply, or Fix SSH,
        # pushes it to existing VMs).
        cid = None
        if "deploy_credential_id" in body:
            v = body.get("deploy_credential_id")
            cid = int(v) if v not in (None, "", 0) else None
            if cid is not None:
                cred = db.get_credential(cid)
                if not cred:
                    raise HTTPException(status_code=404, detail="Credential not found.")
                if cred.get("kind") != "ssh":
                    raise HTTPException(status_code=400, detail="Pick an SSH key credential (not a password/cloud one).")
        lit = ""
        if "deploy_public_key" in body:
            lit = infra._sanitize_pubkey(str(body.get("deploy_public_key") or ""))
            if lit and not any(lit.startswith(t) for t in ("ssh-ed25519 ", "ssh-rsa ", "ecdsa-sha2-", "ssh-dss ", "sk-ssh-", "sk-ecdsa-")):
                raise HTTPException(status_code=400, detail="That doesn't look like an SSH public key (should start with e.g. ssh-ed25519 or ssh-rsa).")
        db.set_infra_deploy_credential(project_id, cid)
        db.set_infra_deploy_public_key(project_id, lit)
        _refresh_infra_cloudinit(project_id)
        db.log_audit("infra_deploy_key_set", user, f"project #{project_id} cred={cid} literal={'yes' if lit else 'no'}")
    return _mask_infra(db.get_infra(project_id))


def _enroll_infra_hosts(project_id: int, controller_id=None):
    """Register a project's applied VMs (the sysible_hosts output) into a
    Controller as SSH hosts. Returns {results, enrolled, total, controller}.
    `controller_id` overrides the infra's configured Controller (so the operator
    can enroll on demand into any connected Controller); when it's given and the
    infra had none stored, it's persisted so key-baking and later enrolls reuse
    it. Raises HTTPException when the project isn't infra, no Controller is chosen
    or found, or apply produced no hosts yet."""
    meta, ctrl = _resolve_enroll_controller(project_id, controller_id)   # picks/persists/clears stale
    hosts = _infra_applied_hosts(project_id)

    results, ok_n = [], 0
    for h in hosts:
        nm, ip = str(h.get("name") or ""), str(h.get("ip") or "")
        huser = str(h.get("user") or meta.get("ssh_user") or "root")
        if not ip:
            results.append({"name": nm, "ip": "", "ok": False, "detail": "no IP yet"})
            continue
        ok, detail = _controller_call(ctrl, lambda c: controller_import.register_ssh_host(
            ctrl["base_url"], ctrl["api_key"], nm, ip, huser, meta.get("environment", ""),
            cert_pem=c))
        ok_n += 1 if ok else 0
        results.append({"name": nm, "ip": ip, "ok": ok, "detail": detail,
                        "user": huser})
    return {"results": results, "enrolled": ok_n, "total": len(hosts), "controller": ctrl["name"]}


def _resolve_enroll_controller(project_id, controller_id=None):
    """Shared setup for enrollment: the infra meta + its chosen Controller (with key),
    persisting an operator-picked Controller. Raises HTTPException on the usual errors."""
    meta = db.get_infra(project_id)
    if not meta:
        raise HTTPException(status_code=404, detail="Not an infrastructure project.")
    def _live(cid):
        return db.get_controller(cid, include_key=True) if cid else None

    # A DANGLING ID IS NOT A CHOICE. It is a pointer to something that was
    # deleted, and honouring it as though somebody had just picked it is how
    # "I deleted my Controller and re-added it with the same name" became a
    # failed run: the id changed, and the saved Enroll step still named the old
    # one. The step's id was passed straight in as the operator's intent, so the
    # fallback this function documents -- "the project's stored/only
    # Controller" -- was never reached, and the only id that COULD be cleared
    # was the infra row's. The run failed identically every time.
    #
    # Same shape as a pipeline step pointing at a deleted inventory: what is
    # stored is checked against what exists before it is treated as a decision.
    ctrl = _live(controller_id)
    if controller_id and not ctrl:
        controller_id = None
    if not ctrl:
        ctrl = _live(meta.get("controller_id"))
        if not ctrl and meta.get("controller_id"):
            # Clear it so the UI stops re-sending it and offers the picker.
            db.set_infra_controller(project_id, None)
    if not ctrl:
        live = db.list_controllers()
        if len(live) == 1:
            # Exactly one is connected, so there is nothing to choose between.
            # Refusing here is pure friction -- it is the answer to the question
            # it would be asking.
            ctrl = _live(live[0]["id"])
    if not ctrl:
        if not db.list_controllers():
            raise HTTPException(status_code=400,
                                detail="No Controller is connected — connect one under "
                                       "Controllers, then re-run this step.")
        raise HTTPException(status_code=400,
                            detail="The saved Controller was removed, and more than one is "
                                   "connected — pick which to enroll into.")
    # Remember the Controller actually used, so later enrolls and the key-bake on
    # the next apply reuse it. Targeted update — the full set_infra would wipe
    # the infra's other columns.
    if meta.get("controller_id") != int(ctrl["id"]):
        db.set_infra_controller(project_id, int(ctrl["id"]))
    return meta, ctrl


# How long to wait for an installed agent to actually appear on the Controller.
# The poll exits the moment every host is confirmed, so a generous ceiling costs
# nothing when enrolment works and only matters when it does not.
_ENROLL_CONFIRM_SECONDS = 120
_ENROLL_POLL_SECONDS = 5


def _ask_why_not_enrolled(bastion: str, keyfile: str, r: dict) -> dict:
    """Run the agent probe on one host. Never raises: a probe that cannot run is
    an empty answer, and an empty answer leaves the old advice in place rather
    than replacing it with a worse one."""
    try:
        cmd = keydist.agent_diagnose_cmd(bastion, f"{r.get('user') or 'root'}@{r['ip']}",
                                         keyfile)
        if not cmd:
            return {}
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=45)
        return keydist.read_diagnosis(out.stdout or "")
    except Exception:  # noqa: BLE001 - a failed probe must not fail the enrolment
        return {}


def _confirm_enrolled(ctrl: dict, results: list, bastion: str = "",
                      keyfile: str = "") -> str:
    """Mark a host enrolled only once the Controller lists its agent.

    INSTALLING THE AGENT IS NOT ENROLLING IT. The install step only proves that
    run_agent.sh exited 0 on the VM; the agent registers with the Controller
    afterwards, over the network, on its own schedule. So "it worked" and "it
    installed and then never registered" are indistinguishable from the installer's
    exit status -- and they were reported identically:

        OK ubuntu-1 192.168.122.133 - agent installed - self-enrolling
        ...
        Enrolled 4/4 into Sysible Controller.
        == finished: exit code 0 ==

    against a Controller dashboard reading "0 agents enrolled". Four ticks, a
    success summary and a zero exit code for work that had not happened: the word
    "Enrolled" was printed over a number that counted installations.

    So ask the Controller. fetch_hosts() reads its /agents endpoint -- the same
    list the dashboard's counter comes from -- which makes this the one check that
    cannot disagree with what the operator is looking at.

    Matches on name OR address, because an agent registers under the hostname the
    guest believes it has, which is not always the name Terraform gave the domain.

    Returns the last error from reading the Controller, or '' if it read cleanly.
    """
    installed = [r for r in results if r.get("ok")]
    if not installed:
        return ""
    seen_names: set = set()
    seen_addrs: set = set()
    last_err = ""

    def _is_enrolled(r) -> bool:
        return (str(r.get("name") or "").strip().lower() in seen_names
                or str(r.get("ip") or "").strip() in seen_addrs)

    deadline = time.monotonic() + _ENROLL_CONFIRM_SECONDS
    while True:
        try:
            reply = _controller_call(ctrl, lambda c: controller_import.fetch_hosts(
                ctrl["base_url"], ctrl["api_key"], cert_pem=c))
            # fetch_hosts returns {"hosts": [...], "errors": [...]} -- NOT the bare
            # list its docstring used to claim. Iterating the dict yields its keys,
            # so the first version of this read every agent as the string "hosts"
            # and confirmed nothing. Accept a bare list too, in case it ever becomes
            # one, rather than depending on the shape a second time.
            hosts = reply.get("hosts", []) if isinstance(reply, dict) else (reply or [])
            last_err = ""
            for h in hosts:
                if str(h.get("source") or "") != "agent":
                    continue
                nm = str(h.get("name") or "").strip().lower()
                ad = str(h.get("address") or "").strip()
                if nm:
                    seen_names.add(nm)
                if ad:
                    seen_addrs.add(ad)
        except Exception as e:  # noqa: BLE001 - an unreadable Controller is a finding, not a crash
            last_err = str(e)[:200]
        if all(_is_enrolled(r) for r in installed) or time.monotonic() >= deadline:
            break
        time.sleep(_ENROLL_POLL_SECONDS)

    for r in installed:
        if _is_enrolled(r):
            r["detail"] = "agent installed and enrolled"
            r["enrolled"] = True
        else:
            r["ok"] = False
            r["enrolled"] = False
            # ASK THE HOST. SLEP installed the bundle over SSH seconds ago and
            # still has the key and the jump host, so "check systemctl status on
            # the host" is advice it can take itself -- once, on the host that
            # failed, instead of leaving four of them to a manual session each.
            why, diag = "", {}
            if keyfile and r.get("ip"):
                diag = _ask_why_not_enrolled(bastion, keyfile, r)
                why = keydist.diagnosis_sentence(diag)
            r["diag"] = diag
            r["detail"] = (
                f"agent installed, but {ctrl['name']} still does not list it after "
                f"{_ENROLL_CONFIRM_SECONDS}s"
                + (f" - the Controller's agent list could not be read: {last_err}"
                   if last_err else
                   f" - {why}" if why else
                   " - check `systemctl status sysible-agent` and its journal on the host")
            )
    return last_err


def _fetch_agent_bundle_tofu(ctrl: dict, environment: str = "") -> bytes:
    """Download an agent bundle with the Controller's PINNED certificate.

    The trust-on-first-use half is unchanged and now shared by every route that
    reaches a saved Controller: no pinned cert means pin what it presents and
    retry. What is gone is re-pinning a cert that was already pinned and has
    CHANGED — see _controller_call. Enrolment is the worst place to trust a
    changed certificate silently, because the bundle it downloads carries a
    one-time enrollment token for the host."""
    return _controller_call(ctrl, lambda c: controller_import.fetch_agent_bundle(
        ctrl["base_url"], ctrl["api_key"], environment=environment, cert_pem=c))


def _disenroll_infra_hosts(project_id: int, names, emit=None, controller_id=None) -> int:
    """Remove this project's destroyed VMs from the Controller. Returns the count.

    WHY THIS EXISTS. A destroyed VM cannot disenroll itself: disenroll_agent.sh
    runs ON the host and authenticates with the agent secret in its state file,
    and both went with the disk. So a destroy removed the machines from the
    hypervisor and from SLEP's inventory while the Controller went on listing
    them for ever, and the next build -- same hostnames, new DHCP leases --
    enrolled as brand-new agents beside them. Two runs, sixteen records for
    eight machines, half of them dead.

    STRICTLY SCOPED. It removes only agents whose hostname is one THIS project
    just destroyed, passed in by the caller from the project's own inventory.
    Nothing is matched by address, by prefix or by guesswork: deleting a
    Controller record is destructive and outward-facing, so the rule is "a name
    this project built, or nothing".

    Best-effort by design and never raises: a destroy that tore the machines
    down is not a failed destroy because the Controller could not be reached.
    Whatever happened is said in the log instead."""
    say = emit or (lambda _m: None)
    want = {str(n).strip().lower() for n in (names or []) if str(n).strip()}
    if not want:
        return 0
    try:
        meta, ctrl = _resolve_enroll_controller(project_id, controller_id)
    except Exception as e:  # noqa: BLE001 -- no Controller configured is not an error here
        say(f"-- SLEP: not removing the destroyed VM(s) from a Controller — none resolved ({e}).")
        return 0
    try:
        reply = _controller_call(ctrl, lambda c: controller_import.fetch_hosts(
            ctrl["base_url"], ctrl["api_key"], cert_pem=c))
        hosts = reply.get("hosts", []) if isinstance(reply, dict) else (reply or [])
    except Exception as e:  # noqa: BLE001
        say(f"-- SLEP: could not ask {ctrl.get('name') or 'the Controller'} what it has, so "
            f"the destroyed VM(s) are still enrolled there ({e}).")
        return 0

    targets = []
    for h in hosts:
        if str(h.get("source") or "") != "agent":
            continue          # an SSH-managed host is not ours to delete
        if str(h.get("name") or "").strip().lower() not in want:
            continue
        hid = str(((h.get("variables") or {}).get("sysible_host_id")) or "").strip()
        if hid:
            targets.append((h.get("name"), h.get("address"), hid))
    if not targets:
        return 0

    gone, failed = 0, []
    for nm, addr, hid in targets:
        try:
            if _controller_call(ctrl, lambda c, _h=hid: controller_import.delete_agent(
                    ctrl["base_url"], ctrl["api_key"], _h, cert_pem=c)):
                gone += 1
            else:
                failed.append(f"{nm} (the Controller had no such host)")
        except Exception as e:  # noqa: BLE001
            failed.append(f"{nm} ({e})")
    if gone:
        say(f"-- SLEP: removed {gone} destroyed VM(s) from {ctrl.get('name') or 'the Controller'} "
            f"— they cannot disenroll themselves once their disk is gone, and leaving them "
            f"would double the host list on the next build.")
    for f in failed:
        say(f"-- SLEP: still enrolled in the Controller: {f}")
    return gone


def _enroll_infra_agents(project_id: int, controller_id=None, environment=None):
    """Enroll a project's applied VMs as AGENTS (the pull model): for each VM, download a
    fresh one-time bundle from the project's Controller with the machine API key, then
    install it over SSH (SLEP's managed key, through the jump host). The agent then
    self-enrolls OUTBOUND — no inbound SSH-as-root and no human superuser token, which is
    why plain SSH-host registration (POST /remote/hosts) failed. Returns the same shape
    as _enroll_infra_hosts: {results, enrolled, total, controller}.

    `environment` (optional) overrides the infra project's stored environment for this
    enroll — used by the pipeline Enroll step's Environment picker. When given it's also
    persisted so it sticks; None keeps the project's stored environment."""
    import base64
    import subprocess
    meta, ctrl = _resolve_enroll_controller(project_id, controller_id)
    bastion = meta.get("bastion") or ""
    # The Controller environment the bundle is stamped with, so each VM self-enrolls
    # straight into it instead of "Unassigned". A per-call override (pipeline step) wins
    # and is persisted; otherwise use the infra project's stored environment. Empty →
    # unassigned, as before.
    if environment is not None:
        environment = str(environment or "").strip()
        db.set_infra_environment(project_id, environment)
    else:
        environment = str(meta.get("environment") or "").strip()
    mk = keydist.managed_key_path()
    if not mk:
        raise HTTPException(status_code=400,
                            detail="SLEP has no managed SSH key yet — distribute it to the VMs first.")
    hosts = _infra_applied_hosts(project_id)

    def _enroll_one(h):
        """Fetch this VM's one-time bundle and install the agent over SSH.

        ONE HOST'S WORTH OF WORK, so it can be run for many at once. As a serial
        loop this was a Controller round-trip plus an SSH install (180s timeout)
        per VM, in series: a hundred VMs at fifteen seconds each is twenty-five
        minutes, and one unreachable VM cost three minutes before the next was
        tried. Nothing here is shared between hosts -- each bundle is single-use
        and fetched for that host alone -- so there is no order to preserve
        beyond the result list, which _per_host keeps."""
        nm, ip = str(h.get("name") or ""), str(h.get("ip") or "")
        huser = str(h.get("user") or meta.get("ssh_user") or "root")
        if not ip:
            return {"name": nm, "ip": "", "ok": False, "detail": "no IP yet"}
        try:
            zip_bytes = _fetch_agent_bundle_tofu(ctrl, environment=environment)
        except controller_import.ControllerImportError as e:
            return {"name": nm, "ip": ip, "ok": False, "detail": str(e)}
        cmd = keydist.agent_install_cmd(bastion, f"{huser}@{ip}", mk)
        try:
            r = subprocess.run(cmd, input=base64.b64encode(zip_bytes).decode(),
                               capture_output=True, text=True, timeout=180)
        except subprocess.TimeoutExpired:
            return {"name": nm, "ip": ip, "ok": False,
                    "detail": "timed out installing the agent"}
        ok = r.returncode == 0 and "SLEP_AGENT_OK" in (r.stdout or "")
        detail = "agent installed — self-enrolling" if ok else keydist._err_line(r, bool(bastion))
        return {"name": nm, "ip": ip, "ok": ok, "detail": detail}

    results = []
    for h, r in zip(hosts, _per_host(hosts, _enroll_one)):
        if isinstance(r, Exception):
            # _per_host hands an exception back as that host's result rather than
            # losing the other ninety-nine with it. Report it as that host's.
            r = {"name": str(h.get("name") or ""), "ip": str(h.get("ip") or ""),
                 "ok": False, "detail": f"enrolment failed: {r}"}
        results.append(r)
    ok_n = sum(1 for r in results if r.get("ok"))
    # Everything above only proves the installer ran. Ask the Controller what it
    # actually has before calling any of it enrolment.
    _confirm_enrolled(ctrl, results, bastion=bastion, keyfile=mk)
    return {"results": results,
            "enrolled": sum(1 for r in results if r.get("ok")),
            "installed": ok_n,
            "total": len(hosts), "controller": ctrl["name"]}


@app.post("/infra/{project_id}/enroll")
def infra_enroll(project_id: int, request: Request, body: dict = Body(default=None),
                 user: str = Depends(require_operator)):
    """After `terraform apply`, enroll the created VMs (the sysible_hosts output) into a
    Controller. Default method is AGENT enrollment (the VM installs the Controller's
    agent over SSH and self-enrolls) — this is what works with SLEP's machine API key.
    Pass method:"ssh" to instead register them as SSH-transport hosts (Sysible Connect;
    needs a Controller that accepts it). Uses the infra's configured Controller, or an
    optional `controller_id` to pick one on demand (then remembered for the project)."""
    _guard_project(request, project_id, "operator")
    b = body or {}
    cid = b.get("controller_id")
    cid = int(cid) if cid else None
    # Let the operator set/override the target Controller environment at enroll time
    # (the build wizard also stores it up front). Persisted so it drives the bundle's
    # environment stamp and any later enroll. Only touched when the key is present, so
    # a plain enroll never clears a previously-chosen environment.
    if "environment" in b:
        db.set_infra_environment(project_id, str(b.get("environment") or "").strip())
    if str(b.get("method") or "agent").lower() == "ssh":
        out = _enroll_infra_hosts(project_id, controller_id=cid)
    else:
        out = _enroll_infra_agents(project_id, controller_id=cid)
    db.log_audit("infra_enrolled", user,
                 f"{out['enrolled']}/{out['total']} into Controller '{out['controller']}'")
    return out
