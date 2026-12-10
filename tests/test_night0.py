from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from app.compiler import RuleCompiler
from app.main import create_app

NIGHT0_PATH = Path(__file__).parent / "fixtures" / "Night_Watch_Night_0.json"

# Expected compiled ASTs from Rule Language §1.7 (page 8)
R_ATO_02_AST = {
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
    "then": {
        "decision": "DECLINE",
        "reason": "ACCOUNT_TAKEOVER",
        "freeze": True,
    },
    "stop": True,
}

R_ATO_03_AST = {
    "when": {
        "all": [
            {"fact": "f.failed_logins_45m", "op": "gte", "value": 2},
            {"fact": "f.mins_since_sim_swap", "op": "lte", "value": 60},
        ]
    },
    "then": {
        "decision": "HOLD",
        "reason": "ACCOUNT_TAKEOVER",
        "freeze": False,
    },
    "stop": False,
}


class StubNight0Compiler(RuleCompiler):
    def __init__(self) -> None:
        super().__init__(api_key="stub")

    async def compile_rule_text(self, rule_text: str) -> dict[str, Any]:
        if "50000" in rule_text:
            return R_ATO_02_AST
        if "failed to log in 2 or more" in rule_text:
            return R_ATO_03_AST
        raise AssertionError(f"Unexpected rule text: {rule_text}")


def _assert_matches_expected(resp: httpx.Response, expected: dict[str, Any]) -> None:
    assert resp.status_code == expected["status"]
    body = resp.json()
    exp_body = expected["body"]
    for key in ("decision", "reason_codes", "matched_rules", "actions"):
        assert body[key] == exp_body[key], f"Mismatch on {key}: {body[key]} != {exp_body[key]}"
    if "balance_after" in exp_body:
        assert body["balance_after"] == exp_body["balance_after"]
    if "facts" in exp_body:
        assert body["facts"] == exp_body["facts"]
    if "explanation" in exp_body:
        assert isinstance(body["explanation"], str) and len(body["explanation"]) > 0


@pytest.mark.asyncio
async def test_night0_sequential_replay() -> None:
    data = json.loads(NIGHT0_PATH.read_text(encoding="utf-8"))
    app = create_app(compiler=StubNight0Compiler())
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        h = await client.get("/health")
        assert h.status_code == 200
        assert h.json() == {"status": "ok"}

        for delivery in data["deliveries"]:
            resp = await client.post("/decide", json=delivery["event"])
            _assert_matches_expected(resp, delivery)


@pytest.mark.asyncio
async def test_night0_concurrent_out_of_order_4_before_3() -> None:
    data = json.loads(NIGHT0_PATH.read_text(encoding="utf-8"))
    deliveries = data["deliveries"]
    app = create_app(compiler=StubNight0Compiler())
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        # seq 1 and seq 2 sequentially
        for idx in (0, 1):
            resp = await client.post("/decide", json=deliveries[idx]["event"])
            _assert_matches_expected(resp, deliveries[idx])

        # Send seq 4 BEFORE seq 3 concurrently
        d3 = deliveries[2]
        d4 = deliveries[3]
        assert d3["event"]["seq"] == 3 and d4["event"]["seq"] == 4

        task4 = asyncio.create_task(client.post("/decide", json=d4["event"]))
        await asyncio.sleep(0.05)  # ensure seq 4 arrives and buffers before seq 3
        task3 = asyncio.create_task(client.post("/decide", json=d3["event"]))
        r4, r3 = await asyncio.gather(task4, task3)
        _assert_matches_expected(r3, d3)
        _assert_matches_expected(r4, d4)

        # Remaining deliveries (seq 5, 6, 7)
        for idx in (4, 5, 6):
            resp = await client.post("/decide", json=deliveries[idx]["event"])
            _assert_matches_expected(resp, deliveries[idx])
