from __future__ import annotations

import importlib.util
import json
import sys
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

import turtlequant.vol_surface as vol_surface
from turtlequant.market_parser import MarketParams, OptionType
from turtlequant.vol_surface import IVPoint

_SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(_SCRIPTS))  # backfill_eval imports evaluate_models
_SPEC = importlib.util.spec_from_file_location("backfill_eval", _SCRIPTS / "backfill_eval.py")
backfill_eval = importlib.util.module_from_spec(_SPEC)
sys.modules["backfill_eval"] = backfill_eval
_SPEC.loader.exec_module(backfill_eval)


@pytest.mark.parametrize("option_type", ["C", "P"])
def test_implied_vol_round_trips_a_black76_price(option_type):
    forward, strike, t, sigma = 100_000.0, 110_000.0, 30 / 365, 0.55
    call = backfill_eval.black76_call(forward, strike, t, sigma)
    price = call if option_type == "C" else call - forward + strike
    assert backfill_eval.implied_vol(price, forward, strike, t, option_type) == pytest.approx(sigma, abs=1e-6)


def test_implied_vol_rejects_prices_outside_no_arbitrage_bounds():
    assert backfill_eval.implied_vol(0.0, 100.0, 90.0, 0.1, "C") is None  # below intrinsic
    assert backfill_eval.implied_vol(150.0, 100.0, 90.0, 0.1, "C") is None  # above forward


def test_frozen_clock_pins_and_restores_the_surface_clock():
    ts = datetime(2025, 6, 15, 12, tzinfo=UTC)
    with backfill_eval.frozen_clock(ts):
        assert vol_surface.time.time() == ts.timestamp()
        assert vol_surface.datetime.now(UTC) == ts
    assert vol_surface.time is time
    assert vol_surface.datetime is datetime


def _surface(ts: datetime) -> backfill_eval.HistoricalVolSurface:
    spot = 100_000.0
    points = []
    for days, fwd in ((14, 100_300.0), (45, 100_900.0)):
        expiry = ts + timedelta(days=days)
        for strike, iv in ((80_000, 0.62), (90_000, 0.56), (100_000, 0.50), (110_000, 0.48), (125_000, 0.52)):
            kind = "C" if strike >= fwd else "P"
            points.append(IVPoint(float(strike), expiry, iv, kind, moneyness=strike / spot, forward=fwd))
    vs = backfill_eval.HistoricalVolSurface("btc")
    vs._iv_points = points
    vs._forwards = {p.expiry.timestamp(): p.forward for p in points}
    vs._last_deribit_fetch = ts.timestamp()
    return vs


@pytest.mark.parametrize("kind", [OptionType.BARRIER, OptionType.BARRIER_DOWN])
def test_price_snapshot_depends_only_on_time_to_expiry(kind):
    """A surface and market shifted together in time price the same: no wall-clock reads leak in."""
    strike = 120_000.0 if kind == OptionType.BARRIER else 85_000.0
    prices = []
    for ts in (datetime(2024, 11, 10, tzinfo=UTC), datetime(2026, 3, 10, tzinfo=UTC)):
        params = MarketParams("btc", strike, ts + timedelta(days=30), kind)
        priced = backfill_eval.price_snapshot(_surface(ts), params, 100_000.0, ts)
        assert priced is not None and priced.smile is not None and priced.candidate is not None
        prices.append(priced)
    assert prices[0].legacy == pytest.approx(prices[1].legacy, rel=1e-9)
    assert prices[0].smile == pytest.approx(prices[1].smile, rel=1e-9)
    assert prices[0].candidate == pytest.approx(prices[1].candidate, rel=1e-9)
    assert 0.0 < prices[0].smile < 1.0


def test_snapshot_times_are_grid_aligned_inside_the_entry_window():
    expiry = datetime(2025, 7, 1, 4, tzinfo=UTC)
    start = datetime(2025, 6, 1, 4, tzinfo=UTC)
    market = backfill_eval.Market("1", "2025-06", MarketParams("btc", 1.0, expiry, OptionType.BARRIER), "t", 0.0, start)
    times = backfill_eval.snapshot_times(market, 4 * 3600, 168, 2160)
    assert times and all(int(t.timestamp()) % (4 * 3600) == 0 for t in times)
    assert times[0] > start
    assert (expiry - times[-1]) >= timedelta(hours=168)


def test_price_at_uses_the_last_point_no_older_than_two_hours():
    history = [(1000, 0.2), (5000, 0.3)]
    assert backfill_eval.price_at(history, datetime.fromtimestamp(4999, UTC)) == 0.2
    assert backfill_eval.price_at(history, datetime.fromtimestamp(5000, UTC)) == 0.3
    assert backfill_eval.price_at(history, datetime.fromtimestamp(5000 + 7201, UTC)) is None
    assert backfill_eval.price_at(history, datetime.fromtimestamp(999, UTC)) is None


class _FakeFetcher:
    def __init__(self, routes: dict[str, object]) -> None:
        self.routes = routes

    def get(self, url: str) -> object:
        for prefix, payload in self.routes.items():
            if url.startswith(prefix):
                return payload
        return {"events": []}


def _raw(market_id, question, description, start, prices=("1", "0")):
    return {
        "id": market_id, "question": question, "description": description, "startDate": start,
        "endDate": "2025-07-01T04:00:00Z", "closed": True, "umaResolutionStatus": "resolved",
        "outcomes": json.dumps(["Yes", "No"]), "clobTokenIds": json.dumps([f"y{market_id}", f"n{market_id}"]),
        "outcomePrices": json.dumps(list(prices)),
    }


def test_discover_markets_parses_past_events_and_counts_touches_per_market_rule():
    event = {
        "id": "9", "title": "What price will Bitcoin hit in June?", "endDate": "2025-07-01T04:00:00Z",
        "markets": [
            _raw("1", "Will Bitcoin reach $120,000 in June?", "from 00:00 AM ET on the first day", "2025-05-28T16:00:00Z"),
            _raw("2", "Will Bitcoin dip to $95,000 in June?", "from the creation of this market through",
                 "2025-06-12T16:17:00Z", ("0", "1")),
            _raw("3", "Will Bitcoin hit $1,000 or $3,000 first?", "", "2025-06-01T00:00:00Z"),
        ],
    }
    fetch = _FakeFetcher({
        f"{backfill_eval.GAMMA}/public-search?q=what%20price%20will%20Bitcoin%20hit%20in%20June": {"events": [event]},
        f"{backfill_eval.GAMMA}/events/9": event,
    })
    markets, skipped = backfill_eval.discover_markets(fetch, "btc", datetime(2026, 1, 1, tzinfo=UTC))
    by_id = {m.market_id: m for m in markets}
    assert set(by_id) == {"1", "2"} and skipped["not_a_barrier"] == 1
    assert by_id["1"].params.option_type == OptionType.BARRIER and by_id["1"].payout == 1.0
    assert by_id["1"].count_start == datetime(2025, 6, 1, 4, tzinfo=UTC)  # 00:00 ET (EDT)
    assert by_id["2"].params.option_type == OptionType.BARRIER_DOWN and by_id["2"].payout == 0.0
    assert by_id["2"].count_start == datetime(2025, 6, 12, 16, 17, tzinfo=UTC)
    assert all(m.event == "2025-06" for m in markets)


def test_bootstrap_by_event_reports_the_pooled_mean():
    trades = {"a": ("yes", 0.1), "b": ("yes", 0.3), "c": ("yes", -0.1)}
    mean, lo, hi = backfill_eval.bootstrap_by_event(trades, {"a": "e1", "b": "e1", "c": "e2"}, draws=500)
    assert mean == pytest.approx(0.1)
    assert lo <= mean <= hi
