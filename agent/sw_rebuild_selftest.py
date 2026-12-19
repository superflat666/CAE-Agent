#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Self-test for agent/sw_rebuild.py -- the whole-tree replay, offline.

Run:  "<venv python>" agent/sw_rebuild_selftest.py
Exit: 0 all checks pass, 1 otherwise.

SolidWorks is faked the same way ``cad_stage_selftest`` fakes it: the fake
answers MCP tool calls from a table, reports failure in the TEXT (which is
how the real server reports it), and writes real bytes when it sees a
SaveAs3 chunk -- because the replay reads the STEP file back and counts
MANIFOLD_SOLID_BREP in it.  A fake that answers "success" without writing a
file would prove the wrong thing.
"""

from __future__ import annotations

import asyncio
import ast
import hashlib
import json
import math
import shutil
import sys
import tempfile
from unittest.mock import patch
import step_handover as HO
from pathlib import Path

import sw_rebuild as RB
import sw_session as SS
import cad_stage as CAD

PASS, FAIL = [], []
#: The author-path needle the export guard must not contain.
AUTHOR_ROOT = "D" + chr(58) + "/my_agent"


def check(name, condition, detail=""):
    (PASS if condition else FAIL).append(name)
    print("%-4s %s%s" % ("ok" if condition else "FAIL", name,
                         ("  <- " + str(detail)) if detail and not condition else ""))


GOOD_STEP = (b"ISO-10303-21;\nHEADER;\nENDSEC;\nDATA;\n"
             b"#1=MANIFOLD_SOLID_BREP('',#2);\n"
             b"#2=CLOSED_SHELL('',(#3));\n"
             b"#3=ADVANCED_FACE('',(#4),#5,.T.);\nENDSEC;\nEND-ISO-10303-21;\n")
EMPTY_STEP = b"ISO-10303-21;\nHEADER;\nENDSEC;\nDATA;\nENDSEC;\nEND-ISO-10303-21;\n"


def _step_with_box(x0, y0, z0, x1, y1, z1):
    """A STEP carrying the eight corners of a box (what an export really has)."""
    pts = []
    n = 1
    for z in (z0, z1):
        for y in (y0, y1):
            for x in (x0, x1):
                pts.append("#%d=CARTESIAN_POINT('',(%r,%r,%r));" % (n, x, y, z))
                n += 1
    return ("ISO-10303-21;\nHEADER;\nENDSEC;\nDATA;\n"
            "#%d=MANIFOLD_SOLID_BREP('',#%d);\n" % (n, n + 1)
            + "\n".join(pts) + "\nENDSEC;\nEND-ISO-10303-21;\n").encode()


class _Content:
    def __init__(self, text):
        self.text = text


class _Result:
    def __init__(self, text, is_error=False):
        self.content = [_Content(text)]
        self.isError = is_error


class FakeSession:
    def __init__(self, measured=None, step_bytes=None, fail_on=None,
                 crash_on=None, union_after=1, step_seq=None,
                 export_override=None, save_ret_seq=None, imported_measure=None):
        self.measured = measured or {}
        self.step_bytes = GOOD_STEP if step_bytes is None else step_bytes
        self.fail_on = fail_on
        self.crash_on = crash_on
        self.union_after = union_after
        self.step_seq = list(step_seq) if step_seq else None
        self.save_ret_seq = list(save_ret_seq) if save_ret_seq else None
        self.export_override = export_override
        self.imported_measure = imported_measure
        self.calls = []
        self.export_paths = []
        self.tree_codes = []
        self.script_codes = []
        self.union_calls = 0
        self.save_calls = 0

    async def call_tool(self, name, arguments, read_timeout_seconds=None):
        self.calls.append((name, dict(arguments or {})))
        if self.crash_on == name:
            raise RuntimeError("bridge died during %s" % name)
        if self.fail_on == name:
            return _Result("[ERROR] %s failed on purpose" % name)
        if name != "execute_python":
            return _Result('[SUCCESS] %s ok\nDetails: {"stub": true}' % name)
        code = arguments.get("code") or ""
        if '_proof = _stage_export(_built,' in code:
            self.save_calls += 1
            if self.step_seq:
                self.step_bytes = self.step_seq[min(self.save_calls - 1, len(self.step_seq) - 1)]
            call_line = next(line.strip() for line in code.splitlines()
                             if line.strip().startswith('_proof = _stage_export(_built,'))
            call = ast.parse(call_line).body[0].value
            stage = Path(ast.literal_eval(call.args[1]))
            source = ast.literal_eval(call.args[2])
            source.update(area_mm2=self.measured.get("area_mm2",2800.), centroid_mm=self.measured.get("centroid_mm",[20.,10.,5.]))
            stage.parent.mkdir(parents=True, exist_ok=True)
            stage.write_bytes(self.step_bytes)
            got = dict(source)
            box = RB._step_extent(stage)
            if box is not None:
                got['bbox_mm'] = list(box)
            if self.imported_measure is not None:
                got.update(self.imported_measure)
            sha = hashlib.sha256(self.step_bytes).hexdigest()
            _STUBS[str(stage.resolve())] = {'ok':True,'backend':'occt','valid_brep':True,'sha256':sha,'imported':got}
            proof = {'ok':False,'export_ok':True,'restored':True,'source':source,
                     'source_document':{'title':'Part1','path':''},'inventory_before_export':[['part1','']], 'sha256':sha, 'save_ret':0}
            volume = (self.measured or {}).get('volume_mm3')
            payload = {'handover':proof,'save':{'step':{'ret':0,'bytes':len(self.step_bytes)}},
                       'doc':{'title':'Part1','path':''},'activate':{'already_active':'Part1'},
                       'guard':{'after_activate':{'volume_mm3':volume}},
                       'open_docs':[],'closed':[],'kept_foreign':[],'evict_failed':[],'open_modified':[],
                       'owner_lock_cleared':[],'owner_lock_kept':[]}
            payload.update(self.export_override or {})
        elif 'source identity changed before native save' in code:
            prt_ret = 0
            if self.save_ret_seq:
                prt_ret = self.save_ret_seq[min(self.save_calls - 1,len(self.save_ret_seq)-1)]
            if self.export_override and self.export_override.get('save'):
                prt_ret = self.export_override['save'].get('prt',{}).get('ret',prt_ret)
            if prt_ret == 0 and self.export_paths:
                Path(self.export_paths[0]).parent.mkdir(parents=True, exist_ok=True)
                Path(self.export_paths[0]).write_bytes(b'native part stub')
            payload = {'ok':prt_ret==0,'prt':{'ret':prt_ret,'bytes':4096},'error':None if prt_ret==0 else 'native save failed'}
        elif "_run_step" in code:
            # the SCRIPT trunk's chunk (sw_script.compose_chunk).  It shares
            # cad_features' _PREAMBLE (so it mentions FeatureExtrusion2 too),
            # hence this branch has to come FIRST.  It carries the user's COM
            # steps plus its own _measure(), so it answers like a build chunk.
            self.script_codes.append(code)
            payload = dict(self.measured)
            payload.setdefault("ok", True)
            payload.setdefault("ops", [])
        elif "FeatureExtrusion2" in code:
            # NOTE the order: the tree chunk ALSO contains GetMassProperties
            # (cad_features' own _measure runs in the same chunk), so the build
            # branch has to be tested BEFORE the re-measure branch or every
            # build is answered as a measurement and reports ok=False.
            self.tree_codes.append(code)
            payload = dict(self.measured)
            payload.setdefault("ok", True)
            payload.setdefault("ops", [])
        elif "InsertCombineFeature" in code:
            self.union_calls += 1
            payload = {"bodies_before": 2, "bodies_after": self.union_after,
                       "tries": [{"ret": "feature", "bodies_after": self.union_after}]}
        elif "GetMassProperties" in code:      # REMEASURE after the union
            payload = dict(self.measured)
            payload["bodies"] = self.union_after
        else:
            payload = dict(self.measured)
        return _Result("[SUCCESS] === Result ===\n%s\nDetails: %s"
                       % (json.dumps(payload),
                          json.dumps({"result": json.dumps(payload)})))

    def expect_export(self, prt, step):
        self.export_paths = [str(prt), str(step)]

    def tools(self):
        return [n for n, _ in self.calls]


def one_feature_tree(w=100.0, h=80.0, d=40.0, volume=320000.0):
    return {"name": "blk",
            "features": [{"op": "extrude", "shape": "rect", "plane": "front",
                          "w": w, "h": h, "depth": d, "as": "body"}],
            "expect": {"volume_mm3": volume, "volume_tol_pct": 0.5}}


def gate_8k():
    return {"mode": "point", "expect_mm3": 8000.0, "tol_pct": 0.5}


def _script_tree():
    """A script-mode tree: one mcp step (the box) + one com step (a mark)."""
    return {"name": "blk", "features": [], "expect": {"volume_mm3": 8000.0},
            "script_steps": [
                {"n": 1, "kind": "mcp", "label": "box",
                 "calls": [["create_sketch", {"plane": "Front"}],
                           ["draw_rectangle", {"x1": -10, "y1": -10,
                                               "x2": 30, "y2": 10,
                                               "unit": "mm"}],
                           ["extrude_sketch", {"depth": 10, "unit": "mm"}]]},
                {"n": 2, "kind": "com", "label": "hole",
                 "code": "_OUT['ops'].append({'op': 'hole'})"},
            ]}


# The historical fixtures are intentionally incomplete STEP text.  Mock only
# the independent worker boundary in these orchestration tests; real B-rep tests
# are in step_handover_selftest.py.
_STUBS = {}
def fake_verify(path):
    return _STUBS[str(Path(path).resolve())]

@patch.object(HO, 'run_verifier', new=fake_verify)
def run(tree, measured, gate, session_root=None, **fake):
    tmp = Path(tempfile.mkdtemp())
    out = tmp / "turn1"
    # Several old gate-only fixtures omitted bbox; the handover requires
    # a real measurement. Supply the synthetic fixture's known bounds.
    measured = dict(measured)
    measured.setdefault("bbox_mm", [-50, -40, 0, 50, 40, 40])
    sess = FakeSession(measured=measured, **fake)
    sess.expect_export(out / RB.PRT_NAME, out / RB.STEP_NAME)
    res = asyncio.run(RB.replay(sess, tree, out, turn=1, gate=gate))
    return res, sess, out, tmp


@patch.object(HO, 'run_verifier', new=fake_verify)
def main():
    # ---- 1. the happy path: one body, right volume, real STEP -----------
    tree = one_feature_tree()
    gate = {"mode": "point", "expect_mm3": 320000.0, "tol_pct": 0.5}
    res, sess, out, tmp = run(tree, {"bodies": 1, "volume_mm3": 320000.0,
                                     "bbox_mm": [-50, -40, 0, 50, 40, 40]}, gate)
    check("happy path exports a STEP", res["rc"] == 0 and res.get("step"), res)
    check("the STEP on disk carries a MANIFOLD_SOLID_BREP",
          CAD.step_counts(out / RB.STEP_NAME)["manifold_solid_brep"] == 1)
    check("the prelude order is connect -> units -> new part",
          sess.tools()[:3] == ["connect_solidworks", "set_units", "create_new_part"],
          sess.tools()[:3])
    check("exactly ONE build chunk carries the whole tree",
          len(sess.tree_codes) == 1)
    check("the evidence file records the gate and the measurement",
          (out / RB.EVIDENCE_NAME).is_file()
          and json.loads((out / RB.EVIDENCE_NAME).read_text(encoding="utf-8"))["status"] == "done")
    check("the union is not attempted for a single body", sess.union_calls == 0)

    # ---- 2. volume outside the point gate -------------------------------
    res, sess, out, tmp = run(tree, {"bodies": 1, "volume_mm3": 400000.0},
                              gate)
    check("volume 25% off the point gate is refused",
          res["rc"] == 8 and "gate failed" in (res.get("reason") or ""), res)
    check("...and nothing is exported",
          not (out / RB.STEP_NAME).exists())

    # ---- 3. interval gate: inside the band passes, outside refuses ------
    band = {"mode": "interval", "lo_mm3": 320000.0, "hi_mm3": 420000.0}
    res, sess, out, tmp = run(tree, {"bodies": 1, "volume_mm3": 400000.0}, band)
    check("interval gate: a volume inside the band passes", res["rc"] == 0, res)
    res, sess, out, tmp = run(tree, {"bodies": 1, "volume_mm3": 500000.0}, band)
    check("interval gate: a volume above the band is refused",
          res["rc"] == 8 and "band" in (res.get("reason") or ""), res)

    # ---- 4. two bodies: the union is tried, and if it fails, refused ----
    res, sess, out, tmp = run(tree, {"bodies": 2, "volume_mm3": 320000.0},
                              gate, union_after=1)
    check("two bodies trigger the union attempt", sess.union_calls == 1)
    check("a union that reaches ONE body passes the hard gate", res["rc"] == 0, res)
    res, sess, out, tmp = run(tree, {"bodies": 2, "volume_mm3": 320000.0},
                              gate, union_after=2)
    check("a union that leaves TWO bodies is refused, with the reason",
          res["rc"] == 8
          and "disconnected lumps" in (res.get("reason") or ""), res)
    check("...and the refusal names the body count", "2 bodies" in (res.get("reason") or ""), res.get("reason"))

    # ---- 5. a STEP without geometry is not a handover -------------------
    res, sess, out, tmp = run(tree, {"bodies": 1, "volume_mm3": 320000.0},
                              gate, step_bytes=EMPTY_STEP)
    check("a header-only STEP is refused by the content gate",
          res["rc"] == 8 and "MANIFOLD_SOLID_BREP=0" in (res.get("reason") or ""), res)

    # ---- 5b. a flaky empty STEP: one bounded retry, then the gate -------
    # SolidWorks occasionally writes a STEP with ret 0 and real bytes but no
    # solid in it; re-capturing the document and re-saving fixes it (measured
    # 2026-11-10).  The retry must be EXACTLY once: two empty writes still
    # fail, with the evidence saying so.
    good = _step_with_box(-50, -40, 0, 50, 40, 40)
    res, sess, out, tmp = run(tree, {"bodies": 1, "volume_mm3": 320000.0,
                                     "bbox_mm": [-50, -40, 0, 50, 40, 40]},
                              gate, step_seq=[EMPTY_STEP, good])
    ev = json.loads((out / RB.EVIDENCE_NAME).read_text(encoding="utf-8"))
    check("an empty STEP is retried once and the retry passes",
          res["rc"] == 0 and ev.get("export_retry")
          and "step_geometry_2" in ev, res.get("reason"))
    check("the first export and its evidence are kept side by side",
          "export" in ev and "export_guard" in ev
          and ev["step_geometry"]["manifold_solid_brep"] == 0,
          ev.get("export_retry"))
    res, sess, out, tmp = run(tree, {"bodies": 1, "volume_mm3": 320000.0,
                                     "bbox_mm": [-50, -40, 0, 50, 40, 40]},
                              gate, step_seq=[EMPTY_STEP, EMPTY_STEP])
    ev = json.loads((out / RB.EVIDENCE_NAME).read_text(encoding="utf-8"))
    check("two empty write-ups refuse with an explicit reason",
          res["rc"] == 8 and "MANIFOLD_SOLID_BREP=0" in (res.get("reason") or ""), res.get("reason"))
    check("...and the evidence records why the retry happened",
          ev.get("export_retry", {}).get("reason", "").startswith("STEP wrote no solid"),
          ev.get("export_retry"))
    check("the retry ran the export chunk exactly twice", sess.save_calls == 2, sess.save_calls)

    # ---- 5c. a solid with sealed internal bores is still ONE solid ------
    # STEP writes a solid with voids as BREP_WITH_VOIDS, never as
    # MANIFOLD_SOLID_BREP.  Measured 2026-11-11 (case 1, the square-tube
    # frame): base plate + four 40x40x4 posts + top plate built as ONE body
    # (bodies=1), and its STEP read MANIFOLD_SOLID_BREP=0, BREP_WITH_VOIDS=1,
    # CLOSED_SHELL=9.  Counting only the manifold form failed a correct part
    # twice and told the person "not a part".
    VOIDED_STEP = (b"ISO-10303-21;\nHEADER;\nENDSEC;\nDATA;\n"
                   b"#200=BREP_WITH_VOIDS('',#237,(#441,#76));\n"
                   b"#237=CLOSED_SHELL('',(#3));\n"
                   b"#441=CLOSED_SHELL('',(#4));\n"
                   b"#3=ADVANCED_FACE('',(#5),#6,.T.);\n"
                   b"#4=CARTESIAN_POINT('',(-200.0,-150.0,0.0));\n"
                   b"ENDSEC;\nEND-ISO-10303-21;\n")
    counts = None
    try:
        _t = Path(tempfile.mkdtemp(prefix="sw_voided_")) / "v.step"
        _t.write_bytes(VOIDED_STEP)
        counts = CAD.step_counts(_t)
    finally:
        shutil.rmtree(str(_t.parent), ignore_errors=True)
    check("a voided solid counts as one solid, not zero",
          counts is not None and counts["solids"] == 1,
          counts)
    res, sess, out, tmp = run(tree, {"bodies": 1, "volume_mm3": 320000.0,
                                     "bbox_mm": [-50, -40, 0, 50, 40, 40]},
                              gate, step_bytes=VOIDED_STEP)
    ev = json.loads((out / RB.EVIDENCE_NAME).read_text(encoding="utf-8"))
    check("...and a BREP_WITH_VOIDS export is not refused for being 'empty'",
          res["rc"] != 8 or "no solid geometry" not in (res.get("reason") or ""),
          res.get("reason"))
    check("...and both counts stay visible in the evidence",
          (ev.get("step_geometry") or {}).get("brep_with_voids") == 1
          and (ev.get("step_geometry") or {}).get("manifold_solid_brep") == 0,
          ev.get("step_geometry"))

    # ---- 5d. a MODIFIED open part doc is never closed or saved over -----
    # The 2026-11-11 move-turn class: the user has the session part open in
    # SolidWorks and edited it; the export chunk reports open_modified and the
    # replay refuses with an actionable message instead of discarding the
    # user's work.  Also: a doc that will not close (evict_failed) fails the
    # turn -- it is no longer silently swallowed.
    right = _step_with_box(-50, -40, 0, 50, 40, 40)
    res, sess, out, tmp = run(tree, {"bodies": 1, "volume_mm3": 320000.0,
                                     "bbox_mm": [-50, -40, 0, 50, 40, 40]},
                              gate, step_bytes=right,
                              export_override={"open_modified": [
                                  {"title": "part.SLDPRT", "modified": True}]})
    ev = json.loads((out / RB.EVIDENCE_NAME).read_text(encoding="utf-8"))
    check("a modified open part doc refuses the turn, says what to do",
          res["rc"] == 8 and "改过" in (res.get("reason") or "")
          and "保存或关闭" in (res.get("reason") or ""), res.get("reason"))
    check("...and the evidence names the modified document",
          ev.get("open_modified"), ev.get("open_modified"))
    res, sess, out, tmp = run(tree, {"bodies": 1, "volume_mm3": 320000.0,
                                     "bbox_mm": [-50, -40, 0, 50, 40, 40]},
                              gate, step_bytes=right,
                              export_override={"evict_failed": ["part.SLDPRT:COMException"]})
    ev = json.loads((out / RB.EVIDENCE_NAME).read_text(encoding="utf-8"))
    check("an unclosable basename owner fails fast (no silent pass)",
          res["rc"] == 8 and "evict_failed" in (res.get("reason") or "")
          and "关不掉" in (res.get("reason") or ""), res.get("reason"))
    check("...recorded in the evidence for the post-mortem",
          ev.get("evict_failed") == ["part.SLDPRT:COMException"], ev.get("evict_failed"))

    # ---- 5e. the session file model: one part.SLDPRT/step at the root ----
    pdir = Path(tempfile.mkdtemp())
    sess = FakeSession(measured={"bodies": 1, "volume_mm3": 320000.0,
                                 "bbox_mm": [-50, -40, 0, 50, 40, 40]},
                       step_bytes=right)
    outdir = pdir / "turn1"
    # the fake writes the STEP to wherever the export chunk is pointed; with
    # part_dir set that is the session root, not the turn dir
    sess.expect_export(RB.native_part_path(pdir), pdir / RB.PART_STEP_NAME)
    res = asyncio.run(RB.replay(sess, tree, outdir, turn=1, gate=gate,
                                 part_dir=pdir))
    check("part_dir lands the files at the session root, not the turn dir",
          res["rc"] == 0
          and (RB.native_part_path(pdir)).is_file()
          and (pdir / RB.PART_STEP_NAME).is_file()
          and res["step"].endswith(RB.PART_STEP_NAME), res)
    ev = json.loads((outdir / RB.EVIDENCE_NAME).read_text(encoding="utf-8"))
    # finish() overwrites evidence["step"] with the bare path string (the dict
    # form only exists inside the return value's "step" key path -- see the
    # record() fixture in section 8); prt stays the dict.
    check("evidence still lives in turnN/ with the new file paths",
          ev["prt"]["path"].endswith(RB.native_part_path(pdir).name)
          and ev["step"].endswith(RB.PART_STEP_NAME)
          and ev.get("keep_open") is True, ev.get("step"))
    check("keep_open left the built doc open (no close_document call)",
          "close_document" not in sess.tools(), sess.tools())
    sess2 = FakeSession(measured={"bodies": 1, "volume_mm3": 320000.0,
                                  "bbox_mm": [-50, -40, 0, 50, 40, 40]},
                        step_bytes=right,
                        export_override={"activate": {"already_active": "Part1"}})
    outdir2 = pdir / "turn2"
    sess2.expect_export(RB.native_part_path(pdir), pdir / RB.PART_STEP_NAME)
    res2 = asyncio.run(RB.replay(sess2, tree, outdir2, turn=2, gate=gate,
                                  part_dir=pdir))
    ev2 = json.loads((outdir2 / RB.EVIDENCE_NAME).read_text(encoding="utf-8"))
    check("verified export preservation needs no extra open_document",
          res2["rc"] == 0
          and ev2.get("handover", {}).get("restored") is True
          and "open_document" not in sess2.tools(),
          res2.get("reason"))
    shutil.rmtree(str(pdir), ignore_errors=True)

    # ---- 5c. the STEP must BE this turn's part, by its own coordinates --
    # The bug this pins (2026-11-10 18:2x): same document object, same call,
    # and `solid.step` held another open document's geometry because the
    # basename collided.  A surface count cannot see that; coordinates can.
    right = _step_with_box(-50, -40, 0, 50, 40, 40)
    res, sess, out, tmp = run(tree, {"bodies": 1, "volume_mm3": 320000.0,
                                     "bbox_mm": [-50, -40, 0, 50, 40, 40]},
                              gate, step_bytes=right)
    check("a STEP whose coordinates match the build passes", res["rc"] == 0, res)
    wrong = _step_with_box(-50, -50, 0, 50, 50, 100)          # a 100 mm cube
    res, sess, out, tmp = run(tree, {"bodies": 1, "volume_mm3": 320000.0,
                                     "bbox_mm": [-50, -40, 0, 50, 40, 40]},
                              gate, step_bytes=wrong)
    check("a STEP holding another part is refused, naming the extent",
          res["rc"] == 8 and "bounding box mismatch" in (res.get("reason") or ""),
          res.get("reason"))
    check("...and the refusal quotes both extents",
          "CAD" in (res.get("reason") or "")
          and "STEP" in (res.get("reason") or ""),
          res.get("reason"))

    # ---- 5c. the model ORIGIN is a point in the file, not on the solid ---
    # Measured 2026-11-11 (case 5, first turn): a phi-300 tube whose axis sits
    # at x=-200 exported with
    #   ADVANCED_BREP_SHAPE_REPRESENTATION('part', (#body, #placement), ...)
    # whose placement origin is (0,0,0).  Counting every CARTESIAN_POINT put
    # the extent at -350..0 while the build measured -350..-50, and this gate
    # refused a perfectly good part as "another document owns the file name".
    # Only points a VERTEX_POINT uses (plus circle centres) are geometry.
    OFFSET_TUBE = (
        b"ISO-10303-21;\nHEADER;\nENDSEC;\nDATA;\n"
        b"#1=MANIFOLD_SOLID_BREP('',#2);\n"
        b"#2=CLOSED_SHELL('',(#3));\n"
        b"#3=ADVANCED_FACE('',(#4),#5,.T.);\n"
        # the model origin, exactly as SolidWorks writes it
        b"#6=CARTESIAN_POINT('',(0.0,0.0,0.0));\n"
        b"#7=AXIS2_PLACEMENT_3D('',#6,#8,#9);\n"
        b"#10=ADVANCED_BREP_SHAPE_REPRESENTATION('part',(#1,#7),#11);\n"
        # the tube: axis at x=-200, outer r 150, three vertex points
        b"#20=CARTESIAN_POINT('',(-350.0,0.0,0.0));\n"
        b"#21=CARTESIAN_POINT('',(-50.0,150.0,600.0));\n"
        b"#22=CARTESIAN_POINT('',(-200.0,-150.0,600.0));\n"
        b"#23=VERTEX_POINT('',#20);\n"
        b"#24=VERTEX_POINT('',#21);\n"
        b"#25=VERTEX_POINT('',#22);\n"
        b"ENDSEC;\nEND-ISO-10303-21;\n")
    tube_box = [-350, -150, 0, -50, 150, 600]
    res, sess, out, tmp = run(tree, {"bodies": 1, "volume_mm3": 320000.0,
                                     "bbox_mm": tube_box},
                              gate, step_bytes=OFFSET_TUBE)
    check("the model origin does not widen the STEP's extent", res["rc"] == 0,
          res.get("reason"))
    check("...and the extent is the tube's own -350..-50",
          (res.get("evidence") or {}).get("step_bbox")
          and abs(res["evidence"]["step_bbox"][3] + 50.0) < 1e-6,
          (res.get("evidence") or {}).get("step_bbox"))

    # ---- 5c. the export chunk's own defensive steps ---------------------
    res, sess, out, tmp = run(tree, {"bodies": 1, "volume_mm3": 320000.0,
                                     "bbox_mm": [-50, -40, 0, 50, 40, 40]},
                              gate, step_bytes=right)
    code = [c for n, c in sess.calls
            if n == "execute_python" and "SaveAs3" in (c.get("code") or "")]
    code = code[0]["code"] if code else ""
    check("export saves the document OBJECT captured at the chunk's start",
          "_built.SaveAs3" in code and "doc.SaveAs3" not in code)
    check("export evicts other documents owning the export basename",
          "CloseDoc" in code and "solid.SLDPRT" in code)
    # The guard must keep a FOREIGN document and only evict our own.  The root
    # used to be one hardcoded checkout path; it is now resolved from __file__
    # at call time, so the composed chunk carries a real path and no
    # placeholder.  The needle is assembled from chr() so this file does not
    # itself contain the literal it forbids.
    check("...and only documents under a root this agent owns",
          "kept_foreign" in code and AUTHOR_ROOT not in code
          and "__ROOTS__" not in code
          and "_roots = [" in code, code[:200])
    check("export activates with the 4-arg ActivateDoc3 (3 args is an error)",
          "ActivateDoc3(_t, False, 0, _errs)" in code)
    # 2026-11-11 11:44 (private historical session): an open document that just
    # saved its PRT owns a 9-byte ``~$part.SLDPRT`` in the folder; the
    # content-gate retry's PRT SaveAs3 meets that lock and is refused
    # (ret 1, file unchanged) while the STEP still writes.  The chunk now
    # clears its own owner lock before every save.
    check("the export chunk does not delete unknown owner locks",
          "_o.remove(_own)" not in code, "unsafe lock deletion")
    res, sess, out, tmp = run(tree, {"bodies": 1, "volume_mm3": 320000.0,
                                     "bbox_mm": [-50, -40, 0, 50, 40, 40]},
                              gate, step_bytes=right,
                              export_override={"owner_lock_kept": [
                                  {"file": "~$solid.SLDPRT",
                                   "err": "PermissionError"}]})
    ev = json.loads((out / RB.EVIDENCE_NAME).read_text(encoding="utf-8"))
    check("a lock that will not clear is recorded in the evidence",
          "solid.SLDPRT" in json.dumps(ev.get("export_owner_lock_kept") or
                                       ev.get("export_owner_lock_kept_2")
                                       or {}), ev.keys())
    # 2026-11-11: the C3 rewrite of this chunk left a nested try inside the
    # inventory loop without its own handler, so the WHOLE chunk failed to
    # compile in the SolidWorks kernel ("expected 'except' or 'finally'"),
    # every save came back empty, and the turn died as "export failed for
    # prt/step: {}".  A chunk that cannot parse is a build breaker, not an
    # export hiccup -- pin it here so no rewrite can ship one.
    chunk = RB._export_chunk(Path("/tmp/d/part.SLDPRT"),
                              Path("/tmp/d/part.step"))
    try:
        compile(chunk, "<export_chunk>", "exec")
        check("the export chunk compiles (kernel syntax error = dead export)",
              True)
    except SyntaxError as exc:
        check("the export chunk compiles (kernel syntax error = dead export)",
              False, "line %s: %s" % (exc.lineno, exc.msg))

    # ---- 5e. the ~$ owner-lock class: PRT save refused on the retry -----
    # 2026-11-11 11:44, private historical session: attempt 1 saved
    # everything but the STEP was header-only; the content-gate retry met
    # the ``~$part.SLDPRT`` owner lock the open document had just created
    # and its PRT save came back ret 1 (file unchanged) while the STEP
    # saved fine -> terminal "export failed for prt".  The fake's lock file
    # models that state; the chunk's lock-clearer must remove it so the
    # retry's PRT save succeeds.  save_ret_seq makes the FIRST PRT save
    # refused (a lock owned by another SW process) and the second clean --
    # a retry alone, without the clearer, cannot fix that.
    good = _step_with_box(-50, -40, 0, 50, 40, 40)
    res, sess, out, tmp = run(tree, {"bodies": 1, "volume_mm3": 320000.0,
                                     "bbox_mm": [-50, -40, 0, 50, 40, 40]},
                              gate, step_seq=[good, good],
                              save_ret_seq=[1, 0])
    ev = json.loads((out / RB.EVIDENCE_NAME).read_text(encoding="utf-8"))
    check("a PRT save refused by the owner lock fails closed without re-export",
          res["rc"] == 8 and "native save refused" in res.get("reason", "")
          and sess.save_calls == 1 and not (out/RB.STEP_NAME).exists(), res.get("reason"))
    check("...and the refused native save is retained in evidence",
          (ev.get("export") or {}).get("prt", {}).get("ret") == 1, ev.get("export"))
    # and the lock that survives removal is flagged, not silently swallowed
    res, sess, out, tmp = run(tree, {"bodies": 1, "volume_mm3": 320000.0,
                                     "bbox_mm": [-50, -40, 0, 50, 40, 40]},
                              gate, step_bytes=good,
                              export_override={"save":
                                              {"prt": {"ret": 1, "bytes": 4096},
                                               "step": {"ret": 0, "bytes": 100}},
                                              "owner_lock_kept": [
                                                  {"file": "~$solid.SLDPRT",
                                                   "err": "PermissionError"}]})
    check("a refused PRT save is the terminal failure",
          res["rc"] == 8 and "native save refused" in (res.get("reason") or ""),
          res.get("reason"))

    # ---- 5f. a failed replay never overwrites the turn's old evidence ---
    # Two failed replays of the SAME turn number into the SAME out dir:
    # the first failure's replay.json is renamed to replay_failed_<stamp>.json
    # so the old scene survives next to the new one; the reader keeps
    # reading replay.json, the freshest result.
    res, sess, out, tmp = run(tree, {"bodies": 1, "volume_mm3": 320000.0},
                              gate, fail_on="create_new_part")
    check("a forced build failure lands rc 8", res["rc"] == 8, res)
    ev_fail = json.loads((out / RB.EVIDENCE_NAME).read_text(encoding="utf-8"))
    check("...and the failure is recorded as status 'failed'",
          ev_fail.get("status") == "failed", ev_fail.get("status"))
    sess_b = FakeSession(fail_on="create_new_part")
    sess_b.expect_export(out / RB.PRT_NAME, out / RB.STEP_NAME)
    res2 = asyncio.run(RB.replay(sess_b, tree, out, turn=1, gate=gate))
    ev_new = json.loads((out / RB.EVIDENCE_NAME).read_text(encoding="utf-8"))
    check("a second failed replay still writes the fresh replay.json",
          res2["rc"] == 8 and ev_new.get("status") == "failed",
          (res2.get("reason"), ev_new.get("status")))
    olds = sorted(p.name for p in out.iterdir()
                  if p.name.startswith("replay_failed_"))
    check("the first failure was archived, not overwritten",
          len(olds) == 1, olds)
    if olds:
        ev_old = json.loads((out / olds[0]).read_text(encoding="utf-8"))
        check("...and the archive holds that turn's failure evidence",
              ev_old.get("turn") == 1 and ev_old.get("status") == "failed",
              ev_old)

    # ---- 6. an out-of-vocabulary tree never reaches SolidWorks ----------
    bad = {"name": "x", "features": [{"op": "loft", "as": "a"}],
           "expect": {"volume_mm3": 1.0}}
    sess = FakeSession(measured={"bodies": 1, "volume_mm3": 1.0})
    tmp = Path(tempfile.mkdtemp())
    res = asyncio.run(RB.replay(sess, bad, tmp / "turn1", turn=1, gate=None))
    check("an out-of-vocabulary tree is refused before any SW call",
          res["rc"] == 8 and not sess.calls, (res, sess.calls))

    # ---- 7. a dead bridge becomes a card, not a crash -------------------
    res, sess, out, tmp = run(tree, {"bodies": 1, "volume_mm3": 320000.0},
                              gate, crash_on="create_new_part")
    check("a bridge crash is reported as rc 9 with the exception named",
          res["rc"] == 9 and "bridge died" in (res.get("reason") or ""), res)

    # ---- 8. record(): the next turn's predecessor is the MEASURED volume
    root = Path(tempfile.mkdtemp())
    sess_doc = SS.new_session(root, "cube")
    verdict = SS.apply(sess_doc["tree"],
                       [{"op": "add",
                         "feature": {"op": "extrude", "shape": "rect",
                                     "plane": "front", "w": 100, "h": 80,
                                     "depth": 40, "as": "body"},
                         "expect_mm3": 320000.0}])
    res = {"rc": 0, "step": "S:/x/step", "evidence": {"status": "done"}}
    entry = RB.record(sess_doc["id"], verdict, {"bodies": 1,
                                               "volume_mm3": 319999.5},
                      verdict["gate"], res, "cube 100x80x40",
                      [{"op": "add", "as": "body"}], root=root)
    reloaded = SS.load_session(root / sess_doc["id"])
    prev = SS.prev_measurement(reloaded)
    check("record() stores the turn and the step", entry["n"] == 1
          and entry["step"] == "S:/x/step")
    check("the next turn's predecessor is the MEASURED volume, not the point",
          prev["volume_mm3"] == 319999.5, prev)
    check("...and carries the post-turn tree for edit/delete bounds",
          prev["_tree"]["features"] == verdict["tree"]["features"])
    # The evidence must be ON DISK, not only on the returned dict.  It used to
    # be assigned to `entry` after record_turn had already saved the session,
    # so every turn on file had evidence: null (found 2026-11-17).
    on_disk = (reloaded.get("turns") or [{}])[-1]
    check("record() writes the replay evidence INTO the session file",
          (on_disk.get("evidence") or {}).get("status") == "done",
          on_disk.get("evidence"))
    check("...and the returned entry agrees with the file",
          entry.get("evidence") == on_disk.get("evidence"))
    try:
        RB.record(sess_doc["id"], verdict, {}, verdict["gate"],
                  {"rc": 8, "reason": "gate failed"}, "x", [], root=root)
        check("record() refuses a turn the replay refused", False)
    except RB.ReplayRefusal:
        check("record() refuses a turn the replay refused", True)

    # ---- 9. bad session ids never become paths -------------------------
    for bad_id in ("../../etc", "a b", "", "x" * 200):
        try:
            RB.session_dir_for(bad_id, tempfile.mkdtemp())
            check("bad session id %r refused" % (bad_id,), False)
        except RB.ReplayRefusal:
            check("bad session id %r refused" % (bad_id[:12],), True)

    # ---- 10. the SCRIPT trunk: script_steps bypass cad_features ---------
    script_tree = _script_tree()
    res, sess, out, tmp = run(script_tree,
                              {"bodies": 1, "volume_mm3": 8000.0,
                               "bbox_mm": [-10, -10, 0, 30, 10, 10]},
                              gate_8k())
    ev = {}
    if (out / RB.EVIDENCE_NAME).is_file():
        ev = json.loads((out / RB.EVIDENCE_NAME).read_text(encoding="utf-8"))
    check("a script_steps tree builds and exports", res["rc"] == 0, res)
    check("...through sw_script, not cad_features (no emit chunk)",
          len(sess.script_codes) == 1 and not sess.tree_codes,
          (len(sess.script_codes), len(sess.tree_codes)))
    check("...the mcp steps became individual tool calls",
          [n for n in sess.tools()
           if n in ("create_sketch", "draw_rectangle", "extrude_sketch")]
          == ["create_sketch", "draw_rectangle", "extrude_sketch"],
          sess.tools())
    check("...the evidence says the source was script_steps",
          (ev.get("script") or {}).get("source") == "script_steps",
          ev.get("script"))
    check("...and counts 2 steps, 1 of them mcp",
          (ev.get("script") or {}).get("n_steps") == 2
          and (ev.get("script") or {}).get("n_mcp") == 1, ev.get("script"))
    check("...the com step's code is in the one chunk",
          "'hole'" in (sess.script_codes[0] if sess.script_codes else ""),
          (sess.script_codes[0][:200] if sess.script_codes else ""))

    # ---- 11. import_step: a tree carrying import_from opens the FILE ----
    # 2026-11-12: the prelude of an import turn is connect -> units ->
    # open_document(import_from), NOT create_new_part; the gate is
    # import_baseline (the measured numbers of the file ARE the baseline).
    import_tree = dict(_script_tree())
    import_tree["import_from"] = "D:/parts/gear.step"
    import_tree["script_steps"] = []
    res, sess, out, tmp = run(import_tree,
                              {"bodies": 1, "volume_mm3": 123456.0,
                               "bbox_mm": [0, 0, 0, 60, 40, 30]},
                              {"mode": "import_baseline"})
    check("an import replay opens the file instead of minting a part",
          res["rc"] == 0, res)
    check("...and its prelude is connect -> units -> open_document",
          sess.tools()[:3] == ["connect_solidworks", "set_units",
                               "open_document"],
          sess.tools()[:3])
    check("...with the imported path as the open argument",
          sess.calls[2] == ("open_document", {"filepath": "D:/parts/gear.step"}),
          sess.calls[2])
    check("...and create_new_part never runs on an import turn",
          "create_new_part" not in sess.tools(), sess.tools())
    ev = json.loads((out / RB.EVIDENCE_NAME).read_text(encoding="utf-8"))
    check("...and the evidence records which file was imported",
          ev.get("import_from") == "D:/parts/gear.step", ev.get("import_from"))
    check("...the import baseline gate passes whatever the file measures",
          res["rc"] == 0 and res.get("measured", {}).get("volume_mm3")
          == 123456.0, res.get("measured"))
    # A multi-body import is still refused: the red line does not sleep.
    res, sess, out, tmp = run(import_tree,
                              {"bodies": 3, "volume_mm3": 123456.0},
                              {"mode": "import_baseline"}, union_after=3)
    check("an imported STEP with 3 bodies is refused by the hard gate",
          res["rc"] == 8 and "3 bodies" in (res.get("reason") or ""),
          res.get("reason"))

    # ---- the shape counts ride the measured dict into the gate -----------
    # 2026-11-25: faces/edges/circles are kernel fields the way bodies and
    # volume are; the hole check (sw_session.check_gate) stands down on
    # missing keys, so an executor that does not measure them changes
    # nothing.  Pinned here: the counts arrive verbatim, and a cut that
    # gained no faces is refused by its own claim.
    res, sess, out, tmp = run(one_feature_tree(),
                              {"bodies": 1, "volume_mm3": 320000.0,
                               "bbox_mm": [0, 0, 0, 100, 80, 40],
                               "faces": 12, "edges": 24, "circles": 12},
                              {"mode": "point", "expect_mm3": 320000.0,
                               "tol_pct": 0.5})
    check("the shape counts reach the evidence verbatim",
          res["rc"] == 0 and
          res.get("measured", {}).get("faces") == 12 and
          res.get("measured", {}).get("edges") == 24 and
          res.get("measured", {}).get("circles") == 12,
          res.get("measured"))
    gate = {"mode": "point", "expect_mm3": 320000.0, "tol_pct": 0.5,
            "prev_faces": 6, "expect_face_delta": 6,
            "prev_holes": 0, "claimed_holes": 6}
    res, sess, out, tmp = run(one_feature_tree(volume=320000.0),
                              {"bodies": 1, "volume_mm3": 320000.0,
                               "faces": 6, "edges": 12, "circles": 0},
                              gate)
    check("a cut that gained no faces is refused (the hole check)",
          res["rc"] == 8 and "face growth" in (res.get("reason") or ""),
          res.get("reason"))
    res, sess, out, tmp = run(one_feature_tree(volume=320000.0),
                              {"bodies": 1, "volume_mm3": 320000.0,
                               "faces": 12, "edges": 24, "circles": 12},
                              gate)
    check("...and six faces gained against a claim of six passes",
          res["rc"] == 0, res)
    res, sess, out, tmp = run(one_feature_tree(volume=320000.0),
                              {"bodies": 1, "volume_mm3": 320000.0},
                              gate)
    check("no shape counts at all = the gate stands down (old behaviour)",
          res["rc"] == 0, res)
    res, sess, out, tmp = run(one_feature_tree(volume=320000.0),
                              {"bodies": 1, "volume_mm3": 320000.0,
                               "faces": 6, "circles": 0},
                              {"mode": "point", "expect_mm3": 320000.0,
                               "tol_pct": 0.5})
    check("a gate without the hole keys is the old gate", res["rc"] == 0, res)

    shutil.rmtree(str(root), ignore_errors=True)
    print("%d ok, %d failed" % (len(PASS), len(FAIL)))
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
