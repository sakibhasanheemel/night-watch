from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx
import pytest

from app.compiler import RuleCompiler
from app.main import create_app

DHAKA = timezone(timedelta(hours=6))


class LedgerTestCompiler(RuleCompiler):
    def __init__(self) -> None:
        super().__init__(api_key="stub")

    async def compile_rule_text(self, rule_text: str) -> dict[str, Any]:
        if rule_text == "HOLD_ALL":
            return {
                "when": {"all": []},
                "then": {"decision": "HOLD", "reason": "MULE_ACTIVITY", "freeze": False},
                "stop": True,
            }
        if rule_text == "FREEZE_BIG":
            return {
                "when": {"fact": "event.amount", "op": "gte", "value": 9000},
                "then": {"decision": "DECLINE", "reason": "ACCOUNT_TAKEOVER", "freeze": True},
                "stop": True,
            }
        if rule_text == "DECLINE_CONFIRMED":
            return {
                "when": {"fact": "counterparty.confirmed_fraud", "op": "eq", "value": True},
                "then": {"decision": "DECLINE", "reason": "MULE_ACTIVITY", "freeze": False},
                "stop": True,
            }
        raise AssertionError(rule_text)


def _ts(hour: int, minute: int = 0, second: int = 0) -> str:
    return datetime(2026, 12, 10, hour, minute, second, tzinfo=DHAKA).isoformat()


def _cust(cid: str = "C-1") -> dict[str, Any]:
    return {
        "id": cid,
        "segment": "SALARIED",
        "age_band": "26-35",
        "account_age_days": 500,
        "last_active_days": 1,
        "avg_monthly_out": 20000,
        "home_geo": "Dhaka",
    }


def _transfer(
    sid: str,
    seq: int,
    ts: str,
    acc: str,
    amount: int,
    rail: str = "NPSB",
    payee: str = "X-1",
    cid: str = "C-1",
) -> dict[str, Any]:
    return {
        "session_id": sid,
        "seq": seq,
        "ts": ts,
        "received_at": ts,
        "type": "TRANSFER",
        "customer": _cust(cid),
        "account_id": acc,
        "amount": amount,
        "rail": rail,
        "device_id": "D-1",
        "geo": "Dhaka",
        "counterparty": {
            "account_id": payee,
            "bank": "Byte City Bank" if rail == "INTERNAL" else "Other Bank",
            "name": "Payee",
            "first_seen": None,
        },
    }


@pytest.mark.asyncio
async def test_concurrent_overspend_protection() -> None:
    app = create_app(compiler=LedgerTestCompiler())
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        start = {
            "session_id": "S-RUSH",
            "seq": 1,
            "ts": _ts(22, 0),
            "received_at": _ts(22, 0),
            "type": "SESSION_START",
            "config": {
                "night_start": _ts(22, 0),
                "night_end": _ts(23, 59),
                "hold_capacity_per_hour": 5,
                "gap_timeout_ms": 500,
                "accounts": [{"account_id": "A-1", "customer_id": "C-1", "balance": 10000}],
                "rules": {
                    "version": "R-1",
                    "default": {"decision": "APPROVE", "reason": "NONE"},
                    "rules": [],
                },
            },
        }
        assert (await client.post("/decide", json=start)).status_code == 200

        # 5 concurrent 3000-Taka transfers against a 10000-Taka balance:
        # exactly 3 approve (balance -> 7000, 4000, 1000), 2 decline INSUFFICIENT_FUNDS.
        evs = [_transfer("S-RUSH", s, _ts(22, 0, s), "A-1", 3000) for s in range(2, 7)]
        resps = await asyncio.gather(*(client.post("/decide", json=e) for e in reversed(evs)))
        by_seq = {e["seq"]: r.json() for e, r in zip(reversed(evs), resps)}
        assert by_seq[2]["decision"] == "APPROVE" and by_seq[2]["balance_after"] == 7000
        assert by_seq[3]["decision"] == "APPROVE" and by_seq[3]["balance_after"] == 4000
        assert by_seq[4]["decision"] == "APPROVE" and by_seq[4]["balance_after"] == 1000
        assert by_seq[5]["decision"] == "DECLINE" and by_seq[5]["reason_codes"] == ["INSUFFICIENT_FUNDS"]
        assert by_seq[6]["decision"] == "DECLINE" and by_seq[6]["reason_codes"] == ["INSUFFICIENT_FUNDS"]


@pytest.mark.asyncio
async def test_hold_verdicts_internal_and_capacity_rollover() -> None:
    app = create_app(compiler=LedgerTestCompiler())
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        start = {
            "session_id": "S-HOLD",
            "seq": 1,
            "ts": _ts(22, 0),
            "received_at": _ts(22, 0),
            "type": "SESSION_START",
            "config": {
                "night_start": _ts(22, 0),
                "night_end": _ts(23, 59),
                "hold_capacity_per_hour": 2,
                "gap_timeout_ms": 500,
                "accounts": [
                    {"account_id": "A-1", "customer_id": "C-1", "balance": 10000},
                    {"account_id": "A-2", "customer_id": "C-2", "balance": 1000},
                ],
                "rules": {
                    "version": "R-1",
                    "default": {"decision": "APPROVE", "reason": "NONE"},
                    "rules": [
                        {"id": "R-CF", "priority": 5, "enabled": True, "text": "DECLINE_CONFIRMED"},
                        {"id": "R-H", "priority": 10, "enabled": True, "text": "HOLD_ALL"},
                    ],
                },
            },
        }
        assert (await client.post("/decide", json=start)).status_code == 200

        # seq 2: INTERNAL transfer A-1 -> A-2 held (capacity 1/2 used); A-1=7000, A-2 still 1000
        r2 = (await client.post("/decide", json=_transfer("S-HOLD", 2, _ts(22, 10), "A-1", 3000, "INTERNAL", "A-2"))).json()
        assert r2["decision"] == "HOLD" and r2["balance_after"] == 7000

        # seq 3: External transfer to X-BAD held (capacity 2/2 used); A-1=5000
        r3 = (await client.post("/decide", json=_transfer("S-HOLD", 3, _ts(22, 15), "A-1", 2000, "NPSB", "X-BAD"))).json()
        assert r3["decision"] == "HOLD" and r3["balance_after"] == 5000

        # seq 4: Verdict LEGIT on seq 2 -> captures A-1, credits A-2 to 4000; capacity does NOT return!
        r4 = (await client.post("/decide", json={
            "session_id": "S-HOLD", "seq": 4, "ts": _ts(22, 20), "received_at": _ts(22, 20),
            "type": "ANALYST_VERDICT", "ref_seq": 2, "verdict": "LEGIT",
        })).json()
        assert r4["decision"] == "ACK"

        # seq 5: Verdict FRAUD on seq 3 -> releases 2000 to A-1 (7000) & marks X-BAD confirmed_fraud
        r5 = (await client.post("/decide", json={
            "session_id": "S-HOLD", "seq": 5, "ts": _ts(22, 25), "received_at": _ts(22, 25),
            "type": "ANALYST_VERDICT", "ref_seq": 3, "verdict": "FRAUD",
        })).json()
        assert r5["decision"] == "ACK"

        # seq 6: Still hour 22 -> capacity 2/2 used -> HOLD becomes APPROVE with HOLD_CAPACITY_EXCEEDED
        r6 = (await client.post("/decide", json=_transfer("S-HOLD", 6, _ts(22, 30), "A-2", 500, "NPSB", "X-OK", "C-2"))).json()
        assert r6["decision"] == "APPROVE"
        assert r6["reason_codes"] == ["HOLD_CAPACITY_EXCEEDED"]
        assert r6["matched_rules"] == ["R-H"]
        assert r6["balance_after"] == 3500  # 1000 + 3000 (from seq 4 LEGIT) - 500

        # seq 7: Transfer to X-BAD now declined by R-CF (counterparty.confirmed_fraud == True)
        r7 = (await client.post("/decide", json=_transfer("S-HOLD", 7, _ts(22, 35), "A-1", 1000, "NPSB", "X-BAD"))).json()
        assert r7["decision"] == "DECLINE"
        assert r7["matched_rules"] == ["R-CF"]
        assert r7["facts"]["counterparty.confirmed_fraud"] is True
        assert r7["balance_after"] == 7000

        # seq 8: Hour 23 -> fresh hold capacity!
        r8 = (await client.post("/decide", json=_transfer("S-HOLD", 8, _ts(23, 5), "A-1", 1000, "NPSB", "X-OK"))).json()
        assert r8["decision"] == "HOLD" and r8["balance_after"] == 6000


@pytest.mark.asyncio
async def test_freeze_blocks_money_out_but_allows_money_in() -> None:
    app = create_app(compiler=LedgerTestCompiler())
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        start = {
            "session_id": "S-FRZ",
            "seq": 1,
            "ts": _ts(22, 0),
            "received_at": _ts(22, 0),
            "type": "SESSION_START",
            "config": {
                "night_start": _ts(22, 0),
                "night_end": _ts(23, 59),
                "hold_capacity_per_hour": 5,
                "gap_timeout_ms": 500,
                "accounts": [{"account_id": "A-1", "customer_id": "C-1", "balance": 20000}],
                "rules": {
                    "version": "R-1",
                    "default": {"decision": "APPROVE", "reason": "NONE"},
                    "rules": [{"id": "R-FRZ", "priority": 1, "enabled": True, "text": "FREEZE_BIG"}],
                },
            },
        }
        assert (await client.post("/decide", json=start)).status_code == 200

        # seq 2: 10000 transfer -> DECLINE + FREEZE
        r2 = (await client.post("/decide", json=_transfer("S-FRZ", 2, _ts(22, 1), "A-1", 10000))).json()
        assert r2["decision"] == "DECLINE"
        assert r2["actions"] == [{"type": "FREEZE", "account_id": "A-1"}]
        assert r2["balance_after"] == 20000

        # seq 3: Small money-out -> DECLINE ACCOUNT_FROZEN (no rules evaluated, no facts)
        r3 = (await client.post("/decide", json=_transfer("S-FRZ", 3, _ts(22, 2), "A-1", 500))).json()
        assert r3["decision"] == "DECLINE"
        assert r3["reason_codes"] == ["ACCOUNT_FROZEN"]
        assert r3["matched_rules"] == []
        assert "facts" not in r3

        # seq 4: Incoming SALARY_CREDIT still credits frozen account
        r4 = (await client.post("/decide", json={
            "session_id": "S-FRZ", "seq": 4, "ts": _ts(22, 3), "received_at": _ts(22, 3),
            "type": "SALARY_CREDIT", "customer": _cust(), "account_id": "A-1", "amount": 5000, "source": "Acme",
        })).json()
        assert r4["decision"] == "APPROVE"
        assert r4["balance_after"] == 25000
