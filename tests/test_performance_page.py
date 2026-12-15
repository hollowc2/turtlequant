import datetime as dt
import json
import re

import pytest

from turtlequant.history import append_history
from turtlequant.performance_page import (
    build_closed_trades,
    build_realized_exits,
    compute_stats,
    daily_returns,
    open_positions_from_state,
    render_page,
)

NOW = dt.datetime(2026, 5, 10, 12, 0, tzinfo=dt.UTC)


def _open(market_id, ts, *, price=0.40, size=100.0, edge=0.08, question="Will BTC be above $75,000?"):
    return {
        "event": "open",
        "market_id": market_id,
        "question": question,
        "asset": "btc",
        "strike": 75000.0,
        "expiry": "2026-06-01T00:00:00+00:00",
        "option_type": "european",
        "model_prob": price + edge,
        "yes_price": price,
        "edge": edge,
        "size_usd": size,
        "ts": ts,
    }


def _close(market_id, ts, pnl, *, price=0.50, reason="edge_decayed"):
    return {
        "event": "close",
        "market_id": market_id,
        "asset": "btc",
        "strike": 75000.0,
        "reason": reason,
        "yes_price": price,
        "pnl": pnl,
        "ts": ts,
    }


def _history():
    return [
        _open("m-1", "2026-05-01T00:00:00+00:00"),
        _close("m-1", "2026-05-01T06:00:00+00:00", 20.0),
        _open("m-2", "2026-05-02T00:00:00+00:00"),
        _close("m-2", "2026-05-03T00:00:00+00:00", -10.0, price=0.35, reason="edge_reversed"),
        _open("m-3", "2026-05-04T00:00:00+00:00"),
        _close("m-3", "2026-05-05T00:00:00+00:00", -5.0, price=0.38, reason="time_cleanup"),
        _open("m-4", "2026-05-06T00:00:00+00:00"),
        _close("m-4", "2026-05-06T12:00:00+00:00", 30.0, price=0.55),
    ]


def test_build_closed_trades_pairs_open_and_close():
    trades = build_closed_trades(_history())

    assert [t.market_id for t in trades] == ["m-1", "m-2", "m-3", "m-4"]
    first = trades[0]
    assert first.asset == "BTC"
    assert first.entry_price == 0.40
    assert first.exit_price == 0.50
    assert first.hold_hours == 6.0
    assert first.return_pct == 20.0
    assert first.question == "Will BTC be above $75,000?"


def test_partial_close_pnl_rolls_into_its_round_trip():
    events = [
        _open("m-1", "2026-05-01T00:00:00+00:00"),
        {"event": "partial_close", "market_id": "m-1", "pnl": 4.0, "ts": "2026-05-01T01:00:00+00:00"},
        _close("m-1", "2026-05-01T02:00:00+00:00", 6.0),
    ]

    trades = build_closed_trades(events)

    assert len(trades) == 1
    assert trades[0].pnl == 10.0


def test_realized_exits_include_partial_losses_on_their_actual_day():
    events = [
        _open("m-1", "2026-05-01T00:00:00+00:00", price=0.5, size=50),
        {**_close("m-1", "2026-05-02T00:00:00+00:00", -6),
         "event": "partial_close", "filled_shares": 60, "remaining_shares": 40},
    ]
    exits = build_realized_exits(events)
    assert len(exits) == 1 and exits[0].partial
    assert exits[0].size_usd == 30 and exits[0].pnl == -6
    assert compute_stats(exits, 1000, NOW).win_rate == 0
    assert daily_returns(exits, 1000, NOW)[1] == pytest.approx(-0.006)
    events.append({**_close("m-1", "2026-05-03T00:00:00+00:00", 2), "filled_shares": 40})
    exits = build_realized_exits(events)
    assert [e.size_usd for e in exits] == [30, 20]
    assert sum(e.pnl for e in exits) == -4
    assert build_closed_trades(events)[0].pnl == -4


def test_dust_writeoff_is_part_of_the_last_exit_not_a_trade():
    events = [
        _open("m-1", "2026-05-01T00:00:00+00:00", price=0.5, size=50),
        {**_close("m-1", "2026-05-02T00:00:00+00:00", 4),
         "event": "partial_close", "filled_shares": 99.99, "remaining_shares": 0.01},
        {**_close("m-1", "2026-05-03T00:00:00+00:00", -0.005), "reason": "dust_writeoff", "filled_shares": 0.01},
    ]
    exits = build_realized_exits(events)
    assert len(exits) == 1 and exits[0].pnl == pytest.approx(3.995)
    assert build_closed_trades(events)[0].pnl == pytest.approx(3.995)


def test_partial_exit_correction_applies_once_to_both_reporting_views():
    events = [
        _open("m-1", "2026-05-01T00:00:00+00:00", price=0.5, size=50),
        {**_close("m-1", "2026-05-02T00:00:00+00:00", -6),
         "event": "partial_close", "filled_shares": 60, "remaining_shares": 40},
        {**_close("m-1", "2026-05-03T00:00:00+00:00", 2), "filled_shares": 40},
    ]
    correction = {"event": "pnl_adjustment", "event_id": "fix", "market_id": "m-1",
                  "target_ts": events[1]["ts"], "original_pnl_usd": -6,
                  "corrected_pnl_usd": -3, "pnl_delta_usd": 3}
    events += [correction, correction.copy()]
    assert sum(e.pnl for e in build_realized_exits(events)) == -1
    assert build_closed_trades(events)[0].pnl == -1


def test_legacy_flat_close_is_fee_adjusted():
    events = [
        _open("m-1", "2026-05-01T00:00:00+00:00", price=0.50, size=100.0),
        _close("m-1", "2026-05-01T01:00:00+00:00", 0.0, price=0.50),
    ]

    assert build_closed_trades(events)[0].pnl == pytest.approx(-0.6)


def test_compute_stats():
    stats = compute_stats(build_closed_trades(_history()), 1000.0, NOW)

    assert stats.total_pnl == 35.0
    assert stats.ending_nav == 1035.0
    assert stats.return_pct == pytest.approx(3.5)
    assert (stats.wins, stats.losses) == (2, 2)
    assert stats.win_rate == 50.0
    assert stats.profit_factor == pytest.approx(50.0 / 15.0)
    assert stats.payoff_ratio == pytest.approx(25.0 / 7.5)
    # Peak 1020 after m-1, trough 1005 after m-3.
    assert stats.max_drawdown_usd == pytest.approx(15.0)
    assert stats.max_drawdown_pct == pytest.approx(15.0 / 1020.0 * 100)
    assert stats.current_drawdown_pct == 0.0
    assert (stats.max_win_streak, stats.max_loss_streak) == (1, 2)
    assert stats.days_tracked == 10  # 2026-05-01 .. 2026-05-10 inclusive
    assert stats.sharpe is not None and stats.sharpe > 0
    assert stats.sortino is not None


def test_profit_factor_is_none_without_losses():
    trades = build_closed_trades(_history()[:2])

    assert compute_stats(trades, 1000.0, NOW).profit_factor is None


def test_daily_returns_count_idle_days_as_zero():
    trades = build_closed_trades(_history()[:2])

    returns = daily_returns(trades, 1000.0, dt.datetime(2026, 5, 3, tzinfo=dt.UTC))

    assert returns == [pytest.approx(0.02), 0.0, 0.0]


def test_open_positions_are_marked_to_bid_or_resolution():
    state = {
        "positions": [
            {"market_id": "a", "question": "q", "asset": "eth", "strike": 3000, "expiry_iso": "2026-06-01T00:00:00+00:00",
             "option_type": "barrier", "entry_price": 0.40, "size_usd": 40.0, "token_size": 100.0,
             "edge_at_entry": 0.07, "opened_at": "2026-05-01T00:00:00+00:00", "last_bid": 0.45},
            {"market_id": "b", "question": "q", "asset": "btc", "strike": 90000, "expiry_iso": "2026-05-02T00:00:00+00:00",
             "option_type": "european", "entry_price": 0.20, "size_usd": 20.0, "token_size": 100.0,
             "edge_at_entry": 0.05, "opened_at": "2026-05-01T01:00:00+00:00", "status": "pending_redemption",
             "resolution_price": 1.0, "last_bid": 0.1},
        ]
    }

    positions = open_positions_from_state(state)

    assert [p.unrealized_pnl for p in positions] == [pytest.approx(5.0), pytest.approx(80.0)]


def _inline_scripts(page):
    return [
        body
        for attrs, body in re.findall(r"<script([^>]*)>(.*?)</script>", page, re.DOTALL)
        if "src=" not in attrs and "application/json" not in attrs
    ]


def test_inline_script_is_identical_regardless_of_data():
    """The site's CSP pins this script by hash; data must only change the JSON block."""
    trades = build_closed_trades(_history())
    empty = render_page(trades=[], open_positions=[], starting_nav=1000.0, generated_at=NOW)
    full = render_page(trades=trades, open_positions=[], starting_nav=1000.0, generated_at=NOW)

    assert _inline_scripts(empty) == _inline_scripts(full)
    assert len(_inline_scripts(full)) == 1


def test_data_block_escapes_script_breakouts():
    events = [
        _open("m-1", "2026-05-01T00:00:00+00:00", question="</script><script>alert(1)</script>"),
        _close("m-1", "2026-05-01T06:00:00+00:00", 1.0),
    ]

    page = render_page(trades=build_closed_trades(events), open_positions=[], starting_nav=1000.0, generated_at=NOW)

    block = re.search(r'id="chart-data">(.*?)</script>', page, re.DOTALL).group(1)
    assert "<" not in block
    assert json.loads(block)["trades"][0]["question"].startswith("</script>")
    assert "<script>alert" not in page


def _load_generator():
    import importlib.util
    import sys
    from pathlib import Path

    spec = importlib.util.spec_from_file_location(
        "generate_performance_page",
        Path(__file__).resolve().parents[1] / "scripts" / "generate_performance_page.py",
    )
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # dataclasses resolve their module through sys.modules
    spec.loader.exec_module(module)
    return module


def test_generator_end_to_end(tmp_path):
    module = _load_generator()

    state_dir = tmp_path / "state"
    for event in _history():
        append_history(state_dir, event)
    (state_dir / "turtlequant-positions.json").write_text(
        json.dumps({"nav": 1035.0, "total_pnl": 35.0, "positions": []})
    )
    output = tmp_path / "site" / "index.html"

    assert module.main(["--state-dir", str(state_dir), "--output", str(output)]) == 0

    page = output.read_text()
    assert "Shadow Trading" in page
    assert "+$35.00" in page
    assert "https://github.com/hollowc2/turtlequant" in page


def test_generator_shows_only_the_current_run(tmp_path):
    module = _load_generator()
    state_dir = tmp_path / "state"
    old_run = state_dir / "archive" / "20260510T120000Z"
    for event in _history():
        append_history(old_run, event)
    (old_run / "turtlequant-positions.json").write_text(json.dumps({"nav": 1035.0, "total_pnl": 35.0, "positions": []}))
    append_history(state_dir, _open("m-5", "2026-05-11T00:00:00+00:00"))
    append_history(state_dir, _close("m-5", "2026-05-11T06:00:00+00:00", -4.0))
    (state_dir / "turtlequant-positions.json").write_text(json.dumps({"nav": 996.0, "total_pnl": -4.0, "positions": []}))
    site = tmp_path / "site"

    assert module.main(["--state-dir", str(state_dir), "--output", str(site / "index.html")]) == 0

    page = (site / "index.html").read_text()
    assert "1 closed trades" in page and "-$4.00" in page and "Run started 2026-05-11" in page
    assert 'class="runs"' not in page and "all runs" not in page
    assert not (site / "runs").exists()


def test_no_runs_strip_without_archives():
    page = render_page(trades=[], open_positions=[], starting_nav=1000.0, generated_at=NOW)
    assert 'class="runs"' not in page


def test_side_column_shows_the_held_token():
    events = [{**_open("m-1", "2026-05-01T00:00:00+00:00"), "outcome": "NO"},
              _close("m-1", "2026-05-01T06:00:00+00:00", 20.0)]
    trades = build_closed_trades(events)
    positions = open_positions_from_state({"positions": [{
        "market_id": "m-2", "question": "q", "asset": "eth", "option_type": "barrier_down", "outcome": "NO",
        "strike": 2000.0, "entry_price": 0.7, "size_usd": 70.0, "token_size": 100.0,
    }]})

    page = render_page(trades=trades, open_positions=positions, starting_nav=1000.0, generated_at=NOW, mode="shadow")

    assert trades[0].outcome == "NO" and positions[0].outcome == "NO"
    assert page.count("<th class=\"l\">Side</th>") == 2
    assert page.count("<td class='l'>NO</td>") == 2
    assert build_closed_trades(_history())[0].outcome == "YES"  # legacy rows default to YES


def _write_live(live_dir, *, nav=100.0, risk=None):
    live_dir.mkdir(parents=True, exist_ok=True)
    (live_dir / "turtlequant-positions.json").write_text(
        json.dumps({"nav": nav, "total_pnl": nav - 100.0, "positions": []})
    )
    (live_dir / "turtlequant-risk.json").write_text(json.dumps(risk or {
        "wallet_collateral_usd": 101.61,
        "wallet_balance_at": "2026-11-16T23:52:00+00:00",
        "halt_reason": "",
        "entry_halt": "",
    }))


def test_live_portfolio_leads_the_page(tmp_path):
    module = _load_generator()
    state_dir = tmp_path / "state"
    for event in _history():
        append_history(state_dir, event)
    (state_dir / "turtlequant-positions.json").write_text(json.dumps({"nav": 1035.0, "total_pnl": 35.0, "positions": []}))
    _write_live(state_dir / "live-state")
    output = tmp_path / "site" / "index.html"

    assert module.main(["--state-dir", str(state_dir), "--output", str(output)]) == 0

    page = output.read_text()
    assert page.index('id="h-live"') < page.index("Shadow track record")
    assert "$101.61" in page and "No open live positions" in page
    assert 'href="strategy/"' in page
    # The live table must not pick up the shadow log's outcome filter.
    live_part = page[page.index('id="h-live"'):page.index('id="h-record"')]
    assert "data-outcome" not in live_part


def test_live_section_is_omitted_without_live_state(tmp_path):
    module = _load_generator()
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    output = tmp_path / "site" / "index.html"

    assert module.main(["--state-dir", str(state_dir), "--output", str(output)]) == 0

    page = output.read_text()
    assert 'id="h-live"' not in page and "Track record" in page


def test_live_halt_is_shown(tmp_path):
    module = _load_generator()
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    _write_live(state_dir / "live-state", risk={"halt_reason": "daily_loss"})
    output = tmp_path / "site" / "index.html"

    assert module.main(["--state-dir", str(state_dir), "--output", str(output)]) == 0
    assert "Entries paused" in output.read_text()


def test_inline_script_unchanged_by_live_section():
    from turtlequant.performance_page import LivePortfolio

    live = LivePortfolio(starting_nav=100.0, nav=100.0, trades=build_closed_trades(_history()),
                         open_positions=[], wallet_usd=None, wallet_at=None, halt="")
    plain = render_page(trades=[], open_positions=[], starting_nav=1000.0, generated_at=NOW)
    with_live = render_page(trades=[], open_positions=[], starting_nav=1000.0, generated_at=NOW, live=live)
    assert _inline_scripts(plain) == _inline_scripts(with_live)


def test_fee_correction_updates_trade_once_without_counting_funding():
    correction = {
        "event": "pnl_adjustment", "event_id": "fee:m-1", "market_id": "m-1",
        "original_pnl_base": 77555, "corrected_pnl_base": 225370, "pnl_delta_base": 147815,
    }
    events = [
        _open("m-1", "2026-05-01T00:00:00+00:00"),
        _close("m-1", "2026-05-01T06:00:00+00:00", 0.077555),
        {"event": "capital_adjustment", "nav_delta_base": 1610000},
        correction, correction.copy(),
    ]
    trades = build_closed_trades(events)
    assert len(trades) == 1
    assert trades[0].pnl == pytest.approx(0.225370)
    assert events[1]["pnl"] == 0.077555  # source ledger remains intact
    with pytest.raises(ValueError, match="one matching"):
        build_closed_trades([*events[:2], {**correction, "market_id": "unknown"}])


def test_live_mode_uses_only_live_money_for_summary_charts_and_strategy(tmp_path):
    module = _load_generator()
    shadow = tmp_path / "state"
    for event in _history():
        append_history(shadow, event)
    live = shadow / "live-state"
    _write_live(live, nav=103.489293, risk={"wallet_collateral_usd": 103.489293})
    (live / "turtlequant-positions.json").write_text(json.dumps({
        "nav": 103.489293, "total_pnl": 1.879293, "positions": [],
    }))
    events = [
        _open("live-1", "2026-05-01T00:00:00+00:00", question="Only real money"),
        _close("live-1", "2026-05-01T06:00:00+00:00", 0.077555),
        _open("live-2", "2026-05-02T00:00:00+00:00", size=5.579999),
        _close("live-2", "2026-05-03T00:00:00+00:00", 1.653923, price=1.0, reason="redeemed"),
        {"event": "pnl_adjustment", "event_id": "fees:live-1", "market_id": "live-1",
         "original_pnl_base": 77555, "corrected_pnl_base": 225370, "pnl_delta_base": 147815},
    ]
    for event in events:
        append_history(live, event)
    output = tmp_path / "site" / "index.html"
    assert module.main(["--state-dir", str(live), "--mode", "live", "--output", str(output)]) == 0
    page = output.read_text()
    assert "Live track record" in page and "$103.49" in page and "+$1.88" in page
    assert "$101.61" in page and "shadow" not in page.lower()
    data = json.loads(re.search(r'id="chart-data">(.*?)</script>', page, re.DOTALL).group(1))
    assert len(data["trades"]) == 2 and data["trades"][0]["question"] == "Only real money"
    assert sum(t["pnl"] for t in data["trades"]) == pytest.approx(1.879293)
    strategy = (output.parent / "strategy" / "index.html").read_text()
    assert "Best live trade" in strategy and "Redeemed at" in strategy
    assert "shadow" not in strategy.lower()
    plain = render_page(trades=[], open_positions=[], starting_nav=1000, generated_at=NOW)
    assert _inline_scripts(page) == _inline_scripts(plain)


def test_missing_live_state_preserves_published_page(tmp_path):
    module = _load_generator()
    output = tmp_path / "index.html"
    output.write_text("previous successful page")
    assert module.main(["--state-dir", str(tmp_path / "missing"), "--mode", "live",
                        "--output", str(output)]) == 1
    assert output.read_text() == "previous successful page"
