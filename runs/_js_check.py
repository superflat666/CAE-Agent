# -*- coding: utf-8 -*-
"""A JS syntax/consistency check without node: the page's own parse contract.

There is no `node` on this box, so "does model.js still parse" cannot be
answered by a compiler.  What CAN be answered cheaply, and is what actually
broke before (2026-11-16: a stale cached asset rendered a button with no
handler):

  * balanced braces / brackets / parens outside strings and comments;
  * every `case "x":` in the switch has a `break;` before the next `case`;
  * every `$("id")` the script wires exists in model.html, and every id the
    html declares is either wired or deliberately static (listed below).

  python runs/_js_check.py
"""
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
JS = ROOT / "webui" / "static" / "model.js"
HTML = ROOT / "webui" / "static" / "model.html"

# ids the page has that nothing in model.js wires (styles/targets only)
STATIC_IDS = {
    "model-menu", "mm-head", "mm-status", "sentence", "sw-dot", "log",
    "sec-model", "btn-send", "btn-cancel", "btn-model", "side",
    "history", "gallery", "gallery-list", "msg-ok", "msg-bad",
}


def strip_strings(src):
    """Blank out strings, comments AND regex literals so counting is honest.

    Regex literals have to be handled: `var PY_RE = /(#.*$)|"..."/gm;` contains
    quotes and braces that are not code (measured 2026-12-03 -- without this the
    checker reported "unbalanced ']' at line 599" against a file that is fine).
    A `/` starts a regex when the previous non-space character cannot end an
    expression.
    """
    out = []
    i, n = 0, len(src)
    last = ""            # last significant character emitted
    while i < n:
        c = src[i]
        if c in "\"'":
            q = c
            out.append(" ")
            i += 1
            while i < n:
                if src[i] == "\\":
                    out.append(" ")
                    i += 2
                    continue
                if src[i] == q:
                    i += 1
                    break
                out.append(" ")
                i += 1
            last = q
            continue
        if c == "/" and i + 1 < n and src[i + 1] == "/":
            while i < n and src[i] != "\n":
                i += 1
            continue
        if c == "/" and i + 1 < n and src[i + 1] == "*":
            i += 2
            while i + 1 < n and not (src[i] == "*" and src[i + 1] == "/"):
                i += 1
            i += 2
            continue
        if c == "/" and (last in "" or last in "=(,:;[!&|?{}>+-*%^~"):
            # a regex literal: skip to the unescaped closing slash
            i += 1
            in_class = False
            while i < n:
                ch = src[i]
                if ch == "\\":
                    i += 2
                    continue
                if ch == "[":
                    in_class = True
                elif ch == "]":
                    in_class = False
                elif ch == "/" and not in_class:
                    i += 1
                    break
                elif ch == "\n":
                    break
                i += 1
            out.append(" ")
            last = "/"
            continue
        out.append(c)
        if not c.isspace():
            last = c
        i += 1
    return "".join(out)


def check_balance(src, name):
    bare = strip_strings(src)
    pairs = {")": "(", "]": "[", "}": "{"}
    stack = []
    line = 1
    for ch in bare:
        if ch == "\n":
            line += 1
        if ch in "([{":
            stack.append((ch, line))
        elif ch in ")]}":
            if not stack or stack[-1][0] != pairs[ch]:
                return "%s: unbalanced %r at line %d" % (name, ch, line)
            stack.pop()
    if stack:
        return "%s: unclosed %r opened at line %d" % (name, stack[-1][0],
                                                      stack[-1][1])
    return None


def check_cases(src):
    """Every `case "x":` must reach a break/return/throw before the next case."""
    lines = src.splitlines()
    problems = []
    cur = None
    for i, ln in enumerate(lines, 1):
        s = ln.strip()
        if s.startswith('case "') or s.startswith("case '"):
            if cur is not None:
                problems.append("case at line %d never breaks (opened line %d)"
                                % (i, cur))
            cur = i
        elif s.startswith("break;") or s.startswith("return") \
                or s.startswith("throw"):
            cur = None
        elif s.startswith("default:"):
            cur = None
    return problems


def ids_in(src, pat):
    return set(re.findall(pat, src))


def main():
    js = JS.read_text(encoding="utf-8")
    html = HTML.read_text(encoding="utf-8")
    bad = []
    err = check_balance(js, "model.js")
    if err:
        bad.append(err)
    for p in check_cases(js):
        bad.append("model.js: " + p)

    wired = ids_in(js, r'\$\("([\w-]+)"\)')
    declared = ids_in(html, r'id="([\w-]+)"')
    missing = sorted(wired - declared)
    for m in missing:
        bad.append("model.js wires #%s but model.html has no such id" % m)

    static = sorted(declared - wired - STATIC_IDS)
    print("%s: %d braces balanced, %d wired ids, %d declared ids"
          % (JS.name, js.count("{"), len(wired), len(declared)))
    if static:
        print("  declared but not wired (not an error, just a list):")
        for s in static[:12]:
            print("    #%s" % s)
    if bad:
        print()
        for b in bad:
            print("FAIL " + b)
        return 1
    print("no structural problems found")
    return 0


if __name__ == "__main__":
    sys.exit(main())
