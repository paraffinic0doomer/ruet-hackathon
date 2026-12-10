"""Condition evaluation and rule-engine step (Rule Language §1.1–§1.4)."""
from __future__ import annotations

import os
import unicodedata

from .util import MISSING, is_bool, is_int, is_str

SEVERITY = {"APPROVE": 0, "HOLD": 1, "DECLINE": 2}
# How to combine several matched rules: "severity" (most severe wins) or "first".
COMBINE = os.environ.get("NW_COMBINE", "severity")


def _same_type(a, b) -> bool:
    if is_bool(a) or is_bool(b):
        return is_bool(a) and is_bool(b)
    if is_int(a) or is_int(b):
        return is_int(a) and is_int(b)
    if is_str(a) or is_str(b):
        return is_str(a) and is_str(b)
    return False


def _scalar(v) -> bool:
    return is_bool(v) or is_int(v) or is_str(v)


def _norm(s: str) -> str:
    return unicodedata.normalize("NFC", s).lower()


def eval_leaf(fact_val, op: str, value) -> bool:
    if op == "is_missing":
        return fact_val is MISSING or fact_val is None
    if fact_val is MISSING or fact_val is None:
        return False
    if op in ("eq", "neq"):
        if not _scalar(fact_val) or not _scalar(value) or not _same_type(fact_val, value):
            return False
        return (fact_val == value) if op == "eq" else (fact_val != value)
    if op in ("gt", "gte", "lt", "lte"):
        if not is_int(fact_val) or not is_int(value):
            return False
        return {"gt": fact_val > value, "gte": fact_val >= value,
                "lt": fact_val < value, "lte": fact_val <= value}[op]
    if op in ("in", "not_in"):
        if not isinstance(value, list) or not _scalar(fact_val):
            return False
        hit = any(_scalar(x) and _same_type(fact_val, x) and x == fact_val for x in value)
        return hit if op == "in" else not hit
    if op == "contains_any":
        if not is_str(fact_val) or not isinstance(value, list):
            return False
        f = _norm(fact_val)
        return any(is_str(x) and _norm(x) in f for x in value)
    return False


def eval_cond(cond, get) -> bool:
    if not isinstance(cond, dict):
        return False
    if "all" in cond:
        return all(eval_cond(c, get) for c in cond["all"])
    if "any" in cond:
        return any(eval_cond(c, get) for c in cond["any"])
    if "not" in cond:
        return not eval_cond(cond["not"], get)
    if "fact" in cond:
        return eval_leaf(get(cond["fact"]), cond.get("op"), cond.get("value"))
    return False


def facts_read(cond, out: list):
    if not isinstance(cond, dict):
        return
    for k in ("all", "any"):
        if k in cond:
            for c in cond[k]:
                facts_read(c, out)
            return
    if "not" in cond:
        facts_read(cond["not"], out)
        return
    f = cond.get("fact")
    if isinstance(f, str) and not f.startswith("event.") and f not in out:
        out.append(f)


def run_rules(ruleset, get):
    """Evaluate enabled rules in (priority, id) order; a matching stop rule ends evaluation.

    Combination, as clarified by the organizers: the final decision is the strictest of the matched
    rules (DECLINE > HOLD > APPROVE); reason_codes come only from the matched rules whose decision
    is that winning decision, in evaluation order, de-duplicated, NONE dropped when a fraud family
    is present; matched_rules still lists every matched rule; freeze when the final decision is
    DECLINE and any matched DECLINE rule freezes (Problem Statement §10.2 step 6).
    Returns (decision, reasons, matched_ids, freeze)."""
    if ruleset is None:
        return "APPROVE", ["NONE"], [], False
    matched = []
    for r in ruleset.rules:
        if not r["enabled"]:
            continue
        if eval_cond(r["when"], get):
            matched.append(r)
            if r["stop"]:
                break
    if not matched:
        d = ruleset.default
        return d.get("decision", "APPROVE"), [d.get("reason", "NONE")], [], False
    if COMBINE == "first":
        decision = matched[0]["decision"]
    else:
        decision = max((m["decision"] for m in matched), key=lambda d: SEVERITY.get(d, 0))
    reasons = []
    for m in matched:
        if m["decision"] == decision and m["reason"] not in reasons:
            reasons.append(m["reason"])
    if len(reasons) > 1 and "NONE" in reasons:
        reasons.remove("NONE")
    freeze = decision == "DECLINE" and any(m["decision"] == "DECLINE" and m.get("freeze") for m in matched)
    return decision, reasons, [m["id"] for m in matched], freeze
