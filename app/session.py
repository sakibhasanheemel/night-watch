from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable

from app.validation import (
    ValidationError,
    canonical_json,
    validate_session_accounts,
)

# Type for the async processor callback:
# (session_state, event_payload, precompiled_ruleset_or_none) -> (status_code, response_body)
EventProcessor = Callable[
    ["Session", dict[str, Any], Any], Awaitable[tuple[int, dict[str, Any]]]
]
RulesetCompilerFn = Callable[[dict[str, Any]], Awaitable[Any]]


@dataclass
class BufferedEvent:
    seq: int
    canonical: str
    payload: dict[str, Any]
    arrival_time: float
    future: asyncio.Future[tuple[int, dict[str, Any]]]
    compile_task: asyncio.Task[Any] | None = None


@dataclass
class OpenHold:
    seq: int
    account_id: str
    amount: int
    rail: str | None
    counterparty_account_id: str | None
    resolved: bool = False


class Session:
    """Isolated per-session sequencer, idempotency cache, and ledger state.

    All event execution happens inside a session-owned background asyncio.Task,
    never inside an HTTP request handler coroutine, so client disconnects or
    cancellations can never stall or corrupt the sequencer.
    """

    def __init__(
        self,
        session_id: str,
        processor: EventProcessor,
        compiler_fn: RulesetCompilerFn | None = None,
    ) -> None:
        self.session_id = session_id
        self._processor = processor
        self._compiler_fn = compiler_fn

        self.lock = asyncio.Lock()
        self.wakeup = asyncio.Event()

        # Sequencer & idempotency state
        self.next_seq: int = 1
        self.gap_timeout_ms: int = 1500
        self.known_accounts: frozenset[str] = frozenset()
        self.started: bool = False

        # seq -> (canonical_json, status_code, body)
        self.processed: dict[int, tuple[str, int, dict[str, Any]]] = {}
        # seqs skipped by gap timeout
        self.skipped: set[int] = set()
        # seq currently executing -> (canonical_json, future)
        self.in_flight: dict[int, tuple[str, asyncio.Future[tuple[int, dict[str, Any]]]]] = {}
        # seqs waiting for earlier seqs
        self.buffered: dict[int, BufferedEvent] = {}

        # Bank ledger & rule engine state (populated on SESSION_START)
        self.balances: dict[str, int] = {}
        self.account_customer: dict[str, str] = {}
        self.frozen_accounts: set[str] = set()
        self.hold_capacity_per_hour: int = 0
        # (date, dhaka_hour) -> count of final HOLDs used
        self.holds_used: dict[tuple[Any, int], int] = {}
        # seq -> OpenHold
        self.open_holds: dict[int, OpenHold] = {}
        # seq -> processed event dict (for ANALYST_VERDICT lookups)
        self.processed_events: dict[int, dict[str, Any]] = {}
        # counterparty.account_id confirmed as fraud via FRAUD verdict on TRANSFER
        self.confirmed_fraud_payees: set[str] = set()
        # Chronological history of all valid processed non-duplicate events
        self.history: list[dict[str, Any]] = []
        # Live compiled ruleset
        self.ruleset: Any = None

        self._closed = False
        self._processor_task: asyncio.Task[None] | None = None

    def init_from_config(self, config: dict[str, Any]) -> None:
        self.gap_timeout_ms = config["gap_timeout_ms"]
        self.hold_capacity_per_hour = config["hold_capacity_per_hour"]
        accounts = config["accounts"]
        self.known_accounts = frozenset(acc["account_id"] for acc in accounts)
        self.balances = {acc["account_id"]: acc["balance"] for acc in accounts}
        self.account_customer = {
            acc["account_id"]: acc["customer_id"] for acc in accounts
        }
        self.started = True

    def _ensure_processor_running(self) -> None:
        if self._processor_task is None or self._processor_task.done():
            self._processor_task = asyncio.create_task(
                self._run_loop(), name=f"session-{self.session_id}"
            )

    async def submit(self, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        """Submit a validated event to this session and await its result."""
        seq: int = payload["seq"]
        canon = canonical_json(payload)
        loop = asyncio.get_running_loop()

        future: asyncio.Future[tuple[int, dict[str, Any]]] | None = None

        async with self.lock:
            # 1. Check already processed (idempotency)
            if seq in self.processed:
                stored_canon, stored_status, stored_body = self.processed[seq]
                if stored_canon == canon:
                    return stored_status, stored_body
                return 409, {"error": "PAYLOAD_MISMATCH"}

            # 2. Check skipped (stale seq)
            if seq in self.skipped or seq < self.next_seq:
                return 409, {"error": "STALE_SEQ"}

            # 3. Check currently in-flight
            if seq in self.in_flight:
                stored_canon, existing_future = self.in_flight[seq]
                if stored_canon == canon:
                    future = existing_future
                else:
                    return 409, {"error": "PAYLOAD_MISMATCH"}

            # 4. Check already buffered
            elif seq in self.buffered:
                item = self.buffered[seq]
                if item.canonical == canon:
                    future = item.future
                else:
                    return 409, {"error": "PAYLOAD_MISMATCH"}

            else:
                # 5. New valid event: check account membership before buffering
                if payload["type"] != "SESSION_START":
                    if not self.started:
                        raise ValidationError(400, "UNKNOWN_SESSION")
                    validate_session_accounts(payload, self.known_accounts)

                future = loop.create_future()
                compile_task: asyncio.Task[Any] | None = None
                if self._compiler_fn is not None:
                    if payload["type"] == "RULES_UPDATE":
                        compile_task = asyncio.create_task(
                            self._compiler_fn(payload["rules"])
                        )
                    elif payload["type"] == "SESSION_START":
                        compile_task = asyncio.create_task(
                            self._compiler_fn(payload["config"]["rules"])
                        )

                self.buffered[seq] = BufferedEvent(
                    seq=seq,
                    canonical=canon,
                    payload=payload,
                    arrival_time=loop.time(),
                    future=future,
                    compile_task=compile_task,
                )
                self._ensure_processor_running()
                self.wakeup.set()

        assert future is not None
        # Shield so a client disconnect never cancels the session-owned future
        return await asyncio.shield(future)

    async def _run_loop(self) -> None:
        loop = asyncio.get_running_loop()
        while not self._closed:
            item: BufferedEvent | None = None
            wait_seconds: float | None = None

            async with self.lock:
                self.wakeup.clear()

                if self.next_seq in self.buffered:
                    item = self.buffered.pop(self.next_seq)
                    self.in_flight[item.seq] = (item.canonical, item.future)
                elif self.buffered:
                    oldest_arrival = min(
                        ev.arrival_time for ev in self.buffered.values()
                    )
                    deadline = oldest_arrival + (self.gap_timeout_ms / 1000.0)
                    now = loop.time()
                    if now >= deadline:
                        lowest_seq = min(self.buffered.keys())
                        for s in range(self.next_seq, lowest_seq):
                            self.skipped.add(s)
                        self.next_seq = lowest_seq
                        item = self.buffered.pop(self.next_seq)
                        self.in_flight[item.seq] = (item.canonical, item.future)
                    else:
                        wait_seconds = deadline - now
                else:
                    wait_seconds = None

            if item is not None:
                try:
                    precompiled = None
                    if item.compile_task is not None:
                        try:
                            precompiled = await item.compile_task
                        except Exception as exc:
                            precompiled = exc

                    status, body = await self._processor(
                        self, item.payload, precompiled
                    )
                except Exception:
                    # Fallback safety net: never leave a future hanging or return 500
                    status, body = 422, {"error": "COMPILATION_FAILED"}

                async with self.lock:
                    self.in_flight.pop(item.seq, None)
                    self.processed[item.seq] = (item.canonical, status, body)
                    if item.seq == self.next_seq:
                        self.next_seq += 1
                    if not item.future.done():
                        item.future.set_result((status, body))
                continue

            # Wait for new arrival or gap timeout
            if wait_seconds is None:
                await self.wakeup.wait()
            else:
                try:
                    await asyncio.wait_for(self.wakeup.wait(), timeout=wait_seconds)
                except asyncio.TimeoutError:
                    pass


class SessionManager:
    """Registry of isolated sessions keyed by session_id."""

    def __init__(
        self,
        processor: EventProcessor,
        compiler_fn: RulesetCompilerFn | None = None,
    ) -> None:
        self._processor = processor
        self._compiler_fn = compiler_fn
        self._sessions: dict[str, Session] = {}

    def get_or_create_for_event(self, payload: dict[str, Any]) -> Session:
        session_id = payload["session_id"]
        ev_type = payload["type"]
        session = self._sessions.get(session_id)
        if session is None:
            if ev_type != "SESSION_START":
                raise ValidationError(400, "UNKNOWN_SESSION")
            session = Session(
                session_id=session_id,
                processor=self._processor,
                compiler_fn=self._compiler_fn,
            )
            self._sessions[session_id] = session
        return session

    def get_session(self, session_id: str) -> Session | None:
        return self._sessions.get(session_id)
