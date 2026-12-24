# Disposable MCPHub pilot on private-home

Use a **one-replica Deployment**, not a bare Pod or StatefulSet. A Deployment
replaces failed Pods and can run with no PVC or application database. This pilot
pins MCPHub 1.3.15 by its multiarchitecture image digest, runs as non-root with a
read-only filesystem, and needs no runtime downloads or outbound connections.
It is deliberately suspended in Flux until the operator provisions its inputs
and reviews the private ingress against current main.

## What survives

The ConfigMap is the desired configuration; an external Kubernetes Secret holds
the administrator password, JWT signing secret and two harness keys. Every
container start rebuilds writable file-mode settings in a memory-backed
`emptyDir`. Only hashes of the harness keys enter that file. ConfigMap changes
change its generated name and roll the Deployment. After changing the Secret,
restart the Deployment to reload credentials; this is not a hot-rotation setup.

This is **disposable application state**, not a promise of no state anywhere:
Kubernetes still retains the ConfigMap and Secret. Dashboard/API edits,
new accounts or keys, OAuth grants/registrations, sessions and tool state are
discarded on Pod replacement. On a container restart within the same Pod, the
settings file is reseeded and the toy process resets, but other files that an
administrator created under `/app/data` remain until Pod replacement.
The built-in dashboard and downstream OAuth server are disabled. Management APIs
still require the separate administrator login. Do not use them for durable edits.

For real OAuth connections that should survive replacement, keep the Deployment
but move state to external PostgreSQL using MCPHub's supported database mode
and a durable credential-encryption key. That removes the need for an **MCPHub**
PVC/StatefulSet, but does not remove the database, backup or recovery requirement.
The upstream database setup includes pgvector; do not silently reuse the current
cluster database without checking its extension/image support. OAuth token refresh
works while the necessary grants exist; it cannot recover discarded grants.
Do not add a database, personal OAuth, external servers or replicas to this pilot.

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

These commands are operator steps, not evidence of a live deployment. Select
the private cluster explicitly and confirm its node labels before applying:

```bash
kubectl --context private-home get nodes -L homelab.example/cluster
kubectl --context private-home apply -f kubernetes/apps/mcphub/namespace.yaml
```

Generate independent high-entropy values into a private directory outside Git.
Keep the original keys securely so the harness configuration can be restored.
Never put values in command arguments, console output or a tracked Secret YAML.

```bash
credential_dir=/secure/operator/mcphub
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
kubectl --context private-home apply -k kubernetes/apps/mcphub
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

The NetworkPolicy denies all Pod ingress and egress; the stdio toy needs neither
DNS nor Internet access. Kubernetes-authorized loopback port-forward provides
the initial access path. This does not test the host firewall or private ingress.
No NodePort, LoadBalancer, host port or host-network workload is added.

## Private HTTPS and activation

The pilot adds no Gateway route, DNS record, listener or certificate. To
activate private HTTPS, follow [Adding a site](gateway.md#adding-a-site)
for the shared Envoy Gateway.

1. Add an HTTPRoute to the app's `kustomization.yaml`. Route
   `mcphub.${PRIVATE_ZONE}` to Service `mcphub` on port 3000 and verify that
   the HTTPS listener accepts routes from this namespace.
2. In `kubernetes/clusters/private-home/mcphub.yaml`, set
   `spec.dependsOn: [{name: envoy-gateway}]` for the Gateway API CRDs and
   `spec.postBuild.substituteFrom: [{kind: Secret, name: cluster-settings}]`
   for `${PRIVATE_ZONE}`. Keep the actual zone outside Git.
3. Allow ingress to TCP 3000 only from the Gateway namespace **and** proxy
   Pod labels. Add matching egress to the MCPHub Pods in
   `kubernetes/infrastructure/gateway/network-policy.yaml`.
4. Preserve `Authorization` and streaming responses. Do not disable MCPHub bearer
   authentication. Management APIs live under `/api/*`; `/mcp-admin` is disabled
   by default. These personal keys use owner `admin`, so legacy SSE advertises
   **`/admin/messages`** for follow-up JSON-RPC POSTs. A path-restricted route
   must forward `/admin/messages` as well as `/sse/*`; do not block it as an
   administrative API. Alternatively, expose only Streamable HTTP `/mcp/*`.
   Keep actual management APIs off the harness route where practical.
5. Create site-specific A and AAAA records pointing to each ingress node's
   Tailscale addresses. The zone wildcard points to server-1.
6. After provisioning the bootstrap Secret and reviewing the changes, run
   `bash scripts/validate-kubernetes.sh` and set `suspend: false` in
   `mcphub.yaml`. Once Flux reconciles, verify trusted TLS from a tailnet
   client, denied non-tailnet access, both harness scopes and streaming
   through the proxy for each enabled transport.

## Local checks and lifecycle

```bash
bash scripts/validate-kubernetes.sh
python3 scripts/test-mcphub.py
```

The image test uses disposable keys, a non-root read-only container, memory-only
runtime mounts and `--network none`. It tests legacy HTTP, modern HTTP and legacy
SSE against the actual pinned hub and toy; hidden-tool calls, alternate-route
bypasses and management API access; and replacement with stable keys and reset
toy state. It removes only its own containers and temporary files. Docker must
already have the pinned image (or may pull it); Python requires PyYAML.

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

No backup schedule or production integration is enabled by this change. There
is no application data worth backing up; protect the external bootstrap inputs
through the private cluster's existing Secret/datastore recovery process.
Logs go to stdout/stderr; this pilot makes no model calls and adds no model
telemetry exporter or paid integration. Private HTTPS, live NetworkPolicy,
Flux activation and the cluster recovery path remain operator acceptance steps.

Upstream references: [OAuth lifecycle](https://docs.mcphub.app/features/oauth),
[bearer scopes](https://docs.mcphub.app/features/authentication#bearer-keys),
[database configuration](https://docs.mcphub.app/configuration/database-configuration),
[release 1.3.15](https://github.com/samanhappy/mcphub/releases/tag/v1.3.15).
