"""systemd 258's OSC 3008 context markers stay out of Ansible's data stream.

Every task against arch-1 logged:

    [WARNING]: Module invocation had junk after the JSON data:
    ]3008;end=7a563bf35b304526badfc4d9c1b71f77\\

That is OSC 3008, systemd's TTY context signalling, introduced in systemd 258
(NEWS, "CHANGES WITH 258"): contexts are generated "whenever PAM TTY sessions
start or end". pam_systemd writes it with

    loop_write(STDOUT_FILENO, osc, SIZE_MAX);

-- directly to fd 1, not to a terminal device. For `ssh host cmd` fd 1 is the
channel carrying the module's stdout, so the session-CLOSE marker arrives right
after the module's JSON. Hence "junk AFTER the JSON data", on every task.

It appeared on Arch alone because Arch ships systemd 258 and Rocky 9 / Leap 15.6
do not. That is not an Arch quirk to wait out; it is where every distro is going.

open_osc_context() has exactly two early-outs and pam_systemd has no option to
disable it (parse_argv knows only debug= and the session class/type):

    if (streq_ptr(e, "dumb"))              return PAM_SUCCESS;
    if (!isatty_safe(STDOUT_FILENO))       return PAM_SUCCESS;

The second explains why this only bites under `become`: ansible forces a pty
(ssh -tt) for privilege escalation, so stdout is a tty and that guard passes.
The first is the lever, and ssh forwards TERM whenever it allocates a pty -- so
setting it on our side reaches the guest's PAM stack and stops the sequence at
its source, with no file edited on any VM, nothing to re-apply after a systemd
update, and correct behaviour on hosts SLEP did not build.
"""
import ast
import re
from pathlib import Path

import pytest

RUNNER = Path(__file__).resolve().parents[1] / "backend" / "runners" / "ansible_runner.py"


def _code() -> str:
    """Source with comments and docstrings removed.

    This file's whole subject is a long explanatory comment. Matching TERM or
    "dumb" anywhere in the raw source would pass against that prose while the
    environment stayed untouched -- which is the exact failure mode several
    tests in this suite have already had.
    """
    src = RUNNER.read_text(encoding="utf-8")
    tree = ast.parse(src)
    spans = []
    for node in ast.walk(tree):
        body = getattr(node, "body", None)
        if isinstance(body, list) and body and isinstance(body[0], ast.Expr) \
                and isinstance(body[0].value, ast.Constant) and isinstance(body[0].value.value, str):
            spans.append((body[0].lineno, body[0].end_lineno))
    lines = src.split("\n")
    for a, b in spans:
        for i in range(a - 1, min(b, len(lines))):
            lines[i] = ""
    out = [re.sub(r"(?<!['\"])#.*$", "", l) for l in lines]
    return "\n".join(out)


def test_term_is_forced_to_dumb_for_the_run():
    code = _code()
    assert re.search(r'env\[\s*["\']TERM["\']\s*\]\s*=\s*["\']dumb["\']', code), \
        "the ansible run does not set TERM=dumb, so pam_systemd will emit OSC 3008"


def test_term_is_not_merely_a_default():
    """setdefault would be a no-op whenever the container already exports a TERM --
    and the inherited value is precisely what produced the junk."""
    code = _code()
    assert not re.search(r'setdefault\(\s*["\']TERM["\']', code), \
        "TERM is set with setdefault, which does nothing when one is inherited"


def test_the_log_keeps_its_colour():
    """TERM=dumb would normally dull ansible's own output too. ANSIBLE_FORCE_COLOR
    makes it colour regardless, so the fix must not be shipped without it."""
    code = _code()
    assert "ANSIBLE_FORCE_COLOR" in code, \
        "TERM=dumb without ANSIBLE_FORCE_COLOR leaves the run log monochrome"


def test_the_fix_is_in_the_environment_not_a_guest_edit():
    """A per-VM workaround (masking a unit, editing pam.d, deleting a profile
    script) would need re-applying after every systemd update and would do nothing
    for a hypervisor or VM SLEP did not build. Guard against someone 'improving'
    this into the first-boot script later."""
    from backend import infra
    ci = infra._cloudinit("sysible", ["ssh-ed25519 AAAATEST k@h"])
    for bad in ("osc-context", "pam_systemd", "OSC 3008", "3008"):
        assert bad not in ci, \
            f"the first-boot script now tries to disable OSC 3008 ({bad!r}); " \
            "TERM=dumb in the runner already covers every host, built by SLEP or not"
