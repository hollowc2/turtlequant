from __future__ import annotations

import math
import os
import threading
import time
from collections.abc import Iterable, Iterator
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import UTC, datetime
from typing import Any

import requests

from turtlequant.http import REQUEST_TIMEOUT, retrying_session

# DATA_SOURCE controls which exchange is used for OHLCV fetching.
# auto    — try Binance; on a 451 geo-block (only) fall back to OKX
# binance — always Binance (use when your server is not geo-blocked)
# bybit   — always Bybit  (globally accessible on most hosts, years of history)
# okx     — always OKX    (EU-accessible, full history back to 2022)
# gateio  — always Gate.io (limited history: ~34d for 5m, ~104d for 15m)
DATA_SOURCE: str = os.getenv("DATA_SOURCE", "auto").lower()

BASE_URL = "https://api.binance.com/api/v3/klines"
BINANCE_TICKER_URL = "https://api.binance.com/api/v3/ticker/price"

# Binance spot symbols for the assets TurtleQuant prices (single source).
ASSET_TO_SYMBOL: dict[str, str] = {
    "btc": "BTCUSDT",
    "eth": "ETHUSDT",
    "sol": "SOLUSDT",
    "xrp": "XRPUSDT",
}

# Bybit — globally accessible on most hosts, deep history (5m back to 2020+)
BYBIT_BASE_URL = "https://api.bybit.com/v5/market/kline"
BYBIT_INTERVAL_MAP = {
    "1m": "1",
    "5m": "5",
    "15m": "15",
    "30m": "30",
    "1h": "60",
    "2h": "120",
    "4h": "240",
    "1d": "D",
}
BYBIT_MAX_LIMIT = 1000

# OKX — EU-accessible, full history back to 2022, 300 candles/request.
# history-candles omits the in-progress candle, so live reads use candles/ticker.
OKX_BASE_URL = "https://www.okx.com/api/v5/market/history-candles"
OKX_CANDLES_URL = "https://www.okx.com/api/v5/market/candles"
OKX_TICKER_URL = "https://www.okx.com/api/v5/market/ticker"
OKX_INTERVAL_MAP = {
    "1m": "1m",
    "5m": "5m",
    "15m": "15m",
    "30m": "30m",
    "1h": "1H",
    "2h": "2H",
    "4h": "4H",
    "1d": "1D",
}
OKX_MAX_LIMIT = 300

# Gate.io fallback (global availability, real exchange OHLCV)
GATEIO_BASE_URL = "https://api.gateio.ws/api/v4/spot/candlesticks"
GATEIO_INTERVAL_MAP = {
    "1m": "1m",
    "5m": "5m",
    "15m": "15m",
    "30m": "30m",
    "1h": "1h",
    "2h": "2h",
    "4h": "4h",
    "6h": "6h",
    "8h": "8h",
    "1d": "1d",
}
GATEIO_MAX_LIMIT = 1000
# Gate.io enforces a max lookback of 10 000 candles per interval.
# Depths (approx): 5m→34d, 15m→104d, 1h→416d, 4h→1666d
GATEIO_MAX_CANDLES = 9_900  # stay slightly under the hard limit
_INTERVAL_SECONDS: dict[str, int] = {
    "1m": 60,
    "5m": 300,
    "15m": 900,
    "30m": 1800,
    "1h": 3600,
    "2h": 7200,
    "4h": 14400,
    "6h": 21600,
    "8h": 28800,
    "1d": 86400,
}

MAX_LIMIT = 1000
_THREAD_LOCAL = threading.local()

_KLINE_COLUMNS = (
    "open_time",
    "open",
    "high",
    "low",
    "close",
    "volume",
    "close_time",
    "quote_asset_volume",
    "number_of_trades",
    "taker_buy_base_asset_volume",
    "taker_buy_quote_asset_volume",
    "ignore",
)


class KlineTable:
    """Column-oriented OHLCV table with the small DataFrame-like API callers need.

    ``len(table)`` is the number of rows (not columns), ``key in table`` checks
    column names, and ``table[key]`` returns the column's list. This keeps the
    data path free of pandas while preserving the shape existing callers read.
    """

    def __init__(self, columns: dict[str, list[Any]]) -> None:
        lengths = {len(values) for values in columns.values()}
        if len(lengths) > 1:
            raise ValueError("KlineTable columns must have equal lengths")
        self._columns = columns
        self._length = next(iter(lengths), 0)

    @property
    def empty(self) -> bool:
        return self._length == 0

    def __len__(self) -> int:
        return self._length

    def __iter__(self) -> Iterator[str]:
        return iter(self._columns)

    def __contains__(self, key: object) -> bool:
        return key in self._columns

    def __getitem__(self, key: str) -> list[Any]:
        return self._columns[key]

    def keys(self):
        return self._columns.keys()

    def values(self):
        return self._columns.values()

    def items(self):
        return self._columns.items()

    def get(self, key: str, default: Any = None) -> Any:
        return self._columns.get(key, default)

    @property
    def columns(self) -> list[str]:
        return list(self._columns)


def _empty_kline_table() -> KlineTable:
    return KlineTable({name: [] for name in _KLINE_COLUMNS})


def _cell(row: list[Any], index: int) -> Any:
    return row[index] if index < len(row) else None


def _parse_float(value: object) -> float:
    try:
        return float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return math.nan


def _parse_int(value: object) -> int | None:
    try:
        parsed = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    return int(parsed) if math.isfinite(parsed) else None


def _parse_datetime_ms(value: object) -> datetime | None:
    try:
        ms = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    if not math.isfinite(ms):
        return None
    return datetime.fromtimestamp(ms / 1000.0, tz=UTC)


def _table_from_records(records: list[tuple[Any, ...]]) -> KlineTable:
    """Build a KlineTable from normalized row tuples in ``_KLINE_COLUMNS`` order."""
    columns: dict[str, list[Any]] = {name: [] for name in _KLINE_COLUMNS}
    for record in records:
        for name, value in zip(_KLINE_COLUMNS, record):
            columns[name].append(value)
    return KlineTable(columns)


def _binance_rows_to_table(rows: list[list[Any]]) -> KlineTable:
    by_time: dict[int, list[Any]] = {}
    for row in rows:
        try:
            ts = int(float(row[0]))
        except (TypeError, ValueError, IndexError):
            continue
        by_time[ts] = row
    if not by_time:
        return _empty_kline_table()
    records = []
    for ts in sorted(by_time):
        row = by_time[ts]
        records.append(
            (
                _parse_datetime_ms(ts),
                _parse_float(_cell(row, 1)),
                _parse_float(_cell(row, 2)),
                _parse_float(_cell(row, 3)),
                _parse_float(_cell(row, 4)),
                _parse_float(_cell(row, 5)),
                _parse_datetime_ms(_cell(row, 6)),
                _parse_float(_cell(row, 7)),
                _parse_int(_cell(row, 8)),
                _parse_float(_cell(row, 9)),
                _parse_float(_cell(row, 10)),
                _parse_float(_cell(row, 11)),
            )
        )
    return _table_from_records(records)


def _bybit_rows_to_table(rows: list[list[Any]]) -> KlineTable:
    by_time: dict[int, list[Any]] = {}
    for row in rows:
        try:
            ts = int(float(row[0]))
        except (TypeError, ValueError, IndexError):
            continue
        by_time[ts] = row
    if not by_time:
        return _empty_kline_table()
    records = []
    for ts in sorted(by_time):
        row = by_time[ts]
        records.append(
            (
                _parse_datetime_ms(ts),
                _parse_float(_cell(row, 1)),
                _parse_float(_cell(row, 2)),
                _parse_float(_cell(row, 3)),
                _parse_float(_cell(row, 4)),
                _parse_float(_cell(row, 5)),
                None,
                _parse_float(_cell(row, 6)),
                None,
                math.nan,
                math.nan,
                math.nan,
            )
        )
    return _table_from_records(records)


def _okx_rows_to_table(rows: list[list[Any]], start_ms: int, end_ms: int) -> KlineTable:
    by_time: dict[int, list[Any]] = {}
    for row in rows:
        try:
            ts = int(float(row[0]))
        except (TypeError, ValueError, IndexError):
            continue
        if start_ms <= ts <= end_ms:
            by_time[ts] = row
    if not by_time:
        return _empty_kline_table()
    records = []
    for ts in sorted(by_time):
        row = by_time[ts]
        records.append(
            (
                _parse_datetime_ms(ts),
                _parse_float(_cell(row, 1)),
                _parse_float(_cell(row, 2)),
                _parse_float(_cell(row, 3)),
                _parse_float(_cell(row, 4)),
                _parse_float(_cell(row, 5)),
                None,
                _parse_float(_cell(row, 7)),
                None,
                math.nan,
                math.nan,
                math.nan,
            )
        )
    return _table_from_records(records)


def _gateio_rows_to_table(rows: list[list[Any]], start_ms: int, end_ms: int) -> KlineTable:
    by_time: dict[int, list[Any]] = {}
    for row in rows:
        try:
            ts = int(float(row[0])) * 1000
        except (TypeError, ValueError, IndexError):
            continue
        if start_ms <= ts <= end_ms:
            by_time[ts] = row
    if not by_time:
        return _empty_kline_table()
    records = []
    for ts in sorted(by_time):
        row = by_time[ts]
        records.append(
            (
                _parse_datetime_ms(ts),
                _parse_float(_cell(row, 5)),
                _parse_float(_cell(row, 3)),
                _parse_float(_cell(row, 4)),
                _parse_float(_cell(row, 2)),
                _parse_float(_cell(row, 6)),
                None,
                _parse_float(_cell(row, 1)),
                None,
                math.nan,
                math.nan,
                math.nan,
            )
        )
    return _table_from_records(records)


def _get(url: str, **kwargs: object) -> requests.Response:
    """Use one retrying session per worker; requests sessions are not thread-safe."""
    session = getattr(_THREAD_LOCAL, "session", None)
    if session is None:
        session = _THREAD_LOCAL.session = retrying_session()
    return session.get(url, timeout=REQUEST_TIMEOUT, **kwargs)


def _bybit_klines(symbol: str, interval: str, start_ms: int, end_ms: int) -> KlineTable:
    """Fetch OHLCV from Bybit spot API, returning the same schema as fetch_klines.

    Bybit row format (descending): [startTime_ms, open, high, low, close, volume, turnover]
    """
    bybit_interval = BYBIT_INTERVAL_MAP.get(interval)
    if bybit_interval is None:
        raise ValueError(f"Unsupported interval for Bybit: {interval!r}")

    rows: list[list] = []
    # Bybit paginates backwards: pass end as 'end', walk backwards via start.
    # Simpler approach: walk forward using 'start', advancing by limit*interval each page.
    interval_secs = _INTERVAL_SECONDS.get(interval, 300)
    cursor_ms = start_ms

    while cursor_ms < end_ms:
        page_end_ms = min(cursor_ms + BYBIT_MAX_LIMIT * interval_secs * 1000, end_ms)
        params = {
            "category": "spot",
            "symbol": symbol,
            "interval": bybit_interval,
            "start": cursor_ms,
            "end": page_end_ms,
            "limit": BYBIT_MAX_LIMIT,
        }
        resp = _get(BYBIT_BASE_URL, params=params)
        resp.raise_for_status()
        payload = resp.json()
        if payload.get("retCode") != 0:
            raise RuntimeError(f"Bybit error: {payload.get('retMsg')}")

        page = payload["result"]["list"]  # newest-first
        if not page:
            break

        rows.extend(reversed(page))  # flip to oldest-first
        last_ts_ms = int(page[0][0])  # page[0] is newest after reversal context
        if last_ts_ms <= cursor_ms:
            break
        cursor_ms = last_ts_ms + interval_secs * 1000
        time.sleep(0.05)

    return _bybit_rows_to_table(rows)


def _okx_symbol(symbol: str) -> str:
    """Convert Binance-style symbol (BTCUSDT) to OKX instId (BTC-USDT)."""
    if symbol.endswith("USDT"):
        return symbol[:-4] + "-USDT"
    if symbol.endswith("BTC"):
        return symbol[:-3] + "-BTC"
    raise ValueError(f"Cannot convert symbol to OKX format: {symbol!r}")


def _okx_klines(symbol: str, interval: str, start_ms: int, end_ms: int) -> KlineTable:
    """Fetch OHLCV from OKX, returning the same schema as fetch_klines.

    OKX row format (descending): [ts_ms, open, high, low, close, vol, volCcy, volCcyQuote, confirm]
    Pagination: pass after=<ts_ms> to get candles with ts < after. The live
    candles endpoint is used for the latest page (history-candles omits the
    in-progress candle); older pages continue on history-candles.
    """
    okx_interval = OKX_INTERVAL_MAP.get(interval)
    if okx_interval is None:
        raise ValueError(f"Unsupported interval for OKX: {interval!r}")

    inst_id = _okx_symbol(symbol)
    rows: list[list] = []
    # Walk backwards from end_ms, stopping when we pass start_ms.
    after_ms = end_ms
    interval_secs = _INTERVAL_SECONDS.get(interval, 300)
    now_ms = int(time.time() * 1000)
    url = OKX_CANDLES_URL if end_ms >= now_ms - interval_secs * 1000 else OKX_BASE_URL

    while True:
        params = {
            "instId": inst_id,
            "bar": okx_interval,
            "after": str(after_ms),
            "limit": str(OKX_MAX_LIMIT),
        }
        resp = _get(url, params=params)
        resp.raise_for_status()
        payload = resp.json()
        if payload.get("code") != "0":
            raise RuntimeError(f"OKX error: {payload.get('msg')}")

        page = payload["data"]  # descending: page[0] is newest, page[-1] is oldest
        if not page:
            break

        rows.extend(page)
        oldest_ts = int(page[-1][0])
        if oldest_ts <= start_ms or oldest_ts >= after_ms:
            break
        after_ms = oldest_ts
        # The live endpoint returns the current candle; deeper pages are closed
        # history and belong on history-candles.
        url = OKX_BASE_URL
        time.sleep(0.05)

    return _okx_rows_to_table(rows, start_ms, end_ms)


def _gateio_symbol(symbol: str) -> str:
    """Convert Binance-style symbol (BTCUSDT) to Gate.io style (BTC_USDT)."""
    if symbol.endswith("USDT"):
        return symbol[:-4] + "_USDT"
    if symbol.endswith("BTC"):
        return symbol[:-3] + "_BTC"
    raise ValueError(f"Cannot convert symbol to Gate.io format: {symbol!r}")


def _gateio_klines(symbol: str, interval: str, start_ms: int, end_ms: int) -> KlineTable:
    """Fetch OHLCV from Gate.io spot API, returning the same schema as fetch_klines.

    Gate.io row format (ascending): [timestamp_sec, quote_vol, close, high, low, open, base_vol, is_closed]
    """
    gate_interval = GATEIO_INTERVAL_MAP.get(interval)
    if gate_interval is None:
        raise ValueError(f"Unsupported interval for Gate.io fallback: {interval!r}")

    gate_symbol = _gateio_symbol(symbol)
    interval_secs = _INTERVAL_SECONDS.get(interval, 300)
    rows: list[list] = []
    end_sec = end_ms // 1000

    # Clamp start to Gate.io's maximum lookback window.
    max_lookback_start = int(time.time()) - GATEIO_MAX_CANDLES * interval_secs
    cursor_sec = max(start_ms // 1000, max_lookback_start)
    if cursor_sec > start_ms // 1000:
        actual = datetime.fromtimestamp(cursor_sec, tz=UTC).date()
        print(
            f"[data] Gate.io {interval}: history capped at {GATEIO_MAX_CANDLES} candles; fetching from {actual}",
            flush=True,
        )

    while cursor_sec < end_sec:
        # Gate.io requires (to - from) / interval_secs < limit — compute a page-sized window.
        page_end = min(cursor_sec + (GATEIO_MAX_LIMIT - 1) * interval_secs, end_sec)
        params = {
            "currency_pair": gate_symbol,
            "interval": gate_interval,
            "from": cursor_sec,
            "to": page_end,
            "limit": GATEIO_MAX_LIMIT,
        }
        resp = _get(GATEIO_BASE_URL, params=params)
        resp.raise_for_status()
        data = resp.json()

        if not data:
            break

        rows.extend(data)

        last_ts = int(data[-1][0])
        if last_ts <= cursor_sec:
            break
        cursor_sec = last_ts + 1
        time.sleep(0.1)

    return _gateio_rows_to_table(rows, start_ms, end_ms)


def fetch_klines(symbol: str, interval: str, start_ms: int, end_ms: int) -> KlineTable:
    if DATA_SOURCE == "bybit":
        return _bybit_klines(symbol, interval, start_ms, end_ms)
    if DATA_SOURCE == "okx":
        return _okx_klines(symbol, interval, start_ms, end_ms)
    if DATA_SOURCE == "gateio":
        return _gateio_klines(symbol, interval, start_ms, end_ms)

    # "binance" or "auto": try Binance first
    rows: list[list] = []
    cursor = start_ms

    while cursor < end_ms:
        params = {
            "symbol": symbol,
            "interval": interval,
            "startTime": cursor,
            "endTime": end_ms,
            "limit": MAX_LIMIT,
        }
        try:
            resp = _get(BASE_URL, params=params)
            resp.raise_for_status()
        except requests.exceptions.HTTPError as exc:
            if exc.response is not None and exc.response.status_code == 451:
                if DATA_SOURCE == "binance":
                    raise RuntimeError(
                        "Binance returned 451 geo-block. Set DATA_SOURCE=okx, DATA_SOURCE=bybit, "
                        "or DATA_SOURCE=gateio in .env."
                    ) from exc
                print("[data] Binance geo-blocked (451) — falling back to OKX", flush=True)
                return _okx_klines(symbol, interval, start_ms, end_ms)
            raise

        data = resp.json()
        if not data:
            break

        rows.extend(data)
        last_open_time = data[-1][0]
        if last_open_time <= cursor:
            break
        cursor = last_open_time + 1
        time.sleep(0.1)

    return _binance_rows_to_table(rows)


_DEFAULT_FETCH_KLINES = fetch_klines


def _binance_ticker_price(symbol: str) -> float:
    resp = _get(BINANCE_TICKER_URL, params={"symbol": symbol})
    resp.raise_for_status()
    payload = resp.json()
    price = float(payload["price"])
    if not math.isfinite(price) or price <= 0:
        raise ValueError(f"Invalid Binance ticker price for {symbol}: {payload!r}")
    return price


def _okx_ticker_price(symbol: str) -> float:
    resp = _get(OKX_TICKER_URL, params={"instId": _okx_symbol(symbol)})
    resp.raise_for_status()
    payload = resp.json()
    if payload.get("code") != "0":
        raise RuntimeError(f"OKX error: {payload.get('msg')}")
    data = payload.get("data") or []
    if not data:
        raise ValueError(f"Empty OKX ticker for {symbol}")
    price = float(data[0]["last"])
    if not math.isfinite(price) or price <= 0:
        raise ValueError(f"Invalid OKX ticker price for {symbol}: {payload!r}")
    return price


def _latest_spot_ticker(symbol: str) -> float | None:
    """Lightweight spot price from the configured exchange's ticker endpoint."""
    if DATA_SOURCE == "okx":
        return _okx_ticker_price(symbol)
    if DATA_SOURCE in ("auto", "binance"):
        try:
            return _binance_ticker_price(symbol)
        except requests.exceptions.HTTPError as exc:
            if (
                DATA_SOURCE == "auto"
                and exc.response is not None
                and exc.response.status_code == 451
            ):
                return _okx_ticker_price(symbol)
            raise
    return None  # bybit/gateio fall back to recent klines


def _last_close(frame: Any) -> float | None:
    closes = frame["close"]
    if len(closes) == 0:
        return None
    value = closes.iloc[-1] if hasattr(closes, "iloc") else closes[-1]
    return float(value)


def fetch_latest_closes(symbols: Iterable[str], interval: str = "5m") -> dict[str, float]:
    """Fetch independent spot marks concurrently; failed symbols are omitted."""
    symbols = list(dict.fromkeys(symbols))
    if not symbols:
        return {}
    seconds = _INTERVAL_SECONDS[interval]
    end_ms = int(datetime.now(UTC).timestamp() * 1000)
    start_ms = end_ms - 2 * seconds * 1000
    # Preserve tests/research that monkeypatch fetch_klines as the data source.
    klines_overridden = fetch_klines is not _DEFAULT_FETCH_KLINES

    def fetch(symbol: str) -> tuple[str, float | None]:
        try:
            if not klines_overridden:
                try:
                    ticker_price = _latest_spot_ticker(symbol)
                except (OSError, RuntimeError, ValueError, KeyError, requests.RequestException):
                    ticker_price = None
                if ticker_price is not None:
                    return symbol, ticker_price
            frame = fetch_klines(symbol, interval, start_ms, end_ms)
            empty = getattr(frame, "empty", None)
            if empty is None:
                empty = len(frame) == 0
            if empty:
                return symbol, None
            value = _last_close(frame)
            return symbol, value if value is not None and value > 0 else None
        except (OSError, RuntimeError, ValueError, KeyError, TypeError, requests.RequestException):
            return symbol, None

    with ThreadPoolExecutor(max_workers=min(8, len(symbols))) as pool:
        return {
            symbol: price
            for symbol, price in (future.result() for future in as_completed([pool.submit(fetch, s) for s in symbols]))
            if price is not None
        }
