"""Strict condition evaluator (Rule Language §1.3, §1.4) and ruleset evaluation (§1.2)."""
from __future__ import annotations

import unicodedata

from ..util import is_int, is_str, strict_eq

SEVERITY = {"APPROVE": 0, "HOLD": 1, "DECLINE": 2}


def _norm(s: str) -> str:
    return unicodedata.normalize("NFC", s).lower()


def eval_leaf(op: str, fact, value) -> bool:
    if op == "is_missing":
        return fact is None
    if fact is None:
        return False
    if op == "eq":
        return strict_eq(fact, value)
    if op == "neq":
        # Different types: the leaf is false (not "not equal").
        return _same_json_type(fact, value) and fact != value
    if op in ("gt", "gte", "lt", "lte"):
        if not is_int(fact) or not is_int(value):
            return False
        if op == "gt":
            return fact > value
        if op == "gte":
            return fact >= value
        if op == "lt":
            return fact < value
        return fact <= value
    if op in ("in", "not_in"):
        if not isinstance(value, list):
            return False
        if isinstance(fact, (dict, list)):
            return False
        hit = any(strict_eq(fact, v) for v in value)
        return hit if op == "in" else not hit
    if op == "contains_any":
        if not is_str(fact) or not isinstance(value, list):
            return False
        f = _norm(fact)
        for v in value:
            if is_str(v) and _norm(v) in f:
                return True
        return False
    return False


def _same_json_type(a, b) -> bool:
    from ..util import json_type
    return json_type(a) == json_type(b)


def eval_cond(cond, get_fact) -> bool:
    if not isinstance(cond, dict):
        return False
    if "all" in cond:
        return all(eval_cond(c, get_fact) for c in cond["all"])
    if "any" in cond:
        return any(eval_cond(c, get_fact) for c in cond["any"])
    if "not" in cond:
        return not eval_cond(cond["not"], get_fact)
    if "fact" in cond:
        return eval_leaf(cond.get("op"), get_fact(cond["fact"]), cond.get("value"))
    return False


def facts_read(cond, out: list):
    """Collect fact keywords in order of appearance (deduplicated)."""
    if not isinstance(cond, dict):
        return out
    for k in ("all", "any"):
        if k in cond:
            for c in cond[k]:
                facts_read(c, out)
            return out
    if "not" in cond:
        return facts_read(cond["not"], out)
    f = cond.get("fact")
    if isinstance(f, str) and f not in out:
        out.append(f)
    return out


def ordered_rules(rules: list) -> list:
    """Enabled rules, lower priority first, ties by id in code-point order."""
    return sorted((r for r in rules if r.get("enabled")),
                  key=lambda r: (r["priority"], r["id"]))


def evaluate(ruleset: dict, get_fact):
    """Return (decision, reason_codes, matched_rule_objects)."""
    matched = []
    for r in ordered_rules(ruleset["rules"]):
        if r.get("when") is None:  # rule we could not compile: never matches
            continue
        if eval_cond(r["when"], get_fact):
            matched.append(r)
            if r.get("stop"):
                break
    return combine(ruleset, matched)


def combine(ruleset: dict, matched: list):
    """How several matched rules become one decision (organizers' clarification).

    decision: the strictest matched decision (DECLINE > HOLD > APPROVE).
    reason_codes: reasons ONLY of the matched rules whose decision is that winning decision,
    in evaluation order, de-duplicated, NONE dropped unless nothing else is left.
    matched_rules (returned as `matched`) still lists every matched rule.
    No match: the ruleset default.
    """
    if not matched:
        d = ruleset["default"]
        return d["decision"], [d["reason"]], []
    decision = max((r["then"]["decision"] for r in matched), key=lambda d: SEVERITY[d])
    reasons = []
    for r in matched:
        if r["then"]["decision"] != decision:
            continue
        rc = r["then"]["reason"]
        if rc != "NONE" and rc not in reasons:
            reasons.append(rc)
    return decision, (reasons or ["NONE"]), matched
