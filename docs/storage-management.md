# Storage Management and Root-Disk Safeguards

This runbook covers the root-filesystem safeguards on `server-1`: preflight
copy/build guards, BuildKit and package-cache budgets, persistent log bounds,
category growth attribution, and incident triage.

## 1. Copy and build space guards (50 GiB reserve)

Use `scripts/storage-guard.py` (installed to `/usr/local/bin/infra-storage-guard`)
before bulk copies, archive staging, or Docker image builds:

```bash
# Guard a bulk copy (refuses if free root space would drop below 50 GiB):
infra-storage-guard copy --reserve-gib 50 /source/tree /dest/dir

# Guard a Docker/Compose build (example: Career Ops wrapper):
bash hosts/server-1/career-ops/build.sh

# Standalone preflight check (unknown estimates are refused unless bounded):
infra-storage-guard check --target / --estimate-gib 15 --reserve-gib 50
```

- Prefer referencing existing archive or repository trees over copying large
  trees into ephemeral task scratch directories.
- `scripts/agent-archive-sync.sh` estimates incremental transfer size via
  `rsync -axn --stats` and checks destination free space against pending
  transfer plus a 50 GiB reserve before starting `rsync -ax` (failing closed if
  destination free space cannot be determined).
- For multi-phase builds or copies, recheck free space between phases to
  account for concurrent writers.

## 2. Cache and image budgets

- **Docker BuildKit GC (`hosts/server-1/storage/docker-daemon.json`):**
  merged into `/etc/docker/daemon.json` with `defaultKeepStorage: 12GB` and a
  10 GB unused-for-168h rule, plus default `json-file` log rotation (`10m` x 3).
  Docker requires `sudo systemctl restart docker` to activate `builder.gc` and
  default logging changes (SIGHUP does not hot-reload them). BuildKit GC is
  **not** a hard quota during an active build: always keep the copy/build
  preflight guard ahead of large builds.
- **Image retention:** keep currently deployed images plus one explicit
  rollback image per locally built service. Never run `docker system prune -a --volumes`
  or remove application volumes during routine cleanup.
- **Package caches (`infra-cache-maintain.timer`):** runs weekly as the
  non-root owner, skips automatically if any `npm`/`uv`/`pip`/`pnpm`/`yarn`
  process is active, prunes only `~/.npm/_cacache` (>2 GiB, entries >14d) and
  `~/.cache/uv` (>2 GiB), and logs actual `df` root deltas. Never blanket-delete
  `~/.cache` (browser runtimes and installer artifacts live there).

## 3. Persistent log bounds and audit noise

- **journald:** `/etc/systemd/journald.conf.d/50-storage-limit.conf` enforces
  `SystemMaxUse=1G`, `SystemKeepFree=10G`, `MaxFileSec=1month`.
- **Docker containers:** every `server-1` Compose stack sets `json-file` with
  `max-size: 10m` and `max-file: 3` (including `ai-gateway` and
  `media-extract`), backed by the daemon default in `/etc/docker/daemon.json`.
  Existing containers pick up updated log limits when recreated.
- **Append-only boot service log:** `/etc/logrotate.d/t3code-boot-service`
  rotates `boot-service.log` at 100 MiB (5 compressed generations) using
  `copytruncate`, which is compatible with `StandardOutput=append:...` without
  restarting the service.
- **Komodo Periphery AppArmor denials:** `hosts/server-1/komodo/compose.yaml`
  omits the unnecessary host `/proc:/proc` bind mount and sets
  `PERIPHERY_STATS_POLLING_RATE=30-sec`. Container `/proc` already exposes host
  CPU/memory/load stats, while removing host PID visibility stops recurring
  `docker-default` AppArmor `ptrace(read)` denials without weakening AppArmor.

## 4. Category growth attribution and alerting

`infra-storage-metrics.timer` runs every 3 minutes (`Nice=19`,
`IOSchedulingClass=idle`, bounded single-filesystem traversal with an overall
time budget that never crosses mounts) and exports `host_storage_category_bytes`,
`host_storage_category_scrape_error`, and `host_storage_metrics_timestamp_seconds`
via OTLP/HTTP to local Alloy (`http://127.0.0.1:4318/v1/metrics` -> Prometheus)
as well as `/var/lib/infra-storage-metrics/storage_categories.prom`. The 3-minute
cadence keeps all series fresh inside Prometheus's 5-minute default lookback.

Categories: `scratch`, `backup_staging_root`, `backup_staging_dedicated`
(emitted with `accounting="physical_other_fs"` only when `/var/lib/infra-backup/staging`
is on a separate filesystem from `/`), `logs_journal`, `logs_t3`, `logs_docker`,
`media_root`, `caches_pkg`, `docker_var_lib_root`, and Docker logical categories
(`docker_*_logical`). Failed or timed-out measurements are omitted from
`host_storage_category_bytes` and reported via `host_storage_category_scrape_error=1`.

> **Accounting caveat:** Docker with the containerd image store shares layers
> and content blobs across images, build cache, and container rootfs. Do **not**
> sum `accounting="logical_shared"` or `accounting="physical_other_fs"`
> categories into root physical bytes; use `accounting="physical_single_fs"`,
> `docker_var_lib_root`, and `node_filesystem_avail_bytes` for true physical
> root consumption.

Root-disk threshold and exhaustion-projection alerts (`HostRootDiskLow` <75 GiB,
`HostRootDiskCritical` <30 GiB, `HostRootDiskFillingFast`, `HostRootDiskFillsWithin24h`)
live in `hosts/server-1/observability/prometheus-rules.yml`.

## 5. Incident response and periodic review

1. Check `df -h /` and `/var/lib/infra-storage-metrics/storage_categories.prom` (or `topk(10, host_storage_category_bytes)` and `delta(host_storage_category_bytes[1h])` in Grafana) before deleting anything.
2. Pause active bulk copies/builds; reclaim only disposable caches first (`docker builder prune --keep-storage 12GB`, `infra-cache-maintain`, `journalctl --vacuum-size=1G`) and record paths + `df` deltas.
3. Never delete non-cache state, databases, media, or snapshots without explicit owner review and verified recovery copies. Review `df -h`, BuildKit cache, scratch trees, and backup staging space reports monthly.
