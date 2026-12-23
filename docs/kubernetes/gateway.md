# HTTPS gateway (private-home)

The cluster's HTTPS entry point for sites whose apps run in the cluster.
cert-manager keeps one wildcard certificate for the private zone in a Secret,
and Envoy Gateway serves it from two stateless proxy replicas that can run on
any node. server-1's Compose Caddy (`hosts/server-1/caddy`) keeps every site
whose app still runs in Compose; a site moves here when its app moves into the
cluster.

```
client on the tailnet
  -> DNS: <site>.PRIVATE_ZONE has one A/AAAA record per ingress node
  -> node's Tailscale address :443, homelab-ingress relay (NixOS, plain TCP)
  -> Service envoy-internal, fixed ClusterIP 10.43.80.21:443
  -> a ready Envoy Pod :10443 (TLS ends here)
  -> the app's Service, per its HTTPRoute
```

If an ingress node is down, clients fall back to the other DNS record after a
connect timeout. If a proxy replica or its node is down, the Deployment starts
a replacement on another node and both relays reach whichever is ready.

## Where things live

| What | Where | How it changes |
|---|---|---|
| cert-manager | `kubernetes/infrastructure/cert-manager` (HelmRelease) | pull request |
| Porkbun DNS-01 webhook, Let's Encrypt `ClusterIssuer` | `kubernetes/infrastructure/cert-manager-porkbun` (HelmRelease) | pull request |
| Envoy Gateway controller, Gateway API CRDs | `kubernetes/infrastructure/envoy-gateway` (HelmRelease) | pull request |
| Proxies, Service IP, `Gateway`, wildcard `Certificate` | `kubernetes/infrastructure/gateway` | pull request |
| One route per site | `httproute.yaml` in the app's folder | pull request |
| The zone name (`PRIVATE_ZONE`) | Secret `flux-system/cluster-settings`, by hand | `kubectl`, then Flux reconciles |
| Porkbun API keys | Secret `cert-manager/porkbun-api-credentials`, by hand | `kubectl`; used at the next order |
| Certificate and its key | Secret `envoy-gateway-system/wildcard-tls` | cert-manager renews it |
| Node relay and firewall | `provisioning/nixos/modules/k3s.nix` (`homelab.k3s.ingress`) | site flake, `just deploy` |

The repository is public, so real domains stay in `cluster-settings`. Flux
substitutes `${PRIVATE_ZONE}` into the `gateway` and app Kustomizations that
set `postBuild`.

cert-manager renews the certificate about 30 days before it expires and Envoy
loads the new one without a restart. The certificate lives in etcd, so a new
proxy replica serves immediately and orders nothing.

Flux's helm-controller installs the three upstream charts. Each comes from an
`OCIRepository` pinned by digest, and every image it runs is pinned by digest
in the release's values, so nothing changes until a pull request changes a
digest. Validation pulls the same charts, renders them and checks the images.

| Chart | Source repository | Chart registry |
|---|---|---|
| cert-manager | https://github.com/cert-manager/cert-manager | `oci://quay.io/jetstack/charts/cert-manager` |
| Porkbun webhook | https://github.com/octabits-io/cert-manager-webhook-porkbun | `oci://ghcr.io/octabits-io/charts/cert-manager-webhook-porkbun` |
| Envoy Gateway | https://github.com/envoyproxy/gateway | `oci://docker.io/envoyproxy/gateway-helm` |

To upgrade one, find the new chart's digest
(`helm pull oci://<registry> --version <version>` prints it) and the new image
digests, update `release.yaml`, and read the upstream changes. For the webhook,
read what changed in `internal/porkbun` and `internal/solver`: it should call
only `api.porkbun.com`, and create and delete only TXT records holding its own
challenge value. A local mirror of its repository is in
`~/mirrors/cert-manager-webhook-porkbun` on the admin workstation.

## Adding a site

1. In the app's folder, an `httproute.yaml` like
   `kubernetes/apps/speakable/httproute.yaml`, with hostname
   `<name>.${PRIVATE_ZONE}`, listed in its `kustomization.yaml`.
2. In the app's Flux Kustomization (`kubernetes/clusters/private-home`),
   `postBuild.substituteFrom` the `cluster-settings` Secret and
   `dependsOn: envoy-gateway`.
3. An egress rule to the app's Pods in
   `kubernetes/infrastructure/gateway/network-policy.yaml`, and an ingress rule
   from the proxies in the app's own policy (as `envoy-to-speakable`).
4. DNS: A and AAAA records for the name pointing at each ingress node's
   Tailscale addresses. A name with its own records no longer matches the
   zone's wildcard, which points at server-1.

Per-site extras are Envoy Gateway policies attached to the route, such as the
`BackendTrafficPolicy` that caps Speakable's request bodies.

Watch a change roll out with `flux --context private-home get kustomizations`
and `kubectl --context private-home get gateway,httproute -A`.
A route the Gateway rejects shows why under `status.parents`.

## First setup

Real values are in the untracked `local/private-home.md`.

```bash
K="kubectl --context private-home"
# The zone, for the Gateway, the Certificate and the routes.
$K -n flux-system patch secret cluster-settings --type merge \
  -p '{"stringData":{"PRIVATE_ZONE":"<zone>"}}'
# The Porkbun keys, from server-1's Compose Caddy. Porkbun limits a key to
# the domains with API access turned on.
$K create namespace cert-manager
$K -n cert-manager create secret generic porkbun-api-credentials \
  --from-file=api-key=<porkbun_api_key file> \
  --from-file=secret-key=<porkbun_api_secret_key file>
```

For each ingress node, set `homelab.k3s.ingress.listenAddresses` in the site
flake and `just deploy` it. A new ingress node also needs its Flannel address in the
`relays-to-envoy` policy.

Flux's `gateway` Kustomization is Ready once the certificate is issued; the
proxies may take a little longer. Check
`kubectl --context private-home -n envoy-gateway-system get gateway,deploy,svc`
shows the Gateway `PROGRAMMED` and both proxies ready.

Before changing DNS, test through each node:
`curl --resolve speak.<zone>:443:<node-tailscale-ip> https://speak.<zone>/health`.
From an ingress node itself, `curl --resolve speak.<zone>:443:10.43.80.21 ...`
tests the Service before the relays point at it.

## Removing things

Flux never prunes here, so deleting a resource from Git leaves it running;
delete it with `kubectl` as well. Run
`flux --context private-home reconcile kustomization <name> --with-source`
first: a reconcile of the older revision would otherwise apply it again, and
nothing would remove it after that.

To retire a whole folder, first remove both its Kustomization and its
`sparseCheckout` entry in `flux-instance.yaml`, and merge that. Wait until
`kubectl --context private-home -n flux-system get gitrepository flux-system -o jsonpath='{.spec.sparseCheckout}'`
no longer lists the folder, then delete the folder in a later pull request: a
listed folder that no longer exists fails every fetch, and Flux can't apply
the shorter list.
