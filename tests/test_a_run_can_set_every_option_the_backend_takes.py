"""An option the run endpoint accepts has to be reachable from the run dialog.

Found while auditing the palette after "make sure that all fields make sense for
ansible and whatever is missing is taken care of".

build_options() translates the set AAP puts on a job template -- --limit,
--start-at-task, --tags, --skip-tags, --check, --diff, --force-handlers, -v --
and validates each one. POST /runs has read all of them from the body for just
as long. But the ad-hoc Run dialog only ever sent two, limit and start_at_task,
so the other five were reachable only by saving a job template:

  - A `tags` building block exists in the palette, teaching an operator to tag
    their tasks. Having tagged them, there was no way to select a tag for an
    ordinary run.
  - --check is the dry run. A playbook could not be rehearsed from the console
    at all, which is the one control you want before touching a fleet.
  - --force-handlers matters more than it looks: a handler runs at the END of a
    play, so a playbook that fails after notifying one leaves the service
    un-restarted, and the re-run does not notify again because the task is
    already in the desired state.

This is the same shape as the interpreter that could not be set for a plain
playbook run: the backend was ready, the field was missing, and nothing said so.
So it is checked rather than remembered -- an option added to the endpoint from
now on fails here until the dialog can send it.

Run: pytest tests/test_a_run_can_set_every_option_the_backend_takes.py
"""
import pathlib
import re

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]
APP = ROOT / "backend" / "app.py"
IDE = ROOT / "frontend_ide" if False else ROOT / "webgui" / "frontend" / "src" / "views" / "Ide.jsx"
RUNNER = ROOT / "backend" / "runners" / "ansible_runner.py"

# Options that belong to another engine or are set elsewhere in the dialog, so
# their absence from the Ansible options block is correct rather than a gap.
NOT_RUN_DIALOG = {
    "tool",            # terraform/tofu picker, shown for the terraform engine
    "project_id", "kind", "target", "inventory_id", "credential_id",
    "extra_vars", "become_password", "name", "playbooks", "steps",
}


def _run_endpoint_body_keys():
    """Keys POST /runs reads out of the request body."""
    src = APP.read_text()
    i = src.index('@app.post("/runs")')
    # To the next route decorator: the endpoint and the helpers it inlines.
    j = src.find("\n@app.", i + 10)
    seg = src[i:j if j > 0 else len(src)]
    return set(re.findall(r'body\.get\("([a-z_]+)"', seg))


# The contract, pinned. Extraction was tried first and is too clever by half:
# build_options reads tags and skip_tags through a loop variable
# (`for key, flag in (("tags", "--tags"), ...)`), so a scan for opts.get("...")
# reported both as dropped. A pinned list says what the dialog owes, and the
# drift test below fails when the runner grows an option that is not on it.
OPTIONS = {
    "limit": "--limit",
    "start_at_task": "--start-at-task",
    "tags": "--tags",
    "skip_tags": "--skip-tags",
    "check": "--check",
    "diff": "--diff",
    "force_handlers": "--force-handlers",
    "verbosity": "-v",
    "idempotence": None,       # not a flag: a second pass after the first run
    "forks": "--forks",
    # Not a flag: it goes out as `-e ansible_python_interpreter=...`, because an
    # extra var is the only place that outranks the inventory -- which is what
    # makes it a run-level override instead of a fourth competing setting.
    "python_interpreter": None,
}


def _options_build_options_understands():
    """Every option name build_options mentions, however it reads it."""
    src = RUNNER.read_text()
    i = src.index("def build_options(")
    j = src.index("\ndef ", i + 10)
    seg = src[i:j]
    named = set(re.findall(r'opts\.get\("([a-z_]+)"', seg))
    # ...plus the ones paired with their flag in a loop tuple.
    named |= set(re.findall(r'\("([a-z_]+)",\s*"--[a-z-]+"\)', seg))
    return named


def _run_dialog_payload_keys():
    """Keys the RunModal sends in its POST body."""
    src = IDE.read_text()
    i = src.index("export function RunModal")
    j = src.index("\n// Run several steps", i)
    seg = src[i:j]
    k = seg.index("api('runs'")
    return set(re.findall(r"^\s*([a-z_]+):", seg[k:k + 1200], re.M))


def test_build_options_and_the_endpoint_agree():
    """A guard on the guard: if the endpoint stops forwarding something
    build_options understands, the flag silently stops working."""
    missing = _options_build_options_understands() - _run_endpoint_body_keys()
    assert not missing, (
        "build_options turns these into ansible-playbook flags, but POST /runs "
        f"never reads them from the body, so nothing can set them: {sorted(missing)}")


def test_the_runner_has_not_grown_an_option_nobody_listed():
    """Drift, in the direction that matters: a new option in build_options is
    invisible until something sends it, so it has to be added to OPTIONS -- and
    then the parametrised test above demands a field for it."""
    unlisted = sorted(_options_build_options_understands() - set(OPTIONS))
    assert not unlisted, (
        "build_options understands options that nothing in this test knows "
        f"about, so nothing proves they are reachable: {unlisted}")


def test_the_run_dialog_can_send_every_ansible_option():
    """THE GAP. The dialog sent two of ten."""
    want = set(OPTIONS)
    got = _run_dialog_payload_keys()
    missing = sorted(w for w in want - got if w not in NOT_RUN_DIALOG)
    assert not missing, (
        "the Run dialog cannot set these, although POST /runs accepts them and "
        "build_options turns them into flags -- they are reachable only by "
        f"saving a job template: {missing}")


@pytest.mark.parametrize("opt,flag", sorted(OPTIONS.items(), key=lambda kv: kv[0]))
def test_each_option_is_wired_end_to_end(opt, flag):
    """Named individually so a failure says which control went missing rather
    than printing a set."""
    assert opt in _options_build_options_understands(), f"build_options dropped {opt}"
    assert opt in _run_endpoint_body_keys(), f"POST /runs no longer reads {opt}"
    assert opt in _run_dialog_payload_keys(), f"the Run dialog cannot send {opt}"
    if flag:
        assert flag in RUNNER.read_text(), f"{flag} is not produced anywhere"


def test_the_dialog_offers_the_dry_run_in_words_a_person_recognises():
    """--check is the control people look for before touching a fleet, and
    "check mode" is Ansible's word for it, not theirs."""
    src = IDE.read_text()
    i = src.index("export function RunModal")
    seg = src[i:src.index("\n// Run several steps", i)]
    assert "Dry run" in seg, (
        "the dry-run checkbox is not labelled as a dry run, so the one control "
        "worth finding is spelled only as --check")


# "0" is deliberately NOT here. The dialog sends Number('') || 0 for an empty
# box, so zero has to mean "do not pass the flag" -- treating it as an error
# would refuse the default state of the field. Covered below instead.
@pytest.mark.parametrize("bad", ["-1", "101", "abc", "5.5"])
def test_forks_refuses_a_value_that_would_fail_mid_run(bad):
    """Every fork is a process and an SSH connection on the CONTROL node, so an
    unbounded value does not fail cleanly -- it dies partway through with
    resource errors that read like the targets' fault. Refuse it before the run
    starts, where the message can say what is wrong."""
    from backend.runners.ansible_runner import build_options
    argv, notes, err = build_options({"forks": bad})
    assert err, f"forks={bad!r} was accepted"
    assert argv == [] and notes == [], "a refused option still produced argv"


@pytest.mark.parametrize("good,expect", [(1, "1"), (20, "20"), (100, "100")])
def test_forks_passes_a_sane_value_through(good, expect):
    from backend.runners.ansible_runner import build_options
    argv, notes, err = build_options({"forks": good})
    assert not err, err
    assert argv == ["--forks", expect], argv
    assert any("at a time" in n for n in notes), notes


def test_an_unset_forks_is_not_turned_into_zero():
    """Empty means 'the step did not say', not 'pass zero' -- `--forks 0` is not
    a thing. build_options reports only what the step asked for, so it stays out
    of argv here.

    IT DOES NOT MEAN ANSIBLE'S 5 SURVIVES. The runner fills that silence with
    FORKS_DEFAULT when it assembles the command (see the test below): 5 is a
    number from an era of far smaller fleets, and at a hundred VMs it is twenty
    waves. This test used to assert the 5, in the same file as a runner comment
    calling it "a 1970s-polite number on a fleet"."""
    from backend.runners.ansible_runner import build_options
    for empty in (None, "", 0, "0"):
        argv, _, err = build_options({"forks": empty})
        assert not err and "--forks" not in argv, (empty, argv, err)


def test_a_run_that_says_nothing_about_forks_still_gets_a_fleet_sized_one():
    """The default is applied where the command is built, so build_options stays
    a faithful report of the step and every exact-argv test keeps working."""
    import re
    from backend.runners import ansible_runner as ar
    src = open(ar.__file__.replace(".pyc", ".py")).read()
    i = src.index("opt_argv, opt_notes, opt_err = build_options(opts)")
    j = src.index("for note in opt_notes:", i)
    assert 'if "--forks" not in opt_argv' in src[i:j], src[i:j]
    assert "FORKS_DEFAULT" in src[i:j]
    assert ar.FORKS_DEFAULT > 5, "that is ansible's own default, which is the thing being fixed"
    assert ar.FORKS_DEFAULT <= ar.FORKS_MAX
