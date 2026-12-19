"""Real OCCT STEP fixtures + actual generated export/native chunks with fake COM.
No SolidWorks, network or LLM. Fixture generation uses the configured worker Python.
"""
import asyncio
import math
import subprocess
import json
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import patch
import step_handover as H
import sw_rebuild as R
import sw_rebuild_selftest as T
import sw_incr as I
import cad_stage as C

BOX = dict(bodies=1, volume_mm3=8000., bbox_mm=[0,0,0,40,20,10], area_mm2=2800., centroid_mm=[20,10,5])
M = dict(BOX, volume_mm3=8000-math.pi*4**2*10, area_mm2=2800-2*math.pi*4**2+2*math.pi*4*10)

class Body:
    def __init__(self, measure): self.m = measure
    def GetBodyBox(self): return [x/1000 for x in self.m['bbox_mm']]
    def GetMassProperties(self, density):
        return [.02,.01,.005,self.m['volume_mm3']/1e9,self.m['area_mm2']/1e6,0,0,0,0,0,0,0]

class Doc:
    def __init__(self, title, measure, path=''):
        self.title, self.m, self.path = title, measure, path
        self.saves = []
        self.step_bytes = None
    def GetTitle(self): return self.title
    def GetPathName(self): return self.path
    def GetSaveFlag(self): return False
    def GetBodies2(self, *args): return [Body(self.m)]
    def SaveAs3(self, path, *args):
        self.saves.append(path)
        if Path(path).suffix.lower()=='.step':
            Path(path).write_bytes(self.step_bytes)
        else:
            Path(path).write_bytes(b'native'); self.path=path; self.title=Path(path).name
        return 0

class SW:
    def __init__(self, built, foreign, imported):
        self.ActiveDoc=built; self.docs=[foreign,built]; self.imported=imported; self.closed=[]
    def GetDocuments(self): return tuple(self.docs)
    def GetImportFileData(self,p): raise AssertionError('COM import forbidden')
    def LoadFile4(self,p,*args): raise AssertionError('COM import forbidden')
    def CloseDoc(self,title):
        self.closed.append(title); self.docs=[d for d in self.docs if d.title!=title]; self.ActiveDoc=self.docs[-1]
    def ActivateDoc3(self,title,*args): self.ActiveDoc=next(d for d in self.docs if d.title==title)

class DispatchProxy:
    """A new callable dispatch wrapper for the same underlying document.

    Like dynamic pywin32 CDispatch, calling this wrapper is a DEFAULT-member
    invocation, not a way to retrieve a ModelDoc2 property.
    """
    def __init__(self, document):
        self.document = document
        self._oleobj_ = object()
    def __getattr__(self, name): return getattr(self.document, name)
    def __call__(self): raise TypeError('document has no default member')
    def __eq__(self, other): return self is other

class ProxySW(SW):
    def __init__(self, built, foreign, imported, active=None, failure=None):
        self._active = built if active is None else active
        self.docs = [foreign, built]; self.imported = imported; self.closed = []
        self.failure = failure; self.activations = []
    @property
    def ActiveDoc(self): return DispatchProxy(self._active) if self._active is not None else None
    def GetDocuments(self): return tuple(DispatchProxy(d) for d in self.docs)
    def ActivateDoc3(self, title, use_pref, option, errors):
        self.activations.append(title)
        target = next(d for d in self.docs if d.title == title)
        if self.failure == 'no_effect': return DispatchProxy(target)
        if self.failure == 'error': errors.value = 3; return DispatchProxy(target)
        if self.failure == 'wrong_return':
            self._active = target
            return DispatchProxy(self.docs[0])
        self._active = target
        return DispatchProxy(target)
    def LoadFile4(self, p, *args): raise AssertionError('COM import forbidden')
    def CloseDoc(self, title):
        self.closed.append(title)
        self.docs = [d for d in self.docs if d.title != title]
        self._active = self.docs[0]


def generate_fixtures(root):
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox, BRepPrimAPI_MakeCylinder
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut
    from OCP.BRep import BRep_Builder
    from OCP.TopoDS import TopoDS_Compound
    from OCP.gp import gp_Pnt, gp_Ax2, gp_Dir
    from OCP.STEPControl import STEPControl_Writer, STEPControl_AsIs
    from OCP.IFSelect import IFSelect_RetDone
    from OCP.TopExp import TopExp_Explorer
    from OCP.TopAbs import TopAbs_FACE
    box = BRepPrimAPI_MakeBox(40,20,10).Shape()
    cylinder = BRepPrimAPI_MakeCylinder(gp_Ax2(gp_Pnt(20,10,-1),gp_Dir(0,0,1)),4,12).Shape()
    hole = BRepAlgoAPI_Cut(box,cylinder).Shape()
    two = TopoDS_Compound(); builder = BRep_Builder(); builder.MakeCompound(two)
    builder.Add(two,box); builder.Add(two,BRepPrimAPI_MakeBox(gp_Pnt(100,0,0),40,20,10).Shape())
    faces = TopExp_Explorer(box,TopAbs_FACE)
    for name,shape in [('box',box),('hole',hole),('two',two),('face',faces.Current())]:
        writer = STEPControl_Writer()
        assert writer.Transfer(shape,STEPControl_AsIs) == IFSelect_RetDone
        assert writer.Write(str(Path(root)/(name+'.step'))) == IFSelect_RetDone

class Tests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.fixtures = tempfile.TemporaryDirectory(); cls.addClassCleanup(cls.fixtures.cleanup)
        cls.fixture_root = Path(cls.fixtures.name)
        subprocess.run([H.verifier_python(),str(Path(__file__).resolve()),'--fixtures',str(cls.fixture_root)],
                       check=True,capture_output=True,timeout=120)
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.root=Path(self.tmp.name); self.prt=self.root/'part_test.SLDPRT'; self.stage=H.new_stage(self.root)
        self.built=Doc('Part2',M); self.foreign=Doc('part.SLDPRT',BOX,str(self.root/'foreign'/'part.SLDPRT'))
    def execute(self, imported, sw=None, before_native=None):
        sw=sw or SW(self.built,self.foreign,imported)
        self.built.step_bytes=(self.fixture_root/('box.step' if imported==BOX else 'hole.step')).read_bytes()
        pc=types.ModuleType('pythoncom'); pc.VT_BYREF=16384; pc.VT_I4=3
        wc=types.ModuleType('win32com.client'); wc.VARIANT=lambda *a:types.SimpleNamespace(value=0)
        w=types.ModuleType('win32com'); w.client=wc
        async def kernel(session,code,**kw):
            if 'source identity changed before native save' in code and before_native:
                before_native(sw)
            scope={'sw':sw,'doc':DispatchProxy(self.built) if isinstance(sw,ProxySW) else self.built}
            with patch.dict(sys.modules,{'win32com':w,'win32com.client':wc,'pythoncom':pc}):
                exec(code,scope)
            return {'ok':True,'data':json.loads(scope['result'])}
        response=asyncio.run(H.execute_export(None,self.prt,self.stage,M,kernel,R._export_chunk,C.step_counts))
        return sw,response['data']
    def test_g02_wrong_export_rejected(self):
        sw,r=self.execute(BOX)
        self.assertIn('volume mismatch',r['handover']['error']); self.assertFalse(self.prt.exists())
        self.assertTrue(r['handover']['restored']); self.assertIn(self.foreign,sw.docs); self.assertEqual(sw.closed,[])
    def test_success_preserves_foreign_and_hash(self):
        sw,r=self.execute(M); proof=dict(r['handover'],stage=str(self.stage))
        self.assertIsNone(H.verify_export(self.stage,M,r,C.step_counts(self.stage)))
        self.assertIn(self.foreign,sw.docs); self.assertTrue(self.prt.exists()); self.assertEqual(sw.ActiveDoc,self.built)
        p=self.root/'part.step'; H.publish(self.stage,p,proof)
        res={'rc':0,'step':str(p),'evidence':{'handover':proof}}
        self.assertEqual(H.checked_step(res),self.stage)
        p.write_bytes(b'changed'); self.assertRaises(ValueError,H.checked_step,res)
        self.stage.write_bytes(b'changed'); self.assertIsNotNone(H.verify_export(self.stage,M,r,{'solids':1}))
    def test_callable_fresh_proxies_and_legacy_duplicate_titles(self):
        self.built.title='零件3'
        other=Doc('part.SLDPRT',BOX,str(self.root/'other'/'part.SLDPRT'))
        sw=ProxySW(self.built,self.foreign,M); sw.docs.insert(1,other)
        self.assertNotEqual(sw.ActiveDoc,DispatchProxy(self.built))
        sw,r=self.execute(M,sw)
        self.assertTrue(r['handover']['ok'],r); self.assertTrue(r['handover']['restored'])
        self.assertEqual(r['activate']['already_active'],'零件3'); self.assertTrue(r['activate']['active_before']['com_proxy'])
        self.assertEqual(sw.closed,[]); self.assertIn(other,sw.docs); self.assertIn(self.foreign,sw.docs)
        self.assertEqual(sw._active,self.built); self.assertIsNone(H.verify_export(self.stage,M,r,C.step_counts(self.stage)))
    def test_inactive_source_can_be_activated_with_fresh_proxy(self):
        sw=ProxySW(self.built,self.foreign,M,active=self.foreign); sw,r=self.execute(M,sw)
        self.assertTrue(r['handover']['ok'],r); self.assertEqual(r['activate']['active_before']['title'],self.foreign.title)
        self.assertEqual(r['activate']['active_after']['title'],'Part2'); self.assertEqual(r['activate']['errors'],0)
    def test_activation_error_zero_without_effect_is_refused(self):
        sw=ProxySW(self.built,self.foreign,M,active=self.foreign,failure='no_effect'); sw,r=self.execute(M,sw)
        self.assertEqual(r['activate']['errors'],0); self.assertFalse(r['handover']['ok'])
        self.assertIn('not active',r['handover']['error']); self.assertIn('traceback',r['handover'])
        self.assertFalse(self.stage.exists()); self.assertEqual(self.built.saves,[]); self.assertEqual(sw.closed,[])
    def test_activation_nonzero_and_wrong_return_refused(self):
        for reason in ('error','wrong_return'):
            with self.subTest(reason=reason):
                sw=ProxySW(self.built,self.foreign,M,active=self.foreign,failure=reason); sw,r=self.execute(M,sw)
                self.assertFalse(r['handover']['ok'],r); self.assertEqual(self.built.saves,[])
                self.assertFalse(self.stage.exists()); self.assertEqual(sw.closed,[])
    def test_ambiguous_source_title_refused_without_closing(self):
        other=Doc(self.built.title,BOX,str(self.root/'other'/'part.SLDPRT'))
        sw=ProxySW(self.built,self.foreign,M); sw.docs.append(other); sw,r=self.execute(M,sw)
        self.assertFalse(r['handover']['ok']); self.assertIn('not unique',r['handover']['error'])
        self.assertEqual(sw.closed,[]); self.assertFalse(self.stage.exists())
    def test_source_changed_between_stages_refused(self):
        sw,r=self.execute(M,before_native=lambda sw: setattr(self.built,'title','different'))
        self.assertFalse(r['handover']['ok']); self.assertIn('identity changed',r['handover']['error'])
        self.assertFalse(self.prt.exists()); self.assertEqual(sw.closed,[])
    def test_inventory_changed_between_stages_refused(self):
        sw,r=self.execute(M,before_native=lambda sw: sw.docs.append(Doc('new foreign',BOX)))
        self.assertFalse(r['handover']['ok']); self.assertIn('inventory changed',r['handover']['error'])
        self.assertFalse(self.prt.exists()); self.assertEqual(sw.closed,[])
    def test_worker_failure_never_saves_native(self):
        with patch.object(H,'run_verifier',return_value={'ok':False,'error':'simulated timeout'}):
            sw,r=self.execute(M)
        self.assertFalse(r['handover']['ok']); self.assertIn('timeout',r['handover']['error']); self.assertFalse(self.prt.exists())
    def test_mutated_step_before_native_refused(self):
        sw,r=self.execute(M,before_native=lambda sw: self.stage.write_bytes(b'changed'))
        self.assertFalse(r['handover']['ok']); self.assertIn('STEP changed',r['handover']['error']); self.assertFalse(self.prt.exists())
    def test_real_brep_box_and_hole(self):
        for name,expected in [('box',BOX),('hole',M)]:
            f=self.fixture_root/(name+'.step'); got=H.run_verifier(f)
            self.assertTrue(got['ok'],got); self.assertEqual(got['sha256'],H.digest(f))
            self.assertIsNone(H.compare_geometry(expected,got['imported']))
            self.assertEqual(got['faces'],6 if name=='box' else 7)
    def test_real_brep_refuses_multiple_and_surfaces(self):
        for name in ('two','face'):
            self.assertFalse(H.run_verifier(self.fixture_root/(name+'.step'))['ok'])
        self.stage.write_bytes(b'not a step'); self.assertFalse(H.run_verifier(self.stage)['ok'])
    def test_missing_worker_fails_closed(self):
        with patch.dict('os.environ',{'CAE_AGENT_STEP_PY':str(self.root/'no-such-python.exe')}):
            self.assertFalse(H.run_verifier()['ok'])
    def test_identity_source_fresh_proxy_and_wrong_active(self):
        self.built.path = str(self.root/'current.SLDPRT')
        sw = ProxySW(self.built, self.foreign, M)
        scope = {'sw':sw,'doc':DispatchProxy(self.built)}
        exec(H.identity_source(),scope)
        self.assertEqual(json.loads(scope['result'])['path'], self.built.path)
        sw._active = self.foreign
        exec(H.identity_source(),scope)
        self.assertIsNone(json.loads(scope['result'])['path'])
    def test_independent_measurement(self):
        self.assertIsNotNone(H.compare_geometry(M,BOX)); self.assertIsNotNone(H.compare_geometry(M,dict(M,volume_mm3=float('nan'))))
        self.assertIsNotNone(H.compare_geometry(dict(M,area_mm2=100),dict(M,area_mm2=90)))
        self.assertIsNotNone(H.compare_geometry(dict(M,centroid_mm=[20,10,5]),dict(M,centroid_mm=[22,10,5])))
        self.assertIsNotNone(H.compare_geometry(M,dict(M,bodies=2)))
    def test_unique_native_and_missing_proof(self):
        self.assertNotEqual(R.native_part_path(self.root/'a').name,R.native_part_path(self.root/'b').name)
        self.assertRaises(ValueError,H.checked_step,{'rc':0,'step':str(self.stage)})
    def test_replay_wrong_step_never_published(self):
        res,sess,out,tmp=T.run(T.one_feature_tree(),M,{'mode':'point','expect_mm3':M['volume_mm3'],'tol_pct':0.5},step_bytes=T._step_with_box(0,0,0,40,20,10),imported_measure=BOX)
        import shutil
        self.addCleanup(shutil.rmtree,tmp,True)
        self.assertNotEqual(res['rc'],0); self.assertFalse((out/R.STEP_NAME).exists()); self.assertIn('volume mismatch',res['reason'])

    def test_incremental_refuses_stale_step_and_preserves_previous(self):
        base=self.root/'session'; base.mkdir(); out=base/'attempt'; native=R.native_part_path(base)
        native.write_bytes(b'previous native'); prior=base/R.PART_STEP_NAME; prior.write_bytes(b'previous verified step')
        calls=[]
        async def call(session,name,args,**kw):
            calls.append(name); return {'ok':True}
        async def kernel(session,code,**kw):
            if '_proof = _stage_export(_built,' not in code and '_id_prop' in code: return {'ok':True,'data':{'path':str(native)}}
            import ast
            line=next(x.strip() for x in code.splitlines() if x.strip().startswith('_proof = _stage_export(_built,'))
            stage=Path(ast.literal_eval(ast.parse(line).body[0].value.args[1])); stage.write_bytes((self.fixture_root/'box.step').read_bytes())
            return {'ok':True,'data':{'handover':{'ok':False,'export_ok':True,'restored':True,'source':M,'sha256':H.digest(stage)},'save':{'step':{'ret':0,'bytes':stage.stat().st_size}}}}
        async def steps(*a,**kw): return dict(M,ok=True)
        with patch.object(C,'_call',call),patch.object(C,'_kernel',kernel),patch.object(I.SWSC,'run_steps',steps):
            r=asyncio.run(I.replay(None,{'script_steps':[{'n':2,'kind':'mcp'}]},out,part_dir=base,changes={'added':[2]},gate={'mode':'point','expect_mm3':M['volume_mm3'],'tol_pct':0.5}))
        self.assertEqual(r['rc'],8); self.assertIn('volume mismatch',r['reason']); self.assertEqual(prior.read_bytes(),b'previous verified step'); self.assertEqual(native.read_bytes(),b'previous native'); self.assertNotIn('close_document',calls)

    def test_solver_hash_refusal_precedes_kernel_calls(self):
        import solve_stage as S
        self.stage.write_bytes(b'changed')
        async def forbidden(*a,**kw): raise AssertionError('kernel must not run')
        with patch.object(S,'_set_workdir',forbidden),patch.object(S,'_kernel',forbidden):
            r=asyncio.run(S.run_stage(None,self.stage,self.root/'solve',opts={'handover_expected':M,'handover_sha256':'0'*64}))
        self.assertEqual(r['rc'],S.RC_REFUSED); self.assertIn('digest mismatch',r['reason'])
    def test_solver_import_mismatch_precedes_mesh(self):
        import solve_stage as S
        self.stage.write_bytes(T._step_with_box(0,0,0,40,20,10)); seen=[]
        async def workdir(*a,**kw): return None
        async def kernel(session,code,*a,**kw):
            seen.append(code)
            if 'PartFromGeometryFile' in code:
                return {'cells':1,'volume_mm3':8000.,'bbox_mm':BOX['bbox_mm'],'per_cell_volumes':[8000.]},None
            if 'generateMesh' in code or '_job.submit' in code: raise AssertionError('must not mesh/submit')
            return {},None
        with patch.object(S,'_set_workdir',workdir),patch.object(S,'_kernel',kernel):
            r=asyncio.run(S.run_stage(None,self.stage,self.root/'solve',opts={'handover_expected':M,'handover_sha256':H.digest(self.stage)}))
        self.assertEqual(r['rc'],S.RC_REFUSED); self.assertIn('CAD/CAE import mismatch',r['reason']); self.assertTrue(seen)

if __name__=='__main__':
    if len(sys.argv)==3 and sys.argv[1]=='--fixtures': generate_fixtures(sys.argv[2])
    else: unittest.main(verbosity=2)
