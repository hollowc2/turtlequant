from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from turtlequant.history import load_history
from turtlequant.position_manager import PositionManager, make_position
from turtlequant.redemption import RedemptionLifecycle
from turtlequant.redemption_chain import DepositWalletChain, base, cash_flow, token_flow
from turtlequant.risk_controls import RiskControls
from turtlequant.state_lock import StateLock

WALLET = "0xfe506Aed6F252004b9E74b78CB314f9bDec57828"
TOKEN = "73688107762857402124697325163303082759218725560832395283483121244768939937405"
CONDITION = "0x215898981a482d275f91f8f9523f9cf7d582be172557e0c953f265a54936878a"


class Chain:
    def __init__(self):
        self.balance = 20_000_000
        self.paid = False
        self.sends = 0
        self.failed = False
        self.timeout = False
        self.rpc_down = False
        self.payout = 20_000_000

    def inspect(self, pos):
        if self.rpc_down:
            raise RuntimeError("RPC unavailable")
        return {"balance_base": self.balance, "expected_base": self.payout}

    def confirm(self, pos, plan, row):
        if self.paid or self.payout == 0:
            return {
                "payout_base": self.payout,
                "entry_fee_base": 100_000,
                "tx_hash": "0xconfirmed",
            }

    def prepare(self, pos, plan):
        return {"nonce": self.sends, "calls": ["redeem"]}

    def submit(self, request):
        self.sends += 1
        if self.timeout:
            raise TimeoutError()
        return {"transaction_id": "id", "tx_hash": "0xtx"}

    def poll(self, row):
        return {"failed": self.failed}


def setup_state(path):
    mgr = PositionManager(
        starting_nav=100, positions_file=path / "turtlequant-positions.json"
    )
    p = make_position(
        "m",
        "question",
        "btc",
        100,
        datetime.now(UTC) - timedelta(days=1),
        "barrier",
        "1",
        0.5,
        10,
        0.7,
    )
    mgr.open_position(p)
    mgr.mark_pending_redemption("m", 1)
    return mgr, RiskControls(path, 100), Chain()


def restart(path, backend):
    mgr = PositionManager(positions_file=path / "turtlequant-positions.json")
    risk = RiskControls.load(path, mgr.marked_equity())
    return RedemptionLifecycle(path, mgr, risk, backend)


def test_submission_does_not_credit_then_confirmed_payout_once(tmp_path):
    mgr, risk, chain = setup_state(tmp_path)
    life = RedemptionLifecycle(tmp_path, mgr, risk, chain)
    assert life.step(mgr.get_position("m"), execute=True) == "submitted"
    assert mgr.current_nav == 100
    chain.paid, chain.balance = True, 0
    life = restart(tmp_path, chain)
    assert life.run(execute=True) == {"m": "accounted"}
    assert life.positions.current_nav == pytest.approx(109.9)
    assert life.positions.total_pnl == pytest.approx(9.9)
    assert chain.sends == 1
    restart(tmp_path, chain).run(execute=True)
    assert len(load_history(tmp_path)) == 1


def test_external_redemption_reconciles_without_submission(tmp_path):
    mgr, risk, chain = setup_state(tmp_path)
    chain.paid, chain.balance = True, 0
    life = RedemptionLifecycle(tmp_path, mgr, risk, chain)
    assert life.run() == {"m": "accounted"}
    assert chain.sends == 0
    assert mgr.current_nav == pytest.approx(109.9)


def test_zero_balance_without_receipt_is_not_paid(tmp_path):
    mgr, risk, chain = setup_state(tmp_path)
    chain.balance = 0
    life = RedemptionLifecycle(tmp_path, mgr, risk, chain)
    assert life.run(execute=True) == {"m": "missing_tokens_without_payout_proof"}
    assert mgr.current_nav == 100 and chain.sends == 0


def test_reverted_receipt_backoff_then_retry(tmp_path, monkeypatch):
    mgr, risk, chain = setup_state(tmp_path)
    life = RedemptionLifecycle(tmp_path, mgr, risk, chain)
    life.run(execute=True)
    chain.failed = True
    assert life.run(execute=True) == {"m": "failed"}
    assert life.run(execute=True) == {"m": "backoff"}
    monkeypatch.setattr("turtlequant.redemption.time.time", lambda: 10**12)
    chain.failed = False
    assert life.run(execute=True) == {"m": "submitted"}
    assert chain.sends == 2 and mgr.current_nav == 100


def test_ambiguous_send_survives_restart_without_duplicate(tmp_path):
    mgr, risk, chain = setup_state(tmp_path)
    chain.timeout = True
    life = RedemptionLifecycle(tmp_path, mgr, risk, chain)
    assert life.run(execute=True)["m"].startswith("blocked:")
    life = restart(tmp_path, chain)
    assert life.run(execute=True) == {"m": "ambiguous"}
    assert chain.sends == 1
    chain.paid, chain.balance = True, 0
    assert restart(tmp_path, chain).run() == {"m": "accounted"}
    assert len(load_history(tmp_path)) == 1


@pytest.mark.parametrize(
    "crash_at", ["sending", "confirmed", "positions", "risk", "history"]
)
def test_crash_recovery_each_durable_boundary(tmp_path, monkeypatch, crash_at):
    mgr, risk, chain = setup_state(tmp_path)
    life = RedemptionLifecycle(tmp_path, mgr, risk, chain)
    chain.paid = crash_at != "sending"
    original_write = life.write

    def write(key, row):
        original_write(key, row)
        if row["status"] == crash_at:
            raise KeyboardInterrupt()

    monkeypatch.setattr(life, "write", write)
    if crash_at in ("positions", "risk", "history"):
        target, attr = {
            "positions": (mgr, "_save"),
            "risk": (risk, "save"),
            "history": (
                __import__("turtlequant.redemption", fromlist=["x"]),
                "append_history_once",
            ),
        }[crash_at]
        original = getattr(target, attr)

        def crash(*args, **kwargs):
            original(*args, **kwargs)
            raise KeyboardInterrupt()

        monkeypatch.setattr(target, attr, crash)
    with pytest.raises(KeyboardInterrupt):
        life.step(mgr.get_position("m"), execute=True)
    monkeypatch.undo()
    life = restart(tmp_path, chain)
    if crash_at == "sending":
        assert life.run(execute=True) == {"m": "sending"}
        assert chain.sends == 0
        chain.paid = True
    life.run(execute=True)
    life = restart(tmp_path, chain)
    assert life.positions.current_nav == pytest.approx(109.9)
    assert len(load_history(tmp_path)) == 1


def test_loser_records_loss_once_without_transaction(tmp_path):
    mgr, risk, chain = setup_state(tmp_path)
    mgr.mark_pending_redemption("m", 0)
    chain.payout = 0
    life = RedemptionLifecycle(tmp_path, mgr, risk, chain)
    assert life.run(execute=True) == {"m": "accounted"}
    life = restart(tmp_path, chain)
    assert life.risk.daily_realized_loss == pytest.approx(10.1)
    assert life.positions.current_nav == pytest.approx(89.9)
    assert chain.sends == 0


def test_rpc_failure_never_submits(tmp_path):
    mgr, risk, chain = setup_state(tmp_path)
    chain.rpc_down = True
    life = RedemptionLifecycle(tmp_path, mgr, risk, chain)
    life.run(execute=True)
    assert chain.sends == 0 and mgr.current_nav == 100
    chain.rpc_down = False
    assert life.run(execute=True) == {"m": "submitted"}


def test_writer_lock_prevents_concurrent_operator(tmp_path):
    with StateLock(tmp_path):
        with pytest.raises(RuntimeError, match="in use"):
            StateLock(tmp_path)


@pytest.fixture
def receipt():
    return json.loads(
        (Path(__file__).parent / "fixtures/redemption_receipt.json").read_text()
    )


def test_real_autoredeemer_receipt_confirms_measured_payout(
    tmp_path, monkeypatch, receipt
):
    monkeypatch.setenv("POLYMARKET_FUNDER", WALLET)
    monkeypatch.setenv("POLYMARKET_SIGNATURE_TYPE", "3")
    backend = DepositWalletChain(tmp_path)
    pos = make_position(
        "7043499",
        "q",
        "btc",
        67500,
        datetime.now(UTC),
        "barrier",
        "1",
        0.77,
        5.579999,
        0.8,
        token_size=7.246752,
        condition_id=CONDITION,
        outcome="NO",
        no_token_id=TOKEN,
    )
    receipt["confirmed_block_timestamp"] = 1796101892
    pos.opened_at = "2026-11-23T04:30:41.861760+00:00"
    monkeypatch.setattr(backend, "receipt", lambda h: receipt)
    monkeypatch.setattr(
        backend, "activity_hashes", lambda p: [receipt["transactionHash"]]
    )
    monkeypatch.setattr(backend, "entry_fee", lambda p: (12830, ["entry"]))
    proof = backend.confirm(
        pos,
        {"expected_base": 7246752, "balance_base": 0, "shares_base": 7246752},
        {"attempts": []},
    )
    assert proof["payout_base"] == 7246752
    assert proof["entry_fee_base"] == 12830
    assert token_flow(receipt["logs"], TOKEN, WALLET) == -7246752
    assert cash_flow(receipt["logs"], WALLET) == 7246752
    # An unrelated transfer, partial redemption, or batched second wallet payout
    # cannot be credited to this claim.
    assert (
        backend.confirm(
            pos,
            {"expected_base": 7246753, "balance_base": 0, "shares_base": 7246752},
            {"attempts": []},
        )
        is None
    )
    assert (
        backend.confirm(
            pos,
            {"expected_base": 7246752, "balance_base": 1, "shares_base": 7246752},
            {"attempts": []},
        )
        is None
    )


def test_receipt_requires_finality_and_canonical_block(tmp_path, monkeypatch, receipt):
    monkeypatch.setenv("POLYMARKET_FUNDER", WALLET)
    monkeypatch.setenv("POLYMARKET_SIGNATURE_TYPE", "3")
    backend = DepositWalletChain(tmp_path)
    block = int(receipt["blockNumber"], 16)

    def rpc(method, params):
        return {
            "eth_getTransactionReceipt": receipt,
            "eth_blockNumber": hex(block + 63),
            "eth_getBlockByNumber": {"hash": receipt["blockHash"]},
        }[method]

    monkeypatch.setattr(backend, "rpc", rpc)
    assert backend.receipt("hash") is None
    monkeypatch.setattr(
        backend,
        "rpc",
        lambda m, p: (
            hex(block + 100)
            if m == "eth_blockNumber"
            else ({"hash": "0xreorg"} if m == "eth_getBlockByNumber" else receipt)
        ),
    )
    assert backend.receipt("hash") is None


def test_base_units_remain_exact():
    assert base(7.246752) == 7246752
    with pytest.raises(ValueError):
        base(1.1234567)


def test_expired_batch_only_retries_with_finalized_unused_nonce(tmp_path, monkeypatch):
    monkeypatch.setenv("POLYMARKET_FUNDER", WALLET)
    monkeypatch.setenv("POLYMARKET_SIGNATURE_TYPE", "3")
    backend = DepositWalletChain(tmp_path)
    row = {"request": {"nonce": "2", "depositWalletParams": {"deadline": "1000"}}}
    monkeypatch.setattr(
        backend,
        "rpc",
        lambda m, p: "0x10000" if m == "eth_blockNumber" else {"timestamp": hex(1001)},
    )
    monkeypatch.setattr(backend, "call", lambda *a, **kw: 2)
    assert backend.poll(row)["failed"]
    monkeypatch.setattr(backend, "call", lambda *a, **kw: 3)
    assert not backend.poll(row)["failed"]
    monkeypatch.setattr(backend, "call", lambda *a, **kw: 2)
    monkeypatch.setattr(
        backend,
        "rpc",
        lambda m, p: "0x10000" if m == "eth_blockNumber" else {"timestamp": hex(999)},
    )
    assert not backend.poll(row)["failed"]


def test_prepared_crash_can_send_but_never_repeats_sending_marker(
    tmp_path, monkeypatch
):
    mgr, risk, chain = setup_state(tmp_path)
    life = RedemptionLifecycle(tmp_path, mgr, risk, chain)
    original = life.write

    def crash(key, row):
        original(key, row)
        if row["status"] == "prepared":
            raise KeyboardInterrupt()

    monkeypatch.setattr(life, "write", crash)
    with pytest.raises(KeyboardInterrupt):
        life.run(execute=True)
    assert chain.sends == 0
    assert restart(tmp_path, chain).run(execute=True) == {"m": "submitted"}
    assert restart(tmp_path, chain).run(execute=True) == {"m": "submitted"}
    assert chain.sends == 1


def test_torn_history_tail_replays_one_complete_event(tmp_path):
    from turtlequant.history import append_history_once

    event = {"event_id": "claim", "event": "close"}
    path = tmp_path / "turtlequant-history.jsonl"
    path.write_text('{"event":"open"}\n{"event_id":"cl')
    append_history_once(tmp_path, event)
    append_history_once(tmp_path, event)
    assert len(load_history(tmp_path)) == 2
    path.write_text(path.read_text().rstrip("\n"))
    append_history_once(tmp_path, event)
    assert path.read_bytes().endswith(b"\n")
    assert len(load_history(tmp_path)) == 2


def test_adapter_plan_is_unsigned_single_side_call(tmp_path, monkeypatch):
    from eth_abi import decode
    from turtlequant.redemption_chain import ADAPTER, PUSD, FACTORY
    from types import SimpleNamespace

    monkeypatch.setenv("POLYMARKET_FUNDER", WALLET)
    monkeypatch.setenv("POLYMARKET_SIGNATURE_TYPE", "3")
    monkeypatch.setenv("POLYMARKET_PRIVATE_KEY", "unused")
    backend = DepositWalletChain(tmp_path)
    monkeypatch.setattr(
        "turtlequant.redemption_chain.Account.from_key",
        lambda k: SimpleNamespace(address=WALLET),
    )
    monkeypatch.setattr(
        backend,
        "call",
        lambda target, sig, *a, **kw: (
            WALLET
            if sig == "owner()"
            else (True if sig.startswith("isApproved") else 2)
        ),
    )
    simulations = []
    monkeypatch.setattr(backend, "rpc", lambda m, p: simulations.append((m, p)) or "0x")
    request = backend.prepare(
        SimpleNamespace(condition_id=CONDITION, market_id="7043499"),
        {"target": ADAPTER, "wallet": WALLET, "index_set": 2},
    )
    assert request["nonce"] == "2" and request["to"] == FACTORY
    assert "signature" not in request
    call = request["depositWalletParams"]["calls"][0]
    assert call["target"] == ADAPTER and call["value"] == "0"
    collateral, parent, condition, indexes = decode(
        ["address", "bytes32", "bytes32", "uint256[]"], bytes.fromhex(call["data"][10:])
    )
    assert collateral.lower() == PUSD.lower() and parent == bytes(32)
    assert condition.hex() == CONDITION[2:] and indexes == (2,)
    assert simulations[0][0] == "eth_call"


def test_inspection_rejects_new_protocol_and_wrong_token(tmp_path, monkeypatch):
    from types import SimpleNamespace

    monkeypatch.setenv("POLYMARKET_FUNDER", WALLET)
    monkeypatch.setenv("POLYMARKET_SIGNATURE_TYPE", "3")
    backend = DepositWalletChain(tmp_path)
    monkeypatch.setattr(backend, "rpc", lambda *a: "0x89")
    market = {"version": "v2"}
    monkeypatch.setattr(
        backend.session,
        "get",
        lambda *a, **kw: SimpleNamespace(
            raise_for_status=lambda: None, json=lambda: market
        ),
    )
    pos = SimpleNamespace(
        market_id="7043499", outcome="NO", token_id=TOKEN, condition_id=CONDITION
    )
    with pytest.raises(ValueError, match="Protocol V2"):
        backend.inspect(pos)
    market.update(
        version="v1",
        clobTokenIds=["1", "2"],
        outcomePrices=["0", "1"],
        conditionId=CONDITION,
    )
    with pytest.raises(ValueError, match="identity"):
        backend.inspect(pos)


def test_exact_break_even_is_not_reestimated_as_legacy_fees():
    from turtlequant.history import effective_close_pnl

    assert (
        effective_close_pnl(
            {"size_usd": 10, "yes_price": 0.5},
            {"pnl": 0, "payout_base": 10_000_000, "yes_price": 0.5},
        )
        == 0
    )


def test_submission_persists_relayer_id_without_hash_using_documented_batch(
    tmp_path, monkeypatch
):
    from types import SimpleNamespace
    import base64
    from turtlequant.redemption_chain import ADAPTER, FACTORY, calldata, PUSD

    monkeypatch.setenv("POLYMARKET_FUNDER", WALLET)
    monkeypatch.setenv("POLYMARKET_SIGNATURE_TYPE", "3")
    for name, value in [
        ("POLYMARKET_PRIVATE_KEY", "unused"),
        ("POLY_BUILDER_API_KEY", "test"),
        ("POLY_BUILDER_SECRET", base64.urlsafe_b64encode(b"test").decode()),
        ("POLY_BUILDER_PASSPHRASE", "test"),
    ]:
        monkeypatch.setenv(name, value)
    backend = DepositWalletChain(tmp_path)
    # No real key or cryptographic transaction signature is used by this test.
    signed_messages = []
    monkeypatch.setattr(
        "turtlequant.redemption_chain.Account.from_key",
        lambda key: SimpleNamespace(
            sign_message=lambda msg: (
                signed_messages.append(msg) or SimpleNamespace(signature=bytes(65))
            )
        ),
    )
    data = calldata(
        "redeemPositions(address,bytes32,bytes32,uint256[])",
        ["address", "bytes32", "bytes32", "uint256[]"],
        [PUSD, bytes(32), bytes.fromhex(CONDITION[2:]), [2]],
    )
    request = {
        "type": "WALLET",
        "from": WALLET,
        "to": FACTORY,
        "nonce": "2",
        "metadata": "test",
        "depositWalletParams": {
            "depositWallet": WALLET,
            "deadline": "2000000000",
            "calls": [{"target": ADAPTER, "value": "0", "data": data}],
        },
    }
    sent = []
    monkeypatch.setattr(
        backend.session,
        "post",
        lambda url, **kwargs: (
            sent.append((url, kwargs))
            or SimpleNamespace(
                raise_for_status=lambda: None,
                json=lambda: {"transactionID": "durable-id", "state": "STATE_NEW"},
            )
        ),
    )
    assert backend.submit(request) == {"transaction_id": "durable-id", "tx_hash": ""}
    body = json.loads(sent[0][1]["data"])
    assert (
        body["nonce"] == "2"
        and body["depositWalletParams"] == request["depositWalletParams"]
    )
    assert len(signed_messages) == 1
    monkeypatch.setattr(
        backend.session,
        "get",
        lambda url, **kwargs: SimpleNamespace(
            raise_for_status=lambda: None,
            json=lambda: {"transaction_hash": "0xabc", "state": "STATE_CONFIRMED"},
        ),
    )
    monkeypatch.setattr(backend, "receipt", lambda h: {"status": "0x0"})
    assert backend.poll({"transaction_id": "durable-id"}) == {
        "tx_hash": "0xabc",
        "failed": True,
    }


def test_partial_wallet_inventory_blocks_before_submission(tmp_path, monkeypatch):
    from types import SimpleNamespace

    monkeypatch.setenv("POLYMARKET_FUNDER", WALLET)
    monkeypatch.setenv("POLYMARKET_SIGNATURE_TYPE", "3")
    backend = DepositWalletChain(tmp_path)
    market = {
        "version": "v1",
        "clobTokenIds": ["1", TOKEN],
        "outcomePrices": ["0", "1"],
        "conditionId": CONDITION,
        "closed": True,
        "negRisk": False,
    }
    monkeypatch.setattr(
        backend.session,
        "get",
        lambda *a, **kw: SimpleNamespace(
            raise_for_status=lambda: None, json=lambda: market
        ),
    )
    monkeypatch.setattr(
        backend,
        "rpc",
        lambda m, p: (
            "0x89"
            if m == "eth_chainId"
            else ("0x10000" if m == "eth_blockNumber" else {"hash": "0xblock"})
        ),
    )

    def call(target, sig, *a, **kw):
        if sig.startswith("getPositionId"):
            return int(TOKEN)
        if sig.startswith("getCollectionId"):
            return bytes(32)
        return 1  # finalized winning resolution, but only one base unit left

    monkeypatch.setattr(backend, "call", call)
    pos = SimpleNamespace(
        market_id="7043499",
        outcome="NO",
        token_id=TOKEN,
        condition_id=CONDITION,
        token_size=7.246752,
        resolution_price=1,
    )
    with pytest.raises(ValueError, match="partial/excess"):
        backend.inspect(pos)


def test_retry_does_not_reuse_failed_attempt_identifiers(tmp_path, monkeypatch):
    mgr, risk, chain = setup_state(tmp_path)
    life = RedemptionLifecycle(tmp_path, mgr, risk, chain)
    life.run(execute=True)
    chain.failed = True
    life.run(execute=True)
    chain.failed = False
    chain.timeout = True
    monkeypatch.setattr("turtlequant.redemption.time.time", lambda: 10**12)
    life.run(execute=True)
    row = life.db.execute("SELECT data FROM redemption").fetchone()
    data = json.loads(row[0])
    assert data["status"] == "ambiguous"
    assert not data["tx_hash"] and not data["transaction_id"]
    assert data["attempts"][0]["tx_hash"] == "0xtx"
    assert restart(tmp_path, chain).run(execute=True) == {"m": "ambiguous"}
    assert chain.sends == 2
