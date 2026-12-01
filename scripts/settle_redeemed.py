#!/usr/bin/env python3
"""Legacy claim listing. Unverified manual settlement has been disabled."""

from __future__ import annotations
import argparse
from pathlib import Path
from turtlequant.position_manager import PositionManager


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state-dir", type=Path, required=True)
    parser.add_argument("command", choices=["list", "settle"])
    parser.add_argument("market_id", nargs="?")
    parser.add_argument("--yes", action="store_true")
    args = parser.parse_args(argv)
    if args.command == "settle":
        print(
            "Unverified settlement disabled. Use scripts/redemptions.py plan, then reconcile --yes with receipt verification."
        )
        return 1
    positions = PositionManager(
        positions_file=args.state_dir / "turtlequant-positions.json", persist=False
    )
    for p in positions.all_positions():
        if p.status == "pending_redemption":
            print(f"{p.market_id} {p.outcome} {p.token_size:.6f} {p.question}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
