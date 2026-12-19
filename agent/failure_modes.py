# -*- coding: utf-8 -*-
"""Failure classification and repair planning (knife 4).

PURE LOGIC.  This module imports no Abaqus, no bridge, no ``workflow``, and it
never touches the disk or the clock.  Input is a ``Signals`` dict of text blobs
plus file facts; output is a diagnosis dict or a repair plan.  That is the whole
contract.

Why it has to stay pure
-----------------------
1. **The injection harness reuses the production classifier.**  A real run
   builds ``Signals`` from three files on disk; an injected run builds the same
   ``Signals`` from a fixture.  Both then walk the SAME lines of decision code.
   If this module read the disk itself, injection could only work by fabricating
   files in a run directory -- and a fabricated file is indistinguishable from a
   real one afterwards, which is exactly what ``[SIMULATED]`` exists to prevent.
2. **The matrix must run in milliseconds.**  Twenty fixtures against nine kinds
   is part of the standing selftest; a module that sleeps or stats files cannot
   be in that loop.
3. **N6, N7 and N8 share one needle table.**  Knife 3 shipped two independent
   driver checks (N7's poll loop and N8's scan) and they drifted.  One table,
   one order, one owner.

Decision order is a correctness invariant
-----------------------------------------
``DECISION_ORDER`` lives in code, not in ``workflow_policy.json``.  Operators may
retune thresholds; they must not be able to configure the knife-3 bug back in
(a completed job diagnosed as a convergence failure because an old ``.msg``
still said ``TIME INCREMENT``).  The order below is argued needle by needle
where each matcher is defined.

Channels are structural, not a convention
-----------------------------------------
``NEEDLES`` declares, per kind, which file may testify for it.  ``.log`` never
feeds the mesh or convergence scan: those are the solver's own words in
``.msg``/``.sta``, and a ``.log`` that mentions DISTORTION is talking about the
driver, not the mesh.  Knife 3 stated this in a comment; here it is enforced by
the data.
"""

import copy

__all__ = [
    "DECISION_ORDER", "ROUTES", "NEEDLES", "ACTIONS", "FIXTURES",
    "DRIVER_FATAL", "signals", "classify", "fast_fail", "plan_repair",
    "select_step", "fixture", "is_hard_failure",
]


# --------------------------------------------------------------------------
# decision order -- the one place the priority is written down
# --------------------------------------------------------------------------
#: Highest priority first.  Every kind here has a matcher in ``_MATCHERS``.
DECISION_ORDER = (
    "ok",
    "memory",
    "license",
    "stall",
    "driver",
    "mesh",
    "convergence",
    "silent",
    "unknown",
)

#: kind -> (route, target station, retry counter).  ``counter=None`` means "do
#: not spend a retry budget": either the run continues (ok) or a human must look
#: (stall / unknown).
#:
#: The route strings ``ok``/``d``/``a``/``b``/``c1``/``c2`` are frozen: knife 1-3
#: assertions read them straight out of ``state.json``.  ``m``/``l``/``s`` are
#: new in knife 4.
ROUTES = {
    "ok":          ("ok",  "N9",  None),
    "memory":      ("m",   "N6",  "solve"),
    "license":     ("l",   "N6",  "solve"),
    "stall":       ("s",   "N12", None),
    "driver":      ("d",   "N6",  "solve"),
    "mesh":        ("a",   "N4b", "mesh"),
    "convergence": ("b",   "N6",  "solve"),
    "silent":      ("c1",  "N6",  "solve"),
    "unknown":     ("c2",  "N12", None),
}


# --------------------------------------------------------------------------
# needles
# --------------------------------------------------------------------------
#: Driver-layer fatal signatures.  Every one of these is quoted from a real
#: Abaqus 2020 output:
#:
#:   runs/2026-10-22_phase5_wf3/hex_run/PlateHoleHex.log
#:     "Abaqus Error: Unable to delete file(s) (['...'],). Please check ..."
#:     "driverExceptions.FileDeletionError: ['...\\PlateHoleHex.023']"
#:   runs/2026-10-20_phase2_accept/sa_probe_bg/CubeDemo.log
#:     "Abaqus Error: Analysis Input File Processor exited with an error."
#:
#: A healthy log ends with "Abaqus JOB <name> COMPLETED" and carries none of
#: these.  "COMPLETED" in ``.log`` is deliberately NOT a success signal -- only
#: ``.sta`` may prove a solve finished.
#:
#: Order is a readability choice, not a priority one (every needle here means the
#: same thing: the driver died).  ``_scan`` reports the FIRST hit as the evidence
#: line, so the human-readable message is listed before the exception repr --
#: "Abaqus Error: Unable to delete file(s)" tells an operator more than
#: "driverExceptions.FileDeletionError: ['...']" does.
DRIVER_FATAL = (
    "UNABLE TO DELETE FILE",
    "ABAQUS ERROR:",
    "EXITED WITH ERROR",
    "DRIVEREXCEPTIONS.",
    "FILEDELETIONERROR",
)

#: kind -> {channels, needles, confidence, provenance}
#:
#: ``channels`` is the load-bearing field: only those files may testify for the
#: kind.  ``confidence`` is honest about how the needle was obtained --
#: ``verified`` means a real product on this machine contains it, ``provisional``
#: means it was written from documentation and has never been observed here.
NEEDLES = {
    "memory": {
        "channels": ("log", "dat", "msg"),
        "needles": (
            "FAILED TO ALLOCATE MEMORY",
            "THE REQUESTED MEMORY CANNOT BE ALLOCATED",
            "INSUFFICIENT MEMORY",
            "OUT OF MEMORY",
            "MEMORY ALLOCATION FAILED",
            "ERROR IN ALLOCATING",
            "UNABLE TO ALLOCATE MEMORY",
        ),
        # VERIFIED 2026-11-03.  The first needle is the wording the solver
        # actually uses on this machine:
        #   *** Error:ABAQUS/Standard rank  0 failed to allocate memory
        # (runs/2026-11-03_knife13/R_cal/PlateHoleHex_M3.log, and the same line in
        # its .exception file under <Description>).  The six provisional needles
        # above it were written from documentation and NONE of them match that
        # sentence -- "MEMORY ALLOCATION FAILED" is not "FAILED TO ALLOCATE
        # MEMORY" -- so the death fell through to the ``driver`` needle
        # ("ABAQUS ERROR:") and the memory repair ladder never ran: the run
        # stopped at a human with 1.4 GB of commit free, when halving the request
        # to 1024 MB is exactly the rung that existed for it.
        "confidence": "verified",
        # Knife 4, 2026-10-26 -- a decisive negative result, recorded so nobody
        # spends a run on it again: `job.memory` CANNOT manufacture this failure
        # in either direction.  Abaqus treats it as an upper bound and degrades
        # to out-of-core I/O instead of dying:
        #   R3_memory  memory='1000000MB' (1 TB) -> ran and COMPLETED;
        #   R3b        memory='64MB' (model min 132 MB) -> ran and COMPLETED,
        #              .dat note 5: "THE ACTUAL USAGE OF MEMORY AND OF DISK SPACE
        #              FOR SCRATCH DATA WILL DEPEND ON THIS UPPER LIMIT".
        # A real memory death needs the MACHINE to be unable to back an
        # allocation (the 2026-10 incident: CAE holding 23.6 GB while the job
        # asked for '90 PERCENT'), i.e. it is not reachable from a job option.
        # That asymmetry is why the ladder only ever LOWERS the request: a lower
        # ceiling makes the solver spill blocks to disk (R3b proves it still
        # completes), so it is a real escape from a machine that cannot back the
        # ask, not a way to provoke one.
        "provenance": ("runs/2026-11-03_knife13/R_cal (the verified wording, "
                       "2026-11-03); project memory 2026-10 note 13 (pre.exe could "
                       "not get 256 MB); runs/2026-10-26_knife4/R3_memory + "
                       "R3b_memory_small are the negative results"),
    },
    "license": {
        # Only .log: a token checkout failure happens in the launcher/driver
        # stage, so the solver never starts and .sta/.msg do not exist.
        "channels": ("log",),
        "needles": (
            "COULD NOT BE CHECKED OUT",
            "COULD NOT OBTAIN",
            "LICENSE ERROR",
            "LICENSE QUEUE",
            "ALL LICENSES ARE IN USE",
            "WAITING FOR A LICENSE",
            "NO LICENSES AVAILABLE",
        ),
        # NOTE the deliberate absence of a bare "LICENSE" needle: a healthy log
        # says "Abaqus License Manager checked out the following license", so a
        # bare word would route every successful run to the license branch.
        "confidence": "provisional",
        "provenance": "synthetic; this repo has never recorded a license failure",
    },
    "driver": {
        "channels": ("log",),
        "needles": DRIVER_FATAL,
        "confidence": "verified",
        "provenance": "runs/2026-10-22_phase5_wf3/hex_run/PlateHoleHex.log",
    },
    "mesh": {
        # The solver's own words.  .log is excluded on purpose.
        "channels": ("msg", "sta"),
        "needles": (
            "DISTORTION",
            "NEGATIVE JACOBIAN",
            "BAD MESH",
        ),
        "confidence": "verified",
        "provenance": "knife 3 _FAILURE_ROUTES route a (unchanged needles)",
    },
    "convergence": {
        "channels": ("msg", "sta"),
        "needles": (
            "TOO MANY ATTEMPTS",
            "TIME INCREMENT",
            "CONVERGENCE",
        ),
        "confidence": "verified",
        "provenance": "knife 3 _FAILURE_ROUTES route b (unchanged needles)",
    },
}


# --------------------------------------------------------------------------
# signals
# --------------------------------------------------------------------------
_SIGNAL_DEFAULTS = {
    "sta_text": "", "msg_text": "", "log_text": "", "dat_text": "",
    "sta_flags": [], "msg_flags": [], "log_flags": [],
    "sta_exists": False, "msg_exists": False, "log_exists": False,
    "lck_exists": False,
    # None means "not reported by the reader", which is different from 0.
    "sta_bytes": None, "msg_bytes": None, "log_bytes": None,
    "job": {}, "stall": None,
    # "solve" for a submitted job, "pre_submit" for the N5 mesh gate.  The
    # classifier does not branch on it today; it is carried so a diagnosis can
    # say where it came from without inventing a second code path.
    "stage": "solve",
}


def signals(**kw):
    """Build a Signals dict.

    Every key has a default, so ``signals()`` is itself a fixture: the empty
    directory that produces ``silent`` (c1).
    """
    out = {k: (copy.copy(v) if isinstance(v, (list, dict)) else v)
           for k, v in _SIGNAL_DEFAULTS.items()}
    out.update(kw)
    return out


def _up(sig, channel):
    return str(sig.get("%s_text" % channel) or "").upper()


def _scan(sig, kind):
    """First needle hit for ``kind``, restricted to that kind's channels."""
    spec = NEEDLES.get(kind) or {}
    for channel in (spec.get("channels") or ()):
        text = _up(sig, channel)
        if not text:
            continue
        for needle in (spec.get("needles") or ()):
            if needle in text:
                return {"needle": needle, "channel": channel,
                        # Evidence is quoted from the ORIGINAL case text: this
                        # string ends up in a Chinese notice, and "Unable to
                        # delete file" reads as Abaqus wrote it, while
                        # "UNABLE TO DELETE FILE" reads as us shouting.
                        "evidence": _evidence_line(
                            str(sig.get("%s_text" % channel) or ""), needle),
                        "confidence": spec.get("confidence") or "high"}
    return None


def _evidence_line(text, needle):
    """The offending line, condensed; falls back to the needle itself."""
    for line in (text or "").splitlines():
        if needle in line.upper():
            return " ".join(line.split())[:180]
    return needle


def _sta_completed(sig):
    flags = sig.get("sta_flags") or []
    if "error" in flags or "aborted" in flags:
        return False
    text = _up(sig, "sta")
    if "THE ANALYSIS HAS COMPLETED SUCCESSFULLY" in text:
        return True
    return ("completed" in flags)


# --------------------------------------------------------------------------
# matchers -- one per kind, in DECISION_ORDER order
# --------------------------------------------------------------------------
def _m_ok(sig, policy):
    """A finished solve outranks everything else on disk.

    Rationale: only ``.sta`` can prove a solve finished; every other file may be
    stale.  Knife 3 fixed a real bug where an old ``.msg`` still carrying
    ``TIME INCREMENT`` routed a COMPLETED job back to a re-solve.

    A driver string in ``.log`` vetoes ``ok`` here -- this is N8's view (it wants
    a clean scene before trusting the ODB).  N7 is deliberately looser: it stops
    polling the moment ``.sta`` says COMPLETED, because a half-written log must
    not keep a finished job in the monitor loop.
    """
    if not _sta_completed(sig):
        return None
    if _scan(sig, "driver"):
        return None
    return {"evidence": "sta completed on disk", "confidence": "verified"}


def _m_memory(sig, policy):
    """Out-of-memory death in the pre/driver stage.

    Position argument (why before driver): Abaqus writes this as
    ``Abaqus Error: THE REQUESTED MEMORY CANNOT BE ALLOCATED``, and one of the
    driver needles is ``ABAQUS ERROR:``.  With driver first, a memory death would
    be routed as ``d`` -- clean up and resubmit UNCHANGED -- so the same oversized
    request fails again, burning the whole ``solve`` budget and finally landing in
    N12 with the wrong reason.

    Position argument (why before silent): a memory death usually leaves no
    ``.sta`` and no ``.msg`` at all, which is precisely the silent (c1) shape.
    """
    return _scan(sig, "memory")


def _m_license(sig, policy):
    """Token checkout failure.  Same two ordering arguments as memory."""
    return _scan(sig, "license")


def _m_stall(sig, policy):
    """No progress on disk while the lock is still held.

    Position argument (why before driver): the driver branch means "clean up and
    resubmit", but a stalled job may still be WRITING.  Deleting its files would
    corrupt them and could start a second solver on the same directory.  The
    conservative verdict has to win.

    Position argument (why before mesh/convergence): a stalled job's ``.msg``
    naturally contains ``TIME INCREMENT REQUIRED IS LESS THAN THE MINIMUM`` (the
    real file runs/2026-10-22_phase5_wf3/hex_run/PlateHoleHex.msg does).  Judging
    convergence first would kill a job that is merely slow.

    ``lck_exists`` is required as well as the upstream ``stuck`` flag: a stall
    with no lock is not a stall (the process is gone), it is a driver death or a
    silent death, and those have repair actions.
    """
    stall = sig.get("stall") or {}
    if not stall.get("stuck"):
        return None
    if not sig.get("lck_exists"):
        return None
    detail = "no file growth for %ss (%s static polls)" % (
        _fmt(stall.get("window_s")), stall.get("static_polls"))
    age = stall.get("bridge_age_s")
    if age is not None:
        detail += "; bridge log idle %ss" % _fmt(age)
    return {"evidence": detail, "confidence": "medium"}


def _m_driver(sig, policy):
    """Driver-layer death: the solver never started.

    Because the solver never ran, any mesh/convergence keyword on disk can only
    be a leftover -- that is why this outranks mesh and convergence.
    """
    return _scan(sig, "driver")


def _m_mesh(sig, policy):
    """Mesh distortion.  Outranks convergence: distortion manufactures
    convergence noise, so the root cause is the mesh."""
    return _scan(sig, "mesh")


def _m_convergence(sig, policy):
    """Iteration failure.  Only the solve side can repair it."""
    return _scan(sig, "convergence")


def _m_silent(sig, policy):
    """The process came up and wrote nothing at all.

    Both files must be ABSENT -- an empty ``.sta`` is still a file, and a job that
    wrote an empty ``.sta`` is a different (c2) story worth a human look.
    """
    if sig.get("sta_exists") or sig.get("msg_exists"):
        return None
    return {"evidence": "(no .sta, no .msg)", "confidence": "medium"}


def _m_unknown(sig, policy):
    """Always matches: the fallback.  ``counter=None`` so it never burns budget."""
    return {"evidence": "(no known pattern)", "confidence": "low"}


_MATCHERS = {
    "ok": _m_ok,
    "memory": _m_memory,
    "license": _m_license,
    "stall": _m_stall,
    "driver": _m_driver,
    "mesh": _m_mesh,
    "convergence": _m_convergence,
    "silent": _m_silent,
    "unknown": _m_unknown,
}


def _fmt(v):
    try:
        return "%.0f" % float(v)
    except (TypeError, ValueError):
        return "?"


# --------------------------------------------------------------------------
# classify
# --------------------------------------------------------------------------
def _diag(kind, hit=None):
    route, target, counter = ROUTES[kind]
    hit = hit or {}
    return {
        "kind": kind,
        "route": route,
        "target": target,
        "counter": counter,
        "evidence": hit.get("evidence") or "(no known pattern)",
        "needle": hit.get("needle") or "",
        "channel": hit.get("channel") or "",
        "order_index": DECISION_ORDER.index(kind),
        "confidence": hit.get("confidence") or "high",
    }


def classify(sig, policy=None):
    """Walk ``DECISION_ORDER`` and return the first match.

    Deterministic by construction: no clock, no I/O, no randomness, and the
    iteration order is a module constant.  Two calls on the same Signals are
    equal -- a selftest asserts exactly that.
    """
    sig = sig or {}
    for kind in DECISION_ORDER:
        hit = _MATCHERS[kind](sig, policy)
        if hit:
            return _diag(kind, hit)
    return _diag("unknown")


def fast_fail(sig, policy=None):
    """N7's early exit: memory / license / driver, on a consistent scene only.

    Knife 3 learned that a driver needle alone must never kill a job: the scene
    has to agree (no ``.sta``, no ``.lck``, and this submission provably cleaned
    the directory first).  Knife 4 gives memory and license the same treatment,
    so a memory death also stops in the first second instead of waiting out the
    full ``timeout_s``.

    Returns a diagnosis dict, or None when nothing matched or the scene does not
    support an early verdict.
    """
    for kind in ("memory", "license", "driver"):
        hit = _MATCHERS[kind](sig, policy)
        if not hit:
            continue
        if sig.get("sta_exists") or sig.get("lck_exists"):
            return None
        job = sig.get("job") or {}
        if not (job.get("clean_ok") is True and job.get("submit_ts")):
            return None
        return _diag(kind, hit)
    return None


def is_hard_failure(diagnosis):
    """True when the diagnosis ends the automated path (a human must look)."""
    return ((diagnosis or {}).get("counter")) is None and \
        (diagnosis or {}).get("kind") not in ("ok", None)


# --------------------------------------------------------------------------
# repair ladders
# --------------------------------------------------------------------------
#: Every action a ladder may name.  ``plan_repair`` raises on anything else --
#: a typo in policy must fail loudly, not silently degrade to "do nothing".
ACTIONS = (
    "none",          # budget spent or nothing to change
    "preset",        # switch the N4b mesh preset
    "seed_scale",    # multiply the spec seeds
    "memory_mb",     # set an absolute solver memory request
    "step_control",  # in-place Step-1 increment/stabilization change
    "wait",          # sleep once, resubmit unchanged
)

_DEFAULT_STEPS = ({"action": "none", "why": "no ladder declared for this kind"},)


def select_step(steps, attempt):
    """Pick the ladder rung for ``attempt`` (1-based).

    The ladder is an ordered table, so "first retry swaps the preset, second
    retry refines the seed" is expressed as data.  There is no ``if attempt == 1``
    anywhere in the code -- which is what lets the policy be retuned without a
    code change, and lets a selftest replay every rung.
    """
    steps = list(steps or _DEFAULT_STEPS)
    if not steps:
        steps = list(_DEFAULT_STEPS)
    try:
        n = int(attempt)
    except (TypeError, ValueError):
        n = 1
    idx = min(max(n, 1), len(steps)) - 1
    step = dict(steps[idx])
    action = step.get("action") or "none"
    if action not in ACTIONS:
        raise ValueError("unknown repair action %r (declared actions: %s)"
                         % (action, ", ".join(ACTIONS)))
    return step


_CALIBRATION_NOTE = {
    "preset": ("the effective mesh recipe changed -- the calibrated reference "
               "values only apply to the recipe they were measured on"),
    "seed_scale": ("the mesh signature changes with the seed -- the calibrated "
                   "reference values and the L2 convergence evidence no longer "
                   "describe this mesh"),
}


def plan_repair(diagnosis, attempt, policy, current=None):
    """Turn (diagnosis, attempt) into a concrete change set.

    ``current`` is an optional plain dict describing the state the change applies
    to: ``{"preset", "seed", "seed_arc", "memory_mb", "elem_type"}``.  It is only
    used to fill in the ``from`` half of ``changes``; the plan is decidable
    without it, so a caller that has no state yet still gets a valid plan.

    Returns a dict; ``applicable`` is False when the ladder says "none".
    """
    diag = diagnosis or {}
    kind = diag.get("kind") or "unknown"
    cur = dict(current or {})
    block = ((policy or {}).get("repair") or {}).get(kind) or {}
    step = select_step(block.get("steps"), attempt)
    action = step.get("action") or "none"
    changes = []

    def add(field, old, new):
        changes.append({"field": field, "from": old, "to": new})

    if action == "preset":
        add("mesh_preset", cur.get("preset"), step.get("to"))
    elif action == "seed_scale":
        for key, field in (("seed", "seed"), ("arc", "seed_arc")):
            factor = step.get(key)
            if factor is None:
                continue
            base = cur.get(field)
            try:
                new = round(float(base) * float(factor), 10) if base is not None else None
            except (TypeError, ValueError):
                new = None
            add(field, base, new)
    elif action == "memory_mb":
        add("job_memory_mb", cur.get("memory_mb"), step.get("value"))
    elif action == "step_control":
        add("step.initial_inc", None, step.get("initial_inc"))
        add("step.min_inc", None, step.get("min_inc"))
        if step.get("stabilize"):
            add("step.stabilization", None, True)
    # "wait" and "none" change no parameter on purpose: the repair IS the wait,
    # or there is no honest repair left.

    return {
        "kind": kind,
        "action": action,
        "params": dict((k, v) for k, v in step.items()
                       if k not in ("action", "why")),
        "why": step.get("why") or "",
        "changes": changes,
        "calibration_impact": _CALIBRATION_NOTE.get(action),
        "applicable": action != "none",
        "attempt": attempt,
    }


# --------------------------------------------------------------------------
# fixtures -- injection and offline matrix share the same corpus
# --------------------------------------------------------------------------
#: Each entry: ``signals(**kw)`` kwargs plus the kind a correct classifier must
#: answer with.  ``source`` records where the text came from, because a fixture
#: invented from memory is weaker evidence than one quoted from a real product
#: and the reader deserves to know which is which.
FIXTURES = {
    "ok_clean": {
        "expect": "ok",
        "source": "synthetic",
        "signals": {
            "sta_text": "THE ANALYSIS HAS COMPLETED SUCCESSFULLY",
            "sta_exists": True, "sta_flags": ["completed"],
            "msg_text": "JOB TIME SUMMARY\nTOTAL CPU TIME = 15.600",
            "msg_exists": True,
            "log_text": "Abaqus JOB PlateHoleHex COMPLETED",
            "log_exists": True, "lck_exists": False,
        },
    },
    "ok_with_stale_memory_line": {
        "expect": "ok",
        "source": ("synthetic; the stale-file trap knife 3 fixed.  The line has no "
                   "'Abaqus Error:' prefix on purpose -- with it the fixture would "
                   "also hit the driver needle and test a different rule"),
        "signals": {
            "sta_text": "THE ANALYSIS HAS COMPLETED SUCCESSFULLY",
            "sta_exists": True, "sta_flags": ["completed"],
            "msg_exists": True,
            "log_text": ("Run pre.exe\n"
                         "THE REQUESTED MEMORY CANNOT BE ALLOCATED\n"
                         "Abaqus JOB PlateHoleHex COMPLETED"),
            "log_exists": True,
        },
    },
    "completed_but_driver_string_in_log": {
        "expect": "driver",
        "source": ("synthetic; N8's view.  N7 deliberately answers COMPLETED here "
                   "-- see _m_ok"),
        "signals": {
            "sta_text": "THE ANALYSIS HAS COMPLETED SUCCESSFULLY",
            "sta_exists": True, "sta_flags": ["completed"],
            "msg_exists": True,
            "log_text": "Abaqus Error: Unable to delete file(s) (['x.msg',],).",
            "log_exists": True,
        },
    },
    "memory_death_solver_rank0": {
        "expect": "memory",
        "source": ("VERIFIED 2026-11-03 -- copied verbatim from "
                   "runs/2026-11-03_knife13/R_cal/PlateHoleHex_M3.log.  Note what it "
                   "does NOT say: not \"MEMORY ALLOCATION FAILED\", not \"UNABLE TO "
                   "ALLOCATE MEMORY\".  The model fits inside its own 2 GB ceiling; "
                   "Windows could not back the NEXT 1 MB because the machine's "
                   "commit limit was spent by an 18.8 GB CAE session.  The trailing "
                   "driver line is kept on purpose: memory must win over it."),
        "signals": {
            "log_text": ("Begin Abaqus/Standard Analysis\n"
                         "Run standard.exe\n"
                         "\n"
                         "*** Error:ABAQUS/Standard rank  0 failed to allocate memory\n"
                         "\n"
                         "*** ERROR CATEGORY:  SOLVER\n"
                         "\n"
                         "Abaqus Error: Abaqus/Standard Analysis exited with an error "
                         "- Please see the \n"
                         "message file for possible error messages if the file exists."),
            "log_exists": True,
        },
    },
    "memory_death_no_sta": {
        "expect": "memory",
        "source": ("NEEDLE PROVISIONAL -- wording from project memory, no product "
                   "kept.  R3 produces the real one."),
        "signals": {
            "log_text": ("Abaqus JOB PlateHoleHex\n"
                         "Run pre.exe\n"
                         "Abaqus Error: THE REQUESTED MEMORY CANNOT BE ALLOCATED"),
            "log_exists": True,
        },
    },
    "memory_death_with_sta_error": {
        "expect": "memory",
        "source": "synthetic",
        "signals": {
            "sta_text": " ***ERROR: MEMORY",
            "sta_exists": True, "sta_flags": ["error"],
            "msg_text": "***ERROR: INSUFFICIENT MEMORY FOR THE ANALYSIS",
            "msg_exists": True,
            "log_text": "Abaqus Error: THE REQUESTED MEMORY CANNOT BE ALLOCATED",
            "log_exists": True,
        },
    },
    "license_no_sta": {
        "expect": "license",
        "source": "SYNTHETIC -- this repo has never recorded a license failure",
        "signals": {
            "log_text": ("Abaqus Error: The following licenses could not be "
                         "checked out:\nAbaqus/Standard Analysis"),
            "log_exists": True,
        },
    },
    "license_healthy_line_is_not_a_failure": {
        "expect": "silent",
        "source": ("synthetic; guards the bare-'LICENSE' needle that would route "
                   "every healthy run to the license branch"),
        "signals": {
            "log_text": ("Abaqus License Manager checked out the following license:\n"
                         "Abaqus/Standard Analysis"),
            "log_exists": True,
        },
    },
    "driver_filedelete": {
        "expect": "driver",
        "source": "runs/2026-10-22_phase5_wf3/hex_run/PlateHoleHex.log",
        "signals": {
            "log_text": (r"Abaqus Error: Unable to delete file(s) "
                         r"(['<repo>\runs\phase5_wf3\hex_run"
                         r"\PlateHoleHex.msg',],). Please check that you have file "
                         "ownership and permissions for removal.\n"
                         r"driverExceptions.FileDeletionError: "
                         r"['<repo>\runs\phase5_wf3\hex_run"
                         r"\PlateHoleHex.023']"),
            "log_exists": True,
        },
    },
    "driver_pre_exit": {
        "expect": "driver",
        "source": "runs/2026-10-20_phase2_accept/sa_probe_bg/CubeDemo.log",
        "signals": {
            "log_text": ("Begin Analysis Input File Processor\n"
                         "Run pre.exe\n"
                         "Abaqus Error: Analysis Input File Processor exited with "
                         "an error."),
            "log_exists": True,
        },
    },
    "mesh_distortion": {
        "expect": "mesh",
        "source": "synthetic",
        "signals": {
            "msg_text": " ***ERROR: EXCESSIVE DISTORTION AT 12 ELEMENTS",
            "msg_exists": True,
            "sta_exists": False,
        },
    },
    "mesh_outranks_convergence": {
        "expect": "mesh",
        "source": "synthetic (both keywords present in the same .msg)",
        "signals": {
            "msg_text": (" ***ERROR: EXCESSIVE DISTORTION AT 12 ELEMENTS\n"
                         " ***WARNING: TIME INCREMENT REQUIRED IS LESS THAN THE MINIMUM"),
            "msg_exists": True,
        },
    },
    "convergence_too_many_attempts": {
        "expect": "convergence",
        "source": "synthetic",
        "signals": {
            "msg_text": " ***ERROR: TOO MANY ATTEMPTS MADE FOR THIS INCREMENT",
            "msg_exists": True,
        },
    },
    "convergence_time_increment": {
        "expect": "convergence",
        "source": "runs/2026-10-22_phase5_wf3/hex_run/PlateHoleHex.msg wording",
        "signals": {
            "msg_text": " ***WARNING: TIME INCREMENT REQUIRED IS LESS THAN THE MINIMUM",
            "msg_exists": True,
        },
    },
    "log_only_mesh_words": {
        "expect": "silent",
        "source": ("synthetic; channel isolation -- .log must never feed the mesh "
                   "scan"),
        "signals": {
            "log_text": "driver note: EXCESSIVE DISTORTION reported by pre.exe",
            "log_exists": True,
        },
    },
    "silent_empty_dir": {
        "expect": "silent",
        "source": "synthetic (the empty run directory)",
        "signals": {},
    },
    "empty_sta_is_not_silent": {
        "expect": "unknown",
        "source": "synthetic (an empty .sta is still a file)",
        "signals": {"sta_text": "", "sta_exists": True},
    },
    "unknown_noise": {
        "expect": "unknown",
        "source": "synthetic",
        "signals": {"msg_text": "some unrelated note\n", "msg_exists": True},
    },
    "stall_beats_convergence": {
        "expect": "stall",
        "source": "synthetic (a stalled job whose .msg already carries a "
                  "convergence warning)",
        "signals": {
            "msg_text": " ***WARNING: TIME INCREMENT REQUIRED IS LESS THAN THE MINIMUM",
            "msg_exists": True, "sta_exists": True, "lck_exists": True,
            "stall": {"stuck": True, "window_s": 180.0, "static_polls": 72},
        },
    },
    "stall_beats_driver": {
        "expect": "stall",
        "source": "synthetic (a job that may still be writing must not be cleaned)",
        "signals": {
            "log_text": "Abaqus Error: Unable to delete file(s) (['x.msg',],).",
            "log_exists": True, "lck_exists": True,
            "stall": {"stuck": True, "window_s": 180.0, "static_polls": 72,
                      "bridge_age_s": 900.0},
        },
    },
    "stall_without_lock_is_not_a_stall": {
        "expect": "driver",
        "source": "synthetic (the process is gone, so it is a driver death)",
        "signals": {
            "log_text": "Abaqus Error: Unable to delete file(s) (['x.msg',],).",
            "log_exists": True, "lck_exists": False,
            "stall": {"stuck": True, "window_s": 180.0, "static_polls": 72},
        },
    },
}


def fixture(name):
    """A Signals dict for a named fixture.  Raises on an unknown name."""
    if name not in FIXTURES:
        raise KeyError("unknown fixture %r (have: %s)"
                       % (name, ", ".join(sorted(FIXTURES))))
    return signals(**(FIXTURES[name].get("signals") or {}))
