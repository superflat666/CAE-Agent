"""Strict specification and actual rendered kernel tests; no vendor software."""
import asyncio
import ast
import json
import math
import unittest
import tempfile
from pathlib import Path
from unittest.mock import patch
from types import SimpleNamespace
import simulation_spec as S
import solve_stage as K


class SpecTests(unittest.TestCase):
    def test_defaults_are_explicit(self):
        d = S.normalize({})
        self.assertEqual(d['material'], K.MATERIAL)
        self.assertEqual((d['fixed_face'], d['loaded_face'], d['pressure_mpa']), ('zmin','zmax',10.0))
        self.assertEqual(len(d['defaults']), 8)
        self.assertEqual(d['seed_mm'], None)

    def test_explicit(self):
        raw = {'analysis': 'static_linear', 'material': 'aluminum', 'pressure_mpa': 0.25,
               'fixed_face':'xmax', 'loaded_face':'xmin', 'seed_mm': 2.5,
               'elem_type':'C3D10', 'study':True}
        d = S.normalize(raw)
        self.assertFalse(d['defaults'])
        opts = K.plan_opts(S.solver_options(d))
        self.assertEqual(opts['material']['E_mpa'], 70000)
        self.assertEqual(opts['pressure_mpa'], .25)
        self.assertEqual(opts['seed_mm'], 2.5)
        self.assertEqual(opts['fixed_face'], 'xmax')
        self.assertTrue(opts['study'])

    def test_reject(self):
        bad = [{'pressure_mpa': v} for v in (0,-1,float('nan'),float('inf'),True,'2')]
        bad += [{'seed_mm': v} for v in (0.1,-1,float('nan'),True)]
        bad += [{'material': '7075'}, {'analysis':'dynamic'}, {'unresolved':['point force']},
                {'fixed_face':'xmin','loaded_face':'ymax'}, {'fixed_face':'zmax'},
                {'study': 'yes'}, {'elem_type': 'S4'}, {'custom_code':'anything'}]
        bad += [{'material': dict(S.MATERIALS['steel'], nu=v)} for v in (-1,.5,float('nan'))]
        bad += [{'material': dict(S.MATERIALS['steel'], name='bad\"name')}]
        for raw in bad:
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                S.normalize(raw)

    def test_explicit_zero_poisson(self):
        mat = dict(S.MATERIALS['steel'], nu=0)
        self.assertEqual(K.plan_opts({'material':mat})['material']['nu'], 0)

    def test_solver_rejects_bad_numbers(self):
        for v in (float('nan'),float('inf'),0,-1):
            with self.subTest(v=v):
                self.assertTrue(K.check_volume(100,v))
                self.assertTrue(K.check_balance(v,1,100))
                with self.assertRaises(ValueError): K.plan_opts({'pressure_mpa':v})
        self.assertTrue(K.check_balance(1,1e300,1e300))

    def test_quote_safe(self):
        self.assertEqual(ast.literal_eval(K._q('C:/one/\"quote\"/a\\b')), 'C:/one/\"quote\"/a\\b')

    def test_parser_actual_model_contract(self):
        async def fake(cfg, messages, tools):
            self.assertEqual(tools, [])
            self.assertEqual(messages[1]['content'], 'user request')
            return {'message': {'content': '{"material":"aluminum","pressure_mpa":2}'}}
        self.assertEqual(asyncio.run(S.extract({},'user request',fake))['pressure_mpa'],2)
        for content in ('{"pressure_mpa":1,"pressure_mpa":2}', '{"pressure_mpa":NaN}', 'not JSON', '{"unresolved":["force"]}'):
            async def invalid(*_): return {'message': {'content':content}}
            with self.subTest(content=content), self.assertRaises(ValueError):
                asyncio.run(S.extract({}, 'user request', invalid))

    def test_study_partial_failure_and_requested_seed(self):
        calls = []
        async def fake_stage(session, step, out, opts=None, emit=None):
            calls.append(opts['seed_mm'])
            ok = len(calls) == 1
            return {'rc':0 if ok else 8, 'reason':None if ok else 'mesh failed',
                    'measured':{'elements':1000,'nodes':100,'max_u_mm':1} if ok else {}, 'evidence':{}}
        with tempfile.TemporaryDirectory() as d, patch.object(K, 'run_stage', fake_stage):
            result = asyncio.run(K.run_study(None, Path(d)/'part.step', d, {'seed_mm':3.0}))
            self.assertEqual(calls[0],3.0)
            self.assertEqual(result['rc'],8)
            self.assertEqual(result['reason'],'mesh failed')
            self.assertEqual(result['measured']['max_u_mm'],1)

    def test_rendered_odb_extraction_all_axes_and_families(self):
        # One 4 x 3 x 2 mm rectangular hexahedron, or a tetrahedron with
        # known loaded face. Fresh namespaces catch use-before-definition.
        coords = [(0,0,0),(4,0,0),(4,3,0),(0,3,0),(0,0,2),(4,0,2),(4,3,2),(0,3,2)]
        bbox = [0,0,0,4,3,2]
        for axis in range(3):
            for sign in (1,-1):
                with self.subTest(axis=axis,sign=sign), tempfile.TemporaryDirectory() as d:
                    p=Path(d)/'mock.odb';p.touch()
                    fixed='xyz'[axis]+('min' if sign==1 else 'max')
                    planes=K.bc_planes(bbox,fixed_face=fixed)
                    area=(6,8,12)[axis]
                    rf=[0.,0.,0.];rf[axis]=sign*3*area
                    for fam in ('C3D8R','C3D20R'):
                        inst=SimpleNamespace(nodes=[SimpleNamespace(label=i+1,coordinates=v) for i,v in enumerate(coords)], elements=[SimpleNamespace(label=1,type=fam,connectivity=list(range(1,9)))])
                        fr=SimpleNamespace(fieldOutputs={'RF':SimpleNamespace(values=[SimpleNamespace(data=rf)]), 'U':SimpleNamespace(values=[SimpleNamespace(magnitude=.01)])})
                        odb=SimpleNamespace(steps={'S':SimpleNamespace(frames=[fr])},rootAssembly=SimpleNamespace(instances={'Inst':inst}),close=lambda:None)
                        tokens={'ODB_PATH':K._q(str(p)),'JOB_NAME':'"J"','FAM_CORNERS':8,'AXIS':axis,'SIGN':sign,'ZMAX':planes['zmax'],'SPAN':planes['zmax']-planes['zmin'],'PRESSURE':3,'STEP_NAME':'"S"','INST_NAME':'"Inst"','Z_CUT':planes['zmin']+.1*(planes['zmax']-planes['zmin'])}
                        code=K._render(K.EXTRACT_CODE,tokens)
                        code='\n'.join(line for line in code.splitlines() if line not in ('from abaqus import *','from abaqusConstants import *','import mesh','import regionToolset','from odbAccess import openOdb','from abaqusConstants import MISES'))
                        ns={'openOdb':lambda **kwargs:odb,'MISES':'Mises'}
                        exec(compile(code,'<mock-odb>','exec'),ns)
                        result=K.parse_result(ns['result'])
                        self.assertAlmostEqual(result['mesh_volume_mm3'],24.)
                        self.assertAlmostEqual(result['loaded_area_mesh_mm2'],area)
                        self.assertAlmostEqual(result['reaction_projected_n'],3*area)
                        self.assertEqual(result['reaction_axis'],'xyz'[axis])
                        self.assertEqual(result['reaction_sign'],sign)
                        self.assertFalse(K.check_balance(result['reaction_projected_n'],3,area))

    def test_six_face_pair_directions_and_rendered_bc(self):
        bbox = [1., 2., 3., 11., 22., 33.]
        for axis in range(3):
            for sign in (1,-1):
                with self.subTest(axis=axis, sign=sign):
                    side='xyz'[axis]+('min' if sign==1 else 'max')
                    load='xyz'[axis]+('max' if sign==1 else 'min')
                    planes=K.bc_planes(bbox,fixed_face=side)
                    self.assertLess(planes['zmin'],planes['zmax'])
                    fixed_coord=bbox[axis if sign==1 else axis+3]
                    load_coord=bbox[axis+3 if sign==1 else axis]
                    self.assertAlmostEqual(planes['zmin']*sign,fixed_coord)
                    self.assertAlmostEqual(planes['zmax']*sign,load_coord)
                    calls=[]
                    class Faces:
                        def getByBoundingBox(self, **kwargs):
                            name='xyz'[axis]
                            self_keys=set(kwargs)
                            if self_keys != {name+'Min',name+'Max'}: raise AssertionError(self_keys)
                            coordinate=sum(kwargs.values())/2
                            calls.append(coordinate)
                            return [SimpleNamespace(index=0 if abs(coordinate-fixed_coord)<1e-6 else 1)]
                    class Assembly:
                        def __init__(self):
                            self.instances={'Inst':SimpleNamespace(faces=Faces())}
                            self.sets={}; self.surfaces={}
                        def Set(self,name,faces): self.sets[name]=faces
                        def Surface(self,name,side1Faces): self.surfaces[name]=side1Faces
                    class Model:
                        def __init__(self):
                            self.rootAssembly=Assembly(); self.parts={'Part':SimpleNamespace(faces=Faces(),getArea=lambda _: 120.)}
                            self.steps={}; self.boundaryConditions={}; self.loads={}
                        def StaticStep(self,**kw): self.steps[kw['name']]=kw
                        def EncastreBC(self,**kw): self.boundaryConditions[kw['name']]=kw
                        def Pressure(self,**kw): self.loads[kw['name']]=kw
                    model=Model()
                    tokens={'AXIS':axis,'SIGN':sign,'ZMIN':planes['zmin'],'ZMAX':planes['zmax'],'EPS':planes['eps'],
                            'MODEL_NAME':'"M"','INST_NAME':'"Inst"','PART_NAME':'"Part"','PRESSURE':3.,'STEP_NAME':'"S"'}
                    code=K._render(K.BC_CODE,tokens)
                    # Vendor imports are replaced by a minimal mock; the remaining real kernel chunk executes unchanged.
                    code='\n'.join(line for line in code.splitlines() if line not in ('from abaqus import *','from abaqusConstants import *','import mesh','import regionToolset'))
                    ns={'mdb':SimpleNamespace(models={'M':model}),'OFF':False,'UNSET':None,'UNIFORM':'uniform'}
                    exec(compile(code,'<mock-bc>','exec'),ns)
                    self.assertFalse(ns['result']['bc_fallback'])
                    self.assertAlmostEqual(calls[0],fixed_coord)
                    self.assertAlmostEqual(calls[1],load_coord)
                    self.assertEqual(model.loads['TopLoad']['magnitude'],3.)
                    self.assertEqual(model.boundaryConditions['FixBottom']['region'][0].index,0)
                    self.assertEqual(model.loads['TopLoad']['region'][0].index,1)
                    self.assertEqual(ns['result']['axis'], 'xyz'[axis])
                    self.assertEqual(K.plan_opts({'fixed_face':side,'loaded_face':load})['fixed_face'],side)


if __name__ == '__main__':
    unittest.main(verbosity=2)
