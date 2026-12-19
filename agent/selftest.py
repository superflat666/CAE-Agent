#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Self-tests for the phase-3 agent (pure functions; no live Abaqus needed).

Run:  "<venv python>" agent/selftest.py
"""

from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import guardrails as G  # noqa: E402
from trace import Tracer, fmt_line  # noqa: E402

#: A run dir the tests make up.  It does not touch the disk -- it exists so a
#: pure function has something to render, and it must not name one
#: developer's drive in a checkout everyone can read.
TEST_RUN_DIR = "/tmp/cae_agent_test/runs"

PASS = []
FAIL = []


def check(name, condition, detail=""):
    (PASS if condition else FAIL).append(name)
    # str() the detail: several checks hand over a tuple of the values they
    # compared, and a FAILED one used to raise TypeError while printing --
    # i.e. the harness crashed exactly when it had something to report.
    shown = "" if (not detail or condition) else ("  <- " + str(detail))
    print("%-4s %s%s" % ("ok" if condition else "FAIL", name, shown))


def main() -> int:
    # ---- guardrails: blocking rules -------------------------------------
    verdict = G.screen_tool_call("submit_job", {})
    check("block submit_job", verdict and verdict[0] == "BLOCK")

    v = G.screen_tool_call("run_python", {"code": "j.waitForCompletion()"})
    check("block waitForCompletion", v and v[0] == "BLOCK")

    v = G.screen_tool_call("run_python", {"code": 'name = f"cube_{i}"'})
    check("block f-string", v and v[0] == "BLOCK")

    v = G.screen_tool_call("run_python", {"code": "print('hi')"})
    check("block print call", v and v[0] == "BLOCK")

    v = G.screen_tool_call("run_python", {"code": "print 'hi'"})
    check("block print statement", v and v[0] == "BLOCK")

    v = G.screen_tool_call("run_python", {"code": "import traceback\ntraceback.print_exc()"})
    check("block print_exc", v and v[0] == "BLOCK")

    v = G.screen_tool_call("run_python", {"code": "model_name = '\u7acb\u65b9\u4f53'"})
    check("block non-ascii", v and v[0] == "BLOCK")

    # ---- guardrails: allow / warn ---------------------------------------
    clean = ("from abaqus import mdb\n"
             "part = mdb.models['CubeAgent'].parts['Cube']\n"
             "result = {'elements': len(part.elements)}")
    v = G.screen_tool_call("run_python", {"code": clean})
    check("allow clean code", v is None, repr(v))

    warn = G.screen_tool_call("run_python",
                              {"code": "job.submit(consistencyChecking=False)"})
    check("warn missing _quiet", warn and warn[0] == "WARN", repr(warn))

    quiet = G.screen_tool_call(
        "run_python",
        {"code": "_quiet(lambda: job.submit(consistencyChecking=False))"})
    check("allow _quiet submit", quiet is None, repr(quiet))

    # printToFile must not be mistaken for print()
    v = G.screen_tool_call("run_python", {"code": "session.printToFile('a.png', session.png)"})
    check("allow printToFile", v is None, repr(v))

    # ---- guardrails: truncate / timeout ---------------------------------
    check("truncate short", G.truncate("abc", 4096) == "abc")
    long_text = "x" * 5000
    cut = G.truncate(long_text, 4096)
    check("truncate marker", "truncated 904 bytes of 5000" in cut, cut[-60:])
    check("clamp timeout down", G.clamp_timeout("run_python", 999) == 45.0)
    check("clamp timeout keep", G.clamp_timeout("run_python", 30) == 30.0)
    check("clamp timeout junk", G.clamp_timeout("run_python", "abc") == 45.0)

    # ---- harness: policy + gates (phase 4) ------------------------------
    import harness as H

    pol = H.load_policy(run_dir=TEST_RUN_DIR + "/selftest_run")
    check("policy timeout cap 45", pol["timeouts"]["cap"] == 45)
    check("policy per-tool <= 45",
          all(float(v) <= 45.0 for v in pol["timeouts"]["per_tool"].values()))
    check("guardrails table synced with policy",
          {k: float(v) for k, v in pol["timeouts"]["per_tool"].items()} == G.TIMEOUT_TABLE)
    check("policy run_dir injected first", pol["path_whitelist"]["roots"][0]
          == TEST_RUN_DIR + "/selftest_run")

    hr = H.Harness(pol, role="full")
    check("harness blocks submit_job", hr.check_call("submit_job", {})["decision"] == "block")
    check("harness blocks size=999",
          hr.check_call("run_python", {"code": "p.seedPart(size=999)"})["decision"] == "block")
    # The path is built from the policy's own root: the rule under test is
    # "a stale job file inside an allowed root may be removed", and a
    # hardcoded author path asserted the machine instead of the rule.
    _root = pol["path_whitelist"]["roots"][0]
    check("harness allows run_dir cleanup",
          hr.check_call("run_python",
                        {"code": "os.remove('%s/x/CubeAgent.lck')" % _root}
                        )["decision"] == "allow")
    check("harness blocks outside path",
          hr.check_call("run_python", {"code": "open('C:/Windows/x.txt')"}
                        )["decision"] == "block")
    hpre = H.Harness(pol, role="preprocess")
    check("harness preprocess cannot submit",
          hpre.check_call("run_python",
                          {"code": "job.submit(consistencyChecking=False)"})["decision"] == "block")
    kind, _desc = H.classify_exception(TimeoutError("timed out while waiting"))
    check("classify timeout", kind == "timeout")
    kind, _desc = H.classify_exception(ConnectionResetError("connection reset by peer"))
    check("classify transport", kind == "transport")

    # ---- trace ----------------------------------------------------------
    tmp = Path(tempfile.mkdtemp()) / "trace_selftest.jsonl"
    tracer = Tracer(tmp)
    tracer.tool_step(step=1, tool="run_python", args={"code": "x"}, args_bytes=10,
                     elapsed=0.5, result_bytes=99, ok=True, tag="",
                     short_result="result={'ok':True}")
    tracer.llm_step(1, "tool_calls", 100, 20)
    tracer.summary(status="done", steps=1, blocks=0, errors=0)
    lines = [json.loads(line) for line in tmp.read_text(encoding="utf-8").splitlines()]
    check("trace 3 lines", len(lines) == 3, str(len(lines)))
    check("trace tool step", lines[0]["tool"] == "run_python" and lines[0]["ok"] is True)
    check("trace summary", lines[-1]["type"] == "summary" and lines[-1]["status"] == "done")
    line = fmt_line(3, "run_python", 312, 4.21, 1126, True)
    check("screen line format", line.startswith("[03] run_python") and "ok=True" in line, line)

    # ---- events: bus envelope / console mapping / jsonl sink ------------
    import contextlib
    import io

    import events as E

    bus = E.EventBus("selftest_run")
    got = []
    bus.subscribe(got.append)

    def _boom(_e):
        raise RuntimeError("broken sink")

    bus.subscribe(_boom)  # must never kill emit()
    bus.emit("init.tools", n_tools=2, tools=["a", "b"])
    bus.emit("tool.finished", step=1, tool="run_python", args_bytes=10, elapsed_s=1.5,
             result_bytes=99, ok=True, tag="")
    check("bus envelope", [e["seq"] for e in got] == [1, 2]
          and got[0]["type"] == "init.tools" and got[0]["run_id"] == "selftest_run"
          and bool(got[0]["ts"]), json.dumps(got[0])[:80])
    check("broken sink swallowed", len(got) == 2)

    sink = E.ConsoleSink()
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        sink({"type": "init.tools", "n_tools": 2, "tools": ["a", "b"]})
        sink({"type": "tool.finished", "step": 3, "tool": "run_python", "args_bytes": 312,
              "elapsed_s": 4.21, "result_bytes": 1126, "ok": True, "tag": ""})
        sink({"type": "final", "content": "hello"})
        sink({"type": "run.summary", "status": "max_steps", "steps": 5})
        sink({"type": "bridge.alive"})
    text = buf.getvalue()
    expect_line = fmt_line(3, "run_python", 312, 4.21, 1126, True, "")
    check("console sink mapping",
          "[init] 2 MCP tools: a, b\n" in text and expect_line + "\n" in text
          and "=== FINAL ANSWER ===\nhello" in text
          and "[warn] max steps (5) reached" in text and "[init] bridge alive\n" in text,
          text.replace("\n", "|"))

    jpath = Path(tempfile.mkdtemp()) / "chat_selftest.jsonl"
    jsink = E.JsonlSink(jpath)
    jsink({"seq": 1, "type": "x", "v": 1})
    jsink({"seq": 2, "type": "y", "v": 2})
    jsink.close()
    jlines = [json.loads(x) for x in jpath.read_text(encoding="utf-8").splitlines()]
    check("jsonl sink roundtrip", len(jlines) == 2 and jlines[1]["type"] == "y")

    # exception groups (anyio/MCP task groups) must be unwrapped for the log
    try:
        raise ValueError("leaf cause")
    except ValueError as leaf:
        group = ExceptionGroup("unhandled errors in a TaskGroup", [leaf])
    desc = E.describe_exception(group)
    check("describe_exception unwraps groups",
          desc.startswith("ExceptionGroup -> ValueError: leaf cause"), desc)
    check("describe_exception plain", E.describe_exception(RuntimeError("boom")) == "RuntimeError: boom")

    # An exception whose message is empty (httpx raises ReadTimeout("")) must
    # still produce something a reader can act on.  Measured 2026-11-24: the
    # batch log and the web turn card both said "ReadTimeout: " with nothing
    # after the colon.
    class _Bare(Exception):
        def __init__(self):
            Exception.__init__(self, "")

    bare = E.describe_exception(_Bare())
    check("describe_exception never ends at a bare colon",
          bare.strip() and not bare.rstrip().endswith(":"), bare)
    check("...and names the type even with no message", "_Bare" in bare, bare)

    # ---- task spec (phase 4.5 param slice) ------------------------------
    import task_spec as TS

    spec0 = TS.default_spec()
    d0 = TS.derive(spec0)
    v0 = TS.prompt_vars(spec0)
    check("spec default 64 elements", d0["nelem"] == 64 and d0["seed"] == 0.25)
    check("spec fmt lengths", v0["EDGE"] == "1.0" and v0["SEED"] == "0.25" and v0["SHEET"] == "4.0")
    check("spec fmt material", v0["E_TABLE"] == "210.0e9" and v0["NU"] == "0.3"
          and v0["RHO"] == "7850.0" and v0["RHO_SHORT"] == "7850")
    check("spec fmt expect values",
          v0["EXPECT_MISES"] == "1.0684115e7" and v0["EXPECT_U"] == "4.76276e-5")

    if TS.PROMPT_BASELINE.is_file():
        _rend = TS.render_prompt(TS.GOLDEN_RUN_DIR, spec0)
        check("default render == golden default render",
              TS.PROMPT_BASELINE.read_text(encoding="utf-8") == _rend)

    spec2, _w = TS.normalize({"edge": 2.0})
    d2 = TS.derive(spec2)
    check("spec scaling u proportional", abs(d2["expect_u"] / d0["expect_u"] - 2.0) < 1e-12)
    check("spec scaling mises invariant", abs(d2["expect_mises"] - d0["expect_mises"]) < 1e-9)
    check("spec seed scales with edge", abs(d2["seed"] - 0.5) < 1e-12)

    spec4, _w = TS.normalize({"material": {"E": 100.0e9}})
    check("spec partial material merge",
          spec4["material"]["nu"] == 0.3 and spec4["material"]["E"] == 100.0e9)
    spec5, _w = TS.normalize({"material": "aluminum"})
    check("spec aluminum degrades criteria", TS.derive(spec5)["criteria_exact"] is False)

    bad, _w = TS.normalize({"edge": -1.0})
    _errs = TS.validate(bad)
    check("spec range check",
          bool(_errs) and "边长" in _errs[0] and "-1" in _errs[0], _errs)
    check("spec range check names the field in Chinese, not as a dict key",
          not any("edge" in e or "out of range" in e for e in _errs), _errs)
    try:
        TS.normalize({"material": "titanium"})
        check("spec unknown material refused", False)
    except ValueError:
        check("spec unknown material refused", True)
    try:
        TS.normalize({"task_type": "modal"})
        check("spec unknown task type refused", False)
    except ValueError:
        check("spec unknown task type refused", True)

    check("spec default-request detection",
          TS.is_default_request(None) and TS.is_default_request("")
          and TS.is_default_request("\u7b97\u4e2a 1m \u7acb\u65b9\u4f53\u9759\u529b")
          and not TS.is_default_request("2m cube"))

    # ---- knife 5: a reviewer's note is an EDIT of the confirmed card ------
    # Before this existed the note was re-parsed as a new request, so "受 100 MPa
    # 拉伸" (a load, no geometry) came back as `unsupported`, the run ended rc 4 and
    # the card never came back.  These checks pin the four rules that make editing
    # a frozen card safe.
    _pbase = TS.default_spec()
    _snapshot = json.loads(json.dumps(_pbase))
    _m, _ch, _err = TS.apply_patch(_pbase, {"pressure": 5.0e6})
    check("patch: one field changes, the geometry is inherited",
          _err is None and _ch == ["pressure"] and _m["pressure"] == 5.0e6
          and _m["edge"] == _pbase["edge"], (_ch, _m.get("edge")))
    check("patch: the confirmed card is not written through (pure function)",
          _pbase == _snapshot and _m is not _pbase)
    _m, _ch, _err = TS.apply_patch(_pbase, {"pressure": _pbase["pressure"]})
    check("patch: asking for the value it already has is a NO-OP, not an edit",
          _err is None and _ch == [] and _m == _pbase, (_ch, _err))
    _m, _ch, _err = TS.apply_patch(_pbase, {"pressure_m": 5})
    check("patch: a typo is refused and the editable list is spelled out",
          _err and "pressure_m" in _err and "pressure" in _err and _ch == [], _err)
    _m, _ch, _err = TS.apply_patch(_pbase, {"task_type": "plate_hole",
                                          "plate_len": 300.0})
    check("patch: changing the task type is refused, never merged",
          _err and _ch == [] and _m == _pbase, _err)
    _mat = TS._patch_material(_pbase["material"], "aluminum")
    check("patch: a material preset replaces the whole dict (no steel nu left behind)",
          _mat["name"] == "aluminum"
          and _mat["E"] == TS.MATERIAL_PRESETS["aluminum"]["E"]
          and _mat["nu"] == TS.MATERIAL_PRESETS["aluminum"]["nu"], _mat)
    _mat = TS._patch_material(_pbase["material"], {"E": 7.0e10})
    check("patch: half-specified numbers stop the old preset from keeping its name",
          _mat["name"] == "custom" and _mat["E"] == 7.0e10
          and _mat["nu"] == _pbase["material"]["nu"], _mat)
    # The one edit that no physics check can catch: "把压力改成 5" with no unit,
    # read as 5 Pa.  Self-consistent, 10^6 too small, and only visible twenty
    # seconds later as a deviation report -- so it is refused at the card.
    _m, _ch, _err = TS.apply_patch(_pbase, {"pressure": 5.0})
    check("patch: a four-decade unit mistake is refused while the human is looking",
          _err and "pressure" in _err and _ch == [] and _m == _pbase, _err)
    _pl = TS.plate_default_spec()
    _m, _ch, _err = TS.apply_patch(_pl, {"sigma": 20.0, "hole_dia": 24.0})
    check("patch: two plate fields at once, mesh seed untouched",
          _err is None and sorted(_ch) == ["hole_dia", "sigma"]
          and _m["seed_part"] == _pl["seed_part"], (_ch, _err))
    _lines = TS.describe_patch(_pl, _m, _ch)
    check("patch: the diff line carries the unit, so a human can spot a bad edit",
          len(_lines) == 2 and any("MPa" in ln and "20" in ln for ln in _lines),
          _lines)

    # ---- knife 11: the d/W curve, and why it is a curve -------------------
    # The anchor had to reproduce the value registered by hand in knife 3.6
    # before it was allowed to replace it: one number, one place.
    check("curve: r=0.1 reproduces the registered anchor",
          abs(TS.plate_kt_gross(0.1) - 3.0234922222) < 1e-9, TS.plate_kt_gross(0.1))
    check("curve: monotone over the registered range",
          all(TS.plate_kt_gross(a) < TS.plate_kt_gross(b)
              for a, b in zip([0.05, 0.1, 0.2, 0.3], [0.1, 0.2, 0.3, 0.4])),
          [round(TS.plate_kt_gross(r), 6) for r in (0.05, 0.1, 0.2, 0.3, 0.4)])
    _d01 = TS.derive(TS.plate_default_spec())
    check("curve: the calibrated plate gets anchor AND baseline",
          _d01["anchor_applies"] and _d01["criteria_exact"]
          and _d01["criteria_degraded_kind"] is None, _d01["criteria_degraded_kind"])
    check("curve: the anchor handed to L3 is the curve's number, not the stored one",
          _d01["provenance"]["third_party"]["expected_value"] == TS.plate_kt_gross(0.1),
          _d01["provenance"]["third_party"]["expected_value"])
    _big_hole = dict(TS.plate_default_spec())
    _big_hole["hole_dia"] = 60.0
    # Longer as well, because d=60 at the default L=300 sits 0.60 plate widths
    # from the grip -- measured +3.33% against Howland, outside the band, so the
    # curve refuses it (knife 11).  L=600 puts it back inside (1.35).
    _big_hole["plate_len"] = 600.0
    _d03 = TS.derive(_big_hole)
    check("curve: a bigger hole loses the baseline but keeps the anchor",
          _d03["criteria_exact"] is False and _d03["anchor_applies"] is True
          and _d03["criteria_degraded_kind"] == "no_baseline"
          and _d03["provenance"]["third_party"]["expected_value"] == TS.plate_kt_gross(0.3),
          (_d03["criteria_degraded_kind"], _d03["anchor_applies"]))
    _d60_short = TS.derive(dict(TS.plate_default_spec(), hole_dia=60.0))
    check("curve: the same bigger hole at L=300 has no anchor at all",
          _d60_short["anchor_applies"] is False
          and _d60_short["provenance"] is None
          and any("受载端" in r for r in _d60_short["anchor"]["reasons"]),
          _d60_short["anchor"]["reasons"])
    check("curve: no baseline means no expected number (never borrow the anchor)",
          _d03["expect_kt"] is None and _d03["expect_u3"] is None,
          (_d03["expect_kt"], _d03["expect_u3"]))
    # Similarity, not size: the 2D solution depends on d/W alone, so a
    # geometrically similar plate twice as large gets the same anchor.
    _scaled = {"task_type": "plate_hole", "plate_len": 600.0, "plate_wid": 400.0,
               "thick": 20.0, "hole_dia": 40.0, "seed_part": 3.0, "seed_arc": 0.8,
               "sigma": 10.0}
    _a_scaled = TS.plate_anchor(_scaled)
    check("curve: a similar plate twice the size gets the same anchor",
          _a_scaled["ok"] and abs(_a_scaled["kt_gross"] - TS.plate_kt_gross(0.1)) < 1e-12,
          _a_scaled.get("reasons"))
    # Three refusals, each for its own reason: this is the boundary of the claim.
    _r_out = dict(TS.plate_default_spec()); _r_out["hole_dia"] = 120.0
    _t_out = dict(TS.plate_default_spec()); _t_out["thick"] = 30.0
    _l_out = dict(TS.plate_default_spec()); _l_out["plate_len"] = 150.0
    for _label, _spec_out, _needle in (
            ("d/W above the range", _r_out, "超出曲线适用范围"),
            ("t/W outside the measured class", _t_out, "相似类"),
            ("the loaded end too close to the hole", _l_out, "受载端")):
        _a = TS.plate_anchor(_spec_out)
        check("curve: refuses %s" % _label,
              _a["ok"] is False and any(_needle in r for r in _a["reasons"]),
              _a["reasons"])
    check("curve: a refused anchor hands out no provenance",
          TS.derive(_t_out)["provenance"] is None
          and TS.derive(_t_out)["anchor_applies"] is False)
    # Knife 11 replaced "L/W >= 1.5" with the hole-edge-to-grip distance.  These
    # four assertions are the four runs, frozen: the old rule rated d=40@L=300
    # and d=40@L=600 identically, and the solver says they land on opposite
    # sides of the band (+2.19% vs +1.10%), so the rule has to tell them apart.
    for _label, _len, _dia, _margin, _want in (
            ("the calibrated plate (0.70)", 300.0, 20.0, 0.70, True),
            ("d=40 at L=300 (0.65) -- outside", 300.0, 40.0, 0.65, False),
            ("d=60 at L=300 (0.60) -- outside", 300.0, 60.0, 0.60, False),
            ("d=40 at L=600 (1.40) -- inside", 600.0, 40.0, 1.40, True),
            ("d=30 at L=300 (0.675) -- inside", 300.0, 30.0, 0.675, True)):
        _s = dict(TS.plate_default_spec()); _s["plate_len"] = _len; _s["hole_dia"] = _dia
        _a = TS.plate_anchor(_s)
        check("curve: edge margin %s is %s" % (_label, "admitted" if _want else "refused"),
              abs(_a.get("edge_margin", -1) - _margin) < 1e-9 and _a["ok"] is _want,
              (_a.get("edge_margin"), _a["ok"], _a["reasons"]))
    check("curve: the same plate lengthened keeps d/W and gains the anchor",
          TS.plate_anchor(dict(TS.plate_default_spec(), plate_len=600.0))["kt_gross"]
          == TS.plate_anchor(TS.plate_default_spec())["kt_gross"])

    # ---- a minus sign the extractor quietly deletes (knife 6, web case R4) --
    # 「孔直径 -20mm」 came back as hole_dia=20.0, which validate() has no reason to
    # reject: the run built a normal plate, passed every physics check and reported
    # rc=0.  Nothing in the spec can reveal this -- only the user's text can.
    check("sign: a dropped minus is caught, with the field named",
          TS.dropped_signs(u"孔直径 -20mm，板 300x200x10", {"hole_dia": 20.0}) ==
          [("hole_dia", 20.0, u"-20")],
          TS.dropped_signs(u"孔直径 -20mm，板 300x200x10", {"hole_dia": 20.0}))
    check("sign: the same sentence without a minus is left alone",
          TS.dropped_signs(u"孔直径 20mm，板 300x200x10", {"hole_dia": 20.0}) == [])
    check("sign: the Chinese 负 form counts as a minus",
          TS.dropped_signs(u"孔径负20毫米", {"hole_dia": 20.0}) ==
          [("hole_dia", 20.0, u"负20")])
    check("sign: a unit rewrite between message and spec does not hide the sign",
          TS.dropped_signs(u"压力 -10MPa", {"pressure": 10.0e6}) ==
          [("pressure", 10.0e6, u"-10")],
          TS.dropped_signs(u"压力 -10MPa", {"pressure": 10.0e6}))
    check("sign: a negative value that SURVIVED extraction is not double-reported",
          TS.dropped_signs(u"孔直径 -20mm", {"hole_dia": -20.0}) == [])
    check("sign: the sentence shown to the reviewer carries both numbers",
          "hole_dia" in TS.explain_dropped_signs([("hole_dia", 20.0, u"-20")])[0]
          and "-20" in TS.explain_dropped_signs([("hole_dia", 20.0, u"-20")])[0],
          TS.explain_dropped_signs([("hole_dia", 20.0, u"-20")]))

    # ---- cae_agent pure helpers (need mcp+httpx installed) ---------------
    try:
        import cae_agent as A

        fake_tools = [SimpleNamespace(name="run_python", description="Exec code\nmore",
                                      inputSchema={"type": "object", "properties": {"code": {"type": "string"}}})]
        schema = A.mcp_tools_to_openai_schema(fake_tools)
        ok = (schema[0]["type"] == "function" and schema[0]["function"]["name"] == "run_python"
              and schema[0]["function"]["parameters"]["type"] == "object")
        check("openai schema conversion", ok, json.dumps(schema)[:120])

        payload = {"stdout": "big...", "ok": True, "return_value": {"elements": 64}, "stderr": ""}
        text = A.build_tool_content(payload)
        check("tool content key order", text.index('"ok"') < text.index('"return_value"')
              < text.index('"stderr"') < text.index('"stdout"'), text[:80])

        fake = SimpleNamespace(isError=False, structuredContent={"result": {"elements": 64}},
                               content=[])
        check("response_payload structured", A.response_payload(fake) == {"elements": 64})
        fake_text = SimpleNamespace(isError=False, content=[SimpleNamespace(text='{"jobs": []}')])
        check("response_payload text json", A.response_payload(fake_text) == {"jobs": []})
        fake_err = SimpleNamespace(isError=True, content=[SimpleNamespace(text="boom")])
        try:
            A.response_payload(fake_err)
            check("response_payload isError raises", False)
        except RuntimeError:
            check("response_payload isError raises", True)

        # ---- prompt templating ------------------------------------------
        cfg0 = A.load_config()
        check("prompt placeholder consumed",
              "{{RUN_DIR}}" not in cfg0["prompt"] and cfg0["run_dir"].as_posix() in cfg0["prompt"])
        _custom = TEST_RUN_DIR + "/2099-01-01_webui/Run_000000"
        cfg1 = A.load_config(run_dir=_custom)
        check("prompt follows custom run_dir",
              "{{RUN_DIR}}" not in cfg1["prompt"]
              and _custom in cfg1["prompt"])
        cfg2 = A.load_config(prompt_vars={"RUN_DIR": "D:/custom_dir_test"})
        check("prompt_vars override", "D:/custom_dir_test" in cfg2["prompt"])

        # ---- cancellation architecture (fake session, no network) -------
        import asyncio as _asyncio

        class _FakeTools:
            tools = []

        class _FakeSession:
            async def list_tools(self):
                return _FakeTools()

        @contextlib.asynccontextmanager
        async def _fake_open(cfg):
            yield _FakeSession()

        async def _fake_ping(session):
            return True

        orig_open, orig_ping = A.open_mcp_session, A.smoke_ping
        A.open_mcp_session, A.smoke_ping = _fake_open, _fake_ping
        try:
            cbus = E.EventBus("cancel_test")
            cseen = []
            cbus.subscribe(cseen.append)
            ccfg = A.load_config(run_dir=Path(tempfile.mkdtemp()) / "cancel_run")
            result = _asyncio.run(A.run_agent_once(
                ccfg, cbus, "\u7b97\u4e2a 1m \u7acb\u65b9\u4f53\u9759\u529b",
                cancel_check=lambda: True))
            types = [e["type"] for e in cseen]
            check("cancel terminal state", result == {"rc": 130, "status": "cancelled"}, str(result))
            check("cancel event flow",
                  types[-1] == "run.finished" and cseen[-1]["status"] == "cancelled"
                  and "notice" in types and types[0] == "run.started", ",".join(types))
        finally:
            A.open_mcp_session, A.smoke_ping = orig_open, orig_ping

        # ---- knife 14: the CAD handover is reused, not rebuilt -----------
        # The acceptance run never takes a revision, so this branch would ship
        # untested: a reviewer's "受 100 MPa" must not spend two minutes of
        # SolidWorks re-exporting a byte-identical file, and a revision that
        # DOES move the shape must.  The signature is the only thing deciding.
        import cad_stage as CAD

        _cdir = Path(tempfile.mkdtemp())
        _cstep = _cdir / "solid.step"
        _cstep.write_text("ISO-10303-21;", encoding="ascii")
        _pspec = TS.plate_default_spec()
        _pcache = {"sig": CAD.signature(_pspec), "step": str(_cstep)}
        _calls = []

        async def _fake_stage(cfg, bus, spec):
            _calls.append(1)
            return {"rc": 0, "step": str(_cstep), "evidence": {}}

        async def _fail_stage(cfg, bus, spec):
            return {"rc": 8, "step": None, "reason": "two disjoint bodies"}

        _orig_stage = A.run_cad_stage
        A.run_cad_stage = _fake_stage
        try:
            _cbus = E.EventBus("cad_cache")
            _s1 = TS.plate_default_spec()
            _r1 = _asyncio.run(A.ensure_cad_step({}, _cbus, _s1, dict(_pcache)))
            check("cad: an unchanged geometry reuses the STEP (no rebuild)",
                  _r1["reused"] is True and _r1["rc"] == 0 and not _calls
                  and _s1.get("step_file") == str(_cstep), _r1)
            _s2 = dict(TS.plate_default_spec(), thick=12.0)
            _r2 = _asyncio.run(A.ensure_cad_step({}, _cbus, _s2, dict(_pcache)))
            check("cad: a changed dimension rebuilds the solid",
                  _r2["reused"] is False and len(_calls) == 1
                  and _s2.get("step_file") == str(_cstep), _r2)
            _s3 = dict(TS.plate_default_spec(), sigma=100.0)
            _r3 = _asyncio.run(A.ensure_cad_step({}, _cbus, _s3, dict(_pcache)))
            check("cad: a new load does NOT rebuild (the shape is what the file is)",
                  _r3["reused"] is True and len(_calls) == 1, _r3)
            _gone = _cdir / "gone.step"
            _r4 = _asyncio.run(A.ensure_cad_step(
                {}, _cbus, TS.plate_default_spec(),
                {"sig": CAD.signature(_pspec), "step": str(_gone)}))
            check("cad: a STEP that vanished from disk is rebuilt",
                  _r4["reused"] is False and len(_calls) == 2, _r4)
            A.run_cad_stage = _fail_stage
            _s5 = TS.plate_default_spec()
            _r5 = _asyncio.run(A.ensure_cad_step({}, _cbus, _s5, {}))
            check("cad: a refusal is rc 8 and injects no step_file",
                  _r5["rc"] == 8 and "step_file" not in _s5, _r5)
            check("cad: an unsupported family has no signature, so it rebuilds",
                  CAD.signature({"task_type": "frustum"}) is None
                  and CAD.signature_text(("plate_quarter", 150.0, 100.0, 10.0, 10.0))
                  == "HL150 HW100 R10 T10"
                  and CAD.signature_text((150.0, 100.0, 10.0, 10.0))
                  == "HL150 HW100 R10 T10",
                  (CAD.signature({"task_type": "frustum"}),
                   CAD.signature_text((150.0, 100.0, 10.0, 10.0))))
            # Knife 19: the cube had no CAD recipe at all, so this used to read
            # "cube -> None".  It has one now (recipes.json: cube_block), and
            # the signature is what proves the shape is cached under its own
            # name instead of colliding with a plate that shares a number.
            _csig = CAD.signature({"task_type": "cube_compression"})
            check("cad: the cube now has a recipe and its own signature",
                  _csig is not None and _csig[0] == "cube_block", _csig)
        finally:
            A.run_cad_stage = _orig_stage

        # ---- thin-wall gate (knife 17) -----------------------------------
        # The geometry report and the request can disagree: the report says
        # "this needs a shell", the request says "solid".  Nothing compared them
        # before, so the run would mesh a 2.5 mm wall with 20 mm tets and publish
        # the number.  These checks pin the decision, its two exits and the fact
        # that refusing is rc 5 (a human decides) rather than rc 8 (CAD failed)
        # -- the CAD stage did NOT fail, the part exists.
        import workflow as WF

        _adv_shell = {"element_family": "shell", "min_wall_mm": 2.5,
                      "thin_ratio": 0.0017, "seed_wall_mm": 0.833333,
                      "est_elems": 7.6e7}
        _gbus = E.EventBus("thin_wall")
        _tet_spec = dict(TS.plate_default_spec(), step_file=str(_cstep))
        _auth = dict(_tet_spec, link_only=True)
        _g1 = A.thin_wall_gate(_tet_spec, _adv_shell, _gbus)
        check("gate: a thin-wall part sent to a solid mesh is refused with rc 5",
              _g1["rc"] == 5, _g1)
        check("gate: ... and the message names both exits (shell recipe / link_only)",
              "shell_cyl" in _g1["reason"] and "link_only" in _g1["reason"],
              _g1["reason"])
        check("gate: ... and it quotes the numbers the refusal is based on",
              "2.5" in _g1["reason"] and "0.0017" in _g1["reason"], _g1["reason"])
        check("gate: link_only=true authorises the run without turning it into a PASS",
              A.thin_wall_gate(_auth, _adv_shell, _gbus)["rc"] == 0)
        check("gate: a thick part is not gated at all",
              A.thin_wall_gate(_tet_spec, {"element_family": "tet"}, _gbus)["rc"] == 0
              and A.thin_wall_gate(_tet_spec, {}, _gbus)["rc"] == 0)
        check("gate: a shell request is never gated (it already is one)",
              A.thin_wall_gate(TS.shell_default_spec(), _adv_shell, _gbus)["rc"] == 0)

        _bwf = {"task_card": {"params": {"task_type": "shell_cyl",
                                         "skin_thick": 2.5, "link_only": True},
                              "mesh_plan": {"seed": 20.0}}}
        _bl = WF._link_only_banner(_bwf)
        check("report: a link-only run says so on its first line, with the layers",
              len(_bl) == 1 and "link_only" in _bl[0] and "0.125" in _bl[0], _bl)
        check("report: a normal run gets no such line",
              WF._link_only_banner({"task_card": {"params": {},
                                                  "mesh_plan": {"seed": 20.0}}}) == [])

        # ---- the handover line names the right element ------------------
        # First shell run printed "S4R 四面体": the template was written for the
        # tetra family and the element type was pasted in front of a fixed noun.
        # Every number on the line was right, which is why it survived review.
        _seen = []
        _hbus = E.EventBus("handover")
        _hbus.subscribe(lambda ev: _seen.append(ev))
        A.announce_family(TS.shell_default_spec(), _hbus)
        _sh_msg = str((_seen[-1] if _seen else {}).get("message") or "")
        check("handover: a shell run says 壳单元 and never 四面体",
              "四边形壳单元" in _sh_msg and "四面体" not in _sh_msg, _sh_msg)
        check("handover: a shell run does not promise a three-level ladder",
              "三档目标单元数" not in _sh_msg and "只跑一张网格" in _sh_msg, _sh_msg)
        _seen2 = []
        _hbus2 = E.EventBus("handover_tet")
        _hbus2.subscribe(lambda ev: _seen2.append(ev))
        A.announce_family(_tet_spec, _hbus2)
        _tet_msg = str((_seen2[-1] if _seen2 else {}).get("message") or "")
        check("handover: a tet run still says 一阶四面体 and prints the three levels",
              "一阶四面体" in _tet_msg and "M2=" in _tet_msg, _tet_msg)

        # ---- spec resolution wiring (phase 4.5) -------------------------
        pns = A.make_parser().parse_args(["--spec", '{"edge": 3}'])
        check("cli --spec parsed", pns.spec == '{"edge": 3}')

        wcfg = {"run_dir": Path(TEST_RUN_DIR + "/selftest_run"),
                "spec_raw": {"edge": 2.0}}
        _sw, _src = _asyncio.run(A.resolve_and_render_spec(wcfg, "ignored"))
        check("resolve --spec -> spec source",
              _src == "spec" and "Cube edge = 2.0 m" in wcfg["prompt"])

        dcfg = {"run_dir": Path(TEST_RUN_DIR + "/selftest_run")}
        _sd, _srcd = _asyncio.run(
            A.resolve_and_render_spec(dcfg, "\u7b97\u4e2a 1m \u7acb\u65b9\u4f53\u9759\u529b"))
        _base = TS.prompt_baseline_text(TEST_RUN_DIR + "/selftest_run")
        check("resolve default -> byte-identical prompt",
              _srcd == "default" and dcfg["prompt"] == _base)

        # ---- request routing: task / unsupported / chat (2026-10-22) ----
        # A non-task message must NOT come back as a red SpecError.
        orig_chat = A.llm_chat

        def _mk_chat(payload):
            async def _fake_chat(cfg, messages, tools_schema=None):
                return {"message": {"role": "assistant", "content": payload},
                        "usage": {}, "reasoning": ""}
            return _fake_chat

        def _classify(payload, text="x"):
            """Router on a canned LLM reply -> (spec, exception)."""
            A.llm_chat = _mk_chat(payload)
            try:
                return _asyncio.run(A.classify_request_via_llm({}, text)), None
            except Exception as exc:
                return None, exc
            finally:
                A.llm_chat = orig_chat

        r, e = _classify('{"kind": "task", "edge": 2}')
        check("route task -> spec", e is None and r["edge"] == 2.0, str(e or r))

        r, e = _classify('{"edge": 2}')          # back-compat: bare spec object
        check("route bare spec -> task", e is None and r["edge"] == 2.0, str(e or r))

        r, e = _classify('{"kind": "unsupported", "reply": "no can do"}')
        check("route unsupported -> SpecRefused",
              isinstance(e, A.SpecRefused) and e.kind == "unsupported"
              and e.reply == "no can do", repr(e))

        r, e = _classify('{"error": "hole plate not supported"}')   # legacy form
        check("route legacy error -> unsupported",
              isinstance(e, A.SpecRefused) and e.kind == "unsupported"
              and "hole plate" in e.reply, repr(e))

        r, e = _classify("\u6211\u662f Claude\uff0c\u7531 Anthropic \u5f00\u53d1\u3002")
        check("route prose -> chat, not SpecError",
              isinstance(e, A.SpecRefused) and e.kind == "chat"
              and "Claude" in e.reply, repr(e))

        r, e = _classify('{"kind": "chat"}')     # empty reply -> fallback text
        check("route empty reply -> fallback text",
              isinstance(e, A.SpecRefused) and e.kind == "chat" and len(e.reply) > 10)

        # ---- knife 5: the revise path is a PATCH, not a re-request ----------
        # Every check below is a way the reviewer's note could quietly become a
        # different task than the one they confirmed, or vanish without a word.
        def _patch(payload, base=None, comment="受 100 MPa 拉伸"):
            """classify_patch_via_llm on a canned LLM reply -> its result dict."""
            A.llm_chat = _mk_chat(payload)
            try:
                return _asyncio.run(A.classify_patch_via_llm(
                    {}, base if base is not None else TS.default_spec(), comment))
            finally:
                A.llm_chat = orig_chat

        out = _patch('{"patch": {"pressure": 100000000.0}, "units": {"pressure": "Pa"},'
                     ' "explain": "顶面压力改成 100 MPa"}')
        check("patch llm: a bare load note EDITS the card instead of being refused",
              out["error"] is None and out["changed"] == ["pressure"]
              and out["spec"]["pressure"] == 100000000.0
              and out["spec"]["edge"] == TS.default_spec()["edge"],
              (out.get("error"), out["changed"]))
        check("patch llm: the diff line is what the reviewer reads back",
              out["lines"] and "Pa" in out["lines"][0], out["lines"])
        check("patch llm: the model's sentence survives for the transcript",
              out["explain"] == "顶面压力改成 100 MPa")

        out = _patch('{"patch": {"pressure": 5000000.0}, "units": {"pressure": "MPa"}}')
        check("patch llm: a declared unit that does not match the field is refused",
              out["error"] and "模型说" in out["error"] and out["changed"] == []
              and out["spec"]["pressure"] == TS.default_spec()["pressure"],
              (out.get("error"), out["spec"].get("pressure")))

        out = _patch("I think you should try 100 MPa.")
        check("patch llm: prose instead of JSON hands the SAME card back",
              out["error"] and out["changed"] == []
              and out["spec"] == TS.default_spec(), out.get("error"))

        out = _patch('{"patch": {"task_type": "plate_hole", "plate_len": 300},'
                     ' "explain": "其实我想要带孔板"}')
        check("patch llm: another task type is flagged for a fresh parse, not merged",
              out.get("switch") == "plate_hole" and out["error"] is None
              and out["changed"] == [] and out["spec"] == TS.default_spec(),
              (out.get("switch"), out["changed"]))

        out = _patch('{"patch": {}, "explain": "网格 64 个单元，是 4 份之一模型"}',
                     comment="为什么网格这么粗？")
        check("patch llm: a QUESTION is a no-op with an answer, not a failure",
              out["error"] is None and out["changed"] == []
              and "网格" in out["explain"], (out.get("error"), out.get("explain")))

        # ---- knife 3: the plate_hole package joins the routable set ----
        # (the prompt is the router's only steady state we can assert offline;
        #  a live classification needs the LLM, so it is covered by S8 instead)
        check("extract prompt advertises plate_hole",
              "plate_hole" in A.EXTRACT_SYSTEM_PROMPT
              and "plate_len" in A.EXTRACT_SYSTEM_PROMPT
              and "hole_dia" in A.EXTRACT_SYSTEM_PROMPT)
        check("extract prompt drops plates from the unsupported list",
              "beams, plates" not in A.EXTRACT_SYSTEM_PROMPT
              and "non-cube" not in A.EXTRACT_SYSTEM_PROMPT)
        check("extract prompt still keeps other holes unsupported",
              "slot" in A.EXTRACT_SYSTEM_PROMPT
              and "multiple holes" in A.EXTRACT_SYSTEM_PROMPT)

        r, e = _classify('{"kind": "task", "task_type": "plate_hole", "hole_dia": 25}')
        check("route plate_hole task -> spec",
              e is None and r["task_type"] == "plate_hole" and r["hole_dia"] == 25.0
              and r["plate_len"] == 300.0, str(e or r))

        r, e = _classify('{"plate_len": 400, "hole_dia": 30}')   # bare plate spec
        check("route bare plate spec -> plate_hole task",
              e is None and r["task_type"] == "plate_hole" and r["plate_len"] == 400.0,
              str(e or r))

        # ---- knife 3: workflow_only guard (loop engine must refuse) ----
        plate_spec = TS.plate_default_spec()
        cube_spec = TS.default_spec()
        check("guard: loop refuses a workflow-only package",
              isinstance(A.workflow_only_refusal(plate_spec, "loop"), str)
              and "workflow" in A.workflow_only_refusal(plate_spec, "loop"))
        check("guard: workflow engine allows it",
              A.workflow_only_refusal(plate_spec, "workflow") is None)
        check("guard: the cube is unaffected on the loop engine",
              A.workflow_only_refusal(cube_spec, "loop") is None)
        check("guard: default engine is treated as loop",
              isinstance(A.workflow_only_refusal(plate_spec, None), str))

        # ---- knife 4 prep: engine=auto (the web default) --------------------
        # The browser has no engine picker, so "auto" must route by package
        # instead of refusing.  Loop stays the cube's path (byte-for-byte
        # baseline) and the explicit engines keep their old meaning.
        auto_plate = A.resolve_engine(plate_spec, "auto")
        check("auto: a workflow-only package is switched, not refused",
              auto_plate["engine"] == "workflow" and auto_plate["switched"] is True
              and auto_plate["refusal"] is None, auto_plate)
        auto_cube = A.resolve_engine(cube_spec, "auto")
        check("auto: the cube stays on loop (no silent engine change)",
              auto_cube["engine"] == "loop" and auto_cube["switched"] is False
              and auto_cube["refusal"] is None, auto_cube)
        loop_plate = A.resolve_engine(plate_spec, "loop")
        check("auto: an explicit loop request still refuses (rc 4 unchanged)",
              loop_plate["refusal"] == A.workflow_only_refusal(plate_spec, "loop")
              and loop_plate["rc"] == 4 and loop_plate["switched"] is False, loop_plate)
        wf_plate = A.resolve_engine(plate_spec, "workflow")
        check("auto: an explicit workflow request runs it untouched",
              wf_plate["engine"] == "workflow" and wf_plate["refusal"] is None
              and wf_plate["switched"] is False, wf_plate)
        auto_resume = A.resolve_engine(plate_spec, "auto", resumed=True)
        check("auto: --resume is a usage error, never a guess",
              auto_resume["rc"] == 3 and auto_resume["refusal"]
              and "--engine workflow" in auto_resume["refusal"], auto_resume)
        auto_unknown = A.resolve_engine({"task_type": "no_such_pkg"}, "auto")
        check("auto: an unknown package falls back to loop (no crash)",
              auto_unknown["engine"] == "loop" and auto_unknown["refusal"] is None,
              auto_unknown)

        # a refused request: rc 4, one notice, no error event, no MCP session
        A.llm_chat = _mk_chat('{"kind": "chat", "reply": "hello"}')
        try:
            rbus = E.EventBus("refuse_test")
            rseen = []
            rbus.subscribe(rseen.append)
            rcfg = A.load_config(run_dir=Path(tempfile.mkdtemp()) / "refuse_run")
            rres = _asyncio.run(A.run_agent_once(rcfg, rbus, "\u4f60\u662f\u4ec0\u4e48\u6a21\u578b"))
        finally:
            A.llm_chat = orig_chat
        rtypes = [ev["type"] for ev in rseen]
        check("refused run -> rc 4 / status refused",
              rres == {"rc": 4, "status": "refused"}, str(rres))
        check("refused run -> notice, no error event",
              rtypes == ["run.started", "notice", "run.finished"]
              and rseen[-1]["status"] == "refused", ",".join(rtypes))

        # knife 3.5: rc 6 is its own ending -- "finished, but the numbers are
        # wrong" must not be reported as done, error, or "needs a human".
        check("rc table: 6 = deviation, 3/9 stay error, no status aliases",
              A.STATUS_BY_RC.get(6) == "deviation"
              and A.STATUS_BY_RC.get(3) is None and A.STATUS_BY_RC.get(9) is None
              and "deviation" not in (A.STATUS_BY_RC[0], A.STATUS_BY_RC[5]),
              A.STATUS_BY_RC)

        # ---- local tool: read_run_file (A-side freeze fix, 2026-10-22) ----
        # Watching a job must work from disk alone: no bridge session at all.
        check("local tool registered", A.LOCAL_TOOL_NAMES == ("read_run_file",))

        ldir = Path(tempfile.mkdtemp()) / "local_run"
        ldir.mkdir(parents=True)
        lcfg = {"run_dir": ldir}

        out = A.local_tool_outcome(lcfg, "read_run_file", {"name": "CubeAgent.sta"})
        check("read_run_file missing -> exists False",
              out["ok"] and out["payload"]["exists"] is False, str(out["payload"]))

        (ldir / "CubeAgent.sta").write_text(
            " SUMMARY OF JOB INFORMATION\n  STEP 1\n"
            " THE ANALYSIS HAS COMPLETED SUCCESSFULLY\n", encoding="utf-8")
        p = A.local_tool_outcome(lcfg, "read_run_file",
                                 {"name": "CubeAgent.sta"})["payload"]
        check("read_run_file completed flag",
              p["exists"] and p["flags"] == ["completed"]
              and "HAS COMPLETED" in p["text"], str(p))

        (ldir / "CubeAgent.msg").write_text(
            " ***ERROR: TOO MANY ATTEMPTS MADE FOR THIS INCREMENT\n"
            " THE ANALYSIS HAS BEEN TERMINATED\n", encoding="utf-8")
        p = A.local_tool_outcome(lcfg, "read_run_file",
                                 {"name": "CubeAgent.msg"})["payload"]
        check("read_run_file error+abort flags",
              p["flags"] == ["aborted", "error"], str(p["flags"]))

        # driver-level death (S8, 2026-10-22): the .log carries the only trace
        # of it and sets no .sta-style flag, so the caller MUST read the text.
        (ldir / "PlateHoleHex.log").write_text(
            "Abaqus Error: Unable to delete file(s) (['PlateHoleHex.msg',],).\n"
            "driverExceptions.FileDeletionError: ['D:\\\\run\\\\PlateHoleHex.023']\n",
            encoding="utf-8")
        p = A.local_tool_outcome(lcfg, "read_run_file",
                                 {"name": "PlateHoleHex.log"})["payload"]
        check("read_run_file driver error sets no success/failure flag",
              p["exists"] and p["flags"] == [] and "Unable to delete file" in p["text"],
              str(p.get("flags")))
        p = A.local_tool_outcome(lcfg, "read_run_file",
                                 {"name": "PlateHoleHex.log", "tail": 2})["payload"]
        check("read_run_file tail still carries the driver exception line",
              "driverExceptions.FileDeletionError" in p["text"], p["text"][:120])

        (ldir / "big.log").write_text("\n".join("line %03d" % i for i in range(50)),
                                      encoding="utf-8")
        p = A.local_tool_outcome(lcfg, "read_run_file",
                                 {"name": "big.log", "tail": 5})["payload"]
        check("read_run_file tail clamp",
              p["lines_total"] == 50 and p["lines_returned"] == 5
              and p["text"].endswith("line 049"), str(p["lines_returned"]))

        p = A.local_tool_outcome(lcfg, "read_run_file",
                                 {"name": "big.log", "grep": "LINE 01"})["payload"]
        check("read_run_file grep case-insensitive",
              p["lines_returned"] == 10 and p["text"].startswith("line 010"),
              str(p["text"][:40]))

        (ldir / "CubeAgent.odb").write_bytes(b"\x00\x01binary")
        p = A.local_tool_outcome(lcfg, "read_run_file",
                                 {"name": "CubeAgent.odb"})["payload"]
        check("read_run_file binary -> metadata only",
              p.get("binary") is True and "text" not in p, str(p))

        out = A.local_tool_outcome(lcfg, "read_run_file", {"name": "../secret.txt"})
        check("read_run_file refuses path escape",
              (not out["ok"]) and out["kind"] == "local_error"
              and "escapes" in out["error_text"], str(out["error_text"]))

        class _PoisonSession:            # any use == the bridge was touched
            def __getattr__(self, item):
                raise AssertionError("bridge touched: %s" % item)

        class _NoopTracer:
            def __getattr__(self, item):
                return lambda *a, **k: None

        ptc = {"id": "t1", "function": {"name": "read_run_file",
                                        "arguments": '{"name": "CubeAgent.sta"}'}}
        content, ok, tag = _asyncio.run(A.run_one_tool_call(
            lcfg, _PoisonSession(), ptc, _NoopTracer(), step=1))
        check("read_run_file answered without a bridge session",
              ok and "HAS COMPLETED" in content, content[:80])

        # --- the reasoning-channel switch (2026-11-12) ---------------------
        # runs/arm1_thinking.log: four spellings of "stop thinking" are
        # ignored by the gateway and one works.  The body llm_chat builds is
        # the only thing that decides which; a regression here is a silent
        # return to multi-minute A-arm turns, so it is asserted offline.
        sent = []

        class _FakeResp:
            status_code = 200

            def raise_for_status(self):
                return None

            def json(self):
                return {"choices": [{"message": {"role": "assistant",
                                                 "content": "ok"},
                                     "finish_reason": "stop"}],
                        "usage": {}}

        class _FakeClient:
            def __init__(self, *a, **k):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return False

            async def post(self, url, headers=None, json=None):
                sent.append(json)
                return _FakeResp()

        class _FakeHTTPX:
            AsyncClient = _FakeClient
            # llm_chat builds an httpx.Timeout (connect separated, 2026-11-23)
            # and catches httpx.HTTPStatusError, so a fake that only stands in
            # for AsyncClient is not enough any more.
            Timeout = A.httpx.Timeout
            HTTPStatusError = A.httpx.HTTPStatusError
            # llm_reachable tells a late answer (TimeoutException / ReadError)
            # apart from a dead endpoint by isinstance, so the fake has to carry
            # the real classes too.
            TimeoutException = A.httpx.TimeoutException
            ReadTimeout = A.httpx.ReadTimeout
            ReadError = A.httpx.ReadError

        orig_httpx = A.httpx
        A_HTTPStatusError = A.httpx.HTTPStatusError
        try:
            A.httpx = _FakeHTTPX
            base = {"base_url": "http://x/v1", "model": "m", "api_key": "k"}
            _asyncio.run(A.llm_chat(dict(base, no_thinking=True), [], []))
            check("no_thinking=True sends chat_template_kwargs",
                  sent[-1].get("chat_template_kwargs")
                  == {"enable_thinking": False}, str(sent[-1]))
            _asyncio.run(A.llm_chat(dict(base, no_thinking=False), [], []))
            check("no_thinking=False leaves the gateway at its default",
                  "chat_template_kwargs" not in sent[-1], str(sent[-1]))
            _asyncio.run(A.llm_chat(dict(base, no_thinking=False,
                                         thinking_high=True), [], []))
            check("thinking_high=True sends a reasoning-sized max_tokens "
                  "(the ON gear: runs/thinking_repeat.log says the effort "
                  "spellings are noise; runs/thinking_gears.log says the "
                  "completion BUDGET is what made the hard sentences answer)",
                  sent[-1].get("max_tokens") == A.LLM_THINKING_MAX_TOKENS
                  and "chat_template_kwargs" not in sent[-1], str(sent[-1]))
            _asyncio.run(A.llm_chat(dict(base, no_thinking=False,
                                         thinking_high=True,
                                         thinking_max_tokens=1234), [], []))
            check("...and the budget is overridable per call",
                  sent[-1].get("max_tokens") == 1234, str(sent[-1]))
            _asyncio.run(A.llm_chat(base, [], []))
            check("cfg without the key falls back to the shipping default",
                  ("chat_template_kwargs" in sent[-1]) == A.LLM_NO_THINKING,
                  str(sent[-1]))
            _asyncio.run(A.llm_chat(dict(base, no_thinking=True), [], [
                {"type": "function", "function": {"name": "p",
                                                  "parameters": {}}}]))
            check("the switch rides along with a tools schema",
                  sent[-1].get("tools") and sent[-1].get(
                      "chat_template_kwargs") == {"enable_thinking": False},
                  str(sent[-1]))

            # ---- the reachability probe (2026-11-23 night) ----------------
            # Measured: a dead gateway made ONE planning call sit 3 x 300 s =
            # 15 minutes before the page said anything.  The probe turns that
            # into a sentence in seconds, and its `kind` decides whether the
            # turn stops (network/auth/url) or only warns (http).
            class _HTTPXStatus(_FakeHTTPX):
                pass

            def _mk(status, text="{}"):
                class _R:
                    status_code = status

                    def json(self):
                        return {"choices": [{"message": {"role": "assistant",
                                                         "content": "ok"}}]}
                    text = ""
                _R.text = text
                return _R

            # every fake keeps the real exception class: llm_chat references
            # httpx.HTTPStatusError in its except clause.
            def _fake_httpx(client_cls):
                return type("H", (), {"AsyncClient": client_cls,
                                      "HTTPStatusError": A_HTTPStatusError,
                                      # llm_reachable's slow/dead split
                                      "TimeoutException": A.httpx.TimeoutException,
                                      "ReadTimeout": A.httpx.ReadTimeout,
                                      "ReadError": A.httpx.ReadError})

            def _client_returning(resp):
                class _C:
                    def __init__(self, *a, **k):
                        pass

                    async def __aenter__(self):
                        return self

                    async def __aexit__(self, *e):
                        return False

                    async def post(self, url, headers=None, json=None):
                        return resp
                return _C

            probe_cfg = {"base_url": "http://x/v1", "model": "m", "api_key": "k"}
            A.httpx = _fake_httpx(_client_returning(_mk(200)))
            r = _asyncio.run(A.llm_reachable(probe_cfg))
            check("probe: a healthy endpoint is ok with kind=ok",
                  r["ok"] and r["kind"] == "ok", r)
            A.httpx = _fake_httpx(_client_returning(_mk(401)))
            r = _asyncio.run(A.llm_reachable(probe_cfg))
            check("probe: 401 is a HARD auth failure that names the key field",
                  not r["ok"] and r["kind"] == "auth" and "Key" in r["detail"], r)
            A.httpx = _fake_httpx(_client_returning(_mk(404)))
            r = _asyncio.run(A.llm_reachable(probe_cfg))
            check("probe: 404 is a HARD url failure that names the field",
                  not r["ok"] and r["kind"] == "url"
                  and "接口地址" in r["detail"], r)
            A.httpx = _fake_httpx(_client_returning(_mk(503)))
            r = _asyncio.run(A.llm_reachable(probe_cfg))
            check("probe: a 5xx on a 1-token ping is NOT a hard stop",
                  not r["ok"] and r["kind"] == "http", r)

            class _Boom:
                def __init__(self, *a, **k):
                    pass

                async def __aenter__(self):
                    return self

                async def __aexit__(self, *e):
                    return False

                async def post(self, *a, **k):
                    raise RuntimeError("All connection attempts failed")
            A.httpx = _fake_httpx(_Boom)
            r = _asyncio.run(A.llm_reachable(probe_cfg))
            check("probe: a connection failure is HARD and says so in Chinese",
                  not r["ok"] and r["kind"] == "network"
                  and "连不上" in r["detail"], r)

            # A SLOW gateway is not a dead one (measured 2026-11-24, run
            # 20261124_093620: four batch cases were stopped by an 8 s read
            # timeout while five probes a minute later answered in 0.1 s).
            # kind must be "slow", which the runner does not treat as a hard
            # stop, and the message must say the turn still runs.
            class _Slow:
                def __init__(self, *a, **k):
                    pass

                async def __aenter__(self):
                    return self

                async def __aexit__(self, *e):
                    return False

                async def post(self, *a, **k):
                    raise A.httpx.ReadTimeout("")
            A.httpx = _fake_httpx(_Slow)
            r = _asyncio.run(A.llm_reachable(probe_cfg))
            check("probe: a read timeout is 'slow', not 'network'",
                  not r["ok"] and r["kind"] == "slow", r)
            check("...and the message says the turn will still be tried",
                  "仍然会照常尝试" in r["detail"], r)
            check("...and a slow verdict is NOT in the hard-stop set",
                  r["kind"] not in ("network", "auth", "url"), r)
        finally:
            A.httpx = orig_httpx
    except ImportError as exc:
        print("skip cae_agent checks (missing dependency): %s" % exc)

    print("\n%d passed, %d failed" % (len(PASS), len(FAIL)))
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
