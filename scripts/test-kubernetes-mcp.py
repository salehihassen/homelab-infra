#!/usr/bin/env python3
"""Check the pinned Kubernetes MCP connector and its RBAC against a disposable API server.

Runs a K3s control plane without an agent, so no Pods start and nothing on the
host changes. Requires Docker and PyYAML.
"""
import json
from pathlib import Path
import secrets
import subprocess
import tempfile
import time
import urllib.request

import yaml

ROOT = Path(__file__).resolve().parents[1]
APP = ROOT / "kubernetes/infrastructure/kubernetes-mcp"
K3S = "rancher/k3s:v1.37.1-k3s1"
ACCOUNT = "system:serviceaccount:kubernetes-mcp:kubernetes-mcp"
CANARY = "canary-" + secrets.token_hex(8)

documents = list(yaml.safe_load_all((APP / "workload.yaml").read_text()))
container = documents[1]["spec"]["template"]["spec"]["containers"][0]
config = (APP / "config.toml").read_text()
TOOLS = sorted(json.loads(
    config.split("enabled_tools = ")[1].split("]")[0].rstrip().rstrip(",") + "]"))

name = "kubernetes-mcp-test-" + secrets.token_hex(4)
api, hub = name + "-api", name + "-mcp"


def docker(*args, **kwargs):
    return subprocess.run(["docker", *args], check=True, text=True,
                          stdout=subprocess.PIPE, **kwargs).stdout.strip()


def kubectl(*args, **kwargs):
    return docker("exec", "-i", api, "kubectl", *args, **kwargs)


def wait(what, probe, seconds=120):
    deadline = time.time() + seconds
    while True:
        try:
            if probe():
                return
        except (OSError, subprocess.CalledProcessError):
            pass
        assert time.time() < deadline, f"{what} did not become ready"
        time.sleep(1)


def address(target):
    return docker("inspect", "-f", "{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}", target)


def rpc(method, params):
    request = urllib.request.Request(f"http://{address(hub)}:8080/mcp", method="POST", headers={
        "Content-Type": "application/json", "Accept": "application/json, text/event-stream",
        "MCP-Protocol-Version": "2025-06-18"},
        data=json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}).encode())
    with urllib.request.urlopen(request, timeout=30) as response:
        text = response.read().decode()
    messages = [json.loads(line[6:]) for line in text.splitlines() if line.startswith("data: ")]
    # Log notifications can arrive before the reply.
    return next(m for m in messages or [json.loads(text)] if "id" in m)


def call(tool, **arguments):
    """Return (succeeded, text) for one tool call."""
    reply = rpc("tools/call", {"name": tool, "arguments": arguments})
    result = reply.get("result", {})
    return "error" not in reply and not result.get("isError"), json.dumps(reply)


with tempfile.TemporaryDirectory(prefix="kubernetes-mcp-") as directory:
    account = Path(directory) / "account"
    account.mkdir(mode=0o755)
    # Not --internal: K3s needs a default route to start.
    docker("network", "create", name)
    try:
        docker("run", "-d", "--name", api, "--network", name, "--network-alias", "kubernetes.default.svc",
               "--tmpfs", "/var/lib/rancher", "--tmpfs", "/run", K3S, "server",
               "--disable-agent", "--https-listen-port=443", "--flannel-backend=none",
               "--disable=traefik,servicelb,metrics-server,coredns,local-storage")
        wait("API server", lambda: "ok" in kubectl("get", "--raw=/readyz", stderr=subprocess.DEVNULL))
        kubectl("create", "namespace", "kubernetes-mcp")
        kubectl("-n", "kubernetes-mcp", "apply", "-f", "-", input=(APP / "rbac.yaml").read_text())
        # A stand-in Flux kind, so the connector finds one custom resource.
        kubectl("apply", "-f", "-", input=yaml.safe_dump({
            "apiVersion": "apiextensions.k8s.io/v1", "kind": "CustomResourceDefinition",
            "metadata": {"name": "kustomizations.kustomize.toolkit.fluxcd.io"},
            "spec": {"group": "kustomize.toolkit.fluxcd.io", "scope": "Namespaced",
                     "names": {"plural": "kustomizations", "singular": "kustomization", "kind": "Kustomization"},
                     "versions": [{"name": "v1", "served": True, "storage": True, "schema": {
                         "openAPIV3Schema": {"type": "object", "x-kubernetes-preserve-unknown-fields": True}}}]}}))
        kubectl("wait", "--for=condition=Established", "crd/kustomizations.kustomize.toolkit.fluxcd.io")
        kubectl("apply", "-f", "-", input=yaml.safe_dump({
            "apiVersion": "kustomize.toolkit.fluxcd.io/v1", "kind": "Kustomization",
            "metadata": {"name": "flux-sample", "namespace": "default"}, "spec": {}}))
        kubectl("-n", "default", "create", "secret", "generic", "canary", f"--from-literal=value={CANARY}")
        kubectl("-n", "default", "create", "configmap", "canary", f"--from-literal=value={CANARY}")

        # The role itself, whatever the connector's own filters do.
        role = json.loads(kubectl("get", "clusterrole", "kubernetes-mcp", "-o", "json"))
        for rule in role["rules"]:
            assert set(rule["verbs"]) == {"get", "list"}, rule
            assert "*" not in rule["resources"] + rule["apiGroups"] and "nonResourceURLs" not in rule, rule
        denied = [("get", "secrets"), ("list", "secrets"), ("list", "configmaps"), ("get", "pods/log"),
                  ("create", "pods/exec"), ("get", "pods/exec"), ("get", "nodes/proxy"), ("create", "pods"),
                  ("delete", "pods"), ("patch", "deployments.apps"), ("create", "serviceaccounts/token"),
                  ("list", "clusterroles.rbac.authorization.k8s.io"),
                  ("patch", "kustomizations.kustomize.toolkit.fluxcd.io")]
        for verb, resource in denied:
            # `can-i get pods/log` would ask about a Pod named "log".
            kind, _, subresource = resource.partition("/")
            answer = subprocess.run(["docker", "exec", api, "kubectl", "auth", "can-i", verb, kind,
                                     f"--subresource={subresource}", "-A", f"--as={ACCOUNT}"], text=True, capture_output=True).stdout.strip()
            assert answer == "no", f"ServiceAccount may {verb} {resource}: {answer!r}"

        (account / "token").write_text(kubectl("-n", "kubernetes-mcp", "create", "token", "kubernetes-mcp"))
        (account / "ca.crt").write_text(
            docker("exec", api, "cat", "/var/lib/rancher/k3s/server/tls/server-ca.crt"))
        (account / "namespace").write_text("kubernetes-mcp")
        for file in account.iterdir():
            file.chmod(0o444)  # disposable, and the parent directory is 0700
        docker("run", "-d", "--name", hub, "--network", name, "--read-only", "--cap-drop", "ALL",
               "--security-opt", "no-new-privileges", "--user", "65532:65532", "--memory", "512m",
               "--env", "KUBERNETES_SERVICE_HOST=kubernetes.default.svc", "--env", "KUBERNETES_SERVICE_PORT=443",
               "--mount", f"type=bind,src={account},dst=/var/run/secrets/kubernetes.io/serviceaccount,readonly",
               "--mount", f"type=bind,src={APP / 'config.toml'},dst=/etc/kubernetes-mcp-server/config.toml,readonly",
               container["image"], *container["args"])
        wait("Connector", lambda: urllib.request.urlopen(
            f"http://{address(hub)}:9090/healthz", timeout=2).status == 200, 60)

        listed = rpc("tools/list", {})["result"]["tools"]
        names = sorted(tool["name"] for tool in listed)
        # The metrics tools hide themselves here: this API server has no metrics API.
        assert names == [t for t in TOOLS if not t.endswith("_top")], names
        assert all(tool["annotations"].get("readOnlyHint") for tool in listed)

        ok, text = call("namespaces_list")
        assert ok and "kubernetes-mcp" in text, text
        ok, text = call("resources_list", apiVersion="kustomize.toolkit.fluxcd.io/v1", kind="Kustomization")
        assert ok and "flux-sample" in text, text
        ok, text = call("resources_get", apiVersion="kustomize.toolkit.fluxcd.io/v1", kind="Kustomization",
                        namespace="default", name="flux-sample")
        assert ok and "flux-sample" in text, text
        ok, text = call("events_list")
        assert ok, text
        for kind in ("Secret", "ConfigMap"):
            for tool, extra in (("resources_list", {}), ("resources_get", {"name": "canary"})):
                ok, text = call(tool, apiVersion="v1", kind=kind, namespace="default", **extra)
                assert not ok and CANARY not in text, f"{tool} {kind}: {text}"
        ok, text = call("resources_list", apiVersion="rbac.authorization.k8s.io/v1", kind="ClusterRole")
        assert not ok and "cannot list resource" in text, text
        for tool, arguments in (
                ("resources_create_or_update", {"resource": "{}"}),
                ("resources_delete", {"apiVersion": "v1", "kind": "Namespace", "name": "default"}),
                ("pods_exec", {"name": "x", "command": ["id"]}), ("pods_log", {"name": "x"}),
                ("configuration_view", {})):
            ok, text = call(tool, **arguments)
            assert not ok, f"{tool} was callable: {text}"
        print(f"Kubernetes MCP checks passed: {len(names)} read-only tools, "
              "Secrets and ConfigMaps refused, no write access.")
    except BaseException:
        subprocess.run(["docker", "logs", "--tail", "30", hub], check=False)
        raise
    finally:
        subprocess.run(["docker", "rm", "--force", "--volumes", hub, api],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        subprocess.run(["docker", "network", "rm", name], stdout=subprocess.DEVNULL)
