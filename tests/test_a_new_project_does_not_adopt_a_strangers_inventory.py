"""A new project's pipeline step silently targeted another project's inventory.

REPORTED on run #116. A fresh project, "Suse", with ONE VM. The apply was clean
-- 4 resources, base image in 1m15s, domain in 26s -- and then:

    -- SLEP: added 1 VM(s) to inventory "Sysible Labs" (#1)
       ✓ app-1 (admin@192.168.100.88)
       ✗ arch-lab-1 ... ✗ ubuntu-lab-2   (eight of them)
    -- SLEP: 1/9 new VM(s) reachable

    "I created a new project for just 1 suse vm. Why are there other vms here?"

The eight were machines from a different project's lab, most of them long gone.
The Ansible step then ran against all nine and reported 8/9 failed.

THE CHAIN, all three links in the UI:

1. `GET /inventories` is unscoped -- deliberately, because you may want to
   target another project's hosts -- and the editor defaulted a step to
   `d.inventories[0]`: the first inventory on the whole installation, by name.
   Nobody chose "Sysible Labs"; it simply sorted first.

2. The pipeline's auto-Inventory step treats a downstream step naming an
   inventory as the operator's intent and writes the new VMs THERE
   (_build_infra_inventory's `target_inventory_id`). That rule is right; it was
   being fed a guess.

3. So the new VM landed in the old lab's inventory and inherited its corpses.

The fix is not a cleverer guess. '' is a real answer: with no inventory named,
the Inventory step creates the project's own and points the later steps at it.
A guess cannot be overridden by that logic, because it looks like a decision.

Run: pytest tests/test_a_new_project_does_not_adopt_a_strangers_inventory.py
"""
import json

import pytest

from jsxrender import AVAILABLE, SKIP_REASON, render_jsx, src

pytestmark = pytest.mark.skipif(not AVAILABLE, reason=SKIP_REASON)

_TMP = [None]


@pytest.fixture(autouse=True)
def _tmp(tmp_path):
    _TMP[0] = tmp_path


def _default_for(inventories, project_id):
    """Run the real rule the editor uses, on the real /inventories row shape."""
    out, err = render_jsx(
        "import { defaultInventoryId } from %s\n"
        "const [list, pid] = JSON.parse(process.argv[2])\n"
        "process.stdout.write(JSON.stringify(defaultInventoryId(list, pid)))\n"
        % src("inventory.js"), _TMP[0],
        argv=(json.dumps([inventories, project_id]),))
    assert err is None, f"defaultInventoryId threw:\n{err}"
    return json.loads(out)


# What GET /inventories returned on run #116: the old lab's inventory sorts
# first by name, and the new project owns nothing yet. (SELECT * -- so a row
# really does carry project_id.)
RUN_116 = [{"id": 1, "project_id": 1, "name": "Sysible Labs", "source": "infra"}]
SUSE_PROJECT = 7


def test_a_project_with_no_inventory_of_its_own_selects_nothing():
    """THE BUG. One inventory exists, it belongs to someone else, take none."""
    assert _default_for(RUN_116, SUSE_PROJECT) == "", (
        "a brand-new project still adopts the first inventory on the "
        "installation -- its VMs get written in beside another lab's machines")


def test_a_project_picks_its_own_inventory_when_it_has_one():
    """Not merely "never guess" -- the useful default must survive."""
    invs = RUN_116 + [{"id": 9, "project_id": SUSE_PROJECT, "name": "Suse (VMs)",
                       "source": "infra"}]
    assert _default_for(invs, SUSE_PROJECT) == "9"


def test_its_own_inventory_wins_however_the_list_is_ordered():
    """The list arrives ORDER BY name, so the project's own can be anywhere.

    Returning list[0] when it happens to be the right one would pass a test
    that only ever put the project's inventory first.
    """
    own = {"id": 9, "project_id": SUSE_PROJECT, "name": "zzz-last", "source": "infra"}
    for pos in (0, 1):
        invs = list(RUN_116)
        invs.insert(pos, own)
        assert _default_for(invs, SUSE_PROJECT) == "9", f"own at index {pos}"


def test_an_empty_or_missing_list_is_not_a_crash():
    for empty in ([], None):
        assert _default_for(empty, SUSE_PROJECT) == ""


def test_an_unowned_inventory_is_never_adopted_either():
    """project_id is nullable in the schema; a loose inventory is not ours."""
    assert _default_for([{"id": 3, "project_id": None, "name": "loose"}],
                        SUSE_PROJECT) == ""


def test_the_editor_actually_uses_the_rule():
    """The rule being right is worth nothing if a call site still guesses.

    Both defaults in the pipeline editor and the one in the run dialog have to
    go through it -- `inventories[0]` must not survive anywhere in the file.
    """
    from pathlib import Path
    ide = (Path(__file__).resolve().parents[1] / "webgui" / "frontend" / "src"
           / "views" / "Ide.jsx").read_text(encoding="utf-8")
    assert "defaultInventoryId" in ide
    # CODE ONLY. The first draft of this matched the comments above the fix,
    # which quote the old `d.inventories[0]` to say what went wrong -- a test
    # that fails because the change was explained is not testing the change.
    code = "\n".join(l for l in ide.splitlines()
                     if not l.lstrip().startswith("//"))
    for guess in ("inventories[0]", "invs[0]"):
        assert guess not in code, (
            f"a call site still defaults to {guess} -- the first inventory on "
            f"the installation, which is how a stranger's got picked")
