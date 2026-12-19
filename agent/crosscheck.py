# -*- coding: utf-8 -*-
"""L4 cross-check: re-read the same ODB through the abaqus-python bypass.

Why
---
The in-kernel extract (``CODE["extract"]``) and the standalone reader
(``scripts/extract_results.py``) are two independent implementations of the
same measurement.  If they agree to 1e-6, the *reading* is trustworthy; if they
disagree, the problem is the measurement, not the physics -- which is worse and
must fail the run.

Hard constraints
----------------
* Never inside the solve window.  The caller passes N9 state, and this module
  refuses to start while the job is still live: a ``.lck`` **without** a
  completed ``.sta``.  A finished ``.sta`` outranks a lingering lock --
  Abaqus releases the file a moment after the solver prints COMPLETED, and
  treating that second as "still solving" made the rung flaky (run R6 was
  refused at N9 and the lock was gone two seconds later).
* ``abq2020.bat python`` does not touch the socket bridge (independent
  interpreter), so it cannot freeze the CAE GUI.  It is also NOT bound by the
  45 s in-kernel cap: the subprocess gets its own policy timeout (120 s).
* A missing bypass (no bat, no licence, timeout, rc != 0) is ``unavailable``,
  never an error: the level simply caps out.  Only a value mismatch is a
  ``mismatch`` and escalates to rc 6.
"""

from __future__ import annotations

import json
import os
import subprocess
import time
from pathlib import Path

ART_PARAMS = "crosscheck_params.json"
ART_RESULT = "crosscheck.json"
SUB_DIR = "crosscheck"


def _dig(data, path):
    cur = data
    for key in path:
        if not isinstance(cur, dict):
            return None
        cur = cur.get(key)
        if cur is None:
            return None
    return cur


def _rel(a, b):
    """Relative difference, absolute when the reference is zero."""
    a = float(a)
    b = float(b)
    if abs(b) < 1e-30:
        return abs(a - b)
    return abs(a - b) / abs(b)


def _posix(p):
    return str(p).replace("\\", "/")


def build_params(l4, spec, odb_path, workdir, job_name):
    """The params file scripts/extract_results.py expects (env PLATEHOLE_PARAMS).

    ``want`` is derived from the L4 item table so the two readers always ask
    for the same quantities.
    """
    items = list(l4.get("items") or [])
    want = []
    for it in items:
        head = str((it.get("bypass") or [""])[0])
        if head and head not in want:
            want.append(head)
    # extract_results.py reads sigma/hole/width unconditionally; KT is only
    # computed when requested, so the geometry defaults are harmless for cube.
    return {
        "odb": _posix(odb_path),
        "workdir": _posix(workdir),
        "job_name": str(job_name),
        "want": want,
        "sigma_MPa": float(spec.get("sigma") or spec.get("pressure") or 1.0),
        "hole_dia_mm": float(spec.get("hole_dia") or 1.0),
        "plate_wid_mm": float(spec.get("plate_wid") or 1.0),
    }


def run_bat(abaqus_bat, script, params_path, cwd, timeout_s):
    """Run the bypass reader. Returns {ok, rc, kind, stdout_tail, duration_s}."""
    env = dict(os.environ)
    env["PLATEHOLE_PARAMS"] = str(params_path)
    cmd = [str(abaqus_bat), "python", str(script)]
    t0 = time.time()
    try:
        proc = subprocess.run(cmd, cwd=str(cwd), env=env, capture_output=True,
                              text=True, errors="replace", timeout=timeout_s)
    except subprocess.TimeoutExpired:
        return {"ok": False, "kind": "timeout", "rc": None,
                "duration_s": round(time.time() - t0, 1),
                "reason": "bypass timed out after %ss" % timeout_s}
    except OSError as exc:
        # .bat is not directly spawnable from every context: retry via cmd /c
        # (same fallback as webui/e2e_smoke.py::run_verify).
        try:
            proc = subprocess.run(["cmd", "/c"] + cmd, cwd=str(cwd), env=env,
                                  capture_output=True, text=True, errors="replace",
                                  timeout=timeout_s)
        except (OSError, subprocess.SubprocessError) as exc2:
            return {"ok": False, "kind": "unavailable", "rc": None,
                    "duration_s": round(time.time() - t0, 1),
                    "reason": "bypass not runnable: %s (%s)" % (exc, exc2)}
    out = (proc.stdout or "") + (proc.stderr or "")
    ok = (proc.returncode == 0) and ("EXTRACT_OK" in out)
    return {"ok": ok, "rc": int(proc.returncode),
            "duration_s": round(time.time() - t0, 1),
            "kind": ("ok" if ok else "unavailable"),
            "stdout_tail": out[-800:],
            "reason": None if ok else "bypass rc=%s" % proc.returncode}


def parse_summary(path):
    """Read <workdir>/summary.json; None when absent/unreadable."""
    try:
        return json.loads(Path(str(path)).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def compare(items, main_values, bypass_doc, rel_tol):
    """Item-by-item comparison. Missing keys are 'unavailable', not 'mismatch'."""
    values = (bypass_doc or {}).get("values") or {}
    rows = []
    missing = []
    bad = []
    for it in items or []:
        key = it.get("key")
        path = it.get("bypass") or []
        bv = _dig(values, path)
        mv = (main_values or {}).get(key)
        row = {"key": key, "path": "values." + ".".join(str(p) for p in path),
               "main": mv, "bypass": bv}
        if mv is None or bv is None:
            row["status"] = "missing"
            row["rel"] = None
            missing.append(key)
        else:
            rel = _rel(mv, bv)
            row["rel"] = rel
            row["status"] = "pass" if rel <= rel_tol else "mismatch"
            if row["status"] == "mismatch":
                bad.append(key)
        rows.append(row)
    if missing:
        status = "unavailable"
        reason = "bypass missing keys: %s" % ", ".join(missing)
    elif bad:
        status = "mismatch"
        worst = max(r["rel"] for r in rows if r.get("rel") is not None)
        reason = "bypass disagrees on %s (worst rel %.3e > tol %.1e)" % (
            ", ".join(bad), worst, rel_tol)
    else:
        status = "achieved"
        reason = "all items agree within %.1e" % rel_tol
    return {"status": status, "reason": reason, "items": rows,
            "rel_tol": rel_tol}


def _reusable(prev, odb):
    """Same ODB bytes + mtime -> reuse the previous verdict (HITL-C revise)."""
    if not isinstance(prev, dict):
        return False
    try:
        st = odb.stat()
    except OSError:
        return False
    return (prev.get("odb_bytes") == st.st_size
            and str(prev.get("odb_mtime")) == str(round(st.st_mtime, 3)))


def _sta_completed(path):
    """True when the ``.sta`` says the analysis finished.

    ``.sta`` carries localized bytes on a Chinese Windows, so decode with
    ``errors="replace"`` rather than trusting the console encoding -- a
    UnicodeDecodeError here would silently switch the guard off.
    """
    try:
        text = Path(path).read_bytes().decode("utf-8", "replace")
    except OSError:
        return False
    return "HAS COMPLETED SUCCESSFULLY" in text.upper()


def evaluate(l4, spec, main_values, run_dir, job_name,
             odb_path=None, timeout_s=None, force=False):
    """Run the bypass reader and compare against the in-kernel values.

    Never raises: every environment problem collapses into
    ``status="unavailable"`` with a human reason.  Writes
    ``crosscheck_params.json`` and ``crosscheck.json`` into ``run_dir``.
    """
    l4 = l4 or {}
    run_dir = Path(str(run_dir))
    try:
        odb = Path(str(odb_path)) if odb_path else (run_dir / ("%s.odb" % job_name))
        if not odb.is_file():
            return {"status": "unavailable", "reason": "odb missing: %s" % odb,
                    "items": [], "artifact": None}
        lck = run_dir / ("%s.lck" % job_name)
        sta = run_dir / ("%s.sta" % job_name)
        if lck.exists() and not _sta_completed(sta):
            return {"status": "unavailable",
                    "reason": "refused: solve lock still present (%s)" % lck.name,
                    "items": [], "artifact": None}
        art = run_dir / ART_RESULT
        if (not force) and art.is_file():
            prev = parse_summary(art)
            if _reusable(prev, odb):
                out = dict(prev)
                out["reused"] = True
                return out

        bat = os.environ.get("CAE_AGENT_ABAQUS_BAT") or l4.get("abaqus_bat") or ""
        script = Path(str(l4.get("script") or "scripts/extract_results.py"))
        if not script.is_absolute():
            script = Path(str(l4.get("root") or Path(__file__).resolve().parent.parent)) / script
        if not bat or not Path(str(bat)).is_file():
            return {"status": "unavailable",
                    "reason": "abq2020.bat not found: %s" % (bat or "<unset>"),
                    "items": [], "artifact": None}
        if not script.is_file():
            return {"status": "unavailable",
                    "reason": "bypass script not found: %s" % script,
                    "items": [], "artifact": None}

        workdir = run_dir / SUB_DIR
        workdir.mkdir(parents=True, exist_ok=True)
        params = build_params(l4, spec, odb, workdir, job_name)
        params_path = run_dir / ART_PARAMS
        params_path.write_text(json.dumps(params, ensure_ascii=False, indent=2),
                               encoding="utf-8")
        try:
            st = odb.stat()
            odb_bytes, odb_mtime = st.st_size, round(st.st_mtime, 3)
        except OSError:
            odb_bytes, odb_mtime = None, None

        to = float(timeout_s if timeout_s is not None else (l4.get("timeout_s") or 120))
        rr = run_bat(bat, script, params_path, workdir, to)
        if not rr.get("ok"):
            return {"status": "unavailable", "reason": rr.get("reason"),
                    "items": [], "artifact": None, "cmd": " ".join(
                        [str(bat), "python", str(script)]),
                    "rc": rr.get("rc"), "duration_s": rr.get("duration_s"),
                    "stdout_tail": rr.get("stdout_tail")}

        doc = parse_summary(workdir / "summary.json")
        if doc is None:
            return {"status": "unavailable",
                    "reason": "bypass wrote no summary.json (rc=%s)" % rr.get("rc"),
                    "items": [], "artifact": None,
                    "stdout_tail": rr.get("stdout_tail")}

        out = compare(l4.get("items") or [], main_values, doc,
                      float(l4.get("rel_tol") or 1e-6))
        out.update({"kind": "bypass",
                    "cmd": " ".join([str(bat), "python", str(script)]),
                    "rc": rr.get("rc"), "duration_s": rr.get("duration_s"),
                    "odb": _posix(odb), "odb_bytes": odb_bytes,
                    "odb_mtime": odb_mtime, "params": ART_PARAMS,
                    "artifact": ART_RESULT, "reused": False,
                    "bypass_meta": {"n_nodes": doc.get("n_nodes"),
                                    "step": doc.get("step")}})
        try:
            art.write_text(json.dumps(out, ensure_ascii=False, indent=2, default=str),
                           encoding="utf-8")
        except OSError:
            pass
        return out
    except Exception as exc:                        # never break N9
        return {"status": "unavailable",
                "reason": "crosscheck error: %s: %s" % (type(exc).__name__, exc),
                "items": [], "artifact": None}
