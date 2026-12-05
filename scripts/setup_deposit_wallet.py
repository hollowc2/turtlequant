#!/usr/bin/env python3
# /// script
# requires-python = ">=3.11"
# dependencies = ["polymarket-client>=0.20.1", "web3>=6.0", "python-dotenv"]
# ///
"""Set up and move money through the signer's Polymarket deposit wallet.

Polymarket rejects orders from new plain EOAs ("maker address not allowed,
please use the deposit wallet flow"). The bot trades as signature type 3: the
EOA in POLYMARKET_PRIVATE_KEY signs, and the deposit wallet (a smart contract
at a deterministic address) holds the pUSD and is the order's maker. See
docs/DEPOSIT_WALLET_PLAN.md.

This script runs under its own `uv run` environment because `polymarket-client`
conflicts with `py-clob-client-v2` (the bot's dependency); never add it to the
bot's pyproject.

Subcommands (all idempotent; every money mover needs --yes):
    status                      addresses, deployed?, balances, v1/v2 approvals. No Builder key.
    deploy                      deploy the wallet through the relayer (gasless).
    fund --usd 1 --yes          pUSD transfer EOA -> deposit wallet (EOA pays POL).
    approve --yes               set the missing trading approvals (gasless).
    withdraw --usd 1 --yes      pUSD transfer deposit wallet -> EOA (gasless).

Usage:
    cd /opt/turtlequant-app
    set -a && source .env && set +a
    uv run scripts/setup_deposit_wallet.py status

Env: POLYMARKET_PRIVATE_KEY (signer), POLY_BUILDER_API_KEY / POLY_BUILDER_SECRET /
POLY_BUILDER_PASSPHRASE (deploy, approve, withdraw), POLYGON_RPC_URL (optional).
Never prints keys; only the host of the RPC URL.
"""

from __future__ import annotations

import argparse
import os
import sys
from urllib.parse import urlsplit

from dotenv import load_dotenv
from eth_account import Account
from web3 import Web3
from web3.middleware import ExtraDataToPOAMiddleware

load_dotenv()

PUSD = "0xC011a7E12a19f7B1f670d46F03B03f3342E82DFB"
PUSD_DECIMALS = 6
CTF = "0x4D97DCd97eC945f40cF65F87097ACe5EA0476045"
POSITION_MANAGER = "0x006F54F7f9A22e0000CC2AB60031000000ae9fEF"
EXCHANGE_V2 = "0xE111180000d2663C0091e4f400237545B87B996B"
NEG_RISK_EXCHANGE_V2 = "0xe2222d279d744050d28e00520010520000310F59"
EXCHANGE_V3 = "0xe3333700cA9d93003F00f0F71f8515005F6c00Aa"
ROUTER = "0x12121212006e4CD160D18e3f00711DA5c3372600"
CTF_ADAPTER = "0xAdA100Db00Ca00073811820692005400218FcE1f"
AUTO_REDEEMER = "0xa1200000d0002264C9a1698e001292D00E1b00af"
# What the bot needs, per docs.polymarket.com/migrate/polymarket-v2. CTF (v1)
# markets trade on the V2 exchanges; Protocol V2 markets trade on ExchangeV3,
# hold positions in PositionManager and redeem through Router or AutoRedeemer.
PUSD_SPENDERS = (
    ("CTF exchange (v1 BUY)", EXCHANGE_V2),
    ("neg-risk exchange (v1 BUY)", NEG_RISK_EXCHANGE_V2),
    ("ExchangeV3 (v2 BUY)", EXCHANGE_V3),
)
OPERATORS = (
    ("CTF", CTF, "CTF exchange (v1 SELL)", EXCHANGE_V2),
    ("CTF", CTF, "neg-risk exchange (v1 SELL)", NEG_RISK_EXCHANGE_V2),
    ("CTF", CTF, "CTF adapter (v1 redeem)", CTF_ADAPTER),
    ("CTF", CTF, "AutoRedeemer (v1 auto-redeem)", AUTO_REDEEMER),
    ("PositionManager", POSITION_MANAGER, "ExchangeV3 (v2 SELL)", EXCHANGE_V3),
    ("PositionManager", POSITION_MANAGER, "Router (v2 redeem)", ROUTER),
    ("PositionManager", POSITION_MANAGER, "AutoRedeemer (v2 auto-redeem)", AUTO_REDEEMER),
)
APPROVAL_ABI = [
    {
        "name": "allowance",
        "type": "function",
        "stateMutability": "view",
        "inputs": [
            {"name": "owner", "type": "address"},
            {"name": "spender", "type": "address"},
        ],
        "outputs": [{"name": "", "type": "uint256"}],
    },
    {
        "name": "isApprovedForAll",
        "type": "function",
        "stateMutability": "view",
        "inputs": [
            {"name": "owner", "type": "address"},
            {"name": "operator", "type": "address"},
        ],
        "outputs": [{"name": "", "type": "bool"}],
    },
]
DEFAULT_RPC = "https://polygon-bor-rpc.publicnode.com"
# A typo in --usd must not move the wallet's whole balance by accident.
DEFAULT_MAX_USD = 5.0

ERC20_ABI = [
    {
        "name": "balanceOf",
        "type": "function",
        "stateMutability": "view",
        "inputs": [{"name": "account", "type": "address"}],
        "outputs": [{"name": "", "type": "uint256"}],
    },
    {
        "name": "transfer",
        "type": "function",
        "stateMutability": "nonpayable",
        "inputs": [
            {"name": "to", "type": "address"},
            {"name": "amount", "type": "uint256"},
        ],
        "outputs": [{"name": "", "type": "bool"}],
    },
]


def die(message: str) -> None:
    print(f"error: {message}", file=sys.stderr)
    raise SystemExit(1)


def usd_to_base(usd: float) -> int:
    return round(usd * 10**PUSD_DECIMALS)


def base_to_usd(raw: int) -> float:
    return raw / 10**PUSD_DECIMALS


def check_amount(usd: float, max_usd: float) -> None:
    """Refuse non-positive amounts and anything above the per-call ceiling."""
    if usd <= 0:
        die("--usd must be positive")
    if usd > max_usd:
        die(f"--usd {usd} exceeds --max-usd {max_usd}; raise --max-usd to move more")


def private_key() -> str:
    key = os.getenv("POLYMARKET_PRIVATE_KEY", "")
    if not key:
        die("POLYMARKET_PRIVATE_KEY is not set")
    return key


def builder_key():
    from polymarket.auth import BuilderApiKey

    parts = [
        os.getenv("POLY_BUILDER_API_KEY", ""),
        os.getenv("POLY_BUILDER_SECRET", ""),
        os.getenv("POLY_BUILDER_PASSPHRASE", ""),
    ]
    if not all(parts):
        die(
            "POLY_BUILDER_API_KEY, POLY_BUILDER_SECRET and POLY_BUILDER_PASSPHRASE are "
            "required (polymarket.com -> Settings -> Builders)"
        )
    return BuilderApiKey(key=parts[0], secret=parts[1], passphrase=parts[2])


def web3_client() -> Web3:
    rpc = os.getenv("POLYGON_RPC_URL", DEFAULT_RPC)
    w3 = Web3(Web3.HTTPProvider(rpc))
    # Polygon is a proof-of-authority chain: its block extraData is longer than web3 expects.
    w3.middleware_onion.inject(ExtraDataToPOAMiddleware, layer=0)
    if not w3.is_connected():
        die(f"cannot reach the Polygon RPC at {urlsplit(rpc).netloc}")
    print(f"rpc host: {urlsplit(rpc).netloc}")
    return w3


def pusd_balance(w3: Web3, address: str) -> int:
    token = w3.eth.contract(address=Web3.to_checksum_address(PUSD), abi=ERC20_ABI)
    return token.functions.balanceOf(Web3.to_checksum_address(address)).call()


def derive_deposit_wallet(signer: str) -> str:
    """The signer's deposit wallet address, computed locally (CREATE2)."""
    from polymarket._internal.environment import get_environment_config
    from polymarket._internal.wallet import derive_beacon_deposit_wallet_address
    from polymarket.environments import PRODUCTION

    config = get_environment_config(PRODUCTION)
    return derive_beacon_deposit_wallet_address(signer, config.wallet_derivation)


def environment():
    """Production, with our RPC: the SDK's default RPC is blocked from helios."""
    import dataclasses

    from polymarket.environments import PRODUCTION, _create_environment

    rpc = os.getenv("POLYGON_RPC_URL", DEFAULT_RPC)
    config = dataclasses.replace(PRODUCTION._config, rpc_url=rpc)
    return _create_environment(name=PRODUCTION.name, config=config)


def secure_client():
    """An authenticated client for the deposit wallet. Deploys it if missing."""
    from polymarket import SecureClient

    return SecureClient.create(
        private_key=private_key(), api_key=builder_key(), environment=environment()
    )


def cmd_status(_args: argparse.Namespace) -> None:
    signer = Account.from_key(private_key()).address
    wallet = derive_deposit_wallet(signer)
    w3 = web3_client()
    code = w3.eth.get_code(Web3.to_checksum_address(wallet))
    print(f"signer (EOA):   {signer}")
    print(f"deposit wallet: {wallet}")
    print(f"deployed:       {len(code) > 0}")
    print(f"EOA pUSD:       ${base_to_usd(pusd_balance(w3, signer)):.6f}")
    print(f"wallet pUSD:    ${base_to_usd(pusd_balance(w3, wallet)):.6f}")
    print(f"EOA POL:        {w3.from_wei(w3.eth.get_balance(signer), 'ether'):.4f}")
    if code:
        print_approvals(w3, wallet)


def print_approvals(w3: Web3, wallet: str) -> None:
    """Read-only: the deposit wallet's trading and redemption approvals."""
    owner = Web3.to_checksum_address(wallet)
    pusd = w3.eth.contract(address=Web3.to_checksum_address(PUSD), abi=APPROVAL_ABI)
    missing = []
    for label, spender in PUSD_SPENDERS:
        allowance = pusd.functions.allowance(owner, Web3.to_checksum_address(spender)).call()
        print(f"pUSD allowance -> {label}: {'max' if allowance >= 2**255 else base_to_usd(allowance)}")
        if allowance == 0:
            missing.append(label)
    for ledger_name, ledger, label, operator in OPERATORS:
        token = w3.eth.contract(address=Web3.to_checksum_address(ledger), abi=APPROVAL_ABI)
        approved = token.functions.isApprovedForAll(owner, Web3.to_checksum_address(operator)).call()
        print(f"{ledger_name} operator -> {label}: {approved}")
        if not approved:
            missing.append(label)
    print(f"missing approvals: {missing or 'none'}")


def cmd_deploy(_args: argparse.Namespace) -> None:
    client = secure_client()
    try:
        print(f"deposit wallet ready: {client.wallet}")
        print(f"wallet type: {client.wallet_type}")
    finally:
        client.close()


def cmd_fund(args: argparse.Namespace) -> None:
    check_amount(args.usd, args.max_usd)
    if not args.yes:
        die("fund moves real pUSD; re-run with --yes")
    key = private_key()
    account = Account.from_key(key)
    wallet = derive_deposit_wallet(account.address)
    w3 = web3_client()
    if not w3.eth.get_code(Web3.to_checksum_address(wallet)):
        die("deposit wallet is not deployed yet; run `deploy` first")
    amount = usd_to_base(args.usd)
    if pusd_balance(w3, account.address) < amount:
        die("the EOA holds less pUSD than --usd")
    token = w3.eth.contract(address=Web3.to_checksum_address(PUSD), abi=ERC20_ABI)
    tx = token.functions.transfer(
        Web3.to_checksum_address(wallet), amount
    ).build_transaction(
        {
            "from": account.address,
            "nonce": w3.eth.get_transaction_count(account.address),
            "chainId": 137,
        }
    )
    signed = account.sign_transaction(tx)
    tx_hash = w3.eth.send_raw_transaction(signed.raw_transaction)
    receipt = w3.eth.wait_for_transaction_receipt(tx_hash, timeout=180)
    print(f"tx {tx_hash.hex()} status={receipt.status}")
    if receipt.status != 1:
        die("transfer reverted")
    print(f"wallet pUSD now: ${base_to_usd(pusd_balance(w3, wallet)):.6f}")


def cmd_approve(args: argparse.Namespace) -> None:
    if not args.yes:
        die("approve sends relayed transactions; re-run with --yes")
    client = secure_client()
    try:
        state = client.get_trading_approvals_state()
        print(f"missing approvals before: {state.missing}")
        client.setup_trading_approvals().wait()
        state = client.get_trading_approvals_state()
        print(f"missing approvals after:  {state.missing}")
        balance = client.get_balance_allowance(asset_type="COLLATERAL")
        print(f"CLOB collateral: ${base_to_usd(balance.balance):.6f}")
    finally:
        client.close()


def cmd_withdraw(args: argparse.Namespace) -> None:
    check_amount(args.usd, args.max_usd)
    if not args.yes:
        die("withdraw moves real pUSD; re-run with --yes")
    account = Account.from_key(private_key())
    client = secure_client()
    try:
        outcome = client.transfer_erc20(
            token_address=PUSD,
            recipient_address=account.address,
            amount=usd_to_base(args.usd),
        ).wait()
        print(f"relayed transfer confirmed: {outcome.transaction_hash}")
    finally:
        client.close()
    w3 = web3_client()
    print(f"EOA pUSD now: ${base_to_usd(pusd_balance(w3, account.address)):.6f}")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser(
        "status", help="addresses and balances, no Builder key"
    ).set_defaults(func=cmd_status)
    sub.add_parser("deploy", help="deploy the deposit wallet").set_defaults(
        func=cmd_deploy
    )
    for name, func in (("fund", cmd_fund), ("withdraw", cmd_withdraw)):
        p = sub.add_parser(name)
        p.add_argument("--usd", type=float, required=True)
        p.add_argument("--max-usd", type=float, default=DEFAULT_MAX_USD)
        p.add_argument("--yes", action="store_true")
        p.set_defaults(func=func)
    p = sub.add_parser("approve", help="set missing trading approvals")
    p.add_argument("--yes", action="store_true")
    p.set_defaults(func=cmd_approve)
    return parser


def main(argv: list[str] | None = None) -> None:
    args = build_parser().parse_args(argv)
    args.func(args)


if __name__ == "__main__":
    main()
