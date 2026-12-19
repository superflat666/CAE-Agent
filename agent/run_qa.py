# -*- coding: utf-8 -*-
"""Answer questions about a recorded run, from its checkpoint (knife 8).

Why this module exists
----------------------
Knife 7 built a context view, but the view only ever reached text a human reads
*inside* a run: the confirmation card, the annotation prompt, the report.  The
chat box knew none of it.  A person finished a run, asked "刚才这个是收敛了还是
没收敛", and got "我这边看不到上一次求解的结果" -- from a router that had, by
construction, never opened a checkpoint.  That is not a missing feature; it is
the same sentence the agent used to say before any of this existed.

What this module is
-------------------
A read-only reader: checkpoint -> a few short Chinese paragraphs.  It never
computes a number, never re-judges a verdict, and never touches CAE.  Every
figure it prints is copied from the record: ``study.verdict`` decides the
convergence story and this module only quotes it, exactly like the report does.
The knife-7 rule still holds -- knowledge may change how a run is *described*,
never how it is *scored*.

It answers four kinds of question well (converged / accurate / why it stopped /
what it did not do) and falls back to a digest for anything else.  A digest is
still an answer; "I cannot see it" is not.
"""

import json
from pathlib import Path

import capabilities as CAP
import context_view as CV
import mesh_study as MS
import state as ST
import task_spec as TS

# --------------------------------------------------------------------------
# vocabulary
# --------------------------------------------------------------------------
#: First match wins.  Ordered by "what a person most likely means": a message
#: with both 收敛 and 结果 is a convergence question.
TOPIC_WORDS = (
    ("converge", ("收敛", "发散", "网格无关", "网格够", "细化", "阶数", "趋势", "稳不稳")),
    ("accuracy", ("准不准", "准吗", "对不对", "可靠", "可信", "误差", "偏差", "锚点",
                  "文献", "benchmark", "差多少", "算错")),
    ("why", ("为什么", "为啥", "怎么停", "失败", "中断", "没通过", "报错", "异常",
             "停了", "断了", "卡住")),
    ("level", ("第几级", "几级", "等级", "验证到", "l0", "l1", "l2", "l3", "l4")),
    ("params", ("参数", "设置", "用的什么", "材料", "载荷", "边界", "种子", "尺寸")),
    ("numbers", ("多少", "结果", "数值", "应力", "位移", "kt", "单元", "节点", "云图")),
    ("done", ("做了什么", "流程", "步骤", "到哪", "进度", "跑完")),
    ("next", ("下一步", "怎么办", "建议", "还差", "改进")),
)

QUESTION_HINTS = tuple(w for _, ws in TOPIC_WORDS for w in ws) + (
    "吗", "呢", "?", "？", "如何", "怎么样", "能不能", "有没有", "是不是", "可不可以",
)

#: A message containing one of these is a NEW request, not a question about the
#: last one -- even when it ends with a question mark.  "算个 2m 立方体行吗"
#: must not be answered from the previous run's record.
TASK_HINTS = ("算个", "算一个", "帮我算", "计算", "建模", "新建", "建一个", "跑一个",
              "做一次", "生成", "提交", "改成", "换成", "调成", "重新算")

LEVEL_ZH = {"achieved": "通过", "failed": "没通过", "unavailable": "没做",
            "waived": "跳过", "not_attempted": "没做到", None: "没到"}

VERDICT_ZH = {
    "PASS": "收敛：是。",
    "HARD_FAIL": "收敛：不是，判的是发散。",
    "SUSPECT": "收敛：说不清 —— 值在动，但不像正常的网格收敛。",
    "NOT_ENOUGH": "收敛：判不了 —— 档数或前置条件不够。",
}

TREND_ZH = {
    "monotone": "单调靠近（一步比一步差值小）",
    "diverging": "越走越远（每细化一步差值更大）",
    "oscillating": "来回摆（差值正负交替）",
    "constant": "基本不动（两步差值几乎是零）",
    # Knife 11.  A sequence that does not decay but never moves more than the
    # resolution floor.  It must NOT fall back to "unknown" (that says "we have
    # too few levels", which is a different fact) and it must not be called
    # "diverging" (that would be an accusation the numbers do not support).
    # The threshold is deliberately not quoted here: the sentence would then be
    # a second copy of ``mesh_study.TREND_FLOOR`` and would drift from it.
    "unsettled": "微动（每一步都小于分辨率下限，既没收敛也判不出发散）",
    "unknown": "档数不够，看不出走势",
}


# --------------------------------------------------------------------------
# entry points
# --------------------------------------------------------------------------
def looks_like_question(text):
    """True when the message reads as a question about a run, not a new task."""
    t = str(text or "").strip().lower()
    if not t:
        return False
    if any(h in t for h in TASK_HINTS):
        return False
    return any(h in t for h in QUESTION_HINTS)


def detect_topic(text):
    t = str(text or "").lower()
    for topic, words in TOPIC_WORDS:
        if any(w in t for w in words):
            return topic
    return "digest"


def latest_run_dir(root=None, prefer=None):
    """Newest checkpoint under ``runs/`` -- or ``prefer`` when it has one."""
    if prefer:
        p = Path(str(prefer))
        if (p / ST.STATE_NAME).is_file():
            return p
    base = Path(root) if root else Path(__file__).resolve().parent.parent
    runs = base / "runs"
    if not runs.is_dir():
        return None
    best, best_ts = None, -1.0
    for path in runs.glob("*/*/" + ST.STATE_NAME):
        try:
            ts = path.stat().st_mtime
        except OSError:
            continue
        if ts > best_ts:
            best, best_ts = path.parent, ts
    return best


def answer(cfg, text, policy=None):
    """Answer a run question from the nearest checkpoint, or None.

    None means "this is not a question about a run" or "there is no run to talk
    about" -- both cases belong to the ordinary router.  An exception inside the
    checkpoint reader is swallowed on purpose: a broken state.json must not turn
    a question into an internal error.
    """
    if not looks_like_question(text):
        return None
    cfg = cfg or {}
    run_dir = latest_run_dir(cfg.get("repo_root"), cfg.get("context_run_dir"))
    if run_dir is None:
        return None
    try:
        wf = ST.load_state(run_dir)
    except Exception:
        return None
    return answer_state(wf, text, run_dir=run_dir, policy=policy)


def answer_state(wf, text, run_dir=None, policy=None):
    topic = detect_topic(text)
    return {"text": compose(wf, topic, policy), "topic": topic,
            "run_id": wf.get("run_id"),
            "run_dir": str(run_dir or wf.get("run_dir") or "")}


def compose(wf, topic="digest", policy=None):
    """The whole answer: one header line, then a flat bullet list.

    Flat on purpose -- the web UI renders this as markdown, and a nested list
    of verification levels is harder to scan than one line per fact.
    """
    pol = _policy(policy)
    fam = _family(pol, wf)
    try:
        view = CV.build(wf, pol)
    except Exception:
        view = None
    body = _BODIES.get(topic, _digest)(wf, fam, pol, view)
    return "\n".join([_header(wf, fam, view)] + list(body))


# --------------------------------------------------------------------------
# shared readers
# --------------------------------------------------------------------------
def _policy(policy=None):
    if policy is not None:
        return policy
    try:
        import workflow as WF
        return WF.load_policy()
    except Exception:
        return {}


def _family(policy, wf):
    card = wf.get("task_card") or {}
    tt = card.get("task_type") or (wf.get("study") or {}).get("family") or ""
    fam = dict(((policy or {}).get("tasks") or {}).get(tt) or {})
    label = tt
    try:
        label = (CAP.family(tt) or {}).get("label") or tt
    except Exception:
        pass
    fam["_label"] = label or "未知任务"
    fam["_type"] = tt
    return fam


def _metric_meta(fam, key):
    for slot in ("primary", "secondary"):
        meta = (fam.get("metrics") or {}).get(slot) or {}
        if meta.get("key") == key:
            return meta
    return {"key": key, "label": key, "unit": ""}


def _verification(wf):
    v = (wf.get("result_summary") or {}).get("verification") or {}
    return v if isinstance(v, dict) else {}


def _when(wf):
    stamp = wf.get("finished") or wf.get("updated") or wf.get("created") or ""
    stamp = str(stamp).replace("T", " ")
    if not stamp:
        return ""
    return stamp[:16] + (" 结束" if wf.get("finished") else " 更新")


def _header(wf, fam, view):
    bits = "上一次运行：%s" % fam.get("_label")
    if wf.get("run_id"):
        bits += "（%s）" % wf.get("run_id")
    when = _when(wf)
    if when:
        bits += "，" + when
    rs = (wf.get("result_summary") or {}).get("status")
    where = ((view or {}).get("stopped_at") or {}).get("name")
    if not wf.get("finished"):
        tail = "还在跑" + ("，当前在「%s」站" % where if where else "")
    elif rs == "PASS":
        tail = "判据通过"
    elif rs == "DEVIATION":
        tail = "跑完了，但判据没通过（偏差）"
    elif wf.get("status") == "rejected":
        tail = "没跑完，停在「%s」，等人工处理" % (where or "未知位置")
    elif wf.get("status") == "cancelled":
        tail = "被取消了"
    else:
        tail = "跑完了"
    return bits + "，" + tail + "。"


def _fmt(value, unit=""):
    """Copy a recorded number, in the unit the record declares.

    Stress arrives in Pa and is quoted in MPa because nobody reads 1.068e+07.
    Small values switch to scientific notation for the same reason: "-0.0002722
    mm" hides which digit actually moved.  The value itself is never changed.
    """
    if value is None:
        return "—"
    try:
        v = float(value)
    except (TypeError, ValueError):
        return str(value)
    u = str(unit or "").strip()
    if u == "Pa":
        return "%.4g MPa" % (v / 1e6)
    if u == "MPa":
        return "%.4g MPa" % v
    if v == 0:
        return "0"
    if abs(v) < 1e-2:
        return "%.4e%s" % (v, (" " + u) if u else "")
    if u in ("mm", "m"):
        return "%.4g %s" % (v, u)
    return "%.7g" % v


def _zh_reason(text):
    """Chinese for the two machine sentences this module actually reads.

    The generic translator lives in context_view; this adds the one phrase it
    does not know yet, without teaching every module a calibration vocabulary.
    """
    t = str(text or "").strip()
    low = t.lower()
    if "is not flagged calibrated" in low:
        name = ""
        if "preset '" in t:
            name = t.split("preset '", 1)[1].split("'", 1)[0]
        return "参考值不适用：%s这个网格配方没有标定参考值" % (("「%s」" % name) if name else "")
    return CV.reason_zh(t)


def _pct(x, digits=3):
    try:
        return "%.*f%%" % (digits, 100.0 * float(x))
    except (TypeError, ValueError):
        return "—"


def _levels_row(wf):
    return _verification(wf).get("levels") or {}


# --------------------------------------------------------------------------
# bodies
# --------------------------------------------------------------------------
def _converge(wf, fam, pol, view):
    study = wf.get("study") or {}
    verdict = study.get("verdict")
    if not verdict:
        rows = study.get("rows") or {}
        if rows:
            return ["三档还没跑完（已经有 %s），现在判不了收敛。" % "、".join(rows.keys()),
                    "跑完之后这里会给出三档的走势、阶数，以及判据用的是哪个数。"]
        return ["这次运行没有三档网格记录，判不了收敛。",
                "立方体和带孔板的工作流运行都会真跑三档；这个运行（%s 引擎）没有这一步。"
                % (wf.get("engine") or "未知")]

    out = []
    primary = verdict.get("primary")
    meta = _metric_meta(fam, primary)
    metric = (verdict.get("metrics") or {}).get(primary) or {}
    values = metric.get("values") or []
    trend = (metric.get("trend") or {}).get("kind")

    out.append(VERDICT_ZH.get(verdict.get("verdict"),
                              "收敛：%s。" % (verdict.get("verdict") or "未知")))
    if values:
        out.append("%s 三档：%s。" % (meta.get("label") or primary,
                                     " / ".join(_fmt(v, meta.get("unit")) for v in values)))
    out.append("走势：%s。" % TREND_ZH.get(trend, TREND_ZH["unknown"]))

    order = metric.get("order")
    floor = verdict.get("order_min_trusted")
    if order is None:
        out.append("没有估阶数：走势不是单调靠近，三点外推没有意义。")
    elif metric.get("order_trusted"):
        out.append("实测阶数 %.3g，够得上可信门槛 %s。"
                   % (order, ("%.2g" % floor) if floor is not None else "—"))
    else:
        out.append("实测阶数 %.3g，低于可信门槛 %s —— 网格还没进入渐近区。"
                   % (order, ("%.2g" % floor) if floor is not None else "—"))

    source = verdict.get("measured_source")
    judged = verdict.get("measured_value")
    extrapolated = verdict.get("extrapolated")
    if source == "extrapolated":
        out.append("判据用的是三点外推值 %s（阶数够，推得动）。"
                   % _fmt(judged, meta.get("unit")))
    elif source == "finest_raw":
        if extrapolated is not None:
            out.append("判据用的是最细档原值 %s；三点外推 %s 只报不判。"
                       % (_fmt(judged, meta.get("unit")),
                          _fmt(extrapolated, meta.get("unit"))))
        else:
            out.append("判据用的是最细档原值 %s。" % _fmt(judged, meta.get("unit")))

    if metric.get("band_judged") is True:
        ok = metric.get("band_ok")
        out.append("离外推 %s，带宽 %s，%s。"
                   % (_pct(metric.get("extrap_rel")),
                      _pct(metric.get("band"), 1),
                      "在带内" if ok else "超出带宽"))
    elif metric.get("band_judged") is False:
        out.append("带宽没有判：阶数不够，不拿一个刚宣布不可用的数去卡带宽。")

    for key, other in (verdict.get("metrics") or {}).items():
        if key == primary:
            continue
        meta2 = _metric_meta(fam, key)
        vals = other.get("values") or []
        kind = (other.get("trend") or {}).get("kind")
        if not vals:
            continue
        out.append("同一个运行的 %s：%s，%s。"
                   % (meta2.get("label") or key,
                      " / ".join(_fmt(v, meta2.get("unit")) for v in vals),
                      TREND_ZH.get(kind, TREND_ZH["unknown"])))

    note = (fam.get("mesh_study") or {}).get("primary_rationale_zh")
    if note:
        out.append(note)
    return out


def _accuracy(wf, fam, pol, view):
    out = []
    v = _verification(wf)
    levels = v.get("levels") or {}
    # Knife 15: the authorization comes before any number.  A reader who hears
    # "0.50%" first has already decided the run is accurate, and everything said
    # afterwards is read as a footnote -- so the refusal is the headline when
    # there is one.
    dev = (wf.get("result_summary") or {}).get("deviation") or {}
    if dev.get("authorized") is False:
        out.append("先说授权：三档网格%s，所以判据比出来的数（%s / %s）不作数 —— "
                   "它们只说明这次网格读到哪，不说明这个模型准不准。"
                   % (CV.verdict_zh(dev.get("mesh_verdict")),
                      _pct(dev.get("primary")), _pct(dev.get("secondary"))))
    l3 = levels.get("L3") or {}
    if l3.get("status") == "achieved":
        meta = _metric_meta(fam, l3.get("metric"))
        out.append("外部锚点：%s 算出 %s，文献 %s，差 %s（带宽 %s）。"
                   % (meta.get("label") or l3.get("metric"),
                      _fmt(l3.get("measured"), meta.get("unit")),
                      _fmt(l3.get("anchor"), meta.get("unit")),
                      _pct(l3.get("rel")), _pct(l3.get("band"), 1)))
        if l3.get("measured_source") == "finest_raw":
            out.append("比对用的是最细档原值，不是外推值 —— 阶数不够，外推值不当判据。")
    elif l3:
        why = l3.get("reason") or l3.get("note") or l3.get("status") or "没做"
        out.append("没有外部锚点可比：%s。" % _zh_reason(why))
    l4 = levels.get("L4") or {}
    if l4.get("status") == "achieved":
        out.append("双通道复核：一致（最大相对差 %s）。" % _pct(l4.get("max_rel") or 0.0, 3))
    ach = v.get("level_achieved")
    target = v.get("target_level")
    broken = v.get("chain_broken_at")
    if ach:
        out.append("验证到第 %s 级，目标是第 %s 级%s。"
                   % (_lvl(ach), _lvl(target) or "—",
                      ("，断在 %s" % broken) if broken else "，整条链通了"))
    if not out:
        out.append("这次运行没有验证记录，说不了准不准。")
    return out


def _why(wf, fam, pol, view):
    out = []
    v = _verification(wf)
    levels = v.get("levels") or {}
    broken = v.get("chain_broken_at")
    row = levels.get(broken) or {} if broken else {}
    if broken and row:
        verdict = row.get("verdict")
        metric = row.get("metric")
        meta = _metric_meta(fam, metric)
        if verdict == "HARD_FAIL":
            out.append("卡在 %s：%s 判了发散 —— 每细化一步，值离得更远。"
                       % (broken, meta.get("label") or metric))
        elif verdict == "SUSPECT":
            out.append("卡在 %s：%s 在动，但不是正常的收敛方式，标成存疑。"
                       % (broken, meta.get("label") or metric))
        elif row.get("reason"):
            out.append("卡在 %s：%s。" % (broken, CV.reason_zh(row.get("reason"))))
        elif row.get("status") == "unavailable":
            out.append("卡在 %s：这一级没做成。" % broken)
    rs_status = (wf.get("result_summary") or {}).get("status")
    detail = (wf.get("result_summary") or {}).get("status_detail") or ""
    if detail and not broken:
        out.append("记录里的说法：%s。" % CV.reason_zh(detail))
    if rs_status == "DEVIATION":
        dev = (wf.get("result_summary") or {}).get("deviation") or {}
        if dev.get("authorized") is False:
            # Knife 15: "the numbers did not pass" and "the numbers cannot be
            # read as accuracy at all" are different failures with different
            # next steps, and this is the answer a user gets when they ask why.
            out.append("结果是「偏差」不是「崩溃」：跑完了，但三档网格%s —— 数没通过判据，"
                       "而且这个数本身不作数；退出码 6。"
                       % CV.verdict_zh(dev.get("mesh_verdict")))
        else:
            out.append("结果是「偏差」不是「崩溃」：报告和归档都写了，退出码 6 的意思是跑完了但数没通过判据。")
    elif rs_status == "PASS":
        out.append("这一单是通过的，没有失败可以解释。")
    elif wf.get("status") == "rejected":
        where = ((view or {}).get("stopped_at") or {}).get("name")
        out.append("这是「需要人工」：自动流程在「%s」走不下去了，不是算错。" % (where or "某一步"))
    elif wf.get("status") == "cancelled":
        out.append("这次是被人停掉的；已经提交给 Abaqus 的作业不会跟着停。")
    if not out:
        out.append("记录里没有失败或中断的信息，这次应该是正常跑完的。")
    return out


def _level(wf, fam, pol, view):
    v = _verification(wf)
    if not v:
        return ["这次运行没有验证阶梯记录。"]
    levels = v.get("levels") or {}
    ach = v.get("level_achieved")
    target = v.get("target_level")
    broken = v.get("chain_broken_at")
    out = ["验证到第 %s 级，目标是第 %s 级%s。"
           % (_lvl(ach) or "—", _lvl(target) or "—",
              ("，断在 %s" % broken) if broken else "，整条链通了")]
    for name in ("L0", "L1", "L2", "L3", "L4"):
        row = levels.get(name) or {}
        if not row:
            continue
        out.append(_level_line(fam, name, row))
    return out


def _level_line(fam, name, row):
    """One verification level, in Chinese, from structure first.

    ``row["reason"]`` is a machine sentence ("max_mises_Pa diverging: the finer
    step moved the value further than the coarser step"); the structured fields
    next to it say the same thing in three words.  Prefer the fields.
    """
    status = row.get("status")
    verdict = row.get("verdict")
    metric = row.get("metric")
    meta = _metric_meta(fam, metric)
    label = meta.get("label") or metric
    if status == "failed":
        if verdict == "HARD_FAIL":
            why = "%s 判了发散" % label
        elif verdict == "SUSPECT":
            why = "%s 的走势不像正常的网格收敛" % label
        else:
            why = _zh_reason(row.get("reason") or row.get("note") or "").rstrip("。")
        return "%s：没通过（%s）" % (name, why)
    if status == "unavailable":
        why = _zh_reason(row.get("reason") or row.get("note") or "").rstrip("。")
        return "%s：没做（%s）" % (name, why) if why else "%s：没做" % name
    return "%s：%s" % (name, LEVEL_ZH.get(status, status or "—"))


def _lvl(value):
    return str(value or "").replace("L", "")


def _numbers(wf, fam, pol, view):
    rows = (wf.get("study") or {}).get("rows") or {}
    pm = ((fam.get("metrics") or {}).get("primary") or {}).get("key")
    meta = _metric_meta(fam, pm)
    sec = ((fam.get("metrics") or {}).get("secondary") or {})
    out = []
    if rows:
        for tag, row in rows.items():
            vals = row.get("values") or {}
            bits = ["%s 号网格（%s）" % (tag, "基准档" if row.get("reference") else "细化档"),
                    "%s 单元 / %s 节点" % (row.get("elements") or "—", row.get("nodes") or "—")]
            if pm in vals:
                bits.append("%s %s" % (meta.get("label") or pm, _fmt(vals[pm], meta.get("unit"))))
            if sec.get("key") in vals:
                bits.append("%s %s" % (sec.get("label") or sec.get("key"),
                                       _fmt(vals[sec["key"]], sec.get("unit"))))
            out.append("、".join(bits) + "。")
    rs = wf.get("result_summary") or {}
    rep = rs.get("metrics") or {}
    if rep:
        bits = []
        for slot in ("primary", "secondary"):
            m = rep.get(slot) or {}
            if m.get("key"):
                bits.append("%s %s" % (m.get("label") or m.get("key"),
                                       _fmt(m.get("value"), m.get("unit"))))
        if bits:
            out.append("报告里写的数：%s。" % "，".join(bits))
    return out or ["这次运行没有可引用的数值记录。"]


def _params(wf, fam, pol, view):
    p = (wf.get("task_card") or {}).get("params") or {}
    if not p:
        return ["这次运行没有任务卡参数记录。"]
    units, order = {}, []
    try:
        for f in (CAP.family(fam.get("_type")) or {}).get("fields") or []:
            units[f.get("name")] = f.get("unit") or ""
            order.append(f.get("name"))
    except Exception:
        pass
    keys = [k for k in order if k in p] + [
        k for k in p if k not in order and k != "task_type"
        and k not in TS.PLATE_INTERNAL_FIELDS]
    bits, material = [], None
    for key in keys:
        if key == "task_type":
            continue
        value = p.get(key)
        if key == "material" and isinstance(value, dict):
            material = "材料：%s（E %g GPa，ν %g，ρ %g kg/m³）。" % (
                {"steel": "钢", "aluminum": "铝"}.get(value.get("name"), value.get("name") or "自定义"),
                float(value.get("E") or 0) / 1e9,
                float(value.get("nu") or 0), float(value.get("rho") or 0))
            continue
        bits.append("%s %s" % (CAP.label(key), _fmt(value, units.get(key, ""))))
    out = ["参数：%s。" % "、".join(bits)] if bits else []
    if material:
        out.append(material)
    unit_hint = fam.get("units")
    if unit_hint:
        out.append("这个任务族的单位制是 %s。" % unit_hint)
    return out


def _done(wf, fam, pol, view):
    if not view:
        return ["读不到这次的站点记录。"]
    out = [view.get("headline") or ""]
    st = view.get("stations") or {}
    items = [i for i in (st.get("items") or []) if i.get("status") == "ok"]
    if items:
        out.append("做过：%s。" % "、".join(i.get("name") for i in items[-6:]))
    gates = [g for g in (view.get("gates") or []) if g.get("decision") != "未到"]
    if gates:
        out.append("人工决定：%s。"
                   % "；".join("%s %s" % (g.get("title"),
                                          {"approve": "批准", "revise": "改参",
                                           "abort": "中止"}.get(g.get("decision"), g.get("decision")))
                              for g in gates))
    gaps = [g for g in (view.get("gaps") or []) if g.get("kind") != "branch"]
    if gaps:
        out.append("没做到：%s。" % "；".join(
            "%s（%s）" % (g.get("what"), _zh_reason(g.get("why"))) for g in gaps[:4]))
    arts = view.get("artifacts") or {}
    if arts.get("n"):
        out.append("产物：%d 份。%s" % (arts.get("n"), "、".join((arts.get("names") or [])[:5])))
    return [x for x in out if x]


def _next(wf, fam, pol, view):
    out = []
    v = _verification(wf)
    levels = v.get("levels") or {}
    broken = v.get("chain_broken_at")
    if broken:
        row = levels.get(broken) or {}
        if row.get("verdict") == "HARD_FAIL":
            out.append("要过判据，得让这一项变成收敛：加密或换判据都要改判据口径，不是重跑一次就行。")
        else:
            out.append("要继续，得先把 %s 这一级补上。" % broken)
    l3 = levels.get("L3") or {}
    if l3.get("status") == "unavailable":
        out.append("外部锚点缺席：这一族只有自校准，能证明可重复，证明不了正确。")
    if v.get("level_achieved") and v.get("target_level") and \
            str(v.get("level_achieved")) >= str(v.get("target_level")) and not broken:
        out.append("这一单在本项目定义的验证范围内已经是满级，可以直接用报告里的数。")
    gaps = [g for g in ((view or {}).get("gaps") or []) if g.get("kind") == "branch"]
    if gaps:
        out.append("没走到的分支：%s —— 这些是没触发，不是失败了。"
                   % "、".join(g.get("what") for g in gaps))
    if not out:
        out.append("记录里没有明显缺口；想更稳可以再细一档网格，或者补一个外部锚点。")
    return out


def _digest(wf, fam, pol, view):
    out = []
    st = (view or {}).get("stations") or {}
    if st.get("total"):
        out.append("这次跑了 %s 站，耗时 %s 秒。"
                   % (st.get("total"), st.get("elapsed_s")))
    lv = (view or {}).get("ladder") or {}
    if lv.get("achieved"):
        out.append("验证到第 %s 级（目标 %s）。" % (_lvl(lv.get("achieved")), _lvl(lv.get("target"))))
    study = (wf.get("study") or {}).get("verdict") or {}
    if study.get("verdict") == "PASS":
        out.append("三档网格判的是收敛，判据值 %s。"
                   % _fmt(study.get("measured_value")))
    elif study.get("verdict") == "HARD_FAIL":
        out.append("三档网格判的是发散 —— 这一单的判据没通过。")
    out.append("你可以接着问：收敛不收敛、准不准、为什么停、验到第几级、用了什么参数、下一步做什么。")
    return out


_BODIES = {
    "converge": _converge,
    "accuracy": _accuracy,
    "why": _why,
    "level": _level,
    "numbers": _numbers,
    "params": _params,
    "done": _done,
    "next": _next,
    "digest": _digest,
}
