"""check-kubernetes.py's read-only rule for the Kubernetes MCP connector."""
import copy
import importlib.util
from pathlib import Path
import unittest
from unittest import mock

import yaml

ROOT = Path(__file__).resolve().parents[2]
SPEC = importlib.util.spec_from_file_location("check_kubernetes", ROOT / "scripts/check-kubernetes.py")
ck = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(ck)

DOCS = [doc for name in ("rbac.yaml", "workload.yaml") for doc in yaml.safe_load_all(
    (ROOT / "kubernetes/infrastructure/kubernetes-mcp" / name).read_text())]


class KubernetesMcpRole(unittest.TestCase):
    def failures(self, change=lambda role, binding: None):
        docs = copy.deepcopy(DOCS)
        change(ck.of_kind(docs, "ClusterRole")[0], ck.of_kind(docs, "ClusterRoleBinding")[0])
        ck.failures.clear()
        ck.check_kubernetes_mcp(docs)
        return list(ck.failures)

    def test_committed_role_passes(self):
        self.assertEqual(self.failures(), [])

    def test_unsafe_rules_fail(self):
        for group, resource, verb in [("", "pods", "delete"), ("", "pods", "*"), ("", "secrets", "get"),
                                      ("", "configmaps", "list"), ("", "pods/exec", "get"),
                                      ("", "*", "get"), ("*", "pods", "get"),
                                      ("kubevirt.io", "virtualmachines", "get"),
                                      ("snapshot.kubevirt.io", "virtualmachinesnapshots", "get"),
                                      ("acme.cert-manager.io", "challenges", "get"),
                                      ("rbac.authorization.k8s.io", "clusterroles", "list")]:
            with self.subTest(resource=resource, verb=verb):
                rule = {"apiGroups": [group], "resources": [resource], "verbs": [verb]}
                self.assertTrue(self.failures(lambda role, binding: role["rules"].append(rule)))

    def test_other_grants_fail(self):
        everyone = {"kind": "Group", "name": "system:authenticated", "apiGroup": "rbac.authorization.k8s.io"}
        for change in (
                lambda role, binding: binding["roleRef"].update(name="cluster-admin"),
                lambda role, binding: binding["subjects"].append(everyone),
                lambda role, binding: role.update(rules=[], aggregationRule={"clusterRoleSelectors": [{}]}),
                lambda role, binding: role.pop("rules"),
                lambda role, binding: role["metadata"].update(name="other")):
            self.assertTrue(self.failures(change))

    def test_extra_or_missing_objects_fail(self):
        for docs in (DOCS + [ck.of_kind(DOCS, "ClusterRoleBinding")[0]],
                     [d for d in DOCS if d["kind"] != "ClusterRole"],
                     [d for d in DOCS if d["kind"] != "Deployment"],
                     DOCS + [{"kind": "RoleBinding", "metadata": {"name": "extra"}}]):
            ck.failures.clear()
            ck.check_kubernetes_mcp(copy.deepcopy(docs))
            self.assertTrue(ck.failures)

    def test_only_the_named_workload_may_use_the_api(self):
        path = "kubernetes/infrastructure/kubernetes-mcp"
        for allowed, passes in (("Deployment/kubernetes-mcp", True), ("Deployment/other", False), (None, False)):
            with self.subTest(allowed=allowed), mock.patch.object(ck, "render", return_value=tuple(DOCS)):
                ck.failures.clear()
                ck.check_workload_folder(path, api_client=allowed)
                self.assertEqual(any("API token" in f for f in ck.failures), not passes)


if __name__ == "__main__":
    unittest.main()
