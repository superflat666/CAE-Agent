# -*- coding: utf-8 -*-
"""Offline self-test for the batch runner's case table and judgement.

Nothing here touches SolidWorks or HTTP.  What it pins is the part that
actually decides pass/fail, because a wrong judgement is worse than a missing
one: it would turn 100 cases into 100 confident wrong answers.

Covers:
  * every case file parses, has the required fields, and its family exists;
  * ids are unique across the whole tree;
  * ``expect`` only uses the vocabulary in cases/_schema.json;
  * an "=expr" expectation is evaluated by the AST-whitelisted evaluator and an
    unsafe one is refused (no eval, no imports);
  * judge() decides each axis correctly on synthetic observations, INCLUDING
    the case that matters most: correct volume but a silent fallback must FAIL
    when the case says exec=incr;
  * record-only cases never fail;
  * the single-solid red line applies even when ``bodies`` is not written;
  * summarise_family computes the incrementality share from turns, not cases.

Run:  sh runs/run_probe.sh runs/batch/selftest_batch.py
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent.parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(ROOT / "agent"))

import batch_assert as BA          # noqa: E402

CASES_DIR = ROOT / "cases"
PASS, FAIL = [], []


def check(name, ok, detail=""):
    (PASS if ok else FAIL).append(name)
    print("%-4s %s%s" % ("ok" if ok else "FAIL", name,
                         ("  <- %s" % (detail,)) if detail and not ok else ""))


def load_schema():
    return json.loads((CASES_DIR / "_schema.json").read_text(encoding="utf-8"))


def load_families():
    data = json.loads((CASES_DIR / "families.json").read_text(encoding="utf-8"))
    return {f["id"]: f for f in data["families"]}, data["families"]


def load_cases():
    out = []
    for path in sorted(CASES_DIR.rglob("*.json")):
        # _schema.json / families.json are the table's metadata, not cases.
        if path.name.startswith("_") or path.name == "families.json":
            continue
        try:
            case = json.loads(path.read_text(encoding="utf-8"))
        except Exception as exc:              # noqa: BLE001
            out.append({"__path": path, "__error": str(exc)})
            continue
        case["__path"] = path
        out.append(case)
    return out


def test_table():
    schema = load_schema()
    families, fam_list = load_families()
    cases = load_cases()

    bad = [c["__path"].name for c in cases if c.get("__error")]
    check("every case file is valid JSON", not bad, bad)
    cases = [c for c in cases if not c.get("__error")]

    check("there is at least one case on file", bool(cases), len(cases))
    missing = [c["__path"].name for c in cases
               if any(k not in c for k in schema["required"])]
    check("every case has the required fields (%s)"
          % ", ".join(schema["required"]), not missing, missing)

    ids = [c.get("id") for c in cases]
    dupes = sorted({i for i in ids if ids.count(i) > 1})
    check("case ids are unique across the whole tree", not dupes, dupes)

    unknown_fam = sorted({c.get("family") for c in cases} - set(families))
    check("every case names a family that exists in families.json",
          not unknown_fam, unknown_fam)

    wrong_dir = []
    for c in cases:
        if c["__path"].parent.name != c.get("family"):
            wrong_dir.append("%s in %s/" % (c["__path"].name,
                                            c["__path"].parent.name))
    check("every case sits in its own family's directory", not wrong_dir,
          wrong_dir)

    no_turns = [c["__path"].name for c in cases
                if not (c.get("turns") or [])]
    check("every case has at least one turn", not no_turns, no_turns)
    bad_turn = [c["__path"].name for c in cases
                if any(not t.get("sentence")
                       for t in (c.get("turns") or []))]
    check("every turn has a sentence", not bad_turn, bad_turn)


def test_expect_vocabulary():
    schema = load_schema()
    allowed = set(schema["expect_keys"])
    exec_ok = set(schema["exec_values"])
    status_ok = set(schema["status_values"])
    extra, bad_exec, bad_status = [], [], []
    for c in load_cases():
        for t in (c.get("turns") or []):
            exp = t.get("expect")
            if exp is None:
                continue
            if not isinstance(exp, dict):
                extra.append("%s: expect is %r" % (c.get("id"), type(exp)))
                continue
            for k in exp:
                if k not in allowed:
                    extra.append("%s: %s" % (c.get("id"), k))
            if "exec" in exp and exp["exec"] not in exec_ok:
                bad_exec.append("%s: %r" % (c.get("id"), exp["exec"]))
            if "status" in exp and exp["status"] not in status_ok:
                bad_status.append("%s: %r" % (c.get("id"), exp["status"]))
    check("every expect key is in _schema.json's vocabulary", not extra, extra)
    check("every exec value is incr / replay / either", not bad_exec, bad_exec)
    check("every status value is one the runner understands",
          not bad_status, bad_status)



def test_expr_expectations():
    """A case may compute its expectation; the evaluator is the AST-whitelisted
    one (recipes.evaluate), NOT eval.  Both halves matter: the number has to be
    right and the door has to stay shut."""
    got = BA.num("=8000 - pi*8**2*10", "expect.volume_mm3")
    check("an '=expr' expectation is evaluated (8000 - pi*8^2*10)",
          abs(got - 5989.3808) < 1e-3, got)
    check("a plain number passes through unchanged", BA.num(8000) == 8000.0)
    unsafe = None
    try:
        BA.num("=__import__('os').system('echo hi')", "expect.volume_mm3")
    except Exception as exc:                 # noqa: BLE001
        unsafe = str(exc)
    check("an '=expr' that imports anything is REFUSED", bool(unsafe), unsafe)
    unsafe2 = None
    try:
        BA.num("=open('x')", "expect.volume_mm3")
    except Exception as exc:                 # noqa: BLE001
        unsafe2 = str(exc)
    check("an '=expr' that calls a non-whitelisted name is REFUSED",
          bool(unsafe2), unsafe2)


def obs(volume=1000.0, bodies=1, bbox=None, kind="incr", reason=None,
        status="built", intent="build", n_steps=2, n_changed=1, fail=None):
    return {"measured": {"volume_mm3": volume, "bodies": bodies,
                         "bbox_mm": bbox},
            "exec": {"kind": kind, "exec": kind, "reason": reason},
            "status": status, "intent": intent, "n_steps": n_steps,
            "n_changed": n_changed, "fail": fail}


def names(result):
    return {c["name"]: c["ok"] for c in result["checks"]}


def test_judge_volume_and_shape():
    case = {"id": "X1", "expect": {"volume_mm3": 1000.0, "tol_pct": 0.5,
                                   "bbox_mm": [-10, -10, 0, 10, 10, 10]}}
    r = BA.judge(case, obs(volume=1000.0, bbox=[-10, -10, 0, 10, 10, 10]))
    check("judge: an exact volume and bbox pass", r["ok"], r["checks"])
    r = BA.judge(case, obs(volume=1010.0, bbox=[-10, -10, 0, 10, 10, 10]))
    check("judge: 1% off fails a 0.5% tolerance", not r["ok"], r["checks"])
    r = BA.judge(case, obs(volume=1000.0, bbox=[-10, -10, 0, 10, 10, 20]))
    check("judge: the right volume in the wrong place fails the bbox",
          not r["ok"], r["checks"])


def test_judge_bodies_red_line():
    r = BA.judge({"expect": {}}, obs(bodies=2))
    check("judge: TWO bodies fails even when 'bodies' is not written "
          "(the single-solid red line)", not r["ok"], r["checks"])
    r = BA.judge({"expect": None}, obs(bodies=2))
    check("judge: a record-only case does not judge the body count either",
          r["ok"] and r["mode"] == "record", r)


def test_judge_exec():
    """The 2026-11-17 bug class: correct numbers, silent fallback."""
    case = {"expect": {"exec": "incr", "volume_mm3": 1000.0}}
    r = BA.judge(case, obs(kind="incr"))
    check("judge: exec=incr passes when the delta was applied", r["ok"],
          r["checks"])
    r = BA.judge(case, obs(kind="fallback",
                           reason="gate: volume 990 vs 1000"))
    check("judge: exec=incr FAILS on a fallback, even with the right volume",
          not r["ok"], r["checks"])
    r = BA.judge(case, obs(kind="not_attempted",
                           reason="no previous part on disk (first turn)"))
    check("judge: exec=incr FAILS when the delta was never attempted",
          not r["ok"], r["checks"])
    r = BA.judge(case, obs(kind="fallback", reason="gate"),
                 )
    check("judge: ...and the failure detail names the reason",
          any("gate" in c["detail"] for c in r["checks"]), r["checks"])

    rp = {"expect": {"exec": "replay"}}
    r = BA.judge(rp, obs(kind="not_attempted", reason="first turn"))
    check("judge: exec=replay passes for a first turn", r["ok"], r["checks"])
    r = BA.judge(rp, obs(kind="incr"))
    check("judge: exec=replay FAILS when the delta ran", not r["ok"],
          r["checks"])
    r = BA.judge({"expect": {"exec": "replay", "allow_fallback": True}},
                 obs(kind="fallback", reason="gate"))
    check("judge: allow_fallback lets a declared-fallback turn pass",
          r["ok"], r["checks"])

    r = BA.judge({"expect": {}}, obs(kind="fallback", reason="gate"))
    check("judge: no exec key means either path is accepted", r["ok"],
          r["checks"])


def test_judge_status_and_steps():
    r = BA.judge({"expect": {"intent": "gap"}},
                 obs(status="gap", intent="gap", volume=None, bodies=None))
    check("judge: a gap card passes intent/status", r["ok"], r["checks"])
    r = BA.judge({"expect": {"intent": "gap"}}, obs(status="built"))
    check("judge: a built turn fails an expected gap", not r["ok"], r["checks"])

    r = BA.judge({"expect": {"steps_min": 3, "steps_max": 8,
                             "changed_min": 1}}, obs(n_steps=7, n_changed=1))
    check("judge: step-count range and changed_min pass", r["ok"], r["checks"])
    r = BA.judge({"expect": {"steps_max": 3}}, obs(n_steps=7))
    check("judge: too many steps fails steps_max", not r["ok"], r["checks"])
    r = BA.judge({"expect": {"changed_min": 2}}, obs(n_steps=7, n_changed=1))
    check("judge: changed_min catches a turn that changed nothing",
          not r["ok"], r["checks"])


def test_judge_failure_reported():
    r = BA.judge({"expect": {"status": "built"}},
                 obs(volume=None, bodies=None, fail="gate refused"))
    check("judge: a failed turn fails a 'built' expectation", not r["ok"],
          r["checks"])
    r = BA.judge({"expect": None},
                 obs(volume=None, bodies=None, fail="gate refused"))
    check("judge: a record-only case records a failure without failing",
          r["ok"] and r["mode"] == "record", r)


def test_exec_kind():
    check("exec_kind: incr",
          BA.exec_kind({"exec": "incr"})["kind"] == "incr")
    check("exec_kind: a fallback is 'fallback', not 'replay'",
          BA.exec_kind({"exec": "replay",
                        "incr_fallback": "gate"})["kind"] == "fallback")
    check("exec_kind: a skip is 'not_attempted'",
          BA.exec_kind({"exec": "replay",
                        "incr_skip": "first turn"})["kind"] == "not_attempted")
    # This used to assert "unknown", which was the 2026-11-24 defect: the
    # 2026-11-18 contract is that exec is one of three states, and a fourth
    # value made "it tried and gave up" indistinguishable from "it never ran"
    # in the report (55 turns of one full run read "unknown").  The verdict for
    # a `replay` expectation is unchanged -- selftest_exec_kind.py pins that
    # separately; here we only pin the NAME of the state.
    k = BA.exec_kind({"exec": "replay"})
    check("exec_kind: a bare replay is 'not_attempted' with a reason, not a "
          "fourth 'unknown' state",
          k["kind"] == "not_attempted" and k.get("reason")
          and k.get("unresolved") is True, k)


def test_family_summary():
    rows = [
        {"ok": True, "turns": [
            {"n": 1, "exec": {"kind": "not_attempted", "reason": "first"}},
            {"n": 2, "exec": {"kind": "incr"}},
            {"n": 3, "exec": {"kind": "fallback", "reason": "gate: x"}}]},
        {"ok": False, "turns": [
            {"n": 1, "exec": {"kind": "not_attempted", "reason": "first"}},
            {"n": 2, "exec": {"kind": "incr"}}]},
    ]
    s = BA.summarise_family(rows)
    check("summary: counts cases", s["cases"] == 2 and s["passed"] == 1, s)
    check("summary: counts turns and incr turns",
          s["turns"] == 5 and s["incr_turns"] == 2, s)
    check("summary: the incrementality share is over LATER turns only",
          s["later_turns"] == 3 and s["later_incr"] == 2
          and s["later_incr_pct"] == 66.7, s)
    check("summary: the fallback reason is counted",
          any("gate" in k for k, _ in s["not_incremental"]), s)


def test_case_files_present():
    """The five chains already accepted on a real machine must be on file.

    runs/merge_accept_2026-11-17/accept.py proved SC-003 / SC-019 / SC-017 /
    SC-011 / SC-004+edit pass.  Those five are the batch runner's known-green
    baseline: if the runner cannot reproduce them, the runner is what is
    broken, not the cases.
    """
    cases = load_cases()
    refs = set()
    for c in cases:
        for r in (c.get("cites") or []):
            refs.add(r)
        if c.get("ref"):
            refs.add(c["ref"])
    for want in ("SC-003", "SC-011", "SC-017", "SC-019"):
        check("the accepted sample %s has a case file" % want, want in refs,
              sorted(refs))


def test_status_any():
    """A contradictory sentence has more than one honest answer -- but a silent
    build is not one of them."""
    exp = {"expect": {"status_any": ["clarify", "gap"]}}
    r = BA.judge(exp, {"measured": {}, "exec": {"kind": "unknown"},
                       "status": "gap", "intent": "gap"})
    check("status_any: accepts gap", r["ok"], r["checks"])
    r = BA.judge(exp, {"measured": {}, "exec": {"kind": "unknown"},
                       "status": "clarify", "intent": "clarify"})
    check("status_any: accepts clarify", r["ok"], r["checks"])
    r = BA.judge(exp, {"measured": {"bodies": 1},
                       "exec": {"kind": "not_attempted"},
                       "status": "built", "intent": "build"})
    check("status_any: still fails a silent build", not r["ok"], r["checks"])


def test_contact_tolerance():
    """The generator's tolerance may widen ONLY for the documented fusion cause."""
    import _gen_wave5_cases as W5
    a = W5.box(-50, -50, 0, 50, 50, 20)
    b = W5.box(-50, -50, 20, 50, 50, 40)      # touches on the 100x100 face
    c = W5.box(-50, -50, 10, 50, 50, 30)      # overlaps by 10 mm
    tol1 = W5.Turn("s", [a], "replay").expect()["tol_pct"]
    t2 = W5.Turn("s", [a, b])
    tol2 = t2.expect()["tol_pct"]
    tol3 = W5.Turn("s", [a, c]).expect()["tol_pct"]
    check("tolerance: one piece keeps the plain 0.5%", tol1 == 0.5, tol1)
    check("tolerance: a touching pair widens by its contact area, no more",
          1.0 < tol2 < 6.0, (tol2, t2.contact_shortfall()))
    check("tolerance: an overlapping pair does NOT widen", tol3 == 0.5, tol3)


def test_report_header_separates_env():
    """The 8am reader must see "pass / verdicts", not "pass / all cases".

    Measured 2026-12-07 (run 20261207_093053): the console said 65/102 while 12
    of the 37 non-passes were gateway deaths.  Against the 11-25 baseline
    (68/102) that reads as a regression; over cases that got a verdict it is
    72.2% vs 72.3%.  The header now carries both numbers.
    """
    import tempfile
    import batch_report as RP
    import batch_table as T
    cases = T.load_cases()
    rows = {}
    for c in cases[:6]:
        if len(rows) < 4:
            rows[c["id"]] = {"case": c["id"], "ok": True, "status": "pass",
                             "turns": [], "checks": []}
        else:
            rows[c["id"]] = {"case": c["id"], "ok": False,
                             "status": "env_error", "turns": [], "checks": []}
    with tempfile.TemporaryDirectory() as tmp:
        text = RP.build_report(cases, rows, Path(tmp),
                               {"sw_exec": "incr", "model": "m"})
    head = "\n".join(text.splitlines()[:8])
    check("report: the header shows pass over CASES-WITH-A-VERDICT",
          "通过 4 / 4 判定" in head and "环境死亡 2 例" in head, head)
    check("report: the env deaths are named",
          rows and sum(1 for r in rows.values()
                       if r.get("status") == "env_error") == 2
          and "环境死亡的例" in head, head)


def main():
    test_table()
    test_expect_vocabulary()
    test_expr_expectations()
    test_judge_volume_and_shape()
    test_judge_bodies_red_line()
    test_judge_exec()
    test_judge_status_and_steps()
    test_judge_failure_reported()
    test_exec_kind()
    test_family_summary()
    test_case_files_present()
    test_status_any()
    test_contact_tolerance()
    test_report_header_separates_env()
    print("\n%d ok, %d failed" % (len(PASS), len(FAIL)))
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
