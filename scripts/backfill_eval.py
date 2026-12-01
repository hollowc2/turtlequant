#!/usr/bin/env python3
"""Score legacy, smile and the touch candidate on past monthly barrier events.

The live marks only hold one expiry group inside the deployed 168-2160h entry
window at a time, so evaluate_models.py gains about one independent group a
month. This replays the closed monthly "What price will Bitcoin hit in
<Month>?" events instead, each its own expiry group, through the production
pricing code:

* markets, tokens and resolutions from Gamma (read-only);
* the YES price path from the CLOB ``prices-history`` endpoint;
* spot and the running high/low from Binance 1h klines (the resolution
  source of these markets), via data-api.binance.vision;
* a Deribit surface rebuilt from the option and futures trades in the
  ``--lookback-hours`` before each snapshot (history.deribit.com). Each
  instrument's last ``mark_price`` is inverted to a mark IV on its expiry's
  forward, so the points match the live ``mark_iv`` feed;
* ``VolSurface``, ``compute_probability``, ``smile_probability`` and
  ``forward_touch_probability`` exactly as Trader.price calls them, with the
  surface's clock frozen at the snapshot.

Scoring is evaluate_models.evaluate on synthetic observations whose bid and
ask are the historical price -/+ ``--half-spread`` (history has no book), so
the Brier columns cover the entry window only. Trade means are also given
with a bootstrap over events, since markets in one event share a BTC path.

Limits: no historical book (fixed spread), a trade-built surface is sparser
than the live one (flat beyond the traded strikes), and snapshots after a
touch are dropped rather than replayed.

Usage:
    uv run python scripts/backfill_eval.py
    uv run python scripts/backfill_eval.py --cadence-hours 2 --half-spread 0.01 --json-out data/backfill/obs.jsonl
"""

from __future__ import annotations

import argparse
import calendar
import contextlib
import gzip
import hashlib
import json
import random
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter, defaultdict
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from math import exp, log, sqrt
from pathlib import Path
from statistics import NormalDist
from types import ModuleType, SimpleNamespace
from zoneinfo import ZoneInfo

import turtlequant.market_parser as market_parser
import turtlequant.vol_surface as vol_surface
from evaluate_models import Observation, _consensus_probs, _first_trades, evaluate
from turtlequant.barrier_research import forward_touch_probability
from turtlequant.market_parser import MarketParams, OptionType, parse_market
from turtlequant.probability_engine import compute_probability, smile_probability
from turtlequant.vol_surface import IVPoint, VolSurface, _parse_deribit_instrument

GAMMA = "https://gamma-api.polymarket.com"
CLOB = "https://clob.polymarket.com"
DERIBIT_HISTORY = "https://history.deribit.com/api/v2/public"
BINANCE = "https://data-api.binance.vision/api/v3/klines"

ASSETS = {"btc": ("Bitcoin", "BTC", "BTCUSDT"), "eth": ("Ethereum", "ETH", "ETHUSDT")}
MONTHS = list(calendar.month_name)[1:]
ET = ZoneInfo("America/New_York")
YEAR_SECS = 365 * 86400
PRICE_MAX_AGE_SECS = 2 * 3600
_NORMAL = NormalDist()


# ---------------------------------------------------------------------------
# Cached, read-only HTTP
# ---------------------------------------------------------------------------


class Fetcher:
    """GET JSON once per URL; responses are kept gzipped under ``cache_dir``."""

    def __init__(self, cache_dir: Path) -> None:
        self.cache_dir = cache_dir
        cache_dir.mkdir(parents=True, exist_ok=True)

    def get(self, url: str) -> object:
        path = self.cache_dir / f"{hashlib.sha1(url.encode()).hexdigest()}.json.gz"
        if path.exists():
            with gzip.open(path, "rt") as fh:
                return json.load(fh)
        for attempt in range(6):
            try:
                req = urllib.request.Request(url, headers={"User-Agent": "turtlequant-backfill/1"})
                with urllib.request.urlopen(req, timeout=60) as resp:
                    data = json.load(resp)
                break
            except urllib.error.HTTPError as exc:
                if exc.code not in (429, 500, 502, 503, 504) or attempt == 5:
                    raise
            except (urllib.error.URLError, TimeoutError):
                if attempt == 5:
                    raise
            time.sleep(2**attempt)
        tmp = path.with_suffix(".tmp")
        with gzip.open(tmp, "wt") as fh:
            json.dump(data, fh)
        tmp.replace(path)
        return data


# ---------------------------------------------------------------------------
# Events and markets
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Market:
    market_id: str
    event: str  # expiry group label, e.g. "2025-06"
    params: MarketParams
    yes_token: str
    payout: float  # YES payout at resolution
    count_start: datetime  # touches count from here: 00:00 ET on the 1st, or the market's creation


def _event_month(title: str, name: str) -> int | None:
    match = re.fullmatch(rf"What price will {name} hit in ({'|'.join(MONTHS)})\??", title.strip())
    return MONTHS.index(match.group(1)) + 1 if match else None


def _yes_payout(raw: dict) -> tuple[str, float] | None:
    if not raw.get("closed") or str(raw.get("umaResolutionStatus", "")).lower() != "resolved":
        return None
    outcomes = _as_list(raw.get("outcomes"))
    tokens = _as_list(raw.get("clobTokenIds"))
    prices = _as_list(raw.get("outcomePrices"))
    if len(outcomes) != 2 or len(tokens) != 2 or len(prices) != 2:
        return None
    i = next((i for i, o in enumerate(outcomes) if str(o).lower() == "yes"), None)
    if i is None:
        return None
    payout = float(prices[i])
    return (str(tokens[i]), payout) if 0.0 <= payout <= 1.0 else None


def _as_list(value: object) -> list:
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except json.JSONDecodeError:
            return []
    return value if isinstance(value, list) else []


def discover_markets(fetch: Fetcher, asset: str, now: datetime) -> tuple[list[Market], Counter]:
    name = ASSETS[asset][0]
    events: dict[str, dict] = {}
    for month in MONTHS:
        q = urllib.parse.quote(f"what price will {name} hit in {month}")
        result = fetch.get(f"{GAMMA}/public-search?q={q}&events_status=closed&limit_per_type=50")
        for event in result.get("events", []):
            if _event_month(event.get("title", ""), name) is not None:
                events[str(event["id"])] = event
    markets: list[Market] = []
    skipped: Counter = Counter()
    for event in events.values():
        full = fetch.get(f"{GAMMA}/events/{event['id']}")
        month = _event_month(full["title"], name)
        end = datetime.fromisoformat(full["endDate"].replace("Z", "+00:00"))
        if end > now - timedelta(days=1):
            skipped["event_not_finished"] += 1
            continue
        # A December event can end on Jan 1; the month in the title decides.
        year = end.year - 1 if month == 12 and end.month == 1 else end.year
        count_start = datetime(year, month, 1, tzinfo=ET).astimezone(UTC)
        label = f"{year}-{month:02d}"
        for raw in full.get("markets", []):
            resolved = _yes_payout(raw)
            if resolved is None:
                skipped["unresolved_market"] += 1
                continue
            res_time = datetime.fromisoformat((raw.get("endDate") or full["endDate"]).replace("Z", "+00:00"))
            with frozen_clock(count_start, market_parser):  # it skips expiries before "now"
                params = parse_market(raw.get("question", ""), res_time)
            if params is None or params.asset != asset or params.option_type not in (
                OptionType.BARRIER, OptionType.BARRIER_DOWN,
            ):
                skipped["not_a_barrier"] += 1
                continue
            start = count_start
            if "from the creation of this market" in raw.get("description", ""):
                # Strikes added mid-month count touches from their creation, not the 1st.
                created = raw.get("startDate") or raw.get("createdAt")
                if not created:
                    skipped["no_creation_time"] += 1
                    continue
                start = max(start, datetime.fromisoformat(created.replace("Z", "+00:00")))
            markets.append(Market(str(raw["id"]), label, params, resolved[0], resolved[1], start))
    return markets, skipped


# ---------------------------------------------------------------------------
# Price, spot and surface history
# ---------------------------------------------------------------------------


def snapshot_times(market: Market, cadence: int, min_hours: float, max_hours: float) -> list[datetime]:
    """Grid-aligned (shared across markets) times inside the entry window and after counting starts."""
    expiry = market.params.expiry.timestamp()
    first = max(expiry - max_hours * 3600, market.count_start.timestamp())
    last = expiry - min_hours * 3600
    t = (int(first) // cadence + 1) * cadence
    out = []
    while t <= last:
        out.append(datetime.fromtimestamp(t, UTC))
        t += cadence
    return out


def price_history(fetch: Fetcher, token: str, start: datetime, end: datetime) -> list[tuple[int, float]]:
    points: dict[int, float] = {}
    t0 = int(start.timestamp()) - PRICE_MAX_AGE_SECS
    while t0 < end.timestamp():
        t1 = min(t0 + 7 * 86400, int(end.timestamp()) + 1)
        url = f"{CLOB}/prices-history?market={token}&startTs={t0}&endTs={t1}&fidelity=60"
        for p in fetch.get(url).get("history", []):
            points[int(p["t"])] = float(p["p"])
        t0 = t1
    return sorted(points.items())


def price_at(history: list[tuple[int, float]], ts: datetime) -> float | None:
    t = ts.timestamp()
    best = None
    for pt, p in history:
        if pt > t:
            break
        best = (pt, p)
    return best[1] if best and t - best[0] <= PRICE_MAX_AGE_SECS else None


def hourly_klines(fetch: Fetcher, symbol: str, start: datetime, end: datetime) -> dict[int, tuple[float, float, float]]:
    """open time (s) -> (high, low, close) of each 1h candle."""
    out: dict[int, tuple[float, float, float]] = {}
    t = int(start.timestamp()) // 3600 * 3600 * 1000
    end_ms = int(end.timestamp() * 1000)
    while t < end_ms:
        rows = fetch.get(f"{BINANCE}?symbol={symbol}&interval=1h&startTime={t}&limit=1000")
        if not rows:
            break
        for r in rows:
            out[int(r[0]) // 1000] = (float(r[2]), float(r[3]), float(r[4]))
        t = int(rows[-1][0]) + 3600_000
    return out


def deribit_trades(fetch: Fetcher, ccy: str, kind: str, start_ms: int, end_ms: int) -> list[dict]:
    trades: list[dict] = []
    cursor = start_ms
    for _ in range(20):
        url = (
            f"{DERIBIT_HISTORY}/get_last_trades_by_currency_and_time?currency={ccy}&kind={kind}"
            f"&start_timestamp={cursor}&end_timestamp={end_ms}&count=1000&sorting=asc"
        )
        result = fetch.get(url)["result"]
        page = result.get("trades", [])
        trades.extend(page)
        if not result.get("has_more") or not page:
            break
        cursor = int(page[-1]["timestamp"]) + 1
    return trades


def black76_call(forward: float, strike: float, t: float, sigma: float) -> float:
    s = sigma * sqrt(t)
    d1 = (log(forward / strike) + 0.5 * s * s) / s
    return forward * _NORMAL.cdf(d1) - strike * _NORMAL.cdf(d1 - s)


def implied_vol(price_usd: float, forward: float, strike: float, t: float, option_type: str) -> float | None:
    """Undiscounted Black-76 IV for a Deribit mark (bisection); None if out of bounds."""
    if t <= 0 or forward <= 0 or strike <= 0:
        return None
    call = price_usd if option_type == "C" else price_usd + forward - strike  # put-call parity
    intrinsic = max(forward - strike, 0.0)
    if not intrinsic < call < forward:
        return None
    lo, hi = 1e-3, 5.0
    if black76_call(forward, strike, t, hi) < call:
        return None
    for _ in range(80):
        mid = (lo + hi) / 2
        if black76_call(forward, strike, t, mid) < call:
            lo = mid
        else:
            hi = mid
    return (lo + hi) / 2


def _forward_curve(spot: float, futures: dict[float, float], now: float) -> list[tuple[float, float]]:
    curve = sorted(((ts - now) / YEAR_SECS, f) for ts, f in futures.items() if ts > now and f > 0)
    return [(0.0, spot), *curve]


def _forward_at(curve: list[tuple[float, float]], t: float) -> float:
    """Log-linear in T, as VolSurface.forward."""
    for (t0, f0), (t1, f1) in zip(curve, curve[1:]):
        if t0 <= t <= t1:
            w = (t - t0) / (t1 - t0) if t1 > t0 else 0.0
            return exp((1 - w) * log(f0) + w * log(f1))
    t_last, f_last = curve[-1]
    spot = curve[0][1]
    return spot * (f_last / spot) ** (t / t_last) if t_last > 0 else spot


def build_surface(
    asset: str, spot: float, ts: datetime, options: list[dict], futures: list[dict]
) -> HistoricalVolSurface | None:
    now = ts.timestamp()
    fut: dict[float, float] = {}
    for trade in futures:  # last trade per dated future
        name = trade["instrument_name"]
        if name.endswith("PERPETUAL"):
            continue
        parts = name.split("-")
        if len(parts) != 2:
            continue
        try:
            expiry = datetime.strptime(parts[1], "%d%b%y").replace(hour=8, tzinfo=UTC)
        except ValueError:
            continue
        fut[expiry.timestamp()] = float(trade["price"])
    curve = _forward_curve(spot, fut, now)
    last: dict[str, dict] = {}
    for trade in options:
        last[trade["instrument_name"]] = trade
    points: list[IVPoint] = []
    forwards: dict[float, float] = {}
    for name, trade in last.items():
        parsed = _parse_deribit_instrument(name)
        if parsed is None:
            continue
        strike, expiry, option_type = parsed
        t = (expiry.timestamp() - now) / YEAR_SECS
        if t <= 0:
            continue
        forward = _forward_at(curve, t)
        iv = implied_vol(float(trade["mark_price"]) * forward, forward, strike, t, option_type)
        if iv is None:
            continue
        forwards[expiry.timestamp()] = forward
        points.append(IVPoint(strike, expiry, iv, option_type, moneyness=strike / spot, forward=forward))
    if not points:
        return None
    vs = HistoricalVolSurface(asset)
    vs._iv_points = points
    vs._forwards = forwards
    vs._last_deribit_fetch = now
    return vs


class HistoricalVolSurface(VolSurface):
    """A fixed historical surface: never fetches, never falls back to realized vol."""

    def _maybe_refresh_deribit(self, spot: float) -> None:
        return None

    def _get_realized_vol(self) -> float:
        return float("nan")


@contextlib.contextmanager
def frozen_clock(ts: datetime, module: ModuleType = vol_surface) -> Iterator[None]:
    """Pin ``module``'s time.time() and datetime.now() to ``ts`` (VolSurface and parse_market read both)."""

    class _Frozen(datetime):
        @classmethod
        def now(cls, tz=None):  # type: ignore[override]
            return ts if tz is not None else ts.replace(tzinfo=None)

    saved = {name: getattr(module, name) for name in ("time", "datetime") if hasattr(module, name)}
    if "time" in saved:
        module.time = SimpleNamespace(time=lambda: ts.timestamp())  # type: ignore[attr-defined]
    module.datetime = _Frozen  # type: ignore[attr-defined]
    try:
        yield
    finally:
        for name, value in saved.items():
            setattr(module, name, value)


@dataclass(frozen=True)
class Priced:
    legacy: float
    smile: float | None
    candidate: float | None


def price_snapshot(vs: VolSurface, params: MarketParams, spot: float, ts: datetime) -> Priced | None:
    """Trader.price for a non-range market, at a historical valuation time."""
    with frozen_clock(ts):
        sigma = vs.get_iv(spot, params.strike, params.expiry)
        if vs.last_source != "deribit":
            return None
        legacy = compute_probability(params, spot, sigma, as_of=ts)
        smile = vs.smile(spot, params.strike, params.expiry)
    if smile is None:
        return Priced(legacy, None, None)
    s_sigma, slope, forward = smile
    p_smile = smile_probability(params, spot, forward, s_sigma, slope, as_of=ts)
    p_cand = forward_touch_probability(params, spot, forward, s_sigma, as_of=ts)
    return Priced(legacy, p_smile, p_cand)


# ---------------------------------------------------------------------------
# Replay
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Row:
    market: Market
    ts: datetime
    price: float
    priced: Priced

    def observation(self, half_spread: float, model: str = "smile") -> Observation:
        bid = max(0.0, self.price - half_spread)
        ask = min(1.0, self.price + half_spread)
        p = self.market.params
        second = self.priced.smile if model == "smile" else self.priced.candidate
        return Observation(self.market.market_id, self.ts, p.expiry, p.option_type.value, bid, ask,
                           self.priced.legacy, second)


def replay(fetch: Fetcher, asset: str, markets: list[Market], args: argparse.Namespace) -> tuple[list[Row], Counter]:
    ccy, symbol = ASSETS[asset][1], ASSETS[asset][2]
    cadence = int(args.cadence_hours * 3600)
    grid = {m.market_id: snapshot_times(m, cadence, args.min_entry_hours, args.max_entry_hours) for m in markets}
    all_times = sorted({t for times in grid.values() for t in times})
    skipped: Counter = Counter()
    if not all_times:
        return [], skipped
    klines = hourly_klines(fetch, symbol, min(m.count_start for m in markets), all_times[-1])
    lookback_ms = int(args.lookback_hours * 3600_000)

    def surface_inputs(ts: datetime) -> tuple[list[dict], list[dict]]:
        end = int(ts.timestamp() * 1000)
        return (deribit_trades(fetch, ccy, "option", end - lookback_ms, end),
                deribit_trades(fetch, ccy, "future", end - lookback_ms, end))

    # Warm the disk cache in parallel without holding every window's trades;
    # each surface is then built from the cache when first needed.
    print(f"fetching Deribit trades for {len(all_times)} snapshot times...", file=sys.stderr)
    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        for _ in pool.map(lambda ts: (surface_inputs(ts), None)[1], all_times):
            pass
    print("fetching Polymarket price histories...", file=sys.stderr)
    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        histories = dict(zip(
            (m.market_id for m in markets),
            pool.map(lambda m: price_history(fetch, m.yes_token, grid[m.market_id][0], grid[m.market_id][-1])
                     if grid[m.market_id] else [], markets),
        ))

    surfaces: dict[datetime, HistoricalVolSurface | None] = {}
    rows: list[Row] = []
    for m in markets:
        hi, lo = float("-inf"), float("inf")
        candles = sorted((t, c) for t, c in klines.items() if t >= int(m.count_start.timestamp()) // 3600 * 3600)
        ci = 0
        for ts in grid[m.market_id]:
            # Candles that closed by ts: running extremes since counting began.
            while ci < len(candles) and candles[ci][0] + 3600 <= ts.timestamp():
                hi, lo = max(hi, candles[ci][1][0]), min(lo, candles[ci][1][1])
                ci += 1
            if ci == 0:
                skipped["no_spot"] += 1
                continue
            spot = candles[ci - 1][1][2]
            k = m.params.strike
            if (m.params.option_type == OptionType.BARRIER and hi >= k) or (
                m.params.option_type == OptionType.BARRIER_DOWN and lo <= k
            ):
                skipped["already_touched"] += 1
                continue
            price = price_at(histories[m.market_id], ts)
            if price is None:
                skipped["no_price"] += 1
                continue
            if ts not in surfaces:
                surfaces[ts] = build_surface(asset, spot, ts, *surface_inputs(ts))
            vs = surfaces[ts]
            if vs is None:
                skipped["no_surface"] += 1
                continue
            priced = price_snapshot(vs, m.params, spot, ts)
            if priced is None:
                skipped["surface_miss"] += 1
                continue
            rows.append(Row(m, ts, price, priced))
    return rows, skipped


# ---------------------------------------------------------------------------
# Reporting
# ---------------------------------------------------------------------------


def _fmt(value: object) -> str:
    return "—" if value is None else f"{value:+.4f}" if isinstance(value, float) else str(value)


def _trades(obs: list[Observation], resolutions: dict[str, float], threshold: float, which: str) -> dict[str, tuple[str, float]]:
    obs = sorted(obs, key=lambda o: o.ts)
    if which == "consensus":
        return _first_trades(obs, resolutions, _consensus_probs, threshold)

    def probs(o: Observation) -> tuple[float, float] | None:
        p = o.legacy if which == "legacy" else o.smile
        return None if p is None else (p, p)

    return _first_trades(obs, resolutions, probs, threshold)


def bootstrap_by_event(
    trades: dict[str, tuple[str, float]], event_of: dict[str, str], draws: int = 2000, seed: int = 7
) -> tuple[float, float, float] | None:
    """Mean net/share over all trades, and a 90% interval resampling whole events."""
    by_event: dict[str, list[float]] = defaultdict(list)
    for market_id, (_side, net) in trades.items():
        by_event[event_of[market_id]].append(net)
    groups = list(by_event.values())
    if not groups:
        return None
    rng = random.Random(seed)
    means = []
    for _ in range(draws):
        sample = [net for g in rng.choices(groups, k=len(groups)) for net in g]
        means.append(sum(sample) / len(sample))
    means.sort()
    flat = [net for g in groups for net in g]
    return sum(flat) / len(flat), means[int(0.05 * draws)], means[int(0.95 * draws) - 1]


def report(rows: list[Row], args: argparse.Namespace) -> None:
    resolutions = {r.market.market_id: r.market.payout for r in rows}
    event_of = {r.market.market_id: r.market.event for r in rows}
    obs = [r.observation(args.half_spread) for r in rows]
    cand_obs = [r.observation(args.half_spread, "candidate") for r in rows]
    kwargs = dict(threshold=args.threshold, min_entry_hours=args.min_entry_hours, max_entry_hours=args.max_entry_hours)
    main = evaluate(obs, resolutions, **kwargs)
    cand = evaluate(cand_obs, resolutions, **kwargs)
    main["candidate"] = cand["smile"]

    print(f"\n{'model':10s}{'obs':>7s}{'brier':>9s}{'YES n':>7s}{'YES net/sh':>12s}{'NO n':>6s}{'NO net/sh':>11s}")
    for name in ("legacy", "smile", "candidate", "market", "consensus", "blocked"):
        r = main[name]
        brier = "—" if r["brier"] is None else f"{r['brier']:.4f}"
        print(f"{name:10s}{r['observations']:>7d}{brier:>9s}{r['yes_trades']:>7d}"
              f"{_fmt(r['yes_net_per_share']):>12s}{r['no_trades']:>6d}{_fmt(r['no_net_per_share']):>11s}")

    print("\nnet/share over all trades, 90% interval resampling events:")
    smile_trades = _trades(obs, resolutions, args.threshold, "smile")
    consensus_trades = _trades(obs, resolutions, args.threshold, "consensus")
    sets = {
        "legacy": _trades(obs, resolutions, args.threshold, "legacy"),
        "smile": smile_trades,
        "candidate": _trades(cand_obs, resolutions, args.threshold, "smile"),
        "consensus": consensus_trades,
        "blocked": {m: t for m, t in smile_trades.items() if m not in consensus_trades},
    }
    for name, trades in sets.items():
        for side in ("yes", "no"):
            sided = {m: t for m, t in trades.items() if t[0] == side}
            b = bootstrap_by_event(sided, event_of)
            events = len({event_of[m] for m in sided})
            text = "—" if b is None else f"{b[0]:+.4f}  [{b[1]:+.4f}, {b[2]:+.4f}]"
            print(f"  {name:10s}{side.upper():>4s}  n={len(sided):<4d} events={events:<3d} {text}")

    print("\nper event: markets, Brier legacy / smile / market, smile trades and net/share")
    by_event: dict[str, list[Observation]] = defaultdict(list)
    for o in obs:
        by_event[event_of[o.market_id]].append(o)
    for event in sorted(by_event):
        eo = by_event[event]
        ids = {o.market_id for o in eo}
        r = evaluate(eo, {m: resolutions[m] for m in ids}, **kwargs)
        st = [net for m, (_s, net) in smile_trades.items() if m in ids]
        mean = f"{sum(st) / len(st):+.3f}" if st else "—"
        print(f"  {event}  {len(ids):3d}  {r['legacy']['brier']:.4f} / {r['smile']['brier'] or float('nan'):.4f}"
              f" / {r['market']['brier']:.4f}   {len(st):3d} {mean}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Replay past monthly barrier events through both models")
    parser.add_argument("--asset", choices=sorted(ASSETS), default="btc")
    parser.add_argument("--threshold", type=float, default=0.05)
    parser.add_argument("--min-entry-hours", type=float, default=168.0)
    parser.add_argument("--max-entry-hours", type=float, default=2160.0)
    parser.add_argument("--cadence-hours", type=float, default=4.0)
    parser.add_argument("--lookback-hours", type=float, default=1.0, help="Deribit trades per surface")
    parser.add_argument("--half-spread", type=float, default=0.005, help="synthetic bid/ask around the price")
    parser.add_argument("--workers", type=int, default=6)
    parser.add_argument("--cache-dir", type=Path, default=Path("data/backfill/cache"))
    parser.add_argument("--json-out", type=Path, help="write each scored snapshot as JSON lines")
    args = parser.parse_args(argv)

    # parse_market logs misses to a CWD corpus; keep the replay's out of the repo root.
    market_parser._CORPUS_FILE = args.cache_dir.parent / "unclassified_markets.jsonl"
    fetch = Fetcher(args.cache_dir)
    markets, skipped = discover_markets(fetch, args.asset, datetime.now(UTC))
    events = sorted({m.event for m in markets})
    print(f"{len(events)} events ({events[0] if events else '—'} to {events[-1] if events else '—'}), "
          f"{len(markets)} resolved barrier markets", file=sys.stderr)
    rows, replay_skips = replay(fetch, args.asset, markets, args)
    skipped.update(replay_skips)
    scored_events = sorted({r.market.event for r in rows})
    print(f"{len(rows)} scored snapshots in {len({r.market.market_id for r in rows})} markets, "
          f"{len(scored_events)} events; skipped: {dict(skipped)}")
    print(f"settings: cadence {args.cadence_hours:g}h, Deribit lookback {args.lookback_hours:g}h, "
          f"half-spread {args.half_spread:g}, threshold {args.threshold:g}, "
          f"window {args.min_entry_hours:g}-{args.max_entry_hours:g}h")
    if not rows:
        return 1
    if args.json_out:
        args.json_out.parent.mkdir(parents=True, exist_ok=True)
        with args.json_out.open("w") as fh:
            for r in rows:
                p = r.market.params
                fh.write(json.dumps({
                    "id": r.market.market_id, "event": r.market.event, "ts": r.ts.isoformat(),
                    "exp": p.expiry.isoformat(), "t": p.option_type.value, "k": p.strike,
                    "price": r.price, "pl": r.priced.legacy, "ps": r.priced.smile, "pc": r.priced.candidate,
                    "payout": r.market.payout,
                }) + "\n")
    report(rows, args)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
