# Receipt-backed live accounting repair

Status: deployed and validated on December 6 after Corey approved the rollout.

The public portfolio matched the bot's book, but two partial-sale losses were
absent from its track record. Normal live fills also omitted fee metadata, so
position accounting substituted the old 7% fee schedule for markets publishing
1%. Remaining paid entry fees were missing from marked equity.

## Verified corrections

Five successful, finalized Polygon receipts prove the three recent buys and
two partial sales. Cost and entry fees are allocated to the shares sold;
remaining token inventory is checked against both protocol ledgers.

- December 3 BTC $45k partial sale: P&L -$0.277680512846 becomes
  -$0.123446076166.
- December 6 V2 BTC $35k partial sale: P&L -$0.411667130575 becomes
  -$0.246618903565.
- Book NAV increases by $0.319282663690 to $103.119228020268.
- Cumulative realized P&L becomes $1.509228020268.
- Remaining paid entry fees total $0.016271362594. Subtracting these from
  marked equity removes the remaining book-to-wallet difference.
- Reconstructed cash equals on-chain pUSD $100.719873 exactly, with no
  unexplained residual. Position quantities and cost bases are preserved.

The public record will show four realized exits, including the two partial
sales: two wins and two losses, or a 50% win rate per exit. Each exit's P&L
appears on its actual date; a later final sale cannot count it again.
Historical ledger lines remain intact; dated, deduplicated correction events
carry their original values and receipt references.

## Validation

- 441 tests pass; repository Ruff and whitespace checks pass.
- Regression tests use the five real receipts, including token and cash flows.
- Reapplying the correction changes neither NAV nor history event counts.
- An active writer lock prevents repair. A simulated interruption after the
  accounting commit recovers the outbox without crediting money twice.
- The repaired snapshot's marked book equals wallet cash plus held-token marks.
- Public inline JavaScript is byte-identical, preserving the existing CSP.
- The candidate image passes the V2 SDK routing smoke check.

## Target and release

Host: `billy@helios`; checkout `/opt/turtlequant-app`, main at
`3f3e27c38db738e88f6e173ec4e71c640ffefa1c`.

Current live bot: `turtlequant:v2-markets-20261205`, image
`sha256:31c1a5e74389b39d750e9f341c9e13458247be11e3d0e41f99d15e41a86acccb`.
The current live exporter uses `turtlequant:fill-units-20261123`.
The hourly public generator uses `releases/public-live-20261201`.

Candidate: `/opt/turtlequant-app/releases/accounting-20261206`, image
`turtlequant:accounting-20261206`, image ID
`sha256:a3862025745009ec6a13223772f5eb892c0e3b83d71bf492133189ce69d2fe69`.
Its image configuration digest is
`sha256:ec7ac473523db955af79d27bc1a7b0583c4f117c0cdd222b94cc5239e97dd2c5`.
The release's `manifest.json` fingerprints every source file.

Only the live trading bot, its live exporter, and the public generator change.
The shadow bot, VPN, networking and trading configuration stay on their existing
releases. The repair process has no private key and cannot submit transactions.

After approval, preflight found a third partial sale, market 701503 at
2026-12-06 22:39 UTC, made while approval was pending. The repair is recalculated
from fresh receipts and current state, rather than applying the original
snapshot's dollar totals. The public record will therefore include five exits,
two wins and three losses. The original rehearsal figures above describe the
earlier snapshot; final production totals are recorded after validation.

## Cutover

1. Retain the old image IDs, Compose override lists, public HTML/strategy files
   and generator cron entry in release backups. Recheck current intent counts,
   open positions and orders; abort for unexplained outstanding orders.
2. Stop only `turtlequant-bot-live`, then make a consistent state/ledger/SQLite
   backup. Never repair while the lifetime writer lock is held.
3. Run `scripts/reconcile_fill_fees.py --since 2026-12-02` in a one-off candidate
   container, using only the public wallet address, signature type 3 and public
   Polygon RPC. Default mode is read-only. Recheck the plan, then use `--apply`.
   Any receipt/inventory/cash disagreement aborts the repair.
4. Start only the live bot on the candidate, adding its release override after
   all current live overrides. Start the live exporter with candidate source
   mounts. Check health, fresh scans, zero outstanding intents and one live bot.
5. Preview the new page from current state, compare its chart totals to the
   repaired ledger and compare inline-script bytes to the previous page.
6. Point only the TurtleQuant hourly generator cron entry at the candidate and
   publish the page. Verify the public HTTP response, headline values, partial
   exits, chart totals and source timestamp.

## Rollback

Stop the live bot before any accounting rollback. Do not restore an old snapshot
if new order/fill events have appeared since the backup: retain current state,
halt entries and investigate instead of losing or duplicating real fills.

When no new trading events have occurred, restore the consistent state backup
(positions, risk, history, intent and redemption databases) with the bot stopped.
Then start the old live bot using its exact previous overrides:

```bash
cd /opt/turtlequant-app
docker compose -p turtlequant-live \
  -f docker-compose.live.yml \
  -f releases/fill-units-20261123/compose.live.yml \
  -f releases/redemption-20261201/compose.live.yml \
  -f releases/v2-markets-20261205/compose.live.yml \
  up -d --no-build --no-deps turtlequant-bot-live
```

Since 2026-12-21, `releases/redemption-20261201/compose.live.yml` is an empty
placeholder (the original release directory was found deleted; see
REDEMPTION-OPERATIONS.md), and the images this rollback needs have been pruned.
Treat this section as historical.

Restore the prior exporter image/mounts, replace only the TurtleQuant generator
cron line with its saved predecessor, and restore the saved public files. Verify
health and bot uniqueness. Never delete volumes, roll back unrelated services,
or overwrite newer fills as part of rollback.

## Production result

Cutover completed at 2026-12-06 23:46 UTC; public pages were published at
23:47 UTC. The consistent pre-repair backup is
`/opt/turtlequant-app/releases/accounting-20261206/backups/20261206T234603Z`.
No accounting rollback was needed. An earlier image-ID preflight compared the
image configuration digest with Docker's manifest ID; the old bot was resumed
without accounting changes while that check was corrected. Source fingerprints
and the staged image were unchanged.

All six confirmed fills, including the sale made while approval was pending,
were included. Three dated P&L corrections and three remaining-fee basis events
were committed atomically through the positions-file outbox:

- Book NAV: $102.952285269629; realized P&L: $1.342285269629.
- Wallet cash: $102.946663; remaining entry fees: $0.000038433143.
- The latest partial sale's corrected P&L is -$0.166942750639.
- Total historical P&L correction: +$0.511047479657.
- Public marked NAV at publication: $102.956208398, displayed as $102.96.
- Five realized exits, two wins and three losses: 40% win rate per exit.

Fresh post-deploy Polygon reconciliation found no further correction events,
zero NAV delta and exactly zero unexplained cash difference. Both live
containers are healthy with zero restarts; there is one live Python bot and no
outstanding order intents. Shadow and VPN retain their original containers.

The public URL returns HTTP 200, shows both partial-sale losses and the latest
sale, and its chart P&L and final realized NAV agree with the repaired ledger.
Its inline script matches the served CSP. Only the TurtleQuant hourly cron line
was changed to `releases/accounting-20261206`; unrelated cron jobs were retained.
Validation evidence, applied corrections, prior Compose releases and exact
source fingerprints are retained in the deployed release directory.
