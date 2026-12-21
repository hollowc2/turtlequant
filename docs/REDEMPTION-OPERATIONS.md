# Live redemption operations

Status: **deployed to Helios on 2026-12-01 after explicit approval**.
The live bot uses `turtlequant:redemption-20261201`, image
`sha256:e97f236974b3293ec7856e56c20f6902a38c44cdb78b3d1cf442c4e04d75f82d`.
Receipt-only reconciliation removed market 7043499 with exactly one close.
The two historical adjustments below were also applied as separate, deduplicated
capital and P&L events. NAV and wallet cash agree at **$103.489293**; total trading
P&L is **$1.879293**, with no open positions. Submission remains disabled.
No blockchain transaction was signed/submitted or wallet permission changed.
The shadow bot, VPN and exporters were not restarted.

**Update 2026-12-21: the release archive is gone.**
`/opt/turtlequant-app/releases/redemption-20261201` was found deleted, at about
the time the older `turtlequant` images were pruned. Nobody remembers removing it.
Lost with it:
- the release manifest and the deployment/validation record;
- the operator scripts;
- the complete before/after live-state archives
  (`backups/redemption-20261201T180831Z`).

They can't be recovered. This document and the live `turtlequant-history.jsonl`
remain the record of the reconciliation. Live-state backups from 2026-12-06
onward are in `releases/accounting-20261206/backups` and later releases.

The directory now holds an empty placeholder `compose.live.yml`
(`services: {}`) and a README. The original override set only the live bot
image, which every later release sets again. The running live config was checked
and is identical without it, so the placeholder keeps the saved live Compose
chains working.

The investigation and rollout procedure below retain the predeployment evidence.
This replaces the draft REDEMPTION-DESIGN.md and the old two-script procedure.

## Finding and refreshed evidence

At 17:02:55 UTC on 2026-12-01, Polygon block 98292727, wallet
`0xfe506Aed6F252004b9E74b78CB314f9bDec57828` held **zero** of the NO
position for market 7043499. CTF payout denominator was 1, numerators [0, 1].
Gamma reported version v1, negRisk false, closed/resolved and prices [0, 1].
Wallet pUSD was 103489293 base units ($103.489293). The bot remained healthy.

Redemption had already happened at **05:11:32 UTC**, before the bot's
05:16:19 pending-redemption event. Transaction
[`0xae202a956050a60a18bffb88bcaa702984cb0cf4346e19ca86d758380ed0df60`](https://polygonscan.com/tx/0xae202a956050a60a18bffb88bcaa702984cb0cf4346e19ca86d758380ed0df60)
has status 1, block 98264272, block hash
`0x20f65ae5d7f0388bde906acc13b6015b46db2d5e472e1ec7c58d07df5d1b1fef`.
Its logs show:

- CTF transfers 7246752 NO units from this wallet to official AutoRedeemer
  `0xa1200000d0002264C9a1698e001292D00E1b00af`.
- CTF PayoutRedemption for condition
  `0x215898981a482d275f91f8f9523f9cf7d582be172557e0c953f265a54936878a`.
- pUSD mints 7246752 units to this wallet, with an AutoRedeemer event naming
  this wallet and condition. Gas is paid by the external transaction sender.

This is a batched external AutoRedeemer transaction, not a submission from
TurtleQuant. The current Data API v2 activity feed independently reports the
same redemption and has no remaining open positions. V1 endpoints return 410;
they must not be interpreted as an empty account. The fixture
`tests/fixtures/redemption_receipt.json` preserves public receipt fields and
relevant logs; unrelated wallet logs are omitted.

Root cause: Trader only detects Gamma resolution. It never checks external
redemption receipts. The operator sender and manual book clearer had no shared
journal, and the manual clearer accepted `--yes` without payment evidence.
Thus the recorded resolution is correct, but the outstanding claim is stale.
**No blockchain transaction is needed for this claim.**

## Cash trace and bookkeeping

The pUSD Transfer log scan covered blocks 97600000 through 98292776 in 10000-block
chunks, querying both incoming and outgoing wallet topics. All seven transfers:

1. Deposit test +$1 at block 97738112,
   `0xfbb3394e0dbcde323af74b65ad3383b76d7ba6e4235f298ba669f9255aeebcd9`.
2. Withdrawal test -$1 at block 97738127,
   `0xfee05ea75932367be05bf9ba5fdf6154b14776fe5097d494418b7e2ce157e184`.
3. Funding +$101.610000 at block 97739996,
   `0x39ede3946d56ef28fa559aaf607fb3acfc13fc468eef62afc1a3ff773b36a3bf`.
4. NO buy -$5.592829 at block 97801850,
   `0x5f09bded292c3c3c7bd91b57e60cf7bf5e23705a2e68eaa23643827e830433c1`.
   Gross cost $5.579999, measured cash fee $0.012830, 7.246752 shares received.
5. YES buy -$2.112180 at block 97824666,
   `0x2af6d6fdeffdf95e85a14a6c83c02d6a6c03c87cefdbe93a95fc83e8ef1c8bfa`.
   Gross cost $2.10, measured cash fee $0.012180, 5 shares received.
6. YES sell +$2.337550 at block 97827739,
   `0x2eb41d61b9ff62c82615dcaed955f44fa5827a74e94d0f1eb14f8d7f86f9c06e`.
   Gross proceeds $2.35, measured cash fee $0.012450, 5 shares delivered.
7. Redemption +$7.246752 at block 98264272, transaction above.

These sum exactly to $103.489293. External funding is not trading profit.
The pre-funding balance is addressed by the seven-transfer sum matching the
current on-chain balance exactly; no residual cash flow remains unexplained
inside this audit range. This does not audit the EOA's earlier funding origins.

The prior scale correction is documented in release fill-units-20261123:
CLOB decimal amounts were initially divided by 1e6. The retained pre-scale
backup confirms this. Current cost/shares and history's `corrected_from` rows
contain the proper amounts. The November 29 backup already has the current
$100.077555 NAV and $0.077555 realized P&L; the payout is not booked there.

The closed YES trade actually earned **$0.225370** after measured fees. The
bot booked $0.077555 using estimated fees, understating P&L by **$0.147815**.
The NO redemption earns **$1.653923** ($7.246752 − $5.579999 − $0.012830).
New lifecycle reconciliation therefore yields **NAV $101.731478**, total P&L
$1.731478, no position, one redeemed close event. This exact result was rehearsed
on a local copy of runtime state against read-only live RPC/API evidence.

Two separate historical adjustments were identified (now applied after approval):

- Capital +$1.610000: funding was $101.61, bookkeeping started at $100. This
  changes NAV, not realized P&L.
- Closed-trade fee correction +$0.147815: changes NAV and realized P&L and needs
  its own correction event referencing the YES buy/sell receipts.

After those separately reviewed and applied adjustments, NAV is **$103.489293**, total
trading P&L **$1.879293**. There is **no unexplained dollar residual** in this
trace. These adjustments must not be folded into redemption proceeds or an
invented profitable trade. Existing legacy trade fee estimation outside
redemption remains a separate issue; this change does not rewrite old closes.
`reconcile_nav.py` remains a rough diagnostic, not a cash-flow audit: adding a
stale redeemed claim to wallet cash would double-count it.

## Verified mechanism and dependencies

Official documentation checked December 1, 2026:

- [Wallets/auth and gasless WALLET batches](https://docs.polymarket.com/trading/wallets-auth)
- [Position redemption and collateral adapters](https://docs.polymarket.com/trading/positions/manage)
- [Current Polygon contracts](https://docs.polymarket.com/resources/contracts)
- [Data API v2 activity](https://docs.polymarket.com/api-reference/feeds/list-account-activity)

Deployment is Polygon **137**, signature type **3**, owner Deposit Wallet.
On-chain `owner()` matches signer `0xe9B7C15857a8a8DdFA63bF8dfb81410a1c4f3984`;
wallet nonce was 2. Spendable collateral is six-decimal **pUSD**
`0xC011a7E12a19f7B1f670d46F03B03f3342E82DFB`. This v1 CTF position is
internally backed by **USDC.e**, not pUSD: on-chain getCollectionId/getPositionId
reproduces the exact recorded token ID with USDC.e. The collateral adapter
converts the redemption to spendable pUSD. The old draft's direct pUSD-backed
CTF call would target the wrong position.

Supported submission: owner signs an EIP-712 DepositWallet/1 batch, chain 137,
verifying contract = wallet; fixed nonce/deadline; relayer `POST /submit`, type
WALLET, factory `0x00000000000Fb5C9ADea0298D729A0CB3823Cc07`. The call target is
standard CTF collateral adapter `0xAdA100Db00Ca00073811820692005400218FcE1f`
or negative-risk CTF collateral adapter
`0xadA2005600Dec949baf300f4C6120000bDB6eAab`, with zero native value.
`redeemPositions(pUSD, zero parent, conditionId, [held indexSet])` redeems only
the tracked side. Negative-risk position identity is checked using wrapped
collateral from the original NegRiskAdapter's `wcol()`.

Builder HMAC credentials authorize relayer submission. CTF operator approval
for the selected collateral adapter must already exist. The code checks it and
simulates the exact call; it never grants approvals, deploys a wallet, wraps,
or transfers unrelated collateral. Gasless submission costs this wallet no
POL/pUSD gas fee; record the actual gas payer/cost from the receipt. If relayer
access or approval is missing, stop for operator review rather than changing
permissions. The known claim needs neither submission nor an approval change.

The installed/inspected unified `polymarket-client==0.20.1` implements the same
batch domain/fields, API envelope and CTF-adapter ABI. Its convenience sender
can fetch fresh nonces during retries and SecureClient.create can deploy; those
are unsuitable for this journal. It also conflicts with the bot's CLOB SDK.
The implementation uses the documented raw WALLET API with existing locked
eth-account 0.13.7 and eth-abi 5.2.0, now explicit project dependencies, without
installing the unified SDK into the bot.

## State machine and limits

The bot detects resolution as before; live positions stay pending until proof.
By default live reconciliation is enabled, but **submission defaults off**.
`--auto-redeem` explicitly authorizes submission and requires live mode.
Shadow/paper retain their existing local settlement behavior.

`turtlequant-redemptions.sqlite3` records every attempt's exact unsigned batch,
nonce, deadline, relayer ID and transaction hash. A sending marker is durable
before signing/sending. An RPC/API failure never implies zero tokens or payment.
Submission alone never changes NAV. Confirmation requires 64 blocks, a
canonical receipt block, receipt status 1, the expected condition's CTF payout,
exact wallet inventory outflow, zero remaining tracked balance, and exactly the
expected pUSD receipt inflow. AutoRedeemer multi-wallet batches are supported.
A zero token balance or wallet cash increase alone is insufficient.

Failed/reverted receipts retry after 5 minutes, doubling up to 6 hours. An
ambiguous send is not repeated. It reconciles by saved hashes or the paginated
v2 external activity feed. A missing-hash batch can retry only after its signed
deadline is behind a 64-block finalized timestamp and its wallet nonce is still
unused at both finalized and latest blocks. A consumed nonce without proof
stays blocked. Only one wallet batch can remain outstanding at a time.

The positions JSON atomically commits claim removal, measured P&L and a durable
outbox event. Risk and history project the stable event ID once, including after
restart/crash. The outbox is retained; keep it and the SQLite journal in backups.
The bot and operator writers share a lifetime advisory lock. Old images do not
honor this lock: **stop the old bot before using any operator writer**.

Losers settle from finalized on-chain zero payout without burning dust. Partial
or excess inventory, partial receipt outflow, mismatched payout, missing actual
entry fees, unknown protocol versions, other wallet signature types, or unresolved
receipts fail closed, retaining the position. CTF entry fees come from confirmed
BUY cash/inventory logs; previously partially exited claims need an audited fee
allocation first. External API outage or unavailable historical receipts may
require operator investigation.

### Protocol V2 markets

Since 2026-12-01 Polymarket creates new crypto markets on Protocol V2 (Gamma
`version: "v2"`). Gamma reports their settlement in `resolutionStatus`;
`umaResolutionStatus` stays null. The outcome id is Gamma's `positionIds` entry.
It encodes `[moduleId | … | outcomeIndex]`, and the padded `conditionId` equals
the position id with its outcome byte cleared. Only BinaryModule (module 1)
positions are supported. V2 neg-risk and combinatorial positions fail closed.

| | CTF (v1) | Protocol V2 |
| - | - | - |
| Ledger (ERC-1155) | ConditionalTokens `0x4D97…6045` | PositionManager `0x006F…9fEF` |
| Resolution (finalized block) | CTF `payoutDenominator`/`payoutNumerators` | BinaryModule `getResult(bytes31)`, denominator 1,000,000 |
| Payout event in proof | CTF `PayoutRedemption` for the condition | BinaryModule `PositionRedeemed` for the exact position id |
| Submission target | CTF/neg-risk adapter `redeemPositions` | Router `redeem(bytes31 condition, outcomeIndex, amount)` |
| Approval for submission | CTF `setApprovalForAll(adapter)` | PositionManager `setApprovalForAll(Router)` |

AutoRedeemer `0xa120…00af` redeems both systems for approved holders. The
deposit wallet approved it on PositionManager, with ExchangeV3 and Router, on
2026-11-22 (tx `0x25bd4541f56a57deb9810210e1d4da2ca35cd7237f781e677629f1148e2c11f5`).
`uv run scripts/setup_deposit_wallet.py status` lists every v1 and v2 approval.
`tests/fixtures/redemption_receipt_v2.json` is a real batched V2 AutoRedeemer
receipt (20 holders, one position). Confirmation pays only the tracked wallet.

V2 confirmation applies the same rules as v1. The receipt must be finalized
and canonical with status 1. It must carry a BinaryModule `PositionRedeemed`
for the position. The wallet's PositionManager outflow must equal the
tracked shares and its pUSD inflow must equal `shares * result / 1e6`. The
remaining balance must be zero. V2 entry fees come from PositionManager inflow
and pUSD outflow in the BUY receipts. No V2 BUY receipt from this wallet has
been checked yet, so the first V2 claim may block on "entry receipt
inventory/cost mismatch" until an operator reviews it.

## Operator commands

Read-only, no signing or state changes:

```bash
python scripts/redemptions.py --state-dir /app/state plan --market 7043499
```

Plan shows the exact target, expected payout, required existing approval, and
unsigned simulated call when tokens remain. For this claim it returns a
confirmed proof and `unsigned_request: null`.

After explicit approval and with bot stopped, local ledger reconciliation only:

```bash
python scripts/redemptions.py --state-dir /app/state reconcile --market 7043499 --yes
```

For a future unclaimed market, obtain explicit approval for the displayed
purpose, target, calldata, expected payout, zero value, relayer fees and existing
permissions before `execute --market ID --yes`. Do not enable `--auto-redeem`
without separate approval. The old bulk sender and unverified `settle --yes`
are disabled.

## Approved rollout procedure

Baseline: Helios `billy@helios`, app `/opt/turtlequant-app`, Compose project
`turtlequant-live`, service/container `turtlequant-bot-live`. Current image
`turtlequant:fill-units-20261123`, immutable image ID
`sha256:e533acda2729e5df80b6f6b5054a6cca647d3fb700c0582c3877e94c8220e527`;
release source c9ddcf4. Host checkout HEAD is 4039f1527ac7791d1e3e4b3304b05deae7d9bcbf,
not the runtime release. There is one live bot plus a separate shadow bot.
No published live bot ports; healthy. Preserve the existing VPN configuration.
Read-only preflight found no open orders; intents 1–2 are failed and 3–5 are
reconciled. Both collateral-adapter CTF approvals already exist. Builder
credentials are absent from the live container; they are unnecessary for
receipt-only reconciliation. The legacy CLOB helper attempted its API-key
creation fallback while authenticating the order-status read; that request was
rejected and it derived the existing credentials instead. No credential changed.

1. Freeze/review this patch, create an immutable release source tarball and build
   `turtlequant:redemption-20261201` locally with the frozen lock. Record its image
   ID/source SHA. Stage the release under
   `/opt/turtlequant-app/releases/redemption-20261201` without changing the running
   checkout, existing Compose edits, network/VPN or exporter. An override should
   change **only** the live bot image; do not include `--auto-redeem` or Builder
   credentials in the first rollout.
2. Refresh health, unique bot count, wallet cash/tokens, open orders, order intent
   journal and release baseline. Recheck no new activity since the evidence above.
3. After approval: `docker stop -t 120 turtlequant-bot-live`. Archive the entire
   stopped `/opt/turtlequant/state/live-state` into a timestamped backup preserving
   owner/modes, including journals and any SQLite sidecars. Do not copy `.env` into
   the release or logs. Confirm no other state writer.
4. Run the new operator in the existing VPN network with state mounted read-only
   for `plan` first. Supply only POLYMARKET_SIGNATURE_TYPE=3, POLYMARKET_FUNDER,
   and POLYGON_RPC_URL if needed; this claim needs no private/Builder credentials.
   Then use a writable mount for `reconcile --market 7043499 --yes`. A concrete
   command, with variables exported securely from the host environment:

   ```bash
   docker run --rm --network container:turtlequant-vpn \
     -e POLYMARKET_SIGNATURE_TYPE=3 -e POLYMARKET_FUNDER -e POLYGON_RPC_URL \
     -v /opt/turtlequant/state/live-state:/app/state \
     turtlequant:redemption-20261201 python scripts/redemptions.py \
     --state-dir /app/state reconcile --market 7043499 --yes
   ```

   Expected: no pending position; NAV 101.731478, total P&L 1.731478; one close
   with payout_base=7246752, entry_fee_base=12830 and the external hash. Repeating
   reconciliation changes no balances/history. Retain the explained historical
   gap pending separate approval; do not edit NAV to match cash silently.
5. Start only the live bot with the release override:

   ```bash
   cd /opt/turtlequant-app
   docker compose -p turtlequant-live -f docker-compose.live.yml \
     -f releases/fill-units-20261123/compose.live.yml \
     -f releases/redemption-20261201/compose.live.yml \
     up -d --no-build --no-deps turtlequant-bot-live
   ```

6. Validate healthy status, no errors, continued scans, one live instance, unchanged
   shadow, no unintended open orders/trades, unchanged chain balance, correct NAV
   and single history event. Record new image ID and post-reconciliation archive.

## Rollback

Historical: `turtlequant:redemption-20261201` and the images before it were
pruned by 2026-12-21, so this rollback no longer works as written. For current
rollbacks, see the newest release's `DEPLOYMENT.md` on Helios.

Stop only the live bot; archive its **current** state/journals before rollback.
Replay any outbox projections with the new image's reconcile command first.
Restore the baseline image using:

```bash
cd /opt/turtlequant-app
docker compose -p turtlequant-live -f docker-compose.live.yml \
  -f releases/fill-units-20261123/compose.live.yml \
  up -d --no-build --no-deps turtlequant-bot-live
```

Keep current positions/NAV/history after a confirmed redemption; do not restore
a pre-payout state archive. The old image can read the reconciled ordinary
fields but drops new outbox fields when saving, so keep the post-reconciliation
archive and redemption SQLite journal separately for re-upgrade. If any new
transaction was submitted, first reconcile its result using the new operator;
image rollback cannot reverse blockchain actions. Restore an old state archive
only after proving no subsequent trading/accounting happened. Verify health,
uniqueness, wallet cash and open orders again. Do not restart shadow or VPN.

## Local validation

- Full suite: **397 passed**; focused redemption tests: **25 passed**.
- `ruff check .`, `git diff --check`, frozen dependency sync, and Docker build passed.
- Candidate `turtlequant:redemption-20261201`, image ID
  `sha256:e97f236974b3293ec7856e56c20f6902a38c44cdb78b3d1cf442c4e04d75f82d`.
- Tests cover confirmed and external payout, zero balance without proof,
  loser settlement, RPC failures, reverted receipt/backoff, ambiguous timeout,
  prepared/sending/confirmed/accounting/risk/history crash boundaries,
  failed-attempt identifier isolation, torn JSONL, canonical receipt/finality,
  exact base units, unsupported protocol/partial inventory, unsigned adapter ABI,
  documented relayer envelope/polling, and single-writer locking.
- No real transaction signature or submission was used in testing. Wallet
  signing and HTTP submission are replaced by fakes in the executor tests.
- Investigation and local validation performed no deployment or live mutation.
  The subsequently approved deployment and historical adjustments are recorded
  at the top of this document. All 397 tests passed again before rollout;
  receipt reconciliation and historical corrections were each repeated with no
  duplicate accounting/history changes.
