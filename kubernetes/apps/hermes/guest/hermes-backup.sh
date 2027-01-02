#!/usr/bin/env bash
# Back up Hermes's data to B2 with restic (hermes-backup.timer, every 12
# hours). SQLite databases are copied with SQLite's online backup first, so a
# snapshot holds consistent databases while Hermes keeps running. What
# provision.sh or Hermes recreates is left out: Hermes's checkout, runtimes
# and venvs, caches, logs, Bot Desktop runtime files and Docker's data.
#
# The repository, its password and the B2 key come from the hermes-backup
# Secret, mounted read-only at /root/hermes-backup (root only).
set -euo pipefail

secrets=/root/hermes-backup
work=/var/lib/hermes-backup
# Written by the hermes user, so it sits outside $work (root only).
stage=/var/lib/hermes-backup-sqlite
user=hermes
home=/home/$user
hermes_root=$home/.hermes

mountpoint -q "$secrets" || mount "$secrets"
export RESTIC_REPOSITORY RESTIC_PASSWORD_FILE=$secrets/restic-password
RESTIC_REPOSITORY="$(cat "$secrets/restic-repository")"
AWS_ACCESS_KEY_ID="$(cat "$secrets/aws-access-key-id")"
AWS_SECRET_ACCESS_KEY="$(cat "$secrets/aws-secret-access-key")"
export AWS_ACCESS_KEY_ID AWS_SECRET_ACCESS_KEY
export RESTIC_CACHE_DIR=$work/cache
install -d -m 0700 "$work"

restic cat config >/dev/null 2>&1 || restic init

# What is never backed up, as restic patterns (a leading ! keeps a path an
# earlier pattern dropped). Mirrors Hermes's own backup (hermes_cli/backup.py)
# for the Hermes root and every named profile.
excludes_file="$work/excludes"
{
  for path in .cache .npm .local/share/docker .local/share/containers; do
    echo "$home/$path"
  done
  for path in hermes-agent tools installs; do echo "$hermes_root/$path"; done
  for root in "$hermes_root" "$hermes_root/profiles/*"; do
    for path in audio_cache image_cache logs runtime bot-desktop backups checkpoints; do
      echo "$root/$path"
    done
    # cache/ mixes regenerable state with media sent to or from the user and
    # the citations ledger, which nothing can rebuild.
    echo "$root/cache/*"
    for kept in images audio videos documents screenshots citations generated; do
      echo "!$root/cache/$kept"
    done
  done
  # Browser profiles hold saved logins and databases Chromium keeps locked.
  for name in browser-profile browser-profiles browser_profiles node_modules __pycache__; do
    echo "**/$name"
  done
  printf '%s\n' '*.sock' '*.pid' '*-wal' '*-shm' '*-journal'
} > "$excludes_file"

# Consistent copies of every SQLite database, at their own paths under
# $stage. They run as the hermes user, who owns the files, so root never
# opens a path that user controls. Each source opens read-write without
# create: reading a WAL database can need its -shm file, and a database that
# vanished is skipped rather than recreated. A database that can't be copied
# is reported and then backed up as it is.
rm -rf "$stage"
install -d -o "$user" -g "$user" -m 0700 "$stage"
trap 'rm -rf "$stage"' EXIT
timeout 30m runuser -u "$user" -- python3 -I - "$home" "$stage" "$(cat "$excludes_file")" <<'EOF'
import fnmatch, os, sqlite3, sys, urllib.parse

home, stage, excludes = sys.argv[1:4]
patterns = [p for p in excludes.split("\n") if p and not p.startswith("!")]
dir_patterns = [p.replace("**/", "*/") for p in patterns]

def skipped(path):
    return any(fnmatch.fnmatchcase(path, p) for p in dir_patterns)

failed = 0
for top, dirs, files in os.walk(home):
    dirs[:] = [d for d in dirs if not skipped(os.path.join(top, d))]
    for name in files:
        if not name.endswith((".db", ".sqlite", ".sqlite3", ".db3")):
            continue
        src_path = os.path.join(top, name)
        try:
            with open(src_path, "rb") as f:
                if f.read(15) != b"SQLite format 3":
                    continue
            dst_path = stage + src_path
            os.makedirs(os.path.dirname(dst_path), exist_ok=True)
            # VACUUM INTO writes a consistent copy and, unlike the backup
            # API (which retries a locked database forever), gives up after
            # the 30 s busy timeout.
            src = sqlite3.connect(f"file:{urllib.parse.quote(src_path)}?mode=rw", uri=True, timeout=30)
            try:
                src.execute("VACUUM INTO ?", (dst_path,))
            finally:
                src.close()
        except (OSError, sqlite3.Error) as exc:
            failed += 1
            print(f"warning: {src_path} not copied ({exc}); backing up the file as it is", file=sys.stderr)
            try:
                os.remove(stage + src_path)
            except OSError:
                pass
print(f"copied SQLite databases; {failed} failed", file=sys.stderr)
EOF
chown -R root:root "$stage"
chmod -R go-rwx "$stage"

# The live databases are replaced by their copies in $stage.
excludes=(--exclude-caches --exclude-file "$excludes_file")
while IFS= read -r -d '' copy; do excludes+=(--exclude "${copy#"$stage"}"); done \
  < <(find "$stage" -type f -print0)

# Exit code 3: the snapshot was saved but some files vanished while it was
# read (a running Hermes rotates files); that is still a good snapshot.
status=0
restic backup --host hermes --tag hermes "${excludes[@]}" \
  "$home" /etc/hermes /opt/audio-router/router.py "$stage" || status=$?
[ "$status" = 0 ] || [ "$status" = 3 ] || exit "$status"

# The last 7 snapshots (3.5 days at two a day), then daily, weekly and
# monthly ones. Pruning (which rewrites packs on B2) runs once a week, on
# Sunday morning.
forget_args=(--host hermes --tag hermes --keep-last 7 --keep-daily 7 --keep-weekly 2 --keep-monthly 1)
if [ "$(date +%u)" = 7 ] && [ "$(date +%H)" -lt 12 ]; then
  restic forget "${forget_args[@]}" --prune
  restic check --read-data-subset=5%
else
  restic forget "${forget_args[@]}"
fi

date -Is > "$work/last-success"
