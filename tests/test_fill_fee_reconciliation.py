"""Regression evidence: five finalized Polygon fills on Dec 3 and Dec 6."""

import importlib.util
import json
from copy import deepcopy
from datetime import UTC, datetime
from pathlib import Path

import pytest

from turtlequant.history import load_history
from turtlequant.performance_page import build_realized_exits, open_positions_from_state
from turtlequant.position_manager import PositionManager
from turtlequant.state_lock import StateLock

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("reconcile_fill_fees", ROOT / "scripts/reconcile_fill_fees.py")
repair = importlib.util.module_from_spec(spec)
spec.loader.exec_module(repair)


@pytest.fixture
def evidence():
    return json.loads((ROOT / "tests/fixtures/fill_fee_reconciliation.json").read_text())


def test_receipt_backed_plan_explains_entire_cash_difference(evidence):
    p = repair.plan_repair(evidence["state"], evidence["events"], evidence["evidence"], "2026-12-02")
    assert p["nav_delta"] == pytest.approx(0.31928266368963043)
    assert p["total_pnl"] == pytest.approx(1.5092280202684873)
    assert p["cash_difference"] == pytest.approx(0, abs=1e-12)
    assert p["remaining_entry_fees"] == pytest.approx(0.016271362594023883)


def test_apply_repair_is_idempotent_and_survives_bot_state_saves(evidence, tmp_path):
    # The day of the last corrected partial exit, whose loss the daily gate must hold.
    repaired_on = datetime(2026, 12, 6, 18, tzinfo=UTC)
    (tmp_path / "turtlequant-positions.json").write_text(json.dumps(evidence["state"]))
    (tmp_path / "turtlequant-history.jsonl").write_text("".join(json.dumps(e) + "\n" for e in evidence["events"]))
    first = repair.apply_repair(tmp_path, evidence["evidence"], "2026-12-02", now=repaired_on)
    events = load_history(tmp_path)
    exits = build_realized_exits(events)
    assert len(exits) == 4 and sum(e.pnl > 0 for e in exits) == 2
    assert sum(e.pnl for e in exits) == pytest.approx(first["total_pnl"])
    manager = PositionManager(positions_file=tmp_path / "turtlequant-positions.json")
    manager._save()  # A bot save must preserve the accounting outbox.
    after = json.loads(manager.positions_file.read_text())
    assert len(after["accounting_events"]) == 5
    marks = sum(p.mark_price * p.tokens for p in open_positions_from_state(after))
    assert manager.marked_equity() == pytest.approx(first["wallet_cash"] + marks)
    assert manager.marked_equity() == pytest.approx(manager.current_nav + sum(p.unrealized_pnl for p in open_positions_from_state(after)))
    second = repair.apply_repair(tmp_path, evidence["evidence"], "2026-12-02", now=repaired_on)
    assert second["events"] == [] and second["nav_delta"] == 0
    assert len(load_history(tmp_path)) == len(events)
    assert json.loads((tmp_path / "turtlequant-risk.json").read_text())["daily_realized_loss"] == pytest.approx(0.2466189035654669)


def test_repair_refuses_active_writer(evidence, tmp_path):
    with StateLock(tmp_path):
        with pytest.raises(RuntimeError, match="state is in use"):
            repair.apply_repair(tmp_path, evidence["evidence"], "2026-12-02")


def test_crash_after_accounting_commit_recovers_outbox_without_double_credit(evidence, tmp_path, monkeypatch):
    (tmp_path / "turtlequant-positions.json").write_text(json.dumps(evidence["state"]))
    (tmp_path / "turtlequant-history.jsonl").write_text("".join(json.dumps(e) + "\n" for e in evidence["events"]))
    append = repair.append_history_once
    monkeypatch.setattr(repair, "append_history_once", lambda *args: (_ for _ in ()).throw(OSError("crash")))
    with pytest.raises(OSError, match="crash"):
        repair.apply_repair(tmp_path, evidence["evidence"], "2026-12-02")
    monkeypatch.setattr(repair, "append_history_once", append)
    plan = repair.apply_repair(tmp_path, evidence["evidence"], "2026-12-02")
    assert plan["events"] == [] and plan["nav_delta"] == 0
    assert sum(t.pnl for t in build_realized_exits(load_history(tmp_path))) == pytest.approx(plan["total_pnl"])


@pytest.mark.parametrize("tamper", ["cash", "tokens", "receipt"])
def test_unexplained_or_unconfirmed_evidence_cannot_repair_account(evidence, tamper):
    proof = deepcopy(evidence["evidence"])
    if tamper == "cash":
        proof["cash_base"] += 100
    elif tamper == "tokens":
        proof["token_balances_base"]["701503"] += 1
    else:
        next(iter(proof["receipts"].values()))["status"] = "0x0"
    with pytest.raises(ValueError):
        repair.plan_repair(evidence["state"], evidence["events"], proof, "2026-12-02")
