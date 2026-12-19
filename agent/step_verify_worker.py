"""Read exact STEP bytes in an isolated OCCT process; no COM, CAD UI or LLM."""
from __future__ import annotations

import hashlib
import io
import json
import math
import sys
from pathlib import Path

MARKER = 'CAE_STEP_RESULT:'


def measure(path):
    from OCP.STEPControl import STEPControl_Reader
    from OCP.IFSelect import IFSelect_RetDone
    from OCP.BRepCheck import BRepCheck_Analyzer
    from OCP.BRepBndLib import BRepBndLib
    from OCP.BRepGProp import BRepGProp
    from OCP.Bnd import Bnd_Box
    from OCP.GProp import GProp_GProps
    from OCP.TopAbs import TopAbs_SOLID, TopAbs_COMPOUND, TopAbs_COMPSOLID, TopAbs_FACE
    from OCP.TopoDS import TopoDS_Iterator
    from OCP.TopExp import TopExp_Explorer
    import OCP

    payload = Path(path).read_bytes()
    sha = hashlib.sha256(payload).hexdigest()
    reader = STEPControl_Reader()
    # Use the exact hashed bytes; no Windows path encoding or CAD file locks.
    if reader.ReadStream('handover.step', io.BytesIO(payload)) != IFSelect_RetDone:
        raise ValueError('STEP parser rejected file')
    reader.SetSystemLengthUnit(1.0)  # millimetres, independent of source units
    roots = reader.NbRootsForTransfer()
    if roots <= 0 or reader.TransferRoots() != roots:
        raise ValueError('STEP did not transfer all roots')
    shape = reader.OneShape()
    if shape.IsNull() or not BRepCheck_Analyzer(shape, True).IsValid():
        raise ValueError('invalid STEP B-rep')

    # Only solids inside compound containers; reject loose shells/faces/wires
    # even if a valid solid also exists in the same file.
    solids = []
    def walk(s):
        if s.ShapeType() == TopAbs_SOLID:
            solids.append(s)
        elif s.ShapeType() in (TopAbs_COMPOUND, TopAbs_COMPSOLID):
            it = TopoDS_Iterator(s)
            while it.More():
                walk(it.Value()); it.Next()
        else:
            raise ValueError('STEP contains non-solid top-level geometry')
    walk(shape)
    if len(solids) != 1:
        raise ValueError('STEP must contain exactly one solid body')
    solid = solids[0]
    vol, area = GProp_GProps(), GProp_GProps()
    BRepGProp.VolumeProperties_s(solid, vol, True, False, False)
    BRepGProp.SurfaceProperties_s(solid, area, False, False)
    box = Bnd_Box()
    BRepBndLib.AddOptimal_s(solid, box, False, False)
    p = vol.CentreOfMass()
    metrics = dict(bodies=1, volume_mm3=vol.Mass(), area_mm2=area.Mass(),
                   centroid_mm=[p.X(), p.Y(), p.Z()], bbox_mm=list(box.Get()))
    values = [metrics['volume_mm3'], metrics['area_mm2'], *metrics['centroid_mm'], *metrics['bbox_mm']]
    if not all(math.isfinite(v) for v in values) or min(values[:2]) <= 0:
        raise ValueError('invalid geometry measurements')
    faces = TopExp_Explorer(solid, TopAbs_FACE)
    n = 0
    while faces.More():
        n += 1; faces.Next()
    return dict(ok=True, backend='occt', version=OCP.__version__, sha256=sha,
                bytes=len(payload), valid_brep=True, roots=roots, faces=n, imported=metrics)


def main():
    import traceback
    try:
        if sys.argv[1:] == ['--probe']:
            # Test the native modules as well as the package import.
            import OCP
            from OCP.STEPControl import STEPControl_Reader
            from OCP.BRepCheck import BRepCheck_Analyzer
            from OCP.BRepGProp import BRepGProp
            from OCP.BRepBndLib import BRepBndLib
            assert hasattr(STEPControl_Reader, 'ReadStream')
            result = dict(ok=True, backend='occt', version=OCP.__version__)
        elif len(sys.argv) == 2:
            result = measure(sys.argv[1])
        else:
            raise ValueError('expected STEP path or --probe')
    except Exception as exc:
        result = dict(ok=False, error=type(exc).__name__ + ': ' + str(exc), traceback=traceback.format_exc())
    print(MARKER + json.dumps(result, allow_nan=False), flush=True)
    return 0 if result['ok'] else 1

if __name__ == '__main__':
    sys.exit(main())
