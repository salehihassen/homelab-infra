#!/usr/bin/env python3
"""Exercise the pinned image without a cluster, network, host ports or real keys."""
from pathlib import Path
import secrets
import subprocess
import tempfile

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
    for filename in ("reader-token", "writer-token"):
        file = secrets_dir / filename
        file.write_text(secrets.token_hex(32))
        # Disposable fixtures only: the 0700 parent protects them on the host,
        # while this child bind works regardless of the host caller's UID/GID.
        file.chmod(0o444)
    envfile = scratch / "runtime.env"
    envfile.write_text("\n".join(f"{key}={value}" for key, value in env.items()))
    envfile.chmod(0o600)
    name = "mcphub-smoke-" + secrets.token_hex(4)
    try:
        for phase in ("exercise", "replacement"):
            args = ["run", "--detach", "--name", name, "--network", "none",
                    "--read-only", "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
                    "--user", "1000:1000", "--memory", "768m", "--cpus", "1",
                    "--tmpfs", "/app/data:rw,uid=1000,gid=1000,mode=0700,size=64m",
                    "--tmpfs", "/tmp:rw,uid=1000,gid=1000,mode=1777,size=32m",
                    "--mount", f"type=bind,src={APP},dst=/etc/mcphub,readonly",
                    "--mount", f"type=bind,src={secrets_dir},dst=/run/mcphub-secrets,readonly",
                    "--mount", f"type=bind,src={ROOT / 'scripts/mcphub-smoke.mjs'},dst=/smoke.mjs,readonly",
                    "--env-file", str(envfile)]
            for item in container["env"]:
                if "value" in item:
                    args += ["--env", f"{item['name']}={item['value']}"]
            args += ["--entrypoint", container["command"][0], container["image"],
                     *container["command"][1:], *container["args"]]
            docker(*args, stdout=subprocess.DEVNULL)
            # The script has a bounded readiness wait and uses loopback inside
            # the same container. The container has no external network at all.
            docker("exec", name, "node", "/smoke.mjs", phase)
            docker("rm", "--force", name, stdout=subprocess.DEVNULL)
        print("MCPHub transport, authorization and Pod-replacement checks passed.")
    finally:
        subprocess.run(["docker", "rm", "--force", name],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
