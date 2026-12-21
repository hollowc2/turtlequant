# Raw Deribit smile capture: deploy plan

Status: **code and tests only, not deployed.** The owner decides whether and
when it goes to Helios. Branch `research/raw-smile-capture-20261220`.

## Why

The SVI study (`docs/analysis/svi-smile-2026-12-20.md`) found that no stored
artifact keeps the raw Deribit smile. Marks keep only `sigma`, `dsigma_dk` and
`forward` at each Polymarket strike. So no alternative smile model (SVI, a
hybrid with SVI wings, anything later) can be scored against Polymarket
resolutions on history. Each candidate would need its own forward logging and
another few months of waiting. Capturing the raw smile once removes that wait
for every future candidate.

## What changes

- `VolSurface` keeps a reference to the book-summary rows of its last
  successful refresh, and `raw_smile()` returns them with the fetch time. No
  extra Deribit request, no copy, and pricing is unchanged (`get_iv`, `smile`
  and the refresh cadence are untouched).
- The trader adds `deribit_smiles` to the dict it hands `research_submit`,
  and only there. It is built per asset in a way that never raises; a failure
  becomes `{"status": "error"}`. The marks file and its schema (3) are
  unchanged, as are the trading decision, consensus, sizing and exits.
- The research worker (its own thread) compacts the rows into columns and
  writes them inside the existing gzipped snapshot.
  `research_schema_version` goes from 1 to 2. Nothing in the repo reads
  that field; readers that ignore unknown keys keep working.
  `research_capture.smile_rows()` reads the rows back.
- Live is unaffected in practice. `docker-compose.live.yml` sets
  `RESEARCH_CAPTURE=false`, so `research_submit` is `None` and the smile dict
  is never built. The release still goes to both bots, since shadow and live
  run one release.

## Size

Measured on live Deribit payloads on 2026-12-20: about 1,800 BTC+ETH options,
243 KB of compact JSON, **about 47 KB gzipped per snapshot**. At the
900-second marks cadence that is **about 4.4 MB/day, or 130 MB per 30 days**,
in `research/`. The marks file does not grow.

The research store has a hard **2 GiB** quota and no automatic deletion. At
that quota the worker stops capturing everything, books and candles
included, and writes `state: storage_limit`. Trading keeps running. Before
deploying, check how much of the quota is already used:

```bash
du -sh /opt/turtlequant/state/research
```

At about 130 MB/month the smiles alone would fill an empty quota in about 15
months. If headroom is short, either raise `max_bytes` (archive first, as
RESEARCH-CAPTURE.md says) or plan an archive job. Don't let the cap silently
end the book and candle evidence.

## Deploy (the usual release-directory pattern)

1. Merge the branch, then build a release from the merge commit in a new
   `releases/raw-smile-<YYYYMMDD>/` (frozen `source/`, image tag, overrides
   appended to both chains, `DEPLOYMENT.md`), as for previous releases.
2. Recreate the shadow bot only, with the saved shadow chain,
   `--no-build --no-deps`. The exporters need nothing new.
3. Live carries the release like any other but gains no behaviour. Follow
   the usual live checklist (state backup with the bot stopped, intents,
   gate, VPN geoblock) if live is rolled at the same time.

## Verify without touching trading

After the next marks interval (up to 15 minutes):

```bash
# Worker still healthy, no new drops
cat /opt/turtlequant/state/research/status.json

# Newest snapshot: schema 2, both assets captured, row counts, fetch times
f=$(ls -t /opt/turtlequant/state/research/snapshot-*.json.gz | head -1)
zcat "$f" | python3 -c 'import json,sys; s=json.load(sys.stdin); print(s["research_schema_version"]); [print(a, d.get("status"), d.get("row_count"), d.get("fetched_at"), d.get("stale")) for a, d in s["deribit_smiles"].items()]'
ls -l "$f"   # expect about 47 KB more than the previous snapshots
```

Expect `2`, then `btc captured ~1000 <recent time> False` and the same for
ETH. Also check:
- the marks file's newest snapshot has no `deribit_smiles` key;
- `scan_summary` shows no `research_submit_errors`;
- order and position counts and the shadow trade flow look as before.

## Rollback

Recreate the shadow bot from the previous release's chain (the current
`dust-writeoff-20261215` one). Schema-2 snapshots already written stay
valid. Schema-1 readers ignore the extra key, so no cleanup is needed.
