#!/usr/bin/env python3
"""Unit tests for storage preflight guards, metrics attribution, and host configs."""

from __future__ import annotations

import importlib.machinery
import importlib.util
import json
import os
from pathlib import Path
import pwd
import subprocess
import tempfile
import unittest
from unittest import mock

REPO = Path(__file__).resolve().parents[2]
GUARD = REPO / "scripts" / "storage-guard.py"
STORAGE_DIR = REPO / "hosts" / "server-1" / "storage"
MERGE_DAEMON = STORAGE_DIR / "merge-docker-daemon.py"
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
        # Ensure any chmod-000 test dirs can be cleaned up
        for p in self.root.rglob("*"):
            if p.is_dir():
                try:
                    p.chmod(0o700)
                except OSError:
                    pass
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

    def test_unknown_estimate_and_invalid_inputs_refused(self):
        for extra in (
            [],
            ["--estimate-gib", "1", "--reserve-gib", "-1"],
            ["--estimate-gib", "1", "--reserve-gib", "nan"],
            ["--estimate-gib", "1", "--multiplier", "0"],
            ["--estimate-gib", "-5"],
        ):
            res = subprocess.run(
                ["python3", str(GUARD), "check", "--target", str(self.root), *extra],
                capture_output=True, text=True,
            )
            self.assertEqual(res.returncode, 2, f"args={extra} stdout={res.stdout} stderr={res.stderr}")

        no_cmd = subprocess.run(
            ["python3", str(GUARD), "build", "--docker-root", str(self.root), "--estimate-gib", "0"],
            capture_output=True, text=True,
        )
        self.assertEqual(no_cmd.returncode, 2)

    def test_walk_handles_symlinks_nested_mounts_and_refuses_unreadable(self):
        mod = load_module("storage_guard", GUARD)
        tree = self.root / "tree"
        tree.mkdir()
        (tree / "file.bin").write_bytes(b"a" * 8192)
        nested = tree / "nested_mount"
        nested.mkdir()
        (nested / "big.bin").write_bytes(b"b" * 65536)
        link = self.root / "link"
        link.symlink_to(tree / "file.bin")

        # Symlink source returns small link size without following target
        self.assertLess(mod.walk_same_fs_bytes(link), 1024)

        # Nested mount (different st_dev) is excluded to match cp -ax / rsync -ax
        orig_lstat = Path.lstat

        def fake_lstat(p, *a, **kw):
            real = orig_lstat(p, *a, **kw)
            if p == nested:
                st = mock.Mock(wraps=real)
                st.st_mode = real.st_mode
                st.st_size = real.st_size
                st.st_blocks = real.st_blocks
                st.st_dev = real.st_dev + 999
                return st
            return real

        with mock.patch.object(Path, "lstat", fake_lstat):
            sz = mod.walk_same_fs_bytes(tree)
        self.assertGreaterEqual(sz, 8192)
        self.assertLess(sz, 65536)

        # Unreadable subdirectory fails closed (exit 2) when not root
        if os.geteuid() != 0:
            secret_dir = tree / "locked"
            secret_dir.mkdir()
            (secret_dir / "hidden.bin").write_bytes(b"c" * 4096)
            secret_dir.chmod(0o000)
            res = subprocess.run(
                ["python3", str(GUARD), "check", "--target", str(self.root), "--source", str(tree)],
                capture_output=True, text=True,
            )
            secret_dir.chmod(0o700)
            self.assertEqual(res.returncode, 2)
            self.assertIn("incomplete source measurement", res.stderr)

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

    def test_copy_json_and_wrapped_failure_exit_code(self):
        src = self.root / "src"
        src.mkdir()
        (src / "hello.txt").write_text("ok")
        dst = self.root / "dst"
        copy_res = subprocess.run(
            ["python3", str(GUARD), "copy", "--json", "--reserve-gib", "0", "--concurrent-buffer-gib", "0", str(src), str(dst)],
            capture_output=True, text=True,
        )
        self.assertEqual(copy_res.returncode, 0, copy_res.stderr)
        self.assertTrue((dst / "hello.txt").is_file())
        parsed = json.loads(copy_res.stdout)
        self.assertIn("preflight", parsed)
        self.assertIn("postcheck", parsed)
        self.assertIn("delta_bytes", parsed)

        # Failing wrapped build exits 3 (distinct from 1=REFUSED and 2=bad args) with no Python traceback
        fail_build = subprocess.run(
            ["python3", str(GUARD), "build", "--docker-root", str(self.root),
             "--estimate-gib", "0", "--reserve-gib", "0", "--concurrent-buffer-gib", "0",
             "--", "false"],
            capture_output=True, text=True,
        )
        self.assertEqual(fail_build.returncode, 3)
        self.assertNotIn("Traceback", fail_build.stderr)
        self.assertIn("FAILED", fail_build.stderr)

    def test_merge_docker_daemon_safety(self):
        desired = STORAGE_DIR / "docker-daemon.json"
        existing = self.root / "daemon.json"

        # Preserves builder.features and deep-merges builder.gc
        existing.write_text(json.dumps({
            "live-restore": True,
            "builder": {"features": {"buildkit": True}, "gc": {"customKey": "keep"}},
        }))
        ok = subprocess.run(["python3", str(MERGE_DAEMON), str(existing), str(desired)], capture_output=True, text=True)
        self.assertEqual(ok.returncode, 0, ok.stderr)
        merged = json.loads(ok.stdout)
        self.assertTrue(merged["live-restore"])
        self.assertTrue(merged["builder"]["features"]["buildkit"])
        self.assertEqual(merged["builder"]["gc"]["customKey"], "keep")
        self.assertEqual(merged["builder"]["gc"]["defaultKeepStorage"], "12GB")

        # Refuses different log-driver without --force-log-driver
        existing.write_text(json.dumps({"log-driver": "journald"}))
        refused = subprocess.run(["python3", str(MERGE_DAEMON), str(existing), str(desired)], capture_output=True, text=True)
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn("--force-log-driver", refused.stderr)

        forced = subprocess.run(
            ["python3", str(MERGE_DAEMON), "--force-log-driver", str(existing), str(desired)],
            capture_output=True, text=True,
        )
        self.assertEqual(forced.returncode, 0, forced.stderr)
        self.assertEqual(json.loads(forced.stdout)["log-driver"], "json-file")

        # Rejects invalid existing JSON clearly
        existing.write_text("{broken json")
        bad = subprocess.run(["python3", str(MERGE_DAEMON), str(existing), str(desired)], capture_output=True, text=True)
        self.assertNotEqual(bad.returncode, 0)
        self.assertIn("invalid existing config", bad.stderr)

    def test_storage_metrics_otlp_scrape_errors_and_log_race(self):
        mod = load_module("infra_storage_metrics", STORAGE_DIR / "infra-storage-metrics")
        self.assertEqual(mod.parse_docker_size("10.5GB"), 10_500_000_000)
        self.assertEqual(mod.parse_docker_size("2GiB"), 2 * 1024**3)
        self.assertEqual(mod.parse_docker_size("512MB"), 512_000_000)

        # du failure / timeout returns None (not 0), so category is omitted and scrape_error=1
        fake_home = self.root / "home"
        scratch = fake_home / ".t3" / "scratch" / "task1"
        scratch.mkdir(parents=True)
        (scratch / "f.bin").write_bytes(b"x" * 16384)
        with mock.patch.object(mod.subprocess, "run", side_effect=subprocess.TimeoutExpired(cmd=["du"], timeout=1)):
            vals, errs = mod.collect_categories(fake_home, root_path=self.root, skip_docker=True)
        self.assertNotIn("scratch", vals)
        self.assertEqual(errs["scratch"], 1)

        # Rotating docker log FileNotFoundError during lstat does not crash docker_logs_bytes
        cdir = self.root / "containers" / "cid1"
        cdir.mkdir(parents=True)
        good_log = cdir / "good-json.log"
        vanished_log = cdir / "vanished-json.log"
        good_log.write_bytes(b"z" * 4096)
        vanished_log.write_bytes(b"z" * 4096)
        orig_lstat = Path.lstat

        def race_lstat(p, *a, **kw):
            if p == vanished_log:
                raise FileNotFoundError("rotated away")
            return orig_lstat(p, *a, **kw)

        with mock.patch.object(Path, "lstat", race_lstat):
            total = mod.docker_logs_bytes(self.root / "containers", self.root.stat().st_dev)
        self.assertGreaterEqual(total, 4096)

        # Dedicated staging omitted when on root_dev, emitted as physical_other_fs when on another dev
        stg = self.root / "staging"
        stg.mkdir()
        (stg / "part.bin").write_bytes(b"y" * 4096)
        vals_same, _ = mod.collect_categories(fake_home, root_path=self.root, skip_docker=True, staging_path=stg)
        self.assertNotIn("backup_staging_dedicated", vals_same)

        def other_dev_lstat(p, *a, **kw):
            real = orig_lstat(p, *a, **kw)
            if p == stg:
                st = mock.Mock(wraps=real)
                st.st_mode = real.st_mode
                st.st_blocks = real.st_blocks
                st.st_dev = real.st_dev + 777
                return st
            return real

        with mock.patch.object(Path, "lstat", other_dev_lstat):
            vals_diff, _ = mod.collect_categories(fake_home, root_path=self.root, skip_docker=True, staging_path=stg)
        self.assertIn("backup_staging_dedicated", vals_diff)
        self.assertEqual(mod.accounting_for("backup_staging_dedicated"), "physical_other_fs")

        # OTLP payload exports category_bytes, scrape_error, and timestamp_seconds
        payload = mod.build_otlp_payload(
            {"scratch": 1024, "backup_staging_dedicated": 4096, "docker_images_logical": 2048},
            {"scratch": 0, "media_root": 1},
            "test-host",
            1_700_000_000_000_000_000,
        )
        metrics = {m["name"]: m for m in payload["resourceMetrics"][0]["scopeMetrics"][0]["metrics"]}
        self.assertEqual(set(metrics), {
            "host_storage_category_bytes",
            "host_storage_category_scrape_error",
            "host_storage_metrics_timestamp_seconds",
        })
        self.assertEqual(len(metrics["host_storage_category_bytes"]["gauge"]["dataPoints"]), 3)
        self.assertEqual(len(metrics["host_storage_category_scrape_error"]["gauge"]["dataPoints"]), 2)
        self.assertEqual(metrics["host_storage_metrics_timestamp_seconds"]["gauge"]["dataPoints"][0]["asDouble"], 1_700_000_000.0)

    def test_agent_archive_sync_guard_fail_closed_and_incremental(self):
        fake_bin = self.root / "bin"
        fake_bin.mkdir()
        rsync_calls = self.root / "rsync.calls"
        home = self.root / "home"
        (home / ".claude" / "projects").mkdir(parents=True)
        (home / ".claude" / "projects" / "s1.jsonl").write_bytes(b"x" * 2048)

        # Stub rsync: dry-run reports 1024 bytes transferred; real run logs itself
        (fake_bin / "rsync").write_text(
            "#!/usr/bin/env bash\n"
            f"echo \"$*\" >> {str(rsync_calls)!r}\n"
            "if [[ \"$*\" == *\"--stats\"* ]]; then\n"
            "  echo 'Total transferred file size: 1,024 bytes'\n"
            "fi\n"
        )
        (fake_bin / "rsync").chmod(0o755)

        ssh_stub = fake_bin / "ssh"
        base_env = {
            **os.environ,
            "PATH": f"{fake_bin}:{os.environ['PATH']}",
            "HOME": str(home),
            "ARCHIVE_SYNC_RESERVE_GIB": "50",
        }

        # 1) Fractional reserve rejected (exit 2)
        frac = subprocess.run(
            ["bash", str(ARCHIVE_SYNC), "--target", "u@host", "--host-label", "h1"],
            env={**base_env, "ARCHIVE_SYNC_RESERVE_GIB": "0.5"},
            capture_output=True, text=True,
        )
        self.assertEqual(frac.returncode, 2)

        # 2) Empty/unparseable ssh df output FAILS CLOSED (exit 1, real rsync not run)
        ssh_stub.write_text("#!/usr/bin/env bash\nexit 0\n")
        ssh_stub.chmod(0o755)
        empty_df = subprocess.run(
            ["bash", str(ARCHIVE_SYNC), "--target", "u@host", "--host-label", "h1"],
            env=base_env, capture_output=True, text=True,
        )
        self.assertEqual(empty_df.returncode, 1)
        self.assertIn("REFUSED", empty_df.stderr)
        self.assertNotIn("rsync -ax ", rsync_calls.read_text())

        # 3) Sufficient free space (60 GiB) passes and runs rsync -ax
        rsync_calls.unlink()
        ssh_stub.write_text("#!/usr/bin/env bash\necho 'Filesystem 1024-blocks Used Available Capacity Mounted on'\necho '/dev/root 100000000 30000000 62914560 35% /'\n")
        ssh_stub.chmod(0o755)
        ok = subprocess.run(
            ["bash", str(ARCHIVE_SYNC), "--target", "u@host", "--host-label", "h1"],
            env=base_env, capture_output=True, text=True,
        )
        self.assertEqual(ok.returncode, 0, ok.stderr)
        self.assertIn("-ax --mkpath", rsync_calls.read_text())

    def test_install_sh_root_idempotency_backup_placement_and_preflight_daemon_validation(self):
        fake_root = self.root / "sysroot"
        user = pwd.getpwuid(os.getuid()).pw_name

        # Invalid existing daemon.json aborts BEFORE installing any files
        (fake_root / "etc" / "docker").mkdir(parents=True)
        (fake_root / "etc" / "docker" / "daemon.json").write_text("{invalid")
        bad = subprocess.run(
            ["bash", str(STORAGE_DIR / "install.sh"), "--user", user, "--host-label", "test-h", "--root", str(fake_root)],
            capture_output=True, text=True,
        )
        self.assertNotEqual(bad.returncode, 0)
        self.assertFalse((fake_root / "etc" / "logrotate.d" / "t3code-boot-service").exists())

        # Clean install succeeds and resolves user home via getent
        (fake_root / "etc" / "docker" / "daemon.json").write_text("{}\n")
        first = subprocess.run(
            ["bash", str(STORAGE_DIR / "install.sh"), "--user", user, "--host-label", "test-h", "--root", str(fake_root)],
            capture_output=True, text=True,
        )
        self.assertEqual(first.returncode, 0, first.stderr)
        lr_dir = fake_root / "etc" / "logrotate.d"
        self.assertEqual([p.name for p in lr_dir.iterdir()], ["t3code-boot-service"])

        # Re-running is idempotent
        second = subprocess.run(
            ["bash", str(STORAGE_DIR / "install.sh"), "--user", user, "--host-label", "test-h", "--root", str(fake_root)],
            capture_output=True, text=True,
        )
        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertNotIn("update    ", second.stdout)

        # Updating a modified logrotate file writes backup under /var/backups/infra-storage, NEVER in /etc/logrotate.d/
        (lr_dir / "t3code-boot-service").write_text("# modified\n")
        third = subprocess.run(
            ["bash", str(STORAGE_DIR / "install.sh"), "--user", user, "--host-label", "test-h", "--root", str(fake_root)],
            capture_output=True, text=True,
        )
        self.assertEqual(third.returncode, 0, third.stderr)
        self.assertEqual([p.name for p in lr_dir.iterdir()], ["t3code-boot-service"])
        backups = list((fake_root / "var" / "backups" / "infra-storage" / "etc" / "logrotate.d").iterdir())
        self.assertEqual(len(backups), 1)
        self.assertEqual(backups[0].read_text(), "# modified\n")

    def test_all_server_1_compose_services_have_log_limits(self):
        import yaml
        explicit_driver_stacks = {"postgres", "ai-gateway", "media-extract"}
        for compose in sorted((REPO / "hosts" / "server-1").glob("*/compose.yaml")):
            stack = compose.parent.name
            doc = yaml.safe_load(compose.read_text()) or {}
            for name, svc in (doc.get("services") or {}).items():
                logging_cfg = svc.get("logging") or {}
                opts = logging_cfg.get("options") or {}
                self.assertIn("max-size", opts, f"{compose} service {name} missing logging.options.max-size")
                self.assertIn("max-file", opts, f"{compose} service {name} missing logging.options.max-file")
                driver = logging_cfg.get("driver")
                if stack in explicit_driver_stacks:
                    self.assertEqual(driver, "json-file", f"{compose} service {name} must set driver: json-file")
                else:
                    self.assertIn(driver, (None, "json-file"))


if __name__ == "__main__":
    unittest.main()
