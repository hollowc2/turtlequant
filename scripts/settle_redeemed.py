#!/usr/bin/env python3
"""List or clear live claims that are waiting for redemption.

The live bot marks a resolved position `pending_redemption` and never removes it,
because it cannot redeem from the deposit wallet (use
`scripts/redeem_deposit_wallet.py`, which runs outside the bot's image). Once the
redemption has landed, clear the claim here so it stops counting as pending:

    docker stop -t 120 turtlequant-bot-live
    docker run --rm -v /opt/turtlequant/state/live-state:/app/state <image> \\
        python scripts/settle_redeemed.py --state-dir /app/state list
    docker run --rm -v ... <image> python scripts/settle_redeemed.py \\
        --state-dir /app/state settle <market_id> --yes
    # then start the bot again

Run it with the bot stopped, and only after `redeem_deposit_wallet.py` confirmed the
redemption (or the market paid nothing). Settling books the claim's realised P&L at
its recorded resolution price, exactly as the bot's own settlement would, and adds a
`close` event with reason `redeemed` to the history.
"""

from __future__ import annotations

import argparse
import sys
from datetime import UTC, datetime
from pathlib import Path

from turtlequant.history import append_history
from turtlequant.position_manager import PositionManager
from turtlequant.risk_controls import RiskControls


def load(state_dir: Path) -> tuple[PositionManager, RiskControls]:
    positions = PositionManager(positions_file=state_dir / "turtlequant-positions.json")
    risk = RiskControls.load(state_dir, positions.current_nav)
    return positions, risk


def pending(positions: PositionManager):
    return [
        p for p in positions._positions.values() if p.status == "pending_redemption"
    ]


def cmd_list(args: argparse.Namespace) -> int:
    positions, _ = load(args.state_dir)
    claims = pending(positions)
    for pos in claims:
        print(
            f"{pos.market_id}  {pos.outcome:<4} {pos.token_size:.4f} sh  entry {pos.entry_price:.3f}  "
            f"resolved {pos.resolution_price}  {pos.question}"
        )
    if not claims:
        print("no claims awaiting redemption")
    return 0


def cmd_settle(args: argparse.Namespace) -> int:
    if not args.yes:
        print("error: settle edits the ledger; re-run with --yes", file=sys.stderr)
        return 1
    positions, risk = load(args.state_dir)
    claim = next((p for p in pending(positions) if p.market_id == args.market_id), None)
    if claim is None:
        print(f"error: {args.market_id} is not awaiting redemption", file=sys.stderr)
        return 1
    shares = claim.token_size
    _, pnl = positions.settle_position(claim.market_id, claim.resolution_price)
    risk.record_realized_pnl(pnl)
    risk.record_equity(positions.marked_equity())
    append_history(
        args.state_dir,
        {
            "event": "close",
            "market_id": claim.market_id,
            "asset": claim.asset,
            "strike": claim.strike,
            "outcome": claim.outcome,
            "reason": "redeemed",
            "yes_price": claim.resolution_price,
            "resolution_price": claim.resolution_price,
            "filled_shares": shares,
            "remaining_shares": 0.0,
            "complete": True,
            "pnl": pnl,
            "ts": datetime.now(UTC).isoformat(),
        },
    )
    print(f"settled {claim.market_id}: pnl {pnl:+.4f}, nav {positions.current_nav:.4f}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Claims awaiting redemption")
    parser.add_argument("--state-dir", type=Path, required=True)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("list", help="Show claims awaiting redemption").set_defaults(
        func=cmd_list
    )
    settle = sub.add_parser("settle", help="Clear one redeemed claim")
    settle.add_argument("market_id")
    settle.add_argument("--yes", action="store_true")
    settle.set_defaults(func=cmd_settle)
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
