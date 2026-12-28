# Migrate Loki to private-home

The first change stages a parallel Loki cluster. Its Flux Kustomization is
suspended. Compose still owns production ingestion and its 14-day local
history. This change adds no HTTPRoute, production writer, or Grafana
datasource. Test the new cluster using Kubernetes-authorized loopback
port-forwards.

## Preserve the existing log history

Loki's Compose filesystem is excluded from routine backups. Before moving
writes, take a consistent archive of `/opt/observability/data/loki` on
server-1 and store a protected copy on another node. The archive contains
full log payloads. Stop only the Compose Loki service while archiving the
directory, retain the WAL and active TSDB index, and restart it immediately.
Keep Alloy and other writers running so their existing retries can bridge
the brief outage. Verify `/ready` and a fresh log query afterwards.

Transfer the archive over SSH, compare checksums, and restore into an
isolated instance of the old Loki image with its original configuration.
Confirm a historical range query returns records before relying on the copy.
Capture another consistent copy before the final writer cutover. Retain the
old store for its 14-day overlap and keep the protected copy until the
migration and recovery checks pass. A point-in-time copy excludes logs
written after its capture.

## Provision three storage nodes

Loki 3.7.11 runs in monolithic mode with replication factor three. Writes
need two acknowledgments. Schedule one replica on each of the three
private-home control-plane nodes. This tolerates one failed node and has no
margin for a second loss until the node recovers.

Create and mount a dedicated filesystem on every participating node at
`/var/lib/loki-storage`. Verify the chosen devices and free capacity first.
The filesystem needs at least 12 GiB usable and enough additional headroom
for the measured WAL, index cache, retention work and a B2 or network outage.
Configure each filesystem to mount after reboot through its normal host
provisioning. Confirm it with `findmnt --mountpoint /var/lib/loki-storage`.
Create the `data` subdirectory **inside the mounted filesystem** with owner
`10001:10001` and mode `0750`. Leave the underlying root-disk mountpoint empty
so a missing mount makes the Pod fail to start.

Label the three selected nodes with distinct values `1`, `2`, and `3` for
`homelab.example/loki-storage`. Do not reuse the PostgreSQL storage label.
The static local PVs retain data after claim removal. Their node affinity
and Pod anti-affinity keep WALs on separate hosts. A lost node leaves its
claim pinned until a replacement disk is deliberately provisioned.

## Object storage inputs

Use a dedicated private Backblaze B2 bucket and a dedicated app key scoped
to that bucket. The bucket must be reachable when server-1 is down. Give
the key listing, read, write and delete permissions. Check lifecycle rules
so deleted objects and older versions do not keep accruing indefinitely.
Do not set a lifecycle that deletes current chunks before Loki's 14-day
retention can run. Keep the full log payloads and all credentials private.

Apply the Loki namespace. Create Secret `loki/loki-object-storage` from
protected files with these keys:

| Key | Value |
| --- | --- |
| `LOKI_S3_ENDPOINT` | B2 S3 HTTPS endpoint |
| `LOKI_S3_REGION` | Region from that endpoint |
| `LOKI_S3_BUCKET` | Dedicated log bucket name |
| `LOKI_S3_ACCESS_KEY_ID` | Application key ID |
| `LOKI_S3_SECRET_ACCESS_KEY` | Application key |

Keep credential values out of arguments, logs and Git. Back up the recovery
inputs separately. The network policy allows cluster DNS and HTTPS to public
IPv4 destinations because vanilla Kubernetes NetworkPolicy cannot match B2's
DNS name. Only Loki Pods share memberlist and gRPC traffic. The ClusterIP
has no public listener and the namespace does not admit application clients
until follow-up policies are applied.

## Rehearsal and follow-up

Before resuming Flux, verify DNS and the API are still available during
a single-node failure and all three WAL mounts are present. Verify the
ConfigMap renders using the pinned image's `-verify-config=true`, then resume
the Loki Kustomization. Check three Ready Pods on distinct nodes, each with a
bound claim. Kubernetes port-forwarding reaches the rehearsal endpoint without
a public route:

```bash
kubectl --context private-home -n loki rollout status statefulset/loki
kubectl --context private-home -n loki port-forward --address 127.0.0.1 svc/loki 3310:3100
```

1. Push timestamped, numbered synthetic entries. Verify a query through a
   different replica returns them. Shut down one test replica abruptly,
   verify writes are still accepted through a surviving replica, and verify
   both the old and new entries can be read. Let that replica return and its
   WAL replay. Recheck the latest entries and ring membership.
2. Flush the synthetic entries and confirm another clean instance can query
   them from B2. Verify the compactor is elected and expiry works. Check that
   its persistent working directory has room for retention jobs.
3. Before sending real data, rehearse an object-store network interruption
   and recovery. Measure ingestion and validate available WAL space, warning
   signals, retries, and the queue limits on each source. Do not deliberately
   break the production source or assert lossless ingestion from an offline
   source. A backlog still on a failed node can be lost.
4. Add a Gateway-hosted, authenticated **push-only** endpoint in a follow-up.
   Deploy a redundant OTLP receiver with persistent queues and preserve
   redaction and forwarding. Tune producer and receiver retries before cutover.
   During dual-write, cap retries on the trial destination so it cannot stall
   delivery to the current one.
5. Add a read-only Grafana query path and a second datasource. Compare queries
   and numbered entries through a controlled server-1 outage. Make new Loki
   the default only after testing the full write and read paths, including the
   period after an ingester heartbeat expires. Keep historical queries on the
   old source until they fall outside the retention window.

Rollback during rehearsal means suspending Loki and scaling only its
StatefulSet to zero. Keep the PVCs, archived history and B2 objects. To
retire the manifests, remove the Flux Kustomization and its sparse checkout
entry first, wait for the live source to apply that list, then remove the
application folder in a later PR. Pruning is disabled, so live resources need
explicit cleanup after confirming the data no longer needs them.
