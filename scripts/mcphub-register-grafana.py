#!/usr/bin/env python3
"""Register the Grafana connector, its homelab-read group and harness keys in MCPHub.

Run against a loopback port-forward. Existing objects are checked, not changed,
so a rerun is safe. Key values go to private files and are never printed.
"""
import argparse
import json
import os
from pathlib import Path
import re
import sys
import urllib.error
import urllib.request

SERVER = "grafana"
GROUP = "homelab-read"
CONNECTOR = "http://grafana-mcp.grafana-mcp.svc.cluster.local:8000/mcp"
TOOLS = [
    "search_dashboards",
    "get_dashboard_summary",
    "list_datasources",
    "query_prometheus",
    "query_loki_logs",
    "list_loki_label_names",
]

parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument("harness", nargs="+", help="one key is issued per harness name")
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

# Loki results can hold prompts and tool output. Keep them out of PostgreSQL.
activity = api("GET", "/settings")["data"]["systemConfig"].get("activityLog") or {}
if activity.get("storeToolPayload") is not False:
    sys.exit("activityLog.storeToolPayload is not false; fix that before adding Grafana")

if SERVER not in {server["name"] for server in api("GET", "/servers")["data"]}:
    api("POST", "/servers", {"name": SERVER, "config": {
        "type": "streamable-http", "url": CONNECTOR, "visibility": "private"}})
    print(f"Added server {SERVER}")
elif api("GET", f"/servers/{SERVER}")["data"]["config"].get("url") != CONNECTOR:
    sys.exit(f"Server {SERVER} exists with a different URL")


def find_group():
    return next((g for g in api("GET", "/groups")["data"] if g["name"] == GROUP), None)


if find_group() is None:
    # MCPHub treats omitted prompts and resources as "all".
    api("POST", "/groups", {"name": GROUP, "visibility": "private", "servers": [
        {"name": SERVER, "tools": TOOLS, "prompts": [], "resources": []}]})
    print(f"Added group {GROUP}")
group = find_group()
members = group["servers"]
if (len(members) != 1 or members[0]["name"] != SERVER
        or not isinstance(members[0].get("tools"), list)
        or sorted(members[0]["tools"]) != sorted(TOOLS)
        or members[0].get("prompts") != [] or members[0].get("resources") != []
        or group.get("visibility") != "private"):
    sys.exit(f"Group {GROUP} does not match the reviewed allowlist")

names = {key["name"] for key in api("GET", "/auth/keys")["data"]}
for harness in args.harness:
    name = f"{GROUP}-{harness}"
    target = args.credentials / f"{name}-token"
    if name in names:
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
