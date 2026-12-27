from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import pytest

from turtlequant.position_manager import PositionManager, make_position


def test_record_market_data_backfills_token_and_price(tmp_path):
    mgr = PositionManager(positions_file=tmp_path / "positions.json")
    pos = make_position(
        market_id="m-1",
        question="Will BTC be above $100k by March 30?",
        asset="btc",
        strike=100_000,
        expiry=datetime.now(UTC) + timedelta(days=30),
        option_type="european",
        yes_token_id="",
        yes_price=0.42,
        size_usd=25.0,
        model_prob=0.5,
    )
    mgr.open_position(pos)

    changed = mgr.record_market_data(
        "m-1",
        yes_token_id="token-123",
        yes_price=0.39,
        observed_at=datetime.now(UTC),
    )

    assert changed is True
    updated = mgr.get_position("m-1")
    assert updated is not None
    assert updated.yes_token_id == "token-123"
    assert updated.last_yes_price == 0.39
    assert updated.last_yes_price_at


def test_exit_decision_covers_all_triggers(tmp_path):
    mgr = PositionManager(positions_file=tmp_path / "positions.json")
    expiry = datetime.now(UTC) + timedelta(hours=4)
    pos = make_position(
        market_id="m-2",
        question="Will ETH be above $3k by tomorrow?",
        asset="eth",
        strike=3_000,
        expiry=expiry,
        option_type="european",
        yes_token_id="token-456",
        yes_price=0.40,
        size_usd=30.0,
        model_prob=0.55,
    )
    mgr.open_position(pos)

    reversed_decision = mgr.exit_decision("m-2", model_prob=0.39, yes_price=0.40)
    assert reversed_decision.should_exit is True
    assert reversed_decision.reason == "edge_reversed"

    decayed_decision = mgr.exit_decision("m-2", model_prob=0.45, yes_price=0.40)
    assert decayed_decision.should_exit is True
    assert decayed_decision.reason == "edge_decayed"

    cleanup_pos = make_position(
        market_id="m-3",
        question="Will SOL be above $200 by tomorrow?",
        asset="sol",
        strike=200,
        expiry=datetime.now(UTC) + timedelta(hours=5),
        option_type="european",
        yes_token_id="token-789",
        yes_price=0.49,
        size_usd=30.0,
        model_prob=0.55,
    )
    mgr.open_position(cleanup_pos)
    cleanup_decision = mgr.exit_decision("m-3", model_prob=0.52, yes_price=0.49)
    assert cleanup_decision.should_exit is True
    assert cleanup_decision.reason == "time_cleanup"

    hold_decision = mgr.exit_decision("m-2", model_prob=0.57, yes_price=0.40)
    assert hold_decision.should_exit is False
    assert hold_decision.reason is None


def test_partial_close_keeps_remaining_position(tmp_path):
    mgr = PositionManager(positions_file=tmp_path / "positions.json")
    pos = make_position(
        market_id="m-4",
        question="Will BTC be above $100k by March 30?",
        asset="btc",
        strike=100_000,
        expiry=datetime.now(UTC) + timedelta(days=30),
        option_type="european",
        yes_token_id="token-999",
        yes_price=0.50,
        size_usd=50.0,
        model_prob=0.60,
        token_size=100.0,
    )
    mgr.open_position(pos)

    closed, pnl = mgr.close_position("m-4", exit_price=0.60, reason="partial_exit", filled_shares=40.0)

    assert closed is not None
    assert pnl == pytest.approx(2.628)
    remaining = mgr.get_position("m-4")
    assert remaining is not None
    assert remaining.token_size == 60.0
    assert remaining.size_usd == 30.0


def test_marked_equity_uses_last_bid(tmp_path):
    mgr = PositionManager(positions_file=tmp_path / "positions.json")
    pos = make_position(
        market_id="m-mark",
        question="Question",
        asset="btc",
        strike=100_000,
        expiry=datetime.now(UTC) + timedelta(days=30),
        option_type="european",
        yes_token_id="token",
        yes_price=0.50,
        size_usd=50.0,
        model_prob=0.60,
        token_size=100.0,
    )
    mgr.open_position(pos)
    mgr.record_market_data("m-mark", bid=0.40)

    assert mgr.marked_equity() == 990.0


def test_resolution_remains_accounted_until_redemption(tmp_path):
    mgr = PositionManager(positions_file=tmp_path / "positions.json")
    pos = make_position(
        market_id="m-resolution", question="Question", asset="btc", strike=100_000,
        expiry=datetime.now(UTC) + timedelta(days=1), option_type="european",
        yes_token_id="token", yes_price=0.5, size_usd=50, model_prob=0.6,
    )
    mgr.open_position(pos)

    assert mgr.mark_pending_redemption("m-resolution", 1.0)
    saved = PositionManager(positions_file=tmp_path / "positions.json").get_position("m-resolution")
    assert saved is not None
    assert (saved.status, saved.resolution_price) == ("pending_redemption", 1.0)


def test_settlement_realises_payout_without_exit_fee(tmp_path):
    mgr = PositionManager(starting_nav=1000.0, positions_file=tmp_path / "positions.json")
    mgr.open_position(make_position(
        market_id="m-settle", question="Question", asset="btc", strike=100_000,
        expiry=datetime.now(UTC) - timedelta(hours=3), option_type="european",
        yes_token_id="token", yes_price=0.5, size_usd=50, model_prob=0.6, token_size=100,
    ))
    mgr.confirm_fill("m-settle", 0.5, size_usd=50, token_size=100, fee_usd=1.75)

    pos, pnl = mgr.settle_position("m-settle", 1.0)

    assert pos is not None
    assert pnl == pytest.approx(50.0 - 1.75)
    assert not mgr.has_position("m-settle")
    assert mgr.current_nav == pytest.approx(1000.0 + 48.25)


def test_resolved_claims_do_not_consume_exposure_headroom(tmp_path):
    mgr = PositionManager(starting_nav=1000.0, positions_file=tmp_path / "positions.json")
    expiry = datetime.now(UTC) + timedelta(days=1)
    mgr.open_position(make_position(
        market_id="m-big", question="Question", asset="btc", strike=100_000, expiry=expiry,
        option_type="european", yes_token_id="token", yes_price=0.5, size_usd=150, model_prob=0.6,
    ))
    assert not mgr.has_expiry_headroom(expiry, 10.0)

    mgr.mark_pending_redemption("m-big", 1.0)

    assert mgr.has_expiry_headroom(expiry, 10.0)


def test_condition_id_is_persisted_and_backfilled(tmp_path):
    mgr = PositionManager(positions_file=tmp_path / "positions.json")
    mgr.open_position(make_position(
        market_id="m-cid", question="Question", asset="btc", strike=100_000,
        expiry=datetime.now(UTC) + timedelta(days=1), option_type="european",
        yes_token_id="token", yes_price=0.5, size_usd=50, model_prob=0.6,
    ))

    assert mgr.record_market_data("m-cid", condition_id="0xabc")
    saved = PositionManager(positions_file=tmp_path / "positions.json").get_position("m-cid")
    assert saved is not None and saved.condition_id == "0xabc"


def test_confirmed_fees_are_stored_and_used_for_pnl(tmp_path):
    mgr = PositionManager(positions_file=tmp_path / "positions.json")
    pos = make_position(
        market_id="m-fee",
        question="Will BTC be above $100k?",
        asset="btc",
        strike=100_000,
        expiry=datetime.now(UTC) + timedelta(days=30),
        option_type="european",
        yes_token_id="token-fee",
        yes_price=0.50,
        size_usd=50.0,
        model_prob=0.60,
        token_size=100.0,
    )
    mgr.open_position(pos)
    mgr.confirm_fill("m-fee", 0.50, fee_usd=1.25)

    _, pnl = mgr.close_position("m-fee", 0.60, exit_fee_usd=1.50)

    assert pnl == pytest.approx(7.25)


def test_load_legacy_position_backfills_stale_quote_fields(tmp_path):
    positions_file = tmp_path / "positions.json"
    positions_file.write_text(
        """
        {
          "nav": 1000,
          "total_pnl": 0,
          "positions": [
            {
              "market_id": "m-5",
              "question": "Will BTC be above $100k by March 30?",
              "asset": "btc",
              "strike": 100000,
              "expiry_iso": "2026-12-31T00:00:00+00:00",
              "option_type": "european",
              "yes_token_id": "token-5",
              "entry_price": 0.41,
              "size_usd": 41,
              "model_prob_at_entry": 0.5,
              "edge_at_entry": 0.09,
              "opened_at": "2026-05-01T00:00:00+00:00"
            }
          ]
        }
        """
    )

    mgr = PositionManager(positions_file=positions_file)
    pos = mgr.get_position("m-5")

    assert pos is not None
    assert pos.last_yes_price == 0.41
    assert pos.last_yes_price_at == "2026-05-01T00:00:00+00:00"
    assert pos.token_size == 100.0


def test_save_replaces_positions_file_atomically(tmp_path):
    positions_file = tmp_path / "positions.json"
    mgr = PositionManager(positions_file=positions_file)

    pos = make_position(
        market_id="m-6",
        question="Will ETH be above $3k by March 30?",
        asset="eth",
        strike=3_000,
        expiry=datetime.now(UTC) + timedelta(days=30),
        option_type="european",
        yes_token_id="token-6",
        yes_price=0.25,
        size_usd=25.0,
        model_prob=0.40,
    )
    mgr.open_position(pos)

    assert positions_file.exists()
    assert not list(tmp_path.glob("*.tmp"))

    reloaded = PositionManager(positions_file=positions_file)
    assert reloaded.get_position("m-6") is not None


@pytest.mark.parametrize(
    "state",
    [
        "{not json",
        '{"nav": 1000, "positions": [{"market_id": "bad"}]}',
        '{"nav": 0, "positions": []}',
    ],
)
def test_load_rejects_unsafe_position_state(tmp_path, state):
    positions_file = tmp_path / "positions.json"
    positions_file.write_text(state)

    with pytest.raises(RuntimeError, match="unsafe position state"):
        PositionManager(positions_file=positions_file)


def test_load_rejects_duplicate_market_ids(tmp_path):
    positions_file = tmp_path / "positions.json"
    pos = {
        "market_id": "m-duplicate",
        "question": "Question",
        "asset": "btc",
        "strike": 100_000,
        "expiry_iso": "2026-12-31T00:00:00+00:00",
        "option_type": "european",
        "yes_token_id": "token",
        "entry_price": 0.5,
        "size_usd": 50,
        "token_size": 100,
        "model_prob_at_entry": 0.6,
        "edge_at_entry": 0.1,
        "opened_at": "2026-05-01T00:00:00+00:00",
    }
    positions_file.write_text(json.dumps({"nav": 1000, "positions": [pos, pos]}))

    with pytest.raises(RuntimeError, match="unsafe position state"):
        PositionManager(positions_file=positions_file)


def test_save_raises_when_state_cannot_be_persisted(tmp_path, monkeypatch):
    mgr = PositionManager(positions_file=tmp_path / "positions.json")

    def fail_replace(*_):
        raise OSError("disk error")

    monkeypatch.setattr("turtlequant.position_manager.os.replace", fail_replace)

    with pytest.raises(RuntimeError, match="position state was not persisted"):
        mgr.open_position(
            make_position(
                market_id="m-save-error",
                question="Question",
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


def test_non_persistent_manager_never_writes_state(tmp_path):
    positions_file = tmp_path / "positions.json"
    manager = PositionManager(starting_nav=1000.0, positions_file=positions_file, persist=False)
    manager.open_position(
        make_position(
            market_id="m1", question="q", asset="btc", strike=100_000.0,
            expiry=datetime.now(UTC) + timedelta(days=5), option_type="european",
            yes_token_id="yes", yes_price=0.40, size_usd=40.0, model_prob=0.55,
        )
    )
    manager.close_position("m1", exit_price=0.50)

    assert not positions_file.exists()
    assert manager.current_nav != 1000.0  # in-memory accounting still runs


def test_partial_closes_charge_entry_fee_exactly_once(tmp_path):
    manager = PositionManager(starting_nav=1000.0, positions_file=tmp_path / "positions.json")
    manager.open_position(
        make_position(
            market_id="m1", question="q", asset="btc", strike=100_000.0,
            expiry=datetime.now(UTC) + timedelta(days=5), option_type="european",
            yes_token_id="yes", yes_price=0.50, size_usd=50.0, model_prob=0.60,
            token_size=100.0,
        )
    )
    manager.confirm_fill("m1", 0.50, size_usd=50.0, token_size=100.0, fee_usd=1.75)

    _, first = manager.close_position("m1", exit_price=0.50, filled_shares=50.0, exit_fee_usd=0.0)
    assert manager.get_position("m1").entry_fee_usd == pytest.approx(0.875)
    _, second = manager.close_position("m1", exit_price=0.50, filled_shares=50.0, exit_fee_usd=0.0)

    # Flat exit, no exit fees: total P&L is exactly minus the entry fee.
    assert first + second == pytest.approx(-1.75)
    assert manager.current_nav == pytest.approx(1000.0 - 1.75)
    assert not manager.has_position("m1")


def test_reentry_cooldown_survives_restart(tmp_path):
    positions_file = tmp_path / "positions.json"
    manager = PositionManager(starting_nav=1000.0, positions_file=positions_file)
    manager.open_position(
        make_position(
            market_id="m1", question="q", asset="btc", strike=100_000.0,
            expiry=datetime.now(UTC) + timedelta(days=5), option_type="european",
            yes_token_id="yes", yes_price=0.40, size_usd=40.0, model_prob=0.55,
        )
    )
    manager.close_position("m1", exit_price=0.45)

    restarted = PositionManager(starting_nav=1000.0, positions_file=positions_file)

    assert restarted.closed_within("m1", 2 * 3600)
    assert not restarted.closed_within("m1", 2 * 3600, now=datetime.now(UTC) + timedelta(hours=3))
    assert not restarted.closed_within("other", 2 * 3600)


def test_partial_close_does_not_start_reentry_cooldown(tmp_path):
    manager = PositionManager(starting_nav=1000.0, positions_file=tmp_path / "positions.json")
    manager.open_position(
        make_position(
            market_id="m1", question="q", asset="btc", strike=100_000.0,
            expiry=datetime.now(UTC) + timedelta(days=5), option_type="european",
            yes_token_id="yes", yes_price=0.40, size_usd=40.0, model_prob=0.55, token_size=100.0,
        )
    )
    manager.close_position("m1", exit_price=0.45, filled_shares=40.0)

    assert not manager.closed_within("m1", 2 * 3600)


def test_legacy_state_loads_as_yes_and_no_requires_its_token(tmp_path):
    positions_file = tmp_path / "positions.json"
    legacy = {
        "market_id": "m1", "question": "q", "asset": "btc", "strike": 80000.0,
        "expiry_iso": "2026-12-31T00:00:00+00:00", "option_type": "european", "yes_token_id": "yes",
        "entry_price": 0.4, "size_usd": 40.0, "model_prob_at_entry": 0.5, "edge_at_entry": 0.1,
        "opened_at": "2026-09-01T00:00:00+00:00", "token_size": 100.0,
    }
    positions_file.write_text(json.dumps({"nav": 1000.0, "positions": [legacy]}))
    pos = PositionManager(positions_file=positions_file).get_position("m1")
    assert pos.outcome == "YES" and pos.token_id == "yes"

    positions_file.write_text(json.dumps({"nav": 1000.0, "positions": [{**legacy, "outcome": "NO"}]}))
    with pytest.raises(RuntimeError):
        PositionManager(positions_file=positions_file)

    positions_file.write_text(
        json.dumps({"nav": 1000.0, "positions": [{**legacy, "outcome": "NO", "no_token_id": "no"}]})
    )
    assert PositionManager(positions_file=positions_file).get_position("m1").token_id == "no"


def test_ev_exit_rule_sells_only_when_the_net_bid_beats_the_model(tmp_path):
    manager = PositionManager(positions_file=tmp_path / "positions.json")
    manager.open_position(make_position(
        market_id="m1", question="q", asset="btc", strike=100_000.0,
        expiry=datetime.now(UTC) + timedelta(days=5), option_type="european",
        yes_token_id="yes", yes_price=0.30, size_usd=30.0, model_prob=0.80,  # entry edge 0.50
    ))

    # Edge decayed to 0.10 (< 40% of 0.50): legacy sells below model value, ev holds.
    assert manager.exit_decision("m1", 0.52, 0.42).reason == "edge_decayed"
    assert not manager.exit_decision("m1", 0.52, 0.42, rule="ev", fee_per_share=0.017, margin=0.01).should_exit

    # Net bid 0.545 - 0.017 = 0.528 is below model + margin (0.53): hold.
    assert not manager.exit_decision("m1", 0.52, 0.545, rule="ev", fee_per_share=0.017, margin=0.01).should_exit
    # Net bid 0.56 - 0.017 = 0.543 clears it: sell.
    decision = manager.exit_decision("m1", 0.52, 0.56, rule="ev", fee_per_share=0.017, margin=0.01)
    assert (decision.should_exit, decision.reason) == (True, "ev_exit")
    # No bid: never an ev exit.
    assert not manager.exit_decision("m1", 0.0001, 0.0, rule="ev").should_exit


def test_save_if_missing_writes_a_fresh_book_for_the_exporter(tmp_path):
    positions_file = tmp_path / "positions.json"
    PositionManager(starting_nav=100.0, positions_file=positions_file).save_if_missing()

    data = json.loads(positions_file.read_text())
    assert data["nav"] == 100.0 and data["total_pnl"] == 0.0 and data["positions"] == []


def test_save_if_missing_never_touches_an_existing_book(tmp_path):
    positions_file = tmp_path / "positions.json"
    positions_file.write_text('{"nav": 123.0, "total_pnl": 23.0, "positions": []}')
    before = positions_file.stat().st_mtime_ns

    mgr = PositionManager(starting_nav=100.0, positions_file=positions_file)
    mgr.save_if_missing()

    assert positions_file.stat().st_mtime_ns == before
    assert mgr.current_nav == 123.0


def test_save_if_missing_writes_nothing_in_dry_run(tmp_path):
    PositionManager(positions_file=tmp_path / "positions.json", persist=False).save_if_missing()

    assert not (tmp_path / "positions.json").exists()


def test_atomic_block_writes_once_and_rolls_back_on_error(tmp_path):
    path = tmp_path / "positions.json"
    manager = PositionManager(positions_file=path)
    manager._save()

    with pytest.raises(RuntimeError):
        with manager.atomic():
            manager.current_nav = 1.0
            manager._save()
            raise RuntimeError("fail mid-change")
    assert manager.current_nav == 1000.0  # reloaded from disk
    assert json.loads(path.read_text())["nav"] == 1000.0

    with manager.atomic():
        manager.current_nav = 900.0
        manager._save()
        assert json.loads(path.read_text())["nav"] == 1000.0  # held until the block ends
    assert json.loads(path.read_text())["nav"] == 900.0


def test_quotes_are_saved_by_flush_but_identity_changes_at_once(tmp_path):
    path = tmp_path / "positions.json"
    mgr = PositionManager(positions_file=path)
    mgr.open_position(make_position(
        market_id="m-q", question="Question", asset="btc", strike=100_000,
        expiry=datetime.now(UTC) + timedelta(days=1), option_type="european",
        yes_token_id="token", yes_price=0.5, size_usd=50, model_prob=0.6,
    ))

    assert mgr.record_market_data("m-q", bid=0.41, ask=0.43)
    assert json.loads(path.read_text())["positions"][0]["last_bid"] == 0.0  # not yet written
    mgr.flush()
    assert json.loads(path.read_text())["positions"][0]["last_bid"] == 0.41

    mgr.record_market_data("m-q", condition_id="0xnew")
    assert json.loads(path.read_text())["positions"][0]["condition_id"] == "0xnew"


def test_sale_leaving_unsellable_dust_closes_the_position(tmp_path):
    # Live sells round shares down to the cent: 8.918919 held, 8.91 sold.
    manager = PositionManager(starting_nav=1000.0, positions_file=tmp_path / "positions.json")
    manager.open_position(
        make_position(
            market_id="m1", question="q", asset="btc", strike=37_500.0,
            expiry=datetime.now(UTC) + timedelta(days=5), option_type="barrier_down",
            yes_token_id="yes", yes_price=0.185, size_usd=1.65, model_prob=0.24, token_size=8.918919,
        )
    )
    manager.confirm_fill("m1", 0.185, fee_usd=0.01)

    _, pnl = manager.close_position("m1", exit_price=0.22, filled_shares=8.91, exit_fee_usd=0.015)

    # The 0.008919 left over is written off at zero along with its entry fee.
    assert pnl == pytest.approx((0.22 - 0.185) * 8.91 - 0.185 * 0.008919 - 0.01 - 0.015)
    assert not manager.has_position("m1")
    assert manager.closed_within("m1", 3600)


def test_expiry_headroom_usd_tracks_remaining_capacity_and_excludes_pending(tmp_path):
    mgr = PositionManager(starting_nav=1000.0, positions_file=tmp_path / "positions.json")
    expiry = datetime.now(UTC) + timedelta(days=10)
    assert mgr.expiry_headroom_usd(expiry) == pytest.approx(150.0)

    mgr.open_position(make_position(
        market_id="m-1", question="q", asset="btc", strike=100_000, expiry=expiry,
        option_type="european", yes_token_id="t1", yes_price=0.5, size_usd=120.0, model_prob=0.6,
    ))
    assert mgr.expiry_headroom_usd(expiry) == pytest.approx(30.0)
    assert mgr.has_expiry_headroom(expiry, 30.0)
    assert not mgr.has_expiry_headroom(expiry, 31.0)

    mgr.mark_pending_redemption("m-1", 1.0)
    assert mgr.expiry_headroom_usd(expiry) == pytest.approx(150.0)
