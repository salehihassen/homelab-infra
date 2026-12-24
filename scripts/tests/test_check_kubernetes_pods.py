"""check-kubernetes.py's Pod rules, including the root-init exemption."""
import copy
import importlib.util
from pathlib import Path
import unittest


ROOT = Path(__file__).resolve().parents[2]
SPEC = importlib.util.spec_from_file_location("check_kubernetes", ROOT / "scripts/check-kubernetes.py")
ck = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(ck)

IMAGE = "registry.example/app@sha256:" + "a" * 64
CONTAINER = {
    "name": "app",
    "image": IMAGE,
    "securityContext": {"allowPrivilegeEscalation": False, "readOnlyRootFilesystem": True,
                        "capabilities": {"drop": ["ALL"]}},
    "resources": {"requests": {}, "limits": {}},
    "readinessProbe": {},
    "livenessProbe": {},
}
POD = {
    "automountServiceAccountToken": False,
    "securityContext": {"runAsNonRoot": True, "seccompProfile": {"type": "RuntimeDefault"}},
    "containers": [CONTAINER],
}
# What Calibre-Web Automated needs: root init, writable root, a few capabilities.
ROOT_INIT_POD = copy.deepcopy(POD)
ROOT_INIT_POD["securityContext"] = {"seccompProfile": {"type": "RuntimeDefault"}}
ROOT_INIT_POD["containers"][0]["securityContext"] = {
    "allowPrivilegeEscalation": False, "readOnlyRootFilesystem": False,
    "capabilities": {"drop": ["ALL"], "add": ["CHOWN", "SETGID", "SETUID"]},
}


class PodRules(unittest.TestCase):
    def failures(self, pod, root_init=False):
        ck.failures.clear()
        ck.check_pod("test", pod, long_running=True, root_init=root_init)
        return list(ck.failures)

    def changed(self, pod, change):
        pod = copy.deepcopy(pod)
        change(pod)
        return pod

    def test_restricted_pod_passes(self):
        self.assertEqual(self.failures(POD), [])

    def test_root_init_pod_passes_only_with_the_exemption(self):
        self.assertEqual(self.failures(ROOT_INIT_POD, root_init=True), [])
        self.assertNotEqual(self.failures(ROOT_INIT_POD), [])

    def test_root_init_still_limits_capabilities(self):
        pod = self.changed(ROOT_INIT_POD, lambda p: p["containers"][0]["securityContext"]["capabilities"]
                           .update(add=["SYS_ADMIN"]))
        self.assertNotEqual(self.failures(pod, root_init=True), [])
        pod = self.changed(ROOT_INIT_POD, lambda p: p["containers"][0]["securityContext"].update(privileged=True))
        self.assertNotEqual(self.failures(pod, root_init=True), [])

    def test_init_containers_get_the_same_rules(self):
        pod = self.changed(POD, lambda p: p.update(initContainers=[{"name": "init", "image": "busybox"}]))
        self.assertNotEqual(self.failures(pod), [])
        init = {k: v for k, v in CONTAINER.items() if k not in ("readinessProbe", "livenessProbe")}
        pod = self.changed(POD, lambda p: p.update(initContainers=[dict(init, name="init")]))
        self.assertEqual(self.failures(pod), [])

    def test_containers_cannot_undo_the_pod_settings(self):
        for change in (
            lambda sc: sc.update(runAsNonRoot=False),
            lambda sc: sc.update(runAsUser=0),
            lambda sc: sc["capabilities"].update(add=["NET_RAW"]),
            lambda sc: sc.update(seccompProfile={"type": "Localhost"}),
        ):
            pod = self.changed(POD, lambda p: change(p["containers"][0]["securityContext"]))
            self.assertNotEqual(self.failures(pod), [], change)

    def test_pods_need_runtime_default_seccomp(self):
        pod = self.changed(POD, lambda p: p["securityContext"].pop("seccompProfile"))
        self.assertNotEqual(self.failures(pod), [])

    def test_no_host_namespaces(self):
        for key in ("hostNetwork", "hostPID", "hostIPC"):
            self.assertNotEqual(self.failures(self.changed(POD, lambda p: p.update({key: True}))), [], key)


if __name__ == "__main__":
    unittest.main()
