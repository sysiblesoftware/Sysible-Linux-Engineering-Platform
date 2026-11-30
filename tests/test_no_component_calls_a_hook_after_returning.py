"""A hook below an early return takes the whole console down.

    App.jsx
      if (!ready)  return <div className="center muted">Loading…</div>
      if (!authed) return <Auth … />
      …
      const [build, setBuild] = useState(null)      <- added below them
      useEffect(() => { api('version')… }, [])

First render: `ready` is false, so App returns the placeholder and those two
hooks never run. Then /me resolves, `ready` and `authed` flip, execution carries
past the returns, and two hooks exist that did not before. React answers with
"Rendered more hooks than during the previous render" (error #310) and unmounts
the ENTIRE tree: an empty root, a background and nothing else.

It reached a user as "SLEP isn't loading". Nothing in any server log — the
container was healthy and answered every request 200. It needs a WORKING backend
to fire, because the early returns have to stop firing first, so it looks least
like a frontend fault exactly when it is one. Diagnosed by loading the built
bundle in headless Chromium against a mock backend; the console error was the
only evidence that existed anywhere.

A second, unfired instance was sitting in RunViz.AnsibleViz: a run that ended
with nothing parsed returns early, and useState(1) sat below that.

So this is not a note about one file. The rule is a React invariant and the cost
of breaking it is the whole app, which is why it is checked rather than
remembered.
"""
import re
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / "webgui" / "frontend" / "src"

HOOK = re.compile(r"\buse[A-Z]\w*\s*\(")
RETURN = re.compile(r"(^|[;{}\s])return\b")
COMPONENT = re.compile(r"^(?:export\s+)?(?:default\s+)?function\s+([A-Z]\w*)\s*\(")
OPENS_FN = re.compile(r"(=>|\bfunction\b)[^{}]*\{\s*$|(=>|\bfunction\b)[^{}]*\{")


def _violations(text):
    """Hooks reached after a return, at the component's own function level.

    Nesting matters and is the whole difficulty: `const f = () => { … return x }`
    and `useState(() => { … return a })` both contain a return that has nothing
    to do with the component's control flow. A scan that ignores this reports
    every file in the tree and gets switched off."""
    out, stack, comp, comp_frame, early, opening = [], [], None, 0, None, None
    for n, line in enumerate(text.splitlines(), 1):
        # comp_frame is the stack size INSIDE the component, so its own function
        # frame is not mistaken for nesting -- which it was, making every line
        # read as "nested" and the check pass on everything.
        at_component_level = comp is not None and sum(
            1 for f in stack[comp_frame:] if f == "fn") == 0

        if at_component_level:
            if early is None and RETURN.search(line) and "=>" not in line.split("return")[0]:
                early = n
            elif early is not None and HOOK.search(line):
                out.append((comp, early, n, line.strip()[:60]))
                early = None

        if comp is None:
            m = COMPONENT.match(line)
            if m:
                opening, early = m.group(1), None

        for i, c in enumerate(line):
            if c == "{":
                before = line[:i]
                stack.append("fn" if re.search(r"(=>|\bfunction\b)[^{}]*$", before) else "blk")
            elif c == "}":
                if stack:
                    stack.pop()
                if comp is not None and len(stack) < comp_frame:
                    comp, early = None, None

        if opening is not None:
            comp, comp_frame, opening = opening, len(stack), None
    return out


def test_no_hook_is_reachable_only_after_an_early_return():
    bad = []
    for p in sorted(SRC.rglob("*.jsx")):
        for comp, ret, hook, src in _violations(p.read_text()):
            bad.append(f"{p.relative_to(SRC)}: {comp}() returns at line {ret}, "
                       f"then calls a hook at line {hook} -> {src}")
    assert not bad, (
        "a hook runs on some renders and not others; React unmounts the whole "
        "tree with error #310 and the console goes blank:\n  " + "\n  ".join(bad))


def test_the_check_can_actually_see_the_fault():
    """A linter nobody has watched fail is a linter that passes on everything.
    This is the exact shape that took SLEP down."""
    broken = """
function App() {
  const [ready, setReady] = useState(false)
  if (!ready) return <div>Loading…</div>
  const [build, setBuild] = useState(null)
  return <div>{build}</div>
}
"""
    assert _violations(broken), "the check does not catch the fault it exists for"


def test_the_check_does_not_flag_a_return_inside_a_nested_function():
    """`const f = () => { … return x }` and `useState(() => { … return a })` are
    ordinary code. Flagging them makes the check useless and it gets removed."""
    fine = """
function Modal({ r }) {
  const parse = (b) => {
    let s = b || ''
    if (s.includes('@')) return { user: 'a', host: s }
    return { user: 'admin', host: s }
  }
  const init = parse(r.bastion)
  const [host, setHost] = useState(init.host)
  const [answers, setAnswers] = useState(() => {
    const a = {}
    return a
  })
  return <div>{host}</div>
}
"""
    assert not _violations(fine), f"false positive: {_violations(fine)}"
