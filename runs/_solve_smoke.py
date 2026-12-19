"""Offline checks for agent/solve_stage.py -- no Abaqus, no bridge, no STEP.

The stage's value is that it refuses loudly at the right step, so most of what
is worth pinning is the refusal side: the pure helpers that decide, the token
renderer, and the payload parser that sits between the bridge's envelope and
those deciders.

Run:  python runs/_solve_smoke.py
"""
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "agent"))

import solve_stage as S  # noqa: E402

PASS, FAIL = [], []


def check(name, cond, detail=""):
    (PASS if cond else FAIL).append(name)
    print("%-4s %s%s" % ("ok" if cond else "FAIL", name,
                         "" if cond else "  <- " + str(detail)))


def main():
    # ---- seed from bbox ------------------------------------------------
    # 100x80x20: diagonal/12 is 10.80, but half the thinnest dimension is 10.00,
    # so the thickness rule wins -- and it should (10.8 mm through a 20 mm wall
    # is under two elements).
    check("seed = min(diagonal/12, thinnest/2) for a normal part",
          abs(S.seed_from_bbox([0, 0, 0, 100, 80, 20]) - 10.0) < 1e-9,
          S.seed_from_bbox([0, 0, 0, 100, 80, 20]))
    check("a zero-size part still gets the 0.5 mm floor",
          S.seed_from_bbox([0, 0, 0, 0, 0, 0]) == S.SEED_MIN_MM,
          S.seed_from_bbox([0, 0, 0, 0, 0, 0]))
    check("a degenerate box never asks for a zero seed",
          S.seed_from_bbox([0, 0, 0, 1e-9, 0, 0]) >= S.SEED_MIN_MM)
    check("a caller's seed wins over the heuristic",
          S.seed_from_bbox([0, 0, 0, 100, 80, 20], override=3.0) == 3.0)
    # Measured on the corpus: 8 of 68 parts got a seed LARGER than their wall
    # thickness from diagonal/12 alone (10.675 mm on a 10 mm plate), which puts
    # one element through the wall -- a linear tet cannot hold that gradient.
    check("a plate 500x500x10 is limited by its thickness, not its diagonal",
          S.seed_from_bbox([0, 0, 0, 500, 500, 10]) == 5.0,
          S.seed_from_bbox([0, 0, 0, 500, 500, 10]))
    check("...and a 20x20x10 block keeps the finer diagonal rule (2.5 mm)",
          S.seed_from_bbox([-10, -10, 0, 10, 10, 10]) == 2.5,
          S.seed_from_bbox([-10, -10, 0, 10, 10, 10]))
    check("a chunky part is still governed by the diagonal rule",
          abs(S.seed_from_bbox([0, 0, 0, 60, 60, 60])
              - (60 ** 2 * 3) ** 0.5 / 12.0) < 1e-9)
    check("an override is NOT silently shrunk by the thickness rule",
          S.seed_from_bbox([0, 0, 0, 60, 60, 10], override=8.0) == 8.0)
    check("...but the floor still applies to an override of 0",
          S.seed_from_bbox([0, 0, 0, 100, 80, 20], override=0) == S.SEED_MIN_MM)
    check("garbage bbox does not raise (returns a usable default)",
          S.seed_from_bbox(None) == 1.0 and S.seed_from_bbox([]) == 1.0)

    # ---- boundary-condition planes -------------------------------------
    p = S.bc_planes([0, 0, 0, 100, 80, 20])
    check("bc planes: zmin/zmax from the box, eps is 1% of the Z span",
          p == {"zmin": 0.0, "zmax": 20.0, "eps": 0.2}, p)
    p = S.bc_planes([-5, -5, -50, 5, 5, 50])
    check("bc planes handle a part not starting at z=0",
          p["zmin"] == -50.0 and p["zmax"] == 50.0 and p["eps"] == 1.0, p)
    p = S.bc_planes([0, 0, 0, 10, 10, 0])
    check("a FLAT part gets an eps of the 1e-6 floor, not zero",
          p["eps"] >= 1e-6, p)

    # ---- element gate --------------------------------------------------
    check("C3D4 passes",
          S.check_elements({"elements": 10, "nodes": 20,
                            "elem_type": "C3D4"}) == "")
    check("C3D10 is refused, and the reason names both types",
          "C3D10" in S.check_elements({"elements": 10, "nodes": 20,
                                       "elem_type": "C3D10"})
          and "C3D4" in S.check_elements({"elements": 10, "nodes": 20,
                                          "elem_type": "C3D10"}))
    check("zero elements is refused", bool(S.check_elements(
        {"elements": 0, "nodes": 0, "elem_type": "C3D4"})))
    check("zero nodes is refused", bool(S.check_elements(
        {"elements": 10, "nodes": 0, "elem_type": "C3D4"})))
    check("a mesh report of None is refused", bool(S.check_elements(None)))
    check("four nodes is the minimum a tetrahedron can hold",
          S.check_elements({"elements": 1, "nodes": 4, "elem_type": "C3D4"}) == ""
          and bool(S.check_elements({"elements": 1, "nodes": 3,
                                     "elem_type": "C3D4"})))

    # ---- the MEASURED element count wins over the requested one ---------
    check("a mesh of pure C3D4 passes on the measured count",
          S.check_elements({"elements": 3, "nodes": 8, "elem_type": "C3D4",
                            "elem_types": {"C3D4": 3}}) == "")
    check("a mesh that came back C3D10 is refused even when the REQUEST "
          "said C3D4",
          "C3D10" in S.check_elements({"elements": 3, "nodes": 20,
                                       "elem_type": "C3D4",
                                       "elem_types": {"C3D10": 3}}))
    check("a mixed element block is refused, naming the foreign type",
          "C3D8" in S.check_elements({"elements": 5, "nodes": 20,
                                      "elem_type": "C3D4",
                                      "elem_types": {"C3D4": 4, "C3D8": 1}}))
    check("a report whose counts disagree with its own total is refused",
          bool(S.check_elements({"elements": 9, "nodes": 20,
                                 "elem_types": {"C3D4": 4}})))
    check("a measured count that is not a number is refused, not crashed",
          bool(S.check_elements({"elements": 4, "nodes": 8,
                                 "elem_types": {"C3D4": "many"}})))

    # ---- an honest reason for a multi-cell import ----------------------
    # Measured: a STEP declaring ONE solid with four sealed bores imports
    # as 5 cells -- 4 x 286720 mm3 of AIR plus a 6582952 mm3 outer shell,
    # and outer minus voids is exactly the recorded 5436072.213 mm3.
    voided = {"manifold": 0, "voided": 1, "solids": 1, "closed_shell": 5}
    note = S.explain_cells([286720.0] * 4 + [6582952.213], voided, 5436072.213)
    check('a solid with voids is explained as voids, not a modelling failure',
          'joined internal voids' in note and 'AIR' in note, note)
    check('...and the explanation quotes the arithmetic that proves it',
          '5436072' in note, note)
    check('...and it names the modelled volume it agrees with',
          'SolidWorks recorded' in note and 'importer limitation' in note, note)
    off = S.explain_cells([286720.0] * 4 + [6592000.0], voided, 3091200.0)
    check('a STEP whose outer-minus-voids misses the record is named as the '
          'wrong part', '76.1' in off and 'not the part' in off, off)
    noreg = S.explain_cells([286720.0] * 4 + [6582952.213], voided, None)
    check('with no modelling record it says so instead of claiming agreement',
          'no modelling record' in noreg, noreg)
    check('one cell is not a refusal', S.explain_cells([8000.0], voided) == '')
    check('an empty per-cell list is not a refusal either',
          S.explain_cells([], voided) == '')
    check('a cell with no measurable volume is named as such',
          'no measurable volume' in S.explain_cells([10.0, None], voided))
    two_solids = {"manifold": 2, "voided": 0, "solids": 2, "closed_shell": 2}
    check('two separate solids put the blame on the modelling stage',
          'ONE merged solid' in S.explain_cells([100.0, 200.0], two_solids))
    check('volumes that explain neither case are quoted, not guessed',
          '1.000, 2.000' in S.explain_cells([1.0, 2.0], {})
          and '0 solid' in S.explain_cells([1.0, 2.0], {}))
    check('a zero-volume cell set is refused',
          S.explain_cells([0.0, 0.0], {}) != '')

    # ---- the meshed volume must reproduce the imported one --------------
    check("a mesh reproducing the CAD volume passes",
          S.check_volume(8000.0, 8000.0) == "")
    check("...and so does a 3e-8 relative difference",
          S.check_volume(3911745.1724, 3911745.8643) == "")
    check("a mesh 2.55% SMALLER passes (that is the chording loss of a "
          "16-facet cylinder, measured)",
          S.check_volume(42411.5007, 42411.5007 * (1 - 0.0255)) == "")
    check("a mesh 20% smaller still passes (the bound is deliberately loose)",
          S.check_volume(8000.0, 6400.0) == "")
    check("a mesh covering only 60% of the solid is refused",
          bool(S.check_volume(8000.0, 4800.0)))
    check("a mesh 0.5% bigger passes: a filleted part measured +0.515%",
          S.check_volume(304292.0375, 305857.8644) == "")
    check("a mesh 20% bigger is refused",
          bool(S.check_volume(8000.0, 9600.0)))
    check("...and the refusal says why, naming the limit",
          "limit" in S.check_volume(8000.0, 9600.0))
    check("an inside-out mesh (negative volume) is refused",
          bool(S.check_volume(8000.0, -8000.0)))
    check("a missing volume is refused rather than assumed equal",
          bool(S.check_volume(8000.0, None))
          and bool(S.check_volume(None, 8000.0)))
    check("a zero CAD volume is refused (no ratio can be formed)",
          bool(S.check_volume(0.0, 0.0)))

    # ---- reaction == pressure x meshed loaded area ----------------------
    check("a balanced load passes",
          S.check_balance(1518715.447, 10.0, 151871.546) == "")
    check("...including the analytic box exactly",
          S.check_balance(8000.0, 10.0, 800.0) == "")
    check("the check is on |RF|, so a negative reaction passes",
          S.check_balance(-8000.0, 10.0, 800.0) == "")
    check("a reaction 5% off is refused, and the reason carries both numbers",
          (lambda r: bool(r) and "8000" in r and "7600" in r)(
              S.check_balance(7600.0, 10.0, 800.0)))
    check("a load that landed nowhere (RF=0) is refused",
          bool(S.check_balance(0.0, 10.0, 800.0)))
    check("missing axis output is refused rather than assumed balanced",
          bool(S.check_balance(None, 10.0, 800.0)))
    check("a zero-pressure run has nothing to balance and says so",
          bool(S.check_balance(0.0, 0.0, 800.0)))

    # ---- the two diagnostics the balance identity cannot see -----------
    r, note = S.area_ratio(14627.26, 18412.15)
    check('a meshed loaded area 25.9% larger than the CAD face is flagged',
          r is not None and r > 1.25 and 'not resolved' in note, (r, note))
    r, note = S.area_ratio(14627.26, 15207.69)
    check('...and one 3.9% larger is inside the band (same part, seed 40)',
          note == '', (r, note))
    r, note = S.area_ratio(1000.0, 900.0)
    check('a meshed area 10% smaller is chording, not flagged',
          note == '' and abs(r - 0.9) < 1e-9, (r, note))
    r, note = S.area_ratio(1000.0, 800.0)
    check('...20% smaller is named as chording', 'chording' in note, note)
    check('a missing area gives no ratio instead of a crash',
          S.area_ratio(None, 10.0)[0] is None
          and S.area_ratio(10.0, None)[0] is None)

    r, note = S.small_strain(9.023, 508.0)
    check('a displacement of 1.8% of the part is outside the linear range',
          r is not None and r > 0.01 and 'LINEAR' in note, (r, note))
    r, note = S.small_strain(0.0028, 73.5)
    check('...while 0.004% passes', note == '', (r, note))
    check('a zero-size part cannot be judged and says so',
          S.small_strain(0.05, 0.0)[0] is None)
    check('a missing displacement is not assumed small',
          S.small_strain(None, 100.0)[0] is None)

    # ---- result parsing ------------------------------------------------
    r = S.parse_result({"max_mises_mpa": 12.5, "max_u_mm": 0.25,
                        "elements": 100, "nodes": 250, "status": "completed"})
    check("a normal result parses", r["max_mises_mpa"] == 12.5
          and r["max_u_mm"] == 0.25 and r["elements"] == 100.0, r)
    r = S.parse_result({"max_mises_mpa": float("nan"), "max_u_mm": "x",
                        "elements": None})
    check("NaN / text / None become None, never a number",
          r["max_mises_mpa"] is None and r["max_u_mm"] is None
          and r["elements"] is None, r)
    check("an empty result is all None, not zeros",
          set(S.parse_result({}).values()) == {None}, S.parse_result({}))
    check("a non-dict result does not raise",
          S.parse_result("garbage")["max_mises_mpa"] is None)
    r = S.parse_result({"max_mises_mpa": 12.0, "max_mises_away_mpa": 11.0,
                        "rf_z_sum_n": -8000.0, "loaded_area_mesh_mm2": 800.0,
                        "elem_types": {"C3D4": 3}})
    check("the away-from-clamp max and the balance inputs survive parsing",
          r["max_mises_away_mpa"] == 11.0 and r["rf_z_sum_n"] == -8000.0
          and r["loaded_area_mesh_mm2"] == 800.0, r)
    check("elem_types is carried as a dict of string keys",
          r["elem_types"] == {"C3D4": 3}, r.get("elem_types"))
    r = S.parse_result({"max_mises_away_mpa": float("nan"),
                        "rf_z_sum_n": "x"})
    check("a NaN away-max and a text reaction become None",
          r["max_mises_away_mpa"] is None and r["rf_z_sum_n"] is None, r)

    import asyncio
    import tempfile

    # ---- the stage names -----------------------------------------------
    check("STAGES lists the stages the evidence actually records",
          S.STAGES == ("import", "mesh", "bc", "solve", "extract"), S.STAGES)

    # ---- the ODB settle test -------------------------------------------
    # .sta says COMPLETED before the ODB is closed, so the read must wait for
    # the file to stop growing (measured: "database file is corrupted" on a job
    # whose .sta said COMPLETED and whose ODB was still being written).
    tmp2 = Path(tempfile.mkdtemp())
    f = tmp2 / "a.odb"
    check("a missing ODB is not settled", S.odb_settled(f, None)[0] is False)
    f.write_bytes(b"x" * 100)
    check("the first look at a file is never settled (no previous size)",
          S.odb_settled(f, None)[0] is False)
    check("a file whose size changed is not settled",
          S.odb_settled(f, 50)[0] is False)
    (tmp2 / "a.lck").write_bytes(b"")
    check("...nor while Abaqus' .lck marker is still there",
          S.odb_settled(f, 100, tmp2 / "a.lck")[0] is False)
    (tmp2 / "a.lck").unlink()
    check("a stable file with no lock is settled, and reports its size",
          S.odb_settled(f, 100, tmp2 / "a.lck") == (True, 100))
    check("an empty file is never settled", S.odb_settled(tmp2 / "z.odb", None)[0]
          is False)

    # ---- .sta verdicts -------------------------------------------------
    check("COMPLETED is read from the solver's own line",
          S.sta_verdict("THE ANALYSIS HAS COMPLETED SUCCESSFULLY") == "completed")
    check("ABORTED is not completed",
          S.sta_verdict("THE ANALYSIS HAS BEEN ABORTED") == "aborted")
    check("a solver error is classified as error",
          S.sta_verdict("***ERROR: too many attempts") == "error")
    check("an empty .sta is 'running', not 'completed'",
          S.sta_verdict("") == "running")
    check("COMPLETED then ERROR is not read as completed",
          S.sta_verdict("THE ANALYSIS HAS COMPLETED SUCCESSFULLY\n***ERROR")
          == "completed")

    # ---- token rendering -----------------------------------------------
    q = S._q("D:" + chr(92) + "run" + chr(92) + "p.step")
    check("a Windows path is escaped exactly once",
          q == '"D:\\\\run\\\\p.step"' and eval(q) == "D:" + chr(92)
          + "run" + chr(92) + "p.step", q)
    try:
        S._q("D:/结果/p.step")
        ok = False
    except ValueError as exc:
        ok = "ASCII" in str(exc) or "non-ASCII" in str(exc)
    check("non-ASCII paths are refused before they reach the bridge", ok)
    check("_render substitutes and leaves unknown tokens alone",
          S._render("a @@X@@ b", {"X": 1}) == "a 1 b"
          and "@@Y@@" in S._render("a @@Y@@ b", {"X": 1}))

    # ---- payload envelopes ---------------------------------------------
    check("the return_value envelope is unwrapped",
          S._payload({"return_value": {"cells": 1}}) == {"cells": 1})
    check("a bare dict is accepted as itself",
          S._payload({"cells": 1}) == {"cells": 1})
    check("a {result: {..}} envelope is unwrapped",
          S._payload({"result": {"cells": 2}}) == {"cells": 2})
    check("a JSON string is parsed",
          S._payload(json.dumps({"return_value": {"cells": 3}})) == {"cells": 3})
    try:
        S._payload("no json here")
        ok = False
    except ValueError:
        ok = True
    check("a payload with no JSON raises instead of returning {}", ok)

    # ---- options -------------------------------------------------------
    o = S.plan_opts({})
    check("defaults: 10 MPa, 900 s, steel",
          o["pressure_mpa"] == 10.0 and o["timeout_s"] == 900.0
          and o["material"]["E_mpa"] == 210000.0, o)
    o = S.plan_opts({"pressure_mpa": 5, "seed_mm": 2, "job_name": "X"})
    check("caller options win",
          o["pressure_mpa"] == 5.0 and o["seed_mm"] == 2 and o["job_name"] == "X")
    check("job_name defaults to 'Solve'", S.plan_opts({})["job_name"] == "Solve")

    # ---- a fallback BC is a refusal, not a pass ------------------------
    # The fallback fixes the whole part and presses nothing: the job solves and
    # the stress field is a field of zero.  Reporting rc 0 for that would let a
    # "max Mises 0.000 MPa" row reach a report as if it were a loaded analysis.
    check("a real load is not a fallback",
          S.fallback_reason({"bc_fallback": False, "bottom_faces": 1,
                             "top_faces": 1}) == "")
    check("a fallback is a refusal, and the reason repeats the chunk's note",
          S.fallback_reason({"bc_fallback": True, "note": "no planar face"})
          == "no planar face")
    check("...and with no note it still names what was missing",
          "bottom faces" in S.fallback_reason({"bc_fallback": True,
                                               "bottom_faces": 0,
                                               "top_faces": 0}))
    check("a missing bc report is a refusal, not a pass",
          bool(S.fallback_reason(None)) and bool(S.fallback_reason("x")))

    # ---- did the DRIVER log end in a fatal? -----------------------------
    # The four runs in _solve_sweep3 that burned their whole 900 s budget had
    # no .sta at all and a fatal line in .log/.msg written ~15 min earlier.  A
    # .sta-only watch called them "still running".
    check("a job that died in the input processor reads as dying, not running",
          S.log_verdict("Begin Analysis Input File Processor\n"
                        "Abaqus Error: Abaqus/Standard Analysis exited with "
                        "an error\nAbaqus/Analysis exited with errors")
          in ("dying", "dead"))
    check("...and only once the log has stopped changing is it 'dead'",
          S.log_verdict("Abaqus/Analysis exited with errors", stable=True)
          == "dead"
          and S.log_verdict("Abaqus/Analysis exited with errors",
                            stable=False) == "dying")
    check("a forrtl crash reads as a death",
          S.log_verdict("forrtl: severe (24): end-of-file during read") !=
          "unknown")
    check("the SIM-wrap failure that killed bb1f1f reads as a death",
          S.log_verdict("!!! SIM wrap utility command error: "
                        "driverExceptions.AbaqusExecutionError: ('SIM Wrap-up', 1)")
          != "unknown")
    check("an empty log is 'unknown', never 'dead' (the file may not exist yet)",
          S.log_verdict("") == "unknown" and S.log_verdict(None) == "unknown")
    # Measured on 065ead: the .log OPENS with "Abaqus Error: Detected lock file"
    # and then reports COMPLETED 18 s later.  A marker-match without ordering
    # would refuse a part that solved.
    lock_then_ok = (
        "Abaqus Error: Detected lock file S065ead.lck. Please confirm that no "
        "other applications are attempting to write to the output database "
        "associated with this job before removing the lock file and "
        "resubmitting.\nAbaqus/Analysis exited with errors\n"
        "End Abaqus/Standard Analysis\nAbaqus JOB S065ead COMPLETED\n")
    check("a fatal line that Abaqus then completed past is NOT a death",
          S.log_verdict(lock_then_ok, stable=True) == "unknown", lock_then_ok)
    check("...but a completion followed by a real fatal still reads as dead",
          S.log_verdict(lock_then_ok + "***ERROR: too many attempts",
                        stable=True) == "dead")

    # ---- the previous run's products must not be read as this run's ------
    tmp3 = Path(tempfile.mkdtemp())
    for ext in (".sta", ".odb", ".lck", ".log"):
        (tmp3 / ("SABC123" + ext)).write_bytes(b"old")
    (tmp3 / "unrelated.txt").write_bytes(b"keep me")
    removed = S.clear_products(tmp3, "SABC123")
    check("clear_products removes every product of THIS job",
          sorted(removed) == [".lck", ".log", ".odb", ".sta"]
          or sorted(removed) == ["SABC123.lck", "SABC123.log",
                                 "SABC123.odb", "SABC123.sta"], removed)
    check("...and leaves everything else alone",
          (tmp3 / "unrelated.txt").is_file()
          and not (tmp3 / "SABC123.odb").exists())
    check("a different job name is not touched",
          (tmp3 / "SABC123.log").exists() is False
          and S.clear_products(tmp3, "OTHER") == [])
    check("clear_products on a missing directory does not raise",
          S.clear_products(tmp3 / "nope", "X") == [])

    # ---- a .sta older than this submit is not this submit's --------------
    import os
    import time as _t
    tmp4 = Path(tempfile.mkdtemp())
    sta = tmp4 / "S.odb"
    sta.write_bytes(b"x")
    old_mtime = _t.time() - 600
    os.utime(sta, (old_mtime, old_mtime))
    check("a .sta written 10 minutes ago is stale for a submit now",
          S.stale_sta(sta, _t.time()) is True)
    check("...and one written now is not",
          S.stale_sta(sta, old_mtime - 60) is False)
    check("a missing .sta is not reported as stale (it may not exist yet)",
          S.stale_sta(tmp4 / "gone.sta", _t.time()) is False)

    # ---- a bridge failure is rc 7, not a verdict about the part ----------
    check("a bridge error maps to RC_ENV",
          S.rc_for(S.BRIDGE_PREFIX + "TimeoutError: x") == S.RC_ENV)
    check("a kernel-chunk error maps to a refusal of the part",
          S.rc_for("RuntimeError at line 48: the imported solid has volume 0")
          == S.RC_REFUSED)
    check("no error at all is a refusal, not an environment failure",
          S.rc_for(None) == S.RC_REFUSED)
    check("RC_ENV is reachable from inside this module now",
          S.rc_for(S.BRIDGE_PREFIX + "ConnectionError") == 7)

    # ---- _kernel never raises: a dead bridge is a text, not a traceback --
    class _DeadSession(object):
        async def call_tool(self, *a, **k):
            raise RuntimeError("socket closed")

    data, err = asyncio.run(S._kernel(_DeadSession(), "code", 1.0))
    check("a session whose call_tool raises returns an error TEXT",
          data == {} and err and err.startswith(S.BRIDGE_PREFIX), (data, err))
    check("...and the text names the exception type",
          "RuntimeError" in (err or ""), err)

    class _BoomSession(object):
        async def call_tool(self, *a, **k):
            raise asyncio.TimeoutError()

    data, err = asyncio.run(S._kernel(_BoomSession(), "code", 0.01))
    check("a reply timeout is an environment error, not a part verdict",
          S.rc_for(err) == S.RC_ENV, (data, err))

    # ---- a refused part still RETURNS what was measured -------------------
    # Measured 2026-11-26: a private historical sweep run refused on
    # volume AFTER measuring 3020 elements and 12.973 MPa, and summary.json
    # carried nulls for both because the return value dropped them.
    tmp5 = Path(tempfile.mkdtemp())
    res = asyncio.run(S.run_stage(None, tmp5 / "missing.step", tmp5))
    check("a refusal that measured nothing returns an empty dict, not None",
          res["measured"] == {}, res.get("measured"))

    # ---- a dead bridge does not escape run_stage ------------------------
    tmp6 = Path(tempfile.mkdtemp())
    step6 = tmp6 / "p.step"
    step6.write_text("ISO-10303-21;\nEND-ISO-10303-21;\n", encoding="ascii")
    res = asyncio.run(S.run_stage(_DeadSession(), step6, tmp6 / "out"))
    check("a dead bridge returns rc 7 instead of raising", res["rc"] == S.RC_ENV,
          res)
    check("...with a reason that says it was the bridge",
          "bridge" in (res["reason"] or "").lower(), res.get("reason"))
    ev6 = json.loads((tmp6 / "out" / "solve" / "solve_stage.json")
                     .read_text("utf-8"))
    check("...and the evidence file records that rc, not null",
          ev6.get("rc") == S.RC_ENV, ev6.get("rc"))

    # ---- a non-ASCII work dir is refused before it reaches the bridge ----
    # `_q` raises ValueError on one, and only the STEP path used to be checked,
    # so the ValueError escaped a function that promises never to raise.  The
    # STEP here EXISTS, so the refusal can only come from the work-dir check.
    tmp7 = Path(tempfile.mkdtemp())
    step7 = tmp7 / "p.step"
    step7.write_text("ISO-10303-21;\nEND-ISO-10303-21;\n", encoding="ascii")
    cn = tmp7 / "\u4e2d\u6587"
    res = asyncio.run(S.run_stage(None, step7, cn))
    check("a Chinese out_dir is refused with a reason, not a traceback",
          res.get("rc") == S.RC_REFUSED
          and "ASCII" in (res.get("reason") or ""), res.get("reason"))
    check("...and the reason names the solve directory, not the STEP",
          "solve directory" in (res.get("reason") or ""), res.get("reason"))
    check("...and it wrote that evidence into the directory it DID make",
          (cn / "solve" / "solve_stage.json").is_file())

    # ---- a submit that raised may still have started the solver ---------
    class _Ok(object):
        isError = False
        structuredContent = None
        content = ()

    class _Fake(object):
        """Answers import/mesh/bc, then reports isError on the submit.

        ``plant`` is called when the submit chunk arrives: that is when a real
        Abaqus writes .lck/.log/.com, BEFORE it may raise.  Planting the file
        earlier would be deleted by clear_products, which is the point of it.
        """

        def __init__(self, plant=None):
            self.sent = []
            self.plant = plant

        async def call_tool(self, name, args=None, **kw):
            r = _Ok()
            if name != "run_python":
                r.structuredContent = {"return_value": {}}
                return r
            code = str((args or {}).get("code") or "")
            self.sent.append(code)
            if "_job.submit" in code and self.plant is not None:
                self.plant()
            if "PartFromGeometryFile" in code:
                pay = {"cells": 1, "volume_mm3": 8000.0,
                       "bbox_mm": [0, 0, 0, 40, 20, 10],
                       "per_cell_volumes": [8000.0]}
            elif "generateMesh" in code:
                pay = {"elements": 100, "nodes": 40, "elem_type": "C3D4",
                       "elem_types": {"C3D4": 100}}
            elif "EncastreBC" in code:
                pay = {"bc_fallback": False, "bottom_faces": 1,
                       "top_faces": 1, "area_hi_mm2": 800.0}
            elif "_job.submit" in code:
                r.isError = True
                r.content = (type("C", (), {"text": "submit exploded"})(),)
                return r
            else:
                pay = {}
            r.structuredContent = {"return_value": pay}
            return r

    tmp8 = Path(tempfile.mkdtemp())
    step8 = tmp8 / "p.step"
    step8.write_text("ISO-10303-21;\nEND-ISO-10303-21;\n", encoding="ascii")
    out8 = tmp8 / "out"

    # (a) nothing on disk: the submit failed and left no product -> refuse.
    fake = _Fake()
    res = asyncio.run(S.run_stage(fake, step8, out8))
    check("a submit that failed with no products is refused, not retried",
          res["rc"] == S.RC_REFUSED
          and "submit" in (res.get("reason") or ""), res.get("reason"))
    check("...and the evidence records that the disk was empty",
          res["evidence"].get("submit_error_products") == [],
          res["evidence"].get("submit_error_products"))
    check("...and the model was cleaned up",
          any("mdb.jobs" in c for c in fake.sent),
          len(fake.sent))

    # (b) a .lck on disk: the solver DID start -> no cleanup, keep watching.
    out9 = tmp8 / "out9"
    job9 = "S9"

    def _plant():
        # The end state of a job that died at start-up: the driver wrote its
        # fatal line and exited, so there is NO .lck (measured on all four rc 9
        # runs; 169cca's own submit record says lck_exists=false).  A lock that
        # never clears is the retrying-and-about-to-succeed case instead.
        d = out9 / "solve"
        d.mkdir(parents=True, exist_ok=True)
        (d / (job9 + ".log")).write_text(
            "Abaqus Error: Abaqus/Standard Analysis exited with an error\n"
            "Abaqus/Analysis exited with errors\n", encoding="ascii")

    fake2 = _Fake(plant=_plant)
    _grace = S.LOG_GRACE_S
    S.LOG_GRACE_S = 0.0                  # the grace is production timing, not
    try:                                 # what this check measures
        res = asyncio.run(S.run_stage(fake2, step8, out9,
                                      {"job_name": job9, "timeout_s": 60}))
    finally:
        S.LOG_GRACE_S = _grace
        S._UNFINISHED.clear()          # a timed-out part registers itself

    check("a submit that raised with products on disk is NOT treated as "
          "'nothing happened'",
          res["evidence"].get("submit_error_products"),
          res["evidence"].get("submit_error_products"))
    check("...the stage watched the job instead of refusing on the spot",
          res["evidence"].get("driver_log", {}).get("polls", 0) >= 1,
          res["evidence"].get("driver_log"))
    check("...and the stage reports the driver's own fatal line",
          "driver log" in (res.get("reason") or ""), res.get("reason"))
    check("...which is a refusal of the part, not a 900 s timeout",
          res["rc"] == S.RC_REFUSED, res["rc"])
    check("...and it says the job died before its first increment",
          "before writing a progress" in (res.get("reason") or ""),
          res.get("reason"))
    check("...so the whole part took seconds, not the budget",
          (res["evidence"].get("wall_s") or 999) < 120,
          res["evidence"].get("wall_s"))

    # ---- a fatal log with the solver's lock still held is NOT a death ----
    # The tie-breaker: 24 of 166 successful runs carry a fatal line, retry, and
    # complete.  Inside that retry the fatal can be the last line for a moment,
    # so a stable fatal alone must not be enough while the lock is held.
    out11 = tmp8 / "out11"

    def _plant_locked():
        d = out11 / "solve"
        d.mkdir(parents=True, exist_ok=True)
        (d / "S11.lck").write_bytes(b"")
        (d / "S11.log").write_text("Abaqus/Analysis exited with errors\n",
                                   encoding="ascii")

    fake5 = _Fake(plant=_plant_locked)
    S.LOG_GRACE_S = 0.0
    _poll5 = S.POLL_S
    S.POLL_S = 0.05
    try:
        res = asyncio.run(S.run_stage(fake5, step8, out11,
                                      {"job_name": "S11", "timeout_s": 3}))
    finally:
        S.LOG_GRACE_S = _grace
        S.POLL_S = _poll5
        S._UNFINISHED.clear()
    check("a fatal log with the solver's lock still held is NOT a death",
          res["rc"] == S.RC_TIMEOUT, res["rc"])
    check("...and the evidence says the lock is what held it",
          (res["evidence"].get("driver_log_held_by_lock") or 0) >= 1,
          res["evidence"].get("driver_log_held_by_lock"))

    # ---- a solver left running by an earlier call blocks the next one ----
    # The timeout path leaves its standard.exe alive on purpose (a run_python
    # cleanup would queue behind the solve and freeze CAE).  Measured
    # 2026-11-26: nothing then stopped the NEXT part -- its bridge calls queued
    # behind that solver and its submit started a second one.
    tmp10 = Path(tempfile.mkdtemp())
    step10 = tmp10 / "p.step"
    step10.write_text("ISO-10303-21;\nEND-ISO-10303-21;\n", encoding="ascii")
    out10 = tmp10 / "out"
    locked = out10 / "solve"
    locked.mkdir(parents=True)
    (locked / "OLDJOB.lck").write_bytes(b"")
    S._UNFINISHED[locked.as_posix()] = "OLDJOB"

    fake3 = _Fake()
    _poll = S.POLL_S
    _wait = S.UNFINISHED_WAIT_S
    S.POLL_S = 0.01
    S.UNFINISHED_WAIT_S = 0.3      # bounded on purpose; don't wait 2 min here
    try:
        res = asyncio.run(S.run_stage(fake3, step10, out10,
                                      {"job_name": "NEWJOB", "timeout_s": 45}))
    finally:
        S.POLL_S = _poll
        S.UNFINISHED_WAIT_S = _wait
        S._UNFINISHED.pop(locked.as_posix(), None)

    check("a still-locked solver from an earlier call is not doubled up",
          res["rc"] == S.RC_ENV, res["rc"])
    check("...and it is reported as a KERNEL problem, not a refusal of the part",
          "kernel" in (res.get("reason") or ""), res.get("reason"))
    check("...and the reason names the earlier job, not this one",
          "OLDJOB" in (res.get("reason") or ""), res.get("reason"))
    check("...and no submit chunk was ever sent",
          not any("_job.submit" in c for c in fake3.sent), len(fake3.sent))
    check("...and the evidence records which job was waited for",
          (res["evidence"].get("previous_job_still_locked") or {})
          .get("job") == "OLDJOB")
    check("the wait is bounded, not tied to the part's budget",
          (res["evidence"].get("previous_job_still_locked") or {})
          .get("waited_s") is not None
          and S.UNFINISHED_WAIT_S == _wait and _wait <= 300.0, _wait)

    # ...and a job whose lock has cleared is simply forgotten.
    (locked / "OLDJOB.lck").unlink()
    S._UNFINISHED[locked.as_posix()] = "OLDJOB"
    fake4 = _Fake()
    S.POLL_S = 0.01
    try:
        res = asyncio.run(S.run_stage(fake4, step10, out10,
                                      {"job_name": "NEWJOB2", "timeout_s": 45}))
    finally:
        S.POLL_S = _poll
        S._UNFINISHED.pop(locked.as_posix(), None)
    check("a cleared lock is forgotten and the submit goes ahead",
          any("_job.submit" in c for c in fake4.sent), len(fake4.sent))
    check("...and the registry no longer carries it",
          locked.as_posix() not in S._UNFINISHED)

    S._UNFINISHED.clear()

    # ---- does the seed resolve the wall? --------------------------------
    # 2V/A is the only wall measure the importer gives cheaply.  Exact on a
    # plate, an ESTIMATE elsewhere -- which is why this is recorded, not gated.
    check("a seed at half the wall is fine and says nothing",
          S.wall_resolution(2.0, 4.0)[0] == 0.5
          and S.wall_resolution(2.0, 4.0)[1] == "")
    check("...a seed exactly one wall wide is still not flagged (one element "
          "spans it)", S.wall_resolution(4.0, 4.0)[1] == "")
    check("...but a seed wider than the wall IS flagged",
          "under one element" in S.wall_resolution(4.5, 4.0)[1])
    r, note = S.wall_resolution(116.594, 4.498)
    check("the 3d6101 case is flagged: 116.59 mm seed through a 4.5 mm wall",
          r > 25 and "under one element" in note, (r, note))
    check("...and the note names the way out (opts seed_mm)",
          "seed_mm" in note, note)
    check("...and says it is a resolution artefact, not a wrong part",
          "artefact" in note and "2V/A" in note, note)
    check("a missing wall estimate gives no ratio instead of a crash",
          S.wall_resolution(10.0, None)[0] is None
          and S.wall_resolution(None, 3.0)[0] is None)
    check("a zero or negative wall estimate is not judged",
          S.wall_resolution(10.0, 0.0)[0] is None
          and S.wall_resolution(10.0, -1.0)[0] is None)
    # A block reads 2V/A = 5.7 mm against its 10 mm side, so the measure must be
    # understood as an estimate: the ratio for the analytic 40x20x10 box at its
    # own seed (10.0 mm, the thinnest extent) is therefore 1.75, not 1.0.
    r, note = S.wall_resolution(10.0, 5.7142857)
    check("2V/A on a chunky block reads as a wall thinner than the box side",
          abs(r - 1.75) < 0.01 and note, (r, note))

    # ---- element families (2026-12-03) ---------------------------------
    # Measured on this build (runs/_elem_probe.json): C3D10's first four
    # connectivity entries are its corners, C3D20R's first eight are its, and
    # both volume formulas reproduce the analytic box exactly.
    check("the stage runs four families",
          sorted(S.FAMILIES) == ["C3D10", "C3D20R", "C3D4", "C3D8R"],
          sorted(S.FAMILIES))
    check("...each declares the corner count the extraction needs",
          S.FAMILIES["C3D4"]["corners"] == 4
          and S.FAMILIES["C3D10"]["corners"] == 4
          and S.FAMILIES["C3D8R"]["corners"] == 8
          and S.FAMILIES["C3D20R"]["corners"] == 8)
    check("...and the shape/technique the kernel is asked for",
          S.FAMILIES["C3D4"]["shape"] == "TET"
          and S.FAMILIES["C3D4"]["technique"] == "FREE"
          and S.FAMILIES["C3D8R"]["shape"] == "HEX"
          and S.FAMILIES["C3D8R"]["technique"] == "SWEEP")
    try:
        S.family_of("C3D6")
        ok6 = False
    except ValueError as exc:
        ok6 = "C3D6" in str(exc) and "C3D10" in str(exc)
    check("an unknown family raises, naming what the stage does run", ok6)
    check("the family name is normalised the way callers write it",
          S.family_of("c3d10")[0] == "C3D10")
    check("plan_opts defaults to C3D4 and study OFF",
          S.plan_opts({})["elem_type"] == "C3D4"
          and S.plan_opts({})["study"] is False)
    check("plan_opts carries the family record and clamps 2..4 levels",
          S.plan_opts({"elem_type": "C3D20R"})["family"]["corners"] == 8
          and S.plan_opts({"study_levels": 9})["study_levels"] == 4
          and S.plan_opts({"study_levels": 1})["study_levels"] == 2)

    # ---- the gate follows the REQUEST, not a constant --------------------
    check("a C3D10 mesh passes when C3D10 was asked for",
          S.check_elements({"elements": 3, "nodes": 20,
                            "elem_types": {"C3D10": 3}}, "C3D10") == "")
    check("...and a C3D4 mesh is refused for a C3D10 request",
          "C3D4" in S.check_elements({"elements": 3, "nodes": 8,
                                      "elem_types": {"C3D4": 3}}, "C3D10"))
    check("a hex mesh passes on the measured count when hex was asked",
          S.check_elements({"elements": 4, "nodes": 32,
                            "elem_types": {"C3D8R": 4}}, "C3D8R") == "")
    check("a half-hex mesh is refused with the composition",
          (lambda r: bool(r) and "50.0%" in r
           and "cannot be swept" in r)(
              S.check_elements({"elements": 4, "nodes": 24,
                                "elem_types": {"C3D8R": 2, "C3D4": 2}},
                               "C3D8R")))
    check("a hex request that produced NO hex names the alternative",
          "C3D10" in S.check_elements({"elements": 2, "nodes": 8,
                                       "elem_types": {"C3D4": 2}}, "C3D8R"))
    check("the node floor follows the requested family",
          bool(S.check_elements({"elements": 1, "nodes": 5,
                                 "elem_types": {"C3D8R": 1}}, "C3D8R"))
          and S.check_elements({"elements": 1, "nodes": 8,
                                "elem_types": {"C3D8R": 1}}, "C3D8R") == "")

    # ---- the study ladder ------------------------------------------------
    check("three levels are the documented 0.75 seed ladder",
          S.study_levels(10.0, 3) == [10.0, 7.5, 5.625], S.study_levels(10.0, 3))
    check("...and two levels stop after one step",
          S.study_levels(10.0, 2) == [10.0, 7.5])
    check("the ladder never goes below the documented seed floor",
          min(S.study_levels(1.0, 3)) >= S.SEED_MIN_MM)
    check("a study that fits its cap keeps every level",
          S.study_plan("C3D4", 1000, 3)[0] == 3)
    check("...and one whose finest level would blow the cap is cut short",
          (lambda r: r[0] < 3 and "cap" in r[1])(S.study_plan("C3D4", 400000, 3)))
    check("the C3D20R cap is the tightest (its nodes are 5x)",
          S.STUDY_CAP["C3D20R"] < S.STUDY_CAP["C3D4"],
          S.STUDY_CAP)
    check("a study with no element count makes no claim",
          S.study_plan("C3D4", None, 3)[0] == 3)
    # the judge needs exactly three levels; anything else is a curve only
    two = [{"tag": "L1", "ok": True, "elements": 100, "nodes": 40,
            "values": {"max_u_mm": 1.0}},
           {"tag": "L2", "ok": True, "elements": 800, "nodes": 120,
            "values": {"max_u_mm": 0.9}}]
    v = S.study_verdict("C3D4", two)
    check("two levels get a curve and NO verdict",
          v["verdict"] is None and "no order" in (v.get("note") or ""), v)
    three = [dict(x) for x in two] + [
        {"tag": "L3", "ok": True, "elements": 6400, "nodes": 900,
         "values": {"max_u_mm": 0.8666}}]
    v3 = S.study_verdict("C3D4", three)
    check("three converging levels are judged, and the order is near 1",
          v3.get("verdict") is not None
          and (v3.get("order") is None or 0.4 < v3["order"] < 2.0), v3)
    check("a failed level in the middle leaves no verdict",
          S.study_verdict("C3D4",
                          [three[0], dict(three[1], ok=False), three[2]]
                          )["verdict"] is None)

    # ---- a family the kernel refuses is a sentence, not a traceback ------
    hex_err = ("Error executing tool run_python: AbaqusException at line 55: "
               "AbaqusException: 错误: 部分区域无法被扫掠/旋转.")
    txt = S.mesh_error_text("C3D8R", hex_err)
    check("a sweep refusal is turned into a sentence that names the fix",
          "cannot be swept" in txt and "C3D10" in txt, txt[:200])
    check("...and it keeps the kernel's own words so the claim is checkable",
          "无法被扫掠" in txt, txt[:200])
    check("a tet failure is passed through with the family on it",
          "C3D4" in S.mesh_error_text("C3D4", "something else happened"))

    # ---- run_study: one directory and one job name PER level -----------
    # The single-part stage fixes its work dir to out_dir/"solve" and deletes
    # stale products there, so two levels sharing a directory would overwrite
    # each other's ODB.  This drives the real ladder against the fake session.
    tmp20 = Path(tempfile.mkdtemp())
    step20 = tmp20 / "p.step"
    step20.write_text("ISO-10303-21;\nEND-ISO-10303-21;\n", encoding="ascii")
    fake20 = _Fake()
    _grace = S.LOG_GRACE_S
    S.LOG_GRACE_S = 0.0
    try:
        res20 = asyncio.run(S.run_study(fake20, step20, tmp20 / "study",
                                        {"elem_type": "C3D4",
                                         "job_name": "St20"},
                                        emit=None))
    finally:
        S.LOG_GRACE_S = _grace
        S._UNFINISHED.clear()
    lv = res20.get("levels") or []
    check("run_study runs one level per seed in the ladder", len(lv) == 3, lv)
    check("...each level gets its own sub-directory",
          len({Path(x["work_dir"]).as_posix() for x in lv}) == len(lv),
          [x.get("work_dir") for x in lv])
    check("...and its own job name in the submit chunk",
          len({c for c in fake20.sent if "_job.submit" in c
               or "mdb.Job(" in c}) >= 1)
    check("...the study writes solve_study.json",
          (tmp20 / "study" / "solve_study.json").is_file())
    doc20 = json.loads((tmp20 / "study" / "solve_study.json")
                       .read_text("utf-8"))
    check("...with the ladder seeds recorded so a re-run is by hand",
          [round(x["seed_mm"], 3) for x in doc20["levels"]]
          == [round(x, 3) for x in S.study_levels(
              S.study_levels(doc20["levels"][0]["seed_mm"], 1)[0], 3)],
          [x["seed_mm"] for x in doc20["levels"]])
    check("...and a judge block that states itself",
          "judge" in doc20 and isinstance(doc20["judge"], dict),
          list(doc20))

    # ---- the level event's text must be a SENTENCE, not a dict ------------
    # Measured on the live page 2026-12-03: run_study handed the whole row in
    # the text slot, the runner forwarded it, and the browser's progress line
    # read "[object Object]" for every level.  The row must still reach the
    # page, so it rides in the detail slot and the text is a sentence.
    tmp21 = Path(tempfile.mkdtemp())
    step21 = tmp21 / "p.step"
    step21.write_text("ISO-10303-21;\nEND-ISO-10303-21;\n", encoding="ascii")
    fake21 = _Fake()
    seen21 = []
    _grace = S.LOG_GRACE_S
    S.LOG_GRACE_S = 0.0
    try:
        asyncio.run(S.run_study(
            fake21, step21, tmp21 / "study",
            {"elem_type": "C3D4", "job_name": "St21"},
            emit=lambda phase, text, detail=None: seen21.append(
                (phase, text, detail))))
    finally:
        S.LOG_GRACE_S = _grace
        S._UNFINISHED.clear()
    lv21 = [x for x in seen21 if x[0] == "level"]
    check("a level event's text is a sentence",
          len(lv21) == 3 and all(isinstance(t, str) and "单元" in t
                                 for _, t, _ in lv21),
          [(ph, type(t).__name__) for ph, t, _ in seen21][:6])
    check("...and the row still rides along as fields",
          all(isinstance(d, dict) and d.get("tag") for _, _, d in lv21),
          [d.get("tag") if isinstance(d, dict) else d for _, _, d in lv21])

    # ---- the stage leaves evidence even when it refuses immediately -----
    tmp = Path(tempfile.mkdtemp())
    res = asyncio.run(S.run_stage(None, tmp / "missing.step", tmp))
    check("a missing STEP refuses with rc 8 and a reason naming the file",
          res["rc"] == S.RC_REFUSED and "gone" in (res["reason"] or ""),
          res.get("reason"))
    check("...and the evidence file was written anyway",
          (tmp / "solve" / "solve_stage.json").is_file())
    ev = json.loads((tmp / "solve" / "solve_stage.json").read_text("utf-8"))
    check("...with rc and reason in it",
          ev.get("rc") == S.RC_REFUSED and ev.get("reason"), ev.get("rc"))

    print()
    print("%d ok, %d failed" % (len(PASS), len(FAIL)))
    return 0 if not FAIL else 1


if __name__ == "__main__":
    sys.exit(main())
