from __future__ import annotations

import re
from typing import Any


class DeterministicParseError(Exception):
    pass


_DECISION_PATTERNS: list[tuple[str, str]] = [
    (r"\bdecline\b", "DECLINE"),
    (r"\bhold\b", "HOLD"),
    (r"\bapprove\b", "APPROVE"),
]

_REASON_PATTERNS: list[tuple[str, str]] = [
    (r"account takeover", "ACCOUNT_TAKEOVER"),
    (r"mule activity", "MULE_ACTIVITY"),
    (r"social engineering scam", "SOCIAL_ENGINEERING_SCAM"),
    (r"card testing", "CARD_TESTING"),
    (r"dormant reactivation", "DORMANT_REACTIVATION"),
    (r"no fraud reason", "NONE"),
]

_SEGMENT_MAP: dict[str, str] = {
    "elderly": "ELDERLY",
    "student": "STUDENT",
    "salaried": "SALARIED",
    "business": "BUSINESS",
    "expat family": "EXPAT_FAMILY",
    "expat_family": "EXPAT_FAMILY",
    "general": "GENERAL",
}

_RAIL_MAP: dict[str, str] = {
    "npsb": "NPSB",
    "beftn": "BEFTN",
    "rtgs": "RTGS",
    "internal": "INTERNAL",
}

_ENTRY_MODE_MAP: dict[str, str] = {
    "point of sale": "POS",
    "pos": "POS",
    "online": "ONLINE",
}

_EVENT_TYPE_PHRASES: list[tuple[str, str]] = [
    (r"\bincoming remittance\b|\bremittance\b", "REMITTANCE_IN"),
    (r"\bsalary credit\b", "SALARY_CREDIT"),
    (r"\bmfs cash[- ]out\b", "MFS_CASHOUT"),
    (r"\bcard payment\b", "CARD_TXN"),
    (r"\bbill payment\b", "BILL_PAY"),
    (r"\bbeneficiary add\b", "BENEFICIARY_ADD"),
    (r"\bpassword reset\b", "PASSWORD_RESET"),
    (r"\bdevice change\b", "DEVICE_CHANGE"),
    (r"\bsim swap\b", "SIM_SWAP"),
    (r"\banalyst verdict\b", "ANALYST_VERDICT"),
    (r"\btransfer\b", "TRANSFER"),
    (r"\blogin\b", "LOGIN"),
]

_QUOTED_RE = re.compile(r'"([^"]*)"')


def _mask_quotes(text: str) -> tuple[str, list[str]]:
    quotes: list[str] = []

    def _repl(m: re.Match[str]) -> str:
        idx = len(quotes)
        quotes.append(m.group(1))
        return f"__Q{idx}__"

    return _QUOTED_RE.sub(_repl, text), quotes


def _unmask_quote(token: str, quotes: list[str]) -> str | None:
    m = re.fullmatch(r"__Q(\d+)__", token.strip())
    if m:
        return quotes[int(m.group(1))]
    return None


def _extract_outcome_and_condition(rule_text: str) -> tuple[str, dict[str, Any], bool]:
    """Split a §1.7 rule sentence into (condition_text, then_dict, stop_bool)."""
    masked, quotes = _mask_quotes(rule_text.strip())
    low = masked.lower()

    # 1. Extract stop flag
    if re.search(r"don['’]t check any further rules|do not check any further rules", low):
        stop = True
    elif re.search(r"keep checking the rest", low):
        stop = False
    else:
        raise DeterministicParseError("Could not determine stop flag")

    # 2. Extract decision
    decision: str | None = None
    for pat, val in _DECISION_PATTERNS:
        if re.search(pat, low):
            decision = val
            break
    if decision is None:
        raise DeterministicParseError("Could not determine outcome decision")

    # 3. Extract reason
    reason: str | None = None
    for pat, val in _REASON_PATTERNS:
        if re.search(pat, low):
            reason = val
            break
    if reason is None:
        raise DeterministicParseError("Could not determine outcome reason")

    # 4. Extract freeze
    freeze = bool(re.search(r"freeze the account", low)) and decision == "DECLINE"

    # 5. Isolate condition text (either "If <cond>, [then] <outcome>" or "<outcome> when/if <cond>.")
    # First remove trailing stop sentence like ". Once that matches, don't check any further rules."
    s = re.sub(
        r"\.\s*(?:once that matches,?\s*)?(?:and\s+)?(?:don['’]t check any further rules|do not check any further rules|keep checking the rest)\.?\s*$",
        "",
        masked,
        flags=re.IGNORECASE,
    ).strip()

    # Case A: starts with "If " or "When "
    if re.match(r"^(?:if|when)\b", s, flags=re.IGNORECASE):
        s = re.sub(r"^(?:if|when)\s+", "", s, count=1, flags=re.IGNORECASE)
        # Split before outcome clause
        m_out = re.search(
            r",?\s*(?:then\s+)?(?:decline|hold|approve)\s+(?:it|the\s+\w+)",
            s,
            flags=re.IGNORECASE,
        )
        if not m_out:
            raise DeterministicParseError("Could not locate trailing outcome clause")
        cond_masked = s[: m_out.start()].strip().rstrip(",;.")
    else:
        # Case B: outcome comes first ("Decline it ... when/if <cond>")
        m_kw = re.search(r"\b(?:when|if)\b", s, flags=re.IGNORECASE)
        if not m_kw:
            raise DeterministicParseError("Could not locate condition after leading outcome")
        cond_masked = s[m_kw.end() :].strip().rstrip(".")

    # Restore quotes inside condition text
    def _restore(m: re.Match[str]) -> str:
        return f'"{quotes[int(m.group(1))]}"'

    cond_text = re.sub(r"__Q(\d+)__", _restore, cond_masked)
    then_dict = {"decision": decision, "reason": reason, "freeze": freeze}
    return cond_text, then_dict, stop


def _split_top_level(text: str, sep_pattern: str) -> list[str]:
    """Split text by regex pattern only at depth 0 (outside parentheses and quotes)."""
    parts: list[str] = []
    depth = 0
    in_quote = False
    last = 0
    i = 0
    n = len(text)
    regex = re.compile(sep_pattern, flags=re.IGNORECASE)

    while i < n:
        ch = text[i]
        if ch == '"':
            in_quote = not in_quote
            i += 1
            continue
        if not in_quote:
            if ch == "(":
                depth += 1
            elif ch == ")" and depth > 0:
                depth -= 1
            elif depth == 0:
                m = regex.match(text, i)
                if m:
                    parts.append(text[last:i].strip())
                    last = m.end()
                    i = m.end()
                    continue
        i += 1
    parts.append(text[last:].strip())
    return [p for p in parts if p]


def _split_top_level_and_aware(text: str) -> tuple[str | None, list[str]]:
    """Split a compound clause into top-level AND or OR children, respecting 'either ... or ...' and 'both ... and ...'."""
    s = text.strip()
    low = s.lower()

    # Check explicit group prefixes
    # "three things come together: ..." / "all of these: ..."
    m_all = re.match(
        r"^(?:all of these|(?:\w+\s+)?things(?:\s+come together)?)\s*:\s*(.+)$",
        s,
        flags=re.IGNORECASE,
    )
    if m_all:
        inner = m_all.group(1).strip()
        children = _split_list_of_clauses(inner, "and")
        if len(children) >= 1:
            return "all", children

    m_any = re.match(
        r"^(?:any(?:\s+one)?\s+of\s+these)\s*:\s*(.+)$",
        s,
        flags=re.IGNORECASE,
    )
    if m_any:
        inner = m_any.group(1).strip()
        children = _split_list_of_clauses(inner, "or")
        if len(children) >= 1:
            return "any", children

    # "either A or B" (only if the entire string starts with "either ")
    if low.startswith("either "):
        inner = s[7:].strip()
        children = _split_clauses_respecting_correlatives(inner, "or")
        if len(children) >= 2:
            return "any", children

    # "both A and B" (only if the entire string starts with "both ")
    if low.startswith("both "):
        inner = s[5:].strip()
        children = _split_clauses_respecting_correlatives(inner, "and")
        if len(children) >= 2:
            return "all", children

    # General top-level AND split, avoiding splitting inside "either ... or ..." or "both ... and ..."
    and_parts = _split_clauses_respecting_correlatives(s, "and")
    if len(and_parts) >= 2:
        return "all", and_parts

    or_parts = _split_clauses_respecting_correlatives(s, "or")
    if len(or_parts) >= 2:
        return "any", or_parts

    return None, [s]


def _split_list_of_clauses(text: str, conj: str) -> list[str]:
    """Split a comma/conjunction-separated list of clauses while keeping 'either ... or ...' intact."""
    parts: list[str] = []
    depth = 0
    in_quote = False
    in_either = False
    in_both = False
    last = 0
    i = 0
    n = len(text)
    if conj == "and":
        sep_re = re.compile(
            r",\s+and\s+(?:on top of (?:both|all) of those\s+)?|\s+and\s+(?:on top of (?:both|all) of those\s+)?|,\s+",
            flags=re.IGNORECASE,
        )
    else:
        sep_re = re.compile(r",\s+or\s+|\s+or\s+|,\s+", flags=re.IGNORECASE)

    while i < n:
        ch = text[i]
        if ch == '"':
            in_quote = not in_quote
            i += 1
            continue
        if not in_quote:
            if ch == "(":
                depth += 1
            elif ch == ")" and depth > 0:
                depth -= 1
            elif depth == 0:
                sub = text[i:].lower()
                if sub.startswith("either "):
                    in_either = True
                    i += 7
                    continue
                if sub.startswith("both "):
                    in_both = True
                    i += 5
                    continue
                if in_either:
                    if re.match(r"\bor\b", sub) and not re.match(r"\bor\b\s+(?:less|more|null|logins|transfers|mfs|bill|card|missing)\b", sub):
                        in_either = False
                    i += 1
                    continue
                if in_both:
                    if re.match(r"\band\b", sub):
                        in_both = False
                    i += 1
                    continue
                # Avoid splitting inside "is one of ...", "contains any of these, ignoring case: ..."
                if re.match(r",\s*ignoring case\s*:", sub):
                    i += 1
                    continue
                if re.match(r",\s*which is (?:always|never) true", sub):
                    i += 1
                    continue
                m = sep_re.match(text, i)
                if m:
                    # Don't split a quoted list like "A", "B", "C"
                    before = text[last:i].strip()
                    after = text[m.end() :].strip()
                    if after.startswith('"') and (
                        "contains any of these" in before.lower()
                        or "is one of" in before.lower()
                        or "is none of" in before.lower()
                    ):
                        i += 1
                        continue
                    parts.append(before)
                    last = m.end()
                    i = m.end()
                    continue
        i += 1
    tail = text[last:].strip()
    if tail:
        parts.append(tail)
    return parts


def _split_clauses_respecting_correlatives(text: str, conj: str) -> list[str]:
    """Split on top-level ', and ' / ' and ' or ', or ' / ' or ' without breaking correlatives or quoted lists."""
    parts: list[str] = []
    depth = 0
    in_quote = False
    in_either = False
    in_both = False
    last = 0
    i = 0
    n = len(text)
    if conj == "and":
        sep_re = re.compile(
            r",?\s+\band\b\s+(?:on top of (?:both|all) of those\s+)?",
            flags=re.IGNORECASE,
        )
    else:
        sep_re = re.compile(r",?\s+\bor\b\s+", flags=re.IGNORECASE)

    while i < n:
        ch = text[i]
        if ch == '"':
            in_quote = not in_quote
            i += 1
            continue
        if not in_quote:
            if ch == "(":
                depth += 1
            elif ch == ")" and depth > 0:
                depth -= 1
            elif depth == 0:
                sub = text[i:].lower()
                if sub.startswith("either "):
                    in_either = True
                    i += 7
                    continue
                if sub.startswith("both "):
                    in_both = True
                    i += 5
                    continue
                if in_either and re.match(r"\bor\b", sub) and not re.match(r"\bor\b\s+(?:less|more|null|logins|transfers|mfs|bill|card|missing)\b", sub):
                    in_either = False
                    i += 2
                    continue
                if in_both and re.match(r"\band\b", sub):
                    in_both = False
                    i += 3
                    continue
                if in_either or in_both:
                    i += 1
                    continue
                # Do NOT split "or less", "or more", "or null", "or bill payments", "or MFS cash-outs"
                if conj == "or" and re.match(
                    r",?\s+\bor\b\s+(?:less|more|null|logins|transfers|mfs|bill|card|missing)\b",
                    sub,
                ):
                    i += 1
                    continue
                m = sep_re.match(text, i)
                if m:
                    parts.append(text[last:i].strip())
                    last = m.end()
                    i = m.end()
                    continue
        i += 1
    tail = text[last:].strip()
    if tail:
        parts.append(tail)
    return parts


def _parse_condition(text: str) -> dict[str, Any]:
    s = text.strip().rstrip(",;.")
    low = s.lower()

    # Negation: "it is not the case that ..."
    m_not = re.match(r"^it is not the case that\s+(.+)$", s, flags=re.IGNORECASE)
    if m_not:
        return {"not": _parse_condition(m_not.group(1))}

    # Compound grouping FIRST so "all of an empty list ... and <other>" splits cleanly
    kind, children = _split_top_level_and_aware(s)
    if kind is not None and len(children) >= 2:
        return {kind: [_parse_condition(c) for c in children]}

    # Leaf empty condition groups
    if re.search(r"all of an empty list of conditions", low):
        return {"all": []}
    if re.search(r"any(?:\s+one)? of an empty list of conditions", low):
        return {"any": []}

    return _parse_leaf(s)


def _extract_value_token(raw: str, quotes: list[str]) -> Any:
    s = raw.strip().rstrip(",;.")
    low = s.lower()

    # Explicit typed overrides (§1.7 Types)
    m_num = re.search(r"the number\s+(-?\d+)", low)
    if m_num:
        return int(m_num.group(1))
    m_str = re.search(r"the string\s+(__Q\d+__)", s, flags=re.IGNORECASE)
    if m_str:
        return quotes[int(m_str.group(1)[3:-2])]

    uq = _unmask_quote(s, quotes)
    if uq is not None:
        return uq

    if low == "true":
        return True
    if low == "false":
        return False
    if low == "null":
        return None
    if re.fullmatch(r"-?\d+", s):
        return int(s)

    # Known enums
    for k, v in _RAIL_MAP.items():
        if low == k:
            return v
    for k, v in _SEGMENT_MAP.items():
        if low == k:
            return v
    for k, v in _ENTRY_MODE_MAP.items():
        if low == k:
            return v

    return s


def _extract_list_values(tail: str, quotes: list[str]) -> list[Any]:
    if re.search(r"empty list", tail.lower()):
        return []
    # Extract all quoted items if present
    q_matches = re.findall(r"__Q(\d+)__", tail)
    if q_matches:
        return [quotes[int(i)] for i in q_matches]
    # Otherwise split by comma / "or" / "and"
    cleaned = re.sub(r"^[^:]*:\s*", "", tail).strip()
    raw_items = re.split(r",\s*(?:and\s+|or\s+)?|\s+(?:and|or)\s+", cleaned)
    return [_extract_value_token(x, quotes) for x in raw_items if x.strip()]


def _resolve_fact_keyword(clause_low: str) -> tuple[str, int | None]:
    """Map the fact description in a leaf clause to its exact §2 keyword.

    Returns (keyword, window_or_none_if_consumed).
    """
    # 1. Built-in facts
    if re.search(r"sim(?:\s+card)?\s+(?:was\s+)?swapped|latest\s+sim\s+swap", clause_low):
        return "f.mins_since_sim_swap", None

    if re.search(r"never paid before|payee is new|whether the payee is new|new payee", clause_low):
        return "counterparty.is_new", None

    if re.search(r"confirmed.*fraud|payee.*fraudster", clause_low):
        return "counterparty.confirmed_fraud", None

    if re.search(r"first paid this payee|days ago.*first paid", clause_low):
        return "counterparty.first_seen_days", None

    if re.search(r"added this payee as a beneficiary|beneficiary add", clause_low) and "minute" in clause_low:
        return "counterparty.mins_since_beneficiary_add", None

    if re.search(r"available balance|could still spend|account balance", clause_low):
        return "account.balance", None

    if re.search(r"dhaka.*hour|hour.*dhaka|hour of the day", clause_low):
        return "txn.hour", None

    if re.search(r"home city|home district|home geo|usual city", clause_low) and re.search(r"whether|same|matches|is in", clause_low):
        return "txn.geo_is_home", None

    if re.search(r"percent.*monthly|pct.*monthly|percentage of.*monthly", clause_low):
        return "txn.amount_pct_of_monthly_avg", None

    # 2. Features with windows / history
    m_win = re.search(r"in the\s+(\d+)\s+minutes?\s+before", clause_low)
    win = int(m_win.group(1)) if m_win else None
    inc_cur = bool(re.search(r"current event also counts|including this|also counts", clause_low))

    # Failed logins
    if re.search(r"failed to log in|failed login", clause_low):
        if "device" in clause_low and win == 30:
            return "f.dev_fail_30m", 30
        if win is not None:
            if win == 25:
                return "f.failed_25m", 25
            if win in (20, 30, 45, 60):
                return f"f.failed_logins_{win}m", win
            return f"undefined.failed_logins_{win}m", win
        if "minute" in clause_low:
            return "f.mins_since_fail", None

    if re.search(r"successful login|logged in successfully", clause_low) and "minute" in clause_low:
        return "f.mins_since_login", None

    if re.search(r"device change|changed.*device", clause_low):
        if "minute" in clause_low:
            return "f.mins_since_device_change", None
        if "new device" in clause_low:
            return "f.new_device", None

    if re.search(r"password reset|reset.*password", clause_low):
        if "minute" in clause_low:
            return "f.mins_since_reset", None
        if "method" in clause_low:
            return "f.last_reset_method", None

    # Outgoing payments (always said with their 4 kinds)
    if re.search(r"outgoing payment", clause_low):
        if re.search(r"sum|total\s+amount|total\s+outgoing", clause_low):
            if win == 30 and inc_cur:
                return "f.out_sum_30m_inc", 30
            if win in (15, 30, 60, 90) and not inc_cur:
                return f"f.out_sum_{win}m", win
            if win is not None:
                return f"undefined.out_sum_{win}m", win
        if win is not None:
            if win == 60:
                return "f.out_cnt_60m", 60
            if win in (10, 15, 20, 25, 30):
                return f"f.out_count_{win}m", win
            return f"undefined.out_count_{win}m", win
        if "minute" in clause_low:
            return "f.mins_since_out", None

    # Card features
    if re.search(r"card payment", clause_low) and win is not None:
        if re.search(r"largest|max", clause_low):
            if win == 120 and inc_cur:
                return "f.card_max_120m", 120
            if win == 30 and not inc_cur:
                return "f.card_max_30m", 30
            return f"undefined.card_max_{win}m", win
        if re.search(r"at most 100|100 or less", clause_low) and win == 10:
            return "f.small_card_10m", 10
        card_map = {5: "f.card_cnt_5m", 10: "f.card_count_10m", 15: "f.card_txn_15m", 30: "f.card_30m"}
        return card_map.get(win, f"undefined.card_count_{win}m"), win

    # MFS cash-out features
    if re.search(r"mfs cash[- ]out", clause_low) and win is not None:
        if re.search(r"different.*agent|distinct.*agent", clause_low) and win == 90:
            return "f.agents_90m", 90
        if re.search(r"largest|max", clause_low) and win == 45:
            return "f.cash_max_45m", 45
        if "customer" in clause_low and win == 60:
            return "f.cash_count_60m", 60
        if "account" in clause_low and win == 10:
            return "f.cashouts_10m", 10
        return f"undefined.cashouts_{win}m", win

    # Bill pay feature
    if re.search(r"bill payment", clause_low) and win is not None:
        if win == 20:
            return "f.bills_20m", 20
        return f"undefined.bills_{win}m", win

    # Payee distinct senders features
    if re.search(r"different.*account|distinct.*sender|different.*sender|different.*payer", clause_low) and win is not None:
        if win == 15 and inc_cur:
            return "f.senders_15m", 15
        if win == 30 and inc_cur:
            return "f.cp_senders_30m", 30
        if win == 60:
            return ("f.senders_to_cp_60m" if inc_cur else "f.payers_60m"), 60
        return f"undefined.senders_{win}m", win

    # Device features
    if "device" in clause_low and win == 60:
        if re.search(r"different.*customer|different.*people", clause_low):
            return "f.dev_people_60m", 60
        if re.search(r"different.*device", clause_low):
            return "f.devices_60m", 60
        if re.search(r"10000", clause_low):
            return "f.dev_big_60m", 60

    # Transfer max / new sum / cust amt / last memo
    if re.search(r"largest.*transfer|max.*transfer", clause_low) and win == 60:
        return "f.tr_max_60m", 60
    if re.search(r"sum.*transfer.*new|first_seen is missing", clause_low) and win == 90:
        return "f.out_new_sum_90m", 90
    if re.search(r"sum.*transfer.*login|transfers or logins", clause_low) and win == 60:
        return "f.cust_amt_60m", 60
    if re.search(r"latest earlier.*memo|last.*memo", clause_low):
        if "cash" in clause_low:
            return "f.last_out_memo", None
        return "f.last_memo", None

    # 3. Event fields
    if re.search(r"merchant['’]?s?\s+country", clause_low):
        return "event.merchant.country", None
    if re.search(r"merchant['’]?s?\s+category", clause_low):
        return "event.merchant.category", None
    if re.search(r"merchant\s+id", clause_low):
        return "event.merchant.id", None
    if re.search(r"biller\s+category", clause_low):
        return "event.biller_category", None
    if re.search(r"\bentry mode\b|\bpoint of sale\b|\bused online\b", clause_low):
        return "event.entry_mode", None
    if re.search(r"\brail\b|\bsent by (?:npsb|beftn|rtgs|internal)\b", clause_low):
        return "event.rail", None
    if re.search(r"\bmemo\b", clause_low):
        return "event.memo", None
    if re.search(r"\baged\b|\bage band\b", clause_low):
        return "event.customer.age_band", None
    if re.search(r"\bsegment\b|\belderly customer|\bstudent customer|\bsalaried customer|\bbusiness customer", clause_low):
        return "event.customer.segment", None
    if re.search(r"account age|days since.*account was opened", clause_low):
        return "event.customer.account_age_days", None
    if re.search(r"last active|days since.*last active", clause_low):
        return "event.customer.last_active_days", None
    if re.search(r"average monthly outgoing", clause_low):
        return "event.customer.avg_monthly_out", None
    if re.search(r"\bamount\b", clause_low):
        return "event.amount", None
    if re.search(r"payee['’]?s?\s+bank", clause_low):
        return "event.counterparty.bank", None
    if re.search(r"payee['’]?s?\s+name", clause_low):
        return "event.counterparty.name", None
    if re.search(r"source country", clause_low):
        return "event.source_country", None
    if re.search(r"reset method", clause_low):
        return "event.method", None

    if re.search(r"\baccount id\b|customer['’]?s? own account", clause_low):
        return "event.account_id", None
    if re.search(r"\bcustomer id\b", clause_low):
        return "event.customer.id", None
    if re.search(r"home city|home district|home geo|usual city", clause_low):
        return "event.customer.home_geo", None
    if re.search(r"\bgeo\b|where this event was made|city or district|location", clause_low):
        return "event.geo", None
    if re.search(r"payee['’]?s?\s+account", clause_low):
        return "event.counterparty.account_id", None
    if re.search(r"date.*first paid|first seen", clause_low):
        return "event.counterparty.first_seen", None
    if re.search(r"\bagent\b", clause_low):
        return "event.agent_id", None
    if re.search(r"\bcard id\b|card used", clause_low):
        return "event.card_id", None
    if re.search(r"old device|device before the change", clause_low):
        return "event.old_device_id", None
    if re.search(r"device after the change", clause_low):
        return "event.new_device_id", None
    if re.search(r"\bdevice\b", clause_low):
        return "event.device_id", None
    if re.search(r"salary source|who paid the salary", clause_low):
        return "event.source", None
    if re.search(r"login worked|login succeeded", clause_low):
        return "event.success", None
    if re.search(r"saved payee['’]?s?\s+bank|beneficiary['’]?s?\s+bank", clause_low):
        return "event.beneficiary.bank", None
    if re.search(r"saved payee['’]?s?\s+name|beneficiary['’]?s?\s+name", clause_low):
        return "event.beneficiary.name", None
    if re.search(r"saved as a payee|beneficiary['’]?s?\s+account", clause_low):
        return "event.beneficiary.account_id", None
    if re.search(r"\bevent type\b", clause_low):
        return "event.type", None
    if re.search(r"\bverdict\b", clause_low):
        return "event.verdict", None

    # Generic undefined concept fallback (Rule Language §1.2 & §1.6 item 5):
    # Any concept not in the keyword table maps to undefined.<slug> so it evaluates as missing.
    subj = re.split(
        r"\b(?:is|equals|contains|at least|no more than|more than|less than)\b",
        clause_low,
        maxsplit=1,
    )[0].strip()
    subj = re.sub(r"^(?:the\s+)?(?:customer|account|merchant|payee)['’]?s?\s+", "", subj)
    slug = re.sub(r"[^a-z0-9]+", "_", subj).strip("_")[:48] or "concept"
    return f"undefined.{slug}", None


def _parse_leaf(clause: str) -> dict[str, Any]:
    masked, quotes = _mask_quotes(clause.strip())
    low = masked.lower()

    # Special shorthand enum/boolean clauses
    if re.search(r"\baged\s+60\s+or\s+more\b", low):
        return {"fact": "event.customer.age_band", "op": "eq", "value": "60+"}
    for band in ("18-25", "26-35", "36-45", "46-59"):
        if band in low and ("age" in low or "aged" in low):
            return {"fact": "event.customer.age_band", "op": "eq", "value": band}

    if re.search(r"\bused at a point of sale\b|\bat a point of sale\b", low):
        return {"fact": "event.entry_mode", "op": "eq", "value": "POS"}
    if re.search(r"\bused online\b|\bonline card payment\b", low):
        return {"fact": "event.entry_mode", "op": "eq", "value": "ONLINE"}

    for rail_word, rail_val in _RAIL_MAP.items():
        if re.search(rf"\bsent by {rail_word}\b|\bover {rail_word}\b", low):
            return {"fact": "event.rail", "op": "eq", "value": rail_val}

    fact, consumed_win = _resolve_fact_keyword(low)

    # 1. is_missing
    if re.search(r"is missing or null", low):
        return {"fact": fact, "op": "is_missing", "value": True}

    # 2. contains_any
    m_ca = re.search(r"contains any of these,\s*ignoring case\s*:\s*(.+)$", masked, flags=re.IGNORECASE)
    if m_ca:
        vals = _extract_list_values(m_ca.group(1), quotes)
        return {"fact": fact, "op": "contains_any", "value": vals}

    # 3. in / not_in
    m_nin = re.search(r"is none of(?:\s+these\s*:)?\s*(.+)$", masked, flags=re.IGNORECASE)
    if m_nin:
        vals = _extract_list_values(m_nin.group(1), quotes)
        return {"fact": fact, "op": "not_in", "value": vals}

    m_in = re.search(r"(?:is\s+)?one of(?:\s+these\s*:)?\s*(.+)$", masked, flags=re.IGNORECASE)
    if m_in:
        vals = _extract_list_values(m_in.group(1), quotes)
        return {"fact": fact, "op": "in", "value": vals}

    # 4. neq
    m_neq = re.search(r"(?:is not equal to|is something other than)\s+(.+)$", masked, flags=re.IGNORECASE)
    if m_neq:
        return {"fact": fact, "op": "neq", "value": _extract_value_token(m_neq.group(1), quotes)}

    # 5. Explicit eq ("equals ...")
    m_eq = re.search(r"\bequals\s+(.+)$", masked, flags=re.IGNORECASE)
    if m_eq:
        return {"fact": fact, "op": "eq", "value": _extract_value_token(m_eq.group(1), quotes)}

    # 6. Numeric boundary comparisons (ignore the window number if already consumed!)
    cmp_text = masked
    if consumed_win is not None:
        cmp_text = re.sub(
            rf"in the\s+{consumed_win}\s+minutes?\s+before(?:\s+this\s+\w+)?",
            "",
            cmp_text,
            flags=re.IGNORECASE,
        )
    cmp_low = cmp_text.lower()

    m_gte = re.search(r"at least\s+(-?\d+)|(-?\d+)\s+(?:taka\s+|minutes?\s+(?:ago\s+)?|times?\s+)?or more", cmp_low)
    if m_gte:
        num = int(m_gte.group(1) if m_gte.group(1) is not None else m_gte.group(2))
        return {"fact": fact, "op": "gte", "value": num}

    m_lte = re.search(r"no more than\s+(-?\d+)|(-?\d+)\s+(?:taka\s+|minutes?\s+(?:ago\s+)?|times?\s+)?or less", cmp_low)
    if m_lte:
        num = int(m_lte.group(1) if m_lte.group(1) is not None else m_lte.group(2))
        return {"fact": fact, "op": "lte", "value": num}

    m_gt = re.search(r"more than\s+(-?\d+)", cmp_low)
    if m_gt:
        return {"fact": fact, "op": "gt", "value": int(m_gt.group(1))}

    m_lt = re.search(r"less than\s+(-?\d+)", cmp_low)
    if m_lt:
        return {"fact": fact, "op": "lt", "value": int(m_lt.group(1))}

    # 7. Implicit boolean facts (e.g., "it's a transfer to a payee they have never paid before")
    if fact in ("counterparty.is_new", "counterparty.confirmed_fraud", "txn.geo_is_home"):
        return {"fact": fact, "op": "eq", "value": True}

    # 8. Simple "is <value>"
    m_is = re.search(r"\bis\s+(__Q\d+__|true|false|-?\d+)\b", masked, flags=re.IGNORECASE)
    if m_is:
        return {"fact": fact, "op": "eq", "value": _extract_value_token(m_is.group(1), quotes)}

    raise DeterministicParseError(f"Could not parse operator/value in leaf: {clause!r}")


def parse_rule_deterministic(rule_text: str) -> dict[str, Any]:
    """Deterministically compile a §1.7 natural-English rule into AST JSON with 0 LLM tokens."""
    cond_text, then_dict, stop = _extract_outcome_and_condition(rule_text)
    when_ast = _parse_condition(cond_text)
    return {
        "when": when_ast,
        "then": then_dict,
        "stop": stop,
    }
