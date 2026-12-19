#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Self-test for agent/sw_session.py -- multi-turn ops, offline.

Run:  "<venv python>" agent/sw_session_selftest.py
Exit: 0 all checks pass, 1 otherwise.

No SolidWorks, no MCP: apply() is a dict in / dict out, the volume math is
closed-form, and the only import from the rest of the agent is
``cad_features`` (pre-flight validation + swept-volygon area).
"""

from __future__ import annotations

import math
import os
import sys
import tempfile

import cad_features as F
import sw_session as S

PASS, FAIL = [], []


def check(name, condition, detail=""):
    (PASS if condition else FAIL).append(name)
    print("%-4s %s%s" % ("ok" if condition else "FAIL", name,
                         ("  <- " + str(detail)) if detail and not condition else ""))


def pm(volume, tree):
    """A measured predecessor, the way record_turn() writes it."""
    return {"volume_mm3": volume, "_tree": tree}


def main():
    # -- point gate: the planner closed every dimension -------------------
    cube = S.apply(
        {"name": "cube", "features": [], "expect": {}},
        [{"op": "add",
          "feature": {"op": "extrude", "shape": "rect", "plane": "front",
                      "w": 100, "h": 80, "depth": 40, "x": 50, "y": 40,
                      "as": "body"},
          "expect_mm3": 320000.0}])
    check("point gate from op.expect_mm3",
          cube["status"] == "ok" and cube["gate"]["mode"] == "point"
          and cube["gate"]["expect_mm3"] == 320000.0, cube)
    check("the tree the emit() sees carries the point",
          cube["tree"]["expect"]["volume_mm3"] == 320000.0
          and F.validate(cube["tree"]) == [])

    # -- add turns: interval [v_prev, v_prev + swept] ----------------------
    b40 = math.pi * 900 * 40.0
    v2 = S.apply(cube["tree"],
                 [{"op": "add",
                   "feature": {"op": "extrude", "shape": "disc", "plane": "front",
                               "r": 30, "depth": 40, "x": 50, "y": 40,
                               "as": "boss"}}],
                 pm(320000.0, cube["tree"]))
    g2 = v2["gate"]
    check("add band = [prev, prev + swept]",
          abs(g2["lo_mm3"] - 320000.0) < 1e-6
          and abs(g2["hi_mm3"] - (320000.0 + b40)) < 1e-6, g2)

    # -- move turns: band widens by the sweep on both ends -----------------
    v3 = S.apply(v2["tree"], [{"op": "move", "as": "boss",
                               "where": {"x": 250, "y": 40}}],
                 pm(400000.0, v2["tree"]))
    g3 = v3["gate"]
    check("move band widens by swept",
          abs(g3["lo_mm3"] - (400000.0 - b40)) < 1e-6
          and abs(g3["hi_mm3"] - (400000.0 + b40)) < 1e-6, g3)

    # -- edit turns: old sweep out, new sweep in ---------------------------
    b50 = math.pi * 900 * 50.0
    v4 = S.apply(v3["tree"], [{"op": "edit", "as": "boss",
                               "changes": {"depth": 50}}],
                 pm(400000.0, v3["tree"]))
    g4 = v4["gate"]
    check("edit band = prev - swept(old) + swept(new)",
          abs(g4["lo_mm3"] - (400000.0 - b40)) < 1e-6
          and abs(g4["hi_mm3"] - (400000.0 - b40 + b50)) < 1e-6, g4)

    # -- delete turns: material only goes out, so only the lower edge drops;
    #    the upper edge stays at the previous volume (a partly-buried feature
    #    drops LESS than its sweep, which a two-edge band would reject)
    v5 = S.apply(v4["tree"], [{"op": "delete", "as": "boss"}],
                 pm(400000.0, v4["tree"]))
    g5 = v5["gate"]
    check("delete band = [prev - swept, prev]",
          abs(g5["lo_mm3"] - (400000.0 - b50)) < 1e-6
          and abs(g5["hi_mm3"] - 400000.0) < 1e-6, g5)

    # -- refusals are typed, never a crash ---------------------------------
    r = S.apply(cube["tree"], [{"op": "loft", "a": 1}])
    check("unknown op refused typed",
          r["status"] == "refused" and any("unknown op" in p for p in r["problems"]), r)
    r = S.apply(cube["tree"], [{"op": "edit", "as": "nope", "changes": {"w": 5}}])
    check("unknown alias refused, listing what exists",
          r["status"] == "refused" and any("no feature named" in p for p in r["problems"]), r)
    r = S.apply(cube["tree"], [{"op": "add", "feature": {"op": "revolve", "as": "z"}}])
    check("out-of-vocabulary primitive refused before SW",
          r["status"] == "refused" and any("not a known primitive" in p
                                           for p in r["problems"]), r)
    # a move that would need a plane defined LATER than the moved feature is
    # impossible to express in tree order (features only append) -- and the
    # refusal is the translator's own typed message, not a crash
    chain2 = {"name": "o", "features": [
        {"op": "extrude", "shape": "rect", "plane": "front",
         "w": 5, "h": 5, "depth": 5, "as": "r"},
        {"op": "plane", "base": "front", "offset": 10, "as": "pL"}],
        "expect": {"volume_mm3": 1.0}}
    r = S.apply(chain2, [{"op": "move", "as": "r", "where": {"plane": "pL"}}])
    check("move onto a later-defined plane is refused with the order reason",
          r["status"] == "refused"
          and any("not defined yet" in p for p in r["problems"]), r["problems"])
    r = S.apply(v2["tree"], [{"op": "edit", "as": "boss", "changes": {"depth": 50}}],
                {"volume_mm3": 320000.0})     # no pre-turn tree carried
    check("edit without a pre-turn tree is refused typed",
          r["status"] == "refused" and any("pre-turn tree" in p
                                            for p in r["problems"]), r)

    # -- reference-plane base loops ---------------------------------------
    chain = {"name": "z", "features": [
        {"op": "plane", "base": "front", "offset": 10, "as": "pA"},
        {"op": "plane", "base": "pA", "offset": 10, "as": "pB"},
        {"op": "extrude", "shape": "rect", "plane": "pB",
         "w": 5, "h": 5, "depth": 5, "as": "r"}],
        "expect": {"volume_mm3": 1.0}}
    r = S.apply(chain, [{"op": "move", "as": "pA", "where": {"base": "pB"}}])
    check("a moved plane base that loops is caught before CADF.validate",
          r["status"] == "refused" and any("loops" in p for p in r["problems"]), r)
    r = S.apply(chain, [{"op": "move", "as": "pA", "where": {"base": "front"}}])
    check("repointing the loop back to a built-in plane passes",
          r["status"] == "ok", r["problems"])
    r = S.apply(chain, [{"op": "move", "as": "r", "where": {"plane": "pA"}}])
    check("move onto an earlier-defined plane validates (order kept)",
          r["status"] == "ok", r["problems"])

    # -- gate check math ----------------------------------------------------
    check("point gate passes at the point, fails 25% off, fails on 2 bodies",
          S.check_gate({"bodies": 1, "volume_mm3": 320000.0}, cube["gate"])["ok"]
          and not S.check_gate({"bodies": 1, "volume_mm3": 400000.0},
                               cube["gate"])["ok"]
          and not S.check_gate({"bodies": 2, "volume_mm3": 320000.0},
                               cube["gate"])["ok"])
    check("interval gate passes at the band edge, fails above the band",
          S.check_gate({"bodies": 1, "volume_mm3": 320000.0 + b40}, g2)["ok"]
          and not S.check_gate({"bodies": 1, "volume_mm3": 500000.0}, g2)["ok"])

    # -- the 3-sentence A-arm chain, exactly the acceptance case -----------
    OPS1 = [{"op": "add",
             "feature": {"op": "extrude", "shape": "ring", "plane": "front",
                         "r_outer": 35, "r_inner": 25, "depth": 90,
                         "as": "big_end"},
             "expect_mm3": math.pi * (35.0 ** 2 - 25.0 ** 2) * 90.0}]
    root = tempfile.mkdtemp()
    sess = S.new_session(root, "A arm")
    v1 = S.apply(sess["tree"], OPS1)
    check("A-arm turn 1 (big end) applies to an empty session",
          v1["status"] == "ok", v1["problems"])
    meas1 = {"bodies": 1, "volume_mm3": 1589590.0}
    S.record_turn(os.path.join(root, sess["id"]), sess, 1, "big end", OPS1, v1,
                  measured=meas1, gate=v1["gate"])
    sess = S.load_session(os.path.join(root, sess["id"]))
    prev = S.prev_measurement(sess)
    check("record_turn persists the tree and the measured predecessor",
          prev["volume_mm3"] == 1589590.0
          and prev["_tree"]["features"] == v1["tree"]["features"], prev)

    # -- the auto title (2026-11-23) --------------------------------------
    # The model's own name for the part replaces the "新零件 HH:MM:SS"
    # placeholder ONCE, and a title the person set is never overwritten.
    root_t = tempfile.mkdtemp()
    sess_t = S.new_session(root_t, "新零件 09:00:00")
    v_t = dict(v1)
    v_t["title"] = "Ø70 大端套筒"
    S.record_turn(os.path.join(root_t, sess_t["id"]), sess_t, 1, "big end",
                  OPS1, v_t, measured=meas1, gate=v1["gate"])
    sess_t = S.load_session(os.path.join(root_t, sess_t["id"]))
    check("a model title replaces the 新零件 placeholder once",
          sess_t.get("title") == "Ø70 大端套筒"
          and sess_t.get("title_auto") is True, sess_t.get("title"))
    v_t2 = dict(v1)
    v_t2["title"] = "另一个名字"
    S.record_turn(os.path.join(root_t, sess_t["id"]), sess_t, 2, "more", OPS1,
                  v_t2, measured=meas1, gate=v1["gate"])
    sess_t = S.load_session(os.path.join(root_t, sess_t["id"]))
    check("a later turn does not rename the session again",
          sess_t.get("title") == "Ø70 大端套筒", sess_t.get("title"))
    root_p = tempfile.mkdtemp()
    sess_p = S.new_session(root_p, "我的零件")
    v_p = dict(v1)
    v_p["title"] = "模型起的名字"
    S.record_turn(os.path.join(root_p, sess_p["id"]), sess_p, 1, "x", OPS1,
                  v_p, measured=meas1, gate=v1["gate"])
    sess_p = S.load_session(os.path.join(root_p, sess_p["id"]))
    check("a title the person chose is never overwritten",
          sess_p.get("title") == "我的零件", sess_p.get("title"))

    OPS2 = [{"op": "add",
             "feature": {"op": "extrude", "shape": "ring", "plane": "front",
                         "r_outer": 25, "r_inner": 16, "depth": 60, "x": -120,
                         "as": "small_end"}}]
    v2r = S.apply(sess["tree"], OPS2, prev)
    check("A-arm turn 2 (small end) is an interval gate off the predecessor",
          v2r["status"] == "ok" and v2r["gate"]["mode"] == "interval"
          and abs(v2r["gate"]["lo_mm3"] - 1589590.0) < 1e-3, v2r["gate"])
    meas2 = {"bodies": 1, "volume_mm3": 1589590.0 + math.pi * (25**2 - 16**2) * 60}
    S.record_turn(os.path.join(root, sess["id"]), sess, 2, "small end", OPS2, v2r,
                  measured=meas2, gate=v2r["gate"])
    sess = S.load_session(os.path.join(root, sess["id"]))
    prev3 = S.prev_measurement(sess)

    OPS3 = [{"op": "add",
             "feature": {"op": "extrude", "shape": "disc", "plane": "front",
                         "r": 22.5, "depth": 30, "x": 0, "y": 140,
                         "as": "apex_boss"},
             "inferred": ["boss thickness 30 mm taken from the manual template "
                          "(apex boss ~= 2/3 of the web gap) -- not user-given"]}]
    v3r = S.apply(sess["tree"], OPS3, prev3)
    check("A-arm turn 3 (apex boss) inherits the predecessor",
          v3r["status"] == "ok"
          and abs(v3r["gate"]["lo_mm3"] - prev3["volume_mm3"]) < 1e-3, v3r["gate"])
    check("inferred notes travel to the turn record",
          any("boss thickness" in n for n in v3r["inferred"]), v3r["inferred"])

    # -- emit() can actually translate the A-arm tree (offline smoke) ------
    chunk = F.emit(v3r["tree"])
    check("the 3-turn A-arm tree emits a clean kernel chunk",
          "FeatureExtrusion2" in chunk and len(chunk) > 500)

    # -- the cut-miss rule (must_shrink), measured re-check -----------------
    # Measured 2026-11-19: C441 and C446 cut exactly 0 mm3, SolidWorks reported
    # no error, and the POINT gate passed the part at its expected volume, so a
    # wrong part stayed on disk.  The gate now refuses a cut-only turn whose
    # measured volume did not shrink.
    cut_gate = {"mode": "point", "expect_mm3": 1500.0, "tol_pct": 0.5,
                "prev_mm3": 2000.0, "must_shrink": True,
                "cut_miss_eps": 1.0e-6}
    v = S.check_gate({"bodies": 1, "volume_mm3": 1500.0}, cut_gate)
    check("a cut-only turn that really shrank passes", v["ok"], v["reasons"])
    v = S.check_gate({"bodies": 1, "volume_mm3": 2000.0},
                     dict(cut_gate, expect_mm3=2000.0))
    check("a cut-only turn that removed NOTHING is refused",
          not v["ok"], v["reasons"])
    check("...and the reason starts with 'cut miss:' (not 'volume')",
          any(str(r).startswith("cut miss:") for r in v["reasons"]), v["reasons"])
    v = S.check_gate({"bodies": 1, "volume_mm3": 2200.0},
                     dict(cut_gate, expect_mm3=2200.0))
    check("a cut-only turn that GREW is refused too", not v["ok"], v["reasons"])
    # 0.4 mm3 removed on a 240000 part is 1.7 ppm: above the eps, so a
    # legitimate tiny removal is NOT accused
    v = S.check_gate({"bodies": 1, "volume_mm3": 240000.0 - 0.4},
                     {"mode": "point", "expect_mm3": 240000.0 - 0.4,
                      "tol_pct": 0.5, "prev_mm3": 240000.0,
                      "must_shrink": True, "cut_miss_eps": 1.0e-6})
    check("a 1.7 ppm removal is not called a miss", v["ok"], v["reasons"])
    # the key is OPTIONAL: absent = the old behaviour, everywhere
    v = S.check_gate({"bodies": 1, "volume_mm3": 2000.0},
                     {"mode": "point", "expect_mm3": 2000.0, "tol_pct": 0.5})
    check("a gate without must_shrink is unaffected", v["ok"], v["reasons"])
    v = S.check_gate({"bodies": 1, "volume_mm3": 2000.0},
                     {"mode": "interval", "lo_mm3": 1999.0, "hi_mm3": 2001.0,
                      "prev_mm3": 2000.0, "must_shrink": True})
    check("the primitives interval gate is unaffected by the new keys",
          v["ok"], v["reasons"])

    # -- the NET CHANGE warning (2026-11-23) -------------------------------
    # A cut can be an order of magnitude too big and still pass the point gate,
    # because that gate divides by the WHOLE part.  Measured: C004 turn 5
    # drilled through two plates at once (removed 48 255 where it said 30 127,
    # total off by 0.46%).  This is deliberately a WARNING: over the 249
    # recorded cut turns the only rule that catches it also fails a CORRECT
    # part (C305 countersink: 523.6 removed vs 130.9 stated, part right).
    net_gate = {"mode": "point", "expect_mm3": 3960000.0 - 30127.43,
                "tol_pct": 0.5, "prev_mm3_for_cut": 3960000.0}
    # the real C004 numbers: 3901745 was the planned answer, 3911745 measured
    v = S.check_gate({"bodies": 1, "volume_mm3": 3911745.14},
                     dict(net_gate, expect_mm3=3929872.57))
    check("a doubled cut rides as a WARNING, not a refusal", v["ok"], v["reasons"])
    check("...and the warning says how much the cut really took",
          any("net change" in w and "48254" in w.replace(",", "")
              for w in v["warnings"]), v["warnings"])
    # C305's countersink: 523.6 removed where 130.9 was stated = 300% off, but
    # only 392.7 mm3 apart -- the absolute floor keeps a CORRECT part quiet.
    v = S.check_gate({"bodies": 1, "volume_mm3": 78848.08},
                     {"mode": "point", "expect_mm3": 79240.78, "tol_pct": 0.5,
                      "prev_mm3_for_cut": 79371.68})
    check("a 300%-off cut under the 5000 mm3 floor stays silent",
          v["ok"] and not v["warnings"], (v["reasons"], v["warnings"]))
    # a normal exact cut says nothing
    v = S.check_gate({"bodies": 1, "volume_mm3": 37699.112},
                     {"mode": "point", "expect_mm3": 37699.112, "tol_pct": 0.5,
                      "prev_mm3_for_cut": 75398.224})
    check("an exact cut produces no net-change warning", not v["warnings"],
          v["warnings"])
    # a turn that GREW material is not a cut note (the plan removed nothing)
    v = S.check_gate({"bodies": 1, "volume_mm3": 50000.0},
                     {"mode": "point", "expect_mm3": 50000.0, "tol_pct": 0.5,
                      "prev_mm3_for_cut": 40000.0})
    check("a growing turn is not flagged as a wrong-sized cut", not v["warnings"],
          v["warnings"])
    # Documented blind spot (measured 2026-11-23, run 20261123_160449): when a
    # turn ADDS a plate and cuts holes in it, the net change is positive, so
    # removed_expected <= 0 and the rule says nothing even if the holes cut
    # through the wrong material.  Pinned so the limit is a decision on file.
    v = S.check_gate({"bodies": 1, "volume_mm3": 4295872.568},
                     {"mode": "point", "expect_mm3": 4140000.0, "tol_pct": 0.5,
                      "prev_mm3_for_cut": 2520000.0})
    check("an add+cut turn that nets out positive is not flagged (known limit)",
          not v["warnings"], v["warnings"])
    # the key is optional -- absent means the old behaviour
    v = S.check_gate({"bodies": 1, "volume_mm3": 3911745.14},
                     {"mode": "point", "expect_mm3": 3929872.57, "tol_pct": 0.5})
    check("a gate without prev_mm3_for_cut is unaffected", not v["warnings"],
          v["warnings"])
    v = S.check_gate({"bodies": 1, "volume_mm3": 78848.08},
                     {"mode": "interval", "lo_mm3": 78000.0, "hi_mm3": 79500.0,
                      "prev_mm3_for_cut": 79371.68, "expect_mm3": 79240.78})
    check("the interval gate ignores the net-change key", not v["warnings"],
          v["warnings"])

    # ---- the hole check (2026-11-25) --------------------------------------
    # A cut that claims six holes must add at least six faces; the part that
    # gained zero faces cut into air (or the wrong body), and the volume may
    # still sit on its point.  Refusal -- the internal-consistency case.
    hole_gate = {"mode": "point", "expect_mm3": 1000000.0, "tol_pct": 0.5,
                 "prev_faces": 6, "expect_face_delta": 6,
                 "prev_holes": 0, "claimed_holes": 6}
    v = S.check_gate({"bodies": 1, "volume_mm3": 1000000.0,
                      "faces": 6, "edges": 12, "circles": 0}, hole_gate)
    check("a cut that added no faces is refused (face growth)",
          not v["ok"] and any(r.startswith("face growth")
                              for r in v["reasons"]), (v["reasons"],))
    check("the refusal is not a volume reason (no auto re-ask can launder it)",
          not any(r.startswith("volume") for r in v["reasons"]),
          v["reasons"])
    v = S.check_gate({"bodies": 1, "volume_mm3": 1000000.0,
                      "faces": 12, "edges": 24, "circles": 12},
                     dict(hole_gate))
    check("six holes -> six faces and twelve circle edges passes",
          v["ok"], (v["reasons"], v["warnings"]))
    # The claim is a LOWER bound on faces, not on circle edges: a cut of six
    # circles adds 12 circular edges, and the warning only fires when the
    # growth falls short.  A chamfer on the part also adds circles, so a
    # disagreement is a warning, never a refusal.
    v = S.check_gate({"bodies": 1, "volume_mm3": 1000000.0,
                      "faces": 12, "edges": 24, "circles": 2}, hole_gate)
    check("fewer new circle edges than claimed holes is a WARNING only",
          v["ok"] and any(w.startswith("holes:") for w in v["warnings"]),
          (v["reasons"], v["warnings"]))
    # Missing keys = old behaviour, one at a time: this is the contract every
    # old gate and every unmeasured executor relies on.
    v = S.check_gate({"bodies": 1, "volume_mm3": 1000000.0,
                      "faces": 6, "circles": 0},
                     {"mode": "point", "expect_mm3": 1000000.0,
                      "tol_pct": 0.5})
    check("a gate without the hole keys is the old gate",
          v["ok"] and not v["reasons"] and not v["warnings"],
          (v["reasons"], v["warnings"]))
    v = S.check_gate({"bodies": 1, "volume_mm3": 1000000.0},
                     dict(hole_gate))
    check("no measured faces at all = no opinion (old behaviour)",
          v["ok"] and not v["reasons"], (v["reasons"], v["warnings"]))
    v = S.check_gate({"bodies": 1, "volume_mm3": 1000000.0,
                      "faces": 12, "circles": 0},
                     {k: val for k, val in hole_gate.items()
                      if k not in ("claimed_holes", "prev_holes")})
    check("faces measured but the circle-claim keys absent = no hole warning",
          v["ok"] and not any(w.startswith("holes:") for w in v["warnings"]),
          (v["reasons"], v["warnings"]))

    # Non-finite values must not bypass numerical comparisons or trigger re-asks.
    valid = {"bodies": 1, "volume_mm3": 100.0, "bbox_mm": [0, 0, 0, 1, 2, 3]}
    point = {"mode": "point", "expect_mm3": 100.0, "expect_bbox_mm": [0, 0, 0, 1, 2, 3]}
    for bad in (float("nan"), float("inf"), -float("inf"), "bad", True):
        for label, m, g in (
            ("volume", dict(valid, volume_mm3=bad), point),
            ("expectation", valid, dict(point, expect_mm3=bad)),
            ("tolerance", valid, dict(point, tol_pct=bad)),
            ("bbox", dict(valid, bbox_mm=[0, 0, bad, 1, 2, 3]), point),
            ("expected bbox", valid, dict(point, expect_bbox_mm=[0, 0, 0, 1, 2, bad])),
            ("body count", dict(valid, bodies=bad), point),
        ):
            v = S.check_gate(m, g)
            check("refuse invalid %s: %r" % (label, bad),
                  not v["ok"] and v["reasons"][0].startswith("invalid numeric evidence"), v)
    check("refuse reversed interval", not S.check_gate(valid, {"mode": "interval", "lo_mm3": 101, "hi_mm3": 99})["ok"])
    check("refuse negative tolerance", not S.check_gate(valid, dict(point, bbox_tol_mm=-1))["ok"])
    check("finite reference still passes", S.check_gate(valid, point)["ok"])

    print("%d ok, %d failed" % (len(PASS), len(FAIL)))
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
