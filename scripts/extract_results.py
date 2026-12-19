# -*- coding: ascii -*-
# ---------------------------------------------------------------------------
# extract_results.py -- parameterized ODB result extractor for Abaqus 2020
#                       (Python 2.7)
#
# Picks a requested set of quantities ("want") from an ODB and writes
#   summary.txt  (human readable)
#   summary.json (machine readable)
# into params["workdir"] (default: the ODB's own folder). Also prints the
# human summary to stdout.
#
# Loading modes (pick one)
#   A) batch / no CAE needed (recommended; used by run_plate_hole.bat):
#        abaqus python <repo>/scripts/extract_results.py
#   B) inside a running CAE kernel:
#        exec(open(r'<repo>/scripts/extract_results.py').read(), globals())
#
# Parameters: same JSON search as build_plate_hole.py (env PLATEHOLE_PARAMS,
# else <script_dir>/params_plate_hole.json, else built-in DEFAULTS).
#   odb        : explicit .odb path (optional)
#   workdir    : folder for summary files; used to derive odb if odb empty
#   job_name   : odb is workdir/job_name + ".odb" when odb not given
#   want       : list of metric keys, chosen from:
#                MISES_IP_MAX    max von Mises, integration points
#                MISES_NODAL_MAX max von Mises, node-averaged (element-nodal)
#                S11_IP_MAX      max S11, integration points
#                S11_NODAL_MAX   max S11, node-averaged
#                U_MAG_MAX       max displacement magnitude (nodal)
#                U1_MAX          max U1 (nodal)
#                U3_MIN          min U3 (nodal)
#                KT              stress concentration factor (needs sigma_MPa;
#                                uses S11_NODAL_MAX; gross + net section)
#   sigma_MPa  : nominal gross stress for KT (MPa)
#   hole_dia_mm, plate_wid_mm : for the KT net-section variant
#
# Units: values are reported in the model's own unit system (for models built
# by build_plate_hole.py: mm / MPa / N). KT is dimensionless and unit-safe.
# All script code and paths must stay ASCII-only (Py2.7 on a GBK console).
#
# Result variable: `result` (dict); prints EXTRACT_OK / EXTRACT_FAILED.
# Exit code in batch mode: 0 ok, 1 failed. (Never calls sys.exit inside a
# CAE kernel -- detected via the presence of `mdb` in globals.)
# ---------------------------------------------------------------------------
from __future__ import print_function

import json
import math
import os
import sys
import traceback

from odbAccess import openOdb
from abaqusConstants import MISES, INTEGRATION_POINT, ELEMENT_NODAL

# --- kernel-safe output -----------------------------------------------------
# In the Abaqus/CAE kernel sys.stdout / sys.stderr are UNICODE-ONLY streams
# (under the MCP bridge the plugin redirects them to io.StringIO, which in
# Py2.7 rejects a plain str), so a bare print('...') dies with the notorious
# "TypeError: unicode argument expected, got 'str'". ALL output must go
# through _emit(); library calls that print internally (openOdb, odb.close)
# must go through _call_quiet().
try:
    _UNICODE = unicode
except NameError:                     # Python 3
    _UNICODE = str

_PRIMARY_OUT = sys.stdout


def _as_unicode(s):
    if isinstance(s, _UNICODE):
        return s
    try:
        return s.decode('ascii', 'replace')
    except Exception:
        return _UNICODE('?')


class _NullSink(object):
    """Accepts str AND unicode -- used to silence calls that print inside."""

    def write(self, s):
        return len(s)

    def writelines(self, seq):
        pass

    def flush(self):
        pass

    def isatty(self):
        return False


def _emit(msg):
    """Write one line without ever tripping the unicode-only stream."""
    line = _as_unicode(msg) + _UNICODE('\n')
    for out in (_PRIMARY_OUT, sys.stdout, sys.__stdout__):
        if (out is None) or isinstance(out, _NullSink):
            continue
        try:
            out.write(line)
            try:
                out.flush()
            except Exception:
                pass
            return True
        except Exception:
            continue
    return False


def _call_quiet(fn):
    """Run fn() with stdout/stderr silenced; returns whatever fn() returns."""
    old_o, old_e = sys.stdout, sys.stderr
    sink = _NullSink()
    try:
        sys.stdout = sink
        sys.stderr = sink
        return fn()
    finally:
        sys.stdout, sys.stderr = old_o, old_e



DEFAULTS = {
    'workdir': r'<repo>\runs\plate_hole_quick',
    'job_name': 'PlateHole',
    'odb': '',
    'want': ['MISES_IP_MAX', 'MISES_NODAL_MAX', 'S11_IP_MAX', 'S11_NODAL_MAX',
             'U_MAG_MAX', 'U1_MAX', 'U3_MIN', 'KT'],
    'sigma_MPa': 10.0,
    'hole_dia_mm': 20.0,
    'plate_wid_mm': 200.0,
}

_IN_CAE = 'mdb' in globals()


def script_dir():
    f = globals().get('__file__', '')
    if f:
        try:
            return os.path.dirname(os.path.abspath(f))
        except Exception:
            pass
    try:
        a0 = sys.argv[0]
        if a0 and a0.endswith('.py'):
            return os.path.dirname(os.path.abspath(a0))
    except Exception:
        pass
    return r'<repo>\scripts'


def load_params():
    p = dict(DEFAULTS)
    used = ''
    path = os.environ.get('PLATEHOLE_PARAMS', '')
    if (not path) or (not os.path.exists(path)):
        cand = os.path.join(script_dir(), 'params_plate_hole.json')
        if os.path.exists(cand):
            path = cand
    if path and os.path.exists(path):
        fh = open(path, 'r')
        try:
            data = json.load(fh)
        finally:
            fh.close()
        for k in data:
            if k in p:
                p[k] = data[k]
        used = path
    p['_params_file_used'] = used
    return p


def tail_lines(path, n):
    if not os.path.exists(path):
        return []
    fh = open(path, 'r')
    try:
        txt = fh.read()
    finally:
        fh.close()
    rows = []
    for r in txt.splitlines():
        if r.strip():
            rows.append(r.strip())
    return rows[-n:]


def collect_node_coords(odb):
    coords = {}
    for iname in odb.rootAssembly.instances.keys():
        inst = odb.rootAssembly.instances[iname]
        for nd in inst.nodes:
            coords[nd.label] = (float(nd.coordinates[0]),
                                float(nd.coordinates[1]),
                                float(nd.coordinates[2]), iname)
    return coords


def nodal_average(values):
    acc = {}
    cnt = {}
    for v in values:
        L = v.nodeLabel
        acc[L] = acc.get(L, 0.0) + float(v.data)
        cnt[L] = cnt.get(L, 0) + 1
    out = {}
    for L in acc:
        out[L] = acc[L] / float(cnt[L])
    return out


def max_of_map(d):
    best = None
    bl = None
    for L in d:
        if (best is None) or (d[L] > best):
            best = float(d[L])
            bl = L
    return bl, best


def max_of_list(vals):
    best = None
    bi = None
    for i in range(len(vals)):
        # float(): Abaqus hands back numpy float32, which Py2.7 json cannot
        # serialise ("TypeError: ... is not JSON serializable").
        v = float(vals[i].data)
        if (best is None) or (v > best):
            best = v
            bi = i
    return bi, best


def min_of_list(vals):
    best = None
    bi = None
    for i in range(len(vals)):
        v = float(vals[i].data)          # numpy float32 -> plain float
        if (best is None) or (v < best):
            best = v
            bi = i
    return bi, best


def fmt(v):
    if v is None:
        return 'n/a'
    if isinstance(v, float):
        return '%.6g' % v
    return str(v)


def extract(P):
    odb_path = str(P.get('odb', ''))
    if not odb_path:
        odb_path = os.path.join(str(P['workdir']), str(P['job_name']) + '.odb')
    if not os.path.exists(odb_path):
        raise IOError('odb not found: %s' % odb_path)

    WANT = list(P.get('want', DEFAULTS['want']))
    SIG = float(P['sigma_MPa'])
    D = float(P['hole_dia_mm'])
    W = float(P['plate_wid_mm'])

    odb = _call_quiet(lambda: openOdb(path=odb_path, readOnly=True))
    values = {}
    meta = {}
    try:
        step_names = odb.steps.keys()
        step_name = 'Step-1' if 'Step-1' in step_names else step_names[-1]
        step = odb.steps[step_name]
        frame = step.frames[-1]
        meta['step'] = step_name
        meta['n_frames'] = len(step.frames)
        coords = collect_node_coords(odb)
        meta['n_nodes'] = len(coords)

        S = None
        U = None
        if 'S' in frame.fieldOutputs.keys():
            S = frame.fieldOutputs['S']
        if 'U' in frame.fieldOutputs.keys():
            U = frame.fieldOutputs['U']

        s11_ip_max = None
        s11_nodal_max = None

        if (S is not None) and (('S11_IP_MAX' in WANT) or ('S11_NODAL_MAX' in WANT)
                                or ('KT' in WANT)):
            f11 = S.getScalarField(componentLabel='S11')
            if 'S11_IP_MAX' in WANT:
                buf = f11.values
                idx, val = max_of_list(buf)
                lab = buf[idx].elementLabel if idx is not None else None
                values['S11_IP_MAX'] = {'value': val, 'element': lab}
                s11_ip_max = val
            if ('S11_NODAL_MAX' in WANT) or ('KT' in WANT):
                avg = nodal_average(f11.getSubset(position=ELEMENT_NODAL).values)
                lab, val = max_of_map(avg)
                c = coords.get(lab)
                values['S11_NODAL_MAX'] = {
                    'value': val, 'node': lab,
                    'coords': [c[0], c[1], c[2]] if c else None}
                s11_nodal_max = val

        if (S is not None) and (('MISES_IP_MAX' in WANT) or ('MISES_NODAL_MAX' in WANT)):
            fm = S.getScalarField(invariant=MISES)
            if 'MISES_IP_MAX' in WANT:
                buf = fm.getSubset(position=INTEGRATION_POINT).values
                idx, val = max_of_list(buf)
                lab = buf[idx].elementLabel if idx is not None else None
                values['MISES_IP_MAX'] = {'value': val, 'element': lab}
            if 'MISES_NODAL_MAX' in WANT:
                avg = nodal_average(fm.getSubset(position=ELEMENT_NODAL).values)
                lab, val = max_of_map(avg)
                c = coords.get(lab)
                values['MISES_NODAL_MAX'] = {
                    'value': val, 'node': lab,
                    'coords': [c[0], c[1], c[2]] if c else None}

        if U is not None:
            if 'U_MAG_MAX' in WANT:
                best = None
                bl = None
                for v in U.values:
                    mag = 0.0
                    for comp in v.data:
                        mag += comp * comp
                    mag = math.sqrt(mag)
                    if (best is None) or (mag > best):
                        best = mag
                        bl = v.nodeLabel
                c = coords.get(bl)
                values['U_MAG_MAX'] = {
                    'value': best, 'node': bl,
                    'coords': [c[0], c[1], c[2]] if c else None}
            if 'U1_MAX' in WANT:
                buf = U.getScalarField(componentLabel='U1').values
                idx, val = max_of_list(buf)
                lab = buf[idx].nodeLabel if idx is not None else None
                values['U1_MAX'] = {'value': val, 'node': lab}
            if 'U3_MIN' in WANT:
                buf = U.getScalarField(componentLabel='U3').values
                idx, val = min_of_list(buf)
                lab = buf[idx].nodeLabel if idx is not None else None
                values['U3_MIN'] = {'value': val, 'node': lab}

        if 'KT' in WANT:
            if s11_nodal_max is None:
                values['KT'] = {'error': 'S11 nodal max unavailable'}
            else:
                kt_gross = s11_nodal_max / SIG if SIG else None
                dW = D / W if W else None
                kt_net = (s11_nodal_max * (1.0 - dW) / SIG) if (SIG and dW is not None) else None
                values['KT'] = {
                    'kt_gross': kt_gross,
                    'kt_net': kt_net,
                    'd_over_w': dW,
                    'sigma_MPa': SIG,
                    'note': ('KT_gross = max S11 (nodal avg) / sigma_gross; '
                             'KT_net = same / net-section stress sigma_gross/(1-d/W)')}
        # ALL odb reads must be done before close()
    finally:
        _call_quiet(odb.close)

    sta = os.path.join(os.path.dirname(odb_path), str(P['job_name']) + '.sta')
    out = {
        'ok': True,
        'odb': odb_path,
        'step': meta.get('step'),
        'n_frames': meta.get('n_frames'),
        'n_nodes': meta.get('n_nodes'),
        'values': values,
        'sta_tail': tail_lines(sta, 3),
        'units_note': ('raw model units (mm / MPa / N for jobs built by '
                       'build_plate_hole.py)'),
        'params_file_used': P.get('_params_file_used', ''),
    }
    return out


def write_summary(out, workdir):
    if workdir and (not os.path.isdir(workdir)):
        os.makedirs(workdir)
    json_path = os.path.join(workdir, 'summary.json')
    fh = open(json_path, 'w')
    try:
        json.dump(out, fh, indent=2, sort_keys=True, default=float)
        fh.write('\n')
    finally:
        fh.close()

    lines = []
    lines.append('=== ODB RESULT SUMMARY (extract_results.py) ===')
    lines.append('odb      : %s' % out['odb'])
    lines.append('step     : %s   frames=%s   nodes=%s'
                 % (fmt(out['step']), fmt(out['n_frames']), fmt(out['n_nodes'])))
    lines.append('units    : %s' % out['units_note'])
    lines.append('--- values ---')
    order = ['MISES_IP_MAX', 'MISES_NODAL_MAX', 'S11_IP_MAX', 'S11_NODAL_MAX',
             'U_MAG_MAX', 'U1_MAX', 'U3_MIN']
    for k in order:
        if k in out['values']:
            d = out['values'][k]
            loc = ''
            if d.get('element') is not None:
                loc = 'elem %s' % d['element']
            if d.get('node') is not None:
                loc = 'node %s' % d['node']
            if d.get('coords'):
                loc += ' at (%s, %s, %s)' % (fmt(d['coords'][0]),
                                             fmt(d['coords'][1]),
                                             fmt(d['coords'][2]))
            lines.append('%-16s %14s   %s' % (k, fmt(d.get('value')), loc))
    if 'KT' in out['values']:
        kt = out['values']['KT']
        if 'error' in kt:
            lines.append('KT               error: %s' % kt['error'])
        else:
            lines.append('KT_gross         %14s   (sigma_gross=%s MPa)'
                         % (fmt(kt['kt_gross']), fmt(kt['sigma_MPa'])))
            lines.append('KT_net           %14s   (d/W=%s)'
                         % (fmt(kt['kt_net']), fmt(kt['d_over_w'])))
            lines.append('note: %s' % kt['note'])
    if out.get('sta_tail'):
        lines.append('--- sta tail ---')
        for r in out['sta_tail']:
            lines.append(r)
    txt = '\n'.join(lines) + '\n'
    txt_path = os.path.join(workdir, 'summary.txt')
    fh = open(txt_path, 'w')
    try:
        fh.write(txt)
    finally:
        fh.close()
    return txt, txt_path, json_path


def main():
    P = load_params()
    out = extract(P)
    workdir = str(P['workdir'])
    txt, txt_path, json_path = write_summary(out, workdir)
    _emit(txt)
    _emit('SUMMARY_TXT_WRITTEN %s' % txt_path)
    _emit('SUMMARY_JSON_WRITTEN %s' % json_path)
    _emit('EXTRACT_OK odb=%s' % out['odb'])
    return out


try:
    result = main()
except Exception as _exc:
    _emit(traceback.format_exc())
    _emit('EXTRACT_FAILED: %s' % _exc)
    result = {'ok': False, 'error': str(_exc)}
    if not _IN_CAE:
        sys.exit(1)
    raise
