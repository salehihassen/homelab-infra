# Move Grafana to private-home

The first observability migration runs Grafana in K3s and reads the existing
Compose Loki and Prometheus through an authenticated HTTPS bridge. Loki storage,
the Prometheus TSDB and Alloy's Docker collection, telemetry queues and
Langfuse export stay on server-1. Loki and OTLP writer endpoints keep their
current behavior.

The Flux Kustomization ships suspended. Merging stages the manifests without
starting Grafana or changing the live Compose project. The first destination
is `grafana-k3s.<PRIVATE_ZONE>`. Compose Grafana continues evaluating alerts
while the new instance is checked. The Kubernetes instance is a point-in-time
SQLite copy. Changes made in one UI do not replicate to the other.

## Prepare on server-1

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
4. Label only server-1 `homelab.example/grafana-storage=true`. On that node,
   create `/opt/observability-k3s/grafana` owned by `472:472` with mode
   `0750`. Keep the directory separate from the Compose Grafana data. Start
   with an empty destination and copy `grafana.db` using the SQLite online
   backup API or the existing consistent Restic export. Verify the snapshot
   with `PRAGMA integrity_check`. With the destination offline, install the
   verified snapshot as `grafana.db`, owned by `472:472` with mode `0640`.
   Check that no old `grafana.db-wal` or `grafana.db-shm` files remain alongside
   the replacement. Archive the previous destination database and its sidecars
   together before replacing them. Set the file ownership explicitly on the
   node because the local volume does not fix imported file permissions.
   Do not copy a live database with ordinary file copy. Audit installed plugins
   and copy any required compatible plugin directories separately as UID 472.
5. Apply the Grafana namespace manifest. Create `grafana/grafana-runtime`
   from protected files with keys `admin-password`, `encryption-key` and
   `bridge-password`. Use the existing Grafana encryption key that matches
   the imported database. For installations using the image default, read it
   from the running version's defaults with credential-safe handling. The
   bootstrap admin password does not replace the existing SQLite login. The
   dedicated bridge password is the raw value from step 1.
6. Add the destination directory to `paths` and its `grafana.db` to `sqlite`
   in server-1's untracked `hosts/server-1/backup/host.local.yaml` after the
   verified copy exists. If storing recovery secrets on server-1, declare the
   protected credential directory too. Verify the live backup plan, capture
   and restore the destination database and matching encryption key before
   treating the K3s copy as authoritative.

## Rehearse and cut over

Add A and AAAA records for `grafana-k3s` pointing to both ingress nodes as
described in [the Gateway guide](gateway.md#adding-a-site). Change the Grafana
Flux Kustomization to `suspend: false` in the activation change. Verify the
Pod is on the storage node, the PVC is bound, and the route is accepted.
Sign in over Tailscale, open the tracked dashboards, and query an old and a
recent range in each datasource. Verify fresh Compose logs, agent metrics
and trace delivery to Langfuse. The bridge serves query endpoints only.
Streaming Loki tail and datasource administration are outside this pilot.

Keep editing dashboards and notification configuration in the Compose
instance during rehearsal. Before making K3s Grafana authoritative, freeze
edits, scale the K3s workload down under suspended reconciliation, repeat
the verified SQLite copy, ownership and sidecar checks from step 4, and
resume reconciliation. Move alert evaluation and protected Discord delivery
in a follow-up before retiring Compose Grafana. Alert
evaluation is disabled on the K3s copy to prevent duplicate notifications.

To roll back the rehearsal, suspend Flux and scale StatefulSet `grafana` to
zero. Remove the rehearsal DNS records and HTTPRoute if retiring the pilot.
With pruning disabled, explicitly remove resources that should disappear.
Retain the PVC, snapshot and Secrets until recovery is no longer needed.
Remove the optional bridge settings and loopback Prometheus binding in the
Compose checkout when nothing uses them.

To retire the Git resources, use two merges. First remove the Grafana Flux
Kustomization from the cluster's `kustomization.yaml` and drop
`kubernetes/apps/grafana` from `sparseCheckout` in `flux-instance.yaml`.
Drop `hosts/server-1/observability/grafana` from the list in the same merge
if nothing in Flux imports its dashboard component. Wait for the live source
to drop the entries before deleting either folder in a later PR.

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

## Remaining migrations

Move Loki and Prometheus with an ingestion cutover and checks against existing
retention and query history. Replace the bridge with ClusterIP datasources.
Keep Alloy's Docker collector on server-1 while it needs the Docker socket,
and move cluster collection and OTLP relay only after rehearsing queue drain
and preserving the Langfuse export. Add Grafana MCP after K3s Grafana can
serve real queries and a dedicated Viewer identity has been tested.
