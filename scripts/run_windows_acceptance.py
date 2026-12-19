"""Run proposed real-kernel benchmarks sequentially, retaining human approvals.

Requires configured licensed Windows applications and three pre-exported STEP
files. No LLM calls, no automatic approval, no publication or software install.
"""
import argparse
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import traceback
from datetime import datetime, timezone
from validate_cae_benchmark import cases


def plan(box, hole, cylinder):
    return [(c['id'], hole if c['id']=='F03' else cylinder if c['id']=='F04' else box) for c in cases()]


def selected_plan(steps, from_case=None):
    """Return a fresh suffix and explicitly record the unrun prefix."""
    if from_case is None:
        return list(steps), []
    ids = [case for case, _ in steps]
    if from_case not in ids:
        raise ValueError('unknown start case: ' + str(from_case))
    i = ids.index(from_case)
    return steps[i:], ids[:i]


def main():
    ap=argparse.ArgumentParser(description=__doc__)
    for key in ('box','hole','cylinder','out'):
        ap.add_argument('--'+key, type=Path, required=True)
    ap.add_argument('--trusted-local',action='store_true')
    ap.add_argument('--continue-on-failure',action='store_true')
    ap.add_argument('--from-case',choices=[c['id'] for c in cases()],help='run this case and all later cases in a new evidence directory; prior cases are not counted as passing here')
    ap.add_argument('--solidworks-version',required=True)
    ap.add_argument('--abaqus-version',required=True)
    ap.add_argument('--cad-mcp-version',required=True,help='Git commit or operator-observed version; unknown if unavailable')
    ap.add_argument('--abaqus-mcp-version',required=True)
    a=ap.parse_args()
    if sys.platform!='win32' or not a.trusted_local:
        ap.error('requires Windows and explicit --trusted-local')
    full_plan=plan(a.box.resolve(),a.hole.resolve(),a.cylinder.resolve())
    steps, earlier=selected_plan(full_plan,a.from_case)
    if any(not p.is_file() for _,p in steps) or a.out.exists():
        ap.error('all three STEP files must exist; output directory must be new')
    out=a.out.resolve();out.mkdir(parents=True,exist_ok=False)
    report={'utc':datetime.now(timezone.utc).isoformat(),'versions_operator_reported':{'solidworks':a.solidworks_version,'abaqus':a.abaqus_version,'cad_mcp':a.cad_mcp_version,'abaqus_mcp':a.abaqus_mcp_version,'python':sys.version},'cases':[],'passed':False}
    report.update(scope='suffix' if earlier else 'full', selected_cases=[c for c,_ in steps],
                  prior_cases_not_run=earlier, full_suite_passed=False, selected_cases_passed=False)
    script=Path(__file__).with_name('validate_cae_benchmark.py')
    def save():
        tmp=out/'summary.json.tmp';tmp.write_text(json.dumps(report,indent=2)+'\n',encoding='utf-8');tmp.replace(out/'summary.json')
    save()
    for case,step in steps:
        row={'id':case,'step_sha256':hashlib.sha256(step.read_bytes()).hexdigest(),'status':'RUNNING'};report['cases'].append(row);save()
        try:
            r=subprocess.run([sys.executable,str(script),'--trusted-local','--case',case,'--step',str(step),'--out',str(out/case)],check=False)
            row['returncode']=r.returncode
            result=out/case/'acceptance.json'
            row['status']='NOT_PASSED'
            if result.is_file():
                ev=json.loads(result.read_text(encoding='utf-8'))
                row['status']='PASS' if r.returncode==0 and ev.get('passed') is True and ev.get('step_sha256')==row['step_sha256'] else 'NOT_PASSED'
        except (OSError,ValueError,KeyboardInterrupt) as exc:
            row['status']='INTERRUPTED';row['error_type']=type(exc).__name__
            row['traceback']=traceback.format_exc();save();print(row['traceback'],file=sys.stderr);return 1
        save()
        if row['status']!='PASS' and not a.continue_on_failure:break
    report['selected_cases_passed']=len(report['cases'])==len(steps) and all(r['status']=='PASS' for r in report['cases'])
    report['full_suite_passed']=report['selected_cases_passed'] and not earlier
    # Preserve the historical meaning of 'passed' as full-suite acceptance.
    report['passed']=report['full_suite_passed'];save()
    print(('Selected cases passed; earlier cases require separate evidence' if earlier else 'All cases passed') if report['selected_cases_passed'] else 'Incomplete or unsuccessful acceptance',out/'summary.json')
    return 0 if report['selected_cases_passed'] else 1

if __name__=='__main__':sys.exit(main())
