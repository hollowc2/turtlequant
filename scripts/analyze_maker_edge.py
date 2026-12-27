#!/usr/bin/env python3
"""Offline passive-maker fill and adverse-selection markout simulator.

Reads compressed research snapshots (``snapshot-*.json.gz``) and the derived
Binance minute index (``binance-minutes.sqlite``) from ``--research-dir``.
Read-only: no network, orders, state writes, or bot imports.

For every market whose first qualifying snapshot inside the entry window
clears ``--entry-threshold`` this script compares:

* ``taker``: immediate FAK entry crossing the side's best ask plus the
  Polymarket taker fee ``FeeSchedule(0.07, 1.0)``;
* ``maker_join``: passive buy at the side's best bid;
* ``maker_improve``: passive buy at best bid + one tick.

Maker limits are capped at ``model_prob - entry_threshold`` and kept strictly
below the side's ask, so they never cross. A maker order lives for
``--ttl-minutes`` (horizon H, typically 2-5 minutes). It fills when:

1. a later snapshot at or before ``t + H`` shows the side ask at or below the
   limit; otherwise
2. the Binance one-minute candles covering the horizon move the underlying
   far enough that the same pricing model's side probability falls by the
   ask-to-limit gap (market price is assumed to move one-for-one with the
   model probability). The entry minute is only used when the snapshot is on
   a minute boundary, so candle extremes never leak from before the entry.

Fill probability is ``filled / attempted``; missing fill evidence stays
explicit as ``unknown``. Markouts are per-share mark-to-mid at +15m, +1h, +24h
and, for barrier markets only, resolution derived from complete Binance
minute coverage of the contract window. Maker markouts are conditional on a
fill and carry no fee (0% maker fee); taker markouts carry the crossing cost
including the taker fee. Outcomes are stratified by option type, side and
spread bucket.

Usage:
    uv run python scripts/analyze_maker_edge.py \
        --research-dir /opt/turtlequant/state/research \
        --entry-threshold 0.05 --min-entry-hours 168 --max-entry-hours 2160
"""

from __future__ import annotations

import argparse
import gzip
import json
import math
import sqlite3
import sys
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path

from turtlequant.clob_execution import FeeSchedule
from turtlequant.market_parser import MarketParams, OptionType
from turtlequant.probability_engine import compute_probability, smile_probability
from turtlequant.research_capture import rule_start

MINUTE_MS = 60_000
TAKER_FEE = FeeSchedule(0.07, 1.0)
DEFAULT_TICK = 0.01
MIN_ENTRY_PRICE = 0.02
MAX_ENTRY_PRICE = 0.98
STRATEGIES = ("taker", "maker_join", "maker_improve")
MARKOUT_HORIZONS = (
    ("15m", timedelta(minutes=15)),
    ("1h", timedelta(hours=1)),
    ("24h", timedelta(hours=24)),
)
OPTION_TYPES = ("european", "barrier", "barrier_down")
SPREAD_BUCKETS = ("1c", "2c", "3c")


# ---------------------------------------------------------------------------
# Parsing helpers
# ---------------------------------------------------------------------------

def parse_ts(value: object) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def _finite(value: object) -> float | None:
    try:
        number = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _probability(value: object) -> float | None:
    number = _finite(value)
    return number if number is not None and 0.0 <= number <= 1.0 else None


@dataclass(frozen=True)
class Quote:
    bid: float
    ask: float
    source: str

    @property
    def mid(self) -> float:
        return (self.bid + self.ask) / 2.0

    @property
    def spread(self) -> float:
        return max(0.0, self.ask - self.bid)


def spread_bucket(spread: float, tick_size: float = DEFAULT_TICK) -> str:
    """Collapse a spread into the requested 1c/2c/3c (or wider) buckets."""
    ticks = spread / tick_size if tick_size > 0 else 0.0
    if ticks <= 1.5:
        return "1c"
    if ticks <= 2.5:
        return "2c"
    return "3c"


def _captured_quote(entry: object) -> Quote | None:
    if not isinstance(entry, dict) or entry.get("status") != "captured":
        return None
    quote = entry.get("quote")
    if not isinstance(quote, dict):
        return None
    bid, ask = _finite(quote.get("bid")), _finite(quote.get("ask"))
    if bid is None or ask is None or not (0.0 <= bid <= 1.0) or not (0.0 < ask <= 1.0) or ask < bid:
        return None
    return Quote(bid, ask, "book")


def row_quotes(row: dict) -> dict[str, Quote]:
    """Best quotes for YES and NO: captured token books first, Gamma fallback second."""
    books = row.get("books") if isinstance(row.get("books"), dict) else {}
    quotes: dict[str, Quote] = {}
    for side in ("YES", "NO"):
        captured = _captured_quote(books.get(side))
        if captured is not None:
            quotes[side] = captured
    yes_bid, yes_ask = _finite(row.get("bid")), _finite(row.get("ask"))
    if (
        yes_bid is not None and yes_ask is not None
        and 0.0 < yes_bid <= 1.0 and 0.0 < yes_ask <= 1.0 and yes_ask >= yes_bid
    ):
        quotes.setdefault("YES", Quote(yes_bid, yes_ask, "gamma"))
        no_bid, no_ask = 1.0 - yes_ask, 1.0 - yes_bid
        if 0.0 < no_bid <= 1.0 and 0.0 < no_ask <= 1.0 and no_ask >= no_bid:
            quotes.setdefault("NO", Quote(no_bid, no_ask, "gamma_complement"))
    return quotes


# ---------------------------------------------------------------------------
# Snapshots and candidate construction
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Snapshot:
    ts: datetime
    pricing_model: str
    model_consensus: bool
    sides: tuple[str, ...]
    data: dict


@dataclass(frozen=True)
class Observation:
    ts: datetime
    row: dict
    quotes: dict[str, Quote]


@dataclass(frozen=True)
class FillResult:
    filled: bool | None  # True, False, or None when no fill evidence exists
    ts: datetime | None = None
    price: float | None = None
    source: str = ""


@dataclass
class Candidate:
    market_id: str
    ts: datetime
    expiry: datetime
    option_type: str
    side: str
    model_prob: float
    bid: float
    ask: float
    spread: float
    spread_bucket: str
    taker_cost: float
    limits: dict[str, float | None]
    snapshot: Snapshot
    base: Observation
    resolution: float | None = None
    fills: dict[str, FillResult] = field(default_factory=dict)
    maker_markouts: dict[str, dict[str, float | None]] = field(default_factory=dict)
    taker_markouts: dict[str, float | None] = field(default_factory=dict)


def load_snapshots(research_dir: Path) -> list[Snapshot]:
    snapshots: list[Snapshot] = []
    for path in sorted(research_dir.glob("snapshot-*.json.gz")):
        try:
            with gzip.open(path, "rt", encoding="utf-8") as handle:
                data = json.load(handle)
        except (OSError, ValueError, gzip.BadGzipFile):
            continue
        if not isinstance(data, dict) or not isinstance(data.get("rows"), list):
            continue
        ts = parse_ts(data.get("ts"))
        if ts is None:
            continue
        raw_sides = data.get("sides")
        if isinstance(raw_sides, list) and raw_sides:
            sides = tuple(s for s in (str(x).upper() for x in raw_sides) if s in ("YES", "NO"))
            if not sides:
                sides = ("YES", "NO")
        else:
            sides = ("YES", "NO")
        snapshots.append(Snapshot(
            ts=ts,
            pricing_model=str(data.get("pricing_model") or "legacy").lower(),
            model_consensus=bool(data.get("model_consensus")),
            sides=sides,
            data=data,
        ))
    snapshots.sort(key=lambda snapshot: snapshot.ts)
    return snapshots


def build_timelines(snapshots: list[Snapshot]) -> dict[str, list[Observation]]:
    timelines: dict[str, list[Observation]] = defaultdict(list)
    for snapshot in snapshots:
        for row in snapshot.data.get("rows") or []:
            if not isinstance(row, dict):
                continue
            market_id = str(row.get("id") or "")
            if not market_id:
                continue
            timelines[market_id].append(Observation(snapshot.ts, row, row_quotes(row)))
    for observations in timelines.values():
        observations.sort(key=lambda observation: observation.ts)
    return timelines


def side_model_prob(snapshot: Snapshot, row: dict, side: str) -> float | None:
    """Model probability of ``side`` honouring the snapshot's pricing/consensus config."""
    legacy, smile = _probability(row.get("pl")), _probability(row.get("ps"))
    if snapshot.model_consensus:
        if legacy is None or smile is None:
            return None
        # YES needs the lower model, NO the higher; as MODEL_CONSENSUS does.
        return min(legacy, smile) if side == "YES" else 1.0 - max(legacy, smile)
    if snapshot.pricing_model == "smile":
        yes_prob = smile if smile is not None else legacy
    else:
        yes_prob = legacy if legacy is not None else smile
    if yes_prob is None:
        return None
    return yes_prob if side == "YES" else 1.0 - yes_prob


def taker_cost(ask: float, fee: FeeSchedule = TAKER_FEE) -> float:
    return ask + fee.fee(1.0, ask)


def maker_limits(
    bid: float, ask: float, model_prob: float, threshold: float, tick_size: float = DEFAULT_TICK
) -> dict[str, float | None]:
    """Passive join/improve limits capped at model_prob - threshold and strictly below ask."""
    cap = min(0.99, model_prob - threshold)
    if bid <= 0.0 or ask <= bid or cap <= 0.0 or tick_size <= 0.0:
        return {"join": None, "improve": None}

    def passive(price: float) -> float | None:
        price = min(price, cap, ask - tick_size)
        if price <= 0.0:
            return None
        price = round(math.floor(price / tick_size + 1e-9) * tick_size, 10)
        if price <= 0.0 or price >= ask - 1e-12:
            return None
        return price

    return {"join": passive(bid), "improve": passive(bid + tick_size)}


def find_candidates(
    snapshots: list[Snapshot],
    *,
    threshold: float = 0.05,
    min_entry_hours: float = 0.0,
    max_entry_hours: float = 0.0,
    tick_size: float = DEFAULT_TICK,
) -> list[Candidate]:
    """First qualifying snapshot per market inside the tenor window."""
    seen: set[str] = set()
    candidates: list[Candidate] = []
    for snapshot in snapshots:
        for row in snapshot.data.get("rows") or []:
            if not isinstance(row, dict):
                continue
            market_id = str(row.get("id") or "")
            if not market_id or market_id in seen:
                continue
            expiry = parse_ts(row.get("exp"))
            if expiry is None or snapshot.ts >= expiry:
                continue
            hours = (expiry - snapshot.ts).total_seconds() / 3600.0
            if hours < min_entry_hours or (max_entry_hours and hours > max_entry_hours):
                continue
            quotes = row_quotes(row)
            option_type = str(row.get("t") or "")
            best: tuple[float, str, Quote, float] | None = None
            for side in snapshot.sides:
                quote = quotes.get(side)
                if quote is None:
                    continue
                if not (MIN_ENTRY_PRICE < quote.ask < MAX_ENTRY_PRICE):
                    continue
                probability = side_model_prob(snapshot, row, side)
                if probability is None:
                    continue
                edge = probability - quote.ask
                if edge + 1e-12 < threshold:
                    continue
                if best is None or edge > best[0]:
                    best = (edge, side, quote, probability)
            if best is None:
                continue
            _, side, quote, probability = best
            limits = maker_limits(quote.bid, quote.ask, probability, threshold, tick_size)
            candidates.append(Candidate(
                market_id=market_id,
                ts=snapshot.ts,
                expiry=expiry,
                option_type=option_type,
                side=side,
                model_prob=probability,
                bid=quote.bid,
                ask=quote.ask,
                spread=quote.spread,
                spread_bucket=spread_bucket(quote.spread, tick_size),
                taker_cost=taker_cost(quote.ask),
                limits=limits,
                snapshot=snapshot,
                base=Observation(snapshot.ts, row, quotes),
            ))
            seen.add(market_id)
    return candidates


# ---------------------------------------------------------------------------
# Binance minute evidence (price movement fills and barrier resolution)
# ---------------------------------------------------------------------------

class MinuteCandles:
    """Read-only view of ``binance-minutes.sqlite``; absent/unreadable is empty evidence."""

    def __init__(self, path: Path) -> None:
        self._db: sqlite3.Connection | None = None
        if path.exists():
            try:
                self._db = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=1.0)
                self._db.execute("SELECT 1 FROM candles LIMIT 1").fetchall()
            except sqlite3.Error:
                if self._db is not None:
                    self._db.close()
                self._db = None

    @property
    def available(self) -> bool:
        return self._db is not None

    def minutes(self, asset: str, start_ms: int, end_ms: int) -> list[tuple[int, float, float]]:
        if self._db is None or end_ms <= start_ms:
            return []
        try:
            rows = self._db.execute(
                "SELECT ts, high, low FROM candles WHERE asset=? AND ts>=? AND ts<? ORDER BY ts",
                (asset, start_ms, end_ms),
            ).fetchall()
        except sqlite3.Error:
            return []
        out: list[tuple[int, float, float]] = []
        for ts, high, low in rows:
            ts_value, high_value, low_value = _finite(ts), _finite(high), _finite(low)
            if ts_value is None or high_value is None or low_value is None:
                continue
            if high_value <= 0.0 or low_value <= 0.0 or high_value < low_value:
                continue
            out.append((int(ts_value), high_value, low_value))
        return out

    def close(self) -> None:
        if self._db is not None:
            self._db.close()
            self._db = None


def _price_context(snapshot: Snapshot, row: dict) -> tuple[MarketParams, str, float | None, float | None, float | None, float | None] | None:
    """(params, model, forward, sigma, slope, spot0) for repricing the underlying move."""
    try:
        option_type = OptionType(str(row.get("t") or ""))
    except ValueError:
        return None
    asset = str(row.get("a") or "")
    strike = _finite(row.get("k"))
    expiry = parse_ts(row.get("exp"))
    upper = _finite(row.get("k2"))
    if not asset or strike is None or expiry is None:
        return None
    params = MarketParams(asset=asset, strike=strike, expiry=expiry, option_type=option_type, upper_strike=upper)
    spot0 = _finite(row.get("spot"))
    if spot0 is None or spot0 <= 0:
        spots = snapshot.data.get("spots") if isinstance(snapshot.data.get("spots"), dict) else {}
        spot0 = _finite(spots.get(asset))
    if snapshot.pricing_model == "smile":
        forward = _finite(row.get("forward"))
        sigma = _finite(row.get("sigma_smile"))
        slope = _finite(row.get("dsigma_dk"))
        if forward is not None and sigma is not None and slope is not None:
            return params, "smile", forward, sigma, slope, spot0
    sigma = _finite(row.get("sigma_legacy"))
    if sigma is None:
        sigma = _finite(row.get("v"))
    if sigma is None:
        return None
    return params, "legacy", None, sigma, None, spot0


def _model_yes_prob_at(
    context: tuple[MarketParams, str, float | None, float | None, float | None, float | None],
    spot: float,
    as_of: datetime,
) -> float | None:
    params, model, forward, sigma, slope, spot0 = context
    if spot <= 0.0 or sigma is None:
        return None
    try:
        if model == "smile" and forward is not None and slope is not None:
            # Over minutes the forward moves with spot; keeping it fixed would
            # make the terminal smile probability insensitive to spot moves.
            forward_now = forward + (spot - spot0) if spot0 is not None and spot0 > 0 else forward
            return smile_probability(params, spot, forward_now, sigma, slope, as_of=as_of)
        return compute_probability(params, spot, sigma, as_of=as_of)
    except (ValueError, OverflowError, ZeroDivisionError):
        return None


def _minute_fill(
    candidate: Candidate,
    limit: float,
    horizon_end: datetime,
    candles: MinuteCandles,
) -> FillResult:
    if not candles.available:
        return FillResult(None, source="no_candles")
    context = _price_context(candidate.snapshot, candidate.base.row)
    if context is None or context[5] is None:
        return FillResult(None, source="no_model")
    base_yes = _model_yes_prob_at(context, context[5], candidate.ts)
    if base_yes is None:
        return FillResult(None, source="no_model")
    base_side = base_yes if candidate.side == "YES" else 1.0 - base_yes
    needed = candidate.ask - limit
    if needed <= 0.0:
        return FillResult(True, candidate.ts, limit, "binance")
    start_ms = int(candidate.ts.timestamp() * 1000)
    if start_ms % MINUTE_MS:
        start_ms = (start_ms // MINUTE_MS + 1) * MINUTE_MS  # never use a candle from before entry
    end_ms = int(horizon_end.timestamp() * 1000)
    asset = str(candidate.base.row.get("a") or "")
    rows = candles.minutes(asset, start_ms, end_ms)
    if not rows:
        return FillResult(None, source="no_candles")
    for ts, high, low in rows:
        as_of = max(candidate.ts, datetime.fromtimestamp(ts / 1000, UTC))
        side_probs = []
        for spot in (low, high):
            probability = _model_yes_prob_at(context, spot, as_of)
            if probability is not None:
                side_probs.append(probability if candidate.side == "YES" else 1.0 - probability)
        if not side_probs:
            return FillResult(None, source="no_model")
        if base_side - min(side_probs) >= needed - 1e-9:
            return FillResult(True, as_of, limit, "binance")
    return FillResult(False, source="binance")


def simulate_fill(
    candidate: Candidate,
    limit: float | None,
    future: list[Observation],
    candles: MinuteCandles,
    ttl_minutes: float,
) -> FillResult:
    if limit is None:
        return FillResult(None, source="no_limit")
    horizon_end = candidate.ts + timedelta(minutes=ttl_minutes)
    snapshot_seen = False
    for observation in future:
        if observation.ts > horizon_end:
            break
        snapshot_seen = True
        quote = observation.quotes.get(candidate.side)
        if quote is not None and quote.ask <= limit + 1e-9:
            return FillResult(True, observation.ts, limit, "snapshot")
    movement = _minute_fill(candidate, limit, horizon_end, candles)
    if movement.filled is True:
        return movement
    if snapshot_seen or movement.filled is False:
        return FillResult(False, source="snapshot" if snapshot_seen else movement.source)
    return FillResult(None, source="no_data")


def resolve_yes(row: dict, candles: MinuteCandles) -> float | None:
    """Barrier YES payout from complete Binance coverage of the contract window.

    None for non-barrier markets, unrecognised rules, missing minutes, or an
    ambiguous partial creation candle. Touched is 1.0, complete no-touch is 0.0.
    """
    if not candles.available:
        return None
    option_type = str(row.get("t") or "")
    if option_type not in ("barrier", "barrier_down"):
        return None
    expiry = parse_ts(row.get("exp"))
    strike = _finite(row.get("k"))
    asset = str(row.get("a") or "")
    if expiry is None or strike is None or not asset:
        return None
    try:
        start, _ = rule_start(row)
    except (KeyError, ValueError):
        return None
    if start is None:
        return None
    start_ms = int(start.timestamp() * 1000)
    end_ms = int(expiry.timestamp() * 1000)
    first = (start_ms // MINUTE_MS) * MINUTE_MS
    end = (end_ms // MINUTE_MS) * MINUTE_MS
    if end <= first:
        return None
    rows = candles.minutes(asset, first, end)

    def touched(ts: int, high: float, low: float) -> bool:
        return high >= strike if option_type == "barrier" else low <= strike

    if any(ts >= start_ms and touched(ts, high, low) for ts, high, low in rows):
        return 1.0
    if any(ts < start_ms and touched(ts, high, low) for ts, high, low in rows):
        return None  # partial creation candle: could have touched before creation
    total = (end - first) // MINUTE_MS
    if len(rows) != total:
        return None
    if rows and (rows[0][0] != first or any(b[0] - a[0] != MINUTE_MS for a, b in zip(rows, rows[1:]))):
        return None
    return 0.0


# ---------------------------------------------------------------------------
# Markouts
# ---------------------------------------------------------------------------

def _horizon_tolerance(offset: timedelta) -> timedelta:
    return max(timedelta(minutes=15), offset * 0.25)


def _horizon_value(
    future: list[Observation], target: datetime, side: str, tolerance: timedelta
) -> float | None:
    """First observation at/after ``target`` (within tolerance), marked at side mid."""
    for observation in future:
        if observation.ts < target:
            continue
        if observation.ts - target > tolerance:
            return None
        quote = observation.quotes.get(side)
        if quote is not None:
            return quote.mid
    return None


def _side_markouts(
    candidate: Candidate, future: list[Observation], entry_cost: float
) -> dict[str, float | None]:
    markouts: dict[str, float | None] = {}
    for label, offset in MARKOUT_HORIZONS:
        value = _horizon_value(
            future, candidate.ts + offset, candidate.side, _horizon_tolerance(offset)
        )
        markouts[label] = None if value is None else value - entry_cost
    payout = None
    if candidate.resolution is not None:
        payout = candidate.resolution if candidate.side == "YES" else 1.0 - candidate.resolution
    markouts["resolution"] = None if payout is None else payout - entry_cost
    return markouts


def analyze(
    snapshots: list[Snapshot],
    candles: MinuteCandles,
    *,
    threshold: float = 0.05,
    min_entry_hours: float = 0.0,
    max_entry_hours: float = 0.0,
    ttl_minutes: float = 3.0,
    tick_size: float = DEFAULT_TICK,
) -> list[Candidate]:
    timelines = build_timelines(snapshots)
    candidates = find_candidates(
        snapshots,
        threshold=threshold,
        min_entry_hours=min_entry_hours,
        max_entry_hours=max_entry_hours,
        tick_size=tick_size,
    )
    resolutions: dict[str, float | None] = {}
    for candidate in candidates:
        market_id = candidate.market_id
        if market_id not in resolutions:
            resolutions[market_id] = resolve_yes(candidate.base.row, candles)
        candidate.resolution = resolutions[market_id]
        future = [o for o in timelines.get(market_id, []) if o.ts > candidate.ts]
        candidate.taker_markouts = _side_markouts(candidate, future, candidate.taker_cost)
        for variant, limit in candidate.limits.items():
            fill = simulate_fill(candidate, limit, future, candles, ttl_minutes)
            candidate.fills[variant] = fill
            if fill.filled is True and fill.price is not None:
                candidate.maker_markouts[variant] = _side_markouts(candidate, future, fill.price)
            else:
                candidate.maker_markouts[variant] = {
                    key: None for key in (*[label for label, _ in MARKOUT_HORIZONS], "resolution")
                }
    return candidates


# ---------------------------------------------------------------------------
# Aggregation and report
# ---------------------------------------------------------------------------

def _mean(values: list[float]) -> float | None:
    return sum(values) / len(values) if values else None


def summarize(candidates: list[Candidate], strategy: str) -> dict[str, object]:
    if strategy == "taker":
        attempts = len(candidates)
        fills = candidates
        unknown = 0
        prices = [candidate.taker_cost for candidate in candidates]
        markout_source = [candidate.taker_markouts for candidate in candidates]
    else:
        variant = "join" if strategy == "maker_join" else "improve"
        attempts = sum(1 for candidate in candidates if candidate.limits.get(variant) is not None)
        results = [
            (candidate, candidate.fills.get(variant))
            for candidate in candidates if candidate.limits.get(variant) is not None
        ]
        fills = [candidate for candidate, result in results if result is not None and result.filled is True]
        unknown = sum(1 for _, result in results if result is None or result.filled is None)
        prices = [
            candidate.fills[variant].price
            for candidate in fills
            if candidate.fills[variant].price is not None
        ]
        markout_source = [candidate.maker_markouts.get(variant, {}) for candidate in fills]
    markouts: dict[str, dict[str, object]] = {}
    for label in (*[label for label, _ in MARKOUT_HORIZONS], "resolution"):
        values = [
            value for source in markout_source
            if (value := source.get(label)) is not None
        ]
        markouts[label] = {"mean": _mean(values), "n": len(values)}
    return {
        "attempts": attempts,
        "filled": len(fills),
        "unknown": unknown,
        "fill_probability": len(fills) / attempts if attempts else None,
        "avg_fill_price": _mean(prices),
        "markouts": markouts,
    }


def _group(candidates: list[Candidate]) -> dict[str, object]:
    return {
        "candidates": len(candidates),
        "strategies": {name: summarize(candidates, name) for name in STRATEGIES},
    }


def build_report(
    candidates: list[Candidate],
    *,
    snapshots: int,
    threshold: float,
    min_entry_hours: float,
    max_entry_hours: float,
    ttl_minutes: float,
    tick_size: float,
) -> dict[str, object]:
    extra_types = sorted({c.option_type for c in candidates} - set(OPTION_TYPES))
    option_types = (*OPTION_TYPES, *extra_types)
    return {
        "snapshots": snapshots,
        "candidates": len(candidates),
        "entry_threshold": threshold,
        "min_entry_hours": min_entry_hours,
        "max_entry_hours": max_entry_hours,
        "ttl_minutes": ttl_minutes,
        "tick_size": tick_size,
        "groups": {
            "overall": _group(candidates),
            "option_type": {
                option_type: _group([c for c in candidates if c.option_type == option_type])
                for option_type in option_types
            },
            "side": {
                side: _group([c for c in candidates if c.side == side])
                for side in ("YES", "NO")
            },
            "spread_bucket": {
                bucket: _group([c for c in candidates if c.spread_bucket == bucket])
                for bucket in SPREAD_BUCKETS
            },
        },
    }


def _fmt_mean(stat: dict[str, object]) -> str:
    mean = stat.get("mean")
    return "—" if mean is None else f"{float(mean):+.4f}"


def format_report(report: dict[str, object]) -> str:
    lines = [
        f"snapshots: {report['snapshots']}  candidates: {report['candidates']}  "
        f"threshold: {report['entry_threshold']:.3f}  TTL: {report['ttl_minutes']:g}m",
        "",
        f"{'group':26s} {'strategy':13s} {'att':>5s} {'fill':>5s} {'unk':>4s} "
        f"{'fill%':>7s} {'avg_px':>7s} {'+15m':>8s} {'+1h':>8s} {'+24h':>8s} {'res':>8s}",
    ]
    sections = ("overall", "option_type", "side", "spread_bucket")
    groups = report["groups"]
    for section in sections:
        entries = groups[section]
        if section == "overall":
            iterable = [("overall", entries)]
        else:
            iterable = [(f"{section}={key}", value) for key, value in entries.items()]
        for label, group in iterable:
            for strategy in STRATEGIES:
                stats = group["strategies"][strategy]
                probability = stats["fill_probability"]
                fill_text = "—" if probability is None else f"{float(probability):.3f}"
                price = stats["avg_fill_price"]
                price_text = "—" if price is None else f"{float(price):.4f}"
                markouts = stats["markouts"]
                lines.append(
                    f"{label:26s} {strategy:13s} {stats['attempts']:>5d} {stats['filled']:>5d} "
                    f"{stats['unknown']:>4d} {fill_text:>7s} {price_text:>7s} "
                    f"{_fmt_mean(markouts['15m']):>8s} {_fmt_mean(markouts['1h']):>8s} "
                    f"{_fmt_mean(markouts['24h']):>8s} {_fmt_mean(markouts['resolution']):>8s}"
                )
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Offline passive-maker fill and adverse-selection markout analysis",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument("--research-dir", type=Path, required=True, help="directory with research snapshots")
    parser.add_argument("--entry-threshold", type=float, default=0.05)
    parser.add_argument("--min-entry-hours", type=float, default=0.0)
    parser.add_argument("--max-entry-hours", type=float, default=0.0, help="0 = no limit")
    parser.add_argument(
        "--ttl-minutes", type=float, default=3.0,
        help="passive order lifetime / fill horizon H in minutes (typically 2-5)",
    )
    parser.add_argument("--tick-size", type=float, default=DEFAULT_TICK)
    parser.add_argument("--json", action="store_true", help="print the report as JSON")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    research_dir: Path = args.research_dir
    if not research_dir.exists() or not research_dir.is_dir():
        print(f"research directory not found: {research_dir}", file=sys.stderr)
        return 1
    if args.ttl_minutes <= 0:
        print("--ttl-minutes must be > 0", file=sys.stderr)
        return 1
    if args.tick_size <= 0:
        print("--tick-size must be > 0", file=sys.stderr)
        return 1
    snapshots = load_snapshots(research_dir)
    if not snapshots:
        print(
            f"no readable snapshot-*.json.gz files in {research_dir}",
            file=sys.stderr,
        )
        return 1
    candles = MinuteCandles(research_dir / "binance-minutes.sqlite")
    try:
        candidates = analyze(
            snapshots,
            candles,
            threshold=args.entry_threshold,
            min_entry_hours=args.min_entry_hours,
            max_entry_hours=args.max_entry_hours,
            ttl_minutes=args.ttl_minutes,
            tick_size=args.tick_size,
        )
    finally:
        candles.close()
    report = build_report(
        candidates,
        snapshots=len(snapshots),
        threshold=args.entry_threshold,
        min_entry_hours=args.min_entry_hours,
        max_entry_hours=args.max_entry_hours,
        ttl_minutes=args.ttl_minutes,
        tick_size=args.tick_size,
    )
    if args.json:
        print(json.dumps(report, indent=2))
    else:
        print(format_report(report))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
