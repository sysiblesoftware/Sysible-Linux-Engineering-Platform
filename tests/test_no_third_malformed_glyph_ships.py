"""Glyphs the console draws must be glyphs the font actually has.

REPORTED twice, a screenshot each time:

    "Ansible has a malformed glyph on slep"   -> U+23FB POWER SYMBOL
    "Malformed glyph here"                    -> U+1F5BF BLACK FOLDER

Both drew as a tofu box. Both were late-Unicode symbols outside the blocks a UI
font can be relied on for: U+23FB is Misc Technical, Unicode 9.0, and U+1F5BF is
Misc Symbols and Pictographs, Unicode 7.0, with no emoji presentation to fall
back on, so almost nothing carries it. Both were replaced from Geometric Shapes
(U+25xx, Unicode 1.1).

Nothing catches this: a missing glyph is not an error, the string is valid, the
build is clean, and the suite was green both times. It is only visible to someone
LOOKING at that view on a machine whose fonts lack it -- which is why both
arrived as screenshots from the person using it rather than from us.

So this pins an inventory. Characters from the safe blocks pass. Everything else
has to be listed in KNOWN, which makes the risk countable and stops a third one
arriving unnoticed. Being in KNOWN is not a clean bill of health: those are
shipping and have not been reported as tofu, which is all. Most are emoji, which
render only where an emoji font is installed.

Adding a glyph is then a deliberate act: either pick one from the safe blocks, or
add it here and accept that it may draw as a box on someone's machine.

Run: pytest tests/test_no_third_malformed_glyph_ships.py
"""
import pathlib
import re
import unicodedata

import pytest

from jsxrender import SRC

# Blocks a UI font can be relied on for. Geometric Shapes is the house choice for
# icons; the rest is typography and arrows the console already depends on.
SAFE_RANGES = [
    (0x0000, 0x007F),   # ASCII
    (0x00A0, 0x00FF),   # Latin-1 punctuation: middot, times, degree
    (0x2010, 0x205E),   # General Punctuation: em dash, curly quotes, ellipsis
    (0x2190, 0x21FF),   # Arrows (1.1)
    (0x2200, 0x22FF),   # Mathematical Operators (1.1)
    (0x2500, 0x257F),   # Box Drawing (1.1)
    (0x2580, 0x259F),   # Block Elements (1.1)
    (0x25A0, 0x25FF),   # Geometric Shapes (1.1) -- icons belong here
]

# Shipping today, not reported as tofu. NOT a guarantee -- see the docstring.
KNOWN = {
    0x1F4A1, 0x1F4BE, 0x1F4C1, 0x1F4C4, 0x1F50E, 0x1F510, 0x1F527, 0x1F6E0,
    0x2318, 0x2600, 0x263E, 0x2699, 0x26A0, 0x26A1, 0x270E, 0x2713, 0x2715,
    0x2717, 0x2921, 0x2922, 0x2933, 0x2935, 0x2B22, 0xFF0B,
}

# The two that were reported. These must never come back.
REPORTED_TOFU = {0x23FB: "POWER SYMBOL", 0x1F5BF: "BLACK FOLDER"}


def _safe(cp):
    return any(lo <= cp <= hi for lo, hi in SAFE_RANGES)


def _sources():
    root = pathlib.Path(SRC)
    for f in sorted(list(root.rglob("*.jsx")) + list(root.rglob("*.js"))):
        if "node_modules" in f.parts or "dist" in f.parts:
            continue
        yield f, f.read_text(encoding="utf-8")


def _unsafe_chars():
    """(codepoint, file:line) for every character outside the safe blocks."""
    out = []
    for f, txt in _sources():
        for ln, line in enumerate(txt.splitlines(), 1):
            for ch in line:
                if ord(ch) > 0x7F and not _safe(ord(ch)):
                    out.append((ord(ch), f"{f.relative_to(pathlib.Path(SRC))}:{ln}"))
    return out


def test_neither_reported_glyph_is_back():
    for cp, name in REPORTED_TOFU.items():
        where = [w for c, w in _unsafe_chars() if c == cp]
        assert not where, (
            f"U+{cp:04X} {name} drew as a tofu box when it was reported; "
            f"it is back at {where}")


def test_no_undocumented_glyph_has_crept_in():
    strays = {}
    for cp, where in _unsafe_chars():
        if cp not in KNOWN:
            strays.setdefault(cp, []).append(where)
    if strays:
        lines = []
        for cp, where in sorted(strays.items()):
            try:
                name = unicodedata.name(chr(cp))
            except ValueError:
                name = "?"
            lines.append(f"U+{cp:04X} {chr(cp)!r} {name}  at {where[:3]}")
        raise AssertionError(
            "a glyph outside the safe blocks and not in KNOWN -- pick one from "
            "Geometric Shapes, or add it to KNOWN and accept it may draw as a "
            "box:\n  " + "\n  ".join(lines))


def test_the_environment_pill_uses_a_glyph_every_font_has():
    """The reported one, at its own line rather than repo-wide."""
    src = pathlib.Path(SRC, "views", "Inventories.jsx").read_text(encoding="utf-8")
    # Locate the pill by its title, then read the glyph that opens its content.
    i = src.index('title="Environment"')
    body = src[i:src.index("</span>", i)]
    glyph = next((ch for ch in body[body.index(">") + 1:] if ord(ch) > 0x7F), None)
    assert glyph, f"the environment pill has no glyph any more: {body!r}"
    assert 0x25A0 <= ord(glyph) <= 0x25FF, (
        f"the environment pill draws U+{ord(glyph):04X} {glyph!r}, which is not "
        "from Geometric Shapes")


def test_the_stage_icons_say_where_each_one_is_from():
    """The comment above STAGE_ICON claimed all four were Geometric Shapes.

    One is not -- terraform is U+2B22, and Geometric Shapes has no hexagon. The
    claim mattered: it is the note a future reader checks before adding a fifth.
    """
    src = pathlib.Path(SRC, "views", "RunViz.jsx").read_text(encoding="utf-8")
    at = src.index("const STAGE_ICON")
    comment = src[max(0, at - 1400):at]
    icons = re.findall(r"'([^'])'", src[at:src.index("\n", at)])
    assert len(icons) == 4, f"expected 4 stage icons, found {icons}"
    outside = [c for c in icons if not (0x25A0 <= ord(c) <= 0x25FF)]
    if outside:
        for c in outside:
            assert f"U+{ord(c):04X}" in comment, (
                f"stage icon {c!r} is U+{ord(c):04X}, outside Geometric Shapes, and "
                "the comment above STAGE_ICON does not say so")
