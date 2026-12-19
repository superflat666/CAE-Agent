# -*- coding: utf-8 -*-
"""The batch runner's assertion model: PURE, offline, unit-testable.

Design rule: a case DECLARES what should happen, this module JUDGES it, and the
runner only moves bytes.  That split is what makes the judgement testable
without SolidWorks -- and the judgement is where the value is, because a
runner that records numbers but never says "this should have been incremental"
is exactly how 2026-11-17's silent fallbacks survived a whole night.

Every key in ``expect`` is optional and means "check this".  A case with no
``expect`` is RECORD-ONLY: it is written to the report and never turns a run
red, because "we have not decided what the right answer is yet" is a legitimate
state that must not be confused with "the answer is wrong".
"""
from __future__ import annotations

import math
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(ROOT / "agent"))

import recipes as RECIPES          # noqa: E402  (the AST-whitelisted evaluator)

#: Bounding-box tolerance when the case does not say.  Same default the server's
#: own gate uses (agent/sw_session.py check_gate: bbox_tol_mm defaults to 1.0).
DEFAULT_BBOX_TOL_MM = 1.0
#: Volume tolerance when the case does not say.  Matches the shipping gate.
DEFAULT_TOL_PCT = 0.5


def num(value, where="expect"):
    """A number, or an ``"=expr"`` string evaluated by the recipe evaluator.

    Reusing ``recipes.evaluate`` instead of ``eval`` matters: that function
    walks the AST against an allow-list and a fixed global namespace, so a case
    file is data, never code.  A case author who wants 8000 - pi*8**2*10 writes
    ``"=8000 - pi*8**2*10"`` and gets 5989.381 without a second evaluator in
    the repo.
    """
    if isinstance(value, bool):
        return float(value)
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str) and value.startswith("="):
        return float(RECIPES.evaluate(value[1:], {}, where=where))
    raise ValueError("%s: not a number and not an '=expr': %r" % (where, value))


def exec_kind(evidence):
    """What the executor actually did, in the three states that matter.

    ``incr``           -- the delta was applied on the previous document.
    ``fallback``       -- it TRIED and then handed back to the full replay.
    ``not_attempted``  -- it never entered (first turn, rewritten table, a step
                          it cannot redraw), OR the turn produced no evidence at
                          all.  ``reason`` carries which.

    The distinction is the whole point: a fallback means work was done and
    thrown away, which is slower than not starting (measured in P11: 10-12 s
    against a 6.8 s baseline).  The page shows both, so the report must too.

    The last branch used to return ``kind="unknown"``, which broke the
    2026-11-18 contract that this field is one of the three above and never
    blank.  Measured 2026-11-24: 55 turns of a full run read ``unknown`` (116
    across the library history), all of them turns that never wrote a
    replay.json -- so "it tried and gave up" and "it never ran" looked the same
    in the report, which is exactly what this field exists to prevent.  The
    judgement is unchanged: `_check_exec` treats the two identically.
    """
    ev = evidence or {}
    ran = ev.get("exec")
    if ran == "incr":
        return {"kind": "incr", "exec": "incr", "reason": None}
    if ev.get("incr_fallback"):
        return {"kind": "fallback", "exec": ran or "replay",
                "reason": str(ev.get("incr_fallback"))}
    if ev.get("incr_skip"):
        return {"kind": "not_attempted", "exec": ran or "replay",
                "reason": str(ev.get("incr_skip"))}
    if not ev:
        return {"kind": "not_attempted", "exec": None, "unresolved": True,
                "reason": "no evidence produced (no replay.json for this turn)"}
    return {"kind": "not_attempted", "exec": ran, "unresolved": True,
            "reason": "evidence recorded no exec/incr key"}


def _check_volume(exp, obs, out):
    if "volume_mm3" not in exp:
        return
    want = num(exp["volume_mm3"], "expect.volume_mm3")
    got = (obs.get("measured") or {}).get("volume_mm3")
    tol = num(exp.get("tol_pct", DEFAULT_TOL_PCT), "expect.tol_pct")
    if got is None:
        out.append({"name": "volume", "ok": False,
                    "detail": "no volume was measured"})
        return
    rel = abs(float(got) - want) / want * 100.0 if want else 999.0
    out.append({"name": "volume", "ok": rel <= tol,
                "detail": "measured %.3f vs expected %.3f (%.3f%%, tol %.2f%%)"
                          % (float(got), want, rel, tol)})


def _check_bbox(exp, obs, out):
    if "bbox_mm" not in exp:
        return
    want = [num(v, "expect.bbox_mm") for v in exp["bbox_mm"]]
    got = (obs.get("measured") or {}).get("bbox_mm")
    tol = num(exp.get("bbox_tol_mm", DEFAULT_BBOX_TOL_MM), "expect.bbox_tol_mm")
    if not got or len(got) != 6:
        out.append({"name": "bbox", "ok": False,
                    "detail": "no bounding box was measured"})
        return
    dev = max(abs(float(g) - float(w)) for g, w in zip(got, want))
    out.append({"name": "bbox", "ok": dev <= tol,
                "detail": "max deviation %.2f mm (tol %.2f): %s vs %s"
                          % (dev, tol, list(got), want)})


def _check_bodies(exp, obs, out):
    want = int(exp.get("bodies", 1))
    got = (obs.get("measured") or {}).get("bodies")
    # the single-solid red line: an unset bodies key still asserts ONE body,
    # because a case that builds a two-lump part has broken the Abaqus handoff
    # whether or not its author remembered to say so.
    out.append({"name": "bodies", "ok": got == want,
                "detail": "bodies %r, expected %d" % (got, want)})


def _check_exec(exp, obs, out):
    want = str(exp.get("exec") or "either")
    kind = (obs.get("exec") or {}).get("kind")
    allow_fb = bool(exp.get("allow_fallback"))
    if want == "either":
        out.append({"name": "exec", "ok": True,
                    "detail": "either accepted (ran %s)" % (kind,)})
        return
    if want == "incr":
        ok = kind == "incr"
    else:                                     # "replay"
        # `unresolved` marks the fourth branch of exec_kind (no evidence, or
        # evidence with no exec/incr key).  It has always counted as a miss for
        # a `replay` expectation, and it still does -- the 2026-11-24 change
        # only renamed `kind` from "unknown" to "not_attempted" so the three
        # documented states hold.  "unknown" stays in the second set so any
        # older run file re-judged by this code keeps its verdict.
        ok = (kind == "not_attempted"
              and not (obs.get("exec") or {}).get("unresolved")) or (
            (kind in ("fallback", "unknown")
             or (obs.get("exec") or {}).get("unresolved")) and allow_fb)
    out.append({"name": "exec", "ok": ok,
                "detail": "wanted %s, got %s%s"
                          % (want, kind,
                             (" (" + str((obs.get("exec") or {}).get("reason"))[:70]
                              + ")") if (obs.get("exec") or {}).get("reason")
                             else "")})


def _check_status(exp, obs, out):
    # `status_any` accepts a SET of honest answers.  The manual sanctions more
    # than one refusal for the same input: rule 9 says a set of numbers that does
    # not agree must become `intent:"gap"` when no reading rescues it, while a
    # person would equally expect to be ASKED.  Pinning one of the two would mark
    # the other wrong for no reason.
    if "status_any" in exp:
        want = [str(s) for s in exp["status_any"]]
        got = str(obs.get("status") or "")
        out.append({"name": "intent/status", "ok": got in want,
                    "detail": "status %r, acceptable %r" % (got, want)})
        if "intent" not in exp:
            return
    if "status" not in exp and "intent" not in exp:
        return
    want_s = str(exp.get("status") or "").strip()
    got_s = str(obs.get("status") or "")
    ok = True
    detail = "status %r" % got_s
    if want_s and "status_any" not in exp:
        ok = got_s == want_s
        detail = "status %r, expected %r" % (got_s, want_s)
    if "intent" in exp:
        want_i = str(exp.get("intent"))
        got_i = str(obs.get("intent") or "")
        ok = ok and got_i == want_i
        detail += "; intent %r, expected %r" % (got_i, want_i)
    out.append({"name": "intent/status", "ok": ok, "detail": detail})


def _check_steps(exp, obs, out):
    for key, word in (("steps_min", "at least"), ("steps_max", "at most")):
        if key not in exp:
            continue
        want = int(num(exp[key], "expect." + key))
        got = obs.get("n_steps")
        ok = got is not None and (got >= want if key == "steps_min"
                                  else got <= want)
        out.append({"name": key, "ok": bool(ok),
                    "detail": "%s steps, wanted %s %d" % (got, word, want)})
    if "changed_min" in exp:
        want = int(num(exp["changed_min"], "expect.changed_min"))
        got = obs.get("n_changed")
        out.append({"name": "changed_min", "ok": bool(got is not None
                                                      and got >= want),
                    "detail": "%s changed steps, wanted at least %d"
                              % (got, want)})


def judge(case, obs):
    """Judge ONE turn's observation against one ``expect`` block.

    ``obs`` is what the runner collected for this turn:
        {"measured": {"volume_mm3","bodies","bbox_mm"},
         "exec": <exec_kind()>, "status": str, "intent": str,
         "n_steps": int, "n_changed": int, "fail": str|None}

    Returns ``{"ok","mode","checks":[{"name","ok","detail"}]}``.
    """
    exp = case.get("expect")
    if exp is None:
        return {"ok": True, "mode": "record", "checks": []}
    if not isinstance(exp, dict):
        return {"ok": False, "mode": "assert",
                "checks": [{"name": "schema", "ok": False,
                            "detail": "expect must be an object or null"}]}

    checks = []
    fail = obs.get("fail")
    if fail and str(exp.get("status") or "built") == "built":
        checks.append({"name": "build", "ok": False,
                       "detail": "the turn failed: %s" % str(fail)[:200]})
    _check_status(exp, obs, checks)
    # measurement-derived checks only make sense when something was built
    built = str(obs.get("status") or "") in ("built", "imported")
    if built or "volume_mm3" in exp or "bodies" in exp:
        _check_volume(exp, obs, checks)
        _check_bbox(exp, obs, checks)
        _check_bodies(exp, obs, checks)
    _check_exec(exp, obs, checks)
    _check_steps(exp, obs, checks)

    return {"ok": all(c["ok"] for c in checks), "mode": "assert",
            "checks": checks}


def summarise_family(rows):
    """One family's numbers, from finished case rows."""
    n = len(rows)
    passed = [r for r in rows if r.get("ok")]
    turns = [t for r in rows for t in (r.get("turns") or [])]
    applied = sum(1 for t in turns if (t.get("exec") or {}).get("kind") == "incr")
    later = [t for r in rows for t in (r.get("turns") or [])
             if int(t.get("n") or 0) > 1]
    later_incr = sum(1 for t in later
                     if (t.get("exec") or {}).get("kind") == "incr")
    reasons = {}
    for t in turns:
        k = (t.get("exec") or {}).get("kind")
        if k in ("fallback", "not_attempted"):
            why = str((t.get("exec") or {}).get("reason") or "")[:70]
            # The first turn of a chain can never be incremental: there is no
            # previous part to apply a delta to.  Listing it next to real
            # refusals would make the reason table look permanently red and
            # hide the reasons that ARE fixable.
            if "first turn" in why:
                continue
            reasons[why] = reasons.get(why, 0) + 1
    return {
        "cases": n, "passed": len(passed),
        "failed": n - len(passed),
        "turns": len(turns), "incr_turns": applied,
        "later_turns": len(later), "later_incr": later_incr,
        "later_incr_pct": (round(later_incr * 100.0 / len(later), 1)
                           if later else None),
        "not_incremental": sorted(reasons.items(), key=lambda kv: -kv[1])[:5],
    }
