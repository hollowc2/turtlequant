"""Fail-closed recovery of broker orders journaled before submission.

A recovered fill changes positions and NAV like a normal one, so it also
writes the history events a normal one does (``order``, then ``open`` or
``close`` / ``partial_close``). They are committed to the positions file's
accounting outbox in the same write as the position change: a retry after a
crash finds them there and never applies the fill twice, and
``project_recovery`` copies them into history idempotently. A normal live
fill commits its open/close under the same key, so a crash between that
commit and the journal acknowledgement is not applied again either.
"""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import ROUND_DOWN, Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from turtlequant.clob_execution import ExecutionClient, FeeSchedule, FillEstimate, OrderSide, confirmed_fill
from turtlequant.history import append_history_once
from turtlequant.order_intents import OrderIntent, OrderIntentLedger
from turtlequant.position_manager import PositionManager, StatePersistenceError, make_position


class ReconciliationError(RuntimeError):
    """Broker evidence cannot safely be reflected in local state."""


def _actual_taker_fee(executor: ExecutionClient, intent: OrderIntent, schedule: FeeSchedule | None = None) -> float:
    """Derive the charged fee from confirmed authenticated trade records.

    Prefer the market's published fee schedule (``fd`` rate and exponent, the
    same values the SDK charges with). A trade's ``fee_rate_bps`` may be the
    market's base fee (1000 = 0.10 on crypto markets whose taker rate is
    0.07), so it is only used when the schedule is unavailable.
    """
    raw = executor.get_trades(intent.token_id)
    trades = raw.get("data", []) if isinstance(raw, dict) else raw
    if not isinstance(trades, list):
        raise ReconciliationError(f"intent {intent.id} returned invalid trade history")
    fee = Decimal(0)
    matched = False
    for trade in trades:
        if not isinstance(trade, dict) or trade.get("taker_order_id") != intent.order_id:
            continue
        status = str(trade.get("status", "")).removeprefix("TRADE_STATUS_")
        if status != "CONFIRMED" or trade.get("trader_side") != "TAKER":
            raise ReconciliationError(f"intent {intent.id} has nonterminal trade evidence")
        try:
            # Plain decimal shares ("6.116505") with status "CONFIRMED", as
            # get_trades returned the 2026-12-03 live fills; not base units.
            shares = Decimal(str(trade["size"]))
            price = Decimal(str(trade["price"]))
            if schedule is not None:
                fee += Decimal(str(schedule.fee(float(shares), float(price))))
            else:
                rate = Decimal(str(trade["fee_rate_bps"])) / Decimal("10000")
                fee += shares * rate * price * (1 - price)
        except (InvalidOperation, KeyError, TypeError, ValueError) as exc:
            raise ReconciliationError(f"intent {intent.id} has invalid trade fee evidence") from exc
        matched = True
    if not matched:
        raise ReconciliationError(f"intent {intent.id} has no confirmed taker trade")
    return float(fee.quantize(Decimal("0.00001"), rounding=ROUND_DOWN))


def intent_event_id(intent_id: int, order_id: str, kind: str) -> str:
    """Outbox key of a live fill's event: unique per intent, broker order and event kind.

    The trader commits a normal fill's open/close under the "fill" key too, so
    recovery after a crash sees that the fill was already applied.
    """
    return f"intent:{intent_id}:{order_id}:{kind}"


def recovery_event_id(intent: OrderIntent, kind: str) -> str:
    return intent_event_id(intent.id, intent.order_id, kind)


def reconcile_intent(
    intent: OrderIntent, executor: ExecutionClient, positions: PositionManager
) -> tuple[list[dict[str, Any]], bool]:
    """Apply one terminal broker fill, or raise without changing local state.

    Returns the fill's history events and whether this call applied them;
    False means an earlier attempt already committed them to the outbox.
    """
    if not intent.order_id:
        raise ReconciliationError(f"intent {intent.id} has no broker order id")
    fill_key = recovery_event_id(intent, "fill")
    if fill_key in positions.accounting_events:
        return _recovery_events(intent, positions), False
    try:
        raw = executor.get_order(intent.order_id)
        fill = confirmed_fill(raw, OrderSide(intent.side), intent.requested)
    except (RuntimeError, ValueError) as exc:
        raise ReconciliationError(f"intent {intent.id} is ambiguous: {exc}") from exc
    meta = intent.metadata or {}
    existing = positions.get_position(intent.market_id)
    condition_id = str(meta.get("condition_id") or (existing.condition_id if existing else ""))
    schedule = executor.get_market_fee(condition_id, intent.token_id) if condition_id else None
    fee_usd = _actual_taker_fee(executor, intent, schedule)
    now = datetime.now(UTC).isoformat()
    with positions.atomic():
        if intent.side == OrderSide.BUY.value:
            events = _recover_buy(intent, fill, fee_usd, existing, meta, positions, raw, now)
        else:
            events = _recover_sell(intent, fill, fee_usd, positions, raw, now)
        for event in events:
            positions.accounting_events[event["event_id"]] = event
    return events, True


def _recover_buy(
    intent: OrderIntent, fill: FillEstimate, fee_usd: float, existing, meta: dict, positions: PositionManager,
    raw: Any, now: str,
) -> list[dict[str, Any]]:
    required = ("question", "asset", "strike", "expiry_iso", "option_type", "model_prob")
    if existing is not None:
        if (
            existing.fill_confirmed and existing.token_id == intent.token_id
            and abs(existing.token_size - fill.filled_shares) <= 1e-6
            and abs(existing.size_usd - fill.filled_usd) <= 1e-6
        ):
            # Crash after the position was saved but before the journal was
            # acknowledged. The bot wrote this order's order event before the
            # position; only the open event is missing.
            positions.confirm_fill(intent.market_id, fill.avg_price, fee_usd=fee_usd)
            return [_open_event(intent, fill, positions, now)]
        raise ReconciliationError(f"intent {intent.id} BUY disagrees with local position")
    if any(key not in meta for key in required):
        raise ReconciliationError(f"intent {intent.id} lacks safe BUY position metadata")
    if meta["option_type"] == "range" and meta.get("upper_strike") is None:
        raise ReconciliationError(f"intent {intent.id} is a range BUY without an upper strike")
    outcome = str(meta.get("outcome", "YES"))
    if outcome not in ("YES", "NO") or (outcome == "NO" and not meta.get("yes_token_id")):
        raise ReconciliationError(f"intent {intent.id} has invalid outcome metadata")
    try:
        position = make_position(
            market_id=intent.market_id, question=str(meta["question"]), asset=str(meta["asset"]),
            strike=float(meta["strike"]), expiry=datetime.fromisoformat(str(meta["expiry_iso"])),
            option_type=str(meta["option_type"]),
            # A NO intent journals the NO token; the YES token comes from metadata.
            yes_token_id=str(meta["yes_token_id"]) if outcome == "NO" else intent.token_id,
            yes_price=fill.avg_price,
            size_usd=fill.filled_usd, model_prob=float(meta["model_prob"]), token_size=fill.filled_shares,
            condition_id=str(meta.get("condition_id", "")),
            outcome=outcome,
            no_token_id=intent.token_id if outcome == "NO" else str(meta.get("no_token_id", "")),
            upper_strike=None if meta.get("upper_strike") is None else float(meta["upper_strike"]),
        )
    except (TypeError, ValueError) as exc:
        raise ReconciliationError(f"intent {intent.id} has invalid BUY position metadata") from exc
    positions.open_position(position)
    positions.confirm_fill(intent.market_id, fill.avg_price, size_usd=fill.filled_usd, token_size=fill.filled_shares, fee_usd=fee_usd)
    return [
        _order_event(intent, fill, fee_usd, position.asset, raw, now),
        _open_event(intent, fill, positions, now),
    ]


def _recover_sell(
    intent: OrderIntent, fill: FillEstimate, fee_usd: float, positions: PositionManager, raw: Any, now: str,
) -> list[dict[str, Any]]:
    pos = positions.get_position(intent.market_id)
    if pos is None:
        raise ReconciliationError(f"intent {intent.id} SELL has no local position")
    held = pos.token_size
    _, pnl = positions.close_position(
        intent.market_id, fill.avg_price, reason="broker_recovery", filled_shares=fill.filled_shares,
        exit_fee_usd=fee_usd,
    )
    remaining = positions.get_position(intent.market_id)
    return [
        _order_event(intent, fill, fee_usd, pos.asset, raw, now),
        {
            "event": "partial_close" if remaining is not None else "close",
            "event_id": recovery_event_id(intent, "fill"),
            "intent_id": intent.id,
            "order_id": intent.order_id,
            "market_id": intent.market_id,
            "asset": pos.asset,
            "strike": pos.strike,
            "outcome": pos.outcome,
            "reason": "broker_recovery",
            "yes_price": fill.avg_price,
            "filled_shares": fill.filled_shares,
            "remaining_shares": remaining.token_size if remaining is not None else max(0.0, held - fill.filled_shares),
            "complete": fill.complete,
            "pnl": pnl,
            "ts": now,
        },
    ]


def _order_event(
    intent: OrderIntent, fill: FillEstimate, fee_usd: float, asset: str, raw: Any, now: str
) -> dict[str, Any]:
    """The broker's confirmed answer, in the shape of ExecutionResult.to_history."""
    buy = intent.side == OrderSide.BUY.value
    return {
        "event": "order",
        "event_id": recovery_event_id(intent, "order"),
        "intent_id": intent.id,
        "market_id": intent.market_id,
        "asset": asset,
        "reason": "broker_recovery",
        "side": intent.side,
        "token_id": intent.token_id,
        "requested_usd": intent.requested if buy else 0.0,
        "requested_shares": 0.0 if buy else intent.requested,
        "filled_usd": fill.filled_usd,
        "filled_shares": fill.filled_shares,
        "avg_fill_price": fill.avg_price,
        "fee_usd": fee_usd,
        "complete": fill.complete,
        "success": True,
        "status": "matched",
        "order_id": intent.order_id,
        "error": "",
        "raw": raw if isinstance(raw, dict) else {"response": str(raw)},
        "sent": True,
        "ts": now,
    }


def _open_event(intent: OrderIntent, fill: FillEstimate, positions: PositionManager, now: str) -> dict[str, Any]:
    pos = positions.get_position(intent.market_id)
    assert pos is not None
    return {
        "event": "open",
        "event_id": recovery_event_id(intent, "fill"),
        "intent_id": intent.id,
        "order_id": intent.order_id,
        "market_id": intent.market_id,
        "question": pos.question[:120],
        "asset": pos.asset,
        "strike": pos.strike,
        "upper_strike": pos.upper_strike,
        "expiry": pos.expiry_iso,
        "option_type": pos.option_type,
        "outcome": pos.outcome,
        "model_prob": pos.model_prob_at_entry,
        "yes_price": fill.avg_price,  # price of the token bought
        "edge": pos.edge_at_entry,
        "size_usd": fill.filled_usd,
        "requested_size_usd": intent.requested,
        "nav": positions.current_nav,
        "filled_shares": fill.filled_shares,
        "complete": fill.complete,
        "reason": "broker_recovery",
        "yes_token_id": pos.yes_token_id,
        "token_id": intent.token_id,
        "fill_confirmed": True,
        "ts": now,
    }


def _recovery_events(intent: OrderIntent, positions: PositionManager) -> list[dict[str, Any]]:
    keys = (recovery_event_id(intent, "order"), recovery_event_id(intent, "fill"))
    return [positions.accounting_events[k] for k in keys if k in positions.accounting_events]


def project_recovery(state_dir: Path, events: list[dict[str, Any]]) -> None:
    """Copy committed recovery events into history; safe to repeat. Needs the writer lock."""
    try:
        append_history_once(state_dir, *events)
    except OSError as exc:
        raise StatePersistenceError(f"history was not persisted: {exc}") from exc


def reconcile_outstanding(
    ledger: OrderIntentLedger, executor: ExecutionClient, positions: PositionManager, state_dir: Path
) -> None:
    """Reconcile all journaled broker actions. Any ambiguity blocks startup."""
    for intent in ledger.outstanding():
        events, _ = reconcile_intent(intent, executor, positions)
        project_recovery(state_dir, events)
        ledger.reconcile(intent.id)
