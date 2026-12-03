#!/usr/bin/env bash
# Space-guarded build entry point for Career Ops (enforces >=50 GiB reserve on
# Docker's root filesystem before allocating image/BuildKit layers).
set -Eeuo pipefail
repo_root="$(cd "$(dirname "${BASH_SOURCE[0]}")/../../.." && pwd)"
guard="${repo_root}/scripts/storage-guard.py"
estimate_gib="${CAREER_OPS_BUILD_ESTIMATE_GIB:-15}"
reserve_gib="${STORAGE_RESERVE_GIB:-50}"

cd "${repo_root}/hosts/server-1"
exec python3 "${guard}" build \
  --docker-root "${DOCKER_ROOT:-/var/lib/docker}" \
  --estimate-gib "${estimate_gib}" \
  --reserve-gib "${reserve_gib}" \
  -- docker compose build "$@" career-ops
