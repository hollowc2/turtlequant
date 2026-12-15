"""Market scanner — Gamma API discovery + liquidity/spread/time filters.

Discovery reads Gamma ``/events`` tagged "Crypto Prices" (tag 1312), minus the
"Up or Down" events (tag 102127), and flattens each event's open markets.
That is every daily/weekly/monthly/yearly price-threshold series ("above X
on <date>", "reach/dip to X in <month>", "... by December 31") in two
requests. ``/markets?tag_slug=crypto`` is silently ignored by Gamma (it
returned the top markets site-wide), and ``/markets?tag_id=1312`` is
dominated by thousands of up/down markets past Gamma's ~2000 offset cap.
Verified live 2026-09-24.
"""

from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

import requests

from turtlequant.http import REQUEST_TIMEOUT, retrying_session
from turtlequant.market_parser import _ASSET_MAP

logger = logging.getLogger(__name__)

GAMMA_API_BASE = "https://gamma-api.polymarket.com"

# Default filter thresholds (all overridable via MarketScanner constructor)
DEFAULT_MIN_LIQUIDITY = 5_000.0  # USD
# Absolute bid-ask spread in price units (0.03 = 3 cents). A relative cap
# (spread / price) rejected every cheap tail and long-dated market: 1c on a
# 5c token is "20%". The executable-edge gate already prices the spread in.
DEFAULT_MAX_SPREAD = 0.03
DEFAULT_MIN_HOURS_TO_RESOLUTION = 4.0

GAMMA_CRYPTO_PRICES_TAG_ID = 1312
GAMMA_UP_OR_DOWN_TAG_ID = 102127

# Gamma pages hold at most 100 items; ~150 crypto-price events exist at a time.
_PAGE_SIZE = 100
_MAX_PAGES = 10
_CACHE_TTL_SECS = 15 * 60
# A reprice asks Gamma for one market's resolution and then its quote; both
# read the same /markets/{id} object, so reuse it for this long.
_MARKET_REUSE_SECS = 5.0
_WARNING_COOLDOWN_SECS = 5 * 60


@dataclass
class ActiveMarket:
    """A single Polymarket market that passed all filters."""

    market_id: str
    condition_id: str
    question: str
    yes_token_id: str
    no_token_id: str
    yes_price: float  # mid of YES token (0–1)
    bid: float  # best bid on YES token
    ask: float  # best ask on YES token
    spread: float  # ask - bid
    liquidity_usd: float
    resolution_time: datetime  # UTC
    volume_24h: float = 0.0
    raw: dict = field(default_factory=dict, repr=False)

    @property
    def hours_to_resolution(self) -> float:
        now = datetime.now(UTC)
        delta = self.resolution_time - now
        return delta.total_seconds() / 3600.0


class MarketScanner:
    """Polls the Gamma API and returns filtered ActiveMarket objects."""

    def __init__(
        self,
        min_liquidity: float = DEFAULT_MIN_LIQUIDITY,
        max_spread: float = DEFAULT_MAX_SPREAD,
        min_hours_to_resolution: float = DEFAULT_MIN_HOURS_TO_RESOLUTION,
        assets: list[str] | None = None,
        session: requests.Session | None = None,
    ) -> None:
        self.min_liquidity = min_liquidity
        self.max_spread = max_spread
        self.min_hours_to_resolution = min_hours_to_resolution
        # Assets to track, e.g. ["btc", "eth"]; None = all crypto price markets
        self.assets: set[str] = {a.lower() for a in assets} if assets else set()
        self._session = session or self._make_session()
        self._markets_cache: list[dict] = []
        self._markets_cache_at = 0.0
        # When the market list last came fresh from Gamma (taken before the
        # request). Cache fallbacks keep the old value so staleness shows.
        self.markets_fetched_at: datetime | None = None
        self._price_cache: dict[str, tuple[tuple[float, float], float]] = {}
        self._market_cache: dict[str, tuple[Any, float]] = {}
        self._last_warning_at: dict[str, float] = {}
        # Per-scan funnel: markets fetched, then how many each filter rejected.
        self.last_scan_counts: dict[str, int] = {}

    @staticmethod
    def _make_session() -> requests.Session:
        s = retrying_session()
        s.headers.update(
            {"Accept": "application/json", "User-Agent": "turtlequant/0.1"}
        )
        return s

    def get_active_markets(self) -> list[ActiveMarket]:
        """Fetch and filter all active crypto price markets from Gamma API."""
        raw_markets = self._fetch_all_pages()
        result: list[ActiveMarket] = []
        counts = {"fetched": len(raw_markets)}
        for raw in raw_markets:
            market = self._parse_raw(raw)
            if market is None:
                counts["malformed"] = counts.get("malformed", 0) + 1
                continue
            rejected = self._filter_reason(market)
            if rejected:
                counts[rejected] = counts.get(rejected, 0) + 1
                continue
            result.append(market)
        self.last_scan_counts = counts
        logger.info(
            "Scanner: %d markets passed filters (fetched %d total)",
            len(result),
            len(raw_markets),
        )
        return result

    def _fetch_all_pages(self) -> list[dict]:
        """Fetch every open market of the crypto-price events (see module doc)."""
        results: list[dict] = []
        offset = 0
        page_count = 0
        started_at = datetime.now(UTC)
        while page_count < _MAX_PAGES:
            try:
                page = self._get_json(
                    f"{GAMMA_API_BASE}/events",
                    {
                        "closed": "false",
                        "tag_id": GAMMA_CRYPTO_PRICES_TAG_ID,
                        "exclude_tag_id": GAMMA_UP_OR_DOWN_TAG_ID,
                        "limit": _PAGE_SIZE,
                        "offset": offset,
                        "order": "volume24hr",
                        "ascending": "false",
                    },
                )
                if not page:
                    break
                results.extend(
                    market
                    for event in page
                    for market in (event.get("markets") or [])
                    if isinstance(market, dict) and not market.get("closed")
                )
                page_count += 1
                if len(page) < _PAGE_SIZE:
                    break
                offset += _PAGE_SIZE
                time.sleep(0.1)
            except Exception as exc:
                self._log_api_warning(
                    "markets", "Gamma API fetch failed (offset=%d): %s", offset, exc
                )
                break
        if results:
            self._markets_cache = results
            self._markets_cache_at = time.time()
            self.markets_fetched_at = started_at
        elif (
            self._markets_cache
            and time.time() - self._markets_cache_at <= _CACHE_TTL_SECS
        ):
            logger.info(
                "Gamma API unavailable; using cached market page set (%d markets)",
                len(self._markets_cache),
            )
            return list(self._markets_cache)
        return results

    def _parse_raw(self, raw: dict) -> ActiveMarket | None:
        """Convert a raw Gamma API dict to ActiveMarket, or None if missing required fields."""
        try:
            question = raw.get("question", "")
            if not question:
                return None

            # Resolution time — authoritative
            res_str = (
                raw.get("endDate")
                or raw.get("resolutionTime")
                or raw.get("end_date_iso")
            )
            if not res_str:
                return None
            resolution_time = _parse_iso(res_str)
            if resolution_time is None:
                return None

            # Tokens — Gamma may return list fields or JSON-encoded lists
            # depending on the endpoint.
            tokens = _outcome_ids(raw)
            if raw.get("version") == "v2" and tokens != _outcome_ids({**raw, "version": "v1"}):
                # Orders, books and redemption must name one id; while Gamma's
                # positionIds and clobTokenIds agree (all v2 markets so far)
                # there is no question which. If they ever diverge, skip.
                logger.warning("v2 market %s: positionIds differ from clobTokenIds; skipped", raw.get("id"))
                return None
            outcomes = _coerce_list(raw.get("outcomes"))
            yes_token_id = ""
            no_token_id = ""

            if isinstance(tokens, list) and len(tokens) >= 2:
                # Match by outcomes ordering
                if isinstance(outcomes, list) and len(outcomes) >= 2:
                    for i, outcome in enumerate(outcomes):
                        if str(outcome).lower() == "yes" and i < len(tokens):
                            yes_token_id = str(tokens[i])
                        elif str(outcome).lower() == "no" and i < len(tokens):
                            no_token_id = str(tokens[i])
                if not yes_token_id:
                    yes_token_id = str(tokens[0])
                    no_token_id = str(tokens[1]) if len(tokens) > 1 else ""

            # Price / spread
            # Gamma returns bestBid / bestAsk on the YES token. A missing side
            # stays 0.0: copying the other side (or the last trade) into it
            # invented a zero spread, a NO quote mirrored from it, and a
            # synthetic book that filled at a price nobody was offering.
            best_bid = float(raw.get("bestBid") or raw.get("best_bid") or 0.0)
            best_ask = float(raw.get("bestAsk") or raw.get("best_ask") or 0.0)
            two_sided = best_bid > 0 and best_ask > 0

            if two_sided:
                yes_price = (best_bid + best_ask) / 2.0
            else:
                yes_price = best_bid or best_ask or float(raw.get("lastTradePrice") or 0.0)
            spread = max(0.0, best_ask - best_bid) if two_sided else 1.0

            liquidity = float(
                raw.get("liquidityAmm")
                or raw.get("liquidity")
                or raw.get("volume")
                or 0.0
            )
            volume_24h = float(raw.get("volume24hr") or raw.get("volume24h") or 0.0)

            return ActiveMarket(
                market_id=str(raw.get("id", "")),
                condition_id=str(raw.get("conditionId", "")),
                question=question,
                yes_token_id=yes_token_id,
                no_token_id=no_token_id,
                yes_price=yes_price,
                bid=best_bid,
                ask=best_ask,
                spread=spread,
                liquidity_usd=liquidity,
                resolution_time=resolution_time,
                volume_24h=volume_24h,
                raw=raw,
            )
        except Exception as exc:
            logger.debug(
                "Failed to parse market: %s — %s", raw.get("question", "?"), exc
            )
            return None

    def fetch_market_quote(self, market_id: str) -> tuple[float, float] | None:
        """Return Gamma's current YES ``(bestBid, bestAsk)`` for one market.

        A missing side is 0.0. The last trade price is deliberately not used:
        it can be arbitrarily stale and is not a price anyone will fill at.
        Gamma has no ``price``/``resolutionPrice`` field on market objects.
        Returns None when Gamma is unreachable (after a short-lived cache).
        """
        try:
            raw = self._get_market(market_id)
            bid = float(raw.get("bestBid") or 0.0)
            ask = float(raw.get("bestAsk") or 0.0)
            if not (0.0 <= bid <= 1.0 and 0.0 <= ask <= 1.0):
                return None
            self._price_cache[market_id] = ((bid, ask), time.time())
            return bid, ask
        except Exception as exc:
            cached = self._price_cache.get(market_id)
            if cached and time.time() - cached[1] <= _CACHE_TTL_SECS:
                logger.info("fetch_market_quote(%s) failed; using cached quote", market_id)
                return cached[0]
            self._log_api_warning(
                f"price:{market_id}",
                "fetch_market_quote(%s) failed: %s",
                market_id,
                exc,
            )
        return None

    def fetch_resolution(self, market_id: str, token_id: str = "", outcome: str = "YES") -> float | None:
        """Return the final payout of ``token_id`` (else of ``outcome``) once resolved.

        Gamma has no resolution-price field: a resolved market is ``closed``
        with a "resolved" status, and ``outcomePrices`` then holds the payouts
        (e.g. ``["1", "0"]``, or ``["0.5", "0.5"]`` for a 50-50 resolution).
        Before that, ``outcomePrices`` are live quotes and must never be
        treated as settlement. CTF (v1) markets report ``umaResolutionStatus``;
        Protocol V2 markets leave it null and report ``resolutionStatus``.
        """
        try:
            raw = self._get_market(market_id)
            if not raw.get("closed") or _resolution_status(raw) != "resolved":
                return None
            prices = _coerce_list(raw.get("outcomePrices"))
            index = _outcome_index(raw, token_id, outcome)
            if index is None or index >= len(prices):
                return None
            price = float(prices[index])
            return price if 0.0 <= price <= 1.0 else None
        except (TypeError, ValueError, OSError, requests.RequestException) as exc:
            self._log_api_warning(
                f"resolution:{market_id}", "fetch_resolution(%s) failed: %s", market_id, exc
            )
            return None

    def _get_market(self, market_id: str) -> Any:
        """Gamma's /markets/{id}, reused for _MARKET_REUSE_SECS (only successful reads are kept)."""
        cached = self._market_cache.get(market_id)
        if cached is not None and time.monotonic() - cached[1] < _MARKET_REUSE_SECS:
            return cached[0]
        raw = self._get_json(f"{GAMMA_API_BASE}/markets/{market_id}")
        self._market_cache[market_id] = (raw, time.monotonic())
        return raw

    def _get_json(self, url: str, params: dict[str, Any] | None = None) -> Any:
        resp = self._session.get(url, params=params, timeout=REQUEST_TIMEOUT)
        resp.raise_for_status()
        return resp.json()

    def _log_api_warning(self, key: str, msg: str, *args: object) -> None:
        now = time.time()
        last = self._last_warning_at.get(key, 0.0)
        if now - last >= _WARNING_COOLDOWN_SECS:
            logger.warning(msg, *args)
            self._last_warning_at[key] = now
        else:
            logger.debug(msg, *args)

    def _filter_reason(self, market: ActiveMarket) -> str:
        """Name of the first filter that rejects ``market``, or "" if it passes."""
        if market.hours_to_resolution < self.min_hours_to_resolution:
            return "near_expiry"
        # Asset filter — only apply if assets list was provided
        if self.assets:
            q = market.question.lower()
            if not any(
                canonical in self.assets and alias in q
                for alias, canonical in _ASSET_MAP.items()
            ):
                return "asset"
        if market.liquidity_usd < self.min_liquidity:
            return "liquidity"
        if market.bid <= 0 or market.ask <= 0:
            return "one_sided"
        if market.spread > self.max_spread + 1e-9:
            return "spread"
        return ""


def _parse_iso(s: str) -> datetime | None:
    """Parse an ISO-8601 datetime string to UTC datetime."""
    from dateutil import parser as dp

    try:
        dt = dp.parse(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        return dt.astimezone(UTC)
    except Exception:
        return None


def _resolution_status(raw: dict) -> str:
    """Gamma's settlement status for the market's protocol; "" for an unknown version."""
    version = raw.get("version") or "v1"
    if version == "v1":
        return str(raw.get("umaResolutionStatus") or "").lower()
    if version == "v2":
        return str(raw.get("resolutionStatus") or "").lower()
    return ""


def _outcome_ids(raw: dict) -> list[str]:
    """Outcome ids in ``outcomes`` order: V2 position ids, else CTF token ids."""
    if raw.get("version") == "v2":
        return [str(t) for t in _coerce_list(raw.get("positionIds"))]
    return [str(t) for t in _coerce_list(raw.get("clobTokenIds") or raw.get("clob_token_ids"))]


def _outcome_index(raw: dict, token_id: str = "", outcome: str = "YES") -> int | None:
    """Index of the held outcome, matched by token id first, then outcome label."""
    tokens = _outcome_ids(raw)
    if token_id and token_id in tokens:
        return tokens.index(token_id)
    outcomes = [str(o).lower() for o in _coerce_list(raw.get("outcomes"))]
    if outcome.lower() in outcomes:
        return outcomes.index(outcome.lower())
    return None


def _coerce_list(value: object) -> list:
    """Normalize Gamma list fields that sometimes arrive as JSON strings."""
    if isinstance(value, list):
        return value
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except json.JSONDecodeError:
            return []
        return parsed if isinstance(parsed, list) else []
    return []
