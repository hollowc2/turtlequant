from __future__ import annotations

import gzip
import importlib.util
import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

from turtlequant.clob_execution import BookLevel, FeeSchedule, OrderBook
from turtlequant.research_capture import ResearchCapture
from turtlequant.research_collector import ResearchCollector, ResearchCollectorConfig

ROOT = Path(__file__).resolve().parents[1]
_SCRIPT = ROOT / "scripts" / "research_collector.py"
_SPEC = importlib.util.spec_from_file_location("research_collector_script", _SCRIPT)
assert _SPEC is not None and _SPEC.loader is not None
collector_script = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(collector_script)


class RecordingCapture:
    def __init__(self) -> None:
        self.submitted: list[dict] = []

    def submit(self, snapshot: dict) -> None:
        self.submitted.append(snapshot)


def _config(**overrides) -> ResearchCollectorConfig:
    values = dict(
        assets=("btc", "eth"),
        entry_threshold=0.05,
        min_entry_hours=168,
        max_entry_hours=2160,
        pricing_model="smile",
        model_consensus=True,
        sides=("YES", "NO"),
        interval_secs=900,
    )
    values.update(overrides)
    return ResearchCollectorConfig(**values)


def _spot_source(symbols):
    from test_trader import SPOTS

    return {symbol: SPOTS[symbol] for symbol in symbols}


def test_collector_snapshot_matches_trader_marks_inputs(tmp_path):
    from test_trader import FakeScanner, FakeVol, events, market, make_trader

    from turtlequant.history import MARKS_JSONL

    trader_vol = FakeVol(smile=(0.5, -0.000001, 84_500.0))
    active = market()
    trader = make_trader(
        tmp_path, scanner=FakeScanner([active]), vol=trader_vol, pricing_model="smile",
        model_consensus=True, sides=("YES", "NO"), min_entry_hours=168, max_entry_hours=2160,
    )
    assert trader.scan() is not None
    (trader_snapshot,) = events(tmp_path, MARKS_JSONL)

    capture = RecordingCapture()
    collector = ResearchCollector(
        _config(),
        scanner=FakeScanner([active]),
        vol_surfaces={"btc": trader_vol, "eth": trader_vol},
        capture=capture,
        spot_source=_spot_source,
    )
    assert collector.capture_once()
    (snapshot,) = capture.submitted

    assert set(snapshot) == set(trader_snapshot) | {"deribit_smiles"}
    for key in ("event", "schema_version", "pricing_model", "spots", "entry_window_hours",
                "entry_threshold", "sides", "model_consensus"):
        expected = tuple(trader_snapshot[key]) if key == "sides" else trader_snapshot[key]
        assert snapshot[key] == expected, key
    assert "deribit_smiles" in snapshot
    assert snapshot["market_data_at"] and trader_snapshot["market_data_at"]
    assert len(snapshot["rows"]) == len(trader_snapshot["rows"]) == 1
    collector_row, trader_row = snapshot["rows"][0], trader_snapshot["rows"][0]
    assert set(collector_row) == set(trader_row)
    for key, value in trader_row.items():
        if key == "valued_at":  # each path stamps its own valuation time
            assert collector_row[key]
        elif isinstance(value, float):
            assert collector_row[key] == pytest.approx(value, abs=1e-9), key
        else:
            assert collector_row[key] == value, key


def test_standalone_collector_writes_compatible_snapshot_without_orders(tmp_path, monkeypatch):
    from test_trader import FakeScanner, FakeVol, market

    import turtlequant.research_capture as research_capture_module

    class ReadOnlyReader:
        def get_order_book(self, token_id: str):
            return OrderBook(token_id, bids=[BookLevel(0.2, 10)], asks=[BookLevel(0.3, 20)])

        def get_market_fee(self, *_args):
            return FeeSchedule(0.07)

        def buy(self, *_args, **_kwargs):
            pytest.fail("research collector must not submit buy orders")

        def sell(self, *_args, **_kwargs):
            pytest.fail("research collector must not submit sell orders")

    monkeypatch.setattr(
        research_capture_module, "ExecutionClient", lambda mode: ReadOnlyReader()
    )
    research_dir = tmp_path / "research"
    research_dir.mkdir()
    historical = research_dir / "snapshot-2026-01-01T00-00-00+00-00.json.gz"
    historical.write_bytes(b"existing research evidence")
    capture = ResearchCapture(tmp_path)
    collector = ResearchCollector(
        _config(),
        scanner=FakeScanner([market()]),
        vol_surfaces={"btc": FakeVol(smile=(0.5, -0.000001, 84_500.0)),
                      "eth": FakeVol(smile=(0.5, -0.000001, 2_600.0))},
        capture=capture,
        spot_source=_spot_source,
    )

    assert collector.capture_once()
    capture.pending.join()

    bytes_before = historical.read_bytes()
    files = sorted(research_dir.glob("snapshot-*.json.gz"))
    assert len(files) == 2
    assert historical.read_bytes() == bytes_before == b"existing research evidence"
    new_file = next(path for path in files if path != historical)
    with gzip.open(new_file, "rt", encoding="utf-8") as handle:
        saved = json.load(handle)
    assert saved["event"] == "research_snapshot" and saved["research_schema_version"] == 2
    row = saved["rows"][0]
    assert row["id"] == "m-1" and row["book_capture"] == "attempted"
    assert row["books"]["YES"]["status"] == "captured"
    assert row["books"]["YES"]["fee"] == {"rate": 0.07, "exponent": 1.0}
    status = json.loads((research_dir / "status.json").read_text())
    assert status["state"] == "collecting"
    assert status["completed_snapshots"] == 1
    assert status["max_bytes"] == 2 * 1024**3
    assert status["last_snapshot_ts"] == saved["ts"]
    assert status["last_file"] == new_file.name
    assert status["last_book_sampling"] == saved["book_sampling"]
    assert status["minute_backfill"] == saved["minute_backfill"]
    # Usage is recomputed after writing the snapshot, not from pre-write bytes.
    assert status["bytes_used"] >= historical.stat().st_size + new_file.stat().st_size

    # Later states preserve last-success metadata and quota fields.
    capture.write_status(state="error", error_type="TestError")
    after_error = json.loads((research_dir / "status.json").read_text())
    assert after_error["state"] == "error" and after_error["error_type"] == "TestError"
    for key in ("last_snapshot_ts", "last_file", "last_book_sampling",
                "minute_backfill", "bytes_used", "max_bytes"):
        assert after_error[key] == status[key], key
    capture.write_status(state="capturing", snapshot_ts="2026-12-23T00:00:00+00:00")
    after_capture = json.loads((research_dir / "status.json").read_text())
    assert after_capture["state"] == "capturing"
    assert after_capture["last_snapshot_ts"] == status["last_snapshot_ts"]
    assert after_capture["bytes_used"] == status["bytes_used"]

    # No trading state is created by the collector path.
    assert not (tmp_path / "turtlequant-positions.json").exists()
    assert not (tmp_path / "turtlequant-history.jsonl").exists()

    # A second writer to the same research store is rejected.
    with pytest.raises(RuntimeError, match="already|in use"):
        ResearchCapture(tmp_path)


def test_collector_entrypoint_once_submits_snapshot_without_trading_components(tmp_path, monkeypatch):
    from test_trader import FakeVol, market

    joined: list[bool] = []

    class Pending:
        def join(self) -> None:
            joined.append(True)

    class FakeCapture:
        def __init__(self, state_dir, *, max_books=20, max_bytes=2 * 1024**3):
            self.pending = Pending()
            self.submitted: list[dict] = []
            self.completed = 0
            self.dropped = 0

        def submit(self, snapshot: dict) -> bool:
            self.submitted.append(snapshot)
            self.completed += 1
            return True

    capture_instance = FakeCapture(tmp_path)

    class FakeScanner:
        def __init__(self, **_kwargs):
            self.markets_fetched_at = datetime.now(UTC)

        def get_active_markets(self):
            return [market()]

    class FakeSurface(FakeVol):
        def raw_smile(self):
            return {"source": "deribit", "rows": []}

    monkeypatch.setattr(collector_script, "ResearchCapture", lambda *a, **k: capture_instance)
    monkeypatch.setattr(collector_script, "MarketScanner", FakeScanner)
    monkeypatch.setattr(collector_script, "VolSurface", lambda **_k: FakeSurface(smile=(0.5, 0.0, 84_000.0)))
    monkeypatch.setattr(collector_script, "fetch_latest_closes", _spot_source)
    monkeypatch.setattr(collector_script, "set_corpus_file", lambda _path: None)
    monkeypatch.setattr(collector_script.signal, "signal", lambda *_a: None)

    collector_script.main([
        "--state-dir", str(tmp_path),
        "--asset", "btc",
        "--pricing-model", "smile",
        "--entry-threshold", "0.05",
        "--once",
    ])

    assert joined == [True]
    (snapshot,) = capture_instance.submitted
    assert snapshot["event"] == "market_marks" and snapshot["schema_version"] == 3
    assert snapshot["pricing_model"] == "smile"
    assert snapshot["entry_threshold"] == 0.05
    assert len(snapshot["rows"]) == 1 and snapshot["rows"][0]["a"] == "btc"
    assert "deribit_smiles" in snapshot


def test_collector_entrypoint_once_exits_nonzero_without_priced_rows(tmp_path, monkeypatch):
    from test_trader import FakeVol

    joined: list[bool] = []

    class Pending:
        def join(self) -> None:
            joined.append(True)

    class FakeCapture:
        def __init__(self, state_dir, *, max_books=20, max_bytes=2 * 1024**3):
            self.pending = Pending()
            self.submitted: list[dict] = []
            self.completed = 0
            self.dropped = 0

        def submit(self, snapshot: dict) -> bool:
            self.submitted.append(snapshot)
            return True

    capture_instance = FakeCapture(tmp_path)

    class EmptyScanner:
        def __init__(self, **_kwargs):
            self.markets_fetched_at = datetime.now(UTC)

        def get_active_markets(self):
            return []

    monkeypatch.setattr(collector_script, "ResearchCapture", lambda *a, **k: capture_instance)
    monkeypatch.setattr(collector_script, "MarketScanner", EmptyScanner)
    monkeypatch.setattr(collector_script, "VolSurface", lambda **_k: FakeVol(smile=(0.5, 0.0, 84_000.0)))
    monkeypatch.setattr(collector_script, "fetch_latest_closes", _spot_source)
    monkeypatch.setattr(collector_script, "set_corpus_file", lambda _path: None)
    monkeypatch.setattr(collector_script.signal, "signal", lambda *_a: None)

    with pytest.raises(SystemExit) as exc:
        collector_script.main(["--state-dir", str(tmp_path), "--asset", "btc", "--once"])

    assert exc.value.code == 1
    assert capture_instance.submitted == []
    assert joined == []


def test_capture_restart_preserves_last_success_status(tmp_path):
    research_dir = tmp_path / "research"
    research_dir.mkdir()
    previous = {
        "state": "collecting",
        "last_snapshot_ts": "2026-12-20T00:00:00+00:00",
        "last_file": "snapshot-2026-12-20T00-00-00+00-00.json.gz",
        "last_book_sampling": {"selected": 3},
        "minute_backfill": {"btc": {"first_missing_ms": None}},
        "bytes_used": 999,
        "max_bytes": 1000,
    }
    (research_dir / "status.json").write_text(json.dumps(previous))
    capture = ResearchCapture(tmp_path, max_bytes=2048)

    capture.write_status(state="capturing", snapshot_ts="2026-12-23T00:00:00+00:00")

    status = json.loads((research_dir / "status.json").read_text())
    assert status["state"] == "capturing"
    for key in ("last_snapshot_ts", "last_file", "last_book_sampling", "minute_backfill"):
        assert status[key] == previous[key], key
    assert status["max_bytes"] == 2048


def test_collector_skips_snapshot_when_discovery_has_no_priced_rows():
    from test_trader import FakeScanner, FakeVol, market

    capture = RecordingCapture()
    vols = {
        "btc": FakeVol(smile=(0.5, 0.0, 84_500.0)),
        "eth": FakeVol(smile=(0.5, 0.0, 2_600.0)),
    }

    no_markets = ResearchCollector(
        _config(),
        scanner=FakeScanner([]),
        vol_surfaces=vols,
        capture=capture,
        spot_source=_spot_source,
    )
    assert no_markets.capture_once() is False

    no_spots = ResearchCollector(
        _config(),
        scanner=FakeScanner([market()]),
        vol_surfaces=vols,
        capture=capture,
        spot_source=lambda _symbols: {},
    )
    assert no_spots.capture_once() is False

    def failed_spots(_symbols):
        raise RuntimeError("spot feed unavailable")

    spot_error = ResearchCollector(
        _config(),
        scanner=FakeScanner([market()]),
        vol_surfaces=vols,
        capture=capture,
        spot_source=failed_spots,
    )
    assert spot_error.capture_once() is False
    assert capture.submitted == []
