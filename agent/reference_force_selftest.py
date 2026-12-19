"""Run the actual rendered Python kernel against a small in-memory API double."""
import asyncio
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
import simulation_spec as S
import solve_stage as K
from force_regions_selftest import raw, execute, Model, Face


def ref(coupling='distributing', point=None, surface=None):
    return raw('reference_force', loaded={'kind':'coupled_reference', 'surface':surface or {'kind':'extreme','face':'xmax'},
        'reference_point':{'kind':'face_centroid'} if point is None else {'kind':'coordinate','point_mm':point}, 'coupling':coupling})


class ReferenceTests(unittest.TestCase):
    def test_schema_and_solver_contract(self):
        for coupling in ('distributing','kinematic'):
            spec=S.normalize(ref(coupling,[40,10,5]));o=K.plan_opts(dict(S.solver_options(spec),confirm_regions=lambda x:None))
            self.assertEqual(o['loaded_region'],spec['loaded_region'])
            self.assertEqual(o['load']['kind'],'reference_force')
            with self.assertRaises(ValueError): K.plan_opts(S.solver_options(spec))
    def test_explicit_distributing(self):
        e,m=execute(S.normalize(ref(point=[40,10,5])));r=e['reference_point'];c=m.constraints['LoadCoupling']
        self.assertEqual(r,{'point_mm':[40.,10.,5.],'actual_point_mm':[40.,10.,5.],'id':9})
        self.assertEqual(c['couplingType'],'DISTRIBUTING');self.assertEqual(c['weightingMethod'],'UNIFORM')
        self.assertEqual(c['influenceRadius'],'WHOLE_SURFACE');self.assertFalse(c['adjust'])
        self.assertEqual(c['controlPoint'],m.rootAssembly.sets['LoadRP']);self.assertEqual(c['surface'],m.rootAssembly.surfaces['LoadSurf'])
        self.assertEqual(m.loads['TopLoad']['region'],c['controlPoint']);self.assertEqual(m.loads['TopLoad']['cf2'],-40.)
        self.assertIsNone(e['traction_mpa']);self.assertNotIn('magnitude',m.loads['TopLoad'])
    def test_explicit_kinematic(self):
        e,m=execute(S.normalize(ref('kinematic',[45,10,5])));c=m.constraints['LoadCoupling']
        self.assertEqual(e['reference_point']['actual_point_mm'],[45.,10.,5.]);self.assertEqual(c['couplingType'],'KINEMATIC')
        self.assertTrue(all(c[k] for k in ('u1','u2','u3','ur1','ur2','ur3')))
    def test_centroid_refused_before_kernel(self):
        with self.assertRaisesRegex(ValueError, "disabled in V1.0"):
            S.normalize(ref())
        with self.assertRaisesRegex(ValueError, "disabled in V1.0"):
            K.plan_opts(dict(ref(), confirm_regions=lambda x:None))

    def test_bad_schema(self):
        for r in (ref('unknown',[40,10,5]),ref(point=[float('nan'),0,0]),ref(surface={'kind':'face_point','point_mm':[40,10,5]}),dict(ref(point=[40,10,5]),study=True),dict(ref(point=[40,10,5]),pressure_mpa=1)):
            with self.subTest(r=r), self.assertRaises(ValueError):S.normalize(r)
    def test_same_face_and_shared_vertices(self):
        with self.assertRaisesRegex(RuntimeError,'overlap'):execute(S.normalize(ref(point=[40,10,5],surface={'kind':'extreme','face':'xmin'})))
        m=Model();m.rootAssembly.instances['Inst'].faces[1].vertices=[0,1]
        with self.assertRaisesRegex(RuntimeError,'shares vertices'):execute(S.normalize(ref(point=[40,10,5])),m)
    def test_split_and_moved_rp(self):
        m=Model();m.rootAssembly.instances['Inst'].faces.append(Face(2,(40,5,5),[2]))
        # Explicit RP can couple the whole selected surface even if split.
        result,_=execute(S.normalize(ref(point=[40,10,5])),m)
        self.assertEqual(len(result['loaded_selection']),2)
        # Keep the historical centroid branch refusal test, bypassing the new
        # public schema solely in this kernel double.
        with self.assertRaisesRegex(RuntimeError,'one extreme face'):execute(ref(),m)
        m=Model();m.rootAssembly.getCoordinates=lambda entity:(0.,0.,0.)
        with self.assertRaisesRegex(RuntimeError,'differs'):execute(S.normalize(ref(point=[40,10,5])),m)
    def test_main_chain(self):
        for scenario in ('approved','declined','missing_rp','wrong_coupling','bad_balance','moved_rp'):
            with self.subTest(scenario=scenario),tempfile.TemporaryDirectory() as d:
                spec=S.normalize(ref(point=[40,10,5]));p=Path(d)/'part.step';p.write_text('test');events=[]
                async def kernel(session,code,timeout):
                    if 'getSequenceFromMask' in code:
                        events.append('bc');data=execute(spec)[0]
                        if scenario=='missing_rp':data.pop('reference_point')
                        if scenario=='wrong_coupling':data['coupling']='kinematic'
                        if scenario=='moved_rp':data['reference_point']['actual_point_mm']=[0,0,0]
                        return data,None
                    if 'generateMesh' in code:return {'elements':100,'nodes':120,'elem_types':{'C3D4':100},'quality':{}},None
                    if 'openStep' in code:return {'cells':1,'per_cell_volumes':[8000.],'volume_mm3':8000.,'bbox_mm':[0,0,0,40,20,10]},None
                    if '.submit(' in code:events.append('submit');return {},None
                    if 'openOdb' in code:return {'status':'completed','max_mises_mpa':10.,'max_u_mm':.02,'elements':100,'nodes':120,'elem_types':{'C3D4':100},'mesh_volume_mm3':8000.,'reaction_vector_n':[120,40,0] if scenario=='bad_balance' else [-120,40,0]},None
                    return {},None
                async def approve(data):
                    events.append('approval');self.assertEqual(data['reference_point']['actual_point_mm'],[40.,10.,5.]);return scenario!='declined'
                async def work(*_):return None
                with patch.object(K,'_kernel',kernel),patch.object(K,'_set_workdir',work),patch.object(K,'explain_cells',return_value=''),patch.object(K,'check_elements',return_value=''),patch.object(K,'sta_verdict',return_value='completed'),patch.object(K,'odb_settled',return_value=(True,100)):
                    result=asyncio.run(K.run_stage(None,p,d,dict(S.solver_options(spec),confirm_regions=approve)))
                self.assertEqual(result['rc'],K.RC_OK if scenario=='approved' else K.RC_REFUSED,result.get('reason'))
                if scenario in ('approved','bad_balance'):
                    self.assertEqual(events,['bc','approval','submit']);self.assertEqual(result['measured']['coupling'],'distributing')
                else:self.assertNotIn('submit',events)

if __name__=='__main__':unittest.main(verbosity=2)
