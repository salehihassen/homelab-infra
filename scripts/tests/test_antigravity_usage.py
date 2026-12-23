"""Exercise the actual Home Assistant command with a local stand-in for SSH."""
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

import yaml


EXAMPLE = (Path(__file__).resolve().parents[2] / "hosts/server-1/home-automation"
           / "antigravity/command_line.example.yaml")
PREVIOUS = {"sampled_at": "2026-01-01T00:00:00Z", "buckets": {"old": {}}}


def poll(buckets):
    report = {"status": "SUCCESS", "command": {
        "name": "usage", "data": {"groups": [{"buckets": buckets}]}}}
    command = yaml.safe_load(EXAMPLE.read_text())[0]["sensor"]["command"]
    # Supply the previous sample as Home Assistant's double to_json filter does.
    command = "\n".join(
        "previous_sample = " + json.dumps(json.dumps(PREVIOUS))
        if line.startswith("previous_sample = ") else line
        for line in command.splitlines()
    )
    with tempfile.TemporaryDirectory() as directory:
        ssh = Path(directory) / "ssh"
        ssh.write_text('#!/bin/sh\nprintf "%s\\n" "$REPORT"\n')
        ssh.chmod(0o700)
        env = dict(os.environ, PATH=directory + os.pathsep + os.environ["PATH"],
                   REPORT=json.dumps(report))
        result = subprocess.run(["sh", "-c", command], env=env, check=True,
                                capture_output=True, text=True, timeout=10)
    return json.loads(result.stdout)


class AntigravityUsageTest(unittest.TestCase):
    def setUp(self):
        self.buckets = [
            {"id": "gemini-5h", "remaining_fraction": 0.75, "reset_time": "2026-02-01T12:00:00Z"},
            {"id": "gemini-weekly", "remaining_fraction": 0.5, "reset_time": "1970-01-01T00:00:00Z"},
            {"id": "3p-5h", "remaining_fraction": 1},
            {"id": "3p-weekly", "remaining_fraction": 1, "reset_time": None},
        ]

    def test_missing_null_and_epoch_resets_preserve_quotas(self):
        self.assertEqual(poll(self.buckets)["buckets"], {
            "gemini-5h": {"remaining": 75, "resets_at": "2026-02-01T12:00:00+00:00"},
            "gemini-weekly": {"remaining": 50, "resets_at": None},
            "3p-5h": {"remaining": 100, "resets_at": None},
            "3p-weekly": {"remaining": 100, "resets_at": None},
        })

    def test_invalid_values_retain_previous_sample(self):
        for change in ({"reset_time": "bad"}, {"reset_time": "2026-02-01T12:00:00"},
                       {"reset_time": "2026-02-01ZZ"}, {"reset_time": ""}, {"reset_time": 0},
                       {"remaining_fraction": 1.1}):
            with self.subTest(change=change):
                self.assertEqual(poll([self.buckets[0] | change, *self.buckets[1:]]), PREVIOUS)
