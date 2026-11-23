#!/usr/bin/env python3
# /// script
# requires-python = ">=3.11"
# dependencies = ["polymarket-client>=0.20.1", "web3>=6.0", "python-dotenv"]
# ///
"""Redeem resolved winning positions held by the deposit wallet.

The live bot marks a resolved position `pending_redemption` and never redeems it
(docs/REDEMPTION-DESIGN.md). With the money in a deposit wallet, a plain EOA
transaction cannot do it either: the redemption has to be a relayed call from the
wallet. This script does that through `polymarket-client`, the same way
`setup_deposit_wallet.py` moves money.

    list                 read-only: the wallet's positions and which can be redeemed
    redeem --yes         redeem every winning redeemable position (one tx per market)
    redeem --yes --condition 0x...   only that market

Only positions that are `redeemable` AND still worth something (current price > 0)
are redeemed. Losing positions pay nothing and are left alone as dust.

Usage:
    cd /opt/turtlequant-app
    set -a && source .env && set +a
    uv run scripts/redeem_deposit_wallet.py list
    uv run scripts/redeem_deposit_wallet.py redeem --yes

Env: as setup_deposit_wallet.py (POLYMARKET_PRIVATE_KEY, POLY_BUILDER_*, POLYGON_RPC_URL).
"""

from __future__ import annotations

import argparse
from decimal import Decimal

from setup_deposit_wallet import base_to_usd, die, secure_client


def is_winner(position) -> bool:
    """Redeemable and worth something. A resolved loser reports price 0."""
    return bool(
        position.redeemable and position.current_price > 0 and position.current_size > 0
    )


def describe(position) -> str:
    kind = (
        "WIN " if is_winner(position) else ("lost" if position.redeemable else "open")
    )
    return (
        f"{kind}  {position.outcome or '?':<4} {float(position.current_size):>10.4f} sh "
        f"@ {float(position.current_price):.3f} = ${float(position.current_value):>8.4f}  "
        f"{position.title or position.condition_id}"
    )


def load_positions(client) -> list:
    return list(client.list_positions(full_history=True).iter_items())


def cmd_list(_args: argparse.Namespace) -> None:
    client = secure_client()
    try:
        positions = load_positions(client)
        print(f"wallet: {client.wallet}")
        if not positions:
            print("no positions")
        for position in positions:
            print(describe(position))
        owed = sum((p.current_value for p in positions if is_winner(p)), Decimal(0))
        print(f"redeemable now: ${float(owed):.4f}")
    finally:
        client.close()


def cmd_redeem(args: argparse.Namespace) -> None:
    if not args.yes:
        die("redeem sends relayed transactions; re-run with --yes")
    client = secure_client()
    try:
        before = client.get_balance_allowance(asset_type="COLLATERAL").balance
        winners = [p for p in load_positions(client) if is_winner(p)]
        if args.condition:
            winners = [
                p for p in winners if p.condition_id.lower() == args.condition.lower()
            ]
        conditions = list(dict.fromkeys(p.condition_id for p in winners))
        if not conditions:
            print("nothing to redeem")
            return
        for condition_id in conditions:
            print(f"redeeming {condition_id}")
            outcome = client.redeem_positions(condition_id=condition_id).wait()
            print(f"  confirmed {outcome.transaction_hash}")
        after = client.get_balance_allowance(asset_type="COLLATERAL").balance
        print(
            f"CLOB collateral: ${base_to_usd(before):.4f} -> ${base_to_usd(after):.4f}"
        )
    finally:
        client.close()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("list", help="show positions, read-only").set_defaults(func=cmd_list)
    p = sub.add_parser("redeem", help="redeem winning positions")
    p.add_argument("--yes", action="store_true")
    p.add_argument("--condition", help="only this condition id")
    p.set_defaults(func=cmd_redeem)
    return parser


def main(argv: list[str] | None = None) -> None:
    args = build_parser().parse_args(argv)
    args.func(args)


if __name__ == "__main__":
    main()
