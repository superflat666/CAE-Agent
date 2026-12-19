"""Drive agent/solve_stage.py against real STEP files through the live Abaqus bridge.

No SolidWorks, no web UI, no LLM: this is the fastest way to answer "can an
arbitrary part go STEP -> import -> C3D4 -> solve -> numbers", and it is what
the night's stage-2 test runs on (every part.step the modelling loop has ever
exported).

  sh runs/run_probe.sh runs/probe_solve_stage.py --list
  sh runs/run_probe.sh runs/probe_solve_stage.py <one.step>
  sh runs/run_probe.sh runs/probe_solve_stage.py --all --out-dir runs/_solve_sweep
  sh runs/run_probe.sh runs/probe_solve_stage.py --all --limit 5 --seed-mm 4

Each part gets its own sub-directory (job names must not collide in one Abaqus
cwd), its own solve_stage.json, and one line in the summary.  A part that
fails does NOT stop the sweep: the question is the distribution of failures,
not the first one.
"""
import argparse
import asyncio
import glob
import json
import os
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "agent"))

import cae_agent as A          # noqa: E402
import solve_stage as S        # noqa: E402


def find_steps():
    """Every session-level part.step, newest first (the modelling loop's output)."""
    out = []
    for p in glob.glob(str(ROOT / "sessions" / "*" / "part.step")):
        path = Path(p)
        try:
            if path.stat().st_size < 2000:      # a header-only export is not a part
                continue
        except OSError:
            continue
        # A size filter is not enough: measured 2026-11-26, one export is
        # 4452 bytes of valid STEP header with ZERO solids, so it passed the
        # 2000-byte test and occupied a sweep slot in every run.  Count the
        # solids instead -- cad_stage.step_counts already knows both forms
        # (MANIFOLD_SOLID_BREP and BREP_WITH_VOIDS).
        try:
            sys.path.insert(0, str(ROOT / "agent"))
            import cad_stage as _cad
            if _cad.step_counts(path).get("solids", 0) < 1:
                continue
        except Exception:
            pass
        out.append((path.stat().st_mtime, path))
    out.sort(reverse=True)
    return [p for _m, p in out]


async def one(cfg, step_path, out_dir, opts):
    sid = step_path.parent.name
    work = Path(out_dir) / sid
    work.mkdir(parents=True, exist_ok=True)
    opts = dict(opts or {})
    opts.setdefault("job_name", "S" + sid[-6:])
    t0 = time.time()
    try:
        async with A.open_mcp_session(cfg, kind="abaqus") as session:
            info = await session.call_tool("ping", {},
                                           read_timeout_seconds=None)
            text = "\n".join(getattr(c, "text", "") for c in
                             (getattr(info, "content", None) or []))
            res = await S.run_stage(session, step_path, work, opts=opts)
    except Exception as exc:                     # noqa: BLE001
        return {"session": sid, "rc": S.RC_ENV,
                "reason": "bridge: %s: %s" % (type(exc).__name__, str(exc)[:200]),
                "wall_s": round(time.time() - t0, 1), "measured": {}}
    res = dict(res or {})
    res["session"] = sid
    res.setdefault("wall_s", round(time.time() - t0, 1))
    return res


async def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("step", nargs="?", default=None)
    ap.add_argument("--all", action="store_true")
    ap.add_argument("--list", action="store_true")
    ap.add_argument("--limit", type=int, default=None)
    ap.add_argument("--out-dir", default=str(ROOT / "runs" / "_solve_sweep"))
    ap.add_argument("--seed-mm", type=float, default=None)
    ap.add_argument("--pressure-mpa", type=float, default=None)
    ap.add_argument("--timeout", type=float, default=None)
    args = ap.parse_args()

    steps = [Path(args.step)] if args.step else find_steps()
    if args.limit:
        steps = steps[:args.limit]
    if args.list:
        for p in steps:
            print("%9d B  %s" % (p.stat().st_size, p))
        print("\n%d STEP file(s)" % len(steps))
        return 0
    if not steps:
        print("no STEP files found")
        return 1

    opts = {}
    if args.seed_mm:
        opts["seed_mm"] = args.seed_mm
    if args.pressure_mpa:
        opts["pressure_mpa"] = args.pressure_mpa
    if args.timeout:
        opts["timeout_s"] = args.timeout

    cfg = A.load_config()
    out = Path(args.out_dir)
    out.mkdir(parents=True, exist_ok=True)
    print("abaqus bridge: %s" % cfg.get("server_py"))
    print("parts: %d   out: %s" % (len(steps), out))
    print()

    rows = []
    t_all = time.time()
    for i, p in enumerate(steps, 1):
        r = await one(cfg, p, out, opts)
        m = r.get("measured") or {}
        rows.append({"step": p.as_posix(), "session": r.get("session"),
                     "rc": r.get("rc"), "reason": r.get("reason"),
                     "wall_s": r.get("wall_s"),
                     "elements": m.get("elements"), "nodes": m.get("nodes"),
                     "max_mises_mpa": m.get("max_mises_mpa"),
                     "max_u_mm": m.get("max_u_mm")})
        print("[%2d/%2d] %-22s rc=%-2s %6.1fs  el=%-8s mises=%-12s %s"
              % (i, len(steps), r.get("session"), r.get("rc"),
                 r.get("wall_s") or 0, m.get("elements"),
                 ("%.3f" % m["max_mises_mpa"]) if m.get("max_mises_mpa") is not None
                 else "-", (r.get("reason") or "")[:70]), flush=True)

    (out / "summary.json").write_text(
        json.dumps(rows, ensure_ascii=False, indent=1), encoding="utf-8")
    ok = sum(1 for r in rows if r["rc"] == 0)
    print()
    print("solved %d / %d in %.0f s" % (ok, len(rows), time.time() - t_all))
    by_rc = {}
    for r in rows:
        by_rc[r["rc"]] = by_rc.get(r["rc"], 0) + 1
    print("rc distribution:", dict(sorted(by_rc.items())))
    return 0 if ok == len(rows) else 2


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
