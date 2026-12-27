from turtlequant.order_intents import OrderIntentLedger
from turtlequant.order_reconciliation import ReconciliationError, reconcile_intent, reconcile_outstanding
from turtlequant.clob_execution import ExecutionClient
from turtlequant.history import load_history
from turtlequant.performance_page import build_realized_exits
from turtlequant.position_manager import PositionManager, make_position
from datetime import UTC, datetime

import pytest


def test_intents_survive_restart_until_explicitly_reconciled(tmp_path):
    path = tmp_path / "order-intents.sqlite3"
    ledger = OrderIntentLedger(path)
    intent_id = ledger.pending("market", "token", "BUY", 10.0)
    ledger.submitted(intent_id, "order-1", {"status": "matched"})

    restarted = OrderIntentLedger(path)
    assert restarted.outstanding()[0].order_id == "order-1"
    restarted.reconcile(intent_id)
    assert restarted.outstanding() == []


class _Broker:
    def __init__(self, order, trades=None):
        self.order = order
        self.trades = trades or []

    def get_order(self, order_id):
        assert order_id == "order-1"
        return self.order

    def get_trades(self, _params):
        return self.trades


def _trade(size, price, fee_rate_bps="700"):
    return {
        "taker_order_id": "order-1", "status": "CONFIRMED",
        "trader_side": "TAKER", "size": size, "price": price,
        "fee_rate_bps": fee_rate_bps,
    }


def test_recovery_rebuilds_confirmed_buy_from_broker_order(tmp_path):
    ledger = OrderIntentLedger(tmp_path / "intents.sqlite3")
    intent = ledger.pending("market", "token", "BUY", 10.0, {
        "question": "Will BTC rise?", "asset": "btc", "strike": 100_000,
        "expiry_iso": "2026-08-01T00:00:00+00:00", "option_type": "european", "model_prob": 0.7,
    })
    ledger.submitted(intent, "order-1", {})
    broker = _Broker(
        {"status": "matched", "makingAmount": "9", "takingAmount": "20"},
        [_trade("20", "0.45")],
    )
    positions = PositionManager(positions_file=tmp_path / "positions.json")

    reconcile_outstanding(ledger, ExecutionClient(clob_client=broker), positions, tmp_path)

    pos = positions.get_position("market")
    assert pos and (pos.entry_price, pos.size_usd, pos.token_size, pos.fill_confirmed) == (0.45, 9.0, 20.0, True)
    assert pos.entry_fee_usd == 0.3465
    assert ledger.outstanding() == []


def test_recovery_applies_confirmed_sell_without_estimates(tmp_path):
    ledger = OrderIntentLedger(tmp_path / "intents.sqlite3")
    positions = PositionManager(positions_file=tmp_path / "positions.json")
    positions.open_position(make_position("market", "q", "btc", 100_000, datetime(2026, 8, 1, tzinfo=UTC), "european", "token", 0.5, 10, 0.7, 20))
    intent = ledger.pending("market", "token", "SELL", 20)
    ledger.submitted(intent, "order-1", {})
    broker = _Broker(
        {"status": "matched", "makingAmount": "10", "takingAmount": "4"},
        [_trade("10", "0.4")],
    )

    reconcile_outstanding(ledger, ExecutionClient(clob_client=broker), positions, tmp_path)

    assert positions.get_position("market").token_size == 10
    assert ledger.outstanding() == []


def test_recovered_buy_writes_its_order_and_open_events(tmp_path):
    ledger = OrderIntentLedger(tmp_path / "intents.sqlite3")
    intent = ledger.pending("market", "token", "BUY", 10.0, {
        "question": "Will BTC rise?", "asset": "btc", "strike": 100_000,
        "expiry_iso": "2026-08-01T00:00:00+00:00", "option_type": "european", "model_prob": 0.7,
    })
    ledger.submitted(intent, "order-1", {})
    broker = _Broker({"status": "matched", "makingAmount": "9", "takingAmount": "20"}, [_trade("20", "0.45")])
    positions = PositionManager(positions_file=tmp_path / "positions.json")

    reconcile_outstanding(ledger, ExecutionClient(clob_client=broker), positions, tmp_path)

    order, opened = load_history(tmp_path)
    assert (order["event"], order["side"], order["success"], order["filled_usd"]) == ("order", "BUY", True, 9.0)
    assert (opened["event"], opened["size_usd"], opened["filled_shares"], opened["yes_price"]) == ("open", 9.0, 20.0, 0.45)
    assert opened["reason"] == "broker_recovery"


def test_recovered_sell_writes_a_partial_close_with_its_pnl(tmp_path):
    ledger = OrderIntentLedger(tmp_path / "intents.sqlite3")
    positions = PositionManager(positions_file=tmp_path / "positions.json")
    positions.open_position(make_position("market", "q", "btc", 100_000, datetime(2026, 8, 1, tzinfo=UTC), "european", "token", 0.5, 10, 0.7, 20))
    intent = ledger.pending("market", "token", "SELL", 20)
    ledger.submitted(intent, "order-1", {})
    broker = _Broker({"status": "matched", "makingAmount": "10", "takingAmount": "4"}, [_trade("10", "0.4")])
    nav = positions.current_nav

    reconcile_outstanding(ledger, ExecutionClient(clob_client=broker), positions, tmp_path)

    order, sold = load_history(tmp_path)
    assert (order["event"], order["side"], order["filled_shares"]) == ("order", "SELL", 10.0)
    assert (sold["event"], sold["filled_shares"], sold["remaining_shares"]) == ("partial_close", 10.0, 10.0)
    assert sold["pnl"] < 0 and sold["pnl"] == pytest.approx(positions.current_nav - nav)
    assert [e.pnl for e in build_realized_exits(load_history(tmp_path))] == [sold["pnl"]]


def test_recovery_retry_after_a_crash_never_applies_a_sell_twice(tmp_path):
    ledger = OrderIntentLedger(tmp_path / "intents.sqlite3")
    positions = PositionManager(positions_file=tmp_path / "positions.json")
    positions.open_position(make_position("market", "q", "btc", 100_000, datetime(2026, 8, 1, tzinfo=UTC), "european", "token", 0.5, 10, 0.7, 20))
    intent_id = ledger.pending("market", "token", "SELL", 20)
    ledger.submitted(intent_id, "order-1", {})
    broker = _Broker({"status": "matched", "makingAmount": "10", "takingAmount": "4"}, [_trade("10", "0.4")])
    (intent,) = ledger.outstanding()

    # Crash after the state commit, before history and the journal ack.
    first, applied = reconcile_intent(intent, ExecutionClient(clob_client=broker), positions)
    assert applied
    restarted = PositionManager(positions_file=tmp_path / "positions.json")
    reconcile_outstanding(ledger, ExecutionClient(clob_client=broker), restarted, tmp_path)

    assert restarted.get_position("market").token_size == 10
    assert [e["event"] for e in load_history(tmp_path)] == ["order", "partial_close"]
    assert load_history(tmp_path)[1]["pnl"] == first[1]["pnl"]
    assert ledger.outstanding() == []


def test_recovery_blocks_ambiguous_order_without_local_mutation(tmp_path):
    ledger = OrderIntentLedger(tmp_path / "intents.sqlite3")
    intent = ledger.pending("market", "token", "BUY", 10.0, {})
    ledger.submitted(intent, "order-1", {})
    positions = PositionManager(positions_file=tmp_path / "positions.json")

    try:
        reconcile_outstanding(ledger, ExecutionClient(clob_client=_Broker({"status": "live"})), positions, tmp_path)
    except ReconciliationError:
        pass
    else:
        raise AssertionError("ambiguous broker order must block recovery")
    assert positions.get_position("market") is None
    assert len(ledger.outstanding()) == 1


def test_ledger_migrates_old_schema_and_supports_terminal_states(tmp_path):
    import sqlite3

    import pytest

    path = tmp_path / "old.sqlite3"
    db = sqlite3.connect(path)
    db.execute(
        """CREATE TABLE order_intent (
            id INTEGER PRIMARY KEY, market_id TEXT NOT NULL, token_id TEXT NOT NULL,
            side TEXT NOT NULL CHECK(side IN ('BUY', 'SELL')),
            requested REAL NOT NULL CHECK(requested > 0),
            status TEXT NOT NULL CHECK(status IN ('pending', 'submitted', 'reconciled')),
            order_id TEXT NOT NULL DEFAULT '', response TEXT NOT NULL DEFAULT '')"""
    )
    db.execute("INSERT INTO order_intent (market_id, token_id, side, requested, status) VALUES ('m1','t','BUY',5,'pending')")
    db.execute("INSERT INTO order_intent (market_id, token_id, side, requested, status) VALUES ('m2','t','SELL',5,'submitted')")
    db.commit()
    db.close()

    ledger = OrderIntentLedger(path)
    assert [i.market_id for i in ledger.outstanding()] == ["m1", "m2"]
    assert [i.id for i in ledger.outstanding("m2")] == [2]

    ledger.fail(1, "live order requires a real CLOB book")
    ledger.resolve(2, "cancelled", "operator: cancelled unfilled at broker")
    assert ledger.outstanding() == []
    with pytest.raises(ValueError):
        ledger.resolve(2, "failed", "already terminal")
    with pytest.raises(ValueError):
        ledger.resolve(1, "pending", "not terminal")
    assert OrderIntentLedger(path).outstanding() == []  # reopen: no second migration


def test_recovery_fee_uses_market_fee_schedule_over_trade_base_fee(tmp_path):
    ledger = OrderIntentLedger(tmp_path / "intents.sqlite3")
    intent = ledger.pending("market", "token", "BUY", 10.0, {
        "question": "Will BTC rise?", "asset": "btc", "strike": 100_000,
        "expiry_iso": "2026-08-01T00:00:00+00:00", "option_type": "european", "model_prob": 0.7,
        "condition_id": "cond-1",
    })
    ledger.submitted(intent, "order-1", {})

    class _BrokerWithMarketInfo(_Broker):
        def get_clob_market_info(self, condition_id):
            assert condition_id == "cond-1"
            return {"t": [{"t": "token"}], "mts": 0.01, "fd": {"r": 0.07, "e": 1, "to": True}}

    broker = _BrokerWithMarketInfo(
        {"status": "matched", "makingAmount": "9", "takingAmount": "20"},
        [_trade("20", "0.45", fee_rate_bps="1000")],  # base fee, not the taker rate
    )
    positions = PositionManager(positions_file=tmp_path / "positions.json")

    reconcile_outstanding(ledger, ExecutionClient(clob_client=broker), positions, tmp_path)

    assert positions.get_position("market").entry_fee_usd == 0.3465  # 20 * 0.07 * 0.45 * 0.55


def test_order_intents_cli_lists_and_resolves(tmp_path, capsys):
    import importlib.util
    from pathlib import Path

    script = Path(__file__).resolve().parents[1] / "scripts" / "order_intents.py"
    spec = importlib.util.spec_from_file_location("order_intents_cli", script)
    cli = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(cli)
    ledger = OrderIntentLedger(tmp_path / cli.LEDGER_FILE)
    intent = ledger.pending("market", "token", "BUY", 10.0)

    assert cli.main(["--state-dir", str(tmp_path), "list"]) == 0
    assert f"{intent}\tpending\tBUY" in capsys.readouterr().out
    assert cli.main(["--state-dir", str(tmp_path), "resolve", str(intent), "failed", "no order at broker"]) == 0
    assert OrderIntentLedger(tmp_path / cli.LEDGER_FILE).outstanding() == []
    assert cli.main(["--state-dir", str(tmp_path), "resolve", str(intent), "failed", "again"]) == 1


def test_recovery_rebuilds_a_no_position_on_the_no_token(tmp_path):
    ledger = OrderIntentLedger(tmp_path / "intents.sqlite3")
    intent = ledger.pending("market", "no-token", "BUY", 10.0, {
        "question": "Will BTC rise?", "asset": "btc", "strike": 100_000,
        "expiry_iso": "2026-08-01T00:00:00+00:00", "option_type": "european", "model_prob": 0.6,
        "outcome": "NO", "yes_token_id": "yes-token", "no_token_id": "no-token",
    })
    ledger.submitted(intent, "order-1", {})
    broker = _Broker(
        {"status": "matched", "makingAmount": "9", "takingAmount": "20"},
        [_trade("20", "0.45")],
    )
    positions = PositionManager(positions_file=tmp_path / "positions.json")

    reconcile_outstanding(ledger, ExecutionClient(clob_client=broker), positions, tmp_path)

    pos = positions.get_position("market")
    assert (pos.outcome, pos.token_id, pos.yes_token_id) == ("NO", "no-token", "yes-token")
    assert ledger.outstanding() == []


# Live intent 6 (2026-12-03): the order response as journaled, and the trade
# record get_trades returned for it. Trade sizes are plain decimals and the
# status is "CONFIRMED"; the earlier fixtures assumed base units and
# "TRADE_STATUS_CONFIRMED", which would have refused every real fill.
_LIVE_TOKEN = "9894510651052373088408067031031513212801618531203062911959630395716258202132"
_LIVE_ORDER = "0x9da3027965f4c7c2047fc49387297582f38bac3d2f605ee69d177725f384558c"
_LIVE_BUY_RESPONSE = {
    "errorMsg": "", "orderID": _LIVE_ORDER, "takingAmount": "6.116505", "makingAmount": "1.89",
    "status": "matched", "success": True,
    "transactionsHashes": ["0x83320f7d06d784b1d6e96e677f0906ee6e9ae00a0dac82712d0a6cc36bf0c8ee"],
}
_LIVE_BUY_TRADE = {
    "id": "e476b107-7112-447d-aaf9-e8ec6a5e20f4", "taker_order_id": _LIVE_ORDER, "status": "CONFIRMED",
    "trader_side": "TAKER", "side": "BUY", "size": "6.116505", "price": "0.309", "fee_rate_bps": "0",
    "match_time": "1796292238", "outcome": "Yes",
}


def test_recovery_reads_live_trade_records_as_decimal_shares(tmp_path):
    ledger = OrderIntentLedger(tmp_path / "intents.sqlite3")
    intent = ledger.pending("701502", _LIVE_TOKEN, "BUY", 1.8917569041575732, {
        "question": "Will Bitcoin dip to $45,000 by December 31, 2026?", "asset": "btc", "strike": 45000.0,
        "upper_strike": None, "expiry_iso": "2027-01-01T05:00:00+00:00", "option_type": "barrier_down",
        "model_prob": 0.36150425611580367,
        "condition_id": "0x024b68f77bfc019341ee3db8f57c103334e4b9430bba4746d8c94aafd8b36fee", "outcome": "YES",
        "yes_token_id": _LIVE_TOKEN,
        "no_token_id": "20326394798700413571801660749437036272627203479853632032510011746755865615562",
    })
    ledger.submitted(intent, _LIVE_ORDER, _LIVE_BUY_RESPONSE)

    class _LiveBroker:
        def get_order(self, order_id):
            return _LIVE_BUY_RESPONSE

        def get_trades(self, _params):
            return [_LIVE_BUY_TRADE]

        def get_clob_market_info(self, _condition_id):
            return {"fd": {"r": 0.01, "e": 1, "to": True}, "v": "v1"}  # live market info, 2026-12-05

    positions = PositionManager(positions_file=tmp_path / "positions.json")

    reconcile_outstanding(ledger, ExecutionClient(clob_client=_LiveBroker()), positions, tmp_path)

    pos = positions.get_position("701502")
    assert (pos.size_usd, pos.token_size) == (1.89, 6.116505)
    assert pos.entry_fee_usd == 0.01305  # Truncated to 5 decimals, as the finalized pUSD receipt charged.
    assert ledger.outstanding() == []


def test_ledger_sets_durability_pragmas_and_allows_readonly_readers(tmp_path):
    import sqlite3

    path = tmp_path / "nested" / "intents.sqlite3"
    ledger = OrderIntentLedger(path)
    try:
        assert ledger.db.execute("PRAGMA synchronous").fetchone()[0] == 2  # FULL
        assert ledger.db.execute("PRAGMA busy_timeout").fetchone()[0] >= 10000
        # Non-WAL rollback journal keeps ?mode=ro working on read-only Docker mounts.
        assert ledger.db.execute("PRAGMA journal_mode").fetchone()[0].lower() != "wal"

        ledger.pending("m-1", "t-1", "BUY", 5.0)
        ro = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=1.0)
        try:
            assert ro.execute("SELECT COUNT(*) FROM order_intent").fetchone()[0] == 1
        finally:
            ro.close()
    finally:
        ledger.close()
