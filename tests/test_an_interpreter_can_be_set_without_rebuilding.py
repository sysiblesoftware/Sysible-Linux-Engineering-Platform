"""The Python interpreter has to be settable for an ordinary playbook run.

REPORTED: "ansible interpreters can't be put into single ansible playbook runs
on slep." Correct, and SLEP said otherwise in its own error output. When a
target's python is too old, the run printed:

    Then set this host variable on the host in its inventory:
        ansible_python_interpreter=/usr/bin/python3.11
    SLEP writes host variables straight into the inventory, so that
    is all it takes -- no change to the playbook.

Every clause of which was true except the one that mattered. hosts.variables has
always existed, and _render_inventory has always written those variables onto the
host's inventory line. What did not exist was any way to PUT one there:

  POST /hosts            took `variables` -- but only at creation
  PATCH /hosts/{id}      took `groups` and nothing else
  the Inventories screen  showed no variables at all, at either level
  Build infrastructure    has a "Python for Ansible" field, but it writes
                          ansible_python_interpreter only for VMs SLEP builds,
                          at upsert time, by VM-name prefix

So on a registered inventory the advice could not be followed, and the one field
that could express it was in the wrong place -- answered already with "I
wouldn't be able to do that during the build".

Two levels, because the value is a property of an IMAGE, not of a machine: an
interpreter path is true of every SUSE VM in the inventory. Per-host only would
have meant typing one value into eight rows and remembering the ninth.

Run: pytest tests/test_an_interpreter_can_be_set_without_rebuilding.py
"""
import pytest

INTERP = "/usr/local/bin/python3-sysible"


def _inv(client, name="interp-inv"):
    return client.post("/inventories", json={"name": name}).json()["id"]


def _host(client, iid, name="leap-1", groups="suse"):
    r = client.post(f"/inventories/{iid}/hosts",
                    json={"name": name, "address": "10.0.0.11", "groups": groups})
    assert r.status_code == 200, r.text
    return r.json()["id"]


def _render(hosts, group_vars=None, tmp_path=None):
    from backend.runners import ansible_runner as A
    dest = tmp_path / "inv"
    A._render_inventory(hosts, {"username": "admin", "kind": "ssh_key"}, dest,
                        group_vars=group_vars or {})
    return dest.read_text()


# ---------------------------------------------------------------- per host

def test_a_hosts_variables_can_be_set_after_it_exists(client):
    """THE REPORT, at the host level."""
    iid = _inv(client)
    hid = _host(client, iid)
    r = client.patch(f"/hosts/{hid}",
                     json={"variables": {"ansible_python_interpreter": INTERP}})
    assert r.status_code == 200, r.text
    assert r.json()["variables"]["ansible_python_interpreter"] == INTERP
    rows = client.get(f"/inventories/{iid}/hosts").json()["hosts"]
    assert rows[0]["variables"]["ansible_python_interpreter"] == INTERP


def test_setting_variables_does_not_wipe_the_groups(client):
    """The two edits share one endpoint; neither may clear the other."""
    iid = _inv(client)
    hid = _host(client, iid, groups="suse,web")
    client.patch(f"/hosts/{hid}", json={"variables": {"ansible_python_interpreter": INTERP}})
    rows = client.get(f"/inventories/{iid}/hosts").json()["hosts"]
    assert rows[0]["groups"] == "suse,web", "editing variables dropped the groups"


def test_a_host_variable_reaches_the_rendered_inventory(tmp_path):
    text = _render([{"name": "leap-1", "address": "10.0.0.11", "groups": "suse",
                     "variables": {"ansible_python_interpreter": INTERP}}],
                   tmp_path=tmp_path)
    assert f"ansible_python_interpreter={INTERP}" in text, text


# --------------------------------------------------------------- per group

def test_a_groups_variables_can_be_set_and_read_back(client):
    """THE REPORT, at the level it actually lives at: one value for [suse]."""
    iid = _inv(client)
    _host(client, iid, groups="suse")
    r = client.put(f"/inventories/{iid}/group-vars/suse",
                   json={"variables": {"ansible_python_interpreter": INTERP}})
    assert r.status_code == 200, r.text
    got = client.get(f"/inventories/{iid}/group-vars").json()["group_vars"]
    assert got == {"suse": {"ansible_python_interpreter": INTERP}}, got


def test_a_group_variable_is_rendered_as_a_vars_block(tmp_path):
    """[suse:vars] is how Ansible spells "every host in this group"."""
    text = _render([{"name": "leap-1", "address": "10.0.0.11", "groups": "suse",
                     "variables": {}},
                    {"name": "leap-2", "address": "10.0.0.12", "groups": "suse",
                     "variables": {}}],
                   group_vars={"suse": {"ansible_python_interpreter": INTERP}},
                   tmp_path=tmp_path)
    assert "[suse:vars]" in text, text
    assert f"ansible_python_interpreter={INTERP}" in text, text
    # The whole point: said ONCE, for both hosts.
    assert text.count("ansible_python_interpreter") == 1, (
        "the interpreter is repeated per host rather than set on the group:\n" + text)


def test_clearing_a_groups_variables_removes_them(client):
    iid = _inv(client)
    _host(client, iid, groups="suse")
    client.put(f"/inventories/{iid}/group-vars/suse",
               json={"variables": {"ansible_python_interpreter": INTERP}})
    r = client.put(f"/inventories/{iid}/group-vars/suse", json={"variables": {}})
    assert r.status_code == 200, r.text
    assert client.get(f"/inventories/{iid}/group-vars").json()["group_vars"] == {}


def test_a_group_with_variables_but_no_hosts_still_declares_the_group(tmp_path):
    """A :vars block attached to a group the file never mentions reads as a
    typo. Declare the empty group so the inventory says what it means."""
    text = _render([{"name": "u-1", "address": "10.0.0.21", "groups": "web",
                     "variables": {}}],
                   group_vars={"suse": {"ansible_python_interpreter": INTERP}},
                   tmp_path=tmp_path)
    assert "[suse]" in text and "[suse:vars]" in text, text


# ------------------------------------------------------------ safety, both levels

def test_a_group_name_that_cannot_be_a_section_is_cleaned(client):
    """The name is written between brackets. A space or a bracket in it breaks
    the parse of the ENTIRE inventory, taking every host with it."""
    iid = _inv(client)
    r = client.put(f"/inventories/{iid}/group-vars/SUSE Lab",
                   json={"variables": {"ansible_python_interpreter": INTERP}})
    assert r.status_code == 200, r.text
    assert r.json()["group"] == "SUSE_Lab", r.json()


@pytest.mark.parametrize("bad", [
    {"ansible_python_interpreter": "/usr/bin/python3\nansible_user=root"},
    {"bad key": "x"},
])
def test_an_injectable_variable_is_refused_at_both_levels(client, bad):
    """A variable becomes a CONNECTION setting the moment Ansible reads it
    (ansible_ssh_common_args -> ProxyCommand -> commands on the control node),
    so a newline in a value is an inventory-injection attempt, not a typo."""
    iid = _inv(client)
    hid = _host(client, iid)
    assert client.patch(f"/hosts/{hid}", json={"variables": bad}).status_code == 400
    assert client.put(f"/inventories/{iid}/group-vars/suse",
                      json={"variables": bad}).status_code == 400


def test_an_unsafe_group_value_never_reaches_the_file(tmp_path):
    """Defence in depth: the API validates, and the renderer drops anything that
    could not sit in an INI vars block even if it were already stored."""
    text = _render([{"name": "leap-1", "address": "10.0.0.11", "groups": "suse",
                     "variables": {}}],
                   group_vars={"suse": {"ansible_ssh_common_args": 'a "b" c'}},
                   tmp_path=tmp_path)
    assert "ansible_ssh_common_args" not in text, text


# ------------------------------------------------------------ the message itself

def test_the_guidance_names_somewhere_that_exists():
    """THE REASON THIS WAS A BUG AND NOT A MISSING FEATURE. The run told the
    operator to do something the product did not offer. Whatever the text says
    next, it has to name a place a person can actually go."""
    import inspect
    from backend.runners import ansible_runner as A
    src = inspect.getsource(A._emit_old_python_help)
    assert "Inventories" in src, (
        "the old-python guidance does not say where to set the interpreter")
    assert "Group variables" in src or "group" in src.lower(), (
        "the guidance does not mention the group level, so it still reads as "
        "advice to edit every host by hand")
    assert "straight into the inventory, so that" not in src, (
        "the guidance still claims setting a host variable is 'all it takes' "
        "without saying where -- that sentence is what made this a bug")


def test_every_route_guards_with_a_role_that_exists():
    """A role name that is not in _ORG_RANK is a KeyError inside the guard, so
    the route answers 500 instead of 403 -- and only for a caller whose org
    membership is actually checked, which is the path least likely to be hit
    while writing the route. This file's own first draft guarded a new GET with
    "reader"; the ranks are viewer/operator/admin, and nothing in the file had
    ever used that word. Cheaper to catch here than in a tenant's logs."""
    import re
    import pathlib
    from backend import app as A
    src = pathlib.Path(A.__file__).read_text()
    used = set(re.findall(r'_guard_inventory\([^)]*?,\s*"([a-z]+)"\s*\)', src))
    used |= set(re.findall(r'_require_org\([^)]*?,\s*"([a-z]+)"\s*\)', src))
    unknown = sorted(r for r in used if r not in A._ORG_RANK)
    assert not unknown, (
        f"routes guard with role(s) that are not in _ORG_RANK {sorted(A._ORG_RANK)}: "
        f"{unknown} -- these answer 500, not 403")
