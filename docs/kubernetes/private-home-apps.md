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
address. The tracked `hosts/server-1/postgres/hba/pg_hba.conf` accepts only role
`quotes` to database `ductape` from that address and rejects everything else
from it ([client authentication](../../hosts/server-1/postgres/README.md#client-authentication)).
Role `quotes` owns `ductape` and its tables, has no other privileges and at
most 16 connections (two replicas use up to 4 each); the app creates any
missing tables at startup.

The relay port is reachable by any tailnet device that the Tailscale policy
lets reach server-1, including the public VPS (server-2), so the role's long
random password and `pg_hba.conf` are what guard it. Anyone who can reach the
port can also hold the relay's 32 connection slots and keep Quotes out. Allow
port 5434 on server-1 only from the cluster's nodes in the Tailscale policy
file to close both.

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
# The password: 64 hex characters, no trailing newline.
password=local/private-home-inputs/quotes/db-password
umask 077; mkdir -p "$(dirname "$password")"
[ -e "$password" ] || openssl rand -hex 32 | tr -d '\n' > "$password"
$K create namespace quotes
$K -n quotes create secret generic quotes-db --from-file=password="$password"
```

On server-1, once: create role `quotes` with `CONNECTION LIMIT 16` and that
password as a SCRAM verifier, and make it the owner of `ductape`, its `public`
schema and its tables (`hosts/server-1/postgres/README.md`). Add
`POSTGRES_TAILNET_ADDRESS` to `/opt/postgresql/routing.env`.

Start the relay before Flux applies `quotes`; until then its replicas fail to
start. From `hosts/server-1` on server-1, after pulling this change (the
include there loads `postgres/routing.env`; the stack's own directory doesn't):

```bash
chmod 0755 postgres/hba && chmod 0644 postgres/hba/pg_hba.conf
docker compose up -d postgres postgres-tailnet-relay   # recreates postgres: a few seconds' outage
docker exec postgres sh -c 'psql -U "$POSTGRES_USER" -d postgres -Atc "show hba_file"'
```

`show hba_file` must print `/etc/postgresql/hba/pg_hba.conf`. Recreating
`postgres` briefly disconnects every Compose client; they reconnect by
themselves.

After Flux applies them, test through each ingress node before changing DNS:

```bash
curl --resolve countdown.<zone>:443:<node-tailscale-ip> https://countdown.<zone>/
curl --resolve quote.<zone>:443:<node-tailscale-ip> https://quote.<zone>/health
curl -I --resolve quotes.<zone>:443:<node-tailscale-ip> 'https://quotes.<zone>/q?tag=x'
```

The last should answer 302 with `location: https://quote.<zone>/q?tag=x`.

Then give `countdown`, `quote` and `quotes` their own A and AAAA records for
each ingress node ([gateway.md](gateway.md#adding-a-site)).

## The Compose copies

server-1's `countdown` and `quotes` stacks, and their Compose Caddy sites, keep
running until DNS has moved, so either copy serves during the switch. Both
Quotes copies use the same database. Removing the Compose copies is a separate
change. Before it:

- A Home Assistant panel embeds Countdown through server-1's LAN port 8081;
  point it at `https://countdown.<zone>`.
- `ductape` is declared for the nightly backup only by the `quotes` stack
  (`hosts/server-1/quotes/backup.yaml`). Move it to
  `hosts/server-1/postgres/backup.yaml`, or the backup fails on a database no
  stack declares.
