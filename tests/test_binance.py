from __future__ import annotations

from datetime import UTC

import pandas as pd

from turtlequant.data import binance


class _Response:
    def __init__(self, payload):
        self._payload = payload

    def raise_for_status(self):
        pass

    def json(self):
        return self._payload


def test_fetch_latest_closes_omits_failed_symbols(monkeypatch):
    def fake_fetch(symbol, *_args):
        if symbol == "BADUSDT":
            raise OSError("offline")
        return pd.DataFrame({"close": [1.0, 2.0]})

    monkeypatch.setattr(binance, "fetch_klines", fake_fetch)

    assert binance.fetch_latest_closes(["BTCUSDT", "BADUSDT", "BTCUSDT"]) == {"BTCUSDT": 2.0}


def test_fetch_klines_returns_lightweight_kline_table(monkeypatch):
    ts = 1_700_000_000_000
    row = [ts, "100.0", "110.0", "90.0", "105.0", "12.5", ts + 299_999, "1300.0", 42, "6.0", "650.0", "0"]

    def fake_get(url, **kwargs):
        assert url == binance.BASE_URL
        return _Response([row])

    monkeypatch.setattr(binance, "DATA_SOURCE", "binance")
    monkeypatch.setattr(binance, "_get", fake_get)
    monkeypatch.setattr(binance.time, "sleep", lambda _seconds: None)

    table = binance.fetch_klines("BTCUSDT", "5m", ts, ts + 300_000)

    assert not table.empty
    assert len(table) == 1
    assert "high" in table
    assert table["open_time"] == [pd.Timestamp(ts, unit="ms", tz="UTC").to_pydatetime()]
    assert table["open_time"][0].tzinfo == UTC
    assert table["open"] == [100.0]
    assert table["high"] == [110.0]
    assert table["low"] == [90.0]
    assert table["close"] == [105.0]
    assert table["volume"] == [12.5]


def test_okx_uses_live_candles_for_recent_ranges_and_history_for_deep(monkeypatch):
    import time

    now_ms = int(time.time() * 1000)
    interval_ms = 300_000
    calls: list[tuple[str, dict]] = []

    def fake_get(url, **kwargs):
        calls.append((url, kwargs["params"]))
        if url == binance.OKX_CANDLES_URL:
            return _Response(
                {
                    "code": "0",
                    "data": [[str(now_ms - 60_000), "100", "110", "90", "105", "1", "2", "3", "0"]],
                }
            )
        if url == binance.OKX_BASE_URL:
            return _Response({"code": "0", "data": []})
        raise AssertionError(f"unexpected url {url}")

    monkeypatch.setattr(binance, "DATA_SOURCE", "okx")
    monkeypatch.setattr(binance, "_get", fake_get)
    monkeypatch.setattr(binance.time, "sleep", lambda _seconds: None)

    live = binance.fetch_klines("BTCUSDT", "5m", now_ms - 900_000, now_ms)
    assert len(live) == 1
    assert live["close"] == [105.0]
    assert calls[0][0] == binance.OKX_CANDLES_URL

    calls.clear()
    old_end = now_ms - 86_400_000
    binance.fetch_klines("BTCUSDT", "5m", old_end - 2 * interval_ms, old_end)
    assert calls[0][0] == binance.OKX_BASE_URL


def test_fetch_latest_closes_uses_binance_ticker_without_klines(monkeypatch):
    calls: list[tuple[str, dict]] = []

    def fake_get(url, **kwargs):
        calls.append((url, kwargs.get("params", {})))
        assert url == binance.BINANCE_TICKER_URL
        return _Response({"symbol": "BTCUSDT", "price": "50123.45"})

    monkeypatch.setattr(binance, "DATA_SOURCE", "binance")
    monkeypatch.setattr(binance, "_get", fake_get)

    assert binance.fetch_latest_closes(["BTCUSDT"]) == {"BTCUSDT": 50123.45}
    assert calls == [(binance.BINANCE_TICKER_URL, {"symbol": "BTCUSDT"})]


def test_fetch_latest_closes_uses_okx_ticker(monkeypatch):
    calls: list[tuple[str, dict]] = []

    def fake_get(url, **kwargs):
        calls.append((url, kwargs.get("params", {})))
        assert url == binance.OKX_TICKER_URL
        return _Response({"code": "0", "data": [{"last": "3210.5"}]})

    monkeypatch.setattr(binance, "DATA_SOURCE", "okx")
    monkeypatch.setattr(binance, "_get", fake_get)

    assert binance.fetch_latest_closes(["ETHUSDT"]) == {"ETHUSDT": 3210.5}
    assert calls == [(binance.OKX_TICKER_URL, {"instId": "ETH-USDT"})]
