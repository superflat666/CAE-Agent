# -*- coding: utf-8 -*-
"""The solve stage: SolidWorks' STEP -> Abaqus 2020 -> first-order tets -> solve.

WHAT THIS IS, AND WHY IT IS A SEPARATE FILE
-------------------------------------------
The modelling loop (agent/sw_*.py) ends with one merged solid exported as a
STEP.  This module is everything that happens AFTER that file exists, and
nothing else in the repo knows about it:

    import the STEP  ->  one cell, positive volume, finite bbox
    material + section + instance
    free C3D4 tet mesh  ->  the types are COUNTED off the elements
    boundary conditions (the fixed convention below)
    submit -> watch .sta on disk -> read the ODB
    check the ODB against three identities (below)

"IT RAN" IS NOT "IT IS RIGHT".  A solve that completes, reports a stress and
describes a different part is the failure this stage exists to catch, so three
numbers are checked before rc 0 is returned, each measured and each exact:

  * every element is C3D4, counted off ``elem.type`` rather than echoed from the
    request -- a gate that reads the request can never fail;
  * the mesh's own volume, summed over the ODB's tetrahedra, is neither bigger
    than the imported solid nor more than a chord loss smaller.  A tet mesh is
    INSCRIBED, so it can only come out smaller (measured: -2.550% on a 16-facet
    cylinder, which is exactly the chord loss for n=16);
  * sum(RF_z) == pressure x loaded area, an identity of the FE equations and the
    only thing that can prove WHERE the pressure landed (measured at 1e-8
    relative on an analytic box and on a real 6552-element part).

A fallback BC -- no planar face to hold, so the whole part is fixed and nothing
is pressed -- is a REFUSAL, not a pass: that job does solve, and its stress
field is a field of zero.

It imports the standard library and the local simulation_spec validator.
It does not depend on workflow, cad_stage, task_spec or cae_agent.  That is the whole point: the switch
(`cfg["solve"]`, OFF by default) plus this file is the entire solve stage, so
"ship only the SolidWorks part" is `git revert` of one or two commits rather
than surgery on a 7600-line state machine.  `webui/runner.py` imports it
LAZILY, inside the branch that has already decided to solve, so a checkout
without this file still runs.

WHY NOT REUSE `workflow.py`'s IMPORT CHUNK: it exists and is measured, but it
is bound to the quarter calibration plate -- its bbox check is written against
`HL/HW/THICK` tokens and its face picks name `R_HOLE`.  Any shape from the
modelling loop fails it.  The kernels here are deliberately geometry-agnostic.

THE BOUNDARY CONDITION CONTRACT (legacy default and configurable planes)
---------------------------------------------------------------
The historical default is retained for callers without an explicit spec.
A validated spec may select opposite global X/Y/Z extreme planes, isotropic
material, positive pressure and mesh parameters. The web workflow requires
a separate approval before calling the solver. The default is:

    the lowest-Z plane   -> ENCASTRE (all DOF fixed)
    the highest-Z plane  -> 10 MPa pressure (opts["pressure_mpa"] overrides)

Faces are selected with `faces.getByBoundingBox` on axis-aligned slabs.
The default Z convention was tested on parts with planar extreme faces;
other axes and reversed sides require real-kernel acceptance tests.  Measured over every STEP the
modelling loop has produced (68 of them): each slab selects exactly one face,
the two are never the same face, and both are planar -- so the convention does
what it says on this corpus.  A shape with no such face (a sphere touches its
bbox at a point) falls back to "fix the whole part, apply no load" and comes
back as a REFUSAL carrying the reason.

This is a pipeline proof, not a strength claim: a 10 MPa push on an arbitrary
part is not the user's load case.  The report says so.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import time
from pathlib import Path

#: The stages, in order, as they appear in the evidence.  Named so a reader (or
#: the web page) can say WHICH step refused without parsing a traceback, and so
#: the four kernel chunks and the four evidence keys cannot drift apart.
STAGES = ("import", "mesh", "bc", "solve", "extract")

#: Material for every part, until a sentence can name one.  SI (m/N/Pa) is the
#: modelling loop's unit system (the STEP is mm, Abaqus converts on import when
#: the model is set to mm), so E is in MPa and density in t/mm^3 -- the same
#: constants `workflow.py`'s plate package uses.
from simulation_spec import normalize_material, number, normalize_load, normalize_region, normalize_loaded_region
from force_regions import FORCE_BC, check_vector_balance
import math

MATERIAL = {"name": "steel", "E_mpa": 210000.0, "nu": 0.3, "rho_t_mm3": 7.85e-9}

#: Element type the caller asked for when nothing else is stated.  First order
#: is the DEFAULT, not the only option: the family is a run option now, and the
#: gate below checks the mesh against the family that was REQUESTED.
ELEM_TYPE = "C3D4"

#: Every family this stage can run, and what each one needs from the kernel.
#:
#: The corner count is the only thing the extraction needs, and it is measured
#: rather than documented (runs/_elem_probe.json, 2026-12-03): C3D10's first 4
#: connectivity entries are its corners with 5-10 on the corner midpoints
#: (max deviation 2.3e-7 mm); C3D20R's first 8 are its corners with 9-20 on
#: midpoints (0.0 mm).  Nothing here reads a midside node.
#:
#: ``order`` is the theoretical convergence order, used only as a sanity band
#: when a study's measured order is read.
FAMILIES = {
    "C3D4":  {"shape": "TET", "technique": "FREE", "algorithm": "DEFAULT",
              "corners": 4, "dim": 3, "order": 1,
              "label": "一阶四面体"},
    "C3D10": {"shape": "TET", "technique": "FREE", "algorithm": "DEFAULT",
              "corners": 4, "dim": 3, "order": 2,
              "label": "二阶四面体"},
    "C3D8R": {"shape": "HEX", "technique": "SWEEP",
              "algorithm": "ADVANCING_FRONT", "corners": 8, "dim": 3,
              "order": 1, "label": "一阶六面体"},
    "C3D20R": {"shape": "HEX", "technique": "SWEEP",
               "algorithm": "ADVANCING_FRONT", "corners": 8, "dim": 3,
               "order": 2, "label": "二阶六面体"},
}

#: Families whose shape is HEX.  Kept separate so the gate can say "you asked
#: for a hex mesh and got none" without inferring from a string prefix.
HEX_FAMILIES = tuple(k for k, v in FAMILIES.items() if v["shape"] == "HEX")

#: Mesh seed = bbox diagonal / this.  Twelve gives a few thousand elements on
#: every part the modelling loop has produced (measured 2026-11-25: 11805-byte
#: STEP ~ 2.5 k elements, 940 KB STEP ~ 40 k) -- enough to solve in seconds and
#: to carry a stress field, coarse enough that a 100-part batch is hours, not
#: days.  `opts["seed_mm"]` overrides it.
SEED_DIVISOR = 12.0
SEED_MIN_MM = 0.5

#: A seed may not exceed this fraction of the part's THINNEST dimension.
#:
#: Measured on the corpus (68 parts): diagonal/12 alone gave a seed bigger than
#: the wall thickness on 8 of them -- 10.675 mm on a 10 mm plate, 9.354 on a
#: 10 mm plate right next to it.  A seed larger than the wall puts ONE element
#: through the thickness, and one linear tetrahedron cannot represent a bending
#: gradient across a wall: the number is not "coarse", it is meaningless.  At
#: half the thickness every wall gets at least two elements.
SEED_THIN_FRACTION = 0.5

#: Total wall clock for one part: import + mesh + solve + read.  A part that
#: exceeds it stops with rc 9 and the last .sta line, rather than hanging the
#: batch.  `CAE_AGENT_SOLVE_TIMEOUT` (seconds) overrides.
DEFAULT_TIMEOUT_S = 900.0

#: How far the MESHED volume may differ from the imported CAD volume.
#:
#: On a POLYHEDRAL part a free tet mesh reproduces the volume exactly (the
#: 40x20x10 box: 8000.0000 mm3, zero negative tets).  On a CURVED one it must
#: come out SMALLER, because the mesh chords the surface: for a cylinder
#: approximated by n facets the loss is 1 - (n/2*pi)*sin(2*pi/n) -- 2.550% at
#: 16 facets, 6.451% at 10, 17.3% at 6.  Measured on a real r=15 h=60 cylinder
#: at seed 6.124 mm: 2.550% to three decimals, i.e. exactly 16 facets.
#:
#: So the bound is ONE-SIDED, with very different room on each side: a mesh may
#: come out up to 25% smaller (chording) but not much bigger.
#:
#: "Not much bigger" is not zero.  Measured on the corpus: a part with fillets
#: came out +0.515%, because the mesher projects nodes onto the surface with a
#: tolerance and some land outside the geometry the CAD volume was computed
#: from.  5% is above every overshoot measured and far below what a real fault
#: produces -- a doubled element set reads about +100%, and a wrong-scale part
#: reads a factor rather than a percent.
VOLUME_SHRINK_TOL_PCT = 25.0

#: How much BIGGER than the imported solid the meshed volume may be.
VOLUME_GROW_TOL_PCT = 5.0

#: How far the reaction the solver reports may differ from pressure x meshed
#: loaded area.  This is an identity of the FE equations, not an approximation:
#: measured 2026-11-26 at 1e-8 relative on an analytic box and 1e-8 on a real
#: 6552-element part.  Anything above rounding means the pressure did not land
#: where this stage believes it did -- so the tolerance is tight on purpose.
BALANCE_TOL_PCT = 0.5

#: How far above the fixed face the "away from the clamp" stress starts, as a
#: fraction of the part's height.
#:
#: A clamped edge is a stress singularity, so the global max Mises is a
#: function of the mesh seed (measured on an analytic 10 MPa box: 10.99 MPa at
#: 176 elements, 16.35 at 9713).  Skipping a band above the clamp removes the
#: WORST of that, not all of it: measured on the same box at five densities the
#: away-from-clamp max still climbs 10.90 -> 13.87 MPa (+27%) from 639 to 9713
#: elements, because a 10% band is far thinner than the decay length of the
#: singularity.  So this is a REPORTING AID, recorded next to the global max,
#: and it is never a seed-independent strength number.  Do not quote it as one.
AWAY_BAND = 0.10

#: Poll interval for the .sta file.  The solve runs inside Abaqus' own process;
#: this process only reads a file, so polling costs nothing and never touches
#: the bridge (a bridge call during a solve freezes the CAE window -- measured
#: twice, see cae_agent.py's note on read_run_file).
POLL_S = 2.0

#: How long a call will wait for a solver THIS PROCESS left running in an
#: earlier call (see ``_UNFINISHED``) before giving up on the kernel.
#:
#: Two minutes: the slowest good part in the corpus took 21.8 s, so a lock that
#: outlives this is not "still solving", it is wedged.  Bounded on purpose -- a
#: wait tied to the part's own budget would make every following part burn
#: ~870 s on a solver that will never finish, turning one stuck job into an
#: hours-long batch.  A wedged solver is a fact about the shared KERNEL, so the
#: refusal says that and the batch stops instead of piling up.
UNFINISHED_WAIT_S = 120.0

#: How long the watch ignores the driver .log after submit.  The driver needs a
#: few seconds to write its first lines, and a log that does not exist yet must
#: not be read as a dead job (measured: the fastest good part in the corpus
#: wrote .sta 18.4 s after submit).
LOG_GRACE_S = 20.0

#: Seed multiplier between study levels.  A ratio of 0.75 in the seed gives a
#: measured element ratio near (1/0.75)**3 = 2.37 on a volumetric part, which is
#: inside the judge's r_tol of 10% once both ratios are taken from MEASURED
#: element counts (it computes h = N**(-1/3), never the nominal seed).
STUDY_RATIO = 0.75

#: Element caps per family for a study's FINEST level.  A C3D10 or C3D20R mesh
#: carries 3-5x the nodes of the first-order mesh at the same element count, so
#: the cap is about degrees of freedom, not elements.  Measured 2026-12-03: at
#: the stage's own seed the corpus's two heaviest parts mesh to 44 952 and
#: 89 327 elements in every family, i.e. a three-level ladder from there would
#: reach ~500k -- over every cap here, which is exactly why the projection is
#: checked before meshing.
STUDY_CAP = {"C3D4": 300000, "C3D10": 150000, "C3D8R": 300000,
             "C3D20R": 100000}

RC_OK = 0
RC_REFUSED = 8        # a gate said no (not one cell, wrong element type, ...)
RC_TIMEOUT = 9        # the budget ran out
RC_ENV = 7            # the bridge/session died -- says nothing about the part


# --------------------------------------------------------------------------
# pure helpers -- unit-tested offline, no Abaqus anywhere near them
# --------------------------------------------------------------------------
def _code_version():
    """A short fingerprint of the source file this process imported.

    Recorded in every evidence file so a sweep can be attributed to a version.
    Measured need 2026-11-26: a sweep kept running on the module it imported
    while the file was edited underneath it, and neither the log nor the
    evidence could say which code produced which number.  Reading its own
    source once at import costs nothing and cannot go stale.
    """
    try:
        blob = Path(__file__).read_bytes()
    except OSError:
        return None
    return {"sha256": hashlib.sha256(blob).hexdigest()[:16],
            "bytes": len(blob),
            "dependencies": {name: hashlib.sha256(Path(__file__).with_name(name).read_bytes()).hexdigest()[:16]
                             for name in ("force_regions.py", "simulation_spec.py", "step_handover.py")}}


#: The version executing right now -- see `_code_version`.
CODE_VERSION = _code_version()


def modelled_volume(step_path):
    """The volume the MODELLING stage recorded for this part, or None.

    The modelling loop writes its own measurement into
    ``<session>/session.json`` (``last_measured.volume_mm3``).  Reading it
    turns "the importer disagrees with my arithmetic" into "the importer
    disagrees with the number SolidWorks recorded", which is the difference
    between a guess and evidence.  Optional: any failure returns None and
    the caller says less rather than something wrong.

    Stdlib only -- this module must stay importable without the rest of the
    repo (see the note at the top of the file).
    """
    try:
        cand = Path(step_path).parent / "session.json"
        if not cand.is_file():
            return None
        doc = json.loads(cand.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    measured = (doc or {}).get("last_measured") or {}
    vol = measured.get("volume_mm3")
    try:
        v = float(vol)
    except (TypeError, ValueError):
        return None
    return v if v > 0.0 else None

def step_solid_forms(path) -> dict:
    """How many solids a STEP declares, and in which form.  Stdlib only.

    A STEP writes a plain solid as ``MANIFOLD_SOLID_BREP`` and a solid with
    sealed internal voids as ``BREP_WITH_VOIDS`` -- one entity either way.
    Measured 2026-11-26: three parts in the corpus are the voided form, and
    Abaqus' importer splits each into one cell per CLOSED_SHELL (outer body
    plus one per bore).  Counting the entities is the only way to tell that
    apart from a STEP that really holds several separate bodies, and it does
    not need Abaqus at all.

    ``latin-1`` on purpose: the header carries a timestamp and a local path,
    and decoding as the machine's code page has raised on 0xaa before (the
    same reason cad_stage.step_counts uses it).
    """
    out = {"manifold": 0, "voided": 0, "solids": 0, "closed_shell": 0}
    try:
        text = Path(path).read_bytes().decode("latin-1")
    except OSError:
        return out
    out["manifold"] = text.count("MANIFOLD_SOLID_BREP")
    out["voided"] = text.count("BREP_WITH_VOIDS")
    out["solids"] = out["manifold"] + out["voided"]
    out["closed_shell"] = text.count("CLOSED_SHELL")
    return out


def explain_cells(per_cell, forms=None, modelled_mm3=None) -> str:
    """'' when the import is one cell, else WHY the importer produced more.

    A COUNT IS NOT A DIAGNOSIS.  Measured 2026-11-26 on every "N cells"
    refusal this stage had produced: each STEP declared ONE solid with sealed
    internal voids (``BREP_WITH_VOIDS=1``), Abaqus' importer split it into one
    cell per closed shell, and the small cells' volumes were AIR -- four
    bores of 286720 mm3 inside an outer shell of 6582952 mm3, whose
    difference (5436072.213) is exactly the volume SolidWorks recorded.
    Meshing all five cells adds that air as material: measured 19421
    elements and 7.73e6 mm3 for a 5.44e6 mm3 part, +42%.

    So the refusal stands, but the reason has to be the importer's, not the
    modelling stage's.  ``forms`` is ``step_solid_forms`` of the same file;
    without it the reason quotes the cell volumes and says so.

    WHAT NOT TO DO: deleting the small cells looks like the fix and is not.
    Measured: ``RemoveCells(cellList=[cell, ...])`` runs and leaves one cell,
    but its volume is the OUTER one (6582952, not 5436072) -- the bores are
    filled in, so the result is a solid block.
    """
    cells = list(per_cell or [])
    if len(cells) <= 1:
        return ""
    vals = [c for c in cells if isinstance(c, (int, float))]
    if len(vals) != len(cells):
        return ("the import came back as %d cells and %d of them have no "
                "measurable volume (%r)"
                % (len(cells), len(cells) - len(vals), cells))
    big = max(vals)
    rest = sum(vals) - big
    if big <= 0.0:
        return ("the import came back as %d cells, none of them positive "
                "(%r)" % (len(cells), cells))
    n_void = len(cells) - 1
    forms = forms or {}
    # The DECLARED form is the evidence: one voided solid and no plain ones.
    # The closed-shell count is quoted but NOT compared against the cell
    # count -- measured 2026-11-26, cf4acb declares 9 closed shells and
    # imports as 5 cells, so requiring the two to match silently fell
    # through to the generic message and lost the diagnosis.
    if forms.get("voided") == 1 and forms.get("manifold", 0) == 0:
        # The arithmetic that settles it: outer minus voids, against the volume
        # the modelling loop recorded for the same part.  Measured 2026-11-26
        # on the three voided STEPs in the corpus -- one agrees to 0.000000,
        # one to 0.002%, and one is 76% off, i.e. that STEP does not describe
        # the part SolidWorks measured.
        shell = ("the STEP is ONE solid with joined internal voids "
                 "(BREP_WITH_VOIDS=1, %s closed shells).  Abaqus 2020's "
                 "importer splits it into an outer body of %.3f mm3 plus the "
                 "%d internal void(s) as SOLID cells of %.3f mm3, so a mesh of "
                 "the part would add that air as material (measured: +42%% on a "
                 "5.44e6 mm3 part).  outer minus voids = %.3f mm3.  "
                 "NO ROUTE OUT OF THIS EXISTS IN THIS BUILD -- measured "
                 "2026-12-03, five of them: combine=True and combine=False both "
                 "give the same 5 cells; bodyNum=2..6 is refused ('only one "
                 "body'); RemoveCells(voids) leaves 1 cell at the OUTER volume "
                 "(the bore is filled, not kept); splitting both halves and "
                 "InstanceFromBooleanCut runs but subtracts nothing (the "
                 "result equals the outer body to the last digit, because the "
                 "void part carries the outer's topology -- 48 faces / 120 "
                 "edges / 80 vertices, i.e. it is the outer skin); openAcis on "
                 "the same part's .sat gives the same 5 cells, and "
                 "openSolidworks is not present in this build"
                 % (forms.get("closed_shell"), big, n_void, rest, big - rest))
        if modelled_mm3:
            try:
                mod = float(modelled_mm3)
            except (TypeError, ValueError):
                mod = None
            if mod:
                rel = abs((big - rest) - mod) / mod * 100.0
                if rel < 0.01:
                    shell += (" -- the volume SolidWorks recorded, so the small "
                              "cells are AIR and meshing them would add material "
                              "the part does not have (measured: 19421 elements "
                              "and 7.73e6 mm3 for a 5.44e6 mm3 part, +42%).  "
                              "Refused: an importer limitation, not a modelling "
                              "error")
                else:
                    shell += (" -- but the modelling loop recorded %.3f mm3 for "
                              "this part, %.3f%% away.  So this STEP is not the "
                              "part SolidWorks measured, and neither the split "
                              "nor the export can be trusted"
                              % (mod, rel))
        else:
            shell += (".  A void is AIR, so meshing all of them would add "
                      "material the part does not have.  Refused: this looks "
                      "like an importer limitation, but there is no modelling "
                      "record to confirm the volume against")
        return shell
    if forms.get("solids", 0) > 1:
        return ("the STEP declares %d separate solids (MANIFOLD_SOLID_BREP="
                "%d, BREP_WITH_VOIDS=%d) and imports as %d cells with "
                "volumes %s mm3: the modelling stage must hand over ONE "
                "merged solid"
                % (forms["solids"], forms.get("manifold", 0),
                   forms.get("voided", 0), len(cells),
                   ', '.join('%.3f' % v for v in vals)))
    return ("the import came back as %d cells (volumes %s mm3) from a STEP "
            "that declares %d solid(s): the big cell minus the rest is %.3f "
            "mm3.  A single merged solid was expected"
            % (len(cells), ', '.join('%.3f' % v for v in vals),
               forms.get("solids", 0), big - rest))

def seed_from_bbox(bbox, override=None) -> float:
    """Mesh seed size (mm) from a bounding box, with the documented floor.

    ``bbox`` is ``[xmin, ymin, zmin, xmax, ymax, zmax]`` in mm -- the same flat
    six-number shape the modelling loop already measures, so a caller never has
    to convert.

    Two bounds, both from measurements rather than taste:
      * diagonal/12 sets the overall density (a few thousand elements on every
        part this loop has produced);
      * the THINNEST BOUNDING-BOX EXTENT/2 stops a plate from getting one
        element through its wall (measured: 8 of 68 parts had a seed larger
        than their thickness with the diagonal rule alone).

    IT IS A BOUNDING BOX, NOT A WALL THICKNESS, and the difference is real.
    On a solid part the thinnest extent IS the wall, so the rule works.  On a
    hollow one it is an OUTER dimension and the cap never binds: measured on
    3d6101, a 3 mm skin tube in a 924x924x500 box, the seed came out 116.59 mm
    (cap 250 mm) and the mesh put the 3 mm wall into ONE layer of elements,
    with 75% of elements failing Abaqus' own shape checks and no mid-wall node
    at all; the same part at seed 40 mm reported 1057.81 MPa against 1773.02.
    There is no wall-thickness query anywhere in this stage.  A caller who
    cares passes `opts["seed_mm"]`.
    A degenerate box (a sketch, a zero-thickness sheet) would otherwise ask for
    a zero seed and make Abaqus refuse the whole mesh, hence the floor.
    """
    if override is not None:
        return max(float(override), SEED_MIN_MM)
    try:
        lo = [float(bbox[0]), float(bbox[1]), float(bbox[2])]
        hi = [float(bbox[3]), float(bbox[4]), float(bbox[5])]
    except (TypeError, ValueError, IndexError):
        return 1.0
    dims = [hi[i] - lo[i] for i in range(3)]
    diag = sum(d * d for d in dims) ** 0.5
    if diag <= 0:
        # A degenerate box (a sketch, a zero-thickness sheet) has no scale to
        # divide.  The floor is the only number with a meaning here.
        return SEED_MIN_MM
    seed = diag / SEED_DIVISOR
    thin = min(abs(d) for d in dims)
    if thin > 0.0:
        seed = min(seed, thin * SEED_THIN_FRACTION)
    return max(seed, SEED_MIN_MM)


def wall_resolution(seed_mm, thickness_mm):
    """(ratio, note): how many elements fit through the thinnest wall.

    ``thickness_mm`` is 2V/A -- exact on a plate, and an ESTIMATE everywhere
    else (a 40x20x10 block reads 5.7 mm against its 10 mm side, because the
    same formula divides by the area of every face, not just the thinnest one).
    It is still the only wall measure this build offers cheaply.

    A linear tetrahedron cannot carry a gradient across its own edge, so a wall
    with fewer than two elements through it has no bending information: the
    stress there is a number about the mesh, not about the part.

    Measured 2026-12-03 over the corpus: the seed exceeds 2 x this estimate on
    26 of 64 solved parts, by up to 50x.  Refining them honestly is not
    affordable (10^5-10^8 elements), so this is RECORDED, and the caller is told
    -- not silently "fixed", and not turned into a refusal that would throw away
    a pipeline proof over an accuracy question.

    Returns ``(ratio, note)``; ``ratio`` is seed / thickness, and is meant to be
    RECORDED for every part.  The NOTE fires only when ratio > 1, i.e. when the
    seed is wider than the wall: below that the wall is still spanned by at
    least one element (coarse, and the linear tet can carry a gradient across
    it), above it the mesh cannot reliably put a node on both faces and the
    stress there stops being about the part.  Measured on the corpus: ratio
    above 1 on 30 of 64 parts, above 2 on 26 -- flagging every ratio above 0.5
    would put a warning on 61 of 64 and be read as noise.
    """
    try:
        seed = float(seed_mm)
        t = float(thickness_mm)
    except (TypeError, ValueError):
        return None, "no seed / thickness to compare"
    if not (t > 0.0) or not (seed > 0.0):
        return None, "the wall estimate is not positive (%r mm)" % (thickness_mm,)
    ratio = seed / t
    if ratio <= 1.0:
        return ratio, ""
    return ratio, ("the seed is %.2f mm against an estimated %.2f mm wall "
                   "(2V/A), i.e. under one element through it: the mesh cannot "
                   "put a node on both faces of the wall, so this stress is a "
                   "mesh-resolution artefact there.  Pass opts['seed_mm'] with "
                   "a smaller seed for a wall-resolved answer.  Measured cost "
                   "of doing so on the six worst parts of the corpus: 10^5-10^8 "
                   "elements, which is why this is recorded rather than fixed "
                   "by default" % (seed, t))


def bc_planes(bbox, tol_mm=None, fixed_face="zmin") -> dict:
    """The two Z slabs the fixed convention picks, as getByBoundingBox args.

    Returns ``{"zmin", "zmax", "eps"}``; ``eps`` is a fraction of the part's Z
    extent, never smaller than 1e-6 mm, because a zero-thickness slab selects
    nothing (`getByBoundingBox` compares with a tolerance, not a plane).
    """
    try:
        axis = "xyz".index(fixed_face[0])
        sign = 1 if fixed_face.endswith("min") else -1
        z0, z1 = sign * float(bbox[axis]), sign * float(bbox[axis + 3])
    except (TypeError, ValueError, IndexError):
        z0, z1 = 0.0, 1.0
    if z1 < z0:
        z0, z1 = z1, z0
    span = z1 - z0
    if tol_mm is None:
        tol_mm = max(span * 0.01, 1e-6)
    return {"zmin": z0, "zmax": z1, "eps": float(tol_mm)}


def check_elements(report, expect=None) -> str:
    """'' when the mesh is all first-order tets, else the reason it is refused.

    The user asked for C3D4 specifically.  A mesh that came back C3D10 (or a
    hex block, or nothing) is a different analysis, and a pipeline check that
    accepted it would be reporting the wrong experiment as a pass.

    THE TYPE IS READ OFF THE MESH, NOT OFF THE REQUEST.  The first version
    reported ``str(ElemType.elemCode)`` -- the code that was ASKED for -- so
    that check could never fail.  Measured 2026-11-26: walking ``part.elements``
    and counting ``elem.type`` gives the truth (1164/1164 C3D4 on a box,
    9305/9305 on a real part), and that count is what ``elem_types`` carries
    now.  ``elem_type`` (the request) is still accepted for older callers.
    """
    want = str(expect or ELEM_TYPE).strip().upper()
    if not isinstance(report, dict):
        return "the mesh step returned no report"
    n_el = report.get("elements")
    n_nd = report.get("nodes")
    if not n_el or int(n_el) <= 0:
        return "the mesh has no elements (generateMesh produced nothing)"
    if not n_nd or int(n_nd) <= 0:
        return "the mesh has no nodes"
    # A HEX request that produced no hex at all is refused with the composition
    # that WAS produced.  Measured 2026-12-03: on both imported STEPs this build
    # refuses the sweep outright ("部分区域无法被扫掠/旋转"), and on a sketched
    # box it fills completely -- so a mixed mesh here means the geometry, not
    # our request, and the number to hand back is the histogram.
    if want in HEX_FAMILIES:
        types = report.get("elem_types") or {}
        hexel = 0
        for k, v in types.items():
            ks = str(k).upper()
            if ks.startswith("C3D8") or ks.startswith("C3D20"):
                try:
                    hexel += int(v)
                except (TypeError, ValueError):
                    pass
        frac = (hexel / float(n_el)) if n_el else 0.0
        if frac < 1.0:
            return ("a %s mesh was requested and only %.1f%% of the elements "
                    "are hex (%s): SWEEP with no partition could not fill this "
                    "geometry -- measured 2026-12-03, both imported STEPs in "
                    "the corpus are refused at setMeshControls with 'some "
                    "regions cannot be swept/revolved'.  Use C3D10 for this "
                    "part, or partition it first (PartitionCellByPlaneNormal "
                    "does not exist on this build)"
                    % (want, frac * 100.0,
                       ", ".join("%s x%s" % (k, v)
                                 for k, v in sorted(types.items())) or "none"))
    # The MEASURED types win when the report carries them: `elem_type` is the
    # code that was REQUESTED, and a gate that reads only that can never fail
    # (its first version had exactly this hole).
    counts = report.get("elem_types")
    if isinstance(counts, dict) and counts:
        others = {str(k): v for k, v in counts.items() if str(k) != want}
        if others:
            return ("the mesh holds %s: this run asked for %s and nothing else"
                    % (", ".join("%s x%s" % (k, v)
                                 for k, v in sorted(others.items())), want))
        total = 0
        for v in counts.values():
            try:
                total += int(v)
            except (TypeError, ValueError):
                return "the element count is not a number: %r" % (counts,)
        if total != int(n_el):
            return ("the mesh report disagrees with itself: %d counted, %d "
                    "reported" % (total, int(n_el)))
    else:
        etype = str(report.get("elem_type") or "")
        if etype != want:
            return ("the mesh is %s, not the %s this run asked for"
                    % (etype or "?", want))
    need = FAMILIES.get(want, {}).get("corners", 4)
    if int(n_nd) < need:
        return ("a %d-node mesh cannot hold one %s element (needs %d nodes)"
                % (int(n_nd), want, need))
    return ""


def check_volume(cad_mm3, mesh_mm3) -> str:
    """'' when the meshed volume is plausible for the imported solid, else why.

    This catches the failure nothing else in the stage can see: a mesh that
    covers only part of the solid (or a fraction of its volume at the wrong
    scale).  That job still solves, still reports a stress, and that stress
    describes a different part.

    It is NOT a precision check, because a free tet mesh cannot reproduce a
    curved surface: it is inscribed, so it always comes out smaller, and the
    size of that loss is set by the facet count (measured on a real cylinder:
    -2.550%, which is exactly 1 - (16/2pi)sin(2pi/16)).  Measured the other
    way, on a filleted part: +0.515%, because the mesher projects nodes onto
    the surface with a tolerance and a few land outside the CAD volume.

    Hence two very different limits, and the asymmetry is the point.
    """
    try:
        cad = float(cad_mm3)
        mesh = float(mesh_mm3)
    except (TypeError, ValueError):
        return "the volume comparison has no numbers: %r / %r" % (cad_mm3,
                                                                 mesh_mm3)
    if not math.isfinite(cad) or not math.isfinite(mesh) or not (cad > 0.0) or not (mesh > 0.0):
        return "the imported volume is %r, so no ratio can be formed" % (cad,)
    err = (mesh - cad) / cad * 100.0
    # Two-sided with different widths -- see the docstring for the measurements
    # behind each.  The wide side (shrink) is chording; the narrow side (grow)
    # is the mesher's projection tolerance.
    if err > VOLUME_GROW_TOL_PCT:
        return ("the meshed volume is %.4f mm3, MORE than the %.4f imported "
                "(+%.3f%%, limit %.1f%%): the wrong geometry, a unit error, or "
                "elements counted twice" % (mesh, cad, err, VOLUME_GROW_TOL_PCT))
    if -err > VOLUME_SHRINK_TOL_PCT:
        return ("the meshed volume is %.4f mm3 against %.4f imported (%.3f%%): "
                "the mesh does not cover the solid"
                % (mesh, cad, err))
    return ""


def check_balance(rf_z, pressure_mpa, area_mm2) -> str:
    """'' when reaction == pressure x meshed loaded area, else the reason.

    This is an identity, not an approximation: it is what the FE equations
    enforce for a pressure load (measured at 1e-8 relative on an analytic box
    and on a real 6552-element part).  So the tolerance is tight, and failing
    it means the pressure landed somewhere other than the surface this stage
    believes it loaded -- the one error a stress number cannot reveal.

    IT ALSO ENFORCES THAT THE LOADED FACE IS FLAT, without being written for
    that.  The area here is summed only over mesh triangles whose three nodes
    all sit exactly on the loaded plane, while the pressure goes onto every
    face the Z slab selected -- including a face that only *overlaps* the slab
    because it is tilted.  A tilted loaded face would therefore show up as
    "reaction larger than pressure x area".  On all 68 parts the selected face
    is planar, so this never fires; it is a property of the gate, not of the
    corpus, and worth knowing when reading a failure.
    """
    try:
        rf = abs(float(rf_z))
        p = float(pressure_mpa)
        area = float(area_mm2)
    except (TypeError, ValueError):
        return "the balance check has no numbers: %r / %r / %r" % (
            rf_z, pressure_mpa, area_mm2)
    if not all(math.isfinite(v) for v in (rf, p, area)) or not (p > 0.0) or not (area > 0.0):
        return ("nothing to balance (pressure %r MPa, loaded area %r mm2)"
                % (pressure_mpa, area_mm2))
    want = p * area
    if not math.isfinite(want) or want <= 0:
        return "invalid expected force"
    err = abs(rf - want) / want * 100.0
    if err > BALANCE_TOL_PCT:
        return ("the reaction is %.3f N but pressure x loaded area is %.3f N "
                "(%.3f%%): the load did not land on the selected surface"
                % (rf, want, err))
    return ""


def area_ratio(cad_area_mm2, mesh_area_mm2):
    """(ratio, note) for the loaded face: meshed area / CAD area.

    Measured 2026-11-26 on a part with a 800x800x300 bounding box: the CAD face
    whose vertices all lie on the loaded plane is 14627 mm2, but the mesh's
    triangles on that plane sum to 18412 mm2 (+25.9%).  The extra area is the
    TOP EDGE of the sloped faces around the top -- a coarse mesh puts whole
    triangles there, so the pressure is integrated over more than the flat top.
    At seed 40 mm the same part came to +4.0%, and the stress moved by 0.7%.

    So this is a RESOLUTION measure, not an error: the balance gate (RF == P x
    meshed area) is an identity and cannot see it.  It is recorded, not raised
    to a refusal -- what ratio is acceptable is a question about the accuracy a
    caller wants, and this stage is a pipeline proof, not a strength claim.
    """
    try:
        cad = float(cad_area_mm2)
        mesh = float(mesh_area_mm2)
    except (TypeError, ValueError):
        return None, "no area to compare (%r / %r)" % (cad_area_mm2,
                                                       mesh_area_mm2)
    if not (cad > 0.0) or not (mesh > 0.0):
        return None, "one of the areas is not positive (%r / %r)" % (cad, mesh)
    ratio = mesh / cad
    if ratio > 1.10:
        return ratio, ("the meshed loaded area is %.1f%% larger than the CAD "
                       "face: the mesh has not resolved the top, so the "
                       "pressure is spread over the edges of the faces beside "
                       "it" % ((ratio - 1.0) * 100.0))
    if ratio < 0.90:
        return ratio, ("the meshed loaded area is %.1f%% smaller than the CAD "
                       "face (chording)" % ((1.0 - ratio) * 100.0))
    return ratio, ""


def small_strain(max_u_mm, diag_mm):
    """(ratio, note): is the linear analysis even valid for this displacement?

    nlgeom=OFF, so the geometry never updates.  That is a fine approximation
    while the displacement is a small fraction of the part, and meaningless
    past that.  Measured 2026-11-26: 63 of 64 parts sit at 0.003-0.08% of their
    bbox diagonal; one sits at 1.776%, and on that one a finer mesh took the
    displacement from 9.0 mm to 15.7 mm -- i.e. the answer is not converging,
    which is what a linear solution does when the real response is a mechanism.

    Recorded, not refused: the same reason as area_ratio.  Recorded so that a
    number this far out carries the flag with it.
    """
    try:
        u = abs(float(max_u_mm))
        diag = float(diag_mm)
    except (TypeError, ValueError):
        return None, "no displacement / size to compare"
    if not (diag > 0.0):
        return None, "the part has no size"
    ratio = u / diag
    if ratio > 0.01:
        return ratio, ("max |U| is %.3f%% of the part's diagonal: at that size "
                       "a LINEAR analysis (nlgeom=OFF) is not a valid "
                       "approximation" % (ratio * 100.0))
    return ratio, ""


def fallback_reason(bc) -> str:
    """'' if the BC chunk applied a real load, else why it could not.

    The fallback exists so a shape with no planar extreme face still produces
    evidence instead of a traceback.  It is NOT a result: the whole part is
    fixed and nothing is pressed, so the stress field is a field of zero.  A
    page that prints "max Mises 0.000 MPa" for a part someone asked to load is
    worse than one that says why it could not, so this returns a refusal.
    """
    if not isinstance(bc, dict):
        return "the bc step returned no report"
    if not bc.get("bc_fallback"):
        return ""
    note = str(bc.get("note") or "").strip()
    return note or ("no planar extreme face to load (bottom faces=%r, top "
                    "faces=%r)" % (bc.get("bottom_faces"), bc.get("top_faces")))


def parse_result(raw) -> dict:
    """The numbers the report quotes, or None where they are missing.

    Never invents a value: a missing or non-finite number comes back None so
    the report says "not measured" instead of quoting a zero.  Measured-cost
    note: an ODB with a failed step has no frame, and a naive `.data[0]` on it
    raises inside the kernel, which the bridge reports as a socket error.
    """
    out = {"max_mises_mpa": None, "max_u_mm": None,
           "max_mises_away_mpa": None, "elements": None, "nodes": None,
           "rf_z_sum_n": None, "loaded_area_mesh_mm2": None,
           "mesh_volume_mm3": None,
           "status": None, "elem_types": None}
    if not isinstance(raw, dict):
        return out
    for key, src in (("max_mises_mpa", "max_mises_mpa"),
                     ("max_u_mm", "max_u_mm"),
                     ("max_mises_away_mpa", "max_mises_away_mpa"),
                     ("elements", "elements"),
                     ("nodes", "nodes"),
                     ("rf_z_sum_n", "rf_z_sum_n"),
                     ("reaction_projected_n", "reaction_projected_n"),
                     ("loaded_area_mesh_mm2", "loaded_area_mesh_mm2"),
                     ("mesh_volume_mm3", "mesh_volume_mm3")):
        val = raw.get(src)
        try:
            f = float(val)
        except (TypeError, ValueError):
            continue
        if f != f or f in (float("inf"), float("-inf")):     # NaN / inf
            continue
        out[key] = f
    rf = raw.get('reaction_vector_n')
    if isinstance(rf,(list,tuple)) and len(rf)==3:
        try:
            vals = [float(v) for v in rf]
            if all(math.isfinite(v) for v in vals):
                out['reaction_vector_n'] = vals
        except (ValueError,TypeError,OverflowError):
            pass
    counts = raw.get("elem_types")
    if isinstance(counts, dict):
        out["elem_types"] = {str(k): counts[k] for k in counts}
    if raw.get("reaction_axis") in ("x", "y", "z"):
        out["reaction_axis"] = raw["reaction_axis"]
        out["reaction_sign"] = raw.get("reaction_sign")
        if out.get("reaction_projected_n") is None:
            out["reaction_projected_n"] = out["rf_z_sum_n"]
    if raw.get("status"):
        out["status"] = str(raw["status"])
    return out


def sta_verdict(text) -> str:
    """One of 'completed' / 'aborted' / 'error' / 'running', from .sta text.

    The solver's own record is the only trustworthy statement about the solve;
    the agent's own status field is not evidence about Abaqus.  Order matters:
    a log that says COMPLETED and then ERROR is neither.
    """
    up = str(text or "").upper()
    if "HAS COMPLETED SUCCESSFULLY" in up:
        return "completed"
    if "HAS BEEN ABORTED" in up or "HAS BEEN TERMINATED" in up \
            or "ANALYSIS ABORTED" in up:
        return "aborted"
    if "***ERROR" in up or "ERROR IN " in up or "TOO MANY ATTEMPTS" in up:
        return "error"
    return "running"


def odb_settled(path, previous_size, lock_path=None):
    """(settled, size) for the ODB the solver is still writing.

    The .sta gets its "COMPLETED SUCCESSFULLY" line before the ODB is flushed
    and closed, so reading the ODB the moment .sta says done opens a file that
    is still being written -- measured 2026-11-26: `openOdb` answered
    "database file is corrupted" for a job whose .sta said COMPLETED and whose
    ODB was 989 KB and still growing.  Settled means: the size stopped changing
    between two polls and the .lck file (Abaqus' own "this job is running"
    marker) is gone.
    """
    try:
        size = Path(path).stat().st_size
    except OSError:
        return False, None
    if size <= 0 or size != previous_size:
        return False, size
    if lock_path is not None:
        try:
            if Path(lock_path).exists():
                return False, size
        except OSError:
            pass
    return True, size


def read_tail(path, max_lines=20) -> str:
    """The last N lines of a text file, or '' -- never raises (used on .sta)."""
    try:
        with open(str(path), "r", encoding="utf-8", errors="replace") as fh:
            lines = fh.readlines()
    except OSError:
        return ""
    return "".join(lines[-int(max_lines):])


#: Lines the Abaqus DRIVER writes when a job is finished and finished badly.
#:
#: Measured 2026-11-26 on the four runs of _solve_sweep3 that burned their whole
#: 900 s budget (169cca, d4c2a6, 40c0bb, bb1f1f): every one of them had no .sta
#: at all -- Abaqus only creates .sta once the first increment is written, so a
#: crash in the input processor, the licence check, the SIM database or
#: standard.exe's start-up leaves NO progress file -- and every one of them had
#: a fatal line in .log/.msg written ~15 minutes before this stage gave up.
#: Without these markers "died before it started" and "slow solve" look
#: identical, and the refusal says "still running at the deadline", which is
#: about the one thing that was definitely not true.
LOG_FATAL_MARKERS = (
    "ABAQUS/ANALYSIS EXITED WITH ERRORS",
    "ABAQUS ERROR:",
    "FORRTL: SEVERE",
    "DRIVEREXCEPTIONS.",
    "THE PROGRAM HAS DISCOVERED",
    "SIM DATABASE FILE CANNOT BE OPENED",
    "***ERROR",
)

#: Lines that mean the driver has started a FRESH attempt.
#:
#: Needed because the lock-file fatal is RETRYABLE: 065ead's .log reads
#: "Abaqus Error: Detected lock file S065ead.lck" then "Abaqus/Analysis exited
#: with errors", and then a new "Begin Abaqus/Standard Analysis" that COMPLETES
#: 18 s later.  A job in the middle of that retry has a fatal as its last
#: terminal line and is very much alive, so an attempt that started AFTER the
#: last fatal has to win.  Measured 2026-11-26: 24 of the corpus's rc 0 runs
#: carry the lock-file line.
LOG_ATTEMPT_MARKERS = (
    "BEGIN ABAQUS/STANDARD ANALYSIS",
    "END ANALYSIS INPUT FILE PROCESSOR",
    "RUN STANDARD.EXE",
)


def log_verdict(text, stable=False) -> str:
    """'unknown' / 'dying' / 'dead' -- did the driver log end in a fatal?

    'unknown' is the answer for a log with no fatal line, and for one whose
    fatal was followed by either a completion or the start of a FRESH ATTEMPT
    (see LOG_ATTEMPT_MARKERS).  Measured on 065ead, whose .log opens with

        Abaqus Error: Detected lock file S065ead.lck ...

    then logs "Abaqus/Analysis exited with errors", then retries -- a new
    "Begin Abaqus/Standard Analysis" -- and completes 18 s after submit.  So
    the LAST terminal marker in the file decides; an earlier fatal that Abaqus
    retried past is not evidence of death, and treating it as such would refuse
    a part that solved.

    'dying' vs 'dead' is the caller's stability test: the driver writes its
    fatal line and then runs its own wrap-up, so the caller waits for the log
    to stop changing before believing it.
    """
    up = str(text or "").upper()
    if not up.strip():
        return "unknown"
    last_fatal = -1
    for marker in LOG_FATAL_MARKERS:
        i = up.rfind(marker)
        if i > last_fatal:
            last_fatal = i
    if last_fatal < 0:
        return "unknown"
    if up.rfind(" COMPLETED") > last_fatal:
        return "unknown"
    for marker in LOG_ATTEMPT_MARKERS:
        if up.rfind(marker) > last_fatal:
            return "unknown"           # a fresh attempt began after the fatal
    return "dead" if stable else "dying"


def clear_products(work, job) -> list:
    """Delete this stage's own job products from ``work`` before submitting.

    Measured 2026-11-26: nothing ever removed them and the work dir is created
    with ``exist_ok``, so a second run of the same part into the same directory
    would read the PREVIOUS run's "COMPLETED" .sta on its first poll and then
    gate on the previous run's ODB.  Re-running an identical STEP hides that
    behind identical numbers; a re-run that aborts would be reported completed
    and return the old part's stress at rc 0.

    Only ``<job>.*`` is touched.  Returns the names removed, so the evidence can
    show what a reused directory actually held.  Never raises: a file the OS
    will not let go (an ODB still open in CAE) is recorded and the submit goes
    ahead -- the .sta freshness check below is the second line of defence.
    """
    work = Path(work)
    removed, failed = [], []
    try:
        names = sorted(p.name for p in work.iterdir() if p.is_file())
    except OSError:
        return []
    for name in names:
        if not name.startswith(str(job) + "."):
            continue
        try:
            (work / name).unlink()
            removed.append(name)
        except OSError as exc:
            failed.append("%s (%s)" % (name, type(exc).__name__))
    return removed + ["!%s" % f for f in failed]


def stale_sta(path, submitted_at) -> bool:
    """True when a .sta predates this call's submit -- i.e. it is not ours.

    Measured 2026-11-26: the work dir is created with ``exist_ok`` and nothing
    removed the previous run's products, so a second run of the same part with
    the same job name would read the old "COMPLETED" line on its FIRST poll,
    before the new analysis had a chance to truncate the file, and then gate on
    the old ODB.  Re-running an identical STEP hides this behind identical
    numbers; a re-run that aborts comes back as rc 0 with the old part's stress.

    ``clear_products`` removes them first; this is the check that catches the
    file the OS would not let go (an ODB still mapped by CAE).
    """
    try:
        return Path(path).stat().st_mtime < float(submitted_at) - 1.0
    except (OSError, TypeError, ValueError):
        return False


#: The kernel's own words for "this geometry cannot be swept".  Measured
#: 2026-12-03 on both imported STEPs in the corpus, raised at setMeshControls.
#: Matched on the RAW bytes because the bridge hands the exception over as a
#: Python 2 str carrying GBK, and re-encoding it for a substring test is the
#: one thing that cannot be done safely here.
_SWEEP_REFUSAL_MARKERS = ("无法被扫掠", "cannot be swept", "can not be swept",
                          "cannot be revolved", "\xb2\xbf\xb7\xd6\xc7\xf8")


def mesh_error_text(family, err):
    """A mesh failure, said in a way a reader can act on.

    For a HEX family the only failure mode measured so far is the sweep refusal,
    and the useful sentence is "this geometry cannot be swept, use C3D10".  For
    everything else the kernel's text is already specific, so it is passed
    through with the family prepended.
    """
    text = str(err or "")
    fam = FAMILIES.get(str(family or "").upper()) or {}
    if fam.get("shape") == "HEX":
        raw = text
        try:
            raw = text.encode("latin-1").decode("gbk", "replace")
        except (UnicodeDecodeError, UnicodeEncodeError, AttributeError):
            pass
        if any(m in text for m in _SWEEP_REFUSAL_MARKERS) or \
                any(m in raw for m in _SWEEP_REFUSAL_MARKERS):
            return ("%s was requested and this geometry cannot be swept: the "
                    "kernel refused at setMeshControls with 'some regions "
                    "cannot be swept/revolved' (%s).  Measured 2026-12-03: "
                    "SWEEP with no partition fills a SKETCHED box completely "
                    "(hex_frac 1.0) and is refused on both imported STEPs in "
                    "the corpus.  Use C3D10 for this part; any partition-based "
                    "route would start from PartitionCellByPlanePointNormal, "
                    "since PartitionCellByPlaneNormal does not exist on this "
                    "build, and no partition has ever been run here"
                    % (family, (raw or text).strip()[:160]))
        return ("%s could not be meshed: %s" % (family, text[:400]))
    # The kernel's text is already specific here; the family is prepended so a
    # refusal in a log cannot be read as if the default family had been used.
    return ("%s: %s" % (family, text)) if family else text


def family_of(name):
    """The family record for ``name``, or raise -- never a silent fallback.

    A typo that quietly became C3D4 would be a run whose evidence says "C3D10"
    in one field and "C3D4" in the mesh, which is the class of defect this
    module exists to prevent.  Callers turn the ValueError into rc 8.
    """
    key = str(name or ELEM_TYPE).strip().upper()
    if key not in FAMILIES:
        raise ValueError(
            "unknown element family %r: this stage runs %s"
            % (name, ", ".join(sorted(FAMILIES))))
    return key, dict(FAMILIES[key])


def plan_opts(opts=None) -> dict:
    """Normalise the caller's options once, so every kernel sees the same ones."""
    o = dict(opts or {})
    fam_key, fam = family_of(o.get("elem_type"))
    try:
        levels = int(o.get("study_levels") or 3)
    except (TypeError, ValueError):
        levels = 3
    seed = o.get("seed_mm")
    if seed is not None:
        seed = number(seed, "seed_mm", 0.5, 1e6)
    extended = any(k in o for k in ("load", "fixed_region", "loaded_region"))
    force = None
    if extended:
        if any(k in o for k in ("pressure_mpa", "fixed_face", "loaded_face")):
            raise ValueError("mixed legacy and explicit load options")
        force = normalize_load(o.get("load"))
        if force['kind'] == 'pressure':
            raise ValueError('use legacy pressure options')
        fixed_region = normalize_region(o.get("fixed_region"))
        loaded_region = normalize_loaded_region(o.get("loaded_region"), force['kind'])
        if fixed_region == loaded_region or o.get('study'):
            raise ValueError('overlapping regions or unsupported force study')
        if not callable(o.get('confirm_regions')):
            raise ValueError('force requires a selection confirmation callback')
    fixed = o.get("fixed_face", "zmin")
    loaded = o.get("loaded_face", "zmax")
    if fixed not in ("xmin", "xmax", "ymin", "ymax", "zmin", "zmax") or loaded != fixed[0] + ("max" if fixed.endswith("min") else "min"):
        raise ValueError("expected opposite global extreme faces")
    result = {
        "seed_mm": seed,
        "pressure_mpa": None if extended else number(o.get("pressure_mpa", 10.0), "pressure_mpa", 1e-12, 1e6),
        "material": normalize_material(o.get("material", MATERIAL)),
        "fixed_face": fixed, "loaded_face": loaded,
        "job_name": str(o.get("job_name") or "Solve"),
        "elem_type": fam_key,
        "family": fam,
        "study": bool(o.get("study")),
        "study_levels": max(2, min(4, levels)),
        "timeout_s": float(o.get("timeout_s")
                           or os.environ.get("CAE_AGENT_SOLVE_TIMEOUT")
                           or DEFAULT_TIMEOUT_S),
    }

    if callable(o.get("confirm_regions")):
        result["confirm_regions"] = o["confirm_regions"]
    if extended:
        result.update(load=force, fixed_region=fixed_region, loaded_region=loaded_region)
    return result


# --------------------------------------------------------------------------
# kernel chunks (pure ASCII -- see `_fill`'s note in workflow.py: one non-ASCII
# byte anywhere in a kernel chunk takes the whole bridge down)
# --------------------------------------------------------------------------
_QUIET = """\
import sys
class _Sink(object):
    def write(self, s):
        return len(s)
    def flush(self):
        pass


def _quiet(fn):
    old_out, old_err = sys.stdout, sys.stderr
    sink = _Sink()
    try:
        sys.stdout = sink
        sys.stderr = sink
        return fn()
    finally:
        sys.stdout, sys.stderr = old_out, old_err

"""

#: import + the three checks that make the import trustworthy.  NO analytic
#: volume comparison -- an arbitrary part has no closed-form volume to compare
#: against, and inventing one would be the exact "right number, wrong reason"
#: failure this project keeps writing post-mortems about.
IMPORT_CODE = _QUIET + r"""\

from abaqus import *
from abaqusConstants import *
import mesh
import regionToolset
import json as _j
import os as _os

# Cleaning up by DELETING every model does not work on this version:
# `del mdb.models['Model-1']` raises KeyError even though the key is
# listed, while deleting a model created in the same session works --
# measured 2026-11-25, runs/probe_del_model.py.  So only OUR OWN model
# is removed, and the default one is left where it is (an extra empty
# model is harmless; a KeyError here kills the whole import).
if @@MODEL_NAME@@ in mdb.models:
    del mdb.models[@@MODEL_NAME@@]
_m = mdb.Model(name=@@MODEL_NAME@@)
_part_name = @@PART_NAME@@
# openStep raises a bare AbaqusException (its text is the localized
# "not a STEP file" message) when the file holds
# no solid at all -- measured 2026-11-26 on a 4 KB export whose body was a
# surface, not a solid.  Naming that is the difference between "the solve
# stage is broken" and "this part has no solid to solve".
try:
    _f = mdb.openStep(@@STEP_PATH@@)
except Exception as _e:
    raise RuntimeError('Abaqus cannot read this STEP (%s: %s) -- the file has '
                       'no solid geometry to mesh' % (type(_e).__name__,
                                                      str(_e)[:120]))
_part = _m.PartFromGeometryFile(name=_part_name, geometryFile=_f,
                                dimensionality=THREE_D,
                                type=DEFORMABLE_BODY, combine=True)
_geo = _part.queryGeometry(printResults=False)
_cells = len(_part.cells)
# Per-cell volumes, measured BEFORE any refusal, so the refusal can quote real
# numbers instead of guessing why the count is what it is.  Measured 2026-11-26
# on a part whose STEP declares one BREP_WITH_VOIDS (a solid with four sealed
# bores): Abaqus' importer split it into 5 cells -- 4 x 286720 mm3 of AIR and
# one 6582952 mm3 outer shell -- and the outer minus the four bores equals the
# volume SolidWorks recorded, to the last digit.  So the cell count here is a
# fact about the IMPORTER, and a message that blamed the modelling stage for it
# was wrong.
_per_cell = []
for _c in _part.cells:
    _ci = int(_c.index)
    try:
        _per_cell.append(round(float(
            _part.getVolume(cells=_part.cells[_ci:_ci + 1])), 3))
    except Exception:
        _per_cell.append(None)
_vol = float(_geo['volume'])
if not _vol > 0.0:
    raise RuntimeError('the imported solid has volume %r' % (_vol,))
_bb = _geo['boundingBox']
_lo, _hi = _bb[0], _bb[1]
_flat = [float(_lo[0]), float(_lo[1]), float(_lo[2]),
         float(_hi[0]), float(_hi[1]), float(_hi[2])]
for _v in _flat:
    if _v != _v or _v in (float('inf'), float('-inf')):
        raise RuntimeError('the imported bounding box is not finite: %r' % (_flat,))
result = {'cells': _cells, 'volume_mm3': _vol, 'bbox_mm': _flat,
                   'per_cell_volumes': _per_cell,
                   'faces': len(_part.faces), 'edges': len(_part.edges),
                   'vertices': len(_part.vertices),
                   'part': _part_name, 'model': @@MODEL_NAME@@,
                   'step': @@STEP_PATH@@}
"""

#: material + section + instance + free tet mesh.  The element type is set
#: BEFORE seeding (the order matters on this version: setElementType after
#: generateMesh leaves the existing elements alone and reports the type the
#: part was ASKED for, which would make the readback a lie).
MESH_CODE = _QUIET + r"""\

from abaqus import *
from abaqusConstants import *
import mesh
import regionToolset
import json as _j

_m = mdb.models[@@MODEL_NAME@@]
_part = _m.parts[@@PART_NAME@@]
_mat_name = @@MAT_NAME@@
_e, _nu, _rho = @@E_MPA@@, @@NU@@, @@RHO@@
if _mat_name in _m.materials:
    del _m.materials[_mat_name]
_mat = _m.Material(name=_mat_name)
_mat.Elastic(table=((_e, _nu),))
_mat.Density(table=((_rho,),))
_sec = 'Sec' + _mat_name
if _sec in _m.sections:
    del _m.sections[_sec]
_m.HomogeneousSolidSection(name=_sec, material=_mat_name, thickness=None)
_part.SectionAssignment(region=(_part.cells,), sectionName=_sec)
_ass = _m.rootAssembly
_inst_name = @@INST_NAME@@
if _inst_name in _ass.instances:
    del _ass.instances[_inst_name]
_inst = _ass.Instance(name=_inst_name, part=_part, dependent=ON)

# THE FAMILY IS A TOKEN, not a constant.  Measured 2026-12-03 (runs/_elem_probe.json):
# TET/FREE meshes all four... no: TET/FREE meshes C3D4 and C3D10; HEX/SWEEP/
# ADVANCING_FRONT meshes a SKETCHED box completely (hex_frac 1.0) and is refused
# by this build on both imported STEPs, with "some regions cannot be
# swept/revolved" raised at setMeshControls itself.  So a hex request that this
# geometry cannot honour fails HERE, and the stage turns that text into a
# refusal that names the family and the geometry rather than a traceback.
_part.setMeshControls(regions=_part.cells, elemShape=@@ELEM_SHAPE@@,
                      technique=@@TECHNIQUE@@, algorithm=@@ALGORITHM@@)
_et = mesh.ElemType(elemCode=@@ELEM_CODE@@, elemLibrary=STANDARD)
_part.setElementType(regions=(_part.cells,), elemTypes=(_et,))
_part.seedPart(size=@@SEED@@, deviationFactor=0.1, minSizeFactor=0.1)
_quiet(_part.generateMesh)
# The types that are REALLY in the mesh.  `str(_et.elemCode)` would only echo
# the request (measured 2026-11-26: this is how a check that can never fail got
# written the first time), so count them off the elements themselves.
_types = {}
_hex_el = 0
for _el in _part.elements:
    _t = str(_el.type)
    _types[_t] = _types.get(_t, 0) + 1
    _tu = _t.upper()
    if _tu.startswith('C3D8') or _tu.startswith('C3D20'):
        _hex_el += 1
_n_el = len(_part.elements)
_hex_frac = (float(_hex_el) / _n_el) if _n_el else 0.0
# NOT part.getVolume(): measured 2026-11-26, it returns the GEOMETRIC volume
# and gives the same number at every seed (a cylinder returned 6283.18497 at
# 132, 706, 5308 and 22709 elements).  A gate built on it would compare the CAD
# volume with itself and could never fail.  The mesh's own volume is summed from
# the ODB in the extract step, which is where the mesh that actually solved is.
_vol_geo = None
try:
    _vol_geo = float(_part.getVolume())
except Exception as _e:
    _vol_geo = None
# THE WALL, as 2V/A.  `part.getArea(p.faces)` raises "arg1; expected ..., got
# generator" on this build; the FaceArray a PADDED BOUNDING BOX returns is
# accepted (measured 2026-12-03: 35688.49 mm2 on a part with 7 faces, and
# per-face summing agrees to 1e-6).  The same call BC_CODE makes for its face.
_area_tot = None
_thick = None
try:
    _pad = 0.02 * max(1.0, max([_hi[i] - _lo[i] for i in range(3)]))
    _allf = _part.faces.getByBoundingBox(
        xMin=_lo[0] - _pad, yMin=_lo[1] - _pad, zMin=_lo[2] - _pad,
        xMax=_hi[0] + _pad, yMax=_hi[1] + _pad, zMax=_hi[2] + _pad)
    _area_tot = float(_part.getArea(_allf))
    if _vol_geo and _area_tot > 0.0:
        _thick = 2.0 * _vol_geo / _area_tot
except Exception as _e:
    _area_tot = None
    _thick = None
# Abaqus' own element-quality checks, recorded as evidence.  Not a gate: the
# thresholds are tuned for a job that will actually run, and a mesh that fails
# them makes the SOLVE abort with its own message, which the .sta poll reports.
# Recording the counts means a puzzling stress can be traced to a distorted
# mesh without re-running anything.  `failedElements` came back as an empty
# tuple on every part measured (2026-11-26), which is the good outcome.
_qual = None
try:
    # Wrapped: the same trap as Job.submit (which raises "unicode argument
    # expected, got 'str'" when it writes to stdout).  A quality check that
    # prints would take the whole chunk down for a number we only record.
    _qr = _quiet(lambda: _part.verifyMeshQuality(criterion=ANALYSIS_CHECKS))
    _qual = {'num': _qr.get('numElements'),
             'warn': len(_qr.get('warningElements') or ()),
             'failed': len(_qr.get('failedElements') or ()),
             'na': len(_qr.get('naElements') or ())}
except Exception as _e:
    _qual = {'error': type(_e).__name__ + ': ' + str(_e)[:120]}
result = {'elements': len(_part.elements),
                   'nodes': len(_part.nodes),
                   'elem_type': str(_et.elemCode),
                   'elem_types': _types,
                   'hex_frac': round(_hex_frac, 6),
                   'volume_geom_from_part': _vol_geo,
                   'quality': _qual,
                   'area_total_mm2': _area_tot,
                   'thickness_est_mm': _thick,
                   'seed_mm': @@SEED@@,
                   'instance': _inst_name, 'material': _mat_name,
                   'section': _sec}
"""

#: boundary conditions, the fixed convention.  The fallback is a first-class
#: outcome: a shape whose bbox extreme is a point (a sphere) has no face to
#: select there, and "fix everything, load nothing" is the only honest answer.
BC_CODE = _QUIET + r"""

from abaqus import *
from abaqusConstants import *
import mesh
import regionToolset
import math as _math

# The recipe mirrors workflow.py's proven plate BC chunk: pick faces with
# getByBoundingBox on the INSTANCE, put them in an ASSEMBLY Set (for the fixed
# BC) and an ASSEMBLY Surface (for the pressure), and hand those to the CAC.
# Traps this avoids, each measured on 2026-11-26:
#   * `part.faces[i:i+n]` (slicing a FaceArray) raises TypeError -- Set() and
#     Surface() take the FaceArray itself and re-slice it internally;
#   * EncastreBC wants a Set; Pressure wants a SURFACE.  Passing a Set to
#     Pressure raises a bare "TypeError" with no message at that line.
_m = mdb.models[@@MODEL_NAME@@]
_inst = _m.rootAssembly.instances[@@INST_NAME@@]
_part = _m.parts[@@PART_NAME@@]
_zmin, _zmax, _eps = @@ZMIN@@, @@ZMAX@@, @@EPS@@
_axis, _sign = @@AXIS@@, @@SIGN@@
_axis_name = "xyz"[_axis]
_pres = @@PRESSURE@@
_step = @@STEP_NAME@@
if _step not in _m.steps:
    _m.StaticStep(name=_step, previous='Initial', nlgeom=OFF)

for _n in ('FixSet', 'LoadSet'):
    if _n in _m.rootAssembly.sets.keys():
        del _m.rootAssembly.sets[_n]
for _n in ('LoadSurf',):
    if _n in _m.rootAssembly.surfaces.keys():
        del _m.rootAssembly.surfaces[_n]
for _n in ('FixBottom', 'FixAll'):
    if _n in _m.boundaryConditions.keys():
        del _m.boundaryConditions[_n]
for _n in ('TopLoad',):
    if _n in _m.loads.keys():
        del _m.loads[_n]


def _faces_at(_z, _faces=None):
    try:
        if _faces is None:
            _faces = _inst.faces
        _coord = _z * _sign
        return _faces.getByBoundingBox(**{_axis_name + "Min": _coord - _eps, _axis_name + "Max": _coord + _eps})
    except Exception:
        return None

_lo_f = _faces_at(_zmin)
_hi_f = _faces_at(_zmax)
_n_lo = 0 if _lo_f is None else len(_lo_f)
_n_hi = 0 if _hi_f is None else len(_hi_f)
# The same face clamped AND pressed solves and reports a stress of zero, which
# is indistinguishable from a stiff part.  Measured over every STEP this loop
# has produced (68 of them) the two slabs never share a face, so this is a
# guard for parts not seen yet, not a condition that occurs today.
if _n_lo > 0 and _n_hi > 0:
    _lo_idx = set([int(_f.index) for _f in _lo_f])
    _hi_idx = set([int(_f.index) for _f in _hi_f])
    _shared = _lo_idx.intersection(_hi_idx)
    if _shared:
        raise RuntimeError(
            'the Z slabs at z=%.6g and z=%.6g both select face %s: this part '
            'has no separate low and high face to fix and load.'
            % (_zmin, _zmax, sorted(_shared)))
_bc_fallback = False
_note = ''
_fixed = 0
# The GEOMETRIC area of the loaded faces, measured through the PART
# (`Face.getArea` does not exist on this build; `part.getArea(faceArray)` does,
# measured 2026-11-26).  Kept as evidence only: the number the balance gate
# uses is the MESHED area read from the ODB, because that is what the pressure
# is actually integrated over (the two differ by 3.2% on one real part).
_area_hi = None
try:
    _hi_p = _faces_at(_zmax, _part.faces)
    _area_hi = float(_part.getArea(_hi_p))
except Exception:
    _area_hi = None
if _n_lo > 0 and _n_hi > 0:
    _m.rootAssembly.Set(name='FixSet', faces=_lo_f)
    _m.rootAssembly.Surface(name='LoadSurf', side1Faces=_hi_f)
    _m.EncastreBC(name='FixBottom', createStepName='Initial',
                  region=_m.rootAssembly.sets['FixSet'])
    _m.Pressure(name='TopLoad', createStepName=_step,
                region=_m.rootAssembly.surfaces['LoadSurf'],
                magnitude=_pres, amplitude=UNSET, distributionType=UNIFORM)
    _fixed = _n_lo
else:
    _bc_fallback = True
    _note = ('no planar extreme face to select (bottom faces=%d, top faces=%d); '
             'fixed the WHOLE part and applied NO load -- this proves the '
             'pipeline, it is not a loaded analysis' % (_n_lo, _n_hi))
    _m.rootAssembly.Set(name='FixSet', cells=_inst.cells)
    _m.EncastreBC(name='FixAll', createStepName='Initial',
                  region=_m.rootAssembly.sets['FixSet'])
def _preview_faces(fs):
    rows = []
    for face in fs if fs is not None else []:
        row = {'index':int(face.index)}
        try:
            row['point_on_mm'] = [float(v) for v in face.pointOn[0]]
            row['area_mm2'] = float(face.getSize(printResults=False))
        except Exception:
            pass
        rows.append(row)
    return rows

result = {'bc_fallback': _bc_fallback, 'note': _note,
          'bottom_faces': _n_lo, 'top_faces': _n_hi, 'fixed_faces': _fixed,
          'area_hi_mm2': _area_hi,
          'fixed_selection': _preview_faces(_lo_f),
          'loaded_selection': _preview_faces(_hi_f),
          'pressure_mpa': (None if _bc_fallback else _pres),
          'zmin': _zmin, 'zmax': _zmax, 'axis': _axis_name, 'sign': _sign, 'eps': _eps, 'step': _step,
          'bcs': list(_m.boundaryConditions.keys()),
          'loads': list(_m.loads.keys())}
"""

#: create + submit the job, NON-blocking.  The MCP `submit_job` tool is blocked
#: project-wide (capabilities.json); this is the in-kernel route the calibrated
#: workflow uses, with its memory/CPU notes: the Abaqus default is 90% of
#: physical memory, which a machine also running CAE cannot honour.
SUBMIT_CODE = _QUIET + r"""\

from abaqus import *
from abaqusConstants import *
import mesh
import regionToolset
import json as _j
import os as _os

_m = mdb.models[@@MODEL_NAME@@]
_job_name = @@JOB_NAME@@
_work = @@WORK_DIR@@
if _job_name in mdb.jobs:
    del mdb.jobs[_job_name]
# Abaqus writes the job's products into os.getcwd() AT SUBMIT TIME.  The
# set_workdir MCP tool reported success without moving the kernel's cwd
# (measured 2026-11-26: products landed in D:\temp), so the chdir happens
# here, in the chunk that submits.
try:
    if not _os.path.isdir(_work):
        _os.makedirs(_work)
    _os.chdir(_work)
except Exception as _e:
    result = {'submitted': None, 'chdir_failed': str(_e)[:200],
              'work_dir': _work}
    raise RuntimeError('cannot enter the solve directory %r: %s' % (_work, _e))
_job = mdb.Job(name=_job_name, model=@@MODEL_NAME@@, type=ANALYSIS,
               memory=@@MEM_MB@@, memoryUnits=MEGA_BYTES,
               numCpus=1, numDomains=1, explicitPrecision=SINGLE,
               description='solve stage: imported STEP, free C3D4')
_quiet(lambda: _job.writeInput(consistencyChecking=OFF))
_quiet(lambda: _job.submit(consistencyChecking=False))
result = {'submitted': _job_name, 'work_dir': _work,
                   'job_status_attr': str(_job.status),
                   'sta': _os.path.join(_work, _job_name + '.sta'),
                   'lck_exists': _os.path.exists(_os.path.join(_work, _job_name + '.lck'))}
"""

#: read the ODB.  Kept separate from the submit so a failed solve still leaves
#: the earlier evidence intact, and so the read can be re-run by hand.
EXTRACT_CODE = _QUIET + r"""\

from abaqus import *
from abaqusConstants import *
import mesh
import regionToolset
import json as _j
import os as _os
from odbAccess import openOdb
from abaqusConstants import MISES

_odb_path = @@ODB_PATH@@
_job_name = @@JOB_NAME@@
# Which family this run asked for: 4 = tet corners, 8 = hex corners.  The
# extraction reads corners only and never a midside node (measured 2026-12-03).
_FAM_CORNERS = @@FAM_CORNERS@@
_FAM_DIM = @@FAM_CORNERS@@
_zmax = @@ZMAX@@
_axis, _sign = @@AXIS@@, @@SIGN@@
_span = @@SPAN@@
_pres = @@PRESSURE@@
if not _os.path.isfile(_odb_path):
    raise RuntimeError('no ODB at ' + _odb_path)
_odb = _quiet(lambda: openOdb(path=_odb_path, readOnly=True))
try:
    _step = _odb.steps[@@STEP_NAME@@]
    _frames = _step.frames
    if len(_frames) < 1:
        raise RuntimeError('step has no frames (the solve may have failed)')
    _fr = _frames[-1]
    # The ODB upper-cases instance names ("Inst" -> "INST"), so looking the
    # model's own spelling up raises KeyError (measured 2026-11-26).  The ODB
    # of a single-part job has exactly one instance; use it, and fall back to
    # the model's name only if there really are several.
    _insts = list(_odb.rootAssembly.instances.keys())
    _iname = @@INST_NAME@@
    if _iname not in _insts:
        _want = str(_iname).upper()
        _iname = _want if _want in _insts else (_insts[0] if _insts else _iname)
    _inst = _odb.rootAssembly.instances[_iname]

    # One pass over the nodes and one over the elements, filling everything the
    # measurements below need: real element types, each element's lowest node Z
    # (for "max stress away from the clamp"), the node coordinates (for the
    # loaded-area and mesh-volume sums) and the mesh's own volume.
    #
    # `coordinates`, not `coords`: Abaqus 2020 spells it `coordinates` and a
    # newer build uses `coords`; both are accepted (measured 2026-11-26).
    _types = {}
    _nz = {}
    _xyz = {}
    for _n in _inst.nodes:
        _c = getattr(_n, 'coordinates', None)
        if _c is None:
            _c = _n.coords
        _x = float(_c[0])
        _y = float(_c[1])
        _z = float(_c[2])
        _nz[int(_n.label)] = _sign * float(_c[_axis])
        _xyz[int(_n.label)] = (_x, _y, _z)
    def _hex_gauss8(_c8):
        # Trilinear hex volume: the sum over eight Gauss points of |det J|.
        # Exact, not approximate: a trilinear map gives det J of degree <= 3 in
        # each variable and the 8-point rule integrates that exactly, so on a
        # straight-sided hex it equals the analytic volume (measured 2026-12-03:
        # 8000.0000 on the box) and on a warped one it is the same integral
        # Abaqus computes -- unlike a 6-tet split, which flips sign on a validly
        # warped element.
        _g = 0.5773502691896258
        _sg = ((-1, -1, -1), (1, -1, -1), (1, 1, -1), (-1, 1, -1),
               (-1, -1, 1), (1, -1, 1), (1, 1, 1), (-1, 1, 1))
        _s = ((1, 1, 1), (-1, 1, 1), (-1, -1, 1), (1, -1, 1),
              (1, 1, -1), (-1, 1, -1), (-1, -1, -1), (1, -1, -1))
        _tot = 0.0
        for _k in range(8):
            _x, _y, _z = _sg[_k][0] * _g, _sg[_k][1] * _g, _sg[_k][2] * _g
            _j00 = _j01 = _j02 = 0.0
            _j10 = _j11 = _j12 = 0.0
            _j20 = _j21 = _j22 = 0.0
            for _i in range(8):
                _sx, _sy, _sz = _s[_i]
                _dx = _sx * (1 + _sy * _y) * (1 + _sz * _z) / 8.0
                _dy = _sy * (1 + _sx * _x) * (1 + _sz * _z) / 8.0
                _dz = _sz * (1 + _sx * _x) * (1 + _sy * _y) / 8.0
                _px, _py, _pz = _c8[_i]
                _j00 += _dx * _px
                _j01 += _dx * _py
                _j02 += _dx * _pz
                _j10 += _dy * _px
                _j11 += _dy * _py
                _j12 += _dy * _pz
                _j20 += _dz * _px
                _j21 += _dz * _py
                _j22 += _dz * _pz
            _det = (_j00 * (_j11 * _j22 - _j12 * _j21)
                    - _j01 * (_j10 * _j22 - _j12 * _j20)
                    + _j02 * (_j10 * _j21 - _j11 * _j20))
            if _det < 0.0:
                _det = -_det
            _tot += _det
        return _tot

    _elow = {}
    _vol_mesh = 0.0
    _n_neg = 0
    for _e in _inst.elements:
        _t = str(_e.type)
        _types[_t] = _types.get(_t, 0) + 1
        _cn = [int(_x) for _x in _e.connectivity]
        _mn = None
        for _nl in _cn:
            _zv = _nz.get(_nl)
            if _zv is None:
                continue
            if _mn is None or _zv < _mn:
                _mn = _zv
        if _mn is not None:
            _elow[int(_e.label)] = _mn

        # THE MESH'S OWN VOLUME.  Not `part.getVolume()`: measured 2026-11-26 it
        # returns the GEOMETRIC volume (a cylinder gave 6283.18497 both at 132
        # and at 22709 elements), so a gate on it would compare the CAD volume
        # with itself.  Summing over the ODB's own tets is exact -- 8000.0000
        # mm3 on the analytic box -- while the same sum over `part.elements`
        # gave 2488 mm3 with 67 of 176 tets negative, i.e. the part-level node
        # lookup is unusable for this.
        #
        # |V| per tet, not the signed sum: a C3D4's connectivity carries no
        # orientation guarantee, so "negative" says nothing about the element
        # (the count is still recorded, as information).  The magnitude is the
        # volume of the region the mesh covers, which is what the comparison
        # needs.
        # BY CORNERS ONLY, whatever the family.  Measured 2026-12-03
        # (runs/_elem_probe.json): both formulas reproduce the analytic box's
        # 8000.0000 mm3 exactly, for C3D4 / C3D10 / C3D8R / C3D20R at three
        # mesh densities -- the corner tet gives 0.0000% error and the Gauss-8
        # hex 0.0000% error, so neither is an approximation on a straight-sided
        # element and both are second order on a distorted one.
        if len(_cn) >= 8 and _FAM_DIM == 8:
            _pts = [_xyz.get(_k) for _k in _cn[:8]]
            if None not in _pts:
                _tv = _hex_gauss8(_pts)
                if _tv <= 0.0:
                    _n_neg += 1
                else:
                    _vol_mesh += _tv
        elif len(_cn) == 4 or (len(_cn) >= 4 and _FAM_CORNERS == 4):
            _pa = _xyz.get(_cn[0])
            _pb = _xyz.get(_cn[1])
            _pc = _xyz.get(_cn[2])
            _pd = _xyz.get(_cn[3])
            if None not in (_pa, _pb, _pc, _pd):
                _u1 = _pb[0] - _pa[0]
                _u2 = _pb[1] - _pa[1]
                _u3 = _pb[2] - _pa[2]
                _v1 = _pc[0] - _pa[0]
                _v2 = _pc[1] - _pa[1]
                _v3 = _pc[2] - _pa[2]
                _w1 = _pd[0] - _pa[0]
                _w2 = _pd[1] - _pa[1]
                _w3 = _pd[2] - _pa[2]
                _cx = _u2 * _v3 - _u3 * _v2
                _cy = _u3 * _v1 - _u1 * _v3
                _cz = _u1 * _v2 - _u2 * _v1
                _tv = (_cx * _w1 + _cy * _w2 + _cz * _w3) / 6.0
                if _tv < 0.0:
                    _n_neg += 1
                    _tv = -_tv
                _vol_mesh += _tv

    _max_m = None
    _max_away = None
    _n_away = 0
    # "away from the clamp" = the element's LOWEST node sits above a plane a
    # tenth of the height up from the fixed face.  Keying on the lowest node
    # means an element that STRADDLES the plane is excluded, so the reported
    # peak is a max over a seed-dependent subset -- one more reason this number
    # is evidence, not a comparable strength figure.
    #
    # WHAT IT DOES NOT DO.  The clamp edge is a singularity and a 10% band is far
    # thinner than its decay length, so the away-max still climbs with
    # refinement: measured on the analytic 10 MPa box at five densities,
    # 10.995 / 10.905 / 11.396 / 12.434 / 13.869 MPa (176 -> 9713 elements),
    # i.e. +27% at the same physical response.  The global max climbs further
    # still (10.99 -> 16.35).  Both are reported; neither is converged, and the
    # cut plane is NOT raised to the first node row -- on a one-element-through-
    # the-height mesh there are simply no values above it, which comes back as
    # n_away = 0 and max_mises_away_mpa = None (recorded, not hidden).
    _zcut = @@Z_CUT@@
    if 'S' in _fr.fieldOutputs:
        _s = _fr.fieldOutputs['S'].getScalarField(invariant=MISES)
        for _v in _s.values:
            _d = float(_v.data)
            if _max_m is None or _d > _max_m:
                _max_m = _d
            # `_n_away` counts STRESS VALUES, not elements.  For C3D4 that is
            # one per element (one integration point), which is why the number
            # in the evidence matches the element count minus the clamp layer.
            _ze = _elow.get(int(_v.elementLabel))
            if _ze is not None and _ze > _zcut:
                _n_away += 1
                if _max_away is None or _d > _max_away:
                    _max_away = _d
    _max_u = None
    if 'U' in _fr.fieldOutputs:
        for _v in _fr.fieldOutputs['U'].values:
            _mg = float(_v.magnitude)
            if _max_u is None or _mg > _max_u:
                _max_u = _mg

    # THE LOAD-BALANCE MEASUREMENT.  The pressure was applied to every element
    # face lying in the loaded plane.  Summing those triangles gives the area
    # the solver integrated over, and the static equations then FORCE
    #     sum(RF_z) == -pressure * area
    # so the pair is an identity the ODB can be checked against (measured
    # 2026-11-26: 1e-8 relative on an analytic box and on a real 6552-element
    # part).  A gate built on the CAD face area instead would be wrong: on one
    # part the CAD area was 147197.3 mm2 against a meshed 151871.5 mm2.
    # A C3D4 has four triangular faces; keep the ones whose three nodes all sit
    # on the loaded plane.
    def _tri_area(_a, _b, _c):
        _u1, _u2, _u3 = _b[0] - _a[0], _b[1] - _a[1], _b[2] - _a[2]
        _v1, _v2, _v3 = _c[0] - _a[0], _c[1] - _a[1], _c[2] - _a[2]
        _cx = _u2 * _v3 - _u3 * _v2
        _cy = _u3 * _v1 - _u1 * _v3
        _cz = _u1 * _v2 - _u2 * _v1
        return 0.5 * ((_cx * _cx + _cy * _cy + _cz * _cz) ** 0.5)

    # CORNER FACES ONLY, and that is exact on a planar loaded face: the Z slab
    # gate already requires the face to be flat, so a midside node sits on the
    # same plane and adds no area.  Measured 2026-12-03: the analytic box's top
    # face reads 800.000 mm2 for all four families at three densities.
    _TRI = ((0, 1, 2), (0, 1, 3), (0, 2, 3), (1, 2, 3))
    _QUADS = ((0, 1, 2, 3), (4, 5, 6, 7), (0, 1, 5, 4),
              (1, 2, 6, 5), (2, 3, 7, 6), (3, 0, 4, 7))
    _ztol = max(abs(_span) * 1e-5, 1e-9)
    _area = 0.0
    _ntri = 0
    for _e in _inst.elements:
        _cn = [int(_x) for _x in _e.connectivity]
        if len(_cn) >= 8 and _FAM_DIM == 8:
            for _q in _QUADS:
                _qpts = [_xyz.get(_cn[_k]) for _k in _q]
                if None in _qpts:
                    continue
                for _tt in ((0, 1, 2), (0, 2, 3)):
                    _pa, _pb, _pc = (_qpts[_tt[0]], _qpts[_tt[1]],
                                     _qpts[_tt[2]])
                    if (abs(_sign * _pa[_axis] - _zmax) <= _ztol
                            and abs(_sign * _pb[_axis] - _zmax) <= _ztol
                            and abs(_sign * _pc[_axis] - _zmax) <= _ztol):
                        _area += _tri_area(_pa, _pb, _pc)
                        _ntri += 1
            continue
        if len(_cn) < 4:
            continue
        for _tt in _TRI:
            _pa = _xyz.get(_cn[_tt[0]])
            _pb = _xyz.get(_cn[_tt[1]])
            _pc = _xyz.get(_cn[_tt[2]])
            if _pa is None or _pb is None or _pc is None:
                continue
            if (abs(_sign * _pa[_axis] - _zmax) <= _ztol
                    and abs(_sign * _pb[_axis] - _zmax) <= _ztol
                    and abs(_sign * _pc[_axis] - _zmax) <= _ztol):
                _area += _tri_area(_pa, _pb, _pc)
                _ntri += 1

    _rfz = None
    _rfvector = None
    if 'RF' in _fr.fieldOutputs:
        _rfz = 0.0
        _rfvector = [0.0,0.0,0.0]
        for _v in _fr.fieldOutputs['RF'].values:
            _rfz += _sign * float(_v.data[_axis])
            for _k in range(3):
                _rfvector[_k] += float(_v.data[_k])

    # Counted BEFORE close(): an ODB handle goes stale the moment the ODB is
    # closed, and every later attribute access raises AccessError.
    _n_el = len(_inst.elements)
    _n_nd = len(_inst.nodes)
    result = {'max_mises_mpa': _max_m, 'max_u_mm': _max_u,
                       'max_mises_away_mpa': _max_away, 'n_away': _n_away,
                       'elements': _n_el, 'nodes': _n_nd,
                       'elem_types': _types,
                       'rf_z_sum_n': (_rfz if _axis == 2 and _sign == 1 else None),
                       'reaction_vector_n': _rfvector, 'reaction_projected_n': _rfz, 'reaction_axis': 'xyz'[_axis], 'reaction_sign': _sign,
                       'loaded_area_mesh_mm2': _area, 'loaded_triangles': _ntri,
                       'mesh_volume_mm3': _vol_mesh, 'negative_tets': _n_neg,
                       'z_loaded': _zmax, 'z_cut': _zcut,
                       'pressure_mpa': _pres,
                       'status': 'completed', 'odb': _odb_path}
finally:
    try:
        _odb.close()
    except Exception:
        pass
"""

#: Give the CAE session back what this stage borrowed.
#:
#: Measured 2026-11-26: after a 68-part sweep the session held 68 models and
#: 68 finished jobs, and mdb.models / mdb.jobs were still growing.  A 102-part
#: batch in one CAE would carry all of them, so the model and the job this
#: stage created are deleted once their evidence has been read.  Only OUR
#: names are touched, and every deletion is guarded: failing to clean up must
#: never turn a solved part into a refused one.
CLEANUP_CODE = _QUIET + r"""

from abaqus import *
from abaqusConstants import *
import json as _j

_out = {'models_before': len(mdb.models), 'jobs_before': len(mdb.jobs)}
for _n in (@@JOB_NAME@@,):
    try:
        if _n in mdb.jobs:
            del mdb.jobs[_n]
    except Exception as _e:
        _out['job_err'] = type(_e).__name__ + ': ' + str(_e)[:100]
for _n in (@@MODEL_NAME@@,):
    try:
        if _n in mdb.models:
            del mdb.models[_n]
    except Exception as _e:
        _out['model_err'] = type(_e).__name__ + ': ' + str(_e)[:100]
_out['models_after'] = len(mdb.models)
_out['jobs_after'] = len(mdb.jobs)
result = _out
"""

#: a re-read of the model info, used only by the self-check probe
PING_CODE = _QUIET + r"""\

from abaqus import *
from abaqusConstants import *
import mesh
import regionToolset
import json as _j
result = {'models': list(mdb.models.keys()),
          'jobs': list(mdb.jobs.keys())}
"""


# --------------------------------------------------------------------------
# token rendering + the bridge call
# --------------------------------------------------------------------------
#: chr(92), spelled this way so this file itself carries no escape sequences
#: that a careless rewrite could mangle.
_BACKSLASH = chr(92)


def _q(value) -> str:
    """A Python string literal safe to paste into a kernel chunk.

    The chunks are plain Python executed in the Abaqus process, so a Windows
    path's separators must be escaped exactly once (here) rather than hoped
    about.  A non-ASCII path is refused outright: measured 2026-11-05, one
    such byte anywhere in a chunk takes the whole bridge down and the client
    sees only "socket closed".
    """
    text = str(value)
    try:
        text.encode("ascii")
    except UnicodeEncodeError:
        raise ValueError(
            "non-ASCII path cannot cross the Abaqus bridge: %r" % (text,))
    return json.dumps(text, ensure_ascii=True)


def _render(template, tokens) -> str:
    """Substitute @@NAME@@ tokens.

    A token nobody filled is left in place on purpose: the chunk then fails
    loudly at run time instead of being silently blanked into valid-looking
    code that does the wrong thing.
    """
    out = template
    tokens = dict({"AXIS": 2, "SIGN": 1}, **tokens)
    for key, value in tokens.items():
        out = out.replace("@@%s@@" % key, str(value))
    return out


def _payload(content):
    """The kernel's ``result`` dict out of whatever the tool returned.

    The bridge wraps the kernel globals in an envelope; this project's servers
    have returned both ``{"return_value": {...}}`` and the bare dict, so both
    are accepted.  Anything else raises -- never a silent empty dict, which
    would make the next check report "no elements" about a part that meshed.
    """
    if isinstance(content, dict):
        for key in ("return_value", "result"):
            inner = content.get(key)
            if isinstance(inner, dict):
                return inner
        return content
    text = str(content or "")
    i = text.find("{")
    if i >= 0:
        try:
            obj, _ = json.JSONDecoder().raw_decode(text[i:])
        except ValueError:
            obj = None
        if isinstance(obj, dict):
            for key in ("return_value", "result"):
                inner = obj.get(key)
                if isinstance(inner, dict):
                    return inner
            return obj
    raise ValueError("the kernel returned no JSON object: %s" % text[:300])


#: Prefix ``_kernel`` puts on an error that came from the BRIDGE rather than
#: from the kernel chunk.  The distinction is the whole point of RC_ENV: a chunk
#: that raised says something about the PART (rc 8); a dead socket or an expired
#: reply says something about the ENVIRONMENT (rc 7) and the part was never
#: judged.  Without it, a bridge hiccup reads as "this geometry is unsolvable".
BRIDGE_PREFIX = "bridge: "

#: Jobs this PROCESS launched and did not see finish: ``{work_dir: job_name}``.
#:
#: The timeout path deliberately leaves its solver running (a run_python cleanup
#: would queue behind the solve and freeze CAE).  Measured 2026-11-26: after
#: that return, the next part's import/mesh/BC chunks -- all bridge calls into
#: the SAME shared Abaqus kernel -- queued behind the live solver, and its
#: submit started a second standard.exe alongside the first.  Both effects
#: cascade through a batch, so the next call waits for the lock instead.
#:
#: Process-local on purpose: it can see only jobs this process started, which is
#: the only thing it has any business waiting on.
_UNFINISHED = {}


def unfinished_jobs() -> dict:
    """A copy of the jobs this process launched and never saw finish."""
    return dict(_UNFINISHED)


def rc_for(err) -> int:
    """The rc an error text deserves: 7 when the bridge failed, 8 for the part.

    Measured 2026-11-26: before this, RC_ENV was defined and produced by no path
    in this module -- every environment failure was reported as a refusal of the
    part, which a triage then blamed on the geometry.
    """
    return RC_ENV if str(err or "").startswith(BRIDGE_PREFIX) else RC_REFUSED


async def _kernel(session, code, timeout_s):
    """One ``run_python`` call -> (dict, error_text).  NEVER RAISES.

    Measured 2026-11-26 against a fake session whose ``call_tool`` raises: the
    first version had no try/except here, so the exception escaped ``run_stage``
    -- whose docstring promises it never raises -- ``_finish`` never ran, the
    evidence file kept ``rc: null``, and the model the import had already built
    stayed in the shared Abaqus session.  A leak AND a missing verdict, on the
    failure mode (a dead bridge) a 102-part batch is most likely to meet.

    Environmental failures now come back as an error TEXT prefixed with
    ``BRIDGE_PREFIX`` so the caller can return rc 7 instead of blaming the part.
    """
    from datetime import timedelta
    try:
        result = await asyncio.wait_for(
            session.call_tool("run_python", {"code": code,
                                             "timeout": timeout_s},
                              read_timeout_seconds=timedelta(
                                  seconds=timeout_s)),
            timeout=timeout_s + 30.0)
    except Exception as exc:                     # noqa: BLE001 -- the contract
        return {}, (BRIDGE_PREFIX + "%s: %s"
                    % (type(exc).__name__, str(exc)[:400]))
    if getattr(result, "isError", False):
        text = "\n".join(getattr(c, "text", "") for c in
                         (getattr(result, "content", None) or []))
        return {}, (text or "the tool reported isError").strip()[:800]
    content = None
    structured = getattr(result, "structuredContent", None)
    if structured:
        content = structured
    else:
        for item in (getattr(result, "content", None) or []):
            text = getattr(item, "text", "")
            if text:
                content = text
                break
    try:
        return _payload(content), None
    except ValueError as exc:
        return {}, str(exc)


async def _set_workdir(session, path, timeout_s):
    """Point Abaqus' cwd at the part's solve directory.  Best effort only.

    Measured 2026-11-26: this reports success WITHOUT moving the kernel's cwd,
    so it is kept for the case where it does work and is not relied on.  The
    chunk that submits does its own ``os.chdir`` -- that one is measured to
    take effect, and it is why the products land in the right place.
    """
    try:
        await asyncio.wait_for(
            session.call_tool("set_workdir", {"path": str(path)},
                              read_timeout_seconds=None),
            timeout=timeout_s)
        return None
    except Exception as exc:                     # noqa: BLE001
        return "set_workdir failed: %s" % type(exc).__name__


def study_levels(seed0, levels=3, ratio=None):
    """The seed ladder, coarse to fine, as explicit numbers.

    Explicit rather than derived per level so every level states the seed it
    used: after this round a study's evidence can be re-run by hand from the
    numbers in it.
    """
    ratio = float(ratio or STUDY_RATIO)
    out = []
    s = float(seed0)
    for i in range(max(2, min(4, int(levels)))):
        out.append(max(round(s, 6), SEED_MIN_MM))
        s *= ratio
    return out


def study_plan(family, first_elements, levels=3, ratio=None, cap=None):
    """(seeds_to_run, note) -- how many levels are affordable.

    The projection is from a MEASURED count, never from a nominal seed: on this
    corpus a seed ratio of 1.5 produced an element ratio of 3.93 (measured in
    mesh_study's own docstring), so a seed-based projection would silently
    overshoot by a factor of four.
    """
    ratio = float(ratio or STUDY_RATIO)
    cap = int(cap or STUDY_CAP.get(family, 200000))
    try:
        n0 = float(first_elements)
    except (TypeError, ValueError):
        return int(levels), "no element count from level 1, so no projection"
    if n0 <= 0:
        return int(levels), "level 1 reports no elements"
    n_max = n0 * (1.0 / ratio) ** (3 * (int(levels) - 1))
    if n_max <= cap:
        return int(levels), ("projected finest level %.0f elements, cap %d"
                             % (n_max, cap))
    # fewer levels, as many as fit
    fit = 1
    for k in range(2, int(levels) + 1):
        if n0 * (1.0 / ratio) ** (3 * (k - 1)) <= cap:
            fit = k
    return fit, ("only %d of %d levels fit: projected finest %.0f elements "
                 "against a cap of %d for %s"
                 % (fit, int(levels), n_max, cap, family))


def study_verdict(family, levels, pressure_mpa=None):
    """{verdict, order, ratios, lines, ...} from the judge, or a stated None.

    ``levels`` are dicts with tag / ok / elements / nodes / values.  The judge
    needs exactly three; anything else is reported as a curve and no verdict,
    because a two-point "order" is not an order and a four-point one has two.
    """
    measured = [lvl for lvl in (levels or []) if lvl.get("ok")]
    if len(levels or []) != 3 or len(measured) != 3:
        return {"verdict": None, "order": None,
                "note": ("%d of 3 levels produced numbers: the curve is drawn, "
                         "no order is claimed" % len(measured)),
                "lines": []}
    try:
        import mesh_study as MS
    except Exception as exc:                     # noqa: BLE001 -- see module doc
        return {"verdict": None, "order": None,
                "note": ("mesh_study not importable (%s): the curve is drawn, "
                         "no order claimed" % type(exc).__name__),
                "lines": []}
    # PRIMARY IS DISPLACEMENT, and that is a measurement, not a preference:
    # over three levels of the analytic box (1164 / 2427 / 5779 elements) the
    # clamped max |U| moves 5.78968e-4 -> 5.83764e-4 -> 5.87629e-4 (converging)
    # while both Mises series climb 12.83 -> 13.21 -> 15.36 and
    # 11.32 -> 11.61 -> 12.93.  A clamp is a singularity, so a stress order
    # does not exist; judging one would stamp HARD_FAIL on every correct run.
    # Both stress series stay in the levels and in the report as text.
    cfg = {"h_dim": 3, "r_tol": 0.10,
           "order_min_trusted": (0.7 if FAMILIES[family]["order"] == 1 else 1.4),
           "primary": "max_u_mm",
           "bands": {"max_u_mm": 0.02}}
    try:
        res = MS.judge(cfg, measured)
    except Exception as exc:                     # noqa: BLE001
        return {"verdict": None, "order": None,
                "note": "the judge raised %s: no verdict" % type(exc).__name__,
                "lines": []}
    return {"verdict": res.get("verdict"), "order": res.get("order"),
            "order_trusted": res.get("order_trusted"),
            "ratios": res.get("ratios"), "gci": res.get("gci"),
            "measured_source": res.get("measured_source"),
            "measured_value": res.get("measured_value"),
            "reasons": res.get("reasons"), "lines": res.get("lines") or [],
            "metrics": res.get("metrics")}


async def run_study(session, step_path, out_dir, opts=None, emit=None) -> dict:
    """Mesh, solve and read ONE part at several densities.  Never raises.

    Runs ``run_stage`` once per level, each into its own ``out_dir/level<i>``
    with its own job name -- the single-part stage fixes its work dir to
    ``out_dir/"solve"`` and deletes stale products there, so two levels sharing
    a directory would overwrite each other's ODB.

    Returns ``{"rc", "reason", "measured", "levels", "study", "evidence"}``.
    ``rc`` is 0 only when every attempted level passed the numerical gates;
    failed levels are retained and a partial curve reaches the page. An rc 0
    does not imply a trusted convergence verdict.
    """
    try:
        o = plan_opts(opts)
    except (ValueError, TypeError, OverflowError) as exc:
        return {"rc": RC_REFUSED, "reason": "invalid solve options: " + str(exc), "measured": {}, "evidence": {}}
    if 'load' in o:
        return {"rc": RC_REFUSED, "reason": "force mesh study is not supported", "measured": {}, "evidence": {}}
    out = Path(out_dir)
    fam = o["elem_type"]
    want = int(o["study_levels"])
    levels = []
    t0 = time.time()

    def _say_study(i, of, text):
        if emit is None:
            return
        try:
            emit("study", "第 %d/%d 档：%s" % (i, of, text))
        except Exception:                        # noqa: BLE001
            pass

    plan_n, plan_note = want, "no projection yet"
    seeds = study_levels(seed_from_bbox(_bbox_hint(step_path), o["seed_mm"]), plan_n)
    base_job = str(o["job_name"])

    for i, seed in enumerate(seeds, 1):
        if levels and seed >= levels[-1]["seed_mm"]:
            plan_note = "mesh seed floor reached; duplicate densities omitted"
            break
        if i > 2 and plan_n < i:
            break
        sub_opts = dict(opts or {})
        sub_opts.update({"seed_mm": seed,
                         "job_name": "%s_L%d" % (base_job, i),
                         "elem_type": fam, "study": False})
        _say_study(i, want, "种子 %.2f mm" % seed)
        res = await run_stage(session, step_path, out / ("level%d" % i),
                              opts=sub_opts, emit=None)
        m = res.get("measured") or {}
        ev = res.get("evidence") or {}
        row = {"tag": "L%d" % i, "seed_mm": seed,
               "elements": m.get("elements"), "nodes": m.get("nodes"),
               "elem_types": m.get("elem_types"),
               "ok": res.get("rc") == 0, "rc": res.get("rc"),
               "reason": res.get("reason"),
               "work_dir": (ev.get("work_dir")),
               "measured": m}
        levels.append(row)
        if not row['ok'] and 'actual selected regions not approved' in str(row['reason']):
            plan_note = "operator declined selection; remaining levels not submitted"
            break
        if i == 1 and res.get("rc") == 0:
            plan_n, plan_note = study_plan(fam, m.get("elements"), want)
            # the REMAINING seeds come from the level we just measured
            rest = study_levels(seed, plan_n)[1:]
            seeds = [seed] + rest
            if plan_n < want:
                _say_study(1, want, plan_note)
        # The row rides in the THIRD slot and the sentence in the second: the
        # page's bridge maps the second positional to the progress line, so a
        # dict there rendered as "[object Object]" in the browser (measured
        # 2026-12-03 on a live three-level run).  The row still reaches the page
        # as fields, so elements/tag/ok stay readable.
        try:
            if emit is not None:
                n_el = row.get("elements")
                text = ("第 %d/%d 档：%s 单元%s"
                        % (i, plan_n, ("%d" % n_el) if n_el else "?",
                           "" if row.get("ok") else "（失败）"))
                emit("level", text, dict(row, i=i, of=plan_n))
        except Exception:                        # noqa: BLE001
            pass

    ok_levels = [r for r in levels if r["ok"]]
    measured = (ok_levels[-1]["measured"] if ok_levels else {})
    judge_rows = [{"tag": r["tag"], "ok": r["ok"],
                   "elements": r["elements"], "nodes": r["nodes"],
                   "values": {k: (r["measured"] or {}).get(k)
                              for k in ("max_u_mm", "max_mises_mpa",
                                        "max_mises_away_mpa")}}
                  for r in levels]
    verdict = study_verdict(fam, judge_rows, o["pressure_mpa"])
    study = {"elem_type": fam, "family_label": o["family"]["label"],
             "pressure_mpa": o["pressure_mpa"], "material": o["material"],
             "fixed_face": o["fixed_face"], "loaded_face": o["loaded_face"], "levels": levels,
             "plan_note": plan_note, "judge": verdict,
             "wall_s": round(time.time() - t0, 1)}
    # A partially successful study must not be labelled complete merely because
    # an earlier coarse level produced measurements.
    rc = 0 if levels and all(row["ok"] for row in levels) else (RC_REFUSED if levels else RC_ENV)
    reason = None if rc == 0 else next((row["reason"] or "mesh level failed" for row in levels if not row["ok"]), "no level ran")
    try:
        (out / "solve_study.json").write_text(
            json.dumps(study, ensure_ascii=False, indent=2, default=str) + "\n",
            encoding="utf-8")
    except OSError:
        pass
    return {"rc": rc, "reason": reason, "measured": measured,
            "levels": levels, "study": study, "evidence": {"stage": "study"}}


def _bbox_hint(step_path):
    """A bbox for the ladder's first seed, from the modelling record if present.

    The stage measures the real bbox on import; this is only the ladder's
    starting point, and `seed_from_bbox(None)` falls back to a documented
    default.  A wrong hint costs one level's coarseness, never a number.
    """
    try:
        cand = Path(step_path).parent / "session.json"
        doc = json.loads(cand.read_text(encoding="utf-8"))
        bb = ((doc or {}).get("last_measured") or {}).get("bbox_mm")
        if isinstance(bb, list) and len(bb) == 6:
            return bb
    except (OSError, ValueError):
        pass
    return None


# --------------------------------------------------------------------------
# the stage
# --------------------------------------------------------------------------
async def run_stage(session, step_path, out_dir, opts=None, emit=None) -> dict:
    """Import ``step_path`` into Abaqus, mesh with C3D4, solve, read the ODB.

    ``session`` is an OPEN MCP session to the Abaqus server (the caller owns it
    and closes it).  ``out_dir`` is where the evidence and the solver products
    go: ``<out_dir>/solve/``.

    Returns ``{"rc", "reason", "measured", "evidence"}``.  ``rc`` 0 means the
    agreed convention ran AND the three ODB gates passed (pure C3D4, a mesh
    volume that fits the solid, a load that balances).  Every other outcome
    names the stage that refused, in ``reason``.  Never raises -- a batch must
    survive a bad part.

    ``measured`` carries the numbers a report quotes: max Mises overall and
    away from the clamp, max |U|, the element count, the reaction, the loaded
    area and the mesh volume.  A refused part has whatever was measured before
    the refusal, so a reader can see how far it got.

    ONE PART AT A TIME.  The submit chunk does ``os.chdir`` inside the shared
    Abaqus process, so two concurrent calls to this function would write their
    job products into the same directory -- and a job's .odb can be replaced
    under the other one's read.  Measured 2026-11-26: running the numeric
    regression while a sweep was in flight produced "no ODB at <this part's
    path>" for a part that had solved, and it passed on a re-run with nothing
    else going.  The callers here (the web UI's turn loop, the sweep driver) are
    both sequential.

    A CALL THAT TIMED OUT LEAVES ITS SOLVER RUNNING (deliberately: a cleanup
    call would queue behind the solve and freeze CAE).  Its job name is kept in
    ``_UNFINISHED``, and the next call in this process waits for that lock
    instead of starting a second solver beside it.

    ``rc`` is 0 (solved and gated), 8 (a gate or a stage refused the part), 9
    (the budget ran out), or 7 (the bridge failed -- says nothing about the
    part).  Every evidence file carries the ``code`` fingerprint of the module
    that produced it.
    """
    t0 = time.time()
    try:
        o = plan_opts(opts)
    except (ValueError, TypeError, OverflowError) as exc:
        return {"rc": RC_REFUSED, "reason": "invalid solve options: " + str(exc), "measured": {}, "evidence": {}}
    step_path = Path(step_path)
    # ABSOLUTE, always.  The kernel chdir()s into this directory at submit
    # time, so a relative path would be resolved against whatever cwd CAE
    # happens to have (measured 2026-11-26: the products landed under
    # D:\temp\runs\... because the path handed down was relative).
    work = (Path(out_dir) / "solve").resolve()
    # Guarded: this used to raise OSError straight out of a function that
    # promises never to raise, and a full disk reported as a traceback rather
    # than as a refusal with a reason.
    try:
        work.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        return {"rc": RC_ENV, "measured": {},
                "reason": "cannot create the solve directory %s: %s: %s"
                          % (work.as_posix(), type(exc).__name__, exc),
                "evidence": {"stage": "solve", "work_dir": work.as_posix(),
                             "rc": RC_ENV, "stages": {}}}
    extended = "load" in o
    evidence = {"stage": "solve", "code": CODE_VERSION,
                "step": step_path.as_posix(),
                "work_dir": work.as_posix(),
                "opts": {"seed_mm": o["seed_mm"],
                         "pressure_mpa": o["pressure_mpa"],
                         "material": o["material"], "fixed_face": o["fixed_face"], "loaded_face": o["loaded_face"],
                         "timeout_s": o["timeout_s"],
                         "job_name": o["job_name"],
                         "elem_type": o["elem_type"],
                         "study": o["study"],
                         "study_levels": o["study_levels"]},
                "stages": {}}

    if extended:
        evidence["opts"].update({k:o[k] for k in ("load","fixed_region","loaded_region")})
        for k in ("pressure_mpa","fixed_face","loaded_face"):
            evidence["opts"].pop(k,None)

    def _say(phase, text, detail=None):
        if emit is None:
            return
        try:
            emit(phase, text, detail)
        except Exception:                        # noqa: BLE001 -- reporting only
            pass

    def _write():
        try:
            (work / "solve_stage.json").write_text(
                json.dumps(evidence, ensure_ascii=False, indent=2, default=str)
                + "\n", encoding="utf-8")
        except OSError:
            pass

    def _finish(rc, reason=None, measured=None):
        evidence["rc"] = rc
        evidence["reason"] = reason
        evidence["wall_s"] = round(time.time() - t0, 1)
        _write()
        # WHAT WAS MEASURED IS RETURNED EVEN WHEN THE PART IS REFUSED, which is
        # what this docstring has always promised.  Measured 2026-11-26: the
        # three post-extraction refusals called _finish without a measured
        # argument, so the numbers existed in evidence["measured"] while the
        # returned key was {} -- and runs/probe_solve_stage.py reads the RETURN
        # value, so summary.json carried null elements/stress for a part that
        # had measured 3020 elements and 12.973 MPa.  A reader could not tell
        # "not measured" from "measured, then refused".
        if measured is None:
            measured = evidence.get("measured") or {}
        return {"rc": rc, "reason": reason, "measured": measured,
                "evidence": evidence}

    async def _cleanup(budget_left=120.0):
        """Delete the model and job this stage created.  Never raises.

        Runs on the refusal paths too, not only on success: a part that fails
        at the BC step has already built a model, and a 102-part batch in one
        CAE session would carry all of them (measured 2026-11-26: 68 models
        after a 68-part sweep).  Only OUR names are touched.  A failure here is
        recorded and ignored -- a solved part must never become a refusal
        because the tidying-up call failed.

        MUST NOT be called while the job is still RUNNING: run_python
        would queue behind the solve inside the Abaqus process and
        freeze CAE.
        """
        # ISSUED, not succeeded: a chunk that creates the model and then raises
        # (a 5-cell STEP, a failed import check) has still left a model behind.
        if not evidence["stages"].get("import", {}).get("issued"):
            return
        # A bridge error is already a text here (_kernel never raises), but the
        # RENDER can raise too -- `_q` refuses a non-ASCII model or work dir --
        # and this function promises never to raise.  Measured 2026-11-26: on
        # the success path the await sat one line above _finish(RC_OK), so a
        # tidying-up failure turned a solved, fully gated part into rc null.
        try:
            data, cerr = await _kernel(session,
                                       _render(CLEANUP_CODE, tokens_base),
                                       budget_left)
        except Exception as exc:                 # noqa: BLE001 -- the contract
            data, cerr = {}, "%s: %s" % (type(exc).__name__, str(exc)[:200])
        evidence["stages"]["cleanup"] = {"ok": cerr is None, "error": cerr,
                                         "data": data}
        _write()

    if not step_path.is_file():
        return _finish(RC_REFUSED, "the STEP file is gone: %s" % step_path)
    # EVERY path that crosses the bridge must be ASCII, not just the STEP: the
    # work dir and the job name are pasted into the same chunks, and `_q`
    # raises ValueError on a non-ASCII one (measured 2026-11-26 -- only the
    # STEP path was checked, so a Chinese out_dir escaped as a traceback).
    for _what, _val in (("STEP path", step_path.as_posix()),
                        ("solve directory", work.as_posix()),
                        ("job name", str(o["job_name"]))):
        try:
            str(_val).encode("ascii")
        except UnicodeEncodeError:
            return _finish(RC_REFUSED,
                           "the %s is not ASCII, which the Abaqus bridge "
                           "cannot carry: %s" % (_what, _val))

    budget = float(o["timeout_s"])
    job = str(o["job_name"])
    model = "Solve" + job
    part = "Part"
    inst = "Inst"
    tokens_base = {"MODEL_NAME": _q(model), "PART_NAME": _q(part),
                   "INST_NAME": _q(inst), "STEP_PATH": _q(step_path.as_posix()),
                   "JOB_NAME": _q(job), "WORK_DIR": _q(work.as_posix()),
                   "STEP_NAME": _q("Step-1"), "MEM_MB": "2048"}

    def _left():
        return max(30.0, budget - (time.time() - t0))

    # The optional proof is provided by the Agent CAD path, never by the LLM.
    # Standalone imported-STEP benchmarks remain a distinct entry point.
    handover = (opts or {}).get("handover_expected")
    handover_sha = (opts or {}).get("handover_sha256")
    if handover is not None or handover_sha is not None:
        import step_handover as HO
        try:
            if not handover or HO.digest(step_path) != handover_sha:
                return _finish(RC_REFUSED, "STEP handover digest mismatch")
        except OSError as exc:
            return _finish(RC_REFUSED, "STEP handover unavailable: " + str(exc))

    # ---- 0. working directory -----------------------------------------
    err = await _set_workdir(session, work.as_posix(), 60.0)
    if err:
        evidence["stages"]["workdir"] = {"ok": False, "error": err}
        _write()
        # not fatal: the products then land where Abaqus already is, and the
        # .sta poll below reports honestly that it found nothing.

    # ---- 1. import ----------------------------------------------------
    _say("import", "正在把 STEP 导入 Abaqus")
    evidence["stages"]["import"] = {"issued": True}
    data, err = await _kernel(session, _render(IMPORT_CODE, tokens_base), _left())
    evidence["stages"]["import"] = {"issued": True, "ok": err is None,
                                    "error": err, "data": data}
    _write()
    if err:
        await _cleanup(_left())
        return _finish(rc_for(err), "import: %s" % err)
    bbox = data.get("bbox_mm") or []
    # WRITE THE EVIDENCE FIRST, then judge.  The refusal used to return before
    # this line, so every import-time refusal carried a number ("5 cells") that
    # appeared nowhere as a checkable field -- measured 2026-11-26 by reading
    # the evidence files of all four refusals.
    cells = data.get("cells")
    per_cell = data.get("per_cell_volumes") or []
    evidence["import"] = {"cells": cells,
                          "per_cell_volumes": per_cell,
                          "volume_mm3": data.get("volume_mm3"),
                          "bbox_mm": bbox}
    _write()
    # The STEP's own form decides what a multi-cell import MEANS, so count the
    # entities in the file rather than inferring from the cell count.
    forms = step_solid_forms(step_path)
    modelled = handover.get("volume_mm3") if handover else modelled_volume(step_path)
    evidence["import"]["step_forms"] = forms
    evidence["import"]["modelled_volume_mm3"] = modelled
    _write()
    bad_cells = explain_cells(per_cell, forms, modelled)
    if bad_cells:
        await _cleanup(_left())
        return _finish(RC_REFUSED, "import: %s" % bad_cells)
    if cells is None:
        await _cleanup(_left())
        return _finish(RC_REFUSED,
                       "import: the kernel reported no cell count, so the "
                       "import cannot be trusted")

    if handover is not None:
        imported = dict(data, bodies=cells)
        failure = HO.compare_geometry(handover, imported)
        try:
            if HO.digest(step_path) != handover_sha:
                failure = "STEP changed during Abaqus import"
        except OSError:
            failure = "STEP unavailable after Abaqus import"
        evidence["import"]["handover_check"] = {"ok": failure is None, "reason": failure}
        _write()
        if failure:
            await _cleanup(_left())
            return _finish(RC_REFUSED, "CAD/CAE import mismatch: " + failure)

    # ---- 2. mesh ------------------------------------------------------
    seed = seed_from_bbox(bbox, o["seed_mm"])
    mat = o["material"]
    tokens = dict(tokens_base)
    fam_key = o["elem_type"]
    fam = o["family"]
    tokens.update({"MAT_NAME": _q(str(mat.get("name") or "steel")),
                   "E_MPA": repr(float(mat.get("E_mpa") or 210000.0)),
                   "NU": repr(float(mat["nu"])),
                   "RHO": repr(float(mat.get("rho_t_mm3") or 7.85e-9)),
                   "SEED": repr(float(seed)),
                   # The family, as bare kernel identifiers -- TET, FREE,
                   # ADVANCING_FRONT, C3D10 ... all of them are names the chunk
                   # already imports from abaqusConstants.
                   "ELEM_CODE": fam_key,
                   "ELEM_SHAPE": fam["shape"],
                   "TECHNIQUE": fam["technique"],
                   "ALGORITHM": fam["algorithm"],
                   "FAM_CORNERS": str(int(fam["corners"]))})
    _say("mesh", "正在划分%s网格（种子 %.2f mm）" % (fam["label"], seed))
    data, err = await _kernel(session, _render(MESH_CODE, tokens), _left())
    evidence["stages"]["mesh"] = {"ok": err is None, "error": err, "data": data}
    _write()
    if err:
        await _cleanup(_left())
        return _finish(rc_for(err), "mesh: %s" % mesh_error_text(fam_key, err))
    bad = check_elements(data, fam_key)
    # HOW WELL THE SEED RESOLVES THE WALL.  `thickness_est_mm` is 2V/A, the only
    # wall measure the importer gives cheaply; the bounding-box rule the seed
    # uses is exact only when the thinnest box extent IS the wall (measured
    # 2026-12-03: the seed exceeds 2x this estimate on 26 of 64 solved parts).
    wall_ratio, wall_note = wall_resolution(seed, data.get("thickness_est_mm"))
    evidence["mesh"] = {"elements": data.get("elements"),
                        "nodes": data.get("nodes"),
                        "elem_type": data.get("elem_type"),
                        "elem_types": data.get("elem_types"),
                        "family": fam_key,
                        "hex_frac": data.get("hex_frac"),
                        "seed_mm": seed,
                        "quality": data.get("quality"),
                        "area_total_mm2": data.get("area_total_mm2"),
                        "thickness_est_mm": data.get("thickness_est_mm"),
                        "seed_over_wall": (None if wall_ratio is None
                                           else round(wall_ratio, 4)),
                        "wall_note": wall_note or None}
    _write()
    if wall_note:
        _say("mesh", "壁厚分辨率：%s" % wall_note)
    if bad:
        await _cleanup(_left())
        return _finish(RC_REFUSED, "mesh: %s" % bad)

    # ---- 3. boundary conditions ---------------------------------------
    if not isinstance(bbox, (list, tuple)) or len(bbox) != 6 or not all(isinstance(v, (float, int)) and math.isfinite(v) for v in bbox) or not all(bbox[i+3] > bbox[i] for i in range(3)):
        await _cleanup(_left())
        return _finish(RC_REFUSED, "bc: invalid or degenerate imported bounding box")
    planes = bc_planes(bbox, fixed_face=o["fixed_face"])
    tokens.update({"AXIS": "xyz".index(o["fixed_face"][0]), "SIGN": 1 if o["fixed_face"].endswith("min") else -1, "ZMIN": repr(planes["zmin"]), "ZMAX": repr(planes["zmax"]),
                   "EPS": repr(planes["eps"]),
                   "SPAN": repr(float(planes["zmax"]) - float(planes["zmin"])),
                   "PRESSURE": repr(0.0 if extended else float(o["pressure_mpa"]))})
    if extended:
        tokens.update(FORCE_SPEC=repr({k:o[k] for k in ('load','fixed_region','loaded_region')}), BBOX=repr(list(bbox)))
        _say("bc", "正在解析实际几何选区及力载荷")
        template = FORCE_BC
    else:
        _say("bc", "正在加边界条件（%s 固定、%s %.6g MPa）" % (o["fixed_face"], o["loaded_face"], o["pressure_mpa"]))
        template = BC_CODE
    data, err = await _kernel(session, _render(template, tokens), _left())
    evidence["stages"]["bc"] = {"ok": err is None, "error": err, "data": data}
    _write()
    if err:
        await _cleanup(_left())
        return _finish(rc_for(err), "bc: %s" % err)
    evidence["bc"] = dict(data)
    if data.get("bc_fallback"):
        _write()
        await _cleanup(_left())
        return _finish(RC_REFUSED, "bc: " + str(data.get("note") or "no valid planar faces"))

    if callable(o.get('confirm_regions')):
        if not data.get('fixed_selection') or not data.get('loaded_selection') or (extended and data.get('load') != o['load']):
            await _cleanup(_left())
            return _finish(RC_REFUSED, 'bc: incomplete or inconsistent region evidence')
        if extended and o['load']['kind'] == 'reference_force':
            rp = data.get('reference_point')
            coupling = data.get('coupling')
            try:
                valid_rp = (isinstance(rp, dict) and type(rp.get('id')) is int and rp['id'] >= 0
                            and len(rp['point_mm']) == 3 and all(math.isfinite(x) for x in rp['point_mm'])
                            and len(rp['actual_point_mm']) == 3 and all(math.isfinite(x) for x in rp['actual_point_mm'])
                            and math.dist(rp['actual_point_mm'], rp['point_mm']) <= min(1e-3, max(1e-6, max(bbox[i+3]-bbox[i] for i in range(3))*1e-6))
                            and coupling == o['loaded_region']['coupling'])
                req = o['loaded_region']['reference_point']
                if valid_rp and req['kind'] == 'coordinate':
                    valid_rp = rp['point_mm'] == req['point_mm']
            except (KeyError, TypeError, ValueError, OverflowError):
                valid_rp = False
            if not valid_rp:
                await _cleanup(_left())
                return _finish(RC_REFUSED, 'bc: incomplete or inconsistent reference-point evidence')
        try:
            approved = await o['confirm_regions'](dict(data, model=model, instance=inst, bbox_mm=list(bbox), volume_mm3=evidence['import']['volume_mm3']))
        except Exception:
            approved = False
        evidence['region_approval'] = approved is True
        _write()
        if approved is not True:
            await _cleanup(_left())
            return _finish(RC_REFUSED, 'bc: actual selected regions not approved; job not submitted')

    # ---- 3b. wait for any solver THIS PROCESS left running ---------------
    # A previous part that hit the timeout budget left its standard.exe alive on
    # purpose (see the timeout branch).  Submitting now would start a second
    # solver in the same kernel and queue every bridge call behind the first --
    # a batch-wide hang from one slow part.  Wait for the lock to clear, bounded
    # by this part's own budget; a job whose .lck is gone is simply forgotten.
    waited_for = []
    wait_t0 = time.time()
    for wdir, old_job in list(_UNFINISHED.items()):
        lck = Path(wdir) / (str(old_job) + ".lck")
        if lck.exists():
            waited_for.append(str(old_job))
            _say("solve", "上一件的求解可能仍在运行，等它结束")
        while (lck.exists() and time.time() - wait_t0 < UNFINISHED_WAIT_S
               and _left() > 30.0):
            await asyncio.sleep(POLL_S)
        if lck.exists():
            evidence["previous_job_still_locked"] = {
                "work_dir": wdir, "job": old_job,
                "waited_s": round(time.time() - wait_t0, 1),
                "note": "a solver this process launched earlier still holds "
                        "its .lck after %.0f s of waiting; the shared Abaqus "
                        "kernel needs attention before more parts are run"
                        % UNFINISHED_WAIT_S}
            _write()
            # rc 7, not 9: this is not a statement about this part.  The part
            # was never submitted and its geometry was never judged.
            return _finish(RC_ENV,
                           "the Abaqus kernel still holds %s's .lck after "
                           "%.0f s: an earlier job is stuck, so this part was "
                           "not submitted.  Restart CAE (or the MCP bridge) "
                           "before running more parts."
                           % (old_job, UNFINISHED_WAIT_S))
        _UNFINISHED.pop(wdir, None)
    if waited_for:
        evidence["waited_for_previous_job"] = {
            "jobs": waited_for,
            "waited_s": round(time.time() - wait_t0, 1)}
        _write()

    # ---- 4. submit + watch + read -------------------------------------
    # THE PREVIOUS RUN'S PRODUCTS GO FIRST.  The work dir is created with
    # exist_ok and the default job name is "Solve", so without this a second
    # run into the same directory reads the old COMPLETED .sta on its first
    # poll and then gates on the old .odb (measured 2026-11-26: nothing in this
    # file ever removed one).  `clear_products` touches only <job>.*.
    cleared = clear_products(work, job)
    evidence["products_cleared"] = cleared
    _write()
    _say("solve", "正在提交求解")
    submitted_at = time.time()
    data, err = await _kernel(session, _render(SUBMIT_CODE, tokens), _left())
    evidence["stages"]["submit"] = {"ok": err is None, "error": err, "data": data}
    _write()
    sta = Path(str((data or {}).get("sta") or (work / (job + ".sta"))))
    if err:
        # A SUBMIT THAT RAISED MAY STILL HAVE LAUNCHED THE SOLVER.  Abaqus'
        # Job.submit() can raise after standard.exe is already running -- this
        # repo has it measured and written down (capabilities.json: "submit
        # 抛出的异常不等于动作没发生"), and the bridge's own kernel deadline can
        # expire while the chunk is still executing.  Deleting the model and the
        # job at that moment is wrong twice over: the run_python would queue
        # behind a live solve (the CAE freeze this file warns about) and it
        # would pull the model out from under a job that is writing its ODB.
        # So look at the disk first; only a submit that left nothing behind is
        # cleaned up.
        left = sorted(p.name for p in work.iterdir()
                      if p.is_file() and p.suffix.lower() in
                      (".lck", ".sta", ".log", ".msg", ".sim", ".dat"))
        evidence["submit_error_products"] = left
        _write()
        if not left:
            await _cleanup(_left())
            return _finish(rc_for(err), "submit: %s" % err)
        _say("solve", "提交报错但盘上已有作业产物，继续监视")
    evidence["submit"] = dict(data)

    # THE WATCH READS TWO FILES, NOT ONE.  Abaqus creates .sta only once the
    # first increment is written, so a job that dies in the input processor, in
    # the licence check, in the SIM database or at standard.exe's start-up
    # leaves NO .sta at all -- and a .sta-only watch cannot tell that from a
    # slow solve.  Measured 2026-11-26 on the four runs of _solve_sweep3 that
    # burned their entire 900 s budget (169cca, d4c2a6, 40c0bb, bb1f1f): each
    # had no .sta, each had a fatal line in .log/.msg ~15 min before the stage
    # gave up, and each was refused with "still running at the deadline" --
    # which was the one thing definitely not true.  Those four runs used about
    # 60 of that sweep's 75 wall-minutes.
    log_paths = [work / (job + ext) for ext in (".log", ".msg")]
    # Abaqus writes <job>.lck at submit and removes it at exit, so its presence
    # is the only "a solver is alive right now" signal this process has.
    lock_path = work / (job + ".lck")
    verdict = "running"
    log_state = "unknown"
    log_text = ""
    polls = 0
    while True:
        polls += 1
        # A .sta older than this call's submit is the PREVIOUS run's verdict.
        # `clear_products` should have removed it; this catches the file the OS
        # would not release (an ODB still mapped by CAE).
        if polls == 1 and stale_sta(sta, submitted_at):
            try:
                sta.unlink()
            except OSError:
                pass
            evidence["stale_sta_removed"] = sta.name
            _write()
        verdict = sta_verdict(read_tail(sta, 400))
        if verdict != "running":
            break
        now = time.time()
        fresh = "".join(read_tail(p, 80) for p in log_paths)
        if now - submitted_at >= LOG_GRACE_S:
            # A STABLE FATAL IS NOT ENOUGH.  24 of the 166 successful runs in the
            # corpus carry the lock-file fatal and then complete: Abaqus hits
            # "Detected lock file", logs "Abaqus/Analysis exited with errors",
            # RETRIES, and finishes 18 s after submit.  Inside that retry there
            # is a sub-second window where the fatal is the last line, and a 2 s
            # poll reading the same text twice would call it stable.  The
            # solver's own .lck is the tie-breaker: Abaqus writes it at submit
            # and removes it at exit, so a live job -- including one retrying --
            # holds it.  Death now needs a stable fatal AND no lock.
            log_state = log_verdict(fresh, stable=(fresh == log_text))
            log_text = fresh
            if log_state == "dead" and lock_path.exists():
                log_state = "dying"
                # A COUNT, not a flag: this can fire on several polls before a
                # job really dies, and a bare True left behind would contradict
                # the death verdict in the same file.
                held = evidence.get("driver_log_held_by_lock", 0) + 1
                evidence["driver_log_held_by_lock"] = held
            if log_state == "dead":
                tail = (fresh.strip().splitlines() or [""])[-1][:200]
                evidence["driver_log"] = {"verdict": "dead", "tail": tail,
                                          "polls": polls}
                _write()
                # The driver wrote "Abaqus/Analysis exited with errors" and
                # then ran its own wrap-up, so the solver is GONE: cleanup is
                # safe here and the refusal can name what actually happened.
                await _cleanup(_left())
                return _finish(RC_REFUSED,
                               "solve: the job died before writing a progress "
                               "increment (driver log: %s)" % tail)
        if now - t0 > budget:
            evidence["sta_tail"] = read_tail(sta, 12)
            evidence["driver_log"] = {"verdict": log_state,
                                      "tail": (log_text or "").strip()[-400:],
                                      "polls": polls}
            # NO cleanup here.  The job may still be RUNNING inside Abaqus, and
            # a run_python call would queue behind it -- which is exactly what
            # freezes the CAE window (measured twice; see the POLL_S note
            # above).  The model is left in place on purpose: it is the only
            # thing that can be inspected by hand afterwards.
            #
            # A TIMEOUT IS NOT A VERDICT ABOUT THE PART, and this reason must
            # not claim to know one: the driver log is quoted so a reader can
            # tell "slow" from "wedged" from "no log at all".
            running_note = ("the driver log shows no fatal line, so the solve "
                            "was most likely still running")
            if log_state == "dying":
                running_note = ("the driver log's last fatal is newer than "
                                "any completion, so the job was ending as this "
                                "deadline hit")
            evidence["stages"]["cleanup"] = {
                "ok": False, "skipped": True,
                "note": "job may still be running at the deadline; left for "
                        "inspection"}
            # Remember it, so the NEXT call in this process waits instead of
            # stacking a second solver on top of it.
            _UNFINISHED[work.as_posix()] = job
            return _finish(RC_TIMEOUT,
                           "solve: no terminal line in %s after %.0f s (%s; "
                           "last .sta: %r)"
                           % (sta.name, budget, running_note,
                              (read_tail(sta, 1) or "").strip()[:160]))
        await asyncio.sleep(POLL_S)
    evidence["sta"] = {"path": sta.as_posix(), "verdict": verdict,
                       "tail": read_tail(sta, 8), "polls": polls}
    _UNFINISHED.pop(work.as_posix(), None)
    _write()
    if verdict != "completed":
        await _cleanup(_left())
        return _finish(RC_REFUSED, "solve: %s (see %s)" % (verdict, sta.name))

    z0 = float(planes["zmin"])
    z1 = float(planes["zmax"])
    tokens.update({"ODB_PATH": _q((work / (job + ".odb")).as_posix()),
                   "Z_CUT": repr(z0 + (z1 - z0) * AWAY_BAND),
                   "FAM_CORNERS": str(int(o["family"]["corners"]))})

    # The .sta says COMPLETED before the ODB is closed, so wait for the file to
    # stop growing before opening it (see odb_settled).  `lock_path` is the one
    # the watch above uses -- the same file.
    odb_path = work / (job + ".odb")
    prev = None
    settled = False
    size = None
    wait_t0 = time.time()
    while True:
        settled, size = odb_settled(odb_path, prev, lock_path)
        if settled:
            break
        if time.time() - wait_t0 > min(120.0, _left()):
            # Fall through to the read anyway: a file that is still growing
            # produces the corrupted-database error, which the retry below
            # handles, and refusing to LOOK would waste a good solve.
            break
        prev = size
        await asyncio.sleep(POLL_S)
    evidence["odb_wait"] = {"settled": settled, "size": size,
                            "waited_s": round(time.time() - wait_t0, 1)}
    _write()

    _say("extract", "正在读取 ODB")
    data, err = await _kernel(session, _render(EXTRACT_CODE, tokens), _left())
    if err:
        # The job has FINISHED, so a first read that fails is almost always the
        # file moving under us rather than a bad solve.  Two shapes, both
        # measured 2026-11-26:
        #   "database file is corrupted" -- read while it was still being
        #       written (989 KB and growing);
        #   "no ODB at <path>" -- the file existed when the settle check looked
        #       and was momentarily gone when the kernel looked, because Abaqus
        #       rewrites the ODB under the same name at the end of a job.
        # One retry, after the file has had time to land.  If it fails again the
        # refusal stands: a second failure is not a race.
        evidence["extract_first_error"] = err[:400]
        evidence["extract_retry"] = True
        _write()
        await asyncio.sleep(8.0)
        data, err = await _kernel(session, _render(EXTRACT_CODE, tokens),
                                  _left())
    evidence["stages"]["extract"] = {"ok": err is None, "error": err, "data": data}
    _write()
    if err:
        await _cleanup(_left())
        return _finish(rc_for(err), "extract: %s" % err)
    measured = parse_result(data)
    if extended:
        # Legacy plane metrics have no meaning for arbitrary force regions.
        for k in ('max_mises_away_mpa','loaded_area_mesh_mm2','rf_z_sum_n','reaction_projected_n','reaction_axis','reaction_sign'):
            measured.pop(k,None)
        measured['load'] = o['load']
        measured['selected_regions'] = {k:evidence['bc'][k] for k in ('fixed_selection','loaded_selection')}
        measured['stress_note'] = 'Peak stresses at loads or clamps may be singular; not a strength criterion.'
        if o['load']['kind'] == 'reference_force':
            measured['reference_point'] = evidence['bc']['reference_point']
            measured['coupling'] = evidence['bc']['coupling']
    evidence["measured"] = measured
    if measured.get("max_mises_mpa") is None:
        await _cleanup(_left())
        return _finish(RC_REFUSED, "extract: the ODB carried no MISES field")

    # ---- the meshed-volume gate -----------------------------------------
    # Measured from the ODB, not from the part: `part.getVolume()` returns the
    # GEOMETRIC volume (a cylinder gave 6283.18497 at 132 elements and at
    # 22709), so a gate on it would compare the CAD volume with itself.  The
    # ODB holds the mesh that actually solved, and summing tet volumes there is
    # exact -- 8000.0000 mm3 with zero negative tets on the analytic box, while
    # the same sum over `part.elements` gave 2488 mm3 (67 of 176 tets negative),
    # i.e. the part-level node lookup is not usable for this.
    # A mesh covering part of the solid, or inside-out elements, solves happily,
    # reports a stress, and describes a different part; this is what catches it.
    cad_vol = evidence["import"].get("volume_mm3")
    mesh_vol = measured.get("mesh_volume_mm3")
    bad_vol = check_volume(cad_vol, mesh_vol)
    # SIGNED on purpose.  The gate reads the sign (shrink is expected, grow is
    # not), and an audit that recomputes (mesh-cad)/cad must land on the same
    # number -- a stored absolute value disagreed with every shrinking part.
    err_pct = None
    if mesh_vol is not None:
        try:
            err_pct = round(
                (float(mesh_vol) - float(cad_vol)) / float(cad_vol) * 100.0, 6)
        except (TypeError, ValueError, ZeroDivisionError):
            err_pct = None
    evidence["volume"] = {
        "checked": mesh_vol is not None,
        "cad_mm3": cad_vol, "mesh_mm3": mesh_vol,
        "err_pct": err_pct,
        "ok": not bad_vol, "reason": (bad_vol or None)}
    _write()
    if bad_vol:
        await _cleanup(_left())
        return _finish(RC_REFUSED, "volume: %s" % bad_vol)

    # ---- the load-balance gate -----------------------------------------
    # sum(RF_z) == pressure x (meshed loaded area) is an identity of the FE
    # equations, so it is a measurement of WHERE the pressure landed -- the one
    # failure a stress number cannot reveal.
    #
    # TWO DIFFERENT OUTCOMES, and the difference is deliberate.  A fallback BC
    # (below) IS skipped and recorded: nothing was loaded, so there is nothing
    # to balance.  An ODB that simply carries no RF field is a REFUSAL, not a
    # skip -- `check_balance(None, ...)` returns a reason and the part is
    # refused (pinned by runs/_solve_smoke.py).  A silent skip would turn
    # "cannot prove where the load landed" into rc 0, which is the false green
    # this stage exists to prevent.  It cannot fire on this stage's own jobs:
    # BC_CODE never overrides the field-output request, so the Abaqus default
    # PRESELECT includes RF (verified in a real .inp: "*Output, field,
    # variable=PRESELECT"), and 970 of 970 measured runs carried it.
    fallback = fallback_reason(evidence.get("bc"))
    if fallback:
        # The fallback fixes the whole part and applies NO load.  That job does
        # solve and does produce a stress field -- a field of zero, which is not
        # the analysis anyone asked for.  rc 0 means "the agreed convention ran
        # and the numbers describe it", so this is a REFUSAL.
        evidence["balance"] = {"checked": False,
                               "note": "no load was applied (bc_fallback)"}
        _write()
        await _cleanup(_left())
        return _finish(RC_REFUSED, "bc: %s" % fallback)
    if extended:
        rf = measured.get('reaction_vector_n')
        applied = o['load']['force_n']
        bad = check_vector_balance(rf, applied, BALANCE_TOL_PCT)
        evidence['balance'] = {'checked': rf is not None, 'reaction_vector_n': rf,
                               'applied_force_n': applied, 'ok': not bad, 'reason': bad or None}
        strain, note = small_strain(measured.get('max_u_mm'), math.hypot(*(bbox[i+3]-bbox[i] for i in range(3))))
        evidence['small_strain'] = {'u_over_diag': strain, 'note': note or None}
        _write()
        await _cleanup(min(120.0, _left()))
        return _finish(RC_REFUSED if bad else RC_OK, 'balance: '+bad if bad else None, measured)
    # ---- two things the balance identity cannot see ---------------------
    # 1. how much of the loaded area came from the mesh, not from the face:
    #    the identity RF == P x meshed area holds even when the mesh has
    #    spread the pressure onto the sloped faces beside the flat top.
    ratio, area_note = area_ratio(evidence["bc"].get("area_hi_mm2"),
                                  measured.get("loaded_area_mesh_mm2"))
    evidence["area_ratio"] = {"ratio": (None if ratio is None
                                        else round(ratio, 6)),
                              "note": area_note or None}
    # 2. whether a LINEAR solve (nlgeom=OFF) can describe this response at all.
    bbox = evidence.get("import", {}).get("bbox_mm") or []
    diag = None
    if len(bbox) == 6:
        diag = ((bbox[3] - bbox[0]) ** 2 + (bbox[4] - bbox[1]) ** 2
                + (bbox[5] - bbox[2]) ** 2) ** 0.5
    strain, strain_note = small_strain(measured.get("max_u_mm"), diag)
    evidence["small_strain"] = {
        "u_over_diag": (None if strain is None else round(strain, 8)),
        "diag_mm": diag, "note": strain_note or None}
    if area_note:
        _say("check", "受载面分辨率：%s" % area_note)
    if strain_note:
        _say("check", "线性假设：%s" % strain_note)
    _write()
    projected_rf = measured.get("reaction_projected_n")
    if projected_rf is None and o["fixed_face"] == "zmin":
        projected_rf = measured.get("rf_z_sum_n")  # legacy default evidence
    bad = check_balance(projected_rf,
                        o["pressure_mpa"],
                        measured.get("loaded_area_mesh_mm2"))
    if o["fixed_face"] != "zmin" and (measured.get("reaction_axis") != o["fixed_face"][0] or measured.get("reaction_sign") != (1 if o["fixed_face"].endswith("min") else -1)):
        bad = "reaction axis/sign not confirmed by ODB extraction"

    # Prefer signed vector equilibrium for current jobs. Legacy noninteractive
    # callers with historical mock evidence may lack the new vector field.
    pressure_vector = measured.get('reaction_vector_n')
    pressure_applied = None
    if not bad and (pressure_vector is not None or callable(o.get('confirm_regions'))):
        pressure_applied = [0.0,0.0,0.0]
        pressure_applied['xyz'.index(o['fixed_face'][0])] = -(1 if o['fixed_face'].endswith('min') else -1) * o['pressure_mpa'] * measured['loaded_area_mesh_mm2']
        bad = check_vector_balance(pressure_vector, pressure_applied, BALANCE_TOL_PCT)
    evidence["balance"] = {
        "reaction_vector_n": pressure_vector, "applied_force_n": pressure_applied,
        "checked": projected_rf is not None
                   and measured.get("loaded_area_mesh_mm2") is not None,
        "rf_z_sum_n": measured.get("rf_z_sum_n"),
        "reaction_projected_n": projected_rf,
        "reaction_axis": o["fixed_face"][0],
        "reaction_sign": 1 if o["fixed_face"].endswith("min") else -1,
        "loaded_area_mesh_mm2": measured.get("loaded_area_mesh_mm2"),
        "cad_area_hi_mm2": evidence.get("bc", {}).get("area_hi_mm2"),
        "pressure_mpa": o["pressure_mpa"],
        "want_n": (None if measured.get("loaded_area_mesh_mm2") is None
                   else o["pressure_mpa"] * measured["loaded_area_mesh_mm2"]),
        "ok": not bad, "reason": (bad or None)}
    _write()

    if bad:
        await _cleanup(_left())
        return _finish(RC_REFUSED, "balance: %s" % bad)

    await _cleanup(min(120.0, _left()))
    return _finish(RC_OK, None, measured)
