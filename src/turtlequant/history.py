"""Append-only TurtleQuant history with legacy JSON compatibility.

Three journals:

* ``turtlequant-history.jsonl`` — trade and ops events (open, close, order,
  failed_order, entry_gate, ...). Small, fsynced, never rotated: it is the
  track record the exporter and performance page are built from.
* ``turtlequant-diagnostics.jsonl`` — per-scan diagnostics (scan_summary,
  signal_evaluation, shadow_quote with book depth). High volume, best-effort
  (no fsync) and size-rotated to ``.1`` … ``.N`` so disk use is bounded.
* ``turtlequant-marks.jsonl`` — periodic ``market_marks`` snapshots (every
  priced market's quote and model probabilities) for model evaluation
  against resolutions (scripts/evaluate_models.py). Rotated the same way,
  with its own budget so weeks of snapshots survive.
"""

from __future__ import annotations

import json
import math
import os
from collections.abc import Iterator
from pathlib import Path
from typing import Any

HISTORY_JSON = "turtlequant-history.json"
HISTORY_JSONL = "turtlequant-history.jsonl"
DIAGNOSTICS_JSONL = "turtlequant-diagnostics.jsonl"
DIAGNOSTIC_EVENTS = frozenset({"scan_summary", "signal_evaluation", "shadow_quote"})
DIAGNOSTICS_MAX_BYTES = int(os.getenv("DIAGNOSTICS_MAX_BYTES", str(64 * 1024 * 1024)))
DIAGNOSTICS_BACKUPS = int(os.getenv("DIAGNOSTICS_BACKUP_COUNT", "3"))
MARKS_JSONL = "turtlequant-marks.jsonl"
MARKS_EVENTS = frozenset({"market_marks"})
MARKS_MAX_BYTES = int(os.getenv("MARKS_MAX_BYTES", str(64 * 1024 * 1024)))
MARKS_BACKUPS = int(os.getenv("MARKS_BACKUP_COUNT", "4"))


def append_history(state_dir: Path, entry: dict[str, Any]) -> None:
    """Append one event: trade events durably, diagnostics to the rotated file."""
    state_dir.mkdir(parents=True, exist_ok=True)
    line = json.dumps(entry, separators=(",", ":")) + "\n"
    if entry.get("event") in DIAGNOSTIC_EVENTS:
        _append_diagnostic(state_dir / DIAGNOSTICS_JSONL, line)
        return
    if entry.get("event") in MARKS_EVENTS:
        _append_diagnostic(state_dir / MARKS_JSONL, line, MARKS_MAX_BYTES, MARKS_BACKUPS)
        return
    with (state_dir / HISTORY_JSONL).open("a") as history:
        history.write(line)
        history.flush()
        os.fsync(history.fileno())


def append_history_once(state_dir: Path, *events: dict) -> None:
    """Project durable outbox events, including recovery from a torn last line.

    Events already in history (by ``event_id``) are skipped, so a retry is
    safe; history is read once for the whole batch. Requires the state writer
    lock. Atomic replacement keeps retry safe even if the process dies while
    writing the history projection.
    """
    if not events:
        return
    known = {e.get("event_id") for e in load_history(state_dir)}
    missing = []
    for event in events:
        if event["event_id"] not in known:
            known.add(event["event_id"])
            missing.append(event)
    path = state_dir / HISTORY_JSONL
    raw = path.read_bytes() if path.exists() else b""
    if not missing and (not raw or raw.endswith(b"\n")):
        return
    if raw and not raw.endswith(b"\n"):
        tail = raw.rsplit(b"\n", 1)[-1]
        try:
            json.loads(tail)
            raw += b"\n"
        except ValueError:
            raw = raw[:len(raw) - len(tail)]
    tmp = path.with_suffix(".redemption.tmp")
    with tmp.open("wb") as handle:
        handle.write(raw)
        for event in missing:
            handle.write(json.dumps(event, separators=(",", ":")).encode() + b"\n")
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(tmp, path)
    from .state_lock import fsync_directory
    fsync_directory(state_dir)


def _append_diagnostic(
    path: Path, line: str, max_bytes: int = DIAGNOSTICS_MAX_BYTES, backups: int = DIAGNOSTICS_BACKUPS
) -> None:
    try:
        size = path.stat().st_size
    except FileNotFoundError:
        size = 0
    if size and size + len(line) > max_bytes:
        rotate(path, backups)
    with path.open("a") as diagnostics:
        diagnostics.write(line)


def rotate(path: Path, backups: int) -> None:
    """Shift ``path`` -> ``path.1`` -> … -> ``path.<backups>``; the oldest is dropped."""
    if backups < 1:
        path.unlink(missing_ok=True)
        return
    for index in range(backups - 1, 0, -1):
        older = path.with_name(f"{path.name}.{index}")
        if older.exists():
            os.replace(older, path.with_name(f"{path.name}.{index + 1}"))
    os.replace(path, path.with_name(f"{path.name}.1"))


def diagnostics_paths(state_dir: Path) -> list[Path]:
    """Existing diagnostics files, oldest first, ending with the live file."""
    return rotated_paths(state_dir, DIAGNOSTICS_JSONL)


def rotated_paths(state_dir: Path, name: str) -> list[Path]:
    """Existing ``name`` files, oldest rotation first, ending with the live file."""
    live = state_dir / name
    rotated = sorted(
        (p for p in state_dir.glob(f"{name}.*") if p.suffix[1:].isdigit()),
        key=lambda p: int(p.suffix[1:]),
        reverse=True,
    )
    return [*rotated, *([live] if live.exists() else [])]


def active_history_path(state_dir: Path) -> Path:
    """Return the current journal when present, otherwise the legacy ledger."""
    journal = state_dir / HISTORY_JSONL
    return journal if journal.exists() else state_dir / HISTORY_JSON


def read_legacy_events(path: Path) -> list[dict[str, Any]]:
    """Parse a legacy JSON-array history file. Returns [] if it doesn't exist."""
    if not path.exists():
        return []
    data = json.loads(path.read_text())
    if not isinstance(data, list) or not all(isinstance(event, dict) for event in data):
        raise ValueError(f"history must be a JSON array of objects: {path}")
    return data


def _journal_events(path: Path) -> Iterator[dict[str, Any]]:
    if not path.exists():
        return
    with path.open() as history:
        for line_number, line in enumerate(history, 1):
            if not line.strip():
                continue
            if not line.endswith("\n"):
                # A crash mid-append can leave an unterminated last line; it was
                # never a complete event. Any other bad line is still an error.
                try:
                    event = json.loads(line)
                except json.JSONDecodeError:
                    return
            else:
                event = json.loads(line)
            if not isinstance(event, dict):
                raise ValueError(f"history line {line_number} must be an object: {path}")
            yield event


def load_history(state_dir: Path) -> list[dict[str, Any]]:
    """Read legacy events followed by the append-only journal, if either exists."""
    return [
        *read_legacy_events(state_dir / HISTORY_JSON),
        *_journal_events(state_dir / HISTORY_JSONL),
    ]


# Legacy history rows recorded flat closes as zero P&L before fee-adjusted P&L
# was persisted. Those rows predate the current crypto fee schedule, so they are
# normalised with the flat taker rate that applied at the time.
LEGACY_TAKER_FEE_RATE = 0.003


def _float(value: object, default: float = 0.0) -> float:
    try:
        return float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return default


def pnl_correction(event: dict[str, Any]) -> tuple[float, float]:
    """(original, corrected) P&L of an audited ``pnl_adjustment`` event.

    The correction replaces its closed trade's P&L; it is not an extra trade.
    Raises ValueError when the recorded delta disagrees with the two values.
    """
    if "original_pnl_usd" in event:
        original, corrected = float(event["original_pnl_usd"]), float(event["corrected_pnl_usd"])
        delta = float(event["pnl_delta_usd"])
    else:
        original = event["original_pnl_base"] / 1_000_000
        corrected = event["corrected_pnl_base"] / 1_000_000
        delta = event["pnl_delta_base"] / 1_000_000
    if not all(math.isfinite(v) for v in (original, corrected, delta)):
        raise ValueError("nonfinite P&L correction")
    if not math.isclose(corrected - original, delta, abs_tol=1e-9):
        raise ValueError("P&L correction does not match its delta")
    return original, corrected


def corrected_history(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Project audited corrections onto their exit events without rewriting history."""
    result = [dict(e) for e in events if e.get("event") != "pnl_adjustment"]
    seen: dict[str, dict] = {}
    for event in events:
        if event.get("event") != "pnl_adjustment":
            continue
        key = event["event_id"]
        if key in seen:
            if seen[key] != event:
                raise ValueError("conflicting P&L correction")
            continue
        original, corrected = pnl_correction(event)
        matches = [e for e in result
                   if e.get("event") in ("close", "partial_close")
                   and str(e.get("market_id")) == str(event["market_id"])
                   and (not event.get("target_ts") or e.get("ts") == event["target_ts"])
                   and math.isclose(float(e.get("pnl", 0)), original, rel_tol=0, abs_tol=1e-9)]
        if len(matches) != 1:
            raise ValueError("P&L correction requires one matching exit")
        matches[0]["pnl"] = corrected
        seen[key] = event
    return result


def effective_close_pnl(open_event: dict[str, Any] | None, close_event: dict[str, Any]) -> float:
    """Realised P&L of a close event, fee-adjusting legacy zero-P&L rows."""
    recorded = _float(close_event.get("pnl"))
    if open_event is None or recorded != 0.0 or "payout_base" in close_event:
        return recorded
    entry_price = _float(open_event.get("yes_price"))
    exit_price = _float(close_event.get("yes_price", close_event.get("exit_price")))
    size_usd = _float(open_event.get("size_usd"))
    if entry_price <= 0 or exit_price < 0 or size_usd <= 0:
        return recorded
    tokens = size_usd / entry_price
    entry_fee = size_usd * LEGACY_TAKER_FEE_RATE
    exit_fee = tokens * exit_price * LEGACY_TAKER_FEE_RATE
    return (exit_price - entry_price) * tokens - entry_fee - exit_fee
