from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx
import pytest

from app.compiler import RuleCompiler
from app.main import create_app

DHAKA = timezone(timedelta(hours=6))


class NoopCompiler(RuleCompiler):
    def __init__(self) -> None:
        super().__init__(api_key="stub")

    async def compile_rule_text(self, rule_text: str) -> dict[str, Any]:
        return {
            "when": {"all": []},
            "then": {"decision": "APPROVE", "reason": "NONE", "freeze": False},
            "stop": False,
        }


def _ts(offset_s: int) -> str:
    dt = datetime(2026, 12, 10, 22, 0, 0, tzinfo=DHAKA) + timedelta(seconds=offset_s)
    return dt.isoformat()


def _customer(cid: str = "C-1") -> dict[str, Any]:
    return {
        "id": cid,
        "segment": "SALARIED",
        "age_band": "26-35",
        "account_age_days": 365,
        "last_active_days": 1,
        "avg_monthly_out": 20000,
        "home_geo": "Dhaka",
    }


def _start_event(session_id: str, gap_timeout_ms: int = 200) -> dict[str, Any]:
    return {
        "session_id": session_id,
        "seq": 1,
        "ts": _ts(0),
        "received_at": _ts(0),
        "type": "SESSION_START",
        "config": {
            "night_start": _ts(0),
            "night_end": _ts(21600),
            "hold_capacity_per_hour": 5,
            "gap_timeout_ms": gap_timeout_ms,
            "accounts": [{"account_id": "A-1", "customer_id": "C-1", "balance": 100000}],
            "rules": {
                "version": "R-1",
                "default": {"decision": "APPROVE", "reason": "NONE"},
                "rules": [],
            },
        },
    }


def _login_event(session_id: str, seq: int) -> dict[str, Any]:
    return {
        "session_id": session_id,
        "seq": seq,
        "ts": _ts(seq * 10),
        "received_at": _ts(seq * 10 + 1),
        "type": "LOGIN",
        "customer": _customer(),
        "device_id": "D-1",
        "geo": "Dhaka",
        "success": True,
    }


@pytest.mark.asyncio
async def test_validation_errors_and_400_does_not_consume_seq() -> None:
    app = create_app(compiler=NoopCompiler())
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        # Malformed JSON
        r = await client.post("/decide", content=b"{bad json")
        assert r.status_code == 400 and r.json() == {"error": "MALFORMED_JSON"}

        r = await client.post("/decide", content=b"[1,2,3]")
        assert r.status_code == 400 and r.json() == {"error": "MALFORMED_JSON"}

        # Unknown session
        r = await client.post("/decide", json=_login_event("S-NOPE", 2))
        assert r.status_code == 400 and r.json() == {"error": "UNKNOWN_SESSION"}

        # Start valid session
        r = await client.post("/decide", json=_start_event("S-VAL"))
        assert r.status_code == 200

        # Unknown type
        bad_type = dict(_login_event("S-VAL", 2), type="WIRE_TRANSFER")
        r = await client.post("/decide", json=bad_type)
        assert r.status_code == 400 and r.json() == {"error": "UNKNOWN_TYPE"}

        # bool as int rejected (seq=True)
        bad_seq = dict(_login_event("S-VAL", 2), seq=True)
        r = await client.post("/decide", json=bad_seq)
        assert r.status_code == 400 and r.json() == {"error": "INVALID_FIELD"}

        # Float amount & non-positive amount rejected
        bill_base = {
            "session_id": "S-VAL",
            "seq": 2,
            "ts": _ts(20),
            "received_at": _ts(20),
            "type": "BILL_PAY",
            "customer": _customer(),
            "account_id": "A-1",
            "amount": 100.5,
            "biller_category": "GAS",
        }
        r = await client.post("/decide", json=bill_base)
        assert r.status_code == 400 and r.json() == {"error": "INVALID_FIELD"}

        r = await client.post("/decide", json=dict(bill_base, amount=0))
        assert r.status_code == 400 and r.json() == {"error": "INVALID_FIELD"}

        # Unknown account
        r = await client.post("/decide", json=dict(bill_base, amount=100, account_id="A-999"))
        assert r.status_code == 400 and r.json() == {"error": "UNKNOWN_ACCOUNT"}

        # Missing required field
        missing_biller = dict(bill_base, amount=100)
        del missing_biller["biller_category"]
        r = await client.post("/decide", json=missing_biller)
        assert r.status_code == 400 and r.json() == {"error": "MISSING_FIELD"}

        # Now send valid seq=2 -> must succeed (400s did NOT consume seq=2)
        valid_bill = dict(bill_base, amount=100)
        r = await client.post("/decide", json=valid_bill)
        assert r.status_code == 200 and r.json()["balance_after"] == 99900


@pytest.mark.asyncio
async def test_reversed_burst_of_30_and_duplicates_in_flight() -> None:
    app = create_app(compiler=NoopCompiler())
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        assert (await client.post("/decide", json=_start_event("S-BURST", gap_timeout_ms=1000))).status_code == 200

        # Send seq 31 down to seq 2 concurrently, plus an in-flight duplicate of seq 15
        events = [_login_event("S-BURST", s) for s in range(31, 1, -1)]
        dup_15 = _login_event("S-BURST", 15)
        bad_15 = dict(dup_15, geo="Chattogram")

        tasks = [asyncio.create_task(client.post("/decide", json=ev)) for ev in events]
        tasks.append(asyncio.create_task(client.post("/decide", json=dup_15)))
        tasks.append(asyncio.create_task(client.post("/decide", json=bad_15)))

        responses = await asyncio.gather(*tasks)
        for resp in responses[:-1]:
            assert resp.status_code == 200
            assert resp.json()["decision"] == "ACK"
        assert responses[-1].status_code == 409
        assert responses[-1].json() == {"error": "PAYLOAD_MISMATCH"}

        # End session, then verify duplicate after SESSION_END still works
        end_ev = {
            "session_id": "S-BURST",
            "seq": 32,
            "ts": _ts(500),
            "received_at": _ts(500),
            "type": "SESSION_END",
        }
        assert (await client.post("/decide", json=end_ev)).status_code == 200
        dup_after_end = await client.post("/decide", json=_login_event("S-BURST", 10))
        assert dup_after_end.status_code == 200
        assert dup_after_end.json()["decision"] == "ACK"


@pytest.mark.asyncio
async def test_dropped_seq_gap_timeout_and_late_copy_stale_seq() -> None:
    app = create_app(compiler=NoopCompiler())
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        assert (await client.post("/decide", json=_start_event("S-GAP", gap_timeout_ms=150))).status_code == 200

        # Skip seq 2 and seq 3; send seq 4 and seq 5
        t4 = asyncio.create_task(client.post("/decide", json=_login_event("S-GAP", 4)))
        t5 = asyncio.create_task(client.post("/decide", json=_login_event("S-GAP", 5)))
        r4, r5 = await asyncio.gather(t4, t5)
        assert r4.status_code == 200
        assert r5.status_code == 200

        # Late copies of seq 2 and seq 3 must get 409 STALE_SEQ
        r2 = await client.post("/decide", json=_login_event("S-GAP", 2))
        r3 = await client.post("/decide", json=_login_event("S-GAP", 3))
        assert r2.status_code == 409 and r2.json() == {"error": "STALE_SEQ"}
        assert r3.status_code == 409 and r3.json() == {"error": "STALE_SEQ"}
