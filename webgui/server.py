"""SLEP web console — BFF (:8810).

Serves the React SPA and proxies /api/* to the backend (:9100). Mirrors the
Sysible Controller console split: the browser talks only to this service, which
forwards to the backend. Auth for the MVP is a bearer token the SPA obtains from
the backend's /login and sends back through this proxy.

Serving order: the built Vite SPA at frontend/dist if present; otherwise the
no-build static console at static/index.html (so SLEP runs with zero node
toolchain — the "less of a hassle" promise extends to the console too).
"""
from __future__ import annotations

import os
import secrets
from pathlib import Path

import requests
from fastapi import FastAPI, Request, Response
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

BACKEND = os.environ.get("SLEP_BACKEND_URL", "http://127.0.0.1:9100").rstrip("/")
HERE = Path(__file__).resolve().parent
DIST = HERE / "frontend" / "dist"
STATIC = HERE / "static"

app = FastAPI(title="SLEP Console")

_HOP = {"content-length", "transfer-encoding", "connection", "host"}
_MAX_REQUEST_BYTES = int(os.environ.get("SLEP_MAX_REQUEST_BYTES", str(16 * 1024 * 1024)))

# SLOP SSO trust boundary (see backend/app.py). The backend trusts X-Sysible-User /
# X-Sysible-Role only when they arrive with a valid X-Sysible-Auth shared secret. A
# direct browser hitting this console must NEVER be able to forge those identity
# headers, so the BFF strips ALL inbound X-Sysible-* before forwarding. They are re-
# added only when trust mode is on AND the request already carries the correct shared
# secret — i.e. it genuinely came in on Caddy's hop into the console (Caddy sets these
# headers itself). The BFF can't tell "from Caddy" from "from browser" except by that
# secret, so the secret IS the gate. Trust mode off → all three are always dropped.
_TRUST_GATEWAY_AUTH = os.environ.get("SLEP_TRUST_GATEWAY_AUTH", "0") == "1"
_SSO_SHARED_SECRET = os.environ.get("SYSIBLE_SSO_SHARED_SECRET", "")
_SSO_HEADERS = ("x-sysible-user", "x-sysible-role", "x-sysible-auth")

# CSP for the SPA: self-hosted only (airgap-friendly). Monaco runs its language
# services in blob workers and uses eval in its tokenizer, so worker-src blob:
# and script-src 'unsafe-eval' are required; images/fonts allow data: URIs.
def _csp(script_extra: str = "", style_extra: str = "", font_extra: str = "") -> str:
    return (
        "default-src 'self'; "
        "img-src 'self' data:; "
        f"style-src 'self' 'unsafe-inline'{style_extra}; "
        f"script-src 'self' 'unsafe-eval'{script_extra}; "
        "worker-src 'self' blob:; "
        f"font-src 'self' data:{font_extra}; "
        # frame-ancestors 'self', not 'none': behind SLOP every app shares ONE
        # origin, and SLOP Administration hosts this console's settings UI in-page
        # rather than keeping a second copy that drifts. 'self' still refuses every
        # OTHER site, so the clickjacking protection is unchanged.
        "connect-src 'self'; frame-ancestors 'self'; base-uri 'self'")


_CSP = _csp()

# The NO-BUILD dev console (webgui/static/index.html) loads Monaco from a CDN —
# docs/RUNNING.md's "Development (without Docker)" says so, and says to vendor it
# under webgui/static/vs for airgapped installs (still a TODO in that file). The
# CSP above forbids exactly that, so following the documented dev steps gave a
# console whose editor never appeared, with only a CSP violation in the browser
# console to say why.
#
# So the fallback document gets a CSP that permits the one host it actually
# needs. The BUILT console — the only thing the Docker image and every SLOP
# install serve — keeps the airgap-friendly policy unchanged, which is checked by
# tests/test_the_dev_console_can_load_its_editor.py.
_MONACO_CDN = "https://cdn.jsdelivr.net"
_CSP_STATIC = _csp(script_extra=f" {_MONACO_CDN}",
                   style_extra=f" {_MONACO_CDN}",
                   font_extra=f" {_MONACO_CDN}")


@app.middleware("http")
async def guard(request: Request, call_next):
    cl = request.headers.get("content-length")
    if cl and cl.isdigit() and int(cl) > _MAX_REQUEST_BYTES:
        return JSONResponse({"detail": "Request body too large."}, status_code=413)
    resp = await call_next(request)
    resp.headers.setdefault("X-Content-Type-Options", "nosniff")
    resp.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
    resp.headers.setdefault("Referrer-Policy", "no-referrer")
    # Tied to the document actually being served, not to a build-time guess: the
    # built SPA keeps the strict policy, the no-build dev console gets the one
    # that lets its editor load.
    resp.headers.setdefault("Content-Security-Policy",
                            _CSP if (DIST / "index.html").exists() else _CSP_STATIC)
    if request.url.scheme == "https":
        resp.headers.setdefault("Strict-Transport-Security", "max-age=63072000; includeSubDomains")
    return resp


@app.get("/api/health")
def health():
    try:
        r = requests.get(f"{BACKEND}/healthz", timeout=5)
        return JSONResponse(r.json(), status_code=r.status_code)
    except requests.exceptions.RequestException as e:
        return JSONResponse({"status": "backend-unreachable", "error": str(e)}, status_code=502)


@app.api_route("/api/{path:path}", methods=["GET", "POST", "PUT", "PATCH", "DELETE"])
async def proxy(path: str, request: Request):
    """Forward /api/* to the backend, preserving method, query, body, and the
    Authorization bearer. Strips the /api prefix (the backend has no /api).

    Async so we can await the request body; the blocking `requests` call is run in
    a threadpool so it doesn't stall the event loop. Fine for a single-operator
    console; swap for httpx.AsyncClient if concurrency ever matters."""
    import anyio

    url = f"{BACKEND}/{path}"
    # Drop any client-supplied X-Sysible-* so a browser can't spoof a gateway identity;
    # re-add them below only for a request that already proves it came through the gateway.
    headers = {k: v for k, v in request.headers.items()
               if k.lower() not in _HOP and k.lower() not in _SSO_HEADERS}
    via_gateway = bool(
        _TRUST_GATEWAY_AUTH and _SSO_SHARED_SECRET
        and secrets.compare_digest(request.headers.get("x-sysible-auth", ""),
                                   _SSO_SHARED_SECRET))
    if via_gateway:
        # Legitimate gateway hop (valid shared secret) — forward the identity headers.
        for h in _SSO_HEADERS:
            v = request.headers.get(h)
            if v is not None:
                headers[h] = v
    # OVERWRITE X-Forwarded-For with one value we vouch for.
    #
    # The backend keys its per-IP login throttle on the RIGHTMOST hop, on the
    # reasoning that a trusted proxy APPENDS the real peer. True behind the SLOP
    # gateway, where Caddy appends — and not true standalone, because this BFF
    # used to forward the header through untouched and never append anything. A
    # standalone SLEP publishes :8810 on 0.0.0.0, so the value the throttle keyed
    # on was wholly attacker-chosen: one rotating header per attempt gave every
    # guess a fresh bucket and the 50-failure spray lockout never tripped.
    #
    # This BFF is the only client the backend has (it listens on 127.0.0.1:9100
    # inside the container and is not published), so this is the one place that
    # can decide. Behind the gateway, take the rightmost incoming hop — the
    # browser address Caddy appended, which a client cannot put anything to the
    # right of. Standalone, take the socket peer. Either way the backend reads a
    # single entry it can trust, and appending instead of replacing would have
    # made every browser behind SLOP share one bucket: the gateway's.
    for k in list(headers):
        if k.lower() == "x-forwarded-for":
            del headers[k]
    peer = request.client.host if request.client else ""
    if via_gateway:
        hops = [h.strip() for h in
                (request.headers.get("x-forwarded-for") or "").split(",") if h.strip()]
        headers["X-Forwarded-For"] = hops[-1] if hops else peer
    else:
        headers["X-Forwarded-For"] = peer
    body = await request.body()
    params = dict(request.query_params)

    def _do():
        return requests.request(request.method, url, params=params, data=body,
                                headers=headers, timeout=120)
    try:
        raw = await anyio.to_thread.run_sync(_do)
    except requests.exceptions.RequestException as e:
        return JSONResponse({"detail": f"backend unreachable: {e}"}, status_code=502)
    out_headers = {k: v for k, v in raw.headers.items() if k.lower() not in _HOP}
    return Response(content=raw.content, status_code=raw.status_code, headers=out_headers)


# ---- static SPA (mounted last so /api wins) --------------------------------
def _index() -> Path:
    if (DIST / "index.html").exists():
        return DIST / "index.html"
    return STATIC / "index.html"


# THE INDEX MUST NEVER BE CACHED, AND THE ASSETS BESIDE IT ALWAYS CAN BE.
#
# Vite content-hashes every bundle (assets/index-BEyN7S-T.js), so after a rebuild
# the old filenames DO NOT EXIST any more. index.html is the only file that names
# them, and it was served by a bare FileResponse -- no Cache-Control at all.
#
# With no Cache-Control but a Last-Modified, a browser is free to apply heuristic
# caching: it reuses the file for a fraction of its age WITHOUT revalidating. So
# after `sysiblectl update` the browser kept the OLD index.html, asked for the
# bundle it named, got 404 from an image that no longer contains it, and rendered
# an empty #root -- a blank page with only the themed background, which is
# exactly what was reported, twice, and exactly why a hard refresh "fixed" it.
#
# no-store on the index, immutable on the hashed assets. That is the standard SPA
# contract and it is what makes an update visible without a hard refresh.
_NO_STORE = {"Cache-Control": "no-store, must-revalidate"}


def _index_response() -> FileResponse:
    return FileResponse(_index(), headers=_NO_STORE)


@app.get("/")
def index():
    return _index_response()


# Serve built assets if present. They need no explicit policy: every bundle is
# content-hashed, so a changed file is a different URL and whatever the browser
# cached under the old name is simply never asked for again.
if DIST.exists():
    app.mount("/assets", StaticFiles(directory=str(DIST / "assets")),
              name="assets")
if STATIC.exists():
    app.mount("/static", StaticFiles(directory=str(STATIC)), name="static")


@app.get("/{path:path}")
def spa(path: str):
    # SPA fallback: any non-API path serves index.html (client-side routing).
    # SECURITY: resolve the requested path and confine it to the served root before
    # serving a file. Without this, a percent-encoded traversal (e.g. /%2e%2e/%2e%2e/
    # data/vault.key) survives URL normalisation, decodes to '..' here, and would let
    # an UNAUTHENTICATED caller read arbitrary files — including the vault key and the
    # SQLite DB. Anything that escapes the root falls through to index.html.
    base = (DIST if DIST.exists() else STATIC).resolve()
    try:
        target = (base / path.lstrip("/")).resolve()
    except (OSError, ValueError):
        return _index_response()
    if (target == base or base in target.parents) and target.is_file():
        # index.html can be reached by name as well as by fallback; it must carry
        # the same no-store either way, or the one route that misses it is the one
        # the browser used.
        if target.name == "index.html":
            return _index_response()
        return FileResponse(target)
    return _index_response()


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=int(os.environ.get("SLEP_CONSOLE_PORT", "8810")))
