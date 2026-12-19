"""Run offline suites using the active Python interpreter. No CAD or LLM required."""
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SUITES = sorted(set(ROOT.glob("agent/*selftest*.py"))
                | set(ROOT.glob("webui/*selftest*.py"))
                | set(ROOT.glob("runs/batch/selftest_*.py"))
                | set(ROOT.glob("scripts/*selftest*.py"))
                | {ROOT / "agent/harness_redteam.py", ROOT / "runs/_solve_smoke.py"})


def main():
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    env = dict(os.environ)
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    fails = 0
    for path in SUITES:
        args = [sys.executable, str(path)]
        if path.name == "harness_redteam.py":
            args.append("--allow-missing-replay")
        timeout = 300 if path.name == "step_handover_selftest.py" else 120
        try:
            result = subprocess.run(args, cwd=ROOT, env=env, timeout=timeout,
                                    capture_output=True, text=True,
                                    encoding="utf-8", errors="replace")
        except subprocess.TimeoutExpired:
            fails += 1
            print(f"{str(path.relative_to(ROOT)):46} FAIL timeout ({timeout} s)", flush=True)
            continue
        bad = result.returncode != 0
        fails += int(bad)
        lines = (result.stdout or result.stderr or "").strip().splitlines()
        print(f"{str(path.relative_to(ROOT)):46} {'FAIL' if bad else 'ok':4} "
              + (lines[-1][:120] if lines else ""), flush=True)
        for line in lines:
            if line.startswith("SKIP "):
                print(line, flush=True)
        if bad:
            print(result.stdout, end="")
            print(result.stderr, end="", file=sys.stderr)
    print(f"suites: {len(SUITES)} | failing: {fails}")
    return min(fails, 120)


if __name__ == "__main__":
    sys.exit(main())
