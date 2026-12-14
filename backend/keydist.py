"""Distribute SLEP's SSH key to a fleet.

SLEP runs reach hosts over SSH. Password auth works, but keeping a password in a
credential is clumsy and less safe than a key. This module lets the operator, in
one action, push SLEP's own public key onto a set of hosts — authenticating that
one time with the host password (through the inventory's jump host if it has one)
— and then auto-creates a key credential so every future run is key-based.

Mechanics, deliberately simple and portable:
  * A single SLEP-managed ed25519 keypair lives at DATA_DIR/ssh/ (0600). It is
    generated once and reused, so every host trusts the same key.
  * For each host we open one SSH session (sshpass feeds the password via the
    SSHPASS env var, never argv) and append the public key to the host user's
    ~/.ssh/authorized_keys — idempotently (grep -qxF guard), creating ~/.ssh with
    umask 077. No sudo needed: it's the login user's own home.
  * On success we upsert a credential ("SLEP managed key") holding the private
    key, so the operator can pick it for runs immediately.

Progress streams to DATA_DIR/keydist/<inventory_id>.log, tailed by the console
exactly like an engine-install or run log.
"""
from __future__ import annotations

import ast
import os
import re
import shutil
import subprocess
import threading
import urllib.parse
import time
from pathlib import Path

from . import db

_CRED_NAME = "SLEP managed key"
_lock = threading.Lock()
_state: dict[int, dict] = {}   # inventory_id -> {status, started}


def _ssh_dir() -> Path:
    d = db.DATA_DIR / "ssh"
    d.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(d, 0o700)
    except OSError:
        pass
    return d


def _key_paths() -> tuple[Path, Path]:
    d = _ssh_dir()
    return d / "slep_ed25519", d / "slep_ed25519.pub"


def _restore_key_from_credential() -> bool:
    """If the on-disk managed key is gone but the 'SLEP managed key' credential still
    holds the private key (the DB persisted, but data/ssh/ did not — an ephemeral
    container / unmounted volume), write it BACK to disk and re-derive the .pub, instead
    of minting a brand-new key. This is what keeps the managed key STABLE: it only ever
    rotates on an explicit regenerate, never silently on a restart (which would break
    every VM/hypervisor built with the previous key). Returns True if it restored one."""
    priv, pub = _key_paths()
    keygen = shutil.which("ssh-keygen")
    if not keygen:
        return False
    try:
        for c in db.list_credentials(include_secret=True):
            if c.get("name") == _CRED_NAME and (c.get("secret") or "").strip():
                _ssh_dir()
                sec = c["secret"]
                with open(priv, "w") as f:
                    f.write(sec if sec.endswith("\n") else sec + "\n")
                os.chmod(priv, 0o600)
                r = subprocess.run([keygen, "-y", "-f", str(priv)], capture_output=True, text=True)
                if r.returncode == 0 and r.stdout.strip():
                    pubtxt = r.stdout.strip()
                    if "slep-managed" not in pubtxt:
                        pubtxt += " slep-managed"
                    pub.write_text(pubtxt + "\n")
                    return True
                # couldn't derive the pub (bad key) — drop the restored priv, mint fresh
                try:
                    priv.unlink()
                except OSError:
                    pass
                return False
    except Exception:  # noqa: BLE001
        pass
    return False


def _backup_key_to_credential() -> None:
    """Keep the private key in the 'SLEP managed key' credential so it survives a wiped
    data/ssh/ dir (see _restore_key_from_credential). Updates the credential if it
    exists (preserving its username), else creates it."""
    priv = _key_paths()[0]
    if not priv.exists():
        return
    try:
        want = priv.read_text()
        for c in db.list_credentials(include_secret=True):
            if c.get("name") == _CRED_NAME:
                if (c.get("secret") or "") != want:
                    db.set_credential_secret(c["id"], want)
                return
        db.create_credential(_CRED_NAME, kind="ssh", username="", secret=want)
    except Exception:  # noqa: BLE001
        pass


def ensure_key() -> str:
    """Return the SLEP managed public key, generating the keypair ONCE if it has never
    existed. If the on-disk key is missing, first try to restore it from the DB-backed
    credential (so a non-persistent data/ssh/ dir doesn't silently rotate the key);
    only mint a brand-new key when there's nothing to restore, and back it up so it's
    never regenerated again."""
    priv, pub = _key_paths()
    if priv.exists() and pub.exists():
        return pub.read_text().strip()
    # On-disk key gone — recover the SAME key from the DB before making a new one.
    if _restore_key_from_credential():
        return pub.read_text().strip()
    keygen = shutil.which("ssh-keygen")
    if not keygen:
        raise RuntimeError("ssh-keygen is not available in this image.")
    # -N '' → no passphrase (unattended runs); -C labels the key.
    subprocess.run([keygen, "-t", "ed25519", "-N", "", "-C", "slep-managed",
                    "-f", str(priv)], capture_output=True, text=True, check=True)
    try:
        os.chmod(priv, 0o600)
    except OSError:
        pass
    _backup_key_to_credential()   # so a future wiped data/ssh/ restores this key, not a new one
    return pub.read_text().strip()


def public_key() -> str:
    priv, pub = _key_paths()
    return pub.read_text().strip() if pub.exists() else ""


def fingerprint() -> str:
    """SHA256 fingerprint of the on-disk managed public key (`ssh-keygen -lf`), or ''
    when there's no key or ssh-keygen is unavailable. Lets the UI show WHICH key is
    current so a stale one baked into old VMs is recognisable."""
    _priv, pub = _key_paths()
    if not pub.exists() or not shutil.which("ssh-keygen"):
        return ""
    try:
        r = subprocess.run(["ssh-keygen", "-lf", str(pub)], capture_output=True, text=True, timeout=10)
        return r.stdout.strip() if r.returncode == 0 else ""
    except Exception:  # noqa: BLE001
        return ""


def remove_key() -> bool:
    """Delete the on-disk managed keypair. Returns True if anything was removed. The
    'SLEP managed key' credential is left to the caller (the API deletes it too on a
    full remove). After this, ensure_key() would mint a fresh, DIFFERENT key."""
    priv, pub = _key_paths()
    removed = False
    for p in (priv, pub):
        try:
            if p.exists():
                p.unlink()
                removed = True
        except OSError:
            pass
    return removed


def regenerate_key() -> str:
    """Replace the managed keypair with a brand-new one and re-sync the credential to
    it. Use this to RESET SLEP's identity when the deployed key drifted from the
    on-disk one (the classic 'none of the keys work any more'). Returns the new
    public key. Callers must then re-install it on hypervisors and re-apply so VMs
    bake in the new key — the old key stops working the moment this runs."""
    remove_key()
    pub = ensure_key()
    sync_managed_credential()
    return pub


def sync_managed_credential() -> bool:
    """Keep the 'SLEP managed key' credential holding the CURRENT on-disk managed
    private key, so a run using it authenticates with exactly the key SLEP bakes
    into the VMs. The two can diverge if the on-disk key was regenerated after the
    credential was first created (e.g. a data dir that didn't persist) — which
    surfaces as 'Permission denied (publickey)' even though the key looks baked in.
    Only refreshes an EXISTING credential (creating one, with its username, is the
    distribute flow's job). Returns True if it changed anything."""
    priv = _key_paths()[0]
    if not priv.exists():
        return False
    try:
        want = priv.read_text()
        for c in db.list_credentials(include_secret=True):
            if c.get("name") == _CRED_NAME:
                if (c.get("secret") or "") != want:
                    db.set_credential_secret(c["id"], want)
                    return True
                return False
    except Exception:  # noqa: BLE001
        pass
    return False


def managed_key_path() -> str:
    """Filesystem path of SLEP's managed PRIVATE key if it exists, else ''. The
    runner uses it to authenticate the jump-host hop (which 'Prepare jump host' /
    'Distribute SSH key' set up with this key)."""
    priv = _key_paths()[0]
    return str(priv) if priv.exists() else ""


# Transports whose connection is made over SSH. Local qemu:///system and the
# +tls/+tcp/+unix transports never spawn ssh, so they are left alone.
_SSH_TRANSPORTS = {"qemu+ssh", "qemu+libssh", "qemu+libssh2"}


def libvirt_uri(uri: str) -> str:
    """`uri` with SLEP's managed key attached, and no password prompting.

    VIRSH AND THE TERRAFORM PROVIDER SPAWN THEIR OWN SSH. It never sees the
    `-i <managed key>` and `BatchMode=yes` that every ssh call this backend makes
    itself passes. Quoting libvirt's own uri.html for the `ssh` transport:

      keyfile -- "The name of the private key file to use to authentication to the
                 remote machine. If this option is not used the default keys are used."
      no_tty  -- "If set to a non-zero value, this stops ssh from asking for a
                 password if it cannot log in to the remote machine automatically
                 (eg. using ssh-agent etc.). Use this when you don't have access to
                 a terminal - for example in graphical programs which use libvirt."

    Without `keyfile=` libvirt offers only the default ~/.ssh identities, and SLEP's
    managed key is not one of them -- it lives on the data volume so it survives
    image rebuilds. So the hypervisor connection failed EVEN WITH the key correctly
    installed on the host, which is what "I stopped fail2ban and got an ssh password
    prompt but slep still isn't working" was: stopping fail2ban cleared the ban and
    changed nothing, because the key was never being offered in the first place.

    Without `no_tty=1` ssh then fell back to asking for a password, three times per
    probe (the stock NumberOfPasswordPrompts), and /infra/hypervisor-networks makes
    two probes per "Refresh from the host" -- six failed logins against the
    hypervisor's own fail2ban at maxretry=5. That is what banned the SLEP host from
    the machine it manages, twice, and what "is something spamming the server?" was.
    It was us.

    `sshauth` is deliberately NOT set: libvirt lists it for the libssh/libssh2
    transports only, not for `ssh`. `no_tty` is the reverse -- listed for `ssh`
    only -- so it is applied only there.
    """
    u = str(uri or "").strip()
    if "://" not in u:
        return u
    scheme = u.split("://", 1)[0].lower()
    if scheme not in _SSH_TRANSPORTS:
        return u
    try:
        parts = urllib.parse.urlsplit(u)
        q = urllib.parse.parse_qsl(parts.query, keep_blank_values=True)
    except ValueError:                       # malformed IPv6/port: not ours to fix
        return u
    have = {k.lower() for k, _ in q}
    if "keyfile" not in have:
        kf = managed_key_path()
        if not kf:
            # The key can be absent from disk while still EXISTING in its DB-backed
            # credential -- a non-persistent data/ssh/ is the case this module was
            # written for. ensure_key() restores that same key (and mints one only on
            # a first-ever run), so the connection uses SLEP's key instead of quietly
            # falling back to the default identities, which is the whole bug.
            try:
                ensure_key()
            except Exception:  # noqa: BLE001 - no ssh-keygen: there is nothing to offer
                pass
            kf = managed_key_path()
        if kf:
            q.append(("keyfile", kf))
    if scheme == "qemu+ssh" and "no_tty" not in have:
        q.append(("no_tty", "1"))
    # libvirt: "parameter values must be URI-escaped" -- urlencode does that. "/" is
    # left as-is: it is legal unescaped in a query (RFC 3986) and keeps the key path
    # readable in an error message, instead of %2Fvar%2Flib%2F...
    return urllib.parse.urlunsplit(
        parts._replace(query=urllib.parse.urlencode(q, safe="/")))


def _log_path(key) -> Path:
    d = db.DATA_DIR / "keydist"
    d.mkdir(parents=True, exist_ok=True)
    return d / f"{key}.log"


def job_log(key, offset: int = 0):
    p = _log_path(key)
    if not p.exists():
        return "", 0
    data = p.read_bytes()
    return data[offset:].decode("utf-8", "replace"), len(data)


def job_running(key) -> bool:
    return _state.get(key, {}).get("status") == "running"


# Back-compat names for the distribute job (keyed by the inventory id).
def distribute_log(inventory_id: int, offset: int = 0):
    return job_log(inventory_id, offset)


def is_running(inventory_id: int) -> bool:
    return job_running(inventory_id)


def start_distribute(inventory_id: int, host_names, username: str, password: str, bastion: str = ""):
    """Kick off key distribution on a background thread. `host_names` restricts to
    a selection (None/empty = every host in the inventory)."""
    if not username:
        raise ValueError("An SSH username is required.")
    if not password:
        raise ValueError("The host password is required to install the key the first time.")
    inv = db.get_inventory(inventory_id)
    if not inv:
        raise ValueError("Inventory not found.")
    with _lock:
        if is_running(inventory_id):
            return
        _state[inventory_id] = {"status": "running", "started": time.time()}
    threading.Thread(target=_run_distribute,
                     args=(inventory_id, set(host_names or []), username, password, bastion or (inv.get("bastion") or "")),
                     daemon=True).start()


# Operator-directed connections (the operator typed the address + password), so
# host-key checking is disabled on BOTH hops — mirroring the runner's own policy.
# Storing keys would fail anyway (throwaway container, ProxyJump's two unknown
# hosts) and surface as "Host key verification failed".
_HOSTKEY = ["-o", "StrictHostKeyChecking=no", "-o", "UserKnownHostsFile=/dev/null"]


def bastion_host(bastion: str) -> str:
    """The host part of a user@host[:port] jump spec ('' if none)."""
    b = (bastion or "").split("@", 1)[-1]
    return b.split(":", 1)[0].strip()


def hop_for(bastion: str, target_address: str) -> str:
    """The jump host to reach `target_address` — empty (direct) when the target
    IS the jump host, which would otherwise loop the ProxyJump through itself
    ('Connection closed by UNKNOWN')."""
    return "" if bastion and target_address == bastion_host(bastion) else bastion


def _key_proxy(bastion: str) -> str:
    """An explicit ProxyCommand that logs into the jump host with SLEP's managed
    key. Unlike native ProxyJump, spelling out the jump as a ProxyCommand lets us
    force StrictHostKeyChecking=no on the JUMP hop too (ProxyJump doesn't reliably
    inherit it → 'Host key verification failed'). The bastion must already carry
    the key (distribute/prepare installs it first)."""
    mk = str(_key_paths()[0])
    # Quote the key path: ssh tokenises the ProxyCommand string itself, so a space in
    # DATA_DIR would otherwise split the -i argument and fail the jump login (surfacing
    # as the misleading "tunnel closed before login").
    return ("ssh " + " ".join(_HOSTKEY)
            + f" -o ConnectTimeout=15 -o BatchMode=yes -i '{mk}' -W %h:%p {bastion}")


# --------------------------------------------------------- ansible readiness
#
# "Test this host" used to run `echo SLEP_CONN_OK` and nothing else, so it proved
# SSH and only SSH. A host could pass it and then fail every playbook on its very
# first task. That is what happened, and the report came back as a wall of
# ansible output ending in "The following modules failed to execute:
# ansible.legacy.setup" -- whose real cause was four levels down in module_stdout:
#
#     from __future__ import annotations
#     SyntaxError: future feature annotations is not defined
#
# i.e. the interpreter Ansible picked was older than 3.7 and could not even PARSE
# the module. Saying "reachable" about that host was wrong.
#
# The list below is Ansible's own INTERPRETER_PYTHON_FALLBACK: it tries each in
# order and takes the first that exists, which is why the reported host moved from
# /usr/bin/python3 (3.6) to /usr/bin/python3.12 the moment python312 was installed
# -- nothing had to be pointed at it. So the check has to walk the SAME list in
# the SAME order, or it reports an interpreter Ansible would not have chosen.
_FALLBACK_DEFAULT = ["python3.14", "python3.13", "python3.12", "python3.11",
                     "python3.10", "python3.9", "/usr/bin/python3", "python3"]

_SAFE_CAND = re.compile(r"[A-Za-z0-9_./-]+")


_PY_IN_PATH = re.compile(r"python(\d+)(?:\.(\d+))?\Z")


def interpreter_floor() -> tuple:
    """The oldest Python the INSTALLED ansible-core will run a module on.

    Read off the same INTERPRETER_PYTHON_FALLBACK list interpreter_candidates()
    walks, and for the same reason: the floor is version-specific -- 2.16 went
    down to python3.6, 2.21 stops at python3.9 -- so a hardcoded copy would
    quietly disagree with the ansible actually running the playbooks.
    """
    vers = []
    for cand in interpreter_candidates():
        m = _PY_IN_PATH.search(cand)
        if m and m.group(2) is not None:
            vers.append((int(m.group(1)), int(m.group(2))))
    return min(vers) if vers else (3, 7)


def explain_bad_interpreter(path) -> str:
    """"" if `path` can run Ansible's modules, else one line saying why not.

    THE FIELD DOCUMENTED THIS FAILURE AND THEN ACCEPTED IT. "Python for Ansible"
    exists because openSUSE Leap's /usr/bin/python3 is 3.6, and its own help text
    names the exact SyntaxError that causes -- yet typing /usr/bin/python3.6 into
    it was allowed, and produced that error on every task of every run, buried
    several hundred characters deep in a JSON blob.

    Only a path that NAMES a version can be judged here. /usr/bin/python3 and
    /usr/local/bin/python3-sysible could be any version, and what is actually on
    the host is the readiness check's question, not a form's.
    """
    p = str(path or "").strip()
    if not p:
        return ""
    m = _PY_IN_PATH.search(p)
    if not m:
        return ""
    major, minor = int(m.group(1)), m.group(2)
    if major >= 3 and minor is None:
        return ""                     # "python3" -- could be anything
    got = (major, int(minor or 0))
    floor = interpreter_floor()
    if got >= floor:
        return ""
    # "python2" carries no minor; printing it as 2.0 names a version that does
    # not exist on the host and makes the message look wrong to the person it
    # is trying to help.
    shown = "%d.%d" % got if minor is not None else str(major)
    why = "Python %s cannot run this Ansible's modules" % shown
    if got < (3, 7):
        why += (": every module starts with `from __future__ import annotations`, "
                "which needs 3.7+, so each task dies with \"SyntaxError: future "
                "feature annotations is not defined\" before it runs")
    else:
        why += " -- the installed ansible-core goes no lower than %d.%d" % floor
    return (why + ". Leave the interpreter empty to let Ansible pick the newest "
            "Python on the host, or name one the host has -- on a VM SLEP built, "
            "/usr/local/bin/python3-sysible.")


def interpreter_candidates() -> list:
    """What Ansible would try, newest first — read from the INSTALLED ansible-core.

    Asked rather than assumed, because the list is version-specific: ansible-core
    2.16 went down to python3.6, 2.21 stops at python3.9. A hardcoded copy would
    quietly disagree with the ansible actually running the playbooks.
    """
    try:
        r = subprocess.run(["ansible-config", "dump"], capture_output=True,
                           text=True, timeout=30)
        m = re.search(r"^INTERPRETER_PYTHON_FALLBACK\([^)]*\)\s*=\s*(\[[^\n]*\])$",
                      r.stdout, re.M)
        if m:
            got = ast.literal_eval(m.group(1))
            cands = [c for c in got if isinstance(c, str) and _SAFE_CAND.fullmatch(c)]
            if cands:
                return cands
    except (OSError, subprocess.SubprocessError, ValueError, SyntaxError):
        pass
    return list(_FALLBACK_DEFAULT)


def supported_floor(candidates) -> tuple:
    """The oldest Python ansible-core will accept on a managed node.

    Derived from the fallback list rather than a table of core versions: the
    versioned entries in that list ARE the supported target range (2.21 lists
    3.14..3.9 and documents 3.9-3.14; 2.16 listed 3.12..3.6 and supported
    3.6-3.12). One source, and it comes from the installed core.
    """
    vs = []
    for c in candidates or ():
        m = re.fullmatch(r"(?:.*/)?python(\d+)\.(\d+)", str(c))
        if m:
            vs.append((int(m.group(1)), int(m.group(2))))
    return min(vs) if vs else (3, 9)


def _probe_script(candidates) -> str:
    """A /bin/sh one-liner that reports the interpreter Ansible would discover.

    Prints `SLEP_PY <path> <major.minor>`, or `SLEP_PY none none`. Runs on the
    TARGET, so it assumes nothing but a POSIX shell -- the whole point is that the
    host may have no usable Python at all.
    """
    safe = " ".join(c for c in candidates if _SAFE_CAND.fullmatch(str(c)))
    return (
        "echo SLEP_CONN_OK; "
        f"for p in {safe}; do "
        '  q=$(command -v "$p" 2>/dev/null) || continue; '
        '  v=$("$q" -c "import sys;print(\'%d.%d\' % sys.version_info[:2])" 2>/dev/null) || continue; '
        '  [ -n "$v" ] && { echo "SLEP_PY $q $v"; exit 0; }; '
        "done; "
        "echo 'SLEP_PY none none'")


def read_probe(stdout: str):
    """(path, (major, minor)) from a probe's output, or (None, None).

    A host with no interpreter reports `none`, which is NOT the same as a probe
    that never ran -- both come back here as (None, None) but the caller knows
    which it had from SLEP_CONN_OK.
    """
    m = re.search(r"^SLEP_PY (\S+) (\S+)$", stdout or "", re.M)
    if not m or m.group(1) == "none":
        return None, None
    v = re.fullmatch(r"(\d+)\.(\d+)", m.group(2))
    return m.group(1), ((int(v.group(1)), int(v.group(2))) if v else None)


def python_verdict(path, version, floor):
    """('ok'|'old'|'none'|'unknown', sentence) for one host's interpreter."""
    vs = ".".join(str(x) for x in floor)
    if path is None:
        return "none", ("no Python interpreter Ansible would use — every task will "
                        f"fail at Gathering Facts; install python{vs} or newer")
    if version is None:
        return "unknown", f"Python at {path}, version unreadable"
    if version < floor:
        got = ".".join(str(x) for x in version)
        return "old", (f"Python {got} at {path} is BELOW ansible-core's floor of "
                       f"{vs} — tasks will fail at Gathering Facts; install "
                       f"python{vs} or newer")
    return "ok", f"Python {'.'.join(str(x) for x in version)} at {path}"


def _pw_cmd(sshpass: str, bastion: str, target: str, remote: str) -> list[str]:
    """Password SSH to `target`. With a `bastion`, the JUMP hop authenticates with
    SLEP's managed key (via ProxyCommand) and only the target uses the password —
    a single `sshpass` per command. Direct (no bastion) forces the password leg."""
    opts = [*_HOSTKEY, "-o", "ConnectTimeout=15", "-o", "PubkeyAuthentication=no"]
    if bastion:
        opts += ["-o", f"ProxyCommand={_key_proxy(bastion)}"]
    return [sshpass, "-e", "ssh", *opts, target, remote]


def _key_cmd(bastion: str, keyfile: str, target: str, remote: str) -> list[str]:
    """Key SSH to `target` (through `bastion` if set). The jump hop uses SLEP's
    managed key (ProxyCommand); the target uses `keyfile`. BatchMode fails fast."""
    opts = [*_HOSTKEY, "-o", "ConnectTimeout=15", "-i", keyfile, "-o", "BatchMode=yes"]
    if bastion:
        opts += ["-o", f"ProxyCommand={_key_proxy(bastion)}"]
    return ["ssh", *opts, target, remote]


def _friendly_err(raw: str, has_bastion: bool) -> str:
    """Translate a raw SSH failure into a short, plain-English reason."""
    low = (raw or "").lower()
    # A jump-host CHANNEL failure ('channel N: open failed: connect failed /
    # administratively prohibited') is the jump host being unable to reach the target
    # (routing/firewall) — a DIFFERENT fault from the target's sshd being down. Classify
    # it separately so the operator isn't sent to fix the VM when the jump host is the
    # problem. (Plain substring — the old "channel .* open failed" was a regex written as
    # a substring test and never matched.)
    if "open failed" in low or "administratively prohibited" in low:
        if "administratively prohibited" in low:
            return "the jump host refused to forward to the target (its firewall/policy blocked port 22)"
        return "the jump host couldn't reach the target (wrong VM address, or the jump host isn't on the VM's network)"
    if "connection closed by unknown" in low:
        # No target host in the message → the failure was on the JUMP hop itself
        # (its ProxyCommand died), typically because the jump host doesn't trust
        # SLEP's key. Only say "target" when there's no bastion in play.
        return ("couldn't get through the jump host — it may not trust SLEP's key yet "
                "(run “Prepare jump host”), or its address/login is wrong") if has_bastion else \
               "the host closed the connection before login (SSH may be off)"
    if "permission denied" in low:
        return ("reached the target, but login was refused — wrong username/password, or the key "
                "isn't installed") if has_bastion else \
               "login refused — key not installed yet, or wrong username/password"
    if "connection timed out" in low or "operation timed out" in low or "timed out" in low:
        return "no response — host down, firewalled, or wrong address"
    if "connection refused" in low:
        return "connection refused — nothing is listening on SSH (port 22)"
    if "no route to host" in low or "network is unreachable" in low:
        return "no network route to the host"
    if "could not resolve" in low or "name or service not known" in low:
        return "address didn't resolve"
    if "host key verification failed" in low:
        return "host key check failed"
    return (raw or "").strip() or "unknown error"


def _err_line(r, has_bastion: bool = False) -> str:
    """A short, human reason from a failed SSH — the raw last line translated."""
    lines = [ln for ln in (r.stderr or r.stdout or "").splitlines() if ln.strip()]
    raw = lines[-1].strip() if lines else f"ssh exited {r.returncode}"
    return _friendly_err(raw, has_bastion)


def _install_cmd(pubkey: str) -> str:
    # Append the key idempotently to the login user's authorized_keys.
    safe = pubkey.replace("'", "'\\''")
    return ("umask 077; mkdir -p ~/.ssh; touch ~/.ssh/authorized_keys; "
            f"grep -qxF '{safe}' ~/.ssh/authorized_keys || echo '{safe}' >> ~/.ssh/authorized_keys; "
            "echo SLEP_KEY_OK")


# A read-only probe run after a successful login: report who we are and whether
# cloud-init is even present on the VM. A missing/failed cloud-init is the usual
# reason a password or key baked into the image never took, so surfacing it turns
# a bare "login refused" into an actionable diagnosis.
PROBE_REMOTE = (
    "printf 'SLEP_AUTH_OK '; id -un 2>/dev/null || whoami 2>/dev/null; "
    "if command -v cloud-init >/dev/null 2>&1; then "
    "printf 'cloud-init: '; (cloud-init status 2>/dev/null | head -1 || echo '(status unavailable)'); "
    "else echo 'cloud-init: not installed'; fi"
)


def probe_cmd(bastion: str, target: str, *, keyfile: str = "", sshpass: str = "") -> list[str]:
    """Build a non-mutating SSH probe (PROBE_REMOTE) to `target` through `bastion`,
    authenticating with a key (`keyfile`) or a password (`sshpass` binary, password
    fed via the SSHPASS env by the caller)."""
    if keyfile:
        return _key_cmd(bastion, keyfile, target, PROBE_REMOTE)
    return _pw_cmd(sshpass, bastion, target, PROBE_REMOTE)


def run_on_host_cmd(host: str, remote: str):
    """argv to SSH directly TO `host` (user@host[:port]) with SLEP's managed key and
    run `remote` there — used to run diagnostics ON the hypervisor (libguestfs can't
    read a remote domain's disk over qemu+ssh, so virt-cat must run on the host).
    Returns None when there's no managed key."""
    mk = managed_key_path()
    if not mk:
        return None
    user = ""
    rest = host or ""
    if "@" in rest:
        user, rest = rest.split("@", 1)
    port = ""
    if ":" in rest:
        h, p = rest.rsplit(":", 1)
        if p.isdigit():
            rest, port = h, p
    dest = (f"{user}@" if user else "") + rest
    opts = [*_HOSTKEY, "-o", "ConnectTimeout=20", "-o", "BatchMode=yes", "-i", mk]
    if port:
        opts += ["-p", port]
    return ["ssh", *opts, dest, remote]


# Install a downloaded agent bundle on a VM: read the base64 of the zip on stdin,
# extract it (unzip, or a python3 fallback for minimal images), and run its installer
# with sudo (cloud-init VMs grant the login user NOPASSWD sudo). The agent then
# self-enrolls to the Controller baked into the bundle. Prints SLEP_AGENT_OK on success.
AGENT_INSTALL_REMOTE = (
    'set -e; d=$(mktemp -d); base64 -d > "$d/agent.zip"; cd "$d"; '
    'if command -v unzip >/dev/null 2>&1; then unzip -oq agent.zip; '
    'else python3 -c "import zipfile; zipfile.ZipFile(\'agent.zip\').extractall()"; fi; '
    'sudo bash run_agent.sh; echo SLEP_AGENT_OK'
)


# WHY DIDN'T IT ENROL? Asked on the host, not of the operator.
#
# "agent installed, but the Controller still does not list it after 120s - check
# `systemctl status sysible-agent` and its journal on the host" was true, and it
# was also the end of SLEP's help: four hosts, one sentence each, and a manual
# SSH session per host to find out which of the three possible faults it was.
# Reported as 0/4 enrolled with the guess "the web portal isn't turning on maybe
# or the agent bundle isn't" -- which is exactly the question this answers.
#
# SLEP already has the key and the jump host; it installed the bundle over this
# same channel seconds earlier. So when a host does not register, it asks that
# host three things, which separate the three faults:
#
#   unit=       the service is not running at all (install or interpreter fault)
#   controller= it is running and aimed somewhere it cannot reach, or -- the one
#               worth catching -- at the bundle's 127.0.0.1 default, which on a
#               VM is the VM
#   reach=      the address is right and nothing answers on it (routing, a
#               firewall, the Controller not listening on that interface)
#
# `sudo -n`, never a bare sudo: a prompt here would hang the run for every host.
# `set +e` throughout, because a failing probe is a FINDING and must not stop the
# ones after it.
AGENT_DIAGNOSE_REMOTE = (
    'set +e; echo SLEP_DIAG_BEGIN; '
    'echo "unit=$(systemctl is-active sysible-agent 2>&1 | head -1)"; '
    'echo "enabled=$(systemctl is-enabled sysible-agent 2>&1 | head -1)"; '
    'U=$(sudo -n sed -n "s/^SYSIBLE_CONTROLLER=//p" /opt/sysible-agent/sysible_agent.env '
    '2>/dev/null | head -1); echo "controller=$U"; '
    'if [ -n "$U" ]; then '
    '  if command -v curl >/dev/null 2>&1; then '
    '    echo "reach=$(curl -sS -k -m 8 -o /dev/null -w %{http_code} "$U" 2>&1 | tr "\n" " ")"; '
    '  elif command -v wget >/dev/null 2>&1; then '
    '    echo "reach=$(wget -q -T 8 -O /dev/null "$U" 2>&1; echo rc=$?)"; '
    '  else echo "reach=(no curl or wget on this host)"; fi; '
    'fi; '
    'echo "--- last journal lines ---"; '
    'sudo -n journalctl -u sysible-agent --no-pager -n 12 2>&1 | tail -12; '
    'echo SLEP_DIAG_END'
)


def agent_diagnose_cmd(bastion: str, target: str, keyfile: str):
    """argv to ask `target` why its agent has not registered. Same channel the
    bundle was installed over, so it needs nothing the install did not."""
    if not keyfile:
        return None
    return _key_cmd(bastion, keyfile, target, AGENT_DIAGNOSE_REMOTE)


def read_diagnosis(stdout: str) -> dict:
    """Pull {unit, enabled, controller, reach, journal} out of a probe's output.

    Returns {} when the markers are absent -- an SSH failure, or a shell that died
    before it started -- so the caller says nothing rather than reporting fields it
    never read.
    """
    text = stdout or ""
    if "SLEP_DIAG_BEGIN" not in text:
        return {}
    body = text.split("SLEP_DIAG_BEGIN", 1)[1].split("SLEP_DIAG_END", 1)[0]
    out, journal, in_journal = {}, [], False
    for line in body.splitlines():
        s = line.strip()
        if s.startswith("--- last journal"):
            in_journal = True
            continue
        if in_journal:
            if s:
                journal.append(s)
            continue
        for k in ("unit", "enabled", "controller", "reach"):
            if s.startswith(k + "="):
                out[k] = s[len(k) + 1:].strip()
                break
    if journal:
        out["journal"] = journal[-12:]
    return out


def diagnosis_sentence(d: dict) -> str:
    """One line naming the fault, or '' when the probe said nothing conclusive.

    Ordered by what has to be true first: a service that is not running cannot
    have been pointed anywhere, and an address nothing answers on is not the
    service's fault.
    """
    if not d:
        return ""
    unit = (d.get("unit") or "").strip()
    url = (d.get("controller") or "").strip()
    reach = (d.get("reach") or "").strip()
    if unit and unit != "active":
        return (f"the sysible-agent service is {unit} on this host — it was installed "
                f"but is not running, so nothing has tried to register")
    if not url:
        return ("the agent has no Controller address in "
                "/opt/sysible-agent/sysible_agent.env — the bundle did not carry one")
    if url.startswith("https://127.0.0.1") or url.startswith("http://127.0.0.1") \
            or "localhost" in url:
        return (f"the agent is pointed at {url}, which on this VM is the VM itself — "
                f"the Controller's configured address did not reach the bundle")
    if reach and not reach.strip().split(" ")[0].isdigit():
        return f"the agent cannot reach {url}: {reach}"
    if reach.strip().startswith("000"):
        return f"nothing answered at {url} from this host"
    return ""


def agent_install_cmd(bastion: str, target: str, keyfile: str):
    """argv to install SLEP's downloaded agent bundle on `target` (user@host), through
    `bastion` if set, using the given key. The base64 of the bundle zip is fed on the
    process's stdin. Returns None when there's no key to authenticate with."""
    if not keyfile:
        return None
    return _key_cmd(bastion, keyfile, target, AGENT_INSTALL_REMOTE)


def parse_probe(stdout: str) -> tuple[str, str]:
    """Pull (login_user, cloud_init_line) out of a PROBE_REMOTE stdout."""
    who, ci = "", ""
    for ln in (stdout or "").splitlines():
        s = ln.strip()
        if s.startswith("SLEP_AUTH_OK"):
            who = s[len("SLEP_AUTH_OK"):].strip()
        elif s.lower().startswith("cloud-init"):
            ci = s
    return who, ci


def _run_distribute(inventory_id: int, only: set, username: str, password: str, bastion: str):
    log = _log_path(inventory_id)
    ok_hosts, fail_hosts = [], []
    with log.open("w", buffering=1) as f:
        def emit(m):
            f.write(m if m.endswith("\n") else m + "\n"); f.flush()
        try:
            pubkey = ensure_key()
            hosts = db.list_hosts(inventory_id)
            if only:
                hosts = [h for h in hosts if h["name"] in only]
            if not hosts:
                emit("!! No hosts selected — nothing to do."); return
            emit(f"== Distributing SLEP key to {len(hosts)} host(s) as {username}"
                 + (f" via jump host {bastion}" if bastion else "") + " ==")
            emit(f"-- key: {pubkey.split()[0]} …{pubkey.split()[-1][-12:]}")
            emit("")
            sshpass = shutil.which("sshpass")
            if not sshpass:
                emit("!! sshpass is not available in this image — cannot feed the password."); return
            remote = _install_cmd(pubkey)
            env = dict(os.environ, SSHPASS=password)

            # With a jump host, install the key on the bastion FIRST (one clean
            # password hop) so the target hops can jump through it with the key —
            # a single sshpass per host, which is reliable.
            if bastion:
                emit(f"→ jump host {bastion} (preparing) …")
                try:
                    rb = subprocess.run(_pw_cmd(sshpass, "", bastion, remote),
                                        capture_output=True, text=True, timeout=60, env=env)
                    if rb.returncode == 0 and "SLEP_KEY_OK" in rb.stdout:
                        emit("   ✓ jump host ready — targets will hop through it with the key")
                    else:
                        emit(f"   ✗ jump host {bastion}: {_err_line(rb, has_bastion=False)}")
                        emit("!! Can't reach targets until the jump host accepts the key. Check the "
                             "jump host address / password and try again.")
                        return
                except subprocess.TimeoutExpired:
                    emit(f"   ✗ timed out connecting to jump host {bastion}"); return
                emit("")

            for h in hosts:
                target = f"{username}@{h['address']}"
                hop = hop_for(bastion, h["address"])
                emit(f"→ {h['name']} ({target}){' [direct — is the jump host]' if bastion and not hop else ''} …")
                cmd = _pw_cmd(sshpass, hop, target, remote)
                try:
                    r = subprocess.run(cmd, capture_output=True, text=True, timeout=60, env=env)
                except subprocess.TimeoutExpired:
                    emit(f"   ✗ timed out connecting to {h['name']}"); fail_hosts.append(h["name"]); continue
                if r.returncode == 0 and "SLEP_KEY_OK" in r.stdout:
                    emit(f"   ✓ key installed on {h['name']}"); ok_hosts.append(h["name"])
                else:
                    emit(f"   ✗ {h['name']}: {_err_line(r, has_bastion=bool(hop))}")
                    fail_hosts.append(h["name"])
            emit("")
            if ok_hosts:
                cid = db.upsert_credential(_CRED_NAME, kind="ssh", username=username,
                                           secret=_key_paths()[0].read_text())
                emit(f"== {len(ok_hosts)} succeeded, {len(fail_hosts)} failed ==")
                emit(f"Credential “{_CRED_NAME}” (id {cid}) is ready — pick it for key-based runs.")
            else:
                emit(f"== 0 succeeded, {len(fail_hosts)} failed — no credential created ==")
            # All failed through a jump host → almost always the wrong jump host:
            # the VMs are on the hypervisor's private NAT network, so ONLY the
            # hypervisor can reach them. Name the fix explicitly.
            if bastion and fail_hosts and not ok_hosts:
                emit("")
                emit("Tip: these are on a private network the jump host can't reach. For libvirt/"
                     "cloud VMs, the jump host MUST be the HYPERVISOR that runs them (it's the only "
                     "machine on their NAT network) — set the inventory's jump host to the hypervisor "
                     "(e.g. the user@host from its qemu+ssh URI), not another box on the LAN.")
        except Exception as e:  # noqa: BLE001 — surface any failure into the log
            emit(f"!! key distribution failed: {e}")
        finally:
            with _lock:
                _state[inventory_id] = {"status": "done" if ok_hosts else "failed",
                                        "ok": len(ok_hosts), "failed": len(fail_hosts)}


# ------------------------------------------------------------------ prepare a jump host
def start_prepare_bastion(inventory_id: int, bastion: str, password: str):
    """Install SLEP's key on the inventory's jump host itself (direct password
    auth), so the ProxyJump hop is key-based like the targets. `bastion` is a
    user@host spec."""
    bastion = (bastion or "").strip()
    if "@" not in bastion:
        raise ValueError("Jump host must be user@host so SLEP knows who to log in as.")
    if not password:
        raise ValueError("The jump host password is required to install the key the first time.")
    key = f"{inventory_id}-bastion"
    with _lock:
        if job_running(key):
            return
        _state[key] = {"status": "running", "started": time.time()}
    threading.Thread(target=_run_prepare_bastion, args=(key, bastion, password), daemon=True).start()


def _run_prepare_bastion(key: str, bastion: str, password: str):
    log = _log_path(key)
    ok = False
    with log.open("w", buffering=1) as f:
        def emit(m):
            f.write(m if m.endswith("\n") else m + "\n"); f.flush()
        try:
            pubkey = ensure_key()
            sshpass = shutil.which("sshpass")
            if not sshpass:
                emit("!! sshpass is not available in this image — cannot feed the password."); return
            emit(f"== Preparing jump host {bastion} ==")
            emit(f"-- installing SLEP key: {pubkey.split()[0]} …{pubkey.split()[-1][-12:]}")
            emit("")
            emit(f"→ {bastion} …")
            # Direct connection to the bastion (no ProxyJump), password → sshpass.
            cmd = _pw_cmd(sshpass, "", bastion, _install_cmd(pubkey))
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=60,
                               env=dict(os.environ, SSHPASS=password))
            if r.returncode == 0 and "SLEP_KEY_OK" in r.stdout:
                ok = True
                emit(f"   ✓ SLEP key installed on {bastion}")
                emit("")
                emit("== Jump host ready — runs and key distribution now hop through it with the key ==")
            else:
                emit(f"   ✗ {bastion}: {_err_line(r, has_bastion=False)}")
        except subprocess.TimeoutExpired:
            emit(f"   ✗ timed out connecting to {bastion}")
        except Exception as e:  # noqa: BLE001
            emit(f"!! preparing the jump host failed: {e}")
        finally:
            with _lock:
                _state[key] = {"status": "done" if ok else "failed"}


# ------------------------------------------------------------------ connection test
def _auth_for(credential):
    """Resolve a credential to an SSH auth method. Returns (kind, keyfile, env,
    cleanup): kind is 'password' or 'key'. A password credential feeds SSHPASS; a
    key credential (or the SLEP managed key when credential is None) yields an
    identity file to use with -i."""
    import tempfile
    if credential and credential.get("kind") == "ssh_password" and credential.get("secret"):
        if not shutil.which("sshpass"):
            raise RuntimeError("sshpass is not available for password auth.")
        return ("password", None, {"SSHPASS": credential["secret"]}, lambda: None)
    secret = (credential or {}).get("secret") if credential else None
    if not secret:                                   # SLEP managed key
        if not _key_paths()[0].exists():
            ensure_key()
        return ("key", str(_key_paths()[0]), {}, lambda: None)
    fd, keyfile = tempfile.mkstemp(prefix="slep-probe-")
    with os.fdopen(fd, "w") as kf:
        kf.write(secret if secret.endswith("\n") else secret + "\n")
    os.chmod(keyfile, 0o600)
    return ("key", keyfile, {}, lambda: os.unlink(keyfile))


def start_test(inventory_id: int, host_names, credential_id):
    inv = db.get_inventory(inventory_id)
    if not inv:
        raise ValueError("Inventory not found.")
    key = f"{inventory_id}-test"
    with _lock:
        if job_running(key):
            return
        _state[key] = {"status": "running", "started": time.time()}
    threading.Thread(target=_run_test, args=(key, inventory_id, set(host_names or []),
                                             credential_id, inv.get("bastion") or ""), daemon=True).start()


def _run_test(key: str, inventory_id: int, only: set, credential_id, bastion: str):
    log = _log_path(key)
    reachable, unreachable, notready = [], [], []
    cleanup = lambda: None
    with log.open("w", buffering=1) as f:
        def emit(m):
            f.write(m if m.endswith("\n") else m + "\n"); f.flush()
        try:
            credential = db.get_credential(int(credential_id), include_secret=True) if credential_id else None
            conn_user = (credential or {}).get("username") or ""
            kind, keyfile, env_extra, cleanup = _auth_for(credential)
            hosts = db.list_hosts(inventory_id)
            if only:
                hosts = [h for h in hosts if h["name"] in only]
            if not hosts:
                emit("!! No hosts selected — nothing to test."); return
            cred_label = credential["name"] if credential else "SLEP managed key"
            emit(f"== Testing SSH to {len(hosts)} host(s) with “{cred_label}”"
                 + (f" via jump host {bastion}" if bastion else "") + " ==")
            emit("")
            env = dict(os.environ, **env_extra)
            sshpass = shutil.which("sshpass")
            # One round trip answers both questions: can we get in, and can Ansible
            # run once we are in. Separating them would double the SSH cost of a
            # test whose whole job is to be cheap enough to run before every job.
            cands = interpreter_candidates()
            floor = supported_floor(cands)
            probe = _probe_script(cands)
            emit(f"-- Ansible needs Python {'.'.join(str(x) for x in floor)} or newer "
                 "on a managed host; checking what it would discover --")
            emit("")
            notready = []
            for h in hosts:
                user = conn_user or (h.get("variables") or {}).get("ansible_user") or ""
                target = (f"{user}@" if user else "") + h["address"]
                hop = hop_for(bastion, h["address"])   # direct when the target IS the jump host
                if kind == "password":
                    cmd = _pw_cmd(sshpass, hop, target, probe)
                else:
                    cmd = _key_cmd(hop, keyfile, target, probe)
                try:
                    r = subprocess.run(cmd, capture_output=True, text=True, timeout=30, env=env)
                except subprocess.TimeoutExpired:
                    emit(f"   ✗ {h['name']} ({target}) — timed out"); unreachable.append(h["name"]); continue
                if r.returncode == 0 and "SLEP_CONN_OK" in r.stdout:
                    reachable.append(h["name"])
                    verdict, said = python_verdict(*read_probe(r.stdout), floor)
                    if verdict == "ok":
                        emit(f"   ✓ {h['name']} ({target}) — reachable; {said}")
                    else:
                        # Reachable is not ready. Counted apart so the summary cannot
                        # call a host that will fail every task a success.
                        emit(f"   ⚠ {h['name']} ({target}) — reachable, but {said}")
                        notready.append(h["name"])
                else:
                    emit(f"   ✗ {h['name']} ({target}) — {_err_line(r, has_bastion=bool(hop))}")
                    unreachable.append(h["name"])
            emit("")
            emit(f"== {len(reachable)} reachable, {len(unreachable)} unreachable"
                 + (f", {len(notready)} NOT READY for Ansible" if notready else "")
                 + " ==")
            if notready:
                emit(f"   {', '.join(notready)} answer SSH but Ansible cannot run on "
                     "them — a job against this inventory will fail at Gathering Facts.")
            if unreachable and not reachable:
                if bastion:
                    emit("Tip: if the jump host reached the targets but the tunnel closed, it can't route "
                         "to them. For libvirt/cloud VMs, the jump host must be the HYPERVISOR that runs "
                         "them (only it is on their NAT network) — set the inventory's jump host to the "
                         "hypervisor (the user@host from its qemu+ssh URI).")
                else:
                    emit("Tip: if these want a password, run “Distribute SSH key” first, then test with the SLEP managed key.")
        except Exception as e:  # noqa: BLE001
            emit(f"!! connection test failed: {e}")
        finally:
            try:
                cleanup()
            except OSError:
                pass
            with _lock:
                _state[key] = {"status": "done", "ok": len(reachable),
                               "failed": len(unreachable), "notready": len(notready)}
