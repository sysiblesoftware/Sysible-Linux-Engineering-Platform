"""The host and group variable editors, rendered in a real browser.

These were added for "ansible interpreters can't be put into single ansible
playbook runs on slep". hosts.variables and the renderer that writes them onto
the inventory line both predate them; what was missing was any way to put a
value there, so SLEP's own advice for an old interpreter named a step the product
did not offer.

Rendered rather than read, because the failure mode of a new component is not a
wrong string -- it is a React error, which unmounts the WHOLE console and leaves
a blank page. That has happened twice in this tree (error #310 from a hook below
an early return, and "loose is not defined" in the Terraform step view), and
neither was visible to a source-reading test or to the compiler.

Run: pytest tests/test_a_host_can_be_given_a_variable_from_the_screen.py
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

BANNER = ("Object.defineProperty(globalThis,'localStorage',{configurable:true,"
          "value:{getItem:(k)=>k==='slep_role'?'operator':'',"
          "setItem(){},removeItem(){}}});")

ENTRY = """
import React from 'react'
import { createRoot } from 'react-dom/client'
import { VarsCell, GroupVars } from %s

window.fetch = async () => new Response(JSON.stringify({
  group_vars: { suse: { ansible_python_interpreter: '/usr/local/bin/python3-sysible' } },
  hosts: [], inventories: [],
}), { status: 200, headers: { 'content-type': 'application/json' } })

window.mount = (what, props) => {
  const el = document.getElementById('root')
  el.innerHTML = ''
  const root = createRoot(el)
  if (what === 'cell') root.render(<VarsCell host={props} onSaved={() => {}} />)
  else root.render(<GroupVars inv={props.inv} hosts={props.hosts} onClose={() => {}} />)
}
""" % json.dumps("./views/Inventories.jsx")

DRIVER = r"""
const { chromium } = require('playwright');
const fs = require('fs');
(async () => {
  const js = fs.readFileSync(process.argv[2], 'utf8');
  let b;
  try { b = await chromium.launch(); }
  catch (e) { console.log('NOBROWSER ' + (e && e.message)); return; }
  const p = await b.newPage({ viewport: { width: 1280, height: 900 } });
  const errors = [];
  p.on('pageerror', (e) => errors.push(e.message));
  p.on('console', (m) => { if (m.type() === 'error') errors.push('console: ' + m.text()); });
  await p.setContent('<!doctype html><meta charset="utf-8"><div id="root"></div>');
  await p.addScriptTag({ content: js });
  const out = { errors };
  const text = () => p.evaluate(() => document.getElementById('root').innerText);

  // A host with nothing set must INVITE the edit, not look broken.
  await p.evaluate(() => window.mount('cell', { id: 1, name: 'leap-1', variables: {} }));
  await p.waitForTimeout(200);
  out.empty = await text();

  // One with an interpreter shows WHICH, not a count.
  await p.evaluate(() => window.mount('cell',
    { id: 2, name: 'leap-2', variables: { ansible_python_interpreter: '/usr/local/bin/python3-sysible' } }));
  await p.waitForTimeout(200);
  out.set = await text();

  // Clicking it opens the editor, prefilled.
  const btn = await p.$('#root button');
  if (btn) await btn.click();
  await p.waitForTimeout(250);
  out.editor = await p.evaluate(() => ({
    text: document.getElementById('root').innerText,
    textarea: (document.querySelector('#root textarea') || {}).value,
  }));

  // Groups come from the hosts, and a group that already has variables shows them.
  await p.evaluate(() => window.mount('groups',
    { inv: { id: 1, name: 'lab' }, hosts: [{ id: 1, name: 'leap-1', groups: 'suse,web' }] }));
  await p.waitForTimeout(350);
  out.groups = await text();

  await b.close();
  console.log('RESULT ' + JSON.stringify(out));
})();
"""


@pytest.fixture(scope="module")
def seen(tmp_path_factory):
    tmp = tmp_path_factory.mktemp("invvars")
    bundle = tmp / "bundle.js"
    entry = os.path.join(SRC, "__inv_vars_probe.jsx")
    try:
        with open(entry, "w", encoding="utf-8") as fh:
            fh.write(ENTRY)
        b = subprocess.run(
            [ESBUILD, entry, "--bundle", "--format=iife", "--jsx=automatic",
             "--define:process.env.NODE_ENV=\"production\"",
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
    if "NOBROWSER" in r.stdout:
        pytest.skip("chromium is not available: " + r.stdout.strip())
    assert "RESULT " in r.stdout, f"driver produced no result:\n{r.stdout}\n{r.stderr}"
    return json.loads(r.stdout.split("RESULT ", 1)[1].splitlines()[0])


def test_neither_editor_raises(seen):
    """FIRST, because a React error is not one broken cell -- it takes the
    console down."""
    assert seen["errors"] == [], "the variable editors raised:\n  " + "\n  ".join(seen["errors"])


def test_a_host_with_no_variables_invites_the_edit(seen):
    assert "set" in seen["empty"].lower(), (
        f"a host with no variables shows {seen['empty']!r}, which does not offer "
        "anything to click")


def test_a_host_with_an_interpreter_says_which_one(seen):
    """A count would not answer the question people actually have, which is
    whether the path is the right one."""
    assert "python3-sysible" in seen["set"], seen["set"]


def test_clicking_opens_an_editor_prefilled_with_what_is_there(seen):
    ta = seen["editor"]["textarea"] or ""
    assert "ansible_python_interpreter=/usr/local/bin/python3-sysible" in ta, (
        f"the editor did not prefill; textarea was {ta!r}")


def test_the_group_editor_lists_the_groups_the_hosts_are_in(seen):
    """Groups are not a list of their own -- they are whatever the hosts say, so
    the editor has to derive them or it shows nothing to edit."""
    for g in ("suse", "web"):
        assert g in seen["groups"], f"[{g}] is missing from:\n{seen['groups']}"


def test_a_group_that_already_has_variables_shows_them(seen):
    assert "python3-sysible" in seen["groups"], (
        "the group's saved variables are not shown, so you cannot tell an unset "
        f"group from a set one:\n{seen['groups']}")
