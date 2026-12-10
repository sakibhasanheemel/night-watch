from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import time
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

# Extra numbers intrinsically baked into specific feature definitions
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

SYSTEM_PROMPT = r"""You are a deterministic rule compiler for Byte City Bank's Night Watch fraud engine.
Your ONLY job is to translate ONE natural-English fraud rule into its exact JSON representation.
Return ONLY valid JSON — no markdown fences, no commentary, no extra keys.

# 1. OUTPUT SCHEMA
Return a single JSON object with EXACTLY these three keys:
{
  "when": <condition>,
  "then": {
    "decision": "APPROVE" | "HOLD" | "DECLINE",
    "reason": "ACCOUNT_TAKEOVER" | "MULE_ACTIVITY" | "SOCIAL_ENGINEERING_SCAM" | "CARD_TESTING" | "DORMANT_REACTIVATION" | "NONE",
    "freeze": true | false
  },
  "stop": true | false
}

Condition grammar:
  condition :=
      { "fact": <keyword>, "op": <operator>, "value": <value> }
    | { "all": [ <condition>, ... ] }
    | { "any": [ <condition>, ... ] }
    | { "not": <condition> }

Note: For "is_missing", set "value": true (value is ignored by evaluator).
Note: "freeze" is only true on DECLINE rules when the text says to freeze the account; otherwise false.

# 2. OPERATORS
- eq, neq: value has the same JSON type as the fact. Equal / not equal. Strings are compared exactly: case-sensitive, no trimming.
- gt, gte, lt, lte: value is an integer. Numeric comparison.
- in, not_in: value is an array. The fact equals one / none of the elements. Empty array: in is false, not_in is true.
- contains_any: value is an array of strings. After Unicode NFC normalization and lower-casing of both sides, the fact contains at least one element as a substring. Empty array is false.
- is_missing: value is ignored (use true). True when the fact is missing or null.

Strict types: JSON has strings, numbers and booleans, and booleans are not numbers.
NEVER "fix" rules that look wrong or have intentional type mismatches or undefined concepts. Preserve numbers, quoted strings (case, spacing, Bangla), and explicit value types EXACTLY.
If the rule mentions a concept or window NOT defined in the keyword table (e.g. a risk score, or a count over a window the table doesn't have), NEVER substitute the nearest keyword — emit fact "undefined.<snake_case_slug>" instead.

# 3. HOW THE DESK SPEAKS (Rule Language §1.7, verbatim)
The wording is free, and it changes from rule to rule and from one ruleset to the next: the same rule may be said differently after an update, outcome first or last, in one sentence or two. Only the meaning is fixed. The desk always keeps these conventions:
- Names: Never a code name (no fact, feature, field or event-type keyword, no rule id). Everything is named by its meaning, with enough detail that exactly one keyword of the table fits: "the number of outgoing payments (transfers, MFS cash-outs, card payments or bill payments) from the same account in the 10 minutes before this one" is f.out_count_10m. Outgoing payments are always said with their four kinds.
- Numbers: In digits, exactly as in the rule: 50000, 60, -5. Never spelled out, rounded, abbreviated (50k, "an hour") or with separators. "Taka" or "minutes" may follow.
- Open text values: Memo words, names, places, merchant and biller categories, reset methods: in double quotes, exactly, with case, spacing and Bangla kept: "Cash", "GROCERY".
- Published enum values: Rails, segments, age bands, entry modes, verdicts may be said in plain words that fit exactly one value: "sent by RTGS", "elderly customers", "aged 60 or more" for "60+".
- Types: Booleans are true / false; null is null. When a value's type differs from what the fact holds, the type is named: "the number 1", "the string \"7000\"".
- Boundaries: gte: "X or more", "at least X". lte: "X or less", "no more than X". gt: "more than X". lt: "less than X". Never "over", "under", "above", "below", "up to", "within", "between", "around", "about", or anything vague.
- Not and missing: neq: "is not equal to", "is something other than". not: "it is not the case that ...", said once over the whole group it covers. is_missing: "is missing or null". "Unless" is never used.
- Lists: Every element, in order: "is one of", "is none of", also for a list of one element ("is none of these: \"BD\""); "is not equal to" is only ever neq. contains_any: "contains any of these, ignoring case: ...". An empty list or group is said as one, with what it gives: "one of an empty list of values, which is never true", "all of an empty list of conditions are met, which is always true".
- Grouping: Never a bare "A and B or C". Nested all / any are said as "both ... and ...", "either ... or ...", "all of these: ...", "any one of these: ...", or a spoken list ("three things: ...").
- Nothing extra: Every part of the condition is said, and nothing else: no purpose ("this one is about SIM swaps"), no extra condition.

Outcome words:
- Decision: "approve" -> APPROVE; "hold" (for the analysts) -> HOLD; "decline" -> DECLINE.
- Reason: "as an account takeover" -> ACCOUNT_TAKEOVER; "as mule activity" -> MULE_ACTIVITY; "as a social engineering scam" -> SOCIAL_ENGINEERING_SCAM; "as card testing" -> CARD_TESTING; "as a dormant reactivation" -> DORMANT_REACTIVATION; "with no fraud reason" -> NONE.
- Freeze: "and freeze the account" -> freeze: true. Otherwise freeze: false.
- Stop: "and don't check any further rules" -> stop: true. "and keep checking the rest" -> stop: false.

# 4. COMPLETE KEYWORD TABLE (Rule Language §2)

## Event types (values for event.type)
- LOGIN ("login"): The customer tried to log in, on a device, from a place; success says whether it worked.
- DEVICE_CHANGE ("device change"): The customer moved the account from an old device to a new one.
- SIM_SWAP ("SIM swap"): The customer's SIM card was replaced.
- PASSWORD_RESET ("password reset"): The customer's password was reset, by a method such as SMS_OTP or CALL_CENTER.
- BENEFICIARY_ADD ("beneficiary add"): The customer saved a new payee (beneficiary).
- TRANSFER ("transfer"): Money sent from the customer's account to a payee account, at this bank or another, over a rail.
- MFS_CASHOUT ("MFS cash-out"): Cash taken out of the customer's account through a mobile financial services agent.
- CARD_TXN ("card payment"): A payment with the customer's card at a merchant, online or at a point of sale.
- BILL_PAY ("bill payment"): A bill paid from the customer's account (electricity, gas, ...).
- SALARY_CREDIT ("salary credit"): Salary paid into the customer's account.
- REMITTANCE_IN ("incoming remittance"): Money sent into the customer's account from abroad.
- ANALYST_VERDICT ("analyst verdict"): The bank's analysts' verdict (FRAUD or LEGIT) on an earlier event.

## Event fields
- event.type: The event type, one of the event types above.
- event.amount: The amount in whole Taka (money events).
- event.account_id: The customer's own account at the bank (money events).
- event.customer.id: The customer.
- event.customer.segment: STUDENT, SALARIED, BUSINESS, ELDERLY, EXPAT_FAMILY or GENERAL.
- event.customer.age_band: 18-25, 26-35, 36-45, 46-59 or 60+.
- event.customer.account_age_days: Days since the customer's account was opened.
- event.customer.last_active_days: Days since the customer was last active before tonight.
- event.customer.avg_monthly_out: The customer's average monthly outgoing amount in Taka.
- event.customer.home_geo: The customer's usual city or district.
- event.geo: Where this event was made (transfer, MFS cash-out, login).
- event.device_id: The device used (transfer, login, password reset).
- event.rail: NPSB, BEFTN, RTGS or INTERNAL.
- event.memo: Free text the customer wrote on a transfer or MFS cash-out; may be absent or null.
- event.counterparty.account_id: The payee's account (transfer).
- event.counterparty.bank: The payee's bank (transfer).
- event.counterparty.name: The payee's name (transfer).
- event.counterparty.first_seen: The date this customer first paid this payee, or null if never (transfer).
- event.agent_id: The MFS agent who paid the cash out.
- event.card_id: The card used (card payment).
- event.merchant.id: The merchant (card payment).
- event.merchant.category: What the merchant sells, e.g. GROCERY (card payment).
- event.merchant.country: The merchant's country, e.g. BD (card payment).
- event.entry_mode: ONLINE or POS.
- event.biller_category: What kind of bill, e.g. ELECTRICITY (bill payment).
- event.source: Who paid the salary (salary credit).
- event.source_country: Where the remittance came from (incoming remittance).
- event.success: Whether the login worked (login).
- event.old_device_id: The device before the change (device change).
- event.new_device_id: The device after the change (device change).
- event.method: How the password was reset, e.g. SMS_OTP or CALL_CENTER (password reset).
- event.beneficiary.account_id: The account saved as a payee (beneficiary add).
- event.beneficiary.bank: The saved payee's bank (beneficiary add).
- event.beneficiary.name: The saved payee's name (beneficiary add).
- event.ref_seq: The seq of the earlier event the verdict is about (analyst verdict).
- event.verdict: FRAUD or LEGIT (analyst verdict).

## Built-in facts
- account.balance: What the customer could still spend from account_id just before this event. Money-out events only.
- txn.hour: The hour a clock in Dhaka showed when the event happened, 0-23. Money-out events only.
- txn.geo_is_home: Whether geo is exactly customer.home_geo. Money-out events that carry a geo; missing on the others.
- txn.amount_pct_of_monthly_avg: floor(amount * 100 / max(1, avg_monthly_out)). Money-out events only.
- counterparty.is_new: Whether this is a transfer to a payee this customer has never paid before: first_seen is null. Transfers only; missing on every other event.
- counterparty.first_seen_days: How many days ago, counted on a calendar in Dhaka, the customer first paid this payee. Missing if first_seen is null. Transfers only.
- counterparty.confirmed_fraud: Whether the bank's analysts have confirmed this payee as a fraudster (a FRAUD verdict on an earlier transfer to it). Transfers only.
- counterparty.mins_since_beneficiary_add: Full minutes that had passed, when this event happened, since this customer last added this payee as a beneficiary. Missing if never. Transfers only.

## Features (pay strict attention to key, window, filter, and whether current event also counts!)
- f.agents_90m: Number of different values of event.agent_id among earlier MFS_CASHOUT of same account_id in 90m before this event (inclusive). Current event ALSO counts if it qualifies. 0 if none.
- f.bills_20m: Number of earlier BILL_PAY of same account_id in 20m before this event. Current does NOT count. 0 if none.
- f.card_30m: Number of earlier CARD_TXN of same card_id in 30m before this event. Current does NOT count. 0 if none.
- f.card_cnt_5m: Number of earlier CARD_TXN of same card_id in 5m before this event. Current does NOT count. 0 if none.
- f.card_count_10m: Number of earlier CARD_TXN of same card_id in 10m before this event. Current does NOT count. 0 if none.
- f.card_max_120m: Largest event.amount among earlier CARD_TXN of same card_id in 120m before this event. Current ALSO counts if it qualifies. Missing if none.
- f.card_max_30m: Largest event.amount among earlier CARD_TXN of same card_id in 30m before this event. Current does NOT count. Missing if none.
- f.card_txn_15m: Number of earlier CARD_TXN of same card_id in 15m before this event. Current does NOT count. 0 if none.
- f.cash_count_60m: Number of earlier MFS_CASHOUT of same customer.id in 60m before this event. Current does NOT count. 0 if none.
- f.cash_max_45m: Largest event.amount among earlier MFS_CASHOUT of same account_id in 45m before this event. Current does NOT count. Missing if none.
- f.cashouts_10m: Number of earlier MFS_CASHOUT of same account_id in 10m before this event. Current does NOT count. 0 if none.
- f.cp_senders_30m: Number of different values of event.account_id among earlier TRANSFER of same counterparty.account_id in 30m before this event. Current ALSO counts if it qualifies. 0 if none.
- f.cust_amt_60m: Sum of event.amount over earlier TRANSFER or LOGIN of same customer.id in 60m before this event (events without amount skipped). Current does NOT count. 0 if none.
- f.dev_big_60m: Number of earlier TRANSFER or MFS_CASHOUT of same device_id whose event.amount >= 10000 in 60m before this event. Current does NOT count. 0 if none.
- f.dev_fail_30m: Number of earlier LOGIN of same device_id whose event.success == false in 30m before this event. Current does NOT count. 0 if none.
- f.dev_people_60m: Number of different values of event.customer.id among earlier LOGIN or TRANSFER of same device_id in 60m before this event. Current does NOT count. 0 if none.
- f.devices_60m: Number of different values of event.device_id among earlier LOGIN of same customer.id in 60m before this event. Current does NOT count. 0 if none.
- f.failed_25m: Number of earlier LOGIN of same customer.id whose event.success == false in 25m before this event. Current does NOT count. 0 if none.
- f.failed_logins_20m, f.failed_logins_30m, f.failed_logins_45m, f.failed_logins_60m: Number of earlier LOGIN of same customer.id whose event.success == false in N minutes before this event (ONLY N in 20, 30, 45, 60). Current does NOT count. 0 if none.
- f.last_memo: event.memo of latest earlier TRANSFER of same account_id. Missing if none or no memo.
- f.last_out_memo: event.memo of latest earlier TRANSFER or MFS_CASHOUT of same account_id. Missing if none or no memo.
- f.last_reset_method: event.method of latest earlier PASSWORD_RESET of same customer.id. Missing if none or no method.
- f.mins_since_device_change: Whole minutes rounded down from latest earlier DEVICE_CHANGE of same customer.id to this event. Missing if none.
- f.mins_since_fail: Whole minutes rounded down from latest earlier failed LOGIN (success==false) of same customer.id to this event. Missing if none.
- f.mins_since_login: Whole minutes rounded down from latest earlier successful LOGIN (success==true) of same customer.id to this event. Missing if none.
- f.mins_since_out: Whole minutes rounded down from latest earlier outgoing payment (TRANSFER, MFS_CASHOUT, CARD_TXN, BILL_PAY) of same account_id to this event. Missing if none.
- f.mins_since_reset: Whole minutes rounded down from latest earlier PASSWORD_RESET of same customer.id to this event. Missing if none.
- f.mins_since_sim_swap: Whole minutes rounded down from latest earlier SIM_SWAP of same customer.id to this event. Missing if none.
- f.new_device: event.new_device_id of latest earlier DEVICE_CHANGE of same customer.id. Missing if none.
- f.out_cnt_60m: Number of earlier outgoing payments (TRANSFER, MFS_CASHOUT, CARD_TXN, BILL_PAY) of same account_id in 60m before this event. Current does NOT count. 0 if none.
- f.out_count_10m, f.out_count_15m, f.out_count_20m, f.out_count_25m, f.out_count_30m: Number of earlier outgoing payments (TRANSFER, MFS_CASHOUT, CARD_TXN, BILL_PAY) of same account_id in N minutes before this event (ONLY N in 10, 15, 20, 25, 30). Current does NOT count. 0 if none.
- f.out_new_sum_90m: Sum of event.amount over earlier TRANSFER of same account_id whose counterparty.first_seen is missing or null in 90m before this event. Current does NOT count. 0 if none.
- f.out_sum_30m_inc: Sum of event.amount over earlier outgoing payments (TRANSFER, MFS_CASHOUT, CARD_TXN, BILL_PAY) of same account_id in 30m before this event. Current ALSO counts if it qualifies. 0 if none.
- f.out_sum_15m, f.out_sum_30m, f.out_sum_60m, f.out_sum_90m: Sum of event.amount over earlier outgoing payments (TRANSFER, MFS_CASHOUT, CARD_TXN, BILL_PAY) of same account_id in N minutes before this event (ONLY N in 15, 30, 60, 90). Current does NOT count. 0 if none.
- f.payers_60m: Number of different values of event.account_id among earlier TRANSFER of same counterparty.account_id in 60m before this event. Current does NOT count. 0 if none.
- f.senders_15m: Number of different values of event.account_id among earlier TRANSFER of same counterparty.account_id in 15m before this event. Current ALSO counts if it qualifies. 0 if none.
- f.senders_to_cp_60m: Number of different values of event.account_id among earlier TRANSFER of same counterparty.account_id in 60m before this event. Current ALSO counts if it qualifies. 0 if none.
- f.small_card_10m: Number of earlier CARD_TXN of same card_id whose event.amount <= 100 in 10m before this event. Current does NOT count. 0 if none.
- f.tr_max_60m: Largest event.amount among earlier TRANSFER of same account_id in 60m before this event. Current does NOT count. Missing if none.

# 5. FEW-SHOT EXAMPLES

Example 1 (Night 0 R-2, R-ATO-02):
Input:
"Decline it as an account takeover and freeze the account when three things come together: the customer's latest SIM swap was 60 minutes ago or less, it's a transfer to a payee this customer has never paid before, and either the amount is at least 50000 Taka or this account already made at least 1 outgoing payment (a transfer, MFS cash-out, card payment or bill payment) in the 10 minutes before this one. Once that matches, don't check any further rules."
Output:
{"when":{"all":[{"fact":"f.mins_since_sim_swap","op":"lte","value":60},{"fact":"counterparty.is_new","op":"eq","value":true},{"any":[{"fact":"event.amount","op":"gte","value":50000},{"fact":"f.out_count_10m","op":"gte","value":1}]}]},"then":{"decision":"DECLINE","reason":"ACCOUNT_TAKEOVER","freeze":true},"stop":true}

Example 2 (Night 0 R-2, R-ATO-03):
Input:
"If the customer has failed to log in 2 or more times in the 45 minutes before this event, and their SIM was swapped 60 minutes ago or less, hold it for the analysts as an account takeover, and keep checking the rest."
Output:
{"when":{"all":[{"fact":"f.failed_logins_45m","op":"gte","value":2},{"fact":"f.mins_since_sim_swap","op":"lte","value":60}]},"then":{"decision":"HOLD","reason":"ACCOUNT_TAKEOVER","freeze":false},"stop":false}

Example 3 (Negation scope over a group + single-element not_in list):
Input:
"Hold it for the analysts as card testing and keep checking the rest if the merchant's country is none of these: \"BD\", and it is not the case that both the card was used at a point of sale and the amount is no more than 500 Taka."
Output:
{"when":{"all":[{"fact":"event.merchant.country","op":"not_in","value":["BD"]},{"not":{"all":[{"fact":"event.entry_mode","op":"eq","value":"POS"},{"fact":"event.amount","op":"lte","value":500}]}}]},"then":{"decision":"HOLD","reason":"CARD_TESTING","freeze":false},"stop":false}

Example 4 (contains_any with Bangla & case preserved + is_missing + age band enum):
Input:
"If the customer is aged 60 or more, and either the memo contains any of these, ignoring case: \"লটারি\", \"Gift\", \"urgent fee\" or the memo is missing or null, then hold it for the analysts as a social engineering scam and keep checking the rest."
Output:
{"when":{"all":[{"fact":"event.customer.age_band","op":"eq","value":"60+"},{"any":[{"fact":"event.memo","op":"contains_any","value":["লটারি","Gift","urgent fee"]},{"fact":"event.memo","op":"is_missing","value":true}]}]},"then":{"decision":"HOLD","reason":"SOCIAL_ENGINEERING_SCAM","freeze":false},"stop":false}

Example 5 (Intentional type mismatch — do NOT fix):
Input:
"If whether the payee is new equals the number 1, or the amount equals the string \"7000\", decline it as mule activity and don't check any further rules."
Output:
{"when":{"any":[{"fact":"counterparty.is_new","op":"eq","value":1},{"fact":"event.amount","op":"eq","value":"7000"}]},"then":{"decision":"DECLINE","reason":"MULE_ACTIVITY","freeze":false},"stop":true}

Example 6 (Empty list and empty condition group):
Input:
"If all of an empty list of conditions are met, which is always true, and the rail is one of an empty list of values, which is never true, approve it with no fraud reason and keep checking the rest."
Output:
{"when":{"all":[{"all":[]},{"fact":"event.rail","op":"in","value":[]}]},"then":{"decision":"APPROVE","reason":"NONE","freeze":false},"stop":false}

Example 7 (Undefined concept / unlisted window — NEVER map to nearest keyword):
Input:
"If the customer's risk score is at least 80, or the account made 3 or more outgoing payments (transfers, MFS cash-outs, card payments or bill payments) in the 7 minutes before this one, decline it as a dormant reactivation and keep checking the rest."
Output:
{"when":{"any":[{"fact":"undefined.risk_score","op":"gte","value":80},{"fact":"undefined.out_count_7m","op":"gte","value":3}]},"then":{"decision":"DECLINE","reason":"DORMANT_REACTIVATION","freeze":false},"stop":false}
"""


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
                raise ValueError(f"Operator '{op}' requires integer value, got {type(val).__name__}")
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
    """Validate LLM-compiled rule JSON against grammar, enums, keywords, and literals."""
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

    # Verify every double-quoted string in rule_text appears in the AST string values.
    quoted_in_text = _QUOTED_STR_RE.findall(rule_text)
    for q in quoted_in_text:
        if q not in str_values:
            raise ValueError(
                f"Quoted string {q!r} from rule text is missing from compiled AST values {sorted(str_values)}"
            )

    # Verify every standalone integer in rule_text is accounted for.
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

    # Strip quoted substrings before scanning for standalone integers so numbers inside
    # quoted memos (like "bonus 500") are checked as strings, not double-checked as ints.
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


def _strip_code_fences(text: str) -> str:
    s = text.strip()
    if s.startswith("```"):
        lines = s.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        s = "\n".join(lines).strip()
    return s


class RuleCompiler:
    """Async Gemini rule compiler with SHA-256 caching, bounded concurrency, and retry."""

    def __init__(
        self,
        api_key: str | None = None,
        model: str | None = None,
        max_concurrency: int = 8,
        budget_seconds: float = 6.0,
        use_deterministic: bool = True,
    ) -> None:
        self._api_key = api_key if api_key is not None else os.environ.get("GEMINI_API_KEY", "")
        self._model = model or os.environ.get("GEMINI_MODEL", "gemini-3.8-flash")
        self._semaphore = asyncio.Semaphore(max_concurrency)
        self._budget_seconds = budget_seconds
        self._use_deterministic = use_deterministic
        self._cache: dict[str, dict[str, Any]] = {}
        self._inflight: dict[str, asyncio.Task[dict[str, Any]]] = {}
        self._client: Any = None

    def _get_client(self) -> Any:
        if self._client is None:
            if not self._api_key:
                raise CompilationError("GEMINI_API_KEY is not configured")
            from google import genai

            self._client = genai.Client(api_key=self._api_key)
        return self._client

    async def _call_gemini(self, prompt: str) -> str:
        from google.genai import types

        client = self._get_client()
        config_kwargs: dict[str, Any] = {
            "system_instruction": SYSTEM_PROMPT,
            "temperature": 0.0,
            "response_mime_type": "application/json",
        }
        try:
            config_kwargs["thinking_config"] = types.ThinkingConfig(
                thinking_level="LOW"
            )
            cfg = types.GenerateContentConfig(**config_kwargs)
        except Exception:
            config_kwargs.pop("thinking_config", None)
            cfg = types.GenerateContentConfig(**config_kwargs)

        backoff = 0.25
        last_exc: Exception | None = None
        for attempt in range(3):
            try:
                async with self._semaphore:
                    resp = await client.aio.models.generate_content(
                        model=self._model,
                        contents=prompt,
                        config=cfg,
                    )
                text = getattr(resp, "text", None)
                if not text:
                    raise CompilationError("Empty response from Gemini")
                return text
            except Exception as exc:
                last_exc = exc
                msg = str(exc).lower()
                is_retryable = any(
                    tok in msg
                    for tok in ("429", "resource_exhausted", "rate", "unavailable", "503", "timeout")
                )
                if is_retryable and attempt < 2:
                    await asyncio.sleep(backoff)
                    backoff *= 2
                    continue
                raise
        raise CompilationError(f"Gemini call failed: {last_exc}")

    async def _compile_single_text(self, rule_text: str) -> dict[str, Any]:
        if self._use_deterministic:
            try:
                parsed_det = parse_rule_deterministic(rule_text)
                return validate_compiled_output(parsed_det, rule_text)
            except (DeterministicParseError, ValueError):
                if not self._api_key:
                    raise CompilationError(
                        f"Deterministic parser could not parse rule and GEMINI_API_KEY is not set"
                    )
        prompt = f"Translate this rule into JSON:\n{rule_text}"
        first_raw = await self._call_gemini(prompt)
        try:
            parsed = json.loads(_strip_code_fences(first_raw))
            return validate_compiled_output(parsed, rule_text)
        except Exception as err:
            # Retry once with the exact validation error
            retry_prompt = (
                f"Translate this rule into JSON:\n{rule_text}\n\n"
                f"Your previous JSON output failed validation with error: {err}\n"
                f"Previous output was:\n{first_raw}\n"
                f"Fix the error and return ONLY valid JSON."
            )
            second_raw = await self._call_gemini(retry_prompt)
            try:
                parsed2 = json.loads(_strip_code_fences(second_raw))
                return validate_compiled_output(parsed2, rule_text)
            except Exception as err2:
                raise CompilationError(f"Compilation failed after retry: {err2}") from err2

    async def compile_rule_text(self, rule_text: str) -> dict[str, Any]:
        key = hashlib.sha256(rule_text.encode("utf-8")).hexdigest()
        cached = self._cache.get(key)
        if cached is not None:
            return cached

        existing_task = self._inflight.get(key)
        if existing_task is None:
            existing_task = asyncio.create_task(self._compile_single_text(rule_text))
            self._inflight[key] = existing_task

        try:
            result = await asyncio.shield(existing_task)
            self._cache[key] = result
            return result
        finally:
            if self._inflight.get(key) is existing_task and existing_task.done():
                self._inflight.pop(key, None)

    async def compile_ruleset(self, ruleset_json: dict[str, Any]) -> CompiledRuleset:
        version = str(ruleset_json.get("version", ""))
        default_block = ruleset_json["default"]
        default_decision = default_block["decision"]
        default_reason = default_block["reason"]
        raw_rules: list[dict[str, Any]] = ruleset_json.get("rules", [])

        enabled_indices: list[int] = []
        tasks: list[asyncio.Future[dict[str, Any]]] = []
        for idx, r in enumerate(raw_rules):
            if r.get("enabled", True):
                enabled_indices.append(idx)
                tasks.append(asyncio.ensure_future(self.compile_rule_text(r["text"])))

        compiled_by_idx: dict[int, dict[str, Any]] = {}
        if tasks:
            try:
                results = await asyncio.wait_for(
                    asyncio.gather(*tasks), timeout=self._budget_seconds
                )
            except Exception as exc:
                for t in tasks:
                    if not t.done():
                        t.cancel()
                raise CompilationError(f"Ruleset compilation failed: {exc}") from exc
            for idx, res in zip(enabled_indices, results):
                compiled_by_idx[idx] = res

        compiled_rules: list[CompiledRule] = []
        for idx, r in enumerate(raw_rules):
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
                c = compiled_by_idx[idx]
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
