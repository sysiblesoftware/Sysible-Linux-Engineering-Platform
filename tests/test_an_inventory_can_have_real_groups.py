"""A host's Ansible groups must be changeable, the way an inventory file is.

ASKED FOR as "I should also be able to add inventory groups like I would in a
regular inventory file in ansible [suse] etc".

The RENDERER always could: _render_inventory splits a host's `groups` on commas
and writes a section per group. What was missing was any way to change a host
once it existed -- the API had add and delete and nothing in between -- so a
host's groups were whatever they were at creation, and for a VM this platform
builds that is one environment tag. The inventory screen showed "Dev" on every
row with no way to touch it.

Names are sanitised server-side with the same function the renderer uses, so
what is stored is exactly what lands between the brackets. An INI group name
cannot hold a space or a bracket, and quietly writing one would break the whole
inventory rather than just that host.

Run: pytest tests/test_an_inventory_can_have_real_groups.py
"""
import pytest


def _inv(client):
    return client.post("/inventories", json={"name": "grp-inv"}).json()["id"]


def _host(client, iid, name="suse-lab-1", groups=""):
    r = client.post(f"/inventories/{iid}/hosts",
                    json={"name": name, "address": "10.0.0.9", "groups": groups})
    assert r.status_code == 200, r.text
    return r.json()["id"]


def test_a_hosts_groups_can_be_changed(client):
    iid = _inv(client)
    hid = _host(client, iid, groups="Dev")
    r = client.patch(f"/hosts/{hid}", json={"groups": "suse,web"})
    assert r.status_code == 200, r.text
    assert r.json()["groups"] == "suse,web"
    rows = client.get(f"/inventories/{iid}/hosts").json()["hosts"]
    assert rows[0]["groups"] == "suse,web"


def test_the_change_reaches_the_rendered_inventory(tmp_path):
    """The point of the setting: [suse] and [web] sections with the host in both."""
    from backend.runners import ansible_runner as A
    dest = tmp_path / "inv"
    A._render_inventory([{"name": "suse-lab-1", "address": "10.0.0.9",
                          "groups": "suse,web", "variables": {}}],
                        {"username": "admin", "kind": "ssh_key"}, dest)
    text = dest.read_text()
    assert "[suse]" in text and "[web]" in text, text
    assert text.count("suse-lab-1") >= 2, "the host is not in both groups:\n" + text


def test_a_name_that_cannot_be_an_ini_section_is_cleaned(client):
    """A space or a bracket would break the WHOLE inventory, not just this host."""
    iid = _inv(client)
    hid = _host(client, iid)
    r = client.patch(f"/hosts/{hid}", json={"groups": "SUSE Lab,web servers"})
    assert r.status_code == 200, r.text
    got = r.json()["groups"]
    assert " " not in got and "[" not in got, got
    assert got == "SUSE_Lab,web_servers", got


def test_a_group_starting_with_a_digit_is_made_valid(client):
    iid = _inv(client)
    hid = _host(client, iid)
    got = client.patch(f"/hosts/{hid}", json={"groups": "2024hosts"}).json()["groups"]
    assert got[0].isalpha() or got[0] == "_", got


def test_groups_can_be_cleared(client):
    iid = _inv(client)
    hid = _host(client, iid, groups="Dev")
    assert client.patch(f"/hosts/{hid}", json={"groups": ""}).json()["groups"] == ""


def test_an_empty_patch_changes_nothing(client):
    iid = _inv(client)
    hid = _host(client, iid, groups="Dev")
    r = client.patch(f"/hosts/{hid}", json={})
    assert r.status_code == 200 and r.json()["groups"] == "Dev", r.text


def test_a_host_that_does_not_exist_is_a_404(client):
    assert client.patch("/hosts/999999", json={"groups": "x"}).status_code == 404


def test_the_cell_is_editable_in_the_console():
    """A server-side setting nothing can reach is not a feature."""
    import os
    src = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                       "webgui", "frontend", "src", "views", "Inventories.jsx")
    text = open(src, encoding="utf-8").read()
    assert "GroupsCell" in text, "the Groups column is still read-only"
    assert "method: 'PATCH'" in text, "the cell never saves anything"
