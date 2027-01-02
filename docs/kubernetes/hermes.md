# Hermes Agent VM (private-home)

[Hermes Agent](https://github.com/NousResearch/hermes-agent) moves from its
Compose project on server-1 (`/opt/hermes`, routed by `hosts/server-1/hermes`)
into a KubeVirt VM of its own. Hermes keeps SQLite databases and files on
local disk and allows one writer only, so it can't run as replicas or move
between nodes while it runs. It runs as one VM with a persistent disk, and
every 12 hours the VM backs its data up to Backblaze B2. Losing the node costs
up to 12 hours of data and about half an hour to rebuild on another node.

In the VM, Hermes runs as a systemd service rather than in Docker, so its
tools get a real machine:

- **Bot Desktop**: Hermes's own headless Xfce screen per profile, for
  `computer_use` and its headed browser. You watch it, or take control of it,
  from the Hermes web app, behind Hermes's own sign-in. Nothing new listens on
  the network.
- **Rootless Docker** for the hermes user: Hermes (or you) can run a few
  containers inside the VM, which stays the boundary.
- **audio-router** on loopback, in front of the speech servers, as in Compose.

| What | Where |
|---|---|
| VM, route, policies, guest scripts | `kubernetes/apps/hermes` (Flux Kustomization `hermes`, in `clusters/private-home/hermes.yaml`) |
| CDI, which fills the root disk from an image | `kubernetes/infrastructure/cdi` (operator, from `scripts/render-cdi.sh`) and `cdi-config` |
| Site | `hermes.PRIVATE_ZONE` through the cluster's [HTTPS gateway](gateway.md) |
| Node | the one labelled `homelab.example/hermes=true` (server-4 to start; server-5 is the fallback) |
| Disk | `hermes-root`, 30 GiB, `local-retain` on that node |
| Backups | restic to `vms/hermes/` in the VMs' shared B2 bucket, 03:00 and 15:00 (`hermes-backup.timer`) |
| Inputs created by hand | node label; Secrets `hermes/hermes-ssh-keys` and `hermes/hermes-backup`; `SPEECH_HOST_ADDRESS` in `cluster-settings`; DNS records |

## The VM

- **Size:** 4 vCPUs and 4 GiB of memory, plus zram swap of half that. The node
  pays about 4.3 GiB including KubeVirt's overhead.
- **Memory caps:** `hermes.service` (the gateway, its Bot Desktop and browser)
  at 2.5 GiB, and the hermes user's slice (its Docker containers) at 1.5 GiB,
  so a runaway sandbox is killed instead of the gateway. Hermes refuses to
  start a Bot Desktop with less than 1.5 GiB free (`bot_desktop.min_free_memory_mb`).
  Give sandbox containers their own limit (`docker run --memory 512m`).
- **Disk:** Debian 13 (trixie) from the KubeVirt project's cloud image, pinned
  by digest and copied once into the persistent disk by CDI. Debian ships no
  snaps and doesn't confine unprivileged user namespaces, so rootless Docker
  needs no AppArmor profile. A drain shuts the VM down
  (`evictionStrategy: None`); it starts again when its node returns.
- **Network:** the VM's Pod forwards only SSH (from virt-api, for `virtctl
  ssh`/`scp`) and port 9120 (from the Envoy proxies). It may reach cluster
  DNS, the internet, server-1's Caddy on 443 (`COMPOSE_HOST_ADDRESS`, for the
  AI policy proxy's HTTPS hostname), and the speech server's ports 8000 and
  8001 (`SPEECH_HOST_ADDRESS`). It can't reach the LAN, other Pods, the
  cluster's sites or other tailnet hosts. server-1's Caddy also serves that
  host's other private sites, so the agent can reach those, each behind its own
  sign-in. Closing that needs the policy proxy on a listener of its own.
- **Users:** `debian` (SSH keys from `hermes-ssh-keys`, sudo) for you;
  `hermes` (uid 1001, no sudo) runs Hermes and its Docker daemon. Hermes's
  data is in `/home/hermes/.hermes`, its environment in `/etc/hermes`.

### How it is provisioned

cloud-init mounts two read-only disks, the `hermes-guest` ConfigMap
(`kubernetes/apps/hermes/guest/`) at `/mnt/hermes-guest` and the
`hermes-backup` Secret at `/root/hermes-backup` (root only), and runs
`provision.sh`. It installs the packages (Bot Desktop, Chromium's libraries,
restic, rootless Docker from Docker's repository with its signing key
checked), sets up rootless Docker for `hermes`, installs Hermes v0.23.6 from
its installer at a pinned commit (the installer's checksum is checked first),
and installs the scripts and units. `hermes-provision.service` runs it again
at every boot and does nothing when the ConfigMap hasn't changed, so a change
to `guest/` reaches the VM at its next restart.

Provisioning never writes Hermes's data. `hermes.service` and
`audio-router.service` start only once an import or a restore has put their
files in place.

Upgrading Hermes: `sudo -iu hermes hermes update` on the VM. `provision.sh`
only installs Hermes when it is missing, so it never moves a checkout back.
Bump `hermes_commit` and `installer_sha256` there for the next new VM.

## Before the first start

1. **B2:** the cluster's private bucket holds one prefix per kind of data
   (`loki/` for Loki, `vms/<vm>/` for each VM), nothing at its root. restic
   prunes its own repository; the bucket's rule that purges hidden versions
   is fine. Create an application key limited to
   that bucket and to the prefix `vms/hermes/` (no leading slash, with the
   trailing one), with read and write access; restic needs delete to prune.
   Pick a restic password and keep it in the password manager too: without it
   the backups can't be read.
2. **Namespace and Secrets** (Flux adopts the namespace later):
   ```bash
   kubectl create namespace hermes
   kubectl -n hermes create secret generic hermes-ssh-keys --from-file=admin=<your SSH public key file>
   kubectl -n hermes create secret generic hermes-backup \
     --from-file=restic-repository=<file: s3:https://s3.<region>.backblazeb2.com/<bucket>/vms/hermes> \
     --from-file=restic-password=<file> \
     --from-file=aws-access-key-id=<file: B2 key ID> \
     --from-file=aws-secret-access-key=<file: B2 application key>
   ```
   Write the values into 0600 files and remove them afterwards; keep them out
   of shell history.
3. **Node and settings:** `kubectl label node <server-4> homelab.example/hermes=true`,
   and add `SPEECH_HOST_ADDRESS` (the speech server's tailnet IPv4 address) to the
   `flux-system/cluster-settings` Secret.
4. **Start:** remove `suspend: true` from `clusters/private-home/hermes.yaml`
   in a pull request. After the merge CDI imports the disk (a few minutes), the
   VM boots and provisions itself (about 15 minutes). Follow it with
   `virtctl console -n hermes hermes`, or over SSH in
   `/var/lib/hermes-provision/provision.log`. Hermes itself stays stopped.

## Moving from Compose

On server-1, with the Compose project stopped so its databases are closed:

```bash
umask 077    # the bundle holds every Hermes secret
cd /opt/hermes && docker compose stop
b="$(mktemp -d)"; mkdir -p "$b/secrets" "$b/audio-router"
cp -a data "$b/data"
cp secrets/hermes.env secrets/router_key secrets/deepinfra_api_key "$b/secrets/"
cp <audio-router source>/router.py "$b/audio-router/"
docker compose config --format json | python3 -c 'import json, sys
env = json.load(sys.stdin)["services"]["audio-router"]["environment"]
print("\n".join(f"{k}='"'"'{v}'"'"'" for k, v in env.items()))' > "$b/audio-router/audio-router.env"
tar -C "$b" -czf hermes-bundle.tar.gz data secrets audio-router && rm -rf "$b"
```

Then copy it in and import it (the domain is `POLICY_PROXY_DOMAIN` from
`cluster-settings`):

```bash
virtctl scp -n hermes hermes-bundle.tar.gz debian@vm/hermes:hermes-bundle.tar.gz
virtctl ssh -n hermes debian@vm/hermes
sudo hermes-import-compose ~/hermes-bundle.tar.gz <policy proxy domain>
shred -u ~/hermes-bundle.tar.gz
sudo systemctl start hermes-backup    # the first snapshot
```

The import rewrites three Compose-only addresses in every `config.yaml`: the
policy proxy moves to its HTTPS hostname, audio-router to `127.0.0.1:8000`, and
`dashboard.trusted_proxies` from Docker's bridge to the KubeVirt masquerade
gateway and the Pod range. The bundle goes to `debian`'s home, which the
`hermes` user can't read. Delete it on server-1 too (`shred -u`).

Then point `hermes.PRIVATE_ZONE`'s A and AAAA records at the ingress nodes'
Tailscale addresses ([gateway.md](gateway.md), "Adding a site"), check the
site, and keep the Compose project stopped. A follow-up pull request removes
`hosts/server-1/hermes` and its Caddy site.

## Operating it

- **Shell:** `virtctl ssh -n hermes debian@vm/hermes`; Hermes's CLI as
  `sudo -iu hermes hermes …`.
- **Logs:** `journalctl -u hermes -u audio-router -u hermes-backup`.
- **Screen:** the Bot Desktop pane in the Hermes web app (Watch / Take over /
  Hand back). Turn on `bot_desktop.auto_start` in Hermes's config to let
  `computer_use` start it when needed. Keep `terminal.backend: local` so the
  screen runs on the VM; with the `docker` backend Hermes moves the screen into
  the sandbox container, which then needs the `hermes-sandbox:desktop` image.
- **Break-glass console:** `virtctl vnc -n hermes hermes` shows the VM's own
  console (a text login), not the Bot Desktop; `virtctl console` gives the
  serial console.
- **Docker:** as hermes, `docker run --rm --memory 512m …`. Images and
  containers live in `~/.local/share/docker` and are not backed up.

## Backups and recovery

`hermes-backup` copies every SQLite database under `/home/hermes` with SQLite's
online backup, as the `hermes` user (so root never opens paths that user
controls; a database that can't be copied is backed up as it is), then runs
`restic backup` of `/home/hermes`, `/etc/hermes` and audio-router's code. Left
out, for the Hermes root and every profile, as Hermes's own backup does: what
provisioning reinstalls (Hermes's checkout, its runtimes, Chromium and venvs),
logs, caches other than the media sent to or from you and the citations
ledger, the Bot Desktop's runtime and browser profiles (saved site logins
aren't backed up; sign in again after a restore) and Docker's data. It keeps the last 7 snapshots (about
3.5 days), one a day for 7 days, one a week for 2 weeks and one a month for 1
month, and prunes and checks 5% of the data on Sunday mornings. Each success
writes the time to `/var/lib/hermes-backup/last-success`.

Check it with `journalctl -u hermes-backup` and that file, and once a quarter
restore into a recreated VM (below). The timer only runs once the VM has
Hermes's data (`/etc/hermes/hermes.env`), so a rebuilt VM never uploads an
empty snapshot that would become the latest.

### Restoring after losing the node or the disk

1. Hold Flux and stop the VM, so nothing recreates it on the old disk:
   ```bash
   flux suspend kustomization hermes
   virtctl stop -n hermes hermes
   # When the node is gone, its Pods never report back:
   kubectl -n hermes delete vmi hermes --force --grace-period=0 --ignore-not-found
   kubectl -n hermes delete pod -l kubevirt.io=virt-launcher --force --grace-period=0
   ```
2. Move the label: `kubectl label node <server-4> homelab.example/hermes-`
   (if it still answers) and `kubectl label node <server-5> homelab.example/hermes=true`.
3. Drop the old disk's claim. CDI may already have removed the DataVolume after
   the first import, leaving the claim owned by the VM:
   `kubectl -n hermes delete dv,pvc hermes-root --ignore-not-found`. The old
   volume's data stays on the old node (`local-retain`); delete its
   PersistentVolume once you no longer need it.
4. Start again: `flux resume kustomization hermes` puts `runStrategy: Always`
   back, the VM controller recreates `hermes-root` from the template on the new
   node, and the VM boots and provisions itself as on the first start.
5. Restore: `virtctl ssh -n hermes debian@vm/hermes`, then
   `sudo hermes-restore` (or `sudo hermes-restore <snapshot ID>`).

About 20 to 30 minutes in all. The site's DNS doesn't change: the gateway
follows the VM.

## Tested, and still to prove

A local KVM stand-in for the VM (the same pinned image, cloud-init user-data
and serial-addressed ISO disks, under QEMU instead of KubeVirt) showed, with a
copy of the Compose data:

- A first boot provisions it end to end; a reboot is a no-op that starts the
  services; a changed guest disk is applied at the next boot.
- Rootless Docker runs a container with its memory limit enforced, from
  Hermes's terminal tool.
- The Bot Desktop starts (Xvnc on its 0600 socket, Xfce), `computer_use`
  screenshots it and a headed Chromium runs on it.
- The backup files are root's, mode 0400, and `hermes` can't read them.
- The import rewrites the Compose addresses, the web app answers on 9120 and
  the policy proxy answers through its HTTPS hostname.
- A backup (about 150 MiB without the reinstallable runtimes), then
  `hermes-restore` into a new VM, brings back every profile's sessions and
  files, and Hermes answers.

Checked on the cluster before the cutover:

- [ ] CDI fills the disk and KubeVirt's ConfigMap and Secret disks mount by
  serial, as they did under QEMU.
- [ ] Hermes sees the Envoy proxies' addresses within `trusted_proxies`
  (sign-in works and logs show the client address), and the Bot Desktop
  viewer works through the web app.
- [ ] The VM reaches the speech servers on 8000 and 8001 through the tailnet
  (tailnet ACLs allow the node), and the voice relay's WebSocket stays up through
  Envoy for a long, quiet session (Envoy's stream idle timeout may need a
  `ClientTrafficPolicy`).
- [ ] A backup to B2 (the first run creates the repository), then a restore
  from it.
