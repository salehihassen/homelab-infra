#!/usr/bin/env bash
# Builds and checks the cluster Caddy image for .github/workflows/caddy-image.yml.
# Exports IMAGE and TAG to later steps.
set -euo pipefail
version="$(sed -n 's/^RUN xcaddy build \(v[0-9.]*\).*/\1/p' hosts/server-1/caddy/Dockerfile)"
image="ghcr.io/${GITHUB_REPOSITORY_OWNER,,}/caddy-porkbun"
tag="${version#v}-${GITHUB_SHA::12}"
echo "IMAGE=$image" >> "$GITHUB_ENV"
echo "TAG=$tag" >> "$GITHUB_ENV"
# One plain image manifest, without the provenance attestation that recent
# Docker adds by default.
docker build --pull --provenance=false --sbom=false --target cluster --tag "$image:$tag" \
  --label "org.opencontainers.image.source=https://github.com/$GITHUB_REPOSITORY" \
  --label "org.opencontainers.image.revision=$GITHUB_SHA" \
  --file hosts/server-1/caddy/Dockerfile hosts/server-1/caddy
docker run --rm --network none "$image:$tag" caddy list-modules | grep -qx 'dns.providers.porkbun'
test -z "$(docker run --rm --network none --entrypoint getcap "$image:$tag" /usr/bin/caddy)"
