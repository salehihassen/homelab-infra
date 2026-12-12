# caddy (private-home)

The cluster's HTTPS entry point for sites whose apps run in the cluster. Two
replicas run on the nodes labelled `homelab.example/ingress=true`, one per
node, so a site stays up while either node is down. server-1's Compose Caddy
(`hosts/server-1/caddy`) keeps every site whose app still runs in Compose: those
apps listen only on server-1's loopback and go down with it anyway. A site
moves here when its app moves into the cluster.

```
client on the tailnet
  -> DNS: <site>.PRIVATE_ZONE has one A/AAAA record per ingress node
  -> node's Tailscale address :443, homelab-ingress relay (NixOS, plain TCP)
  -> Service caddy, fixed ClusterIP 10.43.80.20:443
  -> a ready Caddy Pod :8443 (TLS ends here)
  -> the app's Service
```

If a node is down, clients fall back to the other record after a connect
timeout. If one Caddy Pod is down, both relays reach the other through the
Service.

## Where things live

| What | Where | How it changes |
|---|---|---|
| Global options, wildcard certificate | `Caddyfile` | pull request |
| One file per site | `sites/<app>.caddy`, listed in `kustomization.yaml` | pull request |
| Domain names (`PRIVATE_ZONE`, `<APP>_DOMAIN`) | ConfigMap `caddy-routing`, by hand | `kubectl`, then restart |
| Porkbun API keys | Secret `caddy-porkbun`, by hand | `kubectl`, then restart |
| Certificates, ACME account | each replica's `data` volume | Caddy renews them |
| Image (Caddy plus the Porkbun module) | `hosts/server-1/caddy/Dockerfile`, target `cluster` | pull request, then pin the digest |
| Node relay and firewall | `provisioning/nixos/modules/k3s.nix` (`homelab.k3s.ingress`) | site flake, `just deploy` |

The repository is public, so real domains stay in the ConfigMap. Site files
use `{$<APP>_DOMAIN}` placeholders, as on server-1.

## Editing and rolling out

1. Edit `Caddyfile` or a site file in a pull request. CI runs
   `caddy validate` on them (`bash scripts/validate-stack.sh caddy`).
2. Merge. Flux renders a ConfigMap with a new name, which changes the Pod
   template, and the StatefulSet replaces one replica at a time, waiting for
   each to be ready. A config that fails to start stops the rollout at the
   first replica while the other keeps serving.
3. Watch it: `kubectl --context private-home -n caddy rollout status statefulset/caddy`.

The ConfigMap and Secret made by hand aren't watched. After changing either:
`kubectl --context private-home -n caddy rollout restart statefulset/caddy`.

**A new Caddy or Porkbun version:** change `hosts/server-1/caddy/Dockerfile`
(server-1's Compose Caddy uses it too). Pull requests only build the image.
After merging, the `Publish cluster Caddy image` run on main pushes it and
prints the `caddy-porkbun:<tag>@sha256:...` line to pin in `statefulset.yaml`
in a follow-up pull request.

## Adding a site

1. `sites/<app>.caddy` with `https://{$<APP>_DOMAIN} { ... }`, and a line for
   it under `configMapGenerator` in `kustomization.yaml`.
2. An egress rule to the app's Pods in `network-policy.yaml`, and an ingress
   rule from Caddy in the app's own policy (as in `kubernetes/apps/speakable`).
   CI checks that every site file is in the ConfigMap.
3. Add `<APP>_DOMAIN` to `caddy-routing` before merging. Caddy refuses to start
   on an empty site address.
4. DNS: A and AAAA records for the name pointing at each ingress node's
   Tailscale addresses. A name with its own records no longer matches the
   zone's wildcard, which points at server-1.

## First setup

Real values for these steps are in the untracked `local/private-home.md`.

```bash
K="kubectl --context private-home"
# Label the ingress nodes (not server-1: its Compose Caddy holds 443 there).
$K label node <server-4> <server-5> homelab.example/ingress=true
$K create namespace caddy
$K -n caddy create configmap caddy-routing \
  --from-literal=PRIVATE_ZONE=<zone> --from-literal=SPEAK_DOMAIN=speak.<zone>
# On server-1, which holds the Porkbun keys:
sudo k3s kubectl -n caddy create secret generic caddy-porkbun \
  --from-file=porkbun_api_key=/opt/caddy/secrets/porkbun_api_key \
  --from-file=porkbun_api_secret_key=/opt/caddy/secrets/porkbun_api_secret_key
```

Then set `homelab.k3s.ingress.listenAddresses` for each ingress node in the
site flake and `just deploy` it. A new ingress node also needs its Flannel
address in the `relays-to-caddy` policy.

The `caddy` Flux Kustomization (`kubernetes/clusters/private-home/caddy.yaml`)
starts suspended. Unsuspend it in the pull request that pins the first image
published from main. Before changing DNS, test each node:
`curl --resolve speak.<zone>:443:<node-tailscale-ip> https://speak.<zone>/health`.
