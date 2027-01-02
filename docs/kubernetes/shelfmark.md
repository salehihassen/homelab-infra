# Shelfmark with Calibre-Web Automated

`kubernetes/apps/shelfmark` runs [Shelfmark](https://github.com/calibrain/shelfmark)
v1.9.2 at `shelfmark.${PRIVATE_ZONE}` through the private-home HTTPS Gateway.
One digest-pinned StatefulSet instance runs on the NAS, without failover or
an HPA. If the NAS is unavailable, both Shelfmark and CWA are unavailable.

## Storage and login

| Shelfmark mount | NAS folder | Access and purpose |
| --- | --- | --- |
| `/config` | `/opt/shelfmark/config` | Writable settings, session secret, users, requests and history in `users.db` |
| `/books` | `/mnt/pool/share/books-ingest/Books` | Writable delivery inbox; CWA imports into Books and removes the delivered file |
| `/calibre-library` | `/mnt/pool/share/books` | Read-only library for ownership/duplicate checks |
| `/auth` | `/opt/calibre-web-automated` | Read-only CWA account database for login |

Separate namespace-scoped PVCs alias these existing folders through local
PVs. They do not provision or copy CWA data. PVs use `Retain`; the library
and auth claims and mounts are explicitly read-only. CWA alone writes the
Calibre library. Marketing Material's inbox is not mounted into Shelfmark.

The auth directory mount preserves SQLite sidecar visibility and sees replaced
database files. A single-file `subPath` would hide sidecars and can retain a
replaced database inode. Current CWA uses `DELETE` journaling for `app.db`
and `metadata.db`; revalidate read-only auth and library reads if that changes.
If a normal read fails, Shelfmark falls back to `immutable=1`, which can miss
uncheckpointed WAL changes. Shelfmark opens `app.db` read-only and checks
existing CWA credentials and roles. This is shared credentials,
not browser SSO, and trusts Shelfmark with read access to CWA's entire config
directory, including credential material. Keep its image pinned and access
private.

Shelfmark runs as UID/GID 1000, without capabilities or a Kubernetes API
token, on a read-only root filesystem. No `fsGroup` is set: writable host
folders are already owned by 1000:1000, and kubelet must not recursively
change their permissions or widen private files after a restore. Bounded
emptyDirs provide temporary
downloads, runtime home and browser shared memory. A restart preserves
requests/settings/history but can interrupt active downloads. Logs use
stdout/stderr; no Tor, WireGuard or external downloader is provisioned.

## Bootstrap

1. CWA must already be healthy, with a shared logical library named **Books**
   and its ingest subfolder. On server-3, create only Shelfmark's own state:

   ```bash
   sudo install -d -o 1000 -g 1000 -m 0750 /opt/shelfmark /opt/shelfmark/config
   test -d /mnt/pool/share/books-ingest/Books
   ```

2. Generate a random API key into a mode-0600 private file. Apply
   `namespace.yaml`, then create Secret `shelfmark/shelfmark-api`, key
   `api-key`, from that file. Keep the key out of Git, shell arguments and
   logs: it grants admin API access. Keep a protected recovery copy with
   the private deployment inputs.
3. Add A/AAAA records for the new hostname to the existing ingress nodes'
   tailnet addresses ([gateway.md](gateway.md)). There is no public listener,
   NodePort, Tailscale Serve or Funnel. Both Envoy egress and Shelfmark ingress
   allow TCP 8084. App egress permits DNS and public HTTP/HTTPS, excluding
   LAN/tailnet/link-local destinations.
4. Flux reconciles the app after merge: its Kustomization depends on CWA
   and Envoy, and its folder is in the private-home sparse checkout. For
   pre-merge testing, apply this app and the additional `envoy-to-shelfmark`
   Gateway policy manually. Do not repoint the shared cluster source to a
   feature branch. After merge, reconcile the source/root and verify adoption.
5. Sign in with a CWA account. **Settings / Users / Sync CWA Users**, or
   `POST /api/admin/users/sync-cwa` with the key, imports account identities
   without copying plaintext passwords. API request creation needs a real
   admin user row, so sync users first.
6. Use **Universal** search with **Open Library** metadata. Enable and
   configure the chosen release source separately. Enable requests and set
   a suitable pending-request limit. Folder delivery, duplicate checks and
   the CWA Library navigation link are already configured by environment.
   Skip onboarding after completing the settings.

## Sources and hourly queue limitations

The manifest sets the native scheduler interval to one hour. **Automatic
Downloads** activates it; Hardcover account/wishlist sync is separately
opt-in. In v1.9.2, automatic selection processes **Hardcover-backed requests
only**, using strict title/author/format matching and library checks. It needs
a Hardcover token to resolve those books. Open Library searches and manual
release downloads work without that token. Setting the interval alone does
not make arbitrary Open Library requests or WeLib URLs download hourly.

For an automated wishlist, configure a Hardcover token privately, select
ebook requests and an enabled ebook source, and verify a complete scheduler
cycle. Keep **Hardcover Sync** off until that account is deliberately linked.
`/api/health` reports scheduler enabled/healthy/last-cycle age; liveness checks
the web server/coordinator, not the availability of remote catalogues.

WeLib is an Anna's Archive fallback downloader, not a standalone WeLib
search/account integration. Anna's Archive is disabled upstream by default.
OceanofPDF is independent but can require interactive verification. LibGen
has a separate native source usable without Anna's Archive. Validate a mirror
through a real search/download: HTTP 200 may be a parked domain, nginx welcome
page or CAPTCHA. Keep reading lists, tokens and real domains out of Git.

## Validation and recovery

Run the repository's Kubernetes/schema, private-identifier and Git-hook
checks. For the live rollout, check `/api/health`, unauthenticated API refusal,
trusted HTTPS over both ingress addresses and read-only CWA mounts. Download
a public-domain EPUB through an enabled source; verify EPUB integrity and Books
membership in CWA, then settings/history persistence after restarting only
Shelfmark. Ownership badges use metadata matching, not file hashes: different
editions/titles may not match. CWA also checks duplicates during import.

The service is experimental. Its inactive server-3 backup manifest is
`/opt/tmp/shelfmark-backup-plan.json` (`enabled: false`); no new recurring
backup/export/timer is enabled. If retained later, use SQLite's online backup
API and integrity checks for `users.db`, exclude live DB/WAL/SHM from file
copies, and include matching settings and `.flask_secret`. A stopped-service
config copy is also consistent. Shared CWA data needs CWA's backup plan.

To stop it, suspend only its Flux Kustomization if present, then scale
`shelfmark/statefulset/shelfmark` to zero. After Flux adoption, **do not revert
this addition in one commit**: deleting a folder still listed in the live
source's sparse checkout breaks every private-home fetch, preventing Flux
from retrieving the shorter list. Retire it in two merges:

1. Remove the `shelfmark` Kustomization from `apps.yaml`, its folder from
   `flux-instance.yaml`'s `sparseCheckout`, and `envoy-to-shelfmark` from the
   Gateway NetworkPolicy manifest. Merge and wait until the live source no
   longer lists the folder and the `gateway` Kustomization has reconciled:

   ```bash
   kubectl --context private-home -n flux-system get gitrepository flux-system -o jsonpath='{.spec.sparseCheckout}'
   ```

2. Only then delete `kubernetes/apps/shelfmark/` in a second PR. With
   `prune: false`, remove retained runtime resources explicitly, including
   the app's Flux Kustomization, HTTPRoute, Service, stopped StatefulSet and
   the additional Envoy policy. Removing the policy before Gateway has
   reconciled would let Flux recreate it. Remove only Shelfmark's DNS records.

Retain PVCs, config and Secret until recovery is no longer needed. Never delete
shared NAS folders or roll back CWA's database to undo this deployment. To
restore, stop Shelfmark, restore matching config/SQLite/Secret with UID/GID 1000
ownership, start it and resume Flux.
