#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""The measured facts, as a readable store instead of a comment.

Why this module exists
----------------------
Every hard-won fact in this project used to live in a docstring: "T0 is
accepted and silently ignored, so offsets are their own plane", "MISES is not a
field output", "a non-ASCII character tears down the bridge after the statement
already ran".  Those comments are excellent and nobody reads them -- least of
all a model asked to draft the next script, which then re-discovers the same
trap at the cost of a run.

``knowledge/facts.json`` is the same knowledge with an id, an area and an
evidence path.  This module is the only reader, so the shape is one place.

What a fact is NOT
------------------
A fact is not a rule about the answer.  It cannot say "the tolerance is 1e-5"
(that is ``workflow_policy.json``) and it cannot say "build it from rings"
(that is ``recipes.json``).  It says what the outside world does when you poke
it -- which is the only kind of knowledge that is true regardless of what we
are building.

Consumers
---------
* ``scripts/gen_capability_docs.py`` renders the FACTS block of the skill doc.
* ``cae_agent --capabilities`` prints the inventory, so "what do we know" is
  one command away instead of a grep.
* ``search()`` exists for the drafting station (the model that will write a new
  recipe or a new chunk): it gets the facts that mention what it is about to
  touch, not the whole file.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

HERE = Path(__file__).resolve().parent
FACTS_PATH = HERE.parent / "knowledge" / "facts.json"

_CACHE = {}

#: Human names for the areas, so a report does not print "sw"/"ab".
AREA_LABELS = {
    "solidworks": "SolidWorks 2025",
    "abaqus": "Abaqus/CAE 2020",
    "mesh": "网格与单元",
    "gate": "几何/判据闸门",
    "units": "单位",
    "ordering": "顺序依赖",
    "report": "可复现与报告",
}


def _load():
    with open(str(FACTS_PATH), "r", encoding="utf-8") as handle:
        data = json.load(handle)
    facts = data.get("facts")
    if not isinstance(facts, list) or not facts:
        raise RuntimeError("facts.json: 'facts' must be a non-empty list")
    seen = set()
    for one in facts:
        for key in ("id", "area", "statement"):
            if not one.get(key):
                raise RuntimeError("facts.json: a fact is missing %r: %r" % (key, one))
        if one["id"] in seen:
            raise RuntimeError("facts.json: duplicate id %r" % (one["id"],))
        seen.add(one["id"])
    return data


def registry():
    if "reg" not in _CACHE:
        _CACHE["reg"] = _load()
    return _CACHE["reg"]


def reload():
    _CACHE.pop("reg", None)
    return registry()


def all_facts():
    return list(registry()["facts"])


def areas():
    out = []
    for one in all_facts():
        if one["area"] not in out:
            out.append(one["area"])
    return out


def by_id(fid):
    for one in all_facts():
        if one["id"] == fid:
            return one
    raise KeyError("no fact %r" % (fid,))


def for_area(area):
    return [f for f in all_facts() if f["area"] == area]


#: CJK ideographs: a run of these is one "word" for a reader but carries no
#: spaces, which is why the whitespace tokenizer below found nothing in a
#: Chinese sentence.
_CJK = re.compile(r"[㐀-䶿一-鿿豈-﫿]+")


def _tokens(text):
    """Query words, for BOTH whitespace-separated and space-less languages.

    Measured 2026-11-23 (runs/_facts_chinese.py): splitting a Chinese sentence
    on whitespace keeps 3-6 giant tokens ("在顶板上沿", "方向等距挖") that match
    NOTHING, so 185 of the 222 case sentences (83%) retrieved zero facts.  The
    knowledge base was therefore not reaching the planner for the language the
    user actually types -- SW-033 ("FeatureCut4 要 27 个参数") existed on disk
    and never got injected into the C004 turn that needed it.

    CJK runs are expanded to every 2- and 3-character slice, which is the
    standard no-dictionary n-gram trick: "挖通孔" yields 挖通/通孔/挖通孔, and a
    fact whose text contains 通孔 scores.  It over-generates (通孔 also matches
    a hole in a flange that is not this one) -- acceptable here because the
    caller takes the top 4 and a wrong extra fact costs a line, while a missed
    one costs a rebuild.
    """
    text = str(text or "").lower().replace("_", " ")
    words = {w for w in text.split() if len(w) > 2}
    for run in _CJK.findall(text):
        for n in (2, 3):
            for i in range(len(run) - n + 1):
                words.add(run[i:i + n])
    # Latin identifiers in this file are short by convention (cut, hole, face);
    # keep them, they are the tags a designer wrote on purpose.
    for w in re.findall(r"[a-z][a-z0-9_]{2,}", text):
        words.add(w)
    return sorted(words)


def search(text, areas_=None, limit=8):
    """Facts whose statement/tags/area mention any word of ``text``.

    Deliberately dumb (substring, case-folded) and deliberately small: this is
    a lookup for a model that is about to touch one API, so returning eight
    relevant lines beats returning forty and hoping it reads them.
    """
    words = _tokens(text)
    if not words:
        return []
    hits = []
    for one in all_facts():
        if areas_ and one["area"] not in areas_:
            continue
        hay = " ".join([one["statement"], one.get("instead") or "",
                        one["area"], " ".join(one.get("tags") or [])]).lower()
        score = sum(1 for w in words if w in hay)
        if score:
            hits.append((score, one["id"], one))
    hits.sort(key=lambda x: (-x[0], x[1]))
    return [one for _score, _id, one in hits[:limit]]


# --------------------------------------------------------------------------
# renderers
# --------------------------------------------------------------------------
def render_md(areas_=None, with_instead=True):
    """One markdown table per area; the form the skill document uses."""
    lines = []
    for area in (areas_ or areas()):
        rows = [f for f in all_facts() if f["area"] == area]
        if not rows:
            continue
        lines.append("### %s（%d 条）" % (AREA_LABELS.get(area, area), len(rows)))
        lines.append("")
        lines.append("| # | 事实 | 该怎么做 |")
        lines.append("|---|---|---|")
        for one in rows:
            instead = (one.get("instead") or "—") if with_instead else "—"
            lines.append("| %s | %s | %s |" % (one["id"], one["statement"], instead))
        lines.append("")
    return "\n".join(lines).rstrip()


def render_prompt(areas_=None, limit=None):
    """The compact form a prompt can afford: id + statement, one per line."""
    rows = [f for f in all_facts() if not areas_ or f["area"] in areas_]
    if limit:
        rows = rows[:limit]
    return "\n".join("- [%s] %s" % (one["id"], one["statement"]) for one in rows)


def describe():
    lines = ["实测事实库 v%s（%d 条，%d 个领域）"
             % (registry().get("version"), len(all_facts()), len(areas()))]
    for area in areas():
        lines.append("  %-12s %2d 条  %s"
                     % (area, len(for_area(area)), AREA_LABELS.get(area, "")))
    return "\n".join(lines)


if __name__ == "__main__":
    import sys
    if len(sys.argv) > 1:
        print(render_md([sys.argv[1]]) if sys.argv[1] in areas() else describe())
    else:
        print(describe())
