#!/usr/bin/env python3
"""Receipt-backed accounting repair. Default: plan only; --apply needs the writer lock.

Reads Polygon only. Never signs, submits orders, redeems, or changes approvals.
The positions-file outbox makes a crash between state and history recoverable.
"""

from __future__ import annotations

import argparse
import json
import math
from datetime import UTC, datetime
from pathlib import Path

from turtlequant.history import append_history_once, corrected_history, load_history
from turtlequant.position_manager import PositionManager
from turtlequant.redemption_chain import CTF, POSITION_MANAGER, PUSD, DepositWalletChain, cash_flow, token_flow
from turtlequant.state_lock import StateLock


def receipt_fee(order: dict, evidence: dict) -> float:
    """Require exact held-token flow and measured collateral flow on Polygon."""
    hashes = order.get("raw", {}).get("transactionsHashes") or []
    if not hashes or len(hashes) != len(set(hashes)) or evidence["chain_id"] != 137:
        raise ValueError("missing or duplicate fill receipts / wrong chain")
    shares = round(float(order["filled_shares"]) * 1e6)
    gross = round(float(order["filled_usd"]) * 1e6)
    sign = 1 if order["side"] == "BUY" else -1
    flow = inventory = 0
    for tx in hashes:
        r = evidence["receipts"].get(tx)
        if (not r or r.get("transactionHash", "").lower() != tx.lower()
                or int(r["status"], 16) != 1 or not r.get("confirmed_block_timestamp")):
            raise ValueError("fill receipt is not confirmed and successful")
        flow += cash_flow(r["logs"], evidence["wallet"])
        # Only one of the ledgers may carry the exact order token.
        amounts = [token_flow(r["logs"], order["token_id"], evidence["wallet"], ledger)
                   for ledger in (CTF, POSITION_MANAGER)]
        if sum(a != 0 for a in amounts) != 1:
            raise ValueError("ambiguous outcome-token receipt")
        inventory += sum(amounts)
    if inventory != sign * shares:
        raise ValueError("receipt token flow disagrees with filled shares")
    fee_base = -sign * gross - flow
    if fee_base < 0 or fee_base > gross:
        raise ValueError("receipt collateral flow disagrees with fill")
    return fee_base / 1e6


def plan_repair(state: dict, events: list[dict], evidence: dict, since: str) -> dict:
    """Recompute realized slices and remaining entry fees, checking wallet cash."""
    normalized = corrected_history(events)
    holdings: dict[str, dict] = {}
    pending: dict[tuple[str, str], dict] = {}
    corrections = []
    now = datetime.now(UTC).isoformat()
    for e in normalized:
        if e.get("ts", "") < since:
            continue
        market, kind = str(e.get("market_id", "")), e.get("event")
        if kind == "order" and e.get("success") and e.get("filled_shares", 0) > 0:
            fee = receipt_fee(e, evidence)
            pending[(market, e["side"])] = {"fee": fee, "order": e}
        elif kind == "open":
            if market in holdings:
                raise ValueError("multiple unmatched entries for one market")
            fill = pending.pop((market, "BUY"))
            order = fill["order"]
            if not math.isclose(float(e["size_usd"]), float(order["filled_usd"]), abs_tol=1e-9):
                raise ValueError("entry cost disagrees with order")
            holdings[market] = {"shares": float(order["filled_shares"]),
                                "cost": float(order["filled_usd"]), "fee": fill["fee"], "exit_fees": 0.0}
        elif kind in ("close", "partial_close"):
            h = holdings[market]
            fill = pending.pop((market, "SELL"))
            order = fill["order"]
            sold = float(e["filled_shares"])
            if not math.isclose(sold, float(order["filled_shares"]), abs_tol=1e-9) or sold > h["shares"]:
                raise ValueError("exit shares disagree with order / held inventory")
            ratio = sold / h["shares"]
            pnl = float(order["filled_usd"]) - fill["fee"] - (h["cost"] + h["fee"]) * ratio
            original = float(e["pnl"])
            if not math.isclose(pnl, original, rel_tol=0, abs_tol=1e-9):
                corrections.append({"event": "pnl_adjustment", "event_id": "fill-fee:" + order["order_id"],
                                    "market_id": market, "target_ts": e["ts"], "ts": now,
                                    "original_pnl_usd": original, "corrected_pnl_usd": pnl,
                                    "pnl_delta_usd": pnl - original,
                                    "reason": "replace fallback fees with confirmed receipt cash fees",
                                    "tx_hashes": order["raw"]["transactionsHashes"], "proof_kind": "receipt"})
            h["shares"] -= sold
            h["cost"] *= 1 - ratio
            h["fee"] *= 1 - ratio
            h["exit_fees"] += fill["fee"]
            if kind == "close":
                holdings.pop(market)
    if pending:
        raise ValueError("a confirmed order has no accounting event")
    positions = {str(p["market_id"]): p for p in state["positions"]}
    if set(holdings) != set(positions):
        raise ValueError("repair interval does not cover exactly the current holdings")
    basis = []
    for market, h in holdings.items():
        p = positions[market]
        if (not math.isclose(h["shares"], float(p["token_size"]), abs_tol=1e-9)
                or not math.isclose(h["cost"], float(p["size_usd"]), abs_tol=1e-9)
                or round(h["shares"] * 1e6) != evidence["token_balances_base"][market]):
            raise ValueError("held cost/shares disagree with history or chain")
        if (p.get("entry_fee_usd") is None or not math.isclose(p["entry_fee_usd"], h["fee"], abs_tol=1e-12)
                or not math.isclose(p.get("realized_exit_fees_usd", 0), h["exit_fees"], abs_tol=1e-12)):
            basis.append({"event": "entry_fee_reconciliation", "event_id": "entry-fee:" + market + ":" + p["opened_at"],
                          "ts": now, "market_id": market, "entry_fee_usd": h["fee"],
                          "original_entry_fee_usd": p.get("entry_fee_usd"),
                          "realized_exit_fees_usd": h["exit_fees"], "proof_kind": "receipt"})
    delta = sum(e["pnl_delta_usd"] for e in corrections)
    nav = float(state["nav"]) + delta
    expected_cash = nav - sum(h["cost"] + h["fee"] for h in holdings.values())
    cash = evidence["cash_base"] / 1e6
    if not math.isclose(expected_cash, cash, rel_tol=0, abs_tol=2e-6):
        raise ValueError(f"unexplained cash difference: {expected_cash - cash:+.9f}")
    return {"events": corrections + basis, "nav_delta": delta, "nav": nav,
            "total_pnl": float(state["total_pnl"]) + delta, "wallet_cash": cash,
            "remaining_entry_fees": sum(h["fee"] for h in holdings.values()),
            "cash_difference": expected_cash - cash, "evidence_block": evidence["block"]}


def collect_evidence(state_dir: Path, since: str) -> dict:
    chain = DepositWalletChain(state_dir)
    events = load_history(state_dir)
    state = json.loads((state_dir / "turtlequant-positions.json").read_text())
    orders = [e for e in events if e.get("event") == "order" and e.get("success") and e.get("ts", "") >= since]
    hashes = {tx for e in orders for tx in e.get("raw", {}).get("transactionsHashes", [])}
    receipts = {tx: chain.receipt(tx) for tx in hashes}
    block = hex(int(chain.rpc("eth_blockNumber", []), 16) - chain.confirmations)
    balances = {}
    for p in state["positions"]:
        token = p["yes_token_id"] if p.get("outcome", "YES") == "YES" else p["no_token_id"]
        # Read both ledgers rather than assume the protocol from a market id.
        balances[str(p["market_id"])] = sum(chain.call(ledger, "balanceOf(address,uint256)",
            ("address", "uint256"), (chain.wallet, int(token)), block=block) for ledger in (CTF, POSITION_MANAGER))
    return {"wallet": chain.wallet, "chain_id": int(chain.rpc("eth_chainId", []), 16),
            "block": block, "receipts": receipts, "token_balances_base": balances,
            "cash_base": chain.call(PUSD, "balanceOf(address)", ("address",), (chain.wallet,), block=block)}


def apply_repair(state_dir: Path, evidence: dict, since: str, now: datetime | None = None) -> dict:
    with StateLock(state_dir):
        manager = PositionManager(positions_file=state_dir / "turtlequant-positions.json")
        for event in manager.accounting_events.values():
            append_history_once(state_dir, event)
        state = json.loads(manager.positions_file.read_text())
        plan = plan_repair(state, load_history(state_dir), evidence, since)
        for event in plan["events"]:
            if event["event_id"] in manager.accounting_events:
                raise ValueError("correction id already committed with different accounting")
            if event["event"] == "entry_fee_reconciliation":
                pos = manager.get_position(event["market_id"])
                pos.entry_fee_usd = event["entry_fee_usd"]
                pos.realized_exit_fees_usd = event["realized_exit_fees_usd"]
            manager.accounting_events[event["event_id"]] = event
        manager.current_nav = plan["nav"]
        manager.total_pnl = plan["total_pnl"]
        manager._save()
        for event in manager.accounting_events.values():
            append_history_once(state_dir, event)
        # Daily-loss gates must reflect the corrected realized slices too.
        from turtlequant.risk_controls import RiskControls
        risk = RiskControls.load(state_dir, manager.marked_equity())
        today = (now or datetime.now(UTC)).date().isoformat()
        risk.daily_loss_date = today
        risk.daily_realized_loss = sum(-min(0.0, float(e.get("pnl", 0)))
            for e in corrected_history(load_history(state_dir))
            if e.get("event") in ("close", "partial_close") and e.get("ts", "").startswith(today))
        risk.save()
        return plan


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state-dir", type=Path, required=True)
    parser.add_argument("--since", required=True, help="UTC interval beginning after the last reconciled baseline")
    parser.add_argument("--evidence", type=Path, help="previously captured confirmed public receipt evidence")
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    if args.evidence:
        if args.apply:
            raise ValueError("live apply requires fresh chain evidence, not a captured file")
        evidence = json.loads(args.evidence.read_text())
    else:
        evidence = collect_evidence(args.state_dir, args.since)
    if args.apply:
        result = apply_repair(args.state_dir, evidence, args.since)
    else:
        result = plan_repair(json.loads((args.state_dir / "turtlequant-positions.json").read_text()),
                             load_history(args.state_dir), evidence, args.since)
    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
