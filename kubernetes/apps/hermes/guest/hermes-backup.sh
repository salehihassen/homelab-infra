#!/usr/bin/env bash
# Back up Hermes's data to B2 with restic (hermes-backup.timer, every 12
# hours). SQLite databases are copied with SQLite's online backup first, so a
# snapshot holds consistent databases while Hermes keeps running. Installed
# code, caches, logs and Docker's images are left out: provision.sh and
# Hermes recreate them.
#
# The repository, its password and the B2 key come from the hermes-backup
# Secret, mounted read-only at /root/hermes-backup (root only).
set -euo pipefail

secrets=/root/hermes-backup
work=/var/lib/hermes-backup
stage=$work/sqlite
home=/home/hermes
# Paths under $home that are never backed up: caches, logs, Docker's data,
# and what provision.sh reinstalls (Hermes's checkout, runtimes and venvs).
skip=(
  .cache .npm .local/share/docker .local/share/containers
  .hermes/hermes-agent .hermes/tools .hermes/installs
  .hermes/cache .hermes/audio_cache .hermes/image_cache
  .hermes/logs .hermes/runtime .hermes/bot-desktop
)

mountpoint -q "$secrets" || mount "$secrets"
export RESTIC_REPOSITORY RESTIC_PASSWORD_FILE=$secrets/restic-password
RESTIC_REPOSITORY="$(cat "$secrets/restic-repository")"
AWS_ACCESS_KEY_ID="$(cat "$secrets/aws-access-key-id")"
AWS_SECRET_ACCESS_KEY="$(cat "$secrets/aws-secret-access-key")"
export AWS_ACCESS_KEY_ID AWS_SECRET_ACCESS_KEY
export RESTIC_CACHE_DIR=$work/cache

restic cat config >/dev/null 2>&1 || restic init

# Consistent copies of every SQLite database, at their own paths under $stage,
# through Python's sqlite3 backup API: paths are arguments, never parsed as
# commands, since the hermes user controls the names under $home.
install -d -m 0700 "$work"
rm -rf "$stage"
mkdir -p "$stage"
trap 'rm -rf "$stage"' EXIT
prune_args=()
for dir in "${skip[@]}"; do prune_args+=(-path "$home/$dir" -prune -o); done
while IFS= read -r -d '' db; do
  [ "$(head -c 15 "$db" 2>/dev/null)" = "SQLite format 3" ] || continue
  mkdir -p "$stage$(dirname "$db")"
  python3 -I -c '
import sqlite3, sys
src = sqlite3.connect(sys.argv[1], timeout=30)
dst = sqlite3.connect(sys.argv[2])
with dst:
    src.backup(dst)
dst.close()
src.close()
' "$db" "$stage$db"
done < <(find "$home" "${prune_args[@]}" -type f \( -name '*.db' -o -name '*.sqlite' -o -name '*.sqlite3' -o -name '*.db3' \) -print0)

excludes=(--exclude-caches --exclude '*.sock' --exclude '*.pid'
  --exclude '*-wal' --exclude '*-shm' --exclude '*-journal')
for dir in "${skip[@]}"; do excludes+=(--exclude "$home/$dir"); done
# The live databases are replaced by their copies in $stage.
while IFS= read -r -d '' copy; do excludes+=(--exclude "${copy#"$stage"}"); done \
  < <(find "$stage" -type f -print0)

# Exit code 3: the snapshot was saved but some files vanished while it was
# read (a running Hermes rotates files); that is still a good snapshot.
status=0
restic backup --host hermes --tag hermes "${excludes[@]}" \
  "$home" /etc/hermes /opt/audio-router/router.py "$stage" || status=$?
[ "$status" = 0 ] || [ "$status" = 3 ] || exit "$status"

# 12-hourly snapshots for a week, then daily, weekly and monthly ones.
# Pruning (which rewrites packs on B2) runs once a week, on Sunday morning.
forget_args=(--host hermes --tag hermes --keep-last 7 --keep-daily 7 --keep-weekly 2 --keep-monthly 1)
if [ "$(date +%u)" = 7 ] && [ "$(date +%H)" -lt 12 ]; then
  restic forget "${forget_args[@]}" --prune
  restic check --read-data-subset=5%
else
  restic forget "${forget_args[@]}"
fi

date -Is > "$work/last-success"
