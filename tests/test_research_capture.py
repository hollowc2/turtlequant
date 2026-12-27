import gzip
import json
from datetime import UTC, datetime, timedelta

import pytest

from turtlequant.clob_execution import BookLevel, FeeSchedule, OrderBook
from turtlequant.research_capture import MinuteEvidence, ResearchCapture, rule_start, smile_rows, write_gzip

ASOF = datetime(2026,11,1,12,tzinfo=UTC)


def row(mid="m", *, start="2026-11-01T11:57:00Z"):
    return {"id":mid,"a":"btc","t":"barrier_down","k":90.,"exp":"2026-12-01T05:00:00+00:00",
            "valued_at":ASOF.isoformat(),"condition_id":"cond","yes_token_id":"y","no_token_id":"n",
            "pl":.4,"ps":.2,"candidate_p_yes":.3,
            "contract":{"createdAt":start,"description":
              'Any Binance 1 minute candle for BTC/USDT from the creation of this market. Price action before creation will not be considered.'}}


def snapshot(rows):
    return {"ts":ASOF.isoformat(),"rows":rows,"entry_window_hours":[168,2160]}


def test_rule_window_uses_creation_or_ET_month_and_rejects_unknown_sources():
    r = row()
    assert rule_start(r)[0] == datetime(2026,11,1,11,57,tzinfo=UTC)
    r["contract"]["description"] = "Any Binance 1 minute candle for BTC/USDT during the month specified in the title"
    # November starts in EDT even though its end date is in EST.
    assert rule_start(r)[0] == datetime(2026,11,1,4,tzinfo=UTC)
    r["contract"]["description"] = "Any OKX candle"
    assert rule_start(r)[0] is None
    r=row(start="invalid")
    assert rule_start(r) == (None,"invalid_creation_timestamp")


def test_touch_requires_complete_source_coverage_and_handles_partial_creation_candle(tmp_path):
    evidence = MinuteEvidence(tmp_path)
    r=row()
    assert evidence.touch(r,ASOF)["state"] == "unknown"
    start=int(datetime(2026,11,1,11,57,tzinfo=UTC).timestamp()*1000)
    evidence.db.executemany("INSERT INTO candles VALUES (?,?,?,?)",[("btc",start,105,95),("btc",start+60000,104,94)])
    evidence.db.commit()
    assert evidence.touch(r,ASOF)["state"] == "unknown"  # third minute missing
    evidence.db.execute("INSERT INTO candles VALUES (?,?,?,?)",("btc",start+120000,103,93))
    evidence.db.commit()
    result=evidence.touch(r,ASOF)
    assert result["state"] == "no_touch_in_completed_candles" and result["complete_minute_coverage"]
    evidence.db.execute("UPDATE candles SET low=89 WHERE ts=?",(start,))
    evidence.db.commit()
    assert evidence.touch(r,ASOF)["state"] == "confirmed_touched"
    r["contract"]["createdAt"]="2026-11-01T11:57:30Z"
    result=evidence.touch(r,ASOF)
    assert result["state"] == "unknown" and result["partial_start_candle_ambiguous"]
    # Evidence learned later must not leak into the snapshot's valuation time.
    evidence.db.execute("INSERT INTO candles VALUES (?,?,?,?)",("btc",start+180000,100,80))
    evidence.db.commit()
    assert evidence.touch(r,ASOF)["state"] == "unknown"
    assert evidence.touch(r,ASOF+timedelta(minutes=1))["state"] == "confirmed_touched"


def test_backfill_preserves_raw_pages_and_detects_a_missing_minute(tmp_path):
    r=row()
    start=int(datetime(2026,11,1,11,57,tzinfo=UTC).timestamp()*1000)
    def candle(ts):
        return [ts,"100","105","95","101","1",ts+59999]
    class Response:
        def raise_for_status(self): pass
        def json(self): return [candle(start),candle(start+120000)]
    class Session:
        def get(self,*args,**kwargs): return Response()
    evidence=MinuteEvidence(tmp_path,Session())
    result=evidence.update([r],ASOF,pages_per_asset=1)
    assert result["btc"]["first_missing_ms"] == start+60000
    assert evidence.touch(r,ASOF)["state"] == "unknown"
    raw=list(tmp_path.glob("binance-raw-*.json.gz"))
    assert len(raw)==1
    with gzip.open(raw[0],"rt") as h:
        saved=json.load(h)
    assert saved["candles"]==Response().json() and len(saved["payload_sha256"])==64


def test_sampling_captures_both_real_token_books_without_consensus_filter_or_orders(tmp_path):
    # Avoid creating a worker in a deterministic single-threaded test.
    capture=object.__new__(ResearchCapture)
    capture.max_books=1
    capture.book_cursor=capture.dropped=0
    capture.code_hashes={"test":"hash"}
    class Reader:
        def __init__(self): self.tokens=[]
        def get_order_book(self,token):
            self.tokens.append(token)
            return OrderBook(token,bids=[BookLevel(.2,10)],asks=[BookLevel(.3,20)])
        def get_market_fee(self,*args): return FeeSchedule(.07)
        def buy(self,*args): pytest.fail("research must not trade")
        def sell(self,*args): pytest.fail("research must not trade")
    class Minutes:
        def update(self,*args): return {}
        def touch(self,*args): return {"state":"unknown"}
    reader=Reader()
    source=snapshot([row("a"),row("b")])  # legacy and smile disagree; still eligible
    one=capture.enrich(source,reader,Minutes())
    two=capture.enrich(source,reader,Minutes())
    assert reader.tokens==["y","n","y","n"]
    assert one["rows"][0]["book_capture"]=="attempted"
    assert one["rows"][1]["books"] is None
    assert two["rows"][1]["book_capture"]=="attempted"
    assert "books" not in source["rows"][0]  # original marks are immutable
    assert one["book_sampling"]["eligible"]==2


def test_book_errors_and_unknown_fees_are_preserved(tmp_path):
    capture=object.__new__(ResearchCapture)
    capture.max_books=20
    capture.book_cursor=capture.dropped=0
    capture.code_hashes={}
    class Reader:
        def get_order_book(self,token):
            if token=="y":
                raise OSError("unavailable")
            return OrderBook(token,source="synthetic")
        def get_market_fee(self,*args): return None
    class Minutes:
        def update(self,*args): return {}
        def touch(self,*args): return {"state":"unknown"}
    books=capture.enrich(snapshot([row()]),Reader(),Minutes())["rows"][0]["books"]
    assert books["YES"]["status"]=="error"
    assert books["NO"]["status"]=="unavailable" and books["NO"]["fee"] is None


def test_compressed_evidence_is_atomic_and_never_replaced(tmp_path):
    path=tmp_path/"snapshot.json.gz"
    write_gzip(path,{"original":True})
    original=path.read_bytes()
    write_gzip(path,{"original":False})
    assert path.read_bytes()==original
    assert not list(tmp_path.glob("*.tmp"))


def test_marks_include_replay_inputs_without_changing_trades(tmp_path):
    from test_trader import FakeVol, make_trader, events
    from turtlequant.history import MARKS_JSONL
    trader=make_trader(tmp_path,vol=FakeVol(smile=(.5,-.000001,84500.)))
    result=trader.scan()
    saved=events(tmp_path,MARKS_JSONL)[0]
    r=saved["rows"][0]
    assert saved["schema_version"]==3 and r["spot"]==84000
    assert r["sigma_legacy"]==.6 and r["sigma_smile"]==.5
    assert r["forward"]==84500 and r["dsigma_dk"]==-.000001 and r["valued_at"]
    assert r["candidate_p_yes"] is None  # European market: not a touch candidate
    assert result["market_errors"]==0
    assert trader.positions.has_position("m-1")


def _capture():
    capture = object.__new__(ResearchCapture)
    capture.max_books = 0
    capture.book_cursor = capture.dropped = 0
    capture.code_hashes = {}
    return capture


class _NoMinutes:
    def update(self, *args): return {}
    def touch(self, *args): return {"state": "unknown"}


DERIBIT_ROWS = [
    {"instrument_name": "BTC-29JAN27-50000-C", "mark_iv": 57.5, "bid_price": 0.031, "ask_price": 0.033,
     "underlying_price": 50_500.0, "volume_usd": 1.0},
    {"instrument_name": "BTC-29JAN27-45000-P", "mark_iv": 62.0, "bid_price": None, "ask_price": 0.02,
     "underlying_price": 50_500.0},
]


def test_raw_smiles_are_stored_columnar_and_read_back_for_rescoring():
    source = snapshot([row()]) | {"deribit_smiles": {
        "btc": {"source": "deribit", "currency": "BTC", "fetched_at": ASOF.isoformat(), "stale": False,
                "rows": DERIBIT_ROWS},
        "eth": {"status": "unavailable"},
    }}

    result = _capture().enrich(source, None, _NoMinutes())

    btc = result["deribit_smiles"]["btc"]
    assert result["research_schema_version"] == 2
    assert btc["status"] == "captured" and btc["row_count"] == 2 and btc["fetched_at"] == ASOF.isoformat()
    assert btc["fields"][0] == "instrument_name" and all(isinstance(r, list) for r in btc["rows"])
    assert result["deribit_smiles"]["eth"] == {"status": "unavailable"}
    # Only unused fields (volume_usd) and nulls are dropped on the way back.
    expected = [{k: v for k, v in r.items() if v is not None and k != "volume_usd"} for r in DERIBIT_ROWS]
    assert smile_rows(result, "btc") == expected
    assert smile_rows(result, "eth") == []
    assert source["deribit_smiles"]["btc"]["rows"] is DERIBIT_ROWS  # the submitted snapshot is untouched
    json.dumps(result, allow_nan=False)  # write_gzip's contract


def test_snapshots_without_smiles_still_enrich():
    result = _capture().enrich(snapshot([row()]), None, _NoMinutes())
    assert result["deribit_smiles"] == {} and smile_rows(result, "btc") == []


def test_captured_rows_rebuild_the_surface_the_bot_priced_with(monkeypatch):
    from test_vol_surface import _BookSummarySession, _book_rows

    from turtlequant.vol_surface import VolSurface

    monkeypatch.delenv("DERIBIT_CLIENT_ID", raising=False)
    live = VolSurface(asset="btc", _session=_BookSummarySession(_book_rows()))
    expiry = datetime.now(UTC) + timedelta(days=30)
    priced = live.smile(50_000, 52_000, expiry)
    stored = _capture().enrich(snapshot([row()]) | {"deribit_smiles": {"btc": live.raw_smile()}}, None, _NoMinutes())

    rebuilt = VolSurface(asset="btc", _session=_BookSummarySession(smile_rows(stored, "btc")))

    assert rebuilt.smile(50_000, 52_000, expiry) == pytest.approx(priced)


def test_research_snapshot_gets_raw_smiles_but_marks_do_not(tmp_path):
    from test_research_collector import RecordingCapture, _config, _spot_source
    from test_trader import FakeScanner, FakeVol, events, make_trader, market

    from turtlequant.history import MARKS_JSONL
    from turtlequant.research_collector import ResearchCollector

    class SmileVol(FakeVol):
        def raw_smile(self):
            return {"source": "deribit", "fetched_at": ASOF.isoformat(), "stale": False, "rows": DERIBIT_ROWS}

    class BrokenVol(FakeVol):
        def raw_smile(self):
            raise RuntimeError("boom")

    vol = SmileVol(smile=(.5, -.000001, 84500.))
    trader = make_trader(tmp_path, vol=vol)
    assert trader.scan() is not None
    assert "deribit_smiles" not in events(tmp_path, MARKS_JSONL)[0]

    capture = RecordingCapture()
    collector = ResearchCollector(
        _config(),
        scanner=FakeScanner([market()]),
        vol_surfaces={"btc": vol, "eth": BrokenVol()},
        capture=capture,
        spot_source=_spot_source,
    )
    assert collector.capture_once()

    (research,) = capture.submitted
    assert research["deribit_smiles"]["btc"]["rows"] is DERIBIT_ROWS
    assert research["deribit_smiles"]["eth"] == {"status": "error", "error_type": "RuntimeError"}
