#!/usr/bin/env python3
"""Unit tests for backup staging mount checks, space preflight, and retry safety."""

from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
import signal
import sqlite3
import subprocess
import tempfile
import time
import unittest
from unittest import mock

REPO = Path(__file__).resolve().parents[2]
PREFLIGHT = REPO / "backup" / "infra-backup-preflight.py"
BACKUP_SCRIPT = REPO / "backup" / "infra-backup"
INSTALL_SCRIPT = REPO / "hosts" / "server-1" / "backup" / "install.sh"


def load_preflight_module():
    spec = importlib.util.spec_from_file_location("infra_backup_preflight", PREFLIGHT)
    mod = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(mod)
    return mod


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

    def test_container_mode_ignores_small_tmpfs_tmp(self):
        mod = load_preflight_module()
        self.stage.mkdir(mode=0o700)
        fake_usage = mock.Mock(total=50 * mod.GIB, used=10 * mod.GIB, free=40 * mod.GIB)
        small_tmp = mock.Mock(total=128 * mod.MIB, used=0, free=128 * mod.MIB)
        orig_disk_usage = mod.shutil.disk_usage

        def disk_usage_side_effect(p):
            return small_tmp if str(p) == "/tmp" else fake_usage

        env = {
            "BACKUP_CONTAINER": "1",
            "BACKUP_STATE_DIR": str(self.state),
            "RESTIC_CACHE_DIR": str(self.cache),
            "BACKUP_STAGING_RESERVE_MIB": "4096",
            "BACKUP_TEMP_RESERVE_MIB": "1024",
            "BACKUP_CONCURRENT_WRITER_BUFFER_MIB": "1024",
        }
        with mock.patch.dict(os.environ, env, clear=False):
            os.environ.pop("TMPDIR", None)
            with mock.patch.object(mod.shutil, "disk_usage", side_effect=disk_usage_side_effect):
                reports, errors = mod.evaluate_filesystems(self.stage, payload_bytes=2 * mod.GIB)
        self.assertEqual(errors, [])
        self.assertNotIn("temp", [r for rep in reports for r in rep["roles"]])
        self.assertNotIn("root", [r for rep in reports for r in rep["roles"]])
        self.assertIsNotNone(orig_disk_usage)

    def test_unwritable_diagnostics_and_invalid_keep_still_clean_and_retry(self):
        # Invalid env rejected up front in prepare-stage
        bad_keep = self.run_tool("prepare-stage", str(self.stage), env_overrides={"BACKUP_FAILED_DIAG_KEEP": "abc"})
        self.assertNotEqual(bad_keep.returncode, 0)
        bad_mult = self.run_tool("prepare-stage", str(self.stage), env_overrides={"BACKUP_ESTIMATE_MULTIPLIER": "nan"})
        self.assertNotEqual(bad_mult.returncode, 0)

        # Stage payload, make failed-diagnostics unwritable (file blocking mkdir), finalize must still clean
        self.assertEqual(self.run_tool("prepare-stage", str(self.stage)).returncode, 0)
        self.write_plan()
        (self.stage / "archived-state").mkdir(exist_ok=True)
        (self.stage / "archived-state" / "big.tar").write_bytes(b"x" * 4096)
        diag_blocker = self.state / "failed-diagnostics"
        diag_blocker.write_text("blocks mkdir")

        fin = self.run_tool(
            "finalize", str(self.stage), "failed", "1",
            env_overrides={"BACKUP_FAILED_DIAG_KEEP": "abc"},
        )
        self.assertEqual(fin.returncode, 0, fin.stderr)
        self.assertFalse((self.stage / "archived-state").exists())
        metrics = json.loads((self.state / "last-space-metrics.json").read_text())
        self.assertIn("diagnostics_error", metrics)

        # Recovery prepare-stage also cleans even if diagnostics still cannot be written
        self.stage.mkdir(mode=0o700, exist_ok=True)
        (self.stage / "databases").mkdir(exist_ok=True)
        (self.stage / "databases" / "stale.dump").write_bytes(b"y" * 1024)
        rec = self.run_tool("prepare-stage", str(self.stage))
        self.assertEqual(rec.returncode, 0, rec.stderr)
        self.assertFalse((self.stage / "databases").exists())

    def test_measure_accounts_for_remaining_payload_and_peak_allows_dedicated_staging(self):
        mod = load_preflight_module()
        self.assertEqual(self.run_tool("prepare-stage", str(self.stage)).returncode, 0)
        self.write_plan()
        # Seed metrics with 10 GiB estimated peak
        (self.state / "last-space-metrics.json").write_text(json.dumps({
            "estimate": {"estimated_peak_bytes": 10 * mod.GIB},
            "phases": {},
            "peak_staging_bytes": 0,
        }))
        # Separate devices: staging has 6 GiB free (less than 10 GiB remaining + 4 GiB reserve -> fail after_db_sqlite)
        # but at peak staging has 1 GiB free (dedicated staging reserve skipped -> pass peak!)
        orig_stat = Path.stat

        def fake_stat(p, *a, **kw):
            real = orig_stat(p, *a, **kw)
            st = mock.Mock(wraps=real)
            st.st_mode = real.st_mode
            st.st_size = real.st_size
            st.st_dev = 101 if p == self.stage else 202
            return st

        def fake_usage(free_stg):
            def _u(p):
                if p == self.stage:
                    return mock.Mock(total=30 * mod.GIB, used=30 * mod.GIB - free_stg, free=free_stg)
                return mock.Mock(total=100 * mod.GIB, used=20 * mod.GIB, free=80 * mod.GIB)
            return _u

        env = {
            **self.base_env,
            "BACKUP_STAGING_RESERVE_MIB": "4096",
            "BACKUP_CONCURRENT_WRITER_BUFFER_MIB": "1024",
            "BACKUP_ROOT_RESERVE_MIB": "4096",
            "BACKUP_CACHE_RESERVE_MIB": "1024",
            "BACKUP_TEMP_RESERVE_MIB": "1024",
        }
        with mock.patch.dict(os.environ, env, clear=False):
            with mock.patch.object(Path, "stat", fake_stat), \
                 mock.patch.object(mod.shutil, "disk_usage", side_effect=fake_usage(6 * mod.GIB)):
                with self.assertRaises(SystemExit):
                    mod.measure(self.stage, "after_db_sqlite")
            with mock.patch.object(Path, "stat", fake_stat), \
                 mock.patch.object(mod.shutil, "disk_usage", side_effect=fake_usage(1 * mod.GIB)):
                mod.measure(self.stage, "peak")

    def test_diagnostics_10mib_cap_skips_oversized_inventory(self):
        self.assertEqual(self.run_tool("prepare-stage", str(self.stage)).returncode, 0)
        self.write_plan()
        (self.stage / "inventory" / "huge.txt").write_bytes(b"a" * (11 * 1024 * 1024))
        (self.stage / "inventory" / "small.txt").write_text("ok\n")
        fin = self.run_tool("finalize", str(self.stage), "failed", "1")
        self.assertEqual(fin.returncode, 0, fin.stderr)
        bundles = list((self.state / "failed-diagnostics").iterdir())
        self.assertEqual(len(bundles), 1)
        self.assertFalse((bundles[0] / "inventory" / "huge.txt").exists())
        self.assertTrue((bundles[0] / "inventory" / "small.txt").is_file())
        total = sum(p.stat().st_size for p in bundles[0].rglob("*") if p.is_file())
        self.assertLess(total, 10 * 1024 * 1024)

    def test_dedicated_mount_and_mountinfo_detection(self):
        mod = load_preflight_module()
        self.stage.mkdir(mode=0o700)
        stage_res = str(self.stage.resolve())
        parent_res = str(self.stage.resolve().parent)
        mi_file = self.root / "mountinfo"

        # Distinct LVM LV mount passes
        mi_file.write_text(
            f"20 1 252:0 / / rw - ext4 /dev/mapper/root rw\n"
            f"30 20 252:1 / {stage_res} rw - ext4 /dev/mapper/vg-lv_staging rw\n"
        )
        self.assertTrue(mod._mountinfo_is_dedicated(self.stage, mi_file))

        # Btrfs subvolume sharing the same backing device fails
        mi_file.write_text(
            f"20 1 0:30 /@ / rw - btrfs /dev/nvme0n1p2 rw\n"
            f"30 20 0:31 /@staging {stage_res} rw - btrfs /dev/nvme0n1p2 rw\n"
        )
        self.assertFalse(mod._mountinfo_is_dedicated(self.stage, mi_file))

        # Bind mount of same device fails
        mi_file.write_text(
            f"20 1 252:0 / {parent_res} rw - ext4 /dev/mapper/root rw\n"
            f"30 20 252:0 /sub {stage_res} rw - ext4 /dev/mapper/root rw\n"
        )
        self.assertFalse(mod._mountinfo_is_dedicated(self.stage, mi_file))

        # Happy path through is_dedicated_mount
        orig_stat = Path.stat

        def fake_mount_stat(p, *a, **kw):
            real = orig_stat(p, *a, **kw)
            st = mock.Mock(wraps=real)
            st.st_mode = real.st_mode
            st.st_dev = 99 if p == self.stage else 1
            return st

        with mock.patch.object(mod.os.path, "ismount", return_value=True), \
             mock.patch.object(mod, "_mountinfo_is_dedicated", return_value=True), \
             mock.patch.object(Path, "stat", fake_mount_stat):
            self.assertTrue(mod.is_dedicated_mount(self.stage))

    def test_shell_lifecycle_prepare_fail_and_sigterm_chown(self):
        tool_dir = self.root / "tools"
        tool_dir.mkdir()
        fake_bin = self.root / "bin"
        fake_bin.mkdir()
        chown_log = self.root / "chown.log"
        # Copy infra-backup with root EUID check bypassed for unprivileged unit test
        script_text = BACKUP_SCRIPT.read_text().replace(
            '[[ ${EUID} -eq 0 ]] || { echo "This backup must run as root." >&2; exit 1; }',
            ": # root check bypassed in unit test",
        )
        runner = tool_dir / "infra-backup"
        runner.write_text(script_text)
        runner.chmod(0o755)
        (tool_dir / "infra-backup-preflight.py").symlink_to(PREFLIGHT)

        # Stub declared helper: plan writes plan.json; dump-postgres sleeps so SIGTERM hits capture()
        marker = self.root / "dump-started"
        declared = tool_dir / "infra-backup-declared.py"
        declared.write_text(
            "#!/usr/bin/env python3\n"
            "import json, pathlib, sys, time\n"
            "cmd, stage = sys.argv[1], pathlib.Path(sys.argv[2])\n"
            "if cmd == 'plan':\n"
            "    (stage / 'plan.json').write_text(json.dumps({'sources':[],'sqlite':[],'sqlite_scan':[],'offline':[],'postgres':{},'quiesce':{},'excluded_paths':[],'local_image_names':[],'local_image_services':[],'project':'opt'}))\n"
            "elif cmd == 'dump-postgres':\n"
            f"    pathlib.Path({str(marker)!r}).write_text('started')\n"
            "    (stage / 'databases' / 'partial.dump').write_bytes(b'x' * 2048)\n"
            "    time.sleep(30)\n"
        )
        declared.chmod(0o755)

        for cmd in ("docker", "rclone", "restic"):
            p = fake_bin / cmd
            p.write_text("#!/usr/bin/env bash\nexit 0\n")
            p.chmod(0o755)
        chown_stub = fake_bin / "chown"
        chown_stub.write_text(f"#!/usr/bin/env bash\necho \"$*\" >> {str(chown_log)!r}\n")
        chown_stub.chmod(0o755)

        pw = self.root / "pw"
        pw.write_text("secret")
        rc = self.root / "rclone.conf"
        rc.write_text("")
        infra = self.root / "infra"
        (infra / "hosts" / "server-2").mkdir(parents=True)

        env = {
            **self.base_env,
            "PATH": f"{fake_bin}:{os.environ['PATH']}",
            "RESTIC_REPOSITORY": "local",
            "RESTIC_PASSWORD_FILE": str(pw),
            "RCLONE_CONFIG": str(rc),
            "BACKUP_HOST": "server-2",
            "INFRA_DIR": str(infra),
            "INFRA_HOST": "server-2",
            "BACKUP_OWNER_UID": "1000",
            "BACKUP_OWNER_GID": "1000",
        }

        # 1) prepare-stage failure must NOT run finalize (no failed-diagnostics)
        fail_run = subprocess.run(
            ["bash", str(runner)],
            env={**env, "BACKUP_STAGING_REQUIRE_MOUNT": "1"},
            capture_output=True, text=True,
        )
        self.assertNotEqual(fail_run.returncode, 0)
        self.assertFalse((self.state / "failed-diagnostics").exists())

        # 2) SIGTERM under capture() runs finalize interrupted 143, cleans payload, and chowns state
        proc = subprocess.Popen(["bash", str(runner)], env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        deadline = time.time() + 10
        while not marker.exists() and time.time() < deadline:
            time.sleep(0.05)
        self.assertTrue(marker.exists(), "dump-postgres stub did not start")
        proc.send_signal(signal.SIGTERM)
        out, err = proc.communicate(timeout=15)
        self.assertEqual(proc.returncode, 143, f"stdout={out} stderr={err}")
        self.assertFalse((self.stage / "databases").exists())
        bundles = list((self.state / "failed-diagnostics").iterdir())
        self.assertEqual(len(bundles), 1)
        self.assertIn("interrupted", bundles[0].name)
        chown_entries = chown_log.read_text()
        self.assertIn("failed-diagnostics", chown_entries)
        self.assertIn("last-space-metrics.json", chown_entries)


if __name__ == "__main__":
    unittest.main()
