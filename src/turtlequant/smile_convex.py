"""Convex call-price smile with monotone digital probabilities; offline research only.

The curve is a C1 convex quadratic spline on the undiscounted call price
``C(K)``. Its digital probability ``p(K) = -dC/dK`` is piecewise linear and
monotone non-increasing in ``[0, 1]`` by construction, so ``C`` is convex
and the implied density is non-negative. Knots are fitted by weighted
least squares on call prices subject to monotonicity and box constraints
(ADMM / projected PAVA). Outside the quoted strikes total variance is linear
in log-moneyness with the slope clipped so Gatheral's ``g(k) >= 0`` and the
Roger Lee wing bound ``|dw/dk| <= 2`` both hold.

Pure numpy + stdlib. Standalone research code; not wired into
``VolSurface.smile()`` or any live trading path.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from math import erf, exp, isfinite, log, sqrt

import numpy as np

SQRT2 = sqrt(2.0)
SQRT2PI = sqrt(2.0 * np.pi)
LEE_WING_BOUND = 2.0


def _ncdf_scalar(x: float) -> float:
    return 0.5 * (1.0 + erf(x / SQRT2))


def _npdf_scalar(x: float) -> float:
    return exp(-0.5 * x * x) / SQRT2PI


def _npdf_array(x: np.ndarray) -> np.ndarray:
    return np.exp(-0.5 * x * x) / SQRT2PI


def _ncdf_array(x: np.ndarray) -> np.ndarray:
    """Vectorised normal CDF (Abramowitz-Stegun 7.1.26, |err| < 1.5e-7)."""
    z = np.asarray(x, dtype=float) / SQRT2
    az = np.abs(z)
    t = 1.0 / (1.0 + 0.3275911 * az)
    poly = t * (
        0.254829592
        + t * (-0.284496736 + t * (1.421413741 + t * (-1.453152027 + t * 1.061405429)))
    )
    erf_abs = 1.0 - poly * np.exp(-az * az)
    return 0.5 * (1.0 + np.sign(z) * erf_abs)


def _bs_call_scalar(forward: float, strike: float, t: float, sigma: float) -> float:
    if sigma <= 0.0 or strike <= 0.0 or forward <= 0.0 or t <= 0.0:
        return max(forward - strike, 0.0)
    s = sigma * sqrt(t)
    d1 = (log(forward / strike) + 0.5 * s * s) / s
    d2 = d1 - s
    return forward * _ncdf_scalar(d1) - strike * _ncdf_scalar(d2)


def _call_to_iv_scalar(call: float, forward: float, strike: float, t: float) -> float:
    intrinsic = max(forward - strike, 0.0)
    if call <= intrinsic + 1e-15 or forward <= 0.0 or strike <= 0.0 or t <= 0.0:
        return 0.0
    lo, hi = 1e-4, 10.0
    for _ in range(64):
        mid = 0.5 * (lo + hi)
        if _bs_call_scalar(forward, strike, t, mid) > call:
            hi = mid
        else:
            lo = mid
    return 0.5 * (lo + hi)


def _call_to_iv_array(
    calls: np.ndarray, forward: float, strikes: np.ndarray, t: float
) -> np.ndarray:
    calls = np.asarray(calls, dtype=float)
    strikes = np.asarray(strikes, dtype=float)
    intrinsic = np.maximum(forward - strikes, 0.0)
    valid = np.isfinite(calls) & (calls > intrinsic + 1e-15) & (strikes > 0.0) & (t > 0.0)
    lo = np.full(calls.shape, 1e-4)
    hi = np.full(calls.shape, 10.0)
    s_t = np.sqrt(t)
    for _ in range(64):
        mid = 0.5 * (lo + hi)
        s = mid * s_t
        d1 = (np.log(forward / strikes) + 0.5 * s * s) / s
        d2 = d1 - s
        prices = forward * _ncdf_array(d1) - strikes * _ncdf_array(d2)
        too_high = prices > calls
        hi = np.where(too_high, mid, hi)
        lo = np.where(too_high, lo, mid)
    return np.where(valid, 0.5 * (lo + hi), 0.0)


def _pava_nonincreasing(
    values: np.ndarray, weights: np.ndarray | None = None, lo: float = 0.0, hi: float = 1.0
) -> np.ndarray:
    """Euclidean projection onto ``hi >= x_0 >= ... >= x_{n-1} >= lo``."""
    v = np.asarray(values, dtype=float)
    if v.size == 0:
        return v
    w = np.ones_like(v) if weights is None else np.asarray(weights, dtype=float)
    out = np.empty_like(v)
    blocks: list[list[float]] = []  # [weight, weighted sum, count]
    for x, ww in zip(v, w):
        sw, sx, cnt = float(ww), float(ww * x), 1
        while blocks and blocks[-1][1] / blocks[-1][0] < sx / sw:
            pw, ps, pc = blocks.pop()
            sw += pw
            sx += ps
            cnt += pc
        blocks.append([sw, sx, cnt])
    i = 0
    for sw, sx, cnt in blocks:
        out[i : i + cnt] = sx / sw
        i += cnt
    return np.clip(out, lo, hi)


def _g_min_linear_wing(kb: float, wb: float, slope: float) -> float:
    """Minimum Gatheral g over the outward linear wing ``w = wb + slope*(k-kb)``."""
    if wb <= 0.0:
        return float("-inf")
    if abs(slope) < 1e-15:
        return 1.0
    if abs(slope) > LEE_WING_BOUND + 1e-12:
        return float("-inf")
    c = wb - slope * kb
    yb = 1.0 / wb

    def g_of_y(y: float) -> float:
        return (
            (c * c / 4.0) * y * y
            + ((2.0 * c - slope * slope) / 4.0) * y
            + (4.0 - slope * slope) / 16.0
        )

    values = [g_of_y(0.0), g_of_y(yb)]
    if abs(c) > 1e-15:
        y_vertex = (slope * slope - 2.0 * c) / (2.0 * c * c)
        if 0.0 < y_vertex < yb:
            values.append(g_of_y(y_vertex))
    return min(values)


def _safe_wing_magnitude(kb: float, wb: float, side: int) -> float:
    """Largest outward |slope| <= 2 for which g(k) >= 0 along the whole linear wing."""
    def allowed(mag: float) -> bool:
        return _g_min_linear_wing(kb, wb, side * mag) >= -1e-12

    if not allowed(0.0):
        return 0.0
    step = 0.1
    prev = 0.0
    probe = step
    while probe <= LEE_WING_BOUND + 1e-12:
        upper = min(probe, LEE_WING_BOUND)
        if not allowed(upper):
            lo, hi = prev, upper
            for _ in range(32):
                mid = 0.5 * (lo + hi)
                if allowed(mid):
                    lo = mid
                else:
                    hi = mid
            return lo
        prev = upper
        probe += step
    return LEE_WING_BOUND


def _wing_digital(forward: float, strike: float, t: float, w: float, slope: float) -> float:
    sigma = sqrt(max(w, 0.0) / t)
    if sigma <= 0.0:
        return 1.0 if forward > strike else 0.0
    st = sigma * sqrt(t)
    d1 = (log(forward / strike) + 0.5 * st * st) / st
    d2 = d1 - st
    vega = forward * _npdf_scalar(d1) * sqrt(t)
    return _ncdf_scalar(d2) - vega * (slope / (2.0 * sigma * t * strike))


def _wing_slope_from_digital(forward: float, strike: float, t: float, w: float, digital: float) -> float:
    sigma = sqrt(max(w, 0.0) / t)
    if sigma <= 0.0:
        return 0.0
    st = sigma * sqrt(t)
    d1 = (log(forward / strike) + 0.5 * st * st) / st
    d2 = d1 - st
    vega = forward * _npdf_scalar(d1) * sqrt(t)
    if vega <= 1e-15:
        return 0.0
    sigma_prime = (_ncdf_scalar(d2) - digital) / vega
    return 2.0 * sigma * t * strike * sigma_prime


@dataclass(frozen=True)
class ConvexSmile:
    """A fitted convex call curve with monotone digital probabilities."""

    knots: np.ndarray
    call_prices: np.ndarray
    p: np.ndarray
    t: float
    forward: float
    left_w: float
    right_w: float
    left_slope: float
    right_slope: float
    left_k: float
    right_k: float
    flat_iv: float | None = None

    @property
    def m(self) -> int:
        return int(self.knots.size)

    def _locate(self, strike: float) -> int:
        i = int(np.searchsorted(self.knots, strike, side="right") - 1)
        return min(max(i, 0), self.m - 2)

    def _bs_digital(self, strike: float) -> float:
        sigma = self.flat_iv if self.flat_iv is not None else 0.0
        st = sigma * sqrt(self.t)
        if st <= 0.0 or strike <= 0.0:
            return 1.0 if self.forward > strike else 0.0
        d1 = (log(self.forward / strike) + 0.5 * st * st) / st
        return _ncdf_scalar(d1 - st)

    def call(self, strike: float) -> float:
        if self.flat_iv is not None:
            return _bs_call_scalar(self.forward, strike, self.t, self.flat_iv)
        if strike < self.knots[0]:
            w = self.left_w + self.left_slope * (log(strike / self.forward) - self.left_k)
            return _bs_call_scalar(self.forward, strike, self.t, sqrt(max(w, 0.0) / self.t))
        if strike > self.knots[-1]:
            w = self.right_w + self.right_slope * (log(strike / self.forward) - self.right_k)
            return _bs_call_scalar(self.forward, strike, self.t, sqrt(max(w, 0.0) / self.t))
        i = self._locate(strike)
        h = self.knots[i + 1] - self.knots[i]
        u = strike - self.knots[i]
        p0, p1 = float(self.p[i]), float(self.p[i + 1])
        slope = (p1 - p0) / h
        return float(self.call_prices[i] - p0 * u - 0.5 * slope * u * u)

    def digital(self, strike: float) -> float:
        if self.flat_iv is not None:
            return self._bs_digital(strike)
        if strike < self.knots[0]:
            k = log(strike / self.forward)
            w = self.left_w + self.left_slope * (k - self.left_k)
            return _wing_digital(self.forward, strike, self.t, w, self.left_slope)
        if strike > self.knots[-1]:
            k = log(strike / self.forward)
            w = self.right_w + self.right_slope * (k - self.right_k)
            return _wing_digital(self.forward, strike, self.t, w, self.right_slope)
        i = self._locate(strike)
        h = self.knots[i + 1] - self.knots[i]
        return float(self.p[i] + (self.p[i + 1] - self.p[i]) * (strike - self.knots[i]) / h)

    def iv(self, strike: float) -> float:
        if self.flat_iv is not None:
            return self.flat_iv
        if strike < self.knots[0]:
            w = self.left_w + self.left_slope * (log(strike / self.forward) - self.left_k)
            return sqrt(max(w, 0.0) / self.t)
        if strike > self.knots[-1]:
            w = self.right_w + self.right_slope * (log(strike / self.forward) - self.right_k)
            return sqrt(max(w, 0.0) / self.t)
        return _call_to_iv_scalar(self.call(strike), self.forward, strike, self.t)

    def dsigma_dk(self, strike: float) -> float:
        if self.flat_iv is not None:
            return 0.0
        if strike < self.knots[0]:
            k = log(strike / self.forward)
            w = self.left_w + self.left_slope * (k - self.left_k)
            sigma = sqrt(max(w, 0.0) / self.t)
            return self.left_slope / (2.0 * sigma * self.t * strike) if sigma > 0.0 else 0.0
        if strike > self.knots[-1]:
            k = log(strike / self.forward)
            w = self.right_w + self.right_slope * (k - self.right_k)
            sigma = sqrt(max(w, 0.0) / self.t)
            return self.right_slope / (2.0 * sigma * self.t * strike) if sigma > 0.0 else 0.0
        sigma = self.iv(strike)
        if sigma <= 0.0:
            return 0.0
        st = sigma * sqrt(self.t)
        d1 = (log(self.forward / strike) + 0.5 * st * st) / st
        d2 = d1 - st
        vega = self.forward * _npdf_scalar(d1) * sqrt(self.t)
        return (_ncdf_scalar(d2) - self.digital(strike)) / vega if vega > 1e-15 else 0.0

    def density_g(self, k: float | np.ndarray) -> float | np.ndarray:
        ks = np.asarray(k, dtype=float)
        scalar = ks.ndim == 0
        x = np.atleast_1d(ks)
        if self.flat_iv is not None:
            out = np.ones_like(x)
            return float(out[0]) if scalar else out
        out = np.empty_like(x)
        strikes = self.forward * np.exp(x)
        left = strikes < self.knots[0]
        right = strikes > self.knots[-1]
        inside = ~(left | right)
        if np.any(left):
            w = self.left_w + self.left_slope * (x[left] - self.left_k)
            s = self.left_slope
            with np.errstate(divide="ignore", invalid="ignore"):
                g = (1.0 - x[left] * s / (2.0 * w)) ** 2 - (s * s / 4.0) * (1.0 / w + 0.25)
            out[left] = np.where(w > 0.0, g, -np.inf)
        if np.any(right):
            w = self.right_w + self.right_slope * (x[right] - self.right_k)
            s = self.right_slope
            with np.errstate(divide="ignore", invalid="ignore"):
                g = (1.0 - x[right] * s / (2.0 * w)) ** 2 - (s * s / 4.0) * (1.0 / w + 0.25)
            out[right] = np.where(w > 0.0, g, -np.inf)
        if np.any(inside):
            k_strikes = strikes[inside]
            idx = np.clip(np.searchsorted(self.knots, k_strikes, side="right") - 1, 0, self.m - 2)
            h = self.knots[idx + 1] - self.knots[idx]
            u = k_strikes - self.knots[idx]
            p0 = self.p[idx]
            p1 = self.p[idx + 1]
            slope = (p1 - p0) / h
            calls = self.call_prices[idx] - p0 * u - 0.5 * slope * u * u
            sigma = _call_to_iv_array(calls, self.forward, k_strikes, self.t)
            w = sigma * sigma * self.t
            st = sigma * sqrt(self.t)
            with np.errstate(divide="ignore", invalid="ignore"):
                d1 = (np.log(self.forward / k_strikes) + 0.5 * st * st) / st
                d2 = d1 - st
                phi = _npdf_array(d2)
                c2 = (p0 - p1) / h
                g = c2 * k_strikes * np.sqrt(np.maximum(w, 0.0)) / phi
            out[inside] = np.where((w > 0.0) & (phi > 0.0), g, -np.inf)
        return float(out[0]) if scalar else out


def _fit_p(
    knots: np.ndarray,
    raw_c: np.ndarray,
    weights: np.ndarray,
    fixed_lo: float | None = None,
    fixed_hi: float | None = None,
    *,
    max_iter: int = 1000,
    tol: float = 1e-9,
) -> tuple[np.ndarray, float]:
    """ADMM for weighted L2 projection of call prices onto C1 convex quadratics."""
    m = len(knots)
    h = np.diff(knots)
    w = np.asarray(weights, dtype=float) / max(float(np.max(weights)), 1e-300)
    wsum = float(np.sum(w))

    # Matrix B maps digital knot values p to call price drops z: C = a - B p.
    idx = np.arange(m)
    mask_rows = idx[:, None] > idx[None, :]
    h_last0 = np.concatenate([h, [0.0]])
    h_prev = np.concatenate([[0.0], h])
    B = 0.5 * (h_last0[None, :] * mask_rows + h_prev[None, :] * (idx[:, None] >= idx[None, :]) * (idx[None, :] >= 1))

    H = B.T @ (B * w[:, None])
    b_tw = B.T @ w
    H -= np.outer(b_tw, b_tw) / wsum
    g0 = B.T @ (w * raw_c) - b_tw * (float(np.dot(w, raw_c)) / wsum)
    scale = max(float(np.max(np.abs(np.diag(H)))), 1e-12)
    H_s = H / scale
    g0_s = g0 / scale
    rho = 1e-3
    inv_a = np.linalg.inv(H_s + rho * np.eye(m))

    d = (raw_c[:-1] - raw_c[1:]) / h
    dhat = _pava_nonincreasing(d, h * h)
    p0 = np.empty(m)
    p0[0] = dhat[0]
    p0[-1] = dhat[-1]
    if m > 2:
        p0[1:-1] = 0.5 * (dhat[:-1] + dhat[1:])
    if fixed_lo is not None:
        p0[0] = fixed_lo
    if fixed_hi is not None:
        p0[-1] = fixed_hi

    def project(v: np.ndarray) -> np.ndarray:
        out = np.array(v, dtype=float, copy=True)
        if fixed_lo is not None and fixed_hi is not None:
            out[0], out[-1] = fixed_lo, fixed_hi
            if m > 2:
                lo, hi = (fixed_hi, fixed_lo) if fixed_lo >= fixed_hi else (fixed_lo, fixed_hi)
                out[1:-1] = _pava_nonincreasing(out[1:-1], lo=lo, hi=hi)
            return out
        if fixed_lo is not None:
            out[0] = fixed_lo
            if m > 2:
                out[1:] = _pava_nonincreasing(out[1:], lo=0.0, hi=fixed_lo)
            else:
                out[1] = min(max(out[1], 0.0), fixed_lo)
            return out
        if fixed_hi is not None:
            out[-1] = fixed_hi
            if m > 2:
                out[:-1] = _pava_nonincreasing(out[:-1], lo=fixed_hi, hi=1.0)
            else:
                out[0] = min(max(out[0], fixed_hi), 1.0)
            return out
        return _pava_nonincreasing(out, lo=0.0, hi=1.0)

    z = project(p0)
    u = np.zeros(m)
    p = z.copy()
    alpha = 1.6
    for it in range(max_iter):
        rhs = -g0_s + rho * (z - u)
        p = inv_a @ rhs
        p_hat = alpha * p + (1.0 - alpha) * z
        z_new = project(p_hat + u)
        u += p_hat - z_new
        diff = float(np.max(np.abs(p - z_new)))
        z = z_new
        if it > 5 and diff < tol:
            break
    a = float(np.dot(w, raw_c + B @ z) / wsum)
    return z, a


def _dedupe(
    strikes: np.ndarray,
    ivs: np.ndarray,
    bid: np.ndarray | None,
    ask: np.ndarray | None,
) -> tuple[np.ndarray, np.ndarray, np.ndarray | None, np.ndarray | None]:
    unique, inv = np.unique(strikes, return_inverse=True)
    if unique.size == strikes.size:
        return strikes, ivs, bid, ask
    counts = np.bincount(inv)
    iv_out = np.bincount(inv, weights=ivs) / counts
    if bid is not None:
        finite = np.isfinite(bid)
        total = np.bincount(inv, weights=np.where(finite, bid, 0.0))
        cnt = np.bincount(inv, weights=finite.astype(float))
        bid = np.where(cnt > 0, total / np.where(cnt > 0, cnt, 1.0), np.nan)
    if ask is not None:
        finite = np.isfinite(ask)
        total = np.bincount(inv, weights=np.where(finite, ask, 0.0))
        cnt = np.bincount(inv, weights=finite.astype(float))
        ask = np.where(cnt > 0, total / np.where(cnt > 0, cnt, 1.0), np.nan)
    return unique, iv_out, bid, ask


def _fit_curve_with_wings(
    strikes: np.ndarray,
    raw_c: np.ndarray,
    weights: np.ndarray,
    forward: float,
    t: float,
    max_iter: int,
) -> tuple[np.ndarray, float, np.ndarray, float, float, float, float, float, float]:
    h = np.diff(strikes)

    def calls_from_p(p: np.ndarray, a: float) -> np.ndarray:
        z = np.concatenate([[0.0], np.cumsum(0.5 * (p[:-1] + p[1:]) * h)])
        return a - z

    fixed_lo: float | None = None
    fixed_hi: float | None = None
    lock_lo = lock_hi = False
    p, a = _fit_p(strikes, raw_c, weights, fixed_lo, fixed_hi, max_iter=max_iter)
    calls = calls_from_p(p, a)

    for _ in range(8):
        sig_l = _call_to_iv_scalar(calls[0], forward, strikes[0], t)
        sig_r = _call_to_iv_scalar(calls[-1], forward, strikes[-1], t)
        w_l = sig_l * sig_l * t
        w_r = sig_r * sig_r * t
        k_l = log(strikes[0] / forward)
        k_r = log(strikes[-1] / forward)
        s_l_cont = _wing_slope_from_digital(forward, strikes[0], t, w_l, p[0])
        s_r_cont = _wing_slope_from_digital(forward, strikes[-1], t, w_r, p[-1])
        max_l = _safe_wing_magnitude(k_l, w_l, -1)
        max_r = _safe_wing_magnitude(k_r, w_r, +1)
        safe_l = -max_l - 1e-12 <= s_l_cont <= 1e-12
        safe_r = -1e-12 <= s_r_cont <= max_r + 1e-12
        s_l = s_l_cont if safe_l else (min(max(s_l_cont, -max_l), 0.0) if s_l_cont < 0.0 else 0.0)
        s_r = s_r_cont if safe_r else (min(max(s_r_cont, 0.0), max_r) if s_r_cont > 0.0 else 0.0)
        lock_lo = lock_lo or not safe_l
        lock_hi = lock_hi or not safe_r
        desired_lo = (p[0] if safe_l else _wing_digital(forward, strikes[0], t, w_l, s_l)) if lock_lo else None
        desired_hi = (p[-1] if safe_r else _wing_digital(forward, strikes[-1], t, w_r, s_r)) if lock_hi else None
        if desired_lo is not None:
            desired_lo = float(min(max(desired_lo, 1e-12), 1.0 - 1e-12))
        if desired_hi is not None:
            desired_hi = float(min(max(desired_hi, 1e-12), 1.0 - 1e-12))
        if desired_lo is not None and desired_hi is not None and desired_lo < desired_hi:
            mid = 0.5 * (desired_lo + desired_hi)
            desired_lo = desired_hi = mid
        changed = False
        if desired_lo is not None and (fixed_lo is None or abs(desired_lo - fixed_lo) > 1e-10):
            changed = True
        if desired_hi is not None and (fixed_hi is None or abs(desired_hi - fixed_hi) > 1e-10):
            changed = True
        if (fixed_lo is not None and desired_lo is None) or (fixed_hi is not None and desired_hi is None):
            changed = True
        if not changed:
            break
        fixed_lo, fixed_hi = desired_lo, desired_hi
        p, a = _fit_p(strikes, raw_c, weights, fixed_lo, fixed_hi, max_iter=max_iter)
        calls = calls_from_p(p, a)

    sig_l = _call_to_iv_scalar(calls[0], forward, strikes[0], t)
    sig_r = _call_to_iv_scalar(calls[-1], forward, strikes[-1], t)
    w_l = sig_l * sig_l * t
    w_r = sig_r * sig_r * t
    k_l = log(strikes[0] / forward)
    k_r = log(strikes[-1] / forward)
    max_l = _safe_wing_magnitude(k_l, w_l, -1)
    max_r = _safe_wing_magnitude(k_r, w_r, +1)
    s_l_cont = _wing_slope_from_digital(forward, strikes[0], t, w_l, p[0])
    s_r_cont = _wing_slope_from_digital(forward, strikes[-1], t, w_r, p[-1])
    s_l = min(max(s_l_cont, -max_l), 0.0)
    s_r = min(max(s_r_cont, 0.0), max_r)
    return p, a, calls, w_l, w_r, s_l, s_r, k_l, k_r


def convex_smile(
    strikes: Sequence[float] | np.ndarray,
    ivs: Sequence[float] | np.ndarray,
    forward: float,
    t: float,
    *,
    bid_ivs: Sequence[float] | np.ndarray | None = None,
    ask_ivs: Sequence[float] | np.ndarray | None = None,
    weight_mode: str = "inv_vega2",
    max_iter: int = 1000,
) -> ConvexSmile | None:
    """Fit a convex call-price smile; returns None on degenerate input."""
    if not (isfinite(forward) and forward > 0.0 and isfinite(t) and t > 0.0):
        return None
    strike_arr = np.asarray(strikes, dtype=float).ravel()
    iv_arr = np.asarray(ivs, dtype=float).ravel()
    if strike_arr.shape != iv_arr.shape:
        raise ValueError("strikes and ivs must have the same length")
    bid = np.asarray(bid_ivs, dtype=float).ravel() if bid_ivs is not None else None
    ask = np.asarray(ask_ivs, dtype=float).ravel() if ask_ivs is not None else None
    if bid is not None and bid.shape != strike_arr.shape:
        raise ValueError("bid_ivs must match strikes")
    if ask is not None and ask.shape != strike_arr.shape:
        raise ValueError("ask_ivs must match strikes")
    ok = np.isfinite(strike_arr) & np.isfinite(iv_arr) & (strike_arr > 0.0) & (iv_arr > 0.0)
    if not np.any(ok):
        return None
    strikes_ok = strike_arr[ok]
    ivs_ok = iv_arr[ok]
    bid = bid[ok] if bid is not None else None
    ask = ask[ok] if ask is not None else None
    order = np.argsort(strikes_ok, kind="stable")
    strikes_ok, ivs_ok = strikes_ok[order], ivs_ok[order]
    if bid is not None:
        bid = bid[order]
    if ask is not None:
        ask = ask[order]
    strikes_ok, ivs_ok, bid, ask = _dedupe(strikes_ok, ivs_ok, bid, ask)
    if strikes_ok.size < 2:
        return None

    target_iv = ivs_ok
    if bid is not None and ask is not None:
        valid_bounds = np.isfinite(bid) & np.isfinite(ask) & (bid > 0.0) & (ask >= bid)
        target_iv = np.where(valid_bounds, 0.5 * (bid + ask), ivs_ok)
    if not np.all(np.isfinite(target_iv) & (target_iv > 0.0)):
        return None

    # Flat smiles need no numerical fit and give an exact zero slope.
    if np.all(np.abs(target_iv - target_iv[0]) <= 1e-12 * max(float(target_iv[0]), 1e-12)):
        iv0 = float(target_iv[0])
        w0 = iv0 * iv0 * t
        return ConvexSmile(
            knots=strikes_ok,
            call_prices=np.array([], dtype=float),
            p=np.array([], dtype=float),
            t=float(t),
            forward=float(forward),
            left_w=w0,
            right_w=w0,
            left_slope=0.0,
            right_slope=0.0,
            left_k=float(log(strikes_ok[0] / forward)),
            right_k=float(log(strikes_ok[-1] / forward)),
            flat_iv=iv0,
        )

    raw_c = np.array([_bs_call_scalar(forward, k, t, v) for k, v in zip(strikes_ok, target_iv)])
    if weight_mode in ("uniform", "vega", "vega2", "inv_vega2"):
        if weight_mode == "uniform":
            weights = np.ones_like(raw_c)
        else:
            st = target_iv * sqrt(t)
            d1 = (np.log(forward / strikes_ok) + 0.5 * st * st) / st
            vega = forward * _npdf_array(d1) * sqrt(t)
            if weight_mode == "vega":
                weights = vega
            elif weight_mode == "vega2":
                weights = vega * vega
            else:
                # Call-price residuals scale with vega * dsigma, so dividing by
                # vega^2 approximates a uniform IV-error objective; floor vega
                # at 5% of its peak to keep deep wings from dominating.
                capped = np.maximum(vega, 0.05 * float(np.max(vega)))
                weights = 1.0 / (capped * capped)
    else:
        raise ValueError(f"unknown weight_mode {weight_mode!r}")
    weights = np.maximum(weights, 1e-12 * max(float(np.max(weights)), 1e-12))
    if not np.all(np.isfinite(weights) & (weights > 0.0)):
        return None

    intrinsic = np.maximum(forward - strikes_ok, 0.0)
    margin = max(1e-10 * max(forward, 1.0), 1e-12)
    lower = intrinsic + margin
    upper = forward - margin
    # Deep-wing Black-76 calls can underflow to zero; keep targets inside the
    # no-arbitrage call bounds so the constrained fit stays feasible.
    raw_c = np.clip(raw_c, lower, upper)

    def fit_bounded(initial_weights: np.ndarray):
        weights_cur = initial_weights.copy()
        result = None
        for _ in range(8):
            result = _fit_curve_with_wings(strikes_ok, raw_c, weights_cur, forward, t, max_iter)
            calls_now = result[2]
            violated = (calls_now < lower) | (calls_now > upper)
            if not np.any(violated):
                return result, True
            weights_cur = weights_cur * np.where(violated, 100.0, 1.0)
        return result, False

    result, ok = fit_bounded(weights)
    if not ok:
        # Extreme noisy quotes can make vega weights ignore deep wings; fall back
        # to equal weights so every quoted strike participates in the fit.
        result, ok = fit_bounded(np.ones_like(raw_c))
    if result is None:
        return None
    p, _a, calls, w_l, w_r, s_l, s_r, k_l, k_r = result
    return ConvexSmile(
        knots=strikes_ok,
        call_prices=calls,
        p=p,
        t=float(t),
        forward=float(forward),
        left_w=w_l,
        right_w=w_r,
        left_slope=s_l,
        right_slope=s_r,
        left_k=k_l,
        right_k=k_r,
    )
