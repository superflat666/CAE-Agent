#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Self-tests for the phase-5 workflow engine (knife 1 + knife 2; pure logic, no CAE).

Run:  "<repo venv python>" agent/workflow_selftest.py

Covers: the state bus + atomic checkpoint (state.py); the station table
(workflow_policy.json) incl. harness-role cross-checks; the task card; the
scripted kernel chunks (placeholder completeness / ASCII / replay of the
system_prompt playbook); the hop + retry-budget helpers; the HITL gate
(auto-approve / hook / no-channel safe stop / resolved target+comment); prepare (N1/N2/HITL-A);
resume_point; report-number traceability; ConsoleSink silence for the new
node.*/hitl.* events; and the rc-5 "rejected" three-way sync
(cae_agent.STATUS_BY_RC <-> webui runner.TERMINAL_STATUSES <-> app.js badge).
"""

from __future__ import annotations

import asyncio
import contextlib
import copy
import importlib.util
import io
import json
import math
import re
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(HERE))

import state as st          # noqa: E402
import task_spec as TS      # noqa: E402
import workflow as WF       # noqa: E402
import knowledge as KB      # noqa: E402
# A direct alias, not `import verification as V`: `_tests()` already does that
# import at function scope further down, which makes V a LOCAL name for the whole
# function -- so a module-level `V` would be shadowed and raise UnboundLocalError
# if used above that line.
from verification import l3_status as _v_l3   # noqa: E402
from events import ConsoleSink  # noqa: E402

PASS = []
FAIL = []


def check(name, condition, detail=""):
    (PASS if condition else FAIL).append(name)
    print("%-4s %s%s" % ("ok" if condition else "FAIL", name,
                         ("  <- " + str(detail)) if detail and not condition else ""))


def _raises(fn, exc=Exception):
    """True when fn() raises exc. Used to prove soft spots fail loudly."""
    try:
        fn()
    except exc:
        return True
    except Exception:
        return False
    return False


def _read(path):
    try:
        return Path(path).read_text(encoding="utf-8")
    except OSError:
        return ""


class FakeBus(object):
    """Records every event; satisfies every emit() call workflow.py makes."""

    def __init__(self):
        self.events = []
        self.run_id = "selftest"

    def emit(self, typ, **fields):
        ev = dict(fields)
        ev["type"] = typ
        self.events.append(ev)

    def typed(self, typ):
        return [e for e in self.events if e["type"] == typ]


def _tests(tmp):
    spec = TS.default_spec()
    policy = WF.load_policy()

    # ================= state bus + checkpoint =============================
    wf = st.new_state("run_x", "1m cube", tmp)
    check("state: fresh shape",
          wf["schema"] == 1 and wf["engine"] == "workflow"
          and wf["retry"] == {"parse": 0, "mesh": 0, "solve": 0}
          and wf["revise"] == {"rounds": 0, "patch_fail": 0, "noop": 0}
          and wf["flags"] == {"hitl_A": None, "hitl_B": None, "hitl_C": None}
          and wf["artifacts"] == [] and wf["history"] == [], wf)

    path = st.save_state(wf, tmp)
    check("state: save wrote state.json", path.is_file() and path.name == "state.json")
    check("state: no tmp left behind", not (tmp / "state.json.tmp").exists())
    back = st.load_state(tmp)
    check("state: roundtrip",
          back["run_id"] == "run_x" and back["engine"] == "workflow"
          and back["updated"] is not None)

    bad = tmp / "state.json"
    blob = json.loads(bad.read_text(encoding="utf-8"))
    blob["schema"] = 999
    bad.write_text(json.dumps(blob), encoding="utf-8")
    try:
        st.load_state(tmp)
        check("state: schema mismatch rejected", False, "no ValueError raised")
    except ValueError as exc:
        check("state: schema mismatch rejected", "schema" in str(exc), str(exc))

    bad.write_text("[1, 2, 3]", encoding="utf-8")
    try:
        st.load_state(tmp)
        check("state: non-object rejected", False, "no ValueError raised")
    except ValueError as exc:
        check("state: non-object rejected", "not a JSON object" in str(exc), str(exc))

    bad.unlink()
    try:
        st.load_state(tmp)
        check("state: missing file raises", False, "no OSError raised")
    except OSError:
        check("state: missing file raises", True)

    bus_s = FakeBus()
    saver_bad = WF.Saver(tmp / "no_such_dir_sub", bus_s)
    saver_bad(wf)
    saver_bad(wf)
    check("saver: best-effort warn-once",
          saver_bad.ok is False and len(bus_s.typed("notice")) == 1,
          bus_s.typed("notice"))

    # ================= station table + harness roles ======================
    check("policy: version + engine_default loop",
          policy.get("version") == 7 and policy.get("engine_default") == "loop",
          policy.get("version"))
    nodes = policy.get("nodes") or {}
    expect_nodes = ["N1", "N2", "N2b", "N2c", "N2d", "N3", "N4a", "N4b", "N4c",
                    "N5", "N5a", "N5b",
                    "N6", "N7", "N8", "N9", "N9a", "N9b", "N10", "N11", "N12"]
    check("policy: all stations defined",
          all(n in nodes for n in expect_nodes), sorted(nodes))
    # The table is documentation, but a wrong `next` there is how a reader (and
    # the next person editing it) learns a flow that does not exist.  Knife 7
    # briefly had N5 -> N5a plus N5a -> N4b, i.e. N5 -> N5a -> N4c -> N5: a cycle
    # in the table alone, because the real loops are decided in station bodies.
    def _walk(start):
        seen, cur = [], start
        while cur in nodes:
            if cur in seen:
                return seen[seen.index(cur):] + [cur]
            seen.append(cur)
            cur = (nodes.get(cur) or {}).get("next")
        return None

    cycles = {n: c for n, c in ((n, _walk(n)) for n in nodes) if c}
    check("policy: the node table has no cycle of its own (loops live in bodies)",
          not cycles, cycles)
    hitl = policy.get("hitl") or {}
    check("policy: HITL meta present", all(k in hitl for k in ("A", "B", "C", "D")), sorted(hitl))
    check("policy: every dispatchable station resolves meta",
          all((n in nodes) or (n in WF.HITL_NODES and n.split("-", 1)[1] in hitl)
              for n in WF.NODE_BODIES), sorted(WF.NODE_BODIES))
    check("policy: HITL revise targets match body defaults",
          hitl["A"].get("revise_targets") == ["N1"]
          and (hitl["B"].get("revise_targets") or [None])[0] == "N3"
          and hitl["C"].get("revise_targets") == ["N9"]
          and all(v.get("options") == ["approve", "revise", "abort"] for v in hitl.values()))

    # knife 19: "which stage builds the solid" is declared per family, not
    # inferred from "does a recipe exist".  Those are different questions, and
    # giving the cube a recipe (it had none) must NOT silently move it onto the
    # SolidWorks handover -- that would change its three mesh levels and its
    # criterion while looking like a data edit.
    import capabilities as CAP
    import recipes as RCP
    routes = {k: v.get("modelling") for k, v in CAP.families().items()}
    check("families: every family declares a modelling route",
          all(v in ("solidworks", "abaqus_script") for v in routes.values()), routes)
    check("families: the cube is built inside Abaqus, by declaration",
          routes.get("cube_compression") == "abaqus_script", routes)
    check("families: plate and tube hand over a STEP",
          routes.get("plate_hole") == "solidworks"
          and routes.get("shell_cyl") == "solidworks", routes)
    check("families: the cube DOES have a recipe, and that is not what decides",
          RCP.for_task_type("cube_compression")[0] == "cube_block",
          RCP.for_task_type("cube_compression")[0])

    # knife 18: the modelling stations read the geometry report's OWN key names.
    # A station that asks for `bodies` / `ok` gets None back from a report that
    # only ever had `solids` / `verdict` -- and None reads as 0, so it prints
    # "0 solids" for a file that contains one.  Measured 2026-11-09: N2d called
    # a 17,093 B tube with MANIFOLD_SOLID_BREP=1 "an empty STEP" one line after
    # the same report had printed "1 solid".  No arithmetic was wrong; the
    # question was.  This assertion is the only thing that can catch it, because
    # a missing dict key is not an error in Python.
    import geometry_report as GR
    _rep = GR.build(measured={"bodies": 1, "volume_mm3": 1000.0},
                    expect={"volume_mm3": 1000.0},
                    step={"bytes": 4096, "manifold_solid_brep": 1, "solids": 1,
                          "closed_shell": 1, "advanced_face": 6},
                    wall_mm=2.0, spec={})
    _need = ("solids", "verdict", "reasons", "volume_rel_pct", "lines")
    check("geometry report: the keys N2d reads are keys build() returns",
          all(k in _rep for k in _need), [k for k in _need if k not in _rep])
    check("geometry report: one solid + one closed shell is not a refusal",
          _rep["solids"] == 1 and _rep["verdict"] != "refuse", _rep["reasons"])
    # A bare closed shell IS one body: the reader must not call it zero just
    # because MANIFOLD_SOLID_BREP is absent.
    _rd = {"bytes": 4096, "manifold_solid_brep": 0, "solids": 1,
           "closed_shell": 1, "advanced_face": 6}
    _rep2 = GR.build(measured={"bodies": 0, "volume_mm3": 1000.0},
                     expect={"volume_mm3": 1000.0}, step=_rd,
                     wall_mm=2.0, spec={})
    check("geometry report: an explicit measured 0 still wins over the file's count",
          _rep2["solids"] == 0 and "single_solid" in _rep2["gates"],
          _rep2["solids"])

    hp = json.loads((HERE / "harness_policy.json").read_text(encoding="utf-8"))
    roles = hp.get("roles") or {}
    used_roles = sorted({(nodes[n] or {}).get("role") for n in nodes
                         if (nodes[n] or {}).get("role")})
    check("policy: roles exist in harness table",
          bool(used_roles) and all(r in roles for r in used_roles), used_roles)
    check("policy: only the solve role may submit",
          roles["solve"]["allow_job_submit"] is True
          and roles["preprocess"]["allow_job_submit"] is False
          and roles["post"]["allow_job_submit"] is False)
    check("policy: retry caps",
          WF.caps("parse") == 2 and WF.caps("mesh") == 3 and WF.caps("solve") == 2)
    # Knife 5: the reviewer's edit loop got three SEPARATE budgets instead of
    # reusing "parse".  Why it matters: one shared counter let two LLM hiccups
    # spend the human's edit budget, so they ended up holding the original card
    # with no explanation.  The caps are policy, so they are pinned here.
    check("policy: the edit loop has its own three budgets",
          WF.caps("revise") == 2 and WF.caps("patch_fail") == 3
          and WF.caps("noop") == 2, policy.get("retry_caps"))
    # Knife 4 decision: a stall is NOT given a "watch it some more" budget.  The
    # only action that fixes a stuck solve or a wedged bridge is a human
    # restarting CAE, so an extra counter would just delay the hand-over.  The
    # assertion pins that decision: there is no "monitor" budget to spend.
    check("policy: a stall spends no retry budget (it goes to a human)",
          WF.caps("monitor") == 0
          and "monitor" not in (policy.get("retry_caps") or {}),
          policy.get("retry_caps"))

    # -- knife 3.5: verification ladder declared per task -------------------
    _tasks = policy.get("tasks") or {}

    def _verif(t):
        return ((_tasks.get(t) or {}).get("verification") or {})

    check("policy: verification ladder declared per task",
          all(_verif(t).get("target_level") and _verif(t).get("levels")
              for t in ("cube_compression", "plate_hole")),
          {t: _verif(t).get("target_level") for t in ("cube_compression", "plate_hole")})
    check("policy: L4 items map main keys to bypass paths",
          all(i.get("key") and len(i.get("bypass") or []) == 2
              for t in ("cube_compression", "plate_hole")
              for i in (_verif(t).get("levels") or {}).get("L4", {}).get("items") or []),
          {t: len((_verif(t).get("levels") or {}).get("L4", {}).get("items") or [])
           for t in ("cube_compression", "plate_hole")})
    check("policy: reproducible job submission pinned",
          policy.get("job_num_cpus") == 1 and policy.get("job_num_domains") == 1,
          (policy.get("job_num_cpus"), policy.get("job_num_domains")))

    # ================= task card ==========================================
    card = WF.build_card(spec, "default")
    check("card: fields frozen",
          card["task_type"] == "cube_compression"
          and card["mesh_plan"]["nedge"] == 4 and card["mesh_plan"]["nelem"] == 64
          and card["mesh_plan"]["elem_type"] == "C3D20R", card.get("mesh_plan"))
    check("card: criteria = exact baseline numbers",
          card["criteria"]["exact"] is True
          and card["criteria"]["expect_mises"] == 10684115.0
          and card["criteria"]["expect_u"] == 4.76276254630648e-5, card.get("criteria"))
    check("card: valid default -> no errors", WF._card_errors(card) == [],
          WF._card_errors(card))
    text = "\n".join(WF.card_lines(card))
    check("card: lines readable",
          "task_type : cube_compression" in text and "64 elements" in text
          and "seed 0.25 m" in text and "1e+07 Pa" in text
          and "10684115" in text, text)
    check("card: missing fields detected",
          WF._card_errors({"task_type": "cube_compression"})
          == ["missing field params", "missing field criteria",
              "missing field mesh_plan"])

    badspec = TS.default_spec()
    badspec["edge"] = 1.0e9
    errs = WF._card_errors(WF.build_card(badspec, "default"))
    check("card: out-of-range edge -> errors",
          bool(errs) and "边长" in errs[0] and "超出允许范围" in errs[0], errs)

    alu = TS.default_spec()
    alu["material"] = {"name": "aluminum", "E": 70.0e9, "nu": 0.33, "rho": 2700.0}
    alu_text = "\n".join(WF.card_lines(WF.build_card(alu, "spec")))
    check("card: uncalibrated material -> degraded criteria",
          "degraded" in alu_text and "exact" not in alu_text.lower().replace(
              "degraded", ""), alu_text)

    # ================= scripted chunks: _fill =============================
    # Late-bound tokens are supplied by the calling station, not by _fill, so
    # the render test has to stand in for it (verify_quality: node N5 builds
    # the criteria dict out of harness_policy.mesh_quality).
    late = {"verify_quality": {"CRIT_SPEC": "{'ASPECT_RATIO': 5.0}"},
            # N6 supplies the retune numbers out of wf["repair"]["step"]; the
            # chunk deliberately has no defaults of its own so a station that
            # forgets to pass them fails loudly instead of retuning to a guess.
            "repair_step": {"INITIAL_INC": "0.05", "MIN_INC": "1e-08",
                            "STABILIZE": "True", "STAB_MAG": "0.0002"}}
    # Knife 14: one chunk's tokens come from the CAD pre-stage, not from the
    # spec's own geometry -- @@STEP_FILE@@ is a path and @@VOL_MM3@@ is derived
    # from a plate spec.  Both have NO default on purpose, so the render test
    # has to hand the chunk a real request; the "refuses without one" check
    # below pins that this is a guard rather than a convention.
    _step_file = str(Path(tmp) / "solid.step")
    Path(_step_file).write_text("ISO-10303-21;", encoding="ascii")
    step_spec = dict(TS.plate_default_spec(), step_file=_step_file)

    def _spec_for(key):
        if key.endswith(".import_step"):
            return step_spec
        # Knife 17: a shell chunk asks for tokens only a shell request publishes
        # (@@VOL_MM3@@ is rendered from the tube's analytic volume).  Handing it
        # the cube spec would fail on an unresolved token -- correctly, but the
        # message would be about the fixture rather than about the chunk.
        if key.startswith("shell_s4r."):
            return TS.shell_default_spec()
        return spec

    for key, tmpl in sorted(WF.CODE.items()):
        try:
            out = WF._fill(tmpl, _spec_for(key), tmp, extra=late.get(key))
            ok = "@@" not in out
        except Exception as exc:                    # noqa: BLE001 - reported
            ok, out = False, str(exc)
        check("fill: %s renders clean" % key, ok, out[:80])

    _imp = WF._fill(WF.CODE["plate_hole_hex.import_step"], step_spec, tmp)
    check("fill: import_step forwards the STEP path with forward slashes",
          ("'%s'" % _step_file.replace("\\", "/")) in _imp
          and "_want = 149214.60183660255" in _imp, _imp[:120])
    try:
        WF._fill(WF.CODE["plate_hole_hex.import_step"], spec, tmp)
        _refused = False
    except RuntimeError:
        _refused = True
    check("fill: import_step refuses to render without step_file", _refused)

    rendered = "\n".join(WF._fill(t, _spec_for(k), tmp, extra=late.get(k))
                         for k, t in WF.CODE.items())
    check("fill: all chunks pure ASCII",
          all(ord(c) < 128 for c in rendered))
    check("fill: every chunk assigns result",
          all("result =" in t for t in WF.CODE.values()))
    check("fill: no bare print( in any chunk",
          all("print(" not in t for t in WF.CODE.values()))

    # ---- 4z. the shell chunks say what the probe proved (knife 17) ---------
    # A rendered chunk is what the kernel executes, so these are asserted on the
    # RENDERED text, with the tokens the live preset actually publishes -- the
    # same path _Ctx.code walks.
    _shell_tok = {"ELEM": "S4R", "TECH": "SWEEP", "ALGO": "DEFAULT",
                  "SHAPE": "SHELL", "L1_SET": "BOT_NODES", "L1_IDX": "2"}
    _sh = dict((k, WF._fill(t, TS.shell_default_spec(), tmp, extra=_shell_tok))
               for k, t in WF.CODE.items() if k.startswith("shell_s4r."))
    check("shell mesh: QUAD faces + the preset's S4R, never the HEX default",
          "elemShape=QUAD" in _sh["shell_s4r.mesh"]
          and "elemCode=S4R" in _sh["shell_s4r.mesh"]
          and "(SWEEP, SWEEP, FREE)" in _sh["shell_s4r.mesh"], _sh["shell_s4r.mesh"][:200])
    # getArea() without an argument returns 0 on this install (probe P1), which
    # would make the volume cross-check compare 0 against 3.9e6 and "pass" only
    # if the tolerance were nonsense.  It is called with the face array.
    check("shell part: getArea is called with the face array",
          "getArea(part.faces)" in _sh["shell_s4r.part"])
    check("shell assembly: sets are created on the ASSEMBLY (BC names resolve)",
          "assy.Set(" in _sh["shell_s4r.assembly"]
          and "part.Set(" not in _sh["shell_s4r.assembly"])
    # The force comes from the spec through one token.  A chunk that recomputed
    # sigma*pi*(R^2-r^2) would be a second source for the number the criteria
    # compare against, and the two would drift the first time the wall changed.
    # The comment in the chunk names ShellEdgeLoad (it explains why the obvious
    # command is unusable), so the assertion is on a CALL, not on the word.
    check("shell bc: the load is the published FORCE_N, not a local product",
          "7834.3466798" in _sh["shell_s4r.bc"]
          and "ConcentratedForce" in _sh["shell_s4r.bc"]
          and "ShellEdgeLoad(" not in _sh["shell_s4r.bc"])
    _pol_sh = (WF.load_policy()["tasks"]["shell_cyl"]["metrics"])
    _keys = [_pol_sh[s]["key"] for s in ("primary", "secondary")]
    _miss_k = [k for k in _keys if ("'%s'" % k) not in _sh["shell_s4r.extract"]]
    check("shell extract: spells both policy metric keys literally", not _miss_k,
          (_keys, _miss_k))

    # ---- 4a. the repair chunk is kernel-verified, not docstring-verified -----
    # Two defects came out of asking a real kernel to accept this chunk
    # (runs/2026-10-26_knife4/_probe_step_api.py, throwaway model, 2026-10-26):
    #
    #   * `stabilizationToUse` is NOT a StaticStep keyword.  It appears in the SDK
    #     docstring, so it got written in; the kernel answers "TypeError: keyword
    #     error" and the chunk's own except turns rung 1 into a silent plain retry
    #     on exactly the path it exists for.
    #   * `_quiet` was called here but defined only in the geometry chunk.  It
    #     worked by accident of the kernel keeping one namespace across run_python
    #     calls; a --resume straight to N6 (or any probe) would NameError on the
    #     first retune and be swallowed the very same way.
    #
    # Neither is visible in a render, so both are asserted on the source text.
    # Note the second half of the first check: the chunk MENTIONS
    # stabilizationToUse in a comment, deliberately -- that comment is the
    # receipt.  What must never come back is the keyword being USED.
    _step = WF.CODE["repair_step"]
    check("repair_step: no stabilizationToUse (Abaqus 2020 rejects it)",
          "stabilizationToUse=" not in _step
          and "['stabilizationToUse']" not in _step)
    check("repair_step: ... and uses the two keywords the kernel did accept",
          "stabilizationMethod" in _step and "stabilizationMagnitude" in _step)
    check("repair_step: reports the unset magnitude as text, not a JSON sentinel",
          "_v != _v" in _step and "1.0e308" in _step)

    # ---- 4a2. every chunk stands on its own (knife 5) ------------------------
    # Knife 4 patched exactly one chunk (repair_step) to define `_quiet` inline.
    # That was the painkiller, not the cure: five other chunks still borrowed it
    # from the geometry chunk, which works only while the Abaqus process is the
    # same one that ran N3.  `_fill` now prepends one shared prologue, so the
    # assertion has to be about the RENDER, not about one template's text --
    # otherwise it passes for the wrong reason the moment the definition moves.
    _quiet_users = [k for k, v in WF.CODE.items() if "_quiet(" in v]
    check("chunks: more than one chunk calls _quiet (the borrowing hazard is real)",
          len(_quiet_users) >= 5, _quiet_users)
    # The repair chunk takes four tokens from `extra` (its rung-1 numbers) and the
    # mesh-quality chunk takes the gate table, so they have to be rendered the way
    # _Ctx.code() renders them, not bare.
    _rung = {"INITIAL_INC": "0.05", "MIN_INC": "1e-08",
             "STABILIZE": "True", "STAB_MAG": "0.0002",
             "CRIT_SPEC": repr({"aspect_ratio": 5.0})}
    _missing = []
    for _k in _quiet_users:
        _rendered = WF._fill(WF.CODE[_k], _spec_for(_k), tmp, extra=_rung)
        if "def _quiet(" not in _rendered or "class _Sink" not in _rendered:
            _missing.append(_k)
    check("chunks: every chunk that calls _quiet renders with its own definition",
          not _missing, _missing)
    check("chunks: no template carries a second private copy of the helper",
          all("def _quiet(" not in v for v in WF.CODE.values()),
          [k for k, v in WF.CODE.items() if "def _quiet(" in v])
    _once = WF._fill(WF._QUIET_PROLOGUE + "x = 1\n", spec, tmp)
    check("chunks: the prologue is not prepended twice",
          _once.count("def _quiet(") == 1, _once.count("def _quiet("))

    try:
        WF._fill("x @@NOPE@@ y", spec, tmp)
        check("fill: leftover token raises", False, "no RuntimeError raised")
    except RuntimeError as exc:
        check("fill: leftover token raises", "unresolved" in str(exc), str(exc))

    spec2 = TS.default_spec()
    spec2["edge"] = 2.0
    out2 = WF._fill(WF.CODE["part"], spec2, tmp)
    check("fill: 2m substitution", "point2=(2.0, 2.0)" in out2 and "@@" not in out2)
    check("fill: _num roundtrip",
          WF._num(0.25) == "0.25" and WF._num(210.0e9) == "210000000000.0")

    # ================= playbook replay (anti-drift) =======================
    prompt = _read(HERE / "system_prompt.md")
    needles = [
        "mdb.Model(name='CubeAgent')",
        "ConstrainedSketch(name='__cube_profile__'",
        "BaseSolidExtrude(sketch=sk",
        "DatumCsysByDefault(CARTESIAN)",
        "Instance(name='Cube-1'",
        "setMeshControls(regions=part.cells, elemShape=HEX, technique=STRUCTURED)",
        "elemCode=C3D20R",
        "_quiet(part.generateMesh)",
        "StaticStep(name='Step-1'",
        "DisplacementBC(name='BC-Fixed'",
        "Pressure(name='Load-TopPressure'",
        "mdb.Job(name='CubeAgent'",
        "_quiet(lambda: job.submit(consistencyChecking=False))",
        "openOdb(path=",
        "getScalarField(invariant=MISES)",
    ]
    miss_prompt = [n for n in needles if n not in prompt]
    miss_rend = [n for n in needles if n not in rendered]
    check("replay: needles present in system_prompt.md", not miss_prompt, miss_prompt)
    check("replay: needles present in rendered chunks", not miss_rend, miss_rend)

    wf_src = _read(HERE / "workflow.py")
    n6_src = wf_src[wf_src.find("async def node_n6"):wf_src.find("async def node_n7")]
    check("invariant: submit chunk used exactly once, in N6",
          wf_src.count('ctx.code("submit")') == 1 and 'ctx.code("submit")' in n6_src)

    # ================= hop + retry budget =================================
    bus = FakeBus()
    wf3 = st.new_state("run_h", "x", tmp)
    ctx = WF._Ctx({"run_dir": str(tmp)}, None, None, bus, wf3, None, policy, None)
    ctx.node = "N3"
    ctx.node_cfg = {"on_fail": {"self_retry": 2, "target": "N12"}}
    h1 = ctx.fail("boom")
    h2 = ctx.fail("boom")
    h3 = ctx.fail("boom")
    check("ctx.fail: budget then on_fail",
          h1.status == "retry" and h1.next == "N3"
          and h2.status == "retry" and wf3["node_retries"]["N3"] == 2
          and h3.status == "fail" and h3.next == "N12",
          (h1.status, h2.status, h3.status, wf3["node_retries"]))
    h4 = ctx.fail("no budget", target="N8")
    check("ctx.fail: explicit target", h4.status == "fail" and h4.next == "N8")

    ctx.node = "N5"
    ctx.node_cfg = {"on_fail": {"target": "N4b", "counter": "mesh"}}
    r1 = ctx.retry_back("N4b", "mesh", "quality fail")
    check("retry_back: counts up",
          r1.status == "retry" and r1.next == "N4b" and wf3["retry"]["mesh"] == 1,
          wf3["retry"])
    wf3["retry"]["mesh"] = 3
    r2 = ctx.retry_back("N4b", "mesh", "quality fail")
    check("retry_back: over cap -> N12",
          r2.status == "fail" and r2.next == "N12" and wf3["retry"]["mesh"] == 3)

    # ================= knife 3: the plate_hole_hex package =================
    import harness as H                                     # noqa: PLC0415

    hpol = H.load_policy()
    tasks = policy.get("tasks") or {}
    plate_entry = tasks.get("plate_hole") or {}
    plate_spec = TS.plate_default_spec()
    plate_card = WF.build_card(plate_spec, "spec", policy)
    plate_names = plate_entry.get("names") or {}

    # Every model/job stem a package can produce must be in the harness's delete
    # allowlist, or N3's setup chunk is blocked at run time with "unguarded model
    # delete".  Not hypothetical: the first tet run (2026-11-05) died there,
    # because `task_names` listed the hex stem and nothing said the two files
    # were a pair.  Two files, one truth -- so the pair is asserted.
    _declared = set()
    for _tt, _e in tasks.items():
        _nm = _e.get("names") or {}
        for _fam_name, _over in (_e.get("families") or {}).items():
            _fn = _over.get("names") or {}
            _declared.add(_fn.get("model") or _nm.get("model") or "")
            _declared.add(_fn.get("job") or _nm.get("job") or "")
        _declared.add(_nm.get("model") or "")
        _declared.add(_nm.get("job") or "")
    _declared.discard("")
    _allowed = set(hpol.get("task_names") or [])
    check("policy: every task/family model name is in the harness delete allowlist",
          _declared <= _allowed, sorted(_declared - _allowed))

    check("plate: task entry is workflow_only",
          plate_entry.get("workflow_only") is True
          and plate_entry.get("package") == "plate_hole_hex", plate_entry)
    check("plate: names block is complete",
          all(plate_names.get(k) for k in ("model", "part", "instance", "job")),
          plate_names)
    check("plate: mesh preset resolves",
          WF.mesh_preset_for("plate_hole", policy).get("elem_type") == "C3D20R"
          and WF.mesh_preset_for("plate_hole", policy).get("technique") == "SWEEP",
          WF.mesh_preset_for("plate_hole", policy))
    check("plate: cube preset still resolves",
          WF.mesh_preset_for("cube_compression", policy).get("elem_type") == "C3D20R")
    check("plate: readback expectations declared",
          (plate_entry.get("readback") or {}).get("part", {}).get("faces") == 7
          and (plate_entry.get("readback") or {}).get("assembly", {}).get("hole_faces") == 1,
          plate_entry.get("readback"))
    check("plate: metrics point at KT / U3",
          (plate_entry.get("metrics") or {}).get("primary", {}).get("key") == "KT_gross"
          and (plate_entry.get("metrics") or {}).get("secondary", {}).get("key") == "U3_MIN_mm",
          plate_entry.get("metrics"))
    check("plate: card carries the mm/MPa unit system and both criteria slots",
          plate_card["criteria"].get("units") == "mm / N / MPa"
          and "expect_kt" in plate_card["criteria"]
          # exactness must mirror the calibration table, so shipping an entry
          # flips the card without touching this assertion
          and plate_card["criteria"]["exact"] is (
              TS.plate_signature(TS.plate_default_spec()) in TS.PLATE_CALIBRATION),
          plate_card["criteria"])
    check("plate: card renames the mesh plan (no NxNxN topology)",
          plate_card["mesh_plan"].get("nelem") is None
          and plate_card["mesh_plan"].get("seed_arc") == 0.8
          and plate_card["mesh_plan"].get("elem_type") == "C3D20R",
          plate_card["mesh_plan"])
    check("plate: card text states the unit system and symmetry BCs",
          "mm" in "\n".join(WF.card_lines(plate_card))
          and "SYM_X" in "\n".join(WF.card_lines(plate_card)))
    check("plate: every plate chunk overrides a cube chunk or is shared",
          sorted(k for k in WF.CODE if k.startswith("plate_hole_hex."))
          == ["plate_hole_hex.assembly", "plate_hole_hex.bc", "plate_hole_hex.extract",
              # knife 14: the one chunk with no cube counterpart -- it replaces
              # `part` when the solid arrives as a STEP instead of a sketch.
              "plate_hole_hex.import_step",
              "plate_hole_hex.material", "plate_hole_hex.mesh", "plate_hole_hex.part"], 
          sorted(k for k in WF.CODE if "." in k))

    # ---- unit system: the mm/MPa package must not inherit SI constants ----
    # Regression: the shared material chunk carried E = 210e9 Pa, so every
    # displacement came out 1e6 too small while KT (a stress ratio) looked fine.
    c_u = WF._Ctx({"run_dir": str(tmp)}, None, None, FakeBus(), None, None, policy, None)
    c_u.wf = st.new_state("run_units", "plate", tmp)
    c_u.wf["task_card"] = plate_card
    mat_code = c_u.code("material")
    check("units: plate material chunk is the mm/MPa override",
          "plate_hole_hex.material" in WF.CODE
          and "@@E_MPA@@" in WF.CODE["plate_hole_hex.material"]
          and "@@E@@" not in WF.CODE["plate_hole_hex.material"], mat_code[:120])
    check("units: rendered plate E is MPa-scale, not the SI 210e9",
          "210000.0" in mat_code and "210000000000" not in mat_code, mat_code[:200])
    _rho_line = [l for l in mat_code.splitlines() if "Density" in l]
    _rho = float(re.search(r"\(\(([-0-9.eE+]+),", _rho_line[0]).group(1)) if _rho_line else None
    check("units: rendered plate density is t/mm^3",
          _rho is not None and abs(_rho - 7.85e-9) < 1e-13, _rho_line)
    cube_mat = WF._fill(WF.CODE["material"], TS.default_spec(), tmp,
                        names={"model": "CubeAgent", "part": "Cube"})
    check("units: the cube keeps its SI material (no plate leakage)",
          "210000000000.0" in cube_mat and "210000.0" not in cube_mat, cube_mat[:200])
    check("units: no mesh chunk hardcodes an element family",
          not re.search(r"elemCode=C3D\d", WF.CODE["mesh"])
          and not re.search(r"elemCode=C3D\d", WF.CODE["plate_hole_hex.mesh"])
          and "@@ELEM@@" in WF.CODE["mesh"]
          and "@@ELEM@@" in WF.CODE["plate_hole_hex.mesh"])
    check("units: the task preset decides the rendered elem code",
          "elem_type = mesh.ElemType(elemCode=C3D20R" in c_u.code("mesh")
          and "technique=SWEEP" in c_u.code("mesh")
          and "technique=STRUCTURED" not in c_u.code("mesh"),
          c_u.code("mesh")[:160])

    # ---- N5 station flow with a stubbed kernel --------------------------
    def _mk_ctx(run_dir, card, bus_):
        c = WF._Ctx({"run_dir": str(run_dir)}, None, None, bus_, None, None, policy, None)
        wf_ = st.new_state("run_n5", "plate", run_dir)
        wf_["task_card"] = card
        c.wf = wf_
        c.node = "N5"
        c.node_cfg = {"on_fail": {"target": "N4b", "counter": "mesh"}}
        c.harness = type("H_", (object,), {"policy": hpol})()
        return c

    def _mk_call(sample, readback):
        async def _call(name, args):                        # noqa: ARG001
            code = str((args or {}).get("code") or "")
            if "verifyMeshQuality" in code:
                # the real chunk persists the sample; the gate reads it back
                (tmp / "mesh_sample.json").write_text(json.dumps(sample), encoding="utf-8")
                return json.dumps({"ok": True, "sample": sample}), True, "ok"
            return json.dumps(readback), True, "ok"
        return _call

    def _hex_sample(**over):
        s = {"target": "PlateHoleHex/Plate", "numElements": 100, "numNodes": 350,
             "shape_counts": {"hex": 100, "wedge": 0, "tet": 0, "pyramid": 0},
             "element_types": {"C3D20R": 100},
             "criteria": {"ASPECT_RATIO": {"threshold": 5.0, "numElements": 100,
                                           "average": 1.4, "worst": 2.0,
                                           "worstElement": 7, "failedElements": 0,
                                           "naElements": 0}},
             "analysis_checks": {"numElements": 100, "failedElements": 0,
                                 "warningElements": 0, "naElements": 0},
             "missing_criteria": []}
        s.update(over)
        return s

    ok_rb = {"elements": 100, "nodes": 350, "elem_type": "C3D20R"}
    bus5 = FakeBus()
    c5 = _mk_ctx(tmp, plate_card, bus5)
    c5.call = _mk_call(_hex_sample(), ok_rb)
    hop = asyncio.run(WF.node_n5(c5))
    mr = c5.wf.get("mesh_report") or {}
    check("N5: plate gate PASS -> HITL-B",
          hop.next == "HITL-B" and mr.get("status") == "PASS",
          (hop.next, hop.status, mr.get("status")))
    check("N5: gate verdict recorded in the report",
          (mr.get("quality") or {}).get("verdict") == "PASS",
          mr.get("quality"))
    check("N5: the legacy readback checks survive",
          any(c["name"].startswith("elem_type ==") for c in mr.get("checks") or []),
          mr.get("checks"))
    check("N5: mesh_report.json written",
          (tmp / "mesh_report.json").is_file()
          and json.loads((tmp / "mesh_report.json").read_text())["status"] == "PASS")

    bad_rb = {"elements": 100, "nodes": 150, "elem_type": "C3D4"}
    bus6 = FakeBus()
    c6 = _mk_ctx(tmp, plate_card, bus6)
    c6.call = _mk_call(_hex_sample(shape_counts={"hex": 50, "tet": 50},
                                   element_types={"C3D20R": 50, "C3D4": 50}), bad_rb)
    hop6 = asyncio.run(WF.node_n5(c6))
    check("N5: non-hex mesh -> mesh retry back to N4b",
          hop6.status == "retry" and hop6.next == "N4b"
          and c6.wf["retry"]["mesh"] == 1, (hop6.status, hop6.next))

    # ---- knife 14: the discretisation FAMILY (imported STEP -> C3D4) -------
    # entry_for() exists so that a request carrying step_file changes the
    # preset, the ladder, the study exponent AND the job names in ONE place,
    # while the calibrated hex entry stays bit-identical.  These six checks pin
    # exactly that, because the failure mode they prevent is silent: meshing
    # tetrahedra and judging them with h_dim=2 produces a ratio of 1.368/1.430
    # instead of 1.232/1.269 and nothing in the report would say why.
    tet_card = WF.build_card(step_spec, "spec", policy)
    hex_entry = WF.entry_for(TS.plate_default_spec(), policy)
    tet_entry = WF.entry_for(step_spec, policy)
    check("family: step_file flips the family, nothing else does",
          WF.family_of(TS.plate_default_spec()) == "hex"
          and WF.family_of(step_spec) == "tet"
          and WF.family_of({}) == "hex", WF.family_of(step_spec))
    check("family: the tet entry swaps preset, ladder, study and names",
          tet_entry.get("mesh_preset") == "free_tet_quarter"
          and [l["tag"] for l in tet_entry["mesh_levels"]] == ["M1", "M2", "M3"]
          and tet_entry["mesh_levels"][2]["expected_elements"] == 154742
          and (tet_entry.get("mesh_study") or {}).get("h_dim") == 3
          and (tet_entry.get("mesh_study") or {}).get("order_min_trusted") == 0.7
          and not tet_entry.get("mesh_level_targets")
          and (tet_entry.get("names") or {}).get("job") == "PlateHoleTet",
          {k: tet_entry.get(k) for k in ("mesh_preset", "mesh_level_targets", "names")})
    check("family: the hex entry keeps the calibrated ladder untouched",
          hex_entry.get("mesh_preset") == "sweep_hex_quarter"
          and [l["expected_elements"] for l in hex_entry["mesh_levels"]]
              == [3549, 7092, 15996]
          and (hex_entry.get("mesh_study") or {}).get("h_dim") == 2
          and (hex_entry.get("names") or {}).get("job") == "PlateHoleHex",
          hex_entry.get("mesh_levels"))
    check("family: entry_for hands out a copy (the policy cache stays clean)",
          "families" not in hex_entry and "families" not in tet_entry
          and "families" in policy["tasks"]["plate_hole"]
          and len(policy["tasks"]["plate_hole"]["mesh_levels"]) == 3)
    check("card: the tet plan is frozen with C3D4 / TET / its own three levels",
          tet_card["mesh_plan"]["elem_type"] == "C3D4"
          and tet_card["mesh_plan"]["elem_shape"] == "TET"
          and tet_card["mesh_plan"]["family"] == "tet"
          and tet_card["mesh_plan"]["technique"] == "FREE"
          and [l["expected_elements"] for l in tet_card["mesh_plan"]["levels"]]
              == [40453, 75703, 154742]
          # The criteria must NOT move: the geometry and the seeds are the same,
          # so the published KT still describes this request.  That the tet mesh
          # then misses it is the finding, not a reason to relax the expectation.
          and tet_card["criteria"]["exact"] is True
          and tet_card["criteria"]["expect_kt"] == plate_card["criteria"]["expect_kt"],
          tet_card["mesh_plan"])
    _tet_text = "\n".join(WF.card_lines(tet_card))
    _hex_text = "\n".join(WF.card_lines(plate_card))
    check("card text: the tet card names the imported solid and the family",
          "imported from the CAD stage" in _tet_text
          and "free-tet C3D4" in _tet_text and "all-hex" not in _tet_text,
          _tet_text)
    check("card text: the hex card still reads all-hex, with no import line",
          "imported from the CAD stage" not in _hex_text
          and "free-tet" not in _hex_text and "all-hex C3D20R" in _hex_text,
          _hex_text)
    _no_fam = copy.deepcopy(policy)
    _no_fam["tasks"]["plate_hole"].pop("families", None)
    try:
        WF.entry_for(step_spec, _no_fam)
        _raised = None
    except KeyError as exc:                                 # noqa: BLE001 - reported
        _raised = str(exc)
    check("family: a package with no tet block refuses loudly, naming the file",
          bool(_raised) and "step_file" in _raised, _raised)
    _typo = copy.deepcopy(policy)
    _typo["tasks"]["plate_hole"]["families"]["tet"]["mesh_level"] = []
    try:
        WF.entry_for(step_spec, _typo)
        _raised2 = None
    except KeyError as exc:                                 # noqa: BLE001 - reported
        _raised2 = str(exc)
    check("family: a misspelled family key is refused by name",
          bool(_raised2) and "mesh_level" in _raised2, _raised2)

    def _tet_sample(**over):
        s = _hex_sample(shape_counts={"hex": 0, "wedge": 0, "tet": 100, "pyramid": 0},
                        element_types={"C3D4": 100})
        # P0's measured worst at M3 (seed 2.0) -- inside the 5.0 pass / 10.0
        # fail band, i.e. a WARNING.  If this ever becomes a violation the tet
        # ladder is being judged by hex-calibrated thresholds.
        s["criteria"]["ASPECT_RATIO"]["worst"] = 5.34
        s.update(over)
        return s

    bus7 = FakeBus()
    c7 = _mk_ctx(tmp, tet_card, bus7)
    c7.call = _mk_call(_tet_sample(),
                       {"elements": 40453, "nodes": 8757, "elem_type": "C3D4"})
    hop7 = asyncio.run(WF.node_n5(c7))
    q7 = (c7.wf.get("mesh_report") or {}).get("quality") or {}
    _shape = [c for c in q7.get("checks") or [] if c.get("name") == "element_shape"]
    check("N5 tet: a free-tet recipe passes the gate instead of being repaired",
          hop7.next == "HITL-B" and q7.get("verdict") == "PASS",
          (hop7.next, q7.get("verdict"), q7.get("violations")))
    check("N5 tet: all-hex is reported NOT APPLICABLE, never as a pass",
          bool(_shape) and _shape[0].get("status") == "na"
          and "all-hex not required" in _shape[0].get("detail", ""), _shape)
    check("N5 tet: the 5.34 aspect ratio is a warning, not a violation",
          any("ASPECT_RATIO" in w for w in q7.get("warnings") or [])
          and not q7.get("violations"), q7.get("warnings"))

    # ---- solve-side job name is package-driven, never spelled out ----------
    # Regression: the plate job finished as PlateHoleHex while N7 polled
    # CubeAgent.sta for 300 s -> false TIMEOUT -> N12 (rc 5) on a good solve.
    import inspect                                          # noqa: PLC0415

    solve_nodes = (WF.node_n6, WF.node_n7, WF.node_n8, WF.node_n9, WF.node_n11)
    leaks = {}
    for fn in solve_nodes:
        body = inspect.getsource(fn)
        hit = re.findall(r'["\'](CubeAgent\.\w+)["\']', body)
        if hit:
            leaks[fn.__name__] = hit
    check("stems: no solve station hardcodes a job file name", not leaks, leaks)
    check("stems: each solve station resolves the name from the ctx",
          all("job_name" in inspect.getsource(fn) or "job" in inspect.getsource(fn)
              for fn in solve_nodes))

    c_jn = _mk_ctx(tmp, plate_card, FakeBus())
    check("stems: plate ctx.job_name is PlateHoleHex",
          c_jn.job_name == "PlateHoleHex", c_jn.job_name)
    check("stems: plate submit/extract chunks carry the plate job name",
          "PlateHoleHex" in c_jn.code("submit") and "CubeAgent" not in c_jn.code("submit")
          and "PlateHoleHex" in c_jn.code("extract")
          and "CubeAgent" not in c_jn.code("extract"),
          c_jn.code("submit")[:80])
    c_cube = _mk_ctx(tmp, WF.build_card(TS.default_spec(), "spec", policy), FakeBus())
    check("stems: cube ctx.job_name keeps the historical name",
          c_cube.job_name == "CubeAgent", c_cube.job_name)

    # ================= knife 3: solve-side hardening ======================
    # Regression evidence (S8, 2026-10-22): the driver died before the solver
    # started, so <job>.sta was never written; N7 waited the full 300 s, then
    # N8 read an OLD .msg that still said "TIME INCREMENT" and routed a dead
    # job into a convergence re-solve.  The assertions below pin the verdict
    # order: completed beats everything, driver beats keyword, and a submit is
    # only legal after a verified cleanup.
    DRV_LOG = ("Abaqus Error: Unable to delete file(s) (['PlateHoleHex.msg',],).\n"
               "driverExceptions.FileDeletionError: ['D:\\\\r\\\\PlateHoleHex.023']\n")
    CLEAN_JOB = {"name": "PlateHoleHex", "clean_ok": True, "submit_ts": 1.0}

    def _mk_solve_ctx(files, wf_job=None, poll_over=None):
        """A ctx whose every tool call is a programmable local file system."""
        pol = copy.deepcopy(policy)
        pol.setdefault("poll", {}).update({"interval_s": 0.01, "timeout_s": 0.2,
                                           "startup_grace_s": 15.0, "log_every_n": 4})
        pol["poll"].update(poll_over or {})
        c = WF._Ctx({"run_dir": str(tmp)}, None, None, FakeBus(), None, None, pol, None)
        w = st.new_state("run_solve", "plate", tmp)
        w["task_card"] = plate_card
        if wf_job is not None:
            w["job"] = dict(wf_job)
        c.wf = w
        c.node = "N7"
        c.node_cfg = {"on_fail": {"target": "N12"}}
        seen = []

        async def _call(name, args):
            if name == "read_run_file":
                fn = str((args or {}).get("name") or "")
                seen.append(fn)
                if fn not in files:
                    return json.dumps({"exists": False}), True, "ok"
                return json.dumps({"exists": True, "text": files[fn],
                                   "flags": []}), True, "ok"
            code = str((args or {}).get("code") or "")
            seen.append("cleanup" if "cleanup_report.json" in code else name)
            return json.dumps({"ok": True, "return_value": {}}), True, "ok"

        c.call = _call
        c.seen = seen
        return c

    # ---- N7: the verdict order ------------------------------------------
    c7 = _mk_solve_ctx({"PlateHoleHex.log": DRV_LOG}, CLEAN_JOB)
    t0 = time.time()
    hop7 = asyncio.run(WF.node_n7(c7))
    dt7 = time.time() - t0
    check("N7: a driver death fails immediately (no 300 s blind wait)",
          hop7.next == "N8" and hop7.status == "fail"
          and c7.wf["job"].get("outcome") == "DRIVER_FAILED" and dt7 < 1.0,
          (hop7.next, c7.wf["job"].get("outcome"), round(dt7, 3)))
    check("N7: first poll reads .sta then .log",
          c7.seen[:2] == ["PlateHoleHex.sta", "PlateHoleHex.log"], c7.seen[:4])
    check("N7: the driver verdict carries the offending log line",
          "Unable to delete file" in (hop7.detail or ""), hop7.detail)

    c8 = _mk_solve_ctx({"PlateHoleHex.sta": "THE ANALYSIS HAS COMPLETED SUCCESSFULLY\n",
                        "PlateHoleHex.log": DRV_LOG}, CLEAN_JOB)
    hop8 = asyncio.run(WF.node_n7(c8))
    check("N7: completion outranks a driver string",
          hop8.next == "N9" and c8.wf["job"].get("outcome") == "COMPLETED",
          (hop8.next, c8.wf["job"].get("outcome")))

    c9 = _mk_solve_ctx({"PlateHoleHex.log": DRV_LOG}, {"name": "PlateHoleHex"})
    hop9 = asyncio.run(WF.node_n7(c9))
    check("N7: a driver string without a clean receipt never kills the job",
          hop9.next == "N8" and c9.wf["job"].get("outcome") == "TIMEOUT"
          and bool(c9.wf["job"].get("driver_warned")),
          (hop9.next, c9.wf["job"].get("outcome")))

    c10 = _mk_solve_ctx({"PlateHoleHex.log": DRV_LOG, "PlateHoleHex.lck": ""},
                        {"name": "PlateHoleHex"})
    hop10 = asyncio.run(WF.node_n7(c10))
    check("N7: the timeout detail names both the .sta and the .lck state",
          "sta=absent" in hop10.detail and "lck=present" in hop10.detail, hop10.detail)

    # ---- N8: success first, then d -> a -> b -> c1 -> c2 -----------------
    N8_DONE = {"PlateHoleHex.sta": " THE ANALYSIS HAS COMPLETED SUCCESSFULLY\n",
               "PlateHoleHex.msg": " ***WARNING: TIME INCREMENT REQUIRED IS LESS "
                                   "THAN THE MINIMUM\n",
               "PlateHoleHex.log": "Abaqus JOB PlateHoleHex COMPLETED\n"}
    c11 = _mk_solve_ctx(N8_DONE, CLEAN_JOB)
    hop11 = asyncio.run(WF.node_n8(c11))
    check("N8: a completed job is never routed as a failure (the S8 bug)",
          hop11.next == "N9" and (c11.wf.get("diagnosis") or {}).get("route") == "ok",
          (hop11.next, c11.wf.get("diagnosis")))

    c12 = _mk_solve_ctx(N8_DONE, {"name": "PlateHoleHex"})
    hop12 = asyncio.run(WF.node_n8(c12))
    notices12 = " ".join(str(m.get("message") or "") for m in c12.bus.typed("notice"))
    check("N8: a completed .sta without a clean receipt is refused, not trusted",
          hop12.next == "N12" and "清理未核实" in notices12,
          (hop12.next, notices12[:90]))

    c13 = _mk_solve_ctx({"PlateHoleHex.log": DRV_LOG}, CLEAN_JOB)
    hop13 = asyncio.run(WF.node_n8(c13))
    check("N8: a driver death routes to a clean re-submit, not a re-solve",
          hop13.next == "N6" and (c13.wf.get("diagnosis") or {}).get("route") == "d"
          and c13.wf["retry"]["solve"] == 1,
          (hop13.next, c13.wf.get("diagnosis")))

    c14 = _mk_solve_ctx({"PlateHoleHex.msg": " ***ERROR: EXCESSIVE DISTORTION\n",
                         "PlateHoleHex.log": DRV_LOG}, CLEAN_JOB)
    hop14 = asyncio.run(WF.node_n8(c14))
    check("N8: the driver outranks mesh keywords (the solver never ran)",
          hop14.next == "N6" and (c14.wf.get("diagnosis") or {}).get("route") == "d"
          and c14.wf["retry"].get("mesh", 0) == 0,
          (hop14.next, c14.wf.get("diagnosis")))

    c15 = _mk_solve_ctx({}, CLEAN_JOB)
    hop15 = asyncio.run(WF.node_n8(c15))
    check("N8: an empty directory is a silent death, not a mesh problem",
          hop15.next == "N6" and (c15.wf.get("diagnosis") or {}).get("route") == "c1"
          and c15.wf["retry"]["solve"] == 1,
          (hop15.next, c15.wf.get("diagnosis")))

    c16 = _mk_solve_ctx({"PlateHoleHex.msg": "some unrelated note\n"}, CLEAN_JOB)
    hop16 = asyncio.run(WF.node_n8(c16))
    check("N8: an unrecognised failure goes to a human without burning budget",
          hop16.next == "N12" and (c16.wf.get("diagnosis") or {}).get("route") == "c2"
          and c16.wf["retry"]["solve"] == 0,
          (hop16.next, c16.wf.get("diagnosis")))

    # ---- N6: cleanup is a precondition, not a best effort ---------------
    n6_src = inspect.getsource(WF.node_n6)
    check("N6: cleanup runs before every submit (no resubmit gate)",
          'ctx.code("cleanup_job")' in n6_src and 'ctx.code("submit")' in n6_src
          and n6_src.index('ctx.code("cleanup_job")') < n6_src.index('ctx.code("submit")')
          and "if resubmit" not in n6_src)

    def _mk_n6(py_result, mesh_status="PASS", bc=True, files=None, study=None,
               flags=None, lock_clears=False, lock_wait=None, submit_ok=True):
        c = WF._Ctx({"run_dir": str(tmp)}, None, None, FakeBus(), None, None,
                    copy.deepcopy(policy), None)
        if lock_wait is not None:
            c.policy = copy.deepcopy(policy)
            c.policy["level_lock_wait_s"] = lock_wait
        w = st.new_state("run_n6", "plate", tmp)
        w["task_card"] = plate_card
        # Knife 4: N6 refuses to submit unless the mesh gate passed and the load
        # path exists, so the fixture has to carry what the workflow already
        # proved upstream -- exactly as a real checkpoint does by then.
        w["mesh_report"] = {"status": mesh_status, "elements": 7092, "nodes": 36457,
                            "elem_type": plate_card["mesh_plan"]["elem_type"]}
        if bc:
            w["bc_summary"] = {"step": "Step-1", "bc": "BC-Fixed", "load": "Load-TopPressure"}
        if study is not None:
            w["study"] = copy.deepcopy(study)
        if flags is not None:
            w["flags"] = dict(flags)
        c.wf = w
        c.node = "N6"
        c.node_cfg = {"on_fail": {"target": "N12"}}
        calls = []
        disk = dict(files or {})
        seen = {}

        async def _call(name, args):
            if name == "read_run_file":
                # Real payload shape: the local reader omits "bytes"/"text" when
                # the file is absent, which is why _file_exists(None) != 0 bytes.
                key = str((args or {}).get("name") or "")
                if lock_clears and key.endswith(".lck"):
                    seen[key] = seen.get(key, 0) + 1
                    if seen[key] > 1:        # released while we waited
                        return json.dumps({"exists": False}), True, "ok"
                text = disk.get(key)
                if text is None:
                    return json.dumps({"exists": False}), True, "ok"
                return (json.dumps({"exists": True, "text": text,
                                    "bytes": len(text)}), True, "ok")
            code = str((args or {}).get("code") or "")
            calls.append("cleanup" if "cleanup_report.json" in code else "submit")
            if not submit_ok and "cleanup_report.json" not in code:
                # Measured 2026-11-09: Abaqus 2020's Job.submit() raises
                # "TypeError: unicode argument expected, got 'str'" on a job it
                # has just launched.  The bridge reports the raise, the job runs.
                return ("TypeError: unicode argument expected, got 'str'",
                        False, "error")
            return json.dumps({"ok": True, "return_value": py_result}), True, "ok"

        c.call = _call
        c.calls = calls
        return c

    # ---- N6: the pre-submit snapshot is completeness, not feasibility ----
    c_pre = _mk_n6({"remaining_n": 0, "remaining": []}, mesh_status="FAIL")
    hop_pre = asyncio.run(WF.node_n6(c_pre))
    check("N6: a mesh gate that never passed blocks the submit",
          hop_pre.next == "N12" and c_pre.calls == [], (hop_pre.next, c_pre.calls))
    c_bc = _mk_n6({"remaining_n": 0, "remaining": []}, bc=False)
    hop_bc = asyncio.run(WF.node_n6(c_bc))
    notices_bc = " ".join(str(m.get("message") or "") for m in c_bc.bus.typed("notice"))
    check("N6: a model with no load path never reaches the solver",
          hop_bc.next == "N12" and c_bc.calls == [], (hop_bc.next, c_bc.calls))
    check("N6: the snapshot is recorded even when it blocks, and says why",
          (c_bc.wf.get("job_preflight") or {}).get("card_frozen") is True
          and "bc_summary is empty" in notices_bc, notices_bc[:160])
    check("N6: the snapshot echoes the recipe and the memory request",
          (c_pre.wf.get("job_preflight") or {}).get("recipe", {}).get("preset_key")
          == plate_card["mesh_plan"].get("preset")
          and (c_pre.wf.get("job_preflight") or {}).get("job", {}).get("memory_mb")
          == int(policy.get("job_memory_mb") or 2048),
          c_pre.wf.get("job_preflight"))

    (tmp / "cleanup_report.json").unlink(missing_ok=True)
    c17 = _mk_n6({"remaining_n": 1, "remaining": ["PlateHoleHex.odb"], "skipped": []})
    hop17 = asyncio.run(WF.node_n6(c17))
    check("N6: a locked job file blocks the submit instead of poisoning the log",
          hop17.next == "N12" and "submit" not in c17.calls, (hop17.next, c17.calls))

    # ---- N6: submit() raises AFTER launching -- what counts as "started"? ----
    # Measured 2026-11-09 on the tube: submit() returns "TypeError: unicode
    # argument expected, got 'str'" and the analysis runs anyway.  Right after
    # the raise only the launcher's products exist (.log/.com); .lck waits for
    # the input processor and .sta for the solver.  A fallback that insists on
    # .sta/.lck therefore reports "nothing on disk" for a running job and fails
    # a good run -- which is precisely the failure this pair of checks pins.
    (tmp / "cleanup_report.json").unlink(missing_ok=True)
    c_raise_log = _mk_n6({"remaining_n": 0, "remaining": []},
                         files={"PlateHoleHex.log": "Analysis initiated\n"},
                         submit_ok=False)
    hop_raise_log = asyncio.run(WF.node_n6(c_raise_log))
    n_raise_log = " ".join(str(m.get("message") or "")
                           for m in c_raise_log.bus.typed("notice"))
    check("N6: submit raised + only .log on disk -> still submitted, go monitor",
          hop_raise_log.next == "N7" and ".log/.com" in n_raise_log,
          (hop_raise_log.next, n_raise_log[:140]))
    (tmp / "cleanup_report.json").unlink(missing_ok=True)
    c_raise_none = _mk_n6({"remaining_n": 0, "remaining": []}, submit_ok=False)
    hop_raise_none = asyncio.run(WF.node_n6(c_raise_none))
    check("N6: submit raised + an empty disk -> fail, never re-submit",
          hop_raise_none.next not in ("N7",), hop_raise_none.next)

    # ---- ctx.code(): a non-ASCII chunk must die here, not at the bridge ----
    # Ten minutes were spent reading "socket closed before a complete message
    # was received" for a chunk that ran perfectly; the only defect was five
    # Chinese characters in a comment.  This check keeps that sentence from ever
    # being the first symptom again.
    c_code = _mk_n6({"remaining_n": 0, "remaining": []})
    _orig_tpl = WF.CODE.get("ascii_probe")
    WF.CODE["ascii_probe"] = "from abaqus import *\n# \u4e2d\u6587\nresult = {}\n"
    try:
        try:
            c_code.code("ascii_probe")
            _msg = ""
        except ValueError as exc:
            _msg = str(exc)
    finally:
        if _orig_tpl is None:
            WF.CODE.pop("ascii_probe", None)
        else:
            WF.CODE["ascii_probe"] = _orig_tpl
    check("ctx.code: a non-ASCII chunk is refused before any bridge traffic",
          "must be pure ASCII" in _msg and "ascii_probe" in _msg, _msg[:140])

    # ---- N6: is that .lck held by a live job, or left behind by a death? ----
    # A .lck on disk has two meanings and they need opposite actions.  The
    # judgement reuses FM.classify so a lock left by a memory/licence/driver
    # death is stale here for the same reason it was fatal in N7.
    MEM_LOG = ("Abaqus JOB PlateHoleHex\n"
               "Begin Analysis Input File Processor\n"
               "Abaqus Error: THE REQUESTED MEMORY CANNOT BE ALLOCATED\n"
               "Abaqus/Analysis exited with error(s).\n")
    (tmp / "cleanup_report.json").unlink(missing_ok=True)
    c_live = _mk_n6({"remaining_n": 0, "remaining": []},
                    files={"PlateHoleHex.lck": "lock"})
    hop_live = asyncio.run(WF.node_n6(c_live))
    n_live = " ".join(str(m.get("message") or "") for m in c_live.bus.typed("notice"))
    check("N6: a lock with no death on record means 'still running' -> monitor",
          hop_live.next == "N7" and "submit" not in c_live.calls
          and "可能仍在运行" in n_live, (hop_live.next, c_live.calls, n_live[:120]))

    (tmp / "cleanup_report.json").unlink(missing_ok=True)
    c_stale = _mk_n6({"remaining_n": 0, "remaining": []},
                     files={"PlateHoleHex.lck": "lock",
                            "PlateHoleHex.log": MEM_LOG})
    hop_stale = asyncio.run(WF.node_n6(c_stale))
    n_stale = " ".join(str(m.get("message") or "") for m in c_stale.bus.typed("notice"))
    check("N6: a lock left by a memory death is stale -> clean and resubmit",
          hop_stale.next == "N7" and c_stale.calls == ["cleanup", "submit"]
          and "陈旧锁" in n_stale and "memory" in n_stale,
          (hop_stale.next, c_stale.calls, n_stale[:160]))
    check("N6: ... and the stale lock never becomes a re-solve",
          (c_stale.wf.get("retry") or {}).get("solve", 0) == 0, c_stale.wf.get("retry"))

    # ============== knife 6: re-entry, cwd, and the finished-job guard ======
    # The premise this knife started from -- "re-creating Step-1 raises" -- was
    # measured false.  Abaqus 2020 replaces name-keyed objects silently and
    # appends to SectionAssignment, so re-entry has to be judged on what the
    # model contains, not on whether a call threw.
    STA_COMPLETED = ("                    STEP      INC       ATT  ITRS     TOT TIME\n"
                     "                   1         1         1     3       0.30\n"
                     " THE ANALYSIS HAS COMPLETED SUCCESSFULLY\n")

    def _mk_station(py_result, node):
        c = WF._Ctx({"run_dir": str(tmp)}, None, None, FakeBus(), None, None,
                    copy.deepcopy(policy), None)
        w = st.new_state("run_%s" % node.lower(), "plate", tmp)
        w["task_card"] = plate_card
        w["mesh_report"] = {"status": "PASS", "elements": 7092, "nodes": 36457,
                            "elem_type": plate_card["mesh_plan"]["elem_type"]}
        c.wf = w
        c.node = node
        c.node_cfg = {"on_fail": {"target": "N12"}}
        calls = []

        async def _call(name, args):
            calls.append(name)
            return json.dumps({"ok": True, "return_value": py_result}), True, "ok"

        c.call = _call
        c.calls = calls
        return c

    def _notes(c):
        return " ".join(str(m.get("message") or "") for m in c.bus.typed("notice"))

    # ---- N4a: create once, reuse when ready, rebuild when unrecognisable ---
    c4a_new = _mk_station({"reconcile": "created", "section_assigned": True,
                           "n_section_assignments": 1, "materials": ["Steel"]}, "N4a")
    hop4a_new = asyncio.run(WF.node_n4a(c4a_new))
    # Knife 7: N4a now hands to the pre-mesh pass (N5a), which measures the three
    # levels and hands to N4b.  The chain is N4a -> N5a -> N4b -> N4c -> N5.
    check("N4a: a first visit creates and moves on to the pre-mesh pass",
          hop4a_new.next == "N5a" and "1 条" in _notes(c4a_new),
          (hop4a_new.next, _notes(c4a_new)[:120]))

    c4a_re = _mk_station({"reconcile": "reused", "skipped": True,
                          "section_assigned": True, "n_section_assignments": 1}, "N4a")
    hop4a_re = asyncio.run(WF.node_n4a(c4a_re))
    check("N4a: an already-provisioned model is reused, not rebuilt",
          hop4a_re.next == "N5a" and "未重建" in _notes(c4a_re),
          (hop4a_re.next, _notes(c4a_re)[:120]))
    check("N4a: reuse still records the material on model_ref",
          (c4a_re.wf.get("model_ref") or {}).get("material", {}).get("name") == "steel",
          c4a_re.wf.get("model_ref"))

    c4a_bad = _mk_station({"reconcile": "rebuild_required", "section_assigned": False,
                           "n_section_assignments": 3,
                           "why": "part carries 3 section assignment(s)"}, "N4a")
    hop4a_bad = asyncio.run(WF.node_n4a(c4a_bad))
    check("N4a: a model we cannot recognise goes back to N3 instead of being patched",
          hop4a_bad.next == "N3" and c4a_bad.wf["retry"].get("rebuild") == 1,
          (hop4a_bad.next, c4a_bad.wf.get("retry")))
    check("N4a: ... and says so, so the rebuild is visible in the transcript",
          "不是本工程能造出的状态" in _notes(c4a_bad), _notes(c4a_bad)[:140])
    check("N4a: ... and never records a material it did not write",
          "material" not in ((c4a_bad.wf.get("model_ref") or {}).keys()),
          c4a_bad.wf.get("model_ref"))

    c4a_bad2 = _mk_station({"reconcile": "rebuild_required", "section_assigned": False,
                            "n_section_assignments": 3, "why": "x"}, "N4a")
    c4a_bad2.wf["retry"]["rebuild"] = 1          # the cap is 1 (policy retry_caps)
    hop4a_bad2 = asyncio.run(WF.node_n4a(c4a_bad2))
    check("N4a: a second rebuild request is refused (no N3<->N4a loop)",
          hop4a_bad2.next == "N12", hop4a_bad2.next)

    c4a_miss = _mk_station({"reconcile": "created"}, "N4a")
    hop4a_miss = asyncio.run(WF.node_n4a(c4a_miss))
    check("N4a: a readback without section_assigned still fails",
          hop4a_miss.next == "N12", hop4a_miss.next)

    # ---- N5a (knife 12b): levels aimed at element counts, not seed ratios ---
    # The station's kernel is stubbed at the CHUNK level: the rendered code
    # carries `seedPart(size=<seed>)`, so the fake can answer a count for
    # whatever seed was actually rendered.  That is the only way to test the
    # search loop without CAE -- and it also proves the seed reaches the chunk.
    def _mk_n5a(counts_at):
        c = WF._Ctx({"run_dir": str(tmp)}, None, None, FakeBus(), None, None,
                    copy.deepcopy(policy), None)
        w = st.new_state("run_n5a_12b", "plate", tmp)
        w["task_card"] = plate_card
        c.wf = w
        c.node = "N5a"
        c.node_cfg = {"on_fail": {"target": "N12"}}
        seen = []

        async def _call(name, args):
            code = str((args or {}).get("code") or "")
            got = re.search(r"seedPart\(size=([0-9.eE+-]+)", code)
            seed = float(got.group(1)) if got else 0.0
            n = counts_at(seed)
            seen.append((seed, n))
            return (json.dumps({"ok": True, "return_value":
                                {"elements": n, "nodes": int(n * 1.3),
                                 "elem_type": "C3D20R", "arc_edges_seeded": 1}}),
                    True, "ok")

        c.call = _call
        c.seen = seen
        return c

    def _cal_counts(seed):
        # the calibration board, exactly as measured (3.90->3834, 3.95../4.00->3549)
        if seed >= 3.95:
            return 3549
        if seed >= 2.90:
            return 7092
        return 15996

    c5a = _mk_n5a(_cal_counts)
    hop5a = asyncio.run(WF.node_n5a(c5a))
    check("N5a: the calibration board is measured and handed to N4b",
          hop5a.next == "N4b" and len(c5a.seen) == 3, (hop5a.next, c5a.seen))
    rows = (c5a.wf.get("study") or {}).get("rows") or {}
    check("N5a: the calibration board costs ZERO probe meshes (3 levels, 3 meshes)",
          len(c5a.seen) == 3, c5a.seen)
    check("N5a: no level was re-aimed on the calibration board",
          all("seed_factor" not in (rows.get(t) or {}) for t in ("M1", "M2", "M3")),
          {t: (rows.get(t) or {}).get("seed_factor") for t in ("M1", "M2", "M3")})
    check("N5a: M2 still renders seed 3.0 mm / arc 0.8 mm",
          rows["M2"]["seed"] == 3.0 and rows["M2"]["seed_arc"] == 0.8, rows["M2"])
    check("N5a: M1 still renders the declared 3.95 / 1.0533",
          abs(rows["M1"]["seed"] - 3.95) < 1e-9, rows["M1"]["seed"])

    # the 350x300 d=30 board from Run_150124: same multipliers, drifted ratios
    drift_pts = [(2.38, 27488.0), (3.0, 12774.0), (3.95, 7410.0)]

    def _drift_counts(seed):
        pts = drift_pts
        if seed <= pts[0][0]:
            lo, hi = pts[0], pts[1]
        elif seed >= pts[-1][0]:
            lo, hi = pts[-2], pts[-1]
        else:
            lo, hi = pts[0], pts[1]
            for i in range(len(pts) - 1):
                if pts[i][0] <= seed <= pts[i + 1][0]:
                    lo, hi = pts[i], pts[i + 1]
                    break
        t = ((math.log(seed) - math.log(lo[0]))
             / (math.log(hi[0]) - math.log(lo[0])))
        return int(round(math.exp(math.log(lo[1]) + t * (math.log(hi[1]) - math.log(lo[1])))))

    c5b = _mk_n5a(_drift_counts)
    hop5b = asyncio.run(WF.node_n5a(c5b))
    rows_b = (c5b.wf.get("study") or {}).get("rows") or {}
    check("N5a: a drifted board still hands to N4b", hop5b.next == "N4b", hop5b.next)
    check("N5a: a drifted board is probed, but within the declared budget",
          3 < len(c5b.seen) <= 3 + 2 * 4, len(c5b.seen))
    check("N5a: the anchor level never moves",
          "seed_factor" not in (rows_b.get("M2") or {})
          and abs(rows_b["M2"]["seed"] - 3.0) < 1e-12, rows_b.get("M2"))
    check("N5a: the seed recorded for a re-aimed level is one that was rendered",
          any(abs(s - rows_b["M1"]["seed"]) < 1e-9 for s, _n in c5b.seen),
          (rows_b["M1"].get("seed"), [s for s, _n in c5b.seen]))
    n1b, n3b = rows_b["M1"]["elements"], rows_b["M3"]["elements"]
    rb1 = (12774.0 / n1b) ** 0.5
    rb2 = (n3b / 12774.0) ** 0.5
    check("N5a: the resolved levels fit inside the 10% ratio check",
          abs(rb1 - rb2) / max(rb1, rb2) < 0.10, (rb1, rb2, n1b, n3b))

    # a board where the target sits between two steps: honest miss, printed
    def _gap_counts(seed):
        if seed >= 3.90:
            return 3834 if seed < 3.99 else 3549
        if seed >= 2.90:
            return 7378          # puts M1's target midway between the steps
        return 16000

    c5c = _mk_n5a(_gap_counts)
    asyncio.run(WF.node_n5a(c5c))
    notes_c = " ".join(str(m.get("message") or "") for m in c5c.bus.typed("notice"))
    check("N5a: a level that cannot hit its target is reported, never silently kept",
          "未命中" in notes_c or "档位已重解" in notes_c, notes_c[:200])
    rows_c = (c5c.wf.get("study") or {}).get("rows") or {}
    check("N5a: ... and the miss is recorded as a field, not only as prose",
          rows_c["M1"].get("count_hit") is False, rows_c["M1"])

    # ---- N5a round 2a: coarse level hits a cliff -> BEND THE COARSE SIDE ----
    # Staircase transcribed from the REAL run that motivated knife 12b
    # (runs/2026-10-29_knife12b/R_drift350x300): seed 3.95 -> 7,410 elements but
    # seed 4.02 -> 4,736, i.e. M1's target (6,392) sits in a 36% cliff no seed can
    # reach.  Knife 12b refused to align by cutting M3 (28,152 -> 22,021) and the
    # study stayed at NOT_ENOUGH.  Knife 13 keeps M3 and moves M1 instead
    # (7,410 -> 4,736): r=1.642/1.485, 9.6% spread, finest level untouched.  This
    # is the case the whole knife exists for, so it is asserted in both
    # directions -- the move happens AND the finest level does not.
    CLIFF = [(2.37, 28152), (2.45, 27488), (2.60, 24000), (2.75, 22000),
             (2.95, 16000), (3.02, 12774), (3.95, 7410), (4.02, 4736)]

    def _cliff_counts(seed):
        for bound, n in CLIFF:
            if seed <= bound:
                return n
        return 4510

    c5d = _mk_n5a(_cliff_counts)
    asyncio.run(WF.node_n5a(c5d))
    rd = (c5d.wf.get("study") or {}).get("rows") or {}
    notes_d = " ".join(str(m.get("message") or "") for m in c5d.bus.typed("notice"))
    check("N5a r2a: the stuck coarse level is reported as stuck, not silently kept",
          rd["M1"].get("count_hit") is False and "断崖" in notes_d, notes_d[-300:])
    check("N5a r2a: the finest level is NOT moved to satisfy the ratio check",
          rd["M3"].get("round") == 1 and rd["M3"]["elements"] == 28152,
          (rd["M3"].get("round"), rd["M3"].get("elements")))
    check("N5a r2a: the coarse level is re-aimed at the ratio the finest pair defines",
          rd["M1"].get("round") == 2 and rd["M1"]["elements"] == 4736
          and rd["M1"].get("target_elements") == 5796,
          (rd["M1"].get("round"), rd["M1"].get("elements"),
           rd["M1"].get("target_elements")))
    check("N5a r2a: the move is announced as bending the coarse side",
          "粗档迁就最细档" in notes_d and "M3 从 28152 减到" not in notes_d,
          [ln for ln in notes_d.split("[N5a]") if "断崖" in ln])
    note = (c5d.wf.get("study") or {}).get("level_targets_note") or {}
    check("N5a r2a: the move is a recorded fact, not only a log line",
          note.get("moved") == "M1" and note.get("from") == 7410
          and note.get("to") == 4736 and note.get("declined") is None, note)
    check("N5a r2a: the move lands inside the 10% gate",
          isinstance(note.get("spread"), float) and note["spread"] <= 0.10, note)
    check("N5a r2a: the anchor still never moves",
          "seed_factor" not in (rd.get("M2") or {}) and abs(rd["M2"]["seed"] - 3.0) < 1e-12,
          rd.get("M2"))

    # ---- knife 12b, third pass: the decision has to reach the ARTIFACT -------
    # First real run of the refusal (R_decline, 2026-10-29) announced it on
    # stderr and wrote nothing: mesh_study.json showed `count_hit: false` with no
    # explanation and a policy block that read as if the search had succeeded.
    # A decision that lives only in a scrolled-away log is not a record.
    def _study_out(ctx):
        WF._write_mesh_study(ctx)
        with open(str(ctx.run_dir / "mesh_study.json")) as fh:
            return json.load(fh)

    out_cal = _study_out(c5a)
    check("N5a: the calibration board keeps the key its baseline has",
          all("expected_elements" in r and "calibration_elements" not in r
              for r in out_cal.get("levels") or []),
          [(r.get("tag"), sorted(k for k in r if k.endswith("elements")))
           for r in out_cal.get("levels") or []])

    out_d = _study_out(c5d)
    lt = out_d.get("level_targets") or {}
    check("N5a r2a: the move survives into mesh_study.json",
          (lt.get("note") or {}).get("moved") == "M1"
          and (lt.get("note") or {}).get("from") == 7410
          and (lt.get("note") or {}).get("to") == 4736, lt.get("note"))
    check("N5a r2a: the artifact records the spread the move produced",
          isinstance(lt.get("ratio_spread"), float) and lt["ratio_spread"] <= 0.10,
          lt.get("ratio_spread"))
    check("N5a: off the calibration board the prior count is labelled as such",
          [(r.get("tag"), r.get("calibration_elements")) for r in out_d.get("levels") or []]
          == [("M1", 3549), ("M2", 7092), ("M3", 15996)]
          and all("expected_elements" not in r for r in out_d.get("levels") or []),
          [(r.get("tag"), r.get("calibration_elements")) for r in out_d.get("levels") or []])

    rep_d = "\n".join(WF._report_lines(c5d.wf))
    check("N5a r2a: the report says which side moved and that the finest did not",
          "档位取舍" in rep_d and "只动粗档" in rep_d
          and "7410" in rep_d and "4736" in rep_d and "减到" not in rep_d, rep_d[-400:])
    rep_cal = "\n".join(WF._report_lines(c5a.wf))
    check("N5a: the calibration board's report has no refusal line to explain",
          "档位取舍" not in rep_cal, [ln for ln in rep_cal.splitlines() if "档位" in ln])

    # ---- N5a round 2b: the finest pair itself is too close -> say so --------
    # M3 lands at 18,000 against a 28,812 target (nobody can reach it: the next
    # step up is 35,000), so r2 = 1.187 against r1 = 1.414 -- 16% apart.  The old
    # rule "fixed" this by refining M1 to 9,066, which does make the two ratios
    # agree, at r = 1.187 for BOTH steps.  That is the regime knife 12b already
    # measured as unusable: dropping M3 to 21,384 gave a 1.8% spread and an order
    # of 4.25, because two steps 19% apart cannot separate discretisation error
    # from noise.  So a small spread is not a goal in itself.  When the finest
    # pair is that close, aligning the third level buys a number, not an answer --
    # knife 13 refuses by name instead, and moves nothing.
    FINE = [(2.40, 18000), (2.90, 35000), (3.02, 12774), (3.55, 11500),
            (3.75, 9066), (4.05, 6392)]

    def _fine_counts(seed):
        for bound, n in FINE:
            if seed <= bound:
                return n
        return 5000

    c5e = _mk_n5a(_fine_counts)
    asyncio.run(WF.node_n5a(c5e))
    re_ = (c5e.wf.get("study") or {}).get("rows") or {}
    notes_e = " ".join(str(m.get("message") or "") for m in c5e.bus.typed("notice"))
    note_e = (c5e.wf.get("study") or {}).get("level_targets_note") or {}
    check("N5a r2b: a finest pair that is too close is refused by name",
          note_e.get("declined") == "r_too_close" and note_e.get("r2") is not None, note_e)
    check("N5a r2b: nothing is moved when the finest pair is too close",
          re_["M1"].get("round") == 1 and re_["M1"]["elements"] == 6392
          and "seed_factor" not in re_["M1"],
          (re_["M1"].get("round"), re_["M1"].get("elements")))
    check("N5a r2b: the finest level keeps exactly what it produced",
          re_["M3"].get("round") == 1 and re_["M3"]["elements"] == 18000,
          (re_["M3"].get("round"), re_["M3"].get("elements")))
    check("N5a r2b: the refusal names the noise limit, not a resolution trade",
          "可用下限" in notes_e, [ln for ln in notes_e.split("[N5a]") if "下限" in ln])
    rep_e = "\n".join(WF._report_lines(c5e.wf))
    check("N5a r2b: the refusal reaches the report with its reason",
          "档位取舍" in rep_e and "可用下限" in rep_e,
          [ln for ln in rep_e.splitlines() if "档位" in ln])

    # ---- N4c: bc_summary comes from the kernel, not from a literal ---------
    c4c = _mk_station({"reconcile": "rebuilt",
                       "steps": ["Initial", "Step-1"],
                       "bcs": ["BC-A", "BC-B"], "loads": ["LOAD-X"]}, "N4c")
    hop4c = asyncio.run(WF.node_n4c(c4c))
    bc = c4c.wf.get("bc_summary") or {}
    check("N4c: the summary is what the kernel reports, names and all",
          bc.get("bc") == "BC-A, BC-B" and bc.get("load") == "LOAD-X"
          and bc.get("step") == "Step-1", bc)
    check("N4c: the summary carries the task's own units",
          bc.get("units") == (plate_card.get("params") or {}).get("units")
          or bc.get("units") == "mm / N / MPa", bc.get("units"))
    check("N4c: the summary says where it came from",
          "kernel" in str(bc.get("source") or ""), bc.get("source"))
    n4c_src = inspect.getsource(WF.node_n4c)
    # The docstring quotes the old strings on purpose (that is the receipt), so
    # the assertion is about the record being BUILT from them, not about them
    # appearing anywhere in the file.
    check("N4c: no cube-shaped literal is assigned into bc_summary",
          '"bc": "BC-Fixed' not in n4c_src
          and '"load": "Load-TopPressure' not in n4c_src
          and '"units": "SI' not in n4c_src, n4c_src[:80])
    check("N4c: an unrecognisable model goes back to N3, not into a solve",
          asyncio.run(WF.node_n4c(_mk_station(
              {"reconcile": "rebuild_required", "why": "foreign load: ['P']"},
              "N4c"))).next == "N3")
    check("N4c: a readback missing the step still fails",
          asyncio.run(WF.node_n4c(_mk_station(
              {"reconcile": "rebuilt", "steps": ["Initial"], "bcs": ["BC-A"],
               "loads": ["LOAD-X"]}, "N4c"))).next == "N12")

    # ---- N6: a job that already finished is not a job to re-submit --------
    # Measured hole (RED_n4a): .lck gone, .sta COMPLETED, and N6 still wiped
    # the directory and submitted again -- so a resume either burned a solve or
    # replaced a finished ODB.  The classifier decides, narrowed to kind=="ok".
    (tmp / "cleanup_report.json").unlink(missing_ok=True)
    c_done = _mk_n6({"remaining_n": 0, "remaining": []},
                    files={"PlateHoleHex.sta": STA_COMPLETED})
    hop_done = asyncio.run(WF.node_n6(c_done))
    n_done = " ".join(str(m.get("message") or "") for m in c_done.bus.typed("notice"))
    check("N6: a COMPLETED .sta with no lock hands over to monitoring",
          hop_done.next == "N7" and c_done.calls == [], (hop_done.next, c_done.calls))
    check("N6: ... and the directory is left exactly as it was",
          "不清理" in n_done and "已完工" in n_done, n_done[:160])

    (tmp / "cleanup_report.json").unlink(missing_ok=True)
    c_done_bad = _mk_n6({"remaining_n": 0, "remaining": []},
                        files={"PlateHoleHex.sta": STA_COMPLETED,
                               "PlateHoleHex.log": ("Abaqus JOB PlateHoleHex\n"
                                                    "Abaqus Error: Abaqus/Standard "
                                                    "Analysis exited with an error\n")})
    check("N6: a driver error vetoes the handover (classifier, not a filename)",
          asyncio.run(WF.node_n6(c_done_bad)).next == "N7"
          and c_done_bad.calls == ["cleanup", "submit"], c_done_bad.calls)

    (tmp / "cleanup_report.json").unlink(missing_ok=True)
    c_running = _mk_n6({"remaining_n": 0, "remaining": []},
                       files={"PlateHoleHex.sta": ("  STEP  INC  ATT  ITRS\n"
                                                   "     1    1    1     3\n")})
    check("N6: an .sta that has not completed is still a job to submit",
          asyncio.run(WF.node_n6(c_running)).next == "N7"
          and c_running.calls == ["cleanup", "submit"], c_running.calls)

    check("N6: no .sta at all is the ordinary first-submit path",
          asyncio.run(WF.node_n6(_mk_n6({"remaining_n": 0, "remaining": []}))).next
          == "N7")

    # ---- N6 on a level loop: a lock is not the same thing as a solver ------
    # Measured 2026-10-28 on the real plate run: M1 COMPLETED, N9a settled in
    # 0.9 s, N5b came back into N6, and M1's .lck was still on disk because
    # Abaqus deletes the lock during teardown, after the .sta's completion line.
    # The first version of this gate read the lock alone and stopped a clean
    # three-level run with rc=5 "needs a human".  The discriminator is the other
    # level's own .sta -- a live solver truncates it at submit.
    _lvl_study = {"tags": ["M1", "M2", "M3"], "index": 1, "phase": "mesh",
                  "reference": "M2", "rows": {}, "verdict": None}
    _lvl_files = {"PlateHoleHex_M1.lck": "lock left by a finished job",
                  "PlateHoleHex_M1.sta": STA_COMPLETED}
    c_lk = _mk_n6({"remaining_n": 0, "remaining": []}, files=_lvl_files,
                  study=_lvl_study, flags={"hitl_B": "approve"},
                  lock_clears=True, lock_wait=2)
    hop_lk = asyncio.run(WF.node_n6(c_lk))
    n_lk = " ".join(str(m.get("message") or "") for m in c_lk.bus.typed("notice"))
    check("N6: a lock left by a FINISHED level does not stop the next level",
          hop_lk.next == "N7" and hop_lk.rc is None, (hop_lk.next, hop_lk.rc))
    check("N6: ... the leftover is named in the transcript, not swallowed",
          "收尾遗留" in n_lk and "已释放" in n_lk, n_lk[-200:])
    # Same lock, but the other level's .sta never reached a terminal state: that
    # IS a solver still writing (or one that outlived the agent), and two jobs in
    # one directory corrupt each other.
    c_lk2 = _mk_n6({"remaining_n": 0, "remaining": []},
                   files={"PlateHoleHex_M1.lck": "lock",
                          "PlateHoleHex_M1.sta": "  STEP 1  INCREMENT 3"},
                   study=_lvl_study, flags={"hitl_B": "approve"}, lock_wait=0)
    hop_lk2 = asyncio.run(WF.node_n6(c_lk2))
    n_lk2 = " ".join(str(m.get("message") or "") for m in c_lk2.bus.typed("notice"))
    check("N6: a lock whose level is NOT terminal still stops the submit",
          hop_lk2.next == "N12" and c_lk2.calls == [], (hop_lk2.next, c_lk2.calls))
    check("N6: ... and says which level is holding the directory",
          "M1" in n_lk2 and "不并发提交" in n_lk2, n_lk2[-200:])

    # ---- a stop between kernel commands, not only between stations --------
    # Safe only because the stations became re-entrant in the same knife: an
    # interrupt can leave half a station's work in the model.
    c_cancel = WF._Ctx({"run_dir": str(tmp)}, None, None, FakeBus(),
                       st.new_state("run_cancel", "plate", tmp), None,
                       copy.deepcopy(policy), None)
    c_cancel.node = "N4c"
    c_cancel.cancel_check = lambda: True
    raised = False
    try:
        asyncio.run(c_cancel.call("run_python", {"code": "result = 1"}))
    except asyncio.CancelledError:
        raised = True
    check("cancel: a stopped run does not issue the next kernel command",
          raised and c_cancel.wf.get("step") == 0, c_cancel.wf.get("step"))

    # ---- the cwd pin (single point for fresh runs AND resumes) -----------
    # set_workdir used to live inside N3, so a resume after N3 kept solving in
    # the PREVIOUS run's directory (measured: RED_n4a wrote into n3/).  What
    # matters is the readback, not the tool's own success flag.
    class _CwdCtx(object):
        def __init__(self, run_dir, reply, ok=True):
            self.cfg = {"run_dir": run_dir}
            self.bus = FakeBus()
            self.node = "N4a"
            self._reply, self._ok = reply, ok
            self.calls = []

        @property
        def run_dir(self):
            from pathlib import Path as _P
            return _P(self.cfg["run_dir"])

        async def call(self, name, args):
            self.calls.append((name, dict(args)))
            text = self._reply if isinstance(self._reply, str) else json.dumps(self._reply)
            return text, self._ok, "ok" if self._ok else "ERROR"

    c_cwd = _CwdCtx(tmp, {"success": True, "previous": "D:/other",
                          "current": str(tmp).replace("\\", "/")})
    rc_cwd = asyncio.run(WF._pin_workdir(c_cwd))
    n_cwd = " ".join(str(m.get("message") or "") for m in c_cwd.bus.typed("notice"))
    check("cwd: the run dir is pinned and the change is announced",
          rc_cwd is None and c_cwd.calls and c_cwd.calls[0][0] == "set_workdir"
          and "切到" in n_cwd, (rc_cwd, c_cwd.calls, n_cwd[:120]))
    check("cwd: the call id is self-describing, not borrowed from a station",
          True if c_cwd.node == "N4a" else False, c_cwd.node)

    c_same = _CwdCtx(tmp, {"success": True, "previous": str(tmp).replace("\\", "/"),
                           "current": str(tmp).replace("\\", "/")})
    check("cwd: already correct -> silent, no notice spam",
          asyncio.run(WF._pin_workdir(c_same)) is None
          and not c_same.bus.typed("notice"))

    c_bad = _CwdCtx(tmp, {"success": True, "previous": "D:/other",
                          "current": "D:/somewhere/else"})
    rc_bad = asyncio.run(WF._pin_workdir(c_bad))
    check("cwd: a readback that disagrees wins over the success flag",
          rc_bad == 2 and c_bad.bus.typed("error"), (rc_bad, c_bad.bus.events[-1:]))

    # ---- the chunks themselves (structure the kernel will rely on) --------
    _k6_keys = ("material", "plate_hole_hex.material", "bc", "plate_hole_hex.bc")
    _rung2 = {"INITIAL_INC": "0.05", "MIN_INC": "1e-08", "STABILIZE": "True",
              "STAB_MAG": "0.0002", "CRIT_SPEC": repr({"aspect_ratio": 5.0})}
    _k6_bad = []
    for _k in _k6_keys:
        src = WF._fill(WF.CODE[_k], plate_spec, tmp, extra=_rung2)
        try:
            compile(src, _k, "exec")
        except SyntaxError as exc:
            _k6_bad.append("%s: %s" % (_k, exc))
            continue
        if "result" not in src or "reconcile" not in src or src.count("result =") < 2:
            _k6_bad.append("%s: missing reconcile/one-result-per-branch" % _k)
    check("chunks: all four re-entrant chunks render as valid python",
          not _k6_bad, _k6_bad)
    check("chunks: no chunk ever deletes a sectionAssignment (it kills CAE)",
          all("del part.sectionAssignments" not in v
              and "sectionAssignments.remove" not in v for v in WF.CODE.values()),
          [k for k, v in WF.CODE.items() if "sectionAssignments" in v and "del" in v])
    for _k in ("material", "plate_hole_hex.material"):
        _src = WF.CODE[_k]
        check("chunks: %s only assigns a section when there is none" % _k,
              _src.count("SectionAssignment(") == 1
              and _src.index("if not _keep:") < _src.index("SectionAssignment("))
    for _k in ("bc", "plate_hole_hex.bc"):
        _src = WF.CODE[_k]
        check("chunks: %s deletes its load/BC before rebuilding the step" % _k,
              _src.index("del m.loads[") < _src.index("StaticStep(")
              and _src.index("del m.boundaryConditions[") < _src.index("StaticStep("))

    (tmp / "cleanup_report.json").unlink(missing_ok=True)
    c_dead = _mk_n6({"remaining_n": 0, "remaining": []},
                    files={"PlateHoleHex.lck": "lock",
                           "PlateHoleHex.log": DRV_LOG})
    hop_dead = asyncio.run(WF.node_n6(c_dead))
    check("N6: a lock left by a driver death is stale too",
          hop_dead.next == "N7" and c_dead.calls == ["cleanup", "submit"],
          (hop_dead.next, c_dead.calls))

    (tmp / "cleanup_report.json").unlink(missing_ok=True)
    c_conv = _mk_n6({"remaining_n": 0, "remaining": []},
                    files={"PlateHoleHex.lck": "lock",
                           "PlateHoleHex.msg": " ***NOTE: TIME INCREMENT REQUIRED IS LESS "
                                               "THAN THE MINIMUM\n"})
    hop_conv = asyncio.run(WF.node_n6(c_conv))
    check("N6: a lock that only carries convergence noise is NOT declared stale",
          hop_conv.next == "N7" and "submit" not in c_conv.calls,
          (hop_conv.next, c_conv.calls))

    (tmp / "cleanup_report.json").unlink(missing_ok=True)
    c18 = _mk_n6({"remaining_n": 0, "remaining": [], "skipped": [],
                  "closed_odbs": ["PlateHoleHex"], "cleaned": ["PlateHoleHex.odb"]})
    hop18 = asyncio.run(WF.node_n6(c18))
    job18 = c18.wf.get("job") or {}
    check("N6: a verified cleanup is receipted into the checkpoint",
          hop18.next == "N7" and job18.get("clean_ok") is True
          and job18.get("attempt") == 1 and isinstance(job18.get("submit_ts"), float)
          and c18.calls == ["cleanup", "submit"], (hop18.next, job18, c18.calls))

    cj = WF.CODE["cleanup_job"]
    check("cleanup: releases ODB handles and reads the directory back",
          "session.odbs" in cj and "remaining" in cj and "json.dumps" in cj
          and "print(" not in cj)
    check("cleanup: never reports success unconditionally",
          "'cleaned': True" not in cj and '"cleaned": True' not in cj)

    # ---- calibration band + job description + policy knobs --------------
    check("tol: the cube keeps its historical 1% band",
          abs(WF.build_card(TS.default_spec(), "spec", policy)["criteria"]["tol"]
              - 0.01) < 1e-12)
    saved_cal = dict(TS.PLATE_CALIBRATION)
    try:
        TS.PLATE_CALIBRATION["300x200x10_d20_s3_a0.8"] = {
            "kt_gross": 3.0110533, "u3_min": -2.72138888e-04, "tol": 0.02,
            # Knife 3.6: a calibration without its reference state cannot be
            # scaled to another load, so every entry now carries one.
            "sigma_ref": 10.0, "e_ref": 210.0e9, "nu_ref": 0.30}
        pcard = WF.build_card(TS.plate_default_spec(), "spec", policy)
        ccard = WF.build_card(TS.default_spec(), "spec", policy)
    finally:
        TS.PLATE_CALIBRATION.clear()
        TS.PLATE_CALIBRATION.update(saved_cal)
    check("tol: a plate calibration decides exactness and its own band",
          pcard["criteria"]["exact"] is True
          and abs(pcard["criteria"]["tol"] - 0.02) < 1e-12
          and abs(pcard["criteria"]["expect_kt"] - 3.0110533) < 1e-12,
          pcard["criteria"])
    check("tol: the cube is untouched by the plate entry",
          ccard["criteria"]["exact"] is True
          and abs(ccard["criteria"]["tol"] - 0.01) < 1e-12, ccard["criteria"])

    # ---- knife 3.6: unit response (sigma / E scaling, nu degrades) -------
    _ref = TS.PLATE_CALIBRATION["300x200x10_d20_s3_a0.8"]
    _d_base = TS.derive(TS.plate_default_spec())
    check("unit-response: at the reference state nothing is scaled",
          _d_base["scaled_by"]["product"] == 1.0
          and _d_base["expect_u3"] == _ref["u3_min"]
          and _d_base["expect_kt"] == _ref["kt_gross"], _d_base["scaled_by"])
    _s11 = TS.plate_default_spec()
    _s11["sigma"] = 11.0
    _d11 = TS.derive(_s11)
    check("unit-response: sigma=11 scales U3 by 1.1 and leaves KT alone",
          abs(_d11["expect_u3"] - _ref["u3_min"] * 1.1) < 1e-18
          and _d11["expect_kt"] == _ref["kt_gross"]
          and abs(_d11["scaled_by"]["sigma_ratio"] - 1.1) < 1e-15, _d11["scaled_by"])
    _soft = TS.plate_default_spec()
    _soft["material"] = {"name": "soft-steel", "E": 105.0e9, "nu": 0.30,
                         "rho": 7850.0}
    _d_soft = TS.derive(_soft)
    check("unit-response: halving E doubles U3 and still leaves KT alone",
          abs(_d_soft["expect_u3"] / _ref["u3_min"] - 2.0) < 1e-12
          and _d_soft["expect_kt"] == _ref["kt_gross"]
          and abs(_d_soft["scaled_by"]["e_ratio"] - 2.0) < 1e-12,
          _d_soft["scaled_by"])
    _alu = TS.plate_default_spec()
    _alu["material"] = {"name": "aluminum", "E": 70.0e9, "nu": 0.33, "rho": 2700.0}
    _d_alu = TS.derive(_alu)
    check("unit-response: an unmeasured nu degrades instead of guessing a scale",
          _d_alu["criteria_exact"] is False and _d_alu["expect_u3"] is None
          and "nu=0.33" in _d_alu["criteria_reason"], _d_alu["criteria_reason"])
    import verification as _V
    check("ladder: L3 reports WHY the criteria degraded, not a generic string",
          "nu=0.33" in str(_V.l3_status(False, None, ["analytical", "literature"],
                                        True,
                                        degraded_reason=_d_alu["criteria_reason"]
                                        ).get("reason")))
    _saved_cal = dict(TS.PLATE_CALIBRATION)
    try:
        # A hand-written entry with the two numbers but no reference state.
        TS.PLATE_CALIBRATION["300x200x10_d20_s3_a0.8"] = {
            "kt_gross": 3.0110533, "u3_min": -2.72138888e-04}
        _d_legacy = TS.derive(TS.plate_default_spec())
    finally:
        TS.PLATE_CALIBRATION.clear()
        TS.PLATE_CALIBRATION.update(_saved_cal)
    check("unit-response: an entry without a reference state degrades, never raises",
          _d_legacy["criteria_exact"] is False
          and _d_legacy["criteria_degraded_kind"] == "no_reference_state"
          and "参考态" in _d_legacy["criteria_reason"],
          (_d_legacy["criteria_degraded_kind"], _d_legacy["criteria_reason"]))
    check("unit-response: the frozen card carries the scaling, not just the number",
          abs(WF.build_card(_s11, "spec", policy)["criteria"]["scaled_by"]["product"]
              - 1.1) < 1e-15)

    # ---- knife 3.6: the third-party anchor must be recomputable ----------
    _tp = TS.PLATE_CALIBRATION["300x200x10_d20_s3_a0.8"]["provenance"]["third_party"]
    _rr = 20.0 / 200.0
    _anchor = ((3.000 - 3.140 * _rr + 3.667 * _rr ** 2 - 1.527 * _rr ** 3)
               / (1.0 - _rr))
    check("anchor: the stored Howland value recomputes from the stored formula",
          abs(_anchor - _tp["expected_value"]) < 1e-9
          and _tp["kind"] == "literature" and _tp["pending"] is False,
          (round(_anchor, 10), _tp.get("expected_value")))
    check("anchor: the criteria reference lands inside the anchor band",
          abs(_ref["kt_gross"] - _anchor) / _anchor <= _tp["band"],
          abs(_ref["kt_gross"] - _anchor) / _anchor)
    check("anchor: the band reflects the fit accuracy, not a runaway",
          0.01 <= _tp["band"] <= 0.05, _tp["band"])

    # ---- knife 3.6: the fingerprint must not claim more than it knows ----
    check("git: a clean tree reports a bare hash",
          WF._git_describe("abc1234", 0) == "abc1234")
    check("git: a dirty tree says so, because HEAD is then a lie",
          WF._git_describe("abc1234", 3) == "abc1234+dirty(3)")
    check("desc: the cube keeps its historical job description",
          "description='CubeAgent: 1 m steel cube, 10 MPa top pressure'"
          in c_cube.code("submit"), c_cube.code("submit")[:160])
    check("desc: the plate job describes itself, not a cube",
          "PlateHoleHex: 300x200x10 mm steel plate" in c_jn.code("submit")
          and "cube" not in c_jn.code("submit"), c_jn.code("submit")[:160])
    mem_mb = int(policy.get("job_memory_mb") or 0)
    want_mem = "memory=%d, memoryUnits=MEGA_BYTES" % mem_mb
    check("mem: the submit asks for absolute memory, never a % of the machine",
          mem_mb > 0 and want_mem in c_cube.code("submit")
          and want_mem in c_jn.code("submit"),
          (mem_mb, c_cube.code("submit")[-120:]))
    poll_pol = policy.get("poll") or {}
    check("policy: N7 sampling knobs live in policy, not code",
          all(k in poll_pol for k in ("log_poll_tail", "startup_grace_s", "log_every_n"))
          and float(poll_pol["startup_grace_s"]) < float(poll_pol["timeout_s"]), poll_pol)

    # ---- workflow_only guard is wired into the entrypoint (source level) --
    ca_src = _read(HERE / "cae_agent.py")
    check("wiring: loop engine refuses workflow_only packages",
          "def workflow_only_refusal" in ca_src
          and "def resolve_engine" in ca_src
          and 'reason = workflow_only_refusal(spec, "loop")' in ca_src)
    engine_idx = ca_src.find("route = resolve_engine(spec, engine")
    wf_idx = ca_src.find("# -------- workflow pre-session: N1/N2 + HITL-A --------")
    check("wiring: the refusal precedes the MCP session (zero CAE side effects)",
          0 < engine_idx < wf_idx, (engine_idx, wf_idx))
    # Knife 7: the field list is generated from agent/capabilities.json, so the
    # SOURCE no longer contains "plate_len" -- assert on the rendered prompt.
    # (Reading the source could only prove the text was typed somewhere; this
    # proves the router actually receives the field.)
    import capabilities as _CAP
    import cae_agent as _CA
    _plate_fields = [f["name"] for f in _CAP.family("plate_hole")["fields"]]
    check("wiring: extract prompt advertises the plate package",
          "plate_hole" in _CA.EXTRACT_SYSTEM_PROMPT
          and "plate_len" in _CA.EXTRACT_SYSTEM_PROMPT,
          _plate_fields)
    check("wiring: extract prompt lists every registered field of every family",
          all(f["name"] in _CA.EXTRACT_SYSTEM_PROMPT
              for fam in _CAP.families().values() for f in fam.get("fields", [])))

    # ================= HITL gate ==========================================
    bus2 = FakeBus()
    dec = asyncio.run(WF.request_hitl({"auto_approve": True}, bus2, policy, "A", {"k": 1}))
    check("hitl: auto-approve", dec["decision"] == "approve" and dec["by"] == "auto", dec)
    req, res = bus2.typed("hitl.request"), bus2.typed("hitl.resolved")
    check("hitl: request/resolved paired",
          len(req) == 1 and len(res) == 1 and req[0]["token"] == res[0]["token"]
          and req[0]["options"] == ["approve", "revise", "abort"]
          and res[0]["decision"] == "approve", (req, res))

    seen = []

    async def hook_ok(**kw):
        seen.append(kw)
        return "approve"

    bus3 = FakeBus()
    dec = asyncio.run(WF.request_hitl({"confirm_hook": hook_ok}, bus3, policy, "A",
                                      {"card": 1}))
    check("hitl: hook approve + payload passthrough",
          dec["decision"] == "approve" and dec["by"] == "user" and bool(seen)
          and seen[0]["point"] == "A" and seen[0]["title"] == "任务卡确认"
          and seen[0]["payload"] == {"card": 1}, (dec, seen))

    async def hook_revise(**kw):
        return {"decision": "revise", "comment": "kai 2m"}

    bus_rv = FakeBus()
    dec = asyncio.run(WF.request_hitl({"confirm_hook": hook_revise}, bus_rv, policy,
                                      "B", {}))
    check("hitl: revise -> default target N3",
          dec["decision"] == "revise" and dec["target"] == "N3", dec)
    check("hitl: resolved event carries target + comment",
          bus_rv.typed("hitl.resolved")[0].get("target") == "N3"
          and bus_rv.typed("hitl.resolved")[0].get("comment") == "kai 2m",
          bus_rv.typed("hitl.resolved"))

    async def hook_revise_explicit(**kw):
        return {"decision": "revise", "comment": "widen hole", "target": "N4b"}

    dec = asyncio.run(WF.request_hitl({"confirm_hook": hook_revise_explicit}, FakeBus(),
                                      policy, "B", {}))
    check("hitl: explicit valid target kept (web select box)",
          dec["decision"] == "revise" and dec["target"] == "N4b", dec)

    async def hook_revise_bad(**kw):
        return {"decision": "revise", "comment": "x", "target": "N6"}

    dec = asyncio.run(WF.request_hitl({"confirm_hook": hook_revise_bad}, FakeBus(),
                                      policy, "B", {}))
    check("hitl: invalid target falls back to the first", dec["target"] == "N3", dec)

    async def hook_garbage(**kw):
        return "maybe"

    dec = asyncio.run(WF.request_hitl({"confirm_hook": hook_garbage}, FakeBus(), policy,
                                      "A", {}))
    check("hitl: invalid decision -> safe abort", dec["decision"] == "abort", dec)

    async def hook_boom(**kw):
        raise RuntimeError("kb gone")

    bus4 = FakeBus()
    dec = asyncio.run(WF.request_hitl({"confirm_hook": hook_boom, "auto_approve": True},
                                      bus4, policy, "A", {}))
    check("hitl: hook crash -> auto fallback",
          dec["decision"] == "approve" and dec["by"] == "auto"
          and any("confirm hook failed" in (e.get("message") or "")
                  for e in bus4.typed("notice")), (dec, bus4.typed("notice")))

    bus5 = FakeBus()
    dec = asyncio.run(WF.request_hitl({}, bus5, policy, "C", {}))
    check("hitl: no channel -> safe abort + hint",
          dec["decision"] == "abort" and dec["by"] == "none"
          and any("没有可用的确认通道" in (e.get("message") or "")
                  for e in bus5.typed("notice")), (dec, bus5.typed("notice")))

    # ================= prepare: N1/N2/HITL-A ==============================
    run_dir = tmp / "prep1"
    run_dir.mkdir()
    bus6 = FakeBus()
    wf6 = st.new_state("run_p", "1m cube", run_dir)
    out = asyncio.run(WF.prepare({"run_dir": str(run_dir), "auto_approve": True},
                                 wf6, bus6, spec, "default"))
    check("prepare: approve -> continue",
          out.get("action") == "continue" and wf6["flags"]["hitl_A"] == "approve"
          and wf6["node_next"] == "N3"
          and (wf6["task_card"] or {}).get("task_type") == "cube_compression",
          (out, wf6["flags"]))
    saved = st.load_state(run_dir)
    check("prepare: checkpoint on disk",
          saved["task_card"] is not None and saved["flags"]["hitl_A"] == "approve")
    check("prepare: N1/N2 node events in order",
          [e["node"] for e in bus6.typed("node.enter")] == ["N1", "N2"]
          and [e["node"] for e in bus6.typed("node.exit")] == ["N1", "N2"],
          bus6.typed("node.enter"))

    bus7 = FakeBus()
    wf7 = st.new_state("run_r", "1m cube", run_dir)
    wf7["flags"]["hitl_A"] = "approve"
    out = asyncio.run(WF.prepare({"run_dir": str(run_dir), "auto_approve": True},
                                 wf7, bus7, spec, "default", resumed=True))
    check("prepare: resume skips N1/N2/HITL-A",
          out.get("action") == "continue" and wf7["node"] is None
          and not bus7.typed("node.enter")
          and any("[resume]" in (e.get("message") or "")
                  for e in bus7.typed("notice")), out)

    p2 = copy.deepcopy(policy)
    p2["tasks"] = {}
    bus8 = FakeBus()
    wf8 = st.new_state("run_u", "x", run_dir)
    out = asyncio.run(WF.prepare({"run_dir": str(run_dir), "auto_approve": True},
                                 wf8, bus8, spec, "default", policy=p2))
    check("prepare: unknown task_type -> rc5 via N12",
          out.get("action") == "abort" and out.get("rc") == 5
          and wf8["node_next"] == "N12"
          and any("task_type" in (e.get("message") or "")
                  for e in bus8.typed("notice")), out)

    bus9 = FakeBus()
    wf9 = st.new_state("run_b", "x", run_dir)
    out = asyncio.run(WF.prepare({"run_dir": str(run_dir), "auto_approve": True},
                                 wf9, bus9, badspec, "default"))
    check("prepare: bad card -> rc5",
          out.get("action") == "abort" and out.get("rc") == 5
          and any("任务卡校验失败" in (e.get("message") or "")
                  for e in bus9.typed("notice")), out)

    # Knife 21: the browser's CAD toggle on a task with no imported family used
    # to escape prepare() as a bare KeyError -> "run_agent_once: KeyError(...)"
    # -> rc 9.  Measured 2026-11-10 on a cube with cad:true (probe_cube_cad.py).
    # It is a refusal with a sentence, not a crash.
    _notet = dict(spec)
    _notet["step_file"] = str(run_dir / "solid.step")
    bus10 = FakeBus()
    wf10 = st.new_state("run_nf", "x", run_dir)
    out = asyncio.run(WF.prepare({"run_dir": str(run_dir), "auto_approve": True},
                                 wf10, bus10, _notet, "default"))
    check("prepare: CAD toggle on a task with no tet family refuses with a sentence",
          out.get("action") == "abort" and out.get("rc") == 5
          and wf10["node_next"] == "N12"
          and any("没有配方" in (e.get("message") or "")
                  for e in bus10.typed("notice")), out)
    check("prepare: ... and says which way out (untick, or plate_hole)",
          any("取消勾选" in (e.get("message") or "")
              for e in bus10.typed("notice")), bus10.typed("notice"))

    # ============ knife 9: a sentence written next to Approve =============
    # The defect this guards: on 2026-10-28 the reviewer typed
    # "改成400×100×10" in the box and pressed Approve.  The run recorded an
    # approve, kept the sentence as decoration, built 300x200x10, meshed it at
    # three levels and stopped at the SECOND gate asking to submit it.  A
    # sentence that asks for a change is a change request no matter which
    # button was pressed.
    check("knife9: wants_edit - a size sentence counts",
          WF.wants_edit("改成400×100×10"), )
    check("knife9: wants_edit - the same with spaces and an ASCII x",
          WF.wants_edit("改成 400x100x10"))
    check("knife9: wants_edit - a load without a unit counts",
          WF.wants_edit("压力改成5"))
    check("knife9: wants_edit - a material swap has no digits but is an edit",
          WF.wants_edit("换成铝"))
    check("knife9: wants_edit - a compliment is not an edit",
          not WF.wants_edit("网格看起来挺细，辛苦了"))
    check("knife9: wants_edit - empty / None are not edits",
          not WF.wants_edit("") and not WF.wants_edit(None))

    async def _hook_edit(**kw):
        return {"decision": "approve", "comment": "改成400×100×10", "by": "web"}

    bus_k9a = FakeBus()
    wf_k9a = st.new_state("run_k9a", "1m cube", run_dir)
    out = asyncio.run(WF.prepare({"run_dir": str(run_dir), "confirm_hook": _hook_edit},
                                 wf_k9a, bus_k9a, spec, "default"))
    check("knife9: change request next to approve -> revise + from_approve",
          out.get("action") == "revise" and out.get("from_approve") is True
          and out.get("comment") == "改成400×100×10", out)
    check("knife9: ... and the gate is NOT stamped as approved",
          wf_k9a["flags"]["hitl_A"] is None and wf_k9a["node_next"] != "N3",
          (wf_k9a["flags"], wf_k9a["node_next"]))

    async def _hook_note(**kw):
        return {"decision": "approve", "comment": "网格看起来挺细，辛苦了", "by": "web"}

    bus_k9b = FakeBus()
    wf_k9b = st.new_state("run_k9b", "1m cube", run_dir)
    out = asyncio.run(WF.prepare({"run_dir": str(run_dir), "confirm_hook": _hook_note},
                                 wf_k9b, bus_k9b, spec, "default"))
    check("knife9: a compliment next to approve still approves",
          out.get("action") == "continue" and wf_k9b["flags"]["hitl_A"] == "approve", out)
    check("knife9: ... and the sentence is kept, not dropped",
          len(wf_k9b["notes"]) == 1
          and wf_k9b["notes"][0]["text"] == "网格看起来挺细，辛苦了"
          and wf_k9b["notes"][0]["point"] == "task_card", wf_k9b["notes"])
    check("knife9: ... and the console says it was only recorded",
          any("批注已记录为备注" in (e.get("message") or "")
              for e in bus_k9b.typed("notice")), bus_k9b.typed("notice"))
    check("knife9: notes reach the report, marked as not applied",
          any("人工批注" in l and "未改变" in l
              for l in WF._note_report_lines(wf_k9b)), WF._note_report_lines(wf_k9b))
    check("knife9: no notes -> no empty section in the report",
          WF._note_report_lines(st.new_state("run_k9c", "x", run_dir)) == [])

    # An edited shape lands on a signature nobody calibrated.  Saying "degraded
    # (run-completed only)" is a fact about the software; the reviewer needs the
    # number that moved.  Three inputs, three different sentences.
    _deg = {"degraded_reason": "no plate calibration for this geometry/seed"}
    _p_400_100 = {"plate_len": 400.0, "plate_wid": 100.0, "thick": 10.0,
                  "hole_dia": 20.0, "seed_part": 3.0, "seed_arc": 0.8, "sigma": 10.0}
    _t1 = " ".join(WF._degraded_criteria_lines(_deg, _p_400_100))
    # Knife 11 rewrote the first line ("三档收敛" instead of "网格收敛") and moved
    # the nu/geometry dispatch onto a token.  The intent asserted here is
    # unchanged: the card must say what is STILL checked.
    check("knife9: uncalibrated geometry says what IS still checked",
          "不判数值" in _t1 and "反力自检" in _t1 and "三档收敛" in _t1, _t1)
    check("knife9: ... and names the ratio that moved (d/W 0.10 -> 0.20)",
          "0.10" in _t1 and "0.20" in _t1 and "孔径占板宽" in _t1, _t1)
    _t2 = " ".join(WF._degraded_criteria_lines(_deg, dict(_p_400_100,
                                                          plate_wid=200.0,
                                                          plate_len=400.0)))
    check("knife9: same d/W but a new length -> says the combination was never measured",
          "没有标定过" in _t2 and "0.10" not in _t2, _t2)
    _t3 = " ".join(WF._degraded_criteria_lines(
        {"degraded_reason": "nu=0.33 has no plate calibration (measured at nu=0.3)"},
        _p_400_100))
    check("knife9: an uncalibrated nu says the coefficient was never measured",
          "泊松比" in _t3 and "不猜" in _t3, _t3)

    check("knife9: only the task card accepts an edit",
          (policy.get("hitl") or {}).get("A", {}).get("comment_effect") == "edit"
          and (policy.get("hitl") or {}).get("B", {}).get("comment_effect") == "note"
          and (policy.get("hitl") or {}).get("C", {}).get("comment_effect") == "note",
          {k: v.get("comment_effect") for k, v in (policy.get("hitl") or {}).items()})
    check("knife9: every gate explains its own box to the reviewer",
          all((policy.get("hitl") or {}).get(k, {}).get("comment_hint")
              for k in ("A", "B", "C")),
          {k: bool(v.get("comment_hint")) for k, v in (policy.get("hitl") or {}).items()})

    # HITL-B: the rewind re-runs stations that read the SAME frozen card, so it
    # cannot change a parameter -- without a budget it is an unbounded loop.
    async def _hook_b_revise(**kw):
        return {"decision": "revise", "comment": "改成400×100×10", "target": "N3"}

    bus_k9d = FakeBus()
    wf_k9d = st.new_state("run_k9d", "1m cube", run_dir)
    wf_k9d["task_card"] = {"task_type": "cube_compression", "params": dict(spec)}
    wf_k9d["mesh_report"] = {}
    ctx_b = WF._Ctx({"run_dir": str(run_dir), "confirm_hook": _hook_b_revise},
                    None, None, bus_k9d, wf_k9d, None, policy, None, None)
    hop1 = asyncio.run(WF.node_hitl_b(ctx_b))
    check("knife9: HITL-B rewind is counted", wf_k9d["node_retries"].get("HITL-B") == 1,
          wf_k9d.get("node_retries"))
    check("knife9: HITL-B records the sentence instead of pretending to apply it",
          any(n.get("point") == "pre_submit" for n in wf_k9d["notes"])
          and any("改不了" in (e.get("message") or "")
                  for e in bus_k9d.typed("notice")), (wf_k9d["notes"], bus_k9d.typed("notice")))
    hop2 = asyncio.run(WF.node_hitl_b(ctx_b))
    hop3 = asyncio.run(WF.node_hitl_b(ctx_b))
    check("knife9: HITL-B rewind stops after its budget instead of looping",
          hop1.next == "N3" and hop2.next == "N3" and hop3.rc == 5,
          (hop1.next, hop2.next, hop3.rc))
    check("knife9: ... and says why it stopped",
          any("上限" in (e.get("message") or "") for e in bus_k9d.typed("notice")),
          bus_k9d.typed("notice")[-2:])

    # HITL-B with a plain approve still submits -- the note must not block it.
    async def _hook_b_approve(**kw):
        return {"decision": "approve", "comment": "网格看着还行", "by": "web"}

    bus_k9e = FakeBus()
    wf_k9e = st.new_state("run_k9e", "1m cube", run_dir)
    wf_k9e["task_card"] = {"task_type": "cube_compression", "params": dict(spec)}
    wf_k9e["mesh_report"] = {}
    ctx_e = WF._Ctx({"run_dir": str(run_dir), "confirm_hook": _hook_b_approve},
                    None, None, bus_k9e, wf_k9e, None, policy, None, None)
    hop4 = asyncio.run(WF.node_hitl_b(ctx_e))
    check("knife9: HITL-B approve with a remark still goes to submit",
          hop4.next == "N6" and wf_k9e["flags"]["hitl_B"] == "approve", hop4.next)
    check("knife9: ... and the remark is kept",
          [n["text"] for n in wf_k9e["notes"]] == ["网格看着还行"], wf_k9e["notes"])

    # ================= knife 5: knowledge backflow (display only) ==========
    # The hazard is not "the database returns a wrong number" -- it is "a stored
    # number quietly becomes an INPUT", so every run afterwards agrees with it and
    # the pipeline gets confident and wrong.  So half of these checks are about
    # the write side (what must never be stored) and half are about the read side
    # (what must not move when the base is populated).
    _kb = tmp / "kb"
    _plate = TS.plate_default_spec()

    def _done_wf(**over):
        wf_kb = {"status": "done", "run_id": "run_kb", "run_dir": "D:/x",
                 "task_card": WF.build_card(_plate, "spec", policy),
                 "result_summary": {"status": "PASS",
                                    "raw": {"KT_gross": 3.0110533,
                                            "U3_MIN_mm": -2.7213888e-04}},
                 "mesh_report": {"elements": 7092, "nodes": 36457},
                 "job": {"recipe": {"elem_type": "C3D20R", "seed": 3.0,
                                    "seed_arc": 0.8}},
                 "env": {"host": {"git": "abc1234"}}}
        wf_kb.update(over)
        return wf_kb

    out1 = KB.absorb(_done_wf(), _kb)
    check("kb: a clean run is written, and the block says so",
          out1.get("written") is True and out1.get("count") == 1, out1)
    out2 = KB.absorb(_done_wf(run_id="run_kb_2"), _kb)
    check("kb: the same spec twice is ONE entry with count 2 (idempotent upsert)",
          out2.get("written") is True and out2.get("count") == 2
          and len(json.loads((_kb / KB.INDEX).read_text(encoding="utf-8"))["entries"]) == 1,
          out2)
    check("kb: the jsonl keeps both rows (history is append-only)",
          len((_kb / KB.JSONL).read_text(encoding="utf-8").strip().splitlines()) == 2)
    entry = KB.lookup(_plate, _kb)
    check("kb: lookup finds the aggregate by geometry+material",
          entry and entry.get("count") == 2
          and entry["metrics_span"]["KT_gross"][1] == 3.0110533, entry)
    check("kb: the card hint is a sentence a human reads, and says how many runs",
          any("2 次" in ln for ln in KB.card_lines(entry))
          and any("7092" in ln for ln in KB.card_lines(entry)),
          KB.card_lines(entry))

    # Same picture, different material / different mesh -> different experiments.
    _alu = dict(_plate)
    _alu["material"] = dict(_plate["material"])
    _alu["material"].update(TS.MATERIAL_PRESETS["aluminum"])
    _alu["material"]["name"] = "aluminum"
    check("kb: aluminium is NOT the steel run's history (plate_signature ignores material)",
          KB.lookup(_alu, _kb) is None
          and KB.dedupe_key("plate_hole", "g", "l", KB._material(_plate), {})
              != KB.dedupe_key("plate_hole", "g", "l", KB._material(_alu), {}))
    # The load is its own segment.  The 2026-10-26 acceptance runs are the case:
    # R4 (20 MPa) and R5 (10 MPa) share geometry, material and mesh, KT is equal
    # in both and U3 doubles.  Merged, the entry would publish a U3 range that
    # spans two different questions.
    _heavy = dict(_plate)
    _heavy["sigma"] = 20.0
    check("kb: a heavier load is a different entry, not a wider range",
          KB.lookup(_heavy, _kb) is None
          and KB.build_record(_done_wf(
              task_card=WF.build_card(_heavy, "spec", policy)))[0]["key"]
              != KB.build_record(_done_wf())[0]["key"],
          KB.build_record(_done_wf(
              task_card=WF.build_card(_heavy, "spec", policy)))[0]["load"])
    _coarse = json.loads(json.dumps(_done_wf()))
    _coarse["job"]["recipe"]["seed"] = 5.0
    check("kb: a different mesh is a different entry, not the same range",
          KB.absorb(_coarse, _kb).get("key") != out1.get("key"))

    # What must never be stored.
    sim = _done_wf(simulation={"injected": True, "fault": "memory"})
    check("kb: an injected run is refused (a simulated fault teaches nothing)",
          KB.build_record(sim)[0] is None and "注入" in (KB.build_record(sim)[1] or ""),
          KB.build_record(sim)[1])
    dev = _done_wf(status="deviation")
    check("kb: a deviation run is refused (its numbers are known-wrong)",
          KB.build_record(dev)[0] is None, KB.build_record(dev)[1])
    # The bug this pins: inside N11 ``wf["status"]`` is still empty (it is
    # stamped by _finish AFTER the station chain), so the first real run skipped
    # its own backflow with "状态是 ?" and looked exactly like a disabled hook.
    nostatus = _done_wf()
    nostatus.pop("status")
    check("kb: N11 has no wf['status'] yet, so the verdict must come from elsewhere",
          KB.build_record(nostatus)[0] is not None
          and KB.build_record(nostatus, final_status="deviation")[0] is None,
          (KB.build_record(nostatus)[1], KB.build_record(nostatus,
                                                         final_status="deviation")[1]))
    rec = KB.build_record(_done_wf())[0] or {}
    blob = json.dumps(rec, ensure_ascii=False)
    check("kb: the record stores observations only -- no criteria, no expect, no recipe verdict",
          "criteria" not in blob and "expect" not in blob and "calibration" not in blob,
          sorted(rec.keys()))

    # Best effort: a broken base must never fail a finished run.
    blocked = tmp / "kb_blocked"
    blocked.write_text("not a directory", encoding="utf-8")
    bad = KB.absorb(_done_wf(), blocked)
    check("kb: an unwritable base reports a reason instead of raising",
          bad.get("written") is False and "失败" in (bad.get("reason") or ""), bad)

    # ---- the four "must not be consumed" assertions ----------------------
    card_a = WF.build_card(_plate, "spec", policy)
    saved = KB.default_dir
    try:
        KB.default_dir = lambda: tmp / "kb_empty"      # a base that knows nothing
        card_b = WF.build_card(_plate, "spec", policy)
        lines_empty = KB.card_lines(KB.lookup(_plate, tmp / "kb_empty"))
    finally:
        KB.default_dir = saved
    check("kb: the card is byte-identical with an empty base or a populated one",
          json.dumps(card_a, sort_keys=True, default=str)
          == json.dumps(card_b, sort_keys=True, default=str)
          and lines_empty == [], card_a.get("criteria"))
    l3cfg = ((policy.get("tasks") or {}).get("plate_hole") or {}) \
        .get("verification", {}).get("levels", {}).get("L3", {})
    requires = tuple(l3cfg.get("requires_provenance") or ())
    check("kb: the knowledge base is not an accepted anchor kind",
          "knowledge" not in requires and requires, requires)
    anchor = {"third_party": {"kind": "knowledge", "expected_value": 3.0110533,
                              "band": 0.02, "target_metric": "KT_gross"}}
    check("kb: an anchor labelled 'knowledge' can never earn L3",
          _v_l3(True, anchor, requires, True, measured=3.0110533)["status"] == "failed",
          _v_l3(True, anchor, requires, True, measured=3.0110533))
    # Not a tautology: the point is that the recipe comes from POLICY (and any
    # repair override) and the knowledge base is never consulted.  If a future
    # patch makes the base suggest a seed, this check still passes -- which is why
    # the real guard is the source-level one below.
    check("kb: every mesh preset is declared in policy, never learned from the base",
          all(bool((e or {}).get("mesh_preset"))
              for e in (policy.get("tasks") or {}).values()
              if (e or {}).get("workflow_only")),
          [(k, (e or {}).get("mesh_preset"))
           for k, e in (policy.get("tasks") or {}).items()])
    # The read side, through the real N2 -> HITL-A path: the hint must arrive as
    # a LINE, and the card must be untouched.
    pol_kb = copy.deepcopy(policy)
    pol_kb["knowledge_dir"] = str(_kb)
    bus_kb = FakeBus()
    wf_kb = st.new_state("run_kb_hint", "x", run_dir)
    asyncio.run(WF.prepare({"run_dir": str(run_dir), "auto_approve": True},
                           wf_kb, bus_kb, _plate, "spec", policy=pol_kb))
    req = bus_kb.typed("hitl.request")[0]
    lines = (req.get("payload") or {}).get("lines") or []
    check("kb: the history reaches the reviewer as a card LINE",
          any("历史参考" in ln for ln in lines), lines)
    pol_none = copy.deepcopy(policy)
    pol_none["knowledge_dir"] = str(tmp / "kb_empty")
    bus_none = FakeBus()
    wf_none = st.new_state("run_kb_none", "x", run_dir)
    asyncio.run(WF.prepare({"run_dir": str(run_dir), "auto_approve": True},
                           wf_none, bus_none, _plate, "spec", policy=pol_none))
    req_none = bus_none.typed("hitl.request")[0]
    _c1 = (req.get("payload") or {}).get("card") or {}
    _c2 = (req_none.get("payload") or {}).get("card") or {}
    # The card carries a wall-clock stamp ("created"), so a literal byte compare
    # of two cards built a second apart is a coin flip -- it passed for months by
    # luck and finally flipped on 2026-10-28.  Drop the volatile keys; everything
    # else still has to match byte for byte.
    _VOLATILE = ("created", "updated", "ts")

    def _stable(card):
        return json.dumps(dict((k, v) for k, v in card.items() if k not in _VOLATILE),
                          sort_keys=True, default=str)

    _j1, _j2 = _stable(_c1), _stable(_c2)
    check("kb: with an empty base the card is byte-identical and the lines are not",
          _j1 == _j2
          and not any("历史参考" in ln
                      for ln in ((req_none.get("payload") or {}).get("lines") or [])),
          _j1[:300] if _j1 != _j2 else "hint line leaked into the empty-base payload")

    # ================= knife 3.5: criteria gate + ladder ==================
    import verification as V
    import crosscheck as X

    pol_n9 = copy.deepcopy(policy)
    pol_n9["tasks"]["plate_hole"]["verification"]["levels"]["L4"]["enabled"] = False
    # Pin L2 at a path that does not exist: the rung must cap the chain on
    # missing evidence regardless of which evidence files the repo carries
    # (the checked-in plate evidence made this assertion flip once).
    pol_n9["tasks"]["plate_hole"]["verification"]["levels"]["L2"]["evidence"] = str(
        tmp / "no_such_convergence.json")
    plate_n9 = WF.build_card(TS.plate_default_spec(), "default", pol_n9)
    L1_ROW = {"has_rf": True, "set": "SYM_X", "rf_sum": -10000.000002, "rf_nodes": 128,
              "rf_fallback": False, "max_U_mag": 0.007303, "max_U1": 0.007303,
              "min_U3": -0.000272139}

    def _mk_n9(values, card, l1row, pol=None, study=None, index=None, finest=None):
        c = WF._Ctx({"run_dir": str(tmp)}, None, None, FakeBus(), None, None,
                    copy.deepcopy(pol or pol_n9), None)
        w = st.new_state("run_n9", "plate", tmp)
        w["task_card"] = copy.deepcopy(card)
        w["job"] = {"name": "PlateHoleHex", "outcome": "COMPLETED", "polls": 11,
                    "clean_ok": True, "submit_ts": st.now_iso()}
        if study is not None:
            w["study"] = copy.deepcopy(study)
            if index is not None:
                w["study"]["index"] = index
        if finest is not None:
            w["finest_checks"] = copy.deepcopy(finest)
        c.wf = w
        c.node = "N9"
        c.node_cfg = {"on_fail": {"target": "N12"}}

        async def _call(name, args):
            code = str((args or {}).get("code") or "")
            if "physics_check.json" in code:
                return json.dumps({"ok": True, "return_value": l1row or {}}), True, "ok"
            return json.dumps({"ok": True, "return_value": values}), True, "ok"

        c.call = _call
        return c

    def _clean_tmp(*names):
        for name in names:
            (tmp / name).unlink(missing_ok=True)

    _clean_tmp("result_raw.json", "physics_check.json", "result_summary.json")
    c18 = _mk_n9({"KT_gross": 3.011053467, "U3_MIN_mm": -2.721388882e-04},
                 plate_n9, L1_ROW)
    hop18 = asyncio.run(WF.node_n9(c18))
    rs18 = c18.wf["result_summary"]
    check("N9: a matching run is PASS and keeps going to the report",
          hop18.next == "N10" and hop18.rc is None and hop18.status == "ok"
          and rs18["status"] == "PASS", (hop18.next, hop18.status, rs18["status"]))
    check("N9: the ladder records L0/L1 and caps at the missing convergence evidence",
          rs18["verification"]["level_achieved"] == "L1"
          and rs18["verification"]["chain_broken_at"] == "L2",
          rs18["verification"]["level_achieved"])
    check("N9: result_summary.json lands on disk", (tmp / "result_summary.json").is_file())

    # The other half of the pair: a converging three-level study must move the
    # chain forward, so "caps on missing" cannot be satisfied by a rung that
    # never works.  Since knife 7 the evidence is produced BY THE RUN, not read
    # from a pre-computed file, so the fixture feeds three level rows instead of
    # a JSON file.  The numbers are an exact second-order family: u = 3 + 0.8*h^2
    # on 3102 / 7092 / 15957 elements (h ~ N^-1/2), so p must come out 2.00.
    def _conv_study():
        # u = A + B*h^2 on 3102 / 7092 / 15957 elements (h ~ N^-1/2): an exact
        # second-order family whose three-point extrapolation lands on
        # 3.011053467 -- the plate's measured KT_gross.  Built this way so the
        # test can tell "L3 compared the EXTRAPOLATED value" from "L3 compared
        # whichever level happened to be last": the raw M3 number is 3.01124.
        elems = [3102, 7092, 15957]
        a_kt, b_kt = 3.011053467, 3.0
        vals = [a_kt + b_kt / float(n) for n in elems]
        rows = {}
        for i, (n, v) in enumerate(zip(elems, vals)):
            tag = "M%d" % (i + 1)
            rows[tag] = {"tag": tag, "elements": n, "nodes": n * 5, "ok": True,
                         "reference": tag == "M2",
                         "values": {"KT_gross": v, "U3_MIN_mm": -2.7e-04}}
        return {"tags": ["M1", "M2", "M3"], "index": 1, "phase": "solve",
                "reference": "M2", "rows": rows, "verdict": None}

    _clean_tmp("result_raw.json", "physics_check.json", "result_summary.json",
               "mesh_study.json")
    # The M2 row this station writes must agree with the family the other two
    # rows describe, so the extracted value is the synthetic M2 number -- not the
    # real 3.011053467, which would sit BELOW M3 and read as oscillation.
    c18b = _mk_n9({"KT_gross": 3.011053467 + 3.0 / 7092.0, "U3_MIN_mm": -2.7e-04},
                  plate_n9, L1_ROW, study=_conv_study(), index=1,
                  finest={"l1": V.entry("achieved", note="最细档平衡")})
    hop18b = asyncio.run(WF.node_n9(c18b))
    check("N9: with a study in flight the station banks the row and hands to N9a",
          hop18b.next == "N9a" and c18b.wf["result_summary"] is None,
          (hop18b.next, bool(c18b.wf.get("result_summary"))))
    check("N9: the reference row records its own criteria verdict",
          (c18b.wf["study"]["rows"]["M2"].get("criteria_status") == "PASS"),
          c18b.wf["study"]["rows"]["M2"].get("criteria_status"))
    c18b.wf["study"]["index"] = 3
    hop18c = asyncio.run(WF.node_n9b(c18b))
    vs18b = c18b.wf["result_summary"]["verification"]
    # Knife 3.6: this used to stop at L2 because every reference was a
    # self-calibration.  Now that the plate carries a Howland anchor the same
    # run legitimately reaches L4 -- and L4 is disabled in pol_n9, so a waived
    # level correctly leaves the chain unbroken.
    check("N9b: a converging study carries the chain through L2 to L3",
          vs18b["level_achieved"] == "L3" and vs18b["chain_broken_at"] is None,
          (vs18b["level_achieved"], vs18b["chain_broken_at"]))
    _l3b = (vs18b.get("levels") or {}).get("L3") or {}
    check("N9: that L3 is earned by the anchor, not by a label",
          _l3b.get("status") == "achieved" and _l3b.get("metric") == "KT_gross"
          and 0.0040 < float(_l3b.get("rel") or 0.0) < 0.0042, _l3b)
    check("N9b: L3 says WHICH number it compared",
          _l3b.get("measured_source") == "extrapolated", _l3b.get("measured_source"))

    # The companion case, and the reason the trust floor exists: the SAME card
    # and the SAME anchor, but a family whose order comes out 1.24 -- the plate
    # hole's real measured order on its real counts.  The sequence still decays
    # monotonically, so the run is converging and L2 must say so; what it must
    # NOT do is let an amplified three-point value decide the anchor comparison.
    # L3 therefore quotes the finest row's own number and labels it.
    _lo_elems = [3102, 7092, 15957]
    _lo_target, _lo_inf = 3.011053467, 3.0
    _lo_amp = (_lo_target - _lo_inf) / (_lo_elems[-1] ** -0.6)
    _lo_vals = [_lo_inf + _lo_amp * (n ** -0.6) for n in _lo_elems]

    def _low_order_study():
        rows = {}
        for i, (n, v) in enumerate(zip(_lo_elems, _lo_vals)):
            tag = "M%d" % (i + 1)
            rows[tag] = {"tag": tag, "elements": n, "nodes": n * 5, "ok": True,
                         "reference": tag == "M2",
                         "values": {"KT_gross": v, "U3_MIN_mm": -2.7e-04}}
        return {"tags": ["M1", "M2", "M3"], "index": 1, "phase": "solve",
                "reference": "M2", "rows": rows, "verdict": None}

    _clean_tmp("result_raw.json", "physics_check.json", "result_summary.json",
               "mesh_study.json")
    c18d = _mk_n9({"KT_gross": _lo_vals[1], "U3_MIN_mm": -2.7e-04},
                  plate_n9, L1_ROW, study=_low_order_study(), index=1,
                  finest={"l1": V.entry("achieved", note="最细档平衡")})
    asyncio.run(WF.node_n9(c18d))
    c18d.wf["study"]["index"] = 3
    asyncio.run(WF.node_n9b(c18d))
    vs18d = c18d.wf["result_summary"]["verification"]
    l2d = (vs18d.get("levels") or {}).get("L2") or {}
    l3d = (vs18d.get("levels") or {}).get("L3") or {}
    check("N9b: an order below the floor still counts as converged -- slowly",
          l2d.get("status") == "achieved", (l2d.get("status"), l2d.get("reason")))
    check("N9b: ... and the L2 cell says the judged number is the finest one",
          "阶数偏低" in (l2d.get("note") or ""), l2d.get("note"))
    check("N9b: L3 then quotes the finest raw value, not the extrapolation",
          l3d.get("measured_source") == "finest_raw"
          and abs(float(l3d.get("measured") or 0.0) - _lo_vals[2]) < 1e-9, l3d)
    check("N9b: ... and the L3 note names that source",
          "最细档原始值" in (l3d.get("note") or ""), l3d.get("note"))
    # The cursor has walked past M3 by the time N9b runs.  If it stayed there,
    # job_name would be the bare stem and L4 would look for PlateHoleHex.odb --
    # a file that never existed on a level run.
    check("N9b: the settling station parks the cursor on the finest level",
          c18b.wf["study"]["index"] == 2
          and c18b.job_name == "PlateHoleHex_M3"
          and c18b.finest_tag == "M3",
          (c18b.wf["study"]["index"], c18b.job_name, c18b.finest_tag))
    # A package that declares no levels must stay byte-identical to pre-knife-7:
    # bare job stem, no tag.  Checked by removing the levels from a copy of the
    # policy rather than by inventing a ctx, so it exercises the same path a
    # single-level package takes.
    _pol_nolevel = copy.deepcopy(pol_n9)
    _pol_nolevel["tasks"]["plate_hole"].pop("mesh_levels", None)
    _c_nl = _mk_n9({"KT_gross": 3.011053467, "U3_MIN_mm": -2.7e-04},
                   WF.build_card(TS.plate_default_spec(), "default", _pol_nolevel),
                   L1_ROW, pol=_pol_nolevel)
    check("levels: a package without mesh_levels keeps the bare job stem",
          _c_nl.level_tag == "" and _c_nl.job_name == "PlateHoleHex"
          and _c_nl.finest_tag == "",
          (_c_nl.level_tag, _c_nl.job_name, _c_nl.finest_tag))
    # The report quotes the seed that was rendered.  On the plate, M1 is the
    # nominal seed x 1.3 -- quoting 3.0 for a mesh built at 3.9 would be a
    # report that describes a mesh nobody meshed.  `_seed_values(spec,
    # level_recipe)` is the single place that answers "what seed will this
    # level use", and both the renderer and the report go through it.
    _c_lv = _mk_n9({"KT_gross": 3.011053467, "U3_MIN_mm": -2.7e-04},
                   plate_n9, L1_ROW, study=_conv_study(), index=0)
    _base_seed = float(TS.derive(_c_lv.spec).get("seed"))
    _s_m1, _a_m1 = WF._seed_values(_c_lv.spec, _c_lv.level_recipe)
    _lvl1 = float((pol_n9["tasks"]["plate_hole"]["mesh_levels"][0]).get("seed_scale"))
    check("levels: the level scale does not leak into the calibration verdict",
          _c_lv.mesh_recipe.get("seed_scale") in (None, 1.0)
          and abs(float(_c_lv.level_recipe.get("seed_scale") or 1.0) - _lvl1) < 1e-9,
          (_c_lv.mesh_recipe.get("seed_scale"), _c_lv.level_recipe.get("seed_scale")))
    _c_lv.wf["study"]["index"] = 1
    _s_m2, _a_m2 = WF._seed_values(_c_lv.spec, _c_lv.level_recipe)
    check("levels: each level's rendered seed carries that level's scale",
          abs(_s_m1 - _base_seed * _lvl1) < 1e-9 and abs(_s_m2 - _base_seed) < 1e-9
          and _s_m1 > _s_m2,
          (_s_m1, _s_m2, _base_seed))

    # L1 sign: both packages' reactions were measured on real runs and they
    # point opposite ways (plate -RF1, cube +RF3).  A single hardcoded sign
    # failed every cube run with rel = 2.0, so pin both rows here.
    _p_par = TS.plate_default_spec()
    _p_l1 = WF._l1_entry({"has_rf": True, "rf_sum": -10000.000015, "max_U1": 0.0073,
                          "max_U_mag": 0.0073}, TS.PLATE, _p_par,
                         policy["tasks"]["plate_hole"]["verification"]["levels"]["L1"])
    _c_spec = TS.normalize({"task_type": "cube_compression", "edge": 1.0,
                            "pressure": 1.0e7, "material": "steel"})[0]
    _c_l1 = WF._l1_entry({"has_rf": True, "rf_sum": 10000000.2265625,
                          "min_U3": -4.648062e-05, "max_U_mag": 4.76276260765111e-05},
                         "cube_compression", _c_spec,
                         policy["tasks"]["cube_compression"]["verification"]["levels"]["L1"])
    _bad_l1 = WF._l1_entry({"has_rf": True, "rf_sum": 10000.0, "max_U1": 0.0073,
                            "max_U_mag": 0.0073}, TS.PLATE, _p_par,
                           policy["tasks"]["plate_hole"]["verification"]["levels"]["L1"])
    check("L1: a plate reaction of -RF1 balances a +X tension",
          _p_l1["status"] == "achieved", _p_l1.get("reason") or _p_l1["checks"][0])
    check("L1: a cube reaction of +RF3 balances a -Z compression",
          _c_l1["status"] == "achieved", _c_l1.get("reason") or _c_l1["checks"][0])
    check("L1: a flipped reaction sign is still a failure",
          _bad_l1["status"] == "failed", _bad_l1["checks"][0])

    # L1 tolerance is per-family, and the shell's is deliberately the loose one.
    # Reason (knife 17, measured): the shell is the only package that converts a
    # line load into per-node forces, and Abaqus writes cf3 to 6 significant
    # digits, so the number the solver integrates is up to 5e-6 relative away
    # from the computed one -- seed 20 rounds to 5.4e-8 and passes, seed 5 rounds
    # to 2.3e-6 and used to fail, on identical physics.  A 3e-6 residual is
    # therefore inside the shell's noise floor and outside everybody else's.
    _sh_par = TS.normalize({"task_type": "shell_cyl", "dia": 1000.0, "height": 500.0,
                            "skin_thick": 2.5, "sigma": 1.0, "seed_part": 5.0})[0]
    _sh_cfg = policy["tasks"]["shell_cyl"]["verification"]["levels"]["L1"]
    _sh_f = WF._l1_force(TS.SHELL_CYL, _sh_par)
    # The reaction is +RF3: the load pushes down (-Z) and _l1_load_sign returns
    # -1, so the fixed ring pushes back up.  Measured on the real run: +7834.365.
    _sh_row = {"has_rf": True, "rf_sum": _sh_f * (1.0 + 3.0e-6), "set": "BOT_NODES",
               "min_U3": -0.0071429, "max_U_mag": 0.0071429}
    _sh_l1 = WF._l1_entry(_sh_row, TS.SHELL_CYL, _sh_par, _sh_cfg)
    _pl_row = {"has_rf": True, "rf_sum": -WF._l1_force(TS.PLATE, _p_par) * (1.0 + 3.0e-6),
               "max_U1": 0.0073, "max_U_mag": 0.0073}
    _pl_l1 = WF._l1_entry(_pl_row, TS.PLATE, _p_par,
                          policy["tasks"]["plate_hole"]["verification"]["levels"]["L1"])
    check("L1: a 3e-6 residual passes on the shell, where 6-digit .inp load rounding lives",
          _sh_l1["status"] == "achieved",
          (_sh_l1.get("reason"), _sh_l1["checks"][0], _sh_cfg.get("rel_tol")))
    check("L1: the same 3e-6 residual is still a failure on the plate (relaxation is scoped)",
          _pl_l1["status"] == "failed", _pl_l1["checks"][0])

    _clean_tmp("result_raw.json", "physics_check.json")
    c19 = _mk_n9({"KT_gross": 3.011053467, "U3_MIN_mm": -2.9935e-04},
                 plate_n9, L1_ROW)
    hop19 = asyncio.run(WF.node_n9(c19))
    rs19 = c19.wf["result_summary"]
    check("N9: a 10% U3 deviation is a DEVIATION hop, not a silent PASS",
          hop19.next == "N10" and hop19.status == "deviation" and hop19.rc is None
          and rs19["status"] == "DEVIATION",
          (hop19.next, hop19.status, rs19["status"]))
    check("N9: the detail states how many tolerances it missed by",
          "10.00x tol" in (hop19.detail or ""), hop19.detail)
    check("N9: a deviation emits a warn notice",
          any("DEVIATION" in str(m.get("message") or "")
              for m in c19.bus.typed("notice")))
    _ev19 = json.loads((tmp / "result_summary.json").read_text(encoding="utf-8"))
    _ratio19 = float((_ev19.get("deviation") or {}).get("max_ratio") or 0.0)
    # 10% of the reference lands on 9.99897955782124 after the two divisions,
    # so the assertion carries a band instead of demanding exactly 10.0.
    check("N9: a deviation still writes its evidence",
          9.99 <= _ratio19 <= 10.01, _ev19.get("deviation"))

    _clean_tmp("result_raw.json", "physics_check.json")
    coarse_spec, _warns = TS.normalize({"task_type": "plate_hole", "plate_len": 300.0,
                                        "plate_wid": 200.0, "thick": 10.0,
                                        "hole_dia": 20.0, "seed_part": 4.5,
                                        "seed_arc": 1.2, "sigma": 10.0})
    coarse_card = WF.build_card(coarse_spec, "default", pol_n9)
    c20 = _mk_n9({"KT_gross": 3.0218, "U3_MIN_mm": -2.7301e-04}, coarse_card, L1_ROW)
    hop20 = asyncio.run(WF.node_n9(c20))
    check("N9: no calibration means completion-only, never rc 6",
          hop20.status == "ok" and hop20.next == "N10"
          and c20.wf["result_summary"]["status"].startswith("PASS(no-calibration"),
          c20.wf["result_summary"]["status"])

    # ---- N11: rc 6 and a closed archive ---------------------------------
    def _mk_n11(rs_status):
        c = WF._Ctx({"run_dir": str(tmp)}, None, None, FakeBus(), None, None,
                    copy.deepcopy(policy), None)
        w = st.new_state("run_n11", "plate", tmp)
        w["task_card"] = copy.deepcopy(plate_n9)
        w["result_summary"] = {"status": rs_status,
                               "status_detail": "primary KT_gross dev 2.3e-02 (2.30x tol)",
                               "verification": {"level_achieved": "L1"}}
        w["artifacts"] = []
        c.wf = w
        c.node = "N11"
        c.node_cfg = {"on_fail": {"target": "N12"}}
        return c

    for _name in ("mesh_report.json", "cleanup_report.json", "result_raw.json",
                  "result_summary.json", "physics_check.json", "env.json"):
        (tmp / _name).write_text("{}", encoding="utf-8")
    (tmp / "PlateHoleHex.odb").write_text("odb", encoding="utf-8")
    (tmp / "trace_1.jsonl").write_text("{}\n", encoding="utf-8")
    _clean_tmp("archive.json", "artifacts_index.json", "state.json")

    c21 = _mk_n11("DEVIATION")
    hop21 = asyncio.run(WF.node_n11(c21))
    arch = json.loads((tmp / "archive.json").read_text(encoding="utf-8"))
    idx = json.loads((tmp / "artifacts_index.json").read_text(encoding="utf-8"))
    check("N11: a deviation exits with rc 6 and the deviation status",
          hop21.rc == 6 and hop21.status == "deviation", (hop21.rc, hop21.status))
    check("N11: archive.status follows the verdict",
          arch.get("status") == "deviation" and arch.get("criteria") == "DEVIATION",
          (arch.get("status"), arch.get("criteria")))
    check("N11: the archive record does not list itself",
          all((a.get("name") != "archive.json") for a in arch.get("artifacts") or []))
    check("N11: the artifact list is closed over the evidence chain",
          {"mesh_report.json", "cleanup_report.json", "result_raw.json",
           "physics_check.json", "env.json", "result_summary.json",
           "PlateHoleHex.odb", "trace_1.jsonl"}
          <= {a.get("name") for a in arch.get("artifacts") or []},
          sorted(a.get("name") for a in arch.get("artifacts") or [])[:8])
    check("N11: artifacts_index excludes itself and hashes archive.json",
          idx.get("self_excluded") is True
          and all(r.get("name") != "artifacts_index.json"
                  for r in idx.get("files") or [])
          and any(r.get("name") == "archive.json" and len(str(r.get("sha256"))) == 64
                  for r in idx.get("files") or []),
          (idx.get("count"), len(idx.get("files") or [])))
    check("N11: the archive points at the index by name",
          arch.get("artifacts_index") == "artifacts_index.json")

    # Solver scratch must not leak into the hash list: R6 reached N11 while the
    # job still had .lck/.cid/.mdl next to the ODB, and two identical runs then
    # disagreed on the artifact name set.
    (tmp / "PlateHoleHex.lck").write_text("scratch", encoding="utf-8")
    (tmp / "PlateHoleHex.1.SMABulk").write_text("scratch", encoding="utf-8")
    c21b = _mk_n11("PASS")
    asyncio.run(WF.node_n11(c21b))
    idx2 = json.loads((tmp / "artifacts_index.json").read_text(encoding="utf-8"))
    check("N11: solver scratch stays out of the sha256 index",
          all(r.get("name") not in ("PlateHoleHex.lck", "PlateHoleHex.1.SMABulk")
              for r in idx2.get("files") or [])
          and idx2.get("closed_over_artifacts") is True,
          sorted(r.get("name") for r in idx2.get("files") or []))

    c22 = _mk_n11("PASS")
    hop22 = asyncio.run(WF.node_n11(c22))
    arch2 = json.loads((tmp / "archive.json").read_text(encoding="utf-8"))
    check("N11: a passing run still exits 0",
          hop22.rc == 0 and arch2.get("status") == "done",
          (hop22.rc, arch2.get("status")))

    # ---- ladder semantics (pure) ----------------------------------------
    vs = V.summarize({"L0": V.entry("achieved"), "L1": V.entry("achieved"),
                      "L2": V.entry("unavailable"), "L3": V.entry("failed"),
                      "L4": V.entry("achieved")}, target_level=4)
    check("ladder: level_achieved stops at the first gap",
          vs["level_achieved"] == "L1" and vs["chain_broken_at"] == "L2",
          (vs["level_achieved"], vs["chain_broken_at"]))
    check("ladder: levels_passed still records the higher passes",
          vs["levels_passed"] == ["L0", "L1", "L4"], vs["levels_passed"])
    check("ladder: waived does not break the chain",
          V.summarize({"L0": V.entry("achieved"), "L1": V.entry("achieved"),
                       "L2": V.entry("waived"), "L3": V.entry("achieved"),
                       "L4": V.entry("achieved")})["level_achieved"] == "L4")
    _selfcal = V.l3_status(True, {"kind": "self_calibration"},
                           ["analytical", "literature"], True)
    check("ladder: a self-calibration L3 caps the claim without failing the run",
          _selfcal["status"] == "failed"
          and not V.is_deviation({"levels": {"L3": _selfcal}}))
    # Knife 3.6: the criteria may stay honestly self-calibrated while the CLAIM
    # is checked against somebody else's number.
    _tprov = {"kind": "self_calibration",
              "third_party": {"kind": "literature", "target_metric": "KT_gross",
                              "expected_value": 3.0234922222, "band": 0.02}}
    _l3ok = V.l3_status(True, _tprov, ["analytical", "literature"], True,
                        measured=3.0110533)
    check("ladder: a label alone never lights L3 (anchor kind without a value)",
          V.l3_status(True, {"kind": "literature"}, ["analytical", "literature"],
                      True)["status"] == "unavailable")
    check("ladder: criteria stay self-calibrated while L3 is earned by an anchor",
          _tprov["kind"] == "self_calibration" and _l3ok["status"] == "achieved"
          and "literature" in str(_l3ok.get("note")), _l3ok)
    check("ladder: the anchor comparison is recorded, not merely asserted",
          0.0041 < _l3ok["rel"] < 0.0042
          and _l3ok["anchor"] == 3.0234922222
          and _l3ok["measured"] == 3.0110533,
          {k: _l3ok.get(k) for k in ("rel", "anchor", "band", "measured")})
    _l3out = V.l3_status(True, _tprov, ["analytical", "literature"], True,
                         measured=3.20)
    check("ladder: outside the anchor band is a HARD failure (rc 6 territory)",
          _l3out["status"] == "failed" and _l3out.get("hard") is True
          and V.is_deviation({"levels": {"L3": _l3out}}), _l3out)
    # ---- knife 11: the anchor is the gate, the baseline is not ------------
    # Same numbers, two differently-calibrated runs.  Before knife 11 the first
    # of these returned "unavailable" purely because nobody had measured this
    # hole size before, even though Howland's solution describes it.
    _l3deg = V.l3_status(False, _tprov, ["analytical", "literature"], False,
                         measured=3.0110533,
                         degraded_reason="本尺寸没有本机基线", anchor_applies=True)
    check("ladder: no baseline + an applicable anchor still earns L3",
          _l3deg["status"] == "achieved" and _l3deg["anchor"] == 3.0234922222, _l3deg)
    _l3deg_out = V.l3_status(False, _tprov, ["analytical", "literature"], False,
                             measured=3.20, anchor_applies=True)
    check("ladder: ... and disagreement is STILL hard, degraded criteria or not",
          _l3deg_out["status"] == "failed" and _l3deg_out.get("hard") is True,
          _l3deg_out)
    _l3no = V.l3_status(False, None, ["analytical", "literature"], False,
                        measured=3.0110533,
                        degraded_reason="本尺寸没有本机基线", anchor_applies=False)
    check("ladder: no anchor is unavailable, never failed",
          _l3no["status"] == "unavailable" and not _l3no.get("hard")
          and "本尺寸没有本机基线" in str(_l3no.get("reason")), _l3no)
    _l3legacy = V.l3_status(False, _tprov, ["analytical", "literature"], False,
                            measured=3.0110533)
    check("ladder: a caller without the new argument keeps the old gate",
          _l3legacy["status"] == "unavailable", _l3legacy)
    _l3deg_mesh = V.l3_status(False, _tprov, ["analytical", "literature"], False,
                              measured=3.0110533, anchor_applies=True,
                              mesh_void=True)
    check("ladder: knife 10's mesh suppression still wins over the new gate",
          _l3deg_mesh["status"] == "unavailable"
          and "NOT_ENOUGH" in str(_l3deg_mesh.get("reason")), _l3deg_mesh)
    # Knife 11: NOT_ENOUGH is not a single thing.  When the surviving error bar
    # is small enough that it cannot carry the number out of the band, the claim
    # stands -- otherwise a size whose only sin is our own seed schedule could
    # never PASS an anchor, only fail it.
    _l3step_ok = V.l3_status(False, _tprov, ["analytical", "literature"], False,
                             measured=3.0110533, anchor_applies=True,
                             mesh_void=True, mesh_step=0.005)
    check("ladder: a small residual step keeps the anchor claim",
          _l3step_ok["status"] == "achieved"
          and abs(_l3step_ok["mesh_total"] - (_l3step_ok["rel"] + 0.005)) < 1e-12,
          _l3step_ok)
    check("ladder: ... and the note prints the arithmetic the claim rests on",
          "仍在移动 0.500%" in str(_l3step_ok.get("note")), _l3step_ok.get("note"))
    _l3step_no = V.l3_status(False, _tprov, ["analytical", "literature"], False,
                             measured=3.0110533, anchor_applies=True,
                             mesh_void=True, mesh_step=0.02)
    check("ladder: a residual step that could cross the band withdraws it",
          _l3step_no["status"] == "unavailable"
          and "does not fit in the" in str(_l3step_no.get("reason"))
          and _l3step_no.get("hard") is None, _l3step_no)
    check("ladder: the withdrawal still records the comparison it withdrew",
          abs(_l3step_no.get("rel") - abs(3.0110533 - 3.0234922222) / 3.0234922222) < 1e-12,
          _l3step_no.get("rel"))
    # The card carries both facts, because the reviewer has to see them before
    # approving: a degraded criteria line next to "L3 ok" is not a contradiction.
    # L=600 as well as d=60: the d/W curve only covers this hole at that length
    # (knife 11 measured -0.9% at 1.35 plate widths, +3.3% at 0.60), so the card
    # for the SHORT plate is a refusal and is asserted separately below.
    _c03 = WF.build_card(dict(TS.plate_default_spec(), hole_dia=60.0,
                              plate_len=600.0), "spec")
    check("knife11: the card says which d/W the anchor was evaluated at",
          _c03["criteria"]["anchor"]["applies"] is True
          and _c03["criteria"]["anchor"]["d_over_w"] == 0.3
          and _c03["criteria"]["anchor"]["kt_gross"] == TS.plate_kt_gross(0.3),
          _c03["criteria"]["anchor"])
    check("knife11: the card separates 'no baseline' from 'no anchor'",
          _c03["criteria"]["exact"] is False
          and _c03["criteria"]["degraded_kind"] == "no_baseline", _c03["criteria"])
    check("knife11: the card says it in words the reviewer can act on",
          any("外部锚点" in ln and "0.3" in ln
              for ln in WF._degraded_criteria_lines(_c03, _c03["params"])),
          WF._degraded_criteria_lines(_c03, _c03["params"]))
    check("knife11: the card reports the room the loaded end had",
          abs(_c03["criteria"]["anchor"]["edge_margin"] - 1.35) < 1e-9
          and _c03["criteria"]["anchor"]["edge_margin_min"] == 0.66,
          _c03["criteria"]["anchor"])
    _c03s = WF.build_card(dict(TS.plate_default_spec(), hole_dia=60.0), "spec")
    check("knife11: d=60 on the SHORT plate keeps d/W=0.3 but loses the anchor",
          _c03s["criteria"]["anchor"]["applies"] is False
          and _c03s["criteria"]["anchor"]["d_over_w"] == 0.3
          and _c03s["criteria"]["anchor"]["kt_gross"] is None
          and any("受载端" in r for r in _c03s["criteria"]["anchor"]["reasons"]),
          _c03s["criteria"]["anchor"])
    _c01 = WF.build_card(TS.plate_default_spec(), "spec")
    check("knife11: at the calibrated size the card says a baseline exists too",
          any("本机基线" in ln and "外部解" in ln
              for ln in WF._anchor_note_lines(_c01)), WF._anchor_note_lines(_c01))
    _cref = WF.build_card(dict(TS.plate_default_spec(), thick=30.0), "spec")
    check("knife11: a refused anchor is printed as a refusal, with the reason",
          _cref["criteria"]["anchor"]["applies"] is False
          and any("外部锚点" in ln and "相似类" in ln
                  for ln in WF._degraded_criteria_lines(_cref, _cref["params"])),
          WF._anchor_note_lines(_cref))
    check("ladder: an anchor with no expected_value is unavailable, not achieved",
          V.l3_status(True, {"kind": "self_calibration",
                             "third_party": {"kind": "literature",
                                             "pending": True}},
                      ["analytical", "literature"], True,
                      measured=3.0)["status"] == "unavailable")
    check("ladder: a run with no value for the anchor metric is unavailable",
          V.l3_status(True, _tprov, ["analytical", "literature"], True,
                      measured=None)["status"] == "unavailable")
    check("ladder: an out-of-tol deviation is a hard L3 failure",
          V.is_deviation({"levels": {"L3": V.l3_status(
              True, _tprov, ["analytical", "literature"], False, measured=3.011)}}))
    check("ladder: an L4 mismatch is a hard failure",
          V.is_deviation({"levels": {"L4": V.entry("failed")}}))

    # ---- knife 10 P2: the mesh authorises the criteria -------------------
    _g = WF._gate_on_mesh
    check("gate: NOT_ENOUGH labels a criteria PASS instead of letting it stand",
          _g("PASS", "", "NOT_ENOUGH")[0] == "PASS(unauthorized: mesh NOT_ENOUGH)",
          _g("PASS", "", "NOT_ENOUGH"))
    check("gate: SUSPECT is labelled too (the value moved the wrong way)",
          _g("PASS", "", "SUSPECT")[0] == "PASS(unauthorized: mesh SUSPECT)")
    check("gate: an existing parenthesis gets a second clause, not a nested paren",
          _g("PASS(no-calibration: completion only)", "", "NOT_ENOUGH")[0]
          == "PASS(no-calibration: completion only; unauthorized: mesh NOT_ENOUGH)",
          _g("PASS(no-calibration: completion only)", "", "NOT_ENOUGH"))
    check("gate: a real DEVIATION is never softened into a label",
          _g("DEVIATION", "x", "NOT_ENOUGH") == ("DEVIATION", "x"))
    check("gate: HARD_FAIL needs no label -- it is already a deviation",
          _g("PASS", "", "HARD_FAIL") == ("PASS", ""))
    check("gate: a converged mesh leaves the criteria alone",
          _g("PASS", "", "PASS") == ("PASS", ""))

    # The L3 suppression is deliberately narrower than the relabel: only
    # NOT_ENOUGH, and only the positive claim.
    _void = V.l3_status(True, _tprov, ["analytical", "literature"], True,
                        measured=3.0110533, mesh_void=True)
    check("ladder: NOT_ENOUGH withdraws the L3 claim even inside the band",
          _void["status"] == "unavailable", _void)
    check("ladder: the withdrawn claim still records what was compared",
          _void.get("measured") == 3.0110533 and _void.get("rel") is not None
          and "3.011053" in str(_void.get("note")), _void)
    check("ladder: a capped L3 is not a deviation (rc stays 0)",
          not V.is_deviation({"levels": {"L3": _void}}))
    _void_out = V.l3_status(True, _tprov, ["analytical", "literature"], True,
                            measured=3.20, mesh_void=True)
    check("ladder: no convergence claim never excuses disagreeing with the anchor",
          _void_out["status"] == "failed" and _void_out.get("hard") is True,
          _void_out)
    check("ladder: SUSPECT keeps the L3 comparison (it is the only falsifier)",
          V.l3_status(True, _tprov, ["analytical", "literature"], True,
                      measured=3.0110533, mesh_void="SUSPECT")["status"] == "achieved")

    # ---- knife 15: the criteria has to be authorised before it speaks ----
    # Knife 13 wrote this down as #114 and knife 14 met it: the tet run's record
    # said "KT 0.50% (inside the band)" while L2 had judged the same three levels
    # oscillating.  Both readings were arithmetic on a mesh with no limit.
    _au = WF._criteria_authorization
    check("auth: a converged study authorises the comparison",
          _au({"verdict": "PASS"})["authorized"] is True
          and _au({"verdict": "PASS"})["level"] == "L2", _au({"verdict": "PASS"}))
    check("auth: no level loop means nothing to refuse (single-level run)",
          _au(None) == {"authorized": True, "level": None, "verdict": None, "why": ""},
          _au(None))
    _au_hard = _au({"verdict": "HARD_FAIL",
                    "reasons": ["KT_gross oscillating: the difference changes sign"]})
    check("auth: a refused mesh marks the numbers and keeps the reason",
          _au_hard["authorized"] is False and _au_hard["level"] == "L2"
          and _au_hard["verdict"] == "HARD_FAIL"
          and "oscillating" in _au_hard["why"], _au_hard)
    # NOT_ENOUGH must stay "not authorized" without becoming a failure: knife 10
    # already relabels the PASS, and this flag is what the report prints.
    check("auth: NOT_ENOUGH is refused as well, and it is still not a failure",
          _au({"verdict": "NOT_ENOUGH", "reasons": ["ratios differ"]})["authorized"] is False
          and not V.is_deviation({"levels": {"L2": V.l2_status(
              {"enabled": True}, {"verdict": "NOT_ENOUGH"})}}))
    _clause = WF._auth_clause({"deviation": {"authorized": False,
                                             "mesh_verdict": "HARD_FAIL"}})
    check("auth: the refusal is printed next to the digit, not in a footnote",
          "不作数" in _clause and "发散" in _clause and "L2" in _clause, _clause)
    check("auth: an authorised comparison carries no clause at all",
          WF._auth_clause({"deviation": {"authorized": True}}) == ""
          and WF._auth_clause({"deviation": {}}) == ""
          and WF._auth_clause({}) == "")

    # A diverging sequence has no error bar to add to the anchor residual, so L3
    # must not run the knife-11 arithmetic on it -- ``mesh_step=0.001`` is small
    # enough that the old code would have called this "achieved".
    _vf_hard = V.l3_status(True, _tprov, ["analytical", "literature"], True,
                           measured=3.0110533, mesh_void="HARD_FAIL", mesh_step=0.001)
    check("ladder: a diverging mesh cannot be 'achieved' even inside the band",
          _vf_hard["status"] == "unavailable"
          and "HARD_FAIL" in str(_vf_hard.get("reason")), _vf_hard)
    check("ladder: ... and it is not given the residual-step arithmetic",
          _vf_hard.get("mesh_total") is None
          and "does not fit in the" not in str(_vf_hard.get("reason")),
          _vf_hard.get("reason"))
    check("ladder: the pre-knife-15 boolean still means NOT_ENOUGH",
          "NOT_ENOUGH" in str(V.l3_status(
              True, _tprov, ["analytical", "literature"], True,
              measured=3.0110533, mesh_void=True).get("reason")))

    # The report is prose, so nothing else in the suite looks at it: the two
    # arithmetic lines and the advice are asserted here, on a real plate card.
    _c15 = WF.build_card(TS.plate_default_spec(), "spec")
    def _wf15(auth):
        s_ = st.new_state("run_k15", "通过判据", tmp)
        s_["task_card"] = _c15
        s_["result_summary"] = {
            "metrics": {"primary": {"key": "KT_gross", "label": "KT_gross",
                                    "unit": "", "value": 3.026197529},
                        "secondary": {"key": "U3_MIN_mm", "label": "U3_MIN",
                                      "unit": "mm", "value": -2.490755287e-04}},
            "raw": {"KT_gross": 3.026197529, "KT_net": 2.723577776},
            "odb": "D:/x/PlateHoleTet_M2.odb",
            "expect": {"primary": 3.0110533, "secondary": -2.72138888e-04,
                       "tol": 0.01, "exact": True},
            "deviation": dict({"primary": 0.00503, "secondary": 0.0847,
                               "max_ratio": 8.47}, **auth),
            "status": "DEVIATION",
            "status_detail": "primary KT_gross dev 5.030e-03 (0.50x tol)",
            "ts": st.now_iso()}
        s_["artifacts"] = [{"name": "result_summary.json"}]
        return s_
    _refused = "\n".join(WF._report_lines(_wf15(
        {"authorized": False, "auth_level": "L2", "mesh_verdict": "HARD_FAIL",
         "auth_why": "KT_gross oscillating: the difference changes sign"})))
    check("report: every number the mesh refused is labelled, both of them",
          _refused.count("不作数") >= 2, _refused)
    check("report: a refused comparison says so in its own line, with the reason",
          "判据授权: 未授权" in _refused and "oscillating" in _refused, _refused)
    check("report: the advice is retargeted at the mesh, not the extraction convention",
          "先把三档网格做成立" in _refused
          and "先核对取数口径" not in _refused, _refused)
    _allowed = "\n".join(WF._report_lines(_wf15(
        {"authorized": True, "auth_level": "L2", "mesh_verdict": "PASS", "auth_why": ""})))
    check("report: an authorised deviation keeps the old wording byte for byte",
          "不作数" not in _allowed and "判据授权" not in _allowed
          and "取数口径" in _allowed, _allowed)

    check("ladder: render names the achieved level and the gap",
          any("连续链到 L1" in line and "链断在 L2" in line
              for line in V.render_lines(vs)), V.render_lines(vs))
    # The line above used to read "实际 L1" while the row right under it said
    # "L4 双通道 OK".  Both fields were correct and the pair looked broken, so
    # knife 10 gave each one a name and this asserts the explanation exists.
    check("ladder: a level that passed above the break is called a single point",
          any("单点达成: L4" in line and "不据此升级" in line
              for line in V.render_lines(vs)), V.render_lines(vs))
    check("ladder: no single-point line when nothing passed above the break",
          not any("单点达成" in line
                  for line in V.render_lines({"levels": {"L0": {"status": "achieved"},
                                                         "L1": {"status": "failed"}},
                                              "level_achieved": "L0",
                                              "target_level": 3,
                                              "chain_broken_at": "L1"})))
    check("ladder: an unknown status is rejected loudly",
          _raises(lambda: V.entry("maybe")))

    class _EnvCtx(object):
        def __init__(self, env):
            self.wf = {"env": env}

    check("ladder: the version probe hands L2 a bare string, not the source dict",
          WF._abaqus_version(_EnvCtx({"kernel": {"abaqus": {"value": "2020",
                                                            "source": "abaqus.version"}}}))
          == "2020"
          and WF._abaqus_version(_EnvCtx({"kernel": {"abaqus": "2020"}})) == "2020"
          and WF._abaqus_version(_EnvCtx({})) is None,
          WF._abaqus_version(_EnvCtx({"kernel": {"abaqus": {"value": "2020"}}})))

    # ---- L2 now reads this run's own three-level study (knife 7) ----------
    # The offline evidence-file reader is gone: an offline file answers "did this
    # recipe converge once, somewhere", which is not the question the ladder asks
    # about the three results in hand.
    _l2cfg = {"enabled": True, "h_dim": 3, "r_tol": 0.1, "order_range": [0.5, 3.0],
              "safety": 1.25, "primary": "m", "bands": {"m": 0.05}}
    _elems = [64, 216, 729]

    def _study(vals, ok=None, elems=None):
        import mesh_study as _MS
        ok = ok or (True, True, True)
        elems = elems or _elems
        rows = [{"tag": "M%d" % (i + 1), "elements": elems[i], "ok": ok[i],
                 "reference": i == 0, "values": ({"m": vals[i]} if vals[i] is not None else {})}
                for i in range(3)]
        return _MS.judge(_l2cfg, rows)

    _conv = _study([3.0 + 0.8 * n ** (-2.0 / 3.0) for n in _elems])
    check("ladder: L2 passes on a converging three-level study",
          V.l2_status(_l2cfg, _conv)["status"] == "achieved", _conv.get("verdict"))
    check("ladder: a converging L2 is not a deviation",
          not V.is_deviation({"levels": {"L2": V.l2_status(_l2cfg, _conv)}}))
    _div = _study([3.0, 3.4, 3.9])
    check("ladder: a diverging study is a HARD L2 failure -> rc 6",
          V.l2_status(_l2cfg, _div)["status"] == "failed"
          and V.l2_status(_l2cfg, _div).get("hard") is True
          and V.is_deviation({"levels": {"L2": V.l2_status(_l2cfg, _div)}}),
          _div.get("verdict"))
    _osc = _study([3.0, 3.3, 3.1])
    check("ladder: an oscillating study is a deviation too",
          V.is_deviation({"levels": {"L2": V.l2_status(_l2cfg, _osc)}}), _osc.get("verdict"))
    _thin = _study([3.0 + 0.8 * n ** (-2.0 / 3.0) for n in _elems], ok=(True, True, False))
    check("ladder: a missing level caps L2 at unavailable, never fails it",
          V.l2_status(_l2cfg, _thin)["status"] == "unavailable"
          and not V.is_deviation({"levels": {"L2": V.l2_status(_l2cfg, _thin)}}),
          _thin.get("verdict"))
    _flat = _study([3.0110534, 3.0110534, 3.0110534])
    check("ladder: a value that ignores the mesh breaks the chain but is not rc 6",
          V.l2_status(_l2cfg, _flat)["status"] == "failed"
          and not V.l2_status(_l2cfg, _flat).get("hard")
          and not V.is_deviation({"levels": {"L2": V.l2_status(_l2cfg, _flat)}}),
          _flat.get("verdict"))
    check("ladder: L2 with no study in the run caps the claim",
          V.l2_status(_l2cfg, None)["status"] == "unavailable")
    check("ladder: L2 still honours a policy waiver",
          V.l2_status({"enabled": False, "waiver": "n/a"})["status"] == "waived")
    _l2row = V.l2_status(_l2cfg, _conv)
    check("ladder: the L2 cell carries the study's own one-liner",
          "p=2.00" in (_l2row.get("note") or "") and _l2row.get("study_lines"),
          _l2row.get("note"))
    _vsum = V.summarize({"L0": V.entry("achieved"), "L1": V.entry("achieved"),
                         "L2": _l2row}, target_level=2)
    check("ladder: render prints the three-level block under the per-level row",
          any("三档网格" in ln for ln in V.render_lines(_vsum))
          and any("逐级" in ln for ln in V.render_lines(_vsum)), V.render_lines(_vsum))

    # ---- crosscheck (pure, no subprocess) --------------------------------
    l4 = policy["tasks"]["plate_hole"]["verification"]["levels"]["L4"]
    prm = X.build_params(l4, TS.plate_default_spec(), tmp / "PlateHoleHex.odb",
                         tmp / "crosscheck", "PlateHoleHex")
    check("crosscheck: want derives from the L4 item table",
          prm["want"] == ["KT", "U3_MIN"], prm["want"])
    doc_x = {"values": {"KT": {"kt_gross": 3.011053466796875},
                        "U3_MIN": {"value": -2.72138888e-04}}}
    main_x = {"KT_gross": 3.011053466796875, "U3_MIN_mm": -2.72138888e-04}
    check("crosscheck: two identical readers agree",
          X.compare(l4["items"], main_x, doc_x, 1e-6)["status"] == "achieved")
    check("crosscheck: a 1e-3 drift is a mismatch",
          X.compare(l4["items"], {"KT_gross": 3.014, "U3_MIN_mm": -2.72138888e-04},
                    doc_x, 1e-6)["status"] == "mismatch")
    check("crosscheck: missing keys are unavailable, not a crash",
          X.compare(l4["items"], main_x, {"values": {}}, 1e-6)["status"] == "unavailable")
    check("crosscheck: a missing ODB is unavailable",
          X.evaluate(l4, TS.plate_default_spec(), main_x, tmp / "no_such_run",
                     "PlateHoleHex")["status"] == "unavailable")

    lk = tmp / "lockcase"
    lk.mkdir(exist_ok=True)
    (lk / "Job.odb").write_bytes(b"x")
    (lk / "Job.lck").write_bytes(b"")
    _refused = X.evaluate(l4, TS.plate_default_spec(), main_x, lk, "Job")
    check("crosscheck: a live lock without a finished .sta refuses the read",
          "lock still present" in str(_refused.get("reason")), _refused.get("reason"))
    (lk / "Job.sta").write_text(" THE ANALYSIS HAS COMPLETED SUCCESSFULLY\n",
                                encoding="utf-8")
    _after = X.evaluate(l4, TS.plate_default_spec(), main_x, lk, "Job")
    check("crosscheck: a finished .sta outranks a lingering lock",
          "lock still present" not in str(_after.get("reason")), _after.get("reason"))

    # ---- repro_check (offline comparator) -------------------------------
    _rc_spec = importlib.util.spec_from_file_location(
        "repro_check_mod", ROOT / "scripts" / "repro_check.py")
    RC = importlib.util.module_from_spec(_rc_spec)
    _rc_spec.loader.exec_module(RC)

    def _seed_run(path, kt, ts="2026-01-01T00:00:00", trace="trace_20260101_000000.jsonl"):
        path.mkdir(parents=True, exist_ok=True)
        (path / "result_summary.json").write_text(json.dumps({
            "metrics": {"primary": {"key": "KT_gross", "value": kt},
                        "secondary": {"key": "U3_MIN_mm", "value": -2.72138888e-04}},
            "expect": {"primary": 3.0110533, "secondary": -2.72138888e-04,
                       "tol": 0.01, "exact": True},
            "deviation": {"primary": 1e-8, "secondary": 0.0, "max_ratio": 1e-6},
            "status": "PASS", "status_detail": "", "ts": ts}), encoding="utf-8")
        (path / "mesh_report.json").write_text(json.dumps({
            "elements": 7092, "nodes": 36457,
            "quality": {"verdict": "PASS",
                        "counts": {"numElements": 7092}}}), encoding="utf-8")
        (path / "artifacts_index.json").write_text(json.dumps({"files": [
            {"name": "result_summary.json", "sha256": "a" * 64},
            {"name": trace, "sha256": "b" * 64}]}), encoding="utf-8")

    rep_a, rep_b, rep_c = tmp / "repA", tmp / "repB", tmp / "repC"
    _seed_run(rep_a, 3.011053466796875)
    # the second run uses the production log name (kind_YYYYMMDD_HHMMSS) --
    # the earlier hand-written "trace_1.jsonl" hid a regex that never matched
    # a real artifact name.
    _seed_run(rep_b, 3.011053466796875, ts="2026-01-02T00:00:00",
              trace="trace_20260102_000000.jsonl")
    _seed_run(rep_c, 3.014)
    _buf = io.StringIO()
    with contextlib.redirect_stdout(_buf):
        rc_same = RC.main(["--a", str(rep_a), "--b", str(rep_b)])
        rc_diff = RC.main(["--a", str(rep_a), "--b", str(rep_c)])
    check("repro: identical numbers pass; timestamps and log suffixes are ignored",
          rc_same == 0, _buf.getvalue()[-260:])
    check("repro: a 1e-3 metric drift fails", rc_diff == 1)
    check("repro: an ODB mtime can never be compared as a payload number",
          "odb_mtime" in RC.IGNORE_KEYS
          and RC.flatten({"odb_mtime": 1.0, "value": 2.0}) == {"value": ("num", 2.0)},
          sorted(RC.flatten({"odb_mtime": 1.0, "value": 2.0})))

    # ================= resume_point =======================================
    check("resume: fresh -> N3", WF.resume_point({"node": None}) == "N3")
    check("resume: done+next -> next",
          WF.resume_point({"node": "N5", "node_done": True,
                           "node_next": "HITL-B"}) == "HITL-B")
    check("resume: mid-station -> same station",
          WF.resume_point({"node": "N4c", "node_done": False,
                           "node_next": None}) == "N4c")
    check("resume: terminal checkpoint -> None",
          WF.resume_point({"node": "N11", "node_done": True, "node_next": None,
                           "status": "done", "finished": st.now_iso()}) is None
          and WF.resume_point({"node": "N12", "node_done": True, "node_next": None,
                               "status": "rejected"}) is None)

    # ================= report traceability ================================
    wf10 = st.new_state("run_rep", "x", tmp)
    wf10["task_card"] = card
    wf10["result_summary"] = {
        "max_mises_Pa": 10684115.0, "max_mises_node": 123,
        "max_U_m": 4.76276254630648e-05, "odb": "D:/x/CubeAgent.odb",
        "expect": {"mises": 10684115.0, "u": 4.76276254630648e-05,
                   "tol": 0.01, "exact": True},
        "deviation": {"mises": 0.0, "u": 0.0}, "status": "PASS",
        "ts": st.now_iso()}
    wf10["artifacts"] = [{"name": "result_summary.json"}]
    rep = WF.report_text(wf10)
    check("report: numbers traceable to result_summary",
          "10684115" in rep and "4.762762546e-05" in rep and "偏差 0.0000%" in rep
          and "PASS" in rep and "artifacts_index.json" in rep, rep)

    # Knife 16: the geometry health report is quoted from the CAD stage's own
    # evidence, not recomputed -- and a run without one must not grow a section
    # that says "unknown".
    check("report: no CAD evidence -> no geometry section",
          not any(ln.startswith("- 几何体检") for ln in rep.splitlines()), rep)
    (Path(tmp) / "cad").mkdir(parents=True, exist_ok=True)
    (Path(tmp) / "cad" / "cad_stage.json").write_text(json.dumps({
        "stage": "cad",
        "geometry": {"solids": 1, "verdict": "warn",
                     "lines": ["几何体检：1 个实体，体积 7.311e+06 mm3",
                               "壁厚 2.5 mm（来源：特征树），薄壁比 0.0017",
                               "网格建议：壳单元 S4/S4R，过壁厚 3 层 ⇒ 单元尺寸 0.833 mm",
                               "  → 薄壁/壳型：实体四面体要 7.58e+07 个单元",
                               "注意：这是一条不该出现在报告里的警告"]}}, ensure_ascii=False),
        encoding="utf-8")
    rep_geo = WF.report_text(wf10)
    geo_lines = [ln for ln in rep_geo.splitlines() if ln.startswith("- 几何体检")
                 or ln.startswith("- 壁厚") or ln.startswith("- 网格建议")]
    check("report: geometry section quoted from cad_stage.json",
          len(geo_lines) == 3, geo_lines)
    check("report: the advice line keeps its arrow, not a second bullet",
          any(ln.startswith("  → 薄壁/壳型") for ln in rep_geo.splitlines()), rep_geo)
    check("report: warnings are not re-printed as if they were findings",
          "不该出现在报告里" not in rep_geo, rep_geo)
    (Path(tmp) / "cad" / "cad_stage.json").unlink()

    # Knife 10 swapped the cube's primary slot to the displacement.  A label
    # written into the report by hand would then print the displacement under
    # the words "max von Mises" with unit Pa -- every digit right, every word
    # wrong, and nothing else in the suite looks at prose.
    wf_slot = st.new_state("run_slot", "x", tmp)
    wf_slot["task_card"] = card
    wf_slot["result_summary"] = {
        "metrics": {"primary": {"key": "max_U_m", "label": "max |U|", "unit": "m",
                                "value": 4.76276254630648e-05},
                    "secondary": {"key": "max_mises_Pa", "label": "max MISES",
                                  "unit": "Pa", "value": 10684115.0}},
        "odb": "D:/x/CubeAgent.odb",
        "expect": {"primary": 4.76276254630648e-05, "secondary": 10684115.0,
                   "tol": 0.01, "exact": True},
        "deviation": {"primary": 0.0, "secondary": 0.0}, "status": "PASS",
        "ts": st.now_iso()}
    wf_slot["artifacts"] = [{"name": "result_summary.json"}]
    rep_slot = WF.report_text(wf_slot)
    first_metric = [ln for ln in rep_slot.splitlines() if ln.startswith("- max")]
    check("report: the first number is labelled by its own slot, not by hand",
          first_metric and first_metric[0].startswith("- max |U|")
          and "10684115" not in first_metric[0]
          and any(ln.startswith("- max MISES") for ln in first_metric),
          first_metric)
    check("report: no hand-written metric label survives the primary swap",
          "max von Mises" not in rep_slot, rep_slot)
    pre = "\n".join(WF._pre_submit_lines({
        "task_card": card,
        "mesh_report": {"status": "PASS", "elements": 64, "nodes": 425,
                        "elem_type": "C3D20R"},
        "bc_summary": {"step": "Step-1", "bc": "fixed", "load": "pressure"}}))
    check("report: pre-submit digest",
          "mesh check: status=PASS" in pre and "job: CubeAgent" in pre, pre)

    # ================= console stays silent for new events ================
    sink = ConsoleSink()
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        sink({"type": "node.enter", "node": "N3", "name": "x", "seq": 1})
        sink({"type": "node.exit", "node": "N3", "status": "ok", "seq": 2})
        sink({"type": "hitl.request", "point": "A", "seq": 3})
        sink({"type": "hitl.resolved", "point": "A", "seq": 4})
    check("console: node.*/hitl.* are silent", buf.getvalue() == "", repr(buf.getvalue()))

    # ================= rc-5 three-way sync + engine wiring ================
    ca = _read(HERE / "cae_agent.py")
    rn = _read(ROOT / "webui" / "runner.py")
    sv = _read(ROOT / "webui" / "server.py")
    js = _read(ROOT / "webui" / "static" / "app.js")
    check("sync: cae_agent.STATUS_BY_RC[5] = rejected",
          re.search(r'5:\s*"rejected"', ca) is not None)
    check("sync: runner.TERMINAL_STATUSES has rejected",
          re.search(r'TERMINAL_STATUSES\s*=\s*\([^)]*"rejected"[^)]*\)', rn) is not None)
    check("sync: app.js badge for rejected", 'case "rejected"' in js)
    # knife 3.5 -- rc 6 is a first-class ending, so all four sites must agree
    # or the web page spins forever on a run that already finished.
    check("sync: cae_agent.STATUS_BY_RC[6] = deviation",
          re.search(r'6:\s*"deviation"', ca) is not None)
    check("sync: runner.TERMINAL_STATUSES has deviation",
          re.search(r'TERMINAL_STATUSES\s*=\s*\([^)]*"deviation"[^)]*\)', rn) is not None)
    check("sync: app.js badge for deviation", 'case "deviation"' in js)
    # knife 8 -- rc 7 is "answered from a checkpoint".  It is not rc 4 (refused):
    # the page must not file a real answer under "out of scope", and it must not
    # spin either, so the same four sites have to know the word.
    check("sync: cae_agent.STATUS_BY_RC[7] = answered",
          re.search(r'7:\s*"answered"', ca) is not None)
    check("sync: runner.TERMINAL_STATUSES has answered",
          re.search(r'TERMINAL_STATUSES\s*=\s*\([^)]*"answered"[^)]*\)', rn) is not None)
    check("sync: app.js badge for answered", 'case "answered"' in js)
    wf_src = _read(HERE / "workflow.py")
    check("sync: a resumed deviation returns 6, not 5",
          '{"done": 0, "deviation": 6}.get(status, 5)' in wf_src)
    check("wiring: web engine passthrough",
          'ENGINES = ("auto", "loop", "workflow")' in rn
          # the web default must NOT read cfg["engine"] (that is the CLI "loop")
          and 'or "auto"' in rn and 'cfg.get("engine")' not in rn
          and "engine not in R.ENGINES" in sv and '"engine"' in sv)
    check("wiring: engine switch + resume + auto-approve present",
          'engine not in ("auto", "loop", "workflow")' in ca and "WF.run_workflow(" in ca
          and '"--auto-approve"' in ca and '"--resume"' in ca)
    check("wiring: engine default stays loop",
          '"engine": "loop"' in ca
          and re.search(r'CAE_AGENT_ENGINE', ca) is not None)


    # ================= knife 4: injection / gates / repair =================
    _knife4(tmp, policy, plate_card, CLEAN_JOB, DRV_LOG, _mk_solve_ctx, FakeBus)


def _knife4(tmp, policy, plate_card, CLEAN_JOB, DRV_LOG, mk_solve_ctx, FakeBus):
    """Knife 4: recipe repair rendering, N5/N7/N8 routing, [SIMULATED] carriers.

    Kept in one function so the knife-4 surface is readable in one place; it
    shares the helpers ``_tests`` already built (a temp dir, the shipped policy,
    the plate card and the programmable solver ctx).
    """
    import failure_modes as FM

    # ---- 1. the mesh recipe really drives the rendered chunk ---------------
    def _ctx_with_repair(repair=None):
        c = WF._Ctx({"run_dir": str(tmp)}, None, None, FakeBus(), None, None,
                    copy.deepcopy(policy), None)
        w = st.new_state("run_recipe", "plate", tmp)
        w["task_card"] = plate_card
        if repair:
            w["repair"] = repair
        c.wf = w
        return c

    base = _ctx_with_repair()
    mesh_code = base.code("mesh")
    check("recipe: the default render is the calibrated HEX recipe",
          "elemShape=HEX" in mesh_code and "size=3.0" in mesh_code
          and "@@" not in mesh_code, mesh_code[:120])
    recipe = base.mesh_recipe
    check("recipe: no repair -> the policy preset, marked calibrated",
          recipe["preset_key"] == plate_card["mesh_plan"]["preset"]
          and recipe["calibrated"] is True and recipe["seed_scale"] == 1.0, recipe)

    tet = _ctx_with_repair({"mesh_preset": "inject_tet_family"}).code("mesh")
    check("recipe: @@SHAPE@@ really reaches the kernel (HEX -> TET, C3D4, FREE)",
          "elemShape=TET" in tet and "elemCode=C3D4" in tet
          and "technique=FREE" in tet and "elemShape=HEX" not in tet, tet[:300])

    scaled = _ctx_with_repair({"seed_scale": 0.7, "arc_scale": 0.7})
    code_scaled = scaled.code("mesh")
    check("recipe: a 0.7 seed scale renders 2.1 / 0.56 with no float noise",
          "size=2.1" in code_scaled and "size=0.56" in code_scaled
          and "2.09999" not in code_scaled, code_scaled[:160])

    no_arc = _ctx_with_repair({"arc_refine": False, "seed_scale": 4.0})
    code_no_arc = no_arc.code("mesh")
    check("recipe: arc_refine=false makes the hole edge use the global seed",
          code_no_arc.count("size=12.0") >= 2 and "size=3.2" not in code_no_arc,
          code_no_arc[:160])

    mem = _ctx_with_repair({"job_memory_mb": 1024})
    check("recipe: an absolute memory request reaches the submit chunk",
          mem.memory_mb == 1024 and "memory=1024" in mem.code("submit"),
          mem.code("submit")[:120])

    # ---- 2. applying a repair cannot compound two rungs -------------------
    c_ap = _ctx_with_repair({"seed_scale": 0.7})
    c_ap.node = "N8"
    c_ap.wf["retry"] = {"mesh": 1}
    before = c_ap.apply_repair(FM.plan_repair(
        {"kind": "mesh", "route": "a", "target": "N4b", "counter": "mesh",
         "evidence": "test"}, 2, policy))
    check("repair: apply_repair returns the state it replaced (for the audit trail)",
          before.get("seed_scale") == 0.7, before)
    c_ap2 = _ctx_with_repair({"seed_scale": 0.7, "arc_scale": 0.7})
    c_ap2.node = "N8"
    c_ap2.apply_repair(FM.plan_repair(
        {"kind": "mesh", "route": "a", "target": "N4b", "counter": "mesh",
         "evidence": "test"}, 1, policy))
    check("repair: a preset switch clears the old scale (no undescribed mesh)",
          "seed_scale" not in (c_ap2.wf.get("repair") or {})
          and c_ap2.wf["repair"].get("mesh_preset")
          == (policy["repair"]["mesh"]["steps"][0]["to"]),
          c_ap2.wf.get("repair"))
    check("repair: every applied rung lands in repair_log with its changes",
          bool(c_ap.wf.get("repair_log")) and
          bool(c_ap.wf["repair_log"][-1].get("changes")), c_ap.wf.get("repair_log"))

    # over-budget: no half-applied state, no log growth
    c_over = _ctx_with_repair()
    c_over.node = "N8"
    c_over.wf["retry"] = {"mesh": 99}
    hop_over = asyncio.run(c_over.repair_and_retry(
        {"kind": "mesh", "route": "a", "target": "N4b", "counter": "mesh",
         "evidence": "test"}, "test"))
    check("repair: out of budget -> N12 with no repair applied and no log entry",
          hop_over.next == "N12" and not (c_over.wf.get("repair_log") or [])
          and not (c_over.wf.get("repair") or {}), (hop_over.next, c_over.wf.get("repair")))

    # ---- 3. N5 writes the same diagnosis shape N8 does -------------------
    c_n5 = WF._Ctx({"run_dir": str(tmp)}, None, None, FakeBus(), None, None,
                   copy.deepcopy(policy), None)
    w5 = st.new_state("run_n5", "plate", tmp)
    w5["task_card"] = plate_card
    w5["bc_summary"] = {"step": "Step-1", "bc": "BC-Fixed", "load": "Load"}
    w5["mesh_report"] = {"status": "draft", "elements": 100}
    c_n5.wf = w5
    c_n5.node = "N5"
    c_n5.node_cfg = {"on_fail": {"target": "N12"}}

    # Drive the FAIL branch directly: N5's verdict comes from the mesh gate, so
    # the interesting part is the shared decision helper, not the chunk.
    diag_n5 = {"kind": "mesh", "route": "a", "target": "N4b", "counter": "mesh",
               "evidence": "mesh gate FAIL: elements", "needle": "",
               "channel": "mesh_gate", "order_index": FM.DECISION_ORDER.index("mesh"),
               "confidence": "verified"}
    hop_n5 = asyncio.run(WF._route_failure(c_n5, diag_n5, "mesh quality FAIL: test",
                                          source="N5"))
    check("N5: a gate failure writes the same diagnosis shape N8 does",
          (w5.get("diagnosis") or {}).get("route") == "a"
          and w5["diagnosis"].get("source") == "N5"
          and w5["diagnosis"].get("ts"), w5.get("diagnosis"))
    check("N5: the hop is still N4b/retry and the counter is still mesh",
          hop_n5.next == "N4b" and hop_n5.status == "retry"
          and w5["retry"]["mesh"] == 1, (hop_n5.next, hop_n5.status, w5.get("retry")))
    check("N5: the repair is announced before the reflow, not after",
          bool(w5.get("repair_log")) and w5["repair_log"][-1]["kind"] == "mesh",
          w5.get("repair_log"))

    # ---- 4. calibration comparability: the recipe's own flag, not the card --
    # The authority is `n4b_presets.<key>.calibrated` folded through
    # `_effective_recipe`.  It must NOT be the frozen card: policy-level
    # injection rewrites tasks.<t>.mesh_preset BEFORE N2 freezes the card, so
    # the card carries the injected recipe.  The case below is the exact R1b
    # regression (2026-10-26): injecting the tetrahedral preset made the card
    # declare C3D4, the repair restored C3D20R, and the old card comparison
    # called the restored mesh "off-calibration" forever -- rc=6 on numbers that
    # were 5.5e-08 from the reference.
    def _cal_state(repair=None, task_preset=None):
        pol = copy.deepcopy(policy)
        if task_preset:
            pol["tasks"]["plate_hole"]["mesh_preset"] = task_preset
        c = WF._Ctx({"run_dir": str(tmp)}, None, None, FakeBus(), None, None, pol, None)
        w = st.new_state("run_cal", "plate", tmp)
        w["task_card"] = WF.build_card(TS.plate_default_spec(), "spec", pol)
        if repair:
            w["repair"] = repair
        c.wf = w
        return WF._calibration_state(c)

    check("calibration: an untouched run is comparable to the reference",
          _cal_state()[0] is True, _cal_state())
    check("calibration: the injected coarse mesh is NOT comparable",
          _cal_state(task_preset="inject_no_partition_sweep")[0] is False)
    check("calibration: repairing back to the verified recipe restores comparability",
          _cal_state({"mesh_preset": "sweep_hex_quarter"},
                     "inject_no_partition_sweep")[0] is True,
          _cal_state({"mesh_preset": "sweep_hex_quarter"},
                     "inject_no_partition_sweep"))
    _r1b = _cal_state({"mesh_preset": "sweep_hex_quarter"}, "inject_tet_family")
    check("calibration: a tet card + a hex repair IS comparable (R1b regression)",
          _r1b[0] is True, _r1b)
    check("calibration: ... and the tet card with NO repair is not",
          _cal_state(task_preset="inject_tet_family")[0] is False)
    check("calibration: the reasons name the recipe, never the card",
          "declared" not in " ".join(_r1b[1])
          and "calibrated" in " ".join(
              _cal_state(task_preset="inject_tet_family")[1]),
          _cal_state(task_preset="inject_tet_family"))
    check("calibration: a scaled seed invalidates it",
          _cal_state({"seed_scale": 0.7, "arc_scale": 0.7})[0] is False)
    check("calibration: a first-order family invalidates it",
          _cal_state({"mesh_preset": "sweep_hex_quarter_c3d8r"})[0] is False)
    check("calibration: a tetrahedral family invalidates it",
          _cal_state({"mesh_preset": "inject_tet_family"})[0] is False)

    # ---- 4b. the report describes the mesh that RAN ----------------------
    # R1b published "7092 单元 / 36457 节点, C3D4 (FREE + DEFAULT)" because the
    # element type came from the frozen card while the counts came from the
    # render.  Half-true is worse than either half: the counts made the line
    # look authoritative and the element type was the recipe the repair undid.
    def _rep(mesh_report, task_preset=None):
        pol = copy.deepcopy(policy)
        if task_preset:
            pol["tasks"]["plate_hole"]["mesh_preset"] = task_preset
        w = st.new_state("run_rep2", "plate", tmp)
        w["task_card"] = WF.build_card(TS.plate_default_spec(), "spec", pol)
        if mesh_report:
            w["mesh_report"] = mesh_report
        w["result_summary"] = {
            "status": "PASS", "expect": {"tol": 0.01}, "deviation": {},
            "raw": {}, "odb": "D:/x/PlateHoleHex.odb",
            "metrics": {"primary": {"key": "KT_gross", "value": 3.011},
                        "secondary": {"key": "U3_MIN_mm", "value": -2.72e-4}}}
        return WF.report_text(w)

    _mr_ran = {"elements": 7092, "nodes": 36457, "elem_type": "C3D20R",
               "preset_key": "sweep_hex_quarter", "elem_shape": "HEX",
               "technique": "SWEEP", "algorithm": "ADVANCING_FRONT",
               "seed": 3.0, "seed_arc": 0.8, "quality": {"verdict": "PASS"}}
    _r_hex = _rep(_mr_ran, "inject_tet_family")
    check("report: the mesh line describes the render, not the card",
          "7092 单元" in _r_hex and "C3D20R" in _r_hex and "C3D4" not in _r_hex,
          _r_hex)
    check("report: ... including the header's element-family clause",
          "全六面体" in _r_hex, _r_hex)
    _mr_tet = {"elements": 49952, "nodes": 78000, "elem_type": "C3D4",
               "preset_key": "inject_tet_family", "elem_shape": "TET",
               "technique": "FREE", "algorithm": "DEFAULT",
               "seed": 1.0, "seed_arc": 1.0, "quality": {"verdict": "PASS"}}
    _r_tet = _rep(_mr_tet, "inject_tet_family")
    check("report: a tet mesh is never called 全六面体",
          "全四面体" in _r_tet and "全六面体" not in _r_tet, _r_tet)
    _r_none = _rep(None, "inject_tet_family")
    check("report: with no render recorded the card is the fallback",
          "C3D4" in _r_none and "全四面体" in _r_none, _r_none)

    # ---- the report explains where each KT number came from --------------
    # A three-level run prints the criteria deviation on the REFERENCE level and
    # the anchor comparison on the FINEST level.  Two different KT values, both
    # correct, and without a line saying so they read as a contradiction.
    _qwf = {"study": {"tags": ["M1", "M2", "M3"], "reference": "M2"},
            "result_summary": {"verification": {"levels": {"L3": {
                "status": "achieved", "measured_source": "finest_raw",
                "measured": 3.056756}}}}}
    _ql = WF._level_quote_lines(_qwf)
    check("report: the two KT numbers are explained, not left to look like a clash",
          len(_ql) == 1 and "基准档 M2" in _ql[0] and "最细档 M3" in _ql[0]
          and "3.056756" in _ql[0], _ql)
    _qwf["result_summary"]["verification"]["levels"]["L3"]["measured_source"] = "extrapolated"
    _ql2 = WF._level_quote_lines(_qwf)
    check("report: ... and when L3 used the extrapolation, it says that instead",
          len(_ql2) == 1 and "三点外推" in _ql2[0], _ql2)
    _qwf["study"]["tags"] = ["M1"]
    check("report: a single-level package gets no such line",
          WF._level_quote_lines(_qwf) == [], WF._level_quote_lines(_qwf))

    # ---- 4c. a failure names the level that failed -----------------------
    # The old line hardcoded L4 and fell back to the literal string
    # "cross-channel mismatch", so an L3 anchor miss was reported as a channel
    # disagreement while the console said the channels agreed (R1b).
    def _dd(**rows):
        return WF._deviation_detail({"levels": rows})

    check("attribution: an L3 anchor miss is named L3, not L4",
          _dd(L3={"status": "failed", "hard": True, "reason": "out of band"},
              L4={"status": "achieved", "note": "agree"}).startswith("L3"),
          _dd(L3={"status": "failed", "hard": True, "reason": "out of band"},
              L4={"status": "achieved", "note": "agree"}))
    check("attribution: a passing L4 is never blamed for a failure",
          "cross-channel" not in _dd(L3={"status": "failed", "hard": True,
                                         "reason": "out of band"},
                                     L4={"status": "achieved", "note": "agree"}))
    check("attribution: an L4 mismatch still reports L4",
          _dd(L4={"status": "failed", "reason": "bypass mismatch"})
          .startswith("L4 failed: bypass mismatch"))
    check("attribution: the lowest hard failure wins",
          _dd(L1={"status": "failed", "hard": True, "reason": "reaction"},
              L3={"status": "failed", "hard": True, "reason": "band"})
          .startswith("L1"))
    check("attribution: a reasonless row says so instead of inventing one",
          "no reason recorded" in _dd(L3={"status": "failed", "hard": True}))

    # ---- 4d. an off-calibration mesh caps L3, it does not accuse ----------
    _tp = {"third_party": {"kind": "literature", "expected_value": 3.0234922,
                           "band": 0.02, "target_metric": "KT_gross"}}
    _void = WF.V.l3_status(True, _tp, ["analytical", "literature"], False,
                        measured=3.011053467,
                        calibration_void="preset 'inject_tet_family' is not flagged calibrated")
    check("ladder: an off-calibration mesh caps L3 at unavailable",
          _void["status"] == "unavailable" and not _void.get("hard"),
          _void)
    check("ladder: ... and says why, in the calibration's own words",
          "not flagged calibrated" in str(_void.get("reason")), _void)
    check("ladder: ... instead of claiming 'deviation exceeds tol'",
          "exceeds tol" not in str(_void.get("reason")), _void)
    check("ladder: without calibration_void the same numbers DO fail hard",
          WF.V.l3_status(True, _tp, ["analytical", "literature"], False,
                          measured=3.011053467).get("hard") is True)

    # ---- 3b. N5 judges the readback against the EFFECTIVE recipe ----------
    # R1 (2026-10-26) burned all three mesh retries because N5 kept demanding
    # the tetrahedral element type the frozen card declared, after the repair
    # had legitimately restored C3D20R.  The card records what was requested;
    # the recipe records what was rendered.  (Mesh gate switched off here so the
    # readback checks are the only checks in play.)
    def _mk_n5_ctx(readback, repair=None, preset=None):
        pol = copy.deepcopy(policy)
        pol["tasks"]["plate_hole"]["mesh_gate"] = False
        if preset:
            pol["tasks"]["plate_hole"]["mesh_preset"] = preset
        c = WF._Ctx({"run_dir": str(tmp)}, None, None, FakeBus(), None, None, pol, None)
        w = st.new_state("run_n5b", "plate", tmp)
        w["task_card"] = WF.build_card(TS.plate_default_spec(), "spec", pol)
        w["bc_summary"] = {"step": "Step-1", "bc": "BC-Fixed", "load": "Load"}
        if repair:
            w["repair"] = repair
        c.wf = w
        c.node = "N5"
        c.node_cfg = {"on_fail": {"target": "N12"}}
        c.mesh_readback = readback

        async def _call(name, args):
            return json.dumps({"ok": True, "return_value": dict(readback)}), True, "ok"

        c.call = _call
        return c

    c_rb_ok = _mk_n5_ctx({"elements": 7092, "nodes": 36457, "elem_type": "C3D20R"},
                         repair={"mesh_preset": "sweep_hex_quarter"},
                         preset="inject_tet_family")
    hop_rb = asyncio.run(WF.node_n5(c_rb_ok))
    check("N5: a repair that restores the verified recipe passes the readback gate",
          hop_rb.next == "HITL-B"
          and (c_rb_ok.wf["mesh_report"] or {}).get("status") == "PASS",
          (hop_rb.next, c_rb_ok.wf["mesh_report"].get("status")))
    c_rb_bad = _mk_n5_ctx({"elements": 7092, "nodes": 36457, "elem_type": "C3D4"})
    hop_rb_bad = asyncio.run(WF.node_n5(c_rb_bad))
    check("N5: a readback that contradicts the effective recipe still fails",
          hop_rb_bad.next == "N4b" and hop_rb_bad.status == "retry"
          and "elem_type == C3D20R" in (hop_rb_bad.detail or ""),
          (hop_rb_bad.next, hop_rb_bad.detail))

    # ---- 5. N7: memory dies fast, a stall needs frozen bytes + a lock -----
    def _mk_stall_ctx(msg_bytes, poll_over=None):
        pol = copy.deepcopy(policy)
        pol.setdefault("poll", {}).update({"interval_s": 0.002, "timeout_s": 0.06,
                                           "startup_grace_s": 0.0, "log_every_n": 1,
                                           "stall_window_s": 0.0, "stall_min_polls": 3,
                                           "stall_read_every_n": 1, "max_polls": 4000})
        pol["poll"].update(poll_over or {})
        c = WF._Ctx({"run_dir": str(tmp)}, None, None, FakeBus(), None, None, pol, None)
        w = st.new_state("run_stall", "plate", tmp)
        w["task_card"] = plate_card
        w["job"] = dict(CLEAN_JOB)
        c.wf = w
        c.node = "N7"
        c.node_cfg = {"on_fail": {"target": "N12"}}
        seen, idx = [], [0]

        async def _call(name, args):
            fn = str((args or {}).get("name") or "")
            seen.append(name if name != "read_run_file" else fn)
            if name != "read_run_file":
                return json.dumps({"ok": True, "return_value": {}}), True, "ok"
            if fn.endswith(".lck"):
                return json.dumps({"exists": True, "text": "", "flags": []}), True, "ok"
            if fn.endswith(".msg"):
                i = min(idx[0], len(msg_bytes) - 1)
                idx[0] += 1
                return json.dumps({"exists": True, "text": " ***WARNING: TIME "
                                   "INCREMENT REQUIRED IS LESS THAN THE MINIMUM",
                                   "flags": [], "bytes": msg_bytes[i]}), True, "ok"
            if fn.endswith(".log"):
                return json.dumps({"exists": True, "text": "", "flags": [],
                                   "bytes": 4096}), True, "ok"
            return json.dumps({"exists": True, "text": "", "flags": [],
                               "bytes": 0}), True, "ok"

        c.call = _call
        c.seen = seen
        return c

    # 1024 -> 2048 is one real byte-count move before the freeze.  Without it
    # the triple never moved and the verdict must be TIMEOUT, not STALLED --
    # see the check below and the 2026-11-03 R_t20 incident in workflow.py.
    c_stall = _mk_stall_ctx([1024, 2048] + [2048] * 200)
    hop_stall = asyncio.run(WF.node_n7(c_stall))
    check("N7: a triple that moved and then froze, with a held .lck, is a stall",
          c_stall.wf["job"].get("outcome") == "STALLED" and hop_stall.next == "N8"
          and hop_stall.status == "fail",
          (c_stall.wf["job"].get("outcome"), hop_stall.next))
    check("N7: the stall record carries the byte triple and the lock state",
          (c_stall.wf["job"].get("stall") or {}).get("sizes") == [0, 2048, 4096]
          and c_stall.wf["job"]["stall"].get("lck") is True,
          c_stall.wf["job"].get("stall"))
    check("N7: the stall sample is local disk only (no bridge tool in the loop)",
          all(n in ("PlateHoleHex.sta", "PlateHoleHex.msg", "PlateHoleHex.log",
                    "PlateHoleHex.lck") for n in c_stall.seen), c_stall.seen)

    # The mirror case, and the one that cost a real run on 2026-11-03: files
    # that never move at all are NOT evidence of a stall.  A single-increment
    # linear-static solve is silent from start to finish, so this shape must
    # ride to the deadline rather than be declared dead.  R_t20's 36,630-element
    # M3 ran 208 s under exactly this shape and finished normally.
    c_silent = _mk_stall_ctx([2048] * 200)
    hop_silent = asyncio.run(WF.node_n7(c_silent))
    check("N7: a triple that never moved is NOT a stall (silence is normal)",
          c_silent.wf["job"].get("outcome") == "TIMEOUT"
          and not (c_silent.wf["job"].get("stall") or {}).get("stuck")
          and hop_silent.next == "N8",
          (c_silent.wf["job"].get("outcome"), hop_silent.next,
           (c_silent.wf["job"].get("stall") or {}).get("stuck")))

    c_grow = _mk_stall_ctx(list(range(1, 400)))
    hop_grow = asyncio.run(WF.node_n7(c_grow))
    check("N7: a growing .msg is never a stall (it times out instead)",
          c_grow.wf["job"].get("outcome") == "TIMEOUT",
          (c_grow.wf["job"].get("outcome"), hop_grow.next))

    c_cap = _mk_stall_ctx(list(range(1, 400)), {"max_polls": 5, "timeout_s": 60.0})
    hop_cap = asyncio.run(WF.node_n7(c_cap))
    check("N7: max_polls is a hard bound even when files keep growing",
          c_cap.wf["job"].get("outcome") == "POLL_LIMIT" and hop_cap.next == "N8",
          (c_cap.wf["job"].get("outcome"), hop_cap.next))

    c_mem = mk_solve_ctx({"PlateHoleHex.log":
                          "Abaqus Error: THE REQUESTED MEMORY CANNOT BE ALLOCATED\n"},
                         CLEAN_JOB)
    t_mem = time.time()
    hop_mem = asyncio.run(WF.node_n7(c_mem))
    check("N7: a memory death stops the loop on the first poll, not after 300 s",
          c_mem.wf["job"].get("outcome") == "MEMORY_FAILED"
          and c_mem.wf["job"].get("failure_kind") == "memory"
          and (time.time() - t_mem) < 1.0, c_mem.wf["job"].get("outcome"))

    # ---- 5. N8: memory and stall routes end differently ------------------
    c_m8 = mk_solve_ctx({"PlateHoleHex.log":
                         "Abaqus Error: THE REQUESTED MEMORY CANNOT BE ALLOCATED\n"},
                        CLEAN_JOB)
    c_m8.node = "N8"
    hop_m8 = asyncio.run(WF.node_n8(c_m8))
    check("N8: a memory death re-submits with a smaller absolute request",
          hop_m8.next == "N6" and (c_m8.wf.get("diagnosis") or {}).get("route") == "m"
          and c_m8.wf["retry"]["solve"] == 1
          # Knife 7 fixed the ladder: rung 1 used to repeat the original 2048 MB
          # (a no-op resubmit) and rung 2 went to 1024. It now starts BELOW the
          # original, because this is a shared workstation and raising a request
          # starves somebody else's CAE.
          and c_m8.wf["repair"].get("job_memory_mb") == 1024,
          (hop_m8.next, c_m8.wf.get("diagnosis"), c_m8.wf.get("repair")))
    check("N8: the memory rung is strictly smaller than the request that failed",
          int(c_m8.wf["repair"]["job_memory_mb"])
          < int(c_m8.wf.get("job_preflight", {}).get("job", {}).get("memory_mb")
                or c_m8.wf["job"].get("memory_mb") or 10 ** 9),
          (c_m8.wf["repair"].get("job_memory_mb"),
           c_m8.wf["job"].get("memory_mb")))

    c_s8 = mk_solve_ctx({"PlateHoleHex.log":
                         "Abaqus Error: Unable to delete file(s) (['x.msg',],).\n",
                         "PlateHoleHex.lck": ""},
                        {"name": "PlateHoleHex"})
    c_s8.node = "N8"
    c_s8.wf["job"]["stall"] = {"stuck": True, "window_s": 180.0, "static_polls": 72}
    hop_s8 = asyncio.run(WF.node_n8(c_s8))
    check("N8: a stall goes to a human and burns no solve budget",
          hop_s8.next == "N12" and c_s8.wf["retry"]["solve"] == 0
          and (c_s8.wf.get("diagnosis") or {}).get("route") == "s",
          (hop_s8.next, c_s8.wf.get("diagnosis")))

    # ---- 6. [SIMULATED] -- four carriers, and zero when not injected -----
    import os as _os
    keys = ("CAE_AGENT_INJECTION", "CAE_AGENT_INJECTION_DETAIL")
    saved = dict((k, _os.environ.get(k)) for k in keys)
    try:
        for k in keys:
            _os.environ.pop(k, None)
        check("sim: nothing is simulated unless the environment says so",
              WF.simulation_info() == {}, WF.simulation_info())
        _os.environ["CAE_AGENT_INJECTION"] = "no_partition_sweep"
        _os.environ["CAE_AGENT_INJECTION_DETAIL"] = "policy preset pointer"
        info = WF.simulation_info()
        check("sim: the marker names the fault and its detail",
              info["active"] is True and info["kind"] == "no_partition_sweep"
              and info["detail"] == "policy preset pointer", info)

        w_plain = st.new_state("run_plain", "plate", tmp)
        w_plain["task_card"] = plate_card
        w_plain["result_summary"] = {"status": "PASS", "metrics": {}, "expect": {}}
        plain_report = WF.report_text(w_plain)
        check("sim: a clean run's report carries no banner and no repair block",
              "[SIMULATED]" not in plain_report and "回炉" not in plain_report)

        w_sim = copy.deepcopy(w_plain)
        w_sim["simulation"] = info
        sim_report = WF.report_text(w_sim)
        check("sim: the banner is the FIRST line of the report",
              sim_report.splitlines()[0].startswith("[SIMULATED]")
              and "no_partition_sweep" in sim_report.splitlines()[1],
              sim_report.splitlines()[:2])

        w_rep = copy.deepcopy(w_plain)
        w_rep["repair"] = {"mesh_preset": "sweep_hex_quarter"}
        w_rep["retry"] = {"mesh": 1, "solve": 0}
        w_rep["repair_log"] = [{"station": "N5", "kind": "mesh", "action": "preset",
                                "changes": [{"field": "preset",
                                             "from": "inject_no_partition_sweep",
                                             "to": "sweep_hex_quarter"}],
                                "why": "restore the verified recipe",
                                "attempt": 1}]
        w_rep["result_summary"] = dict(w_plain["result_summary"],
                                       repair={"log": w_rep["repair_log"],
                                               "calibration_valid": True,
                                               "recipe": {"preset_key": "sweep_hex_quarter",
                                                          "seed": 3.0, "seed_arc": 0.8,
                                                          "elem_shape": "HEX",
                                                          "elem_type": "C3D20R"}})
        rep_report = WF.report_text(w_rep)
        check("report: a repaired run says how many times and what changed",
              "回炉 1 次" in rep_report and "inject_no_partition_sweep -> "
              "sweep_hex_quarter" in rep_report and "判据有效" in rep_report,
              [ln for ln in rep_report.splitlines() if "回炉" in ln][:1])

        # the four carriers, by source inspection (a real run writes them)
        wf_src = _read(HERE / "workflow.py")
        check("sim: state / result_summary / archive / report all carry the marker",
              'wf.setdefault("simulation", simulation_info())' in wf_src
              and '"simulation": wf.get("simulation")' in wf_src
              and '_simulation_banner(sim) + lines' in wf_src
              and 'simulated=bool(' in wf_src)

        # result_summary carries the repair block + calibration verdict.
        # Knife 7 moved the writer from node_n9's tail into _publish_result, so
        # the old source-text assertion stopped matching.  Replaced with the file
        # a human actually reads: a run whose recipe moved off calibration must
        # SAY so there and must not stamp a bare PASS on it.
        w_cal = st.new_state("run_cal2", "plate", tmp)
        w_cal["task_card"] = WF.build_card(TS.plate_default_spec(), "spec", policy)
        w_cal["reference_metrics"] = {
            "raw": {}, "calibration_ok": False,
            "calibration_reasons": ["seed scaled by 0.7"],
            "deviation": {"primary": None, "secondary": None,
                          "tol": 0.01, "max_ratio": None},
            "expect": {"primary": 3.011053467, "secondary": -2.72e-04}}
        c_cal = WF._Ctx({"run_dir": str(tmp)}, None, None, FakeBus(), None, None,
                        copy.deepcopy(policy), None)
        c_cal.wf = w_cal
        c_cal.node = "N9b"
        WF._publish_result(c_cal, {},
                           "PASS(no-calibration: mesh repaired off the calibrated recipe)",
                           "", {"levels": {}})
        _rs = c_cal.wf.get("result_summary") or {}
        check("sim: N9 records the repair block and the calibration verdict",
              (_rs.get("repair") or {}).get("calibration_valid") is False
              and str(_rs.get("status") or "").startswith("PASS(no-calibration")
              and (_rs.get("repair") or {}).get("calibration_reasons")
              == ["seed scaled by 0.7"],
              ((_rs.get("repair") or {}).get("calibration_valid"), _rs.get("status")))
    finally:
        for k, v in saved.items():
            if v is None:
                _os.environ.pop(k, None)
            else:
                _os.environ[k] = v

    # ---- 7. policy invariants the knife-4 design depends on --------------
    n8 = (policy.get("nodes") or {}).get("N8") or {}
    check("policy: N8 declares deterministic routing, not LLM judgement",
          n8.get("kind") == "det"
          and "no llm is involved" in str(n8.get("note") or "").lower(),
          (n8.get("kind"),))
    presets = policy.get("n4b_presets") or {}
    inject = dict((k, v) for k, v in presets.items() if k.startswith("inject_"))
    shipped_refs = [k for k, t in (policy.get("tasks") or {}).items()
                    if str(t.get("mesh_preset") or "").startswith("inject_")]
    check("policy: no shipped task points at an injection preset",
          bool(inject) and not shipped_refs, shipped_refs)
    check("policy: every injection preset declares a technique and an element family",
          all(p.get("technique") and p.get("elem_type") for p in inject.values()),
          [k for k, p in inject.items() if not (p.get("technique") and p.get("elem_type"))])
    ladder_bad = []
    for kind, block in (policy.get("repair") or {}).items():
        if not isinstance(block, dict) or "steps" not in block:
            continue
        for step in block["steps"]:
            if step.get("action") not in FM.ACTIONS:
                ladder_bad.append("%s: %s" % (kind, step.get("action")))
            if step.get("action") == "preset" and step.get("to") not in presets:
                ladder_bad.append("%s: unknown preset %s" % (kind, step.get("to")))
    check("policy: every repair rung is implemented and every target exists",
          not ladder_bad, ladder_bad)
    check("policy: a mesh restore rung never targets an injection preset",
          all(not str(s.get("to") or "").startswith("inject_")
              for b in (policy.get("repair") or {}).values()
              if isinstance(b, dict) for s in (b.get("steps") or [])
              if s.get("action") == "preset"))

    # ================= shell family (knife 17) ============================
    # Three places a new task family goes wrong while every NUMBER is right:
    #
    #   the report body   -- it silently renders the cube template, so a tube is
    #                        published under the words "立方体线性静力分析完成";
    #   the calibration   -- a hardcoded HEX test reads a correct S4R run as
    #                        "repaired off the calibrated recipe";
    #   L3 with no loop   -- ``measured`` came only from the study, so a package
    #                        declaring target 3 could never pass level 2.
    #
    # None of the three would fail a numeric assertion, which is exactly why they
    # are tested here by reading what a human would read.
    shell_spec = TS.shell_default_spec()
    shell_card = WF.build_card(shell_spec, "selftest", policy)
    wf_sh = st.new_state("run_shell", "x", tmp)
    wf_sh["task_card"] = shell_card
    ctx_sh = WF._Ctx({"run_dir": str(tmp)}, None, None, FakeBus(), wf_sh, None,
                     policy, None)

    ok_cal, why_cal = WF._calibration_state(ctx_sh)
    check("shell: the calibration gate accepts the shape this package declares",
          ok_cal, why_cal)

    # The waiver is not self-certifying: ``ANY`` without a reason is refused.
    pol_nw = copy.deepcopy(policy)
    pol_nw["tasks"]["shell_cyl"]["verification"].pop("calibration_why", None)
    ctx_nw = WF._Ctx({"run_dir": str(tmp)}, None, None, FakeBus(),
                     copy.deepcopy(wf_sh), None, pol_nw, None)
    ok_nw, why_nw = WF._calibration_state(ctx_nw)
    check("shell: calibration_shape=ANY without calibration_why is refused",
          (not ok_nw) and any("calibration_why" in w for w in why_nw), why_nw)

    # A package that declares nothing keeps the old HEX gate: adding this key to
    # the policy must not change what any existing card means.
    pol_hex = copy.deepcopy(policy)
    for k in ("calibration_shape", "calibration_why"):
        pol_hex["tasks"]["shell_cyl"]["verification"].pop(k, None)
    ctx_hex = WF._Ctx({"run_dir": str(tmp)}, None, None, FakeBus(),
                      copy.deepcopy(wf_sh), None, pol_hex, None)
    ok_hex, why_hex = WF._calibration_state(ctx_hex)
    check("shell: absent calibration_shape keeps the HEX gate",
          (not ok_hex) and any("HEX" in w for w in why_hex), why_hex)

    # ---- the report body -------------------------------------------------
    rv_sh = {"MISES_IP_MAX_MPa": 1.0000667671641,
             "U3_MIN_mm": -0.00714333495125175, "odb": "ShellCylS4R.odb"}
    wf_sh["mesh_report"] = {"elements": 3925, "nodes": 4082, "elem_type": "S4R",
                            "technique": "SWEEP", "algorithm": "DEFAULT",
                            "seed": 20.0, "elem_shape": "SHELL"}
    wf_sh["job"] = {"outcome": "COMPLETED", "polls": 3}
    l1cfg_sh = (shell_card["verification"]["levels"] or {}).get("L1") or {}
    wf_sh["finest_checks"] = {
        "l1": WF._l1_entry({"has_rf": True, "rf_sum": 7834.34706497192,
                            "set": "BOT_NODES",
                            "min_U3": rv_sh["U3_MIN_mm"],
                            "max_U_mag": abs(rv_sh["U3_MIN_mm"])},
                           shell_card["task_type"], shell_card["params"], l1cfg_sh),
        "l4": {"status": "achieved", "note": "stub"}}
    crit_sh = shell_card["criteria"]
    dev_s = WF._dev(rv_sh["U3_MIN_mm"], crit_sh["expect_u3"])
    wf_sh["reference_metrics"] = WF._reference_metrics(
        rv_sh, "MISES_IP_MAX_MPa", "U3_MIN_mm",
        rv_sh["MISES_IP_MAX_MPa"], rv_sh["U3_MIN_mm"],
        crit_sh["expect_mises"], crit_sh["expect_u3"], float(crit_sh["tol"]),
        crit_sh, None, dev_s, None, "PASS", "", True, [])
    wf_sh["result_summary"] = {
        "package": "shell_s4r", "units": crit_sh.get("units"),
        "metrics": {"primary": {"key": "MISES_IP_MAX_MPa", "label": "MISES_IP_MAX",
                                "unit": "MPa", "value": rv_sh["MISES_IP_MAX_MPa"]},
                    "secondary": {"key": "U3_MIN_mm", "label": "U3_MIN",
                                  "unit": "mm", "value": rv_sh["U3_MIN_mm"]}},
        "raw": rv_sh, "odb": rv_sh["odb"],
        "expect": {"primary": crit_sh["expect_mises"],
                   "secondary": crit_sh["expect_u3"],
                   "tol": float(crit_sh["tol"]), "exact": True,
                   "scaled_by": None, "degraded_reason": None},
        "deviation": {"primary": None, "secondary": dev_s, "max_ratio": None,
                      "tol": float(crit_sh["tol"]), "authorized": True,
                      "auth_level": None, "mesh_verdict": None, "auth_why": ""},
        "status": "PASS", "status_detail": "",
        "calibration_ok": True, "calibration_reasons": []}
    lines_sh = WF._report_lines(wf_sh)
    body_sh = "\n".join(lines_sh)
    check("shell report: the header says tube, not cube",
          lines_sh and lines_sh[0].startswith("[workflow] 圆筒"), lines_sh[:1])
    miss_sh = [w for w in ("R_mid", "2*pi*R_mid*t", "sumRF3", "L2: WAIVED")
               if w not in body_sh]
    check("shell report: prints R_mid, the area identity, sumRF3 and the L2 waiver",
          not miss_sh, miss_sh)
    check("shell report: no cube or plate wording leaked in",
          ("立方体" not in body_sh) and ("带孔板" not in body_sh))

    # ---- L3 without a level loop -----------------------------------------
    vsum_sh = asyncio.run(WF._verification_summary(ctx_sh, rv_sh, "PASS"))
    wf_sh["result_summary"]["verification"] = vsum_sh
    l3_sh = (vsum_sh.get("levels") or {}).get("L3") or {}
    l2_sh = (vsum_sh.get("levels") or {}).get("L2") or {}
    check("shell: L3 is reachable with no level loop and says 单档实测",
          l3_sh.get("status") == "achieved"
          and l3_sh.get("measured_source") == "single_level"
          and "[单档实测]" in str(l3_sh.get("note")), l3_sh)
    # A waived rung is a decision, not a miss: the headline must not count it as
    # one (it said "验证到 L3 / 目标 3；未达成 1 项" -- the run reaching its target
    # and being told it fell short in the same sentence).
    import context_view as CV           # local on purpose: see the V note at top
    head_sh = CV.headline(wf_sh, policy)
    rep_sh = CV.report_lines(wf_sh, policy)
    check("shell: L2 is waived, and waived is not counted as a miss",
          l2_sh.get("status") == "waived"
          and "未达成" not in head_sh
          and any(l.startswith("- 未做（不是没通过）") for l in rep_sh),
          [head_sh, rep_sh])

    # ---- a repair may not leave the shell family --------------------------
    # The repair ladder's `preset` action is legitimate for hex<->tet.  For a
    # shell run it would try to mesh a part that has faces and no cells with
    # C3D4: the kernel rejects it four stations later with a message about
    # geometry, and the ladder spends budget learning something it could know
    # here.  Refused as a rung (nothing written into wf["repair"]).
    ctx_sh.node = "N5"
    ctx_sh.wf.pop("repair", None)
    _r = ctx_sh.apply_repair({"action": "preset", "kind": "mesh",
                              "params": {"to": "inject_tet_family"},
                              "changes": [], "why": "selftest", "applicable": True})
    check("shell repair: a solid preset is refused instead of applied",
          isinstance(_r, dict) and _r.get("applied") is False
          and "mesh_preset" not in (ctx_sh.wf.get("repair") or {}), _r)
    # The same rung on a HEX run must still work -- the guard is about the
    # family, not about the rung.
    wf_hex = st.new_state("run_hex_rep", "x", tmp)
    wf_hex["task_card"] = WF.build_card(TS.default_spec_for(TS.CAMEL), "selftest", policy)
    ctx_hex2 = WF._Ctx({"run_dir": str(tmp)}, None, None, FakeBus(), wf_hex, None,
                       policy, None)
    ctx_hex2.node = "N5"
    _r2 = ctx_hex2.apply_repair({"action": "preset", "kind": "mesh",
                                 "params": {"to": "inject_tet_family"},
                                 "changes": [], "why": "selftest", "applicable": True})
    check("shell repair: the guard does not block a hex run's family switch",
          (ctx_hex2.wf.get("repair") or {}).get("mesh_preset") == "inject_tet_family",
          _r2)

    # ---- L4 bypass keys must be vocabulary the reader actually speaks -----
    # The first shell run declared ["MISES", "mises_max"]; extract_results.py has
    # no such want (it writes MISES_IP_MAX), so abq2020.bat ran, read the ODB,
    # and returned values without that key.  L4 then said "bypass missing keys"
    # -> 'unavailable' -> the double-channel check quietly stopped checking,
    # ninety seconds and one solve after the typo.  The vocabulary is read out of
    # the reader itself, so there is still exactly one place that defines it.
    _reader = (ROOT / "scripts" / "extract_results.py").read_text(encoding="latin-1")
    _written = set(re.findall(r"values\['([A-Z][A-Z0-9_]*)'\]\s*=", _reader))
    _bad_items = []
    for _tname, _tentry in sorted(policy["tasks"].items()):
        _l4 = ((_tentry.get("verification") or {}).get("levels") or {}).get("L4") or {}
        for _it in (_l4.get("items") or []):
            _head = str((_it.get("bypass") or [""])[0])
            if _head not in _written:
                _bad_items.append("%s: %s -> %s" % (_tname, _it.get("key"), _head))
    check("policy: every L4 bypass key is one extract_results.py writes",
          not _bad_items, _bad_items)


def main():
    try:
        with tempfile.TemporaryDirectory(prefix="wf_selftest_") as td:
            _tests(Path(td))
    except Exception as exc:                        # noqa: BLE001 - reported
        import traceback
        traceback.print_exc()
        FAIL.append("selftest crashed: %s" % exc)
    print("\n%d passed, %d failed" % (len(PASS), len(FAIL)))
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
