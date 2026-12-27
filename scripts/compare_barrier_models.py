#!/usr/bin/env python3
"""Offline read-only comparison of four barrier touch pricers.

Reads ``snapshot-*.json.gz`` and ``binance-minutes.sqlite`` from
``--research-dir``.  No network, orders, state writes or bot imports.  For each
in-window touch row it scores four probability models plus the market mid:

* Brier score (event-weighted and equal-market),
* reliability bins and expected calibration error,
* hypothetical net edge per share on the first observation per market, using
  the side with probability >= 0.5 bought at the executable ask plus fee.

Results are stratified by option type (``barrier`` / ``barrier_down``) and
asset.  The CLI reuses ``analyze_maker_edge``'s quote, resolution and
``rule_start`` semantics (``resolve_yes``) so labels match the maker study.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from statistics import median
from typing import Any

from turtlequant.barrier_models import TOUCH_MODELS
from turtlequant.market_parser import OptionType
from turtlequant.research_capture import smile_rows
from turtlequant.smile_convex import convex_smile
from turtlequant.vol_surface import _parse_deribit_instrument

_SCRIPT_DIR = Path(__file__).resolve().parent
if str(_SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPT_DIR))
from analyze_maker_edge import (  # noqa: E402
    MinuteCandles,
    load_snapshots,
    parse_ts,
    resolve_yes,
    row_quotes,
    taker_cost,
    _finite,
)

YEAR_SECS = 365.0 * 86400.0
MODEL_NAMES = (*TOUCH_MODELS.keys(), "market_mid")
OPTION_TYPES = (OptionType.BARRIER.value, OptionType.BARRIER_DOWN.value)


def _clamp_probability(value: float) -> float:
    return max(0.0, min(1.0, value))


# ---------------------------------------------------------------------------
# Smile construction from the snapshot's raw Deribit rows
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _CurveSlice:
    t: float
    forward: float
    strikes: tuple[float, ...]
    ivs: tuple[float, ...]


class SmileFactory:
    """Lazily fit one ConvexSmile per (asset, market expiry) from raw rows."""

    def __init__(self, snapshot: Any) -> None:
        self.snapshot = snapshot
        self._raw_cache: dict[str, list[_CurveSlice]] = {}
        self._fit_cache: dict[tuple[str, str], tuple[Any, str]] = {}

    def _raw_slices(self, asset: str) -> list[_CurveSlice]:
        if asset in self._raw_cache:
            return self._raw_cache[asset]
        rows: list[dict] = []
        try:
            rows = smile_rows(self.snapshot.data, asset)
        except Exception:
            rows = []
        if not rows:
            raw = (self.snapshot.data.get("deribit_smiles") or {}).get(asset) or {}
            if isinstance(raw, dict) and isinstance(raw.get("rows"), list):
                rows = [r for r in raw["rows"] if isinstance(r, dict)]
        by_expiry: dict[float, list[tuple[float, str, dict]]] = defaultdict(list)
        for row in rows:
            parsed = _parse_deribit_instrument(str(row.get("instrument_name") or ""))
            if parsed is None:
                continue
            strike, expiry, kind = parsed
            by_expiry[expiry.timestamp()].append((float(strike), kind, row))
        slices: list[_CurveSlice] = []
        now = self.snapshot.ts.timestamp()
        for expiry_ts, entries in sorted(by_expiry.items()):
            t = (expiry_ts - now) / YEAR_SECS
            if t <= 0.0:
                continue
            forwards = [
                float(r["underlying_price"])
                for _, _, r in entries
                if _finite(r.get("underlying_price")) is not None
                and float(r["underlying_price"]) > 0.0
            ]
            if not forwards:
                continue
            forward = float(median(forwards))
            points: list[tuple[float, float]] = []
            for strike, kind, row in entries:
                mark = _finite(row.get("mark_iv"))
                if mark is None or mark <= 0.0:
                    continue
                iv = mark / 100.0
                if (strike >= forward) != (kind == "C"):
                    continue
                points.append((strike, iv))
            if len(points) >= 2:
                points.sort()
                slices.append(
                    _CurveSlice(
                        t=t,
                        forward=forward,
                        strikes=tuple(p[0] for p in points),
                        ivs=tuple(p[1] for p in points),
                    )
                )
        self._raw_cache[asset] = slices
        return slices

    def get(
        self,
        asset: str,
        expiry: datetime,
        forward: float,
        T: float,
        row: dict,
    ) -> tuple[Any, str]:
        key = (asset, expiry.isoformat())
        if key in self._fit_cache:
            return self._fit_cache[key]
        slices = self._raw_slices(asset)
        if slices:
            nearest = min(slices, key=lambda s: abs(s.t - T))
            try:
                fitted = convex_smile(
                    list(nearest.strikes), list(nearest.ivs), forward, T
                )
            except (ValueError, ZeroDivisionError, OverflowError):
                fitted = None
            if fitted is not None:
                result = (fitted, "raw_convex")
                self._fit_cache[key] = result
                return result
        sigma = (
            _finite(row.get("sigma_smile"))
            or _finite(row.get("sigma_legacy"))
            or _finite(row.get("v"))
        )
        if sigma is None or sigma <= 0.0:
            sigma = 0.5
        slope = _finite(row.get("dsigma_dk")) or 0.0
        base_strike = float(row.get("k") or forward)

        def fallback(strike: float) -> tuple[float, float]:
            iv = sigma + slope * (strike - base_strike)
            return max(1e-4, min(10.0, iv)), slope

        result = (fallback, "row_fallback")
        self._fit_cache[key] = result
        return result


# ---------------------------------------------------------------------------
# Observation and metric collection
# ---------------------------------------------------------------------------


def _side_quotes(row: dict) -> dict[str, tuple[float, float]]:
    quotes = row_quotes(row)
    out = {side: (q.bid, q.ask) for side, q in quotes.items()}
    if "YES" in out and "NO" not in out:
        bid, ask = out["YES"]
        if 0.0 < 1.0 - ask <= 1.0 and 0.0 < 1.0 - bid <= 1.0:
            out["NO"] = (1.0 - ask, 1.0 - bid)
    if "NO" in out and "YES" not in out:
        bid, ask = out["NO"]
        if 0.0 < 1.0 - ask <= 1.0 and 0.0 < 1.0 - bid <= 1.0:
            out["YES"] = (1.0 - ask, 1.0 - bid)
    return out


def _market_mid(quotes: dict[str, tuple[float, float]]) -> float | None:
    if "YES" in quotes:
        bid, ask = quotes["YES"]
        return 0.5 * (bid + ask)
    if "NO" in quotes:
        bid, ask = quotes["NO"]
        return 1.0 - 0.5 * (bid + ask)
    return None


def collect_observations(
    snapshots: list[Any],
    candles: MinuteCandles,
    *,
    min_entry_hours: float,
    max_entry_hours: float,
) -> tuple[list[dict], dict[str, int]]:
    excluded: dict[str, int] = defaultdict(int)
    observations: list[dict] = []
    resolution_cache: dict[str, float | None] = {}
    model_errors: dict[str, int] = defaultdict(int)
    smile_sources: dict[str, int] = defaultdict(int)

    for snapshot in snapshots:
        factory: SmileFactory | None = None
        for row in snapshot.data.get("rows") or []:
            if not isinstance(row, dict):
                continue
            market_id = str(row.get("id") or "")
            option_type = str(row.get("t") or "")
            if option_type not in OPTION_TYPES:
                excluded["not_barrier"] += 1
                continue
            if not market_id:
                excluded["missing_market_id"] += 1
                continue
            expiry = parse_ts(row.get("exp"))
            if expiry is None or snapshot.ts >= expiry:
                excluded["expired_or_invalid_expiry"] += 1
                continue
            hours = (expiry - snapshot.ts).total_seconds() / 3600.0
            if hours < min_entry_hours or (max_entry_hours > 0.0 and hours > max_entry_hours):
                excluded["outside_entry_window"] += 1
                continue
            asset = str(row.get("a") or "")
            strike = _finite(row.get("k"))
            spot = _finite(row.get("spot"))
            if spot is None or spot <= 0.0:
                spots = snapshot.data.get("spots") if isinstance(snapshot.data.get("spots"), dict) else {}
                spot = _finite(spots.get(asset))
            forward = _finite(row.get("forward"))
            if (
                not asset or strike is None or strike <= 0.0
                or spot is None or spot <= 0.0
                or forward is None or forward <= 0.0
            ):
                excluded["missing_inputs"] += 1
                continue
            if market_id not in resolution_cache:
                resolution_cache[market_id] = resolve_yes(row, candles)
            payout_yes = resolution_cache[market_id]
            if payout_yes is None:
                excluded["unresolved_or_incomplete_minutes"] += 1
                continue
            T = (expiry - snapshot.ts).total_seconds() / YEAR_SECS
            if factory is None:
                factory = SmileFactory(snapshot)
            try:
                smile, source = factory.get(asset, expiry, forward, T, row)
            except Exception:
                excluded["smile_build_failed"] += 1
                continue
            smile_sources[source] += 1
            quotes = _side_quotes(row)
            mid_yes = _market_mid(quotes)
            predictions: dict[str, float | None] = {}
            kind = OptionType(option_type)
            for name, model in TOUCH_MODELS.items():
                try:
                    predictions[name] = _clamp_probability(
                        float(model(spot, strike, T, forward, smile, kind))
                    )
                except (ValueError, OverflowError, ZeroDivisionError):
                    model_errors[name] += 1
                    predictions[name] = None
            predictions["market_mid"] = mid_yes
            observations.append(
                {
                    "ts": snapshot.ts,
                    "market_id": market_id,
                    "asset": asset,
                    "option_type": option_type,
                    "payout_yes": float(payout_yes),
                    "quotes": quotes,
                    "predictions": predictions,
                }
            )
    excluded["model_errors"] = dict(model_errors)  # type: ignore[assignment]
    excluded["smile_sources"] = dict(smile_sources)  # type: ignore[assignment]
    return observations, dict(excluded)


def _mean(values: list[float]) -> float | None:
    return sum(values) / len(values) if values else None


def _reliability(pairs: list[tuple[float, float]]) -> dict[str, Any]:
    bins = []
    ece = 0.0
    total = len(pairs)
    for index in range(10):
        lo, hi = index / 10.0, (index + 1) / 10.0
        selected = [
            (p, y) for p, y in pairs
            if (lo <= p < hi) or (index == 9 and p <= 1.0 and p >= hi)
        ]
        count = len(selected)
        if count == 0:
            bins.append(
                {"bin": [round(lo, 2), round(hi, 2)], "n": 0, "predicted": None, "observed": None}
            )
            continue
        predicted = sum(p for p, _ in selected) / count
        observed = sum(y for _, y in selected) / count
        ece += count / total * abs(predicted - observed)
        bins.append(
            {
                "bin": [round(lo, 2), round(hi, 2)],
                "n": count,
                "predicted": predicted,
                "observed": observed,
            }
        )
    return {"bins": bins, "ece": ece if total else None}


def _net_edge(
    observations: list[dict],
    model_name: str,
) -> dict[str, Any]:
    """Hypothetical per-share edge on the first observation of each market."""
    first: dict[str, dict] = {}
    for observation in observations:
        first.setdefault(observation["market_id"], observation)
    expected_mid: list[float] = []
    expected_ask: list[float] = []
    realized: list[float] = []
    wins = 0
    for observation in first.values():
        p_yes = observation["predictions"].get(model_name)
        quotes = observation["quotes"]
        if p_yes is None or "YES" not in quotes or "NO" not in quotes:
            continue
        yes_bid, yes_ask = quotes["YES"]
        _no_bid, no_ask = quotes["NO"]
        yes_mid = 0.5 * (yes_bid + yes_ask)
        pay_yes = observation["payout_yes"]
        yes_cost, no_cost = taker_cost(yes_ask), taker_cost(no_ask)
        if p_yes >= 0.5:
            side_prob, side_mid = p_yes, yes_mid
            side_cost, payout = yes_cost, pay_yes
        else:
            side_prob = 1.0 - p_yes
            side_mid = 1.0 - yes_mid
            side_cost = no_cost
            payout = 1.0 - pay_yes
        expected_mid.append(side_prob - side_mid)
        expected_ask.append(side_prob - side_cost)
        net = payout - side_cost
        realized.append(net)
        wins += int(net > 0.0)
    return {
        "n": len(realized),
        "mean_expected_edge_vs_mid": _mean(expected_mid),
        "mean_expected_edge_vs_ask": _mean(expected_ask),
        "mean_hypothetical_net_per_share": _mean(realized),
        "win_rate": (wins / len(realized)) if realized else None,
    }


def metrics_for(observations: list[dict]) -> dict[str, Any]:
    markets = {o["market_id"] for o in observations}
    brier: dict[str, float | None] = {}
    brier_equal_market: dict[str, float | None] = {}
    reliability: dict[str, Any] = {}
    net_edge: dict[str, Any] = {}
    for model_name in MODEL_NAMES:
        pairs = [
            (float(o["predictions"][model_name]), float(o["payout_yes"]))
            for o in observations
            if o["predictions"].get(model_name) is not None
        ]
        brier[model_name] = (
            _mean([(p - y) ** 2 for p, y in pairs]) if pairs else None
        )
        by_market: dict[str, list[tuple[float, float]]] = defaultdict(list)
        for observation in observations:
            value = observation["predictions"].get(model_name)
            if value is not None:
                by_market[observation["market_id"]].append(
                    (float(value), float(observation["payout_yes"]))
                )
        per_market = [
            _mean([(p - y) ** 2 for p, y in rows]) for rows in by_market.values()
        ]
        valid_market = [v for v in per_market if v is not None]
        brier_equal_market[model_name] = _mean(valid_market) if valid_market else None
        reliability[model_name] = _reliability(pairs)
        net_edge[model_name] = _net_edge(observations, model_name)
    return {
        "n_observations": len(observations),
        "n_markets": len(markets),
        "brier": brier,
        "brier_equal_market": brier_equal_market,
        "reliability": reliability,
        "hypothetical_net_edge_per_share": net_edge,
    }


def build_report(
    observations: list[dict],
    *,
    snapshots: int,
    excluded: dict[str, Any],
    min_entry_hours: float,
    max_entry_hours: float,
) -> dict[str, Any]:
    assets = sorted({o["asset"] for o in observations})
    strata: dict[str, Any] = {}
    for option_type in OPTION_TYPES:
        selected = [o for o in observations if o["option_type"] == option_type]
        strata[option_type] = {
            "all": metrics_for(selected),
            "by_asset": {
                asset: metrics_for([o for o in selected if o["asset"] == asset])
                for asset in assets
            },
        }
    return {
        "snapshots": snapshots,
        "observations": len(observations),
        "min_entry_hours": min_entry_hours,
        "max_entry_hours": max_entry_hours,
        "models": list(MODEL_NAMES),
        "definitions": {
            "brier": "mean((model_p_yes - payout_yes)^2)",
            "reliability": "10 equal-width probability bins; ECE = sum(n/N*|pred-obs|)",
            "hypothetical_net_edge_per_share": (
                "first observation per market; side chosen by model p_yes >= 0.5; "
                "entry at that side's ask plus taker fee; outcome minus entry cost"
            ),
        },
        "excluded": excluded,
        "overall": metrics_for(observations),
        "strata": strata,
    }


def _fmt(value: object, digits: int = 4) -> str:
    if value is None:
        return "—"
    if isinstance(value, float):
        return f"{value:.{digits}f}"
    return str(value)


def format_report(report: dict[str, Any]) -> str:
    lines = [
        f"snapshots: {report['snapshots']}  observations: {report['observations']}  "
        f"window: {report['min_entry_hours']:g}-{report['max_entry_hours']:g}h",
        "",
        f"{'group':22s} {'model':18s} {'n':>6s} {'brier':>8s} {'brierM':>8s} "
        f"{'ece':>7s} {'expMid':>8s} {'net/sh':>8s} {'win%':>6s}",
    ]
    groups: list[tuple[str, dict[str, Any]]] = [("overall", report["overall"])]
    for option_type, data in report["strata"].items():
        groups.append((f"{option_type}", data["all"]))
        for asset, metrics in data["by_asset"].items():
            groups.append((f"{option_type}/{asset}", metrics))
    for label, metrics in groups:
        for model_name in report["models"]:
            edge = metrics["hypothetical_net_edge_per_share"][model_name]
            win = edge["win_rate"]
            lines.append(
                f"{label:22s} {model_name:18s} {metrics['n_observations']:>6d} "
                f"{_fmt(metrics['brier'][model_name]):>8s} "
                f"{_fmt(metrics['brier_equal_market'][model_name]):>8s} "
                f"{_fmt(metrics['reliability'][model_name]['ece']):>7s} "
                f"{_fmt(edge['mean_expected_edge_vs_mid']):>8s} "
                f"{_fmt(edge['mean_hypothetical_net_per_share']):>8s} "
                f"{(f'{100 * win:.1f}' if win is not None else '—'):>6s}"
            )
    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Offline comparison of four barrier touch pricers",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument("--research-dir", type=Path, required=True)
    parser.add_argument("--min-entry-hours", type=float, default=168.0)
    parser.add_argument("--max-entry-hours", type=float, default=2160.0)
    parser.add_argument("--json", action="store_true", help="print the report as JSON")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    research_dir: Path = args.research_dir
    if not research_dir.exists() or not research_dir.is_dir():
        print(f"research directory not found: {research_dir}", file=sys.stderr)
        return 1
    snapshots = load_snapshots(research_dir)
    if not snapshots:
        print(f"no readable snapshot-*.json.gz files in {research_dir}", file=sys.stderr)
        return 1
    candles = MinuteCandles(research_dir / "binance-minutes.sqlite")
    try:
        observations, excluded = collect_observations(
            snapshots,
            candles,
            min_entry_hours=args.min_entry_hours,
            max_entry_hours=args.max_entry_hours,
        )
    finally:
        candles.close()
    report = build_report(
        observations,
        snapshots=len(snapshots),
        excluded=excluded,
        min_entry_hours=args.min_entry_hours,
        max_entry_hours=args.max_entry_hours,
    )
    if args.json:
        print(json.dumps(report, indent=2, allow_nan=False))
    else:
        print(format_report(report))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
