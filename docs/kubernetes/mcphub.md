# MCPHub on private-home

One non-root Deployment runs MCPHub 1.3.15 behind the private Gateway.
Its dedicated database and login live in the [shared PostgreSQL 18
cluster](private-home-apps.md#the-clusters-postgresql). CloudNativePG installs
`vector` and `uuid-ossp` in this database. The app needs no superuser rights
or PVC. The pool uses four connections against a role limit of eight.

## What survives

PostgreSQL holds MCPHub's configuration, accounts, bearer key hashes and
database-backed OAuth records. B2 holds the cluster's WAL and nightly base
backups. The [server-1 backup declaration](../../hosts/server-1/backup/host.yaml)
includes `/opt/mcphub/credentials` in its separate Restic snapshots. Use
this directory on server-1 for both provisioning steps. After the first
backup and each rotation, verify a restore to a protected scratch directory
against the original files without printing their contents. Keep the Restic
recovery credentials off-host. Restore the matching encryption key before
starting MCPHub against a recovered database.

The ConfigMap and bootstrap Secret seed **an empty database only**. This
cutover imports the reviewed toy configuration and existing harness keys,
not ad hoc changes inside an old Pod. Export any such changes privately
before merging. MCPHub 1.3.15 generates new group IDs during import but
copies the original key scopes. The bootstrap uses the pinned image's ORM
to insert the seed groups with their original UUIDs before that import.
If first boot stops before admin creation, the next import skips keys
already present with the expected hash and scope. Conflicting or duplicate
keys stop startup. Inspect the database before retrying and never print
token values. Recheck this behavior on upgrades.

Once users exist, manage accounts, scopes and keys in MCPHub. Changing
seed files or restarting the Deployment does not rotate stored credentials.
Keep the JWT and credential encryption keys stable across restarts and
restores. The toy message, active connections and memory-backed scratch
files remain disposable. The dashboard and downstream OAuth server are
disabled. No external integrations or Internet egress are enabled.

## Activity log and cleanup

The initial import sets `activityLog.storeToolPayload` to `false`. MCPHub
records omission markers instead of tool arguments and results. A later
seed edit cannot change this setting in an existing database. Check the
stored setting before adding integrations. Treat activity metadata (tool,
user, key name, source IP, timing, status and possible error text) as
sensitive. It also enters WAL and database backups.

MCPHub 1.3.15 does not expire these rows automatically. Monitor free space
on the shared PostgreSQL volumes and review activity growth before adding
traffic. To remove records older than a chosen retention window, use the
loopback port-forward below with an administrator session authorized for
`diagnostics.manage`. For example, `DELETE /api/activities/cleanup?daysOld=30`
removes activity older than 30 days. Check the returned deletion count.
Keep this endpoint off the Gateway. Cleanup does not erase existing backups.

## Toy MCP and harness permissions

The dependency-free stdio server stores one message in memory. `get_message`
reads it; `set_message` replaces it. It has no filesystem or network actions.
The same upstream is exposed through two groups:

- `/mcp/toy-read`: reader key, only `toy-get_message`.
- `/mcp/toy-write`: writer key, `toy-get_message` and `toy-set_message`.
- Equivalent legacy clients can use `/sse/toy-read` or `/sse/toy-write`.

Both keys are personal (`kind: user`) keys owned by the seeded administrator,
restricted to one **group ID**, not unrestricted administrator API credentials.
Group scope is enforced even for an administrator owner. They cannot authenticate
management APIs or escape through another group, a direct-server endpoint, or
the global catalog. Global routing is disabled. Explicit tool-name selections
also keep newly added tools out of both groups. Prompts and resources are empty.
The read-only annotation is descriptive; the allowlist enforces access.

No unrestricted credential is supplied to a harness. Keep its administrator
password, JWT secret, Kubernetes credentials and the other harness's key outside
that harness's environment. A client that can read the operator's Secret or edit
the configuration is outside this restriction. Only the reviewed toy command is
launched: admin-owned stdio is trusted code running as the hub's OS user.

## Provision and rehearse

Before merging, provision the database inputs below. On an existing pilot,
keep `mcphub-bootstrap` and skip its generation. For a fresh install, start
with the namespace and bootstrap inputs:

```bash
kubectl --context private-home get nodes -L homelab.example/cluster
kubectl --context private-home apply -f kubernetes/apps/mcphub/namespace.yaml
```

Generate independent high-entropy values into a private directory outside Git.
Keep the original keys securely so the harness configuration can be restored.
Never put values in command arguments, console output or a tracked Secret YAML.

```bash
credential_dir=/opt/mcphub/credentials
install -d -m 700 "$credential_dir"
python3 - "$credential_dir" <<'PY'
from pathlib import Path
import os, secrets, sys
os.umask(0o077)
directory = Path(sys.argv[1])
for name in ('admin-password', 'jwt-secret', 'reader-token', 'writer-token'):
    # Exclusive create prevents accidentally replacing working credentials.
    with (directory / name).open('x') as output:
        output.write(secrets.token_hex(32))
PY
kubectl --context private-home -n mcphub create secret generic mcphub-bootstrap \
  --from-file=admin-password="$credential_dir/admin-password" \
  --from-file=jwt-secret="$credential_dir/jwt-secret" \
  --from-file=reader-token="$credential_dir/reader-token" \
  --from-file=writer-token="$credential_dir/writer-token"
```

### Database inputs before first reconciliation

Use the same password for the operator and app. Run only for new credentials.
For recovery, restore the original files instead. Keep these files outside Git
with the protected bootstrap inputs.

```bash
set -e
credential_dir=/opt/mcphub/credentials
install -d -m 700 "$credential_dir"
python3 - "$credential_dir" <<'PYTHON'
import base64, os, secrets, sys
from pathlib import Path
os.umask(0o077)
password = secrets.token_hex(32)
for name, value in {
    'db-password': password,
    'db-url': f'postgresql://mcphub:{password}@postgres-rw.postgres.svc.cluster.local:5432/mcphub',
    'encryption-key': base64.b64encode(secrets.token_bytes(32)).decode(),
}.items():
    with (Path(sys.argv[1]) / name).open('x') as output:
        output.write(value)
PYTHON
kubectl --context private-home -n postgres create secret generic mcphub-db-password \
  --type=kubernetes.io/basic-auth --from-literal=username=mcphub \
  --from-file=password="$credential_dir/db-password"
kubectl --context private-home -n postgres label secret mcphub-db-password cnpg.io/reload=true
kubectl --context private-home -n mcphub create secret generic mcphub-db \
  --from-file=url="$credential_dir/db-url" \
  --from-file=encryption-key="$credential_dir/encryption-key"
```

After merge, Flux waits for PostgreSQL, the role and the database before
replacing the single Pod. Expect a brief interruption. Verify that the `postgres` and
`mcphub` Flux Kustomizations report Ready at the merged revision. The
`mcphub` DatabaseRole and Database should both report `status.applied: true`.

```bash
flux --context private-home get kustomizations
kubectl --context private-home -n postgres get databaserole,databases
kubectl --context private-home -n mcphub rollout status deployment/mcphub
kubectl --context private-home -n mcphub port-forward --address 127.0.0.1 service/mcphub 3300:3000
```

While the port-forward runs, connect an MCP client to
`http://127.0.0.1:3300/mcp/toy-read` with
`Authorization: Bearer <reader-token>` (inject the value from its private file).
Use the writer key only with the writer route. List tools, read the greeting,
write a new message as the writer and read it as the reader. Guessing
`toy-set_message` with the reader key must fail without changing the message.
Delete only this Deployment's Pod and reconnect: the greeting returns and the
same keys still work. Open MCP connections are process-local and must reconnect.
`/readyz` tests hub readiness; `/health` also reports toy connectivity and may
return HTTP 200 with a degraded body. A healthy Pod is not an upstream-tool test.

## Private HTTPS

On a tailnet client use Streamable HTTP at
`https://mcphub.<PRIVATE_ZONE>/mcp/toy-read` or
`https://mcphub.<PRIVATE_ZONE>/mcp/toy-write`. Supply the matching token in
the client's secret store as a bearer token. No port-forward is required.
The loopback procedure above is for troubleshooting.

The HTTPRoute admits only those exact paths, their legacy SSE counterparts
and `/admin/messages` for SSE follow-up POSTs. The root, management API and
dashboard are intentionally unavailable. Adding another group requires
reviewing its tool permissions and extending the route. Pod egress permits only cluster DNS, PostgreSQL and the
[Grafana](grafana-mcp.md) and [Kubernetes](kubernetes-mcp.md) connectors. Only the Envoy proxies may connect to the Pod on TCP 3000.

Follow [Adding a site](gateway.md#adding-a-site) to restore site-specific
A and AAAA records for both ingress nodes. The wildcard points to server-1.
Flux waits for Envoy Gateway and substitutes `${PRIVATE_ZONE}` from
`cluster-settings`. Verify trusted TLS, unauthenticated rejection, both
harness scopes and SSE streaming after changes. Check that the ingress
addresses remain reachable only through the tailnet.

## Local checks and lifecycle

```bash
bash scripts/validate-kubernetes.sh
python3 scripts/test-mcphub.py
```

The image test uses disposable keys, a non-root read-only container, memory-only
runtime mounts and an internal Docker network with the pinned PostgreSQL image. It tests legacy HTTP, modern HTTP and legacy
SSE against the actual pinned hub and toy; hidden-tool calls, alternate-route
bypasses and management API access; and replacement with stable key IDs, persisted group edits and reset
toy state. It removes only its own containers and temporary files. Docker must
have or pull both images. Python requires PyYAML.

Pause Flux before manual maintenance. Suspending alone does not stop a running
Deployment. To stop the pilot, suspend its Flux Kustomization and scale only
`deployment/mcphub` to zero. With `prune: false`, removing its Git entry does not
remove existing resources. Keep its namespace/Secret until explicitly retired.

Retire the app folder in two merges. First remove the Flux Kustomization
`mcphub.yaml` and its entry in the cluster's `kustomization.yaml`, and drop
`kubernetes/apps/mcphub` from `sparseCheckout` in `flux-instance.yaml`.
After merging, wait until the following command no longer lists the folder.

```bash
kubectl --context private-home -n flux-system get gitrepository flux-system -o jsonpath='{.spec.sparseCheckout}'
```

Only then delete `kubernetes/apps/mcphub` in a second PR. Deleting a folder
still listed by the live source breaks every Flux fetch for private-home.

## Roll back to file mode

Check revocations first. File mode reactivates the original seed keys.
Replace any revoked bootstrap tokens before switching. Keep the database,
role, authentication rules and Secrets for recovery.

Revert the MCPHub Deployment, bootstrap and network policy together. In
`kubernetes/clusters/private-home/mcphub.yaml`, also remove the `postgres`
dependency so an unhealthy database cannot block rollback. Keep the
`envoy-gateway` dependency. After merging, verify Flux has applied the
rollback revision and the file-mode Pod is ready. With `prune: false`, the
old egress policy survives removal from Git. Delete it to close DNS and
PostgreSQL egress, leaving default-deny and Gateway ingress in place.

```bash
flux --context private-home get kustomizations
kubectl --context private-home -n mcphub rollout status deployment/mcphub
kubectl --context private-home -n mcphub delete networkpolicy mcphub-to-postgres --ignore-not-found
kubectl --context private-home -n mcphub get networkpolicy
```

Database-only changes remain in
PostgreSQL and will be invisible until database mode returns. For data loss,
follow the [shared cluster recovery procedure](private-home-apps.md#the-clusters-postgresql)
and restore the matching encryption key before restarting MCPHub.

Upstream references: [OAuth lifecycle](https://docs.mcphub.app/features/oauth),
[bearer scopes](https://docs.mcphub.app/features/authentication#bearer-keys),
[database configuration](https://docs.mcphub.app/configuration/database-configuration),
[release 1.3.15](https://github.com/samanhappy/mcphub/releases/tag/v1.3.15).
