"""Unit tests for scripts/langfuse-cost-backfill.py."""

import importlib.util
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location("langfuse_cost_backfill", ROOT / "scripts" / "langfuse-cost-backfill.py")
backfill = importlib.util.module_from_spec(spec)
spec.loader.exec_module(backfill)
sync = backfill.sync

SPAN = {"trace": "t", "span": "a", "session": "0" * 36, "service": "codex_cli_rs", "host": "h",
        "start_ms": 1000, "end_ms": 5000}


def row(service, usage, **metadata):
    return {"trace_id": "t", "span_id": "s", "service_name": service, "session_id": "s1", "model": "m",
            "usage": usage, "metadata": {"attributes." + k.replace("__", "."): str(v) for k, v in metadata.items()}}


class RowTests(unittest.TestCase):
    def test_claude_uncached_input_and_cache_lifetime(self):
        usage = {"input": 0, "output": 5, "input_cached_tokens": 100, "input_cache_creation": 30, "total": 135}
        fields = {"input_tokens": 7, "cache_read_tokens": 100, "cache_creation_tokens": 30}
        known = backfill.corrected_usage(row("claude-code", usage, cache_ttl="1h", **fields), lambda *_: 0)
        self.assertEqual(known, {"input": 7, "output": 5, "input_cached_tokens": 100, "input_cache_creation_1h": 30})
        looked_up = backfill.corrected_usage(row("claude-code", usage, **fields), lambda *_: 20)
        self.assertEqual((looked_up["input_cache_creation"], looked_up["input_cache_creation_1h"]), (10, 20))

    def test_other_agents(self):
        usage = {"input": 0, "output": 5, "input_cached_tokens": 100, "total": 105}
        raw = {"gen_ai__usage__input_tokens": 40}
        self.assertEqual(backfill.corrected_usage(row("pi", usage, **raw), None)["input"], 40)
        fixed = row("pi", {**usage, "input": 40}, gen_ai__usage__input_tokens=140, usage__uncached_input_tokens=40)
        self.assertEqual(backfill.corrected_usage(fixed, None)["input"], 40)
        self.assertEqual(backfill.corrected_usage(row("condenseit", {**usage, "input": 3}, **raw), None)["input"], 3)

    def test_unpriced_models_are_reported_not_zeroed(self):
        plan, unpriced = backfill.plan_rows([row("pi", {"input": 1, "output": 1, "total": 2})], {}, None)
        self.assertEqual((plan, dict(unpriced)), ([], {"m": 1}))


class CodexTests(unittest.TestCase):
    def setUp(self):
        self.state = sqlite3.connect(":memory:")
        self.state.executescript(sync.STATE_SCHEMA)
        self.db = sqlite3.connect(":memory:")
        self.db.row_factory = sqlite3.Row
        self.db.execute("""create table usage_events (session_id, requested_model, timestamp_ms, latency_ms, failed,
            normalized_total_input_tokens, normalized_cache_read_tokens, normalized_cache_creation_tokens,
            output_tokens, reasoning_tokens, input_tokens, cache_read_tokens, cache_creation_tokens,
            cached_tokens, cache_tokens)""")
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def request(self, start, total_in=100):
        self.db.execute("insert into usage_events values (?,?,?,?,0,?,?,0,?,0,0,0,0,0,0)",
                        (SPAN["session"], "m", start, 1000, total_in, 40, 5))

    def rollout(self, *records):
        folder = self.home / "sessions"
        folder.mkdir()
        lines = [{"type": "turn_context", "payload": {"model": "m"}}]
        for second, total in records:
            usage = {"input_tokens": total, "cached_input_tokens": 0, "output_tokens": 1}
            lines.append({"type": "event_msg", "timestamp": f"1970-01-01T00:00:{second:02}Z", "payload": {
                "type": "token_count", "info": {"total_token_usage": usage, "last_token_usage": usage}}})
        (folder / f"rollout-x-{SPAN['session']}.jsonl").write_text("\n".join(map(json.dumps, lines)) + '\n"token_count"{')

    def plan(self, *spans, before=10_000_000):
        return backfill.plan_codex(self.state, self.db, spans, self.home, before)

    def test_cpamp_first_then_session_files(self):
        self.request(2000)
        self.rollout((3, 100), (8, 200), (8, 200))
        events, uncovered = self.plan(SPAN, {**SPAN, "span": "b", "start_ms": 7000, "end_ms": 8000})
        self.assertEqual([(e["event_ms"], e["usage"]["input"]) for e in events], [(3000, 60), (8000, 200)])
        self.assertEqual(uncovered, 0)

    def test_unmatched_cpamp_call_is_not_added_again_from_a_file(self):
        self.request(9000)  # ends after the span, so it has no parent
        self.rollout((4, 100))
        self.db.execute("update usage_events set normalized_cache_read_tokens=0, output_tokens=1")
        self.assertEqual(len(self.plan(SPAN)[0]), 1)

    def test_incomplete_session_records_are_skipped(self):
        self.rollout((4, None))
        self.assertEqual(self.plan(SPAN)[0], [])

    def test_late_price_repairs_a_call_sent_without_cost(self):
        self.request(2000)
        events, _ = self.plan(SPAN)
        self.assertEqual(backfill.price_codex(self.state, events, {}, lambda e: False), ([], {"m": 1}))
        self.state.execute("insert into codex_calls values (?,?,?,null,1)",
                           (sync.event_key(events[0]), 1, json.dumps(events[0])))
        rate = {"input": 1, "output": 1, "cache_read": 1, "cache_write": 1, "cache_write_1h": 1}
        priced, _ = backfill.price_codex(self.state, [], {"m": ({"base": rate, "tiers": []}, 5)}, lambda e: False)
        backfill.queue_codex(self.state, priced)
        cost, sent = self.state.execute("select cost, sent_ms from codex_calls").fetchone()
        self.assertAlmostEqual(json.loads(cost)["details"]["total"], 105e-6)
        self.assertIsNone(sent)

    def test_skips_calls_already_recorded_or_left_to_the_live_sync(self):
        self.request(2000)
        self.request(2500, total_in=300)
        events, _ = self.plan(SPAN)
        self.state.execute("insert into codex_calls (key, event_ms, event) values ('k', 1, ?)", (json.dumps(events[0]),))
        self.assertEqual([e["usage"]["input"] for e in self.plan(SPAN)[0]], [260])
        self.assertEqual(self.plan(SPAN, before=3000)[0], [])


if __name__ == "__main__":
    unittest.main()
