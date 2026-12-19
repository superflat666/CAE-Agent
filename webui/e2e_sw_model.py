# -*- coding: utf-8 -*-
# ---------------------------------------------------------------------------
# e2e_sw_model.py -- the multi-turn SolidWorks modelling loop, driven through
#                    the WEB UI (the user's entry point), asserted end to end.
#
# The acceptance question this file answers is the user's own: "我说一句话，
# agent 在 SW 里建模；再说一句，它继续建；我说的也可能是在改或者移动已经建好
# 的部件".  A single worked example cannot answer that, so this is a MATRIX and
# every case goes through the same HTTP routes the browser uses -- create a
# session, POST a sentence, read the plan card off SSE, approve it through
# /api/sw/confirm, and read the result:
#
#   cube      one sentence, exact point gate (100x80x40 = 320000 mm3)
#   arm x3    the acceptance A-arm, three sentences, one part
#   edit      "底板厚度改成 30"            -- same step count, one step changed
#   move      "顶板 4 个通孔沿 X 移 10"     -- same count, ONLY the hole step
#   delete    "删掉最后一步"                -- one fewer step, tree still valid
#   gap       "和另一个零件装配成装配体"     -- out of scope -> gap card
#   clarify   "建个立方体" (no dimensions)  -- asks, or says what it filled in
#   chat      "你好"                       -- no build, no tree change
#
# INTENT VOCABULARY (corrected 2026-11-12, measured not guessed).  These
# assertions were written against the PRIMITIVES trunk, whose intents were
# add / edit / move / delete.  Since 2026-11-11 the default trunk is the
# SCRIPT station, where every geometry change is intent="build" and the shape
# of the change is the step-table delta (changes.added / replaced / dropped /
# rewrote).  Measured on the shipping path (runs/_script_seed_probe.py,
# results in runs/seed_edit.log ... runs/seed_delete.log) against a four-step
# plate frame:
#
#   "把底板的厚度从 20mm 改成 30mm"          build, rewrote,        4 -> 4
#   "把顶板的 4 个 φ12 通孔整体沿 X 移动 10"  build, replaced step 4, 4 -> 4
#   "删掉最后一步（顶板上的 4 个通孔）"        build, dropped,        4 -> 3
#
# So an edit is asserted as "same step count, one existing step changed", a
# move as "same step count, ONLY the hole step changed", and a delete as "one
# fewer step".  Asserting the old intent names would be asserting a mode this
# repo no longer runs by default (it needs CAE_AGENT_SW_PLAN=primitives).
#
# Two modes:
#   --dry     stops after the plan card.  Proves the planner + the session
#             routes on a machine where SolidWorks is closed; this is how the
#             matrix is reviewed before it spends a real build.
#   (live)    also confirms and builds, so every case ends with a measured
#             volume, ONE body, and a STEP on disk.
#
# The numbers are NOT re-derived here: a built turn must satisfy the gate the
# server itself computed and report bodies==1, and the session file on disk
# must have the new tree.  Recomputing pi*r^2 in the test would just re-assert
# the same arithmetic twice.
#
# Usage:
#   "<venv python>" webui/e2e_sw_model.py [--dry] [--cases cube,arm,edit,...]
#                                         [--sessions DIR] [--timeout 300]
# ---------------------------------------------------------------------------
from __future__ import annotations

import argparse
import asyncio
import json
import sys
import time
from pathlib import Path

_HERE = Path(__file__).resolve().parent
_AGENT_DIR = _HERE.parent / "agent"
for _p in (str(_HERE), str(_AGENT_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, str(_p))

import httpx  # noqa: E402
import uvicorn  # noqa: E402

import runner as R  # noqa: E402
import server as S  # noqa: E402

PASS, FAIL = [], []


def say(msg=""):
    print(msg, flush=True)


def check(name, ok, detail=""):
    (PASS if ok else FAIL).append(name)
    say("%-4s %s%s" % ("ok" if ok else "FAIL", name,
                       ("  <- %s" % (detail,)) if detail and not ok else ""))


async def wait_ready(server, client, timeout=30.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if getattr(server, "started", False):
            try:
                if (await client.get("/")).status_code == 200:
                    return True
            except Exception:
                pass
        await asyncio.sleep(0.1)
    return False


async def consume_turn(client, turn_id, decision="approve", on_event=None):
    """Read one turn's SSE stream to sw.finished; returns the events seen.

    The answer to the card is sent from INSIDE the stream reader, exactly like
    the browser: the card arrives as an event and the person clicks.  A driver
    that pre-approved through the POST would prove the route works but not
    that the card is what is being signed.

    ``decision="abort"`` is how ``--dry`` reads a card without building: the
    plan is made, the card is shown, and the turn ends saying nothing was
    built.  Approving instead would build a real part on a run that promised
    not to touch SolidWorks.
    """
    events = []
    async with client.stream("GET", "/api/sw/events",
                             params={"turn_id": turn_id}) as resp:
        if resp.status_code != 200:
            raise RuntimeError("SSE HTTP %d" % resp.status_code)
        async for line in resp.aiter_lines():
            line = line.strip()
            if not line.startswith("data:"):
                continue
            try:
                ev = json.loads(line[5:].strip())
            except ValueError:
                continue
            events.append(ev)
            if on_event is not None:
                await on_event(ev)
            if ev.get("type") in ("sw.confirm", "sw.solve.confirm") and decision:
                r = await client.post("/api/sw/confirm",
                                      json={"token": ev.get("token"),
                                            "decision": decision,
                                            "by": "e2e_sw_model"})
                if r.status_code != 200:
                    say("      %s failed: HTTP %d %s"
                        % (decision, r.status_code, r.text[:120]))
            if ev.get("type") == "sw.finished":
                break
    return events


def _first(events, typ):
    for e in events:
        if e.get("type") == typ:
            return e
    return None


def _types(events):
    return [e.get("type") for e in events]


class Driver(object):
    """One client over the real routes: session, turn, card, result."""

    def __init__(self, client, dry=False, timeout=300.0):
        self.client = client
        self.dry = dry
        self.timeout = timeout
        self.sessions = {}

    async def new_session(self, title):
        r = await self.client.post("/api/sw/session", json={"title": title})
        if r.status_code != 201:
            raise RuntimeError("create session: HTTP %d %s" % (r.status_code, r.text[:200]))
        sid = r.json()["id"]
        self.sessions[title] = sid
        return sid

    async def turn(self, sid, sentence, decision=None):
        # thinking: false -- the e2e matrix is the FAST path (measured 5-13 s
        # per plan with the gateway's reasoning channel closed); the web page
        # itself defaults to thinking ON and is exercised by hand.  The field
        # rides the 2026-11-16 toggle; a missing field means ON, so the test
        # must send it explicitly or it would inherit the slow default.
        r = await self.client.post("/api/sw/turn",
                                   json={"session": sid, "sentence": sentence,
                                        "thinking": False})
        if r.status_code != 202:
            raise RuntimeError("start turn: HTTP %d %s" % (r.status_code, r.text[:200]))
        turn_id = r.json()["turn_id"]
        # dry: read the card, then decline it.  The plan is what matters; the
        # build must not happen on a machine that promised not to build.
        decision = decision or ("abort" if self.dry else "approve")
        try:
            events = await asyncio.wait_for(
                consume_turn(self.client, turn_id, decision=decision),
                timeout=self.timeout)
        except asyncio.TimeoutError:
            # A stalled turn OWNS the manager (one SolidWorks desktop, so one
            # turn): without this the next case gets HTTP 409 {"busy":true}
            # and the rest of the matrix reports a crash that never happened.
            # Measured 2026-11-12 -- an arm1 timeout turned six later cases
            # into 409s.  Cancel, then let the caller record the timeout.
            try:
                await self.client.post("/api/sw/stop",
                                       json={"turn_id": turn_id})
            except Exception:
                pass
            raise
        card = _first(events, "sw.plan") or {}
        done = _first(events, "sw.done") or {}
        fail = _first(events, "sw.fail") or {}
        return {"turn_id": turn_id, "events": events, "card": card,
                "done": done, "fail": fail,
                "intent": card.get("intent"), "types": _types(events)}

    async def state(self, sid):
        r = await self.client.get("/api/sw/session/%s" % sid)
        return r.json() if r.status_code == 200 else {}

    def seed(self, sid, tree, volume_mm3):
        """Write a tree straight into the session file -- no SolidWorks.

        Only ``--dry`` uses this.  The tree, not the .SLDPRT, is the single
        source of truth (`sw_session`), so a seeded session lets the edit /
        move / delete cases exercise the PLANNER against a real four-step
        script tree on a machine where nothing can be built.  The volume is
        the measured value of that recipe (runs/samples_verified.json), which
        is what a real turn would have recorded.
        """
        import sw_session as SWS
        import sw_rebuild as SWRB
        d = SWRB.session_dir_for(sid)
        sess = SWS.load_session(d)
        sess["tree"] = tree
        sess["last_measured"] = {"volume_mm3": float(volume_mm3),
                                 "bbox_mm": None, "turn": 0,
                                 "ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
                                 "_tree": tree}
        SWS.save_session(d, sess)
        return sess


# --------------------------------------------------------------------------
# the matrix.  Each case is (name, async fn(driver) -> bool).
# A case asserts the OUTCOME a person would check on the screen; the detailed
# assertions live in the helpers so one bad turn says which line failed.
# --------------------------------------------------------------------------
async def case_cube(d, dry):
    sid = await d.new_session("e2e cube")
    t = await d.turn(sid, "建一个立方体，长100mm、宽80mm、高40mm")
    check("cube: the plan is a build with an exact 320000 mm3 expectation",
          t["intent"] == "build" and (t["card"].get("gate") or {}).get("mode") == "point"
          and abs(float((t["card"].get("gate") or {}).get("expect_mm3") or 0)
                  - 320000.0) < 1.0,
          str(t["card"].get("gate")))
    if dry:
        check("cube: dry mode stops after the card (nothing built)",
              "sw.build.start" not in t["types"], str(t["types"]))
        return True
    check("cube: one body, gate passed, a STEP on disk",
          t["done"].get("status") == "built"
          and (t["done"].get("measured") or {}).get("bodies") == 1
          and bool(t["done"].get("step")),
          str(t["done"])[:400])
    if t["done"].get("status") == "built":
        vol = float((t["done"].get("measured") or {}).get("volume_mm3") or 0)
        check("cube: the measured volume is 320000 mm3 within 0.5%%",
              abs(vol - 320000.0) / 320000.0 <= 0.005, "%.2f" % vol)
        st = await d.state(sid)
        check("cube: the session file now carries the turn and the tree",
              st.get("turn") == 1
              and len((st.get("tree") or {}).get("script_steps") or []) == 1,
              str((st.get("turn"),
                   len((st.get("tree") or {}).get("script_steps") or []))))
    else:
        check("cube: the measured volume is 320000 mm3 within 0.5%", False,
              "no build")
        check("cube: the session file now carries the turn and the tree", False,
              "no build")
    return t["done"].get("status") == "built"


def _script_seed():
    """A measured four-step SCRIPT tree, straight out of the sample library.

    SC-009 (400x300x20 plate + four 40x40x4 columns + top plate + 4x phi12
    holes) is the recipe whose every step was measured green on this box
    (runs/samples_verified.json, 0.000 %).  It is the right seed for the
    edit / move / delete cases because those sentences are read AGAINST THIS
    TABLE.  The previous seeds were primitives ``features`` lists, which the
    script trunk reads as an EMPTY table -- which is exactly why the same
    three sentences came back ``clarify`` / ``chat`` instead of a plan
    (runs/seed_*.log, 2026-11-12).
    """
    import sw_script as SWSC
    d = json.loads(Path(SWSC.SAMPLES).read_text(encoding="utf-8"))
    for s in d["samples"]:
        if s["id"] == "SC-009":
            tree = {"name": "SC-009", "features": [], "expect": {},
                    "mode": "script",
                    "script_steps": [dict(st) for st in s["steps"]]}
            vol = float((s.get("measured") or {}).get("volume_mm3") or 1.0)
            return tree, vol
    raise RuntimeError("SC-009 is missing from the sample library")


def _seed_script(d, sid):
    tree, vol = _script_seed()
    d.seed(sid, tree, vol)
    return tree, vol


def _seed_from_card(d, sid, card):
    """Seed the session with the table the card JUST showed.

    In ``--dry`` nothing is built, so the session file stays empty and turn 2
    would be planned against an empty tree -- which is not the state a person
    would be in after approving turn 1.  The card already carries the whole
    step table it would have recorded (``steps``: n / kind / label / code /
    calls), so seeding from it is exactly "the tree turn 1 left behind", with
    no invented geometry.  Volumes are not asserted in dry mode, hence 1.0.
    """
    steps = []
    for s in (card.get("steps") or []):
        one = {"n": s.get("n"), "kind": s.get("kind"),
               "label": s.get("label") or ""}
        if s.get("kind") == "mcp":
            one["calls"] = s.get("calls") or []
        else:
            one["code"] = s.get("code") or ""
        steps.append(one)
    tree = {"name": "from_card", "features": [], "expect": {},
            "mode": "script", "script_steps": steps}
    d.seed(sid, tree, 1.0)
    return tree


# --------------------------------------------------------------------------
# LEGACY (primitives trunk) fixtures.  Kept, not deleted: a run with
# CAE_AGENT_SW_PLAN=primitives still plans against ``features`` lists, and a
# test fixture is code.  The script trunk reads an empty table from these,
# which is why the cases above now seed with _script_seed() instead.
# --------------------------------------------------------------------------
_BIG_END = {"op": "extrude", "shape": "ring", "plane": "front",
            "r_outer": 35.0, "r_inner": 25.0, "depth": 90.0, "as": "big_end"}
_SMALL_END = {"op": "extrude", "shape": "ring", "plane": "front",
              "r_outer": 25.0, "r_inner": 16.0, "depth": 60.0,
              "x": -160.0, "y": 0.0, "as": "small_end"}
_WEB = {"op": "extrude", "shape": "rect", "plane": "front",
        "w": 140.0, "h": 64.0, "depth": 12.0,
        "x": -80.0, "y": 0.0, "as": "web"}
_APEX = {"op": "extrude", "shape": "disc", "plane": "front",
         "r": 22.5, "depth": 30.0, "x": 0.0, "y": 45.0, "as": "apex_boss"}

_ARM_TREE = {
    "name": "arm",
    "features": [_BIG_END, _SMALL_END, _WEB, _APEX],
    "expect": {"volume_mm3": 1.0, "volume_tol_pct": 1.0e9},
}


def _ring_vol(r_out, r_in, depth):
    import math
    return math.pi * (r_out ** 2 - r_in ** 2) * depth


def _seed_big_end(d, sid):
    """The tree a live turn 1 would have recorded (dry mode has no build)."""
    d.seed(sid, {"name": "arm", "features": [_BIG_END],
                 "expect": {"volume_mm3": 1.0, "volume_tol_pct": 1.0e9}},
           _ring_vol(35.0, 25.0, 90.0))


def _seed_two_ended(d, sid):
    """Two sleeves + the web: the state after a live turn 2."""
    vol = (_ring_vol(35.0, 25.0, 90.0) + _ring_vol(25.0, 16.0, 60.0)
           + 140.0 * 64.0 * 12.0)
    d.seed(sid, {"name": "arm", "features": [_BIG_END, _SMALL_END, _WEB],
                 "expect": {"volume_mm3": 1.0, "volume_tol_pct": 1.0e9}}, vol)


async def _arm_for_edit(d, dry, title):
    """An A-arm session to edit: built live, or seeded in dry mode."""
    sid = await d.new_session(title)
    if dry:
        import math
        vol = (_ring_vol(35.0, 25.0, 90.0) + _ring_vol(25.0, 16.0, 60.0)
               + 140.0 * 64.0 * 12.0 + math.pi * 22.5 ** 2 * 30.0)
        d.seed(sid, _ARM_TREE, vol)
        return sid, None
    await d.turn(sid, "建一个汽车悬架下控制臂（A型臂），"
                      "大端套筒外径70mm、内径50mm、长90mm")
    await d.turn(sid, "小端套筒外径50mm、内径32mm、长60mm")
    t3 = await d.turn(sid, "顶点处为一个直径45mm的凸台")
    return sid, t3


def _changed(card):
    """The step numbers this turn's card marks as changed."""
    return [int(s.get("n") or 0) for s in (card.get("steps") or [])
            if s.get("changed")]


def _n_steps(card):
    return len(card.get("steps") or [])


async def case_arm(d, dry):
    sid = await d.new_session("e2e A-arm")
    t1 = await d.turn(sid, "建一个汽车悬架下控制臂（A型臂）结构，"
                           "大端套筒外径70mm、内径50mm、长90mm")
    check("arm1: big-end ring is a point-gated build",
          t1["intent"] == "build" and (t1["card"].get("gate") or {}).get("mode") == "point",
          "%s %s" % (t1["intent"], t1["card"].get("gate")))
    if dry:
        # Turn 1's card was declined, so nothing was built and the session is
        # still empty.  Put THAT card's step table into the session (see
        # _seed_from_card) so turn 2 is planned against the state a person
        # would be in after approving turn 1.
        _seed_from_card(d, sid, t1["card"])
    t2 = await d.turn(sid, "小端套筒外径50mm、内径32mm、长60mm")
    check("arm2: the second sentence ADDS to the same tree (not a new part)",
          t2["intent"] == "build" and bool(t2["card"].get("gate")),
          str(t2["card"].get("gate")))
    t3 = await d.turn(sid, "顶点处为一个直径45mm的凸台")
    check("arm3: the third sentence still adds to the same tree",
          t3["intent"] == "build" and bool(t3["card"].get("gate")),
          str(t3["card"].get("gate")))
    if dry:
        check("arm: dry mode built nothing",
              not any("sw.build.start" in t["types"] for t in (t1, t2, t3)),
              str(t1["types"][-4:]) + str(t2["types"][-4:]) + str(t3["types"][-4:]))
        st = await d.state(sid)
        seeded = len((st.get("tree") or {}).get("script_steps") or [])
        n1, n2, n3 = (_n_steps(t1["card"]), _n_steps(t2["card"]),
                      _n_steps(t3["card"]))
        check("arm(dry): each sentence APPENDS to the table turn 1 left behind",
              n1 >= 1 and n2 > n1 and n3 >= n2
              and seeded == n1,     # dry declined every card, so the tree is turn 1's
              "card steps %s -> %s -> %s, seeded=%s" % (n1, n2, n3, seeded))
        return True
    st = await d.state(sid)
    steps = (st.get("tree") or {}).get("script_steps") or []
    check("arm: after three sentences it is ONE part with a growing table",
          st.get("turn") == 3 and len(steps) >= 3,
          "turn=%s steps=%s" % (st.get("turn"), len(steps)))
    built = [t for t in (t1, t2, t3) if t["done"].get("status") == "built"]
    check("arm: every built turn measured exactly one body",
          len(built) == 3 and all((t["done"].get("measured") or {}).get("bodies") == 1
                                  for t in built),
          str([(t["done"].get("status"),
                (t["done"].get("measured") or {}).get("bodies")) for t in built]))
    # The single-solid rule is what Abaqus needs: a shrunken volume band would
    # hide two lumps, so the body count -- not the volume -- is the assertion.
    return len(built) == 3


async def _seed_for_change(d, dry, title):
    """A session to edit: SC-009 seeded in dry mode, or a live two-sentence
    part (plate frame) in live mode."""
    sid = await d.new_session(title)
    if dry:
        _seed_script(d, sid)
        return sid
    await d.turn(sid, "建一块 400×300×20 的底板，底面在 z=0")
    await d.turn(sid, "在底板上表面立四根 40×40×4 方管立柱，"
                      "四角 (±180,±130) 处，高 300")
    return sid


async def case_edit(d, dry):
    sid = await _seed_for_change(d, dry, "e2e edit")
    before = await d.state(sid)
    n_before = len((before.get("tree") or {}).get("script_steps") or [])
    t = await d.turn(sid, "把底板的厚度从 20mm 改成 30mm")
    changed = _changed(t["card"])
    # 2026-11-16 calibration: with the gateway's reasoning off the model
    # answers this sentence two ways, roughly half each -- replace the base
    # plate step (4 -> 4), OR replace it and ADD one dependent step that
    # moves the columns' start onto the thicker plate (4 -> 5).  Both are
    # edits of the EXISTING table, not a new part; the assertion therefore
    # accepts a single dependent add.  (Measured: runs/_edit_card_probe.py,
    # 2x 4->4 and 2x 4->5 across four seeded replans.)
    check("edit: the plan is a build that changes an EXISTING step "
          "(not a new part: same table, at most one dependent add)",
          t["intent"] == "build"
          and _n_steps(t["card"]) in (n_before, n_before + 1) and bool(changed),
          "intent=%s steps=%s->%s changed=%s"
          % (t["intent"], n_before, _n_steps(t["card"]), changed))
    after = await d.state(sid)
    n_after = len((after.get("tree") or {}).get("script_steps") or [])
    if dry:
        check("edit: dry mode leaves the tree untouched", n_after == n_before,
              "%s -> %s" % (n_before, n_after))
        return True
    check("edit: build passed and the step COUNT stayed put (or gained one "
          "dependent step)",
          t["done"].get("status") == "built"
          and n_after in (n_before, n_before + 1),
          "%s: %s -> %s" % (t["done"].get("status"), n_before, n_after))
    return t["done"].get("status") == "built"


async def case_move(d, dry):
    sid = await _seed_for_change(d, dry, "e2e move")
    t = await d.turn(sid, "把顶板的 4 个 φ12 通孔整体沿 X 方向移动 10mm")
    changed = _changed(t["card"])
    check("move: the plan moves geometry by editing ONLY the affected step(s)",
          t["intent"] == "build" and bool(changed) and all(n >= 4 for n in changed),
          "intent=%s changed=%s" % (t["intent"], changed))
    if dry:
        return True
    check("move: build passed and still one body",
          t["done"].get("status") == "built"
          and (t["done"].get("measured") or {}).get("bodies") == 1,
          str(t["done"])[:300])
    return t["done"].get("status") == "built"


async def case_delete(d, dry):
    sid = await _seed_for_change(d, dry, "e2e delete")
    before = await d.state(sid)
    n_before = len((before.get("tree") or {}).get("script_steps") or [])
    t = await d.turn(sid, "删掉最后一步（顶板上的 4 个通孔）")
    card_n = _n_steps(t["card"])
    check("delete: the plan drops exactly one step and the tree stays valid",
          t["intent"] == "build" and card_n == n_before - 1,
          "intent=%s steps=%s->%s" % (t["intent"], n_before, card_n))
    after = await d.state(sid)
    n_after = len((after.get("tree") or {}).get("script_steps") or [])
    if dry:
        check("delete: dry mode leaves the tree untouched", n_after == n_before,
              "%s -> %s" % (n_before, n_after))
        return True
    check("delete: build passed and one step disappeared",
          t["done"].get("status") == "built" and n_after == max(1, n_before - 1),
          "%s: %s -> %s" % (t["done"].get("status"), n_before, n_after))
    return t["done"].get("status") == "built"


async def case_gap(d, dry):
    """A request the shipped vocabulary genuinely cannot do.

    NOT a fillet any more: fillet was measured working (SW-048) and the model
    plans nine real steps for "给四条竖棱加 R5 圆角".  An assembly is out of
    scope by the project's own single-part red line -- there is no assembly
    document, no mates, and no second part in the prompt.  Measured
    2026-11-12: intent=gap, 5.6 s, "装配体不在这个脚本站的能力范围内".
    """
    sid = await d.new_session("e2e gap")
    _seed_script(d, sid)
    before = await d.state(sid)
    t = await d.turn(sid, "把这个零件和另一个零件装配成一个装配体，加 3 个配合约束")
    check("gap: an out-of-scope request comes back as a gap card",
          t["intent"] == "gap", "%s %s" % (t["intent"], str(t["card"].get("say"))[:160]))
    check("gap: and it is labelled as such, not as a build",
          t["done"].get("status") == "gap" and "sw.build.start" not in t["types"],
          str(t["types"]))
    after = await d.state(sid)
    check("gap: the tree is untouched",
          json.dumps((before.get("tree") or {}).get("script_steps"),
                     sort_keys=True)
          == json.dumps((after.get("tree") or {}).get("script_steps"),
                        sort_keys=True))
    return t["intent"] == "gap"


async def case_clarify(d, dry):
    sid = await d.new_session("e2e clarify")
    t = await d.turn(sid, "建个立方体")
    # Either the template fills the missing dimensions (and the card says what
    # it inferred) or it asks.  Both are honest; inventing numbers silently is
    # not.  So the assertion is "a reason exists", not "it asked".
    ok = t["intent"] in ("clarify", "build")
    said = bool(str(t["card"].get("say") or t["card"].get("card_text") or "").strip())
    check("clarify: a dimensionless request is answered with a reason (ask or template)",
          ok and said, "%s %s" % (t["intent"], str(t["card"])[:200]))
    after = await d.state(sid)
    if t["intent"] == "clarify":
        check("clarify: nothing was built and the tree is still empty",
              t["done"].get("status") == "clarify"
              and (after.get("tree") or {}).get("script_steps") in (None, []),
              str(after.get("turn")))
    else:
        check("clarify: if it templated the sizes, it says which ones",
              bool(t["card"].get("inferred")), str(t["card"].get("inferred")))
    return ok


async def case_chat(d, dry):
    sid = await d.new_session("e2e chat")
    t = await d.turn(sid, "你好，你能做什么？")
    check("chat: a greeting is a chat card, not a build",
          t["intent"] == "chat" and "sw.build.start" not in t["types"],
          "%s %s" % (t["intent"], str(t["types"])))
    return t["intent"] == "chat"


CASES = [
    ("cube", case_cube),
    ("arm", case_arm),
    ("edit", case_edit),
    ("move", case_move),
    ("delete", case_delete),
    ("gap", case_gap),
    ("clarify", case_clarify),
    ("chat", case_chat),
]


async def flow(manager, client, args):
    d = Driver(client, dry=args.dry, timeout=args.timeout)
    wanted = None
    if args.cases:
        wanted = [c.strip() for c in args.cases.split(",") if c.strip()]
        known = [name for name, _fn in CASES]
        bad = [c for c in wanted if c not in known]
        if bad:
            say("unknown cases: %s (known: %s)" % (", ".join(bad), ", ".join(known)))
            return 2
    failures = 0
    for name, fn in CASES:
        if wanted is not None and name not in wanted:
            continue
        say("")
        say("=== %s ===" % name)
        # A timed-out case leaves the manager's turn cancelling asynchronously;
        # give the cancel a moment and say so, rather than letting the next
        # case fail with a 409 that looks like a different bug.
        try:
            ok = await fn(d, args.dry)
        except asyncio.TimeoutError:
            check("%s: finished within %.0fs" % (name, args.timeout), False)
            failures += 1
            try:
                await client.post("/api/sw/stop", json={})
            except Exception:
                pass
            await asyncio.sleep(3.0)
            continue
        except Exception as exc:
            check("%s: ran without crashing" % name, False,
                  "%s: %s" % (type(exc).__name__, exc))
            failures += 1
            continue
        if not ok:
            failures += 1
    say("")
    say("%d passed, %d failed" % (len(PASS), len(FAIL)))
    return 0 if not FAIL else 1


async def main_async(args):
    run_root = Path(args.run_root) if args.run_root else Path(R.RUN_ROOT_DEFAULT)
    manager = R.RunManager(run_root=run_root, enable_capture=False)
    app = S.create_app(manager, trusted_local=True)
    port = S.pick_port(0)
    base_url = "http://127.0.0.1:%d" % port
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port,
                                           log_level="warning", access_log=False))
    serve = asyncio.create_task(server.serve())
    say("=== SolidWorks modelling loop through the web UI (%s) ==="
        % ("dry: plan only" if args.dry else "live: plan -> confirm -> build"))
    say("sessions: %s" % (args.sessions or R.SWRB.session_root()))
    status = 1
    try:
        timeout = httpx.Timeout(30.0, read=None)
        async with httpx.AsyncClient(base_url=base_url, timeout=timeout,
                                     trust_env=False) as client:
            ok = await wait_ready(server, client, timeout=30.0)
            check("server up on 127.0.0.1:%d" % port, ok)
            if ok:
                status = await flow(manager, client, args)
    finally:
        server.should_exit = True
        try:
            await asyncio.wait_for(serve, timeout=20.0)
        except (asyncio.TimeoutError, asyncio.CancelledError):
            serve.cancel()
    return status


def main(argv=None):
    p = argparse.ArgumentParser(description="web UI: SolidWorks modelling acceptance")
    p.add_argument("--dry", action="store_true",
                   help="stop after the plan card (no SolidWorks needed)")
    p.add_argument("--cases", default=None,
                   help="comma list of cases (default: all of %s)"
                        % ",".join(n for n, _ in CASES))
    p.add_argument("--sessions", default=None,
                   help="session root (default CAE_AGENT_SW_SESSIONS)")
    p.add_argument("--run-root", default=None)
    p.add_argument("--timeout", type=float, default=300.0,
                   help="per-turn timeout in seconds (default 300)")
    args = p.parse_args(argv)
    if args.sessions:
        import os
        os.environ["CAE_AGENT_SW_SESSIONS"] = args.sessions
    try:
        return asyncio.run(main_async(args))
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
