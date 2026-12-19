# -*- coding: utf-8 -*-
"""Offline self-test for `_step_bbox` -- the arc rule, pinned.

Why it exists: on 2026-11-17 a correctly built hemisphere was refused by the
export guard, because a SEMIcircle stored as `CIRCLE(...)` was expanded as a
full circle.  The fix has a subtlety that cost a whole iteration to find -- an
arc's sweep is `(a2 - a1) mod 2*pi`, NOT folded into (-pi, pi] -- so the rules
are pinned here with synthetic STEP snippets rather than left to the next
person to re-derive from a 232-file corpus.

No SolidWorks, no files on disk: every case is a STEP fragment written to a
temp file in the standard shape:

    #1  = CARTESIAN_POINT ('', (0, 0, 0))
    #2  = DIRECTION ('', (0, 0, 1))
    #3  = DIRECTION ('', (1, 0, 0))
    #4  = AXIS2_PLACEMENT_3D ('', #1, #2, #3)
    #5  = CIRCLE ('', #4, 50)
    #6  = CARTESIAN_POINT ('', (<vertex position>))
    ...
    #7  = VERTEX_POINT ('', #6)
    #8  = VERTEX_POINT ('', #6b)
    #9  = EDGE_CURVE ('', #7, #8, #5, .T.)

Run:  sh runs/run_probe.sh agent/_step_bbox_selftest.py
"""
from __future__ import annotations

import math
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import _step_bbox as SB          # noqa: E402

PASS, FAIL = [], []


def check(name, ok, detail=""):
    (PASS if ok else FAIL).append(name)
    print("%-4s %s%s" % ("ok" if ok else "FAIL", name,
                         ("  <- %s" % (detail,)) if detail and not ok else ""))


def step_text(centre, r, axis=(0, 0, 1), ref=(1, 0, 0), arc=None,
              extra_points=()):
    """A ONE-CIRCLE STEP.  ``arc`` = None (no EDGE_CURVE) or (a1_deg, a2_deg,
    same_sense) -- the two vertex positions are computed on the circle."""
    lines = ["ISO-10303-21;", "DATA;",
             "#1 = CARTESIAN_POINT ('', (%r, %r, %r));" % tuple(centre),
             "#2 = DIRECTION ('', (%r, %r, %r));" % tuple(axis),
             "#3 = DIRECTION ('', (%r, %r, %r));" % tuple(ref),
             "#4 = AXIS2_PLACEMENT_3D ('', #1, #2, #3);",
             "#5 = CIRCLE ('', #4, %r);" % float(r)]
    n = 10
    for p in extra_points:
        lines.append("#%d = CARTESIAN_POINT ('', (%r, %r, %r));" % (n, p[0],
                                                                    p[1], p[2]))
        n += 1
    if arc is not None:
        a1, a2, same = arc
        u = SB._orthonormal(ref, axis)
        v = (axis[1] * u[2] - axis[2] * u[1],
             axis[2] * u[0] - axis[0] * u[2],
             axis[0] * u[1] - axis[1] * u[0])
        for tag, deg in (("a", a1), ("b", a2)):
            t = math.radians(deg)
            pt = (centre[0] + r * (math.cos(t) * u[0] + math.sin(t) * v[0]),
                  centre[1] + r * (math.cos(t) * u[1] + math.sin(t) * v[1]),
                  centre[2] + r * (math.cos(t) * u[2] + math.sin(t) * v[2]))
            lines.append("#%d = CARTESIAN_POINT ('', (%r, %r, %r));"
                         % (n, pt[0], pt[1], pt[2]))
            lines.append("#%d = VERTEX_POINT ('', #%d);" % (n + 1, n))
            n += 2
        # the two VERTEX_POINT ids, not the CARTESIAN_POINT ids: referencing a
        # point made every arc unresolvable and silently fell back to a full
        # circle (this was a bug in the TEST, found by the test failing).
        lines.append("#%d = EDGE_CURVE ('', #%d, #%d, #5, .%s.);"
                     % (n, n - 3, n - 1, "T" if same else "F"))
    lines.append("ENDSEC;")
    lines.append("END-ISO-10303-21;")
    return "\n".join(lines) + "\n"


def bb_of(**kw):
    d = tempfile.mkdtemp(prefix="bbox_test_")
    p = Path(d) / "t.step"
    p.write_text(step_text(**kw), encoding="utf-8")
    return SB.bbox(str(p.as_posix()))


def main():
    # ---- the regression that started all this ---------------------------
    # Hemisphere D100 sitting on z=0: a semicircle in the XZ plane, centred at
    # the origin, axis +Y, sweeping 0..180 deg.  Its extent is z in [0, 50] --
    # NOT [-50, 50].  This is the exact geometry batch case C007 built.
    # axis -Y with ref +X makes the second basis vector +Z, so an arc that
    # starts at angle 0 and sweeps to 180 covers z in [0, 50] -- the upper half.
    bb = bb_of(centre=(0, 0, 0), r=50, axis=(0, -1, 0), ref=(1, 0, 0),
               arc=(0.0, 180.0, True),
               extra_points=[(0, 0, 0), (-50, 0, 0), (50, 0, 0)])
    check("a hemisphere's semicircle does NOT reach below its plane",
          bb is not None and abs(bb[2] - 0.0) < 0.1 and abs(bb[5] - 50) < 0.1,
          [round(v, 2) for v in (bb or [])[:6]])

    # the complementary semicircle reaches the other half
    bb = bb_of(centre=(0, 0, 0), r=50, axis=(0, -1, 0), ref=(1, 0, 0),
               arc=(180.0, 360.0, True),
               extra_points=[(0, 0, 0), (-50, 0, 0), (50, 0, 0)])
    check("...and the opposite semicircle reaches z in [-50, 0]",
          bb is not None and abs(bb[2] + 50) < 0.1 and abs(bb[5]) < 0.1,
          [round(v, 2) for v in (bb or [])[:6]])

    # ---- a closed rim must STILL expand fully ---------------------------
    # Both vertices at the same angle: this is what SolidWorks writes for a
    # tube's rim (measured), and version 2's full expansion is correct there.
    bb = bb_of(centre=(0, 0, 0), r=50, axis=(0, 0, 1), ref=(1, 0, 0),
               arc=(0.0, 0.0, True))
    check("a closed circular edge (both vertices together) expands FULLY",
          bb is not None and abs(bb[0] + 50) < 0.1 and abs(bb[3] - 50) < 0.1
          and abs(bb[1] + 50) < 0.1 and abs(bb[4] - 50) < 0.1,
          [round(v, 2) for v in (bb or [])[:6]])

    # ---- no topology at all: the safe default --------------------------
    bb = bb_of(centre=(0, 0, 0), r=50, axis=(0, 0, 1), ref=(1, 0, 0),
               arc=None, extra_points=[(0, 0, 10)])
    check("a CIRCLE with no EDGE_CURVE is treated as a full circle",
          bb is not None and abs(bb[0] + 50) < 0.1 and abs(bb[3] - 50) < 0.1,
          [round(v, 2) for v in (bb or [])[:6]])

    # ---- the sweep rule that cost an iteration -------------------------
    # 270 degrees.  Folding into (-pi, pi] turns this into -90 deg and
    # under-covers; measured consequence was agreement falling 83/91 -> 18/91.
    bb = bb_of(centre=(0, 0, 0), r=50, axis=(0, 1, 0), ref=(1, 0, 0),
               arc=(0.0, 270.0, True), extra_points=[(0, 0, 0)])
    check("a 270-degree arc is not folded into -90 degrees",
          bb is not None and abs(bb[2] + 50) < 0.1 and abs(bb[3] - 50) < 0.1,
          [round(v, 2) for v in (bb or [])[:6]])

    # same_sense .F. walks the other way, so the SAME two vertices cover the
    # complementary 90 degrees: with axis +Y / ref +X (second basis -Z) a 0..90
    # sweep gives z in [-50, 0] and x in [0, 50].
    bb = bb_of(centre=(0, 0, 0), r=50, axis=(0, 1, 0), ref=(1, 0, 0),
               arc=(0.0, 270.0, False), extra_points=[(0, 0, 0)])
    # The arc covers x 50 -> 0 and z 0 -> -50.  X is the discriminator: a FULL
    # circle would also reach x = -50, and the fixture's 270-degree endpoint
    # point legitimately puts z at +50 either way.
    check("same_sense .F. sweeps the complementary arc (x never reaches -50)",
          bb is not None and bb[0] > -0.5 and abs(bb[3] - 50) < 0.1
          and bb[2] < -49.0,
          [round(v, 2) for v in (bb or [])[:6]])

    # ---- points alone still work (a pure prism, no circles) -------------
    d = tempfile.mkdtemp(prefix="bbox_test_")
    p = Path(d) / "box.step"
    p.write_text("DATA;\n"
                 "#1 = CARTESIAN_POINT ('', (-10, -5, 0));\n"
                 "#2 = CARTESIAN_POINT ('', (10, 5, 20));\n"
                 "ENDSEC;\n", encoding="utf-8")
    bb = SB.bbox(str(p.as_posix()))
    check("a file with points and no circles still gets a bbox",
          bb is not None and bb[:6] == (-10.0, -5.0, 0.0, 10.0, 5.0, 20.0), bb)

    # ---- an empty file is None, not a crash ----------------------------
    p2 = Path(d) / "empty.step"
    p2.write_text("DATA;\nENDSEC;\n", encoding="utf-8")
    check("an empty file returns None rather than raising",
          SB.bbox(str(p2.as_posix())) is None)

    # ---- matches() keeps its tolerance -------------------------------
    check("matches() accepts a 0.5 mm deviation",
          SB.matches((0, 0, 0, 10, 10, 10), [0, 0, 0, 10.5, 10, 10]) is True)
    check("matches() rejects a 2 mm deviation",
          SB.matches((0, 0, 0, 10, 10, 10), [0, 0, 0, 12, 10, 10]) is False)

    print("\n%d ok, %d failed" % (len(PASS), len(FAIL)))
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
