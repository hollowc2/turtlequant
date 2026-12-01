"""Polygon CTF / owner Deposit Wallet path, using the official WALLET API.

No SecureClient.create: it can deploy/approve implicitly. No arbitrary calls or
permissions changes. eth-account/eth-abi are already CLOB dependencies. Protocol
V2 and legacy wallet types fail closed until their proofs are implemented.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import time
from datetime import datetime
from decimal import Decimal

import requests
from eth_abi import decode, encode
from eth_account import Account
from eth_account.messages import encode_typed_data
from eth_utils import keccak

from .history import load_history

CTF = "0x4D97DCd97eC945f40cF65F87097ACe5EA0476045"
PUSD = "0xC011a7E12a19f7B1f670d46F03B03f3342E82DFB"
USDCE = "0x2791Bca1f2de4661ED88A30C99A7a9449Aa84174"
ADAPTER = "0xAdA100Db00Ca00073811820692005400218FcE1f"
NEG_ADAPTER = "0xadA2005600Dec949baf300f4C6120000bDB6eAab"
NEG_RISK = "0xd91E80cF2E7be2e162c6513ceD06f1dD0dA35296"
FACTORY = "0x00000000000Fb5C9ADea0298D729A0CB3823Cc07"
ZERO = "0x" + "00" * 20
ZERO32 = bytes(32)
RELAYER = "https://relayer-v2.polymarket.com"


def topic(signature):
    return "0x" + keccak(text=signature).hex()


TRANSFER = topic("Transfer(address,address,uint256)")
SINGLE = topic("TransferSingle(address,address,address,uint256,uint256)")
BATCH = topic("TransferBatch(address,address,address,uint256[],uint256[])")
PAYOUT = topic("PayoutRedemption(address,address,bytes32,bytes32,uint256[],uint256)")


def base(value):
    scaled = Decimal(str(value)) * 1_000_000
    rounded = int(scaled.to_integral_value())
    if abs(scaled - rounded) > Decimal("0.0001"):
        raise ValueError("amount has sub-base-unit precision")
    return rounded


def calldata(signature, types, args):
    return "0x" + (keccak(text=signature)[:4] + encode(types, args)).hex()


def token_flow(logs, token_id, wallet):
    """Net incoming ERC1155 units, including auto-redeemer batch transfers."""
    net = 0
    for log in logs:
        t = log["topics"]
        if (
            log["address"].lower() != CTF.lower()
            or not t
            or t[0] not in (SINGLE, BATCH)
        ):
            continue
        if t[0] == SINGLE:
            i, n = decode(["uint256", "uint256"], bytes.fromhex(log["data"][2:]))
            pairs = [(i, n)]
        else:
            ids, sizes = decode(
                ["uint256[]", "uint256[]"], bytes.fromhex(log["data"][2:])
            )
            pairs = zip(ids, sizes, strict=True)
        for i, n in pairs:
            if i == int(token_id):
                net += n * (
                    (t[3][-40:] == wallet[2:].lower())
                    - (t[2][-40:] == wallet[2:].lower())
                )
    return net


def cash_flow(logs, wallet):
    net = 0
    for log in logs:
        t = log["topics"]
        if log["address"].lower() == PUSD.lower() and len(t) == 3 and t[0] == TRANSFER:
            net += int(log["data"], 16) * (
                (t[2][-40:] == wallet[2:].lower()) - (t[1][-40:] == wallet[2:].lower())
            )
    return net


class DepositWalletChain:
    def __init__(self, state_dir, *, confirmations=64):
        self.state_dir = state_dir
        self.wallet = os.environ["POLYMARKET_FUNDER"]
        if int(os.getenv("POLYMARKET_SIGNATURE_TYPE", "0")) != 3:
            raise ValueError(
                "redemption requires owner Deposit Wallet signature type 3"
            )
        self.rpc_url = os.getenv(
            "POLYGON_RPC_URL", "https://polygon-bor-rpc.publicnode.com"
        )
        self.confirmations = max(64, confirmations)
        self.session = requests.Session()

    def rpc(self, method, params):
        try:
            r = self.session.post(
                self.rpc_url,
                json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params},
                timeout=20,
            )
            r.raise_for_status()
            body = r.json()
            if "error" in body:
                raise RuntimeError("RPC rejected request")
            return body["result"]
        except Exception:
            raise RuntimeError("Polygon RPC read failed") from None

    def call(
        self, target, signature, types=(), args=(), outputs=("uint256",), block="latest"
    ):
        data = self.rpc(
            "eth_call",
            [{"to": target, "data": calldata(signature, types, args)}, block],
        )
        return decode(outputs, bytes.fromhex(data[2:]))[0]

    def receipt(self, tx_hash):
        r = self.rpc("eth_getTransactionReceipt", [tx_hash])
        if not r:
            return None
        number = int(r["blockNumber"], 16)
        if int(self.rpc("eth_blockNumber", []), 16) - number < self.confirmations:
            return None
        block = self.rpc("eth_getBlockByNumber", [r["blockNumber"], False])
        if block["hash"].lower() != r["blockHash"].lower():
            return None
        r["confirmed_block_timestamp"] = int(block["timestamp"], 16)
        return r

    def inspect(self, pos):
        if int(self.rpc("eth_chainId", []), 16) != 137:
            raise ValueError("wrong chain")
        r = self.session.get(
            "https://gamma-api.polymarket.com/markets/" + pos.market_id, timeout=20
        )
        r.raise_for_status()
        m = r.json()
        if m.get("version") not in (None, "v1"):
            raise ValueError("Protocol V2 requires a different position proof")
        ids = m["clobTokenIds"]
        ids = json.loads(ids) if isinstance(ids, str) else ids
        prices = m["outcomePrices"]
        prices = json.loads(prices) if isinstance(prices, str) else prices
        index = 0 if pos.outcome == "YES" else 1
        if (
            m["conditionId"].lower() != pos.condition_id.lower()
            or str(ids[index]) != pos.token_id
        ):
            raise ValueError("market/token identity mismatch")
        condition = bytes.fromhex(pos.condition_id[2:])
        final_block = hex(int(self.rpc("eth_blockNumber", []), 16) - self.confirmations)
        resolution_block = self.rpc("eth_getBlockByNumber", [final_block, False])
        denominator = self.call(
            CTF,
            "payoutDenominator(bytes32)",
            ["bytes32"],
            [condition],
            block=final_block,
        )
        if not m.get("closed") or not denominator:
            return None
        numerator = self.call(
            CTF,
            "payoutNumerators(bytes32,uint256)",
            ["bytes32", "uint256"],
            [condition, index],
            block=final_block,
        )
        price = Decimal(numerator) / denominator
        if abs(price - Decimal(str(prices[index]))) > Decimal(
            "0.000001"
        ) or price != Decimal(str(pos.resolution_price)):
            raise ValueError("resolution mismatch")
        collateral = USDCE
        if m.get("negRisk"):
            collateral = self.call(NEG_RISK, "wcol()", outputs=["address"])
        collection = self.call(
            CTF,
            "getCollectionId(bytes32,bytes32,uint256)",
            ["bytes32", "bytes32", "uint256"],
            [ZERO32, condition, 1 << index],
            ["bytes32"],
        )
        derived = self.call(
            CTF,
            "getPositionId(address,bytes32)",
            ["address", "bytes32"],
            [collateral, collection],
        )
        if str(derived) != pos.token_id:
            raise ValueError("CTF collateral/position identity mismatch")
        balance = self.call(
            CTF,
            "balanceOf(address,uint256)",
            ["address", "uint256"],
            [self.wallet, int(pos.token_id)],
        )
        shares = base(pos.token_size)
        if balance not in (0, shares):
            raise ValueError("partial/excess wallet balance; reconcile inventory first")
        return {
            "wallet": self.wallet,
            "chain_id": 137,
            "target": NEG_ADAPTER if m.get("negRisk") else ADAPTER,
            "collateral": PUSD,
            "ctf_collateral": collateral,
            "balance_base": balance,
            "shares_base": shares,
            "expected_base": shares * numerator // denominator,
            "condition_id": pos.condition_id,
            "index_set": 1 << index,
            "resolution_block": final_block,
            "resolution_block_hash": resolution_block["hash"],
            "numerator": numerator,
            "denominator": denominator,
        }

    def activity_hashes(self, pos):
        cursor = None
        seen = set()
        for _ in range(100):
            params = {"user": self.wallet, "limit": 100}
            if cursor:
                params["cursor"] = cursor
            r = self.session.get(
                "https://data-api.polymarket.com/v2/activity", params=params, timeout=20
            )
            r.raise_for_status()
            body = r.json()
            for item in body["data"]:
                if (
                    item["proxy_wallet"].lower() == self.wallet.lower()
                    and item["type"] == "REDEEM"
                    and item["condition_id"].lower() == pos.condition_id.lower()
                ):
                    yield item["transaction_hash"]
            page = body["pagination"]
            if not page["has_more"]:
                return
            cursor = page["next_cursor"]
            if not cursor or cursor in seen:
                raise ValueError("activity pagination did not advance")
            seen.add(cursor)
        raise ValueError("activity pagination limit exceeded")

    def entry_fee(self, pos):
        orders = [
            e
            for e in load_history(self.state_dir)
            if e.get("event") == "order"
            and e.get("market_id") == pos.market_id
            and e.get("side") == "BUY"
            and e.get("success")
        ]
        hashes = list(
            dict.fromkeys(
                h
                for e in orders
                for h in e.get("raw", {}).get("transactionsHashes", [])
            )
        )
        if not hashes:
            if pos.entry_fee_usd is not None:
                return base(pos.entry_fee_usd), []
            raise ValueError(
                "actual entry fee missing; reconcile fills before settlement"
            )
        receipts = [self.receipt(h) for h in hashes]
        if any(not r or int(r["status"], 16) != 1 for r in receipts):
            raise ValueError("entry receipt unavailable")
        shares = sum(token_flow(r["logs"], pos.token_id, self.wallet) for r in receipts)
        debit = -sum(cash_flow(r["logs"], self.wallet) for r in receipts)
        # Historical partial exits need separate allocation; never infer a fee.
        if shares != base(pos.token_size) or debit < base(pos.size_usd):
            raise ValueError("entry receipt inventory/cost mismatch")
        return debit - base(pos.size_usd), hashes

    def confirm(self, pos, plan, row):
        if plan["expected_base"] == 0 and plan["balance_base"] > 0:
            fee, hashes = self.entry_fee(pos)
            return {
                "payout_base": 0,
                "entry_fee_base": fee,
                "entry_tx_hashes": hashes,
                "wallet": self.wallet,
                "chain_id": 137,
                "proof_kind": "onchain_loser",
                "resolution_block": plan["resolution_block"],
                "resolution_block_hash": plan["resolution_block_hash"],
                "numerator": 0,
                "denominator": plan["denominator"],
            }
        hashes = [a.get("tx_hash") for a in row["attempts"] if a.get("tx_hash")]
        if plan["balance_base"] == 0:
            hashes += list(self.activity_hashes(pos))
        for h in dict.fromkeys(hashes):
            r = self.receipt(h)
            if not r or int(r["status"], 16) != 1:
                continue
            if (
                r["confirmed_block_timestamp"]
                < datetime.fromisoformat(pos.opened_at).timestamp()
            ):
                continue
            # CTF event binds payout to this condition. Wallet transfer binds
            # inventory to this owner, even when AutoRedeemer batches wallets.
            matched = False
            for log in r["logs"]:
                if log["address"].lower() == CTF.lower() and log["topics"][0] == PAYOUT:
                    condition, _, _ = decode(
                        ["bytes32", "uint256[]", "uint256"],
                        bytes.fromhex(log["data"][2:]),
                    )
                    matched |= condition.hex() == pos.condition_id[2:].lower()
            payout = cash_flow(r["logs"], self.wallet)
            if (
                matched
                and token_flow(r["logs"], pos.token_id, self.wallet)
                == -plan["shares_base"]
                and payout == plan["expected_base"]
                and plan["balance_base"] == 0
            ):
                fee, entry_hashes = self.entry_fee(pos)
                return {
                    "tx_hash": h,
                    "block_number": int(r["blockNumber"], 16),
                    "block_hash": r["blockHash"],
                    "payout_base": payout,
                    "entry_fee_base": fee,
                    "entry_tx_hashes": entry_hashes,
                    "wallet": self.wallet,
                    "chain_id": 137,
                    "proof_kind": "receipt",
                    "paid_at_epoch": r["confirmed_block_timestamp"],
                    "gas_used": int(r["gasUsed"], 16),
                    "gas_payer": r["from"],
                    "effective_gas_price": int(r["effectiveGasPrice"], 16),
                }
        return None

    def prepare(self, pos, plan):
        target = plan["target"]
        if (
            target not in (ADAPTER, NEG_ADAPTER)
            or plan["wallet"].lower() != self.wallet.lower()
        ):
            raise ValueError("unsupported target/wallet")
        account = Account.from_key(os.environ["POLYMARKET_PRIVATE_KEY"])
        owner = self.call(self.wallet, "owner()", outputs=["address"])
        if owner.lower() != account.address.lower():
            raise ValueError("signer is not wallet owner")
        if not self.call(
            CTF,
            "isApprovedForAll(address,address)",
            ["address", "address"],
            [self.wallet, target],
            ["bool"],
        ):
            raise ValueError(
                "missing CTF adapter approval; operator authorization required"
            )
        # Redeem only the tracked side; reject unsupported counterpart inventory.
        data = calldata(
            "redeemPositions(address,bytes32,bytes32,uint256[])",
            ["address", "bytes32", "bytes32", "uint256[]"],
            [PUSD, ZERO32, bytes.fromhex(pos.condition_id[2:]), [plan["index_set"]]],
        )
        self.rpc(
            "eth_call", [{"from": self.wallet, "to": target, "data": data}, "latest"]
        )
        return {
            "type": "WALLET",
            "from": account.address,
            "to": FACTORY,
            "nonce": str(self.call(self.wallet, "nonce()")),
            "metadata": f"TurtleQuant redeem {pos.market_id}",
            "depositWalletParams": {
                "depositWallet": self.wallet,
                "deadline": str(int(time.time()) + 600),
                "calls": [{"target": target, "value": "0", "data": data}],
            },
        }

    def submit(self, request):
        # Exact durable batch. No SDK retry that silently picks a new nonce.
        params = request["depositWalletParams"]
        typed = {
            "domain": {
                "name": "DepositWallet",
                "version": "1",
                "chainId": 137,
                "verifyingContract": self.wallet,
            },
            "types": {
                "Call": [
                    {"name": "target", "type": "address"},
                    {"name": "value", "type": "uint256"},
                    {"name": "data", "type": "bytes"},
                ],
                "Batch": [
                    {"name": "wallet", "type": "address"},
                    {"name": "nonce", "type": "uint256"},
                    {"name": "deadline", "type": "uint256"},
                    {"name": "calls", "type": "Call[]"},
                ],
            },
            "primaryType": "Batch",
            "message": {
                "wallet": self.wallet,
                "nonce": int(request["nonce"]),
                "deadline": int(params["deadline"]),
                "calls": params["calls"],
            },
        }
        signed = Account.from_key(os.environ["POLYMARKET_PRIVATE_KEY"]).sign_message(
            encode_typed_data(full_message=typed)
        )
        body = json.dumps(
            {**request, "signature": "0x" + signed.signature.hex()},
            separators=(",", ":"),
        )
        stamp = str(int(time.time()))
        secret = base64.urlsafe_b64decode(os.environ["POLY_BUILDER_SECRET"])
        signature = base64.urlsafe_b64encode(
            hmac.new(
                secret, (stamp + "POST/submit" + body).encode(), hashlib.sha256
            ).digest()
        ).decode()
        headers = {
            "POLY_BUILDER_API_KEY": os.environ["POLY_BUILDER_API_KEY"],
            "POLY_BUILDER_PASSPHRASE": os.environ["POLY_BUILDER_PASSPHRASE"],
            "POLY_BUILDER_TIMESTAMP": stamp,
            "POLY_BUILDER_SIGNATURE": signature,
            "Content-Type": "application/json",
        }
        r = self.session.post(
            RELAYER + "/submit", data=body, headers=headers, timeout=20, allow_redirects=False
        )
        r.raise_for_status()
        result = r.json()
        return {
            "transaction_id": result["transactionID"],
            "tx_hash": result.get("transactionHash", ""),
        }

    def poll(self, row):
        h = row.get("tx_hash")
        receipt = self.receipt(h) if h else None
        if not receipt and row.get("transaction_id"):
            path = "/v1/account/transactions/" + row["transaction_id"]
            stamp = str(int(time.time()))
            secret = base64.urlsafe_b64decode(os.environ["POLY_BUILDER_SECRET"])
            signature = base64.urlsafe_b64encode(
                hmac.new(
                    secret, (stamp + "GET" + path).encode(), hashlib.sha256
                ).digest()
            ).decode()
            r = self.session.get(
                RELAYER + path,
                headers={
                    "POLY_BUILDER_API_KEY": os.environ["POLY_BUILDER_API_KEY"],
                    "POLY_BUILDER_PASSPHRASE": os.environ["POLY_BUILDER_PASSPHRASE"],
                    "POLY_BUILDER_TIMESTAMP": stamp,
                    "POLY_BUILDER_SIGNATURE": signature,
                },
                timeout=20,
                allow_redirects=False,
            )
            r.raise_for_status()
            data = r.json()
            h = data.get("transaction_hash") or h
            receipt = self.receipt(h) if h else None
        expired_unused = False
        request = row.get("request")
        if not receipt and request:
            head = int(self.rpc("eth_blockNumber", []), 16)
            final_block = hex(head - self.confirmations)
            block = self.rpc("eth_getBlockByNumber", [final_block, False])
            deadline = int(request["depositWalletParams"]["deadline"])
            if int(block["timestamp"], 16) > deadline:
                reserved = int(request["nonce"])
                expired_unused = (
                    self.call(self.wallet, "nonce()", block=final_block) == reserved
                    and self.call(self.wallet, "nonce()") == reserved
                )
        return {
            "tx_hash": h,
            "failed": bool(receipt and int(receipt["status"], 16) == 0)
            or expired_unused,
        }
