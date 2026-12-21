"""Durable live redemption coordinator. Caller must own the state writer lock.

Submission is opt-in. An unknown send is reconciled, never blindly resubmitted.
The positions-file outbox is the accounting commit; SQLite tracks network intent.
"""

from __future__ import annotations

import json
import sqlite3
import time
from datetime import UTC, datetime
from pathlib import Path

from .history import append_history_once
from .position_manager import StatePersistenceError


def claim_key(pos) -> str:
    """The ledger and outbox key of one pending claim."""
    return f"redemption:{pos.market_id}:{pos.token_id}:{pos.opened_at}"


class RedemptionLifecycle:
    def __init__(self, state_dir: Path, positions, risk, backend):
        self.state_dir, self.positions, self.risk, self.backend = (
            state_dir,
            positions,
            risk,
            backend,
        )
        self.db = sqlite3.connect(state_dir / "turtlequant-redemptions.sqlite3")
        self.db.execute("PRAGMA synchronous=FULL")
        self.db.execute(
            "CREATE TABLE IF NOT EXISTS redemption (key TEXT PRIMARY KEY, data TEXT NOT NULL)"
        )
        self.db.commit()
        from .state_lock import fsync_directory

        fsync_directory(state_dir)
        self.project()

    def project(self):
        events = list(self.positions.redemption_events.values())
        for event in events:
            self.risk.apply_redemption(event, self.positions.marked_equity())
        append_history_once(self.state_dir, *events)

    def read(self, key):
        row = self.db.execute(
            "SELECT data FROM redemption WHERE key=?", (key,)
        ).fetchone()
        return json.loads(row[0]) if row else None

    def write(self, key, row):
        with self.db:
            self.db.execute(
                "INSERT OR REPLACE INTO redemption VALUES (?,?)", (key, json.dumps(row))
            )

    def has_attempt(self, pos) -> bool:
        """True once any redemption network activity was recorded for the claim.

        Rows are written only when a redemption is prepared, sent, polled or
        confirmed, so a claim with a row must finish through ``step``, never be
        written off underneath it.
        """
        return self.read(claim_key(pos)) is not None

    def step(self, pos, *, execute=False):
        self.project()
        key = claim_key(pos)
        if key in self.positions.redemption_events:
            return "accounted"
        # Every pass refreshes chain resolution, identity and balances. RPC errors
        # propagate before any ledger change or submission.
        plan = self.backend.inspect(pos)
        if plan is None:
            return "unresolved"
        row = self.read(key) or {"attempts": [], "status": "new"}
        proof = self.backend.confirm(pos, plan, row)
        if proof:
            event = {
                **proof,
                "event_id": key,
                "market_id": pos.market_id,
                "token_id": pos.token_id,
                "ts": datetime.now(UTC).isoformat(),
            }
            if event.get("tx_hash") and any(
                e.get("tx_hash") == event["tx_hash"]
                and e.get("token_id") == pos.token_id
                for e in self.positions.redemption_events.values()
            ):
                raise ValueError("receipt already attributed to another claim")
            row.update(status="confirmed", proof=event)
            self.write(key, row)
            self.positions.apply_redemption(event)
            self.project()
            row["status"] = "accounted"
            self.write(key, row)
            return "accounted"
        if row["status"] == "confirmed":
            # A formerly confirmed receipt no longer validates: never project it.
            raise RuntimeError(
                "confirmed proof changed; operator investigation required"
            )
        if plan["balance_base"] == 0:
            return "missing_tokens_without_payout_proof"
        if row["status"] in ("sending", "submitted", "ambiguous"):
            outcome = self.backend.poll(row)
            if outcome.get("tx_hash"):
                row["tx_hash"] = outcome["tx_hash"]
                row["attempts"][-1]["tx_hash"] = outcome["tx_hash"]
            if outcome.get("failed"):
                row["status"] = "failed"
                row["retry_at"] = time.time() + min(
                    21600, 300 * 2 ** (len(row["attempts"]) - 1)
                )
            self.write(key, row)
            return row["status"]  # receipt proof is checked on the next pass
        if not execute:
            return "ready" if plan["balance_base"] else "awaiting_proof"
        if time.time() < row.get("retry_at", 0):
            return "backoff"
        others = self.db.execute("SELECT key, data FROM redemption").fetchall()
        if any(
            k != key
            and json.loads(d)["status"]
            in ("prepared", "sending", "submitted", "ambiguous")
            for k, d in others
        ):
            return "wallet_busy"
        # Only a definitively reverted or provably expired batch permits a retry.
        # A timeout, relayer failure label, disappeared hash or consumed nonce
        # alone is not evidence that a payout cannot still land.
        request = self.backend.prepare(pos, plan)
        row.update(status="prepared", request=request, tx_hash="", transaction_id="")
        row["attempts"].append({"request": request})
        self.write(key, row)  # durable nonce, deadline and exact unsigned calls
        row["status"] = "sending"
        self.write(key, row)  # crash after here => reconcile, never send again
        try:
            result = self.backend.submit(request)
        except Exception:
            row["status"] = "ambiguous"
            self.write(key, row)
            raise RuntimeError(
                "redemption submission ambiguous; reconciliation required"
            ) from None
        row.update(status="submitted", **result)
        row["attempts"][-1].update(result)
        self.write(key, row)
        return "submitted"

    def run(self, *, execute=False, market_id=None):
        self.project()
        results = {
            e["market_id"]: "accounted"
            for e in self.positions.redemption_events.values()
            if market_id and e["market_id"] == market_id
        }
        for pos in self.positions.all_positions():
            if pos.status != "pending_redemption" or (
                market_id and pos.market_id != market_id
            ):
                continue
            try:
                results[pos.market_id] = self.step(pos, execute=execute)
            except StatePersistenceError:
                raise
            except Exception as exc:
                # Do not log HTTP exceptions: RPC URLs and headers can contain secrets.
                detail = (
                    str(exc)
                    if isinstance(exc, (ValueError, RuntimeError))
                    else type(exc).__name__
                )
                results[pos.market_id] = f"blocked:{detail}"
        return results
