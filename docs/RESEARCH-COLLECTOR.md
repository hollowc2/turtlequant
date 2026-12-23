# Independent research collector and shadow retirement

Status: **deployed on Helios 2026-12-23 21:45 UTC** from
`feature/decouple-research-capture` commit `4a4c06153c` on main `d053b4d`.
The funded live bot stayed unchanged; continuous shadow trading was stopped and
remains available on demand. The production release record is
`/opt/turtlequant-app/releases/research-collector-20261223/DEPLOYMENT.md` and
the deployed collector image is `turtlequant:research-collector-20261223`.
This removes the continuously running shadow bot as a dependency for
market/model research. Live trading remains the single funded bot. The shadow
Compose services and shadow-soak alert rules were removed on 2026-12-23;
historical shadow state remains at `/opt/turtlequant/state` for read-only fill
pairing and evaluation. `--shadow` remains a CLI mode for isolated testing.

## Production deployment (2026-12-23)

- Release directory: `/opt/turtlequant-app/releases/research-collector-20261223`
  (source archive, Compose overrides, backups and `DEPLOYMENT.md`).
- Collector container: `turtlequant-research-collector`, project
  `turtlequant-research`, image `turtlequant:research-collector-20261223`;
  healthy and writing only `/opt/turtlequant/state/research`.
- First deployed snapshot: schema 2, 363 rows, 20 order books, Deribit smiles
  captured; existing research snapshots and Binance evidence preserved. The
  store was ~505 MB of the 2 GiB quota.
- Live bot unchanged: `turtlequant:pending-dust-20261221`, same container and
  start time (`2026-12-21T17:21:25Z`), 2 open positions, unchanged NAV, no
  outstanding order intents.
- Live exporter recreated only for the research metrics mount/source; its
  release override is
  `/opt/turtlequant-app/releases/research-collector-20261223/compose.live-exporter.yml`
  appended to the `pending-dust-20261221` chain.
- Shadow stopped; on-demand startup validated with
  `shadow-no-capture.yml` (`RESEARCH_CAPTURE=false`) and then stopped again.
- Prometheus shadow scrape job removed; `turtlequant-live` target up; 21 alert
  rules loaded including five `TurtleQuantResearch*` rules. Grafana defaults to
  Live and includes the **Research Capture** row. The transient
  `TurtleQuantExporterRestarted` warning cleared at `2026-12-23T22:01:35Z`;
  there were no active firing alerts after that.

## Architecture

Steady state on Helios:

| Component | Compose project | Writes | Purpose |
|-----------|-----------------|--------|---------|
| `turtlequant-bot-live` | `turtlequant-live` | `/opt/turtlequant/state/live-state` | Funded live trading |
| `turtlequant-grafana-exporter-live` | `turtlequant-live` | none (read-only mounts) | Live metrics + research status metrics |
| `turtlequant-vpn` | `turtlequant-live` | `/opt/turtlequant-app/vpn-state` | Live-only VPN egress |
| `turtlequant-research-collector` | `turtlequant-research` | `/opt/turtlequant/state/research` only | Read-only research capture |
| `turtlequant-discord-logs` | `turtlequant-notifications` | notification cursors | Log forwarding |
| Shadow services | removed 2026-12-23 | historical `/opt/turtlequant/state` trading files | None; read-only pairing/evaluation |

The collector is `scripts/research_collector.py` with the reusable core in
`src/turtlequant/research_collector.py`. It calls the same market discovery
(`MarketScanner`), volatility surface (`VolSurface`), parser and pricing/mark
row code (`src/turtlequant/market_snapshot.py`) as the bot, then submits to the
existing `ResearchCapture` worker. `Trader` now delegates its pricing and
mark-snapshot construction to that shared module; probabilities and formula
semantics are unchanged.

It never creates positions, risk state, order intents, simulated fills,
portfolio objects, Discord clients or trade notifications. Its container has
no wallet/CLOB secret environment and mounts only the research directory.
`ResearchCapture` still uses `ExecutionClient(mode="shadow")` for public order
books/fee lookups, never a live client or order method.

`docker-compose.research.yml` is its own project (`turtlequant-research`).
Start, inspect and stop it without touching live or shadow:

```bash
cd /opt/turtlequant-app/releases/research-collector-<YYYYMMDD>/source
TURTLEQUANT_RESEARCH_IMAGE=turtlequant:research-collector-<YYYYMMDD> \
  docker compose --env-file /opt/turtlequant-app/.env \
  -f docker-compose.research.yml up -d --no-build
docker compose -f docker-compose.research.yml ps
docker logs --tail 100 turtlequant-research-collector
docker compose -f docker-compose.research.yml down
```

The image tag defaults to `turtlequant:local`; a release should pin it with
`TURTLEQUANT_RESEARCH_IMAGE=turtlequant:research-collector-YYYYMMDD`.
`--env-file` only supplies the optional Deribit market-data credentials
referenced by the collector Compose file; no wallet/CLOB variables are passed
into the container.

### Research store compatibility

The collector writes the same files under `<state-dir>/research/`:

- `snapshot-<UTC timestamp>.json.gz`, research schema 2 (`research_snapshot`),
  including `market_marks` schema-3 rows, pricing inputs, `deribit_smiles`,
  order-book/fee sampling, Binance candle/backfill evidence and `prior_touch`.
- `binance-raw-*.json.gz` and `binance-minutes.sqlite` (existing evidence reused
  and backfill resumed from the first missing minute).
- `status.json`, plus additive `bytes_used`/`max_bytes` fields for monitoring.

The cadence is `MARKS_INTERVAL_SECS` (default 900s). The 2 GiB quota, 1 GiB free
disk guard, atomic writes and never-overwrite behavior are unchanged. Existing
history is preserved because the collector mounts the existing store and
`write_gzip` refuses to replace an existing file. No automatic deletion occurs.

A `.writer.lock` in the research directory is held exclusively for the lifetime
of a `ResearchCapture` worker. A second writer fails closed with
`research store is in use by another writer`. Shadow Compose now defaults
`RESEARCH_CAPTURE` to `false`; only the collector should write that store in
steady state.

### Configuration to keep identical to the bots

The collector records the snapshot configuration, so keep these Compose env
values aligned with live/shadow when strategy settings change:
`ENTRY_THRESHOLD`, `MIN_ENTRY_HOURS`, `MAX_ENTRY_HOURS`, `PRICING_MODEL`,
`MODEL_CONSENSUS`, `SIDES`, `MIN_LIQUIDITY`, `MAX_SPREAD`, `MAX_IV_AGE_SECS`.
`docker-compose.research.yml` sets the current deployed values. Optional
`DERIBIT_CLIENT_ID`/`DERIBIT_CLIENT_SECRET` are market-data credentials only;
the collector works unauthenticated.

## Monitoring and downstream audit

| Dependency | Before shadow retirement | With collector running and shadow stopped |
|------------|--------------------------|-------------------------------------------|
| Prometheus targets | `turtlequant` (shadow exporter) and `turtlequant-live` | Keep `turtlequant-live`; remove the `turtlequant` scrape job when shadow is intentionally stopped. The live exporter reads research status read-only. |
| Alerts | Operational rules cover both jobs; shadow-soak rules watch `strategy="turtlequant"` | Live operational and new `turtlequant-research` alerts stay active. Remove the shadow scrape job (and shadow exporter) so old shadow series do not fire intentional-stop alerts; shadow-soak panels/rules then have no series. |
| Grafana | Live vs Shadow row compares both strategies; Phase 1 Shadow Soak watches shadow | Live row and all live panels continue with live series only; new live fills show live-only when no shadow fill exists. The deployed dashboard has the **Research Capture** row (collector up, snapshot age, completed/dropped, storage, state) and defaults to Live. |
| Discord | Fill notifications from each bot; log forwarder labels LIVE/SHADOW | Live fills/logs and collector warnings (Docker logs/Prometheus) continue. The forwarder skips a missing shadow log; its saved cursor prevents replay once shadow returns. No collector trade notifications. |
| Research evaluation | `scripts/evaluate_models.py --state-dir /opt/turtlequant/state` read shadow marks | Live bot still writes `turtlequant-marks.jsonl` with `RESEARCH_CAPTURE=false`. Point prospective evaluation at `/opt/turtlequant/state/live-state`; historical shadow marks remain at `/opt/turtlequant/state`. Research snapshots in `state/research` keep schema 2 for rescoring. |
| Public performance page | Cron already uses `--state-dir /opt/turtlequant/state/live-state --mode live` | Unchanged; no shadow dependency. Strategy page also reads live state/log. |

Collector health/freshness metrics (exported by the live exporter when
`RESEARCH_DIR` is set):

- `turtlequant_research_up` — 0 when `status.json` is missing/unreadable.
- `turtlequant_research_state{state}` — active collector state; alerts fire on
  `error` or `storage_limit`.
- `turtlequant_research_last_snapshot_age_sec` — last successful snapshot, or
  collector start if none yet (alert > 2700s).
- `turtlequant_research_completed_snapshots_total`,
  `turtlequant_research_dropped_snapshots_total`.
- `turtlequant_research_storage_bytes`, `turtlequant_research_max_bytes`.

Compose healthcheck: `status.json` modified within 20 minutes (the worker
writes it at snapshot start and completion; shell check, no Python start).
Alerts: `TurtleQuantResearchCollectorDown`, `TurtleQuantResearchStale`,
`TurtleQuantResearchCollectorError`, `TurtleQuantResearchStorageNearLimit`,
`TurtleQuantResearchDroppedSnapshots`.

## Helios migration runbook (executed 2026-12-23)

This runbook was executed on Helios on 2026-12-23 and remains the repeatable
migration procedure for future releases. Keep live trading untouched; only the
live exporter is recreated (not the live bot) for its read-only research mount.

### 0. Preflight and identity

From `/opt/turtlequant-app` on Helios:

```bash
# Record current live and shadow containers/images, health and state.
docker ps --format '{{.Names}}\t{{.Image}}\t{{.Status}}'
docker inspect --format '{{.Name}} {{.Image}}' \
  turtlequant-bot-live turtlequant-bot turtlequant-grafana-exporter-live
du -sh /opt/turtlequant/state/research
ls -lt /opt/turtlequant/state/research | head
cat /opt/turtlequant/state/research/status.json
df -h /opt/turtlequant

# Record the active live Compose chain/overrides before recreating its exporter
# (the accounting/grafana release may mount frozen src/scripts and fee data).
docker inspect --format '{{.Config.Image}}' turtlequant-grafana-exporter-live
docker inspect --format '{{index .Config.Labels "com.docker.compose.project.config_files"}}' \
  turtlequant-bot turtlequant-grafana-exporter-live
```

Choose a release directory, e.g.
`/opt/turtlequant-app/releases/research-collector-<YYYYMMDD>`, with the frozen
source/compose files. Build the collector image without starting it:

```bash
cd /opt/turtlequant-app/releases/research-collector-<YYYYMMDD>
TURTLEQUANT_RESEARCH_IMAGE=turtlequant:research-collector-<YYYYMMDD> \
  docker compose -f docker-compose.research.yml build
```

Record the exact previous shadow research writer deployment (the currently
running December 21 release image, command, environment, mounts and active
Compose file list) for rollback. Do not use the historical November 1
`research-capture-20261101` release: it predates later fixes.

```bash
cd /opt/turtlequant-app/releases/research-collector-<YYYYMMDD>
mkdir -p backups
for service in turtlequant-bot turtlequant-grafana-exporter turtlequant-grafana-exporter-live; do
  docker inspect --format '{{.Id}} {{.Config.Image}} {{.Image}} {{json .Config.Cmd}} {{index .Config.Labels "com.docker.compose.project.config_files"}}' \
    "$service" > "backups/$service-before.txt"
  docker inspect --format '{{range .Mounts}}{{println .Source "->" .Destination}}{{end}}' \
    "$service" > "backups/$service-mounts-before.txt"
done
docker inspect --format '{{range .Config.Env}}{{println .}}{{end}}' turtlequant-bot \
  | grep '^RESEARCH_CAPTURE=' > backups/shadow-capture-before.txt
```

Keep the existing Compose files and `.env` in place for rollback. The filtered
records above identify the deployment without copying credential values.

The deployed base Compose file on Helios does not yet include the independent
research collector's mount or `RESEARCH_DIR`. Stage the updated live exporter
code and its research mount/env in one release-local override. The active live
exporter may mount frozen `src/` and `scripts/` from an older release for
accounting/grafana adjustments; recreating it with that old frozen mount would
run an exporter without the `turtlequant_research_*` code. Copy the active
mounted trees (preserving all fee/PnL adjustment code), overlay only this
branch's exporter entrypoint, and include both research additions in the
override:

```bash
cd /opt/turtlequant-app/releases/research-collector-<YYYYMMDD>
mkdir -p live-exporter
docker inspect --format '{{range .Mounts}}{{println .Source "\t" .Destination}}{{end}}' \
  turtlequant-grafana-exporter-live
# Copy the currently running exporter's frozen src/ and scripts/ (or the image's
# copies if the live release does not mount them).
docker cp turtlequant-grafana-exporter-live:/app/src live-exporter/src
docker cp turtlequant-grafana-exporter-live:/app/scripts live-exporter/scripts
cp scripts/grafana_exporter.py live-exporter/scripts/grafana_exporter.py
grep -q 'turtlequant_research_up' live-exporter/scripts/grafana_exporter.py

cat > live-exporter/compose.live.yml <<'YAML'
services:
  turtlequant-grafana-exporter-live:
    volumes:
      - /opt/turtlequant-app/releases/research-collector-<YYYYMMDD>/live-exporter/src:/app/src:ro
      - /opt/turtlequant-app/releases/research-collector-<YYYYMMDD>/live-exporter/scripts:/app/scripts:ro
      - /opt/turtlequant/state/research:/opt/turtlequant/research:ro
    environment:
      RESEARCH_DIR: "/opt/turtlequant/research"
YAML
```

Do not build the live exporter image from the checkout or reuse an older frozen
`src/scripts` mount alone: either would drop the accounting corrections or the
new research metrics code. Do not rely on the live base Compose file for the
research mount/env; the release-local override above supplies both regardless
of what is currently on Helios.

The currently deployed shadow image predates the research-store single-writer
lock. Stage an explicit no-capture override for on-demand shadow starts; never
start that image without `RESEARCH_CAPTURE=false` while the collector is
running:

```bash
cat > shadow-no-capture.yml <<'YAML'
services:
  turtlequant-bot:
    environment:
      RESEARCH_CAPTURE: "false"
YAML
```

### 1. Stop the only research writer (shadow), preserving state

```bash
cd /opt/turtlequant-app
docker stop turtlequant-bot turtlequant-grafana-exporter
```

This stops shadow only; `turtlequant-live` is a separate project and must stay
up and healthy. Check no research temp writer remains:

```bash
docker ps --filter name=turtlequant-bot
ls /opt/turtlequant/state/research/*.tmp 2>/dev/null || true
```

Leave existing snapshots, `binance-minutes.sqlite`, `binance-raw-*` and status
untouched. A last snapshot may have been interrupted; temp files are not
completed evidence.

### 2. Start the collector against the existing store

From the frozen release directory (pin the image):

```bash
TURTLEQUANT_RESEARCH_IMAGE=turtlequant:research-collector-<YYYYMMDD> \
  docker compose -f docker-compose.research.yml up -d --no-build
```

Wait for one snapshot from the new process and verify:

```bash
docker inspect --format '{{.State.Health.Status}}' turtlequant-research-collector
cat /opt/turtlequant/state/research/status.json
f=$(ls -t /opt/turtlequant/state/research/snapshot-*.json.gz | head -1)
zcat "$f" | python3 -c 'import json,sys; s=json.load(sys.stdin); print(s["event"], s["research_schema_version"], len(s["rows"])); print(s["book_sampling"]); print({a:d.get("status") for a,d in s["deribit_smiles"].items()})'
docker logs --tail 50 turtlequant-research-collector
```

Expect `run_started_at` after the collector was started, `completed_snapshots`
greater than zero, a recent `state: collecting`, a schema-2 `research_snapshot` with rows,
books/backfill fields and captured/unavailable/error smiles as observed. Check
the collector has no wallet environment:

```bash
docker inspect --format '{{range .Config.Env}}{{println .}}{{end}}' turtlequant-research-collector | cut -d= -f1 | grep -E 'POLYMARKET|PRIVATE_KEY|CLOB_API' || true
```

### 3. Attach research monitoring (live exporter only)

The release-local `live-exporter/compose.live.yml` from step 0 supplies the
research mount (`/opt/turtlequant/state/research:/opt/turtlequant/research:ro`)
and `RESEARCH_DIR=/opt/turtlequant/research` even though Helios's current base
Compose file lacks them. Recreate only the live exporter, preserving all active
live overrides (including their fee/PnL data mounts), and put the new
`live-exporter/compose.live.yml` last so its updated `src/` and `scripts/` (with
the new exporter code) and research additions take effect:

```bash
cd /opt/turtlequant-app
# Keep every currently active live override from the running release chain;
# append the staged exporter overlay last. Example shape:
docker compose -p turtlequant-live \
  -f docker-compose.live.yml \
  <existing active live override files, in current order> \
  -f releases/research-collector-<YYYYMMDD>/live-exporter/compose.live.yml \
  up -d --no-build --no-deps turtlequant-grafana-exporter-live
```

Do not recreate `turtlequant-bot-live`. Verify it is still the same healthy
container/image and its positions/order-intent journal is unchanged. Verify the
recreated exporter is running the updated code and its research mount before
reloading alerts:

```bash
curl -fsS http://127.0.0.1:8005/metrics | grep -E '^turtlequant_research_up 1(\.0)?$'
docker inspect --format '{{range .Mounts}}{{println .Source "->" .Destination}}{{end}}' \
  turtlequant-grafana-exporter-live | grep research
```

Update Prometheus (outside this repo):

1. Keep `job_name: turtlequant-live` targeting
   `turtlequant-grafana-exporter-live:8004`.
2. Remove the shadow `job_name: turtlequant` scrape job when shadow is retired
   (or keep it only while intentionally running shadow).
3. Back up the active Prometheus configuration and rules, copy
   `monitoring/prometheus-alerts.yml` to
   `/opt/monitoring/prometheus-alerts/turtlequant.yml`, validate the configuration
   and rules, then reload Prometheus.
4. Back up the currently provisioned dashboard and copy the release's
   `grafana/dashboards/turtlequant.json` to
   `/opt/turtlequant-app/grafana/dashboards/turtlequant.json` (the existing
   Grafana provisioned mount). Verify the Research Capture row and Live default.

`/opt/monitoring/prometheus.yml` is bind-mounted as a file into the running
Prometheus container. Update it in place (or write the same content into the
mounted inode with `docker exec -i -u 0 butterfly_prometheus sh -c 'cat >
/etc/prometheus/prometheus.yml' < /opt/monitoring/prometheus.yml`) before
reloading; replacing the host file via rename leaves Prometheus reading the old
inode and the shadow scrape job still active. Confirm the `turtlequant` job
disappears and `turtlequant-live` is up after reload.

Check:

```bash
docker compose -f /opt/monitoring/docker-compose.yml exec prometheus \
  promtool check rules /etc/prometheus/alerts/turtlequant.yml
# Verify live + research series exist, then check Grafana Research Capture row.
curl -s http://127.0.0.1:8005/metrics | grep -E 'turtlequant_research_(up|state|last_snapshot_age_sec)'
```

The live exporter emits research metric samples only when `RESEARCH_DIR` is
configured. The curl check must show a sample with value 1. Metric HELP/TYPE
metadata alone does not establish that the exporter can read collector status.

### 4. Verify shadow remains available on demand

With the collector running, start shadow only with the release-local
`shadow-no-capture.yml` override last, using the exact shadow Compose file
chain recorded in step 0. The currently deployed shadow image predates the
research-store single-writer lock, so the explicit `RESEARCH_CAPTURE=false`
override is mandatory, not an optimization:

```bash
cd /opt/turtlequant-app
# Use the exact shadow Compose file list recorded in step 0 (the
# com.docker.compose.project.config_files label), preserving the currently
# deployed December 21 release, then append the no-capture override last:
docker compose -p turtlequant-app \
  -f <recorded shadow Compose files in order> \
  -f releases/research-collector-<YYYYMMDD>/shadow-no-capture.yml \
  up -d --no-build --no-deps turtlequant-bot
# expect RESEARCH_CAPTURE=false before trusting the start:
docker inspect --format '{{range .Config.Env}}{{println .}}{{end}}' turtlequant-bot \
  | grep '^RESEARCH_CAPTURE='
# verify shadow logs/state; stop it again after testing:
docker stop turtlequant-bot
```

The collector mounts only `state/research`, so shadow's trading files do not
collide. Never enable `RESEARCH_CAPTURE=true` on the pre-lock shadow image
against the production store; it would write concurrently without failing on
the lock. If an isolated capture test is required, update to an image with the
lock or give shadow a separate `STATE_DIR` and do not point it at the production
research store.

### 5. Rollback (exact production procedure, deployed 2026-12-23 release)

Rollback keeps all research history; no schema or state rewrite is needed.
The deployed shadow container was recreated during the on-demand validation
with `RESEARCH_CAPTURE=false`, so it must be recreated with capture enabled for
rollback; `docker start turtlequant-bot` alone would leave research stopped.
The collector must be stopped first because the deployed shadow image predates
the research-store writer lock.

```bash
cd /opt/turtlequant-app
rel=/opt/turtlequant-app/releases/research-collector-20261223

# 1. Stop the collector and confirm it is not writing.
docker stop turtlequant-research-collector
docker inspect --format '{{.State.Running}}' turtlequant-research-collector

# 2. Restore the pre-migration shadow research writer from the recorded
#    December 21 release chain with capture explicitly enabled.
docker compose $(cat releases/pending-dust-20261221/compose-shadow-args.txt) \
  -f "$rel/shadow-restore-capture.yml" \
  up -d --no-build --no-deps turtlequant-bot
docker start turtlequant-grafana-exporter
docker inspect --format '{{.Config.Image}}' turtlequant-bot
docker inspect --format '{{range .Config.Env}}{{println .}}{{end}}' turtlequant-bot \
  | grep '^RESEARCH_CAPTURE='
# expect turtlequant:pending-dust-20261221 and RESEARCH_CAPTURE=true

# 3. Restore the live exporter's previous release chain (removes the research
#    mount and release-source override).
docker compose $(cat releases/pending-dust-20261221/compose-live-args.txt) \
  up -d --no-build --no-deps turtlequant-grafana-exporter-live

# 4. Restore monitoring files from the deployment backups. The Prometheus
#    config is a bind-mounted file, so update the mounted inode as well.
cat "$rel/backups/prometheus.yml.before" > /opt/monitoring/prometheus.yml
docker exec -i -u 0 butterfly_prometheus sh -c 'cat > /etc/prometheus/prometheus.yml' \
  < /opt/monitoring/prometheus.yml
cp "$rel/backups/turtlequant-alerts.yml.before" \
  /opt/monitoring/prometheus-alerts/turtlequant.yml
cp "$rel/backups/turtlequant-dashboard.json.before" \
  /opt/turtlequant-app/grafana/dashboards/turtlequant.json
curl -fsS -X POST http://127.0.0.1:9090/-/reload
# allow Grafana provisioning 30s, then confirm shadow scrape job/target and
# dashboard are restored.
```

Confirm `turtlequant-bot` is the only research writer and the live bot remains
untouched. Existing schema-2 snapshots and the SQLite minute index remain
readable by the old worker; `.writer.lock` is harmless. Do not use
`releases/research-capture-20261101`: that historical release would revert
subsequent December 21 fixes.

If only the live exporter change fails, recreate the exporter from its previous
release chain without the research override; live trading is unaffected. If the
collector needs a restart, use `docker restart turtlequant-research-collector`;
stopping it does not touch live or shadow trading state.

## Remaining deployment risks and dependencies

- **Live exporter is the metrics scrape path for research health.** If the live
  exporter is down, both live and research alerts disappear; existing exporter
  alerts cover that. `RESEARCH_DIR` is intentionally not mounted on the shadow
  exporter to avoid duplicate research series.
- **Manual Prometheus target/rule update.** Removing the shadow scrape job and
  reloading rules is an external `/opt/monitoring` step; leaving it configured
  after stopping shadow causes BotStale/NoScans alerts for the intentionally
  stopped job. Updating a bind-mounted config file with a rename-based tool can
  also leave the running Prometheus on its old inode; write in place or update
  the container's mounted file too.
- **Strategy configuration duplication.** Collector Compose values must match
  the bots' snapshot configuration (`ENTRY_*`, `MIN/MAX_ENTRY_HOURS`,
  `PRICING_MODEL`, `MODEL_CONSENSUS`, `SIDES`). They are duplicated because the
  collector is independent of both trading Compose projects.
- **Research quota.** The store still has a hard 2 GiB quota with no automatic
  deletion. At ~130 MB/month for smiles plus books/candles, archive/preserve
  before the 90% alert or the collector stops capturing (trading continues).
- **Network/egress.** The collector reads Gamma/CLOB/Deribit/Binance from
  Helios's host address (as shadow did), not the live VPN. If a read endpoint
  becomes geo-restricted for Helios, captured fields become explicit
  unavailable/error evidence; live trading still uses its VPN.
- **Evaluation history split.** `evaluate_models.py` takes one `--state-dir`;
  historical shadow marks stay under `/opt/turtlequant/state`, new marks under
  `/opt/turtlequant/state/live-state`. Combining both requires an operator
  choice or a future script flag; no automatic migration is performed.
- **Shadow on-demand capture.** Shadow can still trade/test independently, but
  it must not enable research capture against the collector's store. The lock
  fails closed rather than corrupting evidence.
- **Image tag sharing.** `docker-compose.research.yml` defaults to
  `turtlequant:local` for convenience; pin `TURTLEQUANT_RESEARCH_IMAGE` in a
  staged release to keep collector identity independent of shadow/live rebuilds.
