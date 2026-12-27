from __future__ import annotations

import math
from math import exp, log, sqrt
from statistics import NormalDist

import numpy as np
import pytest

from turtlequant.smile_convex import (
    LEE_WING_BOUND,
    ConvexSmile,
    convex_smile,
)

FORWARD = 50_000.0
T = 30 / 365


def svi_iv(k: np.ndarray, *, a: float = 0.01, b: float = 0.12, rho: float = -0.35,
           m: float = 0.03, sigma: float = 0.15) -> np.ndarray:
    w = a + b * (rho * (k - m) + np.sqrt((k - m) ** 2 + sigma**2))
    return np.sqrt(w / T)


def test_exact_recovery_on_noiseless_svi():
    knots = np.linspace(-0.5, 0.5, 21)
    strikes = FORWARD * np.exp(knots)
    ivs = svi_iv(knots)

    smile = convex_smile(strikes, ivs, FORWARD, T)

    assert isinstance(smile, ConvexSmile)
    for strike, iv in zip(strikes, ivs):
        assert smile.iv(float(strike)) == pytest.approx(float(iv), abs=5e-5)

    grid = np.linspace(-0.8, 0.8, 301)
    digits = np.array([smile.digital(FORWARD * exp(float(k))) for k in grid])
    assert np.all(np.isfinite(digits))
    assert np.all((digits >= -1e-12) & (digits <= 1.0 + 1e-12))
    assert np.all(np.diff(digits) <= 1e-10)
    assert np.all(smile.density_g(grid) >= -1e-7)


def test_zero_nonmonotone_digitals_and_positive_density_on_noisy_quotes():
    rng = np.random.default_rng(20261226)
    knots = np.linspace(-0.55, 0.55, 17)
    strikes = FORWARD * np.exp(knots)
    # Large deterministic quote noise and a locally non-convex bump.
    ivs = svi_iv(knots) + rng.normal(0.0, 0.04, knots.size)
    ivs[8] += 0.12

    smile = convex_smile(strikes, ivs, FORWARD, T)
    assert smile is not None

    grid = np.linspace(-2.0, 2.0, 801)
    digits = np.array([smile.digital(FORWARD * exp(float(k))) for k in grid])
    assert np.all(np.isfinite(digits))
    assert np.all((digits >= -1e-12) & (digits <= 1.0 + 1e-12))
    assert np.all(np.diff(digits) <= 1e-10)

    density = smile.density_g(grid)
    assert np.all(np.isfinite(density))
    assert np.all(density >= -1e-7)

    # Wing extrapolation stays within the Roger Lee bound and non-negative.
    assert -LEE_WING_BOUND <= smile.left_slope <= 0.0
    assert 0.0 <= smile.right_slope <= LEE_WING_BOUND
    for strike in (FORWARD * exp(-2.0), FORWARD * exp(2.0)):
        assert smile.iv(strike) > 0.0
        assert math.isfinite(smile.iv(strike))
        assert smile.digital(strike) >= -1e-12


def test_flat_smile_gives_exact_zero_slope_and_n_d2():
    strikes = FORWARD * np.exp(np.linspace(-0.6, 0.6, 15))
    ivs = np.full_like(strikes, 0.65)

    smile = convex_smile(strikes, ivs, FORWARD, T)
    assert smile is not None
    assert smile.flat_iv == pytest.approx(0.65)

    for strike in (strikes[0] * 0.8, strikes[0], FORWARD * 1.1, strikes[-1] * 1.2):
        assert smile.iv(float(strike)) == pytest.approx(0.65, abs=1e-14)
        assert smile.dsigma_dk(float(strike)) == 0.0

    strike = 57_000.0
    st = 0.65 * sqrt(T)
    d2 = (log(FORWARD / strike) - 0.5 * st * st) / st
    assert smile.digital(strike) == pytest.approx(NormalDist().cdf(d2), abs=1e-14)
    assert smile.density_g(np.linspace(-1.0, 1.0, 21)) == pytest.approx(np.ones(21), abs=1e-14)


def test_analytic_slope_matches_finite_differences():
    knots = np.linspace(-0.45, 0.55, 17)
    strikes = FORWARD * np.exp(knots)
    ivs = svi_iv(knots) + 0.015 * np.sin(7.0 * knots)

    smile = convex_smile(strikes, ivs, FORWARD, T)
    assert smile is not None

    for strike in (
        FORWARD * exp(-0.7),
        float(strikes[1]),
        float(strikes[6]),
        FORWARD * 0.98,
        FORWARD * 1.17,
        float(strikes[-2]),
        FORWARD * exp(0.8),
    ):
        h = strike * 1e-5
        fd = (smile.iv(strike + h) - smile.iv(strike - h)) / (2.0 * h)
        assert smile.dsigma_dk(strike) == pytest.approx(fd, rel=1e-4, abs=1e-10)


def test_optional_bid_ask_inputs_are_accepted_and_stay_convex():
    knots = np.linspace(-0.4, 0.4, 13)
    strikes = FORWARD * np.exp(knots)
    mid = svi_iv(knots)
    bid = mid - 0.01
    ask = mid + 0.01

    smile = convex_smile(strikes, mid, FORWARD, T, bid_ivs=bid, ask_ivs=ask)
    assert smile is not None
    grid = np.linspace(-1.0, 1.0, 201)
    digits = np.array([smile.digital(FORWARD * exp(float(k))) for k in grid])
    assert np.all(np.diff(digits) <= 1e-10)
    assert np.all((digits >= -1e-12) & (digits <= 1.0 + 1e-12))
    assert np.all(smile.density_g(grid) >= -1e-7)


def test_degenerate_inputs_return_none_and_mismatched_shapes_raise():
    assert convex_smile([], [], FORWARD, T) is None
    assert convex_smile([FORWARD], [0.5], FORWARD, T) is None
    assert convex_smile([FORWARD, FORWARD * 1.1], [0.5, 0.5], FORWARD, 0.0) is None
    assert convex_smile([FORWARD, FORWARD * 1.1], [0.5, 0.5], 0.0, T) is None
    assert convex_smile([FORWARD, FORWARD * 1.1], [float("nan")] * 2, FORWARD, T) is None
    assert convex_smile([0.0, -1.0], [0.5, 0.5], FORWARD, T) is None
    assert convex_smile([FORWARD, FORWARD], [0.5, 0.6], FORWARD, T) is None

    with pytest.raises(ValueError, match="same length"):
        convex_smile([FORWARD], [0.5, 0.6], FORWARD, T)
    with pytest.raises(ValueError, match="bid_ivs"):
        convex_smile([FORWARD, FORWARD * 1.1], [0.5, 0.5], FORWARD, T, bid_ivs=[0.4])
