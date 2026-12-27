"""Position manager — Kelly sizing, NAV limits, open positions, exit logic.

State is persisted to a JSON file so the bot can survive restarts.

NAV limits:
  - Max per market:     10% NAV
  - Max per expiry:     15% NAV  (correlated risk control)
  - Max total exposure: 40% NAV

Exit triggers (thresholds are PositionManager fields; defaults shown):
  - edge reversed: model_prob < yes_price
  - edge decayed: current edge falls below 40% of entry edge (edge_decay_ratio)
  - time cleanup: <= 6h to expiry (cleanup_hours) and edge <= 5% (cleanup_edge)
"""

from __future__ import annotations

import json
import logging
import math
import os
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path

from .clob_execution import DEFAULT_CRYPTO_FEE

logger = logging.getLogger(__name__)

# Default NAV limits
DEFAULT_MAX_PER_MARKET_PCT = 0.10
DEFAULT_MAX_PER_EXPIRY_PCT = 0.15
DEFAULT_MAX_TOTAL_EXPOSURE_PCT = 0.40
DEFAULT_KELLY_FRACTION = 0.25
# Fully closed markets are remembered this long for the re-entry cooldown.
_RECENTLY_CLOSED_RETENTION = timedelta(days=1)
# CLOB order sizes have two decimals, so a sale rounds its shares down to the
# cent. A remainder smaller than that can never be sold; left open, it would
# keep the market "held" and block re-entry until resolution.
DUST_SHARES = 0.01

# Default state directory (overridden by --state-dir CLI arg or env)
DEFAULT_STATE_DIR = Path("state/turtlequant")
DEFAULT_POSITIONS_FILE = DEFAULT_STATE_DIR / "turtlequant-positions.json"


class StatePersistenceError(RuntimeError):
    """State could not be written. Trading must stop rather than diverge from disk."""


@dataclass
class Position:
    """An open position on one outcome token (YES or NO) of a Polymarket market.

    Prices, probabilities and edges (entry_price, model_prob_at_entry,
    edge_at_entry, last_* quotes) are in the held token's terms: for a NO
    position, entry_price is what one NO share cost and model_prob_at_entry is
    the model's P(NO). ``yes_token_id`` always names the market's YES token.
    """

    market_id: str
    question: str
    asset: str
    strike: float
    expiry_iso: str  # ISO 8601 UTC
    option_type: str  # an OptionType value: "european", "barrier", "range", ...
    yes_token_id: str
    entry_price: float  # what one share of the held token cost
    size_usd: float  # notional size in USD
    model_prob_at_entry: float
    edge_at_entry: float
    opened_at: str  # ISO 8601 UTC
    token_size: float = 0.0  # shares of the held token actually filled
    fill_confirmed: bool = False  # True once the order is confirmed filled
    status: str = "open"  # "open" | "pending_redemption"
    resolution_price: float | None = None
    entry_fee_usd: float | None = None  # actual reconciled entry fee, when known
    realized_exit_fees_usd: float = 0.0
    last_yes_price: float = 0.0  # last observed market YES price
    last_yes_price_at: str = ""  # ISO 8601 UTC for last observed market price
    last_bid: float = 0.0
    last_ask: float = 0.0
    condition_id: str = ""  # CLOB condition id, used for fee lookups
    outcome: str = "YES"  # "YES" | "NO": the token held
    no_token_id: str = ""
    upper_strike: float | None = None  # range markets: the bracket's upper bound

    @property
    def token_id(self) -> str:
        """CLOB token actually held."""
        return self.no_token_id if self.outcome == "NO" else self.yes_token_id

    @property
    def expiry(self) -> datetime:
        return datetime.fromisoformat(self.expiry_iso)


@dataclass(frozen=True)
class ExitDecision:
    """Result of evaluating whether an open position should be closed."""

    should_exit: bool
    reason: str | None = None
    current_edge: float = 0.0
    entry_edge: float = 0.0
    hours_to_expiry: float | None = None


@dataclass
class PositionManager:
    """Manages all open TurtleQuant positions with Kelly sizing and NAV limits."""

    starting_nav: float = 1000.0  # USD — updated as P&L accrues
    current_nav: float = 0.0
    total_pnl: float = 0.0  # cumulative realised P&L across all closed trades
    kelly_fraction: float = DEFAULT_KELLY_FRACTION
    max_per_market_pct: float = DEFAULT_MAX_PER_MARKET_PCT
    max_per_expiry_pct: float = DEFAULT_MAX_PER_EXPIRY_PCT
    max_total_exposure_pct: float = DEFAULT_MAX_TOTAL_EXPOSURE_PCT
    edge_decay_ratio: float = 0.4
    cleanup_hours: float = 6.0
    cleanup_edge: float = 0.05
    positions_file: Path = field(default_factory=lambda: DEFAULT_POSITIONS_FILE)
    persist: bool = True  # False (dry-run) keeps every change in memory only
    _positions: dict[str, Position] = field(default_factory=dict, repr=False)
    _recently_closed: dict[str, str] = field(default_factory=dict, repr=False)  # market_id -> ISO close time
    redemption_events: dict[str, dict] = field(default_factory=dict, repr=False)
    accounting_events: dict[str, dict] = field(default_factory=dict, repr=False)
    _in_atomic: bool = field(default=False, init=False, repr=False)
    _quotes_unsaved: bool = field(default=False, init=False, repr=False)
    _atomic_dirty: bool = field(default=False, init=False, repr=False)

    def __post_init__(self) -> None:
        if self.current_nav <= 0:
            self.current_nav = self.starting_nav
        self._load()

    # ------------------------------------------------------------------
    # Public interface
    # ------------------------------------------------------------------

    def has_position(self, market_id: str) -> bool:
        return market_id in self._positions

    def get_position(self, market_id: str) -> Position | None:
        return self._positions.get(market_id)

    def all_positions(self) -> list[Position]:
        return list(self._positions.values())

    def closed_within(self, market_id: str, seconds: float, now: datetime | None = None) -> bool:
        """True if this market was fully closed less than ``seconds`` ago (persisted)."""
        closed_at = self._recently_closed.get(market_id)
        if not closed_at:
            return False
        now = now or datetime.now(UTC)
        return (now - datetime.fromisoformat(closed_at)).total_seconds() < seconds

    def marked_equity(self) -> float:
        """Current NAV including the latest persisted mark for each open claim."""
        return self.current_nav + sum(
            ((p.resolution_price if p.status == "pending_redemption" else p.last_bid or p.last_yes_price or p.entry_price) - p.entry_price)
            * (p.token_size or p.size_usd / p.entry_price)
            - (p.entry_fee_usd or 0.0)
            for p in self._positions.values()
        )

    def kelly_size(
        self,
        edge: float,
        model_p: float,
        yes_price: float,
    ) -> float:
        """Fractional Kelly position size in USD, capped by NAV limits.

        Args:
            edge:      model_p - yes_price
            model_p:   Model probability of YES resolving 1
            yes_price: Current market price of YES token
            (NAV, fraction, limits taken from self)

        Returns:
            Recommended USD size, potentially 0 if limits are already hit.
        """
        if yes_price <= 0 or yes_price >= 1 or model_p <= 0 or edge <= 0:
            return 0.0

        # Kelly formula: f* = (b*p - q) / b,  b = (1-price)/price
        b = (1.0 - yes_price) / yes_price
        q = 1.0 - model_p
        f_full = (b * model_p - q) / b
        if f_full <= 0:
            return 0.0

        f = f_full * self.kelly_fraction
        raw_size = f * self.current_nav
        return max(0.0, min(raw_size, self.entry_headroom_usd()))

    def entry_headroom_usd(self) -> float:
        """Largest new position the per-market cap and total-exposure headroom allow."""
        max_market = self.max_per_market_pct * self.current_nav
        current_exposure = sum(p.size_usd for p in self._open_market_risk())
        headroom = self.max_total_exposure_pct * self.current_nav - current_exposure
        return max(0.0, min(max_market, headroom))

    def expiry_exposure(self, expiry: datetime) -> float:
        """Total USD currently exposed to positions expiring on the same date."""
        target_date = expiry.date()
        return sum(p.size_usd for p in self._open_market_risk() if p.expiry.date() == target_date)

    def _open_market_risk(self) -> list[Position]:
        """Positions still exposed to price moves; resolved claims only await redemption."""
        return [p for p in self._positions.values() if p.status != "pending_redemption"]

    def expiry_headroom_usd(self, expiry: datetime) -> float:
        """Remaining USD allowed on ``expiry``'s calendar date under the per-expiry cap."""
        cap = self.max_per_expiry_pct * self.current_nav
        return max(0.0, cap - self.expiry_exposure(expiry))

    def has_expiry_headroom(self, expiry: datetime, size_usd: float) -> bool:
        """Returns True if adding size_usd does not breach per-expiry NAV cap."""
        return size_usd <= self.expiry_headroom_usd(expiry) + 1e-12

    def open_position(self, position: Position) -> None:
        self._positions[position.market_id] = position
        logger.info(
            "Opened position: %s %s %s K=%.0f exp=%s size=$%.2f edge=+%.3f",
            position.asset.upper(),
            position.outcome,
            position.option_type,
            position.strike,
            position.expiry_iso[:10],
            position.size_usd,
            position.edge_at_entry,
        )
        self._save()

    def record_market_data(
        self,
        market_id: str,
        *,
        yes_token_id: str | None = None,
        condition_id: str | None = None,
        no_token_id: str | None = None,
        yes_price: float | None = None,
        bid: float | None = None,
        ask: float | None = None,
        observed_at: datetime | None = None,
    ) -> bool:
        """Record the latest market snapshot for an open position.

        This keeps the last observed real quote available even if the market
        later falls out of the active scan set. Identity changes (token or
        condition ids) are saved at once; quotes are saved by the next save or
        ``flush``, so a pass over many positions writes the file once.
        """
        pos = self._positions.get(market_id)
        if not pos:
            return False

        identity_changed = False
        if yes_token_id and yes_token_id != pos.yes_token_id:
            pos.yes_token_id = yes_token_id
            identity_changed = True
        if condition_id and condition_id != pos.condition_id:
            pos.condition_id = condition_id
            identity_changed = True
        if no_token_id and no_token_id != pos.no_token_id:
            pos.no_token_id = no_token_id
            identity_changed = True
        changed = identity_changed
        if yes_price is not None and yes_price > 0:
            pos.last_yes_price = yes_price
            pos.last_yes_price_at = (observed_at or datetime.now(UTC)).isoformat()
            changed = True
        if bid is not None and bid > 0:
            pos.last_bid = bid
            changed = True
        if ask is not None and ask > 0:
            pos.last_ask = ask
            changed = True
        if identity_changed:
            self._save()
        elif changed:
            self._quotes_unsaved = True
        return changed

    def flush(self) -> None:
        """Save quotes recorded since the last write, if any."""
        if self._quotes_unsaved:
            self._save()

    def close_position(
        self,
        market_id: str,
        exit_price: float,
        reason: str = "edge_reversed",
        filled_shares: float | None = None,
        *,
        exit_fee_usd: float | None = None,
    ) -> tuple[Position | None, float]:
        """Close ``filled_shares`` of a position (all when None) and return (position, realised_pnl).

        P&L is ``(exit_price - entry_price) * shares``, less the closed shares'
        share of the entry fee and the exit fee. A partial close keeps the
        remainder open with its cost and entry fee reduced pro rata, unless the
        remainder is below ``DUST_SHARES``: that is written off at zero and the
        position closes.
        """
        pos = self._positions.get(market_id)
        pnl = 0.0
        if pos:
            tokens = pos.token_size if pos.token_size > 0 else pos.size_usd / pos.entry_price if pos.entry_price > 0 else 0.0
            closed_tokens = min(tokens, filled_shares) if filled_shares is not None and filled_shares > 0 else tokens
            if closed_tokens <= 0:
                return pos, 0.0
            dust = tokens - closed_tokens if tokens - closed_tokens < DUST_SHARES else 0.0
            gross_pnl = (exit_price - pos.entry_price) * closed_tokens - pos.entry_price * dust
            close_ratio = (closed_tokens + dust) / tokens if tokens > 0 else 1.0
            entry_fee = (
                pos.entry_fee_usd * close_ratio
                if pos.entry_fee_usd is not None
                # ponytail: legacy state lacks fee metadata; use the current
                # crypto schedule until those positions have closed.
                else DEFAULT_CRYPTO_FEE.fee(closed_tokens + dust, pos.entry_price)
            )
            exit_fee = (
                exit_fee_usd
                if exit_fee_usd is not None
                else DEFAULT_CRYPTO_FEE.fee(closed_tokens, exit_price)
            )
            if exit_fee < 0 or not math.isfinite(exit_fee):
                raise ValueError("exit_fee_usd must be a finite non-negative number")
            pnl = gross_pnl - entry_fee - exit_fee
            self.current_nav += pnl
            self.total_pnl += pnl
            if dust or closed_tokens >= tokens:
                self._positions.pop(market_id, None)
                self._recently_closed[market_id] = datetime.now(UTC).isoformat()
            else:
                pos.token_size = tokens - closed_tokens
                pos.size_usd = max(0.0, pos.size_usd * (1.0 - close_ratio))
                if pos.entry_fee_usd is not None:
                    # Only the unclosed remainder's share of the entry fee is
                    # still owed; charging the full fee pro rata on every
                    # partial close would over-count it.
                    pos.entry_fee_usd = max(0.0, pos.entry_fee_usd - entry_fee)
                pos.realized_exit_fees_usd += exit_fee
                pos.last_yes_price = exit_price
                pos.last_yes_price_at = datetime.now(UTC).isoformat()
            logger.info(
                "Closing position: %s %s K=%.0f — reason=%s exit=%.4f shares=%.4f dust=%.6f gross=%+.4f fees=%.4f pnl=%+.4f nav=%.2f",
                pos.asset.upper(),
                pos.option_type,
                pos.strike,
                reason,
                exit_price,
                closed_tokens,
                dust,
                gross_pnl,
                entry_fee + exit_fee,
                pnl,
                self.current_nav,
            )
            self._save()
        return pos, pnl

    def confirm_fill(
        self,
        market_id: str,
        fill_price: float,
        yes_token_id: str | None = None,
        *,
        size_usd: float | None = None,
        token_size: float | None = None,
        bid: float | None = None,
        ask: float | None = None,
        fee_usd: float | None = None,
    ) -> None:
        pos = self._positions.get(market_id)
        if pos:
            pos.entry_price = fill_price
            if size_usd is not None and size_usd > 0:
                pos.size_usd = size_usd
            if token_size is not None and token_size > 0:
                pos.token_size = token_size
            if fee_usd is not None:
                if fee_usd < 0 or not math.isfinite(fee_usd):
                    raise ValueError("fee_usd must be a finite non-negative number")
                pos.entry_fee_usd = fee_usd
            pos.fill_confirmed = True
            pos.last_yes_price = fill_price
            pos.last_yes_price_at = datetime.now(UTC).isoformat()
            if bid is not None and bid > 0:
                pos.last_bid = bid
            if ask is not None and ask > 0:
                pos.last_ask = ask
            if yes_token_id:
                pos.yes_token_id = yes_token_id
            self._save()

    def mark_pending_redemption(self, market_id: str, resolution_price: float) -> bool:
        """Keep resolved claims accounted for until wallet redemption is reconciled."""
        pos = self._positions.get(market_id)
        if pos is None or not 0.0 <= resolution_price <= 1.0:
            return False
        pos.status = "pending_redemption"
        pos.resolution_price = resolution_price
        self._save()
        return True

    def settle_position(self, market_id: str, resolution_price: float) -> tuple[Position | None, float]:
        """Realise a resolved claim at its payout. Redemption carries no trading fee."""
        if not 0.0 <= resolution_price <= 1.0:
            raise ValueError("resolution_price must be within [0, 1]")
        return self.close_position(market_id, resolution_price, reason="resolved", exit_fee_usd=0.0)

    def apply_redemption(self, event: dict) -> dict:
        """Commit claim removal, measured P&L and an outbox event in one rename.

        The outbox is retained permanently: a crash before risk/history projection
        must not lose the event or allow the payout to be applied again.
        """
        key = event["event_id"]
        if key in self.redemption_events:
            return self.redemption_events[key]
        pos = self._positions[event["market_id"]]
        if pos.status != "pending_redemption":
            raise ValueError("claim must be pending redemption")
        payout = event["payout_base"] / 1_000_000
        fee = event["entry_fee_base"] / 1_000_000
        if payout < 0 or fee < 0:
            raise ValueError("negative payout/fee")
        cost_base = round(pos.size_usd * 1_000_000)
        if abs(pos.size_usd * 1_000_000 - cost_base) > 0.0001:
            raise ValueError("claim cost has sub-base-unit precision")
        pnl = (event["payout_base"] - cost_base - event["entry_fee_base"]) / 1_000_000
        event = {**event, "pnl": pnl, "event": "close", "reason": "redeemed",
                 "cost_basis_base": cost_base,
                 "asset": pos.asset, "strike": pos.strike, "outcome": pos.outcome,
                 "filled_shares": pos.token_size, "remaining_shares": 0.0,
                 "complete": True, "resolution_price": pos.resolution_price,
                 "yes_price": payout / pos.token_size}
        self.current_nav += pnl
        self.total_pnl += pnl
        self._positions.pop(pos.market_id)
        self._recently_closed[pos.market_id] = event["ts"]
        self.redemption_events[key] = event
        self._save()
        return event

    def exit_decision(
        self,
        market_id: str,
        model_prob: float,
        yes_price: float,
        now: datetime | None = None,
        *,
        rule: str = "legacy",
        fee_per_share: float = 0.0,
        margin: float = 0.0,
    ) -> ExitDecision:
        """Evaluate the exit rule for an open position at executable bid ``yes_price``.

        ``legacy``: edge reversed (bid >= model), edge decayed, or time cleanup.
        The last two sell while the bid is still below the model's value.
        ``ev``: sell only when the bid net of the taker fee beats holding to
        resolution by ``margin`` (bid - fee >= model + margin); otherwise hold.
        """
        pos = self.get_position(market_id)
        if pos is None:
            return ExitDecision(False)

        current_edge = model_prob - yes_price
        entry_edge = pos.edge_at_entry
        now = now or datetime.now(UTC)
        hours_to_expiry = max((pos.expiry - now).total_seconds() / 3600.0, 0.0)

        if rule == "ev":
            if yes_price > 0 and yes_price - fee_per_share >= model_prob + margin:
                return ExitDecision(True, "ev_exit", current_edge, entry_edge, hours_to_expiry)
            return ExitDecision(False, None, current_edge, entry_edge, hours_to_expiry)
        if current_edge <= 0:
            return ExitDecision(True, "edge_reversed", current_edge, entry_edge, hours_to_expiry)
        if entry_edge > 0 and current_edge <= self.edge_decay_ratio * entry_edge:
            return ExitDecision(True, "edge_decayed", current_edge, entry_edge, hours_to_expiry)
        if hours_to_expiry <= self.cleanup_hours and current_edge <= self.cleanup_edge:
            return ExitDecision(True, "time_cleanup", current_edge, entry_edge, hours_to_expiry)
        return ExitDecision(False, None, current_edge, entry_edge, hours_to_expiry)

    # ------------------------------------------------------------------
    # Persistence
    # ------------------------------------------------------------------

    @contextmanager
    def atomic(self) -> Iterator[None]:
        """Commit every change made inside the block in one positions-file write.

        If the block raises, the book is reloaded from disk, so a half-applied
        change is never written later by an unrelated save.
        """
        if self._in_atomic:
            yield
            return
        self._in_atomic, self._atomic_dirty = True, False
        try:
            yield
        except BaseException:
            self._in_atomic = False
            if self.persist:
                self._load()
            raise
        self._in_atomic = False
        if self._atomic_dirty:
            self._save()

    def save_if_missing(self) -> None:
        """Write a fresh book at startup, so the NAV is on disk before the first fill.

        Without it a new bot has no positions file until it trades, and the
        exporter reports it as unreadable state.
        """
        if not self.positions_file.exists():
            self._save()

    def _load(self) -> None:
        if not self.positions_file.exists():
            return
        try:
            with self.positions_file.open() as f:
                data = json.load(f)
            self._load_validated(data)
            logger.info("Loaded %d open positions from %s", len(self._positions), self.positions_file)
        except (OSError, ValueError, TypeError, KeyError) as exc:
            raise RuntimeError(f"unsafe position state: {self.positions_file}: {exc}") from exc

    def _load_validated(self, data: object) -> None:
        if not isinstance(data, dict):
            raise ValueError("state must be an object")
        nav = data.get("nav", self.current_nav)
        total_pnl = data.get("total_pnl", 0.0)
        positions = data.get("positions", [])
        recently_closed = data.get("recently_closed", {})
        if not isinstance(recently_closed, dict) or not all(
            isinstance(k, str) and isinstance(v, str) for k, v in recently_closed.items()
        ):
            raise ValueError("recently_closed must map market ids to ISO timestamps")
        for closed_at in recently_closed.values():
            datetime.fromisoformat(closed_at)
        if not isinstance(nav, (int, float)) or not math.isfinite(nav) or nav <= 0:
            raise ValueError("nav must be a positive finite number")
        if not isinstance(total_pnl, (int, float)) or not math.isfinite(total_pnl):
            raise ValueError("total_pnl must be finite")
        if not isinstance(positions, list):
            raise ValueError("positions must be a list")

        loaded: dict[str, Position] = {}
        for pos_data in positions:
            if not isinstance(pos_data, dict):
                raise TypeError("position must be an object")
            pos_data = pos_data.copy()
            if "token_size" not in pos_data:
                entry_price = pos_data.get("entry_price", 0.0)
                size_usd = pos_data.get("size_usd", 0.0)
                pos_data["token_size"] = size_usd / entry_price if entry_price > 0 else 0.0
            pos_data.setdefault("last_bid", 0.0)
            pos_data.setdefault("last_ask", 0.0)
            pos = Position(**pos_data)
            if (
                pos.outcome not in ("YES", "NO")
                or (pos.outcome == "NO" and not pos.no_token_id)
                or not pos.market_id
                or pos.market_id in loaded
                or not (0 < pos.entry_price < 1)
                or not math.isfinite(pos.entry_price)
                or not math.isfinite(pos.token_size)
                or pos.token_size <= 0
                or not math.isfinite(pos.size_usd)
                or pos.size_usd <= 0
                or (pos.entry_fee_usd is not None
                    and (not math.isfinite(pos.entry_fee_usd) or pos.entry_fee_usd < 0))
            ):
                raise ValueError(f"invalid position {pos.market_id!r}")
            expiry = datetime.fromisoformat(pos.expiry_iso)
            if expiry.tzinfo is None:
                raise ValueError(f"position {pos.market_id!r} expiry must include a timezone")
            if pos.last_yes_price <= 0:
                pos.last_yes_price = pos.entry_price
            if not pos.last_yes_price_at:
                pos.last_yes_price_at = pos.opened_at
            loaded[pos.market_id] = pos

        self.current_nav = float(nav)
        self.total_pnl = float(total_pnl)
        self._positions = loaded
        self._recently_closed = dict(recently_closed)
        self.redemption_events = dict(data.get("redemption_events", {}))
        self.accounting_events = dict(data.get("accounting_events", {}))

    def _save(self) -> None:
        if not self.persist:
            return
        if self._in_atomic:
            self._atomic_dirty = True
            return
        now = datetime.now(UTC)
        self._recently_closed = {
            market_id: closed_at
            for market_id, closed_at in self._recently_closed.items()
            if now - datetime.fromisoformat(closed_at) < _RECENTLY_CLOSED_RETENTION
        }
        try:
            self.positions_file.parent.mkdir(parents=True, exist_ok=True)
            data = {
                "nav": self.current_nav,
                "total_pnl": self.total_pnl,
                "updated_at": now.isoformat(),
                "positions": [asdict(p) for p in self._positions.values()],
                "recently_closed": self._recently_closed,
                "redemption_events": self.redemption_events,
                "accounting_events": self.accounting_events,
            }
            tmp_file = self.positions_file.with_name(
                f".{self.positions_file.name}.{os.getpid()}.tmp"
            )
            with tmp_file.open("w") as f:
                f.write(json.dumps(data, indent=2))
                f.write("\n")
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp_file, self.positions_file)
            from .state_lock import fsync_directory
            fsync_directory(self.positions_file.parent)
            self._quotes_unsaved = False
        except OSError as exc:
            raise StatePersistenceError("position state was not persisted; halt trading") from exc


def make_position(
    market_id: str,
    question: str,
    asset: str,
    strike: float,
    expiry: datetime,
    option_type: str,
    yes_token_id: str,
    yes_price: float,
    size_usd: float,
    model_prob: float,
    token_size: float = 0.0,
    condition_id: str = "",
    outcome: str = "YES",
    no_token_id: str = "",
    upper_strike: float | None = None,
) -> Position:
    """Factory helper to build a Position from trade decision data."""
    opened_at = datetime.now(UTC).isoformat()
    return Position(
        market_id=market_id,
        question=question,
        asset=asset,
        strike=strike,
        expiry_iso=expiry.isoformat(),
        option_type=option_type,
        yes_token_id=yes_token_id,
        entry_price=yes_price,
        size_usd=size_usd,
        token_size=token_size if token_size > 0 else size_usd / yes_price if yes_price > 0 else 0.0,
        model_prob_at_entry=model_prob,
        edge_at_entry=model_prob - yes_price,
        opened_at=opened_at,
        last_yes_price=yes_price,
        last_yes_price_at=opened_at,
        condition_id=condition_id,
        outcome=outcome,
        no_token_id=no_token_id,
        upper_strike=upper_strike,
    )
