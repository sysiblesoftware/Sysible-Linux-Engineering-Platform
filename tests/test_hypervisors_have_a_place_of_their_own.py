"""Hypervisors were reachable only from inside a per-project wizard.

REPORTED, in as many words: "I don't see a hypervisor option on SLEP."

They were right. Managing a KVM host meant: open Infrastructure, create or edit
a project, choose the libvirt provider, then choose "Remote KVM host over SSH"
-- and only on that last branch did the buttons that install libvirt, repair the
storage permissions and explain a VM that never got an address appear. Nothing
in the rail said hypervisors existed, and every project re-typed the same host,
user and URI by hand.

A hypervisor is a HOST, not a property of one project. So it lives in the rail
beside Jump Hosts and Controllers, which are the same kind of thing: something
out on the network that SLEP reaches into.

One property is load-bearing and easy to lose later: NO SSH PASSWORD IS SAVED.
The managed key is the way in, and a password is typed at the moment it is
needed. A saved hypervisor is a convenience for typing, not a credential store
for operator-chosen hosts.
"""
import re
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parents[1]
SRC = HERE / "webgui" / "frontend" / "src"
VIEW = SRC / "views" / "Hypervisors.jsx"
APP = SRC / "App.jsx"


def _code(src: str) -> str:
    """The view with its comments removed.

    These files explain themselves at length and those notes QUOTE the UI they
    describe -- including labels that have since been removed. An assertion
    against the raw text therefore passes or fails on prose. That has now bitten
    this file twice, so anything checking for the ABSENCE of a control, or the
    position of one, goes through here."""
    import re as _re
    out = _re.sub(r"/\*.*?\*/", "", src, flags=_re.S)
    return "\n".join(l for l in out.split("\n") if not l.lstrip().startswith("//"))


@pytest.fixture(scope="module")
def view():
    return VIEW.read_text(encoding="utf-8")


@pytest.fixture(scope="module")
def app():
    return APP.read_text(encoding="utf-8")


# ------------------------------------------------------------ it is reachable

def test_the_rail_has_a_hypervisors_entry(app):
    """The whole report was that nothing named them."""
    assert re.search(r"\{\s*key:\s*'hypervisors'", app), "no rail entry"
    assert "label: 'Hypervisors'" in app


def test_it_sits_under_reach_with_the_other_remote_things(app):
    """Grouping is the difference between "a menu item exists" and "I would have
    looked there". Controllers, Credentials and Jump Hosts are all things SLEP
    reaches into; a hypervisor is another."""
    keys = re.findall(r"\{\s*key:\s*'(\w+)'.*?\}", app, re.S)
    assert "hypervisors" in keys, keys
    assert "jumphosts" in keys
    assert abs(keys.index("hypervisors") - keys.index("jumphosts")) == 1, (
        "Hypervisors is not next to Jump Hosts: %s" % keys)
    # and nothing between them re-opens a group heading
    between = app[app.index("key: 'jumphosts'"):app.index("key: 'hypervisors'")]
    assert "group:" not in between, between


def test_the_view_is_imported_and_routed(app):
    """A rail entry with no route renders an empty pane."""
    assert "import Hypervisors from './views/Hypervisors.jsx'" in app
    assert "view === 'hypervisors' ? <Hypervisors />" in app


def test_its_icon_exists(app):
    """NavIcon renders ICONS[name]; a missing key is a silently blank square."""
    assert re.search(r"^\s*hypervisor:\s*<", app, re.M), "no 'hypervisor' icon"


def test_the_icon_avoids_the_font_block_that_drew_as_tofu(app):
    """Same rule as every other glyph here: nothing from Miscellaneous Technical."""
    line = next(l for l in app.splitlines() if re.match(r"\s*hypervisor:\s*<", l))
    assert not any(0x2300 <= ord(c) <= 0x23FF for c in line), line


# ------------------------------------------------- it does the host-level jobs

@pytest.mark.parametrize("route", [
    "infra/hypervisor-provision",
    "infra/hypervisor-permissions",
    "infra/hypervisor-why-no-ip",
    "infra/hypervisor-fix-permissions",
])
def test_every_host_action_is_offered_here(view, route):
    """The point of the page. If an action still only exists inside the project
    wizard, the operator still has to go and find it there."""
    assert route in view, route


def test_the_actions_name_the_saved_hypervisor_instead_of_retyping_it(view):
    """The whole reason to save one. hypervisor_id is resolved server-side, which
    is also what applies the organization guard to it."""
    assert "hypervisor_id: hv.id" in view, (
        "the actions do not pass the saved hypervisor, so the host must be typed again")


def test_changing_a_host_needs_more_than_reading_it(view):
    """Reporting what is wrong is for anyone who can see the page; installing
    packages and changing file ownership on someone's host is not."""
    assert "canWrite()" in view
    m = re.search(r"ACTIONS\.filter\(\(a\) => ([^)]+)\)", view)
    assert m, "the action list is not filtered by write access"


def test_the_destructive_action_is_marked_as_such(view):
    """The read-only checks and the ones that change the host must not look alike.

    The list grew a Test action and preparing moved into it, so it is now two that
    write and four that do not; the entries became objects when each gained its
    own description, so this reads `writes:` rather than a tuple position."""
    writes = re.findall(r"writes: (true|false)", view)
    assert writes.count("true") == 2, writes
    assert writes.count("false") == 4, writes
    # The filter now also splits the list into "changes nothing" and "changes
    # this host", so the write gate is one clause of a longer expression. The
    # gate is what this test is about, not how the list is grouped.
    assert "writable || !a.writes" in view, (
        "the destructive actions are no longer gated on write access")
    # SAID ONCE, OVER THE GROUP. This counted "CHANGES THIS HOST" inside the
    # per-action descriptions. The actions are now rendered under two headings
    # built from this very flag, so each description repeating it was the screen
    # saying the same thing twice -- six times over, on a screen whose complaint
    # was that it looked bloated. What must hold is that the two kinds do not
    # read alike, and the heading is what makes that true now.
    assert "Changes this host" in view and "change nothing" in view, (
        "the actions are no longer split into a group that changes the host and "
        "a group that does not, so a destructive action reads like a check")
    assert "a.writes === writes" in view, (
        "the grouping is not driven by each action's own `writes` flag, so a new "
        "action can be filed under the wrong heading by hand")


def _button(form, label):
    """The whole <button ...> element whose text is `label`.

    Found by locating the label and scanning BACK to the nearest "<button" --
    not by taking N characters before it. A fixed window has broken these tests
    twice already: once at +400 chars when two lines were added, and once at
    -2600 when the handler grew."""
    i = form.index(label)
    start = form.rindex("<button", 0, i)
    return form[start:i + len(label)]


def test_no_password_is_ever_saved(view):
    """A saved hypervisor must not become a store of SSH passwords to hosts an
    operator chose: the ROW holds a reference, never a password.

    This used to require the dialog to say "No password is stored". That
    sentence stopped being true when the field began accepting a typed password
    and filing it under Secrets -- which is what its operator asked for:

        "This says optional but requires a secret name. Plaintext password
         should be able to be used"

    A test that pins a sentence which is no longer true is worse than no test,
    so this pins the property and the honesty of the wording instead. A password
    IS stored now; it is stored where passwords go, and the hypervisor keeps
    only its name.
    """
    form = view[view.index("function HypervisorForm"):view.index("const ACTIONS")]
    assert "Secrets" in form, \
        "the dialog never says where a typed password actually goes"
    assert "No password is kept on the hypervisor itself" in form, \
        "the dialog does not say what is true of the hypervisor record"
    assert "No password is stored." not in form, \
        "the dialog still claims nothing is stored, which is no longer true"
    # The save payload, wherever the save lives. Anchored on the payload itself
    # rather than on the shape of the call after it: the POST/PATCH decision moved
    # from `hv` to `savedId` when a second click stopped re-adding the host.
    saved = form[form.index("const body = {"):]
    saved = saved[:saved.index("setSaving('saving')")]
    assert "password" not in saved, "the save payload carries a password: " + saved


def test_the_form_refuses_to_assemble_a_uri_with_no_host(view):
    """qemu+ssh://user@/system is unparseable; libvirt falls back to its default
    and the operator gets "connect to host localhost port 22: Connection refused",
    which names neither the real problem nor the empty field."""
    assert "host.trim() ?" in view, "the URI is assembled without checking the host"
    # Anchored on the SAVE button by its label. Its className is conditional now
    # (ghost once the host is saved), so matching className="primary sm" finds
    # Prepare instead -- which legitimately has no URI guard, because it cannot be
    # reached until a save has already happened.
    form = view[view.index("function HypervisorForm"):view.index("const ACTIONS")]
    save = _button(form, "'Save changes'")
    cond = re.findall(r"disabled=\{([^}]*)\}", save)
    assert cond, "Save has no disabled condition at all"
    assert "!uri" in cond[-1], (
        "Save is not disabled when no URI could be assembled: %r" % cond[-1])


def test_forgetting_one_says_what_it_does_not_do(view):
    """"Delete" next to a hypervisor reads as "destroy my VMs". It removes a row
    here and nothing else, and a project keeps working because its URI lives in
    its own variables.tf."""
    assert "Forget" in view
    assert "Nothing on the host is touched" in view


def test_the_placeholder_is_an_example_not_a_value(view):
    """A bare dotted-quad reads as a real address because of its shape. Caught by
    the existing guard when this file was written; pinned here so the next edit
    does not put one back."""
    for ph in re.findall(r'placeholder="([^"]*)"', view):
        assert not re.fullmatch(r"\s*\d{1,3}(\.\d{1,3}){3}\s*", ph), ph


# ------------------------------------------------------------ the backend half

def test_the_backend_serves_what_the_view_calls():
    from backend import app as backend_app
    paths = {getattr(r, "path", "") for r in backend_app.app.routes}
    for route in ("/hypervisors", "/hypervisors/{hid}"):
        assert route in paths, "%s is called from the view but not served" % route


def test_saving_and_changing_one_needs_an_operator():
    import inspect
    from backend import app as backend_app
    src = inspect.getsource(backend_app)
    for fn in ("def hypervisors_create", "def hypervisors_update", "def hypervisors_delete"):
        sig = src[src.index(fn):src.index(fn) + 300]
        assert "require_operator" in sig, "%s is not operator-guarded" % fn
    listing = src[src.index("def hypervisors_list"):src.index("def hypervisors_list") + 300]
    assert "current_user" in listing, "reading the list should not need an operator"


def test_one_organizations_hypervisor_cannot_be_driven_by_another():
    """hypervisor_id is resolved server-side precisely so the org guard applies.
    Trusting the id would let a saved host be borrowed across organizations."""
    import inspect
    from backend import app as backend_app
    src = inspect.getsource(backend_app)
    body = src[src.index("def _hypervisor_ssh_target"):]
    body = body[:body.index("\ndef ")]
    assert "hypervisor_id" in body, "the shared validator does not resolve a saved hypervisor"
    assert "_guard_object_org" in body, "a saved hypervisor is used without an org check"


# ---------------------------------------------- preparing while adding a host

def test_a_new_host_is_not_left_looking_finished(view):
    """The concern that put preparing in this dialog, kept after it left.

    Recording a connection to something that is not a hypervisor yet, and saying
    nothing about it, is the actual failure -- not the absence of a button. So a
    saved new remote host now says what is still missing and where to do it."""
    form = view[view.index("function HypervisorForm"):view.index("const ACTIONS")]
    assert "setSavedNote" in form, "saving says nothing at all"
    assert "Make this a hypervisor" in form, (
        "the note does not point at the thing that is still undone")
    assert "infra/hypervisor-provision" not in form, (
        "the Add dialog provisions again — preparing acts on the SAVED record, so "
        "doing it from the form prepares an address the operator may have just "
        "corrected")


def test_a_failed_prepare_cannot_destroy_the_record(view):
    """A host added but not prepared is a real state worth keeping, so a failed
    prepare must not read as a failed add or discard what was saved.

    Now structural: preparing happens in Manage, which opens only on a saved host
    and never writes a hypervisor record at all."""
    manage = view[view.index("function HypervisorActions"):]
    assert "api('hypervisors'" not in manage and "method: 'POST', json: body" not in manage, (
        "Manage writes hypervisor records, so a failed action there can damage one")
    assert "catch (e)" in manage, "a failed action is not caught"
    assert "Preparing the host failed: " in manage, (
        "the failure is swallowed rather than shown as a failed prepare")


def test_a_second_save_updates_instead_of_adding_another_host(view):
    """The dialog stays open after a prepare so the step list can be read. The
    POST/PATCH decision used to look at `hv` alone, which is null for an Add -- so
    every further click added another record: "it's registering the hypervisor
    every time I click Save + prepare"."""
    form = view[view.index("function HypervisorForm"):view.index("const ACTIONS")]
    assert "savedId" in form, "nothing remembers the record this dialog created"
    assert "if (savedId) await api('hypervisors/' + savedId" in form, (
        "the save still decides POST vs PATCH without consulting what it just "
        "created, so a second click adds a duplicate host"
    )
    assert "setSavedId(created.id)" in form, \
        "the id of the created host is never remembered"


def test_preparing_needs_a_saved_host_and_a_password(view):
    """Preparing acts on a hypervisor_id and installs packages as root.

    The id half is structural now -- Manage is reachable only from a row in the
    list -- so what is left to check is that it is not offered with no password,
    which cannot install anything."""
    manage = view[view.index("function HypervisorActions"):]
    assert "hypervisor_id: hv.id" in manage, (
        "the actions do not identify the host they act on")
    assert "needsPw(a) && !pw.trim()" in manage, (
        "an SSH action is offered with no password, so its only outcome is a "
        "refusal from the host")


def test_the_result_of_preparing_is_shown_rather_than_dismissed(view):
    """Which step did what, and which one stopped, is the whole value of a
    step-by-step provisioner. It must survive the run finishing."""
    assert "keepOpen" in view, (
        "the Add dialog closes as soon as the record is written")
    manage = view[view.index("function HypervisorActions"):]
    assert "liveSteps" in manage and "st.status === 'failed'" in view, (
        "the steps are not rendered")
    assert "'Finished. '" in manage, (
        "the pane does not survive the run, so the output vanishes with the spinner")


def test_the_ssh_jobs_are_only_offered_where_they_can_work(view):
    """They run over SSH, so a record for THIS machine (qemu:///system, no host)
    has nothing for them to reach -- the server refuses them with "A host is
    required" and every outcome is that error. The old dialog gated its prepare
    on mode === 'remote'; moving the action to Manage must not drop the guard."""
    manage = view[view.index("function HypervisorActions"):]
    assert "const local = !hv.host" in manage, (
        "Manage does not know whether this record is the local machine")
    assert "(local && overSsh(a))" in manage, (
        "the SSH jobs are offered for a local record, where they cannot run")
    assert "do not apply to it" in manage, (
        "nothing says why they are unavailable, so it reads as a broken dialog")


def test_a_viewer_is_told_why_there_is_no_add_button(view):
    """Reported as "I don't see the 'create' function for creating hypervisors".

    The button is behind canWrite(); the empty state said "Add one" regardless,
    so a read-only session was instructed to use a control that was not on the
    page and nothing said why. A role check that fails quietly reads as a missing
    feature."""
    # The host list is a grid of cards now, not a <table>; the empty state is
    # still the branch before it.
    empty = view[view.index("rows.length === 0"):view.index("{rows.map((h) => {")]
    assert "cannot add one" in empty, \
        "the empty state still tells every reader to add one, button or not"
    assert "getRole()" in empty, \
        "it does not say which role the session actually has, so there is nothing to act on"


# --------------------------------------- choosing what the host actually has

def test_the_network_and_pool_can_be_chosen_not_just_typed(view):
    """Reported, with a screenshot of the Add dialog: "I can't select network or
    storage without the creation function".

    /infra/hypervisor-networks already returned {networks, pools}, each entry
    {name, active}, and its own docstring says it exists "so the wizard can offer
    what ACTUALLY exists as dropdowns". Only the project wizard ever called it.
    This form asked for free text, so the two commonest apply blockers -- naming a
    network the host calls something else, and naming one that is defined but
    inactive -- were as easy to create here as they ever were."""
    form = view[view.index("function HypervisorForm"):view.index("const ACTIONS")]
    assert "infra/hypervisor-networks" in form, \
        "the Add form still never asks the host what it has"
    # THE INTENT, not one spelling of it. This matched "<select value={network}"
    # literally, and broke the moment the value gained the membership guard that
    # stops a select painting a name the form does not hold (a controlled select
    # whose value is absent from its options renders the FIRST one, which is how
    # "homelab" on screen came to be saved as "default"). The dropdown is what
    # this test is about; how its value is computed is not.
    for field, listname in (("network", "nets"), ("pool", "pools")):
        assert re.search(r"<select value=\{[^}]*\b%s\b[^}]*\}" % field, form), \
            f"the {field} answers are fetched but never offered as a choice"
        assert f"{listname}.map(" in form, \
            f"the {field} dropdown is not built from what the host reported"


def test_an_inactive_network_is_labelled_rather_than_silently_offered(view):
    """A defined-but-inactive network is the failure that looks like a typo: the
    name is right and the apply still fails."""
    form = view[view.index("function HypervisorForm"):view.index("const ACTIONS")]
    assert "(inactive)" in form, "an inactive network is offered as though it were usable"


def test_typing_the_name_still_works_when_the_host_cannot_be_asked(view):
    """virsh may not be installed on the SLEP host, and a host that has not been
    prepared yet has nothing to list. Replacing the field with an empty dropdown
    would make this form unusable in exactly the case it is most needed."""
    form = view[view.index("function HypervisorForm"):view.index("const ACTIONS")]
    assert "nets.length ?" in form and "pools.length ?" in form, \
        "the text inputs were replaced outright rather than kept as the fallback"


def test_the_port_cannot_be_a_word(view):
    """Seen in a real Add dialog: "sysible" in Port, assembling
    qemu+ssh://sysible@sysibleserver:sysible/system -- which libvirt cannot parse.
    Worse, the SAVED record took Number(port) || 22, so the stored port and the
    stored URI disagreed about the same host."""
    form = view[view.index("function HypervisorForm"):view.index("const ACTIONS")]
    assert re.search(r"setPort\(e\.target\.value\.replace\(/\[\^0-9\]/g", form), \
        "the Port field still accepts anything that can be typed"


def test_an_unprepared_host_is_not_asked_for_what_it_has_not_got(view):
    """Reported, with a screenshot of the dialog and the error it produced:
    "You have to prepare the host before you can list the network and storage.
    Why would this button make any sense".

    Preparing is what CREATES the default network and pool, so asking an
    unprepared host to list them can only ever answer "failed to connect to the
    hypervisor ... Permission denied". The fix then was to put the prepare step
    above the listing button. Preparing has since left this dialog entirely, so
    ordering is no longer the thing to check: what has to be true is that the
    screen SAYS an unprepared host has nothing to list, and points at where
    preparing is done.

    THIS TEST WAS PASSING ON A COMMENT. It looked for the literal "Prepare this
    host now", and when the checkbox was removed the note recording WHY it was
    removed still quoted that label -- so the assertion went on comparing
    positions of prose. It only surfaced when unrelated text shifted the offsets
    and the comparison flipped. Comments are stripped here for that reason."""
    code = _code(view)
    form = code[code.index("function HypervisorForm"):code.index("const ACTIONS")]
    assert "Prepare this host now" not in form, (
        "the prepare checkbox is back in the form; preparing a host acts on the "
        "SAVED record, so doing it from here prepares an address the operator may "
        "have just corrected")
    assert "Refresh from the host" in form, "the listing button is gone entirely"
    assert "has no network or pool to list" in form, (
        "nothing tells the operator why an unprepared host lists nothing, so the "
        "button still looks broken rather than premature")
    # Preparing moved out of this dialog and onto the host's own card, where it
    # is now a visible button rather than something behind a word that named no
    # action ("it's not intuitive for the user to click manage to see those
    # options"). The form must still SAY so -- a dialog that drops the job
    # without saying where it went is the fault this assertion exists for.
    assert "Make this a hypervisor" in form, \
        "it does not say where preparing is actually done"


def test_a_successful_prepare_reads_back_what_it_created(view):
    """Having prepared the host, the pool and network now exist. Making the
    operator go and press another button to discover whether they are really
    there is the same question again -- so a successful prepare runs the
    read-only check and reports its verdict instead of its own."""
    manage = view[view.index("function HypervisorActions"):]
    assert "if (ended && ended.ok)" in manage, (
        "a successful prepare does not read anything back")
    assert "infra/hypervisor-check" in manage.split("if (ended && ended.ok)")[1][:900], (
        "it reads something back, but not the check that confirms the pool and "
        "network are actually there")


# --- the sudo password has to reach every privileged call -------------------
#
# Recovered after a careless edit: a replacement that cut from one test's `def`
# to the next swallowed this helper and the heading above it, and the three
# tests below then failed on NameError rather than on anything about the code
# they guard. The same slip has now happened twice in this tree, both times by
# assuming nothing but tests lives between two tests.

def _provision_sh():
    """The script as it is actually SENT, not a slice of the source file.

    This used to pull it out of hypervisor.py with a non-greedy regex, which
    silently stopped working the moment PROVISION_SH was composed from parts:
    it captured only the first fragment, so every assertion below examined a
    script that stops before the packages are installed. The module already
    builds DIAGNOSE_SH and REPAIR_SH by concatenation, so the regex was living
    on borrowed time. Import the value; that is what runs on the host.
    """
    import backend.hypervisor as _h
    assert "apt-get install" in _h.PROVISION_SH, "this is not the prepare script"
    return _h.PROVISION_SH

def test_every_privileged_call_carries_the_password():
    """Reported from a real prepare, and its own step list said it:

        ok  Administrative access    sudo accepted
        X   Install KVM and libvirt   sudo: a password is required

    The script validated with `sudo -S -v`, wiped the password, then ran every
    step as `sudo -n` on the cached sudo ticket. The validate proved the password
    was right and the very next sudo refused it.

    A sudo ticket in a TTY-less, non-interactive ssh session is not something to
    build on -- its keying depends on tty_tickets, on whether a terminal exists at
    all, and on the sudo version, none of which this can check on somebody else's
    host. So the dependency is removed rather than diagnosed."""
    sh = _provision_sh()
    assert "_sudo()" in sh, "there is no helper that feeds the password to sudo"
    assert "sudo -S -p ''" in sh, "sudo is not being given the password on stdin"
    assert "SUDO='sudo -n'" not in sh, (
        "privileged steps run as `sudo -n`, which needs a cached ticket that a "
        "TTY-less ssh session may not have -- this is the reported failure"
    )
    assert "SUDO='_sudo'" in sh, "the privileged steps do not route through the helper"


def test_the_password_is_not_wiped_before_the_work_that_needs_it():
    """It used to be cleared immediately after the validate, which is exactly what
    left the later steps with nothing to authenticate with."""
    sh = _provision_sh()
    first_pkg = sh.index("apt-get install")
    wipes = [i for i, line in enumerate(sh.splitlines()) if line.strip() == "SUDOPW=''"]
    # the declaration at the top is fine; a wipe before the install is not
    before = sh[:first_pkg]
    assert before.count("\nSUDOPW=''\n") <= 1, (
        "the password is cleared before the packages are installed, so those "
        "calls have nothing to authenticate with"
    )


def test_the_password_never_reaches_argv():
    """It goes in on stdin so it is not visible in `ps` on the host."""
    sh = _provision_sh()
    assert '"$SUDOPW"' not in sh.replace("printf '%s\\n' \"$SUDOPW\"", ""), (
        "the password is interpolated somewhere other than the stdin printf"
    )


def test_the_connection_column_reads_as_a_connection(view):
    """It printed the assembled URI raw --
    qemu+ssh://sysible@172.16.100.135/system?no_verify=1 -- wrapped over two lines
    in a table cell. Everything an operator wants from that column (which machine,
    as whom, local or remote) was buried between a scheme, a path and a query
    parameter that never change. Reported as: it "should not just have the uri
    it's not professional".

    The URI is still the truth. It stays on the row's title and in the Edit
    dialog, which is the only place it can be changed."""
    code = _code(view)
    assert "describeConnection" in code, "the column still prints whatever is in uri"
    assert "title={h.uri}" in code, (
        "the exact URI is no longer reachable from the row at all, which trades "
        "one problem for another")
    assert "This machine" in code, "a local hypervisor still reads as a URI"
    assert "over SSH" in code, "a remote hypervisor does not say how it is reached"


def test_a_uri_this_ui_cannot_read_is_shown_not_mislabelled(view):
    """Guessing at an unfamiliar scheme would be worse than printing it: a row
    labelled "over SSH" that is not reached over SSH sends the operator to the
    wrong place entirely."""
    code = _code(view)
    i = code.index("const describeConnection")
    body = code[i:i + 1400]
    assert "return { who: uri, how: '' }" in body, (
        "an unrecognised URI is forced into one of the known shapes")


def test_a_non_default_port_is_surfaced_and_22_is_not(view):
    """Port 22 is noise in every row; anything else is the first thing to check
    when a connection fails."""
    code = _code(view)
    i = code.index("const describeConnection")
    body = code[i:i + 1400]
    assert "port !== '22'" in body, (
        "either every row carries a redundant ':22', or a host on a non-standard "
        "port looks identical to one on 22")
