from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx
import pytest

from app.compiler import RuleCompiler
from app.main import create_app

DHAKA = timezone(timedelta(hours=6))


class IsolationCompiler(RuleCompiler):
    def __init__(self) -> None:
        super().__init__(api_key="stub")

    async def compile_rule_text(self, rule_text: str) -> dict[str, Any]:
        if rule_text == "FREEZE_ALL":
            return {
                "when": {"all": []},
                "then": {"decision": "DECLINE", "reason": "ACCOUNT_TAKEOVER", "freeze": True},
                "stop": True,
            }
        return {
            "when": {"all": []},
            "then": {"decision": "APPROVE", "reason": "NONE", "freeze": False},
            "stop": True,
        }


def _ts(m: int) -> str:
    return (datetime(2026, 12, 10, 22, 0, 0, tzinfo=DHAKA) + timedelta(minutes=m)).isoformat()


@pytest.mark.asyncio
async def test_two_sessions_identical_accounts_fully_isolated() -> None:
    app = create_app(compiler=IsolationCompiler())
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        s1_start = {
            "session_id": "S-ISO-1",
            "seq": 1,
            "ts": _ts(0),
            "received_at": _ts(0),
            "type": "SESSION_START",
            "config": {
                "night_start": _ts(0),
                "night_end": _ts(120),
                "hold_capacity_per_hour": 5,
                "gap_timeout_ms": 500,
                "accounts": [{"account_id": "A-1", "customer_id": "C-1", "balance": 10000}],
                "rules": {
                    "version": "R-1",
                    "default": {"decision": "APPROVE", "reason": "NONE"},
                    "rules": [{"id": "R-F", "priority": 1, "enabled": True, "text": "FREEZE_ALL"}],
                },
            },
        }
        s2_start = {
            "session_id": "S-ISO-2",
            "seq": 1,
            "ts": _ts(0),
            "received_at": _ts(0),
            "type": "SESSION_START",
            "config": {
                "night_start": _ts(0),
                "night_end": _ts(120),
                "hold_capacity_per_hour": 5,
                "gap_timeout_ms": 500,
                "accounts": [{"account_id": "A-1", "customer_id": "C-1", "balance": 50000}],
                "rules": {
                    "version": "R-1",
                    "default": {"decision": "APPROVE", "reason": "NONE"},
                    "rules": [{"id": "R-A", "priority": 1, "enabled": True, "text": "APPROVE_ALL"}],
                },
            },
        }
        r1, r2 = await asyncio.gather(
            client.post("/decide", json=s1_start),
            client.post("/decide", json=s2_start),
        )
        assert r1.status_code == 200 and r2.status_code == 200

        bill_template = {
            "seq": 2,
            "ts": _ts(5),
            "received_at": _ts(5),
            "type": "BILL_PAY",
            "customer": {
                "id": "C-1",
                "segment": "SALARIED",
                "age_band": "26-35",
                "account_age_days": 500,
                "last_active_days": 1,
                "avg_monthly_out": 20000,
                "home_geo": "Dhaka",
            },
            "account_id": "A-1",
            "amount": 2000,
            "biller_category": "ELECTRICITY",
        }
        b1, b2 = await asyncio.gather(
            client.post("/decide", json=dict(bill_template, session_id="S-ISO-1")),
            client.post("/decide", json=dict(bill_template, session_id="S-ISO-2")),
        )
        assert b1.json()["decision"] == "DECLINE"
        assert b1.json()["actions"] == [{"type": "FREEZE", "account_id": "A-1"}]
        assert b1.json()["balance_after"] == 10000

        # Session 2's A-1 is completely unaffected by Session 1's freeze & balance
        assert b2.json()["decision"] == "APPROVE"
        assert b2.json()["actions"] == []
        assert b2.json()["balance_after"] == 48000
