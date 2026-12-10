from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

from app.compiler import RuleCompiler, validate_compiled_output
from app.main import create_app
from app.parser import parse_rule_deterministic

NIGHT0_PATH = Path(__file__).parent / "fixtures" / "Night_Watch_Night_0.json"

EXPECTED_R_ATO_02 = {
    "when": {
        "all": [
            {"fact": "f.mins_since_sim_swap", "op": "lte", "value": 60},
            {"fact": "counterparty.is_new", "op": "eq", "value": True},
            {
                "any": [
                    {"fact": "event.amount", "op": "gte", "value": 50000},
                    {"fact": "f.out_count_10m", "op": "gte", "value": 1},
                ]
            },
        ]
    },
    "then": {"decision": "DECLINE", "reason": "ACCOUNT_TAKEOVER", "freeze": True},
    "stop": True,
}

EXPECTED_R_ATO_03 = {
    "when": {
        "all": [
            {"fact": "f.failed_logins_45m", "op": "gte", "value": 2},
            {"fact": "f.mins_since_sim_swap", "op": "lte", "value": 60},
        ]
    },
    "then": {"decision": "HOLD", "reason": "ACCOUNT_TAKEOVER", "freeze": False},
    "stop": False,
}


def test_deterministic_parser_matches_night0_r1_and_r2_exactly() -> None:
    data = json.loads(NIGHT0_PATH.read_text(encoding="utf-8"))
    r1_text = data["deliveries"][0]["event"]["config"]["rules"]["rules"][0]["text"]
    r2_02_text = data["deliveries"][4]["event"]["rules"]["rules"][0]["text"]
    r2_03_text = data["deliveries"][4]["event"]["rules"]["rules"][1]["text"]

    assert validate_compiled_output(parse_rule_deterministic(r1_text), r1_text) == EXPECTED_R_ATO_02
    assert validate_compiled_output(parse_rule_deterministic(r2_02_text), r2_02_text) == EXPECTED_R_ATO_02
    assert validate_compiled_output(parse_rule_deterministic(r2_03_text), r2_03_text) == EXPECTED_R_ATO_03


def test_deterministic_parser_edge_cases() -> None:
    # Negation + single-element not_in
    t1 = (
        'Hold it for the analysts as card testing and keep checking the rest if '
        'the merchant\'s country is none of these: "BD", and it is not the case that '
        'both the card was used at a point of sale and the amount is no more than 500 Taka.'
    )
    p1 = validate_compiled_output(parse_rule_deterministic(t1), t1)
    assert p1 == {
        "when": {
            "all": [
                {"fact": "event.merchant.country", "op": "not_in", "value": ["BD"]},
                {
                    "not": {
                        "all": [
                            {"fact": "event.entry_mode", "op": "eq", "value": "POS"},
                            {"fact": "event.amount", "op": "lte", "value": 500},
                        ]
                    }
                },
            ]
        },
        "then": {"decision": "HOLD", "reason": "CARD_TESTING", "freeze": False},
        "stop": False,
    }

    # Bangla contains_any + is_missing + age_band
    t2 = (
        'If the customer is aged 60 or more, and either the memo contains any of these, '
        'ignoring case: "লটারি", "Gift", "urgent fee" or the memo is missing or null, '
        'then hold it for the analysts as a social engineering scam and keep checking the rest.'
    )
    p2 = validate_compiled_output(parse_rule_deterministic(t2), t2)
    assert p2["when"]["all"][0] == {"fact": "event.customer.age_band", "op": "eq", "value": "60+"}
    assert p2["when"]["all"][1]["any"][0] == {
        "fact": "event.memo",
        "op": "contains_any",
        "value": ["লটারি", "Gift", "urgent fee"],
    }
    assert p2["when"]["all"][1]["any"][1] == {"fact": "event.memo", "op": "is_missing", "value": True}

    # Type mismatches preserved verbatim
    t3 = (
        'If whether the payee is new equals the number 1, or the amount equals the string "7000", '
        'decline it as mule activity and don\'t check any further rules.'
    )
    p3 = validate_compiled_output(parse_rule_deterministic(t3), t3)
    assert p3["when"]["any"][0] == {"fact": "counterparty.is_new", "op": "eq", "value": 1}
    assert p3["when"]["any"][1] == {"fact": "event.amount", "op": "eq", "value": "7000"}

    # Empty lists & empty groups
    t4 = (
        "If all of an empty list of conditions are met, which is always true, "
        "and the rail is one of an empty list of values, which is never true, "
        "approve it with no fraud reason and keep checking the rest."
    )
    p4 = validate_compiled_output(parse_rule_deterministic(t4), t4)
    assert p4["when"] == {"all": [{"all": []}, {"fact": "event.rail", "op": "in", "value": []}]}

    # Undefined concept & unlisted window
    t5 = (
        "If the customer's risk score is at least 80, or the account made 3 or more outgoing payments "
        "(transfers, MFS cash-outs, card payments or bill payments) in the 7 minutes before this one, "
        "decline it as a dormant reactivation and keep checking the rest."
    )
    p5 = validate_compiled_output(parse_rule_deterministic(t5), t5)
    assert p5["when"]["any"][0]["fact"] == "undefined.risk_score"
    assert p5["when"]["any"][1]["fact"] == "undefined.out_count_7m"


@pytest.mark.asyncio
async def test_night0_full_replay_zero_api_key() -> None:
    """End-to-end Night 0 replay using ONLY the deterministic parser (api_key='')."""
    data = json.loads(NIGHT0_PATH.read_text(encoding="utf-8"))
    app = create_app(compiler=RuleCompiler(api_key=""))
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        for delivery in data["deliveries"]:
            resp = await client.post("/decide", json=delivery["event"])
            assert resp.status_code == delivery["status"]
            body = resp.json()
            exp = delivery["body"]
            for k in ("decision", "reason_codes", "matched_rules", "actions"):
                assert body[k] == exp[k]
            if "balance_after" in exp:
                assert body["balance_after"] == exp["balance_after"]
            if "facts" in exp:
                assert body["facts"] == exp["facts"]
