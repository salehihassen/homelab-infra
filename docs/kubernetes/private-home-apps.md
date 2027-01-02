# Countdown and Quotes on private-home

Two server-1 Compose apps that keep nothing on local disk now run as
Deployments in the private-home cluster, two replicas each, spread across
nodes. Their sites go through the cluster's [HTTPS gateway](gateway.md), so
neither depends on the node it runs on, and a new node runs them without any
setup of its own.

| App | Git path | Site | State |
|---|---|---|---|
| Countdown | `kubernetes/apps/countdown` | `countdown.PRIVATE_ZONE` | none |
| Quotes | `kubernetes/apps/quotes` | `quote.PRIVATE_ZONE` (`quotes.PRIVATE_ZONE` redirects) | database `quotes` in the cluster's PostgreSQL |

## The cluster's PostgreSQL

`kubernetes/databases/private-home-postgres` runs PostgreSQL 18 under the
CloudNativePG operator (`kubernetes/infrastructure/cloudnative-pg`, shared with
public-edge; [how the operator works](postgres.md)). It has two instances, a
primary and a streaming replica, on the two nodes labelled
`homelab.example/local-storage=true` (server-4 and server-5), never both on one
node. Each keeps its data on its own node's disk (`local-retain`, which keeps
the volume if its claim is deleted). Apps connect to
`postgres-rw.postgres.svc.cluster.local:5432`, which follows the primary.

If the primary's node fails, the operator promotes the replica within about a
minute and `postgres-rw` moves with it; Quotes reconnects by itself. The
failed instance rejoins as a replica when its node returns. If both nodes are
down, Quotes' replicas stay running but leave the Service (their readiness
check queries the database), and the site returns 503.

The operator's PodDisruptionBudget stops a drain from evicting the primary.
Before draining its node, switch the primary to the other instance:
`kubectl cnpg promote postgres <other instance> -n postgres` (the `cnpg`
kubectl plugin), or delete the primary's Pod and let the operator fail over.

**Backups** go to a Backblaze B2 bucket through CloudNativePG's built-in
Barman support: WAL continuously, a base backup every night at 02:30
(`scheduled-backup.yaml`), kept for 30 days, so a restore can reach any point
in that window. That support needs the Barman Cloud tools, which only
CloudNativePG's `system` images ship, so this `Cluster` runs one, unlike
public-edge's `minimal` image. Restoring means creating a new `Cluster` with
`bootstrap.recovery` from the same object store
([CloudNativePG recovery](https://cloudnative-pg.io/documentation/current/recovery/)).
Check archiving with
`kubectl --context private-home -n postgres get cluster postgres -o jsonpath='{.status.conditions[?(@.type=="ContinuousArchiving")]}'`
and the backups with `kubectl --context private-home -n postgres get backups`.

## Quotes' database

Role `quotes` can log in and owns database `quotes` and its tables. It has no
other privileges (no superuser, database or role creation, replication or
membership in other roles) and at most 16 connections (two replicas use up to
4 each). The Cluster's `pg_hba` admits it only to database `quotes` and
rejects it for every other database, before any other rule; there is no
network superuser login. Every later app gets its own role, database and pair
of `pg_hba` lines the same way, and `check-kubernetes.py` fails a role
without them. The app creates any missing tables at startup.

On the network, only Pods labelled `homelab.example/postgres-client: "true"`
reach port 5432, and Quotes' egress policy allows only the PostgreSQL
instances and DNS.

## Settings and Secrets

All real values are kept out of Git:

| What | Where |
|---|---|
| `DOCKER_HUB_REGISTRY` (`docker.io/<owner>`, Countdown's image) | Secret `flux-system/cluster-settings` |
| `POSTGRES_BACKUP_BUCKET` and `POSTGRES_BACKUP_ENDPOINT` (the B2 bucket and its S3 endpoint, `https://s3.<region>.backblazeb2.com`) | Secret `flux-system/cluster-settings` |
| The B2 application key for that bucket only (keys `ACCESS_KEY_ID`, `ACCESS_SECRET_KEY`) | Secret `postgres/postgres-backup` |
| Role `quotes`'s password | Secrets `quotes/quotes-db` (key `password`) and `postgres/quotes-db-password` (basic-auth); the workstation's copy is in `local/private-home-inputs/quotes/db-password` |

## First setup

Before Flux applies these folders:

```bash
K="kubectl --context private-home"
$K label node <server-4> <server-5> homelab.example/local-storage=true
$K -n flux-system patch secret cluster-settings --type merge -p \
  '{"stringData":{"DOCKER_HUB_REGISTRY":"docker.io/<owner>","POSTGRES_BACKUP_BUCKET":"<bucket>","POSTGRES_BACKUP_ENDPOINT":"https://s3.<region>.backblazeb2.com"}}'
# The password: 64 hex characters, no trailing newline.
password=local/private-home-inputs/quotes/db-password
umask 077; mkdir -p "$(dirname "$password")"
[ -e "$password" ] || openssl rand -hex 32 | tr -d '\n' > "$password"
$K create namespace quotes
$K -n quotes create secret generic quotes-db --from-file=password="$password"
$K apply -f kubernetes/databases/private-home-postgres/namespace.yaml
$K -n postgres create secret generic quotes-db-password \
  --type=kubernetes.io/basic-auth --from-literal=username=quotes --from-file=password="$password"
$K -n postgres label secret quotes-db-password cnpg.io/reload=true
$K -n postgres create secret generic postgres-backup \
  --from-file=ACCESS_KEY_ID=<key-id-file> --from-file=ACCESS_SECRET_KEY=<key-file>
```

Flux then installs the operator, waits until the Cluster has a settled
primary and the role and database are applied, and only then applies Quotes.
A standby that is down doesn't hold the apps back.

## Moving Quotes' data from server-1

Quotes' data was database `ductape` in server-1's Compose PostgreSQL. It was
moved once, on 2026-12-23, after Flux had applied `quotes`, with both copies
of the app stopped so no write was lost. The steps are kept as a record; the
Compose copy they stop no longer exists:

```bash
K="kubectl --context private-home"
flux --context private-home suspend kustomization quotes
$K -n quotes scale deployment quotes --replicas=0
# On server-1, from hosts/server-1: stop the Compose copy, then dump.
docker compose stop quotes
docker exec postgres sh -c 'pg_dump -U "$POSTGRES_USER" -Fc --no-owner --no-privileges --exclude-extension=vector ductape' > ductape.dump
# Restore as role quotes, replacing the empty tables the app created.
primary=$($K -n postgres get pod -l cnpg.io/cluster=postgres,cnpg.io/instanceRole=primary -o name)
$K -n postgres exec -i "$primary" -c postgres -- \
  pg_restore -U postgres -d quotes --role=quotes --no-owner --clean --if-exists < ductape.dump
flux --context private-home resume kustomization quotes
```

`ductape` has the `vector` extension but no column uses it, so it is left
out. Compare row counts in `quotes`, `tags` and `quote_tag` on both sides, and
check that every table is owned by `quotes`. Then test through each ingress
node before changing DNS:

```bash
curl --resolve countdown.<zone>:443:<node-tailscale-ip> https://countdown.<zone>/
curl --resolve quote.<zone>:443:<node-tailscale-ip> https://quote.<zone>/health
curl -I --resolve quotes.<zone>:443:<node-tailscale-ip> 'https://quotes.<zone>/q?tag=x'
```

The last should answer 302 with `location: https://quote.<zone>/q?tag=x`.

Then give `countdown`, `quote` and `quotes` their own A and AAAA records for
each ingress node ([gateway.md](gateway.md#adding-a-site)). Quotes is down
from stopping the Compose copy until DNS points at the cluster.

## The Compose copies

server-1's Compose `countdown` and `quotes` stacks and their Caddy sites were
removed once DNS had moved. A final dump of `ductape` was kept on server-1,
outside the repo, before the database and its role `quotes` were dropped
there. The cluster's `quotes` database and its B2 backups now hold the only
live copy.
