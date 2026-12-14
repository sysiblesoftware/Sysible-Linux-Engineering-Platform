"""The Build-infrastructure wizard must not ask for the same option twice.

    "Reduce complicated UIs and fields that would be confusing to users. The
     products look bloated."

Counted in a browser, libvirt selected: 27 controls, 25 labelled fields, in one
dialog. Two of those labels are "Storage pool" and two are a network -- "Network"
and "Network name".

They are not near-duplicates. They are THE SAME OPTION:

    NetworkPoolPicker              set('network', ...)   set('pool', ...)
    backend/infra.py libvirt       {"key": "network"}    {"key": "pool"}

So the wizard drew each one twice -- once through the picker, which lists what
the hypervisor actually has, and once through the generic option grid as free
text. Both write the same key, so editing either moves the other, under two
different labels, with two different widgets, several inches apart.

The grid ALREADY skips the libvirt options that have a dedicated widget --
`uri`, `base_image`, `base_volume`. network and pool were simply left off that
list when the picker was added. This pins the whole list: an option with a
purpose-built control must not also appear as a generic field.
"""
import json
import os
import re

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
VIEW = os.path.join(os.path.dirname(HERE), "webgui", "frontend", "src",
                    "views", "Infrastructure.jsx")
SRC = open(VIEW, encoding="utf-8").read()


def _libvirt_option_keys():
    """The keys the backend offers for libvirt -- read from the schema the view
    actually renders, not from a list copied into this test."""
    import sys
    sys.path.insert(0, os.path.dirname(HERE))
    from backend import infra
    return [o["key"] for o in infra.provider_schema()["libvirt"]["options"]]


def _skipped_in_the_grid():
    """The keys the generic grid filters out for libvirt."""
    m = re.search(r"opts\.filter\(\(o\) => !\(provider === 'libvirt' && \((.*?)\)\)\)",
                  SRC, re.S)
    assert m, "the grid's libvirt filter is gone -- re-derive what it now skips"
    return set(re.findall(r"o\.key === '([a-z_]+)'", m.group(1)))


@pytest.mark.parametrize("key,widget", [
    ("network", "NetworkPoolPicker"),
    ("pool", "NetworkPoolPicker"),
    ("uri", "LibvirtConnect"),
    ("base_image", "BaseImageField"),
    ("base_volume", "PoolVolumePicker"),
])
def test_an_option_with_its_own_control_is_not_also_a_generic_field(key, widget):
    assert key in _libvirt_option_keys(), \
        f"libvirt no longer has a {key!r} option -- this guard needs rewriting"
    assert f"set('{key}'" in SRC or f'set("{key}"' in SRC, \
        f"nothing writes {key!r} through a dedicated control any more"
    assert key in _skipped_in_the_grid(), (
        f"{key!r} has a purpose-built control ({widget}) AND is rendered again by "
        f"the generic option grid. Both write the same key, so the two fields move "
        f"together under different labels -- which is what made this dialog read as "
        f"asking the same question twice")


def test_the_picker_and_the_schema_still_agree_on_the_key_names():
    """If the backend renamed these options, the picker would be writing keys the
    provider does not read -- silently, since both are free-form dicts."""
    keys = _libvirt_option_keys()
    for key in ("network", "pool"):
        assert key in keys, (
            f"NetworkPoolPicker writes {key!r} but libvirt's schema has no such "
            f"option, so what it sets is dropped on the floor")


def test_the_environment_tag_does_not_promise_a_cloud_that_is_not_there():
    """One shared option across six providers, so the wording has to hold for all
    of them. libvirt is a hypervisor on your own network and Proxmox is a box in
    the rack; neither is "your cloud"."""
    import sys
    sys.path.insert(0, os.path.dirname(HERE))
    from backend import infra
    label = next(o["label"] for o in infra.provider_schema()["libvirt"]["options"]
                 if o["key"] == "environment")
    assert "cloud" not in label.lower(), (
        f"the environment tag is labelled {label!r} for libvirt, which has no "
        f"cloud -- the same string is shown for Proxmox too")


def test_removing_the_duplicate_did_not_remove_the_field():
    """THE OTHER HALF: "Don't reduce functionality just the busyness."

    Dropping network and pool from the generic grid is only safe because the
    dedicated picker renders for every libvirt build and degrades to free text
    when the host cannot be listed -- a brand-new box that is not a hypervisor
    yet has no networks or pools to offer, and must still be configurable."""
    m = re.search(r"function LibvirtConnect\(.*?\n}", SRC, re.S)
    assert m, "LibvirtConnect is gone"
    assert "<NetworkPoolPicker" in m.group(0), \
        "the picker is no longer rendered, so network and pool cannot be set at all"
    assert re.search(r"\{provider === 'libvirt' && <LibvirtConnect", SRC), \
        "LibvirtConnect is now conditional on something else -- check the options "\
        "are still reachable on every libvirt build"
    picker = re.search(r"function NetworkPoolPicker\(.*?\n}\n", SRC, re.S).group(0)
    assert "list.length > 0" in picker and "<input value={cur}" in picker, (
        "the picker no longer falls back to free text, so a host that cannot be "
        "listed (a box that is not a hypervisor yet) has no way to set either")
