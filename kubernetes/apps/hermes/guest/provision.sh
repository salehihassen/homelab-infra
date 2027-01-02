#!/usr/bin/env bash
# Provision the Hermes VM (docs/kubernetes/hermes.md). Runs as root from
# cloud-init on the first boot, then from hermes-provision.service on every
# boot, and does nothing when this disk's files have not changed since the
# last successful run. Safe to run again by hand.
#
# It installs the packages, rootless Docker for the hermes user, Hermes at a
# pinned commit and the systemd units. It never writes Hermes's data: that
# arrives through hermes-import-compose.sh or hermes-restore.sh.
set -euo pipefail

guest=/mnt/hermes-guest
state=/var/lib/hermes-provision
user=hermes
uid=1001
home=/home/$user
hermes_home=$home/.hermes
# Hermes v0.23.6. Later releases come through `hermes update` on the VM, or
# by bumping these two for new VMs.
hermes_commit=a6d60eda2aa6d0bf59189a79647ca8e35600a141
installer_sha256=8d965a522cc93defb2690c3928591fb0a2a8b85e8ed727efe385cf868a89068a
# Docker's release signing key (https://docs.docker.com/engine/install/debian/).
docker_key_fingerprint=9DC858229FC7DD38854AE2D88D81803C0EBFCD88

mkdir -p "$state"
# One run at a time (cloud-init's and this unit's, or one by hand). flock
# holds the lock and closes it for the script, so no child (some run as the
# hermes user) inherits it.
if [ "${HERMES_PROVISION_LOCKED:-}" != 1 ]; then
  exec env HERMES_PROVISION_LOCKED=1 flock --close "$state/lock" bash "$0" "$@"
fi
exec > >(tee -a "$state/provision.log") 2>&1
tee_pid=$!
dl=""
# Let tee write the last lines before the script (and its unit) exits.
cleanup() {
  if [ -n "$dl" ]; then rm -rf "$dl"; fi
  exec >&- 2>&-
  wait "$tee_pid" 2>/dev/null || true
}
trap cleanup EXIT
echo "== provision $(date -Is)"

mountpoint -q "$guest" || mount "$guest"
# Admin homes closed to the hermes user: the Compose bundle lands in one.
chmod 0700 /root
if [ -d /home/debian ]; then chmod 0700 /home/debian; fi
mountpoint -q /root/hermes-backup || mount /root/hermes-backup || echo "warning: no hermes-backup disk; backups will fail"

digest="$(cd "$guest" && sha256sum -- * | sha256sum | cut -d' ' -f1)"
if [ "${1:-}" != --force ] && [ "$(cat "$state/applied" 2>/dev/null)" = "$digest" ]; then
  echo "already applied $digest"
  exit 0
fi

# First, so a run that fails part-way (a network error on the first boot,
# when cloud-init starts it) is tried again at the next boot.
install -m 0644 "$guest/hermes-provision.service" /etc/systemd/system/hermes-provision.service
systemctl daemon-reload
systemctl enable hermes-provision.service

export DEBIAN_FRONTEND=noninteractive
# Downloads go to a root-only directory, not a fixed name in /tmp that
# another user could create first.
dl="$(mktemp -d)"
apt-get update
apt-get install -y --no-install-recommends gnupg curl ca-certificates

# Docker's apt repository, for rootless Docker.
install -d -m 0755 /etc/apt/keyrings
if [ ! -s /etc/apt/keyrings/docker.asc ]; then
  curl -fsSL https://download.docker.com/linux/debian/gpg -o "$dl/docker.asc"
  grep -q "^fpr:::::::::${docker_key_fingerprint}:" <<< "$(gpg --show-keys --with-colons "$dl/docker.asc")" \
    || { echo "Docker's signing key has an unexpected fingerprint" >&2; exit 1; }
  install -m 0644 "$dl/docker.asc" /etc/apt/keyrings/docker.asc
fi
# shellcheck source=/dev/null
. /etc/os-release
echo "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/docker.asc] https://download.docker.com/linux/debian ${VERSION_CODENAME} stable" \
  > /etc/apt/sources.list.d/docker.list

apt-get update
packages=(
  # Backups and Hermes's installer
  sqlite3 restic git curl ca-certificates xz-utils unzip libatomic1 rsync
  # Compressed swap
  systemd-zram-generator
  # Rootless Docker
  docker-ce docker-ce-cli containerd.io docker-ce-rootless-extras docker-buildx-plugin
  docker-compose-plugin uidmap dbus-user-session slirp4netns
  # Hermes's Bot Desktop (bots/desktop/runtime.py PACKAGES["apt"])
  tigervnc-standalone-server xfce4-panel xfwm4 xfdesktop4 xfce4-settings xfce4-terminal
  dbus-x11 x11-xserver-utils x11-utils x11-xkb-utils xauth fonts-dejavu-core
  # Libraries Hermes's own Chromium needs
  libnss3 libatk-bridge2.0-0t64 libgbm1 libasound2t64 libxkbcommon0 libxcomposite1
  libxdamage1 libxrandr2 libpango-1.0-0 libcups2t64 fonts-liberation
  # audio-router
  python3-venv ffmpeg
)
apt-get install -y --no-install-recommends "${packages[@]}"
# Only the hermes user's rootless daemon runs; no root Docker daemon.
systemctl disable --now docker.service docker.socket containerd.service 2>/dev/null || true

# Compressed swap in RAM: half the VM's memory, zstd.
cat > /etc/systemd/zram-generator.conf <<'EOF'
[zram0]
zram-size = ram / 2
compression-algorithm = zstd
EOF
systemctl daemon-reload
systemctl start dev-zram0.swap || true

# The runtime user. No sudo: packages come from this script, not from Hermes.
if ! id "$user" >/dev/null 2>&1; then
  useradd --create-home --uid "$uid" --shell /bin/bash "$user"
fi
grep -q "^$user:" /etc/subuid || usermod --add-subuids 100000-165535 "$user"
grep -q "^$user:" /etc/subgid || usermod --add-subgids 100000-165535 "$user"

# Let rootless containers take CPU and IO limits (memory and pids work by
# default), and cap everything the hermes user's systemd starts, its Docker
# containers included, so a sandbox can't starve Hermes.
install -d /etc/systemd/system/user@.service.d "/etc/systemd/system/user-$uid.slice.d"
cat > /etc/systemd/system/user@.service.d/delegate.conf <<'EOF'
[Service]
Delegate=cpu cpuset io memory pids
EOF
cat > "/etc/systemd/system/user-$uid.slice.d/limits.conf" <<'EOF'
[Slice]
MemoryHigh=1280M
MemoryMax=1536M
EOF
systemctl daemon-reload

# Rootless Docker under the hermes user's systemd, running without a login.
loginctl enable-linger "$user"
systemctl start "user@$uid.service"
for _ in $(seq 30); do [ -S "/run/user/$uid/bus" ] && break; sleep 1; done
as_user() {
  runuser -u "$user" -- env HOME="$home" XDG_RUNTIME_DIR="/run/user/$uid" \
    DBUS_SESSION_BUS_ADDRESS="unix:path=/run/user/$uid/bus" "$@"
}
if [ ! -f "$home/.config/systemd/user/docker.service" ]; then
  as_user dockerd-rootless-setuptool.sh install
fi
as_user systemctl --user enable --now docker.service

# Hermes, from its installer at the pinned commit (checked before it runs).
# --non-interactive skips its setup and gateway-service stages: hermes.service
# below runs the gateway instead.
# A later `hermes update` moves the checkout; this only installs a missing one.
# The installer writes .hermes-bootstrap-complete last, so a run that failed
# part-way is run again.
if [ ! -f "$hermes_home/hermes-agent/.hermes-bootstrap-complete" ]; then
  curl -fsSL "https://raw.githubusercontent.com/NousResearch/hermes-agent/${hermes_commit}/scripts/install.sh" \
    -o "$dl/install.sh"
  printf '%s  %s\n' "$installer_sha256" "$dl/install.sh" | sha256sum --check --strict
  # The installer runs as hermes, from a copy hermes can read but not change.
  install -d -m 0755 "$dl/hermes"
  install -m 0644 "$dl/install.sh" "$dl/hermes/install.sh"
  chmod 0755 "$dl"
  as_user bash "$dl/hermes/install.sh" --commit "$hermes_commit" \
    --dir "$hermes_home/hermes-agent" --hermes-home "$hermes_home" \
    --non-interactive
fi

# audio-router: its code and settings arrive with the import, its Python
# environment comes from here.
install -d -m 0755 /opt/audio-router
[ -x /opt/audio-router/.venv/bin/python ] || python3 -m venv /opt/audio-router/.venv
# Checked by import, so a pip install that failed part-way runs again.
/opt/audio-router/.venv/bin/python -c 'import aiohttp' 2>/dev/null \
  || /opt/audio-router/.venv/bin/pip install --no-cache-dir aiohttp==3.12.15
install -d -m 0700 /etc/hermes /etc/hermes/audio-router /var/lib/hermes-backup

# Scripts and units from this disk.
for script in hermes-backup.sh hermes-restore.sh hermes-import-compose.sh; do
  install -m 0755 "$guest/$script" "/usr/local/sbin/${script%.sh}"
done
for unit in hermes.service audio-router.service hermes-backup.service hermes-backup.timer hermes-provision.service; do
  install -m 0644 "$guest/$unit" "/etc/systemd/system/$unit"
done
systemctl daemon-reload
systemctl enable hermes-provision.service hermes-backup.timer hermes.service audio-router.service
systemctl start hermes-backup.timer
# Both start only once the import or a restore has put their files in place.
# --no-block: at boot this runs from a unit ordered before them.
systemctl start --no-block audio-router.service hermes.service

echo "$digest" > "$state/applied"
echo "== provisioned $digest"
