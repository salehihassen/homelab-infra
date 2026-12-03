#!/usr/bin/env bash
# Copy this machine's agent session histories (Claude Code, Codex, pi) to the
# archive on the collector host, where the nightly backup picks them up. They
# are the canonical record behind Langfuse traces. Append-only: files deleted
# here are kept in the archive (no --delete).
#
#   bash agent-archive-sync.sh --target <user>@<collector> --host-label <name>
#   bash agent-archive-sync.sh ... --install-timer   # also sync hourly (systemd --user)
#
# Destination: <target>:/opt/agent-archive/<host-label>/{claude,codex,pi}/.
# Needs rsync on both ends and SSH access to the target.
set -euo pipefail

target="" host_label="" install_timer=0
while (($#)); do
  case "$1" in
    --target) target="$2"; shift 2 ;;
    --host-label) host_label="$2"; shift 2 ;;
    --install-timer) install_timer=1; shift ;;
    *) echo "Unknown argument: $1" >&2; exit 2 ;;
  esac
done
[[ -n "$target" && "$host_label" =~ ^[A-Za-z0-9._-]+$ ]] || {
  echo "Usage: $0 --target <user>@<collector> --host-label <name> [--install-timer]" >&2; exit 2; }

archive="/opt/agent-archive/$host_label"
reserve_gib="${ARCHIVE_SYNC_RESERVE_GIB:-50}"
[[ "$reserve_gib" =~ ^[0-9]+$ ]] || {
  echo "agent-archive-sync: ARCHIVE_SYNC_RESERVE_GIB must be a non-negative integer, got '$reserve_gib'" >&2; exit 2; }

if ((install_timer)); then
  unit_dir="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
  script_path="$(readlink -f "${BASH_SOURCE[0]}")"
  mkdir -p "$unit_dir"
  cat > "$unit_dir/agent-archive-sync.service" <<EOF
[Unit]
Description=Copy agent session histories to the homelab archive

[Service]
Type=oneshot
ExecStart=/usr/bin/env bash $script_path --target $target --host-label $host_label
EOF
  cat > "$unit_dir/agent-archive-sync.timer" <<'EOF'
[Unit]
Description=Hourly agent session archive sync

[Timer]
OnCalendar=hourly
RandomizedDelaySec=10m
Persistent=true

[Install]
WantedBy=timers.target
EOF
  systemctl --user daemon-reload
  systemctl --user enable --now agent-archive-sync.timer
  echo "Installed agent-archive-sync.timer; it runs while you are logged in"
  echo "(or always, after: sudo loginctl enable-linger $USER)."
fi

declare -A sources=(
  [claude]="${CLAUDE_CONFIG_DIR:-$HOME/.claude}/projects"
  [codex]="${CODEX_HOME:-$HOME/.codex}/sessions"
  [pi]="${PI_CODING_AGENT_DIR:-$HOME/.pi/agent}/sessions"
)

# Preflight space guard on the destination host using incremental transfer size
# (rsync dry-run stats, single-FS -x). Fails closed if destination free space
# cannot be determined.
has_sources=0
transfer_kb=0
for agent in claude codex pi; do
  source_dir="${sources[$agent]}"
  [[ -d "$source_dir" ]] || continue
  has_sources=1
  stats_out="$(rsync -axn --stats --mkpath --chmod=Du=rwx,Dgo=,Fu=rw,Fgo= \
    "$source_dir/" "$target:$archive/$agent/" 2>/dev/null || true)"
  xfer_bytes="$(printf '%s\n' "$stats_out" | awk -F: '/Total transferred file size:/ {gsub(/[^0-9]/, "", $2); print $2; exit}')"
  if [[ "$xfer_bytes" =~ ^[0-9]+$ ]]; then
    transfer_kb=$((transfer_kb + (xfer_bytes + 1023) / 1024))
  else
    kb="$(du -skx "$source_dir" 2>/dev/null | awk '{print $1}')"
    transfer_kb=$((transfer_kb + ${kb:-0}))
  fi
done

if ((has_sources)); then
  remote_avail_kb="$(ssh -o BatchMode=yes "$target" "df -Pk /opt/agent-archive 2>/dev/null || df -Pk /" | awk 'NR==2 {print $4}')"
  if [[ ! "$remote_avail_kb" =~ ^[0-9]+$ ]]; then
    echo "agent-archive-sync: REFUSED — could not determine free space on destination $target." >&2
    exit 1
  fi
  need_kb=$((transfer_kb + reserve_gib * 1024 * 1024))
  if ((remote_avail_kb < need_kb)); then
    echo "agent-archive-sync: REFUSED — destination $target has $((remote_avail_kb / 1024 / 1024)) GiB free, below pending transfer ($((transfer_kb / 1024)) MiB) + ${reserve_gib} GiB reserve." >&2
    exit 1
  fi
fi

synced=0
for agent in claude codex pi; do
  source_dir="${sources[$agent]}"
  [[ -d "$source_dir" ]] || continue
  rsync -ax --mkpath --chmod=Du=rwx,Dgo=,Fu=rw,Fgo= \
    "$source_dir/" "$target:$archive/$agent/"
  echo "synced $source_dir -> $target:$archive/$agent/"
  synced=1
done
((synced)) || echo "No agent session directories found." >&2
