import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

SCRIPT = Path(__file__).resolve().parents[1] / "agy-otel.py"
SPEC = importlib.util.spec_from_file_location("agent_otel", SCRIPT)
client = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(client)


class AgentOtelTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.config = self.root / "agent-otel"
        self.config.mkdir()
        (self.config / "credentials").write_text("fake:writer")
        (self.config / "endpoint").write_text("https://otel.private.example")
        self.addCleanup(patch.stopall)
        patch.multiple(client, CONFIG=self.config, CONFIG_HOME=self.root,
                       STATE=self.root / "state").start()

    def test_run_preserves_capture_and_host_and_removes_stale_overrides(self):
        probe = """
import json, os
print(json.dumps([
    os.environ["OTEL_RESOURCE_ATTRIBUTES"],
    os.environ["OTEL_LOG_TOOL_CONTENT"],
    "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT" in os.environ,
    os.umask(0),
]))
"""
        result = subprocess.check_output(
            [sys.executable, SCRIPT, "run", "--", sys.executable, "-c", probe],
            env={**os.environ, "XDG_CONFIG_HOME": str(self.root),
                 "OTEL_RESOURCE_ATTRIBUTES": "service.version=test,host.name=existing",
                 "OTEL_LOG_TOOL_CONTENT": "1",
                 "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT": "https://old.private.example"},
            umask=0o022,
        )
        self.assertEqual(json.loads(result), ["service.version=test,host.name=existing", "1", False, 0o022])

    def test_empty_agy_overrides_use_shared_values(self):
        (self.config / "agy-endpoint").write_text("\n")
        (self.config / "agy-host").write_text("\n")
        (self.config / "host").write_text("test-host")
        self.assertEqual(client.configured_endpoint("agy-endpoint"), "https://otel.private.example")
        self.assertEqual(client.configured_host("agy-host"), "test-host")

    def test_packaged_install_uses_stable_entrypoint(self):
        entrypoint = self.root / "agent-otel-entry"
        entrypoint.touch()
        with patch.object(Path, "home", return_value=self.root), \
             patch.dict(os.environ, AGENT_OTEL_ENTRYPOINT=str(entrypoint)), \
             patch.object(client, "preflight"), patch("subprocess.run"):
            client.install(None, None)
        hooks = self.root / ".gemini/config/hooks.json"
        unit = self.root / "systemd/user/agy-otel.service"
        self.assertIn(f"{entrypoint} hook", hooks.read_text())
        self.assertIn(f'"{entrypoint}" drain', unit.read_text())
        self.assertFalse((self.root / ".local/lib/agy-otel").exists())
