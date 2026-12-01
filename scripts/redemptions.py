#!/usr/bin/env python3
"""Plan, reconcile, or execute one journaled Deposit Wallet redemption.

plan is read-only and never signs; reconcile --yes changes only local accounting.
execute --yes authorizes signing/submission for the named market. Run writers with
bot stopped. See docs/REDEMPTION-OPERATIONS.md before a live operation.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from turtlequant.position_manager import PositionManager
from turtlequant.redemption import RedemptionLifecycle
from turtlequant.redemption_chain import DepositWalletChain
from turtlequant.risk_controls import RiskControls
from turtlequant.state_lock import StateLock


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--state-dir", required=True, type=Path)
    parser.add_argument("command", choices=["plan", "reconcile", "execute"])
    parser.add_argument("--market", required=True)
    parser.add_argument("--yes", action="store_true")
    args = parser.parse_args(argv)
    write = args.command != "plan"
    if write and not args.yes:
        parser.error("reconcile/execute require --yes; plan is read-only")
    lock = StateLock(args.state_dir) if write else None
    try:
        positions = PositionManager(
            positions_file=args.state_dir / "turtlequant-positions.json", persist=write
        )
        risk = RiskControls.load(
            args.state_dir, positions.marked_equity(), persist=write
        )
        backend = DepositWalletChain(args.state_dir)
        if not write:
            pos = positions.get_position(args.market)
            if not pos or pos.status != "pending_redemption":
                raise ValueError("market is not pending redemption")
            plan = backend.inspect(pos)
            if plan is None:
                print("unresolved")
                return 1
            proof = backend.confirm(pos, plan, {"attempts": []})
            # prepare builds unsigned calldata and simulates; it never signs.
            request = (
                backend.prepare(pos, plan)
                if plan["balance_base"] and plan["expected_base"]
                else None
            )
            print(
                json.dumps(
                    {
                        "plan": plan,
                        "confirmed_proof": proof,
                        "unsigned_request": request,
                        "wallet_fee_pusd": 0,
                        "wallet_gas_pol": 0,
                    },
                    indent=2,
                )
            )
            return 0
        lifecycle = RedemptionLifecycle(args.state_dir, positions, risk, backend)
        results = lifecycle.run(
            execute=args.command == "execute", market_id=args.market
        )
        print(json.dumps(results))
        return (
            0
            if results
            and all(
                v in ("accounted", "submitted", "ready", "backoff")
                for v in results.values()
            )
            else 1
        )
    except Exception as exc:
        # Never render RPC URLs, HTTP headers or request bodies from exceptions.
        print(f"blocked: {type(exc).__name__}")
        return 1
    finally:
        if lock:
            lock.__exit__()


if __name__ == "__main__":
    raise SystemExit(main())
