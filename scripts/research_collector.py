#!/usr/bin/env python3
"""TurtleQuant standalone research collector.

Read-only market discovery, pricing and research capture with no trading
state, wallet credentials, order execution, simulated positions, portfolio
management or trade notifications. Capture cadence and snapshot schema match
``scripts/turtlequant_bot.py``'s research path.

Usage:
    uv run python scripts/research_collector.py --state-dir /opt/turtlequant/state
    uv run python scripts/research_collector.py --state-dir /tmp/state --once
"""
from __future__ import annotations

import argparse
import logging
import os
import signal
import sys
import threading
import time
from logging.handlers import RotatingFileHandler
from pathlib import Path

from turtlequant.data.binance import ASSET_TO_SYMBOL, fetch_latest_closes
from turtlequant.market_parser import set_corpus_file
from turtlequant.market_scanner import MarketScanner
from turtlequant.research_capture import ResearchCapture
from turtlequant.research_collector import ResearchCollector, ResearchCollectorConfig
from turtlequant.vol_surface import VolSurface


def _setup_logging() -> logging.Logger:
    fmt = logging.Formatter(
        "%(asctime)s [%(levelname)s] %(name)s: %(message)s", datefmt="%H:%M:%S"
    )
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    stream = logging.StreamHandler()
    stream.setFormatter(fmt)
    root.addHandler(stream)
    log_file = os.getenv("LOG_FILE", "")
    if log_file:
        Path(log_file).parent.mkdir(parents=True, exist_ok=True)
        max_bytes = int(os.getenv("LOG_MAX_BYTES", str(10 * 1024 * 1024)))
        backup_count = int(os.getenv("LOG_BACKUP_COUNT", "5"))
        handler = RotatingFileHandler(log_file, maxBytes=max_bytes, backupCount=backup_count)
        handler.setFormatter(fmt)
        root.addHandler(handler)
    return logging.getLogger("turtlequant_research")


logger = _setup_logging()

DEFAULT_STATE_DIR = Path("state/turtlequant")
DEFAULT_INTERVAL_SECS = 900.0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="TurtleQuant read-only research collector (no trading state or orders)",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument(
        "--state-dir",
        type=Path,
        default=Path(os.getenv("STATE_DIR", str(DEFAULT_STATE_DIR))),
        help="Directory whose research/ subdirectory holds the research store",
    )
    parser.add_argument(
        "--asset",
        default=os.getenv("ASSET", "btc,eth"),
        help="Comma-separated assets to price",
    )
    parser.add_argument(
        "--marks-interval-secs",
        type=float,
        default=float(os.getenv("MARKS_INTERVAL_SECS", str(DEFAULT_INTERVAL_SECS))),
        metavar="SECONDS",
        help="Research snapshot cadence (matches the bot's marks interval)",
    )
    parser.add_argument(
        "--min-liquidity",
        type=float,
        default=float(os.getenv("MIN_LIQUIDITY", "5000")),
        metavar="USD",
        help="Minimum market liquidity for discovery",
    )
    parser.add_argument(
        "--max-spread",
        type=float,
        default=float(os.getenv("MAX_SPREAD", "0.03")),
        metavar="PRICE",
        help="Max absolute bid-ask spread for discovery",
    )
    parser.add_argument(
        "--entry-threshold",
        type=float,
        default=float(os.getenv("ENTRY_THRESHOLD", "0.05")),
        metavar="FLOAT",
        help="Entry threshold recorded in the snapshot",
    )
    parser.add_argument(
        "--min-entry-hours",
        type=float,
        default=float(os.getenv("MIN_ENTRY_HOURS", "0")),
        metavar="HOURS",
        help="Entry-window floor recorded in the snapshot",
    )
    parser.add_argument(
        "--max-entry-hours",
        type=float,
        default=float(os.getenv("MAX_ENTRY_HOURS", "0")),
        metavar="HOURS",
        help="Entry-window ceiling recorded in the snapshot (0 = no limit)",
    )
    parser.add_argument(
        "--pricing-model",
        choices=("legacy", "smile"),
        default=os.getenv("PRICING_MODEL", "legacy"),
        help="Model used for the active probability",
    )
    parser.add_argument(
        "--model-consensus",
        action=argparse.BooleanOptionalAction,
        default=os.getenv("MODEL_CONSENSUS", "").lower() in ("1", "true", "yes"),
        help="Record the consensus configuration in each snapshot",
    )
    parser.add_argument(
        "--sides",
        default=os.getenv("SIDES", "yes"),
        help="Recorded allowed sides: 'yes' or 'yes,no'",
    )
    parser.add_argument(
        "--max-iv-age-secs",
        type=float,
        default=float(os.getenv("MAX_IV_AGE_SECS", "0")),
        metavar="SECONDS",
        help="Treat Deribit IV older than this as stale (0 = no limit)",
    )
    parser.add_argument(
        "--research-max-books",
        type=int,
        default=int(os.getenv("RESEARCH_MAX_BOOKS", "20")),
        help="Markets sampled for order books and fees per snapshot",
    )
    parser.add_argument(
        "--research-max-bytes",
        type=int,
        default=int(os.getenv("RESEARCH_MAX_BYTES", str(2 * 1024**3))),
        help="Research store quota in bytes",
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="Capture one snapshot, wait for it to finish, then exit",
    )
    return parser


def main(argv: list[str] | None = None) -> None:
    args = build_parser().parse_args(argv)
    assets = [a.strip().lower() for a in args.asset.split(",") if a.strip()]
    for asset in assets:
        if asset not in ASSET_TO_SYMBOL:
            logger.error("Unknown asset: %s. Valid: btc,eth,sol,xrp", asset)
            sys.exit(1)
    if not assets:
        logger.error("No assets configured")
        sys.exit(1)
    sides = tuple(s.strip().upper() for s in args.sides.split(",") if s.strip())
    if not sides or any(side not in ("YES", "NO") for side in sides):
        logger.error("--sides must be 'yes' or 'yes,no' (got %r)", args.sides)
        sys.exit(1)
    if args.marks_interval_secs <= 0:
        logger.error("--marks-interval-secs must be > 0")
        sys.exit(1)

    # The collector has no trading-state corpus; never write one into the
    # working directory or the research store.
    set_corpus_file(None)

    stop = threading.Event()
    running = True

    def handle_signal(_sig, _frame) -> None:
        nonlocal running
        logger.info("Shutting down gracefully...")
        running = False
        stop.set()

    signal.signal(signal.SIGINT, handle_signal)
    signal.signal(signal.SIGTERM, handle_signal)

    config = ResearchCollectorConfig(
        assets=tuple(assets),
        entry_threshold=args.entry_threshold,
        min_entry_hours=args.min_entry_hours,
        max_entry_hours=args.max_entry_hours,
        pricing_model=args.pricing_model,
        model_consensus=args.model_consensus,
        sides=sides,
        interval_secs=args.marks_interval_secs,
    )
    scanner = MarketScanner(
        min_liquidity=args.min_liquidity,
        max_spread=args.max_spread,
        assets=assets,
    )
    vol_surfaces = {
        asset: VolSurface(asset=asset, max_age_secs=args.max_iv_age_secs) for asset in assets
    }
    try:
        capture = ResearchCapture(
            args.state_dir, max_books=args.research_max_books, max_bytes=args.research_max_bytes
        )
    except RuntimeError as exc:
        logger.error("Research collector blocked: %s", exc)
        sys.exit(1)
    collector = ResearchCollector(
        config,
        scanner=scanner,
        vol_surfaces=vol_surfaces,
        capture=capture,
        spot_source=fetch_latest_closes,
    )

    logger.info("=== TurtleQuant Research Collector ===")
    logger.info("Assets      : %s", ", ".join(a.upper() for a in assets))
    logger.info("Pricing     : %s%s", args.pricing_model, " (consensus recorded)" if args.model_consensus else "")
    logger.info("Entry window: %.0fh to %.0fh", args.min_entry_hours, args.max_entry_hours)
    logger.info("Sides       : %s", ",".join(sides))
    logger.info("Interval    : %.0fs", args.marks_interval_secs)
    logger.info("State dir   : %s", args.state_dir)
    logger.info("")

    if args.once:
        completed_before = int(getattr(capture, "completed", 0))
        dropped_before = int(getattr(capture, "dropped", 0))
        submitted = collector.capture_once()
        if submitted:
            capture.pending.join()
        completed_after = int(getattr(capture, "completed", 0))
        dropped_after = int(getattr(capture, "dropped", 0))
        if not submitted or completed_after <= completed_before or dropped_after > dropped_before:
            logger.error(
                "Research collector one-shot failed (submitted=%s, completed=%d, dropped=%d)",
                submitted, completed_after - completed_before, dropped_after - dropped_before,
            )
            sys.exit(1)
        logger.info("Research collector one-shot complete.")
        return

    while running:
        started = time.monotonic()
        collector.capture_once()
        delay = max(0.0, args.marks_interval_secs - (time.monotonic() - started))
        if delay and stop.wait(delay):
            break
    logger.info("TurtleQuant research collector stopped.")


if __name__ == "__main__":
    main()
