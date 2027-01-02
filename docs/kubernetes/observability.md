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

`grafana/grafana-runtime` holds `admin-password`, `encryption-key`,
`db-password` and `db-ca`. The database password must match
`postgres/grafana-db-password`, and the encryption key has to stay the same for
Grafana to read its stored credentials.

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
   nodes that are up.
5. In server-1's `/opt/observability/.env`, set the three `CLUSTER_*_URL` values and
   recreate `alloy`.
6. Set `LOKI_URL`, `LOKI_USERNAME` and `LOKI_PASSWORD_FILE` in the Langfuse cost
   sync's settings.

## Object storage inputs

Loki keeps everything under the prefix `loki/` of the cluster's private
Backblaze B2 bucket, which other backups share under their own prefixes
(`vms/<vm>/` for the VMs). Use a dedicated app key scoped to that bucket and,
once the objects have moved, to the file name prefix `loki/` (no leading
slash, with the trailing one). The bucket must be reachable when server-1 is down. Give
the key listing, read, write and delete permissions. Configure the bucket lifecycle to remove hidden
versions with `daysFromHidingToDeleting` (for example, 1 day) and leave
`daysFromUploadingToHiding` unset so Loki controls when live objects expire.
With three writers, storage can approach three times the
ingested volume if chunks do not deduplicate. Keep the full log payloads and all credentials private.

Apply the Loki namespace. Create Secret `loki/loki-object-storage` from
protected files with these keys:

| Key | Value |
| --- | --- |
| `LOKI_S3_ENDPOINT` | B2 S3 HTTPS endpoint (no longer read: the config builds `s3.<region>.backblazeb2.com`) |
| `LOKI_S3_REGION` | Region from that endpoint |
| `LOKI_S3_BUCKET` | The cluster's shared bucket name |
| `LOKI_S3_ACCESS_KEY_ID` | Application key ID |
| `LOKI_S3_SECRET_ACCESS_KEY` | Application key |

## PostgreSQL trust rotation

CNPG's generated CA currently has a 90-day lifetime and renews before expiry.
Grafana's copy does not renew by itself. An expired copy can make both Pods
lose database access. Use a trusted operator task scheduled daily from a host
that can reach private-home during a server-1 outage. Keep the operator
credentials outside the Grafana Pods. Schedule the following helper. It
compares the public `ca.crt` with the runtime copy, updates only that key when
it changes, and uses its digest to roll the Deployment once per CA. Wire the
task's failure result to operator alerting. It fails on fewer than seven days
remaining in the source certificate or if the rollout does not become Ready.

```bash
python3 scripts/refresh-grafana-db-ca.py
```

Check the copied certificate separately while troubleshooting:

```bash
kubectl --context private-home -n grafana get secret grafana-runtime \
  -o jsonpath='{.data.db-ca}' | base64 -d | openssl x509 -noout -checkend 604800 -enddate
```

Copy only `ca.crt`. The CNPG CA Secret also holds the signing key and must
stay inaccessible to Grafana's runtime identity.

## Loki storage and restarts

The control-plane replicas keep their recent writes on a dedicated filesystem.
To prepare one:

1. Mount a filesystem with at least 12 GiB usable, plus room for a B2 outage, at
   `/var/lib/loki-storage`, and make it mount at boot. Check it with
   `findmnt --mountpoint /var/lib/loki-storage`.
2. Create `data` **inside the mounted filesystem**, owner `10001:10001`, mode
   `0750`. Leave the root disk's mountpoint empty, so Loki refuses to start when
   the mount is missing.
3. Label the node `homelab.example/loki-storage` with an unused value: `1`, `2`
   or `3`. Each matches one static volume in `kubernetes/apps/loki/storage.yaml`.

Routine restarts replay the local WAL. Before a planned scale-down, stop
incoming writes and use per-Pod loopback forwards to call
`POST /ingester/shutdown?flush=true&terminate=false&delete_ring_tokens=false`.
Confirm the flush completes and the latest accepted entries can be queried
from object storage before stopping the final replica. If B2 is unavailable,
retain the WAL and defer any action that would discard it.

If a node is permanently lost, fence it before force-deleting its stuck Pod.
For a disk replacement on the same node, preserve the bound claim and
restore its local mount before allowing the Pod back. For a node replacement,
confirm the other replicas and bucket hold the required data, then replace
the failed ordinal's PVC and provide a new local PV on its replacement node.
The old Retain PV becomes Released and keeps the old claim UID. Preserve it
for recovery. Reusing it requires a separate verification of the underlying
volume and explicit removal or replacement of its old claim reference.
Never assign the same placement label to two nodes. Verify the new claim
binds to the replacement storage before accepting traffic.

## If a node is lost

Loki keeps working with two of its three replicas. Prometheus runs only on the
NAS: while that is down, metrics stop and the collectors queue them. Grafana
runs on the other node.

## The Compose stack this replaced

server-1 ran Loki, Grafana and Prometheus in Compose until 2026-12-30. Their
history was imported here. Imported log lines carry the label `origin="compose"`.
The final archives are on the NAS, and the old data directories remain under
`/opt/observability/data` until the owner removes them. When removing `grafana`,
also remove its `paths` and `sqlite` entries from
`hosts/server-1/observability/backup.yaml`, or the nightly backup fails.

## Moving Loki's objects under `loki/`

Loki used to write to the bucket's root (`fake/` for chunks, `index/` and
`deletion-markers/`). To move an existing store under the prefix, with the
cluster on the commit that adds `storage_prefix: loki`:

1. `flux suspend kustomization loki`, then
   `kubectl -n loki scale statefulset loki --replicas=0` and wait for the Pods
   to stop. Each ships its index on the way down; unflushed chunks stay in its
   WAL. Collectors buffer and replay afterwards.
2. Copy the three folders server-side, with Loki's key:
   `rclone copy b2:<bucket>/<folder> b2:<bucket>/loki/<folder>` for `fake`,
   `index` and `deletion-markers`, then `rclone check` each pair.
3. `flux resume kustomization loki`. The Pods start on the new config, replay
   their WALs and write only under `loki/`.
4. Query logs from before the move, and list the root to see nothing new
   arrives there. Then `rclone purge` the three root folders.
