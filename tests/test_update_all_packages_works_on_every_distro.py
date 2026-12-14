"""The "Update all packages" building block has to work on Arch too.

REPORTED: "The update packages building block in slep doesn't work for all distros."

The block was:

    - name: Upgrade all packages
      ansible.builtin.package:
        name: "*"
        state: latest
      become: true

`ansible.builtin.package` is a dispatcher: it picks the module for the host's
ansible_facts['pkg_mgr'] and hands the arguments straight to it. Whether `name: "*"`
means anything is therefore the SUBORDINATE module's decision, and they do not
agree. Read out of the installed module source rather than recalled:

  apt     (ansible/modules/apt.py:1483)        `all_installed = '*' in packages`
                                               -> apt-get upgrade.          WORKS
  dnf     (ansible/modules/dnf.py:909)         `if self.names == ['*'] and
                                               state == 'latest'` -> dnf update. WORKS
  zypper  (community/general/zypper.py:656)    `if name == ['*'] and state in
                                               ['latest','dist-upgrade']`.  WORKS
  pacman  (community/general/pacman.py)        NO handling of '*' ANYWHERE. Its
                                               whole-system upgrade is the separate
                                               `upgrade: true` option, whose own
                                               documentation says "Cannot be used
                                               in combination with name".   BROKEN

So the block worked on four of the five distros the platform ships images for,
and on Arch asked pacman to install a package literally named `*`. Three of the
four that work made it look right, which is exactly why this needs a test and not
a careful reading: the dispatcher hides which module actually ran.

The fix is a pacman branch, not a different one-liner -- there is no spelling of
`package:` that upgrades an Arch host, because the option that does it cannot be
combined with a name.
"""
import json
import os
import shutil
import subprocess

import pytest
import yaml

HERE = os.path.dirname(os.path.abspath(__file__))
SRC = os.path.join(os.path.dirname(HERE), "webgui", "frontend", "src")
SNIPPETS = os.path.join(SRC, "ansibleSnippets.js")

pytestmark = pytest.mark.skipif(shutil.which("node") is None,
                                reason="node is not installed")


def _all_items():
    """The real exported palette, imported by node -- not scraped from source."""
    code = (
        f"import * as S from {json.dumps(SNIPPETS)};\n"
        "process.stdout.write(JSON.stringify("
        "{play: S.PLAY_GROUPS, task: S.SNIPPET_GROUPS}));\n"
    )
    r = subprocess.run(["node", "--input-type=module", "-e", code],
                       capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stderr
    g = json.loads(r.stdout)
    return [(grp["group"], it)
            for coll in (g["play"], g["task"])
            for grp in coll for it in grp["items"]]


def _tasks(item):
    """The block's YAML parsed into task dicts. A snippet is indented for a
    play's `tasks:` list, so it is dedented first."""
    text = item["yaml"]
    lines = [ln for ln in text.splitlines() if ln.strip()]
    pad = min((len(ln) - len(ln.lstrip()) for ln in lines), default=0)
    doc = yaml.safe_load("\n".join(ln[pad:] for ln in text.splitlines()))
    return doc if isinstance(doc, list) else []


def _star_upgrades(item):
    """Tasks in this block that ask a package manager to upgrade EVERYTHING by
    naming `*` -- the construct pacman does not implement."""
    out = []
    for task in _tasks(item):
        if not isinstance(task, dict):
            continue
        for key, args in task.items():
            if not isinstance(args, dict):
                continue
            if key.split(".")[-1] not in ("package", "dnf", "yum", "zypper", "apt"):
                continue
            name = args.get("name")
            names = name if isinstance(name, list) else [name]
            if "*" in names and args.get("state") in ("latest", "dist-upgrade"):
                out.append((key, task))
    return out


def _update_all_block():
    for grp, it in _all_items():
        if it["name"] == "Update all packages":
            return grp, it
    raise AssertionError(
        "the 'Update all packages' building block is gone -- it was the one "
        "reported broken, so removing it is not the fix")


def test_the_block_does_not_leave_arch_out():
    """THE REPORT. A block offered as 'Update all packages', with nothing on it
    saying 'except Arch', must actually cover Arch."""
    _, item = _update_all_block()
    tasks = _tasks(item)
    assert tasks, "the block no longer parses as a task list"
    modules = {k for t in tasks if isinstance(t, dict) for k in t
               if not k.startswith(("name", "become", "when", "tags", "register"))}
    assert any(m.split(".")[-1] == "pacman" for m in modules), (
        "nothing in the block runs pacman, and ansible.builtin.package cannot "
        "upgrade an Arch host: pacman implements no '*' and its upgrade: option "
        f"cannot be combined with name. Modules present: {sorted(modules)}")


def test_the_star_task_is_kept_off_arch():
    """The other half: adding a pacman task is not enough if the `*` task still
    runs on Arch as well -- pacman would be asked to install `*` first and the
    play would fail there before reaching the branch that works."""
    _, item = _update_all_block()
    for key, task in _star_upgrades(item):
        cond = " ".join(task.get("when") or []) if isinstance(task.get("when"), list) \
            else str(task.get("when") or "")
        assert "pacman" in cond, (
            f"the `{key}` task upgrades by naming '*' with no condition keeping it "
            f"off pacman (when: {cond!r}) -- on Arch this asks pacman for a package "
            f"called '*'")


def test_the_pacman_task_is_the_whole_system_upgrade_pacman_actually_has():
    """Pin the shape, because the plausible-looking spellings do not work:
    `name: '*'` is not implemented, and `upgrade:` cannot carry a name."""
    _, item = _update_all_block()
    pac = [t for t in _tasks(item) if isinstance(t, dict)
           for k in t if k.split(".")[-1] == "pacman"]
    assert pac, "no pacman task"
    for task in pac:
        args = next(v for k, v in task.items() if k.split(".")[-1] == "pacman")
        assert args.get("upgrade") is True, (
            "the pacman task does not set upgrade: true, which is the only option "
            "that upgrades the whole system")
        assert "name" not in args, (
            "the pacman task passes both name and upgrade -- the module's own "
            "documentation says they cannot be combined")


def test_no_other_block_upgrades_everything_without_minding_arch():
    """THE CLASS, not just the instance. Any block that upgrades by naming `*`
    has the same hole; this catches the next one added."""
    offenders = []
    for grp, it in _all_items():
        for key, task in _star_upgrades(it):
            cond = str(task.get("when") or "")
            mod = key.split(".")[-1]
            # A task pinned to ONE package manager is honest about its scope --
            # it is the dispatcher, `package:`, that silently covers Arch too.
            if mod != "package":
                continue
            if "pacman" not in cond:
                offenders.append(f"{grp} / {it['name']}: {key} (when: {cond!r})")
    assert not offenders, (
        "blocks that upgrade everything through ansible.builtin.package without "
        "keeping the '*' off pacman:\n  " + "\n  ".join(offenders))
