#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Regenerate the generated blocks of every capability document.

The documents keep handwritten prose; only the fact blocks are generated, and
they are fenced by markers so this script can rewrite exactly those lines:

    <!-- BEGIN GENERATED:TOOLS -->      tool inventory        (SKILL.md)
    <!-- BEGIN GENERATED:BOUNDARIES --> what is in / out     (SKILL.md)
    <!-- BEGIN GENERATED:TRAPS -->      kernel traps         (SKILL.md)

A missing marker pair is a hard error: a doc rewrite must never silently drop
the block that keeps the doc honest.

Usage
    python scripts/gen_capability_docs.py            # rewrite in place
    python scripts/gen_capability_docs.py --check    # exit 1 if anything drifts
    python scripts/gen_capability_docs.py --golden   # also re-render system_prompt.default.md
    python scripts/gen_capability_docs.py --print tools
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
AGENT = ROOT / "agent"
sys.path.insert(0, str(AGENT))

import capabilities as CAP  # noqa: E402
import facts as FACTS  # noqa: E402
import recipes as RCP  # noqa: E402

SKILL_MD = ROOT / ".workbuddy" / "skills" / "abaqus-cae-workflow" / "SKILL.md"

BLOCKS = {
    "TOOLS": lambda: CAP.skill_tool_block(),
    "BOUNDARIES": lambda: CAP.skill_boundary_block(),
    "RECIPES": lambda: RCP.render_md(),
    "TRAPS": lambda: CAP.skill_trap_block(),
    "FACTS": lambda: FACTS.render_md(),
}


def _markers(name):
    return ("<!-- BEGIN GENERATED:%s -->" % name, "<!-- END GENERATED:%s -->" % name)


def replace_block(text, name, body, where=""):
    """Replace the body between the marker pair; raise if the pair is missing."""
    begin, end = _markers(name)
    if begin not in text or end not in text:
        raise SystemExit("[error] %s: missing generated block %r (markers %s / %s)"
                         % (where or "document", name, begin, end))
    head, rest = text.split(begin, 1)
    _, tail = rest.split(end, 1)
    return head + begin + "\n" + body.rstrip() + "\n" + end + tail


def render_skill(text):
    out = text
    for name, fn in BLOCKS.items():
        out = replace_block(out, name, fn(), where=str(SKILL_MD))
    return out


def golden_render():
    """Re-render agent/system_prompt.default.md from the template."""
    import task_spec as TS

    rendered = TS.render_prompt(TS.GOLDEN_RUN_DIR, TS.default_spec())
    TS.PROMPT_BASELINE.write_text(rendered, encoding="utf-8", newline="\n")
    return len(rendered.encode("utf-8"))


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--check", action="store_true", help="report drift, write nothing")
    ap.add_argument("--golden", action="store_true", help="also re-render the prompt golden")
    ap.add_argument("--print", dest="show", choices=sorted(BLOCKS), help="print one block and exit")
    args = ap.parse_args(argv)

    if args.show:
        print(BLOCKS[args.show]())
        return 0

    if not SKILL_MD.is_file():
        raise SystemExit("[error] skill document not found: %s" % SKILL_MD)
    before = SKILL_MD.read_text(encoding="utf-8")
    after = render_skill(before)

    drifted = before != after
    if args.check:
        if drifted:
            print("[drift] %s" % SKILL_MD)
            for name in BLOCKS:
                try:
                    one = replace_block(before, name, BLOCKS[name](), where=str(SKILL_MD))
                except SystemExit as exc:
                    print("  %s" % exc)
                    continue
                if one != before:
                    print("  block %s is stale" % name)
            return 1
        print("[ok] %s is up to date" % SKILL_MD)
        return 0

    if drifted:
        SKILL_MD.write_text(after, encoding="utf-8", newline="\n")
        print("[write] %s" % SKILL_MD)
    else:
        print("[skip] %s already up to date" % SKILL_MD)

    if args.golden:
        size = golden_render()
        print("[write] %s (%d bytes)" % (AGENT / "system_prompt.default.md", size))
    return 0


if __name__ == "__main__":
    sys.exit(main())
