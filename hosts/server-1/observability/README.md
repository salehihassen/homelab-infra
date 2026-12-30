# server-1 collector

Alloy reads this host's Docker logs, receives telemetry from coding agents, and
checks the services and disks that Langfuse depends on. Logs and metrics go to
Loki and Prometheus in the private-home cluster, where Grafana and the alerts
run; see [`docs/kubernetes/observability.md`](../../../docs/kubernetes/observability.md).
Agent traces go to the `langfuse` stack on this host.

`grafana/` holds the dashboards and alert delivery used by the cluster's Grafana.
Change those files through a pull request; edits in the UI are not saved.

## Endpoints

- `127.0.0.1:12345`: Alloy's UI
- `127.0.0.1:4318`: OTLP/HTTP receiver for local agents
- `OTEL_DOMAIN`: the same receiver for other tailnet machines, through Caddy

`OTEL_DOMAIN` is write-only. It allows `/v1/traces`, `/v1/logs` and
`/v1/metrics`; other paths return 403. Each machine has its own Basic-auth
account in an untracked file under `/opt/observability/otel-writers/`. Manage them
with `scripts/otel-writer.sh add|remove|list`, which reloads Caddy.
`scripts/check-routing.py` enforces the path and auth boundary. See
[`docs/agent-telemetry.md`](../../../docs/agent-telemetry.md) for clients.

## Pipeline

1. Redact common secret formats in agent telemetry.
2. Map agent span attributes to Langfuse's fields and drop Codex's internal spans.
3. Send logs to Loki, metrics to Prometheus and traces to Langfuse.

Agent telemetry waits in a queue on disk while a destination is down
(`/opt/observability/data/alloy`; needs `--stability.level=public-preview`).
Docker logs are read again from where Alloy stopped, as long as Docker still
has them: this project's containers keep three 10 MiB files each.

Alloy also pushes its own metrics, five disk checks and seven dependency probes.
Password files are polled, because the host can run out of inotify instances and
Alloy then fails to start.

`/opt/observability/.env` holds `HOST_LABEL`, the subnet and the cluster URLs.
Push passwords are in `/opt/observability/secrets`.

## Disk alerts

| Alert | Fires when | Wait | Severity |
|---|---|---|---|
| `HostRootDiskLow` | root has under 75 GiB available | 10m | warning |
| `HostRootDiskCritical` | root has under 30 GiB available | 2m | critical |
| `HostRootDiskFillingFast` | the last hour's trend reaches zero within 4 hours and at least 10 GiB was used since the hour's peak | 5m | critical |
| `HostRootDiskFillsWithin24h` | the last 6 hours' trend reaches zero within 24 hours and at least 10 GiB was used since that window's peak | 30m | warning |
| `TelemetryDiskLow` | another telemetry filesystem is under 15 percent available | 5m | warning |

The trend alerts require most of their window's samples (90 of 120, 540 of
720), so a new or gappy series stays quiet; `TelemetryDiskMetricsMissing`
covers a missing root mount. Replaying these rules over the 14 days before
they were added flagged only the November root exhaustion and its recovery.

When a root alert fires:

1. Check `df -h /` and which category grew: agent scratch and worktrees,
   Docker (`docker system df`), backup staging, container logs, and media/download directories.
2. Stop or pause the process that is writing before deleting anything. Prefer
   removing regenerable data (build caches, unused images, finished scratch)
   and leave backup staging to its job's own cleanup.
3. Grafana's **Telemetry health** dashboard shows the free-space history.

Validate changes with `bash scripts/validate-stack.sh alloy` and
`bash scripts/validate-stack.sh prometheus`.

## Security note

Alloy mounts Docker's socket read-only so it can discover containers, labels, and
their log streams. A read-only mount still exposes powerful Docker API metadata;
only trusted images/configuration should receive it. If Alloy were used solely as
an OTLP receiver for applications that actively push logs, it would not need the
socket. Here it is needed specifically for automatic collection of existing
Docker stdout/stderr logs.
