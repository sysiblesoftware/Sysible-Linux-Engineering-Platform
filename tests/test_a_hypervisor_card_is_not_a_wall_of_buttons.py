"""The hypervisor card, rendered in a real browser and clicked.

THREE THINGS WERE REPORTED OFF ONE SCREEN, and all three are about what the
operator SEES, so all three are checked by rendering and clicking rather than by
reading the source. The two bugs that shipped before these were both invisible
to a source-reading test and to the compiler.

1. "And what does not on this host mean?" -- with the Network list open on a host
   that HAS homelab: the empty option read "homelab -- not on this host" directly
   above the selected "homelab". The placeholder built its text out of the
   current value whatever the list said. It meant nothing; it was the "nothing
   chosen" option describing a value that was chosen and present.

2. "Why show *** if you're just using a secret?" -- four dots in a field whose
   own label said it was using secrets.service_account_password, and underneath,
   "Administrative access: sudo refused the password" on a host whose saved
   secret is correct.

   `pw` starts as ''. Nothing in this code put those dots there. But the server
   prefers whatever is in that box over the saved secret, and a type=password
   input is what a browser fills from its saved credentials -- autoComplete=off
   is advisory and widely ignored. So the box could acquire a value nobody
   typed, and that value replaced the right credential with the wrong one. The
   same screen with the reference in the box: "password accepted", all green.

   So the box is not rendered at all while a saved secret is in use. A field that
   does not exist cannot be filled by anyone, including a browser.

3. "All these options should be a drill down with a > or something. This for
   every hypervisor would be hard on the eyes" -- six action cards, their
   descriptions, a password row and a result table, inline under every host.

Run: pytest tests/test_a_hypervisor_card_is_not_a_wall_of_buttons.py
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

# role is read from localStorage ONCE at api.js import, and an opaque origin
# makes localStorage throw, so it is stubbed ahead of every module. 'operator'
# is what canWrite() wants -- without it the "Changes this host" group is
# filtered out and the drill-down assertions would pass for the wrong reason.
# defineProperty, not assignment: window.localStorage is a getter-only accessor
# on Window.prototype, and on an opaque origin (which setContent gives us) merely
# READING it throws "Access is denied for this document". Assigning over it does
# nothing; replacing the property outright works.
BANNER = ("Object.defineProperty(globalThis,'localStorage',{configurable:true,"
          "value:{getItem:(k)=>k==='slep_role'?'operator':'',"
          "setItem(){},removeItem(){}}});")

ENTRY = """
import React from 'react'
import { createRoot } from 'react-dom/client'
import { HypervisorActions, HypervisorForm } from %s

window.fetch = async () => new Response(JSON.stringify({
  networks: [{ name: 'homelab', active: true }],
  pools: [{ name: 'default', active: true }],
  output: '',
}), { status: 200, headers: { 'content-type': 'application/json' } })

window.mount = (which, hv) => {
  const root = createRoot(document.getElementById('root'))
  root.render(which === 'form'
    ? <HypervisorForm hv={hv} onClose={() => {}} onDone={() => {}} />
    : <HypervisorActions hv={hv} />)
}
""" % json.dumps(os.path.join(SRC, "views", "Hypervisors.jsx"))

DRIVER = r"""
const { chromium } = require('playwright');
const fs = require('fs');
const js = fs.readFileSync(process.argv[2], 'utf8');

const text = () => document.getElementById('root').innerText;

(async () => {
  let b;
  try { b = await chromium.launch(); }
  catch (e) { console.log('NOBROWSER ' + (e && e.message)); return; }
  const p = await b.newPage({ viewport: { width: 1280, height: 900 } });
  p.on('pageerror', (e) => { console.error('PAGEERROR ' + e.message); });
  await p.setContent('<!doctype html><meta charset="utf-8"><div id="root"></div>');
  await p.addScriptTag({ content: js });
  const out = {};

  // ---- 3: the drill-down, on a host that has a saved secret ----------------
  // uri matters: the form reads /^qemu\+/ off it to decide remote vs local, and
  // a 'local' record has no Network or Storage pool fields to get wrong.
  const withSecret = { id: 1, name: 'sysible-virt', host: '192.168.8.212',
                       username: 'user', port: 22, network: 'homelab',
                       pool: 'default', sudo_secret: 'secrets.service_account_password',
                       uri: 'qemu+ssh://user@192.168.8.212/system?no_verify=1' };
  await p.evaluate((hv) => window.mount('actions', hv), withSecret);
  // Tolerate a card with no disclosure at all rather than dying on the selector:
  // without this the whole fixture errors and nine tests report one stack trace
  // instead of each saying what it found.
  await p.waitForSelector('#root', { timeout: 15000 });
  const hasToggle = async () => !!(await p.$('#root [aria-expanded]'));
  out.closed = await p.evaluate(() => {
    const t = document.querySelector('#root [aria-expanded]');
    return { text: document.getElementById('root').innerText,
             inputs: document.querySelectorAll('#root input').length,
             expanded: t ? t.getAttribute('aria-expanded') : 'no disclosure at all' };
  });

  if (await hasToggle()) await p.click('#root [aria-expanded]');
  out.open = await p.evaluate(() => ({
    text: document.getElementById('root').innerText,
    inputs: document.querySelectorAll('#root input').length,
  }));

  // ---- 2: the override is asked for, not sitting there --------------------
  const btn = await p.$('text=Use a different one once');
  if (btn) await btn.click();
  out.override = await p.evaluate(() => ({
    inputs: [...document.querySelectorAll('#root input')].map((i) => i.type),
    autocomplete: [...document.querySelectorAll('#root input')].map((i) => i.autocomplete),
  }));

  // a host with NO saved secret must still offer the field straight away
  await p.evaluate(() => { document.getElementById('root').innerHTML = '' });
  await p.evaluate((hv) => window.mount('actions', hv),
                   { ...withSecret, id: 2, sudo_secret: '' });
  await p.waitForSelector('#root', { timeout: 15000 });
  if (await hasToggle()) await p.click('#root [aria-expanded]');
  out.nosecret = await p.evaluate(() => ({
    inputs: document.querySelectorAll('#root input').length,
    text: document.getElementById('root').innerText,
  }));

  // ---- 1: "not on this host" ----------------------------------------------
  await p.evaluate(() => { document.getElementById('root').innerHTML = '' });
  await p.evaluate((hv) => window.mount('form', hv), withSecret);
  await p.waitForSelector('#root');
  await p.click('text=Refresh from the host');
  // NOT waitForSelector('select'): the mode select is already there, so that
  // returns at once and everything below reads the page before the host answers.
  // Wait for the two the refresh adds.
  await p.waitForFunction(() => document.querySelectorAll('#root select').length >= 3,
                          null, { timeout: 15000 });
  out.lists = await p.evaluate(() => [...document.querySelectorAll('#root select')].map((s) => ({
    value: s.value,
    options: [...s.options].map((o) => o.textContent),
  })));
  out.formText = await p.evaluate(text);

  await b.close();
  console.log('RESULT ' + JSON.stringify(out));
})().catch((e) => { console.error('FATAL ' + (e && e.stack || e)); process.exit(1); });
"""

ACTION_LABELS = ["Test this host", "Make this a hypervisor", "Fix permissions",
                 "VMs on this host"]


@pytest.fixture(scope="module")
def seen(tmp_path_factory):
    tmp = tmp_path_factory.mktemp("hvcard")
    bundle = tmp / "bundle.js"
    # The entry goes INSIDE the frontend tree, not in pytest's tmp dir: react and
    # react/jsx-runtime are resolved by walking up from the importing file, and
    # from /tmp there is no node_modules up that chain. (jsxrender dodges this by
    # leaving them external and setting NODE_PATH for node; a browser bundle has
    # to contain them, and one copy in one page is what a browser wants anyway.)
    entry = os.path.join(SRC, "__hv_card_probe.jsx")
    try:
        with open(entry, "w", encoding="utf-8") as fh:
            fh.write(ENTRY)
        b = subprocess.run(
            [ESBUILD, entry, "--bundle", "--format=iife", "--jsx=automatic",
             "--define:process.env.NODE_ENV=\"production\"",
             # Vite supplies import.meta.env; esbuild does not, and api.js reads
             # BASE_URL off it at module scope, so without this every render dies
             # on "Cannot read properties of undefined (reading 'BASE_URL')".
             "--define:import.meta.env=" + json.dumps({"BASE_URL": "/slep/"}),
             "--banner:js=" + BANNER, "--outfile=" + str(bundle),
             "--log-level=error"],
            capture_output=True, text=True, cwd=FE, timeout=300)
    finally:
        if os.path.exists(entry):
            os.remove(entry)
    assert b.returncode == 0, f"esbuild failed:\n{b.stderr}"
    driver = tmp / "drive.js"
    driver.write_text(DRIVER, encoding="utf-8")
    r = subprocess.run(["node", str(driver), str(bundle)],
                       capture_output=True, text=True, timeout=300, cwd="/")
    # ONLY a missing browser is a skip. Everything else -- the page throwing, a
    # selector never appearing, the card failing to render at all -- is a
    # FAILURE. The first draft of this fixture skipped on any non-zero exit, and
    # when the view was deliberately broken to check these tests would catch it,
    # all nine went green-ish grey instead of red. A guard that goes quiet
    # exactly when the thing it guards is broken is not a guard.
    if "NOBROWSER " in r.stdout:
        pytest.skip("no chromium: %s" % r.stdout.split("NOBROWSER ", 1)[1][:200])
    assert "PAGEERROR" not in r.stderr, f"the card threw in the browser:\n{r.stderr}"
    assert r.returncode == 0 and "RESULT " in r.stdout, (
        "the browser run failed:\n" + (r.stderr or r.stdout)[-1500:])
    return json.loads(r.stdout.split("RESULT ", 1)[1].strip().splitlines()[0])


# --------------------------------------------------------------- the drill-down

def test_the_card_is_closed_until_you_open_it(seen):
    assert seen["closed"]["expanded"] == "false"
    for label in ACTION_LABELS:
        assert label not in seen["closed"]["text"], (
            f"{label!r} is on screen with the panel shut -- this renders once per "
            f"hypervisor, which is what 'hard on the eyes' meant")


def test_opening_it_brings_everything_back(seen):
    for label in ACTION_LABELS:
        assert label in seen["open"]["text"], f"{label!r} went missing when it opened"
    # innerText applies text-transform, and these headings are uppercased in CSS.
    shown = seen["open"]["text"].lower()
    assert "these change nothing" in shown and "changes this host" in shown, \
        "the two groups are what tells an operator what is safe to press"


# ------------------------------------------------------- the password that was not

def test_a_shut_card_has_no_fields_at_all(seen):
    assert seen["closed"]["inputs"] == 0


def test_a_saved_secret_means_no_password_box(seen):
    assert seen["open"]["inputs"] == 0, (
        "an empty type=password box is rendered beside a saved secret -- this is "
        "the box that showed **** and beat secrets.service_account_password")
    assert "secrets.service_account_password" in seen["open"]["text"], \
        "the card must still say which secret it is using"


def test_the_override_is_there_when_you_ask_for_it(seen):
    assert len(seen["override"]["inputs"]) == 1, \
        "'Use a different one once' did not produce a field"


def test_the_field_does_not_invite_a_browser_to_fill_it(seen):
    assert seen["override"]["autocomplete"] == ["new-password"], (
        "autocomplete=off is advisory and widely ignored for type=password; "
        "new-password is the value browsers honour")


def test_a_host_with_no_saved_secret_still_gets_a_field(seen):
    assert seen["nosecret"]["inputs"] == 1, \
        "hiding the box must not leave a host with no way to give a password"


# ------------------------------------------------------------ "not on this host"

def test_the_found_network_is_not_called_missing(seen):
    assert seen["lists"], "the form rendered no select after refreshing"
    joined = " | ".join(o for s in seen["lists"] for o in s["options"])
    assert "not on this host" not in joined, (
        "the host listed homelab and default, and the dropdown still offered "
        f"'-- not on this host' for them: {joined}")


def test_what_the_host_listed_is_what_is_selected(seen):
    # The mode select comes first on the form; the last two are network and pool.
    assert [s["value"] for s in seen["lists"]][-2:] == ["homelab", "default"]
