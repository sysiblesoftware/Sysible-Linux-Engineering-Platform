"""A secret whose name cannot be written in a playbook is a secret nobody can use.

ASKED, with the dialog open on a name containing a space: "does this name have to
be underscored if it's two or more words". It does. `{{ vault.sudo password }}`
is not an expression -- it is `vault.sudo` followed by a stray word -- and every
reference resolver in the backend matches [A-Za-z0-9_.-]+, so a name with a space
cannot be reached from a playbook, from cloud-init, or from the hypervisor
password field.

The backend already refused it. What it could not do is stop the FORM endorsing
the mistake first: the preview rendered "{{ vault.sudo password }}" in the same
confident mono as a valid one, and the only correction arrived as a 400 after
pressing Save. A form that shows you a broken reference and calls it the answer
is worse than one that says nothing.

The rule is now in two places, so this pins them together.
"""
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
APP = (ROOT / "backend" / "app.py").read_text(encoding="utf-8")
VIEW = (ROOT / "webgui" / "frontend" / "src" / "views" / "Secrets.jsx").read_text(encoding="utf-8")

SERVER_RE = r"^[A-Za-z_][A-Za-z0-9_]*$"


def test_the_server_still_enforces_the_rule():
    assert SERVER_RE.replace("^", r"^").replace("$", r"$") in APP or \
        re.search(r'r"\^\[A-Za-z_\]\[A-Za-z0-9_\]\*\$"', APP), (
            "the vault endpoint no longer validates the secret name, so an "
            "unreferenceable one can be stored")


def test_the_client_rule_is_the_same_rule():
    """Two spellings of one rule drift. If the form is laxer the operator gets a
    400 after pressing Save; if it is stricter they cannot save a name the
    platform would have accepted."""
    m = re.search(r"const VAR_RE = /([^/]+)/", VIEW)
    assert m, "the form has no name rule at all"
    assert m.group(1) == SERVER_RE, (
        f"the form checks {m.group(1)!r} and the server checks {SERVER_RE!r}")


def test_the_form_says_the_rule_where_the_name_is_typed():
    assert "sudo_password" in VIEW and "sudo password" in VIEW, (
        "the helper does not contrast the spelling that works with the one that "
        "does not, which is exactly what was asked about")
    assert "not starting with a digit" in VIEW, "the leading-digit rule is unstated"


def test_an_unusable_name_is_not_shown_as_a_working_reference():
    assert "cannot be referenced from a playbook" in VIEW, (
        "an invalid name still renders as {{ vault.<name> }}, which tells the "
        "operator it will work")
    # The valid-looking preview must be gated on the name passing the rule.
    assert "{ok ? (" in VIEW, "the preview is not conditional on the name being valid"


def test_save_is_held_until_the_name_can_work():
    assert "disabled={!ok || !value}" in VIEW, (
        "Save is still offered for a name the server will refuse")


@pytest.mark.parametrize("typed,expected", [
    ("sudo password", "sudo_password"),
    ("db-password", "db_password"),
    ("  spaced  out ", "spaced_out"),
    ("2fa key", "v_2fa_key"),
    ("AWS Secret Key", "AWS_Secret_Key"),
])
def test_the_suggestion_is_one_the_server_would_accept(typed, expected):
    """Checked against the same transformation the form applies. Every non-empty
    suggestion must itself satisfy the rule, or the form offers a fix that fails."""
    out = re.sub(r"^(?=\d)", "v_",
                 re.sub(r"^_+|_+$", "",
                        re.sub(r"[^A-Za-z0-9_]+", "_", typed.strip())))
    assert out == expected, f"{typed!r} -> {out!r}, expected {expected!r}"
    assert re.match(SERVER_RE, out), f"the suggestion {out!r} would still be refused"


@pytest.mark.parametrize("typed", ["___", "...", "   "])
def test_a_name_with_nothing_to_keep_offers_no_suggestion(typed):
    """Better to say nothing than to offer an empty name as the fix."""
    out = re.sub(r"^_+|_+$", "", re.sub(r"[^A-Za-z0-9_]+", "_", typed.strip()))
    assert out == "", f"{typed!r} -> {out!r}, which would be offered as a name"
    assert "suggestion && (" in VIEW, "an empty suggestion would still be rendered"
