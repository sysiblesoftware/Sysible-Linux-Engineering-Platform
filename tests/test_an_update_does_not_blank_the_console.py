"""An update must not leave the console blank until someone hard-refreshes.

REPORTED TWICE: "The update killed the slep UI again" — /slep/ rendering nothing
but the themed background, #root empty, after `sysiblectl update`.

It was not the application code. The bundle built exactly as the image builds it
(SYSIBLE_BASE_PATH=/slep/) and served under /slep/ mounts and renders the sign-in
screen; verified in Chromium.

IT WAS THE CACHE POLICY ON ONE FILE. Vite content-hashes every bundle
(assets/index-BEyN7S-T.js), so a rebuild REMOVES the old filenames. index.html is
the only file that names them, and it was served by a bare FileResponse: ETag and
Last-Modified, and no Cache-Control at all. A response with no Cache-Control but a
Last-Modified may be cached heuristically -- the browser reuses it for a fraction
of its age without revalidating. So after an update the browser kept the OLD
index.html, requested the bundle it named, got a 404 from an image that no longer
contains it, and rendered an empty #root.

That is the whole mechanism, and it explains every symptom: blank on exactly the
paths a person had visited before, fine in a private window, and "fixed" by
Ctrl+Shift+R.

The assets need no policy of their own -- a changed file has a changed name, so
whatever is cached under the old name is never requested again. Only the index
has to be fresh, and it has to be fresh on EVERY route that can serve it.
"""
import re
from pathlib import Path

import pytest

SLEP = Path(__file__).resolve().parents[1]
SERVER = (SLEP / "webgui" / "server.py").read_text(encoding="utf-8")


def test_the_index_is_never_cached():
    assert "_NO_STORE" in SERVER
    m = re.search(r"_NO_STORE\s*=\s*\{([^}]*)\}", SERVER)
    assert m and "no-store" in m.group(1), m.group(1) if m else SERVER[:0]


def test_every_route_that_serves_the_index_says_so():
    """Three routes can serve it: /, the SPA fallback, and /index.html by name.
    The one that misses the header is the one the browser used."""
    assert "def _index_response()" in SERVER
    # No route may hand back the index through a bare FileResponse.
    bare = re.findall(r"FileResponse\(_index\(\)\)", SERVER)
    assert not bare, "a route still serves the index with no cache policy"
    # ...and the by-name case is routed through the helper too.
    assert 'target.name == "index.html"' in SERVER, \
        "/index.html requested by name bypasses the no-store"
    assert SERVER.count("_index_response()") >= 4


def test_the_helper_is_what_carries_the_header():
    # Match the whole return STATEMENT, not up to the first ")": _index() has a
    # closing paren of its own, and a lazy group stops there and never sees the
    # headers argument. (It did, and reported a correct helper as broken.)
    m = re.search(r"def _index_response\(\)[^\n]*\n(\s*return [^\n]+)", SERVER)
    assert m, "the helper no longer returns the index"
    line = m.group(1)
    assert "FileResponse" in line and "_index()" in line, line
    assert "_NO_STORE" in line, line


def test_the_hashed_assets_are_left_alone():
    """Giving them no-store too would re-download 3.8MB on every page load for no
    reason: their names already change when their contents do."""
    # The whole mount STATEMENT, not up to the first ")": str(DIST / "assets")
    # has parens of its own and [^)]* stops inside them, which let a mutation
    # that bolted no-store onto the mount survive this check. Same trap as the
    # helper regex above, found the same way.
    i = SERVER.index('app.mount("/assets"')
    stmt = SERVER[i:SERVER.index("\n\n", i)]
    assert "no-store" not in stmt, stmt


def test_the_controller_console_has_the_same_guarantee():
    """It had no-store on its PROXIED branch only. Reached directly on :8800 the
    same update could blank it, and the asymmetry is why one console broke and
    the other did not."""
    ctl = (SLEP.parents[0] / "controller" / "webgui" / "server.py").read_text(encoding="utf-8")
    i = ctl.index("index = _FRONTEND_DIST / \"index.html\"")
    block = ctl[i:i + 1400]
    assert block.count("no-store") >= 2, \
        "one of the Controller's index branches still has no cache policy"
    assert "FileResponse(index)\n" not in block, "the direct-port branch is still bare"
