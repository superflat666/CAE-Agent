#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Geometry recipes: a part is data, and adding a shape is a data edit.

Why this module exists
----------------------
Until knife 19 "which part can we build" lived in code: ``cad_stage.plan`` was
an ``if task_type == ...`` ladder, ``cad_features`` knew two profile shapes, and
"can we do a frustum?" was answered by whoever read those two files.  Adding a
shape meant editing five files, and forgetting one produced a card that said
"geometry: cube, edge = 0 m" instead of an error.

A recipe is a small declaration instead:

    expr      task parameters  ->  geometry quantities (mm)
    require   what makes those numbers nonsense, in words a human can act on
    steps     the MCP tool calls (for shapes the tool layer can build), or
    features  the feature tree (for shapes the kernel chunk builds)
    volume    the analytic volume, as an ordered sum of terms
    bbox      the analytic extent, so a displaced build is caught
    echo      which quantities are reported back on the plan

Nothing here judges a result.  A recipe says what should be built; whether the
numbers are right is ``workflow_policy.json`` and ``verification.py``.

The expression language
-----------------------
Deliberately tiny: + - * / // % **, comparisons, and/or/not, ``min``/``max``/
``abs``/``round``/``len``, ``pi``, and the names the recipe defined.  No
attributes, no calls into anything else, no imports.  A recipe file is trusted
input, but "trusted" is not a reason to hand it ``eval``: a typo should come
back as "recipe X line 3: name 'HL2' is not defined", not as a half-built part.

Everything is in millimetres, because that is how a drawing is written.  The
metre conversion happens once, in ``cad_features`` at emit time.
"""

from __future__ import annotations

import ast
import json
import math
from pathlib import Path

HERE = Path(__file__).resolve().parent
RECIPES_PATH = HERE / "recipes.json"

_CACHE = {}

#: names an expression may use besides the recipe's own.
#:
#: The trigonometry and roots are here because arc and segment geometry needs
#: them and the allow-list's job is to keep a formula from being CODE, not to
#: keep it from being MATHEMATICS.  Measured 2026-11-19 (C446): the model wrote
#: the circular-segment area with acos and sqrt -- the correct expression for a
#: milled flat -- and lost the whole turn to a refusal before any geometry ran.
#: Every name added here takes floats and returns a float; none of them reaches
#: outside its arguments, so none of them widens what a formula can touch.
_GLOBALS = {"pi": math.pi, "min": min, "max": max, "abs": abs,
            "round": round, "len": len, "float": float, "int": int,
            "sqrt": math.sqrt, "sin": math.sin, "cos": math.cos,
            "tan": math.tan, "asin": math.asin, "acos": math.acos,
            "atan": math.atan, "atan2": math.atan2,
            "degrees": math.degrees, "radians": math.radians}


class NoRecipe(Exception):
    """No recipe can build this spec.  The message says what is missing."""


# --------------------------------------------------------------------------
# load
# --------------------------------------------------------------------------
def _load():
    with open(str(RECIPES_PATH), "r", encoding="utf-8") as handle:
        data = json.load(handle)
    recipes = data.get("recipes")
    if not isinstance(recipes, dict) or not recipes:
        raise RuntimeError("recipes.json: 'recipes' must be a non-empty object")
    for rid, rec in recipes.items():
        if not isinstance(rec, dict):
            raise RuntimeError("recipes.json: recipe %r is not an object" % (rid,))
        if rec.get("build") not in ("steps", "tree"):
            raise RuntimeError("recipes.json: recipe %r has build=%r (want steps|tree)"
                               % (rid, rec.get("build")))
        if not rec.get("serves") and not rec.get("explicit_only", True):
            raise RuntimeError("recipes.json: recipe %r serves nothing and is not "
                               "explicit_only" % (rid,))
    return data


def registry():
    if "reg" not in _CACHE:
        _CACHE["reg"] = _load()
    return _CACHE["reg"]


def reload():
    _CACHE.pop("reg", None)
    return registry()


def recipes():
    return registry()["recipes"]


def primitives():
    return registry().get("primitives") or {}


def recipe(rid):
    rec = recipes().get(rid)
    if rec is None:
        raise NoRecipe("配方库里没有 %r；现有：%s"
                       % (rid, "、".join(sorted(recipes()))))
    return rec


def for_task_type(task_type):
    """The first recipe whose ``serves`` names this task type, or (None, None)."""
    tt = str(task_type or "")
    for rid, rec in recipes().items():
        if tt and tt in (rec.get("serves") or []):
            return rid, rec
    return None, None


def pick(spec):
    """(recipe_id, recipe) for a spec: explicit ``recipe`` wins, else task_type."""
    spec = spec or {}
    rid = spec.get("recipe")
    if rid:
        return rid, recipe(rid)
    rid, rec = for_task_type(spec.get("task_type"))
    if rec is not None:
        return rid, rec
    raise NoRecipe(_missing_message(spec))


def _missing_message(spec):
    tt = spec.get("task_type")
    have = "、".join("%s(%s)" % (rid, rec.get("label") or "")
                     for rid, rec in recipes().items())
    if not tt:
        head = "规格里没有 task_type，也没有点名 recipe，所以不知道该建什么"
    else:
        head = "没有配方能建 %r" % (tt,)
    return ("%s。库里现有：%s。"
            "缺口不在代码里：在 agent/recipes.json 加一条 recipe 就能建这种零件"
            "（写法见该文件 _how_to_add_a_shape）；如果它需要的动作还没实测过，"
            "先补 agent/cad_features.py 的原语并做一次真机探针。" % (head, have))


# --------------------------------------------------------------------------
# expression evaluation -- tiny, auditable, no eval
# --------------------------------------------------------------------------
_ALLOWED_NODES = (
    ast.Expression, ast.BinOp, ast.UnaryOp, ast.BoolOp, ast.Compare, ast.IfExp,
    ast.Call, ast.Name, ast.Load, ast.Constant, ast.List, ast.Tuple, ast.Subscript,
    ast.Add, ast.Sub, ast.Mult, ast.Div, ast.FloorDiv, ast.Mod, ast.Pow,
    ast.USub, ast.UAdd, ast.Not, ast.And, ast.Or,
    ast.Eq, ast.NotEq, ast.Lt, ast.LtE, ast.Gt, ast.GtE,
)


def _check(node, where):
    for sub in ast.walk(node):
        if not isinstance(sub, _ALLOWED_NODES):
            raise NoRecipe("%s: 表达式里不许用 %s" % (where, type(sub).__name__))
        if isinstance(sub, ast.Call):
            if not isinstance(sub.func, ast.Name) or sub.func.id not in _GLOBALS:
                raise NoRecipe("%s: 只能调用 %s" % (where, "、".join(sorted(_GLOBALS))))
        if isinstance(sub, ast.Name) and sub.id.startswith("__"):
            raise NoRecipe("%s: 名字 %r 不许用" % (where, sub.id))


def evaluate(expr, env, where="expression"):
    """Evaluate one expression string against ``env``.  Numbers, lists, bools."""
    if not isinstance(expr, str):
        return expr
    try:
        tree = ast.parse(expr, mode="eval")
    except SyntaxError as exc:
        raise NoRecipe("%s: 不是合法表达式 %r（%s）" % (where, expr, exc.msg))
    _check(tree, where)
    scope = dict(_GLOBALS)
    scope.update(env)
    try:
        return eval(compile(tree, "<recipe>", "eval"), {"__builtins__": {}}, scope)
    except NameError as exc:
        raise NoRecipe("%s: 名字没有定义 %s（表达式 %r）" % (where, exc, expr))
    except Exception as exc:                      # a bad recipe is a refusal, not a crash
        raise NoRecipe("%s: 求值失败 %r（%s: %s）"
                       % (where, expr, type(exc).__name__, str(exc)[:120]))


def _resolve(value, env, where):
    """``"=expr"`` is arithmetic; every other string is a literal.

    The ``=`` is not decoration.  Without it, ``"unit": "mm"`` and ``"r": "R"``
    are indistinguishable until one of them raises NameError, and a recipe file
    where the meaning of a value depends on whether a variable happens to exist
    is a recipe file nobody can read two months later.
    """
    if isinstance(value, str):
        if value.startswith("="):
            return evaluate(value[1:], env, where)
        return value
    if isinstance(value, list):
        return [_resolve(v, env, where) for v in value]
    if isinstance(value, dict):
        return {k: _resolve(v, env, where) for k, v in value.items()}
    return value


# --------------------------------------------------------------------------
# build: spec -> the plan cad_stage consumes
# --------------------------------------------------------------------------
def build(spec, names=None):
    """The analytic description of the single solid this spec must produce.

    Same keys ``cad_stage.plan`` has always returned -- ``family``, ``model``,
    ``part``, the echoed dimensions, ``label``, ``volume_mm3``, ``bbox_mm``,
    plus either ``build`` (tool calls) or ``tree`` (feature tree).
    """
    spec = dict(spec or {})
    rid, rec = pick(spec)

    # Defaults live in the recipe: the drawing's nominal numbers belong next to
    # the geometry they size, not in a Python literal three files away.
    env = {}
    for key, value in (rec.get("defaults") or {}).items():
        env[key] = value
    env.update({k: v for k, v in spec.items() if k not in ("task_type", "recipe")})
    scope = lambda: {**env, **spec}          # noqa: E731 -- read-only snapshot
    for key, expr in (rec.get("expr") or {}).items():
        env[key] = _resolve(expr, scope(), "recipe %s: %s" % (rid, key))
    for key, expr in (rec.get("derive") or {}).items():
        env[key] = _resolve(expr, scope(), "recipe %s: 派生 %s" % (rid, key))

    _require(rec, env, rid)

    # Build the geometry first: a prism's volume and bbox are read off the
    # polygon it actually extrudes, not off a second copy in the recipe.
    features = _features(rec, env, rid) if rec["build"] == "tree" else []
    steps = _steps(rec, env, rid) if rec["build"] == "steps" else []

    volume = _volume(rec, env, rid, features)
    bbox = _bbox(rec, env, rid, features)

    plan = {"family": rec.get("plan_family") or rid,
            "recipe": rid,
            "model": str((names or {}).get("model") or rec.get("model") or "Part"),
            "part": str((names or {}).get("part") or rec.get("part") or "Part"),
            "label": _label(rec, env),
            "volume_mm3": volume,
            "bbox_mm": bbox,
            "build": [],
            "dims": {}}

    for key, expr in (rec.get("echo") or {}).items():
        value = env[expr] if isinstance(expr, str) and expr in env else _resolve(expr, env, rid)
        plan[key] = value
        plan["dims"][key] = value

    if rec["build"] == "steps":
        plan["build"] = steps
    else:
        tree = {"name": _fmt(rec.get("tree_name") or rid, env),
                "features": features,
                "expect": {"volume_mm3": round(volume, 1),
                           "volume_tol_pct": float(rec.get("volume_tol_pct", 0.5)),
                           "bbox_mm": bbox}}
        plan["tree"] = tree
    return plan


def _require(rec, env, rid):
    for req in rec.get("require") or []:
        where = "recipe %s 的自检" % rid
        if evaluate(req.get("when"), env, where):
            raise NoRecipe(_fmt(req.get("say") or req.get("when"), env))


def _polygon_of(features):
    """The first polygon feature, as (points, depth) -- what a prism IS."""
    for feat in features or []:
        if feat.get("shape") == "polygon" and feat.get("points"):
            return feat["points"], feat.get("depth")
    return None, None


def _volume(rec, env, rid, features=None):
    if rec.get("volume_of") == "prism":
        pts, depth = _polygon_of(features)
        if not pts:
            raise NoRecipe("recipe %s: volume_of=prism 需要一个 polygon 特征" % rid)
        return abs(_shoelace(pts)) * float(depth)
    terms = rec.get("volume")
    if not isinstance(terms, list) or not terms:
        raise NoRecipe("recipe %s: 没写 volume，闸门就没有可比的目标值" % rid)
    value = None
    for term in terms:
        if isinstance(term, dict):
            if not evaluate(term.get("when", "True"), env, "recipe %s: volume when" % rid):
                continue
            number = float(_resolve(term["expr"], env, "recipe %s: volume" % rid))
            value = number if value is None else (
                value + number if term.get("op", "+") == "+" else value - number)
        else:
            number = float(_resolve(term, env, "recipe %s: volume" % rid))
            value = number if value is None else value + number
    return value


def _bbox(rec, env, rid, features=None):
    if rec.get("bbox_of") == "points":
        pts, depth = _polygon_of(features)
        if not pts:
            raise NoRecipe("recipe %s: bbox_of=points 需要一个 polygon 特征" % rid)
        xs = [float(p[0]) for p in pts]
        ys = [float(p[1]) for p in pts]
        return [min(xs), min(ys), 0.0, max(xs), max(ys), float(depth)]
    box = _resolve(rec.get("bbox"), env, "recipe %s: bbox" % rid)
    return [float(v) for v in box]


def _steps(rec, env, rid):
    out = []
    for item in rec.get("steps") or []:
        if not isinstance(item, (list, tuple)) or len(item) != 2:
            raise NoRecipe("recipe %s: 每个 step 必须是 [工具名, 参数字典]" % rid)
        tool, args = item
        out.append((str(tool), _resolve(dict(args or {}), env, "recipe %s: step %s" % (rid, tool))))
    return out


def _features(rec, env, rid):
    out = []
    for feat in rec.get("features") or []:
        if not isinstance(feat, dict):
            raise NoRecipe("recipe %s: feature 必须是对象" % rid)
        if feat.get("when") is not None and not evaluate(feat["when"], env,
                                                         "recipe %s: feature when" % rid):
            continue
        one = {k: v for k, v in feat.items() if k != "when"}
        out.append(_resolve(one, env, "recipe %s: feature" % rid))
    return out


def _label(rec, env):
    text = "".join(_fmt(part, env) for part in rec.get("label") or [])
    for extra in rec.get("label_more") or []:
        if evaluate(extra.get("when", "True"), env, "label"):
            text += _fmt(extra.get("text") or "", env)
    return text


def _fmt(template, env):
    """``{HL:g}`` against the recipe env, leaving unknown braces alone."""
    if not isinstance(template, str):
        return str(template)
    safe = {k: v for k, v in env.items()
            if isinstance(v, (int, float)) and not isinstance(v, bool)}
    try:
        return template.format(**safe)
    except (KeyError, IndexError, ValueError):
        return template


def _shoelace(points):
    area = 0.0
    n = len(points)
    for i in range(n):
        x1, y1 = float(points[i][0]), float(points[i][1])
        x2, y2 = float(points[(i + 1) % n][0]), float(points[(i + 1) % n][1])
        area += x1 * y2 - x2 * y1
    return area / 2.0


# --------------------------------------------------------------------------
# capability: what the library can answer, derived -- never typed twice
# --------------------------------------------------------------------------
def capability_rows():
    """One row per recipe: what it builds, which task types reach it, is it whole."""
    rows = []
    for rid, rec in recipes().items():
        prims = set()
        for feat in rec.get("features") or []:
            prims.add("extrude_%s" % feat.get("shape", "ring"))
            if feat.get("op") == "plane":
                prims.add("plane_offset")
        for tool, _args in rec.get("steps") or []:
            prims.add(tool)
        missing = sorted(p for p in prims
                         if p in primitives() and not primitives()[p].get("verified"))
        rows.append({"recipe": rid,
                     "label": rec.get("title") or rid,
                     "serves": list(rec.get("serves") or []),
                     "build": rec.get("build"),
                     "verified": not missing,
                     "unverified": missing})
    return rows


def _default_env(rec):
    """A best-effort env for printing a label with no spec (numbers only)."""
    env = {}
    for key, expr in (rec.get("expr") or {}).items():
        try:
            env[key] = evaluate(expr, dict(env))
        except NoRecipe:
            env[key] = float("nan")
    return env


def describe():
    lines = ["几何配方库 v%s（%d 条）" % (registry().get("version"), len(recipes()))]
    for row in capability_rows():
        flag = "" if row["verified"] else "  <未验证：%s>" % "、".join(row["unverified"])
        serves = "、".join(row["serves"]) or "只能被 recipe 显式点名"
        lines.append("  %-16s %-24s 服务 %s%s"
                     % (row["recipe"], row["label"], serves, flag))
    return "\n".join(lines)


def prompt_block():
    """The router-prompt form: what the library can BUILD (judging is separate).

    Two groups, because they answer two different questions and merging them was
    a lie in both directions: a shape that serves a family is fully wired
    (geometry + mesh + criteria), while a shape with no family is a part we can
    build and cannot yet judge.  Listing them together told the model that a
    plate had no acceptance criterion, which is exactly the kind of sentence a
    router then repeats to a user.
    """
    wired, build_only = [], []
    for row in capability_rows():
        (wired if (row["serves"] and row["verified"]) else build_only).append(row)

    out = ["FULLY WIRED -- geometry, mesh and criteria all exist:"]
    if wired:
        out.extend("- `%s` (%s): serves %s"
                   % (row["recipe"], row["label"], "、".join(row["serves"]))
                   for row in wired)
    else:
        out.append("- (none)")

    if build_only:
        out.append("")
        out.append("BUILD-ONLY -- measurable geometry, no acceptance criterion yet:")
        for row in build_only:
            why = ("serves %s but an action is unverified: %s"
                   % ("、".join(row["serves"]), "、".join(row["unverified"]))
                   if row["serves"] else "no task family uses it")
            out.append("- `%s` (%s): %s" % (row["recipe"], row["label"], why))
    return "\n".join(out)


def render_md():
    """The skill document's RECIPES block -- what can be built, and what cannot."""
    lines = ["| 配方 | 建什么 | 谁在用 | 全部动作已实测 |",
             "|---|---|---|---|"]
    for row in capability_rows():
        serves = "、".join(row["serves"]) or "需显式点名 `recipe`"
        lines.append("| `%s` | %s | %s | %s |"
                     % (row["recipe"], row["label"], serves,
                        "是" if row["verified"] else "**否**（缺 %s）"
                        % "、".join(row["unverified"])))
    unverified = sorted(p for p, v in primitives().items() if not v.get("verified"))
    if unverified:
        lines.append("")
        lines.append("**没有实测过、因此任何配方都不许用**的动作：%s。"
                     "要建这类形状（例如棱台需要放样或拔模），先在真机上探一次，"
                     "把结果写进 `agent/recipes.json` 的 primitives，再加一条 recipe。"
                     % "、".join("`%s`" % p for p in unverified))
    lines.append("")
    lines.append("加一个形状 = 在 `agent/recipes.json` 加一条 recipe（形状是数据，不是代码）；"
                 "要让自然语言也认得它，再在 `agent/capabilities.json` 的 task_families 加一族。"
                 "两处都是数据文件，不需要改流水线。")
    return "\n".join(lines)


if __name__ == "__main__":
    print(describe())
