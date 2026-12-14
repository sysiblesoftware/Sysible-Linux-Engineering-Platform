"""Setting a password is a building block, and it reads SLEP's own Secrets.

REPORTED, twice, in two sentences:

    "Slep ansible building blocks should have set a password as a block"
    "The password building block should use the password vault from slep"

A password block did exist -- 'Set / lock password', in Users & Groups, reachable
from "Insert building block...". Two things were wrong with it, and neither was
visible from the palette:

  1. It carried a plaintext password. `"{{ 'changeme' | password_hash('sha512') }}"`
     put the secret in the playbook, which lives in git. SLEP has a Variable Vault
     for exactly this, injected into every run as `vault.<name>` by
     backend/runners/ansible_runner.py -- the block ignored it.

  2. It was not idempotent, and silently so. `password_hash('sha512')` with NO
     salt generates a random salt on each call, so the hash differs on every run;
     with `update_password` defaulting to `always`, the task rewrites /etc/shadow
     and reports "changed" on every single play, forever. Ansible's own docs call
     for a salt that is consistent between runs, and for `rounds` to be pinned to
     neither crypt's default (5000) nor passlib's (656000), or the hash moves
     again the moment passlib appears on the control node.

So it is now four blocks -- set a password, set one only at create, lock/unlock,
set root's -- each reading a Variable Vault entry, each with a seeded salt and
pinned rounds, each with `no_log`.

These assertions go through node and PyYAML rather than regexes over the source
wherever they can, and the one place that has to read a call's arguments counts
parentheses instead of matching them. Four separate tests earlier today reported
correct code as broken, or let a mutation live, because a character class stopped
at a nested delimiter: `[^)]*` at `_index()`, `[^}]*` at `${runId}`, `[^/]*` at
`dotGap / 2`. A regex is the wrong tool for nested anything.

Run: pytest tests/test_a_password_block_uses_slep_secrets.py
"""
import json
import os
import re
import shutil
import subprocess

import pytest
import yaml

HERE = os.path.dirname(os.path.abspath(__file__))
SRC = os.path.join(os.path.dirname(HERE), "webgui", "frontend", "src")
SNIPPETS = os.path.join(SRC, "ansibleSnippets.js")
VAULT_VIEW = os.path.join(SRC, "views", "Secrets.jsx")
IDE = os.path.join(SRC, "views", "Ide.jsx")

pytestmark = pytest.mark.skipif(shutil.which("node") is None,
                                reason="node is not installed")


def _groups():
    """The real exported palette, imported by node -- not scraped from source."""
    code = (
        f"import * as S from {json.dumps(SNIPPETS)};\n"
        "process.stdout.write(JSON.stringify("
        "{play: S.PLAY_GROUPS, task: S.SNIPPET_GROUPS}));\n"
    )
    r = subprocess.run(["node", "--input-type=module", "-e", code],
                       capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stderr
    return json.loads(r.stdout)


def _all_items():
    g = _groups()
    out = []
    for coll in (g["play"], g["task"]):
        for grp in coll:
            for it in grp["items"]:
                out.append((grp["group"], it))
    return out


# The KEY `password:`, at the start of its own line -- not the substring, which
# `update_password:` also contains. A loose `"password:" in yaml` made the
# existence test vacuous: strip every real password out of the palette and the
# remaining `update_password:` lines still answered "yes, there is one".
_PASSWORD_KEY = re.compile(r"^\s*password:\s", re.M)


def _password_items():
    """Every block whose YAML sets a user password."""
    return [(grp, it) for grp, it in _all_items() if _PASSWORD_KEY.search(it["yaml"])]


def _calls(text, func):
    """Argument text of each `func(...)` call, by COUNTING parentheses.

    The whole reason this exists instead of a regex: the argument list contains
    its own parens -- password_hash('sha512', 65534 | random(seed=x) | string) --
    and any `[^)]*` stops at random('s closing one and matches the wrong thing.
    """
    out = []
    for m in re.finditer(re.escape(func) + r"\(", text):
        i = m.end()
        depth = 1
        while i < len(text) and depth:
            if text[i] == "(":
                depth += 1
            elif text[i] == ")":
                depth -= 1
            i += 1
        assert depth == 0, f"unbalanced {func}( in {text!r}"
        out.append(text[m.end():i - 1])
    return out


def test_the_balanced_scanner_is_not_fooled_by_a_nested_call():
    # Guards the guard: if this ever regresses to a character class, the salt and
    # rounds tests below silently stop seeing the arguments they check.
    s = "{{ p | password_hash('sha512', 65534 | random(seed=h) | string, rounds=5001) }}"
    assert _calls(s, "password_hash") == [
        "'sha512', 65534 | random(seed=h) | string, rounds=5001"]


def test_a_block_for_setting_a_password_exists():
    assert _password_items(), "nothing in the palette sets a password"


def test_setting_a_password_is_findable_by_the_word_password():
    # The palette is ~16 categories deep; a block nobody can search for is a block
    # nobody has.
    hits = [it["name"] for _, it in _all_items()
            if "password" in (it["name"] + " " + it["search"]).lower()]
    assert any("password" in n.lower() for n in hits), hits


def test_no_block_carries_a_plaintext_password():
    # The original: "{{ 'changeme' | password_hash('sha512') }}" -- a literal,
    # quoted secret piped straight into the hash.
    for grp, it in _password_items():
        for m in re.finditer(r"\{\{\s*('[^']*'|\"[^\"]*\")\s*\|\s*password_hash",
                             it["yaml"]):
            raise AssertionError(
                f"{it['name']} ({grp}) hard-codes the password {m.group(1)}")


def test_a_password_comes_from_slep_secrets():
    # Not `vault_deploy_password` (an ad-hoc var the operator has to invent and
    # wire up themselves) but `secrets.deploy_password`, which is what
    # ansible_runner.py actually injects. `vault.` is accepted as well, because
    # that is what the store was called before and older playbooks still say it.
    for grp, it in _password_items():
        hashed = _calls(it["yaml"], "password_hash")
        if not hashed:
            continue
        assert re.search(r"\{\{\s*(?:secrets|vault)\.[A-Za-z_][A-Za-z0-9_]*\s*\|",
                         it["yaml"]), \
            f"{it['name']} ({grp}) does not read a Secrets entry"


def test_every_password_hash_is_given_a_salt():
    # The whole bug. password_hash('sha512') alone -> a random salt per run.
    for grp, it in _password_items():
        for args in _calls(it["yaml"], "password_hash"):
            # Split on top-level commas only; `random(seed=x)` has none, but a
            # future snippet might.
            depth, parts, cur = 0, [], ""
            for ch in args:
                if ch == "(":
                    depth += 1
                elif ch == ")":
                    depth -= 1
                if ch == "," and depth == 0:
                    parts.append(cur); cur = ""
                else:
                    cur += ch
            parts.append(cur)
            assert len(parts) >= 2, \
                f"{it['name']} ({grp}): password_hash({args}) has no salt, so the " \
                "hash changes every run and the task reports changed forever"


def test_the_salt_is_stable_across_runs():
    # A salt is not enough -- it has to be the SAME salt next run. The documented
    # pattern seeds it from the host.
    for grp, it in _password_items():
        for args in _calls(it["yaml"], "password_hash"):
            assert "seed=" in args, \
                f"{it['name']} ({grp}): salt is not seeded, so it is not stable"


def test_every_password_hash_pins_its_rounds():
    for grp, it in _password_items():
        for args in _calls(it["yaml"], "password_hash"):
            m = re.search(r"rounds\s*=\s*(\d+)", args)
            assert m, f"{it['name']} ({grp}): rounds is not pinned"
            n = int(m.group(1))
            assert n not in (5000, 656000, 535000), \
                f"{it['name']} ({grp}): rounds={n} is a default, so the hash moves " \
                "depending on whether passlib is installed"


def test_the_vault_names_are_names_the_vault_will_accept():
    # Secrets.jsx holds the one rule, and the backend enforces the same one. A block
    # that references a name the vault cannot store is a dead end.
    src = open(VAULT_VIEW, encoding="utf-8").read()
    line = re.search(r"^const VAR_RE = /(.+)/$", src, re.M)
    assert line, "VAR_RE is gone from Secrets.jsx -- this test is now checking nothing"
    rule = re.compile(line.group(1))
    names = set()
    for _, it in _password_items():
        names.update(re.findall(r"\{\{\s*(?:secrets|vault)\.([A-Za-z0-9_]+)", it["yaml"]))
    assert names, "no secret references to check"
    for n in names:
        assert rule.match(n), f"secrets.{n} is not a name the Secrets store accepts"


def test_a_block_that_reads_a_secret_does_not_log_it():
    for grp, it in _password_items():
        if not _calls(it["yaml"], "password_hash"):
            continue
        assert re.search(r"^\s*no_log:\s*true", it["yaml"], re.M), \
            f"{it['name']} ({grp}) reads a secret without no_log"


def test_each_password_block_is_one_valid_task():
    for grp, it in _password_items():
        play = "- name: p\n  hosts: all\n  tasks:\n" + it["yaml"]
        doc = yaml.safe_load(play)
        tasks = doc[0]["tasks"]
        assert len(tasks) == 1, f"{it['name']} ({grp}) is {len(tasks)} tasks, not one"
        assert any(k.startswith("ansible.") for k in tasks[0]), \
            f"{it['name']} ({grp}) names no fully-qualified module"


def test_the_lock_block_says_that_omitting_it_does_not_unlock():
    # Straight from the module docs, and the one thing about password_lock that
    # surprises people: leaving it out does not unlock, it leaves the lock alone.
    locks = [it for _, it in _all_items() if "password_lock:" in it["yaml"]]
    assert locks, "nothing locks a password"
    assert any("does NOT unlock" in it["yaml"] or "not unlock" in it["yaml"]
               for it in locks), "the lock block does not warn about omitting it"


def test_the_palette_is_reachable_as_a_building_block():
    # The user's words were "building blocks" -- that is the right-click label, and
    # it has to keep opening the palette these blocks live in.
    src = open(IDE, encoding="utf-8").read()
    assert "Insert building block" in src, \
        "the 'Insert building block' entry is gone -- the blocks are unreachable"
