#!/usr/bin/env python3
"""Smoke-test a live deployed Night Watch HTTPS service against Night 0."""
from __future__ import annotations

import asyncio
import json
import sys
import uuid
from pathlib import Path

import httpx

NIGHT0 = Path(__file__).parent / "tests" / "fixtures" / "Night_Watch_Night_0.json"


async def run_smoke(base_url: str) -> None:
    base = base_url.rstrip("/")
    data = json.loads(NIGHT0.read_text(encoding="utf-8"))
    deliveries = data["deliveries"]

    async with httpx.AsyncClient(timeout=15.0) as client:
        # 1. Health check
        h = await client.get(f"{base}/health")
        assert h.status_code == 200 and h.json() == {"status": "ok"}, f"Health failed: {h.status_code} {h.text}"
        print("[OK] GET /health -> 200 {'status': 'ok'}")

        # 2. Replay Night 0 with a fresh session_id and concurrent OOO (seq 4 before seq 3)
        sid = f"SMOKE-{uuid.uuid4().hex[:8]}"
        patched = []
        for d in deliveries:
            ev = json.loads(json.dumps(d["event"]))
            ev["session_id"] = sid
            patched.append((ev, d))

        for idx in (0, 1):
            ev, exp = patched[idx]
            r = await client.post(f"{base}/decide", json=ev)
            assert r.status_code == exp["status"], f"seq {ev['seq']} status {r.status_code} != {exp['status']}: {r.text}"
            print(f"[OK] seq {ev['seq']} ({ev['type']}) -> {r.status_code}")

        # Concurrent OOO: seq 4 before seq 3
        ev3, exp3 = patched[2]
        ev4, exp4 = patched[3]
        t4 = asyncio.create_task(client.post(f"{base}/decide", json=ev4))
        await asyncio.sleep(0.08)
        t3 = asyncio.create_task(client.post(f"{base}/decide", json=ev3))
        r4, r3 = await asyncio.gather(t4, t3)
        assert r3.status_code == exp3["status"] and r4.status_code == exp4["status"]
        print("[OK] OOO wave [4, 3] -> both 200 ACK")

        for idx in (4, 5, 6):
            ev, exp = patched[idx]
            r = await client.post(f"{base}/decide", json=ev)
            assert r.status_code == exp["status"], f"seq {ev['seq']} failed: {r.status_code} {r.text}"
            body = r.json()
            exp_body = exp["body"]
            for k in ("decision", "reason_codes", "matched_rules", "actions"):
                assert body[k] == exp_body[k], f"seq {ev['seq']} {k}: {body[k]} != {exp_body[k]}"
            if "balance_after" in exp_body:
                assert body["balance_after"] == exp_body["balance_after"]
            if "facts" in exp_body:
                assert body["facts"] == exp_body["facts"], f"facts mismatch: {body['facts']} != {exp_body['facts']}"
            print(f"[OK] seq {ev['seq']} ({ev['type']}) -> {body['decision']} {body['matched_rules']}")

    print("\nALL SMOKE CHECKS PASSED!")


if __name__ == "__main__":
    if len(sys.argv) != 2:
        print("Usage: python3 smoke_test.py https://your-service-url")
        sys.exit(1)
    asyncio.run(run_smoke(sys.argv[1]))
