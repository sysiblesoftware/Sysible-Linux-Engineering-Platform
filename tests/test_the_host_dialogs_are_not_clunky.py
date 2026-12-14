"""The hypervisor dialogs, as asked for.

Four reports, all about the same two dialogs:

  * "the Prepare host and save changes UI doesn't really make sense and it's
    clunky" -- a "Prepare this host now" CHECKBOX and a separate "Prepare host"
    BUTTON were two affordances for one job, and the checkbox only rendered while
    ADDING, so on an edit the button was visible and permanently disabled with no
    password field anywhere to enable it.
  * "This error isn't resolving when I correct the IP" -- preparing sent only the
    hypervisor id, so the server read the address off the SAVED record. A
    corrected address in the form was not the address prepared.
  * "this menu should be a list and not so clunky" -- six chip buttons of
    different widths reflowed into ragged rows, with every explanation hidden in
    a title= attribute.
  * "preparing the host should show some kind of progress bar, terminal or logs
    or something" -- a blocking call that showed nothing for up to fifteen
    minutes, which is indistinguishable from a hang.

And one more, about a third place: "this should list the hypervisors" -- the
Build-infrastructure panel made every project re-type the host, user, password,
URI, network and pool that the Hypervisors page already holds.
"""
import json
import re
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parents[1] / "webgui" / "frontend" / "src"
VIEW = (SRC / "views" / "Hypervisors.jsx").read_text(encoding="utf-8")
INFRA = (SRC / "views" / "Infrastructure.jsx").read_text(encoding="utf-8")


def _code(src: str) -> str:
    """The source with its comments removed.

    These files explain themselves at length, and those notes QUOTE the old UI --
    "Prepare this host now" is named in the comment recording why it went away. An
    absence check against the raw text therefore passes or fails on prose rather
    than on what renders, which is the same mistake as asserting a function is
    called because its name appears in a comment above the call. Only the leading
    `//` form is stripped, so a `qemu+ssh://` inside a string survives.
    """
    out = re.sub(r"/\*.*?\*/", "", src, flags=re.S)
    return "\n".join(l for l in out.split("\n") if not l.lstrip().startswith("//"))


CODE = _code(VIEW)
INFRA_CODE = _code(INFRA)


# ---- one job per dialog -----------------------------------------------------

@pytest.mark.parametrize("gone", ["Prepare this host now", "prepPw", "prepRes",
                                  "'Prepare host'"])
def test_the_add_dialog_no_longer_prepares(gone):
    assert gone not in CODE, (
        f"{gone!r} is still in the dialog. Saving a record and preparing a host are "
        "different jobs, and keeping both here is what put a dead button on the "
        "edit form and prepared a stale address")


def test_saving_says_when_the_host_is_not_a_hypervisor_yet():
    """Preparing moved out of this dialog, which must NOT go back to recording a
    connection to something that cannot run a VM and saying nothing about it --
    the reason the in-dialog prepare was added in the first place."""
    assert "savedNote" in VIEW, "nothing is said after a save"
    assert "Make this a hypervisor" in VIEW, (
        "the save does not point anywhere, so a new host just looks finished")


# ---- a list, not chips -------------------------------------------------------

def test_every_action_carries_its_own_description():
    assert VIEW.count("desc:") >= 6, (
        "the actions have no descriptions of their own, so the explanations are "
        "back in title= attributes nobody reads")
    assert "title={title}" not in CODE


def test_the_actions_that_change_the_host_say_so():
    """SAID ONCE, OVER THE GROUP, instead of in every description.

    This counted the phrase "CHANGES THIS HOST" inside the per-action text,
    which is where the warning used to live. The actions are now split under two
    headings -- "Checks — these change nothing" and "Changes this host" -- so
    every card repeated what the heading above it had just said: four "Changes
    nothing." and two "CHANGES THIS HOST." in a screen whose complaint was that
    it looked bloated.

    The requirement is unchanged and is what is checked: a destructive action
    must not read like a read-only check. It is the grouping that carries it."""
    assert "Changes this host" in VIEW, \
        "there is no heading telling the operator which actions change the host"
    assert "change nothing" in VIEW, \
        "there is no heading marking the read-only checks as read-only"
    # ...and the split has to be driven by the data, not by hand-sorted markup,
    # or a new action lands in whichever group it was typed into.
    assert "a.writes === writes" in VIEW, (
        "the two groups are not built from each action's own `writes` flag, so "
        "a new action can be filed under the wrong heading")


def test_the_list_includes_testing_and_preparing():
    assert "infra/hypervisor-check" in VIEW, "Test this host is not in the menu"
    assert "infra/hypervisor-provision-stream" in VIEW, (
        "preparing still uses the blocking endpoint, so it cannot show progress")


# ---- progress ----------------------------------------------------------------

def test_preparing_shows_a_live_log():
    for needed in ("getReader()", "TextDecoder", "liveSteps", "logRef"):
        assert needed in VIEW, (
            f"{needed!r} is missing, so the output is not read as it arrives")


def test_the_log_follows_the_newest_line():
    assert "scrollTop = el.scrollHeight" in VIEW, (
        "the log does not scroll, so the step being worked on is the one off the "
        "bottom edge")


# ---- the third place ----------------------------------------------------------

def test_build_infrastructure_lists_the_saved_hypervisors():
    assert "Saved hypervisors" in INFRA and "optgroup" in INFRA, (
        "the connection selector does not offer the hosts already recorded")
    assert "saved:" in INFRA, "there is no saved-hypervisor mode to select"


def test_choosing_a_saved_host_fills_its_network_and_pool():
    """Leaving them at 'default' is how a spec ends up pointing at a network the
    host calls something else, which is the commonest apply blocker there is."""
    assert "set('network', rec.network)" in INFRA
    assert "set('pool', rec.pool)" in INFRA


def test_the_saved_record_owns_its_uri():
    assert "return rec ? (rec.uri || '') : ''" in INFRA, (
        "the URI is re-derived here instead of taken from the record, so this "
        "panel can quietly disagree with the rest of the platform")


# ---- the stream itself ---------------------------------------------------------

def test_the_stream_resolves_step_labels_server_side(client, monkeypatch):
    """A copy of the label table in JavaScript is a second source of truth that
    drifts the first time a step is added."""
    import backend.app as A
    monkeypatch.setattr(A, "_stream_on_hypervisor", lambda *a, **k: iter([
        "SYSIBLE_STEP|os|ok|debian\n",
        "Reading package lists...\n",
        "SYSIBLE_STEP|packages|failed|no network\n",
    ]))
    with client.stream("POST", "/infra/hypervisor-provision-stream",
                       json={"host": "10.0.0.5", "user": "root", "password": "x"}) as r:
        assert r.status_code == 200, r.read()[:300]
        events = [json.loads(l) for l in r.iter_lines() if l.strip()]
    steps = [e for e in events if e["type"] == "step"]
    assert [s["step"] for s in steps] == ["os", "packages"]
    assert steps[0]["label"] == "Identify the distribution", steps[0]
    assert steps[1]["label"] == "Install KVM and libvirt", steps[1]
    logs = [e for e in events if e["type"] == "log"]
    assert any("Reading package lists" in e["text"] for e in logs), (
        "ordinary output is dropped instead of becoming the log")
    end = [e for e in events if e["type"] == "end"]
    assert len(end) == 1 and end[0]["ok"] is False
    assert "Install KVM and libvirt" in end[0]["output"]


def test_a_stream_that_reports_nothing_is_not_called_success(client, monkeypatch):
    """`up -d --build` reporting success over a host that did nothing is the exact
    class of lie this codebase keeps having to undo."""
    import backend.app as A
    monkeypatch.setattr(A, "_stream_on_hypervisor",
                        lambda *a, **k: iter(["ssh: connect to host 10.0.0.5: timed out\n"]))
    with client.stream("POST", "/infra/hypervisor-provision-stream",
                       json={"host": "10.0.0.5", "user": "root", "password": "x"}) as r:
        events = [json.loads(l) for l in r.iter_lines() if l.strip()]
    end = [e for e in events if e["type"] == "end"][0]
    assert end["ok"] is False, "a host that reported no steps was called prepared"
    assert "no steps" in end["output"].lower(), end["output"]


# ---------------------------------------------------------------------------
# THE LIST HAS TO BE REACHABLE, AND THE REMEDY HAS TO BE ON SCREEN
# ---------------------------------------------------------------------------

def test_the_action_list_is_not_squeezed_by_the_modal():
    """Reported as "I can't scroll through this menu", with the list sliced
    through the middle of a row.

    The modal is `card modal col`, and .col is display:flex, so every child is a
    flex item with the default flex-shrink: 1. Against .modal's max-height:88vh
    the browser SHRANK the list rather than overflowing, and the overflow:hidden
    that rounds its corners hid the remainder -- no scrollbar anywhere, because
    after shrinking the modal's own content fitted.

    Measured in Chromium at 560x620 with six rows, .modal's real stylesheet:

        without flex-shrink: 0   list 315px tall, 401px of content, 86px hidden,
                                 modal not scrollable, last row unreachable
        with    flex-shrink: 0   list 403px, nothing hidden, modal scrollable
    """
    # CODE, not VIEW: the comment above the fix quotes "flexShrink: 0", so counting
    # occurrences in the raw text passed with the property removed from the list and
    # only the explanation left behind. Caught by reverting the fix to check the
    # test could see it -- the fourth check today to match prose instead of code.
    manage = CODE[CODE.index("function HypervisorActions"):]
    # THE CAUSE IS GONE, so the guard moved to the cause.
    #
    # The list was sliced through the middle of a row with no scrollbar because
    # it was a flex child of `card modal col` against max-height:88vh, and the
    # overflow:hidden that rounds the modal's corners hid the remainder.
    # flexShrink: 0 was the fix FOR THAT CONTAINER.
    #
    # The actions are not in a modal any more -- they are on the host's own card,
    # in a page that scrolls ("it's not intuitive for the user to click manage to
    # see those options"), so nothing caps their height and nothing can clip
    # them. Putting them back inside a Modal would bring the whole fault back,
    # flexShrink or not, so that is what is pinned.
    assert "<Modal" not in manage, (
        "the host actions are inside a Modal again. That is what sliced the list "
        "through the middle of a row with no scrollbar -- a tall list as a flex "
        "child of a max-height:88vh container, clipped by the overflow:hidden "
        "that rounds its corners")


def test_the_key_install_control_exists_for_a_saved_host():
    """The failure text says, in as many words, to use "Install key with password"
    above. That button was inside `mode === 'remote'`, so for a saved host it was
    not rendered at all and the advice pointed at nothing."""
    assert "mode === 'remote' || !!(savedHv && savedHv.host)" in INFRA, (
        "the credential controls are still remote-only, so a saved host whose key "
        "was refused has no way to install one")
    assert "setHost((rec.host || '').trim())" in INFRA, (
        "choosing a saved host does not set the SSH target, so the install-key "
        "button acts on whatever was last typed into the manual boxes")


def test_the_host_and_user_boxes_stay_manual():
    """A saved record owns its address. Editing it here would quietly disagree
    with the record the rest of the platform uses."""
    i = INFRA.index("mode === 'remote' || !!(savedHv && savedHv.host)")
    block = INFRA[i:i + 1200]
    assert "{mode === 'remote' && (" in block, (
        "the host and SSH user boxes render for a saved host too, so the record "
        "and this form can disagree about the address")


def test_the_selector_puts_the_machines_before_the_methods():
    """"this menu doesn't make sense": it opened with two ways of CONNECTING and
    then listed actual machines, leaving the reader to work out which was which."""
    opts = INFRA[INFRA.index("<select value={mode}"):]
    opts = opts[:opts.index("</select>")]
    assert opts.index("Saved hypervisors") < opts.index('value="local"'), (
        "the connection methods still come before the saved machines")
    assert "Not saved here" in opts or "Connect to" in opts, (
        "the two methods are not grouped as methods, so they read as more hosts")


def test_reopening_a_spec_shows_the_saved_host_it_uses():
    """The mode is derived from the stored URI at first render, before the records
    have loaded, so it could only land on local/remote -- and a project built on a
    saved hypervisor reopened as "A host by address" with the fields filled in."""
    assert "h.uri === (values.uri || '')" in INFRA, (
        "nothing matches the spec's URI against the saved records, so a saved "
        "host is forgotten the moment the dialog is reopened")


def test_the_summary_does_not_contradict_the_controls_under_it():
    """It used to say to change the address, test it and repair its storage from
    Manage, directly above a Test button, an editable URI and Load from host."""
    i = INFRA.index("{savedHv && (")
    block = INFRA[i:i + 1400]
    assert "Change the address" not in block, (
        "the summary still sends the operator elsewhere for something this panel "
        "offers two lines below")
    assert "this project" in block, (
        "it does not say which settings belong to the project rather than the host")


# ---------------------------------------------------------------------------
# THE ONE PASSWORD THE EDIT SCREEN EVER NEEDS
# ---------------------------------------------------------------------------
# Observed on the Edit dialog: "on this screen there's no password".
#
# It was true and it mattered. "Refresh from the host" reaches libvirt over
# qemu+ssh, and /infra/hypervisor-networks runs virsh against that URI -- which
# authenticates with SLEP's managed KEY alone; there is no password path in it.
# So a host that has not been given the key refuses with
#
#     Permission denied (publickey,password)
#
# and the screen rendered that as a faint note with nothing to do about it, while
# the text two lines above promised a password would be asked for "only when one
# is genuinely needed". This is the same dead end as the Build-infrastructure
# panel naming a button that was not on screen.

def test_the_edit_screen_can_install_the_key_when_it_is_refused():
    form = VIEW[VIEW.index("function HypervisorForm"):VIEW.index("const ACTIONS")]
    assert "infra/install-hypervisor-key" in form, (
        "a host that refuses SLEP's key still cannot be given one from here, so "
        "'Refresh from the host' has no way to ever succeed")
    assert "setKeyFix('')" in form, (
        "the offer is never withdrawn, so it stays on screen after it worked")


def test_it_asks_only_once_the_host_has_refused():
    """The note under the URI promises a password is asked for only when one is
    genuinely needed. A field standing there permanently would break that."""
    form = VIEW[VIEW.index("function HypervisorForm"):VIEW.index("const ACTIONS")]
    assert "{keyFix && mode === 'remote' && !!host.trim() && (" in form, (
        "the password block is not gated on an actual refusal from a real remote "
        "host, so it is either always there or there for the local machine")


def test_only_a_credential_refusal_is_offered_a_key():
    """An offer to install a key in answer to "network is unreachable" is noise.
    Checked against the messages these hosts really produce:

        Permission denied (publickey,password).                      -> offer
        Cannot recv data: Permission denied, please try again.        -> offer
        connect to host 172.16.100.138 port 22: Connection refused    -> no
        Could not resolve hostname 172..16.100.138                    -> no
        Cannot recv data: Connection reset by peer                    -> no
        Host key verification failed.                                 -> no
    """
    import re as _re
    m = _re.search(r"const _isAuthRefusal = \(s\) => /([^/]+)/i", VIEW)
    assert m, "nothing distinguishes a credential refusal from any other failure"
    pat = _re.compile(m.group(1), _re.I)
    for msg in ("sysible@10.0.0.5: Permission denied (publickey,password).",
                "error: Cannot recv data: Permission denied, please try again."):
        assert pat.search(msg), f"a real refusal is not recognised: {msg!r}"
    for msg in ("ssh: connect to host 10.0.0.5 port 22: Connection refused",
                "ssh: Could not resolve hostname 10..0.0.5: Name or service not known",
                "error: Cannot recv data: Connection reset by peer",
                "Host key verification failed.",
                "net-list failed"):
        assert not pat.search(msg), f"a non-credential failure offers a key: {msg!r}"


def test_the_refresh_is_retried_once_the_key_is_in():
    """Installing the key fixes the very thing that just failed; making the
    operator press Refresh again to discover that is the same question twice."""
    form = VIEW[VIEW.index("function HypervisorForm"):VIEW.index("const ACTIONS")]
    i = form.index("infra/install-hypervisor-key")
    assert "await listNetsPools()" in form[i:i + 900], (
        "the key is installed and nothing re-asks the host, so the screen still "
        "shows the refusal that is no longer true")


def test_a_malformed_address_is_flagged_at_the_field():
    """"172..16.100.138" saved cleanly -- the empty-label rule had been added to
    the SSH-action validator only, so the RECORD could still hold an address no
    action could ever use, and the operator met it later as "Could not resolve
    hostname". Then, reasonably, they went looking for a password.

    The server is the one that decides; this is so the operator is told at the
    field instead of after pressing Save."""
    assert "const hostProblem = (h) =>" in INFRA or "const hostProblem = (h) =>" in VIEW, (
        "nothing checks the address as it is typed")
    assert "s.includes('..')" in VIEW, (
        "a doubled dot is not caught in the form, so the first sign of it is an "
        "ssh error against a saved record")
    # THE WARNING MUST BE RENDERED, not merely computable. Asserting the helper
    # exists passed with the block deleted from the JSX -- caught by reverting it.
    assert "{hostProblem(host) && (" in CODE, (
        "the check exists but nothing renders it, so the field stays silent")
    assert "disabled={!!saving || !name.trim() || !uri || !!hostProblem(host)}" in VIEW, (
        "Save is still offered for an address the server will refuse")


def test_the_corrected_address_is_offered():
    assert "const suggestHost = (h) =>" in VIEW, "the typo is named but not fixable in one click"
    i = VIEW.index("const suggestHost")
    body = VIEW[i:i + 400]
    assert "replace(/\\.{2,}/g, '.')" in body, "a doubled dot is not collapsed"
    assert "hostProblem(s) ? '' : s" in body, (
        "a suggestion is offered without checking it is itself usable, so the "
        "form can propose a fix the server would refuse")


def test_ipv6_is_not_caught_by_the_doubled_dot_rule():
    """IPv6 separates with ':' and '::'. A rule aimed at '..' must leave it be."""
    i = VIEW.index("const hostProblem")
    body = VIEW[i:i + 700]
    assert "[0-9A-Fa-f:]+" in body, (
        "bracketed IPv6 is not short-circuited, so the numeric-address branch may "
        "reject a valid [fe80::1]")
