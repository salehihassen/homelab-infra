#!/usr/bin/env bash
# One-time move of Hermes from server-1's Compose project into this VM.
#
#   hermes-import-compose BUNDLE.tar.gz POLICY_PROXY_DOMAIN [--force]
#
# BUNDLE is made on server-1 with the Compose project stopped
# (docs/kubernetes/hermes.md, "Moving from Compose"). It holds:
#   data/                          Hermes's data directory (/opt/data in the container)
#   secrets/hermes.env             Hermes's environment (keys, dashboard sign-in)
#   secrets/router_key, secrets/deepinfra_api_key
#   audio-router/router.py         audio-router's code
#   audio-router/audio-router.env  its Compose environment, one KEY='value' per line
#
# It then points Hermes's config at this VM's neighbours: the AI policy proxy
# through its HTTPS hostname instead of the Compose network, audio-router on
# loopback, and the cluster's Envoy proxies as the trusted reverse proxy.
set -euo pipefail

bundle=${1:?usage: hermes-import-compose BUNDLE.tar.gz POLICY_PROXY_DOMAIN [--force]}
policy_domain=${2:?usage: hermes-import-compose BUNDLE.tar.gz POLICY_PROXY_DOMAIN [--force]}
hermes_home=/home/hermes/.hermes

# /etc/hermes/hermes.env marks an imported or restored VM (the installer may
# write a default config.yaml on its own).
if [ -f /etc/hermes/hermes.env ] && [ "${3:-}" != --force ]; then
  echo "this VM already has Hermes's data; pass --force to overwrite it" >&2
  exit 1
fi
systemctl stop hermes.service audio-router.service

work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT
tar -xzf "$bundle" -C "$work"

rsync -a "$work/data/" "$hermes_home/"
# The container's gateway leaves these behind; the new gateway makes its own.
rm -f "$hermes_home/gateway.pid" "$hermes_home/gateway.sock"
chown -R hermes:hermes "$hermes_home"

install -d -m 0700 /etc/hermes /etc/hermes/audio-router
# hermes.service sets these for the VM, and an EnvironmentFile would
# override them.
grep -vE '^(HOME|HERMES_HOME|PATH|XDG_RUNTIME_DIR|DOCKER_HOST|HERMES_UID|HERMES_GID)=' \
  "$work/secrets/hermes.env" > /etc/hermes/hermes.env
chmod 0600 /etc/hermes/hermes.env
install -m 0600 "$work/secrets/router_key" /etc/hermes/audio-router/router_key
install -m 0600 "$work/secrets/deepinfra_api_key" /etc/hermes/audio-router/deepinfra_api_key
install -m 0644 "$work/audio-router/router.py" /opt/audio-router/router.py
# Key files move from Compose secrets to systemd credentials; the unit sets
# HOST and PORT itself.
sed -e 's#/run/secrets/#/run/credentials/audio-router.service/#' \
    -e '/^HOST=/d' -e '/^PORT=/d' \
    "$work/audio-router/audio-router.env" > /etc/hermes/audio-router.env
chmod 0600 /etc/hermes/audio-router.env

# Compose names -> this VM's routes. Comments and everything else stay as they are.
while IFS= read -r -d '' config; do
  sed -i \
    -e "s#http://ai-policy-proxy:18443/v1#https://${policy_domain}/v1#g" \
    -e 's#http://audio-router:8000/v1#http://127.0.0.1:8000/v1#g' \
    -e 's#^\(\s*\)- 172\.23\.0\.1$#\1- 10.0.2.1\n\1- 10.42.0.0/16#' \
    "$config"
done < <(find "$hermes_home" -path "$hermes_home/hermes-agent" -prune -o -name config.yaml -type f -print0)

systemctl start audio-router.service hermes.service
systemctl --no-pager --lines=5 status hermes.service || true
echo "Imported. Check the web app, then run hermes-backup once."
