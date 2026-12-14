""""Variable Vault" became "Secrets", and every existing playbook still runs.

REPORTED, after a run died on {{ vault.deploy_key }} when deploy_key was a
CREDENTIAL: "The names variables and credentials are confusing."

They were. "Variable" said nothing -- everything in a playbook is a variable --
and "Vault" collided head-on with Ansible Vault, which is a different thing
entirely (ansible-vault encrypted files). Sitting next to a "Credentials" page
that also holds secrets, the pair gave no clue which one a playbook could read.

"Credentials" stays: it is what AAP, Jenkins, GitLab and Terraform Cloud all
call a connection identity, and swapping a familiar word for an invented one
would cost more than it bought. The store that reads badly is the other one, and
it is now Secrets.

THE COMPATIBILITY PROMISE THESE TESTS EXIST FOR: {{ vault.NAME }} is written
into every playbook already in the field. Values are injected under BOTH
`secrets` and `vault`, and both resolve, for good. If a later tidy-up drops
`vault`, nothing fails loudly -- playbooks simply start erroring at the task that
reads a password, which is exactly the failure mode that started all this. So
the promise is pinned here rather than left to memory.

Run: pytest tests/test_secrets_is_the_new_name_and_vault_still_works.py
"""
import pathlib
import re

import backend.db as db
import backend.vault as vault
from backend.app import _resolve_secret_ref
from backend.runners.ansible_runner import unresolved_vault_refs

SRC = pathlib.Path(__file__).resolve().parent.parent / "webgui" / "frontend" / "src"
RUNNER = (pathlib.Path(__file__).resolve().parent.parent / "backend" / "runners"
          / "ansible_runner.py").read_text(encoding="utf-8")


def test_a_run_injects_the_values_under_both_names():
    """One dict, two keys. Not two dicts that could drift apart."""
    at = RUNNER.index('json.dumps({"secrets"')
    line = RUNNER[RUNNER.rindex("\n", 0, at) + 1:RUNNER.index("\n", at)]
    assert '"secrets": _vals' in line and '"vault": _vals' in line, \
        f"the run does not inject both names from one value map: {line.strip()}"


def test_both_prefixes_resolve_a_saved_secret(client):
    client.post("/vault", json={"name": "rename_probe", "value": "p4ssw0rd"})
    assert _resolve_secret_ref("{{ secrets.rename_probe }}") == "p4ssw0rd"
    assert _resolve_secret_ref("{{ vault.rename_probe }}") == "p4ssw0rd", \
        "the OLD prefix stopped resolving -- every playbook in the field breaks"
    # The bare and $-prefixed forms the host-password fields accept, both ways.
    assert _resolve_secret_ref("secrets.rename_probe") == "p4ssw0rd"
    assert _resolve_secret_ref("vault.rename_probe") == "p4ssw0rd"
    assert _resolve_secret_ref("$vault.rename_probe") == "p4ssw0rd"


def test_a_wrong_name_still_resolves_to_nothing_under_either_prefix(client):
    # It must not fall through and bake the literal "vault.nope" into cloud-init.
    assert _resolve_secret_ref("{{ secrets.nope_not_here }}") == ""
    assert _resolve_secret_ref("{{ vault.nope_not_here }}") == ""


def test_the_missing_reference_check_reads_both_prefixes():
    assert unresolved_vault_refs("a: {{ secrets.gone }}", set()) == ["gone"]
    assert unresolved_vault_refs("a: {{ vault.gone }}", set()) == ["gone"]
    assert unresolved_vault_refs("a: {{ vault.here }}", {"here"}) == []


def test_the_console_calls_it_secrets():
    app = (SRC / "App.jsx").read_text(encoding="utf-8")
    assert "label: 'Secrets'" in app, "the sidebar does not say Secrets"
    assert "Variable Vault" not in app
    view = (SRC / "views" / "Secrets.jsx").read_text(encoding="utf-8")
    assert "<h2>Secrets</h2>" in view
    assert "Variable Vault" not in view, "the page still calls itself the old name"


def test_the_console_teaches_the_new_form():
    view = (SRC / "views" / "Secrets.jsx").read_text(encoding="utf-8")
    assert "{{ secrets.NAME }}" in view, "the page does not show how to read a secret"
    # The per-row hint has to match, or someone copies a form the page disowns.
    assert "'{{ secrets.' + s.name + ' }}'" in view


def test_the_palette_blocks_use_the_new_form():
    snips = (SRC / "ansibleSnippets.js").read_text(encoding="utf-8")
    assert "{{ secrets." in snips
    assert "{{ vault." not in snips, \
        "a shipped block still teaches the old prefix"
    assert "Variable Vault" not in snips


def test_the_password_fields_advertise_the_new_form():
    # Infrastructure and Hypervisors accept a secret reference in a password box;
    # a label saying vault.NAME after the rename sends people to a page that no
    # longer exists by that name.
    for f in ("Infrastructure.jsx", "Hypervisors.jsx"):
        txt = (SRC / "views" / f).read_text(encoding="utf-8")
        assert "vault.NAME" not in txt, f"{f} still advertises vault.NAME"


def test_no_credential_kind_is_called_vault():
    # The schema comment claimed one for years; naming a credential kind "vault"
    # is the same collision in a different place.
    sch = (pathlib.Path(__file__).resolve().parent.parent / "backend"
           / "db.py").read_text(encoding="utf-8")
    at = sch.index("CREATE TABLE IF NOT EXISTS credentials")
    block = sch[at:at + 1200]
    kinds = re.search(r"kind TEXT NOT NULL DEFAULT 'ssh',\s*--\s*(.+)", block)
    assert kinds, "the kind comment is gone"
    assert "vault" not in kinds.group(1), \
        f"a credential kind is called vault again: {kinds.group(1)}"
