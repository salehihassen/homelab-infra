#!/usr/bin/env python3
"""Safety rules for kubernetes/ and the K3s config example.

Every rule is one `check(condition, message)` line. Folders are rendered with
kustomize, and HelmReleases with helm from their pinned charts (downloaded once,
then cached); nothing contacts a cluster. Run through scripts/validate-kubernetes.sh.

  python3 scripts/check-kubernetes.py                       # run the rules
  python3 scripts/check-kubernetes.py --export-schemas DIR  # CRD schemas for kubeconform
"""
import argparse
from functools import cache
import hashlib
import ipaddress
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.request

import yaml

ROOT = Path(__file__).resolve().parents[1]
DIGEST = re.compile(r"@sha256:[0-9a-f]{64}$")
IMAGE_ARG = re.compile(r"^--[a-z0-9-]*image=(.+)$")
HELM_LAYER = {"mediaType": "application/vnd.cncf.helm.chart.content.v1.tar+gzip", "operation": "copy"}
SECRET_ENV = re.compile(r"PASSWORD|SECRET|TOKEN|CLIENT_URL")
# Volumes that keep data on one node, or on a volume bound to one. Only a
# StatefulSet may use them, so any other workload can move to another node and
# come back in the same state. A workload that must keep local state anyway
# says why in this annotation.
LOCAL_STATE = {"hostPath", "persistentVolumeClaim", "local", "dataVolume", "hostDisk"}
LOCAL_STATE_EXEMPTION = "homelab.example/local-state-exemption"
# An image whose init must run as root to drop to its user (s6-overlay images
# such as LinuxServer's) says why in this annotation. It may then run as root
# with a writable root filesystem and these capabilities, but nothing else.
ROOT_INIT_EXEMPTION = "homelab.example/root-init-exemption"
ROOT_INIT_CAPABILITIES = {"CHOWN", "DAC_OVERRIDE", "FOWNER", "KILL", "SETGID", "SETUID"}
POD_WORKLOADS = {"Deployment", "StatefulSet", "DaemonSet", "ReplicaSet", "Job", "CronJob", "Pod"}
LONG_RUNNING = {"Deployment", "StatefulSet", "DaemonSet", "ReplicaSet"}
CACHE = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache") / "homelab-infra/kubernetes"
# Validation-only schemas for the HelmRelease kind; Flux Operator installs the
# live CRDs (helm-controller v1.7.1 ships with Flux 2.10.0).
HELM_CONTROLLER_CRDS = ("https://github.com/fluxcd/helm-controller/releases/download/v1.7.1/helm-controller.crds.yaml",
                        "74c56f8855e1537e9c694cc2a3453eba4291b1ff3acb18b0e62ab007aeda5022")
failures = []


def check(condition, message):
    if not condition:
        failures.append(message)


@cache
def render(path):
    out = subprocess.run(["kustomize", "build", str(ROOT / path)],
                         check=True, capture_output=True, text=True).stdout
    return tuple(d for d in yaml.safe_load_all(out) if d)


def download(url, checksum):
    dest = CACHE / "downloads" / checksum
    if not dest.exists():
        data = urllib.request.urlopen(url).read()
        if hashlib.sha256(data).hexdigest() != checksum:
            sys.exit(f"{url}: checksum mismatch")
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(data)
    return dest.read_text()


@cache
def helm_template(url, digest, name, namespace, values):
    chart = CACHE / "charts" / f"{digest.removeprefix('sha256:')}.tgz"
    if not chart.exists():
        with tempfile.TemporaryDirectory() as tmp:
            # helm checks the pulled chart against the digest.
            subprocess.run(["helm", "pull", f"{url}@{digest}", "--destination", tmp],
                           check=True, capture_output=True)
            chart.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(next(Path(tmp).glob("*.tgz")), chart)
    out = subprocess.run(["helm", "template", name, str(chart), "--namespace", namespace,
                          "--kube-version", "1.37.0", "--include-crds", "--values", "-"],
                         input=values, check=True, capture_output=True, text=True).stdout
    return tuple(d for d in yaml.safe_load_all(out) if d)


@cache
def charts(path):
    """What each HelmRelease in a folder installs, rendered from its pinned chart."""
    docs = render(path)
    sources = {(d["metadata"]["namespace"], d["metadata"]["name"]): d for d in of_kind(docs, "OCIRepository")}
    rendered = []
    for release in of_kind(docs, "HelmRelease"):
        meta, spec = release["metadata"], release["spec"]
        ref = spec.get("chartRef", {})
        source = sources.get((meta["namespace"], ref.get("name"))) if ref.get("kind") == "OCIRepository" else None
        pin = (source or {}).get("spec", {}).get("ref", {})
        where = f"{path} {label(release)}"
        check(set(pin) == {"digest"} and source["spec"].get("layerSelector") == HELM_LAYER,
              f"{where}: install a chart from an OCIRepository in its own folder and namespace, "
              "pinned by digest only, selecting the chart layer")
        check(not spec.get("valuesFrom"), f"{where}: keep values in Git, where validation sees them")
        if set(pin) == {"digest"}:
            rendered += helm_template(source["spec"]["url"], pin["digest"], meta["name"], meta["namespace"],
                                      yaml.safe_dump(spec.get("values", {})))
    return tuple(rendered)


def folders(parent):
    return sorted(f"{parent}/{p.name}" for p in (ROOT / parent).iterdir() if p.is_dir())


def of_kind(docs, kind):
    return [d for d in docs if d["kind"] == kind]


def label(doc):
    return f'{doc["kind"]}/{doc["metadata"]["name"]}'


def annotation(doc, key):
    return (doc["metadata"].get("annotations") or {}).get(key)


def pod_spec(doc):
    if doc["kind"] == "Pod":
        return doc["spec"]
    spec = doc["spec"]["jobTemplate"]["spec"] if doc["kind"] == "CronJob" else doc["spec"]
    return spec["template"]["spec"]


def check_k3s_configs():
    networks = []
    for example in sorted((ROOT / "provisioning/k3s").glob("*.yaml.example")):
        config = yaml.safe_load(example.read_text())
        where = f"K3s {example.name}"
        check({"traefik", "servicelb"} <= set(config["disable"]),
              f"{where}: keep Traefik and ServiceLB disabled so Caddy keeps 80/443")
        check(config.get("secrets-encryption") is True, f"{where}: encrypt Secrets at rest")
        check(not config.get("disable-network-policy"), f"{where}: keep NetworkPolicy enforcement")
        pods = ipaddress.ip_network(config["cluster-cidr"])
        services = ipaddress.ip_network(config["service-cidr"])
        check(ipaddress.ip_address(config["cluster-dns"]) in services,
              f"{where}: cluster DNS must be inside the Service CIDR")
        networks += [pods, services]
    for i, net in enumerate(networks):
        check(not any(net.overlaps(other) for other in networks[i + 1:]),
              f"K3s examples: {net} overlaps another cluster network")


def check_flux_root(cluster):
    docs = render(cluster)
    where = f"Flux {cluster}"
    instance = of_kind(docs, "FluxInstance")[0]
    spec = instance["spec"]
    check(annotation(instance, "kustomize.toolkit.fluxcd.io/prune") == "disabled",
          f"{where}: a bad commit must not be able to prune (uninstall) Flux")
    controllers = set(spec["components"])
    check({"source-controller", "kustomize-controller"} <= controllers
          <= {"source-controller", "kustomize-controller", "helm-controller"},
          f"{where}: install only the source, kustomize and (optionally) helm controllers")
    check(spec["sync"]["ref"] == "refs/heads/main" and spec["sync"]["path"] == f"./{cluster}",
          f"{where}: sync main from ./{cluster}")
    check(not of_kind(docs, "GitRepository"),
          f"{where}: only Flux Operator declares the root GitRepository")
    check([d["metadata"]["name"] for d in of_kind(docs, "Deployment")] == ["flux-operator"],
          f"{where}: Flux controllers come from the FluxInstance, not from Git")

    patch = {(p["target"]["kind"], p["target"]["name"]): yaml.safe_load(p["patch"])
             for p in spec["kustomize"]["patches"]}

    def flags(controller):
        return {op["value"] for op in patch.get(("Deployment", controller), [])}
    check({"--no-cross-namespace-refs=true", "--no-remote-bases=true"} <= flags("kustomize-controller"),
          f"{where}: keep the kustomize-controller restrictions")
    if "helm-controller" in controllers:
        check("--no-cross-namespace-refs=true" in flags("helm-controller"),
              f"{where}: keep the helm-controller restrictions")
    sparse = next(op["value"] for op in patch[("GitRepository", "flux-system")]
                  if op["path"] == "/spec/sparseCheckout")

    children = {k["metadata"]["name"]: k["spec"] for k in of_kind(docs, "Kustomization")}
    for name, child in children.items():
        path = child["path"].removeprefix("./")
        check(path in sparse, f"{where}: add {path} to the GitRepository sparseCheckout")
        check(child["prune"] is False and child["wait"] is True,
              f"{where}: Kustomization {name} must not prune and must wait for health")
        for dep in child.get("dependsOn", []):
            check(dep["name"] in children, f"{where}: {name} depends on unknown {dep['name']}")
        # An override that matches no container is silently ignored.
        if child.get("images"):
            used = {re.sub(r":[^/]*$", "", c["image"].split("@")[0]) for d in render(path)
                    if d["kind"] in {"Deployment", "StatefulSet", "DaemonSet", "Job", "CronJob"}
                    for c in pod_spec(d).get("initContainers", []) + pod_spec(d)["containers"]}
            for image in child["images"]:
                check(image["name"] in used, f"{where}: {name} overrides image {image['name']}, which {path} doesn't use")

    dashboard = next(p for p in of_kind(docs, "NetworkPolicy")
                     if p["spec"]["podSelector"].get("matchLabels", {}).get("app.kubernetes.io/name") == "flux-operator")
    check(dashboard["spec"].get("ingress") == [],
          f"{where}: the Mission Control dashboard takes no Pod ingress (port-forward or host Caddy only)")
    shared = patch[("NetworkPolicy", "allow-egress|allow-scraping")][0]["value"]["matchExpressions"][0]["values"]
    check(set(shared) == controllers,
          f"{where}: Flux's shared network allowances must not include the dashboard")


def check_pod(where, pod, long_running, root_init=False):
    pod_sc = pod.get("securityContext") or {}
    check(not pod.get("hostNetwork"), f"{where}: no host networking")
    check(not pod.get("hostPID") and not pod.get("hostIPC"), f"{where}: no host process or IPC namespaces")
    check(pod.get("automountServiceAccountToken") is False, f"{where}: no Kubernetes API token")
    check((pod_sc.get("seccompProfile") or {}).get("type") == "RuntimeDefault",
          f"{where}: use the RuntimeDefault seccomp profile")
    if not root_init:
        check(pod_sc.get("runAsNonRoot") is True and pod_sc.get("runAsUser") != 0, f"{where}: run as non-root")
    check(all("hostPath" not in v for v in pod.get("volumes", [])), f"{where}: no host directories")
    # Init containers get the same rules; only sidecars (restartPolicy Always)
    # run long enough to need probes.
    containers = [(c, long_running) for c in pod["containers"]]
    containers += [(c, long_running and c.get("restartPolicy") == "Always") for c in pod.get("initContainers") or []]
    for c, probed in containers:
        sc = c.get("securityContext") or {}
        caps = sc.get("capabilities") or {}
        added = set(caps.get("add") or [])
        check(DIGEST.search(c["image"]), f"{where}: pin {c['image']} by digest")
        check((sc.get("seccompProfile") or {"type": "RuntimeDefault"}).get("type") == "RuntimeDefault",
              f"{where}: container {c['name']} may not change the seccomp profile")
        check(sc.get("allowPrivilegeEscalation") is False and not sc.get("privileged") and caps.get("drop") == ["ALL"],
              f"{where}: container {c['name']} needs the restricted securityContext")
        if root_init:
            check(added <= ROOT_INIT_CAPABILITIES,
                  f"{where}: container {c['name']} may add only {', '.join(sorted(ROOT_INIT_CAPABILITIES))}")
        else:
            check(sc.get("readOnlyRootFilesystem") is True and not added
                  and sc.get("runAsNonRoot") is not False and sc.get("runAsUser") != 0,
                  f"{where}: container {c['name']} needs the restricted securityContext")
        check({"requests", "limits"} <= set(c.get("resources", {})),
              f"{where}: container {c['name']} needs resource requests and limits")
        check(all("hostPort" not in p for p in c.get("ports", [])), f"{where}: no host ports")
        if probed:
            check("readinessProbe" in c and "livenessProbe" in c,
                  f"{where}: container {c['name']} needs readiness and liveness probes")
        for env in c.get("env", []):
            if SECRET_ENV.search(env["name"]):
                check("valueFrom" in env, f"{where}: {env['name']} must come from a Secret or ConfigMap")


def check_stateless(where, doc):
    if doc["kind"] == "VirtualMachine":
        volumes = doc["spec"]["template"]["spec"].get("volumes", [])
    elif doc["kind"] in POD_WORKLOADS - {"StatefulSet"}:
        volumes = pod_spec(doc).get("volumes", [])
    else:
        return
    local = sorted({k for v in volumes for k in v if k in LOCAL_STATE})
    check(not local or annotation(doc, LOCAL_STATE_EXEMPTION),
          f"{where}: {', '.join(local)} keeps state on one node; use a StatefulSet, keep the state elsewhere, "
          f"or give the reason in a {LOCAL_STATE_EXEMPTION} annotation")


def check_workload_folder(path, api_client=None):
    """Check an app folder. Only the workload labelled `api_client` may use the Kubernetes API."""
    docs = render(path)
    namespaces = {d["metadata"]["namespace"] for d in docs if d["metadata"].get("namespace")}
    for ns in namespaces:
        check(any(p["metadata"]["name"] == "default-deny" and p["metadata"].get("namespace") == ns
                  and p["spec"]["podSelector"] == {}
                  and set(p["spec"].get("policyTypes", [])) == {"Ingress", "Egress"}
                  and not p["spec"].get("ingress") and not p["spec"].get("egress")
                  for p in of_kind(docs, "NetworkPolicy")),
              f"{path}: namespace {ns} needs a default-deny NetworkPolicy with no allow rules")
    for doc in docs:
        where = f"{path} {label(doc)}"
        check(doc["kind"] not in {"Secret", "Ingress"}, f"{where}: credentials and public routes stay out of Git")
        check(doc["kind"] not in {"HelmRelease", "OCIRepository", "HelmRepository"},
              f"{where}: charts belong in kubernetes/infrastructure, where validation renders them")
        if doc["kind"] == "Service":
            check(doc["spec"].get("type", "ClusterIP") == "ClusterIP", f"{where}: Services stay ClusterIP")
        if doc["kind"] in POD_WORKLOADS:
            pod = pod_spec(doc)
            if api_client and label(doc) == api_client:
                pod = pod | {"automountServiceAccountToken": False}
            check_pod(where, pod, long_running=doc["kind"] in LONG_RUNNING,
                      root_init=bool(annotation(doc, ROOT_INIT_EXEMPTION)))
        check_stateless(where, doc)
    # Pod Security admission backs these rules up: restricted, or baseline
    # only for a namespace whose workload has a root-init exemption.
    workloads = [d for d in docs if d["kind"] in POD_WORKLOADS]
    for ns in of_kind(docs, "Namespace"):
        name = ns["metadata"]["name"]
        mine = [d for d in workloads if d["metadata"].get("namespace") == name]
        if not mine:
            continue
        wanted = "baseline" if any(annotation(d, ROOT_INIT_EXEMPTION) for d in mine) else "restricted"
        check((ns["metadata"].get("labels") or {}).get("pod-security.kubernetes.io/enforce") == wanted,
              f"{path} {label(ns)}: enforce Pod Security {wanted}")


def check_postgres(path):
    docs = render(path)
    for entry in sorted((ROOT / path / "app-databases").glob("*/kustomization.yaml")):
        docs += render(str(entry.parent.relative_to(ROOT)))
    cluster = of_kind(docs, "Cluster")[0]
    spec = cluster["spec"]
    where = f"PostgreSQL {path}"
    check(spec["instances"] == 1 or spec["affinity"].get("podAntiAffinityType") == "required",
          f"{where}: put each instance on its own node")
    check(annotation(cluster, "kustomize.toolkit.fluxcd.io/prune") == "disabled",
          f"{where}: Flux must never prune the Cluster (that deletes its data volume)")
    check(DIGEST.search(spec["imageName"]), f"{where}: pin imageName by digest")
    check(spec.get("enableSuperuserAccess") is not True, f"{where}: no network superuser login")
    check({"requests", "limits"} <= set(spec.get("resources", {})), f"{where}: set resource requests and limits")
    check(spec["affinity"]["nodeSelector"].get("homelab.example/local-storage") == "true",
          f"{where}: pin the instances to the local-storage nodes")
    storage = {d["metadata"]["name"]: d for d in of_kind(docs, "StorageClass")}.get(spec["storage"]["storageClass"])
    check(storage is not None and storage["reclaimPolicy"] == "Retain"
          and storage["volumeBindingMode"] == "WaitForFirstConsumer",
          f"{where}: its StorageClass must retain data on the node that holds it")

    roles = {r["spec"]["name"]: r["spec"] for r in of_kind(docs, "DatabaseRole")}
    hba = spec["postgresql"].get("pg_hba", [])
    for name, role in roles.items():
        # The role's own database first, then a reject for every other one.
        own = [d["spec"]["name"] for d in of_kind(docs, "Database") if d["spec"]["owner"] == name]
        allowed = [
            min((index for index, rule in enumerate(hba)
                 if rule in (f"host {db} {name} all scram-sha-256",
                             f"hostssl {db} {name} all scram-sha-256")), default=len(hba))
            for db in own
        ]
        check((allowed and f"host all {name} all reject" in hba
               and max(allowed) < hba.index(f"host all {name} all reject")),
              f"PostgreSQL role {name}: pg_hba must let it open only its own database")
        check(role.get("passwordSecret", {}).get("name"), f"PostgreSQL role {name}: password comes from a Secret")
        check(not role.get("superuser") and not role.get("createrole") and not role.get("bypassrls"),
              f"PostgreSQL role {name}: app roles get no admin privileges")
        check(role.get("databaseRoleReclaimPolicy", "retain") == "retain",
              f"PostgreSQL role {name}: removing it from Git must not drop it")
    for database in of_kind(docs, "Database"):
        db = database["spec"]
        check(db["owner"] in roles, f"PostgreSQL database {db['name']}: owner {db['owner']} needs a DatabaseRole")
        check(db.get("databaseReclaimPolicy", "retain") == "retain",
              f"PostgreSQL database {db['name']}: removing it from Git must not drop it")


def check_infrastructure_images(path):
    docs = render(path) + charts(path)
    containers = [(label(d), c) for kind in ("Deployment", "StatefulSet", "DaemonSet", "Job", "CronJob")
                  for d in of_kind(docs, kind)
                  for c in pod_spec(d).get("initContainers", []) + pod_spec(d)["containers"]]
    # Images that controllers start later, passed as flags (cert-manager's
    # HTTP-01 solver).
    images = [(where, image) for where, c in containers
              for image in [c["image"]] + [IMAGE_ARG.match(a)[1] for a in c.get("args", []) if IMAGE_ARG.match(a)]]
    # Images Envoy Gateway's controller starts: the proxies, their
    # shutdown-manager sidecar, and the rate limiter.
    for proxy in of_kind(docs, "EnvoyProxy"):
        deployment = proxy["spec"]["provider"]["kubernetes"].get("envoyDeployment", {})
        images.append((label(proxy), deployment.get("container", {}).get("image", "the default image")))
    for config in of_kind(docs, "ConfigMap"):
        if config["metadata"]["name"] == "envoy-gateway-config":
            settings = yaml.safe_load(config["data"]["envoy-gateway.yaml"])
            provider = settings["provider"]["kubernetes"]
            images.append((label(config), provider["shutdownManager"]["image"]))
            if "rateLimitDeployment" in provider:
                images.append((label(config), provider["rateLimitDeployment"]["container"]["image"]))
    for where, image in images:
        check(DIGEST.search(image), f"{path} {where}: pin {image} by digest")


# Kinds whose objects can hold credentials, or that describe access itself.
MCP_HIDDEN_KINDS = {"secrets", "configmaps", "serviceaccounts", "challenges", "orders"}
MCP_HIDDEN_GROUPS = re.compile(r"(^|\.)(kubevirt\.io|acme\.cert-manager\.io|rbac\.authorization\.k8s\.io)$")


def check_kubernetes_mcp(docs):
    """AI harnesses read the cluster through this Pod, so its role must stay read-only."""
    where = "Kubernetes MCP"
    roles, bindings = of_kind(docs, "ClusterRole"), of_kind(docs, "ClusterRoleBinding")
    check([r["metadata"]["name"] for r in roles] == ["kubernetes-mcp"] and not of_kind(docs, "Role")
          and len(bindings) == 1 and not of_kind(docs, "RoleBinding"),
          f"{where}: one ClusterRole and one ClusterRoleBinding, nothing else")
    for role in roles:
        check("aggregationRule" not in role and role.get("rules"), f"{where}: list the rules, never aggregate roles")
        for rule in role.get("rules") or []:
            resources, groups = set(rule.get("resources", [])), set(rule.get("apiGroups", []))
            check(set(rule["verbs"]) <= {"get", "list"} and "nonResourceURLs" not in rule,
                  f"{where}: allow only get and list")
            check("*" not in resources | groups, f"{where}: name every kind, no wildcards")
            check(not resources & MCP_HIDDEN_KINDS and not any(MCP_HIDDEN_GROUPS.search(g) for g in groups)
                  and not any("/" in r for r in resources),
                  f"{where}: no credentials, access rules, VMs or subresources such as pods/exec")
    for binding in bindings:
        check(binding["roleRef"] == {"apiGroup": "rbac.authorization.k8s.io", "kind": "ClusterRole",
                                     "name": "kubernetes-mcp"}
              and binding.get("subjects") == [{"kind": "ServiceAccount", "name": "kubernetes-mcp",
                                               "namespace": "kubernetes-mcp"}],
              f"{where}: bind only its own role to its own ServiceAccount")
    check([pod_spec(d).get("serviceAccountName") for d in of_kind(docs, "Deployment")] == ["kubernetes-mcp"],
          f"{where}: run one Deployment as its own ServiceAccount")


def check_twenty():
    docs = render("kubernetes/apps/twenty")
    workloads = of_kind(docs, "Deployment") + of_kind(docs, "StatefulSet")
    check({d["metadata"]["name"] for d in workloads} == {"twenty-server", "twenty-worker", "twenty-redis"}
          and all(d["spec"]["replicas"] == 1 for d in workloads)
          and not of_kind(docs, "Job") and not of_kind(docs, "CronJob"),
          "Twenty: run one server, worker and Redis replica")
    config = of_kind(docs, "ConfigMap")[0]["data"]
    check(config.get("IS_MULTIWORKSPACE_ENABLED") == "true"
          and config.get("IS_CONFIG_VARIABLES_IN_DB_ENABLED") == "false"
          and config.get("IS_WORKSPACE_CREATION_LIMITED_TO_SERVER_ADMINS") == "true",
          "Twenty: retain environment-controlled multi-workspace mode and restricted workspace creation")
    children = {d["metadata"]["name"]: d["spec"] for d in
                of_kind(render("kubernetes/clusters/public-edge"), "Kustomization")}
    check(children["twenty-database"].get("suspend") is False
          and children["twenty"].get("suspend") is False
          and "twenty-database" in {d["name"] for d in children["twenty"].get("dependsOn", [])},
          "Twenty: reconcile its database before starting the application")
    check(not any(d["metadata"]["name"] == "twenty" for d in
                  of_kind(render("kubernetes/databases/postgres"), "Database")),
          "Twenty: its database must have a separate Flux owner")
    database_docs = render("kubernetes/databases/postgres/app-databases/twenty")
    role = of_kind(database_docs, "DatabaseRole")[0]["spec"]
    database = of_kind(database_docs, "Database")[0]["spec"]
    check(role["name"] == database["name"] == database["owner"] == "twenty"
          and role.get("passwordSecret", {}).get("name") == "twenty-db-password"
          and role.get("login") is True,
          "Twenty: use its own login, password Secret and database")
    check(all(role.get(flag) is False for flag in
              ("superuser", "createdb", "createrole", "replication", "bypassrls", "inherit"))
          and role.get("inRoles") == [],
          "Twenty: no cluster privileges or memberships in other database roles")
    cluster = of_kind(render("kubernetes/databases/postgres"), "Cluster")[0]
    check(cluster["spec"]["postgresql"].get("pg_hba", [])[:2] == [
              "host twenty twenty all scram-sha-256", "host all twenty all reject"],
          "Twenty: authenticate only to its database, rejecting other database connections first")
    for deployment in of_kind(docs, "Deployment"):
        for container in pod_spec(deployment)["containers"]:
            sources = container.get("envFrom", [])
            check([s["secretRef"]["name"] for s in sources if "secretRef" in s]
                  == ["twenty-credentials"],
                  f"Twenty {label(deployment)}: use only its own application credentials Secret")


# Variables substituted from the cluster-settings Secret: by the root
# Kustomization in cluster roots, and in folders whose Flux Kustomization
# sets postBuild (names and addresses only).
CLUSTER_SETTINGS = ("${GIT_REPOSITORY_URL}", "${CONTAINER_REGISTRY}", "${DOCKER_HUB_REGISTRY}")
ROUTING_SETTINGS = ("${PRIVATE_ZONE}", "${POSTGRES_BACKUP_BUCKET}", "${POSTGRES_BACKUP_ENDPOINT}",
                    "${COMPOSE_HOST_ADDRESS}", "${POLICY_PROXY_DOMAIN}", "${SPEECH_HOST_ADDRESS}")


@cache
def substituted_folders():
    return {k["spec"]["path"].removeprefix("./")
            for cluster in folders("kubernetes/clusters")
            for k in of_kind(render(cluster), "Kustomization")
            if any((s["kind"], s["name"]) == ("Secret", "cluster-settings") for s in k["spec"].get("postBuild", {}).get("substituteFrom", []))}


def check_no_unresolved_variables(path):
    allowed = CLUSTER_SETTINGS if path.startswith("kubernetes/clusters/") else ()
    if path in substituted_folders():
        allowed = ROUTING_SETTINGS
    for doc in render(path):
        if annotation(doc, "kustomize.toolkit.fluxcd.io/substitute") == "disabled":
            continue
        text = yaml.safe_dump(doc)
        for variable in allowed:
            text = text.replace(variable, "")
        check("${" not in text, f"{path} {label(doc)}: unresolved ${{...}} variable")


def export_schemas(directory):
    docs = [d for path in ["kubernetes/schemas/flux-2.10.0-crds.yaml",
                           "kubernetes/infrastructure/flux-operator/operator.yaml",
                           "kubernetes/infrastructure/cloudnative-pg/operator.yaml",
                           "kubernetes/infrastructure/kubevirt/operator.yaml",
                           "kubernetes/infrastructure/cdi/operator.yaml",
                           "kubernetes/schemas/kubevirt-1.10.0-virtualmachine-crd.yaml"]
            for d in yaml.safe_load_all((ROOT / path).read_text())]
    docs += yaml.safe_load_all(download(*HELM_CONTROLLER_CRDS))
    docs += [d for path in folders("kubernetes/infrastructure") for d in charts(path)]
    for doc in docs:
        if doc and doc["kind"] == "CustomResourceDefinition":
            for version in doc["spec"]["versions"]:
                name = f'{doc["spec"]["names"]["kind"].lower()}_{version["name"]}.json'
                (directory / name).write_text(json.dumps(version["schema"]["openAPIV3Schema"]))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--export-schemas", type=Path, metavar="DIR")
    args = parser.parse_args()
    if args.export_schemas:
        export_schemas(args.export_schemas)
        return

    clusters = folders("kubernetes/clusters")
    workloads = folders("kubernetes/apps") + folders("kubernetes/databases") + folders("kubernetes/storage")
    check_k3s_configs()
    for cluster in clusters:
        check_flux_root(cluster)
    for path in workloads:
        check_workload_folder(path)
    for path in ("kubernetes/databases/postgres", "kubernetes/databases/private-home-postgres"):
        check_postgres(path)
    check_twenty()
    connector = "kubernetes/infrastructure/kubernetes-mcp"
    check_workload_folder(connector, api_client="Deployment/kubernetes-mcp")
    check_kubernetes_mcp(render(connector))
    for path in folders("kubernetes/infrastructure"):
        check_infrastructure_images(path)
    for entry in sorted((ROOT / "kubernetes").rglob("kustomization.yaml")):
        check_no_unresolved_variables(str(entry.parent.relative_to(ROOT)))

    if failures:
        print("\n".join(f"Kubernetes rule failed: {f}" for f in failures), file=sys.stderr)
        sys.exit(1)
    print("Kubernetes rules passed.")


if __name__ == "__main__":
    main()
