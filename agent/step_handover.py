"""Model-independent STEP handover checks for the SolidWorks session executor.

The exact exported bytes are measured by an independent OCCT process,
without opening or changing any SolidWorks document.  Only a verified, fresh artifact is
published to the session's canonical STEP path.  This is a consistency check,
not a proof of arbitrary geometric equivalence or of user intent.
"""
from __future__ import annotations

import hashlib
import inspect
import math
import os
import shutil
import subprocess
import sys
import json
import uuid
from pathlib import Path


def compare_geometry(expected, actual):
    """Strict finite measurements; existing 0.5% volume / 0.6 mm extent bounds."""
    try:
        if expected['bodies'] != 1 or actual['bodies'] != 1:
            return 'expected and imported geometry must each have one solid body'
        ev, av = float(expected['volume_mm3']), float(actual['volume_mm3'])
        if not all(math.isfinite(v) and v > 0 for v in (ev, av)):
            return 'missing/nonfinite/nonpositive volume'
        eb = [float(v) for v in expected['bbox_mm']]
        ab = [float(v) for v in actual['bbox_mm']]
        if len(eb) != 6 or len(ab) != 6 or not all(math.isfinite(v) for v in eb + ab):
            return 'missing/nonfinite bounding box'
        if any(b[i] > b[i+3] for b in (eb, ab) for i in range(3)):
            return 'inverted bounding box'
        if abs(av - ev) / ev > 0.005:
            return 'volume mismatch: CAD %.6g mm3, STEP %.6g mm3' % (ev, av)
        if max(abs(a-b) for a,b in zip(eb, ab)) > 0.6:
            return 'bounding box mismatch: CAD %s, STEP %s' % (eb, ab)
        if 'area_mm2' in expected:
            ea, aa = float(expected['area_mm2']), float(actual['area_mm2'])
            if not all(math.isfinite(v) and v > 0 for v in (ea, aa)) or abs(aa-ea)/ea > 0.005:
                return 'surface area mismatch'
        if 'centroid_mm' in expected:
            ec, ac = [float(v) for v in expected['centroid_mm']], [float(v) for v in actual['centroid_mm']]
            if len(ec) != 3 or len(ac) != 3 or not all(math.isfinite(v) for v in ec+ac) or max(abs(a-b) for a,b in zip(ec,ac)) > 0.6:
                return 'centroid mismatch'
        return None
    except (KeyError, TypeError, ValueError, OverflowError):
        return 'missing or invalid geometry measurements'


def new_stage(out_dir):
    p = Path(out_dir).resolve() / ('handover_' + uuid.uuid4().hex + '.step')
    if p.exists():
        raise FileExistsError(str(p))
    return p


def digest(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def verifier_python():
    override = os.environ.get('CAE_AGENT_STEP_PY')
    if override:
        return override
    root = Path(__file__).resolve().parent.parent / '.venv-step'
    exe = root / ('Scripts/python.exe' if os.name == 'nt' else 'bin/python')
    return str(exe) if exe.is_file() else sys.executable


def run_verifier(path=None):
    """Run a fixed, bounded worker; never run generated code or a shell."""
    cmd = [verifier_python(), str(Path(__file__).with_name('step_verify_worker.py')),
           '--probe' if path is None else str(Path(path).resolve())]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, encoding='utf-8',
                              errors='replace', timeout=120 if path is not None else 30)
        lines = [line for line in proc.stdout.splitlines() if line.startswith('CAE_STEP_RESULT:')]
        if len(lines) != 1:
            raise RuntimeError('worker returned no unique structured result (exit %s): %s' %
                               (proc.returncode, proc.stderr[-1000:]))
        result = json.loads(lines[0].split(':', 1)[1])
        if proc.returncode != 0 or result.get('ok') is not True:
            result['ok'] = False
            result.setdefault('error', 'worker exited %s' % proc.returncode)
        result['python'] = cmd[0]
        result['returncode'] = proc.returncode
        return result
    except Exception as exc:
        return {'ok': False, 'error': type(exc).__name__ + ': ' + str(exc), 'python': cmd[0]}


def verify_export(stage, measured, response, counts):
    """Host rechecks independent kernel evidence, source and exact file digest."""
    proof = response.get('handover') or {}
    if proof.get('ok') is not True:
        return proof.get('error') or 'STEP verification proof missing'
    if proof.get('restored') is not True:
        return 'source document was not preserved after STEP export'
    if proof.get('backend') != 'occt' or proof.get('valid_brep') is not True:
        return 'independent OCCT validation missing'
    if counts.get('solids') != 1:
        return 'STEP must contain exactly one declared solid'
    source = proof.get('source') or {}
    if not all(k in source for k in ('area_mm2', 'centroid_mm')):
        return 'source area/centroid missing'
    error = compare_geometry(measured, source)
    if error:
        return 'source identity/geometry: ' + error
    error = compare_geometry(source, proof.get('imported') or {})
    if error:
        return 'STEP readback: ' + error
    try:
        if not Path(stage).is_file() or digest(stage) != proof.get('sha256'):
            return 'STEP missing or changed since readback'
    except OSError as exc:
        return 'STEP readback file error: ' + str(exc)
    return None


async def execute_export(session, prt, stage, measured, kernel, export_chunk, counts_fn):
    """Export -> independent verify -> recheck source -> native save; fail closed.

    MCP calls are sequential. No native save occurs until geometry verification.
    Existing callers retain their canonical publication and backup logic.
    """
    import asyncio
    ex = await kernel(session, export_chunk(prt, stage, prt_name=prt.name,
                                            measured=measured), timeout=600)
    exd = ex.get('data') or {}
    proof = exd.get('handover') or {}
    if (not ex.get('ok') or proof.get('export_ok') is not True
            or exd.get('open_modified') or exd.get('evict_failed')):
        return ex
    proof['ok'] = False
    counts = counts_fn(stage) if Path(stage).is_file() else {'solids': 0}
    if counts.get('solids') != 1:
        proof['error'] = 'STEP must contain exactly one declared solid'
        return ex
    result = await asyncio.to_thread(run_verifier, stage)
    proof['verifier'] = result
    if result.get('ok') is not True or result.get('backend') != 'occt' or result.get('valid_brep') is not True:
        proof['error'] = 'independent STEP verification failed: ' + str(result.get('error') or 'invalid worker evidence')
        return ex
    if result.get('sha256') != proof.get('sha256'):
        proof['error'] = 'STEP digest mismatch between export and independent verification'
        return ex
    proof.update(backend='occt', valid_brep=True, imported=result.get('imported'), ok=True)
    error = verify_export(stage, measured, exd, counts)
    if error:
        proof.update(ok=False, error=error)
        return ex
    try:
        code = native_save_source(prt, stage, proof)
    except (TypeError, KeyError, ValueError) as exc:
        proof.update(ok=False, error='missing source identity evidence: ' + str(exc))
        return ex
    native = await kernel(session, code, timeout=600)
    nd = native.get('data') or {}
    exd['native_commit'] = nd
    proof['native_commit'] = nd
    proof['native_saved'] = native.get('ok') is True and nd.get('ok') is True
    exd.setdefault('save', {})['prt'] = nd.get('prt') or {}
    if not native.get('ok') or nd.get('ok') is not True:
        proof.update(ok=False, error='native save refused: ' + str(nd.get('error') or native.get('error') or 'missing evidence'))
    return ex


def publish(stage, target, proof):
    """Atomically replace only the canonical STEP after proof. Retain stage evidence."""
    if (proof.get('ok') is not True or proof.get('backend') != 'occt'
            or proof.get('valid_brep') is not True or proof.get('native_saved') is not True):
        raise ValueError('no successful independent STEP verification and native save')
    target = Path(target)
    tmp = target.with_name(target.name + '.' + uuid.uuid4().hex + '.tmp')
    try:
        shutil.copyfile(stage, tmp)
        if digest(tmp) != proof.get('sha256'):
            raise ValueError('STEP digest changed before publication')
        os.replace(tmp, target)
    finally:
        if tmp.exists():
            tmp.unlink()


def backup_native(native, out_dir):
    """Keep the prior native bytes; no claim of a cross-file atomic transaction."""
    native = Path(native)
    if not native.is_file():
        return None
    dest = Path(out_dir) / ('previous_' + uuid.uuid4().hex + native.suffix)
    shutil.copyfile(native, dest)
    if digest(native) != digest(dest):
        raise ValueError('native document changed during backup')
    return {'path': dest.as_posix(), 'sha256': digest(dest)}


def same_path(a, b):
    return bool(a) and os.path.normcase(os.path.abspath(str(a))) == os.path.normcase(os.path.abspath(str(b)))


# Shared document identity helpers are emitted into the same COM interpreter.
# Logical identity uses a live, unique document key, not Python dispatch equality.
DOCUMENT_IDENTITY_CODE = r"""
import os as _id_os

def _id_prop(o, name):
    v = getattr(o, name)
    # ActiveDoc is a documented document-valued property. Never call its
    # returned object, even if that dispatch proxy implements __call__.
    if name == 'ActiveDoc':
        return v
    # Other getters may be exposed as methods or scalar/array properties.
    if callable(v) and getattr(v, '_oleobj_', None) is None:
        return v()
    return v

def _doc_key(d):
    if d is None:
        raise RuntimeError('document reference missing')
    title = _id_prop(d, 'GetTitle')
    path = _id_prop(d, 'GetPathName')
    if not isinstance(title, str) or not title.strip() or not isinstance(path, str):
        raise RuntimeError('document title/path unavailable')
    return (title.casefold(), _id_os.path.normcase(_id_os.path.abspath(path)) if path else '')

def _doc_inventory(sw):
    docs = _id_prop(sw, 'GetDocuments')
    if not isinstance(docs, (tuple, list)):
        raise RuntimeError('open document inventory unavailable')
    keys = [_doc_key(d) for d in docs]
    if len(set(keys)) != len(keys):
        raise RuntimeError('ambiguous document identity in open inventory')
    return keys

def _same_document(a, b):
    return a is not None and b is not None and _doc_key(a) == _doc_key(b)

def _doc_snapshot(d):
    try:
        if d is None:
            return {'missing': True}
        _doc_key(d)  # validate types before emitting JSON evidence
        return {'title': _id_prop(d, 'GetTitle'), 'path': _id_prop(d, 'GetPathName'),
                'proxy_type': type(d).__name__, 'callable': callable(d),
                'com_proxy': getattr(d, '_oleobj_', None) is not None}
    except Exception as e:
        return {'error': type(e).__name__ + ': ' + str(e)}

def _active_snapshot(sw):
    try:
        return _doc_snapshot(_id_prop(sw, 'ActiveDoc'))
    except Exception as e:
        return {'error': type(e).__name__ + ': ' + str(e)}

def _require_unique(sw, d):
    key = _doc_key(d)
    keys = _doc_inventory(sw)
    if keys.count(key) != 1 or sum(k[0] == key[0] for k in keys) != 1:
        raise RuntimeError('document title or identity is not unique in open inventory')
    return key

def _is_active_document(sw, d):
    key = _require_unique(sw, d)
    active = _id_prop(sw, 'ActiveDoc')
    return active is not None and _doc_key(active) == key

def _activate_document(sw, d, evidence):
    import win32com.client as _wc
    import pythoncom as _pc
    evidence['source'] = _doc_snapshot(d)
    evidence['active_before'] = _active_snapshot(sw)
    try:
        _key = _require_unique(sw, d)
        _t = _id_prop(d, 'GetTitle')
        if _is_active_document(sw, d):
            evidence['already_active'] = _t
        else:
            _errs = _wc.VARIANT(_pc.VT_BYREF | _pc.VT_I4, 0)
            _returned = sw.ActivateDoc3(_t, False, 0, _errs)
            evidence['activated'] = _t
            evidence['errors'] = int(_errs.value)
            evidence['returned'] = _doc_snapshot(_returned)
            if int(_errs.value) != 0:
                raise RuntimeError('ActivateDoc3 reported error %s' % _errs.value)
            if _returned is not None and _doc_key(_returned) != _key:
                raise RuntimeError('ActivateDoc3 returned a different document')
        if not _is_active_document(sw, d):
            raise RuntimeError('source document is not active after activation')
        evidence['ok'] = True
    except Exception as e:
        evidence['ok'] = False
        evidence['failed'] = type(e).__name__ + ': ' + str(e)
        raise
    finally:
        evidence['active_after'] = _active_snapshot(sw)
"""


def identity_source():
    return DOCUMENT_IDENTITY_CODE + r"""
import json
try:
    _p = _id_prop(doc, 'GetPathName')
    result = json.dumps({'path': _p if _is_active_document(sw, doc) else None,
                         'active': _active_snapshot(sw), 'source': _doc_snapshot(doc)})
except Exception as _e:
    result = json.dumps({'path': None, 'error': type(_e).__name__ + ': ' + str(_e)})
"""


def checked_step(res):
    """Only this successful attempt's verified immutable-by-convention artifact."""
    ev = (res or {}).get('evidence') or {}
    proof = ev.get('handover') or {}
    if ((res or {}).get('rc') != 0 or proof.get('ok') is not True
            or proof.get('backend') != 'occt' or proof.get('valid_brep') is not True
            or proof.get('native_saved') is not True):
        raise ValueError('no successful verified STEP handover')
    p = Path(proof.get('stage') or '')
    if not p.is_file() or digest(p) != proof.get('sha256'):
        raise ValueError('verified STEP missing or changed')
    if not (res or {}).get('step') or digest(res['step']) != proof['sha256']:
        raise ValueError('published STEP missing or changed')
    return p


EXPORT_CODE = r'''
import math
import hashlib as _hashlib

def _measure_handover(_d):
    _bs = list(_d.GetBodies2(0, False) or [])
    _boxes = [[float(v)*1000.0 for v in _b.GetBodyBox()] for _b in _bs]
    _mps = [_b.GetMassProperties(1.0) for _b in _bs]
    _m = {"bodies": len(_bs),
          "volume_mm3": sum(float(_mp[3])*1e9 for _mp in _mps),
          "bbox_mm": ([min(b[i] for b in _boxes) for i in range(3)] +
                      [max(b[i+3] for b in _boxes) for i in range(3)]) if _boxes else None}
    if len(_mps) == 1:
        _m["centroid_mm"] = [float(v)*1000.0 for v in _mps[0][:3]]
        _m["area_mm2"] = float(_mps[0][4])*1e6
    return _m

def _stage_export(_built, _path, _expected):
    import traceback as _tb
    _proof = {"ok": False, "export_ok": False, "restored": False}
    try:
        _proof["source_document"] = _doc_snapshot(_built)
        _proof["active_before_export"] = _active_snapshot(sw)
        _source_key = _require_unique(sw, _built)
        _before = _doc_inventory(sw)
        _proof["inventory_before_export"] = _before
        if not _is_active_document(sw, _built):
            raise RuntimeError("source document is not active")
        _proof["source"] = _measure_handover(_built)
        _err = compare_geometry(_expected, _proof["source"])
        if _err:
            raise RuntimeError("source: " + _err)
        if _o.path.exists(_path):
            raise RuntimeError("staging STEP already exists")
        _ret = _built.SaveAs3(_path, 0, 1)
        _proof["save_ret"] = int(_ret)
        if int(_ret) != 0 or not _o.path.isfile(_path) or _o.path.getsize(_path) <= 0:
            raise RuntimeError("STEP save failed")
        if _doc_key(_built) != _source_key or not _is_active_document(sw, _built):
            raise RuntimeError("source identity changed during STEP save")
        if set(_doc_inventory(sw)) != set(_before):
            raise RuntimeError("document inventory changed during export")
        _proof["source_after"] = _measure_handover(_built)
        _err = compare_geometry(_proof["source"], _proof["source_after"])
        if _err:
            raise RuntimeError("source changed during export: " + _err)
        with open(_path, "rb") as _f:
            _proof["sha256"] = _hashlib.sha256(_f.read()).hexdigest()
        _proof["restored"] = True  # source preserved; no import/restore needed
        _proof["export_ok"] = True
    except Exception as _e:
        _proof["error"] = type(_e).__name__ + ": " + str(_e)
        _proof["traceback"] = _tb.format_exc()
    _proof["active_after_export"] = _active_snapshot(sw)
    return _proof

'''


def export_source():
    return inspect.getsource(compare_geometry) + '\n' + EXPORT_CODE


def native_save_source(prt, stage, proof):
    """Re-identify the exact source after host verification, then save native."""
    return DOCUMENT_IDENTITY_CODE + '\n' + export_source() + r'''
import json as _j
import os as _o
import traceback as _tb
_out = {"ok": False, "prt": {"path": __PRT__}}
try:
    _built = doc
    _expected = _j.loads(__PROOF__)
    _source = _expected["source_document"]
    _key = (_source["title"].casefold(), _o.path.normcase(_o.path.abspath(_source["path"])) if _source["path"] else '')
    if _require_unique(sw, _built) != _key or not _is_active_document(sw, _built):
        raise RuntimeError("source identity changed before native save")
    _before = set(tuple(k) for k in _expected["inventory_before_export"])
    if set(_doc_inventory(sw)) != _before:
        raise RuntimeError("document inventory changed before native save")
    _error = compare_geometry(_expected["source"], _measure_handover(_built))
    if _error:
        raise RuntimeError("source changed before native save: " + _error)
    with open(__STAGE__, 'rb') as _f:
        if _hashlib.sha256(_f.read()).hexdigest() != _expected["sha256"]:
            raise RuntimeError("STEP changed before native save")
    _target_title = _o.path.basename(__PRT__).casefold()
    if any(k != _key and (k[0] in (_target_title, _o.path.splitext(_target_title)[0]) or k[1] == _o.path.normcase(_o.path.abspath(__PRT__))) for k in _before):
        raise RuntimeError("native destination document identity collision")
    _out["prt"]["ret"] = int(_built.SaveAs3(__PRT__, 0, 1))
    _out["prt"]["bytes"] = _o.path.getsize(__PRT__) if _o.path.isfile(__PRT__) else None
    if _out["prt"]["ret"] != 0 or not _out["prt"]["bytes"]:
        raise RuntimeError("native save failed")
    _actual = _o.path.normcase(_o.path.abspath(_id_prop(_built, "GetPathName")))
    if _actual != _o.path.normcase(_o.path.abspath(__PRT__)) or not _is_active_document(sw, _built):
        raise RuntimeError("saved PRT document identity mismatch")
    _out["inventory_after"] = _doc_inventory(sw)
    _out["active_after"] = _active_snapshot(sw)
    _after = set(_out["inventory_after"])
    if _after != (_before - {_key}) | {_doc_key(_built)}:
        raise RuntimeError("document inventory changed during native save")
    _out["source_after"] = _measure_handover(_built)
    _error = compare_geometry(_expected["source"], _out["source_after"])
    if _error:
        raise RuntimeError("source changed during native save: " + _error)
    _out["ok"] = True
except Exception as _e:
    _out["error"] = type(_e).__name__ + ": " + str(_e)
    _out["traceback"] = _tb.format_exc()
result = _j.dumps(_out)
'''.replace('__PRT__', json.dumps(Path(prt).as_posix())).replace('__STAGE__', json.dumps(Path(stage).as_posix())).replace('__PROOF__', json.dumps(json.dumps({k: proof[k] for k in ('source_document', 'inventory_before_export', 'source', 'sha256')}, ensure_ascii=True)))
