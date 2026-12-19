"""Execute actual rendered force BC with mock vendor objects; no Abaqus claim."""
import asyncio
import math
import tempfile
import sys
import types
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import patch
import simulation_spec as S
import solve_stage as K
from force_regions import FORCE_BC, check_vector_balance


def raw(kind='distributed_force', fixed=None, loaded=None):
    return {'load':{'kind':kind,'force_n':[120.,-40.,0.]},
            'fixed_region':fixed or {'kind':'extreme','face':'xmin'},
            'loaded_region':loaded or ({'kind':'vertex','point_mm':[40,0,0]} if kind=='concentrated_force' else {'kind':'extreme','face':'xmax'}), 'study':False}

class Array(list):
    def getByBoundingBox(self, **kw):
        axis='xyz'.index(next(iter(kw))[0]); low,high=kw.values()
        return Array(f for f in self if low <= f.pointOn[0][axis] <= high)
    def getClosest(self,coordinates,searchTolerance):
        p=coordinates[0]
        return next(({0:(f,p)} for f in self if math.dist(f.pointOn[0],p)<=searchTolerance),{})
    def getSequenceFromMask(self,mask):
        bits=[int(x[1:],16) for x in mask[0][1:-1].split()]
        return Array(x for x in self if x.index//32<len(bits) and bits[x.index//32]&(1<<(x.index%32)))

class Face:
    def __init__(self,i,p,vertices,area=200.,curv=(0.,0.)):
        self.index=i;self.pointOn=(p,);self.vertices=vertices;self.area=area;self.curv=curv
    def getCentroid(self):return self.pointOn[0]
    def getSize(self,**kw):return self.area
    def getVertices(self):return self.vertices
    def getCurvature(self,**kw):return {'curvature1':self.curv[0],'curvature2':self.curv[1]}

class Model:
    def __init__(self):
        self.steps={};self.loads={};self.bcs={};self.constraints={}
        inst=NS(faces=Array([Face(0,(0,10,5),[0]),Face(1,(40,10,5),[1]),Face(33,(20,5,5),[2],100.,(0.,.2))]),
                vertices=Array([NS(index=0,pointOn=((0,0,0),)),NS(index=1,pointOn=((40,0,0),))]),edges=Array([NS(pointOn=((40,0,0),))]))
        self.rootAssembly=NS(instances={'Inst':inst},sets={},surfaces={},referencePoints={})
        self.rootAssembly.Set=lambda name,**kw:self.rootAssembly.sets.update({name:kw})
        self.rootAssembly.Surface=lambda name,**kw:self.rootAssembly.surfaces.update({name:kw})
        self.rootAssembly.ReferencePoint=self.reference_point
        self.rootAssembly.getCoordinates=lambda entity:entity.point
    def reference_point(self,point):
        rp=NS(id=9,point=point);self.rootAssembly.referencePoints[rp.id]=rp;return rp
    def Coupling(self,**kw):self.constraints[kw['name']]=kw
    def StaticStep(self,**kw):self.steps[kw['name']]=kw
    def EncastreBC(self,**kw):self.bcs[kw['name']]=kw
    def ConcentratedForce(self,**kw):self.loads[kw['name']]=kw
    def SurfaceTraction(self,**kw):self.loads[kw['name']]=kw


def execute(spec,model=None,shadow=None,template=FORCE_BC):
    model=model or Model()
    code=K._render(template,{'MODEL_NAME':'"M"','INST_NAME':'"Inst"','STEP_NAME':'"S"','BBOX':'[0,0,0,40,20,10]','FORCE_SPEC':repr({k:spec[k] for k in ('load','fixed_region','loaded_region')})})
    # Exercise the actual wildcard imports, not a stripped kernel template.
    vendor=types.ModuleType('abaqus'); vendor.mdb=NS(models={'M':model})
    vendor.__dict__.update(shadow or {})
    constants=types.ModuleType('abaqusConstants')
    constants.__dict__.update({'OFF':False,'ON':True,'GENERAL':'GENERAL','UNIFORM':'UNIFORM','WHOLE_SURFACE':'WHOLE_SURFACE','DISTRIBUTING':'DISTRIBUTING','KINEMATIC':'KINEMATIC'})
    ns={}
    with patch.dict(sys.modules,{'abaqus':vendor,'abaqusConstants':constants}):
        exec(compile(code,'<force-bc>','exec'),ns)
    return ns['result'],model

class TestForce(unittest.TestCase):
    def test_normalize(self):
        for kind in ('concentrated_force','distributed_force'):
            spec=S.normalize(raw(kind)); self.assertEqual(spec['load']['kind'],kind)
            with self.assertRaises(ValueError): K.plan_opts(S.solver_options(spec))
            opts=dict(S.solver_options(spec),confirm_regions=lambda x:None)
            self.assertEqual(K.plan_opts(opts)['load'],spec['load'])
    def test_invalid(self):
        for changes in ({'load':{'kind':'distributed_force','force_n':[0,0,0]}},{'load':{'kind':'distributed_force','force_n':[float('nan'),1,0]}},{'study':True},{'pressure_mpa':2},{'loaded_region':{'kind':'vertex','point_mm':[1,2,3]}},{'fixed_region':{'kind':'hole_wall','point_mm':[1,2,3]}},{'loaded_region':{'kind':'extreme','face':'xmin'}}):
            with self.subTest(changes=changes), self.assertRaises(ValueError):S.normalize(dict(raw(),**changes))
    def test_point_force(self):
        e,m=execute(S.normalize(raw('concentrated_force')))
        self.assertEqual(e['loaded_selection'][0]['index'],1)
        self.assertEqual(m.loads['TopLoad']['cf1'],120.)
        self.assertEqual(m.loads['TopLoad']['cf2'],-40.)
        self.assertEqual(len(m.loads['TopLoad']['region']['vertices']),1)
    def test_traction(self):
        e,m=execute(S.normalize(raw()))
        load=m.loads['TopLoad'];self.assertAlmostEqual(load['magnitude']*e['area_hi_mm2'],math.hypot(120,40))
        for v,f in zip(load['directionVector'][1],[120,-40,0]):self.assertAlmostEqual(v*load['magnitude']*e['area_hi_mm2'],f)
        self.assertEqual(load['traction'],'GENERAL');self.assertFalse(load['follower'])
    def test_wall_and_face(self):
        for kind in ('hole_wall','cylinder_wall','face_point'):
            region={'kind':kind,'point_mm':[20,5,5]}
            if kind!='face_point':region['radius_mm']=5
            e,m=execute(S.normalize(raw(loaded=region)))
            self.assertEqual(e['loaded_selection'][0]['index'],33)
            self.assertEqual(e['area_hi_mm2'],100.)
    def test_bad_geometry(self):
        for region in ({'kind':'hole_wall','point_mm':[20,5,5],'radius_mm':8},{'kind':'face_point','point_mm':[40,0,0]},{'kind':'face_point','point_mm':[3,2,1]},{'kind':'face_point','point_mm':[0,10,5]}):
            with self.subTest(region=region),self.assertRaises(RuntimeError):execute(S.normalize(raw(loaded=region)))
        with self.assertRaises(RuntimeError):execute(S.normalize(raw('concentrated_force',loaded={'kind':'vertex','point_mm':[0,0,0]})))
    def test_shadowed_vendor_builtins(self):
        # Emulate the reported failure: an imported numeric sum passes the
        # generator through to sqrt instead of producing a scalar. Also make
        # every other potentially shadowed helper fail if it is called.
        def forbidden(*args, **kw):
            raise AssertionError('vendor helper invoked instead of Python builtin')
        shadow={k:forbidden for k in ('max','min','any','all','set','tuple','sorted','float','int','len','list','range','abs','dict')}
        shadow['sum']=lambda values:values
        def ref(coupling='distributing',point=None):
            return raw('reference_force',loaded={'kind':'coupled_reference',
                'surface':{'kind':'extreme','face':'xmax'},
                'reference_point':{'kind':'face_centroid'} if point is None else {'kind':'coordinate','point_mm':point},
                'coupling':coupling})
        for spec in (raw('concentrated_force'),raw(),raw(loaded={'kind':'hole_wall','point_mm':[20,5,5],'radius_mm':5}),raw(loaded={'kind':'cylinder_wall','point_mm':[20,5,5],'radius_mm':5}),ref(point=[40,10,5]),ref('kinematic',[40,10,5]),ref(point=[45,10,5])):
            with self.subTest(kind=spec['load']['kind'],region=spec['loaded_region']):
                evidence, model=execute(S.normalize(spec),shadow=shadow)
                self.assertIn('TopLoad',model.loads)
                self.assertFalse(evidence['bc_fallback'])
                if spec['load']['kind']=='distributed_force':
                    self.assertAlmostEqual(evidence['traction_mpa']*evidence['area_hi_mm2'],math.hypot(120,40))
        with self.assertRaises(RuntimeError):
            execute(S.normalize(raw('concentrated_force',loaded={'kind':'vertex','point_mm':[0,0,0]})),shadow=shadow)

    def test_balance(self):
        self.assertFalse(check_vector_balance([-120,40,0],[120,-40,0],1))
        for r in ([120,-40,0],[-120,40,10],None,[float('nan'),0,0],[1,2]):self.assertTrue(check_vector_balance(r,[120,-40,0],1))
        self.assertEqual(K.parse_result({'reaction_vector_n':[-120,40,0]})['reaction_vector_n'],[-120,40,0])
        self.assertNotIn('reaction_vector_n',K.parse_result({'reaction_vector_n':[float('nan'),0,0]}))
    def test_approved_pipeline_and_bad_equilibrium(self):
        for reaction, want_rc in (([-120,40,0],K.RC_OK),([120,-40,0],K.RC_REFUSED)):
            with self.subTest(reaction=reaction), tempfile.TemporaryDirectory() as d:
                p=Path(d)/'part.step';p.write_text('test'); events=[]
                spec=S.normalize(raw())
                async def kernel(session, code, timeout):
                    if 'getSequenceFromMask' in code:
                        events.append('bc');return execute(spec)[0],None
                    if 'generateMesh' in code:return {'elements':100,'nodes':120,'elem_types':{'C3D4':100},'quality':{}},None
                    if 'openStep' in code:return {'cells':1,'per_cell_volumes':[8000.],'volume_mm3':8000.,'bbox_mm':[0,0,0,40,20,10]},None
                    if '.submit(' in code:
                        events.append('submit');self.assertEqual(events[:3],['bc','approved','submit']);return {},None
                    if 'openOdb' in code:
                        return {'status':'completed','max_mises_mpa':10.,'max_u_mm':.02,'elements':100,'nodes':120,'elem_types':{'C3D4':100},'mesh_volume_mm3':8000.,'reaction_vector_n':reaction,'loaded_area_mesh_mm2':0.,'max_mises_away_mpa':9.},None
                    return {},None
                async def approve(data):
                    self.assertEqual(data['bbox_mm'],[0,0,0,40,20,10]);events.append('approved');return True
                async def work(*_):return None
                with patch.object(K,'_kernel',kernel),patch.object(K,'_set_workdir',work),patch.object(K,'explain_cells',return_value=''),patch.object(K,'check_elements',return_value=''),patch.object(K,'sta_verdict',return_value='completed'),patch.object(K,'odb_settled',return_value=(True,100)):
                    r=asyncio.run(K.run_stage(None,p,d,dict(S.solver_options(spec),confirm_regions=approve)))
                self.assertEqual(r['rc'],want_rc,r.get('reason'))
                self.assertTrue(r['evidence']['region_approval'])
                self.assertNotIn('loaded_area_mesh_mm2',r['measured'])
                self.assertNotIn('max_mises_away_mpa',r['measured'])
                self.assertEqual(r['evidence']['balance']['ok'],want_rc==K.RC_OK)

    def test_cancelled_study_stops_later_levels(self):
        calls=[]
        async def fake(*args,**kwargs):
            calls.append(1)
            return {'rc':K.RC_REFUSED,'reason':'bc: actual selected regions not approved; job not submitted','measured':{},'evidence':{}}
        with tempfile.TemporaryDirectory() as d, patch.object(K,'run_stage',fake):
            result=asyncio.run(K.run_study(None,Path(d)/'part.step',d,{'seed_mm':3.,'study':True}))
        self.assertEqual(len(calls),1);self.assertEqual(result['rc'],K.RC_REFUSED)

    def test_confirmation_abort_never_submits(self):
        calls=[]
        async def kernel(session, code, timeout):
            calls.append(code)
            if 'getSequenceFromMask' in code:return execute(S.normalize(raw()))[0],None
            if 'generateMesh' in code:return {'elements':100,'nodes':120,'elem_types':{'C3D4':100},'quality':{}},None
            if 'openStep' in code:return {'cells':1,'per_cell_volumes':[8000.],'volume_mm3':8000.,'bbox_mm':[0,0,0,40,20,10]},None
            return {},None
        async def no(data):
            self.assertEqual(data['loaded_selection'][0]['index'],1);return False
        async def work(*_):return None
        with tempfile.TemporaryDirectory() as d:
            p=Path(d)/'part.step';p.write_text('test')
            with patch.object(K,'_kernel',kernel),patch.object(K,'_set_workdir',work),patch.object(K,'explain_cells',return_value=''),patch.object(K,'check_elements',return_value=''):
                result=asyncio.run(K.run_stage(None,p,d,dict(S.solver_options(S.normalize(raw())),confirm_regions=no)))
        self.assertEqual(result['rc'],K.RC_REFUSED)
        self.assertIn('not approved',result['reason'])
        self.assertFalse(any('.submit(' in x for x in calls))

if __name__=='__main__': unittest.main(verbosity=2)
