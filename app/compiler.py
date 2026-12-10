from __future__ import annotations

import hashlib
import re
from typing import Any

from app.evaluator import CompiledRule, CompiledRuleset
from app.features import ALL_KNOWN_KEYWORDS
from app.parser import DeterministicParseError, parse_rule_deterministic

VALID_OPS: frozenset[str] = frozenset(
    {"eq", "neq", "gt", "gte", "lt", "lte", "in", "not_in", "contains_any", "is_missing"}
)
VALID_DECISIONS: frozenset[str] = frozenset({"APPROVE", "HOLD", "DECLINE"})
VALID_REASONS: frozenset[str] = frozenset(
    {
        "ACCOUNT_TAKEOVER",
        "MULE_ACTIVITY",
        "SOCIAL_ENGINEERING_SCAM",
        "CARD_TESTING",
        "DORMANT_REACTIVATION",
        "NONE",
    }
)

_FEATURE_INTRINSIC_NUMBERS: dict[str, set[int]] = {
    "f.dev_big_60m": {10000, 60},
    "f.small_card_10m": {100, 10},
}

_AGE_BAND_NUMBERS: dict[str, set[int]] = {
    "18-25": {18, 25},
    "26-35": {26, 35},
    "36-45": {36, 45},
    "46-59": {46, 59},
    "60+": {60},
}

_QUOTED_STR_RE = re.compile(r'"([^"]*)"')
_NUMBER_RE = re.compile(r"(?<![A-Za-z0-9_])-?\d+(?![A-Za-z0-9_])")
_TRAILING_NUM_RE = re.compile(r"(\d+)")


class CompilationError(Exception):
    pass


def _validate_condition_ast(
    node: Any,
    depth: int,
    facts_seen: list[str],
    str_values: set[str],
    int_values: set[int],
) -> None:
    if depth > 12:
        raise ValueError("Condition nesting too deep")
    if not isinstance(node, dict):
        raise ValueError("Condition node must be an object")

    keys = set(node.keys())
    if keys == {"all"}:
        children = node["all"]
        if not isinstance(children, list):
            raise ValueError("'all' must be a list")
        for c in children:
            _validate_condition_ast(c, depth + 1, facts_seen, str_values, int_values)
        return

    if keys == {"any"}:
        children = node["any"]
        if not isinstance(children, list):
            raise ValueError("'any' must be a list")
        for c in children:
            _validate_condition_ast(c, depth + 1, facts_seen, str_values, int_values)
        return

    if keys == {"not"}:
        _validate_condition_ast(
            node["not"], depth + 1, facts_seen, str_values, int_values
        )
        return

    if "fact" in node and "op" in node:
        fact = node["fact"]
        op = node["op"]
        if not isinstance(fact, str) or not fact:
            raise ValueError("Leaf 'fact' must be a non-empty string")
        if fact not in ALL_KNOWN_KEYWORDS and not fact.startswith("undefined."):
            raise ValueError(
                f"Unknown fact keyword '{fact}'. Must be in keyword table or 'undefined.<slug>'."
            )
        if not isinstance(op, str) or op not in VALID_OPS:
            raise ValueError(f"Unknown operator '{op}'")

        facts_seen.append(fact)
        val = node.get("value")

        if op == "is_missing":
            return

        if "value" not in node:
            raise ValueError(f"Operator '{op}' requires 'value'")

        if op in ("gt", "gte", "lt", "lte"):
            if type(val) is not int:
                raise ValueError(
                    f"Operator '{op}' requires integer value, got {type(val).__name__}"
                )
            int_values.add(val)
        elif op in ("in", "not_in"):
            if not isinstance(val, list):
                raise ValueError(f"Operator '{op}' requires array value")
            for elem in val:
                if type(elem) is str:
                    str_values.add(elem)
                elif type(elem) is int:
                    int_values.add(elem)
        elif op == "contains_any":
            if not isinstance(val, list) or not all(type(e) is str for e in val):
                raise ValueError("Operator 'contains_any' requires array of strings")
            for elem in val:
                str_values.add(elem)
        elif op in ("eq", "neq"):
            if type(val) is str:
                str_values.add(val)
            elif type(val) is int:
                int_values.add(val)
        return

    raise ValueError(f"Invalid condition node keys: {sorted(keys)}")


def validate_compiled_output(raw: Any, rule_text: str) -> dict[str, Any]:
    """Validate compiled rule JSON against grammar, enums, keywords, and literals."""
    if not isinstance(raw, dict):
        raise ValueError("Compiled output must be a JSON object")

    for req in ("when", "then", "stop"):
        if req not in raw:
            raise ValueError(f"Missing top-level key '{req}'")

    then = raw["then"]
    if not isinstance(then, dict):
        raise ValueError("'then' must be an object")

    decision = then.get("decision")
    reason = then.get("reason")
    freeze = then.get("freeze", False)
    stop = raw["stop"]

    if decision not in VALID_DECISIONS:
        raise ValueError(f"Invalid then.decision: {decision!r}")
    if reason not in VALID_REASONS:
        raise ValueError(f"Invalid then.reason: {reason!r}")
    if type(freeze) is not bool:
        raise ValueError(f"then.freeze must be boolean, got {freeze!r}")
    if decision != "DECLINE":
        freeze = False
    if type(stop) is not bool:
        raise ValueError(f"stop must be boolean, got {stop!r}")

    facts_seen: list[str] = []
    str_values: set[str] = set()
    int_values: set[int] = set()
    _validate_condition_ast(raw["when"], 0, facts_seen, str_values, int_values)

    quoted_in_text = _QUOTED_STR_RE.findall(rule_text)
    for q in quoted_in_text:
        if q not in str_values:
            raise ValueError(
                f"Quoted string {q!r} from rule text is missing from compiled AST values {sorted(str_values)}"
            )

    accounted_ints: set[int] = set(int_values)
    for sv in str_values:
        if sv in _AGE_BAND_NUMBERS:
            accounted_ints.update(_AGE_BAND_NUMBERS[sv])
        if _NUMBER_RE.fullmatch(sv):
            accounted_ints.add(int(sv))
    for fname in facts_seen:
        if fname in _FEATURE_INTRINSIC_NUMBERS:
            accounted_ints.update(_FEATURE_INTRINSIC_NUMBERS[fname])
        for m in _TRAILING_NUM_RE.findall(fname):
            accounted_ints.add(int(m))

    text_no_quotes = _QUOTED_STR_RE.sub('""', rule_text)
    for m in _NUMBER_RE.findall(text_no_quotes):
        num = int(m)
        if num not in accounted_ints:
            raise ValueError(
                f"Number {num} from rule text is not accounted for in compiled AST "
                f"(found ints={sorted(int_values)}, facts={facts_seen})"
            )

    return {
        "when": raw["when"],
        "then": {
            "decision": decision,
            "reason": reason,
            "freeze": freeze,
        },
        "stop": stop,
    }


class RuleCompiler:
    """Pure deterministic offline rule compiler with SHA-256 caching (zero API keys)."""

    def __init__(self) -> None:
        self._cache: dict[str, dict[str, Any]] = {}

    async def compile_rule_text(self, rule_text: str) -> dict[str, Any]:
        key = hashlib.sha256(rule_text.encode("utf-8")).hexdigest()
        cached = self._cache.get(key)
        if cached is not None:
            return cached

        try:
            parsed = parse_rule_deterministic(rule_text)
            validated = validate_compiled_output(parsed, rule_text)
        except (DeterministicParseError, ValueError) as exc:
            raise CompilationError(f"Rule compilation failed: {exc}") from exc

        self._cache[key] = validated
        return validated

    async def compile_ruleset(self, ruleset_json: dict[str, Any]) -> CompiledRuleset:
        version = str(ruleset_json.get("version", ""))
        default_block = ruleset_json["default"]
        default_decision = default_block["decision"]
        default_reason = default_block["reason"]
        raw_rules: list[dict[str, Any]] = ruleset_json.get("rules", [])

        compiled_rules: list[CompiledRule] = []
        for r in raw_rules:
            enabled = bool(r.get("enabled", True))
            if not enabled:
                compiled_rules.append(
                    CompiledRule(
                        id=str(r["id"]),
                        priority=int(r["priority"]),
                        enabled=False,
                        when={"all": []},
                        decision=default_decision,
                        reason=default_reason,
                        freeze=False,
                        stop=False,
                    )
                )
            else:
                c = await self.compile_rule_text(r["text"])
                compiled_rules.append(
                    CompiledRule(
                        id=str(r["id"]),
                        priority=int(r["priority"]),
                        enabled=True,
                        when=c["when"],
                        decision=c["then"]["decision"],
                        reason=c["then"]["reason"],
                        freeze=c["then"]["freeze"],
                        stop=c["stop"],
                    )
                )

        return CompiledRuleset(
            version=version,
            default_decision=default_decision,
            default_reason=default_reason,
            rules=compiled_rules,
        )
