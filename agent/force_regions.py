"""Deterministic Abaqus kernel templates for explicit force/region requests.

No model-generated Python is used in this CAE path. The region preview is
bound to the actual imported model and mesh, before job submission.
"""
import math


def check_vector_balance(reaction, applied, tolerance_pct):
    """Signed three-dimensional equilibrium, relative to applied force norm."""
    try:
        if len(reaction) != 3 or len(applied) != 3:
            raise ValueError('expected three components')
        r, f = [float(x) for x in reaction], [float(x) for x in applied]
        if not all(math.isfinite(x) for x in r + f):
            raise ValueError('nonfinite vector')
        norm = math.hypot(*f)
        if norm <= 0:
            raise ValueError('zero force')
        err = math.hypot(*(a+b for a,b in zip(r,f))) / norm * 100
    except (TypeError, ValueError, OverflowError) as exc:
        return 'invalid force balance: ' + str(exc)
    return ('vector equilibrium error %.6g%% exceeds %.6g%%' % (err, tolerance_pct)
            if err > tolerance_pct else '')


# Python 2.7-compatible, ASCII only; no arbitrary user strings in code.
FORCE_BC = r'''
from abaqus import *
from abaqusConstants import *
import math as _math
# Abaqus/CAE exports numeric helpers into the kernel namespace. Use the
# real Python builtins explicitly even if a bridge has pre-populated globals.
try:
    import __builtin__ as _bi
except ImportError:
    import builtins as _bi
_m = mdb.models[@@MODEL_NAME@@]
_a = _m.rootAssembly
_inst = _a.instances[@@INST_NAME@@]
_step = @@STEP_NAME@@
_spec = @@FORCE_SPEC@@
_bbox = @@BBOX@@
_tol = _bi.max(1e-6, _bi.min(1e-3, _bi.max(_bbox[i+3]-_bbox[i] for i in _bi.range(3))*1e-6))

def _finite(x):
    return not (_math.isnan(x) or _math.isinf(x))

def _dist(a,b):
    return _math.sqrt((a[0]-b[0])**2 + (a[1]-b[1])**2 + (a[2]-b[2])**2)

def _single(array, index):
    # Abaqus arrays accept compressed-index masks; do not pass plain lists to Set/Surface.
    words = [0]*(_bi.int(index)//32+1)
    words[_bi.int(index)//32] = 1 << (_bi.int(index)%32)
    return array.getSequenceFromMask(mask=('['+' '.join('#%x'%w for w in words)+']',))

def _face_pick(desc):
    kind = desc['kind']
    if kind == 'extreme':
        name = desc['face'][0]
        axis = 'xyz'.index(name)
        pos = _bbox[axis + (3 if desc['face'].endswith('max') else 0)]
        fs = _inst.faces.getByBoundingBox(**{name+'Min':pos-_tol,name+'Max':pos+_tol})
        if not _bi.len(fs):
            raise RuntimeError('no extreme face found')
        return fs
    pt = _bi.tuple(desc['point_mm'])
    # Refuse points on edges; findAt alone may select an arbitrary adjacent face.
    closest = _inst.edges.getClosest(coordinates=(pt,), searchTolerance=_tol)
    if 0 in closest and _dist(pt,closest[0][1]) <= _tol:
        raise RuntimeError('face point is on/near an edge; select an interior point')
    near = _inst.faces.getClosest(coordinates=(pt,), searchTolerance=_tol)
    if 0 not in near or _dist(pt,near[0][1]) > _tol:
        raise RuntimeError('no face at requested coordinate')
    face, hit = near[0]
    if kind in ('hole_wall','cylinder_wall'):
        # Local curvature check is a necessary condition, not full feature recognition.
        curv = face.getCurvature(point=_bi.tuple(hit))
        c = _bi.sorted([_bi.abs(_bi.float(curv['curvature1'])),_bi.abs(_bi.float(curv['curvature2']))])
        expected = 1.0/desc['radius_mm']
        if not _bi.all(_finite(v) for v in c) or c[0] > expected*.02 or _bi.abs(c[1]-expected) > expected*.02:
            raise RuntimeError('selected face does not match requested local cylindrical curvature')
    return _single(_inst.faces,face.index)

def _face_info(fs):
    rows = []
    for f in fs:
        area = _bi.float(f.getSize(printResults=False))
        pt = _bi.tuple(f.pointOn[0])
        if not _finite(area) or area <= 0 or not _bi.all(_finite(_bi.float(v)) for v in pt):
            raise RuntimeError('invalid selected face geometry')
        rows.append({'index':_bi.int(f.index),'area_mm2':area,'point_on_mm':_bi.list(pt)})
    return rows

_fixed = _face_pick(_spec['fixed_region'])
_fixed_info = _face_info(_fixed)
_load = _spec['load']
_f = _load['force_n']
_rp_info = None
_coupling = None
_mag = _math.sqrt(_f[0]*_f[0] + _f[1]*_f[1] + _f[2]*_f[2])
if not _finite(_mag) or _mag <= 0:
    raise RuntimeError("invalid force magnitude")
if _load['kind'] == 'concentrated_force':
    pt = _bi.tuple(_spec['loaded_region']['point_mm'])
    hits = [v for v in _inst.vertices if _dist(pt,v.pointOn[0]) <= _tol]
    if _bi.len(hits) != 1:
        raise RuntimeError('concentrated force requires exactly one existing vertex')
    v = hits[0]
    if _bi.any(_bi.int(v.index) in face.getVertices() for face in _fixed):
        raise RuntimeError('loaded vertex belongs to fixed face')
    _load_info = [{'index':_bi.int(v.index),'point_on_mm':_bi.list(v.pointOn[0])}]
    _verts = _single(_inst.vertices,v.index)
    _area = None
else:
    _region = _spec['loaded_region']
    _loaded = _face_pick(_region['surface'] if _load['kind'] == 'reference_force' else _region)
    if _bi.set(f.index for f in _fixed).intersection(f.index for f in _loaded):
        raise RuntimeError('fixed and loaded faces overlap')
    _load_info = _face_info(_loaded)
    _area = _bi.sum(r['area_mm2'] for r in _load_info)
    if not _finite(_area) or _area <= 0:
        raise RuntimeError('invalid loaded area')
    if _load['kind'] == 'reference_force':
        # Conservative: reject shared boundary vertices as well as same faces.
        fixed_vertices = _bi.set(v for face in _fixed for v in face.getVertices())
        if fixed_vertices.intersection(v for face in _loaded for v in face.getVertices()):
            raise RuntimeError('coupled surface shares vertices with fixed region')
        desc = _region['reference_point']
        if desc['kind'] == 'face_centroid':
            if _bi.len(_loaded) != 1:
                raise RuntimeError('automatic reference point requires one extreme face')
            pt = _bi.tuple(_bi.float(v) for v in _loaded[0].getCentroid())
            axis = 'xyz'.index(_region['surface']['face'][0])
            pos = _bbox[axis + (3 if _region['surface']['face'].endswith('max') else 0)]
            if _bi.len(pt) != 3 or _bi.abs(pt[axis]-pos) > _tol:
                raise RuntimeError('face centroid does not lie on requested extreme plane')
        else:
            pt = _bi.tuple(desc['point_mm'])
        if _bi.len(pt) != 3 or not _bi.all(_finite(v) for v in pt):
            raise RuntimeError('invalid reference point')
        _rp_info = {'point_mm':_bi.list(pt)}
        _coupling = _region['coupling']
if _step not in _m.steps:
    _m.StaticStep(name=_step,previous='Initial',nlgeom=OFF)
_a.Set(name='FixSet',faces=_fixed)
_m.EncastreBC(name='FixBottom',createStepName='Initial',region=_a.sets['FixSet'])
if _load['kind'] == 'concentrated_force':
    _a.Set(name='LoadSet',vertices=_verts)
    _m.ConcentratedForce(name='TopLoad',createStepName=_step,region=_a.sets['LoadSet'],cf1=_f[0],cf2=_f[1],cf3=_f[2])
elif _load['kind'] == 'reference_force':
    _a.Surface(name='LoadSurf',side1Faces=_loaded)
    _rp = _a.ReferencePoint(point=_bi.tuple(_rp_info['point_mm']))
    _rp_info['id'] = _bi.int(_rp.id)
    _rp_object = _a.referencePoints[_rp.id]
    _actual_pt = _bi.tuple(_bi.float(v) for v in _a.getCoordinates(entity=_rp_object))
    if _bi.len(_actual_pt) != 3 or not _bi.all(_finite(v) for v in _actual_pt) or _dist(_actual_pt,_rp_info['point_mm']) > _tol:
        raise RuntimeError('created reference point differs from requested coordinate')
    _rp_info['actual_point_mm'] = _bi.list(_actual_pt)
    _a.Set(name='LoadRP',referencePoints=(_rp_object,))
    _kwargs = _bi.dict(name='LoadCoupling',controlPoint=_a.sets['LoadRP'],surface=_a.surfaces['LoadSurf'],
                   influenceRadius=WHOLE_SURFACE,adjust=OFF,
                   couplingType=DISTRIBUTING if _coupling == 'distributing' else KINEMATIC)
    if _coupling == 'distributing':
        _kwargs['weightingMethod'] = UNIFORM
    else:
        _kwargs.update(u1=ON,u2=ON,u3=ON,ur1=ON,ur2=ON,ur3=ON)
    _m.Coupling(**_kwargs)
    _m.ConcentratedForce(name='TopLoad',createStepName=_step,region=_a.sets['LoadRP'],cf1=_f[0],cf2=_f[1],cf3=_f[2])
else:
    _a.Surface(name='LoadSurf',side1Faces=_loaded)
    _m.SurfaceTraction(name='TopLoad',createStepName=_step,region=_a.surfaces['LoadSurf'],magnitude=_mag/_area,
                       traction=GENERAL,directionVector=((0.,0.,0.),_bi.tuple(x/_mag for x in _f)),follower=OFF,resultant=ON,distributionType=UNIFORM)
result = {'bc_fallback':False,'fixed_selection':_fixed_info,'loaded_selection':_load_info,
          'load':_load,'area_hi_mm2':_area,'selection_tolerance_mm':_tol,
          'traction_mpa':_mag/_area if _load['kind'] == 'distributed_force' else None,
          'reference_point':_rp_info,'coupling':_coupling,
          'feature_note':'Local curvature only; inspect the actual selected wall before approval.'}
'''
