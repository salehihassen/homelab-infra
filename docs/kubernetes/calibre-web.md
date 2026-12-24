# Calibre-Web Automated on the NAS node

`kubernetes/apps/calibre-web` runs [Calibre-Web Automated](https://github.com/crocodilestick/Calibre-Web-Automated)
(CWA) over the NAS's existing Calibre library, at `books.${PRIVATE_ZONE}`
through the cluster's Gateway, so it's reachable from the tailnet only.

## The NAS node

server-3 (the NAS) joined private-home as a K3s **agent**, not a server, with:

- the label `homelab.example/nas=true` and the taint
  `homelab.example/nas=true:NoSchedule`, so only workloads that select and
  tolerate it run there;
- `RequiresMountsFor=/mnt/pool` on its `k3s.service`, so if the pool isn't
  mounted the node doesn't come up, and NAS workloads stay down instead of
  starting on empty disks;
- ufw opened to the three servers only (10250/tcp, 8472/udp) plus the Pod
  and Service ranges, as `roles/k3s` does; server-1's ufw admits server-3 on
  6443, 10250 and 8472.

`roles/k3s` doesn't join Ubuntu nodes yet, so this one was joined by hand
with the same config keys and unit, and K3s from the upstream release
(checked against its `sha256sum-amd64.txt`) instead of the Nix profile:

```yaml
# /etc/rancher/k3s/config.yaml (0600)
server: https://<server-4 LAN address>:6443
token-file: /var/lib/homelab-k3s/token   # the cluster token, 0600 root
node-ip: <server-3 LAN address>
node-label: [homelab.example/cluster=private-home, homelab.example/nas=true]
node-taint: [homelab.example/nas=true:NoSchedule]
kubelet-arg: [system-reserved=memory=12Gi, kube-reserved=memory=512Mi, ...]
```

The untracked site flake has the same settings as `ubuntuHosts.server-3`.
Docker and its Compose stacks keep running beside K3s, which has its own
containerd.

## Storage

Three statically provisioned `local` PersistentVolumes (`storage.yaml`),
each pinned by node affinity to `homelab.example/nas=true` and bound by name
to a claim. Nothing is provisioned or copied, and `Retain` means deleting a
claim never touches the data:

| Volume | Host folder | Mounted at |
| --- | --- | --- |
| `calibre-web-library` | `/mnt/pool/share/books`, the existing library | `/calibre-library` |
| `calibre-web-ingest` | `/mnt/pool/share/books-ingest` | `/cwa-book-ingest` |
| `calibre-web-config` | `/opt/calibre-web-automated` (root disk; `app.db`) | `/config` |

A local volume whose folder is missing fails to mount, so the Pod waits
rather than starting against an unmounted pool. The workload is a
StatefulSet, as the stateless rule requires, with one replica: if server-3
is down, CWA is down.

`NETWORK_SHARE_MODE=true` because the pool is mergerfs (FUSE): CWA polls
the ingest folder instead of using inotify, and skips its recursive `chown`
of the mounted folders. Files stay `1000:1000`, the library's owner
(`PUID`/`PGID`).

## Why it runs as root, and what it may do

CWA is built on LinuxServer's base image. Its s6 `/init` runs as root inside
the container to renumber its user `abc` to `PUID`/`PGID`, `chown` its own
folders, write `/etc/localtime` and an ImageMagick policy, and install a
crontab. Every long-running service (the web app, ingest, the metadata
watcher) then runs as `abc` through `s6-setuidgid`.

So the namespace enforces Pod Security `baseline` instead of `restricted`
(it still warns and audits at `restricted`), and the StatefulSet carries a
`homelab.example/root-init-exemption` annotation. `check-kubernetes.py` then
allows root and a writable root filesystem, but still requires:

- no host network, PID or IPC namespaces, no privileged mode, no host ports,
  no host directories in the Pod, no API token, for init containers too;
- `seccompProfile: RuntimeDefault` and `allowPrivilegeEscalation: false`;
- `capabilities.drop: [ALL]`, adding back only `CHOWN`, `DAC_OVERRIDE`,
  `FOWNER`, `KILL`, `SETGID` and `SETUID`;
- and the namespace may enforce `baseline` only because of that annotation;
  every other app namespace must enforce `restricted`.

Its NetworkPolicies admit only Envoy on 8083, and allow egress only to DNS
and HTTPS on public addresses (metadata and cover lookups).

A later improvement is user namespaces (`hostUsers: false`), so container
root maps to an unprivileged host UID; it needs ID-mapped mounts on the
mergerfs pool, which haven't been tested.

## Setup

On server-3, before the first sync:

```bash
sudo install -d -o 1000 -g 1000 -m 0750 /opt/calibre-web-automated
sudo install -d -o 1000 -g 1000 -m 0755 /mnt/pool/share/books-ingest
```

Back up the library (`tar -C /mnt/pool/share -cf <vault>/calibre-pre-cwa-<date>.tar books`)
and stop anything else that writes to it (Calibre desktop). CWA finds the
existing `metadata.db` on its own. Then replace the default `admin` /
`admin123` login at once, either in the web UI or with:

```bash
kubectl --context private-home -n calibre-web exec -i calibre-web-0 -- \
  bash -c 'read -r cred; cd /app/calibre-web-automated && s6-setuidgid abc python3 cps.py -p /config/app.db -s "$cred"' <<<"admin:<new password>"
```

Add A/AAAA records for `books.${PRIVATE_ZONE}` pointing at the ingress
nodes, as for the other apps (`docs/kubernetes/gateway.md`).

## Using it

- **Web and OPDS:** `https://books.${PRIVATE_ZONE}` from any tailnet device;
  OPDS readers use `/opds` with the same login.
- **Ingest:** drop books into `/mnt/pool/share/books-ingest` on server-3 (or
  upload in the web UI). CWA imports them, fetches metadata, and removes them
  from the folder.
- **Kobo:** the Kobo can't join the tailnet, so it can't reach CWA. Download
  books from CWA on a laptop or phone and sideload them over USB (the Kobo
  mounts as `KOBOeReader`; copy the files to it and eject). The Kobo reads
  PDFs natively.

  CWA's Kobo sync needs a URL the Kobo can reach, which would mean a public
  endpoint; none is set up. It would also only sync EPUB/KEPUB, not PDFs. To
  enable it later: Admin → Edit Basic Configuration → Feature Configuration →
  Enable Kobo sync; then create a Kobo Sync Token on the user's profile and
  set `api_endpoint=` under `[OneStoreServices]` in the Kobo's
  `.kobo/Kobo/Kobo eReader.conf`.

## Rollback

CWA only adds to the library (new books, its own tables in `metadata.db`),
and its bundled Calibre (9.x) may upgrade the database past the desktop's
version. To go back to Calibre desktop alone:

1. Stop CWA, Flux first so it can't scale it back up, and wait until the Pod
   is gone, so nothing else writes `metadata.db` while it shuts down:

   ```bash
   kubectl --context private-home -n flux-system patch kustomization calibre-web --type merge -p '{"spec":{"suspend":true}}'
   kubectl --context private-home -n calibre-web scale statefulset calibre-web --replicas=0
   kubectl --context private-home -n calibre-web wait --for=delete pod/calibre-web-0 --timeout=120s
   ```

2. Either keep using the library as is, or restore the pre-CWA copy:
   `mv /mnt/pool/share/books /mnt/pool/share/books-cwa-<date>` and
   `tar -C /mnt/pool/share -xf <vault>/calibre-pre-cwa-<date>.tar`.
3. Open the library in Calibre desktop.

To take server-3 out of the cluster: drain and delete the node, then on
server-3 `sudo systemctl disable --now k3s`. The unit uses `KillMode=process`,
so K3s's containerd, its containers and their mounts outlive it. Stop them
with K3s's `k3s-killall.sh`, which only touches K3s's processes and mounts
(the install script at https://get.k3s.io writes it; don't kill
`containerd-shim` processes by name, since Docker's containers use them too).
Then remove `/etc/rancher/k3s`,
`/var/lib/homelab-k3s`, `/var/lib/rancher/k3s`,
`/etc/systemd/system/k3s.service` and `/usr/local/bin/k3s`. Docker's stacks
and its own containerd aren't affected.
