# -*- coding: utf-8 -*-
"""Draw a STEP's real edges as an isometric SVG -- no viewer, no library.

The demo needs to SHOW what was built, and the only honest source is the file
itself.  This module parses the entities SolidWorks writes for a prismatic
part (``VERTEX_POINT`` -> ``CARTESIAN_POINT``, ``EDGE_CURVE`` -> ``LINE`` or
``CIRCLE``), projects them isometrically and returns an SVG string.

What it deliberately does not do: shade, hide lines, or guess a box.  A
wireframe from the file either matches the part or it does not -- and that is
the same standard the export gate holds.

    wire(path)        -> {"svg": "...", "edges": n, "bbox": [...]}
    python step_wire.py a.step b.step      # write <name>.svg next to each
"""
import math
import re
import sys
from pathlib import Path

_NUM = r"[-+]?[0-9.]+(?:[Ee][-+]?[0-9]+)?"
_TRIPLE = (r"\(\s*(" + _NUM + r")\s*,\s*(" + _NUM + r")\s*,\s*(" + _NUM
           + r")\s*\)")

_RE_REF = r"#(\d+)"
_POINT = re.compile(r"#(\d+)\s*=\s*CARTESIAN_POINT\s*\(\s*'[^']*'\s*,\s*"
                    + _TRIPLE + r"\s*\)", re.I)
_DIR = re.compile(r"#(\d+)\s*=\s*DIRECTION\s*\(\s*'[^']*'\s*,\s*" + _TRIPLE
                  + r"\s*\)", re.I)
_VERTEX = re.compile(r"#(\d+)\s*=\s*VERTEX_POINT\s*\(\s*'[^']*'\s*,\s*"
                     + _RE_REF + r"\s*\)", re.I)
_AXIS = re.compile(r"#(\d+)\s*=\s*AXIS2_PLACEMENT_3D\s*\(\s*'[^']*'\s*,\s*"
                   + _RE_REF + r"\s*,\s*" + _RE_REF + r"\s*,\s*" + _RE_REF
                   + r"\s*\)", re.I)
_CIRCLE = re.compile(r"#(\d+)\s*=\s*CIRCLE\s*\(\s*'[^']*'\s*,\s*" + _RE_REF
                     + r"\s*,\s*(" + _NUM + r")\s*\)", re.I)
_LINE = re.compile(r"#(\d+)\s*=\s*LINE\s*\(\s*'[^']*'\s*,\s*" + _RE_REF
                   + r"\s*,\s*" + _RE_REF + r"\s*\)", re.I)
_EDGE = re.compile(r"#(\d+)\s*=\s*EDGE_CURVE\s*\(\s*'[^']*'\s*,\s*" + _RE_REF
                   + r"\s*,\s*" + _RE_REF + r"\s*,\s*" + _RE_REF
                   + r"\s*,\s*\.([TF])\.\s*\)", re.I)

#: isometric: x to the right-down, y to the left-down, z up
_C30, _S30 = math.cos(math.pi / 6.0), math.sin(math.pi / 6.0)


def _iso(p):
    x, y, z = p
    return ((x - y) * _C30, (x + y) * _S30 - z)


def _unit(v):
    n = math.sqrt(sum(c * c for c in v)) or 1.0
    return (v[0] / n, v[1] / n, v[2] / n)


def _arc_points(centre, axis, r, p1, p2, steps=18):
    """Points along the circle from p1 to p2 (short way; full turn if equal).

    An ``EDGE_CURVE`` on a ``CIRCLE`` is bounded by its two vertices.  For a
    closed circle both vertices are the same point, which must draw a full
    turn -- that is the top face of every sleeve.
    """
    ax = _unit(axis)
    # two in-plane unit vectors
    seed = (1.0, 0.0, 0.0) if abs(ax[0]) < 0.9 else (0.0, 1.0, 0.0)
    u = _unit(tuple(seed[i] - ax[i] * sum(seed[j] * ax[j] for j in range(3))
                    for i in range(3)))
    v = (ax[1] * u[2] - ax[2] * u[1], ax[2] * u[0] - ax[0] * u[2],
         ax[0] * u[1] - ax[1] * u[0])

    def angle(pt):
        d = tuple(pt[i] - centre[i] for i in range(3))
        return math.atan2(sum(d[i] * v[i] for i in range(3)),
                          sum(d[i] * u[i] for i in range(3)))

    a1, a2 = angle(p1), angle(p2)
    full = abs(a1 - a2) < 1e-6
    if full:
        sweep = 2.0 * math.pi
    else:
        sweep = (a2 - a1) % (2.0 * math.pi)
        if sweep > math.pi:            # STEP edges take the short arc
            sweep -= 2.0 * math.pi
    out = []
    for i in range(steps + 1):
        a = a1 + sweep * (float(i) / steps)
        out.append(tuple(centre[k] + r * (math.cos(a) * u[k]
                                          + math.sin(a) * v[k])
                         for k in range(3)))
    return out


def edges(path):
    """[(points3d, kind)] for every EDGE_CURVE in the file."""
    text = Path(path).read_text(encoding="utf-8", errors="replace")
    pts = {m.group(1): (float(m.group(2)), float(m.group(3)),
                        float(m.group(4))) for m in _POINT.finditer(text)}
    dirs = {m.group(1): (float(m.group(2)), float(m.group(3)),
                         float(m.group(4))) for m in _DIR.finditer(text)}
    verts = {m.group(1): m.group(2) for m in _VERTEX.finditer(text)}
    axes = {m.group(1): (m.group(2), m.group(3)) for m in _AXIS.finditer(text)}
    circles = {m.group(1): (m.group(2), float(m.group(3)))
               for m in _CIRCLE.finditer(text)}
    lines = {m.group(1): (m.group(2), m.group(3))
             for m in _LINE.finditer(text)}
    out = []
    for m in _EDGE.finditer(text):
        v1 = pts.get(verts.get(m.group(2), ""))
        v2 = pts.get(verts.get(m.group(3), ""))
        curve = m.group(4)
        if v1 is None or v2 is None:
            continue
        if curve in circles:
            axis_id, r = circles[curve]
            place = axes.get(axis_id)
            centre = pts.get(place[0]) if place else None
            axis = dirs.get(place[1]) if place else None
            if centre is None:
                continue
            out.append((_arc_points(centre, axis or (0.0, 0.0, 1.0), r,
                                    v1, v2), "circle"))
        else:
            out.append(([v1, v2], "line"))
    return out


def bbox(es):
    xs = [p[0] for pts, _ in es for p in pts]
    ys = [p[1] for pts, _ in es for p in pts]
    zs = [p[2] for pts, _ in es for p in pts]
    return [min(xs), min(ys), min(zs), max(xs), max(ys), max(zs)]


def svg(path, width=260, height=200, pad=14, stroke="#5aa9e6",
        background=None):
    """An isometric wireframe of the STEP, sized to fit ``width``x``height``."""
    es = edges(Path(path))
    if not es:
        return ('<svg xmlns="http://www.w3.org/2000/svg" width="%d" '
                'height="%d"><text x="8" y="%d" fill="#888" '
                'font-size="12">no edges</text></svg>'
                % (width, height, height // 2))
    flat = [(_iso(p), p[2]) for pts, _ in es for p in pts]
    us = [q[0][0] for q in flat]
    vs = [q[0][1] for q in flat]
    u0, u1, v0, v1 = min(us), max(us), min(vs), max(vs)
    du, dv = max(u1 - u0, 1e-9), max(v1 - v0, 1e-9)
    s = min((width - 2 * pad) / du, (height - 2 * pad) / dv)

    def to2d(p):
        u, v = _iso(p)
        return (pad + (u - u0) * s, pad + (v - v0) * s)

    # painter order: far edges first, so the near ones read as nearer
    shapes = []
    for pts, kind in es:
        d = sum(p[2] for p in pts) / float(len(pts))
        poly = " ".join("%.2f,%.2f" % to2d(p) for p in pts)
        shapes.append((d, kind, poly))
    shapes.sort(key=lambda t: t[0])
    lines = []
    n = max(len(shapes), 1)
    for i, (_, kind, poly) in enumerate(shapes):
        shade = 0.55 + 0.45 * (float(i) / n)
        lines.append('<polyline points="%s" fill="none" stroke="%s" '
                     'stroke-opacity="%.2f" stroke-width="%.2f" '
                     'stroke-linecap="round"/>'
                     % (poly, stroke, shade, 1.6 if kind == "line" else 1.2))
    bg = ('<rect width="100%%" height="100%%" fill="%s"/>' % background
          if background else "")
    return ('<svg xmlns="http://www.w3.org/2000/svg" width="%d" height="%d" '
            'viewBox="0 0 %d %d">%s%s</svg>'
            % (width, height, width, height, bg, "".join(lines)))


def wire(path, **kw):
    es = edges(Path(path))
    return {"svg": svg(path, **kw), "edges": len(es),
            "bbox": bbox(es) if es else None}


def main(paths):
    for p in paths:
        out = Path(p).with_suffix(".svg")
        info = wire(p)
        out.write_text(info["svg"], encoding="utf-8")
        print("%s -> %s  edges=%d" % (p, out, info["edges"]))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
