#!/usr/bin/env python3
"""Exercise the pinned image with disposable PostgreSQL on an internal Docker network.

The hub starts from the committed seed, which has no tools or keys. The test
then adds a toy server, two groups and their keys through the management API.
"""
import base64
import json
from pathlib import Path
import secrets
import subprocess
import tempfile
import time
import urllib.request

import yaml

ROOT = Path(__file__).resolve().parents[1]
APP = ROOT / "kubernetes/apps/mcphub"
deployment = yaml.safe_load((APP / "deployment.yaml").read_text())
container = deployment["spec"]["template"]["spec"]["containers"][0]


def docker(*args, **kwargs):
    return subprocess.run(["docker", *args], check=True, **kwargs)


with tempfile.TemporaryDirectory(prefix="mcphub-smoke-") as directory:
    scratch = Path(directory)
    secrets_dir = scratch / "harness-keys"
    secrets_dir.mkdir()
    # Allow the container UID to traverse the bind even under umask 0077.
    secrets_dir.chmod(0o755)
    env = {"ADMIN_PASSWORD": secrets.token_hex(24), "JWT_SECRET": secrets.token_hex(32)}
    password = secrets.token_hex(32)
    env["DB_URL"] = f"postgresql://mcphub:{password}@postgres:5432/mcphub"
    env["MCPHUB_CREDENTIAL_ENCRYPTION_KEY"] = base64.b64encode(secrets.token_bytes(32)).decode()
    envfile = scratch / "runtime.env"
    envfile.write_text("\n".join(f"{key}={value}" for key, value in env.items()))
    envfile.chmod(0o600)
    name = "mcphub-smoke-" + secrets.token_hex(4)
    db = name + "-postgres"
    manifests = ROOT / "kubernetes/databases/private-home-postgres"
    cluster = yaml.safe_load((manifests / "cluster.yaml").read_text())["spec"]
    hba = "\n".join(cluster["postgresql"]["pg_hba"])
    role, database = yaml.safe_load_all((manifests / "app-databases/mcphub.yaml").read_text())

    def sql(query, target="mcphub"):
        return docker("exec", "-i", db, "psql", "-XAt", "-v", "ON_ERROR_STOP=1", target,
                      input=query, text=True, stdout=subprocess.PIPE).stdout.strip()

    session = None

    def api(method, path, body=None):
        address = docker("inspect", "-f", "{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}", name,
                         text=True, stdout=subprocess.PIPE).stdout.strip()
        headers = {"Content-Type": "application/json"} | ({"x-auth-token": session} if session else {})
        request = urllib.request.Request(f"http://{address}:3000{path}", method=method, headers=headers,
                                         data=None if body is None else json.dumps(body).encode())
        with urllib.request.urlopen(request, timeout=30) as response:
            return json.load(response)

    def wait_ready():
        deadline = time.time() + 120
        while True:
            try:
                return api("GET", "/readyz")
            except (OSError, ValueError):
                assert time.time() < deadline, "MCPHub did not become ready"
                time.sleep(1)

    def add_toy():
        """Add the toy server, a read group, a write group and one key for each."""
        api("POST", "/api/servers", {"name": "toy", "config": {
            "command": "node", "args": ["/toy-mcp.cjs"], "visibility": "private"}})
        for group, tools, filename in (("toy-read", ["get_message"], "reader-token"),
                                       ("toy-write", ["get_message", "set_message"], "writer-token")):
            api("POST", "/api/groups", {"name": group, "visibility": "private", "servers": [
                {"name": "toy", "tools": tools, "prompts": [], "resources": []}]})
            group_id = next(g["id"] for g in api("GET", "/api/groups")["data"] if g["name"] == group)
            token = api("POST", "/api/auth/keys", {
                "name": group, "kind": "user", "owner": "admin",
                "accessType": "groups", "allowedGroups": [group_id]})["data"]["token"]
            # Disposable fixtures only: the 0700 parent protects them on the
            # host, while the container's UID can still read the bind.
            (secrets_dir / filename).write_text(token)
            (secrets_dir / filename).chmod(0o444)

    docker("network", "create", "--internal", name, stdout=subprocess.DEVNULL)
    try:
        docker("run", "-d", "--name", db, "--network", name, "--network-alias", "postgres",
               "--tmpfs", "/pgdata:uid=26,mode=0700", cluster["imageName"],
               "bash", "-ec", "initdb -D /pgdata --auth-local=trust --auth-host=scram-sha-256; "
               'echo "$1" >> /pgdata/pg_hba.conf; '
               "exec postgres -D /pgdata -c listen_addresses='*'", "postgres", hba,
               stdout=subprocess.DEVNULL)
        docker("exec", db, "bash", "-ec",
               "for i in {1..60}; do pg_isready -q && exit 0; sleep 1; done; exit 1")
        sql(f"CREATE ROLE mcphub LOGIN NOINHERIT CONNECTION LIMIT {role['spec']['connectionLimit']} "
            f"PASSWORD '{password}'; CREATE DATABASE mcphub OWNER mcphub;", "postgres")
        for extension in database["spec"]["extensions"]:
            sql(f'CREATE EXTENSION "{extension["name"]}";')
        # The app role must not be able to open the shared maintenance database.
        denied = subprocess.run(
            ["docker", "exec", "-i", db, "bash", "-ec",
             'read -r PGPASSWORD; export PGPASSWORD; exec psql -h postgres -U mcphub -d postgres -c "SELECT 1"'],
            input=password + "\n", text=True, capture_output=True)
        assert denied.returncode and "pg_hba.conf rejects" in denied.stderr
        # Malformed credentials must stop startup before MCPHub runs.
        for variable, value in (("MCPHUB_CREDENTIAL_ENCRYPTION_KEY", env["MCPHUB_CREDENTIAL_ENCRYPTION_KEY"] + "\n"),
                                ("MCPHUB_CREDENTIAL_ENCRYPTION_KEY", env["MCPHUB_CREDENTIAL_ENCRYPTION_KEY"][:-1]),
                                ("MCPHUB_CREDENTIAL_ENCRYPTION_KEY", base64.b64encode(secrets.token_bytes(16)).decode()),
                                ("ADMIN_PASSWORD", ""), ("JWT_SECRET", ""),
                                ("JWT_SECRET", env["ADMIN_PASSWORD"] + "\n")):
            refused = subprocess.run(
                ["docker", "run", "--rm", "--network", "none", "--env-file", str(envfile),
                 "--env", f"{variable}={value}", "--entrypoint", container["command"][0], container["image"],
                 *container["command"][1:], *container["args"]], text=True, capture_output=True, timeout=60)
            assert refused.returncode and "Supply a base64" in refused.stderr, f"Malformed {variable} was accepted"
        for phase in ("exercise", "replacement", "revoked"):
            args = ["run", "--detach", "--name", name, "--network", name,
                    "--read-only", "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
                    "--user", "1000:1000", "--memory", "768m", "--cpus", "1",
                    "--tmpfs", "/app/data:rw,uid=1000,gid=1000,mode=0700,size=64m",
                    "--tmpfs", "/tmp:rw,uid=1000,gid=1000,mode=1777,size=32m",
                    "--mount", f"type=bind,src={APP},dst=/etc/mcphub,readonly",
                    "--mount", f"type=bind,src={secrets_dir},dst=/run/mcphub-secrets,readonly",
                    "--mount", f"type=bind,src={ROOT / 'scripts/mcphub-smoke.mjs'},dst=/smoke.mjs,readonly",
                    "--mount", f"type=bind,src={ROOT / 'scripts/fixtures/toy-mcp.cjs'},dst=/toy-mcp.cjs,readonly",
                    "--env-file", str(envfile)]
            for item in container["env"]:
                if "value" in item:
                    args += ["--env", f"{item['name']}={item['value']}"]
            args += ["--entrypoint", container["command"][0], container["image"],
                     *container["command"][1:], *container["args"]]
            docker(*args, stdout=subprocess.DEVNULL)
            if phase == "exercise":
                wait_ready()
                # The committed seed grants nothing, and payload logging is off.
                assert sql("SELECT (SELECT count(*) FROM servers) + (SELECT count(*) FROM groups) "
                           "+ (SELECT count(*) FROM bearer_keys);") == "0", "The seed is not empty"
                session = api("POST", "/api/auth/login", {
                    "username": "admin", "password": env["ADMIN_PASSWORD"]})["token"]
                settings = api("GET", "/api/settings")["data"]["systemConfig"]
                assert settings["activityLog"]["storeToolPayload"] is False
                assert settings["oauthServer"]["enabled"] is False
                assert settings["auth"]["allowRegistration"] is False
                add_toy()
            # The script has a bounded readiness wait and uses loopback inside
            # the same container. Only the disposable database is reachable.
            docker("exec", name, "node", "/smoke.mjs", phase)
            docker("rm", "--force", name, stdout=subprocess.DEVNULL)
            assert sql("SELECT count(*) FROM bearer_keys;") == "2", "Duplicate or missing key"
            assert sql("SELECT count(*) FROM bearer_keys WHERE token IS NULL AND token_hash IS NOT NULL;") == "2"
            # Require real activity rows so a broken logger cannot pass this check.
            assert int(sql("SELECT count(*) FROM activities WHERE input IS NOT NULL AND output IS NOT NULL;")) > 0
            stored = sql("""WITH marker AS (
                                SELECT '{"_omitted":true,"_reason":"activityLog.storeToolPayload is disabled"}'::jsonb AS value
                            )
                            SELECT count(*) FROM activities, marker
                            WHERE input::jsonb <> marker.value OR output::jsonb <> marker.value;""")
            assert stored == "0", "Tool payloads were persisted"
            if phase == "exercise":
                key_ids = sql("SELECT id FROM bearer_keys ORDER BY name;")
                sql("UPDATE groups SET description='persisted' WHERE name='toy-read';")
            else:
                assert sql("SELECT description FROM groups WHERE name='toy-read';") == "persisted"
                assert sql("SELECT id FROM bearer_keys ORDER BY name;") == key_ids
                if phase == "replacement":
                    sql("UPDATE bearer_keys SET enabled=false WHERE name='toy-read'; "
                        "DELETE FROM groups WHERE name='toy-write';")
                else:
                    assert sql("SELECT enabled FROM bearer_keys WHERE name='toy-read';") == "f"
                    assert sql("SELECT count(*) FROM groups WHERE name='toy-write';") == "0"
        print("MCPHub transport, authorization and Pod-replacement checks passed.")
    finally:
        subprocess.run(["docker", "rm", "--force", name, db],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        subprocess.run(["docker", "network", "rm", name], stdout=subprocess.DEVNULL)
