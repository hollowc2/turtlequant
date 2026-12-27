#!/usr/bin/env python3
"""Compare PCHIP, piecewise-linear and optional SVI smiles on saved Deribit snapshots.

Offline research only. Loads raw ``get_book_summary_by_currency`` snapshots from
``data/research/deribit_smiles/`` and computes the same metrics as the SVI
interim report: interior leave-one-strike-out IV error, outer-two wing
hold-out IV error, adjacent call-spread digital band misses, non-monotone
digitals, negative Gatheral density counts and calendar arbitrage counts.

The current production smile (LIN) and PCHIP use the same OTM mark-IV inputs.
Pass ``--svi-module`` pointing at a standalone ``svi.py`` (for example from
branch ``research/svi-smile-20261220``) to add the SVI baseline; the SVI fit is
pure numpy but slower on leave-one-out, so workers help.

Usage:
    uv run python scripts/compare_pchip_smile.py
    uv run python scripts/compare_pchip_smile.py --spacing-mins 60 --out report.json
"""

from __future__ import annotations

import argparse
import gzip
import importlib.util
import json
import math
import os
import sys
from collections import defaultdict
from collections.abc import Callable, Iterable
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from statistics import NormalDist

import numpy as np

from turtlequant.smile_convex import convex_smile
from turtlequant.smile_pchip import pchip_smile
from turtlequant.vol_surface import _interp_smile, _parse_deribit_instrument

SNAPSHOT_DIR = Path("data/research/deribit_smiles")
CURRENCIES = ("BTC", "ETH")
YEAR_SECS = 365 * 86400
MIN_DAYS, MAX_DAYS = 7.0, 90.0
MAX_MID_IV_SPREAD = 0.10
SIMPSON_INTERVALS = 32
GRID_POINTS = 400
GRID_PAD = 0.25
BASE_MODELS = ("lin", "pchip", "convex")
_N = NormalDist()
_erf = np.vectorize(math.erf, otypes=[float])


# ---------------------------------------------------------------------------
# Black-76 IV inversion for the reference bid/ask band
# ---------------------------------------------------------------------------


def _norm_cdf(x: np.ndarray) -> np.ndarray:
    return 0.5 * (1.0 + _erf(np.asarray(x, dtype=float) / math.sqrt(2.0)))


def _black76(forward: np.ndarray, strike: np.ndarray, t: float, iv: np.ndarray, is_call: np.ndarray) -> np.ndarray:
    forward, strike, iv = (np.asarray(v, dtype=float) for v in (forward, strike, iv))
    s = np.maximum(iv * math.sqrt(t), 1e-12)
    d1 = (np.log(forward / strike) + 0.5 * s * s) / s
    call = forward * _norm_cdf(d1) - strike * _norm_cdf(d1 - s)
    return np.where(is_call, call, call - (forward - strike))


def _implied_vol(
    price: np.ndarray, forward: np.ndarray, strike: np.ndarray, t: float, is_call: np.ndarray
) -> np.ndarray:
    price, forward, strike = (np.asarray(v, dtype=float) for v in (price, forward, strike))
    is_call = np.asarray(is_call, dtype=bool)
    intrinsic = np.where(is_call, np.maximum(forward - strike, 0.0), np.maximum(strike - forward, 0.0))
    upper = np.where(is_call, forward, strike)
    valid = np.isfinite(price) & (price > intrinsic + 1e-12) & (price < upper) & (t > 0)
    lo, hi = np.full(price.shape, 1e-4), np.full(price.shape, 10.0)
    for _ in range(60):
        mid = 0.5 * (lo + hi)
        too_high = _black76(forward, strike, t, mid, is_call) > price
        hi, lo = np.where(too_high, mid, hi), np.where(too_high, lo, mid)
    iv = 0.5 * (lo + hi)
    return np.where(valid & (iv < 9.99), iv, np.nan)


# ---------------------------------------------------------------------------
# Snapshot loading and one expiry slice
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Quote:
    strike: float
    option_type: str  # "C" or "P"
    mark_iv: float  # annualised; 0 when missing
    bid_price: float = 0.0  # premium in the underlying; 0 when no bid
    ask_price: float = 0.0


@dataclass
class SliceData:
    asset: str
    fetched_at: float
    expiry: float
    t: float
    forward: float
    points: list[Quote]  # every listed option (SVI inputs)
    lin: list[tuple[float, float]]  # (strike, mark IV), OTM, as production smile() reads them
    ref_strike: np.ndarray
    ref_call: np.ndarray
    ref_bid_iv: np.ndarray
    ref_ask_iv: np.ndarray
    ref_mark_iv: np.ndarray
    ref_bid: np.ndarray  # USD premiums
    ref_ask: np.ndarray

    @property
    def ref_mid_iv(self) -> np.ndarray:
        return 0.5 * (self.ref_bid_iv + self.ref_ask_iv)

    @property
    def label(self) -> str:
        return f"{self.asset} {datetime.fromtimestamp(self.expiry, UTC):%Y-%m-%d}"


def load_snapshot(path: Path) -> dict:
    with gzip.open(path, "rt", encoding="utf-8") as handle:
        return json.load(handle)


def _fetched_ts(path: Path) -> float:
    stamp = path.name.removeprefix("deribit-").removesuffix(".json.gz")
    date, clock = stamp.split("T")
    return datetime.fromisoformat(f"{date}T{clock.replace('-', ':', 2)}".replace("+00-00", "+00:00")).timestamp()


def spaced(paths: list[Path], spacing_secs: float) -> list[Path]:
    chosen, last = [], -math.inf
    for path in sorted(paths):
        ts = _fetched_ts(path)
        if ts - last >= spacing_secs:
            chosen.append(path)
            last = ts
    return chosen


def build_slice(asset: str, fetched: float, expiry: float, forward: float, rows) -> SliceData | None:
    t = (expiry - fetched) / YEAR_SECS
    points, lin, ref = [], [], []
    for strike, kind, row in rows:
        mark = (row.get("mark_iv") or 0.0) / 100.0
        bid, ask = float(row.get("bid_price") or 0.0), float(row.get("ask_price") or 0.0)
        points.append(Quote(strike, kind, mark, bid, ask))
        if (strike >= forward) != (kind == "C"):
            continue
        if mark > 0:
            lin.append((strike, mark))
        if bid > 0 and ask > 0:
            ref.append((strike, kind == "C", mark, bid * forward, ask * forward))
    if not ref:
        return None
    ref.sort()
    strike, call, mark, bid, ask = (np.array(col) for col in zip(*ref))
    bid_iv = _implied_vol(bid, forward, strike, t, call)
    ask_iv = _implied_vol(ask, forward, strike, t, call)
    keep = np.isfinite(bid_iv) & np.isfinite(ask_iv) & (ask_iv >= bid_iv) & (ask_iv - bid_iv <= MAX_MID_IV_SPREAD)
    return SliceData(
        asset, fetched, expiry, t, forward, points, sorted(lin),
        strike[keep], call[keep], bid_iv[keep], ask_iv[keep], mark[keep], bid[keep], ask[keep],
    )


def slices_of(snapshot: dict, min_days: float = MIN_DAYS, max_days: float = MAX_DAYS) -> list[SliceData]:
    fetched = datetime.fromisoformat(snapshot["fetched_at"]).timestamp()
    out = []
    for ccy in CURRENCIES:
        by_expiry: dict[float, list[tuple[float, str, dict]]] = defaultdict(list)
        for row in snapshot.get(ccy, []):
            parsed = _parse_deribit_instrument(row.get("instrument_name", ""))
            if parsed is not None:
                by_expiry[parsed[1].timestamp()].append((parsed[0], parsed[2], row))
        for expiry, rows in sorted(by_expiry.items()):
            days = (expiry - fetched) / 86400
            if not min_days <= days <= max_days:
                continue
            forwards = [float(r["underlying_price"]) for _, _, r in rows if r.get("underlying_price")]
            if not forwards:
                continue
            data = build_slice(ccy.lower(), fetched, expiry, float(np.median(forwards)), rows)
            if data is not None:
                out.append(data)
    return out


# ---------------------------------------------------------------------------
# Models: iv(K), slope dsigma/dK and density check
# ---------------------------------------------------------------------------


@dataclass
class Model:
    iv: Callable[[float], float]
    slope: Callable[[float], float]
    density_g: Callable[[np.ndarray], np.ndarray] | None = None
    digital: Callable[[float], float] | None = None


def _gatheral_g(ks: np.ndarray, w: np.ndarray, w1: np.ndarray, w2: np.ndarray) -> np.ndarray:
    safe = np.where(w > 0.0, w, 1.0)
    g = (1.0 - ks * w1 / (2.0 * safe)) ** 2 - (w1**2 / 4.0) * (1.0 / safe + 0.25) + w2 / 2.0
    return np.where(w > 0.0, g, -np.inf)


def _linear_density(pts: list[tuple[float, float]], forward: float, t: float) -> Callable[[np.ndarray], np.ndarray]:
    ordered = sorted((math.log(k / forward), iv) for k, iv in pts)
    knots = np.array([k for k, _ in ordered])
    ivs = np.array([iv for _, iv in ordered])

    def density_g(ks_in: np.ndarray) -> np.ndarray:
        ks = np.asarray(ks_in, dtype=float)
        if knots.size == 1:
            iv = np.full_like(ks, ivs[0])
            slope = np.zeros_like(ks)
        else:
            inside = (ks >= knots[0]) & (ks <= knots[-1])
            idx = np.clip(np.searchsorted(knots, ks, side="right") - 1, 0, knots.size - 2)
            h = knots[idx + 1] - knots[idx]
            slope = np.where(h > 0.0, (ivs[idx + 1] - ivs[idx]) / np.where(h > 0.0, h, 1.0), 0.0)
            slope = np.where(inside, slope, 0.0)
            iv = np.where(
                inside,
                ivs[idx] + slope * (ks - knots[idx]),
                np.where(ks < knots[0], ivs[0], ivs[-1]),
            )
        w = t * iv * iv
        w1 = 2.0 * t * iv * slope
        w2 = 2.0 * t * slope * slope
        return _gatheral_g(ks, w, w1, w2)

    return density_g


def linear_model(lin: list[tuple[float, float]], forward: float, t: float) -> Model | None:
    """Production smile() at a listed expiry: _interp_smile in K/F, ±1% central difference."""
    pts = [(k / forward, iv) for k, iv in lin]
    if not pts:
        return None

    def iv(strike: float) -> float:
        value = _interp_smile(pts, strike / forward)
        return float(value) if value is not None else float("nan")

    def slope(strike: float) -> float:
        h = 0.01 * strike
        return (iv(strike + h) - iv(strike - h)) / (2 * h)

    return Model(iv, slope, _linear_density(pts, forward, t))


def pchip_model(lin: list[tuple[float, float]], forward: float, t: float) -> Model | None:
    smile = pchip_smile([k for k, _ in lin], [iv for _, iv in lin], forward, t)
    if smile is None:
        return None
    return Model(smile.iv, smile.dsigma_dk, smile.density_g)


def convex_model(
    lin: list[tuple[float, float]], forward: float, t: float, weight_mode: str | None = None
) -> Model | None:
    kwargs = {} if weight_mode is None else {"weight_mode": weight_mode}
    smile = convex_smile([k for k, _ in lin], [iv for _, iv in lin], forward, t, **kwargs)
    if smile is None:
        return None
    return Model(smile.iv, smile.dsigma_dk, smile.density_g, smile.digital)


def svi_model(points: list[Quote], forward: float, t: float, svi_mod) -> Model | None:
    if svi_mod is None:
        return None
    fit = svi_mod.fit_slice(points, forward, t)
    if fit is None:
        return None
    return Model(fit.iv, fit.dsigma_dk, lambda ks: np.asarray(fit.params.density_g(np.asarray(ks, float))))


def models_for(
    data: SliceData,
    models: tuple[str, ...],
    svi_mod,
    lo: float = 0.0,
    hi: float = math.inf,
    drop: float | None = None,
    convex_weight_mode: str | None = None,
) -> dict[str, Model | None]:
    def kept(strike: float) -> bool:
        return lo <= strike <= hi and strike != drop

    lin = [(k, v) for k, v in data.lin if kept(k)]
    out: dict[str, Model | None] = {}
    for name in models:
        if name == "lin":
            out[name] = linear_model(lin, data.forward, data.t)
        elif name == "pchip":
            out[name] = pchip_model(lin, data.forward, data.t)
        elif name == "convex":
            out[name] = convex_model(lin, data.forward, data.t, convex_weight_mode)
        elif name == "svi":
            out[name] = svi_model([q for q in data.points if kept(q.strike)], data.forward, data.t, svi_mod)
        else:  # pragma: no cover - models tuple is controlled by the CLI
            raise ValueError(f"unknown model {name!r}")
    return out


# ---------------------------------------------------------------------------
# Digital pricing and slice metrics
# ---------------------------------------------------------------------------


def digital(forward: float, strike: float, t: float, sigma: float, slope: float) -> float:
    """Unclamped N(d2) - vega * dsigma/dK, matching terminal_above_probability before clamping."""
    if sigma <= 0:
        return 1.0 if forward > strike else 0.0
    s = sigma * math.sqrt(t)
    d1 = (math.log(forward / strike) + 0.5 * s * s) / s
    return _N.cdf(d1 - s) - forward * _N.pdf(d1) * math.sqrt(t) * slope


def model_digital(model: Model, data: SliceData, strike: float) -> float:
    if model.digital is not None:
        return model.digital(strike)
    return digital(data.forward, strike, data.t, model.iv(strike), model.slope(strike))


def average_digital(model: Model, data: SliceData, k1: float, k2: float) -> float:
    xs = np.linspace(k1, k2, SIMPSON_INTERVALS + 1)
    ys = np.array([model_digital(model, data, float(x)) for x in xs])
    coef = np.ones(SIMPSON_INTERVALS + 1)
    coef[1:-1:2], coef[2:-1:2] = 4, 2
    return float(np.sum(coef * ys) / (3 * SIMPSON_INTERVALS))


def evaluate_slice(
    data: SliceData,
    models: tuple[str, ...],
    svi_mod,
    convex_weight_mode: str | None = None,
) -> dict:
    n = len(data.ref_strike)
    out: dict = {
        "label": data.label,
        "asset": data.asset,
        "expiry": data.expiry,
        "fetched_at": data.fetched_at,
        "days": data.t * 365,
        "n_ref": n,
        "n_lin_inputs": len(data.lin),
        "listed_beyond_ref": bool(
            n and data.lin
            and (data.lin[0][0] < data.ref_strike[0] or data.lin[-1][0] > data.ref_strike[-1])
        ),
    }
    everything = np.ones(n, dtype=bool)
    full = models_for(data, models, svi_mod, convex_weight_mode=convex_weight_mode)
    for m in models:
        out[f"{m}_ok"] = full[m] is not None
    mid, mark = data.ref_mid_iv, data.ref_mark_iv
    models_ok = [m for m in models if full[m] is not None]

    # 1. Fit at the reference strikes.
    for m in models_ok:
        ivs = np.array([full[m].iv(float(k)) for k in data.ref_strike])
        out[f"fit_err_{m}"] = np.abs(ivs - mid).tolist()
        out[f"fit_inside_{m}"] = int(np.sum((ivs >= data.ref_bid_iv) & (ivs <= data.ref_ask_iv)))

    # 2. Leave one interior reference strike out.
    loo: dict[str, list] = defaultdict(list)
    for i in range(1, n - 1):
        keep = everything.copy()
        keep[i] = False
        held = models_for(
            data, models, svi_mod, drop=float(data.ref_strike[i]), convex_weight_mode=convex_weight_mode
        )
        for m in models:
            if held[m] is None:
                loo[f"fail_{m}"].append(i)
                continue
            iv = held[m].iv(float(data.ref_strike[i]))
            loo[f"err_{m}"].append((i, float(abs(iv - mid[i])), float(abs(iv - mark[i]))))
    out["loo"] = dict(loo)
    out["loo_n"] = max(n - 2, 0)

    # 3. Wing hold-out: the outer two reference strikes on each side.
    wing: dict[str, list] = defaultdict(list)
    if n >= 10:
        keep = everything.copy()
        keep[[0, 1, n - 2, n - 1]] = False
        held = models_for(
            data,
            models,
            svi_mod,
            lo=float(data.ref_strike[2]),
            hi=float(data.ref_strike[n - 3]),
            convex_weight_mode=convex_weight_mode,
        )
        for m in models:
            if held[m] is None:
                wing[f"fail_{m}"].append(1)
                continue
            for i in (0, 1, n - 2, n - 1):
                iv = held[m].iv(float(data.ref_strike[i]))
                wing[f"err_{m}"].append((i, float(abs(iv - mid[i])), float(abs(iv - mark[i]))))
    out["wing"] = dict(wing)
    out["wing_eligible"] = n >= 10

    # 4. Average digital over adjacent strikes vs the call/put-spread band.
    band = {"pairs": 0, **{f"miss_{m}": 0 for m in models_ok}}
    for i in range(n - 1):
        k1, k2 = float(data.ref_strike[i]), float(data.ref_strike[i + 1])
        if data.ref_call[i] != data.ref_call[i + 1]:
            continue
        width = k2 - k1
        if data.ref_call[i]:
            lo = (data.ref_bid[i] - data.ref_ask[i + 1]) / width
            hi = (data.ref_ask[i] - data.ref_bid[i + 1]) / width
        else:
            lo = 1 - (data.ref_ask[i + 1] - data.ref_bid[i]) / width
            hi = 1 - (data.ref_bid[i + 1] - data.ref_ask[i]) / width
        band["pairs"] += 1
        for m in models_ok:
            value = average_digital(full[m], data, k1, k2)
            if not lo - 1e-12 <= value <= hi + 1e-12:
                band[f"miss_{m}"] += 1
    out["band"] = band

    # 5. Arbitrage and density on a strike grid wider than the quotes.
    if n:
        ks = np.linspace(
            math.log(data.ref_strike[0] / data.forward) - GRID_PAD,
            math.log(data.ref_strike[-1] / data.forward) + GRID_PAD,
            GRID_POINTS,
        )
        arb = {}
        for m in models_ok:
            p = np.array([model_digital(full[m], data, float(data.forward * math.exp(k))) for k in ks])
            rises = np.diff(p) > 1e-9
            max_rise = float(np.max(p - np.minimum.accumulate(p)))
            entry = {
                "nonmonotone_points": int(rises.sum()),
                "outside_01": int(np.sum((p < 0) | (p > 1))),
                "max_rise": max_rise,
            }
            if full[m].density_g is not None:
                entry["g_negative_points"] = int(np.sum(full[m].density_g(ks) < 0))
            arb[m] = entry
        out["arb"] = arb
        kc = np.linspace(-0.3, 0.3, 61)
        out["w_grid"] = {
            m: [float(full[m].iv(float(data.forward * math.exp(k))) ** 2 * data.t) for k in kc]
            for m in models_ok
        }
    return out


# ---------------------------------------------------------------------------
# Aggregation and calendar check
# ---------------------------------------------------------------------------


def _q(values: Iterable[float], q: float) -> float | None:
    values = list(values)
    return float(np.quantile(values, q)) * 100 if values else None  # vol points


def aggregate(results: list[dict], key: Callable[[dict], str], models: tuple[str, ...]) -> dict[str, dict]:
    groups: dict[str, list[dict]] = defaultdict(list)
    for r in results:
        groups[key(r)].append(r)
    table = {}
    for name, rows in sorted(groups.items()):
        ok = [r for r in rows if all(r[f"{m}_ok"] for m in models)]
        row: dict = {"slices": len(rows)}
        for m in models:
            row[f"{m}_fail"] = sum(not r[f"{m}_ok"] for r in rows)
        n_ref = sum(r["n_ref"] for r in ok)
        row["ref_strikes"] = n_ref
        for m in models:
            fit = [e for r in ok for e in r.get(f"fit_err_{m}", [])]
            row[f"fit_med_{m}"] = _q(fit, 0.5)
            row[f"fit_inside_{m}"] = sum(r.get(f"fit_inside_{m}", 0) for r in ok) / n_ref if n_ref else None
        for test in ("loo", "wing"):
            common = []
            for r in rows:
                errs = {m: {i: (a, b) for i, a, b in r[test].get(f"err_{m}", [])} for m in models}
                shared = set.intersection(*(set(e) for e in errs.values()))
                common += [{m: errs[m][i] for m in models} for i in sorted(shared)]
            row[f"{test}_points"] = len(common)
            row[f"{test}_attempts"] = (
                sum(r["loo_n"] for r in rows) if test == "loo" else sum(r["wing_eligible"] for r in rows)
            )
            for m in models:
                row[f"{test}_{m}_failures"] = sum(len(r[test].get(f"fail_{m}", [])) for r in rows)
                row[f"{test}_med_{m}"] = _q((c[m][0] for c in common), 0.5)
                row[f"{test}_p90_{m}"] = _q((c[m][0] for c in common), 0.9)
                row[f"{test}_med_mark_{m}"] = _q((c[m][1] for c in common), 0.5)
        row["band_pairs"] = sum(r["band"]["pairs"] for r in ok)
        for m in models:
            row[f"band_miss_{m}"] = sum(r["band"].get(f"miss_{m}", 0) for r in ok)
            row[f"nonmono_slices_{m}"] = sum(
                r.get("arb", {}).get(m, {}).get("nonmonotone_points", 0) > 0 for r in rows
            )
            row[f"nonmono_points_{m}"] = sum(r.get("arb", {}).get(m, {}).get("nonmonotone_points", 0) for r in rows)
            row[f"outside01_points_{m}"] = sum(r.get("arb", {}).get(m, {}).get("outside_01", 0) for r in rows)
            row[f"g_negative_slices_{m}"] = sum(
                r.get("arb", {}).get(m, {}).get("g_negative_points", 0) > 0 for r in rows
            )
            row[f"g_negative_points_{m}"] = sum(
                r.get("arb", {}).get(m, {}).get("g_negative_points", 0) for r in rows
            )
            row[f"max_rise_pp_{m}"] = 100 * max(
                (r.get("arb", {}).get(m, {}).get("max_rise", 0.0) for r in rows), default=0.0
            )
        row["listed_beyond_ref_slices"] = sum(r["listed_beyond_ref"] for r in rows)
        table[name] = row
    return table


def calendar_counts(results: list[dict], models: tuple[str, ...]) -> dict[str, int]:
    """Adjacent in-window expiry pairs where total variance falls with T somewhere on |k| <= 0.3."""
    by_snapshot: dict[tuple[float, str], list[dict]] = defaultdict(list)
    for r in results:
        if "w_grid" in r:
            by_snapshot[(r["fetched_at"], r["asset"])].append(r)
    counts = {"pairs": 0, **{m: 0 for m in models}}
    for rows in by_snapshot.values():
        rows.sort(key=lambda r: r["expiry"])
        for near, far in zip(rows, rows[1:]):
            counts["pairs"] += 1
            for m in models:
                if m in near["w_grid"] and m in far["w_grid"]:
                    counts[m] += int(any(b < a - 1e-12 for a, b in zip(near["w_grid"][m], far["w_grid"][m])))
    return counts


# ---------------------------------------------------------------------------
# Parallel evaluation and CLI
# ---------------------------------------------------------------------------


def load_svi_module(path: str | None):
    if not path:
        return None
    spec = importlib.util.spec_from_file_location("_svi_research", path)
    if spec is None or spec.loader is None:
        raise ValueError(f"cannot load SVI module from {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _models_for_svi(svi_mod) -> tuple[str, ...]:
    return BASE_MODELS + (("svi",) if svi_mod is not None else ())


def _evaluate_path(payload: tuple[str, str | None, str | None]) -> list[dict]:
    path_str, svi_path, convex_weight_mode = payload
    svi_mod = load_svi_module(svi_path)
    models = _models_for_svi(svi_mod)
    return [
        evaluate_slice(data, models, svi_mod, convex_weight_mode)
        for data in slices_of(load_snapshot(Path(path_str)))
    ]


def _fmt(v: object, digits: int = 2) -> str:
    if v is None:
        return "-"
    if isinstance(v, float):
        return f"{v:.{digits}f}"
    return str(v)


def print_compact(
    by_asset: dict[str, dict],
    pooled: dict,
    calendar: dict[str, int],
    models: tuple[str, ...],
    snapshots: int,
) -> None:
    print(f"{snapshots} snapshots, {pooled['slices']} slices\n")
    print(
        "| group | model | slices | LOO med | LOO p90 | wing med | wing p90 | band miss/pairs "
        "| nonmono slices/points | density neg slices/points | max rise pp |"
    )
    print("|---|---|---|---|---|---|---|---|---|---|---|")
    groups = list(by_asset.items()) + [("pooled", pooled)]
    for group, row in groups:
        for m in models:
            band = f"{row[f'band_miss_{m}']}/{row['band_pairs']}"
            nonmono = f"{row[f'nonmono_slices_{m}']}/{row[f'nonmono_points_{m}']}"
            density = f"{row[f'g_negative_slices_{m}']}/{row[f'g_negative_points_{m}']}"
            print(
                f"| {group} | {m} | {row['slices']} | {_fmt(row[f'loo_med_{m}'])} "
                f"| {_fmt(row[f'loo_p90_{m}'])} | {_fmt(row[f'wing_med_{m}'])} "
                f"| {_fmt(row[f'wing_p90_{m}'])} | {band} | {nonmono} | {density} "
                f"| {_fmt(row[f'max_rise_pp_{m}'])} |"
            )
    print(f"\ncalendar violations (adjacent in-window pairs): {calendar}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--dir", type=Path, default=SNAPSHOT_DIR)
    parser.add_argument("--spacing-mins", type=float, default=0.0, help="use snapshots at least this far apart")
    parser.add_argument("--limit", type=int, default=0, help="evaluate at most this many snapshots")
    parser.add_argument("--svi-module", type=Path, help="standalone svi.py to include SVI in the comparison")
    parser.add_argument("--convex-weight-mode", help="weights for convex_smile (uniform, vega, vega2, inv_vega2)")
    parser.add_argument("--workers", type=int, default=1)
    parser.add_argument("--out", type=Path)
    args = parser.parse_args(argv)

    paths = spaced(list(args.dir.glob("deribit-*.json.gz")), args.spacing_mins * 60)
    if args.limit > 0:
        paths = paths[: args.limit]
    if not paths:
        print(f"no snapshots in {args.dir}")
        return 1

    svi_path = str(args.svi_module) if args.svi_module else None
    svi_mod = load_svi_module(svi_path)
    models = _models_for_svi(svi_mod)
    payloads = [(str(p), svi_path, args.convex_weight_mode) for p in paths]
    if args.workers > 1 and len(payloads) > 1:
        with ProcessPoolExecutor(max_workers=min(args.workers, os.cpu_count() or 1)) as pool:
            per_snapshot = list(pool.map(_evaluate_path, payloads))
    else:
        per_snapshot = [_evaluate_path(payload) for payload in payloads]
    results = [r for rows in per_snapshot for r in rows]

    stamps = [datetime.fromtimestamp(_fetched_ts(p), UTC).isoformat() for p in paths]
    by_slice = aggregate(results, lambda r: r["label"], models)
    by_asset = aggregate(results, lambda r: r["asset"], models)
    pooled = aggregate(results, lambda _r: "pooled", models)["pooled"]
    calendar = calendar_counts(results, models)
    out = {
        "snapshots": stamps,
        "by_slice": by_slice,
        "by_asset": by_asset,
        "pooled": pooled,
        "calendar": calendar,
    }
    print(f"snapshots: {stamps[0]} .. {stamps[-1]}")
    if svi_mod is None:
        print("SVI: not loaded (pass --svi-module to include it)")
    print_compact(by_asset, pooled, calendar, models, len(paths))
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(json.dumps(out, indent=1, default=str))
        print(f"\nwrote {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
