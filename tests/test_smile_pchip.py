from __future__ import annotations

from math import exp, log, sqrt
from statistics import NormalDist

import numpy as np
import pytest

from turtlequant.probability_engine import terminal_above_probability
from turtlequant.smile_pchip import LEE_WING_BOUND, PchipSmile, pchip_smile

FORWARD = 50_000.0
T = 30 / 365


def skewed_smile(knots: np.ndarray) -> np.ndarray:
    """Positive U-shaped total variance with a put skew."""
    return 0.04 + 0.02 * (knots - 0.04) ** 2 + 0.012 * np.maximum(-knots, 0.0)


def test_exact_interpolation_at_knots():
    k = np.array([-0.45, -0.3, -0.12, 0.0, 0.11, 0.27, 0.5])
    w = skewed_smile(k)
    smile = PchipSmile.from_kw(k, w, t=T, forward=FORWARD)
    assert smile is not None

    np.testing.assert_allclose(smile.w_at(k), w, rtol=0.0, atol=1e-15)
    np.testing.assert_allclose(smile.iv_at_k(k), np.sqrt(w / T), rtol=0.0, atol=1e-15)

    strikes = FORWARD * np.exp(k)
    ivs = np.sqrt(w / T)
    fitted = pchip_smile(strikes, ivs, FORWARD, T)
    assert fitted is not None
    for strike, iv in zip(strikes, ivs):
        assert fitted.iv(float(strike)) == pytest.approx(float(iv), abs=1e-14)


def test_analytic_slope_matches_finite_differences():
    k = np.array([-0.5, -0.32, -0.15, -0.02, 0.09, 0.24, 0.42])
    smile = PchipSmile.from_kw(k, skewed_smile(k), t=T, forward=FORWARD)
    assert smile is not None

    for x in (-0.8, -0.4, -0.23, 0.03, 0.17, 0.35, 0.9):
        h = 1e-6
        fd_w = (smile.w_at(x + h) - smile.w_at(x - h)) / (2 * h)
        assert smile.w1_at(x) == pytest.approx(fd_w, rel=1e-5, abs=1e-10)

    for strike in (FORWARD * exp(x) for x in (-0.7, -0.4, -0.08, 0.05, 0.31, 0.75)):
        h = strike * 1e-5
        fd_iv = (smile.iv(strike + h) - smile.iv(strike - h)) / (2 * h)
        assert smile.dsigma_dk(strike) == pytest.approx(fd_iv, rel=1e-5, abs=1e-12)


def test_flat_smile_gives_zero_slope_and_digital_equals_n_d2():
    k = np.linspace(-0.6, 0.6, 9)
    w = np.full_like(k, 0.36 * T)
    smile = PchipSmile.from_kw(k, w, t=T, forward=FORWARD)
    assert smile is not None

    assert smile.left_wing == 0.0
    assert smile.right_wing == 0.0
    for strike in (FORWARD * 0.5, FORWARD * 0.8, FORWARD, FORWARD * 1.3, FORWARD * 2.0):
        assert smile.dsigma_dk(strike) == pytest.approx(0.0, abs=1e-15)
        assert smile.iv(strike) == pytest.approx(0.6, abs=1e-14)

    strike = 58_000.0
    s = 0.6 * sqrt(T)
    d2 = (log(FORWARD / strike) - 0.5 * s * s) / s
    expected = NormalDist().cdf(d2)
    assert terminal_above_probability(FORWARD, strike, T, smile.iv(strike), smile.dsigma_dk(strike)) == pytest.approx(
        expected, abs=1e-12
    )


def test_monotone_data_stays_monotone_without_overshoot():
    k = np.array([-0.5, -0.35, -0.2, -0.08, 0.05, 0.18, 0.33, 0.5])
    w_inc = 0.03 + 0.05 * (k + 0.5) ** 2
    inc = PchipSmile.from_kw(k, w_inc, t=T, forward=FORWARD)
    assert inc is not None
    grid = np.linspace(k[0], k[-1], 300)
    vals = inc.w_at(grid)
    assert np.all(np.diff(vals) >= -1e-14)
    assert vals[0] == pytest.approx(w_inc[0], abs=1e-14)
    assert vals[-1] == pytest.approx(w_inc[-1], abs=1e-14)

    dec = PchipSmile.from_kw(k, 0.4 - 0.05 * (k + 0.5) ** 2, t=T, forward=FORWARD)
    assert dec is not None
    vals_dec = dec.w_at(grid)
    assert np.all(np.diff(vals_dec) <= 1e-14)


def test_sparse_and_noisy_inputs_stay_finite_and_nonnegative():
    rng = np.random.default_rng(11)
    k = np.linspace(-0.4, 0.5, 4)
    w = 0.05 + 0.03 * (k + 0.1) ** 2 + rng.normal(0.0, 0.004, k.size)
    smile = PchipSmile.from_kw(k, w, t=T, forward=FORWARD)
    assert smile is not None
    grid = np.linspace(-4.0, 4.0, 500)
    w_vals = smile.w_at(grid)
    iv_vals = smile.iv_at_k(grid)
    slopes = np.array([smile.dsigma_dk(FORWARD * exp(x)) for x in grid])
    assert np.all(np.isfinite(w_vals))
    assert np.all(w_vals >= 0.0)
    assert np.all(np.isfinite(iv_vals))
    assert np.all(iv_vals >= 0.0)
    assert np.all(np.isfinite(slopes))
    assert np.all(np.isfinite(smile.density_g(grid[1:-1])))

    # Two points: a valid linear smile, still finite across a wide grid.
    two = pchip_smile([40_000, 60_000], [0.7, 0.5], FORWARD, T)
    assert two is not None
    assert np.all(np.isfinite(two.w_at(grid)))
    assert np.all(two.w_at(grid) >= 0.0)

    # Single point: flat smile.
    one = pchip_smile([FORWARD], [0.65], FORWARD, T)
    assert one is not None
    assert one.iv(FORWARD * 3.0) == pytest.approx(0.65, abs=1e-14)
    assert one.dsigma_dk(FORWARD * 3.0) == 0.0


def test_wing_extrapolation_is_linear_and_lee_clamped():
    k = np.array([-0.3, -0.1, 0.1, 0.3])
    w = np.array([0.20, 0.08, 0.06, 0.22])
    smile = PchipSmile.from_kw(k, w, t=T, forward=FORWARD)
    assert smile is not None

    far_left, far_right = -1.2, 1.2
    assert smile.w_at(far_left) == pytest.approx(
        smile.w[0] + smile.left_wing * (far_left - k[0]), abs=1e-15
    )
    assert smile.w_at(far_right) == pytest.approx(
        smile.w[-1] + smile.right_wing * (far_right - k[-1]), abs=1e-15
    )
    assert smile.left_wing == pytest.approx(smile.w1_at(far_left), abs=1e-15)
    assert smile.right_wing == pytest.approx(smile.w1_at(far_right), abs=1e-15)
    assert -LEE_WING_BOUND <= smile.left_wing <= 0.0
    assert 0.0 <= smile.right_wing <= LEE_WING_BOUND
    assert smile.w_at(far_left) >= smile.w[0]
    assert smile.w_at(far_right) >= smile.w[-1]

    # Steep wings are clamped to the Lee bound.
    steep_k = np.array([-0.2, 0.0, 0.2])
    steep_w = np.array([5.0, 0.05, 5.0])
    steep = PchipSmile.from_kw(steep_k, steep_w, t=T, forward=FORWARD)
    assert steep is not None
    assert steep.left_wing == pytest.approx(-LEE_WING_BOUND)
    assert steep.right_wing == pytest.approx(LEE_WING_BOUND)
    assert steep.w_at(-10.0) == pytest.approx(steep.w[0] - LEE_WING_BOUND * (-10.0 - steep_k[0]))
    assert steep.w_at(-10.0) > 0.0


def test_two_point_smile_clamps_derivatives_and_is_c1_at_wings():
    k = np.array([-0.2, 0.2])
    # Slope -2.5 violates the Lee bound on the left wing; the right wing must
    # stay non-negative. Both endpoint Hermite derivatives must match the wings.
    w = np.array([1.2, 0.2])
    smile = PchipSmile.from_kw(k, w, t=T, forward=FORWARD)
    assert smile is not None
    assert smile.dw[0] == pytest.approx(-LEE_WING_BOUND)
    assert smile.dw[-1] == pytest.approx(0.0)
    assert smile.left_wing == smile.dw[0]
    assert smile.right_wing == smile.dw[-1]
    assert smile.w1_at(k[0]) == pytest.approx(smile.left_wing, abs=1e-12)
    assert smile.w1_at(k[-1]) == pytest.approx(smile.right_wing, abs=1e-12)

    # Upward-sloping two-point data clamps the left derivative to zero and the
    # right derivative to the Lee bound, again matching the linear wings.
    rising = PchipSmile.from_kw(k, np.array([0.2, 1.2]), t=T, forward=FORWARD)
    assert rising is not None
    assert rising.dw[0] == pytest.approx(0.0)
    assert rising.dw[-1] == pytest.approx(LEE_WING_BOUND)
    assert rising.w1_at(k[0]) == pytest.approx(rising.left_wing, abs=1e-12)
    assert rising.w1_at(k[-1]) == pytest.approx(rising.right_wing, abs=1e-12)


def test_invalid_inputs_return_none_and_length_mismatch_raises():
    assert pchip_smile([], [], FORWARD, T) is None
    assert pchip_smile([FORWARD, FORWARD * 1.1], [float("nan")] * 2, FORWARD, T) is None
    assert pchip_smile([0.0, -1.0], [0.5, 0.5], FORWARD, T) is None
    assert pchip_smile([FORWARD], [0.5], FORWARD, 0.0) is None
    assert pchip_smile([FORWARD], [0.5], 0.0, T) is None
    with pytest.raises(ValueError, match="same length"):
        pchip_smile([FORWARD], [0.5, 0.6], FORWARD, T)


def test_unsorted_and_duplicate_knots_are_handled():
    k = np.array([0.2, -0.1, 0.2, 0.05])
    w = np.array([0.09, 0.07, 0.11, 0.08])
    smile = PchipSmile.from_kw(k, w, t=T, forward=FORWARD)
    assert smile is not None
    np.testing.assert_array_equal(smile.k, np.array([-0.1, 0.05, 0.2]))
    np.testing.assert_allclose(smile.w, np.array([0.07, 0.08, 0.10]))
