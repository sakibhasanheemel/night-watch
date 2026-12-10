from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import httpx
import pytest

from app.compiler import CompilationError, RuleCompiler, validate_compiled_output
from app.main import create_app

NIGHT0_PATH = Path(__file__).parent / "fixtures" / "Night_Watch_Night_0.json"


def test_validate_compiled_output_accepts_night0_rules() -> None:
    data = json.loads(NIGHT0_PATH.read_text(encoding="utf-8"))
    r1_text = data["deliveries"][0]["event"]["config"]["rules"]["rules"][0]["text"]
    r2_rules = data["deliveries"][4]["event"]["rules"]["rules"]

    ato02 = {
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
    ato03 = {
        "when": {
            "all": [
                {"fact": "f.failed_logins_45m", "op": "gte", "value": 2},
                {"fact": "f.mins_since_sim_swap", "op": "lte", "value": 60},
            ]
        },
        "then": {"decision": "HOLD", "reason": "ACCOUNT_TAKEOVER", "freeze": False},
        "stop": False,
    }

    assert validate_compiled_output(ato02, r1_text)["stop"] is True
    assert validate_compiled_output(ato02, r2_rules[0]["text"])["then"]["freeze"] is True
    assert validate_compiled_output(ato03, r2_rules[1]["text"])["then"]["decision"] == "HOLD"


def test_validate_rejects_dropped_number_and_quoted_string() -> None:
    bad_num = {
        "when": {"fact": "event.amount", "op": "gte", "value": 5000},
        "then": {"decision": "DECLINE", "reason": "MULE_ACTIVITY", "freeze": False},
        "stop": True,
    }
    with pytest.raises(ValueError, match="50000"):
        validate_compiled_output(bad_num, "If the amount is at least 50000 Taka, decline it.")

    bad_str = {
        "when": {"fact": "event.memo", "op": "contains_any", "value": ["cash"]},
        "then": {"decision": "HOLD", "reason": "SOCIAL_ENGINEERING_SCAM", "freeze": False},
        "stop": False,
    }
    with pytest.raises(ValueError, match="Cash"):
        validate_compiled_output(
            bad_str, 'If the memo contains any of these, ignoring case: "Cash", hold it.'
        )


def test_validate_allows_undefined_fact_and_bangla_and_age_band() -> None:
    ast = {
        "when": {
            "all": [
                {"fact": "event.customer.age_band", "op": "eq", "value": "60+"},
                {"fact": "event.memo", "op": "contains_any", "value": ["লটারি"]},
                {"fact": "undefined.risk_score", "op": "gte", "value": 80},
            ]
        },
        "then": {"decision": "HOLD", "reason": "SOCIAL_ENGINEERING_SCAM", "freeze": False},
        "stop": False,
    }
    res = validate_compiled_output(
        ast,
        'If aged 60 or more and memo contains "লটারি" and risk score is at least 80, hold it.',
    )
    assert res["then"]["reason"] == "SOCIAL_ENGINEERING_SCAM"


@pytest.mark.asyncio
async def test_compiler_retries_once_on_validation_error_and_caches() -> None:
    calls: list[str] = []

    class FlakyCompiler(RuleCompiler):
        def __init__(self) -> None:
            super().__init__(api_key="test", use_deterministic=False)

        async def _call_gemini(self, prompt: str) -> str:
            calls.append(prompt)
            if len(calls) == 1:
                # Wrong number (5000 instead of 50000)
                return json.dumps(
                    {
                        "when": {"fact": "event.amount", "op": "gte", "value": 5000},
                        "then": {"decision": "DECLINE", "reason": "MULE_ACTIVITY", "freeze": False},
                        "stop": True,
                    }
                )
            return json.dumps(
                {
                    "when": {"fact": "event.amount", "op": "gte", "value": 50000},
                    "then": {"decision": "DECLINE", "reason": "MULE_ACTIVITY", "freeze": False},
                    "stop": True,
                }
            )

    c = FlakyCompiler()
    text = "If the amount is at least 50000 Taka, decline it as mule activity and don't check any further rules."
    r1 = await c.compile_rule_text(text)
    assert r1["when"]["value"] == 50000
    assert len(calls) == 2

    # Second call hits cache (no extra API call)
    r2 = await c.compile_rule_text(text)
    assert r2 == r1
    assert len(calls) == 2


@pytest.mark.asyncio
async def test_422_on_failed_session_start_and_rules_update() -> None:
    class FailingCompiler(RuleCompiler):
        def __init__(self) -> None:
            super().__init__(api_key="test")
            self.should_fail = True

        async def compile_rule_text(self, rule_text: str) -> dict[str, Any]:
            if self.should_fail:
                raise CompilationError("forced failure")
            return {
                "when": {"fact": "event.amount", "op": "gte", "value": 100},
                "then": {"decision": "HOLD", "reason": "MULE_ACTIVITY", "freeze": False},
                "stop": True,
            }

    comp = FailingCompiler()
    app = create_app(compiler=comp)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        start_ev = {
            "session_id": "S-422",
            "seq": 1,
            "ts": "2026-12-10T22:00:00+06:00",
            "received_at": "2026-12-10T22:00:00+06:00",
            "type": "SESSION_START",
            "config": {
                "night_start": "2026-12-10T22:00:00+06:00",
                "night_end": "2026-12-11T04:00:00+06:00",
                "hold_capacity_per_hour": 5,
                "gap_timeout_ms": 200,
                "accounts": [{"account_id": "A-1", "customer_id": "C-1", "balance": 5000}],
                "rules": {
                    "version": "R-1",
                    "default": {"decision": "APPROVE", "reason": "NONE"},
                    "rules": [{"id": "R1", "priority": 1, "enabled": True, "text": "bad"}],
                },
            },
        }
        r1 = await client.post("/decide", json=start_ev)
        assert r1.status_code == 422
        assert r1.json() == {"error": "COMPILATION_FAILED"}

        # Duplicate of failed SESSION_START returns the same 422
        r1_dup = await client.post("/decide", json=start_ev)
        assert r1_dup.status_code == 422
        assert r1_dup.json() == {"error": "COMPILATION_FAILED"}

        # Night still exists with accounts and default APPROVE
        bill_ev = {
            "session_id": "S-422",
            "seq": 2,
            "ts": "2026-12-10T22:01:00+06:00",
            "received_at": "2026-12-10T22:01:00+06:00",
            "type": "BILL_PAY",
            "customer": {
                "id": "C-1",
                "segment": "GENERAL",
                "age_band": "26-35",
                "account_age_days": 100,
                "last_active_days": 1,
                "avg_monthly_out": 10000,
                "home_geo": "Dhaka",
            },
            "account_id": "A-1",
            "amount": 500,
            "biller_category": "ELECTRICITY",
        }
        r2 = await client.post("/decide", json=bill_ev)
        assert r2.status_code == 200
        assert r2.json()["decision"] == "APPROVE"
        assert r2.json()["balance_after"] == 4500

        # Succeed on RULES_UPDATE seq 3
        comp.should_fail = False
        upd3 = {
            "session_id": "S-422",
            "seq": 3,
            "ts": "2026-12-10T22:02:00+06:00",
            "received_at": "2026-12-10T22:02:00+06:00",
            "type": "RULES_UPDATE",
            "rules": {
                "version": "R-2",
                "default": {"decision": "APPROVE", "reason": "NONE"},
                "rules": [{"id": "R2", "priority": 1, "enabled": True, "text": "hold >= 100"}],
            },
        }
        r3 = await client.post("/decide", json=upd3)
        assert r3.status_code == 200

        # Fail on RULES_UPDATE seq 4 -> previous R-2 stays in force
        comp.should_fail = True
        upd4 = {
            "session_id": "S-422",
            "seq": 4,
            "ts": "2026-12-10T22:03:00+06:00",
            "received_at": "2026-12-10T22:03:00+06:00",
            "type": "RULES_UPDATE",
            "rules": {
                "version": "R-3",
                "default": {"decision": "APPROVE", "reason": "NONE"},
                "rules": [{"id": "R3", "priority": 1, "enabled": True, "text": "bad again"}],
            },
        }
        r4 = await client.post("/decide", json=upd4)
        assert r4.status_code == 422

        # Next bill should still hit R-2 (HOLD)
        bill5 = dict(bill_ev, seq=5, ts="2026-12-10T22:04:00+06:00", received_at="2026-12-10T22:04:00+06:00")
        r5 = await client.post("/decide", json=bill5)
        assert r5.status_code == 200
        assert r5.json()["decision"] == "HOLD"
        assert r5.json()["matched_rules"] == ["R2"]


@pytest.mark.asyncio
@pytest.mark.skipif(not os.environ.get("GEMINI_API_KEY"), reason="GEMINI_API_KEY not set")
async def test_live_gemini_compiler_night0_and_rewordings() -> None:
    data = json.loads(NIGHT0_PATH.read_text(encoding="utf-8"))
    r1_text = data["deliveries"][0]["event"]["config"]["rules"]["rules"][0]["text"]
    r2_02_text = data["deliveries"][4]["event"]["rules"]["rules"][0]["text"]
    r2_03_text = data["deliveries"][4]["event"]["rules"]["rules"][1]["text"]

    compiler = RuleCompiler()
    c1, c2, c3 = await asyncio.gather(
        compiler.compile_rule_text(r1_text),
        compiler.compile_rule_text(r2_02_text),
        compiler.compile_rule_text(r2_03_text),
    )
    assert c1 == c2
    assert c1["then"] == {"decision": "DECLINE", "reason": "ACCOUNT_TAKEOVER", "freeze": True}
    assert c1["stop"] is True
    assert c3["then"] == {"decision": "HOLD", "reason": "ACCOUNT_TAKEOVER", "freeze": False}
    assert c3["stop"] is False
