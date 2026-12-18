# countdown

Countdown timer page (`COUNTDOWN_DOMAIN`). Stateless; the image comes from
`COUNTDOWN_IMAGE` in this stack's `.env`. Port 8081 stays published on all interfaces
because a Home Assistant panel embeds it by host port.

The private-home cluster also runs it (`kubernetes/apps/countdown`,
[docs](../../../docs/kubernetes/private-home-apps.md)); this copy stays until DNS
has moved and the panel uses the cluster's site.
