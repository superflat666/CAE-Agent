"""Offline checks for proposed benchmark input and independent references."""
import math
import unittest
import validate_cae_benchmark as B

class BenchmarkTests(unittest.TestCase):
    def test_reference_check(self):
        for c in B.cases():
            if "expected_rp_mm" not in c: continue
            preview={"reference_point":{"actual_point_mm":c["expected_rp_mm"]},"coupling":c["spec"]["loaded_region"]["coupling"]}
            self.assertTrue(B.reference_ok(c,preview))
            self.assertFalse(B.reference_ok(c,{}))
            self.assertFalse(B.reference_ok(c,dict(preview,coupling="bad")))

    def test_cases(self):
        rows=B.cases();self.assertEqual(len(rows),8);self.assertEqual(len({r['id'] for r in rows}),8)
        for c in rows:
            with self.subTest(case=c['id']):
                if c['id'] in ('R01','R02'):
                    with self.assertRaisesRegex(ValueError, 'disabled in V1.0'): B.SIM.normalize(c['spec'])
                    continue
                spec=B.SIM.normalize(c['spec']);self.assertFalse(spec['study'])
                self.assertTrue(B.geometry_ok(c,c))
                self.assertFalse(B.geometry_ok(c,dict(c,volume_mm3=float('nan'))))
                self.assertFalse(B.geometry_ok(c,dict(c,bbox_mm=[0]*6)))
                if 'load' in spec:self.assertEqual(c['expected_reaction_n'],[-x for x in spec['load']['force_n']])
                else:self.assertEqual(c['expected_reaction_n'],[spec['pressure_mpa']*20*10,0,0])
        self.assertAlmostEqual(rows[3]['volume_mm3'],8000-math.pi*16*10)
        self.assertAlmostEqual(rows[4]['volume_mm3'],math.pi*100*40)

if __name__=='__main__':unittest.main(verbosity=2)
