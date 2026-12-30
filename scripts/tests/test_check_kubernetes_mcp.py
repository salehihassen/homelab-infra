"""check-kubernetes.py's read-only rule for the Kubernetes MCP connector."""
import copy
import importlib.util
from pathlib import Path
import unittest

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
                                      ("kubevirt.io", "virtualmachines", "get")]:
            with self.subTest(resource=resource, verb=verb):
                rule = {"apiGroups": [group], "resources": [resource], "verbs": [verb]}
                self.assertTrue(self.failures(lambda role, binding: role["rules"].append(rule)))

    def test_broader_binding_fails(self):
        self.assertTrue(self.failures(lambda role, binding: binding["roleRef"].update(name="cluster-admin")))


if __name__ == "__main__":
    unittest.main()
