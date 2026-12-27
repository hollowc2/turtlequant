"""Trading loop units: reprice/settle open positions, scan for entries.

``Trader`` owns one reprice pass and one scan pass; ``scripts/turtlequant_bot.py``
only parses arguments, wires the components and calls them on a timer. Every
external dependency (scanner, vol surfaces, executor, spot source, notifier)
is injected so the loop can be tested against fakes.

Decisions stay pure where possible: exits via ``PositionManager.exit_decision``
and entry sizing via ``plan_entry``. ``Trader`` turns them into orders, state
changes and history events.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from decimal import ROUND_FLOOR, Decimal, InvalidOperation
from math import sqrt
from pathlib import Path
from typing import Any

from turtlequant.clob_execution import (
    DEFAULT_CRYPTO_FEE,
    ExecutionClient,
    ExecutionResult,
    FeeSchedule,
    FillEstimate,
    OrderBook,
    estimate_buy_fill,
    estimate_sell_fill,
    order_limit,
)
from turtlequant.data.binance import ASSET_TO_SYMBOL, fetch_latest_closes
from turtlequant.history import append_history
from turtlequant.market_parser import (
    SCORE_ONLY_TYPES,
    MarketParams,
    OptionType,
    parse_market,
    strikes_are_plausible,
)
from turtlequant.market_scanner import ActiveMarket, MarketScanner
from turtlequant.market_snapshot import (
    Pricing,
    build_mark_snapshot,
    mark_row,
    price_market,
    range_legs,
    raw_smiles,
)
from turtlequant.order_intents import OrderIntentLedger
from turtlequant.order_reconciliation import (
    ReconciliationError,
    intent_event_id,
    project_recovery,
    reconcile_intent,
)
from turtlequant.position_manager import (
    DUST_SHARES,
    ExitDecision,
    Position,
    PositionManager,
    StatePersistenceError,
    make_position,
)
from turtlequant.probability_engine import compute_probability, smile_probability
from turtlequant.risk_controls import DEFAULT_MAX_DAILY_LOSS_PCT, RiskControls
from turtlequant.vol_surface import VolSurface

logger = logging.getLogger("turtlequant_bot")

SpotSource = Callable[[Iterable[str]], dict[str, float]]

PRICING_MODELS = ("legacy", "smile")
# Vol sources that must not open positions: an over-age Deribit surface
# (--max-iv-age-secs) or, in smile mode, no smile/forward for the market.
NO_ENTRY_VOL_SOURCES = frozenset({"stale", "smile_unavailable"})
# Live buys spend at most this share of the wallet's pUSD, leaving room for
# rounding and fees so a full-wallet order is not rejected for a few cents.
WALLET_SPEND_FRACTION = 0.98
# Polymarket's floor on a marketable buy, in USD.
MIN_ORDER_USD = 1.0
# A buy Kelly sizes below the market's minimum order is rounded up to it when
# Kelly wants at least this share of it, and skipped otherwise. At a $100 NAV
# many entries sit just under the 5-share minimum; rounding up at most doubles
# Kelly's bet on them, and every NAV cap still applies afterwards.
MIN_ORDER_ROUND_UP_FRACTION = 0.5
# Buy this much over the share minimum, so the position is still sellable
# after fees and tick rounding.
MIN_ORDER_SHARE_BUFFER = 1.05
# A market's description (its resolution rules) is over half of a market_marks
# snapshot and rarely changes. Persisted snapshots carry it at most this often
# per market (and whenever it changes); every row keeps its SHA-256.
MARKS_DESCRIPTION_INTERVAL_SECS = 24 * 3600


@dataclass(frozen=True)
class SideQuote:
    """One outcome token of a market, in that token's own terms."""

    outcome: str  # "YES" | "NO"
    token_id: str
    prob: float  # model probability of this outcome
    mid: float
    bid: float  # Gamma quote for this token (NO = complement of YES)
    ask: float


def side_prob(outcome: str, yes_prob: float) -> float:
    return 1.0 - yes_prob if outcome == "NO" else yes_prob


def side_quote(market: ActiveMarket, outcome: str, yes_prob: float) -> SideQuote:
    """The market seen from ``outcome``'s token; NO mirrors YES (bid = 1 - YES ask)."""
    if outcome == "NO":
        return SideQuote(
            "NO",
            market.no_token_id,
            1.0 - yes_prob,
            1.0 - market.yes_price,
            1.0 - market.ask if market.ask > 0 else 0.0,
            1.0 - market.bid if market.bid > 0 else 0.0,
        )
    return SideQuote("YES", market.yes_token_id, yes_prob, market.yes_price, market.bid, market.ask)


@dataclass(frozen=True)
class TraderConfig:
    execution_mode: str  # "paper" | "shadow" | "live"
    assets: tuple[str, ...]
    entry_threshold: float = 0.05
    calibration_rmse: float = 0.05
    max_daily_loss_pct: float = DEFAULT_MAX_DAILY_LOSS_PCT
    max_market_data_age_secs: float = 90.0
    dry_run: bool = False
    min_entry_price: float = 0.02  # skip near-certain markets on either side
    max_entry_price: float = 0.98
    reentry_cooldown_secs: float = 2 * 3600
    # No new entries in markets resolving sooner than this (0 = only the
    # scanner's floor). Short-dated markets are still priced and marked.
    min_entry_hours: float = 0.0
    # No new entries in markets resolving later than this (0 = no limit).
    # Kelly sizing ignores holding time, so far-dated edges tie up the
    # exposure cap for a poor return per month. Held positions still exit.
    max_entry_hours: float = 0.0
    # Enter only when the legacy and smile models both clear the threshold;
    # the entry is then priced and sized on the lower of the two. Exits
    # still use the active pricing model.
    model_consensus: bool = False
    # "legacy": N(d2)/reflection at the strike's IV, spot with a 5% drift.
    # "smile": Deribit forward, zero drift, plus the smile's -vega*dsigma/dK term.
    pricing_model: str = "legacy"
    # Snapshot every priced market's quote and both models this often, for
    # scripts/evaluate_models.py (0 = off). Diagnostics only.
    marks_interval_secs: float = 900.0
    # Portfolio caps as fractions of NAV (0 = off): gross USD per asset, and
    # net dollar delta per asset (sum of shares * dp/dS * S).
    max_asset_exposure_pct: float = 0.0
    max_asset_delta_pct: float = 0.0
    # Kelly sizes on w*model + (1-w)*mid; 1.0 = raw model (legacy).
    kelly_shrink: float = 1.0
    # Outcome tokens the bot may buy: ("YES",) is the legacy behaviour;
    # ("YES", "NO") also buys NO when the model is below the market.
    sides: tuple[str, ...] = ("YES",)
    # "legacy": edge reversed / edge decayed / time cleanup.
    # "ev": sell only when bid - fee >= model + exit_margin, else hold to
    # resolution; with a degraded vol source (not live Deribit) hold.
    exit_rule: str = "legacy"
    exit_margin: float = 0.01
    # "less than K" (european_put) and "between K1 and K2" (range) markets
    # are priced and written to market_marks for scoring; entries in them
    # need this flag.
    trade_put_range: bool = False
    # Hard USD cap on any single buy, after Kelly and every NAV cap (0 = off).
    # Required for live: it bounds an order even if NAV bookkeeping is wrong.
    max_order_usd: float = 0.0

    @property
    def persist(self) -> bool:
        return not self.dry_run


@dataclass(frozen=True)
class EntryPlan:
    """Sized entry against the executable book, including the taker fee."""

    size_usd: float
    executable_price: float  # average fill price plus fee per share
    edge: float  # model_prob - executable_price
    fill: FillEstimate
    estimated_fee: float


def reprice_entry_plan(
    book: OrderBook,
    fee: FeeSchedule,
    model_prob: float,
    size_usd: float,
    *,
    limit_price: float | None = None,
) -> EntryPlan:
    """Walk ``book`` for ``size_usd`` and recompute fee-inclusive executable price and edge."""
    effective_limit = None if limit_price is None else order_limit(limit_price, book.tick_size)
    fill = estimate_buy_fill(book, size_usd, effective_limit)
    estimated_fee = fee.fee(fill.filled_shares, fill.avg_price) if fill.filled_shares > 0 else 0.0
    executable_price = (
        (fill.filled_usd + estimated_fee) / fill.filled_shares
        if fill.filled_shares > 0
        else 0.0
    )
    edge = model_prob - executable_price if executable_price > 0 else 0.0
    return EntryPlan(size_usd, executable_price, edge, fill, estimated_fee)


def plan_entry(
    book: OrderBook,
    fee: FeeSchedule,
    model_prob: float,
    mid_edge: float,
    positions: PositionManager,
    sizing_prob: float | None = None,
    *,
    max_size_usd: float | None = None,
) -> EntryPlan:
    """Size an entry: Kelly on the mid edge to find the fill, then on the fee-inclusive edge.

    ``sizing_prob`` (default: ``model_prob``) is the probability Kelly sizes
    with; the reported edge, which gates the entry, always uses the model.
    """
    prelim_size = positions.kelly_size(mid_edge, model_prob, book.best_ask)
    if max_size_usd is not None and max_size_usd > 0:
        prelim_size = min(prelim_size, max_size_usd)
    preliminary = reprice_entry_plan(book, fee, model_prob, prelim_size)
    p = model_prob if sizing_prob is None else sizing_prob
    size_usd = positions.kelly_size(p - preliminary.executable_price, p, preliminary.executable_price)
    if max_size_usd is not None and max_size_usd > 0:
        size_usd = min(size_usd, max_size_usd)
    return reprice_entry_plan(book, fee, model_prob, size_usd)


def candidate_rank_score(mid_edge: float, hours_to_resolution: float) -> float:
    """Holding-time-adjusted edge so stronger, faster-turning opportunities get cap headroom first."""
    return mid_edge / sqrt(max(hours_to_resolution / 24.0, 1.0))


def entry_limit_price(model_prob: float, entry_threshold: float) -> float:
    """Worst price a buy may fill at: the model price less the entry threshold."""
    return min(0.99, model_prob - entry_threshold)


def ev_exit_min_price(
    model_prob: float, margin: float, fee: FeeSchedule, *, tick_size: str = ""
) -> float | None:
    """Lowest bid ``p`` where ``p - fee(1, p) >= model_prob + margin``, rounded up to tick.

    Returns None when no valid outcome-token price (< 1.0) clears the EV bar.
    Rounding up to ``tick_size`` guarantees that ``order_limit`` (which rounds
    down to the tick) cannot fill a level below the EV floor.
    """
    target = model_prob + margin
    if target >= 1.0 or 1.0 - fee.fee(1.0, 1.0) < target:
        return None
    lo = max(0.0, target)
    if lo - fee.fee(1.0, lo) >= target:
        hi = lo
    else:
        hi = 1.0
        for _ in range(40):
            mid = 0.5 * (lo + hi)
            if mid - fee.fee(1.0, mid) >= target:
                hi = mid
            else:
                lo = mid
    if tick_size:
        try:
            tick = Decimal(tick_size)
        except InvalidOperation:
            tick = Decimal(0)
        if tick > 0:
            floor_dec = (Decimal(str(hi)) / tick).to_integral_value(rounding=ROUND_FLOOR) * tick
            floor_p = float(floor_dec)
            if floor_p > 0.0 and floor_p - fee.fee(1.0, floor_p) >= target - 1e-12:
                hi = floor_p
            else:
                hi = float(floor_dec + tick)
    return hi if 0.0 < hi < 1.0 else None


def min_buy_usd(book: OrderBook, limit_price: float) -> float:
    """Smallest buy the exchange accepts: $1, and enough for ``book``'s minimum shares.

    A market buy's share count is its USD amount over its limit price, not the
    fill price, so the share minimum is priced at the limit.
    """
    return max(MIN_ORDER_USD, book.min_order_size * MIN_ORDER_SHARE_BUFFER * limit_price)


def delta_headroom_usd(net_delta: float, delta_per_share: float, price: float, cap_usd: float) -> float:
    """Largest USD size whose delta keeps the asset's net delta within ``±cap_usd``.

    A trade that reduces the net delta may go until it reaches the opposite
    bound; one that adds to a net delta already past the cap gets 0.
    """
    if cap_usd <= 0 or delta_per_share == 0 or price <= 0:
        return float("inf")
    per_usd = delta_per_share / price
    bound = cap_usd if per_usd > 0 else -cap_usd
    return max(0.0, (bound - net_delta) / per_usd)


class Trader:
    def __init__(
        self,
        config: TraderConfig,
        *,
        state_dir: Path,
        scanner: MarketScanner,
        vol_surfaces: dict[str, VolSurface],
        positions: PositionManager,
        risk: RiskControls,
        executor: ExecutionClient,
        intents: OrderIntentLedger | None = None,
        spot_source: SpotSource = fetch_latest_closes,
        notify_entry: Callable[..., Any] | None = None,
        notify_exit: Callable[..., Any] | None = None,
        running: Callable[[], bool] = lambda: True,
        research_submit: Callable[[dict[str, object]], Any] | None = None,
        redemptions=None,
        auto_redeem: bool = False,
    ) -> None:
        self.config = config
        self.state_dir = state_dir
        self.scanner = scanner
        self.vol_surfaces = vol_surfaces
        self.positions = positions
        self.risk = risk
        self.executor = executor
        self.intents = intents
        self.spot_source = spot_source
        self.notify_entry = notify_entry or (lambda *_a, **_k: None)
        self.notify_exit = notify_exit or (lambda *_a, **_k: None)
        self.running = running
        self.research_submit = research_submit
        self.redemptions = redemptions
        self.auto_redeem = auto_redeem
        self.reprice_errors = 0  # data-plane errors since the last scan summary
        self.synthetic_exits_held = 0  # exits refused on a fallback book since the last scan summary
        self.below_min_exits_logged: set[str] = set()  # markets whose exit is held below the minimum
        self._last_marks_at = 0.0
        # Per-asset gross USD and net dollar delta of open positions, rebuilt
        # each scan and updated after entries within it.
        self.asset_risk: dict[str, dict[str, float]] = {}
        self._marks: list[dict[str, object]] | None = None  # rows while a snapshot is being taken
        self._reconcile_warned_at: dict[int, float] = {}
        # market_id -> (description SHA-256, when last written to the marks file)
        self._descriptions_written: dict[str, tuple[str, float]] = {}

    @property
    def live(self) -> bool:
        return self.config.execution_mode == "live"

    # ------------------------------------------------------------------
    # Events, gate, live journal
    # ------------------------------------------------------------------

    def record(self, entry: dict[str, object]) -> None:
        if not self.config.persist:
            return
        try:
            append_history(self.state_dir, entry)
        except OSError as exc:
            raise StatePersistenceError(f"history was not persisted: {exc}") from exc

    def check_entry_gate(self, market_data_at: datetime | None) -> bool:
        """Evaluate the entry gate; log and record only when its state changes."""
        marked_equity = self.positions.marked_equity()
        # Observe peaks on every gate evaluation, not only when an order fills.
        # This keeps the persisted high-water mark faithful to the equity curve
        # while leaving the broker breaker untouched.
        self.risk.record_equity(marked_equity)
        allowed, reason = self.risk.entries_allowed(
            marked_equity,
            max_daily_loss_pct=self.config.max_daily_loss_pct,
            market_data_at=market_data_at,
            max_market_data_age_secs=self.config.max_market_data_age_secs,
            unreconciled_orders=len(self.intents.outstanding()) if self.intents is not None else 0,
        )
        if self.risk.record_entry_gate(reason):
            if reason:
                logger.warning("[ENTRY_HALTED] %s", reason)
            else:
                logger.info("[ENTRY_RESUMED] entry gate open")
            self.record({"event": "entry_gate", "halted": bool(reason), "reason": reason, "ts": _now_iso()})
        return allowed

    def journal_result(self, intent_id: int | None, result: ExecutionResult) -> None:
        """Record the broker's answer on its intent; an unsent order is terminal."""
        if intent_id is None or self.intents is None:
            return
        if not result.sent:
            self.intents.fail(intent_id, result.error or result.status)
            return
        self.intents.submitted(intent_id, result.order_id, result.raw)
        if result.rejected:
            # Refused outright: nothing filled, so it is no longer outstanding.
            # The broker breaker still counts it.
            self.intents.fail(intent_id, result.error or result.status)
            logger.warning("[ORDER_REJECTED] intent %d %s", intent_id, result.error or result.status)
            return
        if result.broker_failure:
            logger.warning(
                "[ORDER_AMBIGUOUS] intent %d %s: entries halt until it is reconciled",
                intent_id,
                result.error or result.status,
            )

    def _commit_fill(self, intent_id: int | None, result: ExecutionResult, event: dict[str, object]) -> None:
        """Put a live fill's open/close in the accounting outbox, inside the position change's write.

        Until its intent is acknowledged, a crash leaves the intent outstanding;
        recovery then finds this event under the same key and does not apply
        the fill a second time.
        """
        if intent_id is None:
            return
        event["event_id"] = intent_event_id(intent_id, result.order_id, "fill")
        self.positions.accounting_events[str(event["event_id"])] = event

    def market_has_open_intent(self, market_id: str) -> bool:
        return self.intents is not None and bool(self.intents.outstanding(market_id))

    def reconcile_in_process(self) -> None:
        """Retry ambiguous broker actions; a confirmed fill updates positions."""
        if self.intents is None:
            return
        for intent in self.intents.outstanding():
            if not intent.order_id:
                continue  # no broker order id: needs an operator (scripts/order_intents.py)
            try:
                recovered, applied = reconcile_intent(intent, self.executor, self.positions)
            except ReconciliationError as exc:
                if time.time() - self._reconcile_warned_at.get(intent.id, 0.0) >= 300:
                    logger.warning("[UNRECONCILED] %s", exc)
                    self._reconcile_warned_at[intent.id] = time.time()
                continue
            if self.config.persist:
                project_recovery(self.state_dir, recovered)
            if applied:
                # A recovered exit counts toward the daily loss like any other.
                for event in recovered:
                    if event["event"] in ("close", "partial_close"):
                        self.risk.record_realized_pnl(event["pnl"])
            if recovered:
                # The ambiguous broker order actually filled; reset the failure streak.
                self.risk.record_success(self.positions.marked_equity())
            self.intents.reconcile(intent.id)
            self.record(
                {
                    "event": "intent_reconciled",
                    "intent_id": intent.id,
                    "market_id": intent.market_id,
                    "side": intent.side,
                    "order_id": intent.order_id,
                    "ts": _now_iso(),
                }
            )

    # ------------------------------------------------------------------
    # Pricing
    # ------------------------------------------------------------------

    def price(self, params: MarketParams, spot: float) -> Pricing:
        """Price a market under the configured model; the other is kept for diagnostics."""
        return price_market(params, spot, self.vol_surfaces[params.asset], self.config.pricing_model)

    def dollar_delta_per_share(self, params: MarketParams, spot: float, pricing: Pricing) -> float:
        """dp/dS * S for one YES share under the active model (±1% spot bump, sticky strike)."""
        if pricing.legs is not None:
            (lo_params, hi_params), (lo, hi) = range_legs(params), pricing.legs
            return self.dollar_delta_per_share(lo_params, spot, lo) - self.dollar_delta_per_share(hi_params, spot, hi)
        eps = 0.01

        def prob(scale: float) -> float:
            if self.config.pricing_model == "smile" and pricing.forward is not None and pricing.dsigma_dk is not None:
                return smile_probability(
                    params, spot * scale, pricing.forward * scale, pricing.sigma, pricing.dsigma_dk
                )
            return compute_probability(params, spot * scale, pricing.sigma)

        return (prob(1 + eps) - prob(1 - eps)) / (2 * eps)

    def refresh_asset_risk(self, spots: dict[str, float | None]) -> dict[str, dict[str, float]]:
        """Gross exposure and net dollar delta per asset for positions still at market risk."""
        risk: dict[str, dict[str, float]] = {}
        now = datetime.now(UTC)
        for pos in self.positions.all_positions():
            if pos.status == "pending_redemption" or pos.expiry <= now:
                continue
            book = risk.setdefault(pos.asset, {"gross_usd": 0.0, "delta_usd": 0.0})
            book["gross_usd"] += pos.size_usd
            spot = spots.get(pos.asset)
            if spot and pos.asset in self.vol_surfaces:
                params = _position_params(pos)
                sign = -1.0 if pos.outcome == "NO" else 1.0  # a NO share is short the YES share
                book["delta_usd"] += sign * pos.token_size * self.dollar_delta_per_share(
                    params, spot, self.price(params, spot)
                )
        self.asset_risk = risk
        return risk

    def apply_portfolio_caps(
        self,
        params: MarketParams,
        spot: float,
        pricing: Pricing,
        plan: EntryPlan,
        book: OrderBook,
        outcome: str = "YES",
        *,
        fee: FeeSchedule = DEFAULT_CRYPTO_FEE,
        model_prob: float | None = None,
    ) -> EntryPlan:
        """Shrink ``plan`` to fit the per-asset gross and delta caps (no-op when off)."""
        cfg = self.config
        nav = self.positions.current_nav
        current = self.asset_risk.get(params.asset, {"gross_usd": 0.0, "delta_usd": 0.0})
        size = plan.size_usd
        if cfg.max_asset_exposure_pct > 0:
            size = min(size, max(0.0, cfg.max_asset_exposure_pct * nav - current["gross_usd"]))
        if cfg.max_asset_delta_pct > 0 and plan.fill.avg_price > 0:
            per_share = self.dollar_delta_per_share(params, spot, pricing) * (-1.0 if outcome == "NO" else 1.0)
            size = min(
                size,
                delta_headroom_usd(current["delta_usd"], per_share, plan.fill.avg_price, cfg.max_asset_delta_pct * nav),
            )
        if size >= plan.size_usd:
            return plan
        logger.info(
            "[ASSET_CAP] %s size $%.2f -> $%.2f (gross $%.2f, delta $%.2f)",
            params.asset.upper(), plan.size_usd, size, current["gross_usd"], current["delta_usd"],
        )
        prob = side_prob(outcome, pricing.prob) if model_prob is None else model_prob
        return reprice_entry_plan(book, fee, prob, size)

    # ------------------------------------------------------------------
    # Reprice pass
    # ------------------------------------------------------------------

    def reprice_positions(self) -> None:
        """Settle resolved positions and evaluate exits for the rest."""
        self.reconcile_in_process()
        open_positions = self.positions.all_positions()
        if not open_positions:
            return
        latest = self.spot_source(ASSET_TO_SYMBOL[p.asset] for p in open_positions)
        spots = {asset: latest.get(symbol) for asset, symbol in ASSET_TO_SYMBOL.items()}
        logger.info("Repricing %d open position(s)", len(open_positions))
        for pos in open_positions:
            try:
                logger.info("[REPRICE] %s K=%.0f exp=%s", pos.asset.upper(), pos.strike, pos.expiry_iso[:10])
                if 0 < pos.token_size < DUST_SHARES and pos.status == "pending_redemption":
                    if self.redemptions is not None and self.redemptions.has_attempt(pos):
                        self.settle(pos)  # a redemption is under way: let it finish
                    else:
                        self.write_off_dust(pos)
                elif pos.status == "pending_redemption" or datetime.now(UTC) >= pos.expiry:
                    self.settle(pos)
                elif 0 < pos.token_size < DUST_SHARES:
                    self.write_off_dust(pos)
                # Barrier markets resolve the moment the barrier trades, weeks
                # before expiry; their CLOB book then 404s. Settle on Gamma's
                # resolution rather than marking a dead market until expiry.
                elif (resolved := self.scanner.fetch_resolution(pos.market_id, pos.token_id, pos.outcome)) is not None:
                    logger.info(
                        "[RESOLVED_EARLY] %s K=%.0f exp=%s resolved=%.4f",
                        pos.asset.upper(), pos.strike, pos.expiry_iso[:10], resolved,
                    )
                    self.settle(pos, resolved)
                else:
                    self._reprice(pos, spots.get(pos.asset))
            except StatePersistenceError:
                raise
            except Exception as exc:
                # Data-plane error: logged and counted, never a broker failure.
                logger.warning("Reprice failed for %s: %s", pos.market_id[:16], exc)
                self.reprice_errors += 1
        self.positions.flush()  # the pass's quotes, in one write

    def _reprice(self, pos: Position, spot: float | None) -> None:
        if spot is None or pos.asset not in self.vol_surfaces:
            return
        pricing = self.price(_position_params(pos), spot)
        model_prob = side_prob(pos.outcome, pricing.prob)
        # Fall back only to Gamma's live bid/ask. A stale last trade or a
        # persisted mark is never an executable exit price: with neither source
        # there is no bid, and the position holds.
        gamma_bid, gamma_ask = self.scanner.fetch_market_quote(pos.market_id) or (0.0, 0.0)
        if pos.outcome == "NO":
            gamma_bid, gamma_ask = (1.0 - gamma_ask if gamma_ask > 0 else 0.0), (1.0 - gamma_bid if gamma_bid > 0 else 0.0)
        book = self.executor.get_order_book(pos.token_id, fallback_bid=gamma_bid, fallback_ask=gamma_ask)
        if book.best_bid > 0 or book.best_ask > 0:
            self.positions.record_market_data(
                pos.market_id, yes_price=book.mid, bid=book.best_bid, ask=book.best_ask, observed_at=datetime.now(UTC)
            )
        self.evaluate_exit(pos, book=book, model_prob=model_prob, vol_source=pricing.vol_source, log_hold=True)

    def settle(self, pos: Position, resolved_price: float | None = None) -> None:
        """Realise a resolved position once Gamma confirms its resolution."""
        if pos.status == "pending_redemption":
            resolved_price = pos.resolution_price
        elif resolved_price is None:
            resolved_price = self.scanner.fetch_resolution(pos.market_id, pos.token_id, pos.outcome)
        if resolved_price is None:
            overdue_hours = (datetime.now(UTC) - pos.expiry).total_seconds() / 3600
            logger.log(
                logging.WARNING if overdue_hours > 24 else logging.INFO,
                "[EXPIRED_PENDING] Awaiting confirmed resolution for %s (%.1fh past expiry)",
                pos.market_id[:16],
                overdue_hours,
            )
            return
        if self.live:
            # Confirmed receipts, including external AutoRedeemer payouts, are
            # reconciled separately from Gamma resolution. Submission is opt-in.
            if pos.status != "pending_redemption":
                logger.info(
                    "[PENDING_REDEMPTION] %s K=%.0f exp=%s resolved=%.4f",
                    pos.asset.upper(), pos.strike, pos.expiry_iso[:10], resolved_price,
                )
                self.positions.mark_pending_redemption(pos.market_id, resolved_price)
                self.record(
                    {
                        "event": "pending_redemption",
                        "market_id": pos.market_id,
                        "asset": pos.asset,
                        "strike": pos.strike,
                        "resolution_price": resolved_price,
                        "ts": _now_iso(),
                    }
                )
            if self.redemptions is not None and self.config.persist:
                results = self.redemptions.run(execute=self.auto_redeem, market_id=pos.market_id)
                logger.info("[REDEMPTION] %s", results)
            return
        if self.config.dry_run:
            logger.info("[RESOLVED] %s would settle at %.4f (dry-run)", pos.market_id[:16], resolved_price)
            return
        shares = pos.token_size
        closed, pnl = self.positions.settle_position(pos.market_id, resolved_price)
        self.risk.record_realized_pnl(pnl)
        self.risk.record_equity(self.positions.marked_equity())
        self.record(
            {
                "event": "close",
                "market_id": pos.market_id,
                "asset": pos.asset,
                "strike": pos.strike,
                "outcome": pos.outcome,
                "reason": "resolved",
                "yes_price": resolved_price,
                "resolution_price": resolved_price,
                "filled_shares": shares,
                "remaining_shares": 0.0,
                "complete": True,
                "pnl": pnl,
                "ts": _now_iso(),
            }
        )
        if closed and closed.fill_confirmed:
            self.notify_exit(closed, resolved_price, pnl, "resolved")

    # ------------------------------------------------------------------
    # Exits (shared by the reprice and scan passes)
    # ------------------------------------------------------------------

    def evaluate_exit(
        self,
        pos: Position,
        *,
        book: OrderBook,
        model_prob: float,
        vol_source: str = "deribit",
        log_hold: bool = False,
    ) -> ExitDecision:
        """Decide on the book's bid and, if the decision says so, sell."""
        cfg = self.config
        bid = book.best_bid
        if cfg.exit_rule == "ev" and vol_source != "deribit":
            # No trustworthy model value: nothing shows the bid beats holding,
            # and selling pays the spread and fee. Hold until inputs recover.
            logger.info("[HOLD_DEGRADED] %s vol source %s", pos.market_id[:16], vol_source)
            return self.positions.exit_decision(pos.market_id, model_prob, 0.0, rule="ev")
        fee_per_share = 0.0
        if cfg.exit_rule == "ev" and 0.0 < bid <= 1.0:
            fee = self.executor.get_market_fee(pos.condition_id, pos.token_id)
            fee_per_share = (fee if fee is not None else DEFAULT_CRYPTO_FEE).fee(1.0, bid)
        decision = self.positions.exit_decision(
            pos.market_id, model_prob, bid, now=datetime.now(UTC),
            rule=cfg.exit_rule, fee_per_share=fee_per_share, margin=cfg.exit_margin,
        )
        if decision.should_exit:
            self.exit_position(pos, book=book, model_prob=model_prob, decision=decision)
        elif log_hold:
            logger.info(
                "[HOLD] %s %s K=%.0f exp=%s model_p=%.4f mkt_p=%.4f edge=%.4f entry_edge=%.4f ttl=%.1fh",
                pos.asset.upper(), pos.outcome, pos.strike, pos.expiry_iso[:10], model_prob, book.best_bid,
                decision.current_edge, decision.entry_edge, decision.hours_to_expiry or 0.0,
            )
        return decision

    def exit_position(
        self, pos: Position, *, book: OrderBook, model_prob: float, decision: ExitDecision
    ) -> ExecutionResult | None:
        """Sell the position into ``book`` and account for the fill."""
        reason = decision.reason or "edge_reversed"
        if self.config.dry_run:
            logger.info(
                "[DRY_RUN] Would exit %s reason=%s model_p=%.4f bid=%.4f",
                pos.market_id[:16], reason, model_prob, book.best_bid,
            )
            return None
        if self.market_has_open_intent(pos.market_id):
            logger.info("[EXIT_BLOCKED] %s has an unreconciled order intent", pos.market_id[:16])
            return None
        shares = pos.token_size if pos.token_size > 0 else pos.size_usd / pos.entry_price
        if shares < book.min_order_size:
            # The exchange refuses a sell below its minimum, and a refusal is a
            # broker failure that would trip the breaker every reprice. Hold
            # instead: the claim pays out at resolution.
            if pos.market_id not in self.below_min_exits_logged:
                self.below_min_exits_logged.add(pos.market_id)
                logger.info(
                    "[EXIT_BELOW_MIN] %s %s: %.2f shares under the %g-share minimum; holding to resolution",
                    pos.market_id[:16], reason, shares, book.min_order_size,
                )
            return None
        fee = self.executor.get_market_fee(pos.condition_id, pos.token_id)
        fee_schedule = fee if fee is not None else DEFAULT_CRYPTO_FEE
        min_price: float | None = None
        if self.config.exit_rule == "ev":
            min_price = ev_exit_min_price(
                model_prob, self.config.exit_margin, fee_schedule, tick_size=book.tick_size
            )
            if min_price is None:
                return None
            if book.source == "clob" and book.min_order_size > 0:
                fillable = estimate_sell_fill(book, shares, order_limit(min_price, book.tick_size)).filled_shares
                if fillable < book.min_order_size:
                    logger.info(
                        "[EXIT_UNFILLED] %s %s: %.2f fillable shares at >= %.4f under %g-share minimum",
                        pos.market_id[:16], reason, fillable, min_price, book.min_order_size,
                    )
                    return None
        intent_id = (
            self.intents.pending(pos.market_id, pos.token_id, "SELL", shares)
            if self.intents is not None and self.live
            else None
        )
        result = self.executor.sell(  # whichever outcome token is held
            pos.token_id, shares, book, min_price=min_price, fee=fee_schedule,
            condition_id=pos.condition_id,
        )
        self.journal_result(intent_id, result)
        if result.sent or result.success:
            self.record(
                {
                    "event": "order",
                    "market_id": pos.market_id,
                    "asset": pos.asset,
                    "reason": reason,
                    **result.to_history(),
                    "ts": _now_iso(),
                }
            )
        if not result.success:
            if not result.broker_failure:
                # No bids to sell into, or no real CLOB book (every mode refuses
                # a fallback book): a liquidity outcome, not a broker fault.
                # Keep holding and retry on the next reprice.
                if book.source != "clob":
                    self.synthetic_exits_held += 1
                logger.info(
                    "[EXIT_UNFILLED] %s %s: %s", pos.market_id[:16], reason, result.error or "no executable depth"
                )
                return result
            self.risk.record_failure(result.error or result.status)
            self.record(
                {
                    "event": "failed_order",
                    "market_id": pos.market_id,
                    "asset": pos.asset,
                    "side": "SELL",
                    "reason": reason,
                    "remaining_shares": shares,
                    "remaining_size_usd": pos.size_usd,
                    "unhedged_exposure": True,
                    "error": result.error or result.status,
                    "ts": _now_iso(),
                }
            )
            return result
        filled_price = result.avg_price if result.avg_price > 0 else book.best_bid
        with self.positions.atomic():
            closed, pnl = self.positions.close_position(
                pos.market_id,
                exit_price=filled_price,
                reason=reason,
                filled_shares=result.filled_shares,
                exit_fee_usd=result.fee_usd,
            )
            # A sale leaving only unsellable dust closes the position too.
            remaining = self.positions.get_position(pos.market_id)
            exit_event = {
                "event": "partial_close" if remaining is not None else "close",
                "market_id": pos.market_id,
                "asset": pos.asset,
                "strike": pos.strike,
                "outcome": pos.outcome,
                "reason": reason,
                "model_prob": model_prob,
                "yes_price": filled_price,
                "bid": book.best_bid,
                "ask": book.best_ask,
                "current_edge": decision.current_edge,
                "entry_edge": decision.entry_edge,
                "hours_to_expiry": decision.hours_to_expiry,
                "filled_shares": result.filled_shares,
                "remaining_shares": remaining.token_size if remaining is not None else 0.0,
                "complete": result.complete,
                "pnl": pnl,
                "book_source": book.source,
                "ts": _now_iso(),
            }
            self._commit_fill(intent_id, result, exit_event)
        if intent_id is not None:
            self.intents.reconcile(intent_id)
        self.risk.record_realized_pnl(pnl)
        self.risk.record_success(self.positions.marked_equity())
        self.record(exit_event)
        if closed and closed.fill_confirmed and remaining is None:
            self.notify_exit(closed, filled_price, pnl, reason)
        return result

    def write_off_dust(self, pos: Position) -> None:
        """Close a remainder too small to ever sell or redeem, so it stops blocking re-entry.

        Its cost is realised as a loss; the shares stay in the wallet and are
        ignored. Open dust only exists in state from before close_position wrote
        it off. A resolved claim under ``DUST_SHARES`` is written off the same
        way: redeeming it costs more gas than it pays, and booking its payout
        without a receipt would break the no-unverified-settlement rule.
        """
        if self.config.dry_run or self.market_has_open_intent(pos.market_id):
            return
        shares = pos.token_size
        closed, pnl = self.positions.close_position(pos.market_id, exit_price=0.0, reason="dust_writeoff", exit_fee_usd=0.0)
        if closed is None:
            return
        self.risk.record_realized_pnl(pnl)
        self.risk.record_equity(self.positions.marked_equity())
        self.record(
            {
                "event": "close",
                "market_id": pos.market_id,
                "asset": pos.asset,
                "strike": pos.strike,
                "outcome": pos.outcome,
                "reason": "dust_writeoff",
                "yes_price": 0.0,
                "filled_shares": shares,
                "remaining_shares": 0.0,
                "complete": True,
                "pnl": pnl,
                "ts": _now_iso(),
            }
        )

    # ------------------------------------------------------------------
    # Scan pass
    # ------------------------------------------------------------------

    def scan(self) -> dict[str, object] | None:
        """Fetch markets, update held positions, look for entries; returns the scan summary."""
        try:
            markets = self.scanner.get_active_markets()
            logger.info("Scan: %d markets found", len(markets))
        except Exception as exc:
            # No markets means no entries; the breaker is for broker faults.
            logger.warning("Market scan failed: %s", exc)
            return None

        stats: dict[str, object] = {
            "event": "scan_summary",
            "markets_passed_filters": len(markets),
            "scanner_funnel": dict(self.scanner.last_scan_counts),
            "parse_attempted": 0,
            "parsed_markets": 0,
            "unclassified_markets": 0,
            "asset_skipped": 0,
            "spot_missing": 0,
            "implausible_strike": 0,
            "market_errors": 0,
            "vol_sources": {},
            "mid_edge_candidates": 0,
            "executable_edge_candidates": 0,
            "ask_erased_edge": 0,
            "synthetic_book_skipped": 0,
            "book_sources": {},
            "ts": _now_iso(),
        }
        latest = self.spot_source(ASSET_TO_SYMBOL[a] for a in self.config.assets)
        spots = {asset: latest.get(ASSET_TO_SYMBOL[asset]) for asset in self.config.assets}
        # Staleness is measured from when Gamma actually served the list; a
        # cached list during an outage keeps its old timestamp.
        market_data_at = self.scanner.markets_fetched_at
        self.check_entry_gate(market_data_at)
        self.refresh_asset_risk(spots)
        interval = self.config.marks_interval_secs
        self._marks = [] if interval > 0 and time.time() - self._last_marks_at >= interval else None

        # Phase 1: parse, price, record marks, and update/exit held positions;
        # collect unheld entry candidates so Phase 2 can allocate scarce caps
        # to stronger, faster-turning edges first.
        candidates: list[tuple[ActiveMarket, MarketParams, Pricing, float, float]] = []
        for market in markets:
            if not self.running():
                break
            try:
                self.process_market(market, spots, market_data_at, stats, candidates=candidates)
            except StatePersistenceError:
                raise
            except Exception as exc:
                logger.warning("Market processing error (%s): %s", market.market_id[:16], exc)
                _inc(stats, "market_errors")

        # Phase 2: evaluate entry candidates in descending holding-time-adjusted edge order.
        candidates.sort(key=lambda item: item[4], reverse=True)
        for market, params, pricing, spot, _score in candidates:
            if not self.running():
                break
            try:
                self.try_enter(market, params, pricing, market_data_at, stats, spot=spot)
            except StatePersistenceError:
                raise
            except Exception as exc:
                logger.warning("Market entry error (%s): %s", market.market_id[:16], exc)
                _inc(stats, "market_errors")

        if self._marks:
            self._last_marks_at = time.time()
            snapshot = build_mark_snapshot(
                rows=self._marks,
                pricing_model=self.config.pricing_model,
                spots=spots,
                assets=self.config.assets,
                entry_window_hours=(self.config.min_entry_hours, self.config.max_entry_hours),
                entry_threshold=self.config.entry_threshold,
                sides=self.config.sides,
                model_consensus=self.config.model_consensus,
                market_data_at=market_data_at,
            )
            self.record({**snapshot, "rows": [self._persisted_mark_row(row) for row in self._marks]})
            if self.research_submit is not None:  # research reads every row's full contract
                try:
                    # Raw Deribit smiles go to research only; marks stay their size.
                    self.research_submit({**snapshot, "deribit_smiles": self._raw_smiles()})
                except Exception as exc:
                    logger.warning("Research capture submit failed: %s", exc)
                    _inc(stats, "research_submit_errors")
        self._marks = None
        self.positions.flush()  # held positions' quotes from this scan, in one write
        if self.live:
            # After this scan's buys, so the recorded balance is current. Live
            # only: shadow and paper never touch the wallet.
            self.risk.record_wallet_balance(self.executor.collateral_balance())
        self.risk.record_asset_risk(self.asset_risk)  # saves the wallet balance too
        stats["reprice_errors"] = self.reprice_errors
        self.reprice_errors = 0
        stats["synthetic_book_exits_held"] = self.synthetic_exits_held
        self.synthetic_exits_held = 0
        self.risk.record_scan(errors=int(stats["market_errors"]), attempted=int(stats["parse_attempted"]))
        self.record(stats)
        return stats

    def _raw_smiles(self) -> dict[str, object]:
        """Each asset's raw Deribit smile, or why it is missing; never raises."""
        return raw_smiles(self.vol_surfaces)

    def _persisted_mark_row(self, row: dict[str, object]) -> dict[str, object]:
        """``row`` as written to the marks file: its description only when due."""
        contract = row.get("contract")
        digest = contract.get("description_sha256") if isinstance(contract, dict) else None
        if not digest:
            return row
        market_id, now = str(row["id"]), time.time()
        written = self._descriptions_written.get(market_id)
        if written is None or written[0] != digest or now - written[1] >= MARKS_DESCRIPTION_INTERVAL_SECS:
            self._descriptions_written[market_id] = (str(digest), now)
            return row
        return {**row, "contract": {k: v for k, v in contract.items() if k != "description"}}

    def _candidate_score(self, market: ActiveMarket, pricing: Pricing) -> float:
        """Ranking key for Phase 2 entry ordering (holding-time-adjusted mid edge)."""
        cfg = self.config
        side = max(
            (side_quote(market, o, pricing.prob) for o in cfg.sides if o == "YES" or market.no_token_id),
            key=lambda q: q.prob - q.mid,
        )
        prob = side.prob
        if cfg.model_consensus and pricing.smile_prob is not None:
            prob = min(side_prob(side.outcome, p) for p in (pricing.legacy_prob, pricing.smile_prob))
        return candidate_rank_score(prob - side.mid, market.hours_to_resolution)

    def process_market(
        self,
        market: ActiveMarket,
        spots: dict[str, float | None],
        market_data_at: datetime | None,
        stats: dict[str, object],
        *,
        candidates: list[tuple[ActiveMarket, MarketParams, Pricing, float, float]] | None = None,
    ) -> None:
        _inc(stats, "parse_attempted")
        params = parse_market(market.question, market.resolution_time)
        if params is None:
            _inc(stats, "unclassified_markets")
            return
        _inc(stats, "parsed_markets")
        if params.asset not in self.config.assets:
            _inc(stats, "asset_skipped")
            return
        spot = spots.get(params.asset)
        if spot is None or spot <= 0:
            _inc(stats, "spot_missing")
            return
        if not strikes_are_plausible(params, spot):
            # A strike far from spot means the question was misparsed (wrong
            # units or not a price market) — never a real edge.
            _inc(stats, "implausible_strike")
            logger.info("[PARSE_REJECTED] K=%g vs spot %.2f: %s", params.strike, spot, market.question[:100])
            return

        pricing = self.price(params, spot)
        _inc(stats, "vol_sources", pricing.vol_source)
        model_prob = pricing.prob
        if self._marks is not None:
            self._marks.append(mark_row(market, params, pricing, spot))

        pos = self.positions.get_position(market.market_id)
        if pos is not None:
            if pos.status == "pending_redemption":
                return
            held = side_quote(market, pos.outcome, model_prob)
            self.positions.record_market_data(
                market.market_id,
                yes_token_id=market.yes_token_id,
                no_token_id=market.no_token_id,
                condition_id=market.condition_id,
                yes_price=held.mid,  # the held token's mid
                bid=held.bid,
                ask=held.ask,
                observed_at=datetime.now(UTC),
            )
            book = self.executor.get_order_book(pos.token_id, fallback_bid=held.bid, fallback_ask=held.ask)
            self.evaluate_exit(pos, book=book, model_prob=held.prob, vol_source=pricing.vol_source)
            return

        if candidates is not None:
            candidates.append((market, params, pricing, spot, self._candidate_score(market, pricing)))
            return
        self.try_enter(market, params, pricing, market_data_at, stats, spot=spot)

    def try_enter(
        self,
        market: ActiveMarket,
        params: MarketParams,
        pricing: Pricing,
        market_data_at: datetime | None,
        stats: dict[str, object],
        *,
        spot: float | None = None,
    ) -> ExecutionResult | None:
        cfg = self.config
        sigma, vol_source = pricing.sigma, pricing.vol_source
        if self.positions.closed_within(market.market_id, cfg.reentry_cooldown_secs):
            logger.debug("Cooldown active for %s — skip re-entry", market.market_id[:16])
            return None
        if market.hours_to_resolution < cfg.min_entry_hours or (
            cfg.max_entry_hours and market.hours_to_resolution > cfg.max_entry_hours
        ):
            _inc(stats, "tenor_skipped")
            return None
        # Edges on YES and NO have opposite signs, so at most one side clears.
        side = max(
            (side_quote(market, o, pricing.prob) for o in cfg.sides if o == "YES" or market.no_token_id),
            key=lambda q: q.prob - q.mid,
        )
        model_prob, mid_price = side.prob, side.mid
        mid_edge = model_prob - mid_price
        if mid_edge < cfg.entry_threshold:
            return None
        if params.option_type in SCORE_ONLY_TYPES and not cfg.trade_put_range:
            # Scored in market_marks only. Checked before the candidate
            # counters and journals so the soak metrics are unchanged.
            _inc(stats, "score_only_blocked")
            return None
        if cfg.model_consensus:
            if pricing.smile_prob is None:
                _inc(stats, "consensus_blocked")
                return None
            model_prob = min(side_prob(side.outcome, p) for p in (pricing.legacy_prob, pricing.smile_prob))
            mid_edge = model_prob - mid_price
            if mid_edge < cfg.entry_threshold:
                _inc(stats, "consensus_blocked")
                return None
            side = replace(side, prob=model_prob)
        _inc(stats, "mid_edge_candidates")
        if side.outcome == "NO":
            _inc(stats, "no_side_candidates")
        if mid_price <= cfg.min_entry_price or mid_price >= cfg.max_entry_price:
            return None
        if vol_source in NO_ENTRY_VOL_SOURCES:
            _inc(stats, "vol_blocked")
            logger.info("[ENTRY_SKIPPED] %s vol source %s", market.market_id[:16], vol_source)
            return None
        # Re-checked per candidate, not per market: an earlier entry in this
        # scan may have closed the gate (an ambiguous order, a tripped breaker).
        # scan() evaluates it once up front for the log and the exporter.
        if not self.check_entry_gate(market_data_at):
            return None

        book = self.executor.get_order_book(side.token_id, fallback_bid=side.bid, fallback_ask=side.ask)
        _inc(stats, "book_sources", book.source)
        fee = self.executor.get_market_fee(market.condition_id, side.token_id)
        if self.live and fee is None:
            logger.warning("[ENTRY_REJECTED] Missing CLOB fee rate for %s", market.market_id[:16])
            return None
        fee = fee if fee is not None else DEFAULT_CRYPTO_FEE
        sizing_prob = cfg.kelly_shrink * model_prob + (1 - cfg.kelly_shrink) * mid_price
        plan = plan_entry(
            book, fee, model_prob, mid_edge, self.positions,
            sizing_prob=None if cfg.kelly_shrink >= 1 else sizing_prob,
            max_size_usd=cfg.max_order_usd if cfg.max_order_usd > 0 else None,
        )
        limit = entry_limit_price(model_prob, cfg.entry_threshold)
        min_usd = min_buy_usd(book, limit)
        if plan.size_usd < min_usd:
            if plan.size_usd < MIN_ORDER_ROUND_UP_FRACTION * min_usd:
                if plan.size_usd > 0:  # 0 is Kelly declining the fee-inclusive edge
                    _inc(stats, "below_min_order")
                return None
            size = min(min_usd, self.positions.entry_headroom_usd())
            plan = reprice_entry_plan(book, fee, model_prob, size)
            _inc(stats, "min_order_rounded")
        if spot is not None:
            capped = self.apply_portfolio_caps(
                params, spot, pricing, plan, book, side.outcome, fee=fee, model_prob=model_prob
            )
            if capped.size_usd < plan.size_usd and capped.size_usd < min_usd:
                _inc(stats, "asset_capped")
            plan = capped
        expiry_headroom = self.positions.expiry_headroom_usd(params.expiry)
        if plan.size_usd > expiry_headroom:
            if expiry_headroom < min_usd:
                logger.info("Per-expiry cap reached for %s — skip", params.expiry.strftime("%Y-%m-%d"))
                return None
            logger.info(
                "[EXPIRY_CAP] %s size $%.2f -> $%.2f",
                params.expiry.strftime("%Y-%m-%d"), plan.size_usd, expiry_headroom,
            )
            plan = reprice_entry_plan(book, fee, model_prob, expiry_headroom)
        if cfg.max_order_usd and plan.size_usd > cfg.max_order_usd:
            plan = reprice_entry_plan(book, fee, model_prob, cfg.max_order_usd)
        if plan.size_usd < min_usd or not plan.fill.complete:
            return None

        limit_fill = estimate_buy_fill(book, plan.size_usd, order_limit(limit, book.tick_size))
        erased = plan.edge < cfg.entry_threshold or limit_fill.filled_shares <= 0
        self.record(
            {
                "event": "signal_evaluation",
                "parsed": True,
                "market_id": market.market_id,
                "asset": params.asset,
                "strike": params.strike,
                "upper_strike": params.upper_strike,
                "expiry": params.expiry.isoformat(),
                "option_type": params.option_type.value,
                "outcome": side.outcome,
                # model_prob / mid_price / executable_price are in the traded
                # token's terms; model_prob_legacy/_smile are always P(YES).
                "model_prob": model_prob,
                "pricing_model": cfg.pricing_model,
                "model_consensus": cfg.model_consensus,
                "model_prob_legacy": pricing.legacy_prob,
                "model_prob_smile": pricing.smile_prob,
                "forward": pricing.forward,
                "dsigma_dk": pricing.dsigma_dk,
                # Diagnostics only: a 1.645*RMSE haircut on top of the entry
                # threshold silently raised the bar from 5% to ~13% in July.
                "conservative_prob": max(0.0, model_prob - 1.645 * cfg.calibration_rmse),
                "mid_price": mid_price,
                "executable_price": plan.executable_price,
                "mid_edge": mid_edge,
                "ask_edge": plan.edge,
                "entry_threshold": cfg.entry_threshold,
                "ask_erased_edge": erased,
                "requested_size_usd": plan.size_usd,
                "estimated_fill_ratio": min(1.0, plan.fill.filled_usd / plan.size_usd),
                "estimated_avg_price": plan.fill.avg_price,
                "estimated_slippage": plan.fill.avg_price - mid_price if plan.fill.avg_price > 0 else 0.0,
                "estimated_complete": plan.fill.complete,
                "fee_rate": fee.rate,
                "fee_exponent": fee.exponent,
                "estimated_fee": plan.estimated_fee,
                "vol_source": vol_source,
                "sigma": sigma,
                "book_source": book.source,
                "quote": book.to_dict(),
                "ts": _now_iso(),
            }
        )
        if cfg.execution_mode != "paper":
            # Paper simulates fills only; shadow and live also journal the quote
            # each candidate was judged against (the shadow-soak metrics).
            self.record(
                {
                    "event": "shadow_quote",
                    "market_id": market.market_id,
                    "asset": params.asset,
                    "outcome": side.outcome,
                    "model_prob": model_prob,
                    "mid_price": mid_price,
                    "bid": book.best_bid,
                    "ask": book.best_ask,
                    "edge": plan.edge,
                    "reason": "ask_erased_edge" if erased else "executable_edge",
                    "book_source": book.source,
                    "vol_source": vol_source,
                    "ts": _now_iso(),
                }
            )
        if erased:
            _inc(stats, "ask_erased_edge")
            return None
        _inc(stats, "executable_edge_candidates")
        if book.source != "clob":
            # The executor refuses a fallback book in every mode, as live does
            # before posting. Skip here, after the quote is journaled, so the
            # refusal is a counted skip rather than an order intent and a
            # failed_order event every scan.
            _inc(stats, "synthetic_book_skipped")
            logger.info("[ENTRY_SKIPPED] %s %s book", market.market_id[:16], book.source)
            return None
        if cfg.dry_run:
            logger.info(
                "[DRY_RUN] Would buy %s %s $%.2f at %.4f (model_p=%.4f edge=%.4f)",
                market.market_id[:16], side.outcome, plan.size_usd, plan.executable_price, model_prob, plan.edge,
            )
            return None
        if self.live:
            plan = self.cap_to_wallet(plan, book, market.market_id, stats, min_usd, fee=fee, model_prob=model_prob)
            if plan is None:
                return None
        result = self._buy(market, params, side, sigma, vol_source, book, fee, plan)
        if result.success and spot is not None:
            asset = self.asset_risk.setdefault(params.asset, {"gross_usd": 0.0, "delta_usd": 0.0})
            asset["gross_usd"] += result.filled_usd
            sign = -1.0 if side.outcome == "NO" else 1.0
            asset["delta_usd"] += sign * result.filled_shares * self.dollar_delta_per_share(params, spot, pricing)
        return result

    def cap_to_wallet(
        self, plan: EntryPlan, book: OrderBook, market_id: str, stats: dict[str, object],
        min_usd: float = MIN_ORDER_USD,
        *,
        fee: FeeSchedule = DEFAULT_CRYPTO_FEE,
        model_prob: float | None = None,
    ) -> EntryPlan | None:
        """Shrink a live buy to the wallet's spendable pUSD, or None to skip it.

        NAV counts claims awaiting redemption, which cannot pay for an order;
        an order the wallet cannot cover fails at the broker and trips the
        breaker. An unknown balance skips the entry rather than guessing.
        """
        balance = self.executor.collateral_balance()
        if balance is None:
            _inc(stats, "wallet_balance_unknown")
            logger.warning("[ENTRY_SKIPPED] %s wallet balance unavailable", market_id[:16])
            return None
        spendable = balance * WALLET_SPEND_FRACTION
        if plan.size_usd <= spendable:
            return plan
        if spendable < min_usd:
            _inc(stats, "wallet_capped")
            logger.info(
                "[ENTRY_SKIPPED] %s wallet $%.2f below the $%.2f minimum order", market_id[:16], balance, min_usd
            )
            return None
        _inc(stats, "wallet_capped")
        logger.info(
            "[WALLET_CAP] %s size $%.2f -> $%.2f (wallet $%.2f)", market_id[:16], plan.size_usd, spendable, balance
        )
        prob = (plan.executable_price + plan.edge) if model_prob is None else model_prob
        return reprice_entry_plan(book, fee, prob, spendable)

    def _buy(
        self,
        market: ActiveMarket,
        params: MarketParams,
        side: SideQuote,
        sigma: float,
        vol_source: str,
        book: OrderBook,
        fee: FeeSchedule,
        plan: EntryPlan,
    ) -> ExecutionResult:
        model_prob = side.prob
        intent_id = (
            self.intents.pending(
                market.market_id, side.token_id, "BUY", plan.size_usd,
                {
                    "question": market.question, "asset": params.asset,
                    "strike": params.strike, "upper_strike": params.upper_strike,
                    "expiry_iso": params.expiry.isoformat(),
                    "option_type": params.option_type.value, "model_prob": model_prob,
                    "condition_id": market.condition_id, "outcome": side.outcome,
                    "yes_token_id": market.yes_token_id, "no_token_id": market.no_token_id,
                },
            )
            if self.intents is not None and self.live
            else None
        )
        result = self.executor.buy(  # the chosen side's outcome token
            side.token_id,
            plan.size_usd,
            book,
            max_price=entry_limit_price(model_prob, self.config.entry_threshold),
            fee=fee,
            condition_id=market.condition_id,
        )
        self.journal_result(intent_id, result)
        self.record(
            {"event": "order", "market_id": market.market_id, "asset": params.asset, **result.to_history(), "ts": _now_iso()}
        )
        if not result.success:
            if result.broker_failure:
                self.risk.record_failure(result.error or result.status)
            self.record(
                {
                    "event": "failed_order",
                    "market_id": market.market_id,
                    "asset": params.asset,
                    "side": "BUY",
                    "error": result.error or result.status,
                    "ts": _now_iso(),
                }
            )
            return result

        pos = make_position(
            market_id=market.market_id,
            question=market.question,
            asset=params.asset,
            strike=params.strike,
            upper_strike=params.upper_strike,
            expiry=params.expiry,
            option_type=params.option_type.value,
            yes_token_id=market.yes_token_id,
            yes_price=result.avg_price,
            size_usd=result.filled_usd,
            model_prob=model_prob,
            token_size=result.filled_shares,
            condition_id=market.condition_id,
            outcome=side.outcome,
            no_token_id=market.no_token_id,
        )
        with self.positions.atomic():
            self.positions.open_position(pos)
            self.positions.confirm_fill(
                market.market_id,
                result.avg_price,
                yes_token_id=market.yes_token_id,
                size_usd=result.filled_usd,
                token_size=result.filled_shares,
                bid=book.best_bid,
                ask=book.best_ask,
                fee_usd=result.fee_usd,
            )
            open_event = {
                "event": "open",
                "market_id": market.market_id,
                "question": market.question[:120],
                "asset": params.asset,
                "strike": params.strike,
                "upper_strike": params.upper_strike,
                "expiry": params.expiry.isoformat(),
                "option_type": params.option_type.value,
                "outcome": side.outcome,
                "model_prob": model_prob,
                "yes_price": result.avg_price,  # price of the token bought
                "bid": book.best_bid,
                "ask": book.best_ask,
                "mid_price": side.mid,
                "edge": plan.edge,
                "size_usd": result.filled_usd,
                "requested_size_usd": plan.size_usd,
                "nav": self.positions.current_nav,  # realized NAV at entry, for size as % of NAV
                "filled_shares": result.filled_shares,
                "complete": result.complete,
                "slippage": result.avg_price - side.mid,
                "sigma": sigma,
                "vol_source": vol_source,
                "book_source": book.source,
                "yes_token_id": market.yes_token_id,
                "token_id": side.token_id,
                "fill_confirmed": True,
                "ts": _now_iso(),
            }
            self._commit_fill(intent_id, result, open_event)
        if intent_id is not None:
            self.intents.reconcile(intent_id)
        self.risk.record_success(self.positions.marked_equity())
        self.record(open_event)
        self.notify_entry(pos, model_prob=model_prob, bid=book.best_bid, ask=book.best_ask, sigma=sigma)
        return result


def _position_params(pos: Position) -> MarketParams:
    return MarketParams(
        asset=pos.asset, strike=pos.strike, expiry=pos.expiry, option_type=OptionType(pos.option_type),
        upper_strike=pos.upper_strike,
    )


def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


def _inc(stats: dict[str, object], key: str, subkey: str | None = None) -> None:
    if subkey is None:
        stats[key] = int(stats.get(key, 0)) + 1  # type: ignore[arg-type]
        return
    bucket = stats.setdefault(key, {})
    if isinstance(bucket, dict):
        bucket[subkey] = int(bucket.get(subkey, 0)) + 1
