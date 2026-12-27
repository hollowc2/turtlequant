"""Main-loop tests: Trader against a fake scanner, CLOB and spot source."""

from __future__ import annotations

import hashlib
import json
import logging
import re
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from turtlequant.clob_execution import ExecutionClient, FeeSchedule, OrderBook
from turtlequant.history import DIAGNOSTICS_JSONL, HISTORY_JSONL, MARKS_JSONL
from turtlequant.market_scanner import ActiveMarket
from turtlequant.order_intents import OrderIntentLedger
from turtlequant.position_manager import PositionManager, StatePersistenceError, make_position
from turtlequant.risk_controls import RiskControls
from turtlequant.trader import (
    MIN_ORDER_SHARE_BUFFER,
    Trader,
    TraderConfig,
    entry_limit_price,
    ev_exit_min_price,
    plan_entry,
)

SPOTS = {"BTCUSDT": 84_000.0, "ETHUSDT": 2_600.0}
# Same fd shape the live CLOB returns for crypto price markets (2026-09-24).
MARKET_INFO = {"t": [{"t": "yes-1"}], "mts": 0.01, "fd": {"r": 0.07, "e": 1, "to": True}, "v": "v1"}


class FakeScanner:
    def __init__(self, markets=(), resolution=None, quote=(0.0, 0.0)):
        self.markets = list(markets)
        self.resolution = resolution
        self.quote = quote
        self.markets_fetched_at = datetime.now(UTC)
        self.last_scan_counts = {"fetched": len(self.markets)}

    def get_active_markets(self):
        self.markets_fetched_at = datetime.now(UTC)
        return list(self.markets)

    def fetch_market_quote(self, _market_id):
        return self.quote

    def fetch_resolution(self, _market_id, _token_id="", outcome="YES"):
        if self.resolution is None:
            return None
        return 1.0 - self.resolution if outcome == "NO" else self.resolution  # resolution = YES payout


class FakeVol:
    def __init__(self, smile=None, source="deribit"):
        self._smile = smile  # (sigma, dsigma_dk, forward) or None
        self.last_source = source

    def get_iv(self, _spot, _strike, _expiry):
        return 0.60

    def smile(self, _spot, _strike, _expiry):
        return self._smile


class FakeClob:
    """YES book as given; the NO token ("no-1") mirrors it, as on the live CLOB."""

    def __init__(self, bids=((0.39, 500),), asks=((0.41, 500),), min_size=None, tick_size=""):
        self.bids, self.asks = bids, asks
        self.min_size = min_size  # the exchange's minimum order in shares; None = not reported
        self.tick_size = tick_size
        self.book_calls = 0
        self.tokens_booked: list[str] = []

    def get_order_book(self, token_id):
        self.book_calls += 1
        self.tokens_booked.append(token_id)
        bids, asks = self.bids, self.asks
        if token_id == "no-1":
            bids = tuple((round(1 - p, 6), s) for p, s in self.asks)
            asks = tuple((round(1 - p, 6), s) for p, s in self.bids)
        book = {
            "bids": [{"price": str(p), "size": str(s)} for p, s in bids],
            "asks": [{"price": str(p), "size": str(s)} for p, s in asks],
        }
        if self.min_size is not None:
            book["min_order_size"] = str(self.min_size)
        if self.tick_size:
            book["tick_size"] = self.tick_size
        return book

    def get_clob_market_info(self, _condition_id):
        return MARKET_INFO

    def get_balance_allowance(self, _params):
        # A funded wallet, so live entries reach the broker unless a test says otherwise.
        return {"balance": "10000000000", "allowances": {}}


class NoBookClob(FakeClob):
    """The CLOB has no book for the token, so the executor falls back to Gamma's quote."""

    def get_order_book(self, token_id):
        self.book_calls += 1
        exc = RuntimeError("No orderbook exists for the requested token id")
        exc.status_code = 404
        raise exc


def market(bid=0.39, ask=0.41, market_id="m-1", days=90):
    return ActiveMarket(
        market_id=market_id,
        condition_id="cond-1",
        question="Will the price of Bitcoin be above $80,000 on December 31?",
        yes_token_id="yes-1",
        no_token_id="no-1",
        yes_price=(bid + ask) / 2,
        bid=bid,
        ask=ask,
        spread=ask - bid,
        liquidity_usd=50_000.0,
        resolution_time=datetime.now(UTC) + timedelta(days=days),
    )


def make_trader(
    tmp_path: Path, *, mode="shadow", scanner=None, clob=None, dry_run=False, intents=None, executor=None,
    vol=None, **config,
):
    persist = not dry_run
    positions = PositionManager(starting_nav=1000.0, positions_file=tmp_path / "positions.json", persist=persist)
    return Trader(
        TraderConfig(execution_mode=mode, assets=("btc", "eth"), dry_run=dry_run, **config),
        state_dir=tmp_path,
        scanner=scanner or FakeScanner([market()]),
        vol_surfaces={"btc": vol or FakeVol(), "eth": vol or FakeVol()},
        positions=positions,
        risk=RiskControls.load(tmp_path, positions.current_nav, persist=persist),
        executor=executor or ExecutionClient(mode=mode, clob_client=clob or FakeClob()),
        intents=intents,
        spot_source=lambda symbols: {s: SPOTS[s] for s in symbols},
    )


def events(tmp_path: Path, name=HISTORY_JSONL) -> list[dict]:
    path = tmp_path / name
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


def kinds(tmp_path: Path, name=HISTORY_JSONL) -> list[str]:
    return [e["event"] for e in events(tmp_path, name)]


def hold(trader: Trader, *, entry_price=0.40, token_size=100.0, days=90, model_prob=0.52, strike=80_000.0):
    pos = make_position(
        market_id="m-1", question="Will the price of Bitcoin be above $80,000 on December 31?", asset="btc",
        strike=strike, expiry=datetime.now(UTC) + timedelta(days=days), option_type="european",
        yes_token_id="yes-1", yes_price=entry_price, size_usd=entry_price * token_size, model_prob=model_prob,
        token_size=token_size, condition_id="cond-1",
    )
    trader.positions.open_position(pos)
    trader.positions.confirm_fill("m-1", entry_price, fee_usd=0.0)
    return pos


def test_scan_enters_on_executable_edge_and_journals_it(tmp_path):
    trader = make_trader(tmp_path)

    stats = trader.scan()

    pos = trader.positions.get_position("m-1")
    assert pos is not None and pos.fill_confirmed
    assert pos.entry_price == pytest.approx(0.41)  # filled at the ask, not the mid
    assert pos.entry_fee_usd == pytest.approx(pos.token_size * 0.07 * 0.41 * 0.59)
    assert kinds(tmp_path) == ["order", "open"]
    assert kinds(tmp_path, DIAGNOSTICS_JSONL) == ["signal_evaluation", "shadow_quote", "scan_summary"]
    assert stats["executable_edge_candidates"] == 1 and stats["market_errors"] == 0


def test_paper_mode_skips_shadow_quote_diagnostics(tmp_path):
    trader = make_trader(tmp_path, mode="paper")

    trader.scan()

    assert trader.positions.has_position("m-1")
    assert "shadow_quote" not in kinds(tmp_path, DIAGNOSTICS_JSONL)


def test_ask_that_erases_the_edge_blocks_entry(tmp_path):
    # Mid 0.45 leaves a mid edge, but the 0.49 ask plus fee does not clear 5%.
    trader = make_trader(tmp_path, scanner=FakeScanner([market(bid=0.41, ask=0.49)]), clob=FakeClob(
        bids=((0.41, 500),), asks=((0.49, 500),)
    ))

    stats = trader.scan()

    assert not trader.positions.has_position("m-1")
    assert stats["ask_erased_edge"] == 1
    assert "open" not in kinds(tmp_path)


def test_reprice_exits_when_edge_reverses_and_starts_cooldown(tmp_path):
    trader = make_trader(tmp_path, clob=FakeClob(bids=((0.70, 500),), asks=((0.72, 500),)))
    hold(trader)

    trader.reprice_positions()  # model ~0.52 < 0.70 bid: edge reversed

    assert not trader.positions.has_position("m-1")
    close = [e for e in events(tmp_path) if e["event"] == "close"][0]
    assert close["reason"] == "edge_reversed" and close["yes_price"] == 0.70
    assert close["book_source"] == "clob"
    assert close["pnl"] == pytest.approx((0.70 - 0.40) * 100 - 100 * 0.07 * 0.70 * 0.30)
    assert trader.positions.closed_within("m-1", 3600)

    trader.scanner.markets = [market(bid=0.30, ask=0.31)]  # big edge again, but cooling down
    trader.scan()
    assert not trader.positions.has_position("m-1")


def test_exit_with_no_bids_holds_without_tripping_the_breaker(tmp_path, caplog):
    caplog.set_level(logging.INFO)
    trader = make_trader(tmp_path, clob=FakeClob(bids=(), asks=((0.05, 500),)))
    # Strike far above spot: the model says ~0, so the edge has decayed and
    # the bot wants out, but there is nobody to sell to.
    hold(trader, model_prob=0.9, strike=200_000.0)

    for _ in range(4):
        trader.reprice_positions()

    assert "[EXIT_UNFILLED]" in caplog.text
    assert trader.positions.has_position("m-1")
    assert trader.risk.consecutive_failures == 0
    assert trader.check_entry_gate(datetime.now(UTC))
    assert kinds(tmp_path) == []  # no order / failed_order spam every 30s


def fallback_trader(tmp_path, mode, **kwargs):
    """A trader whose CLOB has no books; live gets a real (allowed) executor and ledger."""
    clob = NoBookClob()
    if mode != "live":
        return make_trader(tmp_path, mode=mode, clob=clob, **kwargs)
    return make_trader(
        tmp_path, mode="live", clob=clob, intents=OrderIntentLedger(tmp_path / "intents.sqlite3"),
        executor=ExecutionClient(mode="live", allow_live=True, clob_client=clob), **kwargs,
    )


@pytest.mark.parametrize("mode", ["paper", "shadow", "live"])
def test_no_entry_on_a_fallback_book(tmp_path, mode):
    # Edge clears at Gamma's quote, but there is no CLOB book: the fallback
    # book's 1M shares at the ask are not liquidity anyone is offering.
    trader = fallback_trader(tmp_path, mode)

    stats = trader.scan()

    assert not trader.positions.has_position("m-1")
    assert stats["synthetic_book_skipped"] == 1 and stats["book_sources"] == {"synthetic": 1}
    assert kinds(tmp_path) == []  # no order, failed_order or open
    if mode != "live":
        assert trader.executor._client.book_calls == 1
    else:
        assert trader.intents.outstanding() == [] and trader.risk.consecutive_failures == 0
    if mode != "paper":
        quote = [e for e in events(tmp_path, DIAGNOSTICS_JSONL) if e["event"] == "shadow_quote"][0]
        assert quote["book_source"] == "synthetic" and quote["reason"] == "executable_edge"


@pytest.mark.parametrize("mode", ["paper", "shadow", "live"])
def test_no_exit_fill_on_a_fallback_book_holds_as_live_does(tmp_path, mode, caplog):
    caplog.set_level(logging.INFO)
    # Gamma bids 0.70 against a ~0.52 model: the exit rule wants out, but the
    # only book is the fallback one. Live refuses it before posting and holds.
    trader = fallback_trader(tmp_path, mode, scanner=FakeScanner([], quote=(0.70, 0.72)))
    hold(trader)

    for _ in range(3):
        trader.reprice_positions()
    stats = trader.scan()

    pos = trader.positions.get_position("m-1")
    assert pos is not None and pos.token_size == 100.0
    assert "[EXIT_UNFILLED]" in caplog.text and "real CLOB book" in caplog.text
    assert kinds(tmp_path) == []  # no order, close or failed_order
    assert trader.risk.consecutive_failures == 0
    assert stats["synthetic_book_exits_held"] == 3
    assert trader.scan()["synthetic_book_exits_held"] == 0  # reset per summary


def test_resolved_position_settles_at_payout(tmp_path):
    trader = make_trader(tmp_path, scanner=FakeScanner([], resolution=1.0))
    hold(trader, days=-1)

    trader.reprice_positions()

    assert not trader.positions.has_position("m-1")
    close = [e for e in events(tmp_path) if e["event"] == "close"][0]
    assert close["reason"] == "resolved" and close["pnl"] == pytest.approx((1.0 - 0.40) * 100)
    assert trader.risk.high_water == pytest.approx(1060.0)


def test_barrier_resolved_before_expiry_settles_without_waiting(tmp_path):
    # "Will Bitcoin dip to $85,000 in October?" resolved YES on 2026-10-05,
    # four weeks before expiry; the NO book 404'd and the bot marked it open.
    trader = make_trader(tmp_path, scanner=FakeScanner([], resolution=1.0))
    hold(trader, days=27)

    trader.reprice_positions()

    assert not trader.positions.has_position("m-1")
    close = [e for e in events(tmp_path) if e["event"] == "close"][0]
    assert close["reason"] == "resolved" and close["resolution_price"] == 1.0
    assert trader.executor._client.book_calls == 0  # no book fetch for a dead market


def test_barrier_resolved_before_expiry_is_held_for_redemption_live(tmp_path):
    clob = FakeClob()
    trader = make_trader(
        tmp_path, mode="live", scanner=FakeScanner([], resolution=0.0), clob=clob,
        executor=ExecutionClient(mode="live", allow_live=False, clob_client=clob),
    )
    hold(trader, days=27)

    trader.reprice_positions()

    pos = trader.positions.get_position("m-1")
    assert pos.status == "pending_redemption" and pos.resolution_price == 0.0
    assert kinds(tmp_path) == ["pending_redemption"]


class FakeRedemptions:
    def __init__(self, attempted):
        self.attempted = attempted
        self.runs = []

    def has_attempt(self, _pos):
        return self.attempted

    def run(self, *, execute, market_id):
        self.runs.append(market_id)
        return {market_id: "submitted"}


def _resolved_live_claim(tmp_path, token_size, redemptions=None):
    clob = FakeClob()
    trader = make_trader(
        tmp_path, mode="live", scanner=FakeScanner([], resolution=1.0), clob=clob,
        executor=ExecutionClient(mode="live", allow_live=False, clob_client=clob),
    )
    trader.redemptions = redemptions
    hold(trader, days=11, token_size=token_size, entry_price=0.309)
    trader.positions.mark_pending_redemption("m-1", 1.0)
    return trader


def test_live_dust_claim_awaiting_redemption_is_written_off(tmp_path):
    # Live 701502: 0.0065 shares of a YES that resolved at 1.0, left by an EV
    # exit. Redeeming costs more gas than the $0.0065 it pays, so it sat
    # pending for weeks and was re-planned on every reprice.
    trader = _resolved_live_claim(tmp_path, 0.006505, FakeRedemptions(attempted=False))

    trader.reprice_positions()

    assert not trader.positions.has_position("m-1")
    (close,) = [e for e in events(tmp_path) if e["event"] == "close"]
    assert close["reason"] == "dust_writeoff"
    assert close["pnl"] == pytest.approx(-0.309 * 0.006505)  # cost written off, payout never booked
    assert trader.redemptions.runs == []


def test_dust_claim_with_a_redemption_under_way_is_left_to_finish(tmp_path):
    trader = _resolved_live_claim(tmp_path, 0.006505, FakeRedemptions(attempted=True))

    trader.reprice_positions()

    assert trader.positions.get_position("m-1").status == "pending_redemption"
    assert trader.redemptions.runs == ["m-1"]
    assert "close" not in kinds(tmp_path)


def test_a_full_size_claim_still_waits_for_redemption(tmp_path):
    trader = _resolved_live_claim(tmp_path, 10.0, FakeRedemptions(attempted=False))

    trader.reprice_positions()

    assert trader.positions.get_position("m-1").status == "pending_redemption"
    assert trader.redemptions.runs == ["m-1"]


def test_unresolved_expired_position_waits(tmp_path):
    trader = make_trader(tmp_path, scanner=FakeScanner([], resolution=None))
    hold(trader, days=-1)

    trader.reprice_positions()

    assert trader.positions.has_position("m-1")
    assert "close" not in kinds(tmp_path)


def test_dry_run_scan_and_exit_write_nothing(tmp_path):
    trader = make_trader(tmp_path, dry_run=True, clob=FakeClob(bids=((0.70, 500),), asks=((0.72, 500),)))
    hold(trader)

    trader.reprice_positions()
    trader.scan()

    assert trader.positions.has_position("m-1")
    assert sorted(p.name for p in tmp_path.iterdir()) == []


def test_halt_file_blocks_entries_and_logs_the_gate_once(tmp_path):
    trader = make_trader(tmp_path)
    (tmp_path / "HALT").touch()

    trader.scan()
    trader.scan()

    assert not trader.positions.has_position("m-1")
    gate = [e for e in events(tmp_path) if e["event"] == "entry_gate"]
    assert [(e["halted"], e["reason"]) for e in gate] == [(True, "HALT file present")]

    (tmp_path / "HALT").unlink()
    trader.scan()
    assert trader.positions.has_position("m-1")
    assert [e["halted"] for e in events(tmp_path) if e["event"] == "entry_gate"] == [True, False]


def test_one_bad_market_is_a_data_error_not_a_broker_failure(tmp_path):
    bad = market(market_id="bad")
    bad.resolution_time = "not-a-datetime"  # makes this market throw during processing
    trader = make_trader(tmp_path, scanner=FakeScanner([bad, market()]))

    stats = trader.scan()

    assert stats["market_errors"] == 1
    assert trader.risk.consecutive_failures == 0
    assert trader.positions.has_position("m-1")  # the good market still traded


def test_plan_entry_prices_the_fee_into_the_edge(tmp_path):
    from turtlequant.clob_execution import DEFAULT_CRYPTO_FEE, BookLevel, OrderBook

    book = OrderBook("yes-1", bids=[BookLevel(0.39, 500)], asks=[BookLevel(0.41, 500)])
    positions = PositionManager(starting_nav=1000.0, positions_file=tmp_path / "p.json")

    plan = plan_entry(book, DEFAULT_CRYPTO_FEE, 0.55, 0.15, positions)

    assert plan.executable_price == pytest.approx(0.41 + 0.07 * 0.41 * 0.59)
    assert plan.edge == pytest.approx(0.55 - plan.executable_price)
    assert 1.0 <= plan.size_usd <= 100.0  # per-market cap: 10% of NAV
    assert plan.fill.complete


class AmbiguousLiveClob(FakeClob):
    """Live broker whose order POST times out; the order later shows as matched."""

    def __init__(self):
        super().__init__()
        self.orders_posted = 0

    def create_market_order(self, order_args):
        return order_args

    def post_order(self, _order, _order_type):
        self.orders_posted += 1
        raise TimeoutError("read timed out")


def test_live_ambiguous_buy_halts_entries_until_reconciled(tmp_path):
    ledger = OrderIntentLedger(tmp_path / "intents.sqlite3")
    clob = AmbiguousLiveClob()
    trader = make_trader(
        tmp_path, mode="live", intents=ledger, clob=clob,
        executor=ExecutionClient(mode="live", allow_live=True, clob_client=clob),
    )

    trader.scan()
    trader.scan()

    assert clob.orders_posted == 1  # the second scan must not buy again
    (intent,) = ledger.outstanding()
    assert intent.status == "submitted" and intent.order_id == ""
    assert trader.risk.entry_halt == "1 unreconciled order intent(s)"
    assert trader.risk.consecutive_failures == 1

    ledger.resolve(intent.id, "failed", "operator: no order at broker")
    trader.scan()
    assert clob.orders_posted == 2


class RejectingLiveClob(FakeClob):
    """Live broker that refuses every order, as the CLOB refused the first v2-market buy (2026-12-03)."""

    def __init__(self):
        super().__init__()
        self.orders_posted = 0

    def create_market_order(self, order_args):
        return order_args

    def post_order(self, _order, _order_type):
        self.orders_posted += 1
        exc = RuntimeError(
            "PolyApiException[status_code=400, error_message={'error': 'invalid POLY_1271 signature: "
            "signature does not match order hash'}]"
        )
        exc.status_code = 400
        raise exc


def test_live_rejected_buy_closes_its_intent_but_counts_as_a_broker_failure(tmp_path):
    ledger = OrderIntentLedger(tmp_path / "intents.sqlite3")
    clob = RejectingLiveClob()
    trader = make_trader(
        tmp_path, mode="live", intents=ledger, clob=clob,
        executor=ExecutionClient(mode="live", allow_live=True, clob_client=clob),
    )

    trader.scan()

    assert clob.orders_posted == 1
    assert ledger.outstanding() == []
    assert "unreconciled" not in trader.risk.entry_halt
    assert trader.risk.consecutive_failures == 1
    (failed,) = [e for e in events(tmp_path) if e["event"] == "failed_order"]
    assert "invalid POLY_1271 signature" in failed["error"]


def test_live_pre_send_rejection_closes_its_intent(tmp_path):
    ledger = OrderIntentLedger(tmp_path / "intents.sqlite3")
    clob = FakeClob(bids=((0.70, 500),), asks=((0.72, 500),))
    trader = make_trader(
        tmp_path, mode="live", intents=ledger, clob=clob,
        executor=ExecutionClient(mode="live", allow_live=False, clob_client=clob),  # refuses before sending
    )
    hold(trader)

    trader.reprice_positions()

    assert ledger.outstanding() == []
    assert trader.positions.has_position("m-1")
    assert trader.risk.consecutive_failures == 0


# A strong put skew around the 80k strike: the smile model prices "BTC above
# 80k" well above the legacy N(d2), so the edge flips relative to the mid.
SKEWED = (0.60, -0.00002, 84_500.0)


def test_legacy_pricing_is_the_default_and_logs_both_models(tmp_path):
    trader = make_trader(tmp_path, vol=FakeVol(smile=SKEWED))

    trader.scan()

    evaluation = [e for e in events(tmp_path, DIAGNOSTICS_JSONL) if e["event"] == "signal_evaluation"][0]
    assert evaluation["pricing_model"] == "legacy"
    assert evaluation["model_prob"] == evaluation["model_prob_legacy"]
    assert evaluation["model_prob_smile"] > evaluation["model_prob_legacy"]
    assert evaluation["forward"] == 84_500.0


def test_smile_pricing_changes_the_decision(tmp_path):
    # Mid 0.70: legacy (~0.52) sees no YES edge; the skewed smile does.
    quiet = make_trader(tmp_path / "legacy", vol=FakeVol(smile=SKEWED),
                        scanner=FakeScanner([market(bid=0.69, ask=0.71)]),
                        clob=FakeClob(bids=((0.69, 500),), asks=((0.71, 500),)))
    smile = make_trader(tmp_path / "smile", vol=FakeVol(smile=SKEWED), pricing_model="smile",
                        scanner=FakeScanner([market(bid=0.69, ask=0.71)]),
                        clob=FakeClob(bids=((0.69, 500),), asks=((0.71, 500),)))

    quiet.scan()
    smile.scan()

    assert not quiet.positions.has_position("m-1")
    assert smile.positions.has_position("m-1")
    assert smile.positions.get_position("m-1").model_prob_at_entry > 0.76


def test_model_consensus_prices_the_entry_on_the_lower_model(tmp_path):
    # Smile active and skewed to ~0.83; legacy ~0.52 still clears the 0.40 mid.
    trader = make_trader(tmp_path, vol=FakeVol(smile=SKEWED), pricing_model="smile", model_consensus=True)

    trader.scan()

    evaluation = [e for e in events(tmp_path, DIAGNOSTICS_JSONL) if e["event"] == "signal_evaluation"][0]
    assert evaluation["model_prob"] == evaluation["model_prob_legacy"] < evaluation["model_prob_smile"]
    pos = trader.positions.get_position("m-1")
    assert pos is not None and pos.model_prob_at_entry == pytest.approx(evaluation["model_prob_legacy"])


@pytest.mark.parametrize("smile", [(0.60, 0.00002, 84_500.0), None], ids=["smile_disagrees", "no_smile"])
def test_model_consensus_blocks_entries_the_smile_does_not_confirm(tmp_path, smile):
    # Legacy (~0.52) sees a 12pp edge over the 0.40 mid; the call-skewed smile
    # prices ~0.20, and without a smile there is nothing to agree with.
    trader = make_trader(tmp_path, vol=FakeVol(smile=smile), model_consensus=True)

    stats = trader.scan()

    assert not trader.positions.has_position("m-1")
    assert stats["consensus_blocked"] == 1 and stats["mid_edge_candidates"] == 0


def test_min_entry_hours_skips_short_dated_entries_but_still_marks_them(tmp_path):
    trader = make_trader(tmp_path, scanner=FakeScanner([market(days=3)]), min_entry_hours=168.0)

    stats = trader.scan()

    assert not trader.positions.has_position("m-1")
    assert stats["tenor_skipped"] == 1
    marks = [json.loads(line) for line in (tmp_path / MARKS_JSONL).read_text().splitlines()]
    assert [row["id"] for row in marks[0]["rows"]] == ["m-1"]

    trader.scanner.markets = [market(days=30)]
    trader.scan()
    assert trader.positions.has_position("m-1")


def test_max_entry_hours_skips_far_dated_entries_but_still_marks_them(tmp_path):
    trader = make_trader(tmp_path, scanner=FakeScanner([market(days=120)]), max_entry_hours=90 * 24.0)

    stats = trader.scan()

    assert not trader.positions.has_position("m-1")
    assert stats["tenor_skipped"] == 1
    marks = [json.loads(line) for line in (tmp_path / MARKS_JSONL).read_text().splitlines()]
    assert [row["id"] for row in marks[0]["rows"]] == ["m-1"]

    trader.scanner.markets = [market(days=30)]
    trader.scan()
    assert trader.positions.has_position("m-1")


def test_smile_mode_without_a_smile_does_not_enter(tmp_path):
    trader = make_trader(tmp_path, vol=FakeVol(smile=None), pricing_model="smile")

    stats = trader.scan()

    assert not trader.positions.has_position("m-1")
    assert stats["vol_blocked"] == 1


def test_stale_iv_blocks_entries_but_not_exits(tmp_path):
    trader = make_trader(tmp_path, vol=FakeVol(source="stale"),
                         clob=FakeClob(bids=((0.70, 500),), asks=((0.72, 500),)))
    stats = trader.scan()
    assert not trader.positions.has_position("m-1") and stats["vol_blocked"] == 1

    hold(trader)
    trader.reprice_positions()  # model ~0.52 < 0.70 bid: exits still run
    assert not trader.positions.has_position("m-1")


def test_default_delta_cap_fits_a_minimum_order_on_a_100_dollar_nav():
    # The 2026-11-18 BTC $65k YES: ~16.5 dollars of delta per dollar staked, a
    # 5-share minimum at a 0.549 limit. A 20% cap left $1.21, below the ~$2.88
    # minimum; the shipped cap must leave room for it.
    from turtlequant.trader import delta_headroom_usd, min_buy_usd

    cap_pct = float(re.search(r'MAX_ASSET_DELTA_PCT: "([\d.]+)"', (Path(__file__).resolve().parent.parent / "docker-compose.live.yml").read_text()).group(1))
    book = OrderBook(token_id="t", min_order_size=5.0)
    headroom = delta_headroom_usd(0.0, 16.5 * 0.53, 0.53, cap_pct * 100.0)
    assert headroom >= min_buy_usd(book, 0.549)
    assert delta_headroom_usd(0.0, 16.5 * 0.53, 0.53, 0.20 * 100.0) < min_buy_usd(book, 0.549)


def test_delta_headroom_limits_adding_and_allows_reducing():
    from turtlequant.trader import delta_headroom_usd

    assert delta_headroom_usd(0.0, 2.0, 0.5, 100.0) == pytest.approx(25.0)  # 50 shares * 2 = 100
    assert delta_headroom_usd(120.0, 2.0, 0.5, 100.0) == 0.0  # already past the cap
    assert delta_headroom_usd(120.0, -2.0, 0.5, 100.0) == pytest.approx(55.0)  # down to -100
    assert delta_headroom_usd(0.0, 2.0, 0.5, 0.0) == float("inf")  # off


def test_dollar_delta_sign_follows_the_bet(tmp_path):
    from turtlequant.market_parser import MarketParams, OptionType

    trader = make_trader(tmp_path)
    expiry = datetime.now(UTC) + timedelta(days=30)
    above = MarketParams("btc", 85_000.0, expiry, OptionType.EUROPEAN)
    dip = MarketParams("btc", 75_000.0, expiry, OptionType.BARRIER_DOWN)

    assert trader.dollar_delta_per_share(above, 84_000.0, trader.price(above, 84_000.0)) > 0
    assert trader.dollar_delta_per_share(dip, 84_000.0, trader.price(dip, 84_000.0)) < 0


def test_asset_caps_are_off_by_default_and_shrink_when_set(tmp_path):
    uncapped = make_trader(tmp_path / "a")
    uncapped.scan()
    full = uncapped.positions.get_position("m-1").size_usd
    assert full > 20

    capped = make_trader(tmp_path / "b", max_asset_exposure_pct=0.02)  # $20 of $1000 NAV
    capped.scan()
    assert capped.positions.get_position("m-1").size_usd == pytest.approx(20.0, rel=1e-6)
    assert capped.asset_risk["btc"]["gross_usd"] == pytest.approx(20.0, rel=1e-6)


def test_delta_cap_blocks_adding_to_a_full_book(tmp_path):
    trader = make_trader(tmp_path, max_asset_delta_pct=0.05)  # +-$50 of dollar delta
    trader.positions.open_position(make_position(
        market_id="held", question="q", asset="btc", strike=84_000.0,
        expiry=datetime.now(UTC) + timedelta(days=5), option_type="european", yes_token_id="t",
        yes_price=0.5, size_usd=100.0, model_prob=0.6, token_size=200.0,
    ))

    stats = trader.scan()

    assert trader.asset_risk["btc"]["delta_usd"] > 50  # the held ATM digital alone exceeds the cap
    assert not trader.positions.has_position("m-1")  # same-direction entry refused
    assert stats["asset_capped"] == 1
    saved = RiskControls.load(tmp_path, 1000.0).asset_risk
    assert saved["btc"]["delta_usd"] == pytest.approx(trader.asset_risk["btc"]["delta_usd"])


def test_kelly_shrink_sizes_toward_the_market(tmp_path):
    raw = make_trader(tmp_path / "raw")
    shrunk = make_trader(tmp_path / "half", kelly_shrink=0.5)
    at_market = make_trader(tmp_path / "zero", kelly_shrink=0.0)

    for trader in (raw, shrunk, at_market):
        trader.scan()

    assert shrunk.positions.get_position("m-1").size_usd < raw.positions.get_position("m-1").size_usd
    assert not at_market.positions.has_position("m-1")  # the mid has no edge over the ask


# Market at 0.70/0.72 while the model (~0.52) says YES is overpriced: a NO edge.
def _rich_yes():
    return FakeScanner([market(bid=0.70, ask=0.72)]), FakeClob(bids=((0.70, 500),), asks=((0.72, 500),))


def test_no_side_is_off_by_default(tmp_path):
    scanner, clob = _rich_yes()
    trader = make_trader(tmp_path, scanner=scanner, clob=clob)

    trader.scan()

    assert not trader.positions.has_position("m-1")


def test_no_side_buys_the_no_token_when_enabled(tmp_path):
    scanner, clob = _rich_yes()
    trader = make_trader(tmp_path, scanner=scanner, clob=clob, sides=("YES", "NO"))

    stats = trader.scan()

    pos = trader.positions.get_position("m-1")
    assert pos is not None and pos.outcome == "NO" and pos.token_id == "no-1"
    assert pos.yes_token_id == "yes-1"
    assert pos.entry_price == pytest.approx(0.30)  # NO ask = 1 - YES bid
    assert pos.model_prob_at_entry == pytest.approx(1 - 0.52, abs=0.02)
    assert "no-1" in clob.tokens_booked
    assert stats["no_side_candidates"] == 1
    opened = [e for e in events(tmp_path) if e["event"] == "open"][0]
    assert opened["outcome"] == "NO" and opened["token_id"] == "no-1"
    assert trader.asset_risk["btc"]["delta_usd"] < 0  # NO on "above 80k" is short BTC


def test_no_position_exits_on_the_no_book_and_settles_on_the_no_payout(tmp_path):
    scanner, clob = _rich_yes()
    trader = make_trader(tmp_path, scanner=scanner, clob=clob, sides=("YES", "NO"))
    trader.scan()
    assert trader.positions.get_position("m-1").outcome == "NO"

    # YES collapses to 0.20/0.22: the NO bid (0.78) is now far above P(NO) ~0.48.
    trader.executor._client.bids, trader.executor._client.asks = ((0.20, 500),), ((0.22, 500),)
    trader.reprice_positions()
    close = [e for e in events(tmp_path) if e["event"] == "close"][0]
    assert close["outcome"] == "NO" and close["yes_price"] == pytest.approx(0.78)
    assert close["pnl"] > 0

    settled = make_trader(tmp_path / "s", scanner=FakeScanner([], resolution=1.0), sides=("YES", "NO"))
    settled.positions.open_position(make_position(
        market_id="m-2", question="q", asset="btc", strike=80_000.0,
        expiry=datetime.now(UTC) - timedelta(hours=1), option_type="european", yes_token_id="yes-1",
        yes_price=0.30, size_usd=30.0, model_prob=0.5, token_size=100.0, outcome="NO", no_token_id="no-1",
    ))
    settled.reprice_positions()
    resolved = [e for e in events(tmp_path / "s") if e["event"] == "close"][0]
    assert resolved["resolution_price"] == 0.0  # YES won, so the NO token pays 0
    assert resolved["pnl"] == pytest.approx(-30.0 - 100 * 0.07 * 0.30 * 0.70)  # stake plus modelled entry fee


def test_ev_exit_rule_holds_decayed_edges_and_sells_rich_bids(tmp_path):
    decayed = FakeClob(bids=((0.45, 500),), asks=((0.47, 500),))  # model ~0.52: edge 0.07 of entry 0.5
    legacy = make_trader(tmp_path / "legacy", clob=decayed)
    ev = make_trader(tmp_path / "ev", clob=decayed, exit_rule="ev")
    for trader in (legacy, ev):
        hold(trader, model_prob=0.9)
        trader.reprice_positions()

    assert not legacy.positions.has_position("m-1")  # edge_decayed sold at 0.45 < model
    assert ev.positions.has_position("m-1")

    rich = make_trader(tmp_path / "rich", clob=FakeClob(bids=((0.70, 500),), asks=((0.72, 500),)), exit_rule="ev")
    hold(rich)
    rich.reprice_positions()
    close = [e for e in events(tmp_path / "rich") if e["event"] == "close"][0]
    assert close["reason"] == "ev_exit" and close["yes_price"] == 0.70


def test_ev_exit_rule_holds_when_the_vol_source_is_degraded(tmp_path):
    trader = make_trader(
        tmp_path, vol=FakeVol(source="realized"), clob=FakeClob(bids=((0.70, 500),), asks=((0.72, 500),)),
        exit_rule="ev",
    )
    hold(trader)

    trader.reprice_positions()

    assert trader.positions.has_position("m-1")


# ---------------------------------------------------------------------------
# "less than" (european_put) and "between" (range) markets
# ---------------------------------------------------------------------------

RANGE_Q = "Will the price of Bitcoin be between $82,000 and $86,000 on December 31?"
PUT_Q = "Will the price of Bitcoin be less than $80,000 on December 31?"


class StrikeVol(FakeVol):
    """IV and smile slope that change with the strike, so each range leg must use its own."""

    def get_iv(self, _spot, strike, _expiry):
        return 0.40 + strike / 400_000  # 82k: 0.605, 86k: 0.615

    def smile(self, _spot, strike, _expiry):
        return self.get_iv(_spot, strike, _expiry), -0.000004 * 80_000 / strike, 84_500.0


def priced_market(question, bid, ask, days=5):  # daily ladders are short-dated
    return replace(market(bid=bid, ask=ask, days=days), question=question)


@pytest.mark.parametrize("pricing_model", ["legacy", "smile"])
def test_range_is_the_difference_of_two_above_legs_each_at_its_own_strike(tmp_path, pricing_model):
    from turtlequant.market_parser import MarketParams, OptionType, parse_market
    from turtlequant.probability_engine import digital_probability, terminal_above_probability

    trader = make_trader(tmp_path, vol=StrikeVol(), pricing_model=pricing_model)
    expiry = datetime.now(UTC) + timedelta(days=30)
    params = parse_market(RANGE_Q, expiry)
    spot = 84_000.0

    pricing = trader.price(params, spot)

    T = (expiry - datetime.now(UTC)).total_seconds() / (365 * 86400)
    above = {k: digital_probability(spot, k, T, 0.40 + k / 400_000) for k in (82_000, 86_000)}
    skewed = {
        k: terminal_above_probability(84_500.0, k, T, 0.40 + k / 400_000, -0.000004 * 80_000 / k)
        for k in (82_000, 86_000)
    }
    assert pricing.legacy_prob == pytest.approx(above[82_000] - above[86_000], abs=1e-6)
    assert pricing.smile_prob == pytest.approx(skewed[82_000] - skewed[86_000], abs=1e-6)
    assert pricing.prob == (pricing.smile_prob if pricing_model == "smile" else pricing.legacy_prob)
    # Pricing both legs at the lower strike's IV gives a different number.
    one_vol = digital_probability(spot, 82_000, T, 0.605) - digital_probability(spot, 86_000, T, 0.605)
    assert abs(pricing.legacy_prob - one_vol) > 1e-4
    lo = trader.price(MarketParams("btc", 82_000.0, expiry, OptionType.EUROPEAN), spot)
    hi = trader.price(MarketParams("btc", 86_000.0, expiry, OptionType.EUROPEAN), spot)
    assert trader.dollar_delta_per_share(params, spot, pricing) == pytest.approx(
        trader.dollar_delta_per_share(MarketParams("btc", 82_000.0, expiry, OptionType.EUROPEAN), spot, lo)
        - trader.dollar_delta_per_share(MarketParams("btc", 86_000.0, expiry, OptionType.EUROPEAN), spot, hi)
    )


@pytest.mark.parametrize("pricing_model", ["legacy", "smile"])
def test_less_than_is_one_minus_above_under_each_model(tmp_path, pricing_model):
    from turtlequant.market_parser import MarketParams, OptionType, parse_market

    trader = make_trader(tmp_path, vol=StrikeVol(), pricing_model=pricing_model)
    expiry = datetime.now(UTC) + timedelta(days=30)

    put = trader.price(parse_market(PUT_Q, expiry), 84_000.0)
    above = trader.price(MarketParams("btc", 80_000.0, expiry, OptionType.EUROPEAN), 84_000.0)

    assert put.legacy_prob == pytest.approx(1 - above.legacy_prob)
    assert put.smile_prob == pytest.approx(1 - above.smile_prob)


@pytest.mark.parametrize("question", [RANGE_Q, PUT_Q])
def test_put_and_range_are_scored_but_not_entered_by_default(tmp_path, question):
    # Model ~0.26 (range) / ~0.25 (put) at 5 days against a 0.05 mid: a large YES edge.
    trader = make_trader(
        tmp_path, vol=StrikeVol(), scanner=FakeScanner([priced_market(question, 0.04, 0.06)]),
        clob=FakeClob(bids=((0.04, 500),), asks=((0.06, 500),)),
    )

    stats = trader.scan()

    assert not trader.positions.has_position("m-1")
    assert stats["score_only_blocked"] == 1 and stats["parsed_markets"] == 1
    assert stats["mid_edge_candidates"] == 0  # soak metrics see no candidate
    assert kinds(tmp_path, DIAGNOSTICS_JSONL) == ["scan_summary"]
    assert kinds(tmp_path) == []
    (row,) = json.loads((tmp_path / MARKS_JSONL).read_text().splitlines()[0])["rows"]
    if question == RANGE_Q:
        assert (row["t"], row["k"], row["k2"]) == ("range", 82_000.0, 86_000.0)
    else:
        assert row["t"] == "european_put" and "k2" not in row
    assert 0.1 < row["pl"] < 0.5 and 0.1 < row["ps"] < 0.5


def test_trade_put_range_flag_allows_range_entries_and_reprices_the_bracket(tmp_path):
    trader = make_trader(
        tmp_path, vol=StrikeVol(), scanner=FakeScanner([priced_market(RANGE_Q, 0.04, 0.06)]),
        clob=FakeClob(bids=((0.04, 50_000),), asks=((0.06, 50_000),)), trade_put_range=True,
    )

    trader.scan()

    pos = trader.positions.get_position("m-1")
    assert pos is not None and pos.option_type == "range" and pos.upper_strike == 86_000.0
    opened = [e for e in events(tmp_path) if e["event"] == "open"][0]
    assert opened["upper_strike"] == 86_000.0
    reloaded = PositionManager(starting_nav=1000.0, positions_file=tmp_path / "positions.json")
    assert reloaded.get_position("m-1").upper_strike == 86_000.0

    trader.reprice_positions()
    trader.scan()  # held: exit check on the range price; asset delta from both legs
    assert trader.reprice_errors == 0
    assert trader.asset_risk["btc"]["delta_usd"] != 0.0


def test_reconciled_range_buy_without_its_upper_strike_is_refused(tmp_path):
    from unittest.mock import MagicMock

    from turtlequant.order_intents import OrderIntent
    from turtlequant.order_reconciliation import ReconciliationError, reconcile_intent

    executor = MagicMock()
    executor.get_order.return_value = {"status": "matched", "makingAmount": "6", "takingAmount": "100"}
    executor.get_trades.return_value = [{
        "taker_order_id": "o-1", "status": "CONFIRMED", "trader_side": "TAKER",
        "size": "100", "price": "0.06", "fee_rate_bps": "700",
    }]
    executor.get_market_fee.return_value = None
    meta = {
        "question": RANGE_Q, "asset": "btc", "strike": 82_000.0, "expiry_iso": "2026-12-31T16:00:00+00:00",
        "option_type": "range", "model_prob": 0.26, "condition_id": "cond-1", "outcome": "YES",
    }
    positions = PositionManager(starting_nav=1000.0, positions_file=tmp_path / "positions.json")
    intent = OrderIntent(1, "m-1", "yes-1", "BUY", 6.0, "submitted", "o-1", meta)

    with pytest.raises(ReconciliationError, match="upper strike"):
        reconcile_intent(intent, executor, positions)
    assert not positions.has_position("m-1")

    reconcile_intent(replace(intent, metadata={**meta, "upper_strike": 86_000.0}), executor, positions)
    assert positions.get_position("m-1").upper_strike == 86_000.0


class FillingLiveClob(FakeClob):
    """Fills every live buy at the ask; reports ``balance`` pUSD (None = lookup fails)."""

    def __init__(self, balance, **book):
        super().__init__(**book)
        self.balance = balance
        self.amounts: list[float] = []

    def get_balance_allowance(self, _params):
        if self.balance is None:
            raise ConnectionError("balance endpoint down")
        return {"balance": str(int(self.balance * 1_000_000)), "allowances": {}}

    def create_market_order(self, order_args):
        return order_args

    def post_order(self, order_args, _order_type):
        self.amounts.append(order_args.amount)
        shares = order_args.amount / self.asks[0][0]
        return {
            "success": True, "status": "matched", "orderID": f"o-{len(self.amounts)}",
            "makingAmount": str(order_args.amount), "takingAmount": str(shares),
        }


def live_trader(tmp_path, clob, **config):
    return make_trader(
        tmp_path, mode="live", clob=clob, intents=OrderIntentLedger(tmp_path / "intents.sqlite3"),
        executor=ExecutionClient(mode="live", allow_live=True, clob_client=clob), **config,
    )


def test_live_buy_is_capped_by_the_wallet_not_bookkeeping_nav(tmp_path):
    # NAV says $1,000; the wallet holds $5 (the rest awaits redemption).
    clob = FillingLiveClob(balance=5.0)
    trader = live_trader(tmp_path, clob)

    stats = trader.scan()

    assert clob.amounts == [pytest.approx(5.0 * 0.98)]
    assert stats["wallet_capped"] == 1
    assert trader.positions.has_position("m-1")


def test_live_buy_skipped_when_wallet_balance_is_unknown(tmp_path):
    clob = FillingLiveClob(balance=None)
    trader = live_trader(tmp_path, clob)

    stats = trader.scan()

    assert clob.amounts == []
    assert stats["wallet_balance_unknown"] == 1
    assert trader.risk.consecutive_failures == 0  # nothing reached the broker


def test_live_buy_skipped_when_wallet_is_below_the_minimum(tmp_path):
    clob = FillingLiveClob(balance=0.50)
    trader = live_trader(tmp_path, clob)

    trader.scan()

    assert clob.amounts == [] and not trader.positions.has_position("m-1")


def test_live_scan_records_the_wallet_balance_for_the_exporter(tmp_path):
    clob = FillingLiveClob(balance=42.5)
    trader = live_trader(tmp_path, clob, scanner=FakeScanner([]))

    trader.scan()

    risk = json.loads((tmp_path / "turtlequant-risk.json").read_text())
    assert risk["wallet_collateral_usd"] == pytest.approx(42.5)
    assert datetime.fromisoformat(risk["wallet_balance_at"]) > datetime.now(UTC) - timedelta(minutes=1)
    reloaded = RiskControls.load(tmp_path, 1000.0)
    assert reloaded.wallet_collateral_usd == pytest.approx(42.5)
    assert reloaded.wallet_balance_at == risk["wallet_balance_at"]


def test_bad_wallet_balance_in_risk_state_does_not_block_startup(tmp_path):
    (tmp_path / "turtlequant-risk.json").write_text('{"high_water":100,"wallet_collateral_usd":"oops"}')

    risk = RiskControls.load(tmp_path, 100.0)

    assert risk.wallet_collateral_usd is None and risk.high_water == 100.0


def test_failed_wallet_read_keeps_the_last_balance_and_trades_on(tmp_path):
    clob = FillingLiveClob(balance=42.5)
    trader = live_trader(tmp_path, clob, scanner=FakeScanner([]))
    trader.scan()
    read_at = trader.risk.wallet_balance_at

    clob.balance = None
    trader.scan()

    risk = json.loads((tmp_path / "turtlequant-risk.json").read_text())
    assert risk["wallet_collateral_usd"] == pytest.approx(42.5)
    assert risk["wallet_balance_at"] == read_at  # its age shows the read is stale
    assert trader.risk.consecutive_failures == 0
    assert trader.check_entry_gate(trader.scanner.markets_fetched_at)


def test_shadow_scan_never_reads_the_wallet(tmp_path):
    class NoWalletClob(FakeClob):
        def get_balance_allowance(self, _params):
            raise AssertionError("shadow must not read the wallet")

    trader = make_trader(tmp_path, clob=NoWalletClob())

    trader.scan()

    assert trader.positions.has_position("m-1")
    risk = json.loads((tmp_path / "turtlequant-risk.json").read_text())
    assert risk["wallet_collateral_usd"] is None and risk["wallet_balance_at"] == ""


def test_open_event_records_nav_at_entry(tmp_path):
    trader = make_trader(tmp_path)

    trader.scan()

    (opened,) = [e for e in events(tmp_path) if e["event"] == "open"]
    assert opened["nav"] == pytest.approx(1000.0)


@pytest.mark.parametrize("mode", ["shadow", "live"])
def test_max_order_usd_caps_every_buy(tmp_path, mode):
    clob = FillingLiveClob(balance=1_000.0)
    trader = live_trader(tmp_path, clob, max_order_usd=3.0) if mode == "live" else make_trader(
        tmp_path, mode=mode, clob=clob, max_order_usd=3.0
    )

    trader.scan()

    (pos,) = trader.positions.all_positions()
    assert pos.size_usd == pytest.approx(3.0, abs=1e-4)


def kelly_entry(tmp_path):
    """USD size and limit price of the default market's entry when the book has no minimum."""
    trader = make_trader(tmp_path / "kelly")
    trader.scan()
    (pos,) = trader.positions.all_positions()
    evaluation = next(e for e in events(tmp_path / "kelly", DIAGNOSTICS_JSONL) if e["event"] == "signal_evaluation")
    return pos.size_usd, entry_limit_price(evaluation["model_prob"], trader.config.entry_threshold)


def min_size_costing(usd, limit_price):
    """A share minimum whose smallest accepted buy costs ``usd``."""
    return usd / (MIN_ORDER_SHARE_BUFFER * limit_price)


def test_buy_under_the_share_minimum_rounds_up_when_kelly_wants_half_of_it(tmp_path):
    kelly_usd, limit = kelly_entry(tmp_path)
    min_size = min_size_costing(1.5 * kelly_usd, limit)
    trader = make_trader(tmp_path, clob=FakeClob(min_size=min_size))

    stats = trader.scan()

    (pos,) = trader.positions.all_positions()
    assert pos.size_usd == pytest.approx(1.5 * kelly_usd)
    assert pos.token_size >= min_size  # still sellable at the ask it filled at
    assert stats["min_order_rounded"] == 1


def test_buy_far_under_the_share_minimum_is_skipped(tmp_path):
    kelly_usd, limit = kelly_entry(tmp_path)
    trader = make_trader(tmp_path, clob=FakeClob(min_size=min_size_costing(2.5 * kelly_usd, limit)))

    stats = trader.scan()

    assert trader.positions.all_positions() == []
    assert stats["below_min_order"] == 1


def test_rounding_up_never_breaks_a_cap(tmp_path):
    kelly_usd, limit = kelly_entry(tmp_path)
    trader = make_trader(
        tmp_path, clob=FakeClob(min_size=min_size_costing(1.5 * kelly_usd, limit)), max_order_usd=1.2 * kelly_usd
    )

    trader.scan()

    assert trader.positions.all_positions() == []


@pytest.mark.parametrize("mode", ["shadow", "live"])
def test_position_under_the_share_minimum_is_held_not_sold(tmp_path, mode, caplog):
    caplog.set_level(logging.INFO)
    # The bid is far over the model, so the bot wants out, but 4 shares is
    # under the exchange's 5-share minimum: a sell would be refused.
    clob = FillingLiveClob(balance=1_000.0, bids=((0.70, 500),), asks=((0.72, 500),), min_size=5)
    trader = live_trader(tmp_path, clob) if mode == "live" else make_trader(tmp_path, mode=mode, clob=clob)
    hold(trader, token_size=4.0)

    for _ in range(3):
        trader.reprice_positions()

    assert trader.positions.has_position("m-1")
    assert clob.amounts == []
    assert trader.risk.consecutive_failures == 0
    assert caplog.text.count("[EXIT_BELOW_MIN]") == 1
    assert "order" not in kinds(tmp_path)


def test_live_sale_leaving_dust_is_a_full_close(tmp_path):
    clob = FillingLiveClob(balance=1_000.0, bids=((0.70, 500),), asks=((0.72, 500),))
    clob.post_order = lambda args, _type: {  # the CLOB sells whole cents of shares
        "success": True, "status": "matched", "orderID": "o-1",
        "makingAmount": "99.99", "takingAmount": str(round(99.99 * 0.70, 6)),
    }
    trader = live_trader(tmp_path, clob)
    hold(trader, token_size=99.995)

    trader.reprice_positions()

    assert not trader.positions.has_position("m-1")
    close = [e for e in events(tmp_path) if e["event"] in ("close", "partial_close")]
    assert [e["event"] for e in close] == ["close"]
    assert close[0]["remaining_shares"] == 0.0


def test_legacy_dust_is_written_off_and_stops_blocking_entry(tmp_path):
    trader = make_trader(tmp_path, reentry_cooldown_secs=0)
    hold(trader, token_size=0.0079, entry_price=0.317)

    trader.reprice_positions()

    assert not trader.positions.has_position("m-1")
    (close,) = [e for e in events(tmp_path) if e["event"] == "close"]
    assert close["reason"] == "dust_writeoff"
    assert close["pnl"] == pytest.approx(-0.317 * 0.0079)

    trader.scan()
    assert trader.positions.get_position("m-1").token_size > 1


def test_in_process_recovery_writes_history_and_counts_the_daily_loss(tmp_path):
    class Broker:
        def get_order(self, order_id):
            assert order_id == "order-1"
            return {"status": "matched", "makingAmount": "10", "takingAmount": "4"}

        def get_trades(self, _params):
            return [{"taker_order_id": "order-1", "status": "CONFIRMED", "trader_side": "TAKER",
                     "size": "10", "price": "0.4", "fee_rate_bps": "700"}]

    ledger = OrderIntentLedger(tmp_path / "intents.sqlite3")
    trader = make_trader(
        tmp_path, mode="live", intents=ledger,
        executor=ExecutionClient(mode="live", allow_live=True, clob_client=Broker()),
    )
    trader.positions.open_position(make_position(
        "m-1", "q", "btc", 100_000, datetime.now(UTC) + timedelta(days=10), "european", "yes-1", 0.5, 10.0, 0.7, 20.0,
    ))
    intent = ledger.pending("m-1", "yes-1", "SELL", 20.0)
    ledger.submitted(intent, "order-1", {})

    trader.reconcile_in_process()

    assert kinds(tmp_path) == ["order", "partial_close", "intent_reconciled"]
    loss = -events(tmp_path)[1]["pnl"]
    assert loss > 0 and trader.risk.daily_realized_loss == pytest.approx(loss)
    assert ledger.outstanding() == []


def test_live_exit_that_fails_to_build_neither_halts_entries_nor_trips_the_breaker(tmp_path):
    class UnbuildableLiveClob(FakeClob):
        def create_market_order(self, _order_args):
            raise ValueError("invalid price (0.995), min: 0.01 - max: 0.99")

    ledger = OrderIntentLedger(tmp_path / "intents.sqlite3")
    clob = UnbuildableLiveClob(bids=((0.70, 500),), asks=((0.72, 500),))
    trader = make_trader(
        tmp_path, mode="live", intents=ledger, clob=clob,
        executor=ExecutionClient(mode="live", allow_live=True, clob_client=clob),
    )
    hold(trader)

    trader.reprice_positions()

    assert ledger.outstanding() == []
    assert trader.positions.has_position("m-1")
    assert trader.risk.consecutive_failures == 0


class SellingLiveClob(FakeClob):
    """Live broker that fills a sell at the best bid, and reports it on lookup."""

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.response: dict | None = None

    def create_market_order(self, order_args):
        return order_args

    def post_order(self, order_args, _order_type):
        price = self.bids[0][0]
        self.response = {
            "success": True, "status": "matched", "orderID": "sell-1",
            "makingAmount": str(order_args.amount), "takingAmount": str(order_args.amount * price),
        }
        return self.response

    def get_order(self, order_id):
        assert order_id == "sell-1"
        return self.response

    def get_trades(self, _params):
        shares = float(self.response["makingAmount"])
        return [{"taker_order_id": "sell-1", "status": "CONFIRMED", "trader_side": "TAKER",
                 "size": str(shares), "price": str(self.bids[0][0]), "fee_rate_bps": "700"}]


def test_live_exit_is_not_applied_twice_after_a_crash_before_the_journal_ack(tmp_path):
    from turtlequant.order_reconciliation import reconcile_outstanding

    ledger = OrderIntentLedger(tmp_path / "intents.sqlite3")
    clob = SellingLiveClob(bids=((0.70, 500),), asks=((0.72, 500),))
    trader = make_trader(
        tmp_path, mode="live", intents=ledger, clob=clob,
        executor=ExecutionClient(mode="live", allow_live=True, clob_client=clob),
    )
    hold(trader)

    class Killed(BaseException):
        """The process dies here; no handler runs."""

    def crash(_intent_id):
        raise Killed

    trader.intents.reconcile = crash
    with pytest.raises(Killed):
        trader.reprice_positions()
    nav_after_sale = json.loads((tmp_path / "positions.json").read_text())["nav"]

    # Restart: the state on disk already holds the sale; the intent is still outstanding.
    ledger = OrderIntentLedger(tmp_path / "intents.sqlite3")
    assert len(ledger.outstanding()) == 1
    restarted = PositionManager(starting_nav=1000.0, positions_file=tmp_path / "positions.json")
    assert not restarted.has_position("m-1")
    reconcile_outstanding(ledger, ExecutionClient(mode="live", allow_live=True, clob_client=clob), restarted, tmp_path)

    assert restarted.current_nav == nav_after_sale
    assert ledger.outstanding() == []
    assert [e["event"] for e in events(tmp_path) if e["event"] in ("close", "partial_close")] == ["close"]


def test_scan_evaluates_the_entry_gate_only_for_candidates(tmp_path):
    trader = make_trader(tmp_path, scanner=FakeScanner([market(market_id=f"m-{i}") for i in range(5)]),
                         entry_threshold=0.99)  # no market clears the edge
    calls = []
    real = trader.check_entry_gate
    trader.check_entry_gate = lambda at: calls.append(at) or real(at)

    trader.scan()

    assert len(calls) == 1  # scan()'s own evaluation, for the log and the exporter


def test_marks_write_a_market_description_once_a_day_but_research_gets_it_every_time(tmp_path):
    rules = "This market resolves Yes if the Binance BTC/USDT 1 minute candle ..."
    held = market()
    held.raw = {**held.raw, "description": rules}
    trader = make_trader(tmp_path, scanner=FakeScanner([held]), entry_threshold=0.99, marks_interval_secs=1)
    submitted = []
    trader.research_submit = submitted.append

    trader.scan()
    trader._last_marks_at = 0.0  # next scan is due for a snapshot
    trader.scan()

    first, second = (s["rows"][0]["contract"] for s in events(tmp_path, MARKS_JSONL))
    digest = hashlib.sha256(rules.encode()).hexdigest()
    assert first["description"] == rules and first["description_sha256"] == digest
    assert "description" not in second and second["description_sha256"] == digest
    assert [s["rows"][0]["contract"]["description"] for s in submitted] == [rules, rules]

    trader._descriptions_written["m-1"] = (digest, 0.0)  # a day later: written again
    trader._last_marks_at = 0.0
    trader.scan()
    assert events(tmp_path, MARKS_JSONL)[2]["rows"][0]["contract"]["description"] == rules


def test_ev_exit_min_price_solves_fee_floor_and_rounds_up_to_tick():
    fee = FeeSchedule(rate=0.07, exponent=1.0)
    floor = ev_exit_min_price(0.50, 0.01, fee, tick_size="0.01")
    assert floor == pytest.approx(0.53)
    assert floor - fee.fee(1.0, floor) >= 0.51
    assert 0.52 - fee.fee(1.0, 0.52) < 0.51  # one tick lower would violate EV bar

    assert ev_exit_min_price(0.50, 0.01, FeeSchedule(0.0, 1.0), tick_size="0.01") == pytest.approx(0.51)
    assert ev_exit_min_price(0.99, 0.02, fee, tick_size="0.01") is None


def test_ev_exit_never_sweeps_below_ev_floor(tmp_path):
    # Model ~0.52, margin 0.01 -> EV floor ~0.55. Top bid is rich (0.65 for 10 shares),
    # second bid is a 0.30 cliff. EV exit must take only the 10 rich shares and hold the rest.
    clob = FakeClob(bids=((0.65, 10), (0.30, 500)), asks=((0.67, 500),), min_size=5, tick_size="0.01")
    trader = make_trader(tmp_path, clob=clob, exit_rule="ev")
    hold(trader, entry_price=0.50, token_size=20.0)

    trader.reprice_positions()

    pos = trader.positions.get_position("m-1")
    assert pos is not None and pos.token_size == pytest.approx(10.0)
    partial = [e for e in events(tmp_path) if e["event"] == "partial_close"][0]
    assert partial["yes_price"] == pytest.approx(0.65)
    assert partial["filled_shares"] == pytest.approx(10.0)


def test_ev_exit_holds_when_fillable_depth_at_floor_is_below_min_order_size(tmp_path):
    clob = FakeClob(bids=((0.65, 2), (0.30, 500)), asks=((0.67, 500),), min_size=5, tick_size="0.01")
    trader = make_trader(tmp_path, clob=clob, exit_rule="ev")
    hold(trader, entry_price=0.50, token_size=20.0)

    trader.reprice_positions()

    pos = trader.positions.get_position("m-1")
    assert pos is not None and pos.token_size == pytest.approx(20.0)
    assert [e for e in events(tmp_path) if e["event"] in ("order", "close", "partial_close")] == []
    assert trader.risk.consecutive_failures == 0


def test_scan_skips_pending_redemption_position(tmp_path):
    clob = FakeClob(bids=((0.95, 500),), asks=((0.96, 500),))
    trader = make_trader(tmp_path, scanner=FakeScanner([market(bid=0.95, ask=0.96)]), clob=clob, exit_rule="ev")
    hold(trader)
    trader.positions.mark_pending_redemption("m-1", 1.0)

    trader.scan()

    assert clob.book_calls == 0
    pos = trader.positions.get_position("m-1")
    assert pos is not None and pos.status == "pending_redemption"
    assert [e for e in events(tmp_path) if e["event"] in ("order", "close", "partial_close")] == []


def test_reconcile_in_process_resets_consecutive_failures_on_recovered_fill(tmp_path):
    class Broker:
        def get_order(self, order_id):
            assert order_id == "order-1"
            return {"status": "matched", "makingAmount": "10", "takingAmount": "4"}

        def get_trades(self, _params):
            return [{"taker_order_id": "order-1", "status": "CONFIRMED", "trader_side": "TAKER",
                     "size": "10", "price": "0.4", "fee_rate_bps": "700"}]

    ledger = OrderIntentLedger(tmp_path / "intents.sqlite3")
    trader = make_trader(
        tmp_path, mode="live", intents=ledger,
        executor=ExecutionClient(mode="live", allow_live=True, clob_client=Broker()),
    )
    trader.positions.open_position(make_position(
        "m-1", "q", "btc", 100_000, datetime.now(UTC) + timedelta(days=10), "european", "yes-1", 0.5, 10.0, 0.7, 20.0,
    ))
    intent = ledger.pending("m-1", "yes-1", "SELL", 20.0)
    ledger.submitted(intent, "order-1", {})
    trader.risk.record_failure("ambiguous timeout")
    assert trader.risk.consecutive_failures == 1

    trader.reconcile_in_process()

    assert trader.risk.consecutive_failures == 0
    assert trader.risk.halt_reason == ""


def test_bot_run_pass_catches_transient_errors_and_default_max_iv_age():
    import importlib.util

    script = Path(__file__).resolve().parents[1] / "scripts" / "turtlequant_bot.py"
    spec = importlib.util.spec_from_file_location("turtlequant_bot_script", script)
    bot = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(bot)

    assert bot.DEFAULT_MAX_IV_AGE_SECS == 900.0
    bot._run_pass("scan", lambda: (_ for _ in ()).throw(RuntimeError("transient spot failure")))
    with pytest.raises(StatePersistenceError):
        bot._run_pass("scan", lambda: (_ for _ in ()).throw(StatePersistenceError("disk full")))


def test_rounding_up_into_worse_ask_recomputes_edge_and_rejects(tmp_path):
    kelly_usd, limit = kelly_entry(tmp_path / "probe")
    # Top ask covers raw/preliminary Kelly cleanly at 0.41; rounding up to 1.8x Kelly
    # walks into the 0.75 second ask and drags the fee-inclusive edge below 5%.
    top_shares = (1.25 * kelly_usd) / 0.41
    clob = FakeClob(
        bids=((0.39, 500),),
        asks=((0.41, top_shares), (0.75, 500)),
        min_size=min_size_costing(1.8 * kelly_usd, limit),
    )
    trader = make_trader(tmp_path, clob=clob)

    stats = trader.scan()

    assert not trader.positions.has_position("m-1")
    assert stats["min_order_rounded"] == 1
    assert stats["ask_erased_edge"] == 1
    sig = [e for e in events(tmp_path, DIAGNOSTICS_JSONL) if e["event"] == "signal_evaluation"][0]
    assert sig["ask_erased_edge"] is True
    assert sig["executable_price"] > 0.47


def test_scan_ranks_stronger_faster_candidate_ahead_of_earlier_listed_market(tmp_path):
    # Listed first: longer hold (80d) and smaller edge (ask 0.44).
    # Listed second: shorter hold (10d) and bigger edge (ask 0.34).
    slow = market(bid=0.42, ask=0.44, market_id="m-slow", days=80)
    slow.yes_token_id, slow.no_token_id = "yes-slow", "no-slow"
    fast = market(bid=0.32, ask=0.34, market_id="m-fast", days=10)
    fast.yes_token_id, fast.no_token_id = "yes-fast", "no-fast"

    class MultiBookClob(FakeClob):
        def get_order_book(self, token_id):
            if token_id == "yes-slow":
                return {"bids": [{"price": "0.42", "size": "500"}], "asks": [{"price": "0.44", "size": "500"}]}
            return {"bids": [{"price": "0.32", "size": "500"}], "asks": [{"price": "0.34", "size": "500"}]}

    # Asset exposure cap leaves room for one ~$20 position: m-fast must win it.
    trader = make_trader(
        tmp_path,
        scanner=FakeScanner([slow, fast]),
        clob=MultiBookClob(),
        max_asset_exposure_pct=0.025,  # $25 cap on $1000 NAV
        max_order_usd=25.0,
    )

    trader.scan()

    assert trader.positions.has_position("m-fast")
    assert not trader.positions.has_position("m-slow")


def test_expiry_cap_shrinks_entry_instead_of_binary_rejecting(tmp_path):
    expiry = datetime.now(UTC) + timedelta(days=90)
    m = market(bid=0.39, ask=0.41, market_id="m-2", days=90)
    m.resolution_time = expiry
    trader = make_trader(tmp_path, scanner=FakeScanner([m]))
    # Existing position consumes $120 of the $150 (15% of $1000) per-expiry cap,
    # leaving $30 headroom. Uncapped Kelly wants ~$42 -> shrink to $30 instead of skipping.
    trader.positions.open_position(make_position(
        market_id="m-existing", question="q", asset="btc", strike=90_000, expiry=expiry,
        option_type="european", yes_token_id="yes-old", yes_price=0.5, size_usd=120.0, model_prob=0.6,
    ))

    trader.scan()

    pos = trader.positions.get_position("m-2")
    assert pos is not None
    assert pos.size_usd == pytest.approx(30.0)


def test_max_order_usd_caps_preliminary_walk_on_thin_top_of_book(tmp_path):
    # Top ask has $15 at 0.41 (healthy ~9% edge); second ask is 0.65 (no edge).
    # Uncapped Kelly (~$45) would walk into 0.65 and abort; max_order_usd=$10 must fill cleanly at 0.41.
    clob = FakeClob(bids=((0.39, 500),), asks=((0.41, 15.0 / 0.41), (0.65, 500)))
    trader = make_trader(tmp_path, clob=clob, max_order_usd=10.0)

    trader.scan()

    pos = trader.positions.get_position("m-1")
    assert pos is not None
    assert pos.size_usd == pytest.approx(10.0)
    assert pos.entry_price == pytest.approx(0.41)
