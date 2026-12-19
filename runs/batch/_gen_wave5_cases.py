# -*- coding: utf-8 -*-
"""WAVE 5: a case generator that cannot get its own arithmetic wrong.

Every earlier wave had a bug in MY expectations, not in the model: a forgotten
overlap (C001), a wrong frustum (three of the four countersinks in wave 4), a rib
whose volume was inside the plate.  Hand-writing formulas at speed is how a case
library ends up measuring the case author instead of the model.

So this generator builds each part from PRIMITIVES and derives the expectation:

  * every primitive knows its own volume expression and its own bounding box
  * the turn's expected volume is the signed sum of the primitives placed so far
  * the turn's expected bbox is the union of the ADDITIVE primitives' boxes
    (exact: bbox(A ∪ B) = bbox(A) ∪ bbox(B))
  * the generator REFUSES to write a case whose
      - additive primitives overlap (the sign sum would be wrong),
      - a cut is not inside some additive primitive (it would remove nothing),
      - pieces do not all touch (bodies would be 2, breaking the single-solid
        red line),
      - expected volume exceeds its own bbox volume,
      - any formula fails to evaluate back to the volume it was derived from.

A case can therefore only be wrong in the same way the model can be wrong, which
is the point: the expectation is arithmetic, the model's job is geometry.

Run:  sh runs/run_probe.sh runs/batch/_gen_wave5_cases.py --dry
      sh runs/run_probe.sh runs/batch/_gen_wave5_cases.py
"""
import argparse
import io
import json
import math
import os
import sys

#: Repo root from THIS file, not from one machine's drive: the script is
#: imported by runs/batch/selftest_batch.py, so a clone has to be able to run it.
HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))
CASES = os.path.join(ROOT, "cases")
sys.path.insert(0, ROOT)
from agent import recipes                                  # noqa: E402

PI = math.pi


# --------------------------------------------------------------------------
# primitives
# --------------------------------------------------------------------------
class Prim(object):
    """One primitive solid.

    ``in_bore`` marks a piece that sits inside another primitive's hole (a
    partition in a tube, a collar around a shaft).  Such a piece legitimately
    shares bounding box with its host while sharing no material, so the overlap
    test must not fire on that pair.  It is a narrow, named exemption rather than
    a weakened rule, so everything else still has to be disjoint.
    """

    def __init__(self, kind, expr, vol, box, add=True, in_bore=None):
        self.kind, self.expr, self.vol, self.box, self.add = kind, expr, vol, box, add
        self.in_bore = in_bore


def box(x0, y0, z0, x1, y1, z1):
    dx, dy, dz = x1 - x0, y1 - y0, z1 - z0
    expr = "%s*%s*%s" % (f(dx), f(dy), f(dz))
    return Prim("box", expr, dx * dy * dz, [x0, y0, z0, x1, y1, z1])


def cyl(cx, cy, r, z0, z1):
    expr = "pi*%s**2*%s" % (f(r), f(z1 - z0))
    return Prim("cyl", expr, PI * r * r * (z1 - z0),
                [cx - r, cy - r, z0, cx + r, cy + r, z1])


def ring(cx, cy, ro, ri, z0, z1):
    expr = "pi*(%s**2-%s**2)*%s" % (f(ro), f(ri), f(z1 - z0))
    return Prim("ring", expr, PI * (ro * ro - ri * ri) * (z1 - z0),
                [cx - ro, cy - ro, z0, cx + ro, cy + ro, z1])


def slot(cx, cy, length, width, z0, z1):
    """An obround (stadium) solid: rectangle ``length - width`` plus two half
    discs of diameter ``width``.  Area is computed here, so the case cannot be
    typed wrong -- the C412 mistake was writing the two end discs as FULL
    cylinders on top of the rectangle, which double-counts one disc."""
    r = width / 2.0
    area = (length - width) * width + PI * r * r
    expr = "((%s-%s)*%s + pi*%s**2)*%s" % (
        f(length), f(width), f(width), f(r), f(z1 - z0))
    return Prim("slot", expr, area * (z1 - z0),
                [cx - length / 2.0, cy - width / 2.0, z0,
                 cx + length / 2.0, cy + width / 2.0, z1])


def cone(cx, cy, r1, r2, z0, z1):
    """Solid frustum, r1 at z0, r2 at z1."""
    h = z1 - z0
    expr = "pi*%s/3*(%s**2+%s*%s+%s**2)" % (f(h), f(r1), f(r1), f(r2), f(r2))
    rmax = max(r1, r2)
    return Prim("cone", expr, PI * h / 3.0 * (r1 * r1 + r1 * r2 + r2 * r2),
                [cx - rmax, cy - rmax, z0, cx + rmax, cy + rmax, z1])


def _bore(p, host_index):
    """Mark ``p`` as sitting inside the hole of additive primitive ``host_index``."""
    p.in_bore = host_index
    return p


def cut(p):
    """The same shape, subtracting."""
    return Prim(p.kind, p.expr, p.vol, p.box, add=False)


def f(v):
    """A number as it should appear inside a formula."""
    if abs(v - round(v)) < 1e-9:
        return "%d" % round(v)
    return repr(round(v, 4))


# --------------------------------------------------------------------------
# validation -- this is the part that makes the library trustworthy
# --------------------------------------------------------------------------
def interior_overlap(a, b):
    """Do two axis-aligned boxes share interior volume?"""
    return (min(a[3], b[3]) - max(a[0], b[0]) > 1e-9
            and min(a[4], b[4]) - max(a[1], b[1]) > 1e-9
            and min(a[5], b[5]) - max(a[2], b[2]) > 1e-9)


def overlap_volume(a, b):
    """Volume of the intersection of two axis-aligned boxes (0 if disjoint)."""
    dx = min(a[3], b[3]) - max(a[0], b[0])
    dy = min(a[4], b[4]) - max(a[1], b[1])
    dz = min(a[5], b[5]) - max(a[2], b[2])
    if dx <= 0 or dy <= 0 or dz <= 0:
        return 0.0
    return dx * dy * dz


def touches(a, b):
    """Shared boundary at least (or interior overlap) -- so they fuse."""
    return (min(a[3], b[3]) - max(a[0], b[0]) >= -1e-9
            and min(a[4], b[4]) - max(a[1], b[1]) >= -1e-9
            and min(a[5], b[5]) - max(a[2], b[2]) >= -1e-9)


def contains(outer, inner):
    return all(outer[i] - 1e-9 <= inner[i] and inner[i + 3] <= outer[i + 3] + 1e-9
               for i in range(3))


def union_box(boxes):
    return [min(b[0] for b in boxes), min(b[1] for b in boxes),
            min(b[2] for b in boxes), max(b[3] for b in boxes),
            max(b[4] for b in boxes), max(b[5] for b in boxes)]


def validate(cid, prims):
    """Return a list of reasons this case must not be written."""
    bad = []
    adds = [p for p in prims if p.add]
    cuts = [p for p in prims if not p.add]
    if not adds:
        return ["no additive primitive"]

    # 1. formulas evaluate back to the volumes they claim
    for i, p in enumerate(prims):
        try:
            got = recipes.evaluate(p.expr, {"pi": PI})
        except Exception as exc:
            bad.append("prim %d formula does not evaluate: %s" % (i, exc))
            continue
        if abs(float(got) - p.vol) > 1e-6 * max(1.0, abs(p.vol)):
            bad.append("prim %d formula %.6f != derived %.6f"
                       % (i, float(got), p.vol))

    # 2. additive primitives must not overlap (a sign sum is only right then)
    for i in range(len(adds)):
        for j in range(i + 1, len(adds)):
            if adds[i].in_bore == j or adds[j].in_bore == i:
                continue
            if interior_overlap(adds[i].box, adds[j].box):
                bad.append("adds %d and %d overlap: %r / %r"
                           % (i, j, adds[i].box, adds[j].box))

    # 3. a cut must land inside the part and must actually meet material.
    #    Containment inside ONE additive piece is too strict: a through hole in a
    #    stepped shaft legitimately spans both steps.  What matters is that the
    #    cut is inside the part's overall extent and touches something.
    union = union_box([a.box for a in adds])
    for i, c in enumerate(cuts):
        if not contains(union, c.box):
            bad.append("cut %d leaves the part: %r outside %r"
                       % (i, c.box, union))
        elif not any(touches(a.box, c.box) for a in adds):
            bad.append("cut %d touches nothing -- it would remove no material: %r"
                       % (i, c.box))

    # 3b. two cuts must not be subtracted twice.
    #
    #     This is the rule that was missing when wave 5 went in with C412 and
    #     C413 wrong: a slot modelled as rect + two FULL end cylinders, and a
    #     counterbore whose through-hole overlapped its own sink.  Both
    #     over-subtracted, and the additive-only overlap test above cannot see
    #     it.  A negative volume only catches it if the error happens to exceed
    #     the part, which for a hole it never does.
    for i in range(len(cuts)):
        for j in range(i + 1, len(cuts)):
            if interior_overlap(cuts[i].box, cuts[j].box):
                shared = overlap_volume(cuts[i].box, cuts[j].box)
                bad.append(
                    "cuts %d and %d overlap by %.3f mm3 of bounding box -- a "
                    "shared region would be subtracted TWICE (model the union "
                    "as one primitive, or subtract the outer and add the inner "
                    "back): %r / %r"
                    % (i, j, shared, cuts[i].box, cuts[j].box))

    # 4. the part must be ONE solid: all adds connected through touching
    n = len(adds)
    seen = {0}
    changed = True
    while changed:
        changed = False
        for i in range(n):
            if i in seen:
                continue
            if any(touches(adds[i].box, adds[j].box) for j in seen):
                seen.add(i)
                changed = True
    if len(seen) != n:
        bad.append("%d of %d pieces do not touch the rest -- bodies would be > 1"
                   % (n - len(seen), n))

    # 5. volume vs bbox
    vol = sum(p.vol if p.add else -p.vol for p in prims)
    if vol <= 0:
        bad.append("net volume %.3f <= 0" % vol)
    if adds:
        bb = union_box([p.box for p in adds])
        bv = (bb[3] - bb[0]) * (bb[4] - bb[1]) * (bb[5] - bb[2])
        if vol > bv * 1.005:
            bad.append("volume %.1f exceeds bbox volume %.1f" % (vol, bv))
    return bad


# --------------------------------------------------------------------------
# a turn = primitives, with the expected values derived from them
# --------------------------------------------------------------------------
class Turn(object):
    def __init__(self, sentence, prims, exec_kind="incr", extra=None, note=None):
        self.sentence = sentence
        self.prims = prims
        self.exec_kind = exec_kind
        self.extra = extra or {}
        self.note = note

    def contact_shortfall(self):
        """Volume the documented 1 mm fusion intrusion may add (SW-026).

        Two additive pieces that touch on a face with zero overlap will not fuse
        unless one intrudes 1 mm into the other, and that intrusion is real
        material.  The shortfall is that intrusion volume, so a tolerance derived
        from it is exactly as wide as the recipe and no wider.
        """
        adds = [p for p in self.prims if p.add]
        total = 0.0
        for i in range(len(adds)):
            for j in range(i + 1, len(adds)):
                if interior_overlap(adds[i].box, adds[j].box):
                    continue
                if not touches(adds[i].box, adds[j].box):
                    continue
                a, b = adds[i].box, adds[j].box
                dx = min(a[3], b[3]) - max(a[0], b[0])
                dy = min(a[4], b[4]) - max(a[1], b[1])
                dz = min(a[5], b[5]) - max(a[2], b[2])
                # the shared face area: the two non-degenerate extents
                dims = sorted([max(0.0, dx), max(0.0, dy), max(0.0, dz)])
                area = dims[1] * dims[2]
                total += area * 1.0
        return total

    def expect(self):
        vol = sum(p.vol if p.add else -p.vol for p in self.prims)
        adds = [p for p in self.prims if p.add]
        short = self.contact_shortfall()
        tol = 0.5
        if short > 0 and vol > 0:
            tol = max(0.5, round(short / vol * 100.0 + 0.5, 2))
        e = {"volume_mm3": "=" + " ".join(
            (("+ " if p.add else "- ") + p.expr) for p in self.prims).lstrip("+ "),
             "tol_pct": tol,
             "bbox_mm": [round(v, 3) for v in union_box([p.box for p in adds])],
             "bbox_tol_mm": 1.0,
             "bodies": 1,
             "exec": self.exec_kind,
             "status": "built"}
        e.update(self.extra)
        # a negative net volume would make the expression start with "- "
        if vol >= 0:
            e["volume_mm3"] = "=" + e["volume_mm3"][1:]
        return e


def case(cid, family, why, turns, cites=None):
    return {"id": cid, "family": family, "why": why,
            "turns": [{"sentence": t.sentence, "expect": t.expect()}
                      for t in turns],
            "cites": cites or [],
            "generated_on": "2026-11-19",
            "generated_by": "runs/batch/_gen_wave5_cases.py"}


# --------------------------------------------------------------------------
# the cases
# --------------------------------------------------------------------------
OUT = []


def add(cid, family, why, turns, cites=None):
    OUT.append((cid, family, why, turns, cites))


# ------------------------------------------------------------- base-solid ---
# Stacked plates: the offset value is the z of the contact face.
for cid, L, W, T, n in (("C401", 200, 150, 20, 3), ("C402", 120, 120, 15, 4)):
    prims, turns = [], []
    for k in range(n):
        prims = prims + [box(-L / 2.0, -W / 2.0, k * T, L / 2.0, W / 2.0, (k + 1) * T)]
        s = ("建一块 %d×%d×%d 的平板，中心在原点，底面在 z=0" % (L, W, T) if k == 0
             else "在这块板顶面（z=%d）再叠一块 %d×%d×%d 的板，占 z %d..%d"
                  % (k * T, L, W, T, k * T, (k + 1) * T))
        turns.append(Turn(s, list(prims), "replay" if k == 0 else "incr"))
    add(cid, "base-solid",
        "%d 层 %d×%d×%d 叠板：每次偏移值都是上一层的顶面 z，考 F3 的最简形式"
        % (n, L, W, T), turns, ["SW-053"])

# plate + one centred boss (boss sits on the plate, does not enter it)
for cid, L, W, T, d, h in (("C403", 200, 200, 15, 40, 60),
                           ("C404", 160, 120, 12, 50, 38)):
    p1 = box(-L / 2.0, -W / 2.0, 0, L / 2.0, W / 2.0, T)
    p2 = cyl(0, 0, d / 2.0, T, T + h)
    add(cid, "base-solid",
        "板 %d×%d×%d + 中心 φ%d 凸台高 %d（从 z=%d 长到 z=%d）"
        % (L, W, T, d, h, T, T + h),
        [Turn("建一块 %d×%d×%d 的平板，中心在原点，底面在 z=0" % (L, W, T),
              [p1], "replay"),
         Turn("在板顶面中心做一个 φ%d 的圆柱凸台，从 z=%d 长到 z=%d"
              % (d, T, T + h), [p1, p2])],
        ["SW-053"])

# two bosses of different heights on one plate
p1 = box(-150, -100, 0, 150, 100, 12)
b1 = cyl(-80, 0, 15, 12, 62)
b2 = cyl(80, 0, 10, 12, 92)
add("C405", "base-solid",
    "底板 + 两个高度不同的凸台（φ30 到 z=62、φ20 到 z=92）：两个不同的偏移值",
    [Turn("建一块 300×200×12 的底板，中心在原点，底面在 z=0", [p1], "replay"),
     Turn("在底板顶面 x=-80 处做一个 φ30 的凸台，从 z=12 长到 z=62",
          [p1, b1]),
     Turn("再在底板顶面 x=80 处做一个 φ20 的凸台，从 z=12 长到 z=92",
          [p1, b1, b2])],
    ["SW-053"])

# L bracket = two boxes sharing a face
p1 = box(0, 0, 0, 100, 80, 15)
p2 = box(0, 0, 15, 15, 80, 90)
add("C406", "base-solid",
    "L 形支架 = 底板 100×80×15 + 竖板 15×80×75：两块必须真的相接",
    [Turn("建一块 100×80×15 的底板，一角在原点，占 x 0..100、y 0..80、z 0..15",
          [p1], "replay"),
     Turn("在底板的 x=0 那一端立一块 15×80 的竖板，占 x 0..15、z 15..90，"
          "与底板贴合成一个实体", [p1, p2])],
    ["SW-015"])

# T block = 3 stacked boxes of decreasing footprint
p1 = box(-100, -60, 0, 100, 60, 20)
p2 = box(-60, -40, 20, 60, 40, 50)
p3 = box(-25, -25, 50, 25, 25, 80)
add("C407", "base-solid",
    "三级台阶块（100×60 → 60×40 → 25×25）：每级都坐在下一级顶面上",
    [Turn("建一块 200×120×20 的块，中心在原点，底面在 z=0", [p1], "replay"),
     Turn("在它顶面正中叠一块 120×80×30 的块，占 z 20..50", [p1, p2]),
     Turn("再在顶面正中叠一块 50×50×30 的块，占 z 50..80", [p1, p2, p3])],
    ["SW-015"])

# ----------------------------------------------------------------- holes ---
# The sentence's diameter is DERIVED from the radius list below, never typed
# twice: C409 shipped with "φ10" in the sentence and r=6 in the formula, so the
# model drew the right holes and the case called them wrong.
HOLE = [("C408", 100, 100, 10, [(30, 30, 5), (-30, -30, 5)], 2),
        ("C409", 140, 90, 12, [(50, 30, 6), (-50, 30, 6), (50, -30, 6),
                               (-50, -30, 6)], 4)]
for cid, L, W, T, holes, nh in HOLE:
    base = box(-L / 2.0, -W / 2.0, 0, L / 2.0, W / 2.0, T)
    prims = [base]
    turns = [Turn("建一块 %d×%d×%d 的平板，中心在原点，底面在 z=0" % (L, W, T),
                  [base], "replay")]
    radii = sorted({r for _, _, r in holes})
    if len(radii) != 1:
        raise SystemExit("%s: mixed radii %r -- the sentence cannot say one "
                         "diameter" % (cid, radii))
    dia = int(round(2 * radii[0]))
    s = "在板上打 %d 个 φ%d 的贯穿通孔，" % (nh, dia)
    s += "孔心分别在 " + "、".join("(%d, %d)" % (x, y) for x, y, _ in holes)
    for x, y, r in holes:
        prims = prims + [cut(cyl(x, y, r, 0, T))]
    turns.append(Turn(s, list(prims)))
    add(cid, "holes", "板 + %d 个 φ%d 通孔（%d 个轮廓）"
        % (nh, dia, nh), turns,
        ["SW-049"])

# blind holes of two depths on one plate
base = box(-75, -50, 0, 75, 50, 25)
h1 = cut(cyl(-40, 0, 5, 15, 25))
h2 = cut(cyl(40, 0, 8, 5, 25))
add("C410", "holes",
    "板 150×100×25 上两个盲孔，深度不同（φ10×10 与 φ16×20）：盲孔不能贯穿",
    [Turn("建一块 150×100×25 的平板，中心在原点，底面在 z=0", [base], "replay"),
     Turn("在 x=-40 处从顶面挖一个 φ10、深 10 的盲孔（z 15..25）", [base, h1]),
     Turn("再在 x=40 处从顶面挖一个 φ16、深 20 的盲孔（z 5..25）",
          [base, h1, h2])],
    ["SW-029"])

# cylinder with an axial through hole
c1 = cyl(0, 0, 40, 0, 60)
c2 = cut(cyl(0, 0, 15, 0, 60))
add("C411", "holes",
    "φ80×60 圆盘中心挖 φ30 贯穿孔：圆柱减去同心圆柱",
    [Turn("做一个 φ80×60 的实心圆盘，轴线沿 Z，底面在 z=0", [c1], "replay"),
     Turn("在中心挖一个 φ30 的贯穿通孔", [c1, c2])],
    ["SW-021"])

# plate with a through slot (obround): two semicircles + rectangle
base = box(-60, -40, 0, 60, 40, 12)
L, W = 80, 16                        # slot centre line length, slot width
sl = cut(slot(0, 0, L + W, W, 0, 12))    # overall length 96 = 80 + 16
add("C412", "holes",
    "腰形孔（长 80 宽 16 的通槽）= 矩形 + 两个半圆端头：一块草图一次切",
    [Turn("建一块 120×80×12 的平板，中心在原点，底面在 z=0", [base], "replay"),
     Turn("在板中心开一个腰形通槽：总长 96、槽宽 16（中间矩形长 80、"
          "两端各一个 R8 半圆），沿 x 方向", [base, sl])],
    ["SC-018"])

# counterbore (flat-bottomed): φ20 down 5, then φ10 through
base = box(-50, -50, 0, 50, 50, 20)
cb = cut(cyl(0, 0, 10, 15, 20))       # phi20 counterbore, z 15..20
thr = cut(cyl(0, 0, 5, 0, 15))        # phi10 below it only, z 0..15 --
                                      # sharing the z 15..20 core would
                                      # subtract it twice
add("C413", "holes",
    "沉头孔（平底）：φ20 深 5 的沉孔 + φ10 贯穿 —— 两级圆柱，不是锥",
    [Turn("建一块 100×100×20 的平板，中心在原点，底面在 z=0", [base], "replay"),
     Turn("在板中心做一个沉头孔：上面 φ20 深 5 的沉孔，中间 φ10 一直贯穿到底",
          [base, cb, thr])],
    ["SW-035"])

# two rows of holes on one plate, added in two turns
base = box(-80, -60, 0, 80, 60, 10)
row1 = [cut(cyl(x, 30, 5, 0, 10)) for x in (-50, -25, 0, 25, 50)]
row2 = [cut(cyl(x, -30, 5, 0, 10)) for x in (-50, -25, 0, 25, 50)]
add("C414", "holes",
    "同一块板两排各 5 个 φ10 孔，分两轮切：第二轮是纯追加",
    [Turn("建一块 160×120×10 的平板，中心在原点，底面在 z=0", [base], "replay"),
     Turn("在 y=30 一排打 5 个 φ10 贯穿孔，x 从 -50 到 50 每 25 一个",
          [base] + row1),
     Turn("再在 y=-30 一排打 5 个同样的 φ10 贯穿孔", [base] + row1 + row2)],
    ["SW-049"])

# --------------------------------------------------------------- revolve ---
# stepped shaft, 3 steps, one profile
steps = [(0, 30, 30), (30, 20, 40), (70, 25, 30)]     # z0, r, length
prims = [cyl(0, 0, r, z0, z0 + ln) for z0, r, ln in steps]
add("C415", "revolve",
    "三段阶梯轴 φ60×30 → φ40×40 → φ50×30（单个回转轮廓画全部段）",
    [Turn("做一根三段阶梯轴，轴线沿 Z，底面在 z=0："
          "第一段 φ60 长 30，第二段 φ40 长 40，第三段 φ50 长 30，总长 100",
          prims, "replay")],
    ["SC-012"])

# disc with a chamfered rim made by a revolve profile (2 frusta + cylinder)
p1 = cone(0, 0, 36, 40, 0, 4)          # bottom chamfer
p2 = cyl(0, 0, 40, 4, 36)
p3 = cone(0, 0, 40, 36, 36, 40)        # top chamfer
add("C416", "revolve",
    "φ80×40 圆盘上下各 4×45° 倒棱（用回转轮廓一次做出来，比倒角特征可靠）",
    [Turn("做一个 φ80×40 的圆盘，轴线沿 Z，底面在 z=0，"
          "上下两个外缘各有一个 4×45° 的倒棱", [p1, p2, p3], "replay")],
    ["SC-012", "SW-048"])

# ring offset away from the sketch plane
r1 = ring(0, 0, 200, 150, 200, 230)
add("C417", "revolve",
    "圆环 φ400/φ300 轴向 30，悬空在 z 200..230：偏移值远离草图面",
    [Turn("做一个圆环：外径 φ400、内径 φ300、轴向厚 30，占 z 200..230，轴线沿 Z",
          [r1], "replay")],
    ["SW-053"])

# shaft with a rectangular groove
s1 = cyl(0, 0, 30, 0, 100)
g1 = cut(ring(0, 0, 30, 24, 44, 56))
add("C418", "revolve",
    "φ60×100 轴上开一圈矩形环槽（宽 12、径向深 6，槽中心 z=50）",
    [Turn("做一根 φ60×100 的实心圆柱，轴线沿 Z，底面在 z=0", [s1], "replay"),
     Turn("在圆柱外圆 z=44..56 之间开一圈矩形环槽，径向深 6（槽底 φ48）",
          [s1, g1])],
    ["SC-015"])

# stepped shaft with an axial through hole
s = [cyl(0, 0, 25, 0, 40), cyl(0, 0, 18, 40, 90)]
hole = cut(cyl(0, 0, 8, 0, 90))
add("C419", "revolve",
    "两段阶梯轴 φ50×40 + φ36×50，中心 φ16 贯穿孔",
    [Turn("做一根两段阶梯轴，轴线沿 Z，底面在 z=0："
          "第一段 φ50 长 40，第二段 φ36 长 50", s, "replay"),
     Turn("沿轴线钻一个 φ16 的贯穿通孔", s + [hole])],
    ["SC-012"])

# solid cone frustum
cf = cone(0, 0, 60, 25, 0, 80)
add("C420", "revolve",
    "实心圆台 φ120 → φ50，高 80（半径线性变化，一次回转）",
    [Turn("做一个实心圆台，轴线沿 Z，底面在 z=0：底面直径 φ120，"
          "顶面直径 φ50，高 80", [cf], "replay")],
    ["SC-013"])

# ------------------------------------------------------------- thin-wall ---
TUBE = [("C421", 200, 4, 150), ("C422", 320, 6, 240)]
for cid, od, t, h in TUBE:
    tb = ring(0, 0, od / 2.0, od / 2.0 - t, 0, h)
    add(cid, "thin-wall", "薄壁筒 φ%d 壁厚 %d 高 %d" % (od, t, h),
        [Turn("做一个薄壁圆筒，轴线沿 Z，底面在 z=0：外径 φ%d、壁厚 %d、高 %d"
              % (od, t, h), [tb], "replay")],
        ["SC-006"])

# tube + end plate at the bottom, then again at the top
tb = ring(0, 0, 100, 96, 0, 120)
bp = cyl(0, 0, 100, -8, 0)
tp = cyl(0, 0, 100, 120, 128)
add("C423", "thin-wall",
    "薄壁筒 φ200 壁厚 4 高 120，下端一块 φ200×8 的底板，再在上端加一块顶板",
    [Turn("做一个薄壁圆筒：外径 φ200、壁厚 4、高 120，占 z 0..120，轴线沿 Z",
          [tb], "replay"),
     Turn("在筒的下端外接一块 φ200、厚 8 的圆板，占 z -8..0，与筒连成一个实体",
          [tb, bp]),
     Turn("再在筒的上端外接一块 φ200、厚 8 的圆板，占 z 120..128",
          [tb, bp, tp])],
    ["SC-010"])

# flange: ring plate with 6 bolt holes
fl = ring(0, 0, 120, 60, 0, 16)
holes = [cut(cyl(90 * math.cos(math.radians(a)), 90 * math.sin(math.radians(a)),
                 7, 0, 16)) for a in range(0, 360, 60)]
add("C424", "thin-wall",
    "法兰盘 φ240/φ120 厚 16，φ180 分布圆上 6×φ14 螺栓孔",
    [Turn("做一个法兰盘：外径 φ240、内径 φ120、厚 16，占 z 0..16，轴线沿 Z",
          [fl], "replay"),
     Turn("在 φ180 的分布圆上均匀打 6 个 φ14 的贯穿螺栓孔，"
          "第一个在 x=90、y=0", [fl] + holes)],
    ["SC-010", "SW-049"])

# tube with two internal partitions
tb = ring(0, 0, 80, 75, 0, 150)
d1 = _bore(cyl(0, 0, 75, 40, 48), 0)
d2 = _bore(cyl(0, 0, 75, 100, 108), 0)
add("C425", "thin-wall",
    "薄壁筒 φ160 壁厚 5 高 150，内壁 z=40..48 与 z=100..108 两道实心隔板",
    [Turn("做一个薄壁圆筒：外径 φ160、壁厚 5、高 150，占 z 0..150，轴线沿 Z",
          [tb], "replay"),
     Turn("在筒内壁 z=40..48 之间加一圈实心隔板（φ150×8），与筒连成一体",
          [tb, d1]),
     Turn("再在 z=100..108 之间加第二道同样的隔板", [tb, d1, d2])],
    ["SC-006"])

# short thick ring (collar) on a shaft -- still a two-circle extrude
sh = cyl(0, 0, 40, 0, 120)
cl = _bore(ring(0, 0, 70, 40, 40, 60), 0)
add("C426", "thin-wall",
    "φ80×120 轴上套一个 φ140/φ80 厚 20 的轴环（z 40..60）",
    [Turn("做一根 φ80×120 的实心圆柱，轴线沿 Z，底面在 z=0", [sh], "replay"),
     Turn("在轴上 z=40..60 套一个外径 φ140、内孔 φ80 的轴环，与轴连成一个实体",
          [sh, cl])],
    ["SC-006"])

# ----------------------------------------------------------------- frame ---
FRAME = [("C427", 400, 300, 15, 2, 20, 60, None),
         ("C428", 300, 300, 12, 4, 20, 50, (280, 280, 12))]
for cid, L, W, T, np_, sq, h, top in FRAME:
    base = box(-L / 2.0, -W / 2.0, 0, L / 2.0, W / 2.0, T)
    posts = []
    # explicit, and checked for duplicates below -- the additive-id version
    # (-L/2+150, L/2-150) collapsed to the same x=0 for L=300 and stacked two
    # posts in one place.
    xs = [-L / 2.0 + 60, L / 2.0 - 60] if np_ == 2 else \
         [-L / 2.0 + 60, -L / 2.0 / 3.5, L / 2.0 / 3.5, L / 2.0 - 60]
    ys = [0] if np_ == 2 else [-W / 2.0 + 40, W / 2.0 - 40]
    for x in xs:
        for y in ys:
            posts.append(box(x - sq / 2.0, y - sq / 2.0, T,
                             x + sq / 2.0, y + sq / 2.0, T + h))
    prims = [base]
    turns = [Turn("建一块 %d×%d×%d 的底板，中心在原点，底面在 z=0" % (L, W, T),
                  [base], "replay")]
    for k, p in enumerate(posts):
        prims = prims + [p]
        turns.append(Turn("在底板顶面（z=%d）立第 %d 根 %d×%d 的方柱，"
                          "高 %d（到 z=%d），中心在 (%d, %d)"
                          % (T, k + 1, sq, sq, h, T + h,
                             (p.box[0] + p.box[3]) / 2.0,
                             (p.box[1] + p.box[4]) / 2.0),
                          list(prims)))
    if top:
        tl, tw, tt = top
        tp_ = box(-tl / 2.0, -tw / 2.0, T + h, tl / 2.0, tw / 2.0, T + h + tt)
        prims = prims + [tp_]
        turns.append(Turn("在 %d 根柱顶上盖一块 %d×%d×%d 的顶板，占 z %d..%d"
                          % (len(posts), tl, tw, tt, T + h, T + h + tt),
                          list(prims)))
    add(cid, "frame",
        "底板 + %d 根 %d 方柱%s" % (len(posts), sq,
                                   " + 偏移顶板" if top else "：纯追加"),
        turns, ["SC-011"])

# two-level frame: plate, 4 posts, mid plate, 4 short posts, top plate
L, W, T = 320, 220, 14
base = box(-L / 2.0, -W / 2.0, 0, L / 2.0, W / 2.0, T)
low = []
for x in (-120, 120):
    for y in (-70, 70):
        low.append(box(x - 10, y - 10, T, x + 10, y + 10, T + 46))
mid = box(-140, -100, T + 46, 140, 100, T + 58)
up = []
for x in (-100, 100):
    for y in (-60, 60):
        up.append(box(x - 8, y - 8, T + 58, x + 8, y + 8, T + 58 + 32))
top = box(-140, -100, T + 58 + 32, 140, 100, T + 58 + 32 + 12)
add("C429", "frame",
    "两层框架：底板 + 4 柱 + 中层板 + 4 短柱 + 顶层板（5 次追加，全部有偏移）",
    [Turn("建一块 320×220×14 的底板，中心在原点，底面在 z=0", [base], "replay"),
     Turn("在底板顶面立 4 根 20×20 的方柱，中心在 (±120, ±70)，"
          "从 z=14 长到 z=60", [base] + low),
     Turn("在 4 根柱顶上盖一块 280×200×12 的中层板，占 z 60..72",
          [base] + low + [mid]),
     Turn("在中层板顶面立 4 根 16×16 的方柱，中心在 (±100, ±60)，"
          "从 z=72 长到 z=104", [base] + low + [mid] + up),
     Turn("在 4 根短柱顶上盖一块 280×200×12 的顶层板，占 z 104..116",
          [base] + low + [mid] + up + [top])],
    ["SC-011"])

# a frame whose posts are staggered so the top plate has an overhang
L, W, T = 360, 240, 14
base = box(-L / 2.0, -W / 2.0, 0, L / 2.0, W / 2.0, T)
posts = [box(-150, -40, T, -110, 0, T + 56), box(110, 0, T, 150, 40, T + 56)]
add("C430", "frame",
    "两根偏置立柱（对角布置）撑一块大顶板：柱不在板中心，验证柱子坐标写对",
    [Turn("建一块 360×240×14 的底板，中心在原点，底面在 z=0", [base], "replay"),
     Turn("在底板顶面 x=-150..-110、y=-40..0 处立一根 40×40 的方柱，"
          "从 z=14 长到 z=70", [base, posts[0]]),
     Turn("再在 x=110..150、y=0..40 处立一根同样的 40×40 方柱，"
          "从 z=14 长到 z=70", [base] + posts),
     Turn("在两根柱顶上盖一块 340×220×12 的顶板，占 z 70..82",
          [base] + posts + [box(-170, -110, 70, 170, 110, 82)])],
    ["SC-011"])

# block frame: a square tube standing on a plate
base = box(-120, -120, 0, 120, 120, 16)
tube = ring(0, 0, 80, 70, 16, 216)
add("C431", "frame",
    "方形底板 + 圆筒立柱（R80/70 高 200）：典型支架",
    [Turn("建一块 240×240×16 的底板，中心在原点，底面在 z=0", [base], "replay"),
     Turn("在底板中心立一个圆筒：外径 φ160、内径 φ140、从 z=16 长到 z=216",
          [base, tube])],
    ["SC-009"])

# ------------------------------------------------------------ rib-fillet ---
# Triangular gusset = two triangular prisms (expressed as boxes with a known
# half-volume each, kept as record-only because a triangle's volume depends on
# how the model draws it)
base = box(-100, -60, 0, 100, 60, 15)
add("C432", "rib-fillet",
    "底板 + 两块三角筋（体积只记录不判定：三角轮廓怎么画取决于模型）",
    [{"sentence": "建一块 200×120×15 的底板，中心在原点，底面在 z=0",
      "expect": {"volume_mm3": "=200*120*15", "tol_pct": 0.5,
                 "bbox_mm": [-100, -60, 0, 100, 60, 15], "exec": "replay",
                 "status": "built", "bodies": 1}},
     {"sentence": "在底板顶面沿 x 方向立一块三角筋：底边长 60、高 50、厚 12，"
                  "贴在 y=-60 那一侧，从 z=15 起",
      "expect": {"status": "built", "bodies": 1, "steps_min": 2,
                 "bbox_mm": [-100, -60, 0, 100, 60, 65], "bbox_tol_mm": 2.0,
                 "exec": "either"}}],
    ["SC-020", "SW-041"])

# fillet on a plate: volume change is tiny, so the judgement is bbox + tree
add("C433", "rib-fillet",
    "方块四条竖棱倒 3×45° 角：体积变化 < 0.5%，只看包围盒与特征树",
    [{"sentence": "建一个 60×40×20 的方块，中心在原点，底面在 z=0",
      "expect": {"volume_mm3": "=60*40*20", "tol_pct": 0.5,
                 "bbox_mm": [-30, -20, 0, 30, 20, 20], "exec": "replay",
                 "status": "built", "bodies": 1}},
     {"sentence": "给这个方块的四条竖棱倒 3×45° 的角",
      "expect": {"status": "built", "bodies": 1, "steps_min": 2,
                 "bbox_mm": [-30, -20, 0, 30, 20, 20],
                 "exec": "either"}}],
    ["SC-008", "SW-032"])

# round plate with a filleted rim (record-only volume)
add("C434", "rib-fillet",
    "φ100×20 圆盘外缘 4mm 圆角：只判包围盒、实体数与特征树",
    [{"sentence": "做一个 φ100×20 的圆盘，轴线沿 Z，底面在 z=0",
      "expect": {"volume_mm3": "=pi*50**2*20", "tol_pct": 0.5,
                 "bbox_mm": [-50, -50, 0, 50, 50, 20], "exec": "replay",
                 "status": "built", "bodies": 1}},
     {"sentence": "给圆盘上下两个外缘各倒一个 4mm 的圆角",
      "expect": {"status": "built", "bodies": 1, "steps_min": 2,
                 "bbox_mm": [-50, -50, 0, 50, 50, 20],
                 "exec": "either"}}],
    ["SW-048"])

# --------------------------------------------------------- record: chat/gap ---
OUT_EXTRA = [
    # Rule 6 of SYSTEM_HEAD: missing sizes are FILLED IN and recorded in
    # `inferred` -- so this is a build, not a clarify.  My first version asked
    # for clarify and contradicted both the manual and case C023.
    {"id": "C435", "family": "base-solid",
     "why": ("完全没给尺寸：按手册第 6 条必须补默认值并写进 inferred，"
             "所以判定是 built（不是 clarify）—— 但必须真的建出一个实体"),
     "turns": [{"sentence": "帮我建一个零件，长宽高你看着办",
                "expect": {"status": "built", "bodies": 1, "steps_min": 1,
                           "exec": "replay"}}],
     "cites": ["SW-015"]},
    {"id": "C436", "family": "base-solid",
     "why": "要求装配体：超出现有能力，必须 gap 而不是硬建",
     "turns": [{"sentence": "把两个零件装配到一起，加三个螺栓固定",
                "expect": {"status": "gap"}}],
     "cites": ["SW-009"]},
]


# --------------------------------------------------------------------------
# write
# --------------------------------------------------------------------------
def build_all():
    """(id, family, object) for everything this generator produces."""
    out = []
    for cid, family, why, turns, cites in OUT:
        if turns and isinstance(turns[-1], dict):
            # a hand-written turn (record-only expectations that primitives
            # cannot express).  Nothing to validate -- it declares no volume
            # formula, only bbox/status.
            obj = {"id": cid, "family": family, "why": why,
                   "turns": list(turns), "cites": cites or [],
                   "generated_on": "2026-11-19",
                   "generated_by": "runs/batch/_gen_wave5_cases.py"}
            out.append((cid, family, obj,
                        {"volume_mm3": None, "bbox_mm": None}))
            continue
        allprims = turns[-1].prims
        out.append((cid, family, case(cid, family, why, turns, cites), allprims))
    for c in OUT_EXTRA:
        # dict turns with no geometry: nothing to validate
        out.append((c["id"], c["family"], c, {"volume_mm3": None}))
    return out


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry", action="store_true")
    a = ap.parse_args(argv)

    items = build_all()
    fails = 0
    for cid, family, obj, allprims in items:
        if isinstance(allprims, list):
            bad = validate(cid, allprims)
            if bad:
                fails += 1
                print("%-6s REFUSED" % cid)
                for b in bad:
                    print("        %s" % b)
                continue
        path = os.path.join(CASES, family, "%s_w5.json" % cid)
        if not a.dry:
            io.open(path, "w", encoding="utf-8", newline="\n").write(
                json.dumps(obj, ensure_ascii=False, indent=1) + "\n")
        print("%-6s %-12s %d turn(s)  %s" % (cid, family, len(obj["turns"]),
                                             (obj.get("why") or "")[:44]))
    print("\n%d written, %d refused" % (len(items) - fails, fails))
    return 1 if fails else 0


if __name__ == "__main__":
    raise SystemExit(main())
