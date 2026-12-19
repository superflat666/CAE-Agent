"""Interactive real-kernel acceptance of a SolidWorks-exported STEP. No LLM."""
import argparse
import asyncio
import hashlib
import json
import sys
from datetime import datetime, timezone
from pathlib import Path
ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/'agent'))
import simulation_spec as SIM
from force_regions import check_vector_balance


def cases():
    return json.loads((ROOT/'benchmarks/cae/cases.json').read_text(encoding='utf-8'))['cases']


def reference_ok(case, preview):
    if 'expected_rp_mm' not in case:
        return True
    try:
        import math
        p=preview['reference_point']['actual_point_mm']
        return len(p)==3 and math.dist(p,case['expected_rp_mm'])<=0.001 and preview['coupling']==case['spec']['loaded_region']['coupling']
    except (KeyError,TypeError,ValueError,OverflowError):
        return False


def geometry_ok(case, preview):
    try:
        b=preview['bbox_mm']; v=float(preview['volume_mm3']); want=case['bbox_mm']
        return len(b)==6 and all(abs(float(x)-y)<=0.1 for x,y in zip(b,want)) and abs(v-case['volume_mm3'])/case['volume_mm3']<=0.005
    except (KeyError,TypeError,ValueError,OverflowError): return False


async def run(case,step,out):
    import cae_agent as A
    import solve_stage as K
    spec=SIM.normalize(case['spec'])
    print('CASE:',case['id'],case['geometry'])
    print(json.dumps(spec,ensure_ascii=False,indent=2))
    if input('Type APPROVE to start Abaqus preparation: ').strip()!='APPROVE':return 2
    async def confirm(selection):
        print(json.dumps(selection,ensure_ascii=False,indent=2))
        if not geometry_ok(case,selection) or not reference_ok(case,selection):
            print('Imported geometry or reference point did not match benchmark; refusing submission.')
            return False
        return input('Inspect selected entities in Abaqus; type SUBMIT to run: ').strip()=='SUBMIT'
    out.mkdir(parents=True,exist_ok=False)
    opts=dict(SIM.solver_options(spec),confirm_regions=confirm,job_name='B'+case['id'])
    digest=hashlib.sha256(step.read_bytes()).hexdigest()
    try:
        async with A.open_mcp_session(A.load_config(),kind='abaqus') as session:
            result=await K.run_stage(session,step,out,opts=opts)
    except Exception as exc:
        result={'rc':7,'reason':type(exc).__name__+': '+str(exc),'measured':{}}
    measured=result.get('measured') or {}
    expected=case['expected_reaction_n']; actual=measured.get('reaction_vector_n')
    bad=check_vector_balance(actual,[-x for x in expected],2.0)
    passed=result.get('rc')==0 and not bad and reference_ok(case,measured)
    evidence={'case':case,'spec':spec,'step_sha256':digest,
              'utc':datetime.now(timezone.utc).isoformat(),'code':K.CODE_VERSION,'result':result,
              'reference_check_ok':reference_ok(case,measured),
              'independent_reaction_check':{'expected_n':expected,'actual_n':actual,'tolerance_pct':2.0,'reason':bad or None},'passed':passed}
    (out/'acceptance.json').write_text(json.dumps(evidence,ensure_ascii=False,indent=2,default=str)+'\n',encoding='utf-8')
    print('PASS' if passed else 'NOT PASSED',out/'acceptance.json')
    return 0 if passed else 1


def main():
    ap=argparse.ArgumentParser(description=__doc__)
    ap.add_argument('--list',action='store_true');ap.add_argument('--case');ap.add_argument('--step',type=Path)
    ap.add_argument('--out',type=Path);ap.add_argument('--trusted-local',action='store_true')
    args=ap.parse_args(); records=cases()
    if args.list:
        for c in records:print(c['id'],c['geometry'])
        return 0
    if not args.trusted_local or not args.case or not args.step or not args.out:
        ap.error('provide --trusted-local, --case, --step and a fresh --out directory')
    if sys.platform!='win32':ap.error('real-kernel acceptance requires Windows')
    case=next((c for c in records if c['id']==args.case),None)
    if not case or not args.step.is_file() or args.out.exists():ap.error('invalid case/STEP or output directory already exists')
    return asyncio.run(run(case,args.step.resolve(),args.out.resolve()))

if __name__=='__main__':sys.exit(main())
