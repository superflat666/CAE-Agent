# -*- coding: utf-8 -*-
"""What is actually inside a solid.step?  Bounding box from its own entities.

The surface-type count (planes vs cylinders) is a hint; the coordinates are the
fact: a 100 mm cube centred on the origin spans x,y in [-50, 50] and z in
[0, 100]; a phi-70/phi-50 x 90 sleeve spans [-35, 35] and z in [0, 90].

Version 2 (2026-11-10).  Version 1 measured only CARTESIAN_POINTs and so
reported the sleeve as 70x0x90: SolidWorks writes a full circle as one closed
edge whose endpoints both lie on the same radial line, and the rest of the
circle exists only as CIRCLE('NONE', #axis, r).  The y extent came out as zero
and a correctly exported tube was called "WRONG geometry".

Version 3 (2026-11-18).  Version 2 then expanded EVERY circle by its full radius
in every perpendicular direction -- exact for a closed circular edge, wrong for
a partial arc.  Measured on a correctly built hemisphere D100 (batch case C007,
run 20261117_172522): SolidWorks measured z in [0, 50], this module reported
z in [-50, 50], and the export guard refused a part that was right.

The cure is that STEP already says how much of the circle each edge uses:

    #148 = CIRCLE ('NONE', #82, 50.0)
    #44  = EDGE_CURVE ('NONE', #113, #96, #148, .T.)

EDGE_CURVE's two VERTEX_POINTs are the arc's endpoints.  So the expansion now
follows the actual arc, and a circle whose two endpoints coincide (a tube rim)
still expands fully -- the behaviour version 2 was written for is preserved.

Walking the arc in ARC_STEPS samples rather than solving for the analytic
extremum keeps the code readable: at r = 50 a half-degree step is off by
r*(1-cos 0.25deg) = 0.005 mm, two orders of magnitude inside the 0.6 mm
tolerance the export guard applies.
"""
import math
import re
import sys
from pathlib import Path

NUM = r"[-+]?[0-9.]+(?:[Ee][-+]?[0-9]+)?"
TRIPLE = (r"\(\s*(" + NUM + r")\s*,\s*(" + NUM + r")\s*,\s*(" + NUM
          + r")\s*\)")
POINT = re.compile(r"CARTESIAN_POINT\s*\(\s*'[^']*'\s*,\s*" + TRIPLE
                   + r"\s*\)", re.IGNORECASE)
CIRCLE = re.compile(r"#(\d+)\s*=\s*CIRCLE\s*\(\s*'[^']*'\s*,\s*#(\d+)\s*,"
                    r"\s*(" + NUM + r")\s*\)", re.IGNORECASE)
AXIS = re.compile(r"#(\d+)\s*=\s*AXIS2_PLACEMENT_3D\s*\(\s*'[^']*'\s*,"
                  r"\s*#(\d+)\s*,\s*#(\d+)\s*,\s*#(\d+)\s*\)", re.IGNORECASE)
DIRECTION = re.compile(r"#(\d+)\s*=\s*DIRECTION\s*\(\s*'[^']*'\s*,\s*"
                       + TRIPLE + r"\s*\)", re.IGNORECASE)
#: EDGE_CURVE (name, v1, v2, curve_ref, same_sense) -- the two vertex ids are
#: what make a CIRCLE a partial arc rather than a whole one.
EDGE_CURVE = re.compile(r"#(\d+)\s*=\s*EDGE_CURVE\s*\(\s*'[^']*'\s*,"
                        r"\s*#(\d+)\s*,\s*#(\d+)\s*,\s*#(\d+)\s*,"
                        r"\s*\.([TF])\.", re.IGNORECASE)
#: VERTEX_POINT (name, point_ref)
VERTEX_POINT = re.compile(r"#(\d+)\s*=\s*VERTEX_POINT\s*\(\s*'[^']*'\s*,"
                          r"\s*#(\d+)\s*\)", re.IGNORECASE)

#: Samples along one arc.  360 keeps the error at ~0.005 mm for r = 50, and a
#: part has only a few dozen edges, so the cost is irrelevant.
ARC_STEPS = 360


def _points(text):
    out = []
    for m in POINT.finditer(text):
        out.append((float(m.group(1)), float(m.group(2)), float(m.group(3))))
    return out


def _directions(text):
    out = {}
    for m in DIRECTION.finditer(text):
        out[m.group(1)] = (float(m.group(2)), float(m.group(3)),
                           float(m.group(4)))
    return out


def _axes(text):
    """placement id -> (point id, axis direction id, ref direction id)

    The ref direction is what turns a vertex into an ANGLE on its circle, so a
    partial arc knows which part of the circle it covers (2026-11-18).
    """
    out = {}
    for m in AXIS.finditer(text):
        out[m.group(1)] = (m.group(2), m.group(3), m.group(4))
    return out


def _orthonormal(ref, axis):
    """A unit vector perpendicular to ``axis``, following ``ref`` when usable."""
    if ref is not None:
        dot = sum(ref[i] * axis[i] for i in range(3))
        cand = [ref[i] - dot * axis[i] for i in range(3)]
        length = sum(c * c for c in cand) ** 0.5
        if length > 1e-9:
            return tuple(c / length for c in cand)
    # any perpendicular will do: pick the basis vector least aligned with axis
    pick = min(range(3), key=lambda i: abs(axis[i]))
    base = [0.0, 0.0, 0.0]
    base[pick] = 1.0
    dot = sum(base[i] * axis[i] for i in range(3))
    cand = [base[i] - dot * axis[i] for i in range(3)]
    length = sum(c * c for c in cand) ** 0.5
    return tuple(c / length for c in cand)


def _angle(point, centre, u, v):
    """Where ``point`` sits on its circle, in radians measured from ``u``."""
    rel = [point[i] - centre[i] for i in range(3)]
    x = sum(rel[i] * u[i] for i in range(3))
    y = sum(rel[i] * v[i] for i in range(3))
    if abs(x) < 1e-12 and abs(y) < 1e-12:
        return 0.0
    return math.atan2(y, x)


def _wrap(a):
    """Fold an angle into (-pi, pi]."""
    while a > math.pi:
        a -= 2 * math.pi
    while a <= -math.pi:
        a += 2 * math.pi
    return a


def _on_circle(centre, u, v, r, t):
    c, s = math.cos(t), math.sin(t)
    return (centre[0] + r * (c * u[0] + s * v[0]),
            centre[1] + r * (c * u[1] + s * v[1]),
            centre[2] + r * (c * u[2] + s * v[2]))


def _full_circle(centre, u, v, r):
    return [_on_circle(centre, u, v, r, 2 * math.pi * k / ARC_STEPS)
            for k in range(ARC_STEPS + 1)]


def _arc_points(centre, u, v, r, p1, p2, same_sense):
    """Which points of this circle the edge actually covers.

    No endpoints (the CIRCLE is not referenced by an EDGE_CURVE, or a vertex did
    not resolve): treat it as the WHOLE circle.  That is version 2's behaviour,
    it is right for a closed circular edge, and it is the safe default when the
    file tells us nothing.

    Endpoints that coincide: also the whole circle -- measured on this machine,
    SolidWorks writes a tube's rim as one closed edge whose two vertices sit at
    the same angle.

    Otherwise walk from one vertex to the other in the ``same_sense`` direction
    and keep the swept points.  The endpoints are included, so a degenerate arc
    still contributes its two vertices.
    """
    if p1 is None or p2 is None:
        return _full_circle(centre, u, v, r)
    a1 = _angle(p1, centre, u, v)
    a2 = _angle(p2, centre, u, v)
    # STEP's rule -- and the reason the first attempt at this fix failed.  An
    # EDGE_CURVE with same_sense .T. walks v1 -> v2 along INCREASING angle, so
    # the arc is (a2 - a1) mod 2*pi and may be MORE than half the circle.
    # Folding it into (-pi, pi] turned a 270-degree rim into -90 degrees, which
    # under-covered every such rim; agreement with the measured bbox fell from
    # 83/91 to 18/91 before this line changed.
    turn = (a2 - a1) if same_sense else (a1 - a2)
    sweep = turn % (2 * math.pi)
    if sweep < 1e-9 or abs(sweep - 2 * math.pi) < 1e-9:
        return _full_circle(centre, u, v, r)
    return [_on_circle(centre, u, v, r, a1 + sweep * (k / float(ARC_STEPS)))
            for k in range(ARC_STEPS + 1)]


def circle_points(text, ids, dirs, axes):
    """Every point of every circle that an edge actually uses (arc-aware).

    The ONE implementation: `bbox()` below and `sw_rebuild._step_extent` (the
    export guard) both call it, because keeping two copies is how the
    hemisphere false negative survived in the guard while the diagnostic was
    fixed (2026-11-18).

    ``ids``    point id -> (x, y, z)
    ``dirs``   direction id -> unit-ish vector
    ``axes``   placement id -> (point id, axis dir id, ref dir id)
    """
    vertices = {}
    for m in VERTEX_POINT.finditer(text):
        point = ids.get(m.group(2))
        if point is not None:
            vertices[m.group(1)] = point
    arcs = {}
    for m in EDGE_CURVE.finditer(text):
        arcs.setdefault(m.group(4), []).append(
            (vertices.get(m.group(2)), vertices.get(m.group(3)),
             m.group(5).upper() == "T"))
    out = []
    for m in CIRCLE.finditer(text):
        circle_id, axis_id, r = m.group(1), m.group(2), float(m.group(3))
        place = axes.get(axis_id)
        if place is None:
            continue
        centre = ids.get(place[0])
        if centre is None:
            continue
        d = dirs.get(place[1]) or (0.0, 0.0, 1.0)
        n = (d[0] ** 2 + d[1] ** 2 + d[2] ** 2) ** 0.5 or 1.0
        d = (d[0] / n, d[1] / n, d[2] / n)
        ref = dirs.get(place[2]) if len(place) > 2 else None
        u = _orthonormal(ref, d)
        v = (d[1] * u[2] - d[2] * u[1],
             d[2] * u[0] - d[0] * u[2],
             d[0] * u[1] - d[1] * u[0])
        for (p1, p2, same) in arcs.get(circle_id, [(None, None, True)]):
            out.extend(_arc_points(centre, u, v, r, p1, p2, same))
    return out


def bbox(path):
    """(xmin, ymin, zmin, xmax, ymax, zmax, n_points, n_circles) or None.

    Points give the corners; each circle adds the reach of the part of itself
    that an edge actually uses (2026-11-18 -- version 2 expanded every circle
    in full and so reported a hemisphere 50 mm below where it is).
    """
    text = Path(path).read_text(encoding="utf-8", errors="replace")
    pts = _points(text)
    if not pts:
        return None
    dirs = _directions(text)
    axes = _axes(text)
    # point id -> coordinates, needed for both the centre and the arc endpoints
    ids = {}
    for m in re.finditer(r"#(\d+)\s*=\s*CARTESIAN_POINT\s*\(\s*'[^']*'\s*,"
                         r"\s*" + TRIPLE + r"\s*\)", text, re.IGNORECASE):
        ids[m.group(1)] = (float(m.group(2)), float(m.group(3)),
                           float(m.group(4)))
    lo = [min(p[0] for p in pts), min(p[1] for p in pts),
          min(p[2] for p in pts)]
    hi = [max(p[0] for p in pts), max(p[1] for p in pts),
          max(p[2] for p in pts)]
    for point in circle_points(text, ids, dirs, axes):
        for i in range(3):
            lo[i] = min(lo[i], point[i])
            hi[i] = max(hi[i], point[i])
    nc = sum(1 for _ in CIRCLE.finditer(text))
    return (lo[0], lo[1], lo[2], hi[0], hi[1], hi[2], len(pts), nc)


def label(bb):
    x0, y0, z0, x1, y1, z1 = bb[:6]
    dx, dy, dz = x1 - x0, y1 - y0, z1 - z0
    if abs(dx - 100) < 0.5 and abs(dy - 100) < 0.5 and abs(dz - 100) < 0.5:
        return "CUBE 100"
    if abs(dx - 70) < 0.5 and abs(dy - 70) < 0.5 and abs(dz - 90) < 0.5:
        return "SLEEVE 70/50 x 90"
    if abs(dx - 70) < 0.5 and abs(dy - 70) < 0.5 and abs(dz - 100) < 0.5:
        return "SLEEVE 70/50 x 100"
    return "size %gx%gx%g" % (round(dx, 2), round(dy, 2), round(dz, 2))


def summary(path):
    text = Path(path).read_text(encoding="utf-8", errors="replace")
    return {"faces": text.count("ADVANCED_FACE"),
            "planes": text.count("PLANE ("),
            "cyls": text.count("CYLINDRICAL_SURFACE"),
            "circles": text.count("CIRCLE ("),
            "bytes": len(text)}


def matches(bb, measured_bbox, tol=0.6):
    """Does a STEP's own extent agree with the bbox SolidWorks measured?"""
    if bb is None or not measured_bbox:
        return None
    return all(abs(bb[i] - measured_bbox[i]) < tol for i in range(6))


def main(paths):
    for p in paths:
        bb = bbox(p)
        if bb is None:
            print("%s  NO POINTS" % p)
            continue
        s = summary(p)
        print("%-64s %-20s faces=%d planes=%d cyls=%d circles=%d"
              % (p, label(bb), s["faces"], s["planes"], s["cyls"],
                 s["circles"]))
        print("    bbox=[%g, %g, %g .. %g, %g, %g]  pts=%d"
              % (bb[0], bb[1], bb[2], bb[3], bb[4], bb[5], bb[6]))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
