from __future__ import annotations

import math

import pytest

from turtlequant.barrier_models import (
    TOUCH_MODELS,
    forward_flat,
    local_vol_pde,
    smile_ratio,
    vanna_volga_touch,
)
from turtlequant.probability_engine import (
    barrier_down_probability,
    barrier_probability,
)
from turtlequant.smile_convex import convex_smile


def _flat_smile(sigma: float):
    return lambda strike: (sigma, 0.0)


def _skewed_smile(forward: float = 100.0, t: float = 30 / 365):
    log_moneyness = [-0.4, -0.2, -0.1, 0.0, 0.1, 0.2, 0.4]
    ivs = [0.45, 0.48, 0.50, 0.53, 0.58, 0.65, 0.78]
    strikes = [forward * math.exp(k) for k in log_moneyness]
    smile = convex_smile(strikes, ivs, forward, t)
    assert smile is not None
    return smile


@pytest.mark.parametrize(
    "kind,strike,analytical",
    [
        ("barrier", 55_000.0, barrier_probability),
        ("barrier_down", 45_000.0, barrier_down_probability),
    ],
)
def test_flat_smile_agrees_with_analytical_reflection(kind, strike, analytical):
    spot, forward, t, sigma = 50_000.0, 50_500.0, 30 / 365, 0.55
    drift = math.log(forward / spot) / t
    expected = analytical(spot, strike, t, sigma, drift)
    smile = _flat_smile(sigma)
    for name, model in TOUCH_MODELS.items():
        value = model(spot, strike, t, forward, smile, kind)
        assert 0.0 <= value <= 1.0
        assert value == pytest.approx(expected, abs=0.005), name


def test_smooth_boundary_limit_without_smile_ratio_discontinuity():
    forward, t = 100.0, 30 / 365
    smile = _skewed_smile(forward, t)

    up_strike = 105.0
    up_spots = [103.0, 104.5, 104.99, 104.999999]
    for model in (forward_flat, vanna_volga_touch, local_vol_pde):
        values = [model(s, up_strike, t, forward, smile, "barrier") for s in up_spots]
        assert all(a <= b + 1e-9 for a, b in zip(values, values[1:]))
        assert values[-1] > 0.999
        assert model(up_strike, up_strike, t, forward, smile, "barrier") == 1.0
    near_down = smile_ratio(up_strike - 1e-6, up_strike, t, forward, smile, "barrier")
    assert smile_ratio(up_strike, up_strike, t, forward, smile, "barrier") == 1.0
    assert 1.0 - near_down > 1e-3

    down_strike = 95.0
    down_spots = [97.0, 96.0, 95.5, 95.000001]
    for model in (forward_flat, vanna_volga_touch, local_vol_pde):
        values = [model(s, down_strike, t, forward, smile, "barrier_down") for s in down_spots]
        assert all(a <= b + 1e-9 for a, b in zip(values, values[1:]))
        assert values[-1] > 0.999
        assert model(down_strike, down_strike, t, forward, smile, "barrier_down") == 1.0


@pytest.mark.parametrize(
    "kind,strikes",
    [
        ("barrier", [101.0, 105.0, 110.0, 120.0, 140.0]),
        ("barrier_down", [99.0, 95.0, 90.0, 80.0, 65.0]),
    ],
)
def test_outputs_bounded_and_monotone_in_strike(kind, strikes):
    spot, forward, t = 100.0, 100.0, 30 / 365
    smile = _skewed_smile(forward, t)
    for name, model in TOUCH_MODELS.items():
        values = [model(spot, strike, t, forward, smile, kind) for strike in strikes]
        assert all(0.0 <= value <= 1.0 for value in values), name
        assert all(a >= b - 1e-7 for a, b in zip(values, values[1:])), (name, values)


@pytest.mark.parametrize(
    "kind,strike",
    [("barrier", 120.0), ("barrier_down", 80.0)],
)
def test_outputs_bounded_and_monotone_in_time(kind, strike):
    spot, forward = 100.0, 100.0
    smile = _skewed_smile(forward, 30 / 365)
    for name, model in TOUCH_MODELS.items():
        values = [model(spot, strike, t, forward, smile, kind) for t in (7 / 365, 14 / 365, 30 / 365, 60 / 365)]
        assert all(0.0 <= value <= 1.0 for value in values), name
        assert all(a <= b + 1e-7 for a, b in zip(values, values[1:])), (name, values)


def test_local_vol_pde_accepts_callable_and_multiple_slices():
    spot, strike, forward, t, sigma = 100.0, 120.0, 101.0, 30 / 365, 0.55
    flat = _flat_smile(sigma)
    expected = barrier_probability(
        spot, strike, t, sigma, math.log(forward / spot) / t
    )
    assert local_vol_pde(spot, strike, t, forward, flat, "barrier") == pytest.approx(
        expected, abs=0.005
    )

    short = _skewed_smile(forward, t)
    longer = _skewed_smile(forward, 60 / 365)
    value = local_vol_pde(spot, strike, t, forward, {t: short, 60 / 365: longer}, "barrier")
    assert 0.0 <= value <= 1.0
