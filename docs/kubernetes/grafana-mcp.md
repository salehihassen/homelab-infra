# Grafana MCP

One in-cluster Grafana connector serves the `homelab-read` group on the
existing MCPHub. The connector uses a Grafana Viewer service account and
disables write tools and the generic API proxy. The group narrows the tools
further. Loki log results can contain prompts and tool output, so issue this
group's keys only to harnesses authorized to read that data.

## Activate

The connector's Flux Kustomization ships suspended. Wait for Grafana and
MCPHub's Flux dependencies to be Ready, and check that a dedicated Grafana
Viewer service-account token is available in a private file. Create the
Secret from that file before enabling the connector.

```sh
kubectl --context private-home apply -f kubernetes/apps/grafana-mcp/namespace.yaml
kubectl --context private-home -n grafana-mcp create secret generic grafana-mcp-access \
  --from-file=viewer-token=/opt/grafana-mcp/credentials/viewer-token
```

Set `suspend: false` in the connector’s Flux Kustomization in Git. After
Flux applies the change, check the Deployment with
`kubectl --context private-home -n grafana-mcp rollout status deployment/grafana-mcp`.

Use MCPHub's admin UI over a loopback-only port-forward to its Service. Add
a Streamable HTTP server named `grafana` at
`http://grafana-mcp.grafana-mcp.svc.cluster.local:8000/mcp`. Create a private
`homelab-read` group with only these Grafana tools:

- `search_dashboards`
- `get_dashboard_summary`
- `list_datasources`
- `query_prometheus`
- `query_loki_logs`
- `list_loki_label_names`

Leave prompts and resources empty. Issue a personal bearer key scoped to
that group's ID for each harness. Connect at
`https://mcphub.<PRIVATE_ZONE>/mcp/homelab-read` with the matching key from
the harness's secret store.

Verify that the key lists only the six tools, searches dashboards, queries
Prometheus for `up` and performs a short Loki query. Try a guessed write
tool and the generic API tool. Both calls must fail. Check that requests
without a key and with a toy group key fail, and that the new key cannot
access either toy group.

## Rotate or roll back

Before the Grafana token expires, replace the Secret's `viewer-token` from
a new token file, restart the connector Deployment, repeat the query checks,
then revoke the old Grafana token. To withdraw access, revoke the group
keys and remove the group and server in MCPHub. Suspend Flux and scale the
connector to zero if retiring it. Remove its exact HTTPRoute path. Follow
the [two-merge sparse checkout removal procedure](gateway.md) before
deleting the connector folder.
