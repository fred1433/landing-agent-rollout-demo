"""Checks the agent's JSON before anything is shown.

The model only chooses ids (metrics, rules) and writes three short free-text fields.
Numbers, names, dates and rule wording are printed by code from the data and the
rulebook, so the free text must not carry any of them.
"""
from __future__ import annotations

import json
import re

KINDS = {"promotion", "non_discount_test", "creative_refresh", "budget_shift", "hold"}
TEXT_FIELDS = (("summary",), ("recommendation", "text"), ("recommendation", "why"))
MAX_LEN = 420


def extract_json(raw: str) -> dict:
    s = raw.strip()
    m = re.search(r"```(?:json)?\s*(\{.*\})\s*```", s, re.S)
    if m:
        s = m.group(1)
    start, end = s.find("{"), s.rfind("}")
    if start < 0 or end < 0:
        raise ValueError("no JSON object in the reply")
    return json.loads(s[start:end + 1])


def _get(d: dict, path: tuple):
    for k in path:
        if not isinstance(d, dict) or k not in d:
            return None
        d = d[k]
    return d


def validate(out: dict, metric_ids: set[str], rule_ids: set[str], forbidden_names: set[str]) -> list[str]:
    errors: list[str] = []
    if not isinstance(out, dict):
        return ["reply is not a JSON object"]
    flags = out.get("flags")
    if not isinstance(flags, list) or not all(isinstance(f, str) for f in flags):
        errors.append("flags must be a list of metric ids")
    else:
        for f in flags:
            if f not in metric_ids:
                errors.append(f"unknown metric id in flags: {f}")
    rec = out.get("recommendation")
    if not isinstance(rec, dict):
        errors.append("recommendation missing")
    elif rec.get("kind") not in KINDS:
        errors.append(f"recommendation.kind must be one of {sorted(KINDS)}")
    applied = out.get("rules_applied")
    if not isinstance(applied, list):
        errors.append("rules_applied must be a list")
    else:
        for r in applied:
            if r not in rule_ids:
                errors.append(f"rules_applied names a rule this run was not given: {r}")
    for path in TEXT_FIELDS:
        text = _get(out, path)
        name = ".".join(path)
        if not isinstance(text, str) or not text.strip():
            errors.append(f"{name} is empty")
            continue
        if len(text) > MAX_LEN:
            errors.append(f"{name} is longer than {MAX_LEN} characters")
        if re.search(r"\d", text):
            errors.append(f"{name} contains a digit")
        if re.search(r"[%€$£]", text):
            errors.append(f"{name} contains a percentage or currency sign")
        low = text.lower()
        for n in forbidden_names:
            if n and re.search(r"\b" + re.escape(n.lower()) + r"\b", low):
                errors.append(f"{name} contains a name: {n}")
    return errors
