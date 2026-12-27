# Hermes Agent (experimental)

Browser voice chat with [Hermes Agent](https://github.com/NousResearch/hermes-agent).
This directory owns the private HTTPS route only. Hermes and its audio router run
as an independent Compose project in `/opt/hermes`, whose README covers operation.

- **URL:** `HERMES_DOMAIN`, tailnet-only through Caddy. Hermes has its own sign-in.
  Set the variable in `/opt/hermes/routing.env`.
- **Backend:** loopback port 8921. Caddy proxies WebSockets for the voice relay and
  accepts uploads up to 32 MB.
- **Uses:** the `ai-gateway` stack's policy proxy, with its own client key.
- **Backup:** only `routing.env`, through the `caddy` stack, so a restore keeps the
  route. The rest of `/opt/hermes` has no nightly backup.
