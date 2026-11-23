from __future__ import annotations

import importlib.util
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from turtlequant.position_manager import PositionManager, make_position

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "settle_redeemed.py"
spec = importlib.util.spec_from_file_location("settle_redeemed", SCRIPT)
settle_redeemed = importlib.util.module_from_spec(spec)
spec.loader.exec_module(settle_redeemed)


def _state_with_claim(state_dir: Path, resolution_price: float) -> None:
    mgr = PositionManager(
        starting_nav=100.0, positions_file=state_dir / "turtlequant-positions.json"
    )
    mgr.open_position(
        make_position(
            market_id="m-claim",
            question="Will it?",
            asset="btc",
            strike=100_000,
            expiry=datetime.now(UTC) + timedelta(days=1),
            option_type="european",
            yes_token_id="token",
            yes_price=0.5,
            size_usd=10,
            model_prob=0.6,
        )
    )
    mgr.mark_pending_redemption("m-claim", resolution_price)


def test_list_shows_the_claim_awaiting_redemption(tmp_path, capsys):
    _state_with_claim(tmp_path, 1.0)

    assert settle_redeemed.main(["--state-dir", str(tmp_path), "list"]) == 0

    assert "m-claim" in capsys.readouterr().out


def test_settle_refuses_without_yes_and_changes_nothing(tmp_path):
    _state_with_claim(tmp_path, 1.0)

    assert (
        settle_redeemed.main(["--state-dir", str(tmp_path), "settle", "m-claim"]) == 1
    )

    assert PositionManager(
        positions_file=tmp_path / "turtlequant-positions.json"
    ).has_position("m-claim")


def test_settle_books_the_win_and_records_a_redeemed_close(tmp_path):
    _state_with_claim(tmp_path, 1.0)

    assert (
        settle_redeemed.main(
            ["--state-dir", str(tmp_path), "settle", "m-claim", "--yes"]
        )
        == 0
    )

    mgr = PositionManager(positions_file=tmp_path / "turtlequant-positions.json")
    assert not mgr.has_position("m-claim")
    assert mgr.total_pnl > 0
    events = [
        json.loads(line)
        for line in (tmp_path / "turtlequant-history.jsonl").read_text().splitlines()
    ]
    assert events[-1]["event"] == "close"
    assert events[-1]["reason"] == "redeemed"
    assert events[-1]["pnl"] == pytest.approx(mgr.total_pnl)


def test_settle_refuses_a_position_that_is_not_pending(tmp_path):
    mgr = PositionManager(
        starting_nav=100.0, positions_file=tmp_path / "turtlequant-positions.json"
    )
    mgr.open_position(
        make_position(
            market_id="m-open",
            question="Will it?",
            asset="btc",
            strike=100_000,
            expiry=datetime.now(UTC) + timedelta(days=1),
            option_type="european",
            yes_token_id="token",
            yes_price=0.5,
            size_usd=10,
            model_prob=0.6,
        )
    )

    assert (
        settle_redeemed.main(
            ["--state-dir", str(tmp_path), "settle", "m-open", "--yes"]
        )
        == 1
    )
    assert mgr.has_position("m-open")
