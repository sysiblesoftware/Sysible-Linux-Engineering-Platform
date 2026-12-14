"""A playbook that reads a vault secret the vault does not have says so up front.

REPORTED as run #107: nine tasks ok, five real changes made on suse-1, then task
ten died with

    Error while resolving value for 'password': object of type 'dict' has no
    attribute 'deploy_key'

which is Jinja's phrasing for "that key is not in the dict". It never says "there
is no vault secret named deploy_key", and the task carried `no_log: true`, so
every host's own line came back censored -- the only useful words in the entire
run were in the task-level error, and they were about dict attributes.

SLEP has both halves before it launches: the playbook text, and the secret names
db.all_secret_ciphertexts returns for the project's org. Comparing them is free,
and it moves the news from task ten to the header -- before anything has been
changed on any machine.

A WARNING, NOT A REFUSAL, and deliberately under-eager. A false positive here
blocks a working playbook, which is worse than the error it saves, so the bracket
form, computed names and anything with a `default(` fallback are all left alone.
Several tests below exist to pin that under-eagerness in place, so a later
"improvement" that makes the check stricter has to break them on purpose.

Note the thing that made the original error so hard to read is NOT a bug:
`no_log` on a password task is correct, and censoring the per-host output is what
it is for. The fix is to say it earlier, not to log more.

Run: pytest tests/test_a_missing_secret_is_named_before_the_run.py
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from backend.runners.ansible_runner import (   # noqa: E402
    unresolved_vault_refs, vault_warning,
)

# Exactly what run #107 ran, as the log quoted it back -- comment lines included,
# because the comment mentions the vault and must not report itself.
REPORTED = """    - name: Set a user's password
      ansible.builtin.user:
        name: deploy
        # deploy_password is a secret you add under Variable Vault; SLEP injects
        # every vault entry into the run as vault.<name>. Never put the password
        # itself in the playbook -- the file is in git, the vault is not.
        password: "{{ vault.deploy_key | password_hash('sha512', 65534 | random(seed=inventory_hostname) | string, rounds=5001) }}"
        update_password: always
      become: true
      no_log: true
"""


def test_the_reported_run_is_caught():
    # The vault held deploy_password; the playbook asked for deploy_key.
    assert unresolved_vault_refs(REPORTED, {"deploy_password"}) == ["deploy_key"]


def test_nothing_is_said_once_the_secret_exists():
    assert unresolved_vault_refs(REPORTED, {"deploy_key"}) == []


def test_an_empty_vault_still_names_what_is_missing():
    # The run writes no vault file at all when the org has no secrets, so `vault`
    # is undefined rather than an empty dict -- a different error, same cause.
    assert unresolved_vault_refs(REPORTED, set()) == ["deploy_key"]


def test_every_missing_name_is_listed_once_and_sorted():
    text = "a: {{ vault.zeta }} b: {{ vault.alpha }} c: {{ vault.zeta }}"
    assert unresolved_vault_refs(text, set()) == ["alpha", "zeta"]


def test_a_comment_about_the_vault_does_not_report_itself():
    # The snippet shipped in the Ansible palette documents `vault.<name>` in its
    # own comments. Without this the palette's own help would raise a warning.
    assert unresolved_vault_refs("        # password: {{ vault.example }}", set()) == []
    assert unresolved_vault_refs("  # see vault.whatever", set()) == []


def test_an_explicit_fallback_is_left_alone():
    # `default()` is the author saying absence is fine. Warning about it would be
    # warning about working code.
    assert unresolved_vault_refs("x: \"{{ vault.maybe | default('') }}\"", set()) == []
    # Anywhere in the filter chain, not just immediately after.
    assert unresolved_vault_refs(
        "x: \"{{ vault.maybe | trim | default('') }}\"", set()) == []


def test_the_bracket_form_is_left_alone():
    """Under-eager ON PURPOSE -- do not "fix" this without reading the docstring.

    vault['x'] and vault[var] can carry a computed name, and a name this check
    cannot resolve is not a name it may call missing.
    """
    assert unresolved_vault_refs("x: \"{{ vault['dyn'] }}\"", set()) == []
    assert unresolved_vault_refs("x: \"{{ vault[which] }}\"", set()) == []


def test_an_unreadable_or_empty_playbook_says_nothing():
    assert unresolved_vault_refs("", set()) == []
    assert unresolved_vault_refs(None, set()) == []
    assert unresolved_vault_refs("- hosts: all\n  tasks: []\n", set()) == []


def test_a_bare_word_vault_is_not_a_reference():
    # "vault" in prose, a task named after it, a var called vaulted_thing.
    assert unresolved_vault_refs("- name: unseal the vault\n", set()) == []
    assert unresolved_vault_refs("x: \"{{ vaulted_thing }}\"", set()) == []


def test_the_runner_warns_in_the_header_rather_than_refusing():
    """The check has to be WIRED, and wired as a warning.

    A pure function nothing calls is the same as no check -- and a refusal here
    would break playbooks that resolve their names in ways this cannot read.
    """
    src = open(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                            "backend", "runners", "ansible_runner.py"),
               encoding="utf-8").read()
    assert "unresolved_vault_refs(" in src.split("def unresolved_vault_refs", 1)[1], \
        "unresolved_vault_refs is defined but never called"
    at = src.index("if _missing:")
    block = src[at:at + 700]
    assert "vault_warning(" in block, "the header does not emit the warning"
    assert "emit(" in block, "the note is built and never printed"
    # It must NOT abort: no raise, no status change, no early return in the block.
    for stop in ("raise ", "set_run_status", "return"):
        assert stop not in block, (
            f"the warning block contains {stop!r} -- this is a warning, not a refusal")


def test_the_warning_names_the_credential_confusion():
    """The actual cause, and the sentence that would have ended it on sight.

    deploy_key existed -- as a CREDENTIAL. SLEP keeps two stores and the sidebar
    offers both: Credentials are SSH identities for reaching a machine, Variable
    Vault holds values a playbook reads, and only the vault is injected as
    vault.<name>. The reporter's screenshot of Credentials, with deploy_key
    sitting in it, is what a run log should not have made them go and find.
    """
    msg = vault_warning(["deploy_key"], {"deploy_password"},
                        ["SLEP managed key", "deploy_key"])
    assert "CREDENTIAL" in msg, f"the message does not say it is a credential: {msg}"
    assert "two different stores" in msg
    assert "not a password" in msg, \
        "it does not say an SSH key cannot serve as a password"


def test_an_unrelated_typo_is_not_called_a_credential():
    # Only cry "credential" when the name really is one; otherwise the hint is
    # noise on a plain misspelling.
    msg = vault_warning(["deploy_passwrd"], {"deploy_password"}, ["deploy_key"])
    assert "CREDENTIAL" not in msg, f"a typo was blamed on credentials: {msg}"
    assert "deploy_password" in msg, "the real name is not offered"


def test_the_warning_lists_what_the_vault_does_have():
    """"deploy_key is missing" is half an answer; the other half is the real name.

    The operator cannot see the vault from a run log, and the reported case was a
    wrong name rather than a missing secret.
    """
    msg = vault_warning(["nope"], {"deploy_password", "api_token"}, [])
    assert "api_token" in msg and "deploy_password" in msg, msg


def test_an_empty_vault_is_distinguished_from_a_wrong_name():
    assert "empty" in vault_warning(["nope"], set(), [])
    assert "empty" not in vault_warning(["nope"], {"something"}, [])


def test_no_warning_when_every_name_resolves():
    assert vault_warning([], {"deploy_password"}, ["deploy_key"]) == ""
