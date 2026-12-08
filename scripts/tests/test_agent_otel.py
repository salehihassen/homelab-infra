from contextlib import closing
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

    def test_transcript_enrichment_stays_with_one_turn(self):
        session = "0412a213-7d12-4814-ad04-b72e9ab8fc4f"
        directory = self.root / ".gemini/antigravity-cli/brain" / session / ".system_generated/logs"
        directory.mkdir(parents=True)
        steps = [
            {"source": "USER_EXPLICIT", "type": "USER_INPUT", "created_at": "1970-01-01T00:01:00Z",
             "content": "<USER_REQUEST>\ncurrent prompt\n</USER_REQUEST>\nmetadata"},
            {"source": "SYSTEM", "type": "SYSTEM_MESSAGE", "created_at": "1970-01-01T00:01:00Z",
             "content": "system content"},
            {"source": "MODEL", "type": "GENERIC", "created_at": "1970-01-01T00:01:01Z",
             "step_index": 4, "content": "tool result"},
            {"source": "MODEL", "type": "PLANNER_RESPONSE", "created_at": "1970-01-01T00:01:02Z",
             "content": "current reply", "thinking": "private reasoning"},
            {"source": "USER_EXPLICIT", "type": "USER_INPUT", "created_at": "1970-01-01T00:01:02Z",
             "content": "next prompt"},
            {"source": "MODEL", "type": "PLANNER_RESPONSE", "created_at": "1970-01-01T00:01:02Z",
             "content": "next reply"},
        ]
        (directory / "transcript.jsonl").write_text("\n".join(map(json.dumps, steps)))
        root = {"startTimeUnixNano": "60000000000", "endTimeUnixNano": "62000000000", "attributes": []}
        tool = {"attributes": client.attrs({"agy.step_index": "4"})}
        payload = {"resourceSpans": [{"scopeSpans": [{"spans": [root, tool]}]}]}
        with patch.object(Path, "home", return_value=self.root):
            client.add_transcript_content(payload, session)
        self.assertEqual(root["attributes"], client.attrs({
            "langfuse.observation.input": "current prompt",
            "langfuse.observation.output": "current reply",
        }))
        self.assertEqual(tool["attributes"][-1], client.attrs({"langfuse.observation.output": "tool result"})[0])

    def test_drain_defers_content_but_sends_lifecycle_logs(self):
        session = "0412a213-7d12-4814-ad04-b72e9ab8fc4f"
        now = 60 * 10**9
        with patch.object(client.time, "time_ns", return_value=now):
            client.record({"conversationId": session, "hookEventName": "PreInvocation"}, True)
            client.record({"conversationId": session, "hookEventName": "Stop"}, True)
        with patch.object(client, "sender") as sender, \
             patch.object(client.time, "time_ns", return_value=now), \
             patch.object(client, "add_transcript_content", side_effect=RecursionError) as enrich:
            send = sender.return_value
            client.drain()
            self.assertEqual([call.args[0] for call in send.call_args_list], ["logs"])
            enrich.assert_not_called()
            client.time.time_ns.return_value += client.CONTENT_SETTLE_NS
            client.drain()
        enrich.assert_called_once()
        signal, encoded = send.call_args.args
        self.assertEqual(signal, "traces")
        self.assertNotIn("_agy_content_session", json.loads(encoded))
        with closing(client.database()) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM outbox").fetchone(), (0,))
