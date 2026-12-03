#!/usr/bin/env python3
"""Unit tests for backup staging mount checks, space preflight, and retry safety."""

from __future__ import annotations

import json
import os
from pathlib import Path
import sqlite3
import subprocess
import tempfile
import unittest

REPO = Path(__file__).resolve().parents[2]
PREFLIGHT = REPO / "backup" / "infra-backup-preflight.py"
BACKUP_SCRIPT = REPO / "backup" / "infra-backup"
INSTALL_SCRIPT = REPO / "hosts" / "server-1" / "backup" / "install.sh"


class BackupStagingTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.state = self.root / "state"
        self.state.mkdir(mode=0o700)
        self.stage = self.state / "staging"
        self.cache = self.root / "cache"
        self.cache.mkdir(mode=0o700)
        self.base_env = {
            **os.environ,
            "BACKUP_STATE_DIR": str(self.state),
            "RESTIC_CACHE_DIR": str(self.cache),
            "TMPDIR": str(self.root),
            "BACKUP_ROOT_CHECK_PATH": str(self.root),
            "BACKUP_PREFLIGHT_SKIP_DOCKER": "1",
            "BACKUP_ARCHIVE_DETACHED": "0",
            "BACKUP_STAGING_REQUIRE_MOUNT": "0",
            "BACKUP_STAGING_RESERVE_MIB": "1",
            "BACKUP_ROOT_RESERVE_MIB": "1",
            "BACKUP_CACHE_RESERVE_MIB": "1",
            "BACKUP_CONCURRENT_WRITER_BUFFER_MIB": "1",
        }

    def tearDown(self):
        self.tmp.cleanup()

    def run_tool(self, *args, env_overrides=None):
        env = {**self.base_env, **(env_overrides or {})}
        return subprocess.run(
            ["python3", str(PREFLIGHT), *args],
            env=env,
            capture_output=True,
            text=True,
        )

    def write_plan(self, extra=None):
        plan = {
            "sources": [],
            "sqlite": [],
            "sqlite_scan": [],
            "offline": [],
            "views": [],
            "excluded_paths": [],
            "local_image_names": [],
            "local_image_services": [],
            "postgres": {},
            "quiesce": {},
            "project": "opt",
            "save_images": [],
            "adapters": {},
            "volume_paths": {},
        }
        if extra:
            plan.update(extra)
        (self.stage / "plan.json").write_text(json.dumps(plan, indent=2) + "\n")
        (self.stage / "inventory").mkdir(exist_ok=True)

    def test_shell_scripts_parse(self):
        for script in (BACKUP_SCRIPT, INSTALL_SCRIPT):
            res = subprocess.run(["bash", "-n", str(script)], capture_output=True, text=True)
            self.assertEqual(res.returncode, 0, f"{script}: {res.stderr}")

    def test_require_mount_fails_closed_when_unmounted(self):
        self.stage.mkdir(mode=0o700)
        res = self.run_tool(
            "prepare-stage",
            str(self.stage),
            env_overrides={"BACKUP_STAGING_REQUIRE_MOUNT": "1"},
        )
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("not mounted", res.stderr)
        self.assertFalse((self.stage / ".run-meta.json").exists())

    def test_symlink_staging_rejected(self):
        target = self.root / "real-dir"
        target.mkdir()
        self.stage.symlink_to(target)
        res = self.run_tool("prepare-stage", str(self.stage))
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("symlink", res.stderr.lower())

    def test_foreign_files_fail_closed(self):
        self.stage.mkdir(mode=0o700)
        foreign = self.stage / "important-user-file.txt"
        foreign.write_text("do not delete")
        res = self.run_tool("prepare-stage", str(self.stage))
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("important-user-file.txt", res.stderr)
        self.assertTrue(foreign.exists())

    def test_preflight_estimates_and_refuses_insufficient_space(self):
        res = self.run_tool("prepare-stage", str(self.stage))
        self.assertEqual(res.returncode, 0, res.stderr)

        # Create real SQLite DB + WAL and an offline directory
        data_dir = self.root / "data"
        data_dir.mkdir()
        db = data_dir / "app.db"
        with sqlite3.connect(db) as conn:
            conn.execute("CREATE TABLE t (x BLOB)")
            conn.execute("INSERT INTO t VALUES (?)", (b"a" * 200_000,))
            conn.commit()
        offline = self.root / "offline"
        offline.mkdir()
        (offline / "blob.bin").write_bytes(b"b" * 300_000)

        self.write_plan({"sqlite": [str(db)], "offline": [str(offline)]})

        # Normal path passes
        ok = self.run_tool("preflight", str(self.stage))
        self.assertEqual(ok.returncode, 0, ok.stderr)
        report = json.loads((self.stage / "inventory" / "space-preflight.json").read_text())
        self.assertTrue(report["passed"])
        self.assertGreaterEqual(report["estimate"]["sqlite_bytes"], 200_000)
        self.assertGreaterEqual(report["estimate"]["offline_bytes"], 300_000)

        # Insufficient space path refuses early with actionable error
        fail_res = self.run_tool(
            "preflight",
            str(self.stage),
            env_overrides={"BACKUP_STAGING_RESERVE_MIB": "999999999"},
        )
        self.assertNotEqual(fail_res.returncode, 0)
        self.assertIn("backup preflight FAILED", fail_res.stderr)
        self.assertIn("shortfall", fail_res.stderr)

    def test_failure_archives_bounded_diagnostics_and_allows_retry(self):
        # Simulate multiple failed runs to verify bounded retention (keep=2)
        for idx in range(3):
            res = self.run_tool("prepare-stage", str(self.stage))
            self.assertEqual(res.returncode, 0, res.stderr)
            self.write_plan()
            (self.stage / "archived-state").mkdir(exist_ok=True)
            (self.stage / "archived-state" / "offline-state.tar").write_bytes(b"x" * 1024 * 64)
            (self.stage / "lost+found").mkdir(exist_ok=True)
            fin = self.run_tool(
                "finalize",
                str(self.stage),
                "interrupted" if idx == 1 else "failed",
                "143" if idx == 1 else "1",
                env_overrides={"BACKUP_FAILED_DIAG_KEEP": "2"},
            )
            self.assertEqual(fin.returncode, 0, fin.stderr)
            # Bulk payload cleaned, lost+found preserved
            self.assertFalse((self.stage / "archived-state").exists())
            self.assertTrue((self.stage / "lost+found").exists())

        diag_root = self.state / "failed-diagnostics"
        bundles = sorted(p for p in diag_root.iterdir() if p.is_dir())
        self.assertEqual(len(bundles), 2)
        for bundle in bundles:
            self.assertTrue((bundle / ".run-meta.json").is_file())
            self.assertTrue((bundle / "plan.json").is_file())
            self.assertTrue((bundle / "staging-tree.txt").is_file())
            self.assertTrue((bundle / "space-snapshot.json").is_file())
            self.assertFalse((bundle / "archived-state").exists())

        # Next run succeeds cleanly without stale-directory deadlock
        retry = self.run_tool("prepare-stage", str(self.stage))
        self.assertEqual(retry.returncode, 0, retry.stderr)
        self.assertTrue((self.stage / ".run-meta.json").is_file())

    def test_crash_recovery_archives_orphaned_staging_under_lock(self):
        res = self.run_tool("prepare-stage", str(self.stage))
        self.assertEqual(res.returncode, 0, res.stderr)
        self.write_plan()
        (self.stage / "databases").mkdir(exist_ok=True)
        (self.stage / "databases" / "partial.dump").write_bytes(b"partial")

        # Simulate SIGKILL: finalize never ran; next prepare-stage recovers cleanly
        rec = self.run_tool("prepare-stage", str(self.stage))
        self.assertEqual(rec.returncode, 0, rec.stderr)
        self.assertIn("Recovered stale staging", rec.stdout)
        self.assertFalse((self.stage / "databases").exists())
        bundles = list((self.state / "failed-diagnostics").iterdir())
        self.assertEqual(len(bundles), 1)
        self.assertIn("recovered", bundles[0].name)

    def test_measure_and_success_finalize_record_before_peak_after(self):
        self.assertEqual(self.run_tool("prepare-stage", str(self.stage)).returncode, 0)
        self.write_plan()
        self.assertEqual(self.run_tool("preflight", str(self.stage)).returncode, 0)
        (self.stage / "databases").mkdir(exist_ok=True)
        (self.stage / "databases" / "db.dump").write_bytes(b"z" * 100_000)
        self.assertEqual(self.run_tool("measure", str(self.stage), "peak").returncode, 0)
        self.assertTrue((self.stage / "inventory" / "space-metrics.json").is_file())
        self.assertEqual(self.run_tool("finalize", str(self.stage), "success", "0").returncode, 0)
        self.assertFalse(self.stage.exists())
        metrics = json.loads((self.state / "last-space-metrics.json").read_text())
        self.assertEqual(metrics["status"], "success")
        self.assertIn("before", metrics["phases"])
        self.assertIn("peak", metrics["phases"])
        self.assertIn("after", metrics["phases"])
        self.assertGreaterEqual(metrics["peak_staging_bytes"], 100_000)


if __name__ == "__main__":
    unittest.main()
