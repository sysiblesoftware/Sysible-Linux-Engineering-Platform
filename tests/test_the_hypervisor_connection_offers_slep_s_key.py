"""virsh gets SLEP's managed key, and never asks for a password.

THE BUG THIS LOCKS DOWN. Every ssh call this backend makes itself passes
`-i <managed key>` and `BatchMode=yes`. virsh and the libvirt terraform provider
do not use those calls -- libvirt spawns its OWN ssh -- and nothing told it about
either. Quoting libvirt's own uri.html for the `ssh` transport:

  keyfile -- "The name of the private key file to use to authentication to the
             remote machine. If this option is not used the default keys are used."
  no_tty  -- "If set to a non-zero value, this stops ssh from asking for a password
             if it cannot log in to the remote machine automatically."

So two separate faults from one omission:

  * No `keyfile=`: libvirt offered only the default ~/.ssh identities. SLEP's
    managed key lives on the data volume (it has to survive image rebuilds), so it
    was never among them -- the hypervisor connection failed even when the key was
    correctly installed on the host. Reported as "I stopped fail2ban and got an ssh
    password prompt but slep still isn't working": clearing the ban changed nothing
    because the key was never being offered.

  * No `no_tty=1`: ssh then fell back to asking for a password, three times per
    probe (stock NumberOfPasswordPrompts), and /infra/hypervisor-networks probes
    twice per "Refresh from the host" -- six failed logins against the hypervisor's
    own fail2ban at maxretry=5. That banned the SLEP host from the machine it
    manages, twice. Reported as "I'm banned again" and "is something spamming the
    server?". It was us.

The static guards matter as much as the behaviour: there are seventeen virsh call
sites across two modules, and one left unwrapped puts the bans back for whichever
button happens to use it.
"""
import re
from pathlib import Path

import pytest

import backend.keydist as keydist

ROOT = Path(__file__).resolve().parents[1]
BACKEND = ROOT / "backend"


def _code(path: Path) -> str:
    """Source with comments and docstrings removed.

    Every assertion in this file is about CODE. Five separate tests in this suite
    have passed against an explanatory comment that merely described the behaviour
    they meant to check -- including, for hours, one that matched a comment written
    in the same commit as the test. A docstring quoting `keyfile=` is exactly the
    sort of thing that would satisfy these greps while the code did nothing.
    """
    src = path.read_text(encoding="utf-8")
    try:
        import ast
        tree = ast.parse(src)
    except SyntaxError:                       # pragma: no cover
        pytest.fail(f"{path} does not parse")
    docstrings = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            body = getattr(node, "body", None)
            if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant) \
                    and isinstance(body[0].value.value, str):
                docstrings.add(id(body[0]))
    out = []
    for line in src.split("\n"):
        out.append(re.sub(r"(?<!['\"])#.*$", "", line))
    stripped = "\n".join(out)
    # drop triple-quoted blocks wholesale -- cheaper and stricter than per-node slicing
    stripped = re.sub(r'""".*?"""', '""', stripped, flags=re.S)
    stripped = re.sub(r"'''.*?'''", "''", stripped, flags=re.S)
    return stripped


# --------------------------------------------------------------------------
# behaviour
# --------------------------------------------------------------------------
def test_a_remote_hypervisor_uri_carries_the_managed_key(monkeypatch):
    k = keydist
    monkeypatch.setattr(k, "managed_key_path", lambda: "/var/lib/slep/keydist/id_ed25519")
    out = k.libvirt_uri("qemu+ssh://sysible@172.16.100.135/system")
    assert "keyfile=/var/lib/slep/keydist/id_ed25519" in out, out
    assert "no_tty=1" in out, out


def test_a_local_hypervisor_is_left_exactly_alone(monkeypatch):
    """qemu:///system never spawns ssh, so there is nothing to authenticate."""
    k = keydist
    monkeypatch.setattr(k, "managed_key_path", lambda: "/k")
    for uri in ("qemu:///system", "qemu:///session", "qemu+unix:///system"):
        assert k.libvirt_uri(uri) == uri


def test_the_tls_and_tcp_transports_are_left_alone(monkeypatch):
    """keyfile/no_tty are ssh-transport parameters; +tls and +tcp carry neither."""
    k = keydist
    monkeypatch.setattr(k, "managed_key_path", lambda: "/k")
    for uri in ("qemu+tls://h/system", "qemu+tcp://h/system"):
        assert k.libvirt_uri(uri) == uri


def test_no_tty_is_not_sent_to_libssh(monkeypatch):
    """libvirt lists no_tty for the `ssh` transport ONLY -- libssh/libssh2 get the
    keyfile (which they do support) and nothing else. Sending a parameter a
    transport does not document is how you get an unexplained connection error."""
    k = keydist
    monkeypatch.setattr(k, "managed_key_path", lambda: "/k")
    for uri in ("qemu+libssh://u@h/system", "qemu+libssh2://u@h/system"):
        out = k.libvirt_uri(uri)
        assert "keyfile=/k" in out, out
        assert "no_tty" not in out, out


@pytest.mark.parametrize("given,kept", [
    ("qemu+ssh://u@h/system?keyfile=/my/own/key", "keyfile=/my/own/key"),
    ("qemu+ssh://u@h/system?no_tty=0", "no_tty=0"),
])
def test_an_operators_own_parameter_is_never_overridden(monkeypatch, given, kept):
    k = keydist
    monkeypatch.setattr(k, "managed_key_path", lambda: "/var/lib/slep/k")
    out = k.libvirt_uri(given)
    assert kept in out, out
    assert out.count("keyfile=") == 1, out
    assert out.count("no_tty=") == 1, out


def test_an_existing_parameter_survives(monkeypatch):
    k = keydist
    monkeypatch.setattr(k, "managed_key_path", lambda: "/k")
    out = k.libvirt_uri("qemu+ssh://u@h/system?no_verify=1")
    assert "no_verify=1" in out and "keyfile=/k" in out and "no_tty=1" in out, out


def test_no_managed_key_yet_is_not_an_invented_path(monkeypatch):
    """Before the key is generated, keyfile= must be absent rather than empty: a
    `keyfile=` pointing nowhere is an ssh error instead of a fall-through."""
    k = keydist
    monkeypatch.setattr(k, "managed_key_path", lambda: "")
    out = k.libvirt_uri("qemu+ssh://u@h/system")
    assert "keyfile" not in out, out
    assert "no_tty=1" in out, out


def test_a_key_that_exists_only_in_its_credential_is_restored(monkeypatch):
    """data/ssh/ is not guaranteed to persist, and keydist exists to survive that:
    the key is backed up to a DB credential and ensure_key() restores THE SAME one.
    If libvirt_uri only consulted the on-disk path it would omit keyfile= in exactly
    that case and fall back to the default identities -- the original bug, reached by
    a different road."""
    calls = []
    paths = iter(["", "/var/lib/slep/keydist/id_ed25519"])
    monkeypatch.setattr(keydist, "managed_key_path", lambda: next(paths))
    monkeypatch.setattr(keydist, "ensure_key", lambda: calls.append(1) or "ssh-ed25519 AAA")
    out = keydist.libvirt_uri("qemu+ssh://u@h/system")
    assert calls, "ensure_key() was never tried, so a restorable key stays unused"
    assert "keyfile=/var/lib/slep/keydist/id_ed25519" in out, out


def test_a_missing_ssh_keygen_does_not_break_the_probe(monkeypatch):
    """ensure_key() raises when ssh-keygen is absent from the image. A read-only
    hypervisor probe must still return its own error, not a 500 from here."""
    def boom():
        raise RuntimeError("ssh-keygen is not available in this image.")
    monkeypatch.setattr(keydist, "managed_key_path", lambda: "")
    monkeypatch.setattr(keydist, "ensure_key", boom)
    out = keydist.libvirt_uri("qemu+ssh://u@h/system")
    assert "keyfile" not in out, out
    assert "no_tty=1" in out, out


def test_the_key_path_stays_readable(monkeypatch):
    """A %2Fvar%2Flib path in a connection error is unreadable to the operator who
    has to act on it. '/' is legal unescaped in a query component."""
    k = keydist
    monkeypatch.setattr(k, "managed_key_path", lambda: "/var/lib/slep/keydist/id_ed25519")
    assert "%2F" not in k.libvirt_uri("qemu+ssh://u@h/system")


def test_a_malformed_uri_is_handed_back_untouched(monkeypatch):
    """Validation belongs to _validate_libvirt_uri. This helper must not raise on
    the way to it, or a bad address becomes a 500 instead of a 400."""
    k = keydist
    monkeypatch.setattr(k, "managed_key_path", lambda: "/k")
    for bad in ("", "   ", "not a uri", "qemu+ssh://[::1/system"):
        k.libvirt_uri(bad)          # must not raise


# --------------------------------------------------------------------------
# the parameters we add must still pass our own validator
# --------------------------------------------------------------------------
def test_the_parameters_we_add_are_not_on_our_own_deny_list():
    """_LIBVIRT_URI_DENY_PARAMS exists because command=/netcat=/proxy= can run an
    arbitrary binary. keyfile and no_tty cannot, and are the two SLEP itself sets --
    adding either to that set would make SLEP reject its own URI."""
    src = _code(BACKEND / "app.py")
    m = re.search(r"_LIBVIRT_URI_DENY_PARAMS\s*=\s*\{([^}]*)\}", src)
    assert m, "deny list not found"
    deny = {x.strip().strip("\"'") for x in m.group(1).split(",") if x.strip()}
    assert "keyfile" not in deny and "no_tty" not in deny, deny
    assert {"command", "netcat", "proxy"} <= deny, deny


# --------------------------------------------------------------------------
# static guards: every call site, no exceptions
# --------------------------------------------------------------------------
@pytest.mark.parametrize("rel", ["app.py", "runners/terraform_runner.py"])
def test_every_virsh_call_goes_through_the_helper(rel):
    src = _code(BACKEND / rel)
    sites = [m.start() for m in re.finditer(r'\["virsh",\s*"-c",', src)]
    assert sites, f"no virsh call sites found in {rel} -- did the shape change?"
    bad = [src[i:i + 90].replace("\n", " ") for i in sites
           if not re.match(r'\["virsh",\s*"-c",\s*keydist\.libvirt_uri\(', src[i:])]
    assert not bad, f"{rel}: virsh invoked with a raw URI:\n" + "\n".join(bad)


def test_the_default_libvirt_uri_env_var_is_wrapped_too():
    """libvirt_acceleration passes the URI by environment as well as on argv; an
    unwrapped one there is the same three password prompts by another door."""
    src = _code(BACKEND / "runners/terraform_runner.py")
    for m in re.finditer(r'"LIBVIRT_DEFAULT_URI":\s*([^,}\n]+)', src):
        assert "keydist.libvirt_uri(" in m.group(1), m.group(0)


def test_the_terraform_provider_gets_the_authenticated_uri():
    """The provider makes its own libvirt connection, so a green "Test this host"
    with a failing apply is the exact shape of the original bug."""
    src = _code(BACKEND / "runners/terraform_runner.py")
    assert 'env["TF_VAR_uri"] = ' in src, "TF_VAR_uri is never set"
    assert "keydist.libvirt_uri(" in src


def test_the_provider_uri_is_not_redacted_from_the_run_log():
    """extra_vars values are all masked in the run log. The connection URI is the
    one line an operator needs when an apply cannot reach the hypervisor, so it
    goes in the environment instead -- not into extra_vars."""
    src = _code(BACKEND / "runners/terraform_runner.py")
    assert not re.search(r'extra_vars\[\s*["\']uri["\']\s*\]\s*=', src), \
        "the authenticated URI was put into extra_vars, which redacts it"


def test_nothing_still_claims_git_ssh_command_sets_batchmode():
    """There was a `env["GIT_SSH_COMMAND"] = ...  # no-op guard` in
    infra_test_hypervisor under a comment promising "BatchMode makes ssh fail fast
    instead of hanging for input". GIT_SSH_COMMAND is read by git and by nothing
    else, so that promise was kept nowhere and ssh prompted for a password."""
    src = _code(BACKEND / "app.py")
    assert "GIT_SSH_COMMAND" not in src, \
        "GIT_SSH_COMMAND is back in the backend; it does nothing for virsh"
