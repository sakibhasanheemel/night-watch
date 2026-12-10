from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any, Callable

from app.validation import MONEY_OUT_TYPES

# Exact 36 event.* keywords from Rule Language §2 (pages 10-11).
EVENT_FIELD_KEYWORDS: frozenset[str] = frozenset(
    {
        "event.type",
        "event.amount",
        "event.account_id",
        "event.customer.id",
        "event.customer.segment",
        "event.customer.age_band",
        "event.customer.account_age_days",
        "event.customer.last_active_days",
        "event.customer.avg_monthly_out",
        "event.customer.home_geo",
        "event.geo",
        "event.device_id",
        "event.rail",
        "event.memo",
        "event.counterparty.account_id",
        "event.counterparty.bank",
        "event.counterparty.name",
        "event.counterparty.first_seen",
        "event.agent_id",
        "event.card_id",
        "event.merchant.id",
        "event.merchant.category",
        "event.merchant.country",
        "event.entry_mode",
        "event.biller_category",
        "event.source",
        "event.source_country",
        "event.success",
        "event.old_device_id",
        "event.new_device_id",
        "event.method",
        "event.beneficiary.account_id",
        "event.beneficiary.bank",
        "event.beneficiary.name",
        "event.ref_seq",
        "event.verdict",
    }
)

# Exact 8 built-in facts from Rule Language §1.5 & §2 (page 11).
BUILTIN_FACT_KEYWORDS: frozenset[str] = frozenset(
    {
        "account.balance",
        "txn.hour",
        "txn.geo_is_home",
        "txn.amount_pct_of_monthly_avg",
        "counterparty.is_new",
        "counterparty.first_seen_days",
        "counterparty.confirmed_fraud",
        "counterparty.mins_since_beneficiary_add",
    }
)

OUTGOING_TYPES: frozenset[str] = frozenset(
    {"TRANSFER", "MFS_CASHOUT", "CARD_TXN", "BILL_PAY"}
)


def _get_path(obj: dict[str, Any], path: tuple[str, ...]) -> Any:
    cur: Any = obj
    for part in path:
        if not isinstance(cur, dict) or part not in cur:
            return None
        cur = cur[part]
        if cur is None:
            return None
    return cur


def _is_int(v: Any) -> bool:
    return type(v) is int


@dataclass(frozen=True)
class FeatureSpec:
    event_types: frozenset[str]
    key_path: tuple[str, ...]
    window_mins: int | None
    agg: str  # "count", "sum", "max", "distinct", "latest_field", "mins_since"
    field_path: tuple[str, ...] | None = None
    event_filter: Callable[[dict[str, Any]], bool] | None = None
    include_current: bool = False
    empty_value: Any = 0


def _filter_success_false(ev: dict[str, Any]) -> bool:
    return ev.get("success") is False


def _filter_success_true(ev: dict[str, Any]) -> bool:
    return ev.get("success") is True


def _filter_amount_gte_10000(ev: dict[str, Any]) -> bool:
    amt = ev.get("amount")
    return type(amt) is int and amt >= 10000


def _filter_amount_lte_100(ev: dict[str, Any]) -> bool:
    amt = ev.get("amount")
    return type(amt) is int and amt <= 100


def _filter_cp_first_seen_missing(ev: dict[str, Any]) -> bool:
    cp = ev.get("counterparty")
    if not isinstance(cp, dict):
        return True
    return cp.get("first_seen") is None


def _build_feature_table() -> dict[str, FeatureSpec]:
    table: dict[str, FeatureSpec] = {
        "f.agents_90m": FeatureSpec(
            event_types=frozenset({"MFS_CASHOUT"}),
            key_path=("account_id",),
            window_mins=90,
            agg="distinct",
            field_path=("agent_id",),
            include_current=True,
            empty_value=0,
        ),
        "f.bills_20m": FeatureSpec(
            event_types=frozenset({"BILL_PAY"}),
            key_path=("account_id",),
            window_mins=20,
            agg="count",
            include_current=False,
            empty_value=0,
        ),
        "f.card_30m": FeatureSpec(
            event_types=frozenset({"CARD_TXN"}),
            key_path=("card_id",),
            window_mins=30,
            agg="count",
            include_current=False,
            empty_value=0,
        ),
        "f.card_cnt_5m": FeatureSpec(
            event_types=frozenset({"CARD_TXN"}),
            key_path=("card_id",),
            window_mins=5,
            agg="count",
            include_current=False,
            empty_value=0,
        ),
        "f.card_count_10m": FeatureSpec(
            event_types=frozenset({"CARD_TXN"}),
            key_path=("card_id",),
            window_mins=10,
            agg="count",
            include_current=False,
            empty_value=0,
        ),
        "f.card_max_120m": FeatureSpec(
            event_types=frozenset({"CARD_TXN"}),
            key_path=("card_id",),
            window_mins=120,
            agg="max",
            field_path=("amount",),
            include_current=True,
            empty_value=None,
        ),
        "f.card_max_30m": FeatureSpec(
            event_types=frozenset({"CARD_TXN"}),
            key_path=("card_id",),
            window_mins=30,
            agg="max",
            field_path=("amount",),
            include_current=False,
            empty_value=None,
        ),
        "f.card_txn_15m": FeatureSpec(
            event_types=frozenset({"CARD_TXN"}),
            key_path=("card_id",),
            window_mins=15,
            agg="count",
            include_current=False,
            empty_value=0,
        ),
        "f.cash_count_60m": FeatureSpec(
            event_types=frozenset({"MFS_CASHOUT"}),
            key_path=("customer", "id"),
            window_mins=60,
            agg="count",
            include_current=False,
            empty_value=0,
        ),
        "f.cash_max_45m": FeatureSpec(
            event_types=frozenset({"MFS_CASHOUT"}),
            key_path=("account_id",),
            window_mins=45,
            agg="max",
            field_path=("amount",),
            include_current=False,
            empty_value=None,
        ),
        "f.cashouts_10m": FeatureSpec(
            event_types=frozenset({"MFS_CASHOUT"}),
            key_path=("account_id",),
            window_mins=10,
            agg="count",
            include_current=False,
            empty_value=0,
        ),
        "f.cp_senders_30m": FeatureSpec(
            event_types=frozenset({"TRANSFER"}),
            key_path=("counterparty", "account_id"),
            window_mins=30,
            agg="distinct",
            field_path=("account_id",),
            include_current=True,
            empty_value=0,
        ),
        "f.cust_amt_60m": FeatureSpec(
            event_types=frozenset({"TRANSFER", "LOGIN"}),
            key_path=("customer", "id"),
            window_mins=60,
            agg="sum",
            field_path=("amount",),
            include_current=False,
            empty_value=0,
        ),
        "f.dev_big_60m": FeatureSpec(
            event_types=frozenset({"TRANSFER", "MFS_CASHOUT"}),
            key_path=("device_id",),
            window_mins=60,
            agg="count",
            event_filter=_filter_amount_gte_10000,
            include_current=False,
            empty_value=0,
        ),
        "f.dev_fail_30m": FeatureSpec(
            event_types=frozenset({"LOGIN"}),
            key_path=("device_id",),
            window_mins=30,
            agg="count",
            event_filter=_filter_success_false,
            include_current=False,
            empty_value=0,
        ),
        "f.dev_people_60m": FeatureSpec(
            event_types=frozenset({"LOGIN", "TRANSFER"}),
            key_path=("device_id",),
            window_mins=60,
            agg="distinct",
            field_path=("customer", "id"),
            include_current=False,
            empty_value=0,
        ),
        "f.devices_60m": FeatureSpec(
            event_types=frozenset({"LOGIN"}),
            key_path=("customer", "id"),
            window_mins=60,
            agg="distinct",
            field_path=("device_id",),
            include_current=False,
            empty_value=0,
        ),
        "f.failed_25m": FeatureSpec(
            event_types=frozenset({"LOGIN"}),
            key_path=("customer", "id"),
            window_mins=25,
            agg="count",
            event_filter=_filter_success_false,
            include_current=False,
            empty_value=0,
        ),
        "f.last_memo": FeatureSpec(
            event_types=frozenset({"TRANSFER"}),
            key_path=("account_id",),
            window_mins=None,
            agg="latest_field",
            field_path=("memo",),
            include_current=False,
            empty_value=None,
        ),
        "f.last_out_memo": FeatureSpec(
            event_types=frozenset({"TRANSFER", "MFS_CASHOUT"}),
            key_path=("account_id",),
            window_mins=None,
            agg="latest_field",
            field_path=("memo",),
            include_current=False,
            empty_value=None,
        ),
        "f.last_reset_method": FeatureSpec(
            event_types=frozenset({"PASSWORD_RESET"}),
            key_path=("customer", "id"),
            window_mins=None,
            agg="latest_field",
            field_path=("method",),
            include_current=False,
            empty_value=None,
        ),
        "f.mins_since_device_change": FeatureSpec(
            event_types=frozenset({"DEVICE_CHANGE"}),
            key_path=("customer", "id"),
            window_mins=None,
            agg="mins_since",
            include_current=False,
            empty_value=None,
        ),
        "f.mins_since_fail": FeatureSpec(
            event_types=frozenset({"LOGIN"}),
            key_path=("customer", "id"),
            window_mins=None,
            agg="mins_since",
            event_filter=_filter_success_false,
            include_current=False,
            empty_value=None,
        ),
        "f.mins_since_login": FeatureSpec(
            event_types=frozenset({"LOGIN"}),
            key_path=("customer", "id"),
            window_mins=None,
            agg="mins_since",
            event_filter=_filter_success_true,
            include_current=False,
            empty_value=None,
        ),
        "f.mins_since_out": FeatureSpec(
            event_types=OUTGOING_TYPES,
            key_path=("account_id",),
            window_mins=None,
            agg="mins_since",
            include_current=False,
            empty_value=None,
        ),
        "f.mins_since_reset": FeatureSpec(
            event_types=frozenset({"PASSWORD_RESET"}),
            key_path=("customer", "id"),
            window_mins=None,
            agg="mins_since",
            include_current=False,
            empty_value=None,
        ),
        "f.mins_since_sim_swap": FeatureSpec(
            event_types=frozenset({"SIM_SWAP"}),
            key_path=("customer", "id"),
            window_mins=None,
            agg="mins_since",
            include_current=False,
            empty_value=None,
        ),
        "f.new_device": FeatureSpec(
            event_types=frozenset({"DEVICE_CHANGE"}),
            key_path=("customer", "id"),
            window_mins=None,
            agg="latest_field",
            field_path=("new_device_id",),
            include_current=False,
            empty_value=None,
        ),
        "f.out_cnt_60m": FeatureSpec(
            event_types=OUTGOING_TYPES,
            key_path=("account_id",),
            window_mins=60,
            agg="count",
            include_current=False,
            empty_value=0,
        ),
        "f.out_new_sum_90m": FeatureSpec(
            event_types=frozenset({"TRANSFER"}),
            key_path=("account_id",),
            window_mins=90,
            agg="sum",
            field_path=("amount",),
            event_filter=_filter_cp_first_seen_missing,
            include_current=False,
            empty_value=0,
        ),
        "f.out_sum_30m_inc": FeatureSpec(
            event_types=OUTGOING_TYPES,
            key_path=("account_id",),
            window_mins=30,
            agg="sum",
            field_path=("amount",),
            include_current=True,
            empty_value=0,
        ),
        "f.payers_60m": FeatureSpec(
            event_types=frozenset({"TRANSFER"}),
            key_path=("counterparty", "account_id"),
            window_mins=60,
            agg="distinct",
            field_path=("account_id",),
            include_current=False,
            empty_value=0,
        ),
        "f.senders_15m": FeatureSpec(
            event_types=frozenset({"TRANSFER"}),
            key_path=("counterparty", "account_id"),
            window_mins=15,
            agg="distinct",
            field_path=("account_id",),
            include_current=True,
            empty_value=0,
        ),
        "f.senders_to_cp_60m": FeatureSpec(
            event_types=frozenset({"TRANSFER"}),
            key_path=("counterparty", "account_id"),
            window_mins=60,
            agg="distinct",
            field_path=("account_id",),
            include_current=True,
            empty_value=0,
        ),
        "f.small_card_10m": FeatureSpec(
            event_types=frozenset({"CARD_TXN"}),
            key_path=("card_id",),
            window_mins=10,
            agg="count",
            event_filter=_filter_amount_lte_100,
            include_current=False,
            empty_value=0,
        ),
        "f.tr_max_60m": FeatureSpec(
            event_types=frozenset({"TRANSFER"}),
            key_path=("account_id",),
            window_mins=60,
            agg="max",
            field_path=("amount",),
            include_current=False,
            empty_value=None,
        ),
    }

    # Parameterized families from Rule Language §2:
    # f.failed_logins_{N}m for N in (20, 30, 45, 60)
    for n in (20, 30, 45, 60):
        table[f"f.failed_logins_{n}m"] = FeatureSpec(
            event_types=frozenset({"LOGIN"}),
            key_path=("customer", "id"),
            window_mins=n,
            agg="count",
            event_filter=_filter_success_false,
            include_current=False,
            empty_value=0,
        )

    # f.out_count_{N}m for N in (10, 15, 20, 25, 30)
    for n in (10, 15, 20, 25, 30):
        table[f"f.out_count_{n}m"] = FeatureSpec(
            event_types=OUTGOING_TYPES,
            key_path=("account_id",),
            window_mins=n,
            agg="count",
            include_current=False,
            empty_value=0,
        )

    # f.out_sum_{N}m for N in (15, 30, 60, 90)
    for n in (15, 30, 60, 90):
        table[f"f.out_sum_{n}m"] = FeatureSpec(
            event_types=OUTGOING_TYPES,
            key_path=("account_id",),
            window_mins=n,
            agg="sum",
            field_path=("amount",),
            include_current=False,
            empty_value=0,
        )

    return table


FEATURE_SPECS: dict[str, FeatureSpec] = _build_feature_table()
FEATURE_KEYWORDS: frozenset[str] = frozenset(FEATURE_SPECS.keys())
ALL_KNOWN_KEYWORDS: frozenset[str] = (
    EVENT_FIELD_KEYWORDS | BUILTIN_FACT_KEYWORDS | FEATURE_KEYWORDS
)
REPORTABLE_FACT_KEYWORDS: frozenset[str] = BUILTIN_FACT_KEYWORDS | FEATURE_KEYWORDS


def compute_event_field(keyword: str, event: dict[str, Any]) -> Any:
    if keyword not in EVENT_FIELD_KEYWORDS:
        return None
    parts = tuple(keyword.split(".")[1:])
    return _get_path(event, parts)


def compute_builtin_fact(keyword: str, event: dict[str, Any], session: Any) -> Any:
    ev_type: str = event["type"]

    if keyword == "account.balance":
        if ev_type not in MONEY_OUT_TYPES:
            return None
        return session.balances[event["account_id"]]

    if keyword == "txn.hour":
        if ev_type not in MONEY_OUT_TYPES:
            return None
        return datetime.fromisoformat(event["ts"]).hour

    if keyword == "txn.geo_is_home":
        if ev_type not in MONEY_OUT_TYPES:
            return None
        geo = event.get("geo")
        if geo is None:
            return None
        return geo == event["customer"]["home_geo"]

    if keyword == "txn.amount_pct_of_monthly_avg":
        if ev_type not in MONEY_OUT_TYPES:
            return None
        amt = event["amount"]
        avg = event["customer"]["avg_monthly_out"]
        return (amt * 100) // max(1, avg)

    if keyword == "counterparty.is_new":
        if ev_type != "TRANSFER":
            return None
        return event["counterparty"]["first_seen"] is None

    if keyword == "counterparty.first_seen_days":
        if ev_type != "TRANSFER":
            return None
        fs = event["counterparty"]["first_seen"]
        if fs is None:
            return None
        ev_date = datetime.fromisoformat(event["ts"]).date()
        return (ev_date - date.fromisoformat(fs)).days

    if keyword == "counterparty.confirmed_fraud":
        if ev_type != "TRANSFER":
            return None
        return event["counterparty"]["account_id"] in session.confirmed_fraud_payees

    if keyword == "counterparty.mins_since_beneficiary_add":
        if ev_type != "TRANSFER":
            return None
        cust_id = event["customer"]["id"]
        payee_id = event["counterparty"]["account_id"]
        cur_ts = datetime.fromisoformat(event["ts"])
        for past in reversed(session.history):
            if past["type"] != "BENEFICIARY_ADD":
                continue
            if past["customer"]["id"] != cust_id:
                continue
            if past["beneficiary"]["account_id"] == payee_id:
                past_ts = datetime.fromisoformat(past["ts"])
                return int((cur_ts - past_ts).total_seconds() // 60)
        return None

    return None


def compute_feature(keyword: str, event: dict[str, Any], session: Any) -> Any:
    spec = FEATURE_SPECS.get(keyword)
    if spec is None:
        return None

    cur_key = _get_path(event, spec.key_path)
    if cur_key is None:
        return None

    cur_ts = datetime.fromisoformat(event["ts"])

    if spec.agg == "latest_field":
        assert spec.field_path is not None
        for past in reversed(session.history):
            if past["type"] not in spec.event_types:
                continue
            if _get_path(past, spec.key_path) != cur_key:
                continue
            if spec.event_filter is not None and not spec.event_filter(past):
                continue
            return _get_path(past, spec.field_path)
        return spec.empty_value

    if spec.agg == "mins_since":
        for past in reversed(session.history):
            if past["type"] not in spec.event_types:
                continue
            if _get_path(past, spec.key_path) != cur_key:
                continue
            if spec.event_filter is not None and not spec.event_filter(past):
                continue
            past_ts = datetime.fromisoformat(past["ts"])
            return int((cur_ts - past_ts).total_seconds() // 60)
        return spec.empty_value

    # Windowed aggregations: [cur_ts - window_mins, cur_ts], both ends inclusive.
    assert spec.window_mins is not None
    window_start = cur_ts - timedelta(minutes=spec.window_mins)

    qualifying: list[dict[str, Any]] = []
    for past in session.history:
        if past["type"] not in spec.event_types:
            continue
        if _get_path(past, spec.key_path) != cur_key:
            continue
        if spec.event_filter is not None and not spec.event_filter(past):
            continue
        past_ts = datetime.fromisoformat(past["ts"])
        if window_start <= past_ts <= cur_ts:
            qualifying.append(past)

    if spec.include_current:
        if event["type"] in spec.event_types and (
            spec.event_filter is None or spec.event_filter(event)
        ):
            qualifying.append(event)

    if spec.agg == "count":
        return len(qualifying)

    if spec.agg == "sum":
        assert spec.field_path is not None
        total = 0
        for ev in qualifying:
            val = _get_path(ev, spec.field_path)
            if _is_int(val):
                total += val
        return total

    if spec.agg == "max":
        assert spec.field_path is not None
        best: int | None = None
        for ev in qualifying:
            val = _get_path(ev, spec.field_path)
            if _is_int(val):
                if best is None or val > best:
                    best = val
        return best if best is not None else spec.empty_value

    if spec.agg == "distinct":
        assert spec.field_path is not None
        seen: set[tuple[type, Any]] = set()
        for ev in qualifying:
            val = _get_path(ev, spec.field_path)
            if val is not None:
                seen.add((type(val), val))
        return len(seen)

    return None


def compute_fact(keyword: str, event: dict[str, Any], session: Any) -> Any:
    if keyword in EVENT_FIELD_KEYWORDS:
        return compute_event_field(keyword, event)
    if keyword in BUILTIN_FACT_KEYWORDS:
        return compute_builtin_fact(keyword, event, session)
    if keyword in FEATURE_KEYWORDS:
        return compute_feature(keyword, event, session)
    return None
