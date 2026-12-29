# Grafana MCP

One in-cluster Grafana connector serves the `homelab-read` group on the
existing MCPHub. The connector uses a Grafana Viewer service account and
disables write tools and the generic API proxy. The group narrows the tools
further. Loki log results can contain prompts and tool output, so issue this
group's keys only to harnesses authorized to read that data.

## Activate

The connector's Flux Kustomization ships suspended. Wait for Grafana and
MCPHub's Flux dependencies to be Ready, and check that a dedicated Grafana
Viewer service-account token is available in a private file (mode `0600`, in
a `0700` directory). The connector uses the token as stored, so the file must
not end in a newline: write it with `printf '%s'`, not `echo`. Create the
Secret from that file before enabling the connector.

```sh
kubectl --context private-home apply -f kubernetes/apps/grafana-mcp/namespace.yaml
kubectl --context private-home -n grafana-mcp create secret generic grafana-mcp-access \
  --from-file=viewer-token=/opt/grafana-mcp/credentials/viewer-token
```

Set `suspend: false` in the connector’s Flux Kustomization in Git. After
Flux applies the change, check the Deployment with
`kubectl --context private-home -n grafana-mcp rollout status deployment/grafana-mcp`.

The hub's dashboard is disabled, so register the connector through its
management API. On server-1, keep a loopback-only port-forward open:

```sh
kubectl --context private-home -n mcphub port-forward --address 127.0.0.1 service/mcphub 3300:3000
```

Then run the registration script with one name per harness:

```sh
python3 scripts/mcphub-register-grafana.py <harness> [<harness> ...]
```

It stops unless the live `activityLog.storeToolPayload` is `false`, so log
results stay out of PostgreSQL and its backups. It adds a Streamable HTTP
server named `grafana` and a private `homelab-read` group limited to these
tools, with no prompts or resources:

- `search_dashboards`
- `get_dashboard_summary`
- `list_datasources`
- `query_prometheus`
- `query_loki_logs`
- `list_loki_label_names`

Each harness gets a personal bearer key scoped to that group's ID, saved as
`/opt/mcphub/credentials/homelab-read-<harness>-token`. Reruns check existing
objects and never replace them. Connect at
`https://mcphub.<PRIVATE_ZONE>/mcp/homelab-read` with the matching key from
the harness's secret store.

Clients see the tool names with a `grafana-` prefix, such as
`grafana-search_dashboards`. Verify that the key lists only the six tools, searches dashboards, queries
Prometheus for `up` and performs a short Loki query. Try a guessed write
tool (`grafana-update_dashboard`) and the generic API tool
(`grafana-grafana_api_request`). Both calls must fail. Check that requests
without a key and with a toy group key fail, and that the new key cannot
access either toy group.

## Rotate or roll back

Before the Grafana token expires, replace the Secret's `viewer-token` from
a new token file, restart the connector Deployment, repeat the query checks,
then revoke the old Grafana token. To withdraw access, revoke the group
keys and remove the group and server in MCPHub.

To retire the connector, also suspend its Flux Kustomization and scale the
Deployment to zero. Remove its exact HTTPRoute path and the
`mcphub-to-grafana-mcp` and `grafana-mcp-to-grafana` network policies from
Git. Flux does not prune here, so once the `mcphub` and `grafana`
Kustomizations have applied that revision, delete what is left:

```sh
kubectl --context private-home -n mcphub delete networkpolicy mcphub-to-grafana-mcp
kubectl --context private-home -n grafana delete networkpolicy grafana-mcp-to-grafana
kubectl --context private-home -n grafana-mcp delete secret grafana-mcp-access
```

Follow the [two-merge sparse checkout removal procedure](gateway.md#removing-things)
before deleting the connector folder, then delete the `grafana-mcp` namespace.

Version 2.10.0 logs a warning that callers are not authenticated. Network
policy limits callers to MCPHub. A later release will refuse to start without
a server token, so add one before upgrading.
