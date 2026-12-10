from __future__ import annotations

import json
from datetime import datetime
from typing import Any

from app.evaluator import CompiledRuleset, evaluate_ruleset
from app.session import OpenHold, Session
from app.validation import MONEY_IN_TYPES, MONEY_OUT_TYPES

PLAIN_ACK: dict[str, Any] = {
    "decision": "ACK",
    "reason_codes": ["NONE"],
    "matched_rules": [],
    "actions": [],
}


def _format_fact_value(v: Any) -> str:
    if v is None:
        return "null"
    if type(v) is bool:
        return "true" if v else "false"
    if isinstance(v, str):
        return json.dumps(v, ensure_ascii=False)
    return str(v)


def _build_explanation(
    decision: str,
    reason_codes: list[str],
    matched_rules: list[str],
    facts: dict[str, Any],
) -> str:
    reasons_str = ", ".join(reason_codes)
    if matched_rules:
        rules_str = ", ".join(matched_rules)
        prefix = f"{decision} by {rules_str} ({reasons_str})"
    else:
        prefix = f"{decision} by default ({reasons_str})"
    if facts:
        facts_str = ", ".join(
            f"{k}={_format_fact_value(v)}" for k, v in facts.items()
        )
        return f"{prefix}; facts: {facts_str}."
    return f"{prefix}."


async def process_event(
    session: Session,
    payload: dict[str, Any],
    precompiled: Any = None,
) -> tuple[int, dict[str, Any]]:
    """Execute one validated, sequenced event against the session ledger and rules."""
    ev_type: str = payload["type"]
    seq: int = payload["seq"]

    if ev_type == "SESSION_START":
        config = payload["config"]
        session.init_from_config(config)
        if isinstance(precompiled, CompiledRuleset):
            session.ruleset = precompiled
            session.processed_events[seq] = payload
            session.history.append(payload)
            return 200, dict(PLAIN_ACK)
        # Rule Language §1.8: after a failed SESSION_START, the night exists
        # with its config and accounts, but no rules (events get ruleset default).
        raw_default = config["rules"]["default"]
        session.ruleset = CompiledRuleset(
            version=str(config["rules"].get("version", "")),
            default_decision=raw_default["decision"],
            default_reason=raw_default["reason"],
            rules=[],
        )
        return 422, {"error": "COMPILATION_FAILED"}

    if ev_type == "RULES_UPDATE":
        if isinstance(precompiled, CompiledRuleset):
            session.ruleset = precompiled
            session.processed_events[seq] = payload
            session.history.append(payload)
            return 200, dict(PLAIN_ACK)
        # Rule Language §1.8: after a failed RULES_UPDATE, previous ruleset stays in force.
        return 422, {"error": "COMPILATION_FAILED"}

    if ev_type == "ANALYST_VERDICT":
        ref_seq: int = payload["ref_seq"]
        verdict: str = payload["verdict"]
        ref_event = session.processed_events.get(ref_seq)

        # Problem Statement §10.4: FRAUD verdict on a TRANSFER marks payee as confirmed fraud
        # regardless of what was decided about that transfer.
        if (
            ref_event is not None
            and ref_event["type"] == "TRANSFER"
            and verdict == "FRAUD"
        ):
            session.confirmed_fraud_payees.add(ref_event["counterparty"]["account_id"])

        hold = session.open_holds.get(ref_seq)
        if hold is not None and not hold.resolved:
            hold.resolved = True
            if verdict == "FRAUD":
                session.balances[hold.account_id] += hold.amount
            elif verdict == "LEGIT":
                if (
                    hold.rail == "INTERNAL"
                    and hold.counterparty_account_id is not None
                ):
                    session.balances[hold.counterparty_account_id] += hold.amount

        session.processed_events[seq] = payload
        session.history.append(payload)
        return 200, dict(PLAIN_ACK)

    # Other non-money events
    if ev_type not in MONEY_IN_TYPES and ev_type not in MONEY_OUT_TYPES:
        session.processed_events[seq] = payload
        session.history.append(payload)
        return 200, dict(PLAIN_ACK)

    account_id: str = payload["account_id"]
    amount: int = payload["amount"]

    # Step 1: Money coming in (credited even into a frozen account; no rules).
    if ev_type in MONEY_IN_TYPES:
        session.balances[account_id] += amount
        balance_after = session.balances[account_id]
        session.processed_events[seq] = payload
        session.history.append(payload)
        return 200, {
            "decision": "APPROVE",
            "reason_codes": ["NONE"],
            "matched_rules": [],
            "actions": [],
            "balance_after": balance_after,
            "explanation": f"APPROVE incoming {ev_type} of {amount} Taka credited to {account_id}.",
        }

    # Step 2: Frozen account.
    if account_id in session.frozen_accounts:
        balance_after = session.balances[account_id]
        session.processed_events[seq] = payload
        session.history.append(payload)
        return 200, {
            "decision": "DECLINE",
            "reason_codes": ["ACCOUNT_FROZEN"],
            "matched_rules": [],
            "actions": [],
            "balance_after": balance_after,
            "explanation": f"DECLINE {ev_type} of {amount} Taka: account {account_id} is frozen (ACCOUNT_FROZEN).",
        }

    # Step 3: Funds check.
    if session.balances[account_id] < amount:
        balance_after = session.balances[account_id]
        session.processed_events[seq] = payload
        session.history.append(payload)
        return 200, {
            "decision": "DECLINE",
            "reason_codes": ["INSUFFICIENT_FUNDS"],
            "matched_rules": [],
            "actions": [],
            "balance_after": balance_after,
            "explanation": (
                f"DECLINE {ev_type} of {amount} Taka: available balance "
                f"{balance_after} is less than {amount} (INSUFFICIENT_FUNDS)."
            ),
        }

    # Step 4: Rule engine (evaluates BEFORE appending current event to history).
    assert session.ruleset is not None
    eval_result = evaluate_ruleset(session.ruleset, payload, session)
    decision = eval_result.decision
    reason_codes = list(eval_result.reason_codes)
    matched_rules = list(eval_result.matched_rules)
    should_freeze = eval_result.should_freeze
    facts = eval_result.facts

    # Step 5: Hold capacity (counted per calendar date + Dhaka hour of event ts).
    if decision == "HOLD":
        ts_dt = datetime.fromisoformat(payload["ts"])
        bucket = (ts_dt.date(), ts_dt.hour)
        used = session.holds_used.get(bucket, 0)
        if used >= session.hold_capacity_per_hour:
            decision = "APPROVE"
            reason_codes = ["HOLD_CAPACITY_EXCEEDED"]
        else:
            session.holds_used[bucket] = used + 1

    # Step 6: Freeze.
    if decision == "DECLINE" and should_freeze:
        actions = [{"type": "FREEZE", "account_id": account_id}]
        session.frozen_accounts.add(account_id)
    else:
        actions = []

    # Step 7: Apply money effect and store.
    if decision == "APPROVE":
        session.balances[account_id] -= amount
        if ev_type == "TRANSFER" and payload["rail"] == "INTERNAL":
            session.balances[payload["counterparty"]["account_id"]] += amount
    elif decision == "HOLD":
        session.balances[account_id] -= amount
        session.open_holds[seq] = OpenHold(
            seq=seq,
            account_id=account_id,
            amount=amount,
            rail=payload.get("rail"),
            counterparty_account_id=(
                payload["counterparty"]["account_id"]
                if ev_type == "TRANSFER"
                else None
            ),
        )
    # DECLINE: no balance change

    balance_after = session.balances[account_id]
    session.processed_events[seq] = payload
    session.history.append(payload)

    return 200, {
        "decision": decision,
        "reason_codes": reason_codes,
        "matched_rules": matched_rules,
        "actions": actions,
        "balance_after": balance_after,
        "facts": facts,
        "explanation": _build_explanation(decision, reason_codes, matched_rules, facts),
    }
