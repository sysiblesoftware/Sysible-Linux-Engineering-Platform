"""An install block has to refresh apt's list, and must not do it through the
dispatcher.

REPORTED, from a real run: a play built out of the palette failed on the
Debian-family hosts with

    Failed to fetch http://.../libfoo_1.2.3-1ubuntu4_amd64.deb  404  Not Found

which reads like a missing package and is not one. apt NEVER refreshes its
package list on its own. Ubuntu keeps only the current build of a package in the
pool, so once a security update supersedes the build apt was told about, every
install against that stale list asks for a file the archive no longer has.
`Install (apt)` already carried `update_cache: true`; the blocks that reach apt
through `ansible.builtin.package` did not, so the same play worked or 404ed
depending on which block you picked.

THE FIX IS NOT `update_cache: true` ON THE package: TASK. That is the obvious
one-liner and it is wrong twice over, read out of the installed module sources
rather than recalled:

  ansible/plugins/action/package.py:84   new_module_args = self._task.args.copy()
      `package:` is an ACTION PLUGIN. It copies the task's arguments verbatim
      (minus `use`) and forwards them to whichever module the host's
      ansible_facts['pkg_mgr'] selects. So update_cache does reach apt -- and it
      also reaches every other module.

  community/general/pacman.py:82-89     update_cache beside `name` is `pacman -Sy
      <pkg>`: refresh the database, install one package against it, leave the
      rest of the system on the old database. That is the partial upgrade Arch's
      own documentation tells you never to perform. The module offers it; Arch
      says don't.

  community/general/pkgng.py,           no update_cache option AT ALL. Forwarding
  openbsd_pkg.py                        one is "Unsupported parameters", so the
                                        task fails outright on FreeBSD/OpenBSD.

  ansible/module_utils/yumdnf.py:48     dnf/yum DO take update_cache, default
  community/general/zypper.py:626       false, as does zypper -- but both expire
                                        their own metadata on a timer, so they
                                        recover from a stale cache unaided and
                                        need nothing added.

So the refresh belongs in a task of its own, pinned to apt, which is the only
package manager that both needs it and is safe to give it.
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

# Blocks whose job is to put packages ON a host. A removal needs no refresh (the
# package is already local), which is why `Remove packages` is not here.
INSTALLERS = ("Install packages (any distro)", "Update all packages", "NTP / chrony")

# Every module that takes update_cache but is NOT apt. Naming them individually
# rather than "anything that isn't apt" keeps the test honest if a block grows a
# deliberate dnf refresh later.
_PKG_MODULES = ("package", "apt", "dnf", "dnf5", "yum", "zypper", "pacman",
                "pkgng", "openbsd_pkg", "apk", "xbps", "slackpkg")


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
    text = item["yaml"]
    lines = [ln for ln in text.splitlines() if ln.strip()]
    pad = min((len(ln) - len(ln.lstrip()) for ln in lines), default=0)
    doc = yaml.safe_load("\n".join(ln[pad:] for ln in text.splitlines()))
    return doc if isinstance(doc, list) else []


def _flat(tasks):
    """Tasks, with the contents of any `block:` pulled up alongside them --
    NTP / chrony keeps its install inside one."""
    out = []
    for t in tasks:
        if not isinstance(t, dict):
            continue
        out.append(t)
        inner = t.get("block")
        if isinstance(inner, list):
            out.extend(x for x in inner if isinstance(x, dict))
    return out


def _mods(task):
    return {k.split(".")[-1]: v for k, v in task.items() if isinstance(v, dict)}


def _cond(task):
    w = task.get("when")
    return " ".join(w) if isinstance(w, list) else str(w or "")


def _named(name):
    for grp, it in _all_items():
        if it["name"] == name:
            return it
    raise AssertionError(f"the {name!r} building block is gone")


@pytest.mark.parametrize("name", INSTALLERS)
def test_an_installing_block_refreshes_the_apt_list(name):
    """THE REPORT: the 404. Each block that installs has to refresh first."""
    tasks = _flat(_tasks(_named(name)))
    assert tasks, f"{name} no longer parses as a task list"
    refreshes = [t for t in tasks
                 if any(m == "apt" and args.get("update_cache") is True
                        for m, args in _mods(t).items())]
    assert refreshes, (
        f"{name!r} installs packages without refreshing apt's list first. On "
        "Debian and Ubuntu that fails with 'Failed to fetch ... 404' as soon as "
        "a security update supersedes the build apt was told about.")


@pytest.mark.parametrize("name", INSTALLERS)
def test_the_refresh_runs_before_the_install(name):
    """A refresh after the install is decoration. Order is the whole point."""
    tasks = _flat(_tasks(_named(name)))
    first_refresh = next((i for i, t in enumerate(tasks)
                          if any(m == "apt" and a.get("update_cache") is True
                                 for m, a in _mods(t).items())), None)
    first_install = next((i for i, t in enumerate(tasks)
                          if any(m in ("package", "apt", "dnf", "zypper", "pacman")
                                 and a.get("update_cache") is not True
                                 for m, a in _mods(t).items())), None)
    assert first_refresh is not None and first_install is not None, "nothing to order"
    assert first_refresh < first_install, (
        f"{name!r} refreshes apt's list AFTER the install it was meant to "
        "protect, so the install still runs against the stale list")


@pytest.mark.parametrize("name", INSTALLERS)
def test_the_refresh_is_kept_off_every_other_package_manager(name):
    """`ansible.builtin.apt` on a Rocky or Arch host is a failed task, not a
    skipped one, so the refresh must carry its own condition."""
    for t in _flat(_tasks(_named(name))):
        for m, args in _mods(t).items():
            if m == "apt" and args.get("update_cache") is True:
                assert "apt" in _cond(t), (
                    f"{name!r} runs ansible.builtin.apt with no condition keeping "
                    f"it off hosts that have no apt (when: {_cond(t)!r})")


# pkg_mgr -> (module that refreshes it, the arguments that do the refreshing).
# Read out of the installed module sources, because three of the four cannot be
# guessed from the pattern the other one sets:
#   zypper's module has name=dict(required=True), so it cannot express a bare
#     refresh at all -- that is zypper_repository with repo: '*'.
#   pacman has mutually_exclusive=[["name","upgrade"]], so its refresh cannot
#     carry the package being installed; -Syu is a task of its own.
#   ansible.builtin.yum no longer exists in ansible-core, so the whole RedHat
#     family refreshes through dnf.
_REFRESH = {
    "apt":    ("apt", {"update_cache": True}),
    "dnf":    ("dnf", {"update_cache": True}),
    "zypper": ("zypper_repository", {"runrefresh": True}),
    "pacman": ("pacman", {"update_cache": True, "upgrade": True}),
}


@pytest.mark.parametrize("mgr", sorted(_REFRESH))
def test_the_any_distro_install_block_refreshes_on_every_distro(mgr):
    """"Install packages (any distro)" says ANY DISTRO on the label. A block that
    only gets the refresh right on Debian is not that, and the failure is silent
    on the others: the install simply runs against whatever metadata was there."""
    module, args = _REFRESH[mgr]
    found = []
    for t in _flat(_tasks(_named("Install packages (any distro)"))):
        for m, a in _mods(t).items():
            if m != module:
                continue
            if all(a.get(k) == v for k, v in args.items()):
                found.append(t)
    assert found, (
        f"nothing in the block refreshes a {mgr} host. Expected a "
        f"{module} task with {args}.")
    for t in found:
        assert mgr in _cond(t), (
            f"the {mgr} refresh has no condition pinning it to {mgr} "
            f"(when: {_cond(t)!r}), so it also runs on hosts that have no {mgr}")


def test_the_arch_refresh_upgrades_rather_than_only_refreshing():
    """The one case where the correct answer costs the operator something: on
    Arch there is no supported way to install against a refreshed database
    WITHOUT upgrading the system too, so the block must do -Syu and the comment
    must say that is deliberate."""
    item = _named("Install packages (any distro)")
    pac = [a for t in _flat(_tasks(item)) for m, a in _mods(t).items() if m == "pacman"]
    assert pac, "no pacman task in the any-distro install block"
    for args in pac:
        assert args.get("update_cache") is True and args.get("upgrade") is True, (
            "the Arch task does not do a full -Syu. `-Sy` alone leaves the host "
            "in the partial-upgrade state Arch warns against, and the pacman "
            "module forbids combining name: with upgrade:, so this has to be its "
            "own task")
    assert "Arch" in item["yaml"] and "-Syu" in item["yaml"], (
        "nothing in the block tells the operator that installing a package on "
        "Arch upgrades the system with it -- a surprise worth one comment")


def test_update_cache_is_never_passed_through_the_dispatcher():
    """THE CLASS. The tempting one-liner, banned across the whole palette:
    `package:` forwards arguments verbatim, so update_cache on it is -Sy on
    Arch (a partial upgrade) and an unsupported parameter on FreeBSD/OpenBSD."""
    offenders = []
    for grp, it in _all_items():
        for t in _flat(_tasks(it)):
            for m, args in _mods(t).items():
                if m == "package" and "update_cache" in args:
                    offenders.append(f"{grp} / {it['name']}")
    assert not offenders, (
        "update_cache passed to ansible.builtin.package, which forwards it to "
        "whichever module the host selects -- on pacman that is `pacman -Sy "
        "<pkg>`, a partial upgrade Arch warns against, and pkgng/openbsd_pkg "
        "reject the parameter outright:\n  " + "\n  ".join(offenders))


def test_no_block_refreshes_the_cache_on_pacman():
    """Arch's only safe refresh is -Syu: refresh and upgrade together. A bare
    `pacman -Sy` leaves the system on a database it no longer matches."""
    offenders = []
    for grp, it in _all_items():
        for t in _flat(_tasks(it)):
            for m, args in _mods(t).items():
                if m != "pacman" or args.get("update_cache") is not True:
                    continue
                if args.get("upgrade") is not True:
                    offenders.append(f"{grp} / {it['name']}")
    assert not offenders, (
        "a pacman task refreshes the database without upgrading with it, which "
        "is the partial-upgrade state Arch tells you not to leave a host in:\n  "
        + "\n  ".join(offenders))
