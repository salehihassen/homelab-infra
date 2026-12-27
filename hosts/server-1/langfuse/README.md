# langfuse

Self-hosted [Langfuse](https://langfuse.com) v4: the UI for reading what coding
agents and scheduled agents did (sessions, prompts, responses, tool calls with
arguments and output). It receives only traces. Agents never write here directly:
they push OTLP to the observability stack's `OTEL_DOMAIN`, and Alloy redacts
secrets and forwards traces here. Events and metrics go to Loki and Prometheus.
Client setup is in [`docs/agent-telemetry.md`](../../../docs/agent-telemetry.md).

- **URL:** `LANGFUSE_DOMAIN` (tailnet-only through Caddy; Langfuse login, sign-up
  disabled). The admin user, organisation, `Agents` project and its API key pair
  come from `LANGFUSE_INIT_*` on first start.
- **Requires:** `postgres` (database and role `langfuse` in the shared cluster).
- **Provides:** network `langfuse` (`opt_langfuse`); the observability stack's
  Alloy joins it to reach `http://langfuse-web:3000/api/public/otel`.
- **Services:** `langfuse-web` (loopback `127.0.0.1:13010`), `langfuse-worker`,
  `clickhouse`, `redis`, `minio`. ClickHouse, Redis and MinIO have no host ports
  and run as uid 1000 on their own logical volumes:
  `/opt/clickhouse/data/langfuse`, `/opt/redis/data/langfuse`, `/opt/minio/data/langfuse`.
- **Worker health:** explicitly bind `HOSTNAME=0.0.0.0` so `/api/health` on
  port 3030 is reachable from the Langfuse network. Docker's default hostname
  can resolve to the Postgres interface instead, causing Alloy's probe to fail.
- **ClickHouse** is tuned for a shared host (`clickhouse/config.xml`: small caches,
  no system log tables, stdout logging). Its only user, `langfuse`, is defined in
  `clickhouse/users.xml` with the password read from the environment.
- **Memory:** limits total about 6.75 GiB (web 2g with a 1.5 GiB Node heap,
  worker 1g, ClickHouse 2g, Redis 256m, MinIO 512m); idle use is much lower.

## Secrets

Service env files under `/opt/langfuse` (mode 0600), never in Git. Variable names
are in `secrets.env.example`:

| File | Used by |
| --- | --- |
| `langfuse.env` | langfuse-web, langfuse-worker (database URL, salt, keys, backing-store passwords, first-start `LANGFUSE_INIT_*`) |
| `clickhouse.env` | clickhouse (`CLICKHOUSE_PASSWORD`) |
| `redis.env` | redis (`REDIS_AUTH`, `REDISCLI_AUTH`) |
| `minio.env` | minio (`MINIO_ROOT_USER`, `MINIO_ROOT_PASSWORD`) |

The project key pair is also in `/opt/observability/secrets/langfuse_public_key`
and `langfuse_secret_key` (no trailing newline) for Alloy. If you rotate the keys
in the Langfuse UI, update those two files and recreate `alloy`.

## Costs

Langfuse shows **API-equivalent cost**: tokens at list API prices, not what the
subscriptions cost. CPAMP's price book is the source of truth.
`scripts/langfuse-cost-sync.py` runs every minute as a user timer:

- **Prices:** each CPAMP price becomes a custom model definition with a start
  date. A price change adds a newer definition, named `<model> @ <date>`; prices
  are never edited or deleted.
  Langfuse calculates a cost once, when a call is ingested, so recorded costs
  don't change. Don't edit or delete the `cpamp-*` definitions by hand.
- **Codex:** Codex puts token counts in its log events, not its spans. Each call
  is added as a `codex model usage` generation under its `codex.sampling` span,
  with a cost frozen in the state database.
- **Names:** a gateway route uses its upstream model's price, as in CPAMP.
  Reasoning-effort suffixes and new gateway prefixes match automatically.

Limits:

- A call ingested before CPAMP has a price for its model stays without a cost.
  The job lists such models as `unpriced_models` in its journal; run the backfill
  below once the price exists. Codex calls wait up to seven days for a price.
- Costs exist only for calls that reach Langfuse. CPAMP's totals also include
  clients that send no telemetry.

`scripts/langfuse-cost-backfill.py` repairs calls recorded without a cost, at the
newest prices. It uses the same environment, reports by default and writes with
`--apply --originals DIR`. It inserts newer row versions into ClickHouse (there is
no API for this) and first saves the originals to `DIR`. They hold prompts and
replies, so keep `DIR` private and outside the backed-up paths. Stop the timer
while it runs. After a Langfuse upgrade, check that `events_full` is still the
source table of `events_core_mv` before using it.

Install: copy `cost-sync/cost-sync.env.example` to `/opt/langfuse/cost-sync.env`
(mode 0600) and set the paths. Link `cost-sync/langfuse-cost-sync.{service,timer}`
into `~/.config/systemd/user/`, then run `systemctl --user daemon-reload` and
`systemctl --user enable --now langfuse-cost-sync.timer`. Collection starts at the
first run; `--since-hours N` also collects earlier Codex calls that Loki still
has. `--dry-run` prints the resolved prices and writes nothing.

## Data and backup

- Backed up: the env files, the `langfuse` Postgres database (users, projects,
  keys, settings, prices) and the cost-sync state database.
- Not backed up: ClickHouse (traces), MinIO (raw ingestion events) and Redis
  (queue). Agent session histories are backed up in place on the collector or
  synced to `/opt/agent-archive` for remote clients; see `docs/agent-telemetry.md`
  and the host's backup declarations. No archive-to-OTLP replay or full trace
  reconstruction has been implemented or tested. Losing these stores can lose
  telemetry even when the original session history survives.
- Retention: 90 days is a desired policy, not an enforced setting. This deployment
  has no automatic Langfuse trace cleanup configured. Langfuse's built-in
  self-hosted retention feature requires Enterprise; choose licensed cleanup or
  a separately designed and tested OSS cleanup job before enabling deletion.
  Watch the **Telemetry health** dashboard or `df -h /opt/clickhouse/data`.

## Restore

Restore the env files and the `langfuse` database (see `postgres/README.md`),
create the three data directories owned by uid 1000, then
`docker compose up -d clickhouse redis minio langfuse-web langfuse-worker`.
Langfuse runs its Postgres and ClickHouse migrations on start. This restores
configuration and accounts, not the excluded traces or ingestion backlog.
A full-stack disaster-recovery drill remains pending.
