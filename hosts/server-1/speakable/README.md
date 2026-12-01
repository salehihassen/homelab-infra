# speakable

Markdown-to-speech-text converter (`SPEAK_DOMAIN`). Stateless. It runs on the
private-home K3s cluster (`kubernetes/apps/speakable`); this directory keeps
only its Caddy route to the Service's fixed ClusterIP.

- Calls the AI policy proxy through the proxy's tailnet hostname, with its own
  client key.
- Caddy caps request bodies at 256 KB; keep that aligned with
  `conversion.max_body_bytes` in `/opt/speakable/config.yaml`.
- `/opt/speakable` holds `routing.env`, plus `config.yaml` and
  `secrets/cpa-client-key`, the sources of the cluster's `speakable-config`
  ConfigMap and `speakable-cpa-key` Secret. Recreate those from these files
  after a change. Backed up through `backup/host.yaml`.
