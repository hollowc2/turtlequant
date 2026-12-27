"""PCHIP monotone cubic smile in total variance; offline research only.

Fritsch-Carlson monotone cubic Hermite interpolation on
``(k, w) = (ln(K/F), iv^2 * T)`` with an analytic slope::

    dsigma/dK = w'(k) / (2 * sigma * T * K)

Beyond the quoted knots total variance is linear in ``k``. Wing slopes are
clamped to the Roger Lee bound (``|dw/dk| <= 2``) and forced to point outward
so extrapolated total variance never falls to zero. This module is standalone
research code and is not wired into ``VolSurface.smile()``.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from math import log, sqrt

import numpy as np

# Roger Lee's moment formula caps the asymptotic wing slope of total variance.
LEE_WING_BOUND = 2.0


def _edge_slope(h0: float, h1: float, m0: float, m1: float) -> float:
    """One-sided three-point endpoint derivative with Fritsch-Carlson shape limits."""
    d = ((2.0 * h0 + h1) * m0 - h0 * m1) / (h0 + h1)
    if d * m0 <= 0.0:
        return 0.0
    if m0 * m1 < 0.0 and abs(d) > 3.0 * abs(m0):
        return 3.0 * m0
    return d


@dataclass(frozen=True)
class PchipSmile:
    """A PCHIP total-variance smile over sorted log-moneyness knots."""

    k: np.ndarray
    w: np.ndarray
    dw: np.ndarray
    left_wing: float  # dw/dk for k < k[0], in [-LEE_WING_BOUND, 0]
    right_wing: float  # dw/dk for k > k[-1], in [0, LEE_WING_BOUND]
    t: float
    forward: float

    @classmethod
    def from_kw(
        cls,
        k: Sequence[float] | np.ndarray,
        w: Sequence[float] | np.ndarray,
        *,
        t: float,
        forward: float,
    ) -> PchipSmile | None:
        """Build from raw ``(k, w)`` samples; duplicate knots are averaged."""
        if not (np.isfinite(t) and t > 0.0 and np.isfinite(forward) and forward > 0.0):
            return None
        k_arr = np.asarray(k, dtype=float).ravel()
        w_arr = np.asarray(w, dtype=float).ravel()
        if k_arr.shape != w_arr.shape:
            raise ValueError("k and w must have the same length")
        ok = np.isfinite(k_arr) & np.isfinite(w_arr) & (w_arr >= 0.0)
        k_arr, w_arr = k_arr[ok], w_arr[ok]
        if k_arr.size == 0:
            return None

        order = np.argsort(k_arr, kind="stable")
        k_arr, w_arr = k_arr[order], w_arr[order]
        unique_k, inverse = np.unique(k_arr, return_inverse=True)
        if unique_k.size < k_arr.size:
            counts = np.bincount(inverse)
            k_arr = unique_k
            w_arr = np.bincount(inverse, weights=w_arr) / counts

        n = k_arr.size
        if n == 1:
            dw = np.zeros(1)
            left_wing = right_wing = 0.0
        else:
            h = np.diff(k_arr)
            delta = np.diff(w_arr) / h
            dw = np.zeros(n)
            if n == 2:
                dw[:] = delta[0]
                dw[0] = min(max(float(dw[0]), -LEE_WING_BOUND), 0.0)
                dw[-1] = min(max(float(dw[-1]), 0.0), LEE_WING_BOUND)
            else:
                for i in range(1, n - 1):
                    if delta[i - 1] * delta[i] > 0.0:
                        w1 = 2.0 * h[i] + h[i - 1]
                        w2 = h[i] + 2.0 * h[i - 1]
                        dw[i] = (w1 + w2) / (w1 / delta[i - 1] + w2 / delta[i])
                dw[0] = _edge_slope(h[0], h[1], delta[0], delta[1])
                dw[-1] = _edge_slope(h[-1], h[-2], delta[-1], delta[-2])
                # Outward slopes cannot be negative (would drive w negative far
                # out) and cannot exceed the Roger Lee bound. Clamp the endpoint
                # derivatives too so w'(k) is continuous into the linear wings.
                dw[0] = min(max(float(dw[0]), -LEE_WING_BOUND), 0.0)
                dw[-1] = min(max(float(dw[-1]), 0.0), LEE_WING_BOUND)
            # Outward slopes cannot be negative (would drive w negative far out)
            # and cannot exceed the Roger Lee bound.
            left_wing = min(max(float(dw[0]), -LEE_WING_BOUND), 0.0)
            right_wing = min(max(float(dw[-1]), 0.0), LEE_WING_BOUND)

        return cls(
            k=k_arr,
            w=w_arr,
            dw=dw,
            left_wing=left_wing,
            right_wing=right_wing,
            t=float(t),
            forward=float(forward),
        )

    def _eval(self, k: float | np.ndarray, order: int) -> float | np.ndarray:
        arr = np.asarray(k, dtype=float)
        scalar = arr.ndim == 0
        x = np.atleast_1d(arr)
        n = self.k.size
        out = np.empty_like(x, dtype=float)

        if n == 1:
            out.fill(self.w[0] if order == 0 else 0.0)
            return float(out[0]) if scalar else out

        k_first, k_last = self.k[0], self.k[-1]
        left = x < k_first
        right = x > k_last
        inside = ~(left | right)

        if np.any(left):
            dx = x[left] - k_first
            if order == 0:
                out[left] = self.w[0] + self.left_wing * dx
            elif order == 1:
                out[left] = self.left_wing
            else:
                out[left] = 0.0

        if np.any(right):
            dx = x[right] - k_last
            if order == 0:
                out[right] = self.w[-1] + self.right_wing * dx
            elif order == 1:
                out[right] = self.right_wing
            else:
                out[right] = 0.0

        if np.any(inside):
            xm = x[inside]
            idx = np.clip(np.searchsorted(self.k, xm, side="right") - 1, 0, n - 2)
            h = self.k[idx + 1] - self.k[idx]
            s = (xm - self.k[idx]) / h
            w0, w1 = self.w[idx], self.w[idx + 1]
            d0, d1 = self.dw[idx], self.dw[idx + 1]
            if order == 0:
                h00 = (2.0 * s - 3.0) * s * s + 1.0
                h10 = ((s - 2.0) * s + 1.0) * s
                h01 = (-2.0 * s + 3.0) * s * s
                h11 = (s - 1.0) * s * s
                out[inside] = h00 * w0 + h10 * h * d0 + h01 * w1 + h11 * h * d1
            elif order == 1:
                term = (
                    (6.0 * s * s - 6.0 * s) * w0
                    + (3.0 * s * s - 4.0 * s + 1.0) * h * d0
                    + (-6.0 * s * s + 6.0 * s) * w1
                    + (3.0 * s * s - 2.0 * s) * h * d1
                )
                out[inside] = term / h
            else:
                term = (
                    (12.0 * s - 6.0) * w0
                    + (6.0 * s - 4.0) * h * d0
                    + (-12.0 * s + 6.0) * w1
                    + (6.0 * s - 2.0) * h * d1
                )
                out[inside] = term / (h * h)

        return float(out[0]) if scalar else out

    def w_at(self, k: float | np.ndarray) -> float | np.ndarray:
        """Total implied variance w(k)."""
        return self._eval(k, 0)

    def w1_at(self, k: float | np.ndarray) -> float | np.ndarray:
        """Analytic w'(k) = dw/dk."""
        return self._eval(k, 1)

    def w2_at(self, k: float | np.ndarray) -> float | np.ndarray:
        """Second derivative w''(k) inside an interval (0 in the linear wings)."""
        return self._eval(k, 2)

    def iv_at_k(self, k: float | np.ndarray) -> float | np.ndarray:
        sigma = np.sqrt(np.maximum(np.asarray(self.w_at(k), dtype=float), 0.0) / self.t)
        return float(sigma) if np.ndim(k) == 0 else sigma

    def iv(self, strike: float) -> float:
        """Implied vol at a strike."""
        return float(self.iv_at_k(log(strike / self.forward)))

    def dsigma_dk(self, strike: float) -> float:
        """Analytic dsigma/dK = w'(k) / (2 * sigma * T * K)."""
        if strike <= 0.0:
            return 0.0
        k = log(strike / self.forward)
        w = float(self.w_at(k))
        w1 = float(self.w1_at(k))
        sigma = sqrt(max(w, 0.0) / self.t)
        if sigma <= 0.0:
            return 0.0
        return w1 / (2.0 * sigma * self.t * strike)

    # Readable aliases for callers that describe the smile by its strike slope.
    slope = dsigma_dk
    dsigma_dK = dsigma_dk

    def density_g(self, k: float | np.ndarray) -> float | np.ndarray:
        """Gatheral's g(k); the implied density is non-negative where g >= 0."""
        arr = np.asarray(k, dtype=float)
        scalar = arr.ndim == 0
        x = np.atleast_1d(arr)
        w = np.asarray(self.w_at(x), dtype=float)
        w1 = np.asarray(self.w1_at(x), dtype=float)
        w2 = np.asarray(self.w2_at(x), dtype=float)
        safe = np.where(w > 0.0, w, 1.0)
        g = (1.0 - x * w1 / (2.0 * safe)) ** 2 - (w1**2 / 4.0) * (1.0 / safe + 0.25) + w2 / 2.0
        out = np.where(w > 0.0, g, -np.inf)
        return float(out[0]) if scalar else out


def pchip_smile(
    strikes: Sequence[float] | np.ndarray,
    ivs: Sequence[float] | np.ndarray,
    forward: float,
    t: float,
) -> PchipSmile | None:
    """Fit a PCHIP total-variance smile from (strike, iv) samples; None if unusable."""
    if not (np.isfinite(t) and t > 0.0 and np.isfinite(forward) and forward > 0.0):
        return None
    strike_arr = np.asarray(strikes, dtype=float).ravel()
    iv_arr = np.asarray(ivs, dtype=float).ravel()
    if strike_arr.shape != iv_arr.shape:
        raise ValueError("strikes and ivs must have the same length")
    ok = np.isfinite(strike_arr) & np.isfinite(iv_arr) & (strike_arr > 0.0) & (iv_arr > 0.0)
    if not np.any(ok):
        return None
    k = np.log(strike_arr[ok] / forward)
    w = iv_arr[ok] * iv_arr[ok] * t
    return PchipSmile.from_kw(k, w, t=t, forward=forward)
