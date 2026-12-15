# Countdown and Quotes on private-home

Two server-1 Compose apps that keep nothing on local disk now run as
Deployments in the private-home cluster, two replicas each, spread across
nodes. Their sites go through the cluster's [HTTPS gateway](gateway.md), so
neither depends on the node it runs on, and a new node runs them without any
setup of its own.

| App | Git path | Site | State |
|---|---|---|---|
| Countdown | `kubernetes/apps/countdown` | `countdown.PRIVATE_ZONE` | none |
| Quotes | `kubernetes/apps/quotes` | `quote.PRIVATE_ZONE` (`quotes.PRIVATE_ZONE` redirects) | database `ductape` in server-1's shared PostgreSQL |

## Quotes' database

The data stays where it was, in server-1's PostgreSQL. That server's Postgres
publishes only a loopback port, so the `postgres` stack's
`postgres-tailnet-relay` (socat, host network) listens on server-1's Tailscale
address, port 5434, and forwards to it:

```
quotes Pod (any node)
  -> server-1's Tailscale address :5434 (egress policy allows only this)
  -> postgres-tailnet-relay -> 127.0.0.1:5434 -> postgres:5432
```

Postgres sees every relayed connection from `postgres_network`'s gateway
address. `pg_hba.conf` accepts only role `quotes` to database `ductape` from
that address and rejects everything else from it, before the general rule
(`hosts/server-1/postgres/README.md`). Role `quotes` owns `ductape` and its
tables, and has no other privileges; the app creates any missing tables at
startup.

The relay port is reachable by any tailnet device that the Tailscale policy
lets reach server-1, so the role's long random password and the `pg_hba.conf`
rules are what guard it. To narrow it further, allow port 5434 on server-1
only from the cluster's nodes in the Tailscale policy file.

If server-1 or its Postgres is down, Quotes' replicas stay running but leave
the Service (their readiness check queries the database), and the site returns
503 until it is back. Countdown has no dependencies.

## Settings and Secrets

All real values are kept out of Git:

| What | Where |
|---|---|
| `DOCKER_HUB_REGISTRY` (`docker.io/<owner>`, Countdown's image) | Secret `flux-system/cluster-settings` |
| `COMPOSE_POSTGRES_ADDRESS` (server-1's Tailscale IPv4) | Secret `flux-system/cluster-settings` |
| `POSTGRES_TAILNET_ADDRESS` (the same address, for the relay) | `/opt/postgresql/routing.env` on server-1 |
| Role `quotes`'s password | Secret `quotes/quotes-db` (key `password`); the workstation's copy is in `local/private-home-inputs/quotes/db-password` |

## First setup

Before Flux applies these folders:

```bash
K="kubectl --context private-home"
$K -n flux-system patch secret cluster-settings --type merge -p \
  '{"stringData":{"DOCKER_HUB_REGISTRY":"docker.io/<owner>","COMPOSE_POSTGRES_ADDRESS":"<server-1 Tailscale IPv4>"}}'
$K create namespace quotes
$K -n quotes create secret generic quotes-db \
  --from-file=password=local/private-home-inputs/quotes/db-password
```

On server-1, the role, its ownership of `ductape`, and the `pg_hba.conf` lines
are created once (see the postgres README). Then add `POSTGRES_TAILNET_ADDRESS`
to `/opt/postgresql/routing.env` and start the relay:
`docker compose up -d postgres-tailnet-relay`.

After Flux applies them, test through each ingress node before changing DNS:

```bash
curl --resolve countdown.<zone>:443:<node-tailscale-ip> https://countdown.<zone>/
curl --resolve quote.<zone>:443:<node-tailscale-ip> https://quote.<zone>/health
curl -I --resolve quotes.<zone>:443:<node-tailscale-ip> https://quotes.<zone>/
```

Then give `countdown`, `quote` and `quotes` their own A and AAAA records for
each ingress node ([gateway.md](gateway.md#adding-a-site)).

## The Compose copies

server-1's `countdown` and `quotes` stacks, and their Compose Caddy sites, keep
running until DNS has moved, so either copy serves during the switch. Both
Quotes copies use the same database. Removing the Compose copies is a separate
change. A Home Assistant panel embeds Countdown through server-1's LAN port
8081, so point it at `https://countdown.<zone>` first.
