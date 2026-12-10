from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

from app.evaluator import CompiledRule, CompiledRuleset, evaluate_ruleset
from app.features import FEATURE_SPECS, compute_fact
from app.session import Session

DHAKA = timezone(timedelta(hours=6))


def _ts(mins: int, secs: int = 0) -> str:
    dt = datetime(2026, 12, 10, 22, 0, 0, tzinfo=DHAKA) + timedelta(minutes=mins, seconds=secs)
    return dt.isoformat()


def _cust(cid: str = "C-1") -> dict[str, Any]:
    return {
        "id": cid,
        "segment": "SALARIED",
        "age_band": "26-35",
        "account_age_days": 500,
        "last_active_days": 1,
        "avg_monthly_out": 30000,
        "home_geo": "Dhaka",
    }


def _make_session() -> Session:
    async def _dummy(s: Any, p: Any, c: Any) -> tuple[int, dict[str, Any]]:
        return 200, {}

    s = Session("S-FEAT", processor=_dummy)
    s.balances = {"A-1": 50000, "A-2": 50000}
    return s


def test_all_49_features_registered() -> None:
    assert len(FEATURE_SPECS) == 49


def test_window_boundaries_inclusive_and_exclusive() -> None:
    s = _make_session()
    # Past outgoing transfer at t = 0m00s
    s.history.append(
        {
            "seq": 2,
            "type": "TRANSFER",
            "ts": _ts(0, 0),
            "customer": _cust("C-1"),
            "account_id": "A-1",
            "amount": 1000,
            "rail": "NPSB",
            "device_id": "D-1",
            "geo": "Dhaka",
            "counterparty": {"account_id": "X-1", "bank": "B", "name": "N", "first_seen": None},
        }
    )

    # Current event at exact 10m00s -> INCLUDED in 10m window
    ev_exact = {
        "seq": 3,
        "type": "TRANSFER",
        "ts": _ts(10, 0),
        "customer": _cust("C-1"),
        "account_id": "A-1",
        "amount": 2000,
        "rail": "NPSB",
        "device_id": "D-1",
        "geo": "Dhaka",
        "counterparty": {"account_id": "X-1", "bank": "B", "name": "N", "first_seen": None},
    }
    assert compute_fact("f.out_count_10m", ev_exact, s) == 1

    # Current event at 10m01s -> EXCLUDED from 10m window
    ev_outside = dict(ev_exact, ts=_ts(10, 1))
    assert compute_fact("f.out_count_10m", ev_outside, s) == 0


def test_current_event_inclusion_and_missing_keys() -> None:
    s = _make_session()
    # One earlier transfer from A-2 -> X-1 at t=5m
    s.history.append(
        {
            "seq": 2,
            "type": "TRANSFER",
            "ts": _ts(5),
            "customer": _cust("C-2"),
            "account_id": "A-2",
            "amount": 1500,
            "rail": "NPSB",
            "device_id": "D-2",
            "geo": "Dhaka",
            "counterparty": {"account_id": "X-1", "bank": "B", "name": "N", "first_seen": None},
        }
    )
    # Current transfer from A-1 -> X-1 at t=10m
    cur = {
        "seq": 3,
        "type": "TRANSFER",
        "ts": _ts(10),
        "customer": _cust("C-1"),
        "account_id": "A-1",
        "amount": 2500,
        "rail": "NPSB",
        "device_id": "D-1",
        "geo": "Dhaka",
        "counterparty": {"account_id": "X-1", "bank": "B", "name": "N", "first_seen": None},
    }
    # f.payers_60m excludes current -> 1; f.senders_to_cp_60m includes current -> 2
    assert compute_fact("f.payers_60m", cur, s) == 1
    assert compute_fact("f.senders_to_cp_60m", cur, s) == 2

    # f.out_sum_30m excludes current -> 0; f.out_sum_30m_inc includes current -> 2500
    assert compute_fact("f.out_sum_30m", cur, s) == 0
    assert compute_fact("f.out_sum_30m_inc", cur, s) == 2500

    # Missing key: TRANSFER has no card_id -> card feature must be None (not 0!)
    assert compute_fact("f.card_count_10m", cur, s) is None
    assert compute_fact("f.card_max_120m", cur, s) is None


def test_evaluator_strict_types_nfc_and_stop_fact_reporting() -> None:
    s = _make_session()
    cur = {
        "seq": 2,
        "type": "TRANSFER",
        "ts": _ts(10),
        "customer": _cust("C-1"),
        "account_id": "A-1",
        "amount": 7000,
        "rail": "NPSB",
        "device_id": "D-1",
        "geo": "Dhaka",
        "counterparty": {"account_id": "X-1", "bank": "B", "name": "N", "first_seen": None},
        "memo": "Cafe\u0301 লটারি bonus",  # NFD e + combining acute
    }
    ruleset = CompiledRuleset(
        version="R-T",
        default_decision="APPROVE",
        default_reason="NONE",
        rules=[
            # Type mismatch: counterparty.is_new (True) == 1 must be False, neq 1 must be False!
            CompiledRule(
                id="R-TYPE",
                priority=1,
                enabled=True,
                when={
                    "any": [
                        {"fact": "counterparty.is_new", "op": "eq", "value": 1},
                        {"fact": "counterparty.is_new", "op": "neq", "value": 1},
                        {"fact": "event.amount", "op": "eq", "value": "7000"},
                        {"fact": "f.card_count_10m", "op": "neq", "value": 5},
                        {"fact": "f.card_count_10m", "op": "not_in", "value": [1, 2]},
                    ]
                },
                decision="DECLINE",
                reason="MULE_ACTIVITY",
                freeze=False,
                stop=True,
            ),
            # NFC + lower contains_any matches and stops
            CompiledRule(
                id="R-NFC",
                priority=2,
                enabled=True,
                when={
                    "all": [
                        {"fact": "event.memo", "op": "contains_any", "value": ["CAF\u00c9"]},
                        {"not": {"fact": "f.card_count_10m", "op": "neq", "value": 5}},
                    ]
                },
                decision="HOLD",
                reason="SOCIAL_ENGINEERING_SCAM",
                freeze=False,
                stop=True,
            ),
            # Later enabled rule (not reached due to stop=True, but its fact MUST appear in facts!)
            CompiledRule(
                id="R-LATER",
                priority=3,
                enabled=True,
                when={"fact": "f.mins_since_sim_swap", "op": "lte", "value": 60},
                decision="DECLINE",
                reason="ACCOUNT_TAKEOVER",
                freeze=False,
                stop=False,
            ),
            # Disabled rule (its fact must NOT appear in facts)
            CompiledRule(
                id="R-DISABLED",
                priority=4,
                enabled=False,
                when={"fact": "f.bills_20m", "op": "gte", "value": 1},
                decision="DECLINE",
                reason="MULE_ACTIVITY",
                freeze=False,
                stop=False,
            ),
        ],
    )
    res = evaluate_ruleset(ruleset, cur, s)
    assert res.decision == "HOLD"
    assert res.matched_rules == ["R-NFC"]
    assert res.reason_codes == ["SOCIAL_ENGINEERING_SCAM"]
    # Facts from R-TYPE, R-NFC, R-LATER are present; event.* and R-DISABLED are excluded
    assert "counterparty.is_new" in res.facts
    assert "f.card_count_10m" in res.facts and res.facts["f.card_count_10m"] is None
    assert "f.mins_since_sim_swap" in res.facts and res.facts["f.mins_since_sim_swap"] is None
    assert "f.bills_20m" not in res.facts
    assert "event.amount" not in res.facts
    assert "event.memo" not in res.facts
