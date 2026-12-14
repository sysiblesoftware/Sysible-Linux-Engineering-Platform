"""A block has to work on its own, on the images this platform builds.

Asked for after a run of one-at-a-time reports -- a missing apt refresh, a unit
called chronyd on a host that calls it chrony -- as "do a find and fix on slep
and anticipate things like apt refresh that was needed". The one-at-a-time
pattern is the thing to fix, so the rules those reports taught are written down
here and checked against the whole palette instead of being remembered.

WHAT WAS FOUND, all verified out of the installed Ansible rather than recalled:

  THREE BLOCKS ERRORED ON INSERTION. "Install a systemd unit" and "Remove a
  systemd unit" both ended in `notify: reload systemd`, and no block in this
  palette has ever defined a handler by that name. "Harden SSH" notified
  'restart sshd', which exactly one block defines -- so it worked if you started
  from "Full playbook skeleton" and failed if you started from "Play header".
  This is not a warning. ansible/plugins/strategy/__init__.py:665 raises

      The requested handler 'reload systemd' was not found in either the main
      handlers list nor in the listening handlers list

  and config/base.yml:1282 has ERROR_ON_MISSING_HANDLER default True. All three
  now do the work in a task of their own, gated on the change the handler was
  there to react to.

  "Harden SSH" also restarted `sshd`, which is not the unit name on Debian or
  Ubuntu -- openssh-server there ships ssh.service and ssh.socket and no
  sshd.service; sshd is an Alias that exists once the unit has been enabled.

  "Password policy (pwquality)" wrote into /etc/security/pwquality.conf with no
  `create`, and lineinfile.py:302 is fail_json(rc=257, 'Destination %s does not
  exist !'). On any image without that file the block failed outright.

  "SELinux mode" was ungated. ansible.posix.selinux requires libselinux, and
  Debian, Ubuntu and Arch do not use SELinux at all.

  SIXTEEN MORE BLOCKS needed a tool nothing installs and nothing mentioned --
  lvm2, parted, acl, unzip, rsync, pip, a cron daemon, nmcli, docker, podman,
  git. Each now names its prerequisite, quoting the module's own declared
  requirement or the binary it resolves with get_bin_path.

Two of these checks need Ansible importable to read argspecs and skip without
it; the rest are pure text and always run.

Run: pytest tests/test_a_building_block_works_when_you_insert_it.py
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

pytestmark = pytest.mark.skipif(shutil.which("node") is None,
                                reason="node is not installed")


def _all_items():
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
    try:
        doc = yaml.safe_load("\n".join(ln[pad:] for ln in text.splitlines()))
    except Exception:
        return []
    if isinstance(doc, dict):
        doc = [doc]
    return doc if isinstance(doc, list) else []


def _flat(tasks):
    out = []
    for t in tasks or []:
        if not isinstance(t, dict):
            continue
        out.append(t)
        for k in ("block", "rescue", "always", "tasks", "pre_tasks", "post_tasks", "handlers"):
            if isinstance(t.get(k), list):
                out.extend(_flat(t[k]))
    return out


def _named(name):
    for _, it in _all_items():
        if it["name"] == name:
            return it
    raise AssertionError(f"the {name!r} building block is gone")


# --------------------------------------------------------------- handlers

def _code(item):
    """The block's YAML with comment lines dropped.

    These comments talk ABOUT notify: and about handler names, so a scan of the
    raw text reports the very blocks that were fixed -- the first run of the
    check below blamed "Install a systemd unit" for the handler its new comment
    quotes."""
    return "\n".join(ln for ln in item["yaml"].splitlines()
                      if not ln.lstrip().startswith("#"))


def _notified(item):
    return {m.strip() for m in re.findall(r"^\s*notify:\s*(.+)$", _code(item), re.M)}


def _defines(item):
    y = _code(item)
    if "handlers:" not in y:
        return set()
    return {m.strip() for m in re.findall(r"-\s*name:\s*(.+)", y.split("handlers:", 1)[1])}


def test_no_block_notifies_a_handler_the_palette_never_defines():
    """THE BUG. `notify: reload systemd` named a handler that existed in no
    block at all, so inserting it was a guaranteed AnsibleError -- missing
    handlers raise, they do not warn."""
    defined = set()
    for _, it in _all_items():
        defined |= _defines(it)
    orphans = []
    for grp, it in _all_items():
        for n in _notified(it) - _defines(it):
            if n not in defined:
                orphans.append(f"{grp} / {it['name']}: notify: {n}")
    assert not orphans, (
        "these blocks notify a handler that NOTHING in the palette defines, so "
        "inserting one raises 'The requested handler ... was not found' and the "
        "play stops:\n  " + "\n  ".join(orphans))


def test_a_block_that_notifies_says_the_handler_has_to_exist():
    """A block may legitimately rely on a handler from another block -- the
    notify: example does. What it may not do is stay silent about it, because
    the failure names Ansible internals and not the missing companion."""
    quiet = []
    for grp, it in _all_items():
        outside = _notified(it) - _defines(it)
        if not outside:
            continue
        y = it["yaml"]
        if "was not found" not in y and "HANDLER MUST EXIST" not in y.upper():
            quiet.append(f"{grp} / {it['name']}: notify: {sorted(outside)}")
    assert not quiet, (
        "these blocks notify a handler they do not define, without saying so:\n  "
        + "\n  ".join(quiet))


# ------------------------------------------------------------ idempotency

def test_a_read_only_command_example_does_not_report_changed():
    """command and shell always report changed, because Ansible cannot know what
    they did. An example that only reads teaches the wrong habit without
    changed_when, and would fire any handler it notified on every run."""
    for name in ("Command (no shell)", "Shell command"):
        y = _named(name)["yaml"]
        assert "changed_when" in y, (
            f"{name!r} runs a read-only command with no changed_when, so it "
            "reports a change on every run")


def test_a_command_that_acts_is_guarded_against_running_twice():
    """The other half: a command that DOES something needs creates/removes or a
    condition, or a second run repeats it. `realm join` is the live example --
    it fails on an already-joined host."""
    bad = []
    for grp, it in _all_items():
        for t in _flat(_tasks(it)):
            for k, v in t.items():
                if k.split(".")[-1] not in ("command", "shell", "raw"):
                    continue
                args = t.get("args") if isinstance(t.get("args"), dict) else {}
                vv = v if isinstance(v, dict) else {}
                if any(g in vv or g in args or g in t
                       for g in ("creates", "removes", "changed_when", "failed_when", "when")):
                    continue
                bad.append(f"{grp} / {it['name']}: {k.split('.')[-1]}")
    # /usr/bin/false in the block/rescue demo is meant to fail; it is the point.
    bad = [b for b in bad if "block / rescue / always" not in b]
    assert not bad, (
        "command/shell with no creates, removes, changed_when, failed_when or "
        "when -- so it re-runs and re-reports every time:\n  " + "\n  ".join(bad))


# ---------------------------------------------------------- prerequisites

# Block -> a word that must appear in it, naming the tool the module needs but
# nothing installs. Every entry was read out of the module: either its declared
# `requirements:` or the binary it resolves with get_bin_path.
PREREQS = {
    "Volume group (LVM)": "lvm2",
    "Logical volume (LVM)": "lvm2",
    "LVM snapshot": "lvm2",
    "Create filesystem": "xfsprogs",
    "Partition (parted)": "parted",
    "Set ACL": "acl",
    "Extract an archive": "unzip",
    "Rsync (synchronize)": "rsync",
    "Install Python packages (pip)": "pip",
    "Cron job": "cron",
    "Remove a cron job": "cron",
    "Configure interface (nmcli)": "NetworkManager",
    "Docker container": "Docker",
    "Podman container": "podman",
    "Git checkout": "git",
    "Open a port (firewalld)": "firewalld",
    "Allow a service (firewalld)": "firewalld",
    "Rule (ufw)": "ufw",
}


def _comments(item):
    """Only the comment lines. The requirement has to be SAID, and the word is
    searched for here rather than in the whole block because most of these words
    are already in the module path -- `community.general.parted` contains
    "parted", `ansible.posix.acl` contains "acl". Checked against the raw text,
    eight of these eighteen cases passed without a word of explanation present,
    which is how the first run of them went green on blocks that said nothing."""
    return "\n".join(ln for ln in item["yaml"].splitlines()
                      if ln.lstrip().startswith("#"))


@pytest.mark.parametrize("name,word", sorted(PREREQS.items()))
def test_a_block_names_the_tool_it_needs_but_does_not_install(name, word):
    """THE CLASS THE apt REFRESH BELONGED TO: a prerequisite nothing provides
    and nothing mentions. The module's failure names a missing executable or a
    missing Python library, which reads like a broken host rather than a block
    that needed one more package."""
    c = _comments(_named(name))
    assert word.lower() in c.lower(), (
        f"{name!r} has no comment naming {word}, which its module needs and "
        "nothing in the block installs")


def test_a_config_file_edit_can_create_the_file():
    """lineinfile fails -- it does not create -- when the path is absent:
    fail_json(rc=257, 'Destination %s does not exist !'). For a file that only
    some images ship, that makes the whole block fail."""
    y = _named("Password policy (pwquality)")["yaml"]
    assert "create: true" in y, (
        "the pwquality block edits a file that several images do not ship, with "
        "no create: true, so lineinfile fails the task outright")


def test_selinux_is_not_offered_to_hosts_that_do_not_have_it():
    y = _named("SELinux mode")["yaml"]
    assert "when:" in y and "RedHat" in y, (
        "the SELinux block is ungated. ansible.posix.selinux needs libselinux, "
        "and Debian, Ubuntu and Arch use AppArmor -- it fails there rather than "
        "skipping")


# ------------------------------------------- checks that need Ansible present

def _have_ansible():
    try:
        import ansible  # noqa: F401
        return True
    except Exception:
        return False


needs_ansible = pytest.mark.skipif(
    not _have_ansible(),
    reason="ansible is not installed in the test venv; these two checks read "
           "real argspecs. The SLEP image installs the full `ansible` package, "
           "so they run there and against a dev venv that has it.")


@needs_ansible
def test_every_module_in_the_palette_exists():
    import ansible.modules
    import importlib
    missing = []
    for grp, it in _all_items():
        for fq in set(re.findall(r"([a-z0-9_]+\.[a-z0-9_]+\.[a-z0-9_]+):", it["yaml"])):
            ns, coll, mod = fq.split(".")
            if (ns, coll) == ("ansible", "builtin"):
                ok = importlib.util.find_spec(f"ansible.modules.{mod}") is not None
            else:
                ok = importlib.util.find_spec(
                    f"ansible_collections.{ns}.{coll}.plugins.modules.{mod}") is not None
            if not ok:
                missing.append(f"{grp} / {it['name']}: {fq}")
    assert not missing, "modules that do not exist:\n  " + "\n  ".join(missing)


TASK_KEYWORDS = {
    "name", "become", "become_user", "become_method", "when", "register", "loop",
    "with_items", "with_dict", "with_fileglob", "notify", "tags", "no_log", "block",
    "rescue", "always", "vars", "delegate_to", "run_once", "until", "retries", "delay",
    "changed_when", "failed_when", "ignore_errors", "args", "environment", "check_mode",
    "listen", "loop_control", "any_errors_fatal", "throttle", "diff", "connection",
    "remote_user", "serial", "gather_facts", "hosts", "tasks", "handlers", "pre_tasks",
    "post_tasks", "roles", "vars_files", "vars_prompt", "collections",
    "module_defaults", "timeout", "async", "poll", "local_action", "action", "port",
}


def _documented_options(fqcn):
    """Every option name a module accepts, aliases and doc fragments included,
    or None when it cannot be determined.

    Fragments are not optional detail: template's src and dest, and
    x509_certificate's privatekey_path, live in them. A reader that stops at
    `options:` reports those three as invented, which is how this check first
    ran -- three findings, none of them real.
    """
    import importlib.util
    import pathlib
    ns, coll, mod = fqcn.split(".")
    if (ns, coll) == ("ansible", "builtin"):
        spec = importlib.util.find_spec(f"ansible.modules.{mod}")
        frag_root = lambda n: f"ansible.plugins.doc_fragments.{n}"
    else:
        spec = importlib.util.find_spec(
            f"ansible_collections.{ns}.{coll}.plugins.modules.{mod}")
        frag_root = lambda n: f"ansible_collections.{ns}.{coll}.plugins.doc_fragments.{n}"
    if spec is None or not spec.origin:
        return None
    def doc_of(path, attr="DOCUMENTATION"):
        m = re.search(rf"^{attr}\s*=\s*r?[\'\"]{{3}}(.*?)[\'\"]{{3}}",
                      pathlib.Path(path).read_text(), re.S | re.M)
        if not m:
            m = re.search(rf"\b{attr}\s*=\s*r?[\'\"]{{3}}(.*?)[\'\"]{{3}}",
                          pathlib.Path(path).read_text(), re.S)
        if not m:
            return None
        try:
            return yaml.safe_load(m.group(1))
        except Exception:
            return None
    doc = doc_of(spec.origin)
    if not isinstance(doc, dict):
        return None
    names, seen = set(), set()

    def add(opts):
        for k, v in (opts or {}).items():
            names.add(k)
            if isinstance(v, dict):
                for a in (v.get("aliases") or []):
                    names.add(a)

    add(doc.get("options"))
    queue = doc.get("extends_documentation_fragment") or []
    if isinstance(queue, str):
        queue = [queue]
    queue = [str(x) for x in queue]
    while queue:
        ref = queue.pop()
        if ref in seen:
            continue
        seen.add(ref)
        attr = "DOCUMENTATION"
        name = ref
        if ref.count(".") >= 2:
            fns, fcoll, rest = ref.split(".", 2)
            if "." in rest:
                rest, attr = rest.split(".", 1)
            fspec = importlib.util.find_spec(
                f"ansible_collections.{fns}.{fcoll}.plugins.doc_fragments.{rest}")
        else:
            if "." in name:
                name, attr = name.split(".", 1)
            fspec = importlib.util.find_spec(frag_root(name))
            if fspec is None:
                fspec = importlib.util.find_spec(
                    f"ansible.plugins.doc_fragments.{name}")
        if fspec is None or not fspec.origin:
            continue
        fdoc = doc_of(fspec.origin, attr)
        if not isinstance(fdoc, dict):
            continue
        add(fdoc.get("options"))
        more = fdoc.get("extends_documentation_fragment") or []
        if isinstance(more, str):
            more = [more]
        queue.extend(str(x) for x in more)
    # The argspec in code is the real authority; union whatever is greppable.
    code = pathlib.Path(spec.origin).read_text()
    names |= set(re.findall(r"^\s*([a-z0-9_]+)\s*=\s*dict\(", code, re.M))
    for m in re.finditer(r"aliases\s*=\s*\[([^\]]*)\]", code):
        names |= set(re.findall(r"[\'\"]([a-z0-9_-]+)[\'\"]", m.group(1)))
    return names


@needs_ansible
def test_no_block_passes_an_option_its_module_does_not_have():
    """An invented or misspelled option is 'Unsupported parameters for ...' at
    run time -- a block that cannot work, with nothing to show it until someone
    runs it."""
    bad = []
    for grp, it in _all_items():
        for t in _flat(_tasks(it)):
            for k, v in t.items():
                if k in TASK_KEYWORDS or not re.fullmatch(
                        r"[a-z0-9_]+\.[a-z0-9_]+\.[a-z0-9_]+", k):
                    continue
                if k.endswith(".package"):
                    continue    # a dispatcher: forwards its arguments verbatim
                if not isinstance(v, dict):
                    continue
                opts = _documented_options(k)
                if opts is None:
                    continue
                for param in v:
                    if param not in opts:
                        bad.append(f"{grp} / {it['name']}: {k} has no option {param!r}")
    assert not bad, "options no module accepts:\n  " + "\n  ".join(bad)
