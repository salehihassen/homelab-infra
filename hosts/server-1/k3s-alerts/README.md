# K3s health alerts

`k3s-health-alert` runs every 5 minutes on server-1 as root and posts to
Discord through Ping Me (the same path as the backup alerts) when:

- a container is stuck in CrashLoopBackOff or an image/config error, on any
  node. Kubernetes never replaces such a Pod, so it can stay broken for days;
- `k3s.service` on server-1 restarts or isn't running;
- the Kubernetes API doesn't answer;
- a `HEALTH_URLS` endpoint (Speakable's health check through the cluster's Gateway) fails two
  checks in a row.

Each problem alerts once, then again every `ALERT_REPEAT_HOURS` while it
lasts. Recovery isn't posted. If server-1 is down, nothing alerts.

Install (manual, on server-1):

```bash
sudo install -m 755 k3s-health-alert /usr/local/sbin/
sudo install -m 644 units/k3s-health-alert.{service,timer} /etc/systemd/system/
sudo install -d -m 700 /etc/k3s-health-alert
sudo install -m 600 alert.env.example /etc/k3s-health-alert/alert.env  # then edit it
sudo ALERT_TRANSPORT=dry-run bash -c 'set -a; . /etc/k3s-health-alert/alert.env; /usr/local/sbin/k3s-health-alert check'
sudo systemctl daemon-reload && sudo systemctl enable --now k3s-health-alert.timer
sudo systemd-run --wait --pipe -p EnvironmentFile=/etc/k3s-health-alert/alert.env /usr/local/sbin/k3s-health-alert test-message
```
