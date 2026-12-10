from __future__ import annotations

import unicodedata
from dataclasses import dataclass
from typing import Any

from app.features import REPORTABLE_FACT_KEYWORDS, compute_fact

DECISION_SEVERITY: dict[str, int] = {
    "APPROVE": 1,
    "HOLD": 2,
    "DECLINE": 3,
}


@dataclass(frozen=True)
class CompiledRule:
    id: str
    priority: int
    enabled: bool
    when: dict[str, Any]
    decision: str
    reason: str
    freeze: bool
    stop: bool


@dataclass(frozen=True)
class CompiledRuleset:
    version: str
    default_decision: str
    default_reason: str
    rules: list[CompiledRule]


@dataclass(frozen=True)
class EvaluationResult:
    decision: str
    reason_codes: list[str]
    matched_rules: list[str]
    should_freeze: bool
    facts: dict[str, Any]


def _strict_eq(a: Any, b: Any) -> bool:
    return type(a) is type(b) and a == b


def _normalize_str(s: str) -> str:
    return unicodedata.normalize("NFC", s).lower()


def collect_fact_keywords(condition: dict[str, Any], out: list[str]) -> None:
    """Recursively collect every fact keyword referenced in a condition AST."""
    if "fact" in condition:
        fact_name = condition["fact"]
        if isinstance(fact_name, str) and fact_name not in out:
            out.append(fact_name)
    elif "all" in condition:
        for child in condition["all"]:
            collect_fact_keywords(child, out)
    elif "any" in condition:
        for child in condition["any"]:
            collect_fact_keywords(child, out)
    elif "not" in condition:
        collect_fact_keywords(condition["not"], out)


def evaluate_condition(
    condition: dict[str, Any], fact_cache: dict[str, Any], event: dict[str, Any], session: Any
) -> bool:
    if "all" in condition:
        return all(
            evaluate_condition(child, fact_cache, event, session)
            for child in condition["all"]
        )
    if "any" in condition:
        return any(
            evaluate_condition(child, fact_cache, event, session)
            for child in condition["any"]
        )
    if "not" in condition:
        return not evaluate_condition(condition["not"], fact_cache, event, session)

    fact_name: str = condition["fact"]
    op: str = condition["op"]
    target: Any = condition.get("value")

    if fact_name not in fact_cache:
        fact_cache[fact_name] = compute_fact(fact_name, event, session)
    fact_val = fact_cache[fact_name]

    if op == "is_missing":
        return fact_val is None

    # Rule Language §1.4: For every operator except is_missing, the leaf is
    # false if the fact is missing, null, or of a type the operator/value does not accept.
    if fact_val is None:
        return False

    if op == "eq":
        return _strict_eq(fact_val, target)

    if op == "neq":
        if type(fact_val) is not type(target):
            return False
        return fact_val != target

    if op in ("gt", "gte", "lt", "lte"):
        if type(fact_val) is not int or type(target) is not int:
            return False
        if op == "gt":
            return fact_val > target
        if op == "gte":
            return fact_val >= target
        if op == "lt":
            return fact_val < target
        return fact_val <= target

    if op == "in":
        if not isinstance(target, list):
            return False
        return any(_strict_eq(fact_val, elem) for elem in target)

    if op == "not_in":
        if not isinstance(target, list):
            return False
        return all(not _strict_eq(fact_val, elem) for elem in target)

    if op == "contains_any":
        if type(fact_val) is not str or not isinstance(target, list):
            return False
        haystack = _normalize_str(fact_val)
        for elem in target:
            if type(elem) is str and _normalize_str(elem) in haystack:
                return True
        return False

    return False


def combine(
    matched: list[CompiledRule],
    default_decision: str,
    default_reason: str,
) -> tuple[str, list[str], bool]:
    """Combine outcomes when one or more rules match.

    ASSUMPTION (not explicitly stated in the PDFs):
    - Decision: highest severity among matched rules (DECLINE > HOLD > APPROVE).
    - reason_codes: reasons of all matched rules in evaluation order, de-duplicated
      preserving first-seen order, dropping "NONE"; falls back to ["NONE"] if empty.
    - freeze: true iff final decision is DECLINE and any matched DECLINE rule has freeze=True
      (this part IS explicitly stated in Problem Statement §10.2 step 6).
    - If no rule matches: returns (default_decision, [default_reason], False).
    """
    if not matched:
        return default_decision, [default_reason], False

    decision = max(matched, key=lambda r: DECISION_SEVERITY[r.decision]).decision

    reasons: list[str] = []
    seen: set[str] = set()
    for r in matched:
        if r.reason != "NONE" and r.reason not in seen:
            seen.add(r.reason)
            reasons.append(r.reason)
    if not reasons:
        reasons = ["NONE"]

    should_freeze = decision == "DECLINE" and any(
        r.decision == "DECLINE" and r.freeze for r in matched
    )
    return decision, reasons, should_freeze


def evaluate_ruleset(
    ruleset: CompiledRuleset, event: dict[str, Any], session: Any
) -> EvaluationResult:
    # Sort enabled rules by (priority, id) in ascending code-point order.
    enabled_rules = sorted(
        (r for r in ruleset.rules if r.enabled),
        key=lambda r: (r.priority, r.id),
    )

    # Pre-collect every reportable (non-event.*, known) fact read by ANY enabled rule,
    # even if evaluation stops early on a stop rule (Problem Statement §8.2).
    reportable_order: list[str] = []
    for r in enabled_rules:
        raw_facts: list[str] = []
        collect_fact_keywords(r.when, raw_facts)
        for fname in raw_facts:
            if fname in REPORTABLE_FACT_KEYWORDS and fname not in reportable_order:
                reportable_order.append(fname)

    fact_cache: dict[str, Any] = {}
    for fname in reportable_order:
        fact_cache[fname] = compute_fact(fname, event, session)

    matched: list[CompiledRule] = []
    for r in enabled_rules:
        if evaluate_condition(r.when, fact_cache, event, session):
            matched.append(r)
            if r.stop:
                break

    decision, reason_codes, should_freeze = combine(
        matched, ruleset.default_decision, ruleset.default_reason
    )
    facts_out = {fname: fact_cache[fname] for fname in reportable_order}

    return EvaluationResult(
        decision=decision,
        reason_codes=reason_codes,
        matched_rules=[r.id for r in matched],
        should_freeze=should_freeze,
        facts=facts_out,
    )
