#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Post-run Abaqus viewport capture for the web UI (best effort).

Called with the still-open MCP session at the end of a successful web run:
  1. run_python: display the newest ODB of the run dir with a MISES contour
  2. brief sleep so the CAE GUI finishes rendering
  3. get_viewport_image -> "data:image/png;base64,..."
  4. save run_dir/view_<seq>.png and emit an `image` event (URL only, so the
     SSE frame stays small; the file is served by GET /api/image/<run>/<seq>)

Degrades gracefully: if the ODB display fails the current viewport is still
captured (source="current"); when even that fails a warning notice is emitted
and the run ends normally.  capture_odb_view() never raises at the caller.

Standalone check:  "<venv python>" webui/capture.py   (scans the kernel code)
"""

from __future__ import annotations

import asyncio
import base64
import json
import re
import sys
from datetime import timedelta
from pathlib import Path

_AGENT_DIR = Path(__file__).resolve().parent.parent / "agent"
if str(_AGENT_DIR) not in sys.path:
    sys.path.insert(0, str(_AGENT_DIR))

import cae_agent as A  # noqa: E402
import guardrails as G  # noqa: E402

# Py2.7-safe, pure-ASCII kernel chunk: passes guardrails.scan_kernel_code().
# Defines _Sink/_quiet defensively (the agent's step 1 may never have run).
# __ODB_PATH__ is replaced before sending; paths stay forward-slash ASCII.
_DISPLAY_ODB_CODE = """import os, sys
if '_quiet' not in dir():
    class _Sink(object):
        def write(self, s):
            return len(s)
        def flush(self):
            pass
    def _quiet(fn):
        old_out, old_err = sys.stdout, sys.stderr
        _sink = _Sink()
        try:
            sys.stdout = _sink
            sys.stderr = _sink
            return fn()
        finally:
            sys.stdout, sys.stderr = old_out, old_err

from abaqus import session
from abaqusConstants import *
_odb_path = '__ODB_PATH__'
_odb = _quiet(lambda: session.openOdb(name=_odb_path, readOnly=True))
_vp = session.viewports[session.currentViewportName]
_vp.setValues(displayedObject=_odb)
_vp.odbDisplay.display.setValues(plotState=(CONTOURS_ON_DEF,))
_vp.odbDisplay.setPrimaryVariable(variableLabel='S',
    outputPosition=INTEGRATION_POINT, refinement=(INVARIANT, 'Mises'))
try:
    _vp.view.fitView()
except Exception:
    pass
result = {'displayed': True, 'odb': _odb_path, 'viewport': session.currentViewportName}
"""

# Knife 12.  The plate is solved as ONE QUARTER (two symmetry faces), which is
# the right way to compute it and a confusing way to look at it: the screenshot
# reads as a plate with a bite taken out of its edge, and nothing on the image
# says otherwise.  This builds a DISPLAY-ONLY part -- the whole rectangle with
# the whole hole -- shoots it, and throws it away.  It never touches the model
# that gets solved; the numbers in the run are untouched.
#
# The geometry is measured off the solved part (bounding box + circular edge
# radius), never read from a text file: a picture that is drawn from guessed
# dimensions would be worse than no picture.  When the part does not look like a
# first-quadrant quarter the chunk REFUSES (res['ok'] = False) instead of
# drawing something plausible.
_BUILD_FULL_SHAPE_CODE = """import sys
if '_quiet' not in dir():
    class _Sink(object):
        def write(self, s):
            return len(s)
        def flush(self):
            pass
    def _quiet(fn):
        _o, _e = sys.stdout, sys.stderr
        _k = _Sink()
        try:
            sys.stdout = _k
            sys.stderr = _k
            return fn()
        finally:
            sys.stdout, sys.stderr = _o, _e

from abaqus import session, mdb
from abaqusConstants import *
res = {'ok': False, 'why': '', 'geom': {}}
try:
    _m = mdb.models['__MODEL__']
    _p = _m.parts['__PART__']
    _xs = []
    _ys = []
    _zs = []
    for _v in _p.vertices:
        _pt = _v.pointOn[0]
        _xs.append(_pt[0])
        _ys.append(_pt[1])
        _zs.append(_pt[2])
    _x0 = min(_xs)
    _x1 = max(_xs)
    _y0 = min(_ys)
    _y1 = max(_ys)
    _z0 = min(_zs)
    _z1 = max(_zs)
    _rr = []
    for _e in _p.edges:
        try:
            _rr.append(float(_e.getRadius()))
        except Exception:
            pass
    if not _rr:
        res['why'] = 'no circular edge: the hole radius cannot be read'
    elif max(_rr) - min(_rr) > 0.01 * max(_rr):
        res['why'] = 'hole edges disagree (radius %g .. %g)' % (min(_rr), max(_rr))
    elif abs(_x0) > 0.001 or abs(_y0) > 0.001:
        res['why'] = 'not a first-quadrant quarter (min corner %g, %g)' % (_x0, _y0)
    else:
        _L = 2.0 * _x1
        _W = 2.0 * _y1
        _T = _z1 - _z0
        _R = min(_rr)
        res['geom'] = {'L': _L, 'W': _W, 'T': _T, 'R': _R}
        _TMP = '_VIEW_FULL'
        _vp0 = session.viewports[session.currentViewportName]
        if _TMP in mdb.models.keys():
            _oth = [k for k in mdb.models.keys() if k != _TMP]
            if _oth:
                try:
                    _vp0.setValues(displayedObject=mdb.models[_oth[0]].rootAssembly)
                except Exception:
                    pass
            del mdb.models[_TMP]
        _mv = mdb.Model(name=_TMP)
        _sk = _mv.ConstrainedSketch(name='_vp', sheetSize=4.0 * max(_L, _W))
        _sk.rectangle(point1=(-0.5 * _L, -0.5 * _W), point2=(0.5 * _L, 0.5 * _W))
        _sk.CircleByCenterPerimeter(center=(0.0, 0.0), point1=(_R, 0.0))
        _pv = _mv.Part(name='FullPlate', dimensionality=THREE_D, type=DEFORMABLE_BODY)
        _pv.BaseSolidExtrude(sketch=_sk, depth=_T)
        del _mv.sketches['_vp']
        _a = _mv.rootAssembly
        _a.Instance(name='Full-1', part=_pv, dependent=ON)
        _vp0.setValues(displayedObject=_a)
        _vp0.assemblyDisplay.setValues(mesh=OFF, loads=OFF, bcs=OFF,
                                       constraints=OFF, renderStyle=FILLED)
        try:
            _vp0.view.setValues(session.views['Iso'])
        except Exception:
            pass
        _vp0.view.fitView()
        res['ok'] = True
        res['faces'] = len(_pv.faces)
except Exception as _exc:
    res['why'] = ''.join([c if 32 <= ord(c) < 127 else '?' for c in str(_exc)])[:200]
result = res
"""

_DROP_FULL_SHAPE_CODE = """import sys
if '_quiet' not in dir():
    class _Sink(object):
        def write(self, s):
            return len(s)
        def flush(self):
            pass
    def _quiet(fn):
        _o, _e = sys.stdout, sys.stderr
        _k = _Sink()
        try:
            sys.stdout = _k
            sys.stderr = _k
            return fn()
        finally:
            sys.stdout, sys.stderr = _o, _e

from abaqus import session, mdb
res = {'dropped': False, 'why': ''}
try:
    _TMP = '_VIEW_FULL'
    if _TMP in mdb.models.keys():
        _vp = session.viewports[session.currentViewportName]
        _odbs = list(session.odbs.keys())
        _moved = False
        if _odbs:
            try:
                _vp.setValues(displayedObject=session.odbs[_odbs[-1]])
                _moved = True
            except Exception:
                pass
        if not _moved:
            _oth = [k for k in mdb.models.keys() if k != _TMP]
            if _oth:
                try:
                    _vp.setValues(displayedObject=mdb.models[_oth[0]].rootAssembly)
                except Exception:
                    pass
        del mdb.models[_TMP]
        res['dropped'] = True
except Exception as _exc:
    res['why'] = ''.join([c if 32 <= ord(c) < 127 else '?' for c in str(_exc)])[:200]
result = res
"""

_DATA_URI_RE = re.compile(r"^data:image/([A-Za-z0-9.+-]+);base64,(.+)$", re.S)


def find_latest_odb(run_dir):
    """Newest ODB in the run dir (CubeAgent.odb preferred).

    The path is resolved first on purpose: the ODB path is handed to the CAE
    kernel, which joins it against ITS OWN working directory, so a relative
    run_dir came back as ``<cwd>/runs/.../runs/...`` and the ODB "did not
    exist".  The caller cannot be expected to know that.
    """
    run_dir = Path(run_dir).resolve()
    preferred = run_dir / "CubeAgent.odb"
    if preferred.is_file():
        return preferred
    cands = [p for p in run_dir.glob("*.odb") if p.is_file()]
    if not cands:
        return None
    cands.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    return cands[0]


def _extract_data_uri(payload):
    if isinstance(payload, str):
        return payload if payload.startswith("data:image") else None
    if isinstance(payload, dict):
        for key in ("result", "text", "image", "data_uri"):
            value = payload.get(key)
            if isinstance(value, str) and value.startswith("data:image"):
                return value
        for value in payload.values():
            if isinstance(value, str) and value.startswith("data:image"):
                return value
    return None


def _save_data_uri(run_dir, bus, run_id, data_uri, source, viewport, caption, name=None):
    match = _DATA_URI_RE.match(data_uri or "")
    if not match:
        return None
    fmt = match.group(1).lower()
    try:
        blob = base64.b64decode(match.group(2))
    except Exception:
        return None
    if not blob:
        return None
    if not name:
        name = "view_%05d" % (bus.seq + 1)  # the seq the image event below is about to get
    out = Path(run_dir) / ("%s.%s" % (name, fmt))
    out.write_bytes(blob)
    url = "/api/image/%s/%s" % (run_id, name)
    bus.emit("image", url=url, name=name, path=out.as_posix(), format=fmt, viewport=viewport,
             source=source, caption=caption)
    return {"url": url, "name": name, "path": out.as_posix(), "format": fmt, "source": source}


async def capture_current(session, run_dir, bus, run_id, name=None):
    """Grab the current viewport as-is (no ODB display). Best effort."""
    try:
        img = await session.call_tool(
            "get_viewport_image", {"viewport_name": "", "image_format": "PNG"},
            read_timeout_seconds=timedelta(seconds=G.timeout_for("get_viewport_image")))
        data_uri = _extract_data_uri(A.response_payload(img))
        if data_uri is None:
            bus.emit("notice", level="warn", message="视窗截图未返回图像数据。")
            return None
        return _save_data_uri(run_dir, bus, run_id, data_uri, "current", "", "当前视窗截图",
                              name=name)
    except Exception as exc:
        bus.emit("notice", level="warn", message="视窗截图失败：%s" % exc)
        return None


async def capture_odb_view(session, run_dir, bus, run_id, name=None):
    """Best-effort ODB MISES screenshot; returns an info dict or None."""
    try:
        return await _capture_impl(session, run_dir, bus, run_id, name)
    except Exception as exc:
        bus.emit("notice", level="warn", message="云图截图失败：%s" % exc)
        return None


async def _capture_impl(session, run_dir, bus, run_id, name=None):
    source = "odb"
    viewport = ""
    odb = find_latest_odb(run_dir)
    display_error = ""
    if odb is None:
        source = "current"
        bus.emit("notice", level="info", message="未找到 ODB 文件，改为截取当前视窗。")
    else:
        code = _DISPLAY_ODB_CODE.replace("__ODB_PATH__", odb.as_posix())
        result = await session.call_tool(
            "run_python", {"code": code, "timeout": G.timeout_for("run_python")},
            read_timeout_seconds=timedelta(seconds=G.timeout_for("run_python")))
        try:
            payload = A.response_payload(result)
        except Exception as exc:
            payload = None
            display_error = str(exc)
        else:
            if isinstance(payload, dict) and payload.get("ok") is False:
                display_error = "run_python returned ok=false: %s" % str(payload)[:300]
                payload = None
        if payload is None:
            source = "current"
            bus.emit("notice", level="warn",
                     message="ODB 云图显示失败，改为截取当前视窗：%s" % display_error)
        elif isinstance(payload, dict):
            rv = payload.get("return_value") or {}
            if isinstance(rv, dict):
                viewport = str(rv.get("viewport") or "")

    await asyncio.sleep(1.5)  # let the GUI finish drawing
    img = await session.call_tool(
        "get_viewport_image", {"viewport_name": viewport, "image_format": "PNG"},
        read_timeout_seconds=timedelta(seconds=G.timeout_for("get_viewport_image")))
    data_uri = _extract_data_uri(A.response_payload(img))
    if data_uri is None:
        bus.emit("notice", level="warn", message="视窗截图未返回图像数据。")
        return None
    if source == "odb":
        caption = "MISES 云图（%s）" % odb.name
    else:
        caption = "当前视窗截图（ODB 显示失败）"
    return _save_data_uri(run_dir, bus, run_id, data_uri, source, viewport, caption, name=name)


def _model_ref(run_dir):
    """The solved model/part names, taken from the run's own state file.

    Returns None when the run did not record them.  Guessing a model name here
    would produce a picture of something that was never solved, which is worse
    than showing no picture at all.
    """
    path = Path(run_dir) / "state.json"
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None
    if not isinstance(state, dict):
        return None
    ref = state.get("model_ref") or {}
    if not isinstance(ref, dict):
        return None
    model = ref.get("model")
    part = ref.get("part")
    if not (model and part):
        return None
    return {"model": str(model), "part": str(part),
            "package": str(ref.get("package") or "")}


async def capture_full_shape(session, run_dir, bus, run_id, name="shape_full"):
    """Show the WHOLE plate, because the solved model is a quarter of one.

    Best effort like every other capture: a missing picture never fails a run.
    """
    try:
        return await _full_shape_impl(session, run_dir, bus, run_id, name)
    except Exception as exc:
        bus.emit("notice", level="warn", message="完整形状图失败：%s" % exc)
        return None


async def _full_shape_impl(session, run_dir, bus, run_id, name):
    ref = _model_ref(run_dir)
    if ref is None:
        bus.emit("notice", level="info",
                 message="运行记录里没有模型名，跳过完整形状图。")
        return None
    if ref["package"] and ref["package"] != "plate_hole_hex":
        return None  # only the perforated plate is solved as a quarter
    code = (_BUILD_FULL_SHAPE_CODE
            .replace("__MODEL__", ref["model"])
            .replace("__PART__", ref["part"]))
    result = await session.call_tool(
        "run_python", {"code": code, "timeout": G.timeout_for("run_python")},
        read_timeout_seconds=timedelta(seconds=G.timeout_for("run_python")))
    payload = A.response_payload(result)
    rv = payload.get("return_value") if isinstance(payload, dict) else None
    if not isinstance(rv, dict) or not rv.get("ok"):
        why = rv.get("why") if isinstance(rv, dict) else "run_python returned no result"
        bus.emit("notice", level="warn",
                 message="完整形状图跳过：%s" % (why or "unknown reason"))
        await _drop_full_shape(session)
        return None
    geom = rv.get("geom") or {}

    await asyncio.sleep(1.5)  # let the GUI finish drawing
    img = await session.call_tool(
        "get_viewport_image", {"viewport_name": "", "image_format": "PNG"},
        read_timeout_seconds=timedelta(seconds=G.timeout_for("get_viewport_image")))
    data_uri = _extract_data_uri(A.response_payload(img))

    # Hand the viewport back and drop the display model whatever happened above.
    await _drop_full_shape(session)

    if data_uri is None:
        bus.emit("notice", level="warn", message="完整形状图未返回图像数据。")
        return None
    caption = ("完整板形状（%g x %g x %g mm，孔直径 %g mm）；"
               "实际计算域是它的 1/4，靠两个对称面补全，结果按对称还原"
               % (geom.get("L", 0), geom.get("W", 0), geom.get("T", 0),
                  2.0 * (geom.get("R") or 0)))
    return _save_data_uri(run_dir, bus, run_id, data_uri, "shape", "", caption, name=name)


async def _drop_full_shape(session):
    """Remove the display-only model.  Never raises: a leftover model is a
    cosmetic problem, a failed drop must not fail the run."""
    try:
        await session.call_tool(
            "run_python",
            {"code": _DROP_FULL_SHAPE_CODE, "timeout": G.timeout_for("run_python")},
            read_timeout_seconds=timedelta(seconds=G.timeout_for("run_python")))
    except Exception:
        pass


if __name__ == "__main__":
    samples = (
        ("display_odb", _DISPLAY_ODB_CODE.replace(
            "__ODB_PATH__",
            "runs/2026-10-21_webui_phase/Run_000000/CubeAgent.odb")),
        ("build_full_shape", _BUILD_FULL_SHAPE_CODE
            .replace("__MODEL__", "PlateHoleHex").replace("__PART__", "Plate")),
        ("drop_full_shape", _DROP_FULL_SHAPE_CODE),
    )
    bad = 0
    for label, sample in samples:
        verdict = G.scan_kernel_code(sample)
        ascii_only = all(ord(c) <= 126 for c in sample)
        print("%-18s scan=%r ascii_only=%s" % (label, verdict, ascii_only))
        if verdict is not None or not ascii_only:
            bad += 1
    sys.exit(0 if bad == 0 else 1)
