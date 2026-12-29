# Migrate Loki to private-home

Flux manages two Loki replicas while the third storage node is offline.
Replication factor stays at three, so both active replicas must acknowledge
writes. This enables tests and reconciliation while the other node is down.
It provides no write availability during a replica loss or rolling restart.
Use Kubernetes-authorized loopback port-forwards for synthetic writes.
Production ingestion and the 14-day legacy history remain on Compose.
There is no client HTTPRoute or production Grafana datasource here.

When the third node is healthy, provision and label its WAL filesystem,
restore the StatefulSet to three replicas in Git, and verify that the third
claim binds before the full failover rehearsal. Do not switch production
writers until that test passes.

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
the key listing, read, write and delete permissions. Configure the bucket lifecycle to remove hidden
versions with `daysFromHidingToDeleting` (for example, 1 day) and leave
`daysFromUploadingToHiding` unset so Loki controls when live objects expire.
Measure object growth and requests during rehearsal. With three writers,
storage can approach three times the ingested volume if chunks do not
deduplicate. Keep the full log payloads and all credentials private.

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

Before the three-node rehearsal, verify DNS and the API are still
available during a single-node failure and all three WAL mounts are present. Verify the
ConfigMap renders using the pinned image's `-verify-config=true`, before reconciling the three-replica configuration. Check three Ready Pods
on distinct nodes, each with a
bound claim. Kubernetes port-forwarding reaches the rehearsal endpoint without
a public route:

```bash
kubectl --context private-home -n loki rollout status statefulset/loki
kubectl --context private-home -n loki port-forward --address 127.0.0.1 pod/loki-0 3310:3100
# On a separate terminal:
kubectl --context private-home -n loki port-forward --address 127.0.0.1 pod/loki-1 3311:3100
```

1. Label timestamped, numbered synthetic entries with a distinct label such
   as `migration_rehearsal` so they are easy to filter. The Kubernetes
   manifests use Loki's single tenant, so these entries share the production
   tenant until retention removes them. The isolated container rehearsal
   used its own fixture tenant and index prefix.
2. Verify queries through both replicas. During a planned control-plane node
   outage, measure read and write continuity through endpoint removal and
   ring heartbeat expiry. Check `/ring`, `/distributor/ring`,
   `/scheduler/ring`, `/compactor/ring` and `/memberlist` on surviving Pods.
   Confirm the replica rejoins and replays its WAL when the node returns.
   Separately test a network partition and a replica starting without DNS.
   After connectivity returns, confirm gossip converges within the periodic
   rejoin cycle. Configure monitoring for fewer than three memberlist peers
   or healthy ingesters before production use.
3. During a rehearsal with one replica unavailable, verify a StatefulSet
   template update does not take down a second replica. The rolling update
   limit protects controller-initiated changes while the disruption budget
   governs evictions.
4. Flush the synthetic entries and confirm another clean instance can query
   them from B2. Verify one compactor is elected. In an isolated rehearsal
   with shortened retention, move compactor leadership after index cleanup
   and before chunk deletion. Verify the successor consumes pending markers
   from B2 under `deletion-markers/` and expired chunks are deleted.
   Measure memory while replaying WAL and running concurrent queries, plus
   the endpoint drain and shutdown times during a rolling restart.
5. Before sending real data, rehearse an object-store network interruption
   and recovery. Measure ingestion and validate available WAL space, warning
   signals, retries, and the queue limits on each source. Do not deliberately
   break the production source or assert lossless ingestion from an offline
   source. A backlog still on a failed node can be lost.
6. Add a Gateway-hosted, authenticated **push-only** endpoint in a follow-up.
   Deploy a redundant OTLP receiver with persistent queues and preserve
   redaction and forwarding. Tune producer and receiver retries before cutover.
   During dual-write, cap retries on the trial destination so it cannot stall
   delivery to the current one. Measure steady and burst rates per writer.
   A global ingestion limit is shared across distributors, and a reused
   connection may send all of a client's traffic to one replica. Set and
   test explicit ingestion and burst limits before switching traffic.
7. Add a read-only Grafana query path and a second datasource. Compare queries
   and numbered entries through a controlled server-1 outage. Make new Loki
   the default only after testing the full write and read paths, including the
   period after an ingester heartbeat expires. Keep historical queries on the
   old source until they fall outside the retention window.

Routine restarts replay the local WAL. Before a planned scale-down, stop
incoming writes and use per-Pod loopback forwards to call
`POST /ingester/shutdown?flush=true&terminate=false&delete_ring_tokens=false`.
Confirm the flush completes and the latest accepted entries can be queried
from object storage before stopping the final replica. If B2 is unavailable,
retain the WAL and defer any action that would discard it.

For rehearsal rollback suspend its Kustomization and scale only the Loki
StatefulSet to zero. Keep the PVCs, archived history and B2 objects. If a
node is permanently lost, fence it before force-deleting its stuck Pod.
For a disk replacement on the same node, preserve the bound claim and
restore its local mount before allowing the Pod back. For a node replacement,
confirm the other replicas and bucket hold the required data, then replace
the failed ordinal's PVC and provide a new local PV on its replacement node.
The old Retain PV becomes Released and keeps the old claim UID. Preserve it
for recovery. Reusing it requires a separate verification of the underlying
volume and explicit removal or replacement of its old claim reference.
Never assign the same placement label to two nodes. Verify the new claim
binds to the replacement storage before accepting traffic. To
retire the manifests, remove the Flux Kustomization and its sparse checkout
entry first, wait for the live source to apply that list, then remove the
application folder in a later PR. Pruning is disabled, so live resources need
explicit cleanup after confirming the data no longer needs them.
