# Move Grafana to private-home

> **Superseded by [observability.md](observability.md).** Kept until the
> Compose stack is removed; the recovery steps below still apply.

Two Grafana replicas run on different private-home storage nodes. They share
a fresh database on CloudNativePG, its primary Service follows failover, and
its existing WAL and nightly backups cover Grafana's database. Both replicas
use the same credential encryption key. Writable Pod files are scratch.
The Gateway relays on the two storage nodes serve `grafana-k3s.<PRIVATE_ZONE>`.

The Grafana and database Flux Kustomizations ship suspended. The shared
PostgreSQL Kustomization applies the Grafana authentication rules at merge.
Compose Grafana
continues to evaluate alerts during rehearsal. Loki, Prometheus and Alloy
still run on server-1. The optional authenticated bridge lets Grafana query
their history. Losing server-1 leaves Grafana and its database available, with
log and metric queries through the bridge unavailable until server-1 returns.

## Prepare

1. Bring the deployment checkout to the merged revision through the usual
   [Compose procedure](../../RUNBOOK.md). Set `OBSERVABILITY_READ_DOMAIN`
   to `observability-read.<PRIVATE_ZONE>` and
   `OBSERVABILITY_READ_PASSWORD_HASH` in the untracked observability routing
   file. Generate a dedicated URL-safe password into a protected file. Use
   Caddy's bcrypt hash encoded as a single Base64 line, following the existing
   Loki writer setting. Keep the raw password out of shell arguments and logs.
2. Verify the bridge hostname resolves to server-1's Tailscale **IPv4** address.
   Give it a site-specific A record if needed. Set `GRAFANA_BRIDGE_CIDR` in the
   private-home `flux-system/cluster-settings` Secret to that address as a
   single `/32`. If DNS returns IPv6, configure the bridge hostname for IPv4
   before proceeding. The NetworkPolicy permits only the selected address
   on TCP 443 and cluster DNS.
3. In the active Compose project, run `docker compose up -d prometheus caddy`
   to install the loopback-only Prometheus binding and Caddy bridge. Expect a
   brief Prometheus and Caddy restart. Confirm authenticated GET queries work
   on both prefixes. Requests without credentials and requests to Loki push,
   Prometheus write, OTLP and admin paths must fail. Confirm existing log and
   OTLP ingestion still work.
4. Inventory users, service accounts, dashboards, folders, permissions,
   alert settings and plugins that exist only in Compose Grafana. The new
   database bootstraps from Git for tracked dashboards and datasources.
   Export UI-only dashboards and recreate users, permissions, and tokens as
   needed. Keep the Compose SQLite backup and its encryption key for rollback.
   Rehearse any data transfer separately before granting production access.
5. Apply the Grafana namespace manifest. Create these Secrets from protected
   files. Generate a fresh URL-safe database password and a separate strong
   encryption key. Keep the files out of Git and back them up separately from
   the database. Use the same database password in both namespaces and the
   existing bridge password from step 1.

   | Namespace | Secret | Keys |
   | --- | --- | --- |
   | postgres | `grafana-db-password` | type `kubernetes.io/basic-auth`, username `grafana`, password |
   | grafana | `grafana-runtime` | `admin-password`, `encryption-key`, `bridge-password`, `db-password`, `db-ca` |

   Set `cnpg.io/reload=true` on the role password Secret. For `db-ca`, copy
   only the public `ca.crt` from `postgres/postgres-ca`. Grafana verifies the
   certificate for `postgres-rw.postgres.svc.cluster.local`. Set up recurring
   CA refresh and expiry monitoring before enabling Grafana (see below).
   Keep the encryption key stable so both replicas can read datasource
   credentials and restored data.
6. Verify the two eligible nodes have room for both Grafana and PostgreSQL.
   The database role is isolated to its own database over TLS and capped at
   12 connections. Each Grafana replica uses at most four. Verify the backup
   plan covers the protected Secrets and their recovery files.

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

## Rehearse and cut over

Before claiming server-1 failover, make cluster DNS redundant. Verify two Ready
CoreDNS Pods are on distinct nodes, with at least one off server-1. The
current single Pod is on server-1. Use the cluster's CoreDNS deployment
configuration to make the change persistent and verify it after a K3s restart.
Grafana can require DNS again to reconnect after a database interruption.

Add A and AAAA records for `grafana-k3s` pointing to both ingress nodes as
described in [the Gateway guide](gateway.md#adding-a-site). In a follow-up,
set both `grafana-database` and `grafana` to `suspend: false`. Verify the role
and database are applied and the two Grafana Pods run on different nodes.
On a fresh database one replica can exit while the other holds Grafana's
migration lock. Check that Kubernetes retries it and both become Ready.
Sign in, open both tracked dashboards, and compare old and new Loki and
Prometheus queries. The bridge supports bounded read endpoints, including
Loki discovery. Streaming Loki tail and datasource administration require
separate routes and are outside this rehearsal.

Test loss of a Grafana Pod and confirm the session and dashboards remain
available through the other. Rehearse CNPG primary failover separately and
check that Grafana reconnects when the primary Service moves. During a
controlled server-1 outage, verify the UI and tracked dashboards still open,
that queries to the Compose bridge fail visibly, and that they recover after
the host returns.

Keep Compose Grafana authoritative for notifications. Before moving the
alert evaluator, configure Grafana alerting HA peering using a headless
Service, `ha_peers`, and matching TCP and UDP 9094 NetworkPolicies. Rehearse
notification delivery and deduplication with one replica offline. Verify
plugin provisioning before retiring Compose Grafana.
To roll back the rehearsal, suspend the Grafana Kustomization and scale its
Deployment to zero. Suspend `grafana-database` if rolling back its reconciliation
as well. Preserve the database, credentials and Compose backup.
Remove the rehearsal route, DNS and bridge only after verifying no remaining
clients use them. With pruning disabled, remove any retained resources explicitly.

To retire the Git resources, use two merges. First remove the Grafana Flux
Kustomization from the cluster's `kustomization.yaml` and drop
`kubernetes/apps/grafana` from `sparseCheckout` in `flux-instance.yaml`.
Drop `hosts/server-1/observability/grafana` from the list in the same merge
if nothing in Flux imports its dashboard component. When retiring the database,
first remove the `grafana-database` Kustomization from
`kubernetes/clusters/private-home/databases.yaml` and drop
`kubernetes/databases/private-home-postgres/app-databases/grafana` from the
same sparse list. Wait for the live source to drop the entries before
deleting the corresponding folders in a later PR.

```bash
kubectl --context private-home -n flux-system get gitrepository flux-system -o jsonpath='{.spec.sparseCheckout}'
```

Deleting any folder that the live source still lists blocks every private-home
Flux fetch. If only Compose Grafana is retired, retain the dashboard component
while K3s Grafana imports it, or move it and update the component reference and
sparse list first. Remove the Grafana allow policy from the Gateway manifests.
After Flux reconciles that revision, delete the retained policy.

```bash
kubectl --context private-home -n envoy-gateway-system delete networkpolicy envoy-to-grafana --ignore-not-found
```

When retiring the database, stop Grafana first and verify a final backup.
After the database Kustomization is removed from Git and Flux, delete the
retained `Database/grafana` and `DatabaseRole/grafana` objects in `postgres`
if they are no longer needed. Their retain policies leave the actual
database and login intact. Keep both Grafana `pg_hba` lines while that login
can still connect. If permanently decommissioning the database, explicitly
retire the login and database through the DBA workflow, verify the login is
gone, then remove its `pg_hba` entries in a later change. Keep the
credentials and matching key while a restore may still need them.

## Remaining migrations

1. Protect the current Loki history off server-1 within the approved storage
   boundary. Back up a consistent copy of the filesystem TSDB and verify that
   an isolated Loki can query it. Current retention is 14 days.
2. Deploy Loki with replication factor three, one ingester and dedicated WAL
   storage per control-plane node, and object storage that survives server-1
   loss. Use a dedicated private B2 bucket and scoped key for log storage.
   Rehearse write quorum and query availability before adding real logs.
3. Move authenticated Loki push and OTLP ingress off server-1. Dual-write with
   bounded retries during rehearsal. Measure retry and queue limits, then
   cut over after comparing numbered log records during a server-1 outage.
   Keep Alloy's Docker collector local to each source and preserve redaction
   and Langfuse forwarding. Logs that never left a failed source may be lost.
4. Point Grafana at the new Loki query service and keep the legacy history
   available for its retention window. Plan Prometheus and alert failover
   separately. Test a scoped Grafana Viewer identity before adding Grafana MCP.
