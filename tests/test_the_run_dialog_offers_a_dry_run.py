"""The Run dialog's options, rendered in a real browser and clicked.

These controls were added after "make sure that all fields make sense for
ansible and whatever is missing is taken care of": POST /runs had accepted tags,
skip_tags, check, diff, force_handlers, verbosity and the idempotence second pass
for as long as build_options had validated them, and the ad-hoc dialog sent only
limit and start_at_task. --forks was missing from every layer.

Checked by rendering rather than by reading the source, for two reasons.

A source test proves the JSX contains a checkbox. It cannot prove the component
MOUNTS -- and a React error takes the whole console down rather than one dialog,
which has already happened twice in this tree (error #310 from a hook below an
early return, and "loose is not defined" in the Terraform step view). The new
code here is a details/summary with eight controls and an interlock, which is
exactly the shape that renders wrong while reading fine.

And the interlock is behaviour, not text. The server refuses an idempotence check
together with a dry run (a check run changes nothing, so a second pass proves
nothing) or with a start-at task (the second pass would skip the very tasks whose
idempotence is in question). The dialog disables the box instead of letting the
run fail after it starts, and whether that actually happens when you tick the
other box is a question only a browser answers.

Run: pytest tests/test_the_run_dialog_offers_a_dry_run.py
"""
import json
import os
import shutil
import subprocess

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
APP = os.path.dirname(HERE)
FE = os.path.join(APP, "webgui", "frontend")
SRC = os.path.join(FE, "src")
ESBUILD = os.path.join(FE, "node_modules", ".bin", "esbuild")
REACT = os.path.join(FE, "node_modules", "react")

AVAILABLE = (shutil.which("node") is not None and os.path.exists(ESBUILD)
             and os.path.exists(REACT))
pytestmark = pytest.mark.skipif(AVAILABLE is False,
                                reason="needs node plus the frontend's esbuild/react")

# See the sibling hypervisor-card test: window.localStorage is a getter-only
# accessor that THROWS on the opaque origin setContent gives us, so it is
# replaced with defineProperty before any module runs. 'operator' is what
# canWrite() wants.
BANNER = ("Object.defineProperty(globalThis,'localStorage',{configurable:true,"
          "value:{getItem:(k)=>k==='slep_role'?'operator':'',"
          "setItem(){},removeItem(){}}});")

ENTRY = """
import React from 'react'
import { createRoot } from 'react-dom/client'
import { RunModal } from %s

// One catch-all body: the dialog asks for inventories, credentials, infra and
// the project's files, and every one of those reads a different key off the same
// shape, so a single answer serves all of them.
window.fetch = async () => new Response(JSON.stringify({
  inventories: [{ id: 1, name: 'lab' }],
  credentials: [{ id: 2, name: 'SLEP managed key' }],
  infra: [],
  files: ['site.yml'],
  tasks: [],
  content: '',
}), { status: 200, headers: { 'content-type': 'application/json' } })

// What the dialog POSTs, captured so the test can see the payload rather than
// infer it from the fields.
window.__posted = null
const realFetch = window.fetch
window.fetch = async (url, opt) => {
  if (opt && opt.method === 'POST' && String(url).includes('runs')) {
    try { window.__posted = JSON.parse(opt.body) } catch (e) { window.__posted = String(opt.body) }
  }
  return realFetch(url, opt)
}

window.mount = (ini) => {
  const el = document.getElementById('root')
  createRoot(el).render(
    <RunModal project={{ id: 1, name: 'p' }} currentFile="site.yml"
      initial={ini || {}} onClose={() => {}} onLaunched={() => {}} />)
}
""" % json.dumps("./views/Ide.jsx")

DRIVER = r"""
const { chromium } = require('playwright');
const fs = require('fs');
(async () => {
  const js = fs.readFileSync(process.argv[2], 'utf8');
  let b;
  try { b = await chromium.launch(); }
  catch (e) { console.log('NOBROWSER ' + (e && e.message)); return; }
  const p = await b.newPage({ viewport: { width: 1280, height: 1000 } });
  const errors = [];
  p.on('pageerror', (e) => errors.push(e.message));
  p.on('console', (m) => { if (m.type() === 'error') errors.push('console: ' + m.text()); });
  await p.setContent('<!doctype html><meta charset="utf-8"><div id="root"></div>');
  await p.addScriptTag({ content: js });
  const out = { errors };

  await p.evaluate(() => window.mount({}));
  await p.waitForSelector('#root', { timeout: 15000 });
  await p.waitForTimeout(300);

  const summary = await p.$('#root summary');
  // VISIBILITY, not presence: a closed <details> keeps its children in the DOM
  // and the browser hides them, so counting nodes says nothing about whether the
  // operator can see them.
  //
  // checkVisibility(), not offsetParent. Measured on a bare closed <details> in
  // this same Chromium: a child checkbox reports offsetParent SET and a real
  // 13x13 box, because the slot is hidden with content-visibility, which keeps
  // layout boxes. Only checkVisibility() answers false. Using offsetParent made
  // this test report four visible checkboxes on a disclosure that was shut.
  out.closed = await p.evaluate(() => ({
    text: document.getElementById('root').innerText,
    checkboxes: document.querySelectorAll('#root input[type=checkbox]').length,
    visibleCheckboxes: [...document.querySelectorAll('#root input[type=checkbox]')]
      .filter((c) => c.checkVisibility()).length,
  }));
  if (summary) await summary.click();
  await p.waitForTimeout(150);

  const labelOf = () => [...document.querySelectorAll('#root label')].map((l) => l.innerText);
  out.open = await p.evaluate(() => ({
    text: document.getElementById('root').innerText,
    checkboxes: document.querySelectorAll('#root input[type=checkbox]').length,
    labels: [...document.querySelectorAll('#root label')].map((l) => l.innerText),
    fields: [...document.querySelectorAll('#root input')].map((i) => i.placeholder || i.type),
  }));

  // The interlock: ticking the dry run must disable the idempotence box.
  const boxes = async () => p.evaluate(() => [...document.querySelectorAll('#root input[type=checkbox]')]
    .map((c, i) => ({ i, checked: c.checked, disabled: c.disabled,
                      label: c.closest('label') ? c.closest('label').innerText : '' })));
  out.before = await boxes();
  // BY ITS LABEL, not by position. This read the FIRST checkbox on the
  // assumption it was the dry run, and a checkbox added above it later made
  // this test tick the wrong box and report a broken interlock that was fine.
  const dry = await p.$('#root label:has-text("Dry run") input[type=checkbox]')
    || await p.$('#root input[type=checkbox]');
  if (dry) await dry.check();
  await p.waitForTimeout(150);
  out.afterDryRun = await boxes();

  await b.close();
  console.log('RESULT ' + JSON.stringify(out));
})();
"""


@pytest.fixture(scope="module")
def seen(tmp_path_factory):
    tmp = tmp_path_factory.mktemp("rundlg")
    bundle = tmp / "bundle.js"
    # The entry lives INSIDE the frontend tree: esbuild has no --node-paths, so
    # react and react/jsx-runtime only resolve from here.
    entry = os.path.join(SRC, "__run_dialog_probe.jsx")
    try:
        with open(entry, "w", encoding="utf-8") as fh:
            fh.write(ENTRY)
        b = subprocess.run(
            [ESBUILD, entry, "--bundle", "--format=iife", "--jsx=automatic",
             "--define:process.env.NODE_ENV=\"production\"",
             # Vite supplies import.meta.env; esbuild does not, and api.js reads it.
             "--define:import.meta.env=" + json.dumps({"BASE_URL": "/slep/"}),
             "--banner:js=" + BANNER, "--outfile=" + str(bundle)],
            capture_output=True, text=True, timeout=300)
    finally:
        if os.path.exists(entry):
            os.remove(entry)
    assert b.returncode == 0, f"esbuild failed:\n{b.stderr}"

    drv = tmp / "drive.js"
    drv.write_text(DRIVER)
    r = subprocess.run(["node", str(drv), str(bundle)],
                       capture_output=True, text=True, timeout=300, cwd=FE)
    # Skip ONLY for a missing browser. The first draft of the sibling fixture
    # skipped on any non-zero exit, so every test went quiet exactly when the
    # page was broken -- which is the one time they needed to speak.
    if "NOBROWSER" in r.stdout:
        pytest.skip("chromium is not available: " + r.stdout.strip())
    assert "RESULT " in r.stdout, f"driver produced no result:\n{r.stdout}\n{r.stderr}"
    return json.loads(r.stdout.split("RESULT ", 1)[1].splitlines()[0])


def test_the_dialog_mounts_without_a_react_error(seen):
    """FIRST, because everything else is meaningless if it did not. A React
    error unmounts the whole tree, so this is not one broken dialog."""
    assert seen["errors"] == [], "the Run dialog raised:\n  " + "\n  ".join(seen["errors"])


def test_the_options_are_out_of_the_way_until_asked_for(seen):
    """Nine controls on a dialog that mostly gets used for 'run this playbook'
    would bury the Launch button. They start folded."""
    assert "Run options" in seen["closed"]["text"], seen["closed"]["text"][:300]
    # A closed <details> still HAS its children -- that is how the element works,
    # and the first version of this test asserted the count was zero and failed
    # on correct markup. What matters is that none of them is on screen.
    assert seen["closed"]["checkboxes"] > 0, "the options are not in the DOM at all"
    assert seen["closed"]["visibleCheckboxes"] == 0, (
        "the option checkboxes are on screen before the disclosure is opened")


def test_opening_them_shows_every_control(seen):
    labels = " | ".join(seen["open"]["labels"])
    for want in ("Dry run", "diff", "handlers", "idempotence"):
        assert want.lower() in labels.lower(), f"{want!r} is missing from: {labels}"
    fields = " ".join(str(f) for f in seen["open"]["fields"])
    assert "packages,users" in fields, "the --tags field is missing"
    assert "slow" in fields, "the --skip-tags field is missing"
    assert "Ansible" in fields, "the --forks field is missing"


def test_the_dry_run_is_named_as_one(seen):
    """--check is the control worth finding before touching a fleet, and
    'check mode' is Ansible's word for it, not an operator's."""
    labels = " | ".join(seen["open"]["labels"])
    assert "Dry run" in labels, labels


def test_ticking_the_dry_run_rules_out_the_idempotence_check(seen):
    """THE INTERLOCK, which is why this is a browser test. The server refuses
    the pair -- a check run changes nothing, so a second pass proves nothing --
    and the dialog has to say so before the run starts, not after."""
    idem_before = [c for c in seen["before"] if "idempotence" in c["label"].lower()]
    idem_after = [c for c in seen["afterDryRun"] if "idempotence" in c["label"].lower()]
    assert idem_before and idem_after, (
        f"no idempotence checkbox found; boxes were {seen['before']}")
    assert idem_before[0]["disabled"] is False, (
        "the idempotence box is disabled before anything conflicts with it")
    assert idem_after[0]["disabled"] is True, (
        "ticking the dry run left the idempotence box enabled, so the run would "
        "be refused by the server after it had already started")


def test_the_reason_is_shown_and_not_just_the_greying(seen):
    """A disabled box with no explanation reads as a bug in the dialog."""
    text = " ".join(c["label"] for c in seen["afterDryRun"])
    assert "not with a dry run" in text.lower(), (
        "nothing says why the idempotence check went away: " + text)
