# speakable

Markdown-to-speech-text converter (`SPEAK_DOMAIN`). Stateless. The image is
published to GHCR by the source repository's CI (`latest` and `sha-<commit>`)
and set as `SPEAKABLE_IMAGE` in `.env`.

- **Requires:** ai-gateway (client key in `/opt/speakable/secrets`).
- Caddy caps request bodies at 256 KB; keep that aligned with
  `conversion.max_body_bytes` in `/opt/speakable/config.yaml`.
- **Backup:** `/opt/speakable` (config and secrets).

Moving to the private-home K3s cluster (`kubernetes/apps/speakable`,
setup steps in the untracked `local/private-home.md`). Until the move, Compose
serves it; `SPEAK_UPSTREAM` in `routing.env` selects which one Caddy uses.
