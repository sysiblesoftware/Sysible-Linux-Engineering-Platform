"""Render a real SLEP view to static markup, so a view that cannot render fails.

This project has no JavaScript test runner and adding one to test a few views is
the wrong trade, so these go through the frontend's own esbuild plus
react-dom/server, driven from pytest.

TWO THINGS HAVE TO BE RIGHT or the harness lies:

  react/react-dom are left EXTERNAL and found via NODE_PATH. Bundle them and you
  get two copies of React's internals, the hook dispatcher comes back null, and
  EVERY render dies on "Cannot read properties of null (reading 'useState')" --
  sound view or not. A harness that fails identically on good and bad code proves
  nothing, and the first draft of this one did exactly that.

  The bundle is written to pytest's tmp dir, so node resolves those externals
  from THERE, not from cwd. CJS resolution walks up from the file, so cwd=FE does
  not help; NODE_PATH does.

Server rendering is not the browser, so check before calling a difference a bug.
A multi-child SVG <title> renders correctly in a real browser (checked, React
18.3.1) while server-rendering it has been seen to come out empty -- assert on
what a user would see, not on an artefact of rendering without a DOM.
"""
import json
import os
import shutil
import subprocess

APP = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FE = os.path.join(APP, "webgui", "frontend")
SRC = os.path.join(FE, "src")
ESBUILD = os.path.join(FE, "node_modules", ".bin", "esbuild")
REACT = os.path.join(FE, "node_modules", "react")

AVAILABLE = (shutil.which("node") is not None and os.path.exists(ESBUILD)
             and os.path.exists(REACT))
SKIP_REASON = "needs node plus the frontend's esbuild/react (npm install)"


def src(*parts):
    """A JSON-quoted absolute path to a frontend source file, for an import."""
    return json.dumps(os.path.join(SRC, *parts))


def render_jsx(source, tmp_path, argv=(), name="entry"):
    """Bundle `source` (JSX) and run it. Returns (stdout, error-or-None)."""
    entry = tmp_path / f"{name}.jsx"
    entry.write_text(source, encoding="utf-8")
    out = tmp_path / f"{name}.cjs"
    b = subprocess.run(
        [ESBUILD, str(entry), "--bundle", "--platform=node", "--format=cjs",
         "--jsx=automatic", "--external:react", "--external:react-dom",
         "--external:react/jsx-runtime", "--external:react-dom/server",
         "--outfile=" + str(out), "--log-level=error"],
        capture_output=True, text=True, cwd=FE, timeout=180)
    assert b.returncode == 0, f"esbuild failed: {b.stderr}"
    env = dict(os.environ, NODE_PATH=os.path.join(FE, "node_modules"))
    r = subprocess.run(["node", str(out), *map(str, argv)], env=env,
                       capture_output=True, text=True, cwd=FE, timeout=180)
    return r.stdout, (None if r.returncode == 0 else r.stderr)
