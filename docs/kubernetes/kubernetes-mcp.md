# Kubernetes MCP

One in-cluster [kubernetes-mcp-server](https://github.com/containers/kubernetes-mcp-server)
gives the `homelab-read` group on [MCPHub](mcphub.md) a read-only view of the
private-home cluster: nodes, Pods, events, rollouts, storage, routes,
certificates, PostgreSQL and Flux.

## What it can and cannot read

Three layers limit it. Only the first is a hard boundary:

1. **RBAC** (`kubernetes/infrastructure/kubernetes-mcp/rbac.yaml`). Its ServiceAccount
   has only `get` and `list`, on kinds listed one by one.
2. **The connector** registers nine read-only tools and rejects Secret and
   ConfigMap requests itself.
3. **The MCPHub group** lists the same nine tools by name.

These stay out of reach: Secrets, ConfigMaps, Pod logs, exec, node proxy,
RBAC objects, ACME challenges and KubeVirt VMs, whose cloud-init can hold
passwords. Read logs through the Grafana connector's Loki tool.

Pod specs are visible, including plain `env` values. Keep credentials in
Secrets. Results also show private hostnames and addresses, so give this
group's keys only to harnesses trusted with those.

To expose another kind, check what its objects can contain, add it to the
ClusterRole and run the test below. Never add a wildcard or a write verb.
A connector that can make changes needs its own ServiceAccount, Deployment
and MCPHub group, so this one stays read-only.

## Activate

Flux deploys the connector without any Secret. Once
`kubectl --context private-home -n kubernetes-mcp rollout status deployment/kubernetes-mcp`
succeeds, open the loopback port-forward and run the registration script from
[Grafana MCP](grafana-mcp.md#activate). It adds the connector to the existing
group, so current keys gain these tools, prefixed `kubernetes-`:

- `events_list`, `namespaces_list`
- `pods_list`, `pods_list_in_namespace`, `pods_get`
- `resources_list`, `resources_get`
- `nodes_top`, `pods_top`

Flux state is read with `resources_list`, for example `apiVersion`
`kustomize.toolkit.fluxcd.io/v1` and `kind` `Kustomization`.

Check with a harness key that it lists the Flux Kustomizations, and that
reading a Secret and calling `kubernetes-pods_delete` both fail.

## Test and upgrade

```sh
python3 scripts/test-kubernetes-mcp.py
```

The test runs the pinned image and this RBAC against a disposable K3s API
server in Docker. It checks the exact tool list, reads a Flux object, and
confirms that Secrets, ConfigMaps and every write are refused. Run it for
each version change, and compare the tool list with the group.

The connector accepts unauthenticated requests, so its network policy admits
only MCPHub.

## Retire

Remove its entry from `scripts/mcphub-register-homelab.py`, then remove the
`kubernetes` server from the group and from MCPHub. Remove its Flux
Kustomization and the `mcphub-to-kubernetes-mcp` policy from Git, following
the [two-merge sparse checkout removal procedure](gateway.md#removing-things).
Flux does not prune here, so finish by hand:

```sh
kubectl --context private-home -n mcphub delete networkpolicy mcphub-to-kubernetes-mcp
kubectl --context private-home delete clusterrolebinding,clusterrole kubernetes-mcp
kubectl --context private-home delete namespace kubernetes-mcp
```
