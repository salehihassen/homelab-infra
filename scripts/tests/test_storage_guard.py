#!/usr/bin/env python3
"""Unit tests for storage preflight guards, metrics attribution, and host configs."""

from __future__ import annotations

import importlib.machinery
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

REPO = Path(__file__).resolve().parents[2]
GUARD = REPO / "scripts" / "storage-guard.py"
STORAGE_DIR = REPO / "hosts" / "server-1" / "storage"
CAREER_OPS_BUILD = REPO / "hosts" / "server-1" / "career-ops" / "build.sh"
ARCHIVE_SYNC = REPO / "scripts" / "agent-archive-sync.sh"


def load_module(name: str, path: Path):
    loader = importlib.machinery.SourceFileLoader(name, str(path))
    spec = importlib.util.spec_from_loader(name, loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


class StorageGuardTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_shell_scripts_parse_and_daemon_json_valid(self):
        for script in (
            STORAGE_DIR / "install.sh",
            STORAGE_DIR / "infra-cache-maintain",
            CAREER_OPS_BUILD,
            ARCHIVE_SYNC,
        ):
            res = subprocess.run(["bash", "-n", str(script)], capture_output=True, text=True)
            self.assertEqual(res.returncode, 0, f"{script}: {res.stderr}")
        daemon = json.loads((STORAGE_DIR / "docker-daemon.json").read_text())
        self.assertTrue(daemon["builder"]["gc"]["enabled"])
        self.assertEqual(daemon["log-driver"], "json-file")
        self.assertIn("max-size", daemon["log-opts"])

    def test_unknown_estimate_refused_without_conservative_flag(self):
        res = subprocess.run(
            ["python3", str(GUARD), "check", "--target", str(self.root)],
            capture_output=True, text=True,
        )
        self.assertEqual(res.returncode, 2)
        self.assertIn("unknown", res.stderr.lower())

    def test_insufficient_space_refuses_copy_without_touching_dest(self):
        src = self.root / "src"
        src.mkdir()
        (src / "payload.bin").write_bytes(b"a" * 65536)
        dst = self.root / "dst"
        res = subprocess.run(
            ["python3", str(GUARD), "copy", "--reserve-gib", "999999", str(src), str(dst)],
            capture_output=True, text=True,
        )
        self.assertEqual(res.returncode, 1)
        self.assertIn("REFUSED", res.stderr)
        self.assertIn("shortfall", res.stderr)
        self.assertFalse(dst.exists())

    def test_normal_copy_and_build_pass_and_report_headroom(self):
        src = self.root / "src"
        src.mkdir()
        (src / "hello.txt").write_text("ok")
        dst = self.root / "dst"
        copy_res = subprocess.run(
            ["python3", str(GUARD), "copy", "--reserve-gib", "0", "--concurrent-buffer-gib", "0", str(src), str(dst)],
            capture_output=True, text=True,
        )
        self.assertEqual(copy_res.returncode, 0, copy_res.stderr)
        self.assertTrue((dst / "hello.txt").is_file())
        self.assertIn("copy-done", copy_res.stdout)

        build_res = subprocess.run(
            ["python3", str(GUARD), "build", "--docker-root", str(self.root),
             "--estimate-gib", "0", "--reserve-gib", "0", "--concurrent-buffer-gib", "0",
             "--", "true"],
            capture_output=True, text=True,
        )
        self.assertEqual(build_res.returncode, 0, build_res.stderr)
        self.assertIn("build-done", build_res.stdout)

    def test_storage_metrics_parses_docker_sizes_and_emits_prom_and_otlp(self):
        mod = load_module("infra_storage_metrics", STORAGE_DIR / "infra-storage-metrics")
        self.assertEqual(mod.parse_docker_size("10.5GB"), 10_500_000_000)
        self.assertEqual(mod.parse_docker_size("2GiB"), 2 * 1024**3)
        self.assertEqual(mod.parse_docker_size("512MB"), 512_000_000)

        fake_home = self.root / "home"
        (fake_home / ".t3" / "scratch" / "task1").mkdir(parents=True)
        (fake_home / ".t3" / "scratch" / "task1" / "f.bin").write_bytes(b"x" * 16384)
        textfile = self.root / "out" / "storage.prom"
        res = subprocess.run(
            ["python3", str(STORAGE_DIR / "infra-storage-metrics"),
             "--home", str(fake_home), "--host-label", "test-host",
             "--textfile", str(textfile), "--no-push", "--skip-docker"],
            capture_output=True, text=True,
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        prom = textfile.read_text()
        self.assertIn('host_storage_category_bytes{host="test-host",category="scratch",accounting="physical_single_fs"}', prom)
        payload = mod.build_otlp_payload({"scratch": 1024, "docker_images_logical": 2048}, "test-host", 1_000_000_000)
        dps = payload["resourceMetrics"][0]["scopeMetrics"][0]["metrics"][0]["gauge"]["dataPoints"]
        self.assertEqual(len(dps), 2)

    def test_all_server_1_compose_services_have_log_limits(self):
        import yaml
        for compose in sorted((REPO / "hosts" / "server-1").glob("*/compose.yaml")):
            doc = yaml.safe_load(compose.read_text()) or {}
            for name, svc in (doc.get("services") or {}).items():
                logging_cfg = svc.get("logging") or {}
                opts = logging_cfg.get("options") or {}
                self.assertIn("max-size", opts, f"{compose} service {name} missing logging.options.max-size")


if __name__ == "__main__":
    unittest.main()
