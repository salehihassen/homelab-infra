#!/usr/bin/env bash
# Install host storage safeguards on server-1:
#   - /usr/local/bin/infra-storage-guard (copy/build space guard)
#   - /etc/systemd/journald.conf.d/50-storage-limit.conf (1 GiB persistent limit)
#   - /etc/logrotate.d/t3code-boot-service (100 MiB x 5 copytruncate)
#   - /etc/docker/daemon.json (BuildKit GC 10-12 GB + default json-file log limits)
#   - /usr/local/sbin/infra-cache-maintain + weekly timer (runs as --user)
#   - /usr/local/sbin/infra-storage-metrics + 3m timer (OTLP -> Alloy + textfile)
#
# Usage:
#   sudo bash hosts/server-1/storage/install.sh --user NAME [--host-label LABEL] [--force-log-driver] [--dry-run] [--root DIR]
set -Eeuo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")"

user="" host_label="" dry_run=false force_log_driver=false root_dir="" restic_cache="/var/cache/infra-backup" media_dirs=""
while (($#)); do
  case "$1" in
    --user) user="${2:?--user needs a value}"; shift 2 ;;
    --host-label) host_label="${2:?--host-label needs a value}"; shift 2 ;;
    --restic-cache) restic_cache="${2:?--restic-cache needs a value}"; shift 2 ;;
    --media-dirs) media_dirs="${2:?--media-dirs needs a value}"; shift 2 ;;
    --force-log-driver) force_log_driver=true; shift ;;
    --root) root_dir="${2:?--root needs a value}"; shift 2 ;;
    --dry-run) dry_run=true; shift ;;
    *) echo "Unknown argument: $1" >&2; exit 2 ;;
  esac
done
[[ -n "${user}" ]] || { echo "Usage: --user NAME [--host-label LABEL] [--force-log-driver] [--dry-run] [--root DIR]" >&2; exit 2; }
root_dir="${root_dir%/}"
if [[ -z "${root_dir}" ]] && ! "${dry_run}"; then
  [[ ${EUID} -eq 0 ]] || { echo "Run with sudo." >&2; exit 1; }
fi
id -u "${user}" >/dev/null 2>&1 || { echo "No such user: ${user}" >&2; exit 1; }
group="$(id -gn "${user}")"
user_home="$(getent passwd "${user}" | cut -d: -f6)"
[[ -n "${user_home}" ]] || { echo "Cannot resolve home directory for user: ${user}" >&2; exit 1; }
[[ -n "${host_label}" ]] || host_label="$(hostname -s)"
repo_root="$(cd ../../.. && pwd)"
backup_root="${root_dir}/var/backups/infra-storage"

# Merge and validate daemon.json BEFORE modifying any system files.
merge_args=()
"${force_log_driver}" && merge_args+=(--force-log-driver)
merged_daemon="$(python3 ./merge-docker-daemon.py "${merge_args[@]}" "${root_dir}/etc/docker/daemon.json" ./docker-daemon.json)"
if [[ -z "${root_dir}" ]] && command -v dockerd >/dev/null 2>&1; then
  tmp_daemon="$(mktemp)"
  trap 'rm -f "${tmp_daemon}"' EXIT
  printf '%s\n' "${merged_daemon}" > "${tmp_daemon}"
  dockerd --validate --config-file="${tmp_daemon}" >/dev/null
  rm -f "${tmp_daemon}"
  trap - EXIT
fi

backup_existing() {
  local target="$1"
  local rel="${target#"${root_dir}"}"
  rel="${rel#/}"
  local stamp dest i=0
  stamp="$(date +%Y%m%dT%H%M%S)"
  dest="${backup_root}/${rel}.${stamp}"
  while [[ -e "${dest}" ]]; do
    i=$((i + 1))
    dest="${backup_root}/${rel}.${stamp}.${i}"
  done
  install -d -m 0700 "$(dirname "${dest}")"
  cp -p "${target}" "${dest}"
}

install_text() {  # abs_path_under_root mode content
  local target="${root_dir}$1" mode="$2" content="$3"
  if [[ -e "${target}" ]] && [[ "$(cat "${target}")" == "${content}" ]]; then
    echo "unchanged ${target}"; return 1
  fi
  echo "update    ${target}"
  [[ -e "${target}" ]] && { diff -u "${target}" <(printf '%s\n' "${content}") || true; }
  if ! "${dry_run}"; then
    [[ -e "${target}" ]] && backup_existing "${target}"
    install -d -m 0755 "$(dirname "${target}")"
    printf '%s\n' "${content}" > "${target}.new"
    chmod "${mode}" "${target}.new"
    [[ -z "${root_dir}" && ${EUID} -eq 0 ]] && chown root:root "${target}.new"
    mv "${target}.new" "${target}"
  fi
  return 0
}

install_text /usr/local/bin/infra-storage-guard 0755 "$(cat "${repo_root}/scripts/storage-guard.py")" || true
install_text /usr/local/sbin/infra-cache-maintain 0755 "$(cat infra-cache-maintain)" || true
install_text /usr/local/sbin/infra-storage-metrics 0755 "$(cat infra-storage-metrics)" || true

journald_changed=false
install_text /etc/systemd/journald.conf.d/50-storage-limit.conf 0644 "$(cat journald-50-storage-limit.conf)" && journald_changed=true

t3_lr="$(sed -e "s|/home/__USER__|${user_home}|g" -e "s|__USER__|${user}|g" -e "s|__GROUP__|${group}|g" logrotate-t3code.conf.example)"
install_text /etc/logrotate.d/t3code-boot-service 0644 "${t3_lr}" || true

docker_changed=false
install_text /etc/docker/daemon.json 0644 "${merged_daemon}" && docker_changed=true

metrics_env="$(printf 'STORAGE_METRICS_HOME=%s\nSTORAGE_HOST_LABEL=%s\nSTORAGE_RESTIC_CACHE_DIR=%s\nSTORAGE_MEDIA_DIRS=%s\nSTORAGE_OTLP_URL=http://127.0.0.1:4318/v1/metrics' \
  "${user_home}" "${host_label}" "${restic_cache}" "${media_dirs}")"
install_text /etc/infra-storage/metrics.env 0644 "${metrics_env}" || true

units_changed=false
for u in units/*.service units/*.timer; do
  install_text "/etc/systemd/system/$(basename "${u}")" 0644 "$(cat "${u}")" && units_changed=true
done
user_dropin="$(printf '[Service]\nUser=%s\nGroup=%s\nEnvironment=HOME=%s' "${user}" "${group}" "${user_home}")"
install_text /etc/systemd/system/infra-cache-maintain.service.d/10-user.conf 0644 "${user_dropin}" && units_changed=true

if "${dry_run}"; then
  echo "Dry run: nothing changed."
  exit 0
fi

if [[ -n "${root_dir}" ]]; then
  install -d -m 0755 "${root_dir}/var/lib/infra-storage-metrics"
  echo "Installed host storage safeguards into ${root_dir} (skipped systemctl)."
  exit 0
fi

install -d -m 0755 /var/lib/infra-storage-metrics
if "${journald_changed}"; then
  systemctl restart systemd-journald
  journalctl --rotate || true
  journalctl --vacuum-size=1G || true
fi
if "${docker_changed}"; then
  echo "NOTE: /etc/docker/daemon.json updated. Docker does not hot-reload builder.gc or default log-driver/log-opts on SIGHUP; run 'sudo systemctl restart docker' during a maintenance window to activate them."
fi
"${units_changed}" && systemctl daemon-reload
systemctl enable --now infra-cache-maintain.timer infra-storage-metrics.timer
systemctl start infra-storage-metrics.service || echo "warning: initial storage-metrics run failed" >&2
echo "Installed host storage safeguards."
