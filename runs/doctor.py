# -*- coding: utf-8 -*-
"""`python runs/doctor.py` -- the setup check a fresh clone runs first.

Local only: no network, no SolidWorks, no Abaqus. Probes the OCCT worker.  It must also work with the SYSTEM
python before `pip install` has been run, because that is the first command a
stranger types -- so the import of the agent is guarded and a failure is
reported as "these packages are missing, here is the command", not a traceback.

Exit code 0 = ready, 1 = missing something blocking, 2 = the check itself could
not run.
"""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "agent"))

import doctor as DOC  # noqa: E402


def main(argv=None):
    args = list(argv if argv is not None else sys.argv[1:])
    try:
        import cae_agent as A
        cfg = A.load_config()
    except Exception as exc:                # noqa: BLE001
        # Almost always ModuleNotFoundError on a bare clone.  Say which module.
        res = DOC.report_without_config(DOC.missing_deps())
        if not res["rows"]:
            res["rows"] = [{"ok": False, "label": "环境检查",
                            "detail": "%s: %s" % (type(exc).__name__, exc),
                            "fix": "pip install -r requirements.txt",
                            "blocking": True}]
            res["blocking_failures"] = ["环境检查"]
    else:
        res = DOC.report(cfg)
    print(DOC.render(res))
    if "--json" in args:
        import json
        print()
        print(json.dumps(res, ensure_ascii=False, indent=1))
    return 0 if res["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
