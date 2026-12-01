from __future__ import annotations

import importlib.util
from datetime import UTC, datetime, timedelta
from pathlib import Path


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


def test_legacy_settle_cannot_credit_an_unverified_claim(tmp_path):
    _state_with_claim(tmp_path, 1.0)

    assert (
        settle_redeemed.main(
            ["--state-dir", str(tmp_path), "settle", "m-claim", "--yes"]
        )
        == 1
    )

    mgr = PositionManager(positions_file=tmp_path / "turtlequant-positions.json")
    assert mgr.has_position("m-claim")
    assert mgr.total_pnl == 0
    assert not (tmp_path / "turtlequant-history.jsonl").exists()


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
