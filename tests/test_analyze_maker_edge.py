from __future__ import annotations

import gzip
import importlib.util
import json
import sqlite3
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

_PATH = Path(__file__).resolve().parents[1] / "scripts" / "analyze_maker_edge.py"
_SPEC = importlib.util.spec_from_file_location("analyze_maker_edge", _PATH)
assert _SPEC is not None and _SPEC.loader is not None
analyze_maker_edge = importlib.util.module_from_spec(_SPEC)
sys.modules["analyze_maker_edge"] = analyze_maker_edge
_SPEC.loader.exec_module(analyze_maker_edge)

T0 = datetime(2026, 12, 1, tzinfo=UTC)
EXPIRY = T0 + timedelta(days=30)
BARRIER_RULES = (
    "Any Binance 1 minute candle for BTC/USDT from the creation of this market. "
    "Price action before creation will not be considered."
)


def _row(
    market_id: str = "m-1",
    *,
    expiry: datetime = EXPIRY,
    bid: float = 0.40,
    ask: float = 0.42,
    option_type: str = "european",
    pl: float | None = 0.60,
    ps: float | None = 0.60,
    asset: str = "btc",
    strike: float = 50_000.0,
    spot: float = 50_000.0,
    created_at: datetime | None = None,
) -> dict:
    return {
        "id": market_id,
        "a": asset,
        "t": option_type,
        "k": strike,
        "exp": expiry.isoformat(),
        "bid": bid,
        "ask": ask,
        "pl": pl,
        "ps": ps,
        "v": 0.6,
        "sigma_legacy": 0.6,
        "sigma_smile": 0.6,
        "spot": spot,
        "valued_at": T0.isoformat(),
        "condition_id": f"cond-{market_id}",
        "yes_token_id": f"yes-{market_id}",
        "no_token_id": f"no-{market_id}",
        "contract": {
            "createdAt": (created_at or T0).isoformat().replace("+00:00", "Z"),
            "description": BARRIER_RULES,
        },
    }


def _snapshot(ts: datetime, rows: list[dict], **config) -> dict:
    data = {
        "ts": ts.isoformat(),
        "pricing_model": "smile",
        "model_consensus": False,
        "sides": ["YES", "NO"],
        "rows": rows,
    }
    data.update(config)
    return data


def _write_snapshot(directory: Path, snapshot: dict) -> None:
    name = snapshot["ts"].replace(":", "-")
    with gzip.open(directory / f"snapshot-{name}.json.gz", "wt", encoding="utf-8") as handle:
        json.dump(snapshot, handle)


def _write_candles(path: Path, rows: list[tuple[str, int, float, float]]) -> None:
    db = sqlite3.connect(path)
    try:
        db.execute("CREATE TABLE IF NOT EXISTS candles (asset TEXT, ts INTEGER, high REAL, low REAL, PRIMARY KEY(asset,ts))")
        db.execute("DELETE FROM candles")
        db.executemany("INSERT INTO candles VALUES (?,?,?,?)", rows)
        db.commit()
    finally:
        db.close()


def _ms(ts: datetime) -> int:
    return int(ts.timestamp() * 1000)


def _load(directory: Path):
    snapshots = analyze_maker_edge.load_snapshots(directory)
    candles = analyze_maker_edge.MinuteCandles(directory / "binance-minutes.sqlite")
    return snapshots, candles


def test_missing_and_empty_research_dirs_report_clearly(tmp_path, capsys):
    missing = tmp_path / "missing"
    assert analyze_maker_edge.main(["--research-dir", str(missing)]) == 1
    assert "research directory not found" in capsys.readouterr().err

    empty = tmp_path / "empty"
    empty.mkdir()
    assert analyze_maker_edge.main(["--research-dir", str(empty)]) == 1
    assert "no readable snapshot-*.json.gz files" in capsys.readouterr().err


def test_candidates_respect_threshold_window_strata_and_costs(tmp_path):
    t0 = T0
    inside = t0 + timedelta(days=30)
    too_soon = t0 + timedelta(hours=12)

    _write_snapshot(tmp_path, _snapshot(t0, [
        _row("eu", expiry=inside, bid=0.40, ask=0.42, pl=0.60, ps=0.60),
        # NO edge: P(NO)=0.45 vs NO ask = 1 - 0.70 = 0.30, so the NO side wins.
        _row("no", expiry=inside, bid=0.70, ask=0.72, pl=0.55, ps=0.55),
        _row("below", expiry=inside, bid=0.40, ask=0.41, option_type="barrier_down", pl=0.44, ps=0.44),
        _row("short", expiry=too_soon, bid=0.40, ask=0.42, option_type="barrier", pl=0.60, ps=0.60),
    ]))
    # Later snapshots for already-seen markets must not add duplicate candidates.
    _write_snapshot(tmp_path, _snapshot(t0 + timedelta(minutes=15), [
        _row("eu", expiry=inside, bid=0.30, ask=0.31, pl=0.90, ps=0.90),
    ]))
    book_row = _row("book", expiry=inside, bid=0.40, ask=0.42, pl=0.45, ps=0.45)
    book_row["books"] = {
        "YES": {"status": "captured", "quote": {"bid": 0.28, "ask": 0.30, "source": "clob"}},
    }
    _write_snapshot(tmp_path, _snapshot(t0 + timedelta(minutes=30), [book_row]))

    snapshots, candles = _load(tmp_path)
    try:
        candidates = analyze_maker_edge.analyze(
            snapshots, candles, threshold=0.05, min_entry_hours=168, max_entry_hours=2160
        )
    finally:
        candles.close()

    by_id = {candidate.market_id: candidate for candidate in candidates}
    assert set(by_id) == {"eu", "no", "book"}
    eu, no, book = by_id["eu"], by_id["no"], by_id["book"]
    assert (eu.side, eu.option_type, eu.spread_bucket) == ("YES", "european", "2c")
    assert (no.side, no.spread_bucket) == ("NO", "2c")
    assert no.ask == pytest.approx(0.30) and no.bid == pytest.approx(0.28)
    # Captured YES book wins over the Gamma fallback quote.
    assert book.ask == pytest.approx(0.30) and book.bid == pytest.approx(0.28)
    assert book.base.quotes["YES"].source == "book"
    expected_taker = 0.42 + 0.07 * 0.42 * 0.58
    assert eu.taker_cost == pytest.approx(expected_taker)
    assert eu.limits == {"join": 0.40, "improve": 0.41}


def test_maker_limits_are_capped_and_never_cross_the_ask():
    capped = analyze_maker_edge.maker_limits(0.40, 0.42, 0.44, 0.05, 0.01)
    assert capped == {"join": 0.39, "improve": 0.39}
    one_cent = analyze_maker_edge.maker_limits(0.40, 0.41, 0.60, 0.05, 0.01)
    assert one_cent == {"join": 0.40, "improve": 0.40}
    assert analyze_maker_edge.spread_bucket(0.01) == "1c"
    assert analyze_maker_edge.spread_bucket(0.02) == "2c"
    assert analyze_maker_edge.spread_bucket(0.03) == "3c"
    assert analyze_maker_edge.spread_bucket(0.031) == "3c"


def test_maker_fills_and_horizon_markouts_beating_taker(tmp_path):
    snapshots_in = [
        _snapshot(T0, [_row()]),
        _snapshot(T0 + timedelta(minutes=2), [_row(bid=0.38, ask=0.39, pl=0.58, ps=0.58)]),
        _snapshot(T0 + timedelta(minutes=15), [_row(bid=0.45, ask=0.47)]),
        _snapshot(T0 + timedelta(hours=1), [_row(bid=0.50, ask=0.52)]),
        _snapshot(T0 + timedelta(hours=24), [_row(bid=0.55, ask=0.57)]),
    ]
    for snapshot in snapshots_in:
        _write_snapshot(tmp_path, snapshot)

    snapshots, candles = _load(tmp_path)
    try:
        candidates = analyze_maker_edge.analyze(snapshots, candles, threshold=0.05, ttl_minutes=3)
    finally:
        candles.close()

    assert len(candidates) == 1
    candidate = candidates[0]
    taker = 0.42 + 0.07 * 0.42 * 0.58
    assert candidate.taker_cost == pytest.approx(taker)
    for variant, price in (("join", 0.40), ("improve", 0.41)):
        fill = candidate.fills[variant]
        assert fill.filled is True and fill.source == "snapshot"
        assert fill.price == pytest.approx(price)
        assert fill.ts == T0 + timedelta(minutes=2)
        markouts = candidate.maker_markouts[variant]
        assert markouts["15m"] == pytest.approx(0.46 - price)
        assert markouts["1h"] == pytest.approx(0.51 - price)
        assert markouts["24h"] == pytest.approx(0.56 - price)
        assert markouts["resolution"] is None
    assert candidate.taker_markouts["15m"] == pytest.approx(0.46 - taker)
    assert candidate.taker_markouts["24h"] == pytest.approx(0.56 - taker)

    report = analyze_maker_edge.build_report(
        candidates, snapshots=len(snapshots), threshold=0.05,
        min_entry_hours=0.0, max_entry_hours=0.0, ttl_minutes=3.0, tick_size=0.01,
    )
    overall = report["groups"]["overall"]["strategies"]
    assert overall["maker_join"]["fill_probability"] == 1.0
    assert overall["maker_join"]["avg_fill_price"] == pytest.approx(0.40)
    assert overall["maker_improve"]["avg_fill_price"] == pytest.approx(0.41)
    assert overall["taker"]["avg_fill_price"] == pytest.approx(taker)
    assert overall["maker_join"]["markouts"]["15m"]["mean"] == pytest.approx(0.06)
    assert overall["taker"]["markouts"]["15m"]["mean"] == pytest.approx(0.46 - taker)
    assert report["groups"]["option_type"]["european"]["candidates"] == 1
    assert report["groups"]["side"]["YES"]["candidates"] == 1
    assert report["groups"]["side"]["NO"]["candidates"] == 0
    assert report["groups"]["spread_bucket"]["2c"]["candidates"] == 1


def test_improve_fill_while_join_remains_unfilled(tmp_path):
    _write_snapshot(tmp_path, _snapshot(T0, [_row(bid=0.40, ask=0.42)]))
    _write_snapshot(tmp_path, _snapshot(T0 + timedelta(minutes=2), [_row(bid=0.39, ask=0.41)]))

    snapshots, candles = _load(tmp_path)
    try:
        candidates = analyze_maker_edge.analyze(snapshots, candles, threshold=0.05, ttl_minutes=3)
    finally:
        candles.close()

    (candidate,) = candidates
    assert candidate.fills["join"].filled is False
    assert candidate.fills["improve"].filled is True
    assert candidate.fills["improve"].price == pytest.approx(0.41)
    report = analyze_maker_edge.build_report(
        candidates, snapshots=len(snapshots), threshold=0.05,
        min_entry_hours=0.0, max_entry_hours=0.0, ttl_minutes=3.0, tick_size=0.01,
    )
    strategies = report["groups"]["overall"]["strategies"]
    assert strategies["maker_join"]["fill_probability"] == 0.0
    assert strategies["maker_improve"]["fill_probability"] == 1.0


def test_binance_minute_price_movement_fills_without_later_snapshot(tmp_path):
    _write_snapshot(tmp_path, _snapshot(
        T0, [_row(strike=50_000.0, spot=50_000.0, bid=0.40, ask=0.42, pl=0.60, ps=0.60)],
        pricing_model="legacy",
    ))
    _write_candles(tmp_path / "binance-minutes.sqlite", [
        ("btc", _ms(T0), 50_010.0, 47_000.0),
    ])

    snapshots, candles = _load(tmp_path)
    try:
        candidates = analyze_maker_edge.analyze(snapshots, candles, threshold=0.05, ttl_minutes=3)
    finally:
        candles.close()

    (candidate,) = candidates
    fill = candidate.fills["join"]
    assert fill.filled is True and fill.source == "binance"
    assert fill.price == pytest.approx(0.40)
    assert candidate.fills["improve"].filled is True


def test_barrier_resolution_requires_complete_minute_coverage(tmp_path):
    expiry = T0 + timedelta(minutes=3)
    row = _row(expiry=expiry, option_type="barrier_down", strike=49_000.0, created_at=T0)
    db_path = tmp_path / "binance-minutes.sqlite"

    _write_candles(db_path, [
        ("btc", _ms(T0), 50_000.0, 49_500.0),
        ("btc", _ms(T0 + timedelta(minutes=1)), 50_000.0, 49_500.0),
        ("btc", _ms(T0 + timedelta(minutes=2)), 50_000.0, 49_500.0),
    ])
    candles = analyze_maker_edge.MinuteCandles(db_path)
    assert analyze_maker_edge.resolve_yes(row, candles) == 0.0
    candles.close()

    _write_candles(db_path, [
        ("btc", _ms(T0), 50_000.0, 49_500.0),
        ("btc", _ms(T0 + timedelta(minutes=1)), 50_000.0, 48_999.0),
        ("btc", _ms(T0 + timedelta(minutes=2)), 50_000.0, 49_500.0),
    ])
    candles = analyze_maker_edge.MinuteCandles(db_path)
    assert analyze_maker_edge.resolve_yes(row, candles) == 1.0
    candles.close()

    _write_candles(db_path, [
        ("btc", _ms(T0), 50_000.0, 49_500.0),
        ("btc", _ms(T0 + timedelta(minutes=2)), 50_000.0, 49_500.0),
    ])
    candles = analyze_maker_edge.MinuteCandles(db_path)
    assert analyze_maker_edge.resolve_yes(row, candles) is None  # missing minute
    candles.close()

    # A creation-boundary candle that touches before creation is ambiguous.
    partial = _row(
        expiry=expiry, option_type="barrier_down", strike=49_000.0,
        created_at=T0 + timedelta(seconds=30),
    )
    _write_candles(db_path, [
        ("btc", _ms(T0), 50_000.0, 48_999.0),
        ("btc", _ms(T0 + timedelta(minutes=1)), 50_000.0, 49_500.0),
        ("btc", _ms(T0 + timedelta(minutes=2)), 50_000.0, 49_500.0),
    ])
    candles = analyze_maker_edge.MinuteCandles(db_path)
    assert analyze_maker_edge.resolve_yes(partial, candles) is None
    candles.close()


def test_barrier_candidate_includes_resolution_markout(tmp_path):
    expiry = T0 + timedelta(minutes=1)
    row = _row(
        expiry=expiry, option_type="barrier_down", strike=49_000.0,
        bid=0.40, ask=0.42, pl=0.60, ps=0.60, created_at=T0 - timedelta(minutes=1),
    )
    _write_snapshot(tmp_path, _snapshot(T0, [row], pricing_model="legacy"))
    _write_snapshot(tmp_path, _snapshot(
        T0 + timedelta(seconds=30),
        [_row(
            expiry=expiry, option_type="barrier_down", strike=49_000.0,
            bid=0.38, ask=0.39, pl=0.60, ps=0.60, created_at=T0 - timedelta(minutes=1),
        )],
        pricing_model="legacy",
    ))
    _write_candles(tmp_path / "binance-minutes.sqlite", [
        ("btc", _ms(T0 - timedelta(minutes=1)), 50_000.0, 49_500.0),
        ("btc", _ms(T0), 50_000.0, 49_500.0),
    ])

    snapshots, candles = _load(tmp_path)
    try:
        candidates = analyze_maker_edge.analyze(snapshots, candles, threshold=0.05, ttl_minutes=3)
    finally:
        candles.close()

    (candidate,) = candidates
    assert candidate.resolution == 0.0
    assert candidate.fills["join"].filled is True
    assert candidate.maker_markouts["join"]["resolution"] == pytest.approx(-0.40)
    assert candidate.maker_markouts["improve"]["resolution"] == pytest.approx(-0.41)
    assert candidate.taker_markouts["resolution"] == pytest.approx(-candidate.taker_cost)


def test_cli_prints_report_and_json(tmp_path, capsys):
    _write_snapshot(tmp_path, _snapshot(T0, [_row(bid=0.40, ask=0.42)]))
    _write_snapshot(tmp_path, _snapshot(T0 + timedelta(minutes=2), [_row(bid=0.38, ask=0.39)]))
    _write_snapshot(tmp_path, _snapshot(T0 + timedelta(minutes=15), [_row(bid=0.45, ask=0.47)]))

    assert analyze_maker_edge.main(["--research-dir", str(tmp_path), "--ttl-minutes", "3"]) == 0
    out = capsys.readouterr().out
    assert "maker_join" in out and "maker_improve" in out and "taker" in out
    assert "option_type=european" in out and "side=YES" in out and "spread_bucket=2c" in out

    assert analyze_maker_edge.main(["--research-dir", str(tmp_path), "--json"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["candidates"] == 1
    assert report["groups"]["overall"]["strategies"]["maker_join"]["fill_probability"] == 1.0
    assert report["groups"]["overall"]["strategies"]["taker"]["fill_probability"] == 1.0
