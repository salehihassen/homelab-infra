#!/usr/bin/env bash
# Restore Hermes's data from a restic snapshot made by hermes-backup.
#
#   hermes-restore [SNAPSHOT]     # default: latest
#
# Meant for a freshly provisioned VM (after losing the old one or its node).
# On a VM that already has data it overwrites what the snapshot holds and
# leaves newer files in place. Stops Hermes and audio-router while it runs.
set -euo pipefail

snapshot=${1:-latest}
secrets=/root/hermes-backup
work=/var/lib/hermes-backup
target=/var/lib/hermes-restore
stage=/var/lib/hermes-backup-sqlite
user=hermes

mountpoint -q "$secrets" || mount "$secrets"
export RESTIC_REPOSITORY RESTIC_PASSWORD_FILE=$secrets/restic-password
RESTIC_REPOSITORY="$(cat "$secrets/restic-repository")"
AWS_ACCESS_KEY_ID="$(cat "$secrets/aws-access-key-id")"
AWS_SECRET_ACCESS_KEY="$(cat "$secrets/aws-secret-access-key")"
export AWS_ACCESS_KEY_ID AWS_SECRET_ACCESS_KEY
export RESTIC_CACHE_DIR=$work/cache

restic snapshots --host hermes --tag hermes --latest 3
systemctl stop hermes.service audio-router.service

rm -rf "$target"
install -d -m 0700 "$target"
trap 'rm -rf "$target"' EXIT
restic restore "$snapshot" --host hermes --tag hermes --target "$target"

# Files first, then each database's consistent copy over the file, without
# the old one's WAL.
rsync -a "$target/home/hermes/" /home/hermes/
rsync -a "$target/etc/hermes/" /etc/hermes/
install -d /opt/audio-router
install -m 0644 "$target/opt/audio-router/router.py" /opt/audio-router/router.py
# Each copy is written by the hermes user, so a symlink under its home can't
# turn this into a root write elsewhere.
if [ -d "$target$stage" ]; then
  while IFS= read -r -d '' copy; do
    db=${copy#"$target$stage"}
    case "$db" in
      /home/hermes/*/../*|/home/hermes/../*) echo "skipping $db" >&2; continue ;;
      /home/hermes/*) ;;
      *) echo "skipping $db" >&2; continue ;;
    esac
    runuser -u "$user" -- sh -c 'umask 077; mkdir -p "$(dirname "$1")" &&
      rm -f "$1-wal" "$1-shm" "$1-journal" && cat > "$1.restoring" && mv -f "$1.restoring" "$1"' \
      sh "$db" < "$copy"
  done < <(find "$target$stage" -type f -print0)
fi
# Runtime state from the old VM (PIDs, locks, the gateway's boot state),
# which Hermes's own import also drops.
for root in /home/hermes/.hermes /home/hermes/.hermes/profiles/*; do
  [ -d "$root" ] || continue
  rm -f "$root"/gateway.pid "$root"/gateway.sock "$root"/gateway.lock \
    "$root"/gateway_state.json "$root"/processes.json "$root"/cron.pid
done

# restic restores owners, so only Hermes's own tree is reset; rootless
# Docker's data keeps its subordinate IDs.
chown -R hermes:hermes /home/hermes/.hermes
chown -R root:root /etc/hermes
chmod -R go-rwx /etc/hermes

systemctl start audio-router.service hermes.service
systemctl --no-pager --lines=5 status hermes.service || true
echo "Restored $snapshot. Check the web app, then run hermes-backup once."
