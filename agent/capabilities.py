#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Single accessor for the capability registry (``agent/capabilities.json``).

Everything that needs to know "which tools exist, what they can and cannot do,
which task families are in scope, which numbers are legal" asks this module.
No other module reads the JSON directly, so the registry has exactly one
reader and every consumer is a derivative of it.

Two rules this module exists to enforce:

1.  **One fact, one place.**  The harness policy tables, the client guardrail
    timeouts, the spec limits, the Chinese field labels, the routing prompt,
    the loop-engine tool list and the refusal wording are all generated from
    here.  ``scripts/capability_check.py`` fails the build when a derivative
    drifts.
2.  **Capability must not describe arithmetic.**  This registry says what the
    software can be asked to do.  It says nothing about how a result is judged
    and nothing about the modelling recipe -- those live in
    ``verification.py`` / ``failure_modes.py`` and ``workflow_policy.json``.
    Knowledge may change how we phrase things; it must never change how a
    number is computed.

Loaded once, cached.  ``reload()`` exists for tests that rewrite the file.
"""

from __future__ import annotations

import json
from pathlib import Path

HERE = Path(__file__).resolve().parent
REGISTRY_PATH = HERE / "capabilities.json"

_CACHE = {}


# --------------------------------------------------------------------------
# load
# --------------------------------------------------------------------------
def _load():
    with open(str(REGISTRY_PATH), "r", encoding="utf-8") as handle:
        data = json.load(handle)
    if not isinstance(data.get("tools"), dict) or not data["tools"]:
        raise RuntimeError("capabilities.json: 'tools' must be a non-empty object")
    if not isinstance(data.get("task_families"), dict) or not data["task_families"]:
        raise RuntimeError("capabilities.json: 'task_families' must be a non-empty object")
    return data


def registry():
    if "reg" not in _CACHE:
        _CACHE["reg"] = _load()
    return _CACHE["reg"]


def reload():
    _CACHE.pop("reg", None)
    return registry()


def version():
    return registry().get("version")


def environment():
    return registry()["environment"]


# --------------------------------------------------------------------------
# tools
# --------------------------------------------------------------------------
def tools():
    """Ordered mapping name -> tool entry (file order is the display order)."""
    return registry()["tools"]


def tool_names():
    return list(tools().keys())


def tool(name):
    entry = tools().get(name)
    if entry is None:
        raise KeyError("tool %r is not in the capability registry" % (name,))
    return entry


def has_tool(name):
    return name in tools()


def blocked_tools():
    return [n for n, t in tools().items() if t.get("blocked")]


def blocked_reason(name):
    return tool(name).get("blocked_reason") or ""


def timeouts(include_blocked=False):
    """name -> float seconds for every CALLABLE tool (blocked ones excluded).

    A blocked tool never reaches a timeout, so putting its own 3600 s default
    into ``timeouts.per_tool`` would only invite confusion -- and it would break
    the selftest that compares this table with the harness policy JSON.
    """
    out = {}
    for name, entry in tools().items():
        if entry.get("blocked") and not include_blocked:
            continue
        out[name] = float(entry.get("timeout_s", 45))
    return out


def tool_timeout(name):
    """Declared timeout for one tool, blocked or not."""
    return float(tool(name).get("timeout_s", 45))


def idempotent_tools():
    return [n for n, t in tools().items() if t.get("idempotent")]


def tool_role_table():
    """role -> sorted tool names allowed in that role (blocked tools excluded).

    ``full`` is the wildcard role and carries ``["*"]``; it is added by
    :func:`harness_roles` so that a role edit here cannot silently widen it.
    """
    table = {}
    for name, entry in tools().items():
        if entry.get("blocked"):
            continue
        for role in entry.get("roles") or []:
            table.setdefault(role, []).append(name)
    return {role: sorted(names) for role, names in table.items()}


def harness_roles():
    """The ``roles`` block of the harness policy, generated from the registry."""
    table = tool_role_table()
    roles = {"full": {"allowed_tools": ["*"], "allow_job_submit": True}}
    for role in ("preprocess", "solve", "post"):
        roles[role] = {
            "allowed_tools": list(table.get(role, [])),
            "allow_job_submit": _allow_submit(role),
        }
    return roles


def _allow_submit(role):
    # No registered tool path submits through the MCP ``submit_job`` tool (it is
    # blocked everywhere).  ``solve`` keeps the permission bit because the
    # in-kernel ``job.submit`` chunk runs under that role; the gate is on the
    # tool name, not on the intent.
    return role in ("full", "solve")


def param_rules():
    """``param_rules`` block for the harness policy (numbers only)."""
    return {k: {"min": v["min"], "max": v["max"]} for k, v in registry()["param_rules"].items()}


def param_rule(name):
    return registry()["param_rules"].get(name)


def kernel_traps():
    return list(registry().get("kernel_traps") or [])


# --------------------------------------------------------------------------
# spec limits and labels
# --------------------------------------------------------------------------
def spec_families():
    """The spec-limit namespaces that actually exist ('cube' / 'plate' / 'shell').

    A third vocabulary, and the one that is easiest to confuse with the other
    two: ``task_families`` are what a user asks for (``shell_cyl``),
    ``workflow.family_of`` is how it is discretised (``hex``/``tet``/``shell``),
    and these are the blocks ``spec_limits`` is keyed by.  Anything that wants
    "every family" has to say WHICH family it means -- a reader that guessed was
    how ``check_registry`` ended up looping over a hardcoded ``("cube",
    "plate")`` and silently checking nothing for the third one.
    """
    return sorted(registry()["spec_limits"])


def limits(family):
    """field -> (lo, hi) for a spec family (see ``spec_families()``)."""
    block = registry()["spec_limits"].get(family)
    if not block:
        raise KeyError("no spec_limits for family %r" % (family,))
    return {k: (v["min"], v["max"]) for k, v in block.items()}


def limit_units(family):
    block = registry()["spec_limits"].get(family) or {}
    return {k: v.get("unit", "") for k, v in block.items()}


def field_labels():
    return dict(registry()["field_labels"])


def label(field):
    return field_labels().get(str(field).split(".")[-1], field)


# --------------------------------------------------------------------------
# task families
# --------------------------------------------------------------------------
def families():
    return registry()["task_families"]


def family(key):
    entry = families().get(key)
    if entry is None:
        raise KeyError("task family %r is not in the capability registry" % (key,))
    return entry


def family_labels():
    return {k: v["label"] for k, v in families().items()}


def can_do_phrase():
    """Human phrase enumerating the in-scope families, used in refusal text."""
    joiner = registry()["refusals"].get("can_do_join", "、")
    return joiner.join(v["label"] for v in families().values())


def default_replies():
    """kind -> refusal wording, with the family list substituted in."""
    raw = registry()["refusals"]
    can = can_do_phrase()
    out = {}
    for kind in ("unsupported", "chat", "invalid"):
        text = raw[kind]
        out[kind] = text.replace("{can_do}", can) if "{can_do}" in text else text
    return out


def global_out_of_scope():
    return list(registry().get("global_out_of_scope") or [])


# --------------------------------------------------------------------------
# renderers (documents and prompts)
# --------------------------------------------------------------------------
def tool_table_md(role=None):
    """Markdown bullet list of tools; blocked ones carry their warning inline."""
    lines = []
    for name, entry in tools().items():
        if role is not None and role not in (entry.get("roles") or []):
            continue
        line = entry.get("loop_hint") or ("`%s` - %s" % (name, entry.get("summary", "")))
        lines.append("- " + line)
    return "\n".join(lines)


def loop_tool_lines():
    """The 'TOOLS YOU MAY USE' list for the loop-engine system prompt.

    Only tools marked ``loop_denied: false`` are offered.  The rest exist and
    may even be allowed by the harness, but this task has a scripted playbook
    and extra options only invite wandering -- so the prompt is deliberately
    narrower than the gate.
    """
    lines = []
    for name, entry in tools().items():
        if entry.get("loop_denied"):
            continue
        lines.append(entry.get("loop_hint") or ("- `%s` - %s" % (name, entry.get("summary", ""))))
    return "\n".join(lines)


def loop_unlisted_names():
    """Tools that exist but are not offered to the loop engine (sorted)."""
    return [n for n, e in tools().items() if e.get("loop_denied") and not e.get("blocked")]


def loop_named_forbidden():
    """The handful the prompt must forbid by name (they are too tempting)."""
    named = registry().get("loop_named_forbidden") or []
    missing = [n for n in named if n not in tools()]
    if missing:
        raise RuntimeError("loop_named_forbidden names unknown tools: %s" % ", ".join(missing))
    return list(named)


def loop_forbidden_lines():
    """'NEVER call X' lines: blocked tools first, then the named-forbidden ones."""
    lines = []
    for name, entry in tools().items():
        if not entry.get("blocked"):
            continue
        lines.append("NEVER call `%s`: %s" % (name, entry.get("blocked_reason") or entry.get("summary", "")))
    named = loop_named_forbidden()
    if named:
        lines.append("NEVER call %s or any tool outside the list above - the playbook only needs the tools listed."
                     % ", ".join("`%s`" % n for n in named))
    return lines


def families_extract_block():
    """The (a)/(b)/(c) routing blocks of the extraction prompt, as one string.

    Field hints come from the registry, so adding a field to a family adds it
    to the router in the same edit.  The letters are generated, not hardcoded:
    knife 19 added a third family and the old ``"ab"[idx] else "z"`` scheme
    would have labelled families three and four both "z".
    """
    chunks = []
    for idx, (key, fam) in enumerate(families().items()):
        letter = chr(ord("a") + idx) if idx < 26 else "z"
        desc = fam.get("extract_desc") or fam["one_line"]
        head = ('%s) It IS a %s request -> extract its parameters:\n'
                '   {"kind": "task", "task_type": "%s", ...}' % (letter, desc, key))
        body = ["   optional fields (omit any you are not sure about; never invent a value):"]
        for field in fam.get("fields", []):
            unit = field.get("unit") or ""
            note = (" [unit: %s]" % unit) if unit else ""
            body.append('     "%s": %s%s' % (field["name"], field.get("hint", ""), note))
        chunks.append(head + "\n" + "\n".join(body))
    return "\n\n".join(chunks)


def out_of_scope_examples():
    """English refusal examples for the router prompt (deduplicated, in order)."""
    items = []
    for fam in families().values():
        items.extend(fam.get("refuse_examples") or [])
    items.extend(registry().get("global_refuse_examples") or [])
    seen = []
    for item in items:
        if item not in seen:
            seen.append(item)
    return seen


def skill_tool_block():
    """Tool table + hard boundaries, for the skill document."""
    lines = ["| 工具 | 是什么 | 能不能用 |", "|---|---|---|"]
    for name, entry in tools().items():
        if entry.get("blocked"):
            verdict = "**禁用**"
        elif entry.get("loop_denied"):
            prefer = entry.get("prefer")
            verdict = ("可用；本项目改用 `%s`" % prefer) if prefer else "可用；当前流程不用"
        else:
            verdict = "可用"
        lines.append("| `%s` | %s | %s |" % (name, entry.get("summary", ""), verdict))
    return "\n".join(lines)


def skill_boundary_block():
    """What the agent can and cannot accept, for the skill document."""
    lines = []
    for key, fam in families().items():
        lines.append("### %s (`%s`)" % (fam["label"], key))
        lines.append("")
        lines.append("- 能做：%s" % fam["one_line"])
        for item in fam.get("can", []):
            lines.append("  - %s" % item)
        lines.append("- 不能做：")
        for item in fam.get("out_of_scope", []):
            lines.append("  - %s" % item)
        lines.append("")
    if global_out_of_scope():
        lines.append("### 两类任务之外，一律不做")
        lines.append("")
        for item in global_out_of_scope():
            lines.append("- %s" % item)
    return "\n".join(lines)


def skill_trap_block():
    """Kernel traps table, for the skill document's troubleshooting section."""
    lines = ["| 动作 | 后果 | 怎么做 |", "|---|---|---|"]
    for trap in kernel_traps():
        lines.append("| %s | %s | %s |" % (trap["name"], trap["why"], trap["instead"]))
    return "\n".join(lines)


# --------------------------------------------------------------------------
# self-description (what the agent tells a human it can do)
# --------------------------------------------------------------------------
def describe():
    """One screen of plain text: tools, families, limits.  For --capabilities."""
    out = []
    env = environment()
    out.append("Abaqus/CAE: %s, kernel Python %s, bridge %s:%s (plugin %s)" % (
        env["gui"], env["kernel_python"], env["bridge"]["host"], env["bridge"]["port"],
        env["bridge"]["plugin_version"]))
    out.append("")
    out.append("tools (%d):" % len(tools()))
    for name, entry in tools().items():
        flag = " [BLOCKED]" if entry.get("blocked") else ""
        out.append("  %-24s %-8s %s%s" % (name, entry.get("kind"), entry.get("summary"), flag))
    out.append("")
    out.append("task families (%d):" % len(families()))
    for key, fam in families().items():
        out.append("  %-18s %s (target level %s)" % (key, fam["label"], fam.get("target_level")))
    return "\n".join(out)


if __name__ == "__main__":
    print(describe())
