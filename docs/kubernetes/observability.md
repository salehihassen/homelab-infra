# Observability on private-home

Logs, metrics, dashboards and alerts for every private service run in the
private-home cluster. Grafana is at `https://grafana.<PRIVATE_ZONE>`, and
MCPHub's Grafana tools read the same data.

```
cluster Pods ── log-collector (Kubernetes API) ─────────────► Loki ◄─┐
server-1 Alloy: Docker logs, agent OTLP, host checks ─┐              ├─ Grafana ─► Discord
server-2 Alloy: Docker logs, journal ─────────────────┴─ Gateway ─► Loki, Prometheus
server-1 Alloy: agent traces ─► Langfuse (server-1)
```

server-1 and server-2 keep a collector because Docker logs have to be read on
the host that writes them. Agents still send OTLP to `OTEL_DOMAIN` on server-1,
which redacts it before forwarding.

| Part | Where it runs | Data |
|---|---|---|
| Loki | 3 replicas: server-1, server-5, NAS | Backblaze B2, 90 days; recent writes on each node |
| Prometheus | 1 replica on the NAS | Local volume, 90 days, no second copy |
| Grafana | 2 replicas | PostgreSQL; dashboards and alerts from Git |
| log-collector | 1 replica, any node | Read positions only |

Loki accepts writes while two of its three replicas are up. During a longer
outage every collector keeps retrying. Docker keeps up to 30 MB of logs per
container, so an outage that outlasts that loses the oldest lines. Agent logs
and metrics wait in a queue on disk; Prometheus accepts metrics up to 24 hours
late.

Email Assist's logs are filtered out by the collector, although its account could
read them. Node system logs from the cluster are
not collected either.

## Access from outside the cluster

Only these paths exist on the Gateway, each with its own account:

| Host | Paths | Secret | User |
|---|---|---|---|
| `loki.<PRIVATE_ZONE>` | push, OTLP logs, `/ready` | `loki/loki-writers` | `logshipper` |
| `loki.<PRIVATE_ZONE>` | `query_range` (Langfuse cost sync) | `loki/loki-readers` | `reader` |
| `metrics.<PRIVATE_ZONE>` | remote write, OTLP metrics | `prometheus/metrics-writers` | `metrics` |

Each Secret has one key, `.htpasswd`. Envoy Gateway accepts only `{SHA}`
hashes, so use long random passwords. The passwords are in server-1's
`/opt/observability/secrets`: `loki_writer_password`, `loki_reader_password`
and `metrics_writer_password`.

```bash
htpasswd_line() { # user, password file
  printf '%s:{SHA}%s\n' "$1" "$(tr -d '\n' < "$2" | openssl dgst -sha1 -binary | base64)"
}
htpasswd_line logshipper loki_writer_password | kubectl --context private-home -n loki \
  create secret generic loki-writers --from-file=.htpasswd=/dev/stdin
```

`grafana/grafana-ping-me` holds `bot-token`, `channel-id` and `user-id` for
Discord alerts.

## First setup

1. Label the NAS: `kubectl label node <nas> homelab.example/loki-storage=nas`.
   Don't reuse `1`, `2` or `3`: those select the dedicated Loki filesystems, which
   the NAS doesn't have.
2. **Before Loki has three replicas,** create the namespace and the third claim
   from `kubernetes/apps/loki/storage.yaml`. Otherwise the StatefulSet
   creates `data-loki-2` with the wrong storage class, and Flux can't correct it.
   Its `local-retain` class comes from the PostgreSQL manifests.
3. Create the `prometheus` namespace and the Secrets above.
4. After Flux applies everything, add DNS records for `loki`, `metrics` and
   `grafana` as in [gateway.md](gateway.md#adding-a-site), only for ingress
   nodes that are up. server-2 already pushes to `loki`, so its record moves it.
5. In server-1's `/opt/observability/.env`, set the three `CLUSTER_*_URL` values.
   Stop Compose Grafana first, or its alerts fire for metrics that have moved.
   Then recreate only `alloy`.
6. Recreate server-2's `alloy` to pick up its retry setting.
7. Set `LOKI_URL`, `LOKI_USERNAME` and `LOKI_PASSWORD_FILE` in the Langfuse cost
   sync's settings.
8. Import the Compose Loki and Prometheus history and compare it with the
   source before stopping them. Keep their data directories.
9. Flux doesn't prune, so delete the old bridge policy:
   `kubectl -n grafana delete networkpolicy grafana-to-compose-read-bridge`.

## If a node is lost

- **server-1 or server-5:** see [loki-migration.md](loki-migration.md#rehearsal-and-follow-up)
  for replacing a Loki replica's storage.
- **NAS:** metrics stop until it returns, and Loki runs on two replicas. The
  collectors queue metrics meanwhile.
