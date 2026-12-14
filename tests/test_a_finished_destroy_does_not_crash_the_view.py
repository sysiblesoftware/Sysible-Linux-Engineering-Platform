"""The Terraform step view renders -- including after a destroy.

REPORTED with a screenshot of the error boundary, which had caught it:

    "I tried to run a destory and runs says it suceeded but this showed up"
    -> "This view stopped / loose is not defined"

Runs was right: the destroy DID succeed. Only the page threw.

`loose` was the list of resources belonging to no machine -- base images,
networks, pools -- rendered under "Shared infrastructure". The graphic rework
(ef64476) replaced the view's own resource grouping with machinesOf() from
fleet.js, which took the machine half and dropped the other half, while leaving
the JSX that renders it. So TerraformViz threw a ReferenceError on EVERY
Terraform step that had any resources at all -- not just destroys; the reporter
simply happened to open one.

fleet.js now owns both halves, machinesOf and sharedOf, over one shared
MACHINE_ADDR rule, because they partition the same set and must agree on the cut.

The error boundary did its job -- a one-line report instead of a blank console --
but nothing STOPPED a view that cannot render from shipping, and the suite was
fully green with this in it. So these render the real components, through esbuild
and react-dom/server, and fail on a throw. Verified to reproduce the reporter's
exact "loose is not defined" against the pre-fix tree.

react/react-dom must be left EXTERNAL to the bundle: bundling them gives two
copies of React's internals, the dispatcher comes back null, and every render
dies on "Cannot read properties of null (reading 'useState')" whether the view is
sound or not -- a harness that fails identically on good and bad code proves
nothing, and this one did until it was pointed at node_modules.

Run: pytest tests/test_a_finished_destroy_does_not_crash_the_view.py
"""
import json
import os
import subprocess

import pytest

from jsxrender import AVAILABLE, SKIP_REASON, SRC, render_jsx, src

pytestmark = pytest.mark.skipif(not AVAILABLE, reason=SKIP_REASON)

# A real finished destroy: one machine, plus a base image and a network that
# belong to no machine. "Destroy complete!" is what makes the model `applied`,
# which is what the run row means by succeeded.
DESTROY_SHARED = """  # libvirt_domain.vm_arch[0] will be destroyed
  - resource "libvirt_domain" "vm_arch" {
      - name = "arch-1"
    }
  # libvirt_volume.base_image will be destroyed
  - resource "libvirt_volume" "base_image" {
      - name = "ubuntu-base.qcow2"
    }
  # libvirt_network.lab will be destroyed
  - resource "libvirt_network" "lab" {
      - name = "lab-net"
    }
Plan: 0 to add, 0 to change, 3 to destroy.
libvirt_domain.vm_arch[0]: Destroying...
libvirt_domain.vm_arch[0]: Destruction complete after 2s
libvirt_volume.base_image: Destroying...
libvirt_volume.base_image: Destruction complete after 1s
libvirt_network.lab: Destroying...
libvirt_network.lab: Destruction complete after 1s
Destroy complete! Resources: 3 destroyed.
"""

# The same, with nothing outside the machine -- the "Shared infrastructure" panel
# must stay away rather than render an empty heading.
DESTROY_PLAIN = """  # libvirt_domain.vm_arch[0] will be destroyed
  - resource "libvirt_domain" "vm_arch" {
      - name = "arch-1"
    }
Plan: 0 to add, 0 to change, 1 to destroy.
libvirt_domain.vm_arch[0]: Destroying...
libvirt_domain.vm_arch[0]: Destruction complete after 2s
Destroy complete! Resources: 1 destroyed.
"""

APPLY = """  # libvirt_domain.vm_arch[0] will be created
  + resource "libvirt_domain" "vm_arch" {
      + name = "arch-1"
    }
  # libvirt_volume.base_image will be created
  + resource "libvirt_volume" "base_image" {
      + name = "ubuntu-base.qcow2"
    }
Plan: 2 to add, 0 to change, 0 to destroy.
libvirt_volume.base_image: Creating...
libvirt_volume.base_image: Creation complete after 4s
libvirt_domain.vm_arch[0]: Creating...
libvirt_domain.vm_arch[0]: Creation complete after 3s
Apply complete! Resources: 2 added, 0 changed, 0 destroyed.
"""

ANSIBLE = """
PLAY [all] *********************************************************************
TASK [Gathering Facts] *********************************************************
ok: [arch-1]
TASK [Install packages] ********************************************************
changed: [arch-1]
PLAY RECAP *********************************************************************
arch-1                     : ok=2    changed=1    unreachable=0    failed=0
"""


def _render(engine, text, tmp_path):
    """Render the real view to static markup. Returns (html, error-or-None)."""
    return render_jsx(
        "import { renderToStaticMarkup } from 'react-dom/server'\n"
        "import RunViz from %s\n"
        "import { parseRun } from %s\n"
        "const engine = process.argv[2], text = process.argv[3]\n"
        "const model = parseRun(engine, text)\n"
        "process.stdout.write(renderToStaticMarkup("
        "  <RunViz engine={engine} model={model} status=\"success\" text={text} />))\n"
        % (src("views", "RunViz.jsx"), src("runParse.js")),
        tmp_path, argv=(engine, text))


def test_a_finished_destroy_renders(tmp_path):
    # The reported crash, exactly: this threw "loose is not defined".
    html, err = _render("terraform", DESTROY_SHARED, tmp_path)
    assert err is None, f"the destroy view threw:\n{err}"
    assert "arch-1" in html


def test_a_finished_destroy_says_destroyed(tmp_path):
    html, err = _render("terraform", DESTROY_SHARED, tmp_path)
    assert err is None, err
    assert "Destroyed" in html, "a finished destroy should not still read Destroying"


def test_shared_infrastructure_is_listed(tmp_path):
    # The panel whose data went missing. A base image and a network belong to no
    # machine, and a teardown that removed them has to say so.
    html, err = _render("terraform", DESTROY_SHARED, tmp_path)
    assert err is None, err
    assert "Shared infrastructure" in html
    assert "libvirt_network.lab" in html
    assert "libvirt_volume.base_image" in html


def test_no_empty_shared_panel_when_everything_is_a_machine(tmp_path):
    html, err = _render("terraform", DESTROY_PLAIN, tmp_path)
    assert err is None, err
    assert "Shared infrastructure" not in html, \
        "the heading rendered with nothing under it"


def test_an_apply_renders_too(tmp_path):
    # The bug was never destroy-specific: any Terraform step with resources threw.
    html, err = _render("terraform", APPLY, tmp_path)
    assert err is None, f"the apply view threw:\n{err}"
    assert "Applied" in html and "Shared infrastructure" in html


@pytest.mark.parametrize("engine,text", [
    ("terraform", DESTROY_SHARED), ("terraform", APPLY),
    ("ansible", ANSIBLE), ("inventory", "arch-1 ansible_host=10.0.0.5\n"),
    ("enroll", "arch-1: enrolled\n"),
])
def test_every_engine_view_renders_without_throwing(engine, text, tmp_path):
    _, err = _render(engine, text, tmp_path)
    assert err is None, f"{engine} view threw:\n{err}"


def test_the_view_imports_nothing_fleet_does_not_export():
    """The refactor that caused this, caught at its own level.

    machinesOf moved into fleet.js and `loose` was left behind as a free
    variable. This asserts the inverse is impossible: every name RunViz.jsx
    imports from fleet.js is really exported by it.
    """
    src = open(os.path.join(SRC, "views", "RunViz.jsx"), encoding="utf-8").read()
    # NOT a regex. `import\s*\{(.*?)\}\s*from '../fleet.js'` with re.S starts at
    # the FIRST `import {` in the file and runs non-greedily across every import
    # between it and fleet's -- it returned three statements glued together. Same
    # shape of mistake as [^)]* at a nested paren, and the fifth today. So: find
    # fleet's import, then take the braces immediately before it.
    at = src.index("from '../fleet.js'")
    head = src[:at]
    lo, hi = head.rindex("{"), head.rindex("}")
    assert lo < hi, "fleet.js is not imported with a braced name list"
    names = []
    for part in head[lo + 1:hi].split(","):
        part = part.strip()
        if not part:
            continue
        names.append(part.split(" as ")[0].strip())
    assert names

    code = ("import * as F from %s;\n"
            "process.stdout.write(JSON.stringify(Object.keys(F)));\n"
            % json.dumps(os.path.join(SRC, "fleet.js")))
    r = subprocess.run(["node", "--input-type=module", "-e", code],
                       capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stderr
    exported = set(json.loads(r.stdout))
    missing = [n for n in names if n not in exported]
    assert not missing, f"RunViz imports {missing} but fleet.js exports no such name"


def _render_named(expr, tmp_path, imports="RunGrid, PipelineFlow"):
    """Render one of RunViz.jsx's other exports. Same harness, different root."""
    return render_jsx(
        "import { renderToStaticMarkup } from 'react-dom/server'\n"
        "import { %s } from %s\n"
        "import { parseRun } from %s\n"
        "const TF = process.argv[2], ANS = process.argv[3]\n"
        "process.stdout.write(renderToStaticMarkup(%s))\n"
        % (imports, src("views", "RunViz.jsx"), src("runParse.js"), expr),
        tmp_path, argv=(DESTROY_SHARED, ANSIBLE), name="named")


def test_the_run_grid_renders(tmp_path):
    # The shared graphic. Reached from Runs.jsx, so the dispatcher tests above
    # never exercise it -- and it came out of the same rework as the crash.
    html, err = _render_named(
        "<RunGrid stages={[{engine:'terraform', model: parseRun('terraform', TF),"
        " status:'success'}, {engine:'ansible', model: parseRun('ansible', ANS),"
        " status:'success'}]} status=\"success\" />", tmp_path)
    assert err is None, f"RunGrid threw:\n{err}"
    assert "arch-1" in html


def test_the_pipeline_flow_renders(tmp_path):
    html, err = _render_named(
        "<PipelineFlow seq={[{id:1, kind:'terraform', target:'lab',"
        " status:'success'}, {id:2, kind:'ansible', target:'lab',"
        " status:'running'}]} runId={1} />", tmp_path)
    assert err is None, f"PipelineFlow threw:\n{err}"
