#!/usr/bin/env python3
"""Register the read-only connectors, their homelab-read group and harness keys in MCPHub.

Run against a loopback port-forward. A connector missing from the group is
added; anything already there is checked, not changed, so a rerun is safe.
Key values go to private files and are never printed.
"""
import argparse
import json
import os
from pathlib import Path
import re
import sys
import urllib.error
import urllib.request

GROUP = "homelab-read"
# Every key for the group can use every tool listed here.
CONNECTORS = {
    "grafana": {
        "url": "http://grafana-mcp.grafana-mcp.svc.cluster.local:8000/mcp",
        "tools": [
            "search_dashboards",
            "get_dashboard_summary",
            "list_datasources",
            "query_prometheus",
            "query_loki_logs",
            "list_loki_label_names",
        ],
    },
    "kubernetes": {
        "url": "http://kubernetes-mcp.kubernetes-mcp.svc.cluster.local:8080/mcp",
        "tools": [
            "events_list",
            "namespaces_list",
            "nodes_top",
            "pods_get",
            "pods_list",
            "pods_list_in_namespace",
            "pods_top",
            "resources_get",
            "resources_list",
        ],
    },
}

parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument("harness", nargs="*", help="one key is issued per harness name")
parser.add_argument("--url", default="http://127.0.0.1:3300")
parser.add_argument("--credentials", type=Path, default=Path("/opt/mcphub/credentials"))
args = parser.parse_args()
for harness in args.harness:
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]*", harness):
        parser.error(f"invalid harness name: {harness}")

session = None


def api(method, path, body=None):
    headers = {"Content-Type": "application/json"}
    if session:
        headers["x-auth-token"] = session
    request = urllib.request.Request(
        args.url + "/api" + path, method=method, headers=headers,
        data=None if body is None else json.dumps(body).encode())
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            return json.load(response)
    except urllib.error.HTTPError as error:
        # Report only the status: a response body could echo request values.
        sys.exit(f"{method} {path} failed with HTTP {error.code}")


password = (args.credentials / "admin-password").read_text().strip()
session = api("POST", "/auth/login", {"username": "admin", "password": password})["token"]

# Results can hold prompts, tool output and cluster details. Keep them out of PostgreSQL.
activity = api("GET", "/settings")["data"]["systemConfig"].get("activityLog") or {}
if activity.get("storeToolPayload") is not False:
    sys.exit("activityLog.storeToolPayload is not false; fix that before adding connectors")

present = {server["name"] for server in api("GET", "/servers")["data"]}
for server, connector in CONNECTORS.items():
    if server not in present:
        api("POST", "/servers", {"name": server, "config": {
            "type": "streamable-http", "url": connector["url"], "visibility": "private"}})
        print(f"Added server {server}")
    elif api("GET", f"/servers/{server}")["data"]["config"].get("url") != connector["url"]:
        sys.exit(f"Server {server} exists with a different URL")


def member(server):
    # MCPHub treats omitted prompts and resources as "all".
    return {"name": server, "tools": CONNECTORS[server]["tools"], "prompts": [], "resources": []}


def find_group():
    return next((g for g in api("GET", "/groups")["data"] if g["name"] == GROUP), None)


def reviewed(group):
    """Return the group's connectors, or stop if anything differs from the allowlist."""
    # A bare server name in place of an object would mean "all tools".
    members = {m["name"]: m for m in group["servers"] if isinstance(m, dict)}
    if group.get("visibility") != "private" or len(members) != len(group["servers"]) or any(
            name not in CONNECTORS or not isinstance(m.get("tools"), list)
            or sorted(m["tools"]) != sorted(CONNECTORS[name]["tools"])
            or m.get("prompts") != [] or m.get("resources") != []
            for name, m in members.items()):
        sys.exit(f"Group {GROUP} does not match the reviewed allowlist")
    return set(members)


group = find_group()
if group is None:
    api("POST", "/groups", {"name": GROUP, "visibility": "private",
                            "servers": [member(server) for server in CONNECTORS]})
    print(f"Added group {GROUP}")
elif missing := set(CONNECTORS) - reviewed(group):
    api("PUT", f"/groups/{group['id']}", {"servers": [member(server) for server in CONNECTORS]})
    print(f"Added {', '.join(sorted(missing))} to group {GROUP}")
group = find_group()
if reviewed(group) != set(CONNECTORS):
    sys.exit(f"Group {GROUP} is missing a connector")

keys = {key["name"]: key for key in api("GET", "/auth/keys")["data"]}
for harness in args.harness:
    name = f"{GROUP}-{harness}"
    target = args.credentials / f"{name}-token"
    if name in keys:
        key = keys[name]
        if (not key.get("enabled") or key.get("accessType") != "groups"
                or key.get("allowedGroups") != [group["id"]]):
            sys.exit(f"Key {name} is disabled or not limited to group {GROUP}")
        if not target.exists():
            sys.exit(f"Key {name} exists but {target} does not; revoke the key and rerun")
        print(f"Key {name} already exists")
        continue
    # Claim the file first, since MCPHub shows a new key only once.
    with open(target, "x", opener=lambda p, flags: os.open(p, flags, 0o600)) as output:
        try:
            output.write(api("POST", "/auth/keys", {
                "name": name, "kind": "user", "owner": "admin",
                "accessType": "groups", "allowedGroups": [group["id"]]})["data"]["token"])
        except BaseException:
            target.unlink()
            raise
    print(f"Issued key {name} into {target}")
