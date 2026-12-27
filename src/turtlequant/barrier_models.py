"""Standalone research touch pricers; not wired into live trading paths.

Four one-touch probability models share the call signature
``(spot, strike, T, forward, smile_fn, option_type)``:

* ``smile_ratio``: the current ``probability_engine.smile_probability``
  terminal-ratio scaling of the flat GBM touch probability.
* ``forward_flat``: ``barrier_research.forward_touch_probability`` (flat GBM
  touch with the forward-implied drift and the strike's smile IV).
* ``vanna_volga_touch``: closed-form Castagna-Mercurio / Wystup Vanna-Volga
  adjustment using ATM, 25-delta call and 25-delta put smile IVs.
* ``local_vol_pde``: Crank-Nicolson finite differences in ``x = ln(S/F)``
  with absorbing boundary ``u = 1`` at the touch barrier, using Dupire local
  variance from a ``ConvexSmile`` slice (or a supplied sequence of slices).

``smile_fn`` may be a ``ConvexSmile``-like object (``iv(strike)`` and
``dsigma_dk(strike)``; ``density_g(k)`` for the PDE), a callable
``strike -> iv`` or ``strike -> (iv, dsigma_dK)``, or for the PDE a mapping
``{maturity_years: smile}`` / sequence of ``(maturity_years, smile)`` pairs.
Pure numpy + stdlib. Standalone research code.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from math import exp, isfinite, log, sqrt
from statistics import NormalDist
from typing import Any

import numpy as np

from .barrier_research import forward_touch_probability
from .market_parser import MarketParams, OptionType
from .probability_engine import (
    barrier_down_probability,
    barrier_probability,
    smile_probability,
)
from .smile_convex import ConvexSmile, _call_to_iv_array, convex_smile

YEAR_SECS = 365.0 * 86400.0
_EPOCH = datetime(2000, 1, 1, tzinfo=UTC)
_NORMAL = NormalDist()
_SQRT_2PI = sqrt(2.0 * 3.141592653589793)
_DEFAULT_G_FLOOR = 0.05
_MIN_IV = 1e-4
_MAX_IV = 10.0

SmileLike = Any
SmileSpec = Callable[[float], Any] | SmileLike | Mapping[float, SmileLike] | Sequence[Any]


# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------


def _as_option_type(option_type: OptionType | str) -> OptionType:
    try:
        kind = option_type if isinstance(option_type, OptionType) else OptionType(str(option_type))
    except ValueError as exc:
        raise ValueError(f"unsupported option type {option_type!r}") from exc
    if kind not in (OptionType.BARRIER, OptionType.BARRIER_DOWN):
        raise ValueError("touch pricers require barrier or barrier_down")
    return kind


def _validate_common(spot: float, strike: float, T: float, forward: float) -> None:
    if any(not isfinite(v) or v <= 0.0 for v in (spot, strike, forward)):
        raise ValueError("spot, strike and forward must be finite and positive")
    if not isfinite(T) or T < 0.0:
        raise ValueError("T must be finite and non-negative")


def _is_up(kind: OptionType) -> bool:
    return kind == OptionType.BARRIER


def _already_touched(spot: float, strike: float, kind: OptionType) -> bool:
    return spot >= strike if _is_up(kind) else spot <= strike


def _expiry_for(T: float) -> datetime:
    return _EPOCH + timedelta(seconds=T * YEAR_SECS)


def _params(strike: float, T: float, kind: OptionType) -> MarketParams:
    return MarketParams("BTC", strike, _expiry_for(T), kind)


def _pdf(x: float) -> float:
    return exp(-0.5 * x * x) / _SQRT_2PI


def _cdf(x: float) -> float:
    return _NORMAL.cdf(x)


def _flat_touch(
    spot: float,
    strike: float,
    T: float,
    forward: float,
    sigma: float,
    kind: OptionType,
) -> float:
    if _already_touched(spot, strike, kind):
        return 1.0
    if T <= 0.0 or sigma <= 0.0:
        return 0.0
    drift = log(forward / spot) / T
    touch = barrier_probability if _is_up(kind) else barrier_down_probability
    return touch(spot, strike, T, sigma, drift)


def _smile_point(smile_fn: SmileSpec, strike: float) -> tuple[float, float]:
    """Return ``(iv, dsigma/dK)`` from a smile object or callable."""
    if hasattr(smile_fn, "iv") and hasattr(smile_fn, "dsigma_dk"):
        iv = float(smile_fn.iv(strike))  # type: ignore[union-attr]
        slope = float(smile_fn.dsigma_dk(strike))  # type: ignore[union-attr]
    elif hasattr(smile_fn, "iv"):
        iv = float(smile_fn.iv(strike))  # type: ignore[union-attr]
        slope = 0.0
    elif callable(smile_fn):
        value = smile_fn(strike)
        if isinstance(value, (tuple, list)):
            iv = float(value[0])
            slope = float(value[1]) if len(value) > 1 and value[1] is not None else 0.0
        else:
            iv, slope = float(value), 0.0
    else:
        raise ValueError("smile_fn must be callable or expose iv/dsigma_dk")
    if not isfinite(iv) or iv <= 0.0:
        raise ValueError(f"smile implied volatility at strike {strike} must be positive and finite")
    if not isfinite(slope):
        slope = 0.0
    return iv, slope


def _clamp_probability(p: float) -> float:
    return max(0.0, min(1.0, float(p)))


# ---------------------------------------------------------------------------
# 1. Current smile-ratio touch probability
# ---------------------------------------------------------------------------


def smile_ratio(
    spot: float,
    strike: float,
    T: float,
    forward: float,
    smile_fn: SmileSpec,
    option_type: OptionType | str = OptionType.BARRIER,
) -> float:
    """Current ``probability_engine.smile_probability`` touch pricing."""
    kind = _as_option_type(option_type)
    _validate_common(spot, strike, T, forward)
    if _already_touched(spot, strike, kind):
        return 1.0
    if T <= 0.0:
        return 0.0
    sigma, slope = _smile_point(smile_fn, strike)
    return float(
        smile_probability(_params(strike, T, kind), spot, forward, sigma, slope, as_of=_EPOCH)
    )


# ---------------------------------------------------------------------------
# 2. Forward/flat-IV touch probability
# ---------------------------------------------------------------------------


def forward_flat(
    spot: float,
    strike: float,
    T: float,
    forward: float,
    smile_fn: SmileSpec,
    option_type: OptionType | str = OptionType.BARRIER,
) -> float:
    """``barrier_research.forward_touch_probability`` with the strike IV."""
    kind = _as_option_type(option_type)
    _validate_common(spot, strike, T, forward)
    if _already_touched(spot, strike, kind):
        return 1.0
    if T <= 0.0:
        return 0.0
    sigma, _ = _smile_point(smile_fn, strike)
    return float(forward_touch_probability(_params(strike, T, kind), spot, forward, sigma, as_of=_EPOCH))


# ---------------------------------------------------------------------------
# 3. Analytical Vanna-Volga one-touch adjustment
# ---------------------------------------------------------------------------


def _touch_sensitivities(
    spot: float,
    strike: float,
    T: float,
    sigma: float,
    r: float,
    kind: OptionType,
) -> tuple[float, float, float, float]:
    """Flat-GBM touch price with closed-form vega, vanna and volga.

    Returns ``(price, vega, vanna, volga)`` with derivatives with respect to
    ``sigma`` and ``spot`` holding the carry ``r`` fixed.  The first-passage
    reflection formula is differentiated analytically.
    """
    L = log(spot / strike)
    s = sigma * sqrt(T)
    c = r * T
    d1 = (L + c) / s - 0.5 * s
    d2 = (L - c) / s + 0.5 * s
    A = L * (1.0 - 2.0 * c / (s * s))
    E = exp(A)
    N1, N2 = _cdf(d1), _cdf(d2)
    phi1, phi2 = _pdf(d1), _pdf(d2)
    d1_s = -(L + c) / (s * s) - 0.5
    d2_s = (c - L) / (s * s) + 0.5
    A_L = 1.0 - 2.0 * c / (s * s)
    A_s = 4.0 * c * L / (s * s * s)
    A_Ls = 4.0 * c / (s * s * s)
    A_ss = -12.0 * c * L / (s * s * s * s)
    d1_ss = 2.0 * (L + c) / (s * s * s)
    d2_ss = 2.0 * (L - c) / (s * s * s)

    if _is_up(kind):
        p = N1 + E * N2
        p_L = phi1 / s + E * (phi2 / s + N2 * A_L)
        p_s = phi1 * d1_s + E * (phi2 * d2_s + N2 * A_s)
        # d/ds [ (phi1 + E phi2)/s + E N2 A_L ]
        u_s = (
            (phi1 * (-d1 * d1_s) + E * phi2 * (A_s - d2 * d2_s)) / s
            - (phi1 + E * phi2) / (s * s)
        )
        v_s = E * A_L * (A_s * N2 + phi2 * d2_s) + E * N2 * A_Ls
        p_Ls = u_s + v_s
        p_ss = phi1 * (d1_ss - d1 * d1_s * d1_s) + E * (
            N2 * (A_s * A_s + A_ss)
            + 2.0 * A_s * phi2 * d2_s
            + phi2 * (d2_ss - d2 * d2_s * d2_s)
        )
    else:
        # Down formula is P = Phi(-d1) + E * Phi(-d2).
        N2n = _cdf(-d2)
        p = _cdf(-d1) + E * N2n
        p_L = -phi1 / s + E * (-phi2 / s + N2n * A_L)
        p_s = -phi1 * d1_s + E * (-phi2 * d2_s + N2n * A_s)
        # d/ds [ -(phi1 + E phi2)/s + E N2n A_L ]
        u_s = (
            -(-d1 * phi1 * d1_s + E * phi2 * (A_s - d2 * d2_s)) / s
            + (phi1 + E * phi2) / (s * s)
        )
        v_s = E * A_L * (A_s * N2n - phi2 * d2_s) + E * N2n * A_Ls
        p_Ls = u_s + v_s
        p_ss = phi1 * (d1 * d1_s * d1_s - d1_ss) + E * (
            N2n * (A_s * A_s + A_ss)
            - 2.0 * A_s * phi2 * d2_s
            + phi2 * (d2 * d2_s * d2_s - d2_ss)
        )

    # p_L is unused beyond the vanna calculation but kept for readability/tests.
    _ = p_L
    vega = p_s * sqrt(T)
    vanna = p_Ls * sqrt(T) / spot
    volga = T * p_ss
    return p, vega, vanna, volga


def _vanilla_sensitivities(
    forward: float,
    spot: float,
    strike: float,
    T: float,
    sigma: float,
    r: float,
) -> tuple[float, float, float]:
    """Undiscounted Black-76 call vega, vanna (wrt spot) and volga at sigma."""
    s = sigma * sqrt(T)
    d1 = (log(forward / strike) + 0.5 * s * s) / s
    d2 = d1 - s
    phi = _pdf(d1)
    vega = forward * phi * sqrt(T)
    vanna = (forward / spot) * phi * sqrt(T) * (1.0 - d1 / s)
    volga = forward * phi * sqrt(T) * d1 * d2 / sigma
    return vega, vanna, volga


def _vanilla_call(forward: float, strike: float, T: float, sigma: float) -> float:
    if sigma <= 0.0 or strike <= 0.0 or T <= 0.0:
        return max(forward - strike, 0.0)
    s = sigma * sqrt(T)
    d1 = (log(forward / strike) + 0.5 * s * s) / s
    d2 = d1 - s
    return forward * _cdf(d1) - strike * _cdf(d2)


def _delta_strike(
    forward: float,
    T: float,
    smile_fn: SmileSpec,
    target_d1: float,
    fallback_iv: float,
) -> tuple[float, float]:
    """Solve delta = N(d1) for a strike under the smile; return (strike, iv)."""
    sqrt_t = sqrt(T)

    def equation(log_moneyness: float) -> float:
        strike = forward * exp(log_moneyness)
        try:
            iv, _ = _smile_point(smile_fn, strike)
        except (ValueError, OverflowError, ZeroDivisionError):
            iv = fallback_iv
        d1 = (-log_moneyness + 0.5 * iv * iv * T) / (iv * sqrt_t)
        return d1 - target_d1

    lo, hi = -2.5, 2.5
    f_lo, f_hi = equation(lo), equation(hi)
    for _ in range(12):
        if f_lo * f_hi <= 0.0:
            break
        lo *= 1.5
        hi *= 1.5
        f_lo, f_hi = equation(lo), equation(hi)
    if f_lo * f_hi > 0.0:
        # Flat-smile analytic fallback: d1 = target_d1.
        iv0 = max(fallback_iv, _MIN_IV)
        strike = forward * exp(0.5 * iv0 * iv0 * T - target_d1 * iv0 * sqrt_t)
        return strike, iv0
    for _ in range(64):
        mid = 0.5 * (lo + hi)
        f_mid = equation(mid)
        if f_mid == 0.0:
            lo = hi = mid
            break
        if f_lo * f_mid <= 0.0:
            hi, f_hi = mid, f_mid
        else:
            lo, f_lo = mid, f_mid
    log_moneyness = 0.5 * (lo + hi)
    strike = forward * exp(log_moneyness)
    try:
        iv, _ = _smile_point(smile_fn, strike)
    except (ValueError, OverflowError, ZeroDivisionError):
        iv = fallback_iv
    return strike, iv


def vanna_volga_touch(
    spot: float,
    strike: float,
    T: float,
    forward: float,
    smile_fn: SmileSpec,
    option_type: OptionType | str = OptionType.BARRIER,
) -> float:
    """Analytical Vanna-Volga adjustment to the flat-GBM one-touch probability.

    The exotic's closed-form touch vega/vanna/volga are matched by a portfolio
    of ATM, 25-delta call and 25-delta put vanillas evaluated at the ATM vol.
    The correction is damped by ``4 p (1-p)`` so exact touch boundary values
    (0 and 1 at the barrier) remain continuous and inside [0, 1].
    """
    kind = _as_option_type(option_type)
    _validate_common(spot, strike, T, forward)
    if _already_touched(spot, strike, kind):
        return 1.0
    if T <= 0.0:
        return 0.0

    iv_atm, _ = _smile_point(smile_fn, forward)
    r = log(forward / spot) / T
    p_flat, vega, vanna, volga = _touch_sensitivities(spot, strike, T, iv_atm, r, kind)
    p_flat = _clamp_probability(p_flat)

    target_call = _NORMAL.inv_cdf(0.25)
    target_put = _NORMAL.inv_cdf(0.75)
    k_call, iv_call = _delta_strike(forward, T, smile_fn, target_call, iv_atm)
    k_put, iv_put = _delta_strike(forward, T, smile_fn, target_put, iv_atm)

    if max(abs(iv_call - iv_atm), abs(iv_put - iv_atm)) <= 1e-12:
        return p_flat

    strikes = (forward, k_call, k_put)
    hedge_ivs = (iv_atm, iv_call, iv_put)
    matrix = np.empty((3, 3), dtype=float)
    for j, hedge_strike in enumerate(strikes):
        v_j, van_j, vol_j = _vanilla_sensitivities(
            forward, spot, hedge_strike, T, iv_atm, r
        )
        matrix[0, j] = v_j
        matrix[1, j] = van_j
        matrix[2, j] = vol_j
    try:
        weights = np.linalg.solve(matrix, np.array([vega, vanna, volga], dtype=float))
    except np.linalg.LinAlgError:
        return p_flat

    correction = 0.0
    for weight, hedge_strike, hedge_iv in zip(weights, strikes, hedge_ivs):
        price_diff = _vanilla_call(forward, hedge_strike, T, hedge_iv) - _vanilla_call(
            forward, hedge_strike, T, iv_atm
        )
        correction += float(weight) * price_diff
    fade = 4.0 * p_flat * (1.0 - p_flat)
    p = p_flat + fade * correction
    return _clamp_probability(p)


# ---------------------------------------------------------------------------
# 4. Local-volatility Crank-Nicolson PDE
# ---------------------------------------------------------------------------


def _sample_strikes(forward: float, T: float, barrier_strike: float, iv_atm: float) -> np.ndarray:
    width = max(1.5, min(4.0, max(3.0 * max(iv_atm, 0.05) * sqrt(T), 0.5)))
    k_bar = log(barrier_strike / forward)
    lo = min(-width, k_bar - 0.5)
    hi = max(width, k_bar + 0.5)
    lo = max(lo, -6.0)
    hi = min(hi, 6.0)
    grid = np.linspace(lo, hi, 33)
    if lo < k_bar < hi:
        grid = np.unique(np.concatenate([grid, [k_bar, 0.0]]))
    return forward * np.exp(grid)


def _fit_callable_smile(
    smile_fn: Callable[[float], Any],
    forward: float,
    T: float,
    barrier_strike: float,
) -> ConvexSmile | None:
    try:
        iv_atm, _ = _smile_point(smile_fn, forward)
    except (ValueError, OverflowError, ZeroDivisionError):
        iv_atm = 0.5
    strikes = _sample_strikes(forward, T, barrier_strike, iv_atm)
    good_strikes: list[float] = []
    good_ivs: list[float] = []
    for strike in strikes:
        try:
            iv, _ = _smile_point(smile_fn, float(strike))
        except (ValueError, OverflowError, ZeroDivisionError):
            continue
        if isfinite(iv) and _MIN_IV <= iv <= _MAX_IV:
            good_strikes.append(float(strike))
            good_ivs.append(iv)
    if len(good_strikes) < 2:
        return None
    return convex_smile(good_strikes, good_ivs, forward, T)


def _coerce_slices(smile_fn: SmileSpec, forward: float, T: float, strike: float) -> list[tuple[float, Any]]:
    """Normalize a smile or collection of smiles into ``[(maturity, slice)]``."""
    if hasattr(smile_fn, "iv") and hasattr(smile_fn, "density_g"):
        t_slice = float(getattr(smile_fn, "t", T))
        return [(t_slice if isfinite(t_slice) and t_slice > 0.0 else T, smile_fn)]
    if isinstance(smile_fn, Mapping):
        slices = []
        for key, value in smile_fn.items():
            t_slice = float(key)
            if t_slice > 0.0:
                slices.append((t_slice, _coerce_slice_value(value, forward, t_slice, strike)))
        return sorted(slices, key=lambda item: item[0])
    if isinstance(smile_fn, (list, tuple)) and smile_fn and all(
        isinstance(item, (list, tuple)) and len(item) == 2 for item in smile_fn
    ):
        slices = []
        for key, value in smile_fn:
            t_slice = float(key)
            if t_slice > 0.0:
                slices.append((t_slice, _coerce_slice_value(value, forward, t_slice, strike)))
        return sorted(slices, key=lambda item: item[0])
    if hasattr(smile_fn, "iv") and hasattr(smile_fn, "dsigma_dk"):
        # Lightweight smile object without density_g: refit a ConvexSmile from it.
        fitted = _fit_callable_smile(lambda s: _smile_point(smile_fn, s), forward, T, strike)
        if fitted is not None:
            return [(T, fitted)]
    if callable(smile_fn):
        fitted = _fit_callable_smile(smile_fn, forward, T, strike)
        if fitted is not None:
            return [(T, fitted)]
    raise ValueError("could not build a ConvexSmile slice from smile_fn")


def _coerce_slice_value(value: Any, forward: float, t_slice: float, strike: float) -> Any:
    if hasattr(value, "iv") and hasattr(value, "density_g"):
        return value
    if callable(value):
        fitted = _fit_callable_smile(value, forward, t_slice, strike)
        if fitted is not None:
            return fitted
    raise ValueError("smile slice must expose iv and density_g or be callable")


def _slice_g_array(smile: Any, k_values: np.ndarray) -> np.ndarray:
    try:
        g = np.asarray(smile.density_g(k_values), dtype=float)
        if g.ndim == 0:
            g = np.full(k_values.shape, float(g))
    except (TypeError, ValueError, AttributeError):
        g = np.ones_like(k_values, dtype=float)
    return np.maximum(np.nan_to_num(g, nan=_DEFAULT_G_FLOOR, posinf=1.0, neginf=_DEFAULT_G_FLOOR), _DEFAULT_G_FLOOR)


def _convex_iv_array(smile: ConvexSmile, strikes: np.ndarray) -> np.ndarray:
    """Vectorised ``ConvexSmile.iv`` without per-strike scalar bisection."""
    strikes = np.asarray(strikes, dtype=float)
    if smile.flat_iv is not None:
        return np.full(strikes.shape, float(smile.flat_iv))
    out = np.empty_like(strikes, dtype=float)
    forward, t = smile.forward, smile.t
    knots = smile.knots
    left = strikes < knots[0]
    right = strikes > knots[-1]
    inside = ~(left | right)
    if np.any(left):
        w = smile.left_w + smile.left_slope * (
            np.log(strikes[left] / forward) - smile.left_k
        )
        out[left] = np.sqrt(np.maximum(w, 0.0) / t)
    if np.any(right):
        w = smile.right_w + smile.right_slope * (
            np.log(strikes[right] / forward) - smile.right_k
        )
        out[right] = np.sqrt(np.maximum(w, 0.0) / t)
    if np.any(inside):
        ks = strikes[inside]
        idx = np.clip(np.searchsorted(knots, ks, side="right") - 1, 0, knots.size - 2)
        h = knots[idx + 1] - knots[idx]
        u = ks - knots[idx]
        p0 = smile.p[idx]
        p1 = smile.p[idx + 1]
        slope = (p1 - p0) / h
        calls = smile.call_prices[idx] - p0 * u - 0.5 * slope * u * u
        out[inside] = _call_to_iv_array(calls, forward, ks, t)
    return out


def _slice_iv_array(smile: Any, strikes: np.ndarray) -> np.ndarray:
    if isinstance(smile, ConvexSmile):
        return _convex_iv_array(smile, strikes)
    strikes = np.asarray(strikes, dtype=float)
    out = np.empty_like(strikes, dtype=float)
    for i, strike in enumerate(strikes):
        try:
            value = float(smile.iv(float(strike)))
        except (TypeError, ValueError, OverflowError, AttributeError):
            value = 0.0
        out[i] = value if isfinite(value) and value > 0.0 else 0.0
    return out


def _sticky_local_var(
    smile: Any,
    x_grid: np.ndarray,
    forward: float,
    t_slice: float,
) -> np.ndarray:
    """Sticky-strike fallback: ``w / (t * max(g(k), 0.05))``."""
    slice_forward = float(getattr(smile, "forward", forward))
    t_eff = t_slice if isfinite(t_slice) and t_slice > 0.0 else 1.0
    strikes = forward * np.exp(x_grid)
    ivs = _slice_iv_array(smile, strikes)
    good = np.isfinite(ivs) & (ivs > 0.0)
    k_values = np.log(strikes / slice_forward) if slice_forward > 0.0 else x_grid
    g = _slice_g_array(smile, k_values)
    w = np.where(good, ivs * ivs * t_eff, 0.0)
    out = np.where(good, w / (t_eff * g), 1e-6)
    return np.maximum(out, 1e-6)


def _dupire_local_var_nodes(
    slices: list[tuple[float, Any]],
    forward: float,
    x_grid: np.ndarray,
) -> tuple[np.ndarray, np.ndarray]:
    """Precompute Dupire local variance nodes on ``x_grid`` for each slice."""
    times = np.array([item[0] for item in slices], dtype=float)
    strikes = forward * np.exp(x_grid)
    w_nodes = np.empty((len(slices), x_grid.size), dtype=float)
    g_nodes = np.empty((len(slices), x_grid.size), dtype=float)
    for j, (t_slice, smile) in enumerate(slices):
        slice_forward = float(getattr(smile, "forward", forward))
        ivs = _slice_iv_array(smile, strikes)
        good = np.isfinite(ivs) & (ivs > 0.0)
        k = np.log(strikes / slice_forward) if slice_forward > 0.0 else x_grid
        w_nodes[j] = np.where(good, ivs * ivs * t_slice, 0.0)
        g_nodes[j] = _slice_g_array(smile, k)

    if len(times) == 1:
        dwdt = w_nodes / max(times[0], 1e-12)
    else:
        dwdt = np.empty_like(w_nodes)
        dwdt[0] = (w_nodes[1] - w_nodes[0]) / (times[1] - times[0])
        dwdt[-1] = (w_nodes[-1] - w_nodes[-2]) / (times[-1] - times[-2])
        for j in range(1, len(times) - 1):
            dwdt[j] = (w_nodes[j + 1] - w_nodes[j - 1]) / (times[j + 1] - times[j - 1])
    local_var_nodes = np.maximum(dwdt, 0.0) / np.maximum(g_nodes, _DEFAULT_G_FLOOR)
    local_var_nodes = np.clip(local_var_nodes, 1e-4, 25.0)
    return times, local_var_nodes


def _interp_local_var_time(
    times: np.ndarray,
    nodes: np.ndarray,
    t_calendar: float,
) -> np.ndarray:
    t_clamped = float(np.clip(t_calendar, times[0], times[-1]))
    if times.size == 1:
        return nodes[0].copy()
    idx = int(np.searchsorted(times, t_clamped, side="right") - 1)
    idx = max(0, min(idx, times.size - 2))
    span = times[idx + 1] - times[idx]
    weight = 0.0 if span <= 0.0 else (t_clamped - times[idx]) / span
    return (1.0 - weight) * nodes[idx] + weight * nodes[idx + 1]


def _crank_nicolson(
    *,
    x0: float,
    x_barrier: float,
    T: float,
    r: float,
    upward: bool,
    local_var_fn: Callable[[np.ndarray, float], np.ndarray],
    n_space: int,
    n_steps: int,
) -> float:
    """Solve the backward touch-probability PDE with Crank-Nicolson.

    We integrate ``v(tau, x) = u(T - tau, x)`` forward in time-to-expiry
    ``tau`` from 0 to T, with ``v > 0`` evolving under the forward log-drift
    ``r - 0.5 sigma_loc^2`` and absorbing ``v = 1`` at the barrier.
    """
    sd = max(sqrt(max(float(np.max(local_var_fn(np.array([x0, x_barrier, 0.0]), T))), 1e-4) * T), 0.03)
    distance = abs(x_barrier - x0)
    span = max(8.0 * sd, 2.0 * distance, 0.5)
    if upward:
        x_min, x_max = x_barrier - span, x_barrier
        bc_left, bc_right = 0.0, 1.0
    else:
        x_min, x_max = x_barrier, x_barrier + span
        bc_left, bc_right = 1.0, 0.0
    x = np.linspace(x_min, x_max, n_space)
    h = x[1] - x[0]
    dt = T / n_steps

    a0 = np.asarray(local_var_fn(x, T), dtype=float)
    a0 = np.maximum(np.nan_to_num(a0, nan=1e-4, posinf=25.0, neginf=1e-4), 1e-6)
    time_dependent = not np.allclose(
        local_var_fn(x, T * 0.5), local_var_fn(x, T), rtol=0.0, atol=1e-12
    )

    def l_coeffs(a: np.ndarray) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
        drift = r - 0.5 * a
        lower = 0.5 * a / (h * h) - drift / (2.0 * h)
        diag = -a / (h * h)
        upper = 0.5 * a / (h * h) + drift / (2.0 * h)
        return lower, diag, upper

    def build_ab(a: np.ndarray) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
        lower, diag, upper = l_coeffs(a)
        a_lower = np.zeros_like(lower)
        a_diag = np.ones_like(diag)
        a_upper = np.zeros_like(upper)
        b_lower = np.zeros_like(lower)
        b_diag = np.ones_like(diag)
        b_upper = np.zeros_like(upper)
        a_lower[1:-1] = -0.5 * dt * lower[1:-1]
        a_diag[1:-1] = 1.0 - 0.5 * dt * diag[1:-1]
        a_upper[1:-1] = -0.5 * dt * upper[1:-1]
        b_lower[1:-1] = 0.5 * dt * lower[1:-1]
        b_diag[1:-1] = 1.0 + 0.5 * dt * diag[1:-1]
        b_upper[1:-1] = 0.5 * dt * upper[1:-1]
        return a_lower, a_diag, a_upper, b_lower, b_diag, b_upper

    def factor(lower: np.ndarray, diag: np.ndarray, upper: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
        denom = np.empty_like(diag)
        cp = np.empty_like(diag)
        denom[0] = diag[0]
        cp[0] = upper[0] / denom[0]
        for i in range(1, diag.size):
            denom[i] = diag[i] - lower[i] * cp[i - 1]
            cp[i] = upper[i] / denom[i] if i < diag.size - 1 else 0.0
        return denom, cp

    def solve(
        lower: np.ndarray,
        denom: np.ndarray,
        cp: np.ndarray,
        rhs: np.ndarray,
    ) -> np.ndarray:
        n = rhs.size
        forward_vec = np.empty_like(rhs)
        forward_vec[0] = rhs[0] / denom[0]
        for i in range(1, n):
            forward_vec[i] = (rhs[i] - lower[i] * forward_vec[i - 1]) / denom[i]
        result = np.empty_like(rhs)
        result[-1] = forward_vec[-1]
        for i in range(n - 2, -1, -1):
            result[i] = forward_vec[i] - cp[i] * result[i + 1]
        return result

    def b_matvec(
        v: np.ndarray,
        b_lower: np.ndarray,
        b_diag: np.ndarray,
        b_upper: np.ndarray,
    ) -> np.ndarray:
        rhs = b_diag * v
        rhs[1:] += b_lower[1:] * v[:-1]
        rhs[:-1] += b_upper[:-1] * v[1:]
        return rhs

    v = np.zeros(n_space, dtype=float)
    v[0] = bc_left
    v[-1] = bc_right

    a_lower, a_diag, a_upper, b_lower, b_diag, b_upper = build_ab(a0)
    denom, cp = factor(a_lower, a_diag, a_upper)
    for step in range(n_steps):
        rhs = b_matvec(v, b_lower, b_diag, b_upper)
        rhs[0] = bc_left
        rhs[-1] = bc_right
        if time_dependent:
            tau_mid = (step + 0.5) * dt
            t_cal = max(T - tau_mid, 0.0)
            a_now = np.asarray(local_var_fn(x, t_cal), dtype=float)
            a_now = np.maximum(np.nan_to_num(a_now, nan=1e-4, posinf=25.0, neginf=1e-4), 1e-6)
            a_lower, a_diag, a_upper, b_lower, b_diag, b_upper = build_ab(a_now)
            denom, cp = factor(a_lower, a_diag, a_upper)
        v = solve(a_lower, denom, cp, rhs)
        # Re-enforce boundaries against round-off.
        v[0] = bc_left
        v[-1] = bc_right
    return float(np.interp(x0, x, v))


def local_vol_pde(
    spot: float,
    strike: float,
    T: float,
    forward: float,
    smile_fn: SmileSpec,
    option_type: OptionType | str = OptionType.BARRIER,
    *,
    n_space: int = 201,
    n_steps: int = 120,
) -> float:
    """Crank-Nicolson local-volatility one-touch probability on ``x = ln(S/F)``.

    ``smile_fn`` may be a ``ConvexSmile``/smile object, a callable smile, or a
    collection of ``(maturity, smile)`` slices.  With one slice the sticky
    Dupire fallback ``w / (t * max(g(k), 0.05))`` is used; multiple slices
    supply ``dw/dt`` in calendar time.
    """
    kind = _as_option_type(option_type)
    _validate_common(spot, strike, T, forward)
    if _already_touched(spot, strike, kind):
        return 1.0
    if T <= 0.0:
        return 0.0

    slices = _coerce_slices(smile_fn, forward, T, strike)
    if not slices:
        raise ValueError("no usable smile slice supplied to local_vol_pde")
    x0 = log(spot / forward)
    x_barrier = log(strike / forward)
    cache: dict[str, Any] = {"x": None}

    def local_var_fn(x_values: np.ndarray, t_calendar: float) -> np.ndarray:
        grid = np.asarray(x_values, dtype=float)
        cached_x = cache.get("x")
        if cached_x is None or cached_x.shape != grid.shape or not np.array_equal(cached_x, grid):
            cache["x"] = grid.copy()
            if len(slices) == 1:
                t_slice, smile = slices[0]
                a = _sticky_local_var(smile, grid, forward, t_slice)
                cache["eval"] = lambda _t: a
                cache["time_dependent"] = False
            else:
                times, nodes = _dupire_local_var_nodes(slices, forward, grid)
                cache["eval"] = lambda t: _interp_local_var_time(times, nodes, t)
        return np.asarray(cache["eval"](t_calendar), dtype=float)

    r = log(forward / spot) / T
    p = _crank_nicolson(
        x0=x0,
        x_barrier=x_barrier,
        T=T,
        r=r,
        upward=_is_up(kind),
        local_var_fn=local_var_fn,
        n_space=n_space,
        n_steps=n_steps,
    )
    return _clamp_probability(p)


# Public mapping used by research CLI and tests.
TOUCH_MODELS: dict[str, Callable[..., float]] = {
    "smile_ratio": smile_ratio,
    "forward_flat": forward_flat,
    "vanna_volga_touch": vanna_volga_touch,
    "local_vol_pde": local_vol_pde,
}
