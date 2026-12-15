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
        env = patch.dict(os.environ)
        env.start()
        os.environ.pop("T3CODE_HOME", None)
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
        hooks = self.root / ".gemini/config/hooks.json"
        with patch.object(Path, "home", return_value=self.root), \
             patch.dict(os.environ, AGENT_OTEL_ENTRYPOINT=str(entrypoint)), \
             patch.object(client, "preflight"), patch("subprocess.run"):
            client.install(None, None, capture_content=True)
            self.assertIn(f"{entrypoint} hook --capture-content", hooks.read_text())
            client.install(None, None)
            self.assertNotIn("--capture-content", hooks.read_text())
        unit = self.root / "systemd/user/agy-otel.service"
        self.assertIn(f"{entrypoint} hook", hooks.read_text())
        self.assertIn(f'"{entrypoint}" drain', unit.read_text())
        self.assertFalse((self.root / ".local/lib/agy-otel").exists())

    def test_transcript_enrichment_stays_with_one_turn(self):
        session = "0412a213-7d12-4814-ad04-b72e9ab8fc4f"
        directory = self.root / ".gemini/antigravity-cli/brain" / session / ".system_generated/logs"
        directory.mkdir(parents=True)
        steps = [
            {"step_index": 0, "source": "USER_EXPLICIT", "type": "USER_INPUT",
             "created_at": "1970-01-01T00:00:59Z", "content": "prior prompt"},
            {"step_index": 1, "source": "MODEL", "type": "PLANNER_RESPONSE",
             "created_at": "1970-01-01T00:01:00Z", "content": "prior reply"},
            {"step_index": 2, "source": "USER_EXPLICIT", "type": "USER_INPUT", "created_at": "1970-01-01T00:01:00Z",
             "content": "<USER_REQUEST>\ncurrent prompt\n</USER_REQUEST>\nmetadata"},
            {"step_index": 3, "source": "SYSTEM", "type": "SYSTEM_MESSAGE", "created_at": "1970-01-01T00:01:00Z",
             "content": "system content"},
            {"source": "MODEL", "type": "GENERIC", "created_at": "1970-01-01T00:01:01Z",
             "step_index": 4, "content": "tool result"},
            {"step_index": 5, "source": "MODEL", "type": "PLANNER_RESPONSE", "created_at": "1970-01-01T00:01:02Z",
             "content": "current reply", "thinking": "private reasoning"},
            {"step_index": 6, "source": "USER_EXPLICIT", "type": "USER_INPUT", "created_at": "1970-01-01T00:01:02Z",
             "content": "next prompt"},
            {"step_index": 7, "source": "MODEL", "type": "PLANNER_RESPONSE", "created_at": "1970-01-01T00:01:02Z",
             "content": "next reply"},
        ]
        (directory / "transcript.jsonl").write_text("\n".join(map(json.dumps, steps)))
        root = {"startTimeUnixNano": "60000000000", "endTimeUnixNano": "62000000000", "attributes": []}
        tool = {"attributes": client.attrs({"agy.step_index": "4"})}
        payload = {"resourceSpans": [{"scopeSpans": [{"spans": [root, tool]}]}]}
        with patch.object(Path, "home", return_value=self.root):
            client.add_transcript_content(payload, session, 1)
            self.assertFalse(root["attributes"], "a model step cannot anchor a new user turn")
            client.add_transcript_content(payload, session, 2)
        self.assertEqual(root["attributes"], client.attrs({
            "langfuse.observation.input": "current prompt",
            "langfuse.observation.output": "current reply",
        }))
        self.assertEqual(tool["attributes"][-1], client.attrs({"langfuse.observation.output": "tool result"})[0])

    def test_drain_defers_content_but_sends_lifecycle_logs(self):
        session = "0412a213-7d12-4814-ad04-b72e9ab8fc4f"
        now = 60 * 10**9
        with patch.object(client.time, "time_ns", return_value=now):
            common = {"conversationId": session, "transcriptPath": str(client.cli_transcript(session))}
            client.record({**common, "hookEventName": "PreInvocation", "initialNumSteps": 1}, True)
            client.record({**common, "hookEventName": "Stop"}, True)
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
            self.assertEqual(db.execute("SELECT count(*) FROM outbox_content").fetchone(), (0,))

    def test_truncated_private_key_is_redacted_before_clipping(self):
        result = client.content_text("prefix -----BEGIN PRIVATE KEY-----" + "sensitive" * 2000)
        self.assertEqual(result, "prefix [REDACTED:private-key]")

    def test_non_cli_and_opted_out_turns_queue_metadata_only(self):
        session = "0412a213-7d12-4814-ad04-b72e9ab8fc4f"
        for path, enabled in (("/example/antigravity/transcript.jsonl", "1"),
                              (str(client.cli_transcript(session)), "0")):
            common = {"conversationId": session, "transcriptPath": path}
            with patch.dict(os.environ, AGY_OTEL_CAPTURE_CONTENT=enabled):
                client.record({**common, "hookEventName": "PreInvocation", "initialNumSteps": 1}, True)
                client.record({**common, "hookEventName": "PostToolUse",
                               "toolCall": {"name": "sample", "args": {"arg": "private-marker"}}}, True)
                client.record({**common, "hookEventName": "Stop"}, True)
        with closing(client.database()) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM outbox_content").fetchone(), (0,))
            self.assertFalse(any("private-marker" in row[0] for row in db.execute("SELECT data FROM outbox")))

    def test_install_also_configures_t3_antigravity_provider_dirs(self):
        entrypoint = self.root / "agent-otel-entry"
        entrypoint.touch()
        providers = self.root / ".t3/userdata/providers/antigravity"
        provider_a = providers / "hash-a"
        (provider_a / "config").mkdir(parents=True)
        (provider_a / "config/hooks.json").write_text(json.dumps({"existing": {"Stop": []}}))
        provider_b = providers / "hash-b"
        (provider_b / "antigravity-acp").mkdir(parents=True)
        (providers / "ignored-file").write_text("x")
        outside = self.root / "outside"
        (outside / "config").mkdir(parents=True)
        (providers / "symlink-provider").symlink_to(outside)

        with patch.object(Path, "home", return_value=self.root), \
             patch.dict(os.environ, AGENT_OTEL_ENTRYPOINT=str(entrypoint)), \
             patch.object(client, "preflight"), patch("subprocess.run"):
            client.install(None, None, capture_content=True)
            expected_t3 = f"T3CODE_HOME={self.root / '.t3'}"
            for hooks in (
                self.root / ".gemini/config/hooks.json",
                provider_a / "config/hooks.json",
                provider_b / "config/hooks.json",
            ):
                data = json.loads(hooks.read_text())
                self.assertIn("agent-otel", data)
                cmd = data["agent-otel"]["PreInvocation"][0]["command"]
                self.assertIn("--capture-content", cmd)
                self.assertIn(expected_t3, cmd)
            unit = self.root / "systemd/user/agy-otel.service"
            self.assertIn(f'Environment="{expected_t3}"', unit.read_text())
            self.assertIn("existing", json.loads((provider_a / "config/hooks.json").read_text()))
            self.assertFalse((outside / "config/hooks.json").exists())

            client.install(None, None)
            for hooks in (
                self.root / ".gemini/config/hooks.json",
                provider_a / "config/hooks.json",
                provider_b / "config/hooks.json",
            ):
                self.assertNotIn("--capture-content", hooks.read_text())

    def test_install_skips_invalid_t3_provider_hooks_with_warning(self):
        import io

        entrypoint = self.root / "agent-otel-entry"
        entrypoint.touch()
        providers = self.root / ".t3/userdata/providers/antigravity"
        bad_provider = providers / "hash-bad"
        (bad_provider / "config").mkdir(parents=True)
        (bad_provider / "config/hooks.json").write_text("{not valid json")
        good_provider = providers / "hash-good"
        (good_provider / "config").mkdir(parents=True)
        stderr = io.StringIO()
        with patch.object(Path, "home", return_value=self.root), \
             patch.dict(os.environ, AGENT_OTEL_ENTRYPOINT=str(entrypoint)), \
             patch.object(client, "preflight"), patch("subprocess.run"), \
             patch.object(sys, "stderr", stderr):
            client.install(None, None, capture_content=True)
        self.assertIn("Skipping T3 Antigravity hooks", stderr.getvalue())
        self.assertIn("agent-otel", json.loads((self.root / ".gemini/config/hooks.json").read_text()))
        self.assertIn("agent-otel", json.loads((good_provider / "config/hooks.json").read_text()))
        self.assertEqual((bad_provider / "config/hooks.json").read_text(), "{not valid json")

    def test_install_propagates_custom_t3code_home(self):
        entrypoint = self.root / "agent-otel-entry"
        entrypoint.touch()
        custom_t3 = self.root / "custom-t3"
        provider = custom_t3 / "userdata/providers/antigravity/hash-1"
        (provider / "config").mkdir(parents=True)
        with patch.object(Path, "home", return_value=self.root), \
             patch.dict(os.environ, AGENT_OTEL_ENTRYPOINT=str(entrypoint), T3CODE_HOME=str(custom_t3)), \
             patch.object(client, "preflight"), patch("subprocess.run"):
            client.install(None, None, capture_content=True)
        hooks = provider / "config/hooks.json"
        unit = self.root / "systemd/user/agy-otel.service"
        self.assertIn(f"T3CODE_HOME={custom_t3}", hooks.read_text())
        self.assertIn(f'Environment="T3CODE_HOME={custom_t3}"', unit.read_text())

    def test_t3_acp_transcript_enrichment_from_full_path(self):
        session = "0412a213-7d12-4814-ad04-b72e9ab8fc4f"
        provider = self.root / ".t3/userdata/providers/antigravity/ac0a3dfd"
        logs_dir = provider / "antigravity-acp/brain" / session / ".system_generated/logs"
        logs_dir.mkdir(parents=True)
        steps = [
            {"step_index": 0, "source": "USER_EXPLICIT", "type": "USER_INPUT",
             "created_at": "1970-01-01T00:01:00Z",
             "content": "<USER_REQUEST>\nhello from t3\n</USER_REQUEST>\n<ADDITIONAL_METADATA>"},
            {"step_index": 2, "source": "MODEL", "type": "GENERIC",
             "created_at": "1970-01-01T00:01:01Z", "content": "tool output"},
            {"step_index": 3, "source": "MODEL", "type": "PLANNER_RESPONSE",
             "created_at": "1970-01-01T00:01:02Z", "content": "acp reply"},
        ]
        (logs_dir / "transcript.jsonl").write_text("\n".join(map(json.dumps, steps)))
        full_path = str(logs_dir / "transcript_full.jsonl")
        now = 62 * 10**9
        with patch.object(Path, "home", return_value=self.root), \
             patch.object(client.time, "time_ns", return_value=now):
            common = {"conversationId": session, "transcriptPath": full_path}
            client.record({**common, "hookEventName": "PreInvocation", "initialNumSteps": 1}, True)
            client.record({**common, "hookEventName": "PostToolUse", "stepIdx": 2,
                           "toolCall": {"name": "run_command", "args": {"CommandLine": "echo hi"}}}, True)
            client.record({**common, "hookEventName": "Stop", "terminationReason": "NO_TOOL_CALL"}, True)
        with patch.object(Path, "home", return_value=self.root), \
             patch.object(client, "sender") as sender, \
             patch.object(client.time, "time_ns", return_value=now + client.CONTENT_SETTLE_NS):
            client.drain()
        trace_calls = [call.args for call in sender.return_value.call_args_list if call.args[0] == "traces"]
        self.assertEqual(len(trace_calls), 1)
        spans = json.loads(trace_calls[0][1])["resourceSpans"][0]["scopeSpans"][0]["spans"]
        root_attrs = {a["key"]: a["value"]["stringValue"] for a in spans[0]["attributes"]}
        tool_attrs = {a["key"]: a["value"]["stringValue"] for a in spans[1]["attributes"]}
        self.assertEqual(root_attrs["langfuse.observation.input"], "hello from t3")
        self.assertEqual(root_attrs["langfuse.observation.output"], "acp reply")
        self.assertEqual(tool_attrs["langfuse.observation.input"], '{"CommandLine": "echo hi"}')
        self.assertEqual(tool_attrs["langfuse.observation.output"], "tool output")
        with closing(client.database()) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM outbox_transcript").fetchone(), (0,))

    def test_symlinked_t3_home_enriches_while_inner_symlinks_are_rejected(self):
        session = "0412a213-7d12-4814-ad04-b72e9ab8fc4f"
        real_t3 = self.root / "relocated-t3"
        provider = real_t3 / "userdata/providers/antigravity/hash-1"
        logs_dir = provider / "antigravity-acp/brain" / session / ".system_generated/logs"
        logs_dir.mkdir(parents=True)
        steps = [
            {"step_index": 0, "source": "USER_EXPLICIT", "type": "USER_INPUT",
             "created_at": "1970-01-01T00:01:00Z", "content": "<USER_REQUEST>\nsymlinked t3\n</USER_REQUEST>"},
            {"step_index": 1, "source": "MODEL", "type": "PLANNER_RESPONSE",
             "created_at": "1970-01-01T00:01:01Z", "content": "ok"},
        ]
        (logs_dir / "transcript.jsonl").write_text("\n".join(map(json.dumps, steps)))
        (self.root / ".t3").symlink_to(real_t3)
        symlink_path = str(
            self.root / ".t3/userdata/providers/antigravity/hash-1/antigravity-acp/brain"
            / session / ".system_generated/logs/transcript.jsonl"
        )
        root = {"startTimeUnixNano": "60000000000", "endTimeUnixNano": "61000000000", "attributes": []}
        payload = {"resourceSpans": [{"scopeSpans": [{"spans": [root]}]}]}
        with patch.object(Path, "home", return_value=self.root):
            client.add_transcript_content(payload, session, 0, symlink_path)
        self.assertEqual(root["attributes"], client.attrs({
            "langfuse.observation.input": "symlinked t3",
            "langfuse.observation.output": "ok",
        }))

        # An inner symlink (e.g. brain -> outside) must still be rejected.
        other_provider = real_t3 / "userdata/providers/antigravity/hash-2"
        (other_provider / "antigravity-acp").mkdir(parents=True)
        (other_provider / "antigravity-acp/brain").symlink_to(provider / "antigravity-acp/brain")
        inner_symlink_path = str(
            self.root / ".t3/userdata/providers/antigravity/hash-2/antigravity-acp/brain"
            / session / ".system_generated/logs/transcript.jsonl"
        )
        root2 = {"startTimeUnixNano": "60000000000", "endTimeUnixNano": "61000000000", "attributes": []}
        payload2 = {"resourceSpans": [{"scopeSpans": [{"spans": [root2]}]}]}
        with patch.object(Path, "home", return_value=self.root):
            client.add_transcript_content(payload2, session, 0, inner_symlink_path)
        self.assertFalse(root2["attributes"])

    def test_old_three_column_writer_stays_compatible_with_new_schema(self):
        session = "0412a213-7d12-4814-ad04-b72e9ab8fc4f"
        logs_dir = self.root / ".gemini/antigravity-cli/brain" / session / ".system_generated/logs"
        logs_dir.mkdir(parents=True)
        steps = [
            {"step_index": 0, "source": "USER_EXPLICIT", "type": "USER_INPUT",
             "created_at": "1970-01-01T00:01:00Z", "content": "<USER_REQUEST>\nlegacy prompt\n</USER_REQUEST>"},
            {"step_index": 1, "source": "MODEL", "type": "PLANNER_RESPONSE",
             "created_at": "1970-01-01T00:01:01Z", "content": "legacy reply"},
        ]
        (logs_dir / "transcript.jsonl").write_text("\n".join(map(json.dumps, steps)))
        # Create DB with new schema, then simulate an older binary doing a positional 3-value insert.
        with closing(client.database()) as db, db:
            payload = {"resourceSpans": [{"scopeSpans": [{"spans": [
                {"startTimeUnixNano": "60000000000", "endTimeUnixNano": "61000000000", "attributes": []}
            ]}]}]}
            db.execute("INSERT INTO outbox(id, created, signal, data) VALUES (1, ?, 'traces', ?)",
                       (61 * 10**9, json.dumps(payload)))
            db.execute("INSERT INTO outbox_content VALUES (1, ?, 0)", (session,))
        with patch.object(Path, "home", return_value=self.root), \
             patch.object(client, "sender") as sender, \
             patch.object(client.time, "time_ns", return_value=61 * 10**9 + client.CONTENT_SETTLE_NS):
            client.drain()
        signal, encoded = sender.return_value.call_args.args
        self.assertEqual(signal, "traces")
        root_attrs = {
            a["key"]: a["value"]["stringValue"]
            for a in json.loads(encoded)["resourceSpans"][0]["scopeSpans"][0]["spans"][0]["attributes"]
        }
        self.assertEqual(root_attrs["langfuse.observation.input"], "legacy prompt")
        self.assertEqual(root_attrs["langfuse.observation.output"], "legacy reply")

    def test_mismatched_and_restarted_transcripts_and_acp_opt_out(self):
        session = "0412a213-7d12-4814-ad04-b72e9ab8fc4f"
        provider = self.root / ".t3/userdata/providers/antigravity/hash-1"
        provider.mkdir(parents=True)
        acp_path = str(provider / "antigravity-acp/brain" / session / ".system_generated/logs/transcript.jsonl")
        cli_path = str(self.root / ".gemini/antigravity-cli/brain" / session / ".system_generated/logs/transcript.jsonl")

        with patch.object(Path, "home", return_value=self.root):
            # Opt-out on ACP queues metadata-only.
            with patch.dict(os.environ, AGY_OTEL_CAPTURE_CONTENT="0"):
                common = {"conversationId": session, "transcriptPath": acp_path}
                client.record({**common, "hookEventName": "PreInvocation", "initialNumSteps": 1, "invocationNum": 0}, True)
                client.record({**common, "hookEventName": "PostToolUse", "stepIdx": 2,
                               "toolCall": {"name": "sample", "args": {"secret": "acp-opt-out"}}}, True)
                client.record({**common, "hookEventName": "Stop"}, True)
            with closing(client.database()) as db:
                self.assertEqual(db.execute("SELECT count(*) FROM outbox_content").fetchone(), (0,))
                self.assertFalse(any("acp-opt-out" in row[0] for row in db.execute("SELECT data FROM outbox")))

            # Switching transcript mid-turn blocks tool input and content queueing.
            client.record({"conversationId": session, "transcriptPath": acp_path,
                           "hookEventName": "PreInvocation", "initialNumSteps": 1, "invocationNum": 0}, True)
            client.record({"conversationId": session, "transcriptPath": cli_path,
                           "hookEventName": "PostToolUse", "stepIdx": 2,
                           "toolCall": {"name": "sample", "args": {"secret": "mismatch-marker"}}}, True)
            client.record({"conversationId": session, "transcriptPath": cli_path,
                           "hookEventName": "Stop"}, True)
            with closing(client.database()) as db:
                self.assertEqual(db.execute("SELECT count(*) FROM outbox_content").fetchone(), (0,))
                self.assertFalse(any("mismatch-marker" in row[0] for row in db.execute("SELECT data FROM outbox")))

            # A restarted turn rebinds turn["transcript"] cleanly.
            client.record({"conversationId": session, "transcriptPath": cli_path,
                           "hookEventName": "PreInvocation", "initialNumSteps": 1, "invocationNum": 0}, True)
            client.record({"conversationId": session, "transcriptPath": acp_path,
                           "hookEventName": "PreInvocation", "initialNumSteps": 3, "invocationNum": 0}, True)
            client.record({"conversationId": session, "transcriptPath": acp_path,
                           "hookEventName": "Stop"}, True)
            with closing(client.database()) as db:
                row = db.execute(
                    "SELECT prompt_step, path FROM outbox_content JOIN outbox_transcript USING (id)"
                ).fetchone()
                self.assertEqual(row, (2, acp_path))

    def test_rejected_transcript_paths_cannot_capture_content(self):
        session = "0412a213-7d12-4814-ad04-b72e9ab8fc4f"
        other_session = "11111111-1111-4111-8111-111111111111"
        outside = self.root / "outside"
        (outside / "antigravity-acp/brain" / session / ".system_generated/logs").mkdir(parents=True)
        providers = self.root / ".t3/userdata/providers/antigravity"
        providers.mkdir(parents=True)
        (providers / "symlink-provider").symlink_to(outside)
        valid_provider = providers / "real-provider"
        valid_provider.mkdir()

        bad_paths = [
            str(providers / "symlink-provider/antigravity-acp/brain" / session / ".system_generated/logs/transcript.jsonl"),
            str(valid_provider / "antigravity/brain" / session / ".system_generated/logs/transcript.jsonl"),
            str(valid_provider / "antigravity-ide/brain" / session / ".system_generated/logs/transcript.jsonl"),
            str(valid_provider / "antigravity-acp/brain" / other_session / ".system_generated/logs/transcript.jsonl"),
            str(self.root / ".gemini/../.gemini/antigravity-cli/brain" / session / ".system_generated/logs/transcript.jsonl"),
            str(valid_provider / "nested/antigravity-acp/brain" / session / ".system_generated/logs/transcript.jsonl"),
            "/etc/passwd",
        ]
        with patch.object(Path, "home", return_value=self.root):
            for bad in bad_paths:
                self.assertIsNone(client.allowed_transcript(session, bad), f"should reject {bad}")
                root = {"startTimeUnixNano": "60000000000", "endTimeUnixNano": "62000000000", "attributes": []}
                payload = {"resourceSpans": [{"scopeSpans": [{"spans": [root]}]}]}
                client.add_transcript_content(payload, session, 0, bad)
                self.assertFalse(root["attributes"], f"should not enrich from {bad}")

    def test_invocation_token_usage_enrichment_across_multi_step_turn(self):
        session = "0412a213-7d12-4814-ad04-b72e9ab8fc4f"
        provider = self.root / ".t3/userdata/providers/antigravity/ac0a3dfd"
        logs_dir = provider / "antigravity-acp/brain" / session / ".system_generated/logs"
        logs_dir.mkdir(parents=True)
        steps = [
            {"step_index": 0, "source": "USER_EXPLICIT", "type": "USER_INPUT",
             "created_at": "1970-01-01T00:01:00Z", "content": "<USER_REQUEST>\nrun a tool\n</USER_REQUEST>"},
            # Tool-calling PLANNER_RESPONSE has no text content, only tokens + tool_calls.
            {"step_index": 1, "source": "MODEL", "type": "PLANNER_RESPONSE",
             "created_at": "1970-01-01T00:01:01Z", "model": "gemini-4-neon-high",
             "input_tokens": 18244, "cache_read_tokens": 0, "output_tokens": 210},
            {"step_index": 2, "source": "MODEL", "type": "GENERIC",
             "created_at": "1970-01-01T00:01:02Z", "content": "tool output"},
            {"step_index": 3, "source": "MODEL", "type": "PLANNER_RESPONSE",
             "created_at": "1970-01-01T00:01:03Z", "model": "gemini-4-neon-high",
             "input_tokens": 2184, "cache_read_tokens": 16187, "output_tokens": 523,
             "content": "done"},
            # Next turn must not leak into this turn's token totals.
            {"step_index": 4, "source": "USER_EXPLICIT", "type": "USER_INPUT",
             "created_at": "1970-01-01T00:01:04Z", "content": "next turn"},
            {"step_index": 5, "source": "MODEL", "type": "PLANNER_RESPONSE",
             "created_at": "1970-01-01T00:01:04Z", "input_tokens": 99999, "output_tokens": 99999,
             "content": "next reply"},
        ]
        (logs_dir / "transcript.jsonl").write_text("\n".join(map(json.dumps, steps)))
        full_path = str(logs_dir / "transcript_full.jsonl")
        now = 63 * 10**9
        with patch.object(Path, "home", return_value=self.root), \
             patch.object(client.time, "time_ns", return_value=now):
            common = {"conversationId": session, "transcriptPath": full_path, "modelName": "gemini-4-neon-high"}
            client.record({**common, "hookEventName": "PreInvocation", "invocationNum": 0, "initialNumSteps": 1}, True)
            # Confirm turn["invocations"] stays int-valued for rollback compatibility.
            with closing(client.database()) as db:
                turn = json.loads(db.execute("SELECT data FROM turns WHERE session = ?", (session,)).fetchone()[0])
                self.assertIs(type(turn["invocations"]["0"]), int)
            client.record({**common, "hookEventName": "PostToolUse", "stepIdx": 2,
                           "toolCall": {"name": "run_command", "args": {"CommandLine": "ls"}}}, True)
            client.record({**common, "hookEventName": "PostInvocation", "invocationNum": 0}, True)
            client.record({**common, "hookEventName": "PreInvocation", "invocationNum": 1, "initialNumSteps": 3}, True)
            client.record({**common, "hookEventName": "PostInvocation", "invocationNum": 1}, True)
            client.record({**common, "hookEventName": "Stop", "terminationReason": "NO_TOOL_CALL"}, True)
        with patch.object(Path, "home", return_value=self.root), \
             patch.object(client, "sender") as sender, \
             patch.object(client.time, "time_ns", return_value=now + client.CONTENT_SETTLE_NS):
            client.drain()
        trace_calls = [call.args for call in sender.return_value.call_args_list if call.args[0] == "traces"]
        self.assertEqual(len(trace_calls), 1)
        spans = json.loads(trace_calls[0][1])["resourceSpans"][0]["scopeSpans"][0]["spans"]
        root_keys = {a["key"] for a in spans[0]["attributes"]}
        self.assertFalse(any(k.startswith("gen_ai.usage.") for k in root_keys))
        invocations = [s for s in spans[1:] if s["name"] == "agy invocation"]
        self.assertEqual(len(invocations), 2)
        inv0 = {a["key"]: a["value"] for a in invocations[0]["attributes"]}
        inv1 = {a["key"]: a["value"] for a in invocations[1]["attributes"]}
        self.assertEqual(inv0["langfuse.observation.type"], {"stringValue": "generation"})
        self.assertEqual(inv0["gen_ai.usage.input_tokens"], {"intValue": "18244"})
        self.assertEqual(inv0["gen_ai.usage.output_tokens"], {"intValue": "210"})
        self.assertEqual(inv0["gen_ai.usage.cache_read_input_tokens"], {"intValue": "0"})
        self.assertEqual(inv1["langfuse.observation.type"], {"stringValue": "generation"})
        self.assertEqual(inv1["gen_ai.usage.input_tokens"], {"intValue": "2184"})
        self.assertEqual(inv1["gen_ai.usage.output_tokens"], {"intValue": "523"})
        self.assertEqual(inv1["gen_ai.usage.cache_read_input_tokens"], {"intValue": "16187"})

    def test_token_usage_handles_retries_sums_window_and_ignores_invalid_counts(self):
        session = "0412a213-7d12-4814-ad04-b72e9ab8fc4f"
        logs_dir = self.root / ".gemini/antigravity-cli/brain" / session / ".system_generated/logs"
        logs_dir.mkdir(parents=True)
        steps = [
            {"step_index": 0, "source": "USER_EXPLICIT", "type": "USER_INPUT",
             "created_at": "1970-01-01T00:01:00Z", "content": "<USER_REQUEST>\nhi\n</USER_REQUEST>"},
            {"step_index": 1, "source": "MODEL", "type": "PLANNER_RESPONSE",
             "created_at": "1970-01-01T00:01:01Z",
             "input_tokens": 100, "cache_read_tokens": True, "output_tokens": -5},
            {"step_index": 2, "source": "MODEL", "type": "PLANNER_RESPONSE",
             "created_at": "1970-01-01T00:01:02Z",
             "input_tokens": 50, "cache_read_tokens": 300, "output_tokens": 40, "content": "ok"},
        ]
        (logs_dir / "transcript.jsonl").write_text("\n".join(map(json.dumps, steps)))
        root = {"startTimeUnixNano": "60000000000", "endTimeUnixNano": "62000000000", "attributes": []}
        failed_inv = {
            "name": "agy invocation",
            "status": {"code": 2},
            "attributes": client.attrs({"agy.invocation_start_step": "1"}),
        }
        retried_inv = {
            "name": "agy invocation",
            "attributes": client.attrs({"agy.invocation_start_step": "1"}),
        }
        payload = {"resourceSpans": [{"scopeSpans": [{"spans": [root, failed_inv, retried_inv]}]}]}
        with patch.object(Path, "home", return_value=self.root):
            client.add_transcript_content(payload, session, 0)
        failed_keys = {a["key"] for a in failed_inv["attributes"]}
        self.assertFalse(any(k.startswith("gen_ai.usage.") for k in failed_keys))
        retried_attrs = {a["key"]: a["value"] for a in retried_inv["attributes"]}
        self.assertEqual(retried_attrs["gen_ai.usage.input_tokens"], {"intValue": "150"})
        self.assertEqual(retried_attrs["gen_ai.usage.output_tokens"], {"intValue": "40"})
        self.assertEqual(retried_attrs["gen_ai.usage.cache_read_input_tokens"], {"intValue": "300"})

    def test_metadata_only_invocation_is_generation_without_step_anchor(self):
        session = "0412a213-7d12-4814-ad04-b72e9ab8fc4f"
        common = {"conversationId": session, "transcriptPath": str(client.cli_transcript(session)),
                  "modelName": "gemini-4-neon-high"}
        with patch.object(Path, "home", return_value=self.root):
            client.record({**common, "hookEventName": "PreInvocation", "invocationNum": 0, "initialNumSteps": 1}, False)
            client.record({**common, "hookEventName": "PostInvocation", "invocationNum": 0}, False)
            client.record({**common, "hookEventName": "Stop"}, False)
        with closing(client.database()) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM outbox_content").fetchone(), (0,))
            trace = next(json.loads(data) for sig, data in db.execute("SELECT signal, data FROM outbox") if sig == "traces")
        inv = [s for s in trace["resourceSpans"][0]["scopeSpans"][0]["spans"][1:] if s["name"] == "agy invocation"][0]
        inv_attrs = {a["key"]: a["value"] for a in inv["attributes"]}
        self.assertEqual(inv_attrs["langfuse.observation.type"], {"stringValue": "generation"})
        self.assertNotIn("agy.invocation_start_step", inv_attrs)
