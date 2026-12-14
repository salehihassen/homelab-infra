# speakable

Markdown-to-speech-text converter. Stateless. It runs on the private-home K3s
cluster (`kubernetes/apps/speakable`), served through the cluster's Gateway
(`docs/kubernetes/gateway.md`); this directory documents its inputs on server-1.

- Calls the AI policy proxy through the proxy's tailnet hostname, with its own
  client key.
- The Gateway caps request bodies at 256 KB (`BackendTrafficPolicy` in
  `httproute.yaml`); keep that aligned with `conversion.max_body_bytes` in
  `/opt/speakable/config.yaml`.
- `/opt/speakable` holds `config.yaml` and `secrets/cpa-client-key`, the sources of the cluster's `speakable-config`
  ConfigMap and `speakable-cpa-key` Secret. Recreate those from these files
  after a change. Backed up through `backup/host.yaml`.
