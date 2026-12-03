"""Exercise maintenance's real shell policy without root or a real repository."""
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]
ROOT_GUARD = '[[ ${EUID} -eq 0 ]] || { echo "This job must run as root." >&2; exit 1; }'


class BackupRetention(unittest.TestCase):
    def run_maintenance(self, host, fail_on=''):
        with tempfile.TemporaryDirectory(prefix='retention-test-') as directory:
            scratch = Path(directory)
            script = (ROOT / 'backup/infra-backup-maintenance').read_text()
            # Only the root precondition is replaced in this isolated fixture.
            # All policy, locking, command execution and success handling is real.
            self.assertEqual(script.count(ROOT_GUARD), 1)
            runner = scratch / 'maintenance'
            runner.write_text(script.replace(ROOT_GUARD, ': # isolated non-root test'))
            mock = scratch / 'restic'
            mock.write_text(
                '#!/usr/bin/env python3\n'
                'import json, os, sys\n'
                'with open(os.environ["TEST_RESTIC_LOG"], "a") as log:\n'
                '    log.write(json.dumps(sys.argv[1:]) + "\\n")\n'
                'if sys.argv[1] == os.environ.get("TEST_FAIL_ON"):\n'
                '    sys.exit(23)\n'
            )
            mock.chmod(0o700)
            log = scratch / 'calls.jsonl'
            env = {key: os.environ[key] for key in ('PATH', 'LANG') if key in os.environ}
            env.update({
                'PATH': str(scratch) + ':' + env.get('PATH', '/usr/bin:/bin'),
                'RESTIC_REPOSITORY': str(scratch / 'unused-repository'),
                'RESTIC_PASSWORD_FILE': str(scratch / 'unused-password'),
                'RCLONE_CONFIG': str(scratch / 'unused-rclone'),
                'RESTIC_CACHE_DIR': str(scratch / 'cache'),
                'BACKUP_STATE_DIR': str(scratch / 'state'),
                'BACKUP_HOST': 'fixture-host',
                'TEST_RESTIC_LOG': str(log),
                'TEST_FAIL_ON': fail_on,
            })
            if host is not None:
                env['INFRA_HOST'] = host
            result = subprocess.run(['bash', str(runner)], env=env, capture_output=True, text=True)
            calls = [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []
            marker = (scratch / 'state/last-maintenance-success').exists()
            return result, calls, marker

    def test_supported_hosts_use_exact_retention_and_check_commands(self):
        for host, recent in (('server-1', ['--keep-within', '30d']), ('server-2', [])):
            with self.subTest(host=host):
                result, calls, marker = self.run_maintenance(host)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(calls, [
                    ['forget', '--host', 'fixture-host', '--tag', 'fixture-host',
                     '--group-by', 'host', *recent, '--keep-daily', '7',
                     '--keep-weekly', '5', '--keep-monthly', '2', '--prune'],
                    ['check', '--read-data-subset=10%'],
                ])
                self.assertTrue(marker)

    def test_missing_or_empty_host_never_runs_restic(self):
        for host in (None, ''):
            with self.subTest(host=host):
                result, calls, marker = self.run_maintenance(host)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn('INFRA_HOST', result.stderr)
                self.assertEqual(calls, [])
                self.assertFalse(marker)

    def test_unknown_host_never_runs_restic(self):
        for host in ('server_1', 'server-3'):
            with self.subTest(host=host):
                result, calls, marker = self.run_maintenance(host)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn('INFRA_HOST', result.stderr)
                self.assertEqual(calls, [])
                self.assertFalse(marker)

    def test_failures_never_write_a_success_marker(self):
        for host in ('server-1', 'server-2'):
            for failure in ('forget', 'check'):
                with self.subTest(host=host, failure=failure):
                    result, calls, marker = self.run_maintenance(host, failure)
                    self.assertEqual(result.returncode, 23)
                    self.assertFalse(marker)
                    self.assertEqual(len(calls), 1 if failure == 'forget' else 2)


if __name__ == '__main__':
    unittest.main()
