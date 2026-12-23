"""Standalone, read-only research collector.

Runs market discovery, pricing and volatility-surface lookups without a
trading bot: no positions, risk state, portfolio management, wallet credentials,
order execution or notifications. It submits the same snapshot the bot would
hand to ``ResearchCapture`` so the research store schema and cadence stay
unchanged.
"""
from __future__ import annotations

import logging
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass

from turtlequant.data.binance import ASSET_TO_SYMBOL, fetch_latest_closes
from turtlequant.market_parser import parse_market, strikes_are_plausible
from turtlequant.market_scanner import MarketScanner
from turtlequant.market_snapshot import (
    build_mark_snapshot,
    mark_row,
    price_market,
    raw_smiles,
)
from turtlequant.research_capture import ResearchCapture
from turtlequant.vol_surface import VolSurface

log = logging.getLogger("turtlequant_research")

SpotSource = Callable[[object], dict[str, float]]


@dataclass(frozen=True)
class ResearchCollectorConfig:
    """Pricing inputs that determine the snapshot's rows and model probabilities."""

    assets: tuple[str, ...] = ("btc", "eth")
    entry_threshold: float = 0.05
    min_entry_hours: float = 0.0
    max_entry_hours: float = 0.0
    pricing_model: str = "legacy"
    model_consensus: bool = False
    sides: tuple[str, ...] = ("YES",)
    interval_secs: float = 900.0


class ResearchCollector:
    """Build and submit research snapshots without touching trading state."""

    def __init__(
        self,
        config: ResearchCollectorConfig,
        *,
        scanner: MarketScanner,
        vol_surfaces: Mapping[str, VolSurface],
        capture: ResearchCapture,
        spot_source: SpotSource = fetch_latest_closes,
    ) -> None:
        self.config = config
        self.scanner = scanner
        self.vol_surfaces = dict(vol_surfaces)
        self.capture = capture
        self.spot_source = spot_source

    def build_snapshot(self) -> dict[str, object] | None:
        """Return the snapshot the bot would submit, or None if discovery failed."""
        try:
            markets = self.scanner.get_active_markets()
        except Exception as exc:
            log.warning("Research market scan failed: %s", exc)
            return None
        try:
            latest = self.spot_source(ASSET_TO_SYMBOL[asset] for asset in self.config.assets) or {}
        except Exception as exc:
            log.warning("Research spot fetch failed: %s", exc)
            return None
        spots = {asset: latest.get(ASSET_TO_SYMBOL[asset]) for asset in self.config.assets}
        rows: list[dict[str, object]] = []
        market_errors = 0
        for market in markets:
            try:
                params = parse_market(market.question, market.resolution_time)
                if params is None or params.asset not in self.config.assets:
                    continue
                spot = spots.get(params.asset)
                if spot is None or spot <= 0:
                    continue
                if not strikes_are_plausible(params, spot):
                    continue
                pricing = price_market(
                    params, spot, self.vol_surfaces[params.asset], self.config.pricing_model
                )
                rows.append(mark_row(market, params, pricing, spot))
            except Exception as exc:
                market_errors += 1
                log.warning("Research pricing failed for %s: %s", market.market_id[:16], exc)
        if not rows:
            log.warning(
                "Research snapshot skipped: no priced markets (markets=%d, errors=%d)",
                len(markets), market_errors,
            )
            return None
        snapshot = build_mark_snapshot(
            rows=rows,
            pricing_model=self.config.pricing_model,
            spots=spots,
            assets=self.config.assets,
            entry_window_hours=(self.config.min_entry_hours, self.config.max_entry_hours),
            entry_threshold=self.config.entry_threshold,
            sides=self.config.sides,
            model_consensus=self.config.model_consensus,
            market_data_at=self.scanner.markets_fetched_at,
        )
        snapshot["deribit_smiles"] = raw_smiles(self.vol_surfaces)
        log.info(
            "Research snapshot built: %d rows, %d market errors, %d assets",
            len(rows), market_errors, len(self.vol_surfaces),
        )
        return snapshot

    def capture_once(self) -> bool:
        """Build one snapshot and submit it to the capture worker."""
        snapshot = self.build_snapshot()
        if snapshot is None:
            return False
        try:
            queued = self.capture.submit(snapshot)
        except Exception as exc:
            log.warning("Research capture submit failed: %s", exc)
            return False
        return queued is not False

    def next_delay(self, started_at: float) -> float:
        """Seconds until the next snapshot, preserving the configured cadence."""
        return max(0.0, self.config.interval_secs - (time.monotonic() - started_at))
