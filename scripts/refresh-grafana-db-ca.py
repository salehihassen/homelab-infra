#!/usr/bin/env python3
"""Refresh Grafana's public CNPG CA from a trusted private-home admin host."""

import base64
import hashlib
import json
import subprocess


def kubectl(namespace, *args, payload=None):
    return subprocess.run(
        ["kubectl", "--context", "private-home", "-n", namespace, *args],
        input=json.dumps(payload) if payload is not None else None,
        capture_output=True, text=True, check=True,
    ).stdout.strip()


def patch(namespace, kind, name, payload):
    kubectl(namespace, "patch", kind, name, "--type=merge", "--patch-file=/dev/stdin", payload=payload)


def main():
    ca = kubectl("postgres", "get", "secret", "postgres-ca", "-o", r"jsonpath={.data.ca\.crt}")
    certificate = base64.b64decode(ca, validate=True)
    subprocess.run(
        ["openssl", "x509", "-noout", "-checkend", "604800"],
        input=certificate, check=True, stdout=subprocess.DEVNULL,
    )
    installed = kubectl("grafana", "get", "secret", "grafana-runtime", "-o", "jsonpath={.data.db-ca}")
    if ca != installed:
        patch("grafana", "secret", "grafana-runtime", {"data": {"db-ca": ca}})

    # Check the Pod template separately so a retry can finish after an interruption.
    template = kubectl("grafana", "get", "deployment", "grafana", "--ignore-not-found", "-o", "json")
    if not template:
        print("Grafana CA checked. Deployment is not active.")
        return
    annotation = "homelab.example/postgres-ca-sha256"
    digest = hashlib.sha256(certificate).hexdigest()
    annotations = json.loads(template)["spec"]["template"]["metadata"].get("annotations", {})
    if annotations.get(annotation) != digest:
        patch("grafana", "deployment", "grafana", {
            "spec": {"template": {"metadata": {"annotations": {annotation: digest}}}}
        })
    kubectl("grafana", "rollout", "status", "deployment/grafana", "--timeout=240s")
    print("Grafana CA is current and the Deployment rollout is healthy.")


if __name__ == "__main__":
    try:
        main()
    except (subprocess.CalledProcessError, ValueError, KeyError):
        raise SystemExit("Grafana CA refresh failed. Check database certificate expiry, access and rollout health.")
