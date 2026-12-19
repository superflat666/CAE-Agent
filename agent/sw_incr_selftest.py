# -*- coding: utf-8 -*-
"""Offline self-test for agent/sw_incr.py -- the delta planner and the
fallback contract, with no SolidWorks and no COM.

What it pins (each is a rule the module promises, and each has already been
the difference between a correct turn and a silent no-op on this machine):

  * an unsupported change shape returns None (=> the caller uses the full
    replay) rather than guessing;
  * ``added`` picks exactly the new steps out of the resulting table;
  * ``replaced`` picks exactly the step the change names;
  * ``dropped`` is recognised on its own;
  * a turn that BOTH adds and drops, or a ``rewrote``, is NOT incremental;
  * a session with no part.SLDPRT on disk is NOT incremental (there is no
    document to append to);
  * ``can_replace_in_place`` refuses a COM step and a step that builds two
    sketches -- redrawing those is untested, so they must fall back;
  * the generated COM code for a replaced step compiles, and a step with no
    drawing calls still produces compilable code.

Run:  sh runs/run_probe.sh agent/sw_incr_selftest.py
"""
from __future__ import annotations

import sys
import asyncio
import json
import tempfile
import types
from unittest.mock import patch
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import sw_incr as INC          # noqa: E402

PASS = []
FAIL = []


def check(name, cond, detail=""):
    if cond:
        PASS.append(name)
        print("ok   %s" % name)
    else:
        FAIL.append(name)
        print("FAIL %s   <- %s" % (name, detail))


def mcp_step(n, calls, label="step"):
    return {"n": n, "kind": "mcp", "label": label, "calls": calls}


def com_step(n, code="x = 1", label="com step"):
    return {"n": n, "kind": "com", "label": label, "code": code}


BLOCK = mcp_step(1, [["create_sketch", {"plane": "Front"}],
                     ["draw_rectangle", {"x1": -50, "y1": -40,
                                         "x2": 50, "y2": 40, "unit": "mm"}],
                     ["extrude_sketch", {"depth": 40, "unit": "mm"}]],
                 "block 100x80x40")
HOLE = mcp_step(2, [["create_sketch_on_face", {"x": 0, "y": 0, "z": 40,
                                               "unit": "mm"}],
                    ["draw_circle", {"x": 0, "y": 0, "radius": 10,
                                     "unit": "mm"}],
                    ["cut_extrude", {"depth": 40, "through_all": True,
                                     "unit": "mm"}]], "D20 hole")


def test_plan_delta():
    tree2 = {"script_steps": [BLOCK, HOLE]}
    p = INC.plan_delta({"added": [2], "replaced": None, "dropped": False,
                        "rewrote": False}, tree2, True)
    check("added: picks exactly the new step",
          p and p["kind"] == "added" and len(p["steps"]) == 1
          and p["steps"][0]["n"] == 2, str(p))

    p = INC.plan_delta({"added": [1, 2], "replaced": None, "dropped": False},
                       tree2, True)
    check("added: two new steps are both picked",
          p and len(p["steps"]) == 2, str(p))

    p = INC.plan_delta({"added": [], "replaced": 2, "dropped": False},
                       tree2, True)
    check("replaced: picks the named step",
          p and p["kind"] == "replaced" and p["step"]["n"] == 2, str(p))

    p = INC.plan_delta({"added": [], "replaced": None, "dropped": True},
                       tree2, True)
    check("dropped: recognised on its own",
          p and p["kind"] == "dropped", str(p))


def test_fallbacks():
    tree2 = {"script_steps": [BLOCK, HOLE]}
    check("a rewrote turn is NOT incremental",
          INC.plan_delta({"rewrote": True, "added": []}, tree2, True) is None)
    check("add + drop together is NOT incremental",
          INC.plan_delta({"added": [2], "dropped": True}, tree2, True) is None)
    check("no change at all is NOT incremental",
          INC.plan_delta({"added": [], "replaced": None, "dropped": False},
                         tree2, True) is None)
    check("no part.SLDPRT on disk is NOT incremental",
          INC.plan_delta({"added": [2]}, tree2, False) is None)
    check("a change naming a step that is not in the table is NOT incremental",
          INC.plan_delta({"added": [9]}, tree2, True) is None)
    check("a change naming a missing replaced step is NOT incremental",
          INC.plan_delta({"replaced": 7}, tree2, True) is None)
    check("a non-dict change is NOT incremental",
          INC.plan_delta(None, tree2, True) is None)


def test_can_replace():
    check("a one-sketch MCP step can be redrawn",
          INC.can_replace_in_place(BLOCK) is True)
    check("a COM step cannot be redrawn",
          INC.can_replace_in_place(com_step(3)) is False)
    two_sketch = mcp_step(4, [["create_sketch", {"plane": "Front"}],
                              ["draw_circle", {"x": 0, "y": 0, "radius": 5,
                                               "unit": "mm"}],
                              ["create_sketch_on_face", {"x": 0, "y": 0,
                                                         "z": 5,
                                                         "unit": "mm"}],
                              ["draw_circle", {"x": 0, "y": 0, "radius": 3,
                                               "unit": "mm"}],
                              ["cut_extrude", {"depth": 5,
                                               "through_all": True,
                                               "unit": "mm"}]])
    check("a step that opens two sketches is REFUSED (redrawing both into "
          "the last sketch would be wrong geometry, measured 2026-11-17)",
          INC.can_replace_in_place(two_sketch) is False)
    check("a step with no extrusion/cut cannot be replaced",
          INC.can_replace_in_place(mcp_step(5, [
              ["create_sketch", {"plane": "Front"}]])) is False)


def test_generated_code_compiles():
    for label, step in (("block", BLOCK), ("hole", HOLE)):
        code = INC._replace_code(step)
        try:
            compile(code, "<incr %s>" % label, "exec")
            ok, detail = True, ""
        except SyntaxError as exc:
            ok, detail = False, "%s: %s" % (type(exc).__name__, exc)
        check("the replaced-step COM code compiles (%s)" % label, ok, detail)
        check("...and it uses the measured entry points (%s)" % label,
              "doc.EditSketch()" in code and "EditRebuild3" in code
              and "GetSketchSegments" in code, code[:200])
    check("the drop kernel compiles", _compiles(INC._drop_code()))
    check("the drop kernel filters folders by type",
          "_NOT_FEATURES" in INC._drop_code()
          and "Select2" in INC._drop_code())


def _compiles(code):
    try:
        compile(code, "<incr kernel>", "exec")
        return True
    except SyntaxError:
        return False


def test_sketch_only_rule():
    """P11 (real machine, 2026-11-17): only the SKETCH is reachable.

    A replaced step whose depth / through_all / plane changed produces the OLD
    geometry, the gate refuses it, and the turn costs 10-12 s against a 6.8 s
    full replay.  The rule below is what stops that from being attempted.
    """
    def v1():
        return {"n": 1, "kind": "mcp", "label": "b", "calls": [
            ["create_sketch", {"plane": "Front"}],
            ["draw_rectangle", {"x1": -50, "y1": -40, "x2": 50, "y2": 40,
                                "unit": "mm"}],
            ["extrude_sketch", {"depth": 40, "unit": "mm"}]]}

    def rect(x2, depth=40):
        s = v1()
        s["calls"][1][1]["x2"] = x2
        s["calls"][2][1]["depth"] = depth
        return s

    check("same rectangle, same depth -> no change to apply",
          INC.sketch_only_change(v1(), v1()) is False)
    check("rectangle size changed -> redrawable (P11 A1/A2, incr)",
          INC.sketch_only_change(v1(), rect(60)) is True)
    check("extrusion depth changed -> NOT redrawable (P11 B, fell back)",
          INC.sketch_only_change(v1(), rect(50, depth=50)) is False)
    check("rectangle AND depth changed -> NOT redrawable (P11 C)",
          INC.sketch_only_change(v1(), rect(60, depth=50)) is False)

    cut_old = mcp_step(2, [["create_sketch_on_face", {"x": 0, "y": 0, "z": 40,
                                                      "unit": "mm"}],
                           ["draw_circle", {"x": 0, "y": 0, "radius": 10,
                                            "unit": "mm"}],
                           ["cut_extrude", {"depth": 40, "through_all": True,
                                            "unit": "mm"}]])
    cut_new = mcp_step(2, [["create_sketch_on_face", {"x": 0, "y": 0, "z": 40,
                                                      "unit": "mm"}],
                           ["draw_circle", {"x": 0, "y": 0, "radius": 10,
                                            "unit": "mm"}],
                           ["cut_extrude", {"depth": 20, "through_all": False,
                                            "unit": "mm"}]])
    check("cut depth changed, circle identical -> NOT redrawable (P11 D)",
          INC.sketch_only_change(cut_old, cut_new) is False)

    cut_r15 = mcp_step(2, [["create_sketch_on_face", {"x": 0, "y": 0, "z": 40,
                                                      "unit": "mm"}],
                           ["draw_circle", {"x": 0, "y": 0, "radius": 15,
                                            "unit": "mm"}],
                           ["cut_extrude", {"depth": 40, "through_all": True,
                                            "unit": "mm"}]])
    check("circle radius changed, cut identical -> redrawable (P7/P10/E)",
          INC.sketch_only_change(cut_old, cut_r15) is True)

    check("a step with no previous version is NOT redrawable",
          INC.sketch_only_change(None, v1()) is False)

    # plan_delta enforces it when a previous table is supplied
    tree = {"script_steps": [rect(60, depth=50)]}    # rect AND depth
    prev = [v1()]
    check("plan_delta refuses a depth change when prev_steps is given",
          INC.plan_delta({"added": [], "replaced": 1, "dropped": False},
                         tree, True, prev_steps=prev) is None)
    tree_rect = {"script_steps": [rect(60)]}         # rectangle only
    check("plan_delta allows a rectangle change when prev_steps is given",
          (INC.plan_delta({"added": [], "replaced": 1, "dropped": False},
                          tree_rect, True, prev_steps=prev) or {}).get("kind")
          == "replaced")
    check("plan_delta without prev_steps still accepts (probe compatibility)",
          (INC.plan_delta({"added": [], "replaced": 1, "dropped": False},
                          tree, True) or {}).get("kind") == "replaced")


def test_skip_reason():
    """A turn that never enters the fast path must still SAY why.

    Measured on the user's run (2026-11-17): turns 1 and 5 printed no executor
    at all, so the page looked broken rather than "this turn had nothing to
    append to".  Each reason is a different fix if the fallback rate ever needs
    to come down, so they must stay distinct.
    """
    here = Path(__file__).resolve()
    have = here                      # any existing file stands for a part
    missing = here.with_name("__no_such_part__.SLDPRT")
    reasons = {
        "no change set": INC._no_delta_reason(None, have),
        "rewritten": INC._no_delta_reason({"rewrote": True}, have),
        "first turn": INC._no_delta_reason({"added": [1]}, missing),
        "no change": INC._no_delta_reason({"added": [], "replaced": None,
                                           "dropped": False}, have),
        "more than one way": INC._no_delta_reason({"added": [2],
                                                   "dropped": True}, have),
        "cannot be located": INC._no_delta_reason({"replaced": 2}, have),
        "not in the table": INC._no_delta_reason({"added": [9]}, have),
    }
    for want, got in reasons.items():
        check("skip reason says %r" % want, want in (got or ""), got)
    check("skip reasons are all different",
          len(set(reasons.values())) == len(reasons), str(reasons))


def test_docstring_rules():
    doc = INC.__doc__ or ""
    check("the module states the no-save-before-gate rule",
          "Never save until the gate has passed" in doc)
    check("the module states the fallback rule", "Any doubt means fallback" in doc)


def test_polygon_reason():
    """A polygon-only redraw must blame the polygon, not the feature parameters.

    Found 2026-11-23 while reading the coverage report: `_SKETCH_TOOLS` had no
    `draw_polygon`, so a turn that only changed a polygon's vertices was
    classified as "step N changes the feature parameters (depth / through_all)".
    The DECISION (fall back) was right, because `_replace_code` has no polygon
    branch -- but the reason sent the reader looking at the wrong thing.
    """
    have = Path(__file__).resolve()
    old = {"n": 1, "kind": "mcp",
           "calls": [["create_sketch", {"plane": "Front"}],
                     ["draw_polygon", {"cx": 0, "cy": 0, "radius": 10,
                                       "sides": 6, "unit": "mm"}],
                     ["extrude_sketch", {"depth": 5, "unit": "mm"}]]}
    new = {"n": 1, "kind": "mcp",
           "calls": [["create_sketch", {"plane": "Front"}],
                     ["draw_polygon", {"cx": 0, "cy": 0, "radius": 12,
                                       "sides": 6, "unit": "mm"}],
                     ["extrude_sketch", {"depth": 5, "unit": "mm"}]]}
    check("a polygon-only change still counts as a sketch-only change",
          INC.sketch_only_change(old, new) is True)
    reason = INC._no_delta_reason({"replaced": 1}, have,
                                  tree={"script_steps": [new]},
                                  prev_steps=[old])
    check("the reason names draw_polygon", "draw_polygon" in (reason or ""),
          reason)
    check("...and does NOT blame the feature parameters",
          "feature parameters" not in (reason or ""), reason)
    check("a polygon step is refused by the in-place path",
          INC.can_replace_in_place(new) is False)

    # A depth change must STILL say "feature parameters" -- the new branch
    # must not steal that message.
    deep = {"n": 1, "kind": "mcp",
            "calls": [["create_sketch", {"plane": "Front"}],
                      ["draw_rectangle", {"x1": 0, "y1": 0, "x2": 10, "y2": 10,
                                          "unit": "mm"}],
                      ["extrude_sketch", {"depth": 9, "unit": "mm"}]]}
    shallow = {"n": 1, "kind": "mcp",
               "calls": [["create_sketch", {"plane": "Front"}],
                         ["draw_rectangle", {"x1": 0, "y1": 0, "x2": 10,
                                             "y2": 10, "unit": "mm"}],
                         ["extrude_sketch", {"depth": 5, "unit": "mm"}]]}
    reason = INC._no_delta_reason({"replaced": 1}, have,
                                  tree={"script_steps": [shallow]},
                                  prev_steps=[deep])
    check("a depth change still says 'feature parameters'",
          "feature parameters" in (reason or ""), reason)


def test_drop_kernel_execution():
    # Execute the actual generated COM chunk using a minimal API double.
    # The successful branch and selection/identity refusals must be distinct.
    pc=types.ModuleType('pythoncom'); pc.VT_DISPATCH=9
    wc=types.ModuleType('win32com.client'); wc.VARIANT=lambda *a:None
    w=types.ModuleType('win32com'); w.client=wc
    for scenario in ('success','selection_failed','wrong_active'):
        with tempfile.TemporaryDirectory() as d:
            path=str(Path(d)/'part_test.SLDPRT'); events=[]
            feature=types.SimpleNamespace(Name='Cut-Extrude1',GetTypeName2='Cut',Select2=lambda *a:scenario!='selection_failed')
            body=types.SimpleNamespace(GetMassProperties=lambda *a:[0,0,0,1e-5])
            doc=types.SimpleNamespace(GetTitle=lambda:'part_test.SLDPRT',GetPathName=lambda:path,
                FeatureManager=types.SimpleNamespace(GetFeatures=lambda *a:[feature]),
                ClearSelection2=lambda *a:None,EditDelete=lambda:events.append('delete') or True,
                GetBodies2=lambda *a:[body])
            other=types.SimpleNamespace(GetTitle=lambda:'foreign.SLDPRT',GetPathName=lambda:str(Path(d)/'foreign.SLDPRT'))
            sw=types.SimpleNamespace(ActiveDoc=other if scenario=='wrong_active' else doc,GetDocuments=lambda:[doc,other])
            scope={'sw':sw,'doc':doc}
            with patch.dict(sys.modules,{'win32com':w,'win32com.client':wc,'pythoncom':pc}):
                exec(INC._drop_code(path),scope)
            r=json.loads(scope['result'])
            check('drop actual generated chunk: '+scenario,
                  (r.get('deleted') is True and not r.get('err') and events==['delete']) if scenario=='success' else (bool(r.get('err')) and not events),str(r))


def test_drop_replay_dispatch_and_recovery():
    # Invoke replay itself, not just plan_delta or compile(_drop_code()).
    # Mock vendor I/O, keep the real geometry gate and atomic publication.
    geo={'bodies':1,'volume_mm3':10000.,'bbox_mm':[0,0,0,50,20,10],
         'area_mm2':3400.,'centroid_mm':[25,10,5],'faces':6,'edges':12,'circles':0}
    gate={'mode':'point','expect_mm3':10000.,'tol_pct':0.5,'expect_bbox_mm':geo['bbox_mm']}
    for scenario in ('success','generation_failed','delete_failed','wrong_geometry','identity_lost','close_failed','transport_failed'):
        with tempfile.TemporaryDirectory() as d:
            base=Path(d); out=base/'attempt'; native=INC.SWRB.native_part_path(base)
            native.write_bytes(b'old native'); prior=base/INC.SWRB.PART_STEP_NAME; prior.write_bytes(b'old step')
            calls=[]; ident_count=0
            async def call(session,name,args,**kw):
                calls.append(name)
                return {'ok':not (name=='close_document' and scenario=='close_failed')}
            async def kernel(session,code,**kw):
                nonlocal ident_count
                if code==INC.HO.identity_source():
                    ident_count+=1
                    return {'ok':True,'data':{'path':None if scenario=='identity_lost' and ident_count>1 else str(native)}}
                if code==INC.SWRB.REMEASURE:
                    return {'ok':True,'data':dict(geo,volume_mm3=9000. if scenario=='wrong_geometry' else 10000.)}
                if '_out["deleted"] = bool(doc.EditDelete())' in code:
                    calls.append('drop_kernel')
                    if scenario=='transport_failed':raise OSError('transport lost')
                    return {'ok':True,'data':{'deleted':scenario not in ('delete_failed','identity_lost','close_failed'),
                            'vol':10000.,'bodies':1,'target':'Cut-Extrude1'}}
                raise AssertionError('unexpected kernel')
            async def replay(*a,**kw):
                calls.append('fallback_replay');return {'rc':0,'evidence':{'exec':'replay'}}
            async def export(session,prt,stage,*a):
                calls.append('export'); stage.write_bytes(b'verified mock step'); prt.write_bytes(b'new native')
                proof=dict(ok=True,export_ok=True,restored=True,native_saved=True,backend='occt',valid_brep=True,
                           source=geo,imported=geo,sha256=INC.HO.digest(stage))
                return {'ok':True,'data':{'handover':proof,'save':{'prt':{'ret':0,'bytes':1},'step':{'ret':0,'bytes':1}}}}
            generator=INC._drop_code
            def generate(path):
                if scenario=='generation_failed': raise NameError('local generation failure')
                return generator(path)
            with patch.object(INC.CAD,'_call',call),patch.object(INC.CAD,'_kernel',kernel),patch.object(INC.CAD,'step_counts',return_value={'solids':1}),patch.object(INC.SWRB,'replay',replay),patch.object(INC.HO,'execute_export',export),patch.object(INC,'_drop_code',generate):
                r=asyncio.run(INC.replay(None,{'script_steps':[BLOCK]},out,part_dir=base,keep_open=False,
                      changes={'dropped':True},prev_steps=[BLOCK,HOLE],gate=gate))
            if scenario=='success':
                good=r['rc']==0 and r['evidence']['exec']=='incr' and r['evidence']['incr_delta']['kind']=='dropped' and 'export' in calls and prior.read_bytes()==b'verified mock step'
            elif scenario in ('generation_failed','delete_failed','wrong_geometry'):
                good=r['rc']==0 and r['evidence']['incr_fallback'].startswith('drop') and calls.count('close_document')==1 and 'fallback_replay' in calls and 'export' not in calls and prior.read_bytes()==b'old step'
            else:
                good=r['rc']!=0 and 'fallback_replay' not in calls and 'export' not in calls and prior.read_bytes()==b'old step' and native.read_bytes()==b'old native' and (scenario=='close_failed' or 'close_document' not in calls)
            check('dropped replay: '+scenario,good,str((r,calls))[:600])


def main():
    test_plan_delta()
    test_fallbacks()
    test_can_replace()
    test_generated_code_compiles()
    test_sketch_only_rule()
    test_skip_reason()
    test_polygon_reason()
    test_docstring_rules()
    test_drop_kernel_execution()
    test_drop_replay_dispatch_and_recovery()
    print("\n%d ok, %d failed" % (len(PASS), len(FAIL)))
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
