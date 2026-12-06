"""Fail-closed recovery of broker orders journaled before submission."""

from __future__ import annotations

from decimal import ROUND_DOWN, Decimal, InvalidOperation
from datetime import datetime

from turtlequant.clob_execution import ExecutionClient, FeeSchedule, OrderSide, confirmed_fill
from turtlequant.order_intents import OrderIntent, OrderIntentLedger
from turtlequant.position_manager import PositionManager, make_position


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


def reconcile_intent(intent: OrderIntent, executor: ExecutionClient, positions: PositionManager) -> None:
    """Apply one terminal broker fill, or raise without changing local state."""
    if not intent.order_id:
        raise ReconciliationError(f"intent {intent.id} has no broker order id")
    try:
        fill = confirmed_fill(executor.get_order(intent.order_id), OrderSide(intent.side), intent.requested)
    except (RuntimeError, ValueError) as exc:
        raise ReconciliationError(f"intent {intent.id} is ambiguous: {exc}") from exc
    meta = intent.metadata or {}
    existing = positions.get_position(intent.market_id)
    condition_id = str(meta.get("condition_id") or (existing.condition_id if existing else ""))
    schedule = executor.get_market_fee(condition_id, intent.token_id) if condition_id else None
    if intent.side == OrderSide.BUY.value:
        fee_usd = _actual_taker_fee(executor, intent, schedule)
        required = ("question", "asset", "strike", "expiry_iso", "option_type", "model_prob")
        if existing is not None:
            if (
                existing.fill_confirmed and existing.token_id == intent.token_id
                and abs(existing.token_size - fill.filled_shares) <= 1e-6
                and abs(existing.size_usd - fill.filled_usd) <= 1e-6
            ):
                positions.confirm_fill(intent.market_id, fill.avg_price, fee_usd=fee_usd)
                return  # Crash after state save but before journal acknowledgement.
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
    else:
        fee_usd = _actual_taker_fee(executor, intent, schedule)
        if not positions.has_position(intent.market_id):
            raise ReconciliationError(f"intent {intent.id} SELL has no local position")
        positions.close_position(intent.market_id, fill.avg_price, reason="broker_recovery", filled_shares=fill.filled_shares, exit_fee_usd=fee_usd)


def reconcile_outstanding(ledger: OrderIntentLedger, executor: ExecutionClient, positions: PositionManager) -> None:
    """Reconcile all journaled broker actions. Any ambiguity blocks startup."""
    for intent in ledger.outstanding():
        reconcile_intent(intent, executor, positions)
        ledger.reconcile(intent.id)
