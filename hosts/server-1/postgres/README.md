# postgres

Shared PostgreSQL 18 (+ pgvector) cluster, pgAdmin (`PGADMIN_DOMAIN`), and the
stopped 12.3 cluster kept for reference (`--profile deprecated`).

- **Provides:** network `postgres_network` (`opt_postgres_network`) and service
  `postgres`. Clients join the network, depend on `postgres` being healthy, and
  connect to `postgres:5432` with their own role and database.
- **Consumers:** quotes (`ductape`), email-assist (`email_assist`) and Langfuse
  (`langfuse`). pgAdmin joins the same network.
- **Private-home cluster:** `postgres-tailnet-relay` listens on this host's
  Tailscale address (`POSTGRES_TAILNET_ADDRESS` in `routing.env`), port 5434,
  for the cluster's Quotes ([docs](../../../docs/kubernetes/private-home-apps.md)).
- **Data:** `/opt/postgresql/data18` (live cluster, never copied raw),
  `/opt/postgresql/initdb18`, `/opt/postgresql/*.env`, `/opt/postgres.env`,
  `/opt/pgadmin`.
- **Backup:** `pg_dumpall --globals-only` once, then `pg_dump --format=custom`
  per database, each declared by the stack that owns it. The backup fails if
  the cluster has a database no stack declares.

## Adding a database for a new stack

1. Create a role and database in pgAdmin or `docker exec -it postgres psql`.
2. In the new stack: join `postgres_network`, add
   `depends_on: {postgres: {condition: service_healthy}}`, list `postgres`
   under `x-stack.requires`, and add the database name to its `backup.yaml`
   under `postgres:`.

## Client authentication

Postgres reads `hba/pg_hba.conf` from this directory (the `hba` directory is
mounted read-only and the file set as `hba_file`), not the copy in its data
directory, so the rules are reviewed in
Git and come back with the repository after a restore. Its addresses are
`POSTGRES_SUBNET` and that network's gateway; keep them in step with `.env`.
Connections from any other address are refused.

The relay connects to the loopback port, so Postgres sees its connections from
the gateway, as it does any other use of `127.0.0.1:5434` (nothing else uses
it). Those connections may reach only each cluster app's own role and database.
Each cluster app gets a login role with no other privileges and a connection
limit, which owns its database and tables. Set the password as a SCRAM verifier
so the plain text never reaches the server.

After changing the file (or pulling a change to it), from this directory:

```bash
chmod 0755 hba && chmod 0644 hba/pg_hba.conf
docker exec postgres sh -c 'psql -U "$POSTGRES_USER" -d postgres -c "select pg_reload_conf()"'
docker exec postgres sh -c 'psql -U "$POSTGRES_USER" -d postgres -c "select line_number, database, user_name, address, auth_method, error from pg_hba_file_rules"'
```

The last query lists the rules now in force; check they match the file and
that no row has an error. The directory and file must stay readable by the
container's `postgres` user (modes 0755 and 0644). Git doesn't record either
mode, so a restrictive umask during a clone or `git pull` can take them away;
Postgres doesn't start if it can't read the file.

## Restore

Dumps are in the restic snapshot under
`/var/lib/infra-backup/staging/databases/postgres/`.

For a full replacement cluster, use a fresh directory and a unique temporary
administrator. Starting the ordinary Compose service first creates roles from
its init scripts that collide with the saved globals. Run this from a root
shell after restoring a chosen snapshot to `/restore`. The example uses
scratch storage; use the new, empty `/opt/postgresql/data18` only for a
replacement-host recovery. `mkdir` deliberately rejects an existing directory.

```bash
PG_RESTORE_DATA=/restore/pg-recovery-data
PG_RESTORE_ADMIN="restore_admin_$(openssl rand -hex 4)"
PG_DUMPS=/restore/var/lib/infra-backup/staging/databases/postgres
mkdir -m 700 "$PG_RESTORE_DATA"
docker run -d --name pg-recovery --network none \
  --label infra.recovery-drill=true \
  --mount "type=bind,src=$PG_RESTORE_DATA,dst=/var/lib/postgresql" \
  -e "POSTGRES_USER=$PG_RESTORE_ADMIN" -e POSTGRES_DB=postgres \
  -e "POSTGRES_PASSWORD=$(openssl rand -hex 32)" \
  pgvector/pgvector:0.8.6-pg18-trixie
# Wait until this succeeds before importing.
docker exec pg-recovery pg_isready -h 127.0.0.1 -U "$PG_RESTORE_ADMIN" -d postgres
docker exec -i pg-recovery psql -X -v ON_ERROR_STOP=1 \
  -U "$PG_RESTORE_ADMIN" -d postgres < "$PG_DUMPS/globals.sql"
for dump in "$PG_DUMPS"/*.dump; do
  args=()
  [[ "$(basename "$dump")" == postgres.dump ]] || args+=(--create)
  docker exec -i pg-recovery pg_restore --exit-on-error \
    -U "$PG_RESTORE_ADMIN" -d postgres "${args[@]}" < "$dump" || break
done
```

Check each database and its application credentials. For a replacement host,
reassign bootstrap-owned objects to their intended owners and remove the
temporary administrator. Confirm host authentication uses SCRAM, then stop
and remove only `pg-recovery` before starting the normal `postgres` service
against the recovered directory. No volume pruning is needed.

For one application database, keep the shared cluster and its other databases.
Stop that application's writers, restore into a new database first, verify it,
and choose the cutover separately; this full-cluster recipe is for empty storage.
