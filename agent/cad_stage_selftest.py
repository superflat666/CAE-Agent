#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Self-test for agent/cad_stage.py -- no SolidWorks, no MCP, no bridge.

Run:  <venv python> agent/cad_stage_selftest.py
Exit: 0 all checks pass, 1 otherwise.

Two halves:

* the pure half (``plan`` / ``gate`` / the kernel chunks) -- arithmetic and
  recipe shape, asserted against the numbers P0 measured on the real machine
  (analytic volume 149214.60183660255 mm3, measured 149214.601837 mm3);
* the orchestration half -- a fake MCP session drives ``run_stage`` through
  happy path and three refusals.  The assertion that matters there is ORDER:
  the export chunk must never be called when the gate says no, because a STEP
  that reached disk is a STEP someone can hand to Abaqus.
"""

from __future__ import annotations

import asyncio
import ast
import hashlib
import json
import os
import shutil
import sys
import tempfile
from unittest.mock import patch
import step_handover as HO
from pathlib import Path

import cad_stage as C
from events import EventBus

PASS, FAIL = [], []


def check(name, condition, detail=""):
    (PASS if condition else FAIL).append(name)
    print("%-4s %s%s" % ("ok" if condition else "FAIL", name,
                         ("  <- " + str(detail)) if detail and not condition else ""))


PLATE = {"task_type": "plate_hole", "plate_len": 300.0, "plate_wid": 200.0,
         "thick": 10.0, "hole_dia": 20.0}
#: what P0 measured in SolidWorks on 2026-11-05 for exactly this spec
P0_VOLUME = 149214.601837
P0_BBOX = [0.0, 0.0, 0.0, 150.0, 100.0, 10.0]

#: A STEP that carries one solid, shaped like the real 18 KB exports of this
#: plate (measured 2026-11-05: MANIFOLD_SOLID_BREP=1, CLOSED_SHELL=1,
#: ADVANCED_FACE=7 -- 2 large faces, 2 symmetry, 2 outer, 1 hole).  Truncated
#: to the entities the content gate counts, but the FACE COUNT is the real 7:
#: knife 16's geometry report refuses anything under 4 faces per solid
#: ("half-written geometry"), so a one-face fixture would fail for a reason
#: that belongs to a different test.
GOOD_STEP = (b"ISO-10303-21;\nHEADER;\nFILE_DESCRIPTION(('STEP AP203'),'1');\n"
             b"ENDSEC;\nDATA;\n"
             b"#1 = MANIFOLD_SOLID_BREP('',#2);\n"
             b"#2 = CLOSED_SHELL('',(#3));\n"
             + b"".join(b"#%d = ADVANCED_FACE('',(#4),#5,.T.);\n" % i
                        for i in range(3, 10))
             + b"ENDSEC;\nEND-ISO-10303-21;\n")
#: What SolidWorks actually wrote on 2026-11-06: valid header, valid footer,
#: 4,459 bytes, no geometry.
EMPTY_STEP = (b"ISO-10303-21;\nHEADER;\nFILE_DESCRIPTION(('STEP AP203'),'1');\n"
              b"FILE_SCHEMA(('CONFIG_CONTROL_DESIGN'));\nENDSEC;\nDATA;\n"
              b"ENDSEC;\nEND-ISO-10303-21;\n")


# --------------------------------------------------------------------------
# fake MCP session
# --------------------------------------------------------------------------
class _Content:
    def __init__(self, text):
        self.text = text


class _Result:
    def __init__(self, text, is_error=False):
        self.content = [_Content(text)]
        self.isError = is_error


class FakeSession:
    """Answers tool calls from a table; records the order of what was called.

    ``fail_on`` makes that one tool answer "[ERROR] ..." -- the SolidWorks server
    reports failure in the text, never through ``isError``, so the fake has to
    fail the same way or the test would prove the wrong thing.
    """

    def __init__(self, measured=None, fail_on=None, step_bytes=None):
        self.measured = measured
        self.fail_on = fail_on
        # A real export carries geometry.  The fake used to be the three bytes
        # "fake\n", which passed the old byte-count gate and would fail the
        # content gate added in knife 15 -- correctly, but for a reason that
        # belongs to a different test.
        self.step_bytes = (GOOD_STEP if step_bytes is None else step_bytes)
        self.calls = []            # [(tool, args)]
        self.exported = []         # paths written by the export chunk
        self.tree_codes = []       # feature-tree chunks the runner emitted
        self._paths = {}

    async def call_tool(self, name, arguments, read_timeout_seconds=None):
        self.calls.append((name, dict(arguments or {})))
        if self.fail_on == name:
            return _Result("[ERROR] %s failed on purpose\nError Code: 103 (swExtrudeError)" % name)
        if name != "execute_python":
            return _Result("[SUCCESS] %s ok\nDetails: {\n  \"stub\": true\n}" % name)
        code = arguments.get("code") or ""
        if '_proof = _stage_export(_built,' in code:
            proof = {}
            if self._paths.get('export'):
                line = next(l.strip() for l in code.splitlines() if l.strip().startswith('_proof = _stage_export(_built,'))
                call = ast.parse(line).body[0].value
                stage = Path(ast.literal_eval(call.args[1])); source = ast.literal_eval(call.args[2])
                source.update(area_mm2=2800.,centroid_mm=[20.,10.,5.])
                stage.parent.mkdir(parents=True,exist_ok=True); stage.write_bytes(self.step_bytes)
                sha = hashlib.sha256(self.step_bytes).hexdigest()
                _STUBS[str(stage.resolve())] = dict(ok=True,backend='occt',valid_brep=True,sha256=sha,imported=dict(source))
                proof = dict(ok=False,export_ok=True,restored=True,source=source,sha256=sha,save_ret=0,
                             source_document={'title':'Part1','path':''},inventory_before_export=[['part1','']])
            payload = {'handover':proof,'save':{'step':{'ret':0,'bytes':len(self.step_bytes)}},
                       'doc':{'title':'Part1','path':''},'sw':{'documents':2,'titles':['Part1','solid.SLDPRT']}}
            return _Result("[SUCCESS] === Result ===\n%s\nDetails: %s" % (json.dumps(payload),json.dumps({'result':json.dumps(payload)})))
        if 'source identity changed before native save' in code:
            Path(self._paths['export'][0]).write_bytes(b'native part stub')
            self.exported.extend(self._paths['export'])
            payload = {'ok':True,'prt':{'ret':0,'bytes':4096}}
            return _Result("[SUCCESS] === Result ===\n%s\nDetails: %s" % (json.dumps(payload),json.dumps({'result':json.dumps(payload)})))
        if "FeatureExtrusion2" in code:
            # The feature-tree chunk reports its own build record; ``ok`` is the
            # chunk's own verdict, and run_stage refuses when it is absent.
            self.tree_codes.append(code)
            payload = dict(self.measured or {})
            payload.setdefault("ok", True)
            payload.setdefault("ops", [{"op": "extrude", "name": "skin",
                                        "feature": "凸台-拉伸1"}])
            return _Result("[SUCCESS] === Result ===\n%s\nDetails: %s"
                           % (json.dumps(payload), json.dumps({"result": json.dumps(payload)})))
        payload = dict(self.measured or {})
        return _Result("[SUCCESS] === Result ===\n%s\nDetails: %s"
                       % (json.dumps(payload), json.dumps({"result": json.dumps(payload)})))

    def expect_export(self, prt, step):
        self._paths["export"] = [str(prt), str(step)]

    # which step names were actually reached
    def tools(self):
        return [n for n, _ in self.calls]


def good_measure(bodies=1, volume=P0_VOLUME, bbox=None, union=None):
    bbox = list(P0_BBOX if bbox is None else bbox)
    per = [{"box_mm": list(bbox), "volume_mm3": volume / bodies} for _ in range(bodies)]
    return {"bodies": bodies, "per_body": per, "volume_mm3": volume,
            "bbox_mm": bbox, "bodies_before": bodies, "per_body_before": per,
            "union": union}


class Collector:
    def __init__(self):
        self.events = []

    def __call__(self, event):
        self.events.append(event)

    def types(self):
        return [e["type"] for e in self.events]

    def reasons(self):
        return [e.get("reason") for e in self.events if e["type"] == "cad.fail"]


_STUBS = {}
def fake_verify(path):
    return _STUBS[str(Path(path).resolve())]

@patch.object(HO, 'run_verifier', new=fake_verify)
def run(tmp, measured, fail_on=None, spec=None, export_ok=True, step_bytes=None):
    """One run_stage through a fake session; returns (result, session, bus)."""
    bus = EventBus("cad_selftest")
    sink = Collector()
    bus.subscribe(sink)
    sess = FakeSession(measured=measured, fail_on=fail_on, step_bytes=step_bytes)
    if export_ok:
        sess.expect_export(Path(tmp) / "cad" / C.PRT_NAME, Path(tmp) / "cad" / C.STEP_NAME)
    res = asyncio.run(C.run_stage(sess, bus, spec if spec is not None else PLATE, tmp))
    return res, sess, sink


# --------------------------------------------------------------------------
def main():
    # ---- 1. plan: the quarter model, and the analytic numbers -----------
    p = C.plan(PLATE)
    check("plan: 300x200x10 with d20 -> quarter 150x100x10, R10",
          (p["hl"], p["hw"], p["t"], p["r"]) == (150.0, 100.0, 10.0, 10.0),
          (p["hl"], p["hw"], p["t"], p["r"]))
    want = (150.0 * 100.0 - 3.141592653589793 * 10.0 ** 2 / 4.0) * 10.0
    check("plan: volume is (HL*HW - pi*R^2/4)*T",
          abs(p["volume_mm3"] - want) < 1.0e-9, (p["volume_mm3"], want))
    check("plan: volume matches the P0 measurement to 1e-9 relative",
          abs(p["volume_mm3"] - P0_VOLUME) / P0_VOLUME < 1.0e-9,
          (p["volume_mm3"], P0_VOLUME))
    check("plan: bbox is the quarter extent in mm",
          p["bbox_mm"] == P0_BBOX, p["bbox_mm"])
    check("plan: family is named, so the report can say what was built",
          p["family"] == "plate_quarter", p["family"])

    # ---- 1b. the frozen plan: knife 19 moved geometry into data ----------
    # ``cad_stage.plan`` used to be an ``if task_type == ...`` ladder; it now
    # asks ``recipes.json``.  A refactor of the thing that decides every CAD
    # number is exactly the change that must not move a digit, so the output of
    # the pre-refactor code (commit e2826dd) is frozen in a file and compared
    # whole -- volume, bbox, every echoed dimension, the tool call list, the
    # shell feature tree.  A new key is allowed (the plan now names its recipe);
    # a changed value is not.
    golden_path = Path(__file__).resolve().parent / "golden_cad_plan.json"
    golden = json.loads(golden_path.read_text(encoding="utf-8"))
    for name, spec in golden["spec"].items():
        got = json.loads(json.dumps(C.plan(dict(spec)), ensure_ascii=False,
                                    sort_keys=True, default=str))
        want_plan = golden["plan"][name]
        bad_keys = [k for k in want_plan if want_plan[k] != got.get(k)]
        check("frozen plan: %s still matches e2826dd exactly" % name,
              not bad_keys, [(k, want_plan[k], got.get(k)) for k in bad_keys[:3]])

    # ---- 2. plan refuses what it cannot build --------------------------
    for bad, why in (
            ({"task_type": "frustum"}, "no recipe for a frustum yet"),
            (dict(PLATE, thick=0.0), "zero thickness"),
            (dict(PLATE, hole_dia=400.0), "hole bigger than the plate"),
            ({}, "no task type at all")):
        try:
            C.plan(bad)
            check("plan refuses %s" % why, False, "no exception")
        except C.CadUnsupported as exc:
            check("plan refuses %s" % why, bool(str(exc)), str(exc)[:60])

    # ---- 2b. the thin-wall tube: a feature TREE, and the union volume --
    # The flanged number is the important one: 7,310,564.645 mm3 is what the
    # real kernel measured in knife 15 for these four features, and the naive
    # sum of the three rings is 7,498,583 mm3.  Getting 7,310,564.6447 here
    # means the analytic formula subtracts exactly the two overlaps the union
    # removes -- i.e. the CAD gate and Abaqus will agree about the part.
    tube = C.plan({"task_type": "shell_cyl", "dia": 1000.0, "height": 500.0,
                   "skin_thick": 2.5})
    check("tube: bare tube is one ring extrude",
          len(tube["tree"]["features"]) == 1, tube["tree"]["features"])
    check("tube: volume pi*(R^2-r^2)*H",
          abs(tube["volume_mm3"] - 3917173.33994) < 1.0e-3, tube["volume_mm3"])
    check("tube: bbox is centred on the axis, z from 0",
          tube["bbox_mm"] == [-500.0, -500.0, 0.0, 500.0, 500.0, 500.0],
          tube["bbox_mm"])
    check("tube: no build steps -- the tree IS the recipe",
          tube["build"] == [] and tube.get("tree"), tube.get("build"))
    flanged = C.plan({"task_type": "shell_cyl", "dia": 1000.0, "height": 500.0,
                      "skin_thick": 2.5, "flange_w": 50.0, "flange_thick": 12.0})
    check("tube+flanges: union volume = 7,310,564.645 (kernel-measured)",
          abs(flanged["volume_mm3"] - 7310564.645) < 1.0e-2,
          flanged["volume_mm3"])
    check("tube+flanges: naive ring sum would be 7,498,583 (overlap counted twice)",
          abs(flanged["volume_mm3"] - 7498582.86) > 100000.0,
          flanged["volume_mm3"])
    check("tube+flanges: second flange sits on its own reference plane",
          [f.get("as") for f in flanged["tree"]["features"]]
          == ["skin", "flange_a", "top_plane", "flange_b"],
          flanged["tree"]["features"])
    check("tube+flanges: that plane is at H-ft, not an extrude offset",
          flanged["tree"]["features"][2]["offset"] == 488.0,
          flanged["tree"]["features"][2])
    check("tube: signature names the family, so a plate cannot hit its cache",
          C.signature({"task_type": "shell_cyl"})[0] == "shell_cyl"
          and C.signature(PLATE)[0] == "plate_quarter",
          (C.signature({"task_type": "shell_cyl"}), C.signature(PLATE)))
    check("tube: signature text is D/H/T",
          C.signature_text(C.signature({"task_type": "shell_cyl",
                                        "dia": 1000.0, "height": 500.0,
                                        "skin_thick": 2.5})) == "D1000 H500 T2.5",
          C.signature_text(C.signature({"task_type": "shell_cyl"})))
    check("tube: signature text appends the flange when there is one",
          C.signature_text(C.signature({"task_type": "shell_cyl", "dia": 1000.0,
                                        "height": 500.0, "skin_thick": 2.5,
                                        "flange_w": 50.0, "flange_thick": 12.0}))
          == "D1000 H500 T2.5 FW50 FT12")
    for bad, why in (
            ({"task_type": "shell_cyl", "skin_thick": 600.0}, "wall thicker than radius"),
            ({"task_type": "shell_cyl", "flange_w": 50.0}, "flange width with no thickness"),
            ({"task_type": "shell_cyl", "flange_w": 50.0, "flange_thick": 400.0},
             "flange thicker than half the height")):
        try:
            C.plan(bad)
            check("tube refuses %s" % why, False, "no exception")
        except C.CadUnsupported as exc:
            check("tube refuses %s" % why, bool(str(exc)), str(exc)[:60])

    # ---- 3. the recipe: order, units, and which number goes where ------
    steps = [n for n, _ in p["build"]]
    check("recipe: connects to SolidWorks first",
          steps[0] == "connect_solidworks", steps[:2])
    check("recipe: sets mm before any geometry call",
          steps.index("set_units") < steps.index("draw_rectangle"), steps)
    check("recipe: new part -> sketch -> extrude -> face sketch -> cut",
          steps == ["connect_solidworks", "set_units", "create_new_part",
                    "create_sketch", "draw_rectangle", "extrude_sketch",
                    "create_sketch_on_face", "draw_circle", "cut_extrude"], steps)
    args = dict(p["build"])
    check("recipe: rectangle spans the quarter plate from the origin",
          (args["draw_rectangle"]["x1"], args["draw_rectangle"]["y1"],
           args["draw_rectangle"]["x2"], args["draw_rectangle"]["y2"])
          == (0.0, 0.0, 150.0, 100.0), args["draw_rectangle"])
    check("recipe: extrusion depth is the plate thickness, one direction",
          args["extrude_sketch"]["depth"] == 10.0
          and args["extrude_sketch"]["both_directions"] is False,
          args["extrude_sketch"])
    check("recipe: the hole sketch sits on the TOP face centre",
          (args["create_sketch_on_face"]["x"], args["create_sketch_on_face"]["y"],
           args["create_sketch_on_face"]["z"]) == (75.0, 50.0, 10.0),
          args["create_sketch_on_face"])
    check("recipe: the circle is at the sketch origin (= plate corner) with R",
          (args["draw_circle"]["x"], args["draw_circle"]["y"],
           args["draw_circle"]["radius"]) == (0.0, 0.0, 10.0), args["draw_circle"])
    check("recipe: the cut goes through the whole thickness",
          args["cut_extrude"]["through_all"] is True, args["cut_extrude"])
    # A typo in a tool name costs a full SolidWorks round-trip to discover.
    KNOWN = {"connect_solidworks", "set_units", "create_new_part", "create_sketch",
             "draw_rectangle", "extrude_sketch", "create_sketch_on_face",
             "draw_circle", "cut_extrude", "execute_python"}
    check("recipe: every tool name is one the SolidWorks server advertises",
          set(steps) <= KNOWN, set(steps) - KNOWN)

    # ---- 4. gate ------------------------------------------------------
    g = C.gate(good_measure(), p)
    check("gate: the P0 solid passes", g["ok"], g["lines"])
    check("gate: and its relative volume difference is at round-off",
          g["volume_rel"] < 1.0e-8, g["volume_rel"])
    check("gate: all three checks are reported, not just the first failure",
          sorted(g["checks"]) == ["bbox", "bodies", "volume"], sorted(g["checks"]))

    g2 = C.gate(good_measure(bodies=2, volume=2 * P0_VOLUME), p)
    check("gate: two bodies fails", not g2["ok"] and not g2["checks"]["bodies"], g2["checks"])
    check("gate: and the line says the entity count out loud",
          any("不是单一实体" in ln for ln in g2["lines"]), g2["lines"][0])

    g3 = C.gate(good_measure(volume=2 * P0_VOLUME), p)
    check("gate: a wrong volume fails the volume check only",
          (not g3["ok"]) and not g3["checks"]["volume"] and g3["checks"]["bbox"], g3["checks"])
    check("gate: the refusal prints how far off it was",
          any("%.3e" % g3["volume_rel"] in ln for ln in g3["lines"]), g3["lines"])

    g4 = C.gate(good_measure(bbox=[0.0, 0.0, 0.0, 150.0, 100.0, 12.0]), p)
    check("gate: a displaced/short solid fails the bbox check",
          (not g4["ok"]) and not g4["checks"]["bbox"]
          and abs(g4["bbox_max_dev_mm"] - 2.0) < 1e-12, g4["bbox_max_dev_mm"])

    # the tolerance is a real edge, not decoration
    just_in = dict(p, volume_mm3=p["volume_mm3"])
    near = P0_VOLUME * (1.0 + C.TOL_VOLUME * 0.9)
    far = P0_VOLUME * (1.0 + C.TOL_VOLUME * 1.1)
    check("gate: 0.9x the tolerance passes",
          C.gate(good_measure(volume=near), just_in)["checks"]["volume"], near)
    check("gate: 1.1x the tolerance fails",
          not C.gate(good_measure(volume=far), just_in)["checks"]["volume"], far)
    check("gate: tolerance is 0.1 percent of volume",
          C.TOL_VOLUME == 1.0e-3, C.TOL_VOLUME)

    # ---- 5. the parser the whole thing rests on ------------------------
    txt = ('[SUCCESS] === Result ===\n{"a": 1}\nDetails: {\n  "result": "{\\"a\\": 1}"\n}')
    check("_details: pulls the JSON body out of format_result",
          C._details(txt) == {"result": '{"a": 1}'}, C._details(txt))
    check("_details: no Details block -> empty dict, never an exception",
          C._details("[SUCCESS] nothing here") == {}, C._details("[SUCCESS] x"))

    # ---- 6. the kernel chunks are shippable ---------------------------
    for name in ("MEASURE_CODE", "EXPORT_CODE"):
        code = getattr(C, name)
        check("%s: pure ASCII (it crosses a JSON hop into another interpreter)"
              % name, all(ln.isascii() for ln in code.splitlines()),
              [ln for ln in code.splitlines() if not ln.isascii()][:1])
        src = (code.replace("__PRT__", repr("D:/tmp/a b/solid.SLDPRT"))
                   .replace("__STEP__", repr("D:/tmp/a b/solid.step")))
        try:
            compile(src, name, "exec")
            check("%s: compiles" % name, True)
        except SyntaxError as exc:
            check("%s: compiles" % name, False, exc)
    check("MEASURE_CODE: joins with the verified boolean op (SWBODYADD=15903)",
          "15903" in C.MEASURE_CODE and "InsertCombineFeature" in C.MEASURE_CODE)
    check("MEASURE_CODE: has no leftover placeholder",
          "__" not in C.MEASURE_CODE.replace("__name__", ""), )
    check("EXPORT_CODE: both placeholders are present before substitution",
          "__PRT__" in C.EXPORT_CODE and "__STEP__" in C.EXPORT_CODE)
    lit = C._ascii_literal("D:/runs/2026-11-05_knife14 （测）/cad/solid.step")
    check("_ascii_literal: round-trips a path with spaces and full-width parens",
          eval(lit) == "D:/runs/2026-11-05_knife14 （测）/cad/solid.step", lit)
    check("_ascii_literal: emits forward slashes (no escape soup in the chunk)",
          "\\\\" not in lit, lit)

    # ---- 7. end to end through a fake session ------------------------
    tmp = Path(tempfile.mkdtemp(prefix="cad_selftest_"))
    try:
        res, sess, sink = run(tmp, good_measure())
        check("e2e: happy path returns rc 0 and the STEP path",
              res["rc"] == 0 and res["step"].endswith(C.STEP_NAME), (res["rc"], res["step"]))
        check("e2e: the STEP was actually written",
              C.step_for(tmp).is_file(), C.step_for(tmp))
        check("e2e: the evidence file records done + the sha256 of the file",
              json.loads((tmp / "cad" / C.EVIDENCE_NAME).read_text(encoding="utf-8"))
              ["step"]["sha256"]
              == hashlib.sha256(C.step_for(tmp).read_bytes()).hexdigest())
        check("e2e: events run start -> build -> gate -> geometry -> export -> done",
              [t for t in sink.types() if t.startswith("cad.")]
              == ["cad.start", "cad.build", "cad.gate", "cad.geometry",
                  "cad.export", "cad.done"],
              sink.types())
        check("e2e: the export chunk is called AFTER the gate event",
              sink.types().index("cad.gate") < sink.types().index("cad.export"))
        # Knife 16: the geometry health report is built from the file Abaqus
        # will read, and the plate is a thin (but meshable) body.
        geo = res["evidence"].get("geometry") or {}
        check("e2e: the geometry report reached the evidence",
              geo.get("solids") == 1 and geo.get("faces") == 7,
              {k: geo.get(k) for k in ("solids", "faces")})
        check("e2e: ... and it read the 10 mm plate thickness from the spec",
              geo.get("min_wall_mm") == 10.0 and geo.get("min_wall_source") == "spec",
              (geo.get("min_wall_mm"), geo.get("min_wall_source")))
        check("e2e: ... and it says tets are feasible for this part",
              geo.get("verdict") == "ok" and (geo.get("advice") or {}).get("feasible") is True,
              (geo.get("verdict"), (geo.get("advice") or {}).get("feasible")))
        check("e2e: every build tool ran exactly once, in recipe order",
              sess.tools()[:9] == [n for n, _ in p["build"]], sess.tools()[:10])
        # Measured 2026-11-05: without this, P0's probing left 13 documents open
        # and the NEXT run's SaveAs3 landed on a path a live document owned.
        check("e2e: the part is closed afterwards (one document per run)",
              sess.tools().count("close_document") == 1, sess.tools())

        # Knife 15, measured 2026-11-06: the geometry gate passed and then BOTH
        # SaveAs3 calls returned 1, because the run dir was relative and
        # SolidWorks resolves it against ITS working directory.  The chunk must
        # carry an absolute path no matter what the caller passed.
        _tmp_rel = Path(tempfile.mkdtemp(prefix="cad_selftest_rel_",
                                         dir=str(Path.cwd())))
        try:
            _rel = Path(os.path.relpath(str(_tmp_rel), str(os.getcwd())))
            _res_rel, _sess_rel, _sink_rel = run(_rel, good_measure())
            _code = [a.get("code") or "" for (n, a) in _sess_rel.calls
                     if n == "execute_python" and "SaveAs3" in (a.get("code") or "")][-1]
            check("e2e: a relative run dir still reaches SolidWorks as an absolute path",
                  _res_rel["rc"] == 0
                  and json.dumps(_res_rel["evidence"]["handover"]["stage"]) in _code,
                  _code[:400])
            check("e2e: ... and step_for agrees, so P3 hands Abaqus the same path",
                  C.step_for(_rel).is_absolute()
                  and C.step_for(_rel) == C.step_for(_tmp_rel))
        finally:
            shutil.rmtree(_tmp_rel, ignore_errors=True)

        # 7b: two lumps, union cannot help -> refuse, never export
        tmp_b = Path(tempfile.mkdtemp(prefix="cad_selftest_b_"))
        try:
            union = {"add_op": 15903, "bodies_before": 2, "bodies_after": 2,
                     "tries": [{"ret": "none", "bodies_after": 2}]}
            res_b, sess_b, sink_b = run(tmp_b, good_measure(bodies=2, union=union))
            check("e2e: two disjoint lumps -> rc 8", res_b["rc"] == C.CAD_RC, res_b["rc"])
            check("e2e: and NO export call was made at all",
                  "SaveAs3" not in json.dumps([c for c in sess_b.calls]),
                  sess_b.tools())
            check("e2e: the reason names the failed check and the union attempt",
                  "bodies" in (res_b["reason"] or "")
                  and "布尔合并" in (res_b["reason"] or ""), res_b["reason"])
            check("e2e: a failed run still leaves the numbers behind",
                  json.loads((tmp_b / "cad" / C.EVIDENCE_NAME).read_text(encoding="utf-8"))
                  ["status"] == "failed")
            check("e2e: cad.fail reached the event bus (the console prints this)",
                  sink_b.reasons() and "bodies" in sink_b.reasons()[0], sink_b.reasons())
            check("e2e: no cad.done / cad.export on the refusal path",
                  "cad.done" not in sink_b.types()
                  and "cad.export" not in sink_b.types(), sink_b.types())
        finally:
            shutil.rmtree(str(tmp_b), ignore_errors=True)

        # 7b2: SolidWorks returns success and writes a geometry-less file.
        # Measured 2026-11-06: ret=0, 4,459 bytes, valid header/footer, no
        # MANIFOLD_SOLID_BREP.  The old gate accepted it and Abaqus failed 20 s
        # later with "STEP 文件..." -- the cause was three stations upstream.
        tmp_e = Path(tempfile.mkdtemp(prefix="cad_selftest_e_"))
        try:
            res_e, sess_e, sink_e = run(tmp_e, good_measure(), step_bytes=EMPTY_STEP)
            check("e2e: an exports-with-no-geometry STEP is refused at the CAD stage",
                  res_e["rc"] == C.CAD_RC and "MANIFOLD_SOLID_BREP=0" in (res_e["reason"] or ""),
                  res_e["reason"])
            check("e2e: ... and the counts are in the evidence, not just the sentence",
                  json.loads((tmp_e / "cad" / C.EVIDENCE_NAME).read_text(encoding="utf-8"))
                  ["step_geometry"]["manifold_solid_brep"] == 0,
                  json.loads((tmp_e / "cad" / C.EVIDENCE_NAME).read_text(
                      encoding="utf-8")).get("step_geometry"))
            check("e2e: ... and nothing is announced as a handover",
                  "cad.done" not in sink_e.types()
                  and any(e.get("where") == "step_content" for e in sink_e.events),
                  sink_e.types())
            # The refusal has to carry the one fact the 2026-11-05 record was
            # missing: how many documents SolidWorks had open.  Naming the
            # suspicion without pretending it is a verdict.
            check("e2e: ... and the refusal names the open-document inventory",
                  "2 份文档" in (res_e["reason"] or "")
                  and "solid.SLDPRT" in (res_e["reason"] or ""), res_e["reason"])
            check("e2e: ... and the inventory reaches the evidence file",
                  (json.loads((tmp_e / "cad" / C.EVIDENCE_NAME).read_text(encoding="utf-8"))
                   .get("export") or {}).get("sw", {}).get("documents") == 2,
                  json.loads((tmp_e / "cad" / C.EVIDENCE_NAME).read_text(
                      encoding="utf-8")).get("export"))
        finally:
            shutil.rmtree(str(tmp_e), ignore_errors=True)

        # 7b3: the tube is built from a feature TREE, not a tool-call recipe.
        # Same three gates, same export, same evidence -- but the recipe is one
        # chunk that creates and measures four features, so the tool sequence
        # before it is only the prelude.
        SHELL = {"task_type": "shell_cyl", "dia": 1000.0, "height": 500.0,
                 "skin_thick": 2.5}
        tmp_t = Path(tempfile.mkdtemp(prefix="cad_selftest_t_"))
        try:
            shell_measured = good_measure(volume=3917173.339945,
                                          bbox=[-500.0, -500.0, 0.0, 500.0, 500.0, 500.0])
            res_t, sess_t, sink_t = run(tmp_t, shell_measured, spec=SHELL)
            check("tree e2e: rc 0 and a STEP on disk",
                  res_t["rc"] == 0 and C.step_for(tmp_t).is_file(),
                  (res_t["rc"], res_t["step"]))
            check("tree e2e: the prelude is connect -> mm -> new part, then the chunk",
                  sess_t.tools() == ["connect_solidworks", "set_units",
                                     "create_new_part", "execute_python",
                                     "execute_python", "execute_python", "execute_python",
                                     "close_document"],
                  sess_t.tools())
            check("tree e2e: exactly one feature-tree chunk was emitted",
                  len(sess_t.tree_codes) == 1, len(sess_t.tree_codes))
            check("tree e2e: the chunk is pure ASCII (it travels as JSON)",
                  all(ord(ch) < 128 for ch in sess_t.tree_codes[0]),
                  [ch for ch in sess_t.tree_codes[0] if ord(ch) > 127][:3])
            check("tree e2e: the build record reached the evidence",
                  (res_t["evidence"].get("tree") or {}).get("ops"),
                  res_t["evidence"].get("tree"))
            check("tree e2e: the geometry report reads the wall from the TREE",
                  (res_t["evidence"].get("geometry") or {}).get("min_wall_mm") == 2.5
                  and (res_t["evidence"].get("geometry") or {}).get("min_wall_source")
                  == "tree",
                  res_t["evidence"].get("geometry", {}).get("min_wall_source"))
            check("tree e2e: the tube is reported as thin, not as a plate",
                  (res_t["evidence"].get("geometry") or {}).get("thin_ratio") < 0.01,
                  res_t["evidence"].get("geometry", {}).get("thin_ratio"))
            check("tree e2e: ... and the advice is shell elements, with a number",
                  ((res_t["evidence"].get("geometry") or {}).get("advice") or {})
                  .get("element_family") == "shell",
                  (res_t["evidence"].get("geometry") or {}).get("advice"))
            check("tree e2e: the events named the family and the tree path",
                  "cad.build" in sink_t.types() and "cad.geometry" in sink_t.types(),
                  sink_t.types())
        finally:
            shutil.rmtree(str(tmp_t), ignore_errors=True)

        # 7c: a build step fails -> refuse before measuring
        tmp_c = Path(tempfile.mkdtemp(prefix="cad_selftest_c_"))
        try:
            res_c, sess_c, sink_c = run(tmp_c, good_measure(), fail_on="draw_rectangle")
            check("e2e: a failed SolidWorks call -> rc 8", res_c["rc"] == C.CAD_RC, res_c["rc"])
            check("e2e: the reason names the step and the tool",
                  "draw_rectangle" in (res_c["reason"] or ""), res_c["reason"])
            check("e2e: nothing was measured after the failure",
                  "execute_python" not in sess_c.tools(), sess_c.tools())
            check("e2e: the half-built document is still closed",
                  "close_document" in sess_c.tools(), sess_c.tools())
            check("e2e: the evidence names the step that refused",
                  "failed_step" in json.loads(
                      (tmp_c / "cad" / C.EVIDENCE_NAME).read_text(encoding="utf-8")))
        finally:
            shutil.rmtree(str(tmp_c), ignore_errors=True)

        # 7d: unsupported spec -> refuse with no MCP call whatsoever
        tmp_d = Path(tempfile.mkdtemp(prefix="cad_selftest_d_"))
        try:
            res_d, sess_d, sink_d = run(tmp_d, good_measure(),
                                        spec=dict(PLATE, task_type="frustum"))
            check("e2e: an unsupported family -> rc 8", res_d["rc"] == C.CAD_RC, res_d["rc"])
            check("e2e: and SolidWorks is not even contacted", sess_d.calls == [],
                  sess_d.tools())
            # Knife 19: the refusal is derived from the library, so it names the
            # way out (add a recipe / measure a primitive), not a hardcoded menu.
            check("e2e: the reason says where the recipe goes",
                  "recipes.json" in (res_d["reason"] or ""), res_d["reason"])
            check("e2e: the reason names what the library already has",
                  "shell_tube" in (res_d["reason"] or ""), res_d["reason"])
        finally:
            shutil.rmtree(str(tmp_d), ignore_errors=True)
    finally:
        shutil.rmtree(str(tmp), ignore_errors=True)

    print("")
    print("CAD_STAGE_SELFTEST: %d passed, %d failed" % (len(PASS), len(FAIL)))
    return 0 if not FAIL else 1


if __name__ == "__main__":
    sys.exit(main())
