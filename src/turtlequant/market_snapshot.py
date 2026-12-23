"""Pricing and mark-snapshot construction shared by the bot and research collector.

One implementation of the legacy/smile pricing models, range legs, per-market
mark rows and the ``market_marks`` snapshot envelope keeps a standalone
collector's probabilities and inputs identical to the trading bot's.
"""
from __future__ import annotations

import hashlib
from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import UTC, datetime

from turtlequant.barrier_research import forward_touch_probability
from turtlequant.market_parser import MarketParams, OptionType
from turtlequant.market_scanner import ActiveMarket
from turtlequant.probability_engine import compute_probability, smile_probability
from turtlequant.vol_surface import VolSurface


@dataclass(frozen=True)
class Pricing:
    """One market's model probability plus the inputs behind it."""

    prob: float  # the active pricing model's probability
    sigma: float
    vol_source: str
    legacy_prob: float
    smile_prob: float | None = None
    forward: float | None = None
    dsigma_dk: float | None = None
    # RANGE: the P(S_T > K1) and P(S_T > K2) legs this was built from.
    legs: tuple[Pricing, Pricing] | None = None
    legacy_sigma: float | None = None
    smile_sigma: float | None = None
    valued_at: datetime | None = None


def range_legs(params: MarketParams) -> tuple[MarketParams, MarketParams]:
    """The two "above" markets whose difference is a range: P(S_T > K1) - P(S_T > K2)."""
    assert params.upper_strike is not None
    above = replace(params, option_type=OptionType.EUROPEAN, upper_strike=None)
    return above, replace(above, strike=params.upper_strike)


def _clamp_prob(p: float) -> float:
    return max(1e-6, min(1.0 - 1e-6, p))


def price_market(params: MarketParams, spot: float, vol_surface: VolSurface, pricing_model: str) -> Pricing:
    """Price a market under the configured model; the other is kept for diagnostics."""
    if params.option_type == OptionType.RANGE:
        return _price_range(params, spot, vol_surface, pricing_model)
    sigma = vol_surface.get_iv(spot, params.strike, params.expiry)
    source = vol_surface.last_source
    valued_at = datetime.now(UTC)
    legacy = compute_probability(params, spot, sigma, as_of=valued_at)
    smile = vol_surface.smile(spot, params.strike, params.expiry) if source == "deribit" else None
    if smile is None:
        if pricing_model == "smile" and source == "deribit":
            source = "smile_unavailable"
        return Pricing(legacy, sigma, source, legacy, legacy_sigma=sigma, valued_at=valued_at)
    s_sigma, slope, forward = smile
    smile_prob = smile_probability(params, spot, forward, s_sigma, slope, as_of=valued_at)
    evidence = dict(legacy_sigma=sigma, smile_sigma=s_sigma, valued_at=valued_at)
    if pricing_model == "smile":
        return Pricing(smile_prob, s_sigma, source, legacy, smile_prob, forward, slope, **evidence)
    return Pricing(legacy, sigma, source, legacy, smile_prob, forward, slope, **evidence)


def _price_range(params: MarketParams, spot: float, vol_surface: VolSurface, pricing_model: str) -> Pricing:
    """P(K1 <= S_T < K2) = P(S_T > K1) - P(S_T > K2), each leg at its own strike's IV and skew.

    A tie at a bracket edge resolves to the higher bracket; under a
    continuous S_T it has probability zero, so ">" and ">=" price alike.
    """
    lo, hi = (price_market(leg, spot, vol_surface, pricing_model) for leg in range_legs(params))
    legacy = _clamp_prob(lo.legacy_prob - hi.legacy_prob)
    smile = (
        None if lo.smile_prob is None or hi.smile_prob is None
        else _clamp_prob(lo.smile_prob - hi.smile_prob)
    )
    # The weaker leg's vol source gates entries for the whole range.
    source = lo.vol_source if lo.vol_source != "deribit" else hi.vol_source
    if pricing_model == "smile" and smile is not None:
        return Pricing(smile, lo.sigma, source, legacy, smile, lo.forward, None, legs=(lo, hi))
    return Pricing(legacy, lo.sigma, source, legacy, smile, lo.forward, None, legs=(lo, hi))


def mark_row(market: ActiveMarket, params: MarketParams, pricing: Pricing, spot: float) -> dict[str, object]:
    """Compact per-market snapshot row (short keys: one snapshot holds ~300 rows)."""

    def r(value: float | None) -> float | None:
        return None if value is None else round(value, 5)

    row: dict[str, object] = {
        "id": market.market_id,
        "a": params.asset,
        "t": params.option_type.value,
        "k": params.strike,
        "exp": params.expiry.isoformat(),
        "bid": r(market.bid),
        "ask": r(market.ask),
        "pl": r(pricing.legacy_prob),
        "ps": r(pricing.smile_prob),
        "v": r(pricing.sigma),
        "src": pricing.vol_source,
        "spot": spot,
        "spot_source": "bot_spot_feed_not_resolution_evidence",
        "valued_at": pricing.valued_at.isoformat() if pricing.valued_at else None,
        "sigma_legacy": pricing.legacy_sigma,
        "sigma_smile": pricing.smile_sigma,
        "forward": pricing.forward,
        "dsigma_dk": pricing.dsigma_dk,
        "p_legacy_full": pricing.legacy_prob,
        "p_smile_full": pricing.smile_prob,
        "candidate_id": "forward_flat_touch_v1",
        "candidate_p_yes": None,
        "condition_id": market.condition_id,
        "yes_token_id": market.yes_token_id,
        "no_token_id": market.no_token_id,
        "contract": {k: market.raw.get(k) for k in (
            "question", "description", "createdAt", "startDate", "endDate", "resolutionSource", "slug",
        )},
    }
    row["contract"]["question"] = market.question
    description = row["contract"].get("description")
    if isinstance(description, str) and description:
        row["contract"]["description_sha256"] = hashlib.sha256(description.encode()).hexdigest()
    if (params.option_type in (OptionType.BARRIER, OptionType.BARRIER_DOWN)
            and pricing.forward is not None and pricing.smile_sigma is not None and pricing.valued_at is not None):
        try:
            row["candidate_p_yes"] = forward_touch_probability(
                params, spot, pricing.forward, pricing.smile_sigma, as_of=pricing.valued_at,
            )
        except (ValueError, OverflowError) as exc:
            row["candidate_error"] = type(exc).__name__  # diagnostics never change entry eligibility
    if pricing.legs is not None:
        row["pricing_legs"] = [
            {"sigma_legacy": leg.legacy_sigma, "sigma_smile": leg.smile_sigma,
             "forward": leg.forward, "dsigma_dk": leg.dsigma_dk,
             "valued_at": leg.valued_at.isoformat() if leg.valued_at else None}
            for leg in pricing.legs
        ]
    if params.upper_strike is not None:
        row["k2"] = params.upper_strike
    return row


def build_mark_snapshot(
    *,
    rows: list[dict[str, object]],
    pricing_model: str,
    spots: Mapping[str, float | None],
    assets: tuple[str, ...],
    entry_window_hours: tuple[float, float],
    entry_threshold: float,
    sides: tuple[str, ...],
    model_consensus: bool,
    market_data_at: datetime | None,
    ts: str | None = None,
) -> dict[str, object]:
    """The schema-3 ``market_marks`` envelope the bot and research collector share."""
    return {
        "event": "market_marks",
        # 3: contract.description_sha256 on every row; the description
        # text itself only per MARKS_DESCRIPTION_INTERVAL_SECS.
        "schema_version": 3,
        "ts": ts or datetime.now(UTC).isoformat(),
        "pricing_model": pricing_model,
        "spots": {asset: spots.get(asset) for asset in assets},
        "rows": rows,
        "entry_window_hours": list(entry_window_hours),
        "entry_threshold": entry_threshold,
        "sides": sides,
        "model_consensus": model_consensus,
        "market_data_at": market_data_at.isoformat() if market_data_at else None,
    }


def raw_smiles(vol_surfaces: Mapping[str, object]) -> dict[str, object]:
    """Each asset's raw Deribit smile, or why it is missing; never raises."""
    smiles: dict[str, object] = {}
    for asset, surface in vol_surfaces.items():
        try:
            smiles[asset] = surface.raw_smile() or {"status": "unavailable"}
        except Exception as exc:
            smiles[asset] = {"status": "error", "error_type": type(exc).__name__}
    return smiles
