import unittest
import sys
import json
import tempfile
import hashlib
from types import SimpleNamespace
from unittest.mock import patch
from pathlib import Path
import run_windows_acceptance as B
from run_windows_acceptance import plan, selected_plan

class PlanTests(unittest.TestCase):
    def test_geometry_mapping(self):
        rows=dict(plan(Path('box.step'),Path('hole.step'),Path('cylinder.step')))
        self.assertEqual(len(rows),8)
        self.assertEqual(rows['F03'],Path('hole.step'))
        self.assertEqual(rows['F04'],Path('cylinder.step'))
        for id in ('P01','F01','F02','R01','R02','R03'):
            self.assertEqual(rows[id],Path('box.step'))

    def test_suffix_explicitly_excludes_prior_cases(self):
        full=plan(Path('box.step'),Path('hole.step'),Path('cylinder.step'))
        selected, prior=selected_plan(full,'F01')
        self.assertEqual(prior,['P01'])
        self.assertEqual([c for c,_ in selected],['F01','F02','F03','F04','R01','R02','R03'])
        self.assertEqual(selected_plan(full,None),(full,[]))
        self.assertEqual(selected_plan(full,'R03'),(full[-1:],[c for c,_ in full[:-1]]))
        with self.assertRaises(ValueError):selected_plan(full,'fake')

    def test_driver_suffix_evidence_and_stop(self):
        for fail in (None,'F02'):
            with self.subTest(fail=fail),tempfile.TemporaryDirectory() as temp:
                root=Path(temp);out=root/'batch'; paths=[root/(x+'.step') for x in ('box','hole','cylinder')]
                for p in paths:p.write_bytes(p.name.encode())
                argv=['driver','--trusted-local','--solidworks-version','2025','--abaqus-version','2020',
                      '--cad-mcp-version','unknown','--abaqus-mcp-version','unknown',
                      '--box',str(paths[0]),'--hole',str(paths[1]),'--cylinder',str(paths[2]),
                      '--out',str(out),'--from-case','F01']
                seen=[]
                def child(args,check=False):
                    case=args[args.index('--case')+1];seen.append(case)
                    dest=Path(args[args.index('--out')+1]);dest.mkdir()
                    source=Path(args[args.index('--step')+1])
                    (dest/'acceptance.json').write_text(json.dumps({'passed':case!=fail,
                          'step_sha256':hashlib.sha256(source.read_bytes()).hexdigest()}))
                    return SimpleNamespace(returncode=int(case==fail))
                with patch.object(sys,'argv',argv),patch.object(sys,'platform','win32'),patch.object(B.subprocess,'run',child):
                    rc=B.main()
                summary=json.loads((out/'summary.json').read_text())
                self.assertEqual(summary['prior_cases_not_run'],['P01'])
                self.assertFalse(summary['passed']);self.assertFalse(summary['full_suite_passed'])
                self.assertEqual(summary['selected_cases_passed'],fail is None)
                self.assertEqual(rc,int(fail is not None))
                self.assertEqual(seen,['F01','F02'] if fail else ['F01','F02','F03','F04','R01','R02','R03'])

if __name__=='__main__':unittest.main(verbosity=2)
