"""CLOB execution and bid/ask-aware fill modeling for TurtleQuant."""

from __future__ import annotations

import json
import logging
import math
import os
import time
from dataclasses import asdict, dataclass, field
from decimal import ROUND_DOWN, Decimal, InvalidOperation
from datetime import UTC, datetime
from enum import Enum
from typing import Any

logger = logging.getLogger(__name__)

POLYMARKET_CLOB_HOST = "https://clob.polymarket.com"
_BOOK_RETRIES = 2
_BOOK_RETRY_BACKOFF_SECS = 0.5
_BOOK_WARNING_COOLDOWN_SECS = 5 * 60
# Every mode refuses to fill on a fallback book: its 1,000,000 shares at
# Gamma's top of book is depth nobody is offering. Paper and shadow reject it
# exactly as live does before posting, so their fills are ones live could get.
_NO_REAL_BOOK = "orders require a real CLOB book"
_AMOUNT_SCALE = Decimal("1000000")
# A fill may round up a cent or so past the request; much more is a units error.
_FILL_OVERSHOOT = 1.02
_FILL_OVERSHOOT_SLACK = 0.01
_BPS = Decimal("10000")
_MARKET_INFO_TTL_SECS = 60 * 60
# Which order field carries the outcome token, by the market's CLOB version
# (``"v"`` in its market info). A v2 market's outcomes settle on Exchange V3,
# and the SDK signs for V3 only when the order names a position_id; signed
# for the v1/v2 exchanges instead, the order is rejected as "invalid POLY_1271
# signature" (market 7561663, 2026-12-03). Any other version is not signed.
_ORDER_ASSET_FIELD = {"v1": "token_id", "v2": "position_id"}
# HTTP statuses on which the CLOB refused an order without matching it. A
# rejection is final: nothing can fill later, so its intent is closed rather
# than left outstanding. 408/409 and 5xx stay ambiguous, as does an error
# with no status (the SDK raises one for a dropped connection or timeout).
_REJECTED_HTTP_STATUSES = frozenset({400, 401, 403, 404, 422, 429})
REJECTED = "rejected"


@dataclass(frozen=True)
class FeeSchedule:
    """Polymarket taker fee: ``shares * rate * (p * (1 - p)) ** exponent``.

    Mirrors the CLOB ``fd`` block (``r``, ``e``) and Gamma's ``feeSchedule``
    (``rate``, ``exponent``); ``exponent`` is a power, not a decimal scale.
    """

    rate: float
    exponent: float = 1.0

    def fee(self, shares: float, price: float) -> float:
        return taker_fee(shares, price, self.rate, self.exponent)


# Live crypto price markets report fd={"r": 0.07, "e": 1} (verified 2026-09-24).
DEFAULT_CRYPTO_FEE = FeeSchedule(rate=0.07, exponent=1.0)


def _polymarket_env(*, legacy_aliases: bool = False) -> tuple[str, str, str, str, int, str]:
    """Return (private_key, api_key, api_secret, api_passphrase, signature_type, funder).

    Live trading reads only the POLYMARKET_* names: helios's shared .env also
    holds another bot's PRIVATE_KEY / CLOB_API_* / FUNDER_ADDRESS, and falling
    back to them would sign with that bot's wallet. Read-only helpers may opt
    in to those aliases with ``legacy_aliases=True``.
    """

    def read(name: str, alias: str, default: str = "") -> str:
        return os.getenv(name) or (os.getenv(alias, default) if legacy_aliases else default)

    private_key = read("POLYMARKET_PRIVATE_KEY", "PRIVATE_KEY")
    api_key = read("POLYMARKET_API_KEY", "CLOB_API_KEY")
    api_secret = read("POLYMARKET_API_SECRET", "CLOB_API_SECRET")
    api_passphrase = read("POLYMARKET_API_PASSPHRASE", "CLOB_API_PASSPHRASE")
    signature_type = int(read("POLYMARKET_SIGNATURE_TYPE", "SIGNATURE_TYPE", "0") or "0")
    funder = read("POLYMARKET_FUNDER", "FUNDER_ADDRESS") if signature_type else ""
    return private_key, api_key, api_secret, api_passphrase, signature_type, funder


class OrderSide(str, Enum):
    BUY = "BUY"
    SELL = "SELL"


@dataclass(frozen=True)
class BookLevel:
    price: float
    size: float


@dataclass(frozen=True)
class OrderBook:
    token_id: str
    bids: list[BookLevel] = field(default_factory=list)
    asks: list[BookLevel] = field(default_factory=list)
    observed_at: str = field(default_factory=lambda: datetime.now(UTC).isoformat())
    source: str = "clob"
    # The exchange's smallest order, in shares (0 = unknown). Polymarket's
    # crypto price markets report 5.
    min_order_size: float = 0.0
    # Price tick as the CLOB reports it ("0.01", "0.001"; "" = unknown).
    tick_size: str = ""

    @property
    def best_bid(self) -> float:
        return self.bids[0].price if self.bids else 0.0

    @property
    def best_ask(self) -> float:
        return self.asks[0].price if self.asks else 0.0

    @property
    def mid(self) -> float:
        if self.best_bid > 0 and self.best_ask > 0:
            return (self.best_bid + self.best_ask) / 2.0
        return self.best_bid or self.best_ask

    @property
    def spread(self) -> float:
        if self.best_bid <= 0 or self.best_ask <= 0:
            return 0.0
        return max(0.0, self.best_ask - self.best_bid)

    def to_dict(self) -> dict[str, Any]:
        return {
            "token_id": self.token_id,
            "bid": self.best_bid,
            "ask": self.best_ask,
            "mid": self.mid,
            "spread": self.spread,
            "observed_at": self.observed_at,
            "source": self.source,
            "bid_depth": [asdict(level) for level in self.bids[:10]],
            "ask_depth": [asdict(level) for level in self.asks[:10]],
        }


@dataclass(frozen=True)
class FillEstimate:
    side: OrderSide
    requested_usd: float = 0.0
    requested_shares: float = 0.0
    filled_usd: float = 0.0
    filled_shares: float = 0.0
    avg_price: float = 0.0
    complete: bool = False
    levels_used: int = 0

    @property
    def unfilled_usd(self) -> float:
        return max(0.0, self.requested_usd - self.filled_usd)

    @property
    def unfilled_shares(self) -> float:
        return max(0.0, self.requested_shares - self.filled_shares)


@dataclass(frozen=True)
class ExecutionResult:
    side: OrderSide
    token_id: str
    requested_usd: float = 0.0
    requested_shares: float = 0.0
    filled_usd: float = 0.0
    filled_shares: float = 0.0
    avg_price: float = 0.0
    fee_usd: float | None = None
    complete: bool = False
    success: bool = False
    status: str = "not_sent"
    order_id: str = ""
    error: str = ""
    quote: dict[str, Any] = field(default_factory=dict)
    raw: dict[str, Any] = field(default_factory=dict)
    # True once an order reached (or may have reached) the broker. Pre-send
    # rejections and simulated fills with no depth are liquidity outcomes,
    # not broker failures, and must not trip the circuit breaker.
    sent: bool = False

    @property
    def broker_failure(self) -> bool:
        return self.sent and not self.success

    @property
    def rejected(self) -> bool:
        """The broker refused the order outright: nothing filled, and nothing can fill later."""
        return self.status == REJECTED

    def to_history(self) -> dict[str, Any]:
        return {
            "side": self.side.value,
            "token_id": self.token_id,
            "requested_usd": self.requested_usd,
            "requested_shares": self.requested_shares,
            "filled_usd": self.filled_usd,
            "filled_shares": self.filled_shares,
            "avg_fill_price": self.avg_price,
            "fee_usd": self.fee_usd,
            "complete": self.complete,
            "success": self.success,
            "status": self.status,
            "order_id": self.order_id,
            "error": self.error,
            "quote": self.quote,
            "raw": self.raw,
            "sent": self.sent,
        }


def order_limit(price: float, tick_size: str) -> float:
    """The worst price a market order actually carries once the SDK signs it.

    py_clob_client_v2 rounds a market order's price down to its tick's
    decimals, on both sides. Simulated fills use the same rounded limit so
    paper and shadow stop where a live fill-and-kill order would.
    """
    try:
        from py_clob_client_v2.order_builder.builder import ROUNDING_CONFIG
        from py_clob_client_v2.order_builder.helpers import round_down
    except ImportError:
        return price
    config = ROUNDING_CONFIG.get(tick_size)
    return round_down(price, config.price) if config is not None else price


def estimate_buy_fill(book: OrderBook, amount_usd: float, limit_price: float | None = None) -> FillEstimate:
    """Walk the asks for ``amount_usd``, taking no level above ``limit_price``."""
    remaining = max(0.0, amount_usd)
    filled_usd = 0.0
    shares = 0.0
    levels_used = 0
    asks = (
        lvl for lvl in book.asks
        if lvl.price > 0 and lvl.size > 0 and (limit_price is None or lvl.price <= limit_price + 1e-12)
    )
    for level in sorted(asks, key=lambda lvl: lvl.price):
        if remaining <= 1e-9:
            break
        level_capacity_usd = level.price * level.size
        take_usd = min(remaining, level_capacity_usd)
        filled_usd += take_usd
        shares += take_usd / level.price
        remaining -= take_usd
        levels_used += 1
    avg_price = filled_usd / shares if shares > 0 else 0.0
    return FillEstimate(
        side=OrderSide.BUY,
        requested_usd=amount_usd,
        filled_usd=filled_usd,
        filled_shares=shares,
        avg_price=avg_price,
        complete=remaining <= 1e-6,
        levels_used=levels_used,
    )


def estimate_sell_fill(book: OrderBook, shares: float, limit_price: float | None = None) -> FillEstimate:
    """Walk the bids for ``shares``, taking no level below ``limit_price``."""
    remaining = max(0.0, shares)
    filled_usd = 0.0
    filled_shares = 0.0
    levels_used = 0
    bids = (
        lvl for lvl in book.bids
        if lvl.price > 0 and lvl.size > 0 and (limit_price is None or lvl.price >= limit_price - 1e-12)
    )
    for level in sorted(bids, key=lambda lvl: lvl.price, reverse=True):
        if remaining <= 1e-9:
            break
        take_shares = min(remaining, level.size)
        filled_shares += take_shares
        filled_usd += take_shares * level.price
        remaining -= take_shares
        levels_used += 1
    avg_price = filled_usd / filled_shares if filled_shares > 0 else 0.0
    return FillEstimate(
        side=OrderSide.SELL,
        requested_shares=shares,
        filled_usd=filled_usd,
        filled_shares=filled_shares,
        avg_price=avg_price,
        complete=remaining <= 1e-6,
        levels_used=levels_used,
    )


def synthetic_book(token_id: str, bid: float, ask: float, source: str = "synthetic") -> OrderBook:
    bid = max(0.0, float(bid or 0.0))
    ask = max(0.0, float(ask or 0.0))
    return OrderBook(
        token_id=token_id,
        bids=[BookLevel(bid, 1_000_000.0)] if bid > 0 else [],
        asks=[BookLevel(ask, 1_000_000.0)] if ask > 0 else [],
        source=source,
    )


class ExecutionClient:
    """Paper, shadow, or live CLOB execution facade."""

    def __init__(
        self,
        *,
        mode: str = "paper",
        clob_client: Any | None = None,
        host: str = POLYMARKET_CLOB_HOST,
        chain_id: int = 137,
        allow_live: bool = False,
    ) -> None:
        self.mode = mode
        self.host = host
        self.chain_id = chain_id
        self.allow_live = allow_live
        self._client = clob_client if clob_client is not None else self._build_clob_client()
        self._last_book_warning_at: dict[str, float] = {}
        self._fee_cache: dict[str, tuple[FeeSchedule, float]] = {}
        self._market_info_cache: dict[str, tuple[Any, float]] = {}

    @classmethod
    def from_env(cls, *, mode: str, allow_live: bool = False) -> "ExecutionClient":
        return cls(
            mode=mode,
            host=os.getenv("POLYMARKET_CLOB_HOST", POLYMARKET_CLOB_HOST),
            chain_id=int(os.getenv("POLYMARKET_CHAIN_ID", "137")),
            allow_live=allow_live,
        )

    def get_order_book(self, token_id: str, fallback_bid: float = 0.0, fallback_ask: float = 0.0) -> OrderBook:
        if self._client is not None:
            last_exc: Exception | None = None
            for attempt in range(_BOOK_RETRIES + 1):
                try:
                    raw = self._client.get_order_book(token_id)
                    book = _parse_clob_book(token_id, raw)
                    if book.best_bid > 0 or book.best_ask > 0:
                        return book
                except Exception as exc:
                    last_exc = exc
                    # 404 "No orderbook exists" is permanent (closed or resolved
                    # market); retrying only delays the loop.
                    if attempt >= _BOOK_RETRIES or getattr(exc, "status_code", None) == 404:
                        break
                    time.sleep(_BOOK_RETRY_BACKOFF_SECS * (attempt + 1))
            if last_exc is not None:
                self._log_book_warning(token_id, "CLOB order book fetch failed for %s: %s", token_id[:16], last_exc)
        return synthetic_book(token_id, fallback_bid, fallback_ask)

    def get_market_fee(self, condition_id: str, token_id: str = "") -> FeeSchedule | None:
        """Return the market's taker fee schedule, or None if unknown.

        Prefer ``get_clob_market_info``/``getClobMarketInfo``: its ``fd`` block
        ``{"r": rate, "e": exponent}`` is what the SDK itself uses to charge
        fees (``rate * (p*(1-p))**exponent``). Live crypto markets report
        ``{"r": 0.07, "e": 1}`` — the same values as Gamma's ``feeSchedule``.
        ``get_fee_rate_bps``/``get_fee_rate`` return ``base_fee`` (1000 on
        those same markets, i.e. 0.10), which overstates the taker rate, so
        they are only a last-resort fallback for SDKs without market info.
        Unknown fees must be handled by the caller, not silently zeroed.
        """
        if self._client is None:
            return None
        cache_key = condition_id or token_id
        cached = self._fee_cache.get(cache_key)
        if cached is not None and time.time() - cached[1] < _MARKET_INFO_TTL_SECS:
            return cached[0]
        schedule = _fee_schedule(self.market_info(condition_id))
        identifier = token_id or condition_id
        for method_name in ("get_fee_rate_bps", "get_fee_rate"):
            method = getattr(self._client, method_name, None)
            if schedule is not None or not identifier or not callable(method):
                continue
            try:
                schedule = _fee_schedule(method(identifier))
            except Exception as exc:
                logger.warning("CLOB fee lookup failed for %s via %s: %s", cache_key[:16], method_name, exc)
        if schedule is not None:
            self._fee_cache[cache_key] = (schedule, time.time())
        return schedule

    def market_info(self, condition_id: str) -> Any | None:
        """The CLOB's market info (fee ``fd``, version ``v``), cached; None if unavailable."""
        if self._client is None or not condition_id:
            return None
        cached = self._market_info_cache.get(condition_id)
        if cached is not None and time.time() - cached[1] < _MARKET_INFO_TTL_SECS:
            return cached[0]
        for method_name in ("get_clob_market_info", "getClobMarketInfo"):
            method = getattr(self._client, method_name, None)
            if not callable(method):
                continue
            try:
                raw = method(condition_id)
            except Exception as exc:
                logger.warning("CLOB market info lookup failed for %s via %s: %s", condition_id[:16], method_name, exc)
                continue
            if raw:
                self._market_info_cache[condition_id] = (raw, time.time())
                return raw
        return None

    def market_version(self, condition_id: str) -> str | None:
        """The market's CLOB version (``"v1"`` or ``"v2"`` so far); None when unknown.

        v2 markets, first listed 2026-12-03, trade on Exchange V3. Order
        signing routes on this; anything else that differs between the two
        (approvals, redemption) can gate on it too.
        """
        version = _dict_get(self.market_info(condition_id), "v")
        return str(version) if version else None

    def collateral_balance(self) -> float | None:
        """Spendable pUSD on the CLOB in live mode; None when not live or unknown.

        The bot's NAV is bookkeeping: claims awaiting redemption count in it
        but cannot pay for an order. Callers must treat None as "do not buy".
        """
        if self.mode != "live" or self._client is None:
            return None
        try:
            from py_clob_client_v2.clob_types import AssetType, BalanceAllowanceParams
            raw = self._client.get_balance_allowance(BalanceAllowanceParams(asset_type=AssetType.COLLATERAL))
            balance = float(Decimal(str(_dict_get(raw, "balance"))) / _AMOUNT_SCALE)
        except Exception as exc:
            logger.warning("CLOB collateral balance lookup failed: %s", exc)
            return None
        return balance if math.isfinite(balance) and balance >= 0 else None

    def get_order(self, order_id: str) -> Any:
        if self._client is None:
            raise RuntimeError("CLOB client is unavailable")
        return self._client.get_order(order_id)

    def get_trades(self, token_id: str) -> Any:
        """Expose trade history for operator investigation; recovery remains order-evidence only."""
        if self._client is None:
            raise RuntimeError("CLOB client is unavailable")
        try:
            from py_clob_client_v2 import TradeParams
            return self._client.get_trades(TradeParams(asset_id=token_id))
        except ImportError:
            return self._client.get_trades(token_id)

    def _log_book_warning(self, token_id: str, msg: str, *args: object) -> None:
        now = time.time()
        last = self._last_book_warning_at.get(token_id, 0.0)
        if now - last >= _BOOK_WARNING_COOLDOWN_SECS:
            logger.warning(msg, *args)
            self._last_book_warning_at[token_id] = now
        else:
            logger.debug(msg, *args)

    def buy(
        self, token_id: str, amount_usd: float, book: OrderBook, *,
        max_price: float | None = None, fee: FeeSchedule | None = None, condition_id: str = "",
    ) -> ExecutionResult:
        # Every mode fills only up to the limit the live order carries.
        limit = None if max_price is None else order_limit(max_price, book.tick_size)
        estimate = estimate_buy_fill(book, amount_usd, limit)
        if self.mode != "live":
            if book.source != "clob":
                return _failed_result(token_id, estimate, book, _NO_REAL_BOOK)
            return _paper_result(token_id, estimate, "shadow" if self.mode == "shadow" else "paper", book, fee)
        return self._post_market_order(
            token_id, OrderSide.BUY, amount_usd=amount_usd, shares=0.0,
            estimate=estimate, book=book, limit_price=max_price, condition_id=condition_id, fee=fee,
        )

    def sell(
        self, token_id: str, shares: float, book: OrderBook, *,
        min_price: float | None = None, fee: FeeSchedule | None = None, condition_id: str = "",
    ) -> ExecutionResult:
        # Without a floor, live sells at no worse than the sweep's average
        # price; every mode fills only up to that limit.
        limit = min_price or estimate_sell_fill(book, shares).avg_price
        estimate = estimate_sell_fill(book, shares, order_limit(limit, book.tick_size) if limit > 0 else None)
        if self.mode != "live":
            if book.source != "clob":
                return _failed_result(token_id, estimate, book, _NO_REAL_BOOK)
            return _paper_result(token_id, estimate, "shadow" if self.mode == "shadow" else "paper", book, fee)
        return self._post_market_order(
            token_id, OrderSide.SELL, amount_usd=0.0, shares=shares,
            estimate=estimate, book=book, limit_price=limit,
            condition_id=condition_id, fee=fee,
        )

    def _build_clob_client(self) -> Any | None:
        try:
            from py_clob_client_v2 import ApiCreds, ClobClient
        except ImportError:
            return None

        # Books, market info and fee rates are public. Only live orders need the
        # wallet, so paper/shadow never read the key or derive API credentials.
        if self.mode != "live":
            return ClobClient(host=self.host, chain_id=self.chain_id)

        private_key, api_key, api_secret, api_passphrase, signature_type, funder = _polymarket_env()
        if not private_key:
            raise RuntimeError("POLYMARKET_PRIVATE_KEY is required for live CLOB execution")

        kwargs: dict[str, Any] = {
            "host": self.host,
            "chain_id": self.chain_id,
            "key": private_key,
        }
        if signature_type:
            kwargs["signature_type"] = signature_type
        if funder:
            kwargs["funder"] = funder
        # Signature types 1-3 sign for a wallet other than the EOA. Without its
        # address the client would quote and sign for the EOA instead.
        if signature_type and not funder:
            raise RuntimeError(
                "POLYMARKET_FUNDER (the wallet address) is required when "
                f"POLYMARKET_SIGNATURE_TYPE={signature_type}"
            )

        if api_key and api_secret and api_passphrase:
            kwargs["creds"] = ApiCreds(
                api_key=api_key, api_secret=api_secret, api_passphrase=api_passphrase
            )
            return ClobClient(**kwargs)

        client = ClobClient(**kwargs)
        # Derive first so restarts do not trigger a noisy POST /auth/api-key 400
        # error log from py_clob_client_v2 when credentials already exist.
        try:
            creds = client.derive_api_key()
            logger.info("Derived CLOB API credentials from private key")
        except Exception as exc:
            if getattr(exc, "status_code", None) not in (400, 404):
                raise
            logger.info("CLOB API credentials not derived (status=%s); creating", exc.status_code)
            creds = client.create_api_key()
            logger.info("Created CLOB API credentials from private key")
        client.set_api_creds(creds)
        return client

    def _sign_and_post(self, order_args: Any, order_type: Any) -> Any:
        """``create_and_post_market_order``, with failures before the post told apart.

        Building the order reads the tick size and market info and signs it;
        an invalid price or a failed read raises there, before anything is
        sent, and is raised here as ``_OrderNotSent``. Like the SDK, an order
        the exchange refuses for a stale version is rebuilt and posted once more.
        """
        for attempt in range(2):
            try:
                order = self._client.create_market_order(order_args)
            except Exception as exc:
                raise _OrderNotSent(str(exc)) from exc
            raw = self._client.post_order(order, order_type)
            if attempt or not _version_mismatch(raw):
                break
        return raw

    def _post_market_order(
        self,
        token_id: str,
        side: OrderSide,
        *,
        amount_usd: float,
        shares: float,
        estimate: FillEstimate,
        book: OrderBook,
        limit_price: float | None,
        condition_id: str,
        fee: FeeSchedule | None = None,
    ) -> ExecutionResult:
        if not self.allow_live:
            return _failed_result(token_id, estimate, book, "live execution requires --i-accept-live-risk")
        if self._client is None:
            return _failed_result(token_id, estimate, book, "py_clob_client_v2 is not installed or configured")
        if book.source != "clob":
            return _failed_result(token_id, estimate, book, _NO_REAL_BOOK)
        if estimate.filled_shares <= 0 or estimate.avg_price <= 0:
            return _failed_result(token_id, estimate, book, "no executable depth")
        if limit_price is None or not 0.0 < limit_price < 1.0:
            return _failed_result(token_id, estimate, book, "live order requires a valid worst-price limit")
        version = self.market_version(condition_id)
        asset_field = _ORDER_ASSET_FIELD.get(version or "")
        if asset_field is None:
            return _failed_result(token_id, estimate, book, f"unknown CLOB market version {version!r}")
        # Normal successful orders must carry the same market fee information
        # as recovered orders. Never let a new live fill fall back to the old
        # global crypto rate when its market's schedule is known.
        fee = self.get_market_fee(condition_id, token_id) or fee
        if fee is None:
            return _failed_result(token_id, estimate, book, "live market fee schedule is unavailable")

        try:
            from py_clob_client_v2 import MarketOrderArgs, OrderType, Side
        except ImportError as exc:
            return _failed_result(token_id, estimate, book, str(exc))

        clob_side = Side.BUY if side == OrderSide.BUY else Side.SELL
        amount = amount_usd if side == OrderSide.BUY else shares
        order_args = MarketOrderArgs(
            **{asset_field: token_id},
            amount=amount,
            side=clob_side,
            price=limit_price,
            order_type=OrderType.FAK,
        )
        try:
            raw = self._sign_and_post(order_args, OrderType.FAK)
        except _OrderNotSent as exc:
            # Nothing reached the exchange, so nothing can fill: a pre-send
            # failure, not an ambiguous order that halts entries.
            return _failed_result(token_id, estimate, book, f"order not sent: {exc}")
        except Exception as exc:
            if getattr(exc, "status_code", None) in _REJECTED_HTTP_STATUSES:
                return _failed_result(token_id, estimate, book, str(exc), status=REJECTED, sent=True)
            # The request may have reached the exchange before failing.
            return _failed_result(token_id, estimate, book, str(exc), status="pending_reconciliation", sent=True)

        try:
            parsed = _parse_order_response(raw, side, amount_usd, shares)
        except RuntimeError as exc:
            return _failed_result(
                token_id, estimate, book, str(exc), status="pending_reconciliation", raw=raw, sent=True
            )
        return ExecutionResult(
            side=side,
            token_id=token_id,
            requested_usd=amount_usd,
            requested_shares=shares,
            filled_usd=parsed.filled_usd,
            filled_shares=parsed.filled_shares,
            avg_price=parsed.avg_price,
            fee_usd=float(Decimal(str(fee.fee(parsed.filled_shares, parsed.avg_price))).quantize(Decimal("0.00001"), rounding=ROUND_DOWN)),
            complete=parsed.complete,
            success=parsed.filled_shares > 0,
            status=str(_dict_get(raw, "status", "posted")),
            order_id=str(_dict_get(raw, "orderID", _dict_get(raw, "order_id", ""))),
            quote=book.to_dict(),
            raw=raw if isinstance(raw, dict) else {"response": str(raw)},
            sent=True,
        )


class _OrderNotSent(RuntimeError):
    """Building or signing an order failed before anything was posted."""


def _version_mismatch(raw: Any) -> bool:
    """The exchange refused the order as signed for a stale exchange version.

    The same test py_clob_client_v2 applies after posting (its
    ``ORDER_VERSION_MISMATCH_ERROR``); the SDK then refreshes its version.
    """
    error = raw.get("error") if isinstance(raw, dict) else None
    if not error:
        return False
    message = error if isinstance(error, str) else json.dumps(error, separators=(",", ":"))
    return "order_version_mismatch" in message


def _paper_result(
    token_id: str, estimate: FillEstimate, status: str, book: OrderBook, fee: FeeSchedule | None
) -> ExecutionResult:
    return ExecutionResult(
        side=estimate.side,
        token_id=token_id,
        requested_usd=estimate.requested_usd,
        requested_shares=estimate.requested_shares,
        filled_usd=estimate.filled_usd,
        filled_shares=estimate.filled_shares,
        avg_price=estimate.avg_price,
        fee_usd=fee.fee(estimate.filled_shares, estimate.avg_price) if fee is not None else 0.0,
        complete=estimate.complete,
        success=estimate.filled_shares > 0,
        status=status,
        quote=book.to_dict(),
    )


def _failed_result(
    token_id: str, estimate: FillEstimate, book: OrderBook, error: str, *,
    status: str = "failed", raw: Any = None, sent: bool = False,
) -> ExecutionResult:
    return ExecutionResult(
        side=estimate.side,
        token_id=token_id,
        requested_usd=estimate.requested_usd,
        requested_shares=estimate.requested_shares,
        filled_usd=0.0,
        filled_shares=0.0,
        avg_price=0.0,
        complete=False,
        success=False,
        status=status,
        error=error,
        quote=book.to_dict(),
        raw=raw if isinstance(raw, dict) else {},
        sent=sent,
    )


def _parse_clob_book(token_id: str, raw: Any) -> OrderBook:
    bids = _parse_levels(_dict_get(raw, "bids", []), reverse=True)
    asks = _parse_levels(_dict_get(raw, "asks", []), reverse=False)
    try:
        min_order_size = float(_dict_get(raw, "min_order_size", 0) or 0)
    except (TypeError, ValueError):
        min_order_size = 0.0
    if not math.isfinite(min_order_size) or min_order_size < 0:
        min_order_size = 0.0
    tick_size = str(_dict_get(raw, "tick_size", "") or "")
    return OrderBook(
        token_id=token_id, bids=bids, asks=asks, source="clob", min_order_size=min_order_size, tick_size=tick_size
    )


def _parse_levels(raw_levels: Any, *, reverse: bool) -> list[BookLevel]:
    levels: list[BookLevel] = []
    for raw in raw_levels or []:
        price = _dict_get(raw, "price", None)
        size = _dict_get(raw, "size", _dict_get(raw, "amount", None))
        try:
            level = BookLevel(price=float(price), size=float(size))
        except (TypeError, ValueError):
            continue
        if level.price > 0 and level.size > 0:
            levels.append(level)
    return sorted(levels, key=lambda level: level.price, reverse=reverse)


def _parse_order_response(
    raw: Any,
    side: OrderSide,
    requested_usd: float,
    requested_shares: float,
) -> FillEstimate:
    if _dict_get(raw, "success") is not True or str(_dict_get(raw, "status", "")).lower() != "matched":
        raise RuntimeError(_dict_get(raw, "errorMsg", "") or f"unconfirmed status={_dict_get(raw, 'status', None)}")
    making = _fill_amount(_dict_get(raw, "makingAmount", _dict_get(raw, "making_amount", None)))
    taking = _fill_amount(_dict_get(raw, "takingAmount", _dict_get(raw, "taking_amount", None)))
    if taking <= 0 or making <= 0:
        raise RuntimeError("matched order response has no positive fill amounts")
    # What we give up can never exceed what we asked to spend. A larger number
    # means the amounts are not in the units we parse them as, and booking them
    # would misstate the position, so leave the order for reconciliation.
    requested_giving = requested_usd if side == OrderSide.BUY else requested_shares
    if making > requested_giving * _FILL_OVERSHOOT + _FILL_OVERSHOOT_SLACK:
        raise RuntimeError(
            f"matched order reports giving {making} against a request of {requested_giving}; "
            "amount units are unexpected"
        )
    if side == OrderSide.BUY:
        filled_usd = min(requested_usd, making)
        filled_shares = taking
    else:
        filled_shares = min(requested_shares, making)
        filled_usd = taking
    avg_price = filled_usd / filled_shares if filled_shares > 0 else 0.0
    if not 0 < avg_price <= 1:
        raise RuntimeError("matched order reports an invalid outcome-token price")
    return FillEstimate(
        side=side,
        requested_usd=requested_usd,
        requested_shares=requested_shares,
        filled_usd=filled_usd,
        filled_shares=filled_shares,
        avg_price=avg_price,
        complete=(filled_usd >= requested_usd - 1e-6 if side == OrderSide.BUY else filled_shares >= requested_shares - 1e-6),
    )


def confirmed_fill(raw: Any, side: OrderSide, requested: float) -> FillEstimate:
    """Parse a terminal broker lookup; estimates are deliberately never accepted."""
    status = str(_dict_get(raw, "status", "")).lower()
    if status != "matched":
        raise RuntimeError(_dict_get(raw, "errorMsg", "") or f"unconfirmed status={status or None}")
    normalized = dict(raw) if isinstance(raw, dict) else raw
    if isinstance(normalized, dict):
        normalized.setdefault("success", True)
    return _parse_order_response(
        normalized, side, requested if side == OrderSide.BUY else 0.0, requested if side == OrderSide.SELL else 0.0
    )


def _dict_get(obj: Any, key: str, default: Any = None) -> Any:
    if isinstance(obj, dict):
        return obj.get(key, default)
    return getattr(obj, key, default)


def _fill_amount(value: Any) -> float:
    """A matched order's making/taking amount. The CLOB sends plain decimals
    ("5.579999" dollars, "7.246752" shares), verified on the first live fills of
    2026-11-23. Balance reads are the ones in 6-decimal base units."""
    try:
        amount = float(Decimal(str(value)))
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise RuntimeError("invalid fill amount") from exc
    if not math.isfinite(amount):
        raise RuntimeError("invalid fill amount")
    return amount


def taker_fee(shares: float, price: float, fee_rate: float, exponent: float = 1.0) -> float:
    """Return the CLOB taker fee in USDC: ``shares * rate * (p*(1-p))**exponent``."""
    if not all(math.isfinite(value) for value in (shares, price, fee_rate, exponent)):
        raise ValueError("fee inputs must be finite")
    if shares < 0 or fee_rate < 0 or exponent < 0 or not 0 <= price <= 1:
        raise ValueError("invalid fee inputs")
    return shares * fee_rate * (price * (1.0 - price)) ** exponent


def _fee_schedule(raw: Any) -> FeeSchedule | None:
    """Normalize SDK fee data to a FeeSchedule.

    The ``fd`` block is ``{"r": rate, "e": exponent}``; a missing exponent
    defaults to 0 exactly as the SDK does when it computes fees. Legacy scalar
    shapes are basis points with the usual ``p*(1-p)`` curve.
    """
    fee_data = _dict_get(raw, "fd", None)
    if fee_data is not None:
        try:
            rate = float(Decimal(str(_dict_get(fee_data, "r"))))
            exponent = float(Decimal(str(_dict_get(fee_data, "e", 0))))
        except (InvalidOperation, TypeError, ValueError):
            return None
        if not (math.isfinite(rate) and math.isfinite(exponent)) or not 0 <= rate <= 1 or exponent < 0:
            return None
        return FeeSchedule(rate=rate, exponent=exponent)
    if isinstance(raw, (int, float, Decimal, str)):
        value = raw
        is_bps = True
    else:
        value = _dict_get(raw, "base_fee", _dict_get(raw, "fee_rate_bps", None))
        is_bps = value is not None
        if value is None:
            value = _dict_get(raw, "feeRate", _dict_get(raw, "fee_rate", None))
    try:
        rate = Decimal(str(value))
        if is_bps or rate > 1:
            rate /= _BPS
        result = float(rate)
    except (InvalidOperation, TypeError, ValueError):
        return None
    return FeeSchedule(rate=result) if 0 <= result <= 1 else None
