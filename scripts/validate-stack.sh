#!/usr/bin/env bash
set -euo pipefail

cd "$(dirname "${BASH_SOURCE[0]}")/.."
repo_root="$PWD"
host_dir="$repo_root/hosts/${INFRA_HOST:-server-1}"

# Match CI without requiring a system-wide version change. Older Compose
# versions can read private env files even with --no-env-resolution.
compose_version="$(docker compose version --short 2>/dev/null || true)"
if [[ "${compose_version#v}" != "5.5.1" ]]; then
  exec bash "$repo_root/scripts/with-validation-compose.sh" bash "$repo_root/scripts/validate-stack.sh" "$@"
fi

if [[ "${INFRA_HOST:-server-1}" == server-2 ]]; then
  exec bash "$repo_root/scripts/validate-server-2.sh" "$@"
fi

# The host project with example settings only. `--env-file` replaces the host's
# .env symlink; each include selects its stack-local examples.
host_compose() {
  HOST_LABEL=docker-host STACK_ENV_FILE=.env.example \
    STACK_ROUTING_ENV_FILE=routing.env.example docker compose \
    --env-file "$host_dir/.env.example" \
    --project-directory "$host_dir" --file "$host_dir/compose.yaml" "$@"
}

service_image() {
  host_compose config --no-env-resolution --format json | python3 -c \
    'import json, sys; print(json.load(sys.stdin)["services"][sys.argv[1]]["image"])' "$1"
}

validate_compose() {
  host_compose --profile '*' config --quiet --no-env-resolution
  python3 scripts/check-stacks.py
  host_compose config --no-env-resolution --format json | python3 scripts/check-networks.py
  host_compose --profile '*' config --no-env-resolution --format json | python3 scripts/check-media.py
  if [[ -d "$host_dir/media-extract/scripts" ]]; then
    while IFS= read -r -d '' script; do
      sh -n "$script"
    done < <(find "$host_dir/media-extract/scripts" -type f -name '*.sh' -print0)
  fi
  python3 -m unittest discover -s scripts/tests
  if [[ -f "$repo_root/hosts/server-2/compose.yaml" ]]; then
    INFRA_HOST=server-2 bash "$repo_root/scripts/validate-stack.sh" compose
  fi
}

build_caddy() {
  docker build --tag services-caddy-ci --file "$host_dir/caddy/Dockerfile" "$host_dir/caddy"
}

validate_caddy() (
  ci_secrets="$(mktemp -d)"
  trap 'rm -rf "$ci_secrets"' EXIT
  printf '%s\n' 'ci-placeholder' > "$ci_secrets/porkbun_api_key"
  printf '%s\n' 'ci-placeholder' > "$ci_secrets/porkbun_api_secret_key"
  # Exercise a real low-port listener with Caddy's production security settings.
  # Docker's isolated networks normally allow unprivileged low ports, unlike
  # the host network; enforce the host's 1024 threshold for this regression.
  cat > "$ci_secrets/bind-probe.json" <<'JSON'
{"admin":{"disabled":true},"apps":{"http":{"servers":{"probe":{"listen":["127.0.0.1:443"],"automatic_https":{"disable":true},"routes":[{"handle":[{"handler":"static_response","body":"bind-probe"}]}]}}}}}
JSON
  docker run --rm --network none --read-only --user 1000:1000 \
    --cap-drop ALL --cap-add NET_BIND_SERVICE \
    --security-opt no-new-privileges:true \
    --sysctl net.ipv4.ip_unprivileged_port_start=1024 --tmpfs /tmp \
    --mount "type=bind,src=$ci_secrets/bind-probe.json,dst=/etc/caddy/bind-probe.json,readonly" \
    --entrypoint /usr/local/libexec/caddy/sh services-caddy-ci -ec '
      caddy run --config /etc/caddy/bind-probe.json &
      caddy_pid=$!
      trap '\''kill "$caddy_pid" 2>/dev/null || true; wait "$caddy_pid" || true'\'' EXIT
      # Cold starts on a busy host can exceed one second; keep the real
      # non-root bind assertion, with a bounded ten-second startup budget.
      for attempt in $(seq 1 100); do
        if [ "$(wget -q -O - http://127.0.0.1:443/ 2>/dev/null)" = bind-probe ]; then
          echo "Non-root Caddy low-port listener verified."
          exit 0
        fi
        kill -0 "$caddy_pid" || exit 1
        sleep 0.1
      done
      exit 1
    '
  # Resolve only Caddy using tracked examples, including dotenv interpolation.
  STACK_ROUTING_ENV_FILE=routing.env.example python3 - "$host_dir" "$ci_secrets/caddy.env" <<'PY'
import json
from pathlib import Path
import subprocess
import sys

import yaml

host_dir = Path(sys.argv[1])
doc = yaml.safe_load((host_dir / "caddy/compose.yaml").read_text())
doc["services"]["caddy"].pop("depends_on", None)
result = subprocess.run(
    ["docker", "compose", "--project-directory", str(host_dir / "caddy"),
     "--env-file", str(host_dir / ".env.example"),
     "--env-file", str(host_dir / "caddy/.env.example"), "--file", "-",
     "config", "--format", "json"],
    input=yaml.safe_dump(doc), text=True, capture_output=True, check=True,
)
environment = json.loads(result.stdout)["services"]["caddy"]["environment"]
assert all("\n" not in value for value in environment.values())
Path(sys.argv[2]).write_text("".join(f"{key}={value}\n" for key, value in environment.items()))
PY
  # The real basic_auth hash lives in observability/routing.env; use a throwaway.
  ci_password_hash="$(docker run --rm --network none --read-only --entrypoint caddy \
    services-caddy-ci hash-password --plaintext ci-placeholder | base64 -w0)"
  # OTLP writer accounts are untracked files on the host; use a throwaway one.
  mkdir "$ci_secrets/otel-writers"
  printf 'ci-writer %s\n' "$(printf '%s' "$ci_password_hash" | base64 -d)" \
    > "$ci_secrets/otel-writers/ci.caddy"
  ci_routing_overrides=()
  ci_caddy() {
    docker run --rm --network none --read-only \
      --tmpfs /tmp:rw,noexec,nosuid,size=16m \
      --env-file "$ci_secrets/caddy.env" \
      --env ACME_CA=https://acme-staging-v02.api.letsencrypt.org/directory \
      --env "CADDY_BIND_ADDRESSES=100.64.0.10 [fd7a:115c:a1e0::10]" \
      --env "LOKI_WRITER_PASSWORD_HASH=$ci_password_hash" \
      --env "OBSERVABILITY_READ_PASSWORD_HASH=$ci_password_hash" \
      "${ci_routing_overrides[@]}" \
      --mount "type=bind,src=$host_dir/caddy/Caddyfile,dst=/etc/caddy/Caddyfile,readonly" \
      --mount "type=bind,src=$host_dir/caddy/render-sites.sh,dst=/etc/caddy/render-sites.sh,readonly" \
      --mount "type=bind,src=$host_dir,dst=/etc/caddy/stacks,readonly" \
      --mount "type=bind,src=$ci_secrets/otel-writers,dst=/etc/caddy/otel-writers,readonly" \
      --mount "type=bind,src=$ci_secrets/porkbun_api_key,dst=/run/secrets/porkbun_api_key,readonly" \
      --mount "type=bind,src=$ci_secrets/porkbun_api_secret_key,dst=/run/secrets/porkbun_api_secret_key,readonly" \
      --entrypoint /bin/sh services-caddy-ci /etc/caddy/render-sites.sh \
      caddy "$@" --config /etc/caddy/Caddyfile
  }
  ci_caddy validate
  ci_caddy adapt | python3 scripts/check-routing.py
  ci_routing_overrides=(--env OBSERVABILITY_READ_DOMAIN= --env OBSERVABILITY_READ_PASSWORD_HASH=)
  ci_caddy validate
  ci_caddy adapt | python3 scripts/check-routing.py --absent-domain OBSERVABILITY_READ_DOMAIN
  # Missing app routing variables must omit that site while keeping ingress valid.
  # Caddy and the host identity route must also validate without AI gateway routes.
  ci_routing_overrides=(--env CPA_DOMAIN=)
  ci_caddy validate
  ci_caddy adapt | python3 scripts/check-routing.py --absent-domain CPA_DOMAIN
  # Career Ops is optional and must not break ingress when its routing is absent.
  ci_routing_overrides=(--env CAREER_OPS_DOMAIN=)
  ci_caddy validate
  ci_caddy adapt | python3 scripts/check-routing.py --absent-domain CAREER_OPS_DOMAIN
  ci_routing_overrides=(--env EMAIL_LINK_HELPER_DOMAIN=)
  ci_caddy validate
  ci_caddy adapt | python3 scripts/check-routing.py --absent-domain EMAIL_LINK_HELPER_DOMAIN
  # A partial media routing file must not break ingress for other stacks.
  ci_routing_overrides=(--env MEDIA_JELLYFIN_DOMAIN=)
  ci_caddy validate
  ci_caddy adapt | python3 scripts/check-routing.py --absent-domain MEDIA_JELLYFIN_DOMAIN
)

validate_alloy() {
  docker run --rm --network none --read-only \
    --mount "type=bind,src=$host_dir/observability/alloy-config.alloy,dst=/etc/alloy/config.alloy,readonly" \
    "$(service_image alloy)" fmt --test /etc/alloy/config.alloy
  docker run --rm --network none --read-only \
    --env HOST_LABEL=docker-host \
    --env CLUSTER_LOKI_URL=https://loki.private.example \
    --env CLUSTER_METRICS_URL=https://metrics.private.example \
    --env CLUSTER_GRAFANA_URL=https://grafana.private.example \
    --mount "type=bind,src=$host_dir/observability/alloy-config.alloy,dst=/etc/alloy/config.alloy,readonly" \
    "$(service_image alloy)" validate --stability.level=public-preview /etc/alloy/config.alloy
  local -a collector=(docker run --rm --network none --read-only
    --mount "type=bind,src=$repo_root/kubernetes/infrastructure/log-collector/config.alloy,dst=/etc/alloy/config.alloy,readonly"
    "$(service_image alloy)")
  "${collector[@]}" fmt --test /etc/alloy/config.alloy
  "${collector[@]}" validate /etc/alloy/config.alloy
  python3 scripts/test-harness-normalization.py --image "$(service_image alloy)"
}

validate_prometheus() {
  local prometheus_image
  prometheus_image="$(service_image prometheus)"
  local -a prometheus_mounts=(
    --mount "type=bind,src=$host_dir/observability/prometheus.yml,dst=/etc/prometheus/prometheus.yml,readonly"
    --mount "type=bind,src=$host_dir/observability/prometheus-rules.yml,dst=/etc/prometheus/prometheus-rules.yml,readonly"
    --mount "type=bind,src=$host_dir/observability/prometheus-rules.test.yml,dst=/etc/prometheus/prometheus-rules.test.yml,readonly"
  )
  docker run --rm --network none --read-only \
    "${prometheus_mounts[@]}" \
    --entrypoint promtool "$prometheus_image" check config /etc/prometheus/prometheus.yml
  docker run --rm --network none --read-only \
    "${prometheus_mounts[@]}" \
    --tmpfs /tmp:rw,noexec,nosuid,size=64m \
    --workdir /etc/prometheus --entrypoint promtool "$prometheus_image" \
    test rules prometheus-rules.test.yml
  # The private-home cluster's Prometheus, with the same image.
  local cluster_mount="type=bind,src=$repo_root/kubernetes/apps/prometheus,dst=/etc/prometheus,readonly"
  docker run --rm --network none --read-only --mount "$cluster_mount" \
    --entrypoint promtool "$prometheus_image" check config /etc/prometheus/prometheus.yml
  docker run --rm --network none --read-only --mount "$cluster_mount" \
    --tmpfs /tmp:rw,noexec,nosuid,size=64m \
    --workdir /etc/prometheus --entrypoint promtool "$prometheus_image" \
    test rules prometheus-rules.test.yml
}

validate_loki() {
  docker run --rm --network none --read-only \
    --mount "type=bind,src=$host_dir/observability/loki-config.yaml,dst=/etc/loki/config.yaml,readonly" \
    "$(service_image loki)" -verify-config=true -config.file=/etc/loki/config.yaml
}

validate_private() {
  bash scripts/check-private.sh
}

case "${1:-all}" in
  compose) validate_compose ;;
  caddy-build) build_caddy ;;
  caddy) validate_caddy ;;
  alloy) validate_alloy ;;
  prometheus) validate_prometheus ;;
  loki) validate_loki ;;
  private) validate_private ;;
  all)
    validate_compose
    build_caddy
    validate_caddy
    validate_alloy
    validate_prometheus
    validate_loki
    validate_private
    bash scripts/validate-kubernetes.sh
    ;;
  *) echo "Usage: bash scripts/validate-stack.sh [all|compose|caddy-build|caddy|alloy|prometheus|loki|private]" >&2; exit 2 ;;
esac
