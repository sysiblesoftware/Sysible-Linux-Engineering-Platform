"""The Users & Groups blocks must not fail on the distros they claim to cover.

REPORTED, with a terminal and the assembled playbook side by side:

    admin@ubuntu-1:~$ sudo su
    [sudo] password for admin:
    Sorry, try again.

    "The sudo password isn't working for arch or ubuntu"

THE BLOCK CANNOT SUCCEED ON EITHER. "Create user" shipped

    groups: sudo,wheel

and ansible.builtin.user FAILS THE WHOLE TASK on a group that does not exist --
modules/user.py line 1084, `fail_json(msg="Group %s does not exist" % (g))`,
inside the loop over `groups`. Ubuntu and Debian have no `wheel`; Arch, RHEL and
SUSE have no `sudo` group. So the one line meant to cover both families is the
line that fails on both: the user is never put in an admin group, and sudo then
refuses whatever password is typed. The password was never the problem.

THIS PROJECT ALREADY KNEW. backend/infra.py:441, on the cloud-init path:

    references groups that EXIST. Without this, `groups: [sudo, wheel]` FAILS
    user creation on a distro that's missing one of them -- `wheel` on
    Ubuntu/Debian, `sudo` on Arch/RHEL

That fix went into cloud-init and never reached the Ansible palette beside it.

AND THE SUDO DROP-IN GRANTED NOTHING. It wrote `%engineering ALL=(ALL)
NOPASSWD:ALL` while nothing in the palette created `engineering` or put anyone
in it. A sudoers rule for an empty group is valid, visudo accepts it, and it has
no effect -- so the block reported `changed` and the operator still got a
password prompt.
"""
import json
import os
import re
import shutil
import subprocess

import pytest
import yaml

HERE = os.path.dirname(os.path.abspath(__file__))
SRC = os.path.join(os.path.dirname(HERE), "webgui", "frontend", "src",
                   "ansibleSnippets.js")

pytestmark = pytest.mark.skipif(shutil.which("node") is None,
                                reason="node is not installed")

# Groups that do NOT exist on every distro this platform builds images for.
# Naming one in `groups:` fails the task outright on the ones that lack it.
NOT_EVERYWHERE = {
    "sudo":  "Arch, RHEL, Rocky, Alma, Fedora and SUSE have no `sudo` group",
    "wheel": "Debian and Ubuntu have no `wheel` group",
    "adm":   "not present on Arch",
}


def _items():
    code = (f"import * as S from {json.dumps(SRC)};\n"
            "process.stdout.write(JSON.stringify("
            "{p: S.PLAY_GROUPS, t: S.SNIPPET_GROUPS}));\n")
    r = subprocess.run(["node", "--input-type=module", "-e", code],
                       capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stderr
    g = json.loads(r.stdout)
    return [(grp["group"], it) for c in (g["p"], g["t"])
            for grp in c for it in grp["items"]]


def _tasks(item):
    text = item["yaml"]
    pad = min((len(l) - len(l.lstrip()) for l in text.splitlines() if l.strip()),
              default=0)
    doc = yaml.safe_load("\n".join(l[pad:] for l in text.splitlines()))
    return doc if isinstance(doc, list) else []


def _group_literals(value):
    """The plain group names in a `groups:` value, ignoring anything computed.
    A Jinja expression is the FIX -- it picks the name at run time from the
    host's own facts -- so it must not be flagged."""
    if value is None:
        return []
    parts = value if isinstance(value, list) else str(value).split(",")
    out = []
    for p in parts:
        p = str(p).strip()
        if not p or "{{" in p or "{%" in p:
            continue
        out.append(p)
    return out


def test_no_block_names_a_group_that_is_missing_on_a_supported_distro():
    bad = []
    for grp, it in _items():
        for task in _tasks(it):
            if not isinstance(task, dict):
                continue
            for key, args in task.items():
                if not isinstance(args, dict) or key.split(".")[-1] != "user":
                    continue
                for name in _group_literals(args.get("groups")):
                    if name in NOT_EVERYWHERE:
                        bad.append(f"{grp} / {it['name']}: groups includes "
                                   f"'{name}' — {NOT_EVERYWHERE[name]}")
    assert not bad, (
        "ansible.builtin.user FAILS the whole task on a group that does not "
        "exist (user.py: \"Group %s does not exist\"), so these blocks cannot "
        "run on the distros named:\n  " + "\n  ".join(bad))


ADMIN_GROUPS = {"sudo", "wheel", "admin", "adm", "root"}


def test_creating_a_user_does_not_make_an_administrator():
    """"why does it automatically put that user in the sudo or wheel group"

    It should not, and it used to. `groups: sudo,wheel` was in this block from
    the beginning, so the most ordinary thing in the palette -- make a user --
    quietly handed out root. Most accounts are not administrators: a service
    account, an app's own user, a login for one job. A block called "Create
    user" granting admin as a side effect of its name is the wrong default, and
    it is the kind of wrong that nobody notices until the account is already out
    there.

    Note this is a STRICTER rule than the portability one it replaced. Making
    `sudo,wheel` pick the right name per distro fixed the task failing; it left
    every created user an administrator, which is the worse half."""
    create = next(it for _g, it in _items() if it["name"] == "Create user")
    for task in _tasks(create):
        if not isinstance(task, dict):
            continue
        for key, args in task.items():
            if not isinstance(args, dict) or key.split(".")[-1] != "user":
                continue
            named = set(_group_literals(args.get("groups")))
            assert not (named & ADMIN_GROUPS), (
                f"Create user puts the new account in {sorted(named & ADMIN_GROUPS)} "
                f"-- creating a user must not make an administrator. Grant admin "
                f"from a block that says so.")
            # ...and not through a fact expression either: a computed admin group
            # is still an admin group.
            raw = str(args.get("groups") or "")
            assert "os_family" not in raw, (
                "Create user derives an admin group from facts. That fixes the "
                "portability of a grant that should not be here at all.")


def test_the_portable_admin_group_is_documented_where_someone_would_look():
    """Removing the grant must not take the KNOWLEDGE with it. Someone who
    genuinely wants the distro's admin group needs to be told it is `sudo` on
    Debian and `wheel` elsewhere, and that naming one fails on the other -- in
    the block they would reach for, not in a commit message."""
    add = next(it for _g, it in _items() if it["name"] == "Add a user to group(s)")
    body = add["yaml"]
    assert "os_family" in body and "'sudo'" in body and "'wheel'" in body, (
        "the facts-based admin group is no longer shown anywhere, so the next "
        "person writes `groups: sudo,wheel` again")
    assert "grants root" in body.lower() or "deliberately" in body.lower(), \
        "it shows how to grant admin without saying that is what it does"


def test_a_sudo_rule_names_a_group_something_actually_joins():
    """A sudoers rule for a group nobody is in is valid, passes visudo, and does
    nothing. That is how "Grant passwordless sudo" reported changed while the
    operator still got a password prompt."""
    items = dict((it["name"], it) for _g, it in _items())
    drop = items["Sudo access (drop-in)"]
    body = drop["yaml"]
    groups = set(re.findall(r"%([A-Za-z_][A-Za-z0-9_-]*)\s+ALL=", body))
    for g in groups:
        assert (f"name: {g}" in body) or ("ansible_facts" in body), (
            f"the rule grants sudo to %{g}, but this block neither creates that "
            f"group nor derives it from the host — so on a fresh machine it "
            f"grants nothing and the prompt stays")


def test_the_user_blocks_all_talk_about_the_same_account():
    """Blocks get ASSEMBLED, so a palette using two placeholder names for the
    same idea produces a playbook that creates one user and configures another
    -- which is exactly what the reported playbook did: "Create a user" named
    `admin`, "Set a user's password" named `deploy`, so the account being logged
    into never got a password and sudo rejected it.

    Two names here are deliberately NOT the placeholder and are exempt: `root`
    is a real account, not a stand-in, and `olduser` says "the one you are
    deleting, not the one you just made" -- a block that removed `deploy` beside
    one that creates it would be a worse trap than the one this fixes."""
    EXEMPT = {
        "root": "a real account, not a placeholder",
        "olduser": "names the account being removed, deliberately not the one created",
    }
    names = {}
    for _grp, it in _items():
        for task in _tasks(it):
            if not isinstance(task, dict):
                continue
            for key, args in task.items():
                if isinstance(args, dict) and key.split(".")[-1] == "user":
                    n = str(args.get("name") or "")
                    if n and "{{" not in n and n not in EXEMPT:
                        names.setdefault(n, []).append(it["name"])
    assert len(names) == 1, (
        "the user blocks use more than one placeholder account name, so "
        "assembling them creates one user and configures another:\n  "
        + "\n  ".join(f"{n}: {sorted(set(v))}" for n, v in names.items()))
