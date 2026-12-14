"""A JSX comment must not end in the middle of its own prose.

REPORTED, with a screenshot of the Add hypervisor dialog, as "There is a
malformation in the hypervisor window". Sitting in the form, between the fields,
in the operator's face:

    ` is not a comment at all -- that position wants a single expression, so it
    parses as an object literal and the file stops compiling. It did, for two
    commits, while 1553 source-reading tests stayed green. */}

That is a code comment, rendered to the operator as a paragraph of text.

HOW. A JSX comment is a brace, a slash-star, the prose, a star-slash, a brace.
The comment in question explained an earlier bug by SPELLING THAT CONSTRUCT OUT.
The star-slash inside the prose closed the comment right there, and the brace
after it closed the expression container. Everything that followed -- the rest
of the sentence and the comment's REAL closing star-slash-brace -- became a JSX
text node, which React duly rendered.

WHY NOTHING CAUGHT IT. The result is valid JSX: a comment, then text, inside a
div. It compiles, so the esbuild parse guard added hours earlier is blind to it,
and every other front-end test here reads source rather than rendering it, so to
them the characters are simply present in the file.

THE SIGNATURE, which is checkable without parsing. However the comment was
written, it ended with a star-slash-brace. Close it early and that real
terminator is left over in the markup, closing nothing. So: a star-slash that
terminates no open comment, with a brace as its next non-space character, is
this bug. Nothing else in either frontend has that shape -- regex literals like
`/^\\s*/` and the cron string with a star-slash in it are followed by a comma, a
dollar or a quote, never a brace.
"""
import os
import re

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
SRC = os.path.join(os.path.dirname(HERE), "webgui", "frontend", "src")


def leftover_terminators(text):
    """Walk the file pairing each /* with its */, and report any */ that closes
    nothing and is followed by the } of a JSX expression container."""
    found, i, n = [], 0, len(text)
    while i < n:
        c = text[i]
        if c == "/" and i + 1 < n:
            if text[i + 1] == "*":                       # a comment opens
                close = text.find("*/", i + 2)
                if close == -1:
                    found.append((text[:i].count("\n") + 1, "comment never closed"))
                    break
                i = close + 2
                continue
            if text[i + 1] == "/":                       # line comment: to EOL
                eol = text.find("\n", i)
                i = n if eol == -1 else eol + 1
                continue
        if c == "*" and i + 1 < n and text[i + 1] == "/":
            if re.match(r"\s*\}", text[i + 2:]):
                line = text[:i].count("\n") + 1
                before = re.sub(r"\s+", " ", text[max(0, i - 80):i]).strip()
                found.append((line, before))
            i += 2
            continue
        i += 1
    return found


def _jsx_files():
    out = []
    for root, _dirs, files in os.walk(SRC):
        if "node_modules" in root or os.sep + "dist" in root:
            continue
        out += [os.path.join(root, f) for f in files if f.endswith((".jsx", ".js"))]
    return sorted(out)


def test_there_are_files_to_check():
    assert len(_jsx_files()) >= 10, "this guard is not looking where it thinks"


@pytest.mark.parametrize("path", _jsx_files(), ids=lambda p: os.path.relpath(p, SRC))
def test_no_comment_ends_in_the_middle_of_itself(path):
    with open(path, encoding="utf-8") as fh:
        text = fh.read()
    bad = leftover_terminators(text)
    assert not bad, (
        f"{os.path.relpath(path, SRC)} has a JSX comment that closed before its prose "
        f"did -- everything between the two RENDERS to the operator:\n  "
        + "\n  ".join(f"line {ln}: ...{ctx}" for ln, ctx in bad))


def test_the_guard_catches_the_text_that_actually_shipped():
    """A guard nobody has seen fail is a guard nobody has tested. This is the
    shape that reached the Add hypervisor dialog."""
    shipped = ("      {/* the trap: `{/* ... */}` is not a comment at all -- that "
               "position wants a single expression. */}")
    assert leftover_terminators(shipped), \
        "the guard misses a comment closed by a star-slash in its own prose"


def test_the_guard_leaves_ordinary_code_alone():
    for ok in ("      {/* an ordinary comment, naming a JSX comment in words. */}",
               "  const indent = (raw.match(/^[ \\t]*/) || [''])[0]",
               "  if (freq === 'Every N minutes') return `*/${n} * * * *`",
               "  // a line comment that mentions */ in passing\n  const a = 1"):
        assert not leftover_terminators(ok), f"the guard flags ordinary code: {ok!r}"
