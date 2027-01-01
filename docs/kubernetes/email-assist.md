# Email Assist on private-home

`kubernetes/apps/email-assist` runs Email Assist, the read-only inbox triage
app from server-1's `email-assist` Compose stack, as a Deployment at
`email-assist.PRIVATE_ZONE` through the cluster's [HTTPS gateway](gateway.md).
The app has its own login; the site is reachable from the tailnet only.

## What it keeps, and what it still uses on server-1

The app is stateless. Its mail index, scores, providers and web sessions are
database `email_assist` in the cluster's PostgreSQL, set up like Quotes'
([private-home-apps.md](private-home-apps.md#quotes-database)): role
`email_assist` owns only that database, `pg_hba` rejects it everywhere else
and accepts it only over TLS, and it may open at most 8 connections. Its
credentials are files from a Secret, mounted at `/run/secrets`.

It runs one replica, replaced with `Recreate`, because it indexes mail on a
schedule in-process: two copies would index and score everything twice.
It can run on any untainted node; if its node fails, Kubernetes starts it on
another.

Two of its dependencies stay on server-1 for now, reached over the tailnet:

| Dependency | How the Pod reaches it |
|---|---|
| The AI policy proxy (`ai-gateway` stack) | `https://POLICY_PROXY_DOMAIN/v1`, through server-1's Caddy, with the app's own key (`ai-key`) |
| Proton Bridge (`protonmail-bridge` stack) | The app reads IMAP from the Unix socket `/mail/imap.sock`. A `bridge-imap` HAProxy sidecar listens on it and forwards each connection to the Bridge's IMAP gateway on server-1 (port 2143). The app's STARTTLS runs end to end through it, checked against the Bridge's certificate. |

Zoho is IMAPS on the internet (`imappro.zoho.com:993`). The egress policy
allows only these, the database and DNS. On server-4 and server-5 the Pod's
traffic comes from the node's tailnet address; on server-1 the gateway's
address is local, so it comes from the Pod's own address. **The Bridge's IMAP
gateway must list server-4's and server-5's tailnet addresses and the Pod
network (`10.42.0.0/16`)**. Until it does, the Proton mailbox shows "Cannot
reach Proton Mail Bridge" and Zoho still works.

If server-1 is down, the app still serves what it has indexed, but can't
refresh Proton mail or score new mail.

## Settings and Secrets

All real values are kept out of Git:

| What | Where |
|---|---|
| `COMPOSE_HOST_ADDRESS` (server-1's tailnet IPv4 address) and `POLICY_PROXY_DOMAIN` (server-1's `ai-gateway/routing.env`) | Secret `flux-system/cluster-settings` |
| `ai-key`, `bridge-cert.pem`, `web-password-hash`, `proton-imap-password`, `zoho-imap-password` (copied from server-1's `/opt/email-assist/secrets` and `/opt/email-assist/state`) and `db-password` | Secret `email-assist/email-assist-secrets` |
| `web-username`, `proton-username`, `zoho-username` | Secret `email-assist/email-assist-accounts`, from server-1's `email-assist/.env` |
| Role `email_assist`'s password, generated for the cluster (the same as `db-password` above) | Secret `postgres/email-assist-db-password` (basic-auth) |

Passwords entered in the app's Providers page are kept in an `emptyDir` and
last only until the Pod is replaced. Change them in
`email-assist-secrets` instead.

## Moving it from server-1

Flux's `email-assist` Kustomization started **suspended**: started against an
empty database, the app would index every mailbox again and spend AI calls on
mail that is already scored. The role and database are created with the rest
of `postgres`, so its password Secret has to exist before Flux applies them.
The cluster role gets a new password; server-1's stays as it is.

1. Before merging, create the settings and Secrets. On the workstation, with
   `ssh server-1` and the cluster context; nothing is printed, and the copies
   are removed when the subshell exits:

   ```bash
   (
   set -euo pipefail
   K="kubectl --context private-home"
   $K -n flux-system patch secret cluster-settings --type merge -p \
     '{"stringData":{"COMPOSE_HOST_ADDRESS":"<server-1 tailnet IPv4>","POLICY_PROXY_DOMAIN":"<policy proxy domain>"}}'
   umask 077; d=$(mktemp -d); trap 'rm -rf "$d"' EXIT
   ssh server-1 'set -e; cd /opt/email-assist; tar -cf - secrets/ai-key secrets/bridge-cert.pem secrets/web-password-hash state/proton-imap-password state/zoho-imap-password' \
     | tar -C "$d" -xf -
   for f in secrets/ai-key secrets/bridge-cert.pem secrets/web-password-hash state/proton-imap-password state/zoho-imap-password; do
     test -s "$d/$f"
   done
   # The cluster role's password: 64 hex characters, no trailing newline.
   openssl rand -hex 32 | tr -d '\n' > "$d/db-password"
   ssh server-1 'cat /opt/email-assist/compose.env' > "$d/compose.env"
   for key in web:WEB proton:IMAP zoho:BUSINESS_IMAP; do
     sed -n "s/^EMAIL_ASSIST_${key#*:}_USERNAME=//p" "$d/compose.env" | tr -d '\r\n' > "$d/${key%%:*}-username"
     test -s "$d/${key%%:*}-username"
   done
   $K apply -f kubernetes/apps/email-assist/namespace.yaml
   $K -n email-assist create secret generic email-assist-secrets \
     $(for f in "$d"/secrets/* "$d"/state/* "$d/db-password"; do printf -- '--from-file=%s ' "$f"; done)
   $K -n email-assist create secret generic email-assist-accounts \
     --from-file="$d/web-username" --from-file="$d/proton-username" --from-file="$d/zoho-username"
   $K -n postgres create secret generic email-assist-db-password \
     --type=kubernetes.io/basic-auth --from-literal=username=email_assist --from-file=password="$d/db-password"
   $K -n postgres label secret email-assist-db-password cnpg.io/reload=true
   )
   ```

2. Add server-4's and server-5's tailnet addresses (IPv4 and IPv6) and
   `10.42.0.0/16` to the Bridge IMAP gateway's allowlist on server-1. Render it with the
   protonmail-bridge-docker repository's `scripts/render-imap-gateway.py`, or
   edit `/opt/protonmail-bridge/mail-gateway/haproxy.cfg`'s `allowed_client`
   line, then `docker restart protonmail-bridge-imap-gateway` (the Bridge
   itself keeps running).

3. Merge. Flux creates role and database `email_assist`, but no app. Before
   stopping anything, check that both exist:
   `kubectl --context private-home -n postgres get databaserole email-assist -o jsonpath='{.status.applied}'`
   and the same for `database email-assist` should print `true`.

4. Move the data, with the Compose copy stopped so no write is lost. It
   streams from server-1's PostgreSQL into the cluster's primary in one
   transaction, so nothing is written to disk and a failed restore leaves
   the database empty, ready to retry. On the workstation:

   ```bash
   (
   set -euo pipefail
   K="kubectl --context private-home"
   ssh server-1 'cd <repo checkout>/hosts/server-1 && docker compose stop email-assist email-assist-imap-socket'
   primary=$($K -n postgres get pod -l cnpg.io/cluster=postgres,cnpg.io/instanceRole=primary -o name)
   test -n "$primary"
   ssh server-1 'docker exec postgres sh -c '\''pg_dump -U "$POSTGRES_USER" -Fc --no-owner --no-privileges --exclude-extension=vector email_assist'\' \
     | $K -n postgres exec -i "$primary" -c postgres -- \
         pg_restore -U postgres -d email_assist --role=email_assist --no-owner --single-transaction --exit-on-error
   )
   ```

   `email_assist` has the `vector` extension but no column uses it, so it is
   left out. Compare row counts in `emails`, `providers`, `web_sessions` and
   `web_login_limit` on both sides, and check that every table is owned by
   `email_assist`.

5. Start the app with a follow-up change that removes `suspend: true` from
   `email-assist` in `kubernetes/clusters/private-home/apps.yaml`.
   `flux resume` alone doesn't last: the next reconciliation of that file
   suspends it again. Once Flux has applied it, test through each ingress
   node before changing DNS:

   ```bash
   curl --resolve email-assist.<zone>:443:<node-tailscale-ip> https://email-assist.<zone>/health
   ```

   For a node's IPv6 address, bracket it: `...:443:[<address>]`.

   Then point `email-assist` at the ingress nodes with its own A and AAAA
   records ([gateway.md](gateway.md#adding-a-site)), sign in, and refresh
   both mailboxes.

server-1's Compose copy stays stopped, and `email_assist` stays in server-1's
PostgreSQL as the pre-move copy, until a separate change removes them.

## Rolling back

Until that change, the Compose copy can take over again:

1. Suspend Flux's `email-assist` Kustomization (once `suspend` is gone from
   Git, this lasts) and scale the Deployment to 0. Wait until its Pod is
   gone, so the two copies never index at once.
2. Delete `email-assist`'s own A and AAAA records, so the zone's wildcard
   points it at server-1 again.
3. On server-1, from `<repo checkout>/hosts/server-1`:
   `docker compose start email-assist-imap-socket email-assist`.

Mail scored in the cluster after the move is then missing from server-1's
copy until the app rescans it.
