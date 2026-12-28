"""Unit tests for scripts/langfuse-cost-sync.py."""

import importlib.util
import json
import re
import sqlite3
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location("langfuse_cost_sync", ROOT / "scripts" / "langfuse-cost-sync.py")
sync = importlib.util.module_from_spec(spec)
spec.loader.exec_module(sync)

T0 = 1_800_000_000_000


def price(prompt, output, read=None, write=None):
    return {"prompt_per_1m": prompt, "completion_per_1m": output, "cache_per_1m": 0,
            "cache_read_per_1m": read or 0, "cache_creation_per_1m": write or 0,
            "prompt_configured": 1, "cache_read_configured": read is not None,
            "cache_creation_configured": write is not None}


def new_state():
    state = sqlite3.connect(":memory:")
    state.executescript(sync.STATE_SCHEMA)
    return state


def stream(**overrides):
    return {"conversation_id": "s1", "model": "sub/m", "event_timestamp": "2027-01-15T08:00:10.000Z",
            "input_token_count": "1000", "cached_token_count": "600", "cache_write_token_count": "100",
            "output_token_count": "50", "reasoning_token_count": "20", "host_name": "h",
            "service_name": "codex_cli_rs", **overrides}


class FakeLangfuse:
    def __init__(self, spans=(), fail=False):
        self.spans, self.fail, self.sent, self.requests = list(spans), fail, [], []

    def request(self, method, path, body=None):
        names = {b["modelName"]: p for _, p, b in self.requests}
        if names.get(body["modelName"], path) != path:  # as the real API does
            raise RuntimeError("Model name already exists in project")
        self.requests.append((method, path, body))

    def sampling_spans(self, *_args):
        return self.spans

    def send_span(self, span, service):
        if self.fail:
            raise RuntimeError("down")
        self.sent.append(span)


class PriceTests(unittest.TestCase):
    def test_upstream_price_wins_like_cpamp(self):
        prices = {"sub/m": price(9, 9), "m": price(2, 10), "sub/only": price(3, 4)}
        specs = sync.build_specs(prices, {}, {"sub/m": "m", "alias": "m", "gone": "nowhere"})
        self.assertEqual(specs["sub/m"]["base"]["input"], 2)
        self.assertEqual(specs["alias"]["base"]["input"], 2)
        self.assertEqual(specs["only"]["base"]["input"], 3)  # bare name, one unambiguous price
        self.assertNotIn("gone", specs)

    def test_conflicting_prefixed_prices_are_not_guessed(self):
        self.assertNotIn("m", sync.build_specs({"a/m": price(1, 1), "b/m": price(2, 2)}, {}, {}))

    def test_float_noise_is_not_a_price_change(self):
        state = new_state()
        first = sync.build_specs({"m": price(4, 20, 0.2)}, {}, {})
        noisy = sync.build_specs({"m": price(4, 20, 0.19999999999999998)}, {}, {})
        self.assertEqual(sync.record_versions(state, first, T0), ["m"])
        self.assertEqual(sync.record_versions(state, noisy, T0 + 1), [])

    def test_every_name_matches_exactly_one_pattern(self):
        names = {"m", "sub/m", "m-high", "a/b/m", "hf:org/M-1.5", "GLM 5.3 Flash", "~x/y:free"}
        patterns = sync.match_patterns(names)
        for name in names:
            self.assertEqual([n for n, p in patterns.items() if re.match(p, name)], [name])
        self.assertRegex("m-low", patterns["m"])          # effort suffix
        self.assertRegex("new-route/m", patterns["m"])    # gateway prefix added later
        self.assertNotRegex("m-mini", patterns["m"])
        for reported, name in {"sub/m-high": "sub/m", "x/m-high": "m-high", "m": "m", "m-mini": None}.items():
            self.assertLessEqual(sum(bool(re.match(p, reported)) for p in patterns.values()), 1, reported)
            self.assertEqual(sync.name_resolver(names)(reported), name)
        self.assertNotRegex("m2", patterns["m"])

    def test_price_change_adds_a_model_and_keeps_the_old_one(self):
        state, langfuse = new_state(), FakeLangfuse()
        sync.record_versions(state, sync.build_specs({"m": price(2, 10)}, {}, {}), T0)
        self.assertEqual(sync.sync_models(state, langfuse), (1, []))
        self.assertEqual(sync.sync_models(state, langfuse), (0, []))
        sync.record_versions(state, sync.build_specs({"m": price(1, 5)}, {}, {}), T0 + 5000)
        self.assertEqual(sync.sync_models(state, langfuse), (1, []))
        self.assertEqual({r[0] for r in langfuse.requests}, {"PUT"})
        self.assertEqual(len({r[1] for r in langfuse.requests}), 2)
        self.assertLess(langfuse.requests[0][2]["startDate"], langfuse.requests[1][2]["startDate"])
        self.assertEqual(sync.spec_at(state, "m", T0 + 4999)[0]["base"]["input"], 2)
        self.assertEqual(sync.spec_at(state, "m", T0 + 5000)[0]["base"]["input"], 1)

    def test_one_refused_price_does_not_block_the_rest(self):
        state, langfuse = new_state(), FakeLangfuse()
        langfuse.requests.append(("PUT", "/taken", {"modelName": "a"}))
        sync.record_versions(state, sync.build_specs({"a": price(1, 1), "b": price(1, 1)}, {}, {}), T0)
        count, errors = sync.sync_models(state, langfuse)
        self.assertEqual((count, len(errors)), (1, 1))

    def test_context_tiers_and_one_hour_cache_writes(self):
        tier = {**price(4, 15, 0.2, 5), "threshold_tokens": 1000}
        spec = sync.build_specs({"m": price(2, 10, 0.1, 2.5)}, {"m": [tier]}, {})["m"]
        request = sync.model_request("m", "^m$", spec, T0)
        standard, large = request["pricingTiers"]
        self.assertAlmostEqual(standard["prices"]["input_cache_creation_1h"], 4e-6)
        self.assertAlmostEqual(standard["prices"]["output_reasoning_tokens"], 10e-6)
        self.assertEqual(large["conditions"][0]["value"], 1000)
        self.assertAlmostEqual(large["prices"]["input"], 4e-6)

    def test_priority_tier_replaces_standard_prices(self):
        book = {"m": price(2, 10, 0.1)}
        spec = sync.build_specs(book, {}, {}, {"m": price(4, 20, 0.2)})["m"]
        usage = {"input": 1_000_000, "output": 0}
        self.assertAlmostEqual(sync.cost_details(usage, spec)["total"], 2)
        self.assertAlmostEqual(sync.cost_details(usage, spec, fast=True)["total"], 4)
        tier = sync.model_request("m", "^m$", spec, T0)["pricingTiers"][1]
        self.assertEqual((tier["priority"], tier["conditions"][0]["key"]), (1, "service_tier"))
        self.assertNotIn("fast", sync.build_specs(book, {}, {})["m"])

    def test_costs_agree_with_effective_cost(self):
        prices = {"m": {**price(2, 10, 0.1, 2.5), "completion_configured": 1}}
        tiers = {"m": [{**price(4, 15, 0.2, 5), "threshold_tokens": 1000}]}
        spec = sync.build_specs(prices, tiers, {})["m"]
        for total_in in (1000, 1001):
            row = {"resolved_model": "m", "requested_model": "m", "normalized_total_input_tokens": total_in,
                   "normalized_cache_read_tokens": 600, "normalized_cache_creation_tokens": 100,
                   "output_tokens": 50}
            event = sync.codex_event(stream(input_token_count=str(total_in)))
            self.assertAlmostEqual(sync.cost_details(event["usage"], spec)["total"],
                                   sync.ec.event_cost(row, prices, tiers)[0], places=12)


class CodexTests(unittest.TestCase):
    def setUp(self):
        self.state = new_state()
        self.event = sync.codex_event(stream())
        self.now = self.event["event_ms"] + 60_000
        self.span = {"trace": "t" * 32, "span": "p" * 16,
                     "start_ms": self.event["event_ms"] - 5000, "end_ms": self.event["event_ms"] + 2}

    def add(self, streams):
        loki = type("L", (), {"events": lambda *_: iter(streams)})()
        return sync.collect_codex(self.state, loki, 0, self.now)

    def set_price(self, prompt, when):
        sync.record_versions(self.state, sync.build_specs({"sub/m": price(prompt, 10, 0.1)}, {}, {}), when)

    def test_token_segments_do_not_overlap(self):
        self.assertEqual(self.event["usage"], {"input": 300, "input_cached_tokens": 600,
                         "input_cache_creation": 100, "output": 30, "output_reasoning_tokens": 20})
        self.assertIsNone(sync.codex_event({"model": "m"}))

    def test_sent_once_under_its_model_call(self):
        self.set_price(2, 0)
        self.assertEqual(self.add([stream(), stream()]), 1)
        langfuse = FakeLangfuse([{**self.span, "span": "x" * 16, "start_ms": 0, "end_ms": 10}, self.span])
        self.assertEqual(sync.send_codex(self.state, langfuse, self.now)[0], 1)
        self.assertEqual(self.add([stream()]), 0)
        self.assertEqual(sync.send_codex(self.state, langfuse, self.now)[0], 0)
        self.assertEqual(langfuse.sent[0]["parentSpanId"], "p" * 16)
        self.assertEqual(langfuse.sent[0]["traceId"], "t" * 32)

    def test_retry_keeps_the_first_price(self):
        self.set_price(2, 0)
        self.add([stream()])
        with self.assertRaises(RuntimeError):
            sync.send_codex(self.state, FakeLangfuse([self.span], fail=True), self.now)
        self.state.execute("delete from price_versions")
        self.set_price(200, 0)
        langfuse = FakeLangfuse([self.span])
        sync.send_codex(self.state, langfuse, self.now)
        attributes = {a["key"]: a["value"].get("stringValue") for a in langfuse.sent[0]["attributes"]}
        cost = json.loads(attributes["langfuse.observation.cost_details"])
        self.assertAlmostEqual(cost["input"], 300 * 2e-6)

    def test_uses_the_price_at_the_time_of_the_call(self):
        self.set_price(2, 0)
        self.set_price(200, self.event["event_ms"] + 1)
        self.add([stream()])
        cost = sync.freeze_cost(self.state, sync.event_key(self.event), self.event, str)
        self.assertAlmostEqual(cost["details"]["input"], 300 * 2e-6)

    def test_effort_suffix_is_priced(self):
        self.set_price(2, 0)
        self.add([stream(model="sub/m-high")])
        self.assertEqual(sync.send_codex(self.state, FakeLangfuse([self.span]), self.now), (1, 0, set()))

    def test_waits_for_missing_price_and_late_trace(self):
        self.add([stream()])
        self.assertEqual(sync.send_codex(self.state, FakeLangfuse([self.span]), self.now),
                         (0, 1, {"sub/m"}))
        self.set_price(2, 0)
        self.assertEqual(sync.send_codex(self.state, FakeLangfuse(), self.now)[:2], (0, 1))
        late = FakeLangfuse()
        self.assertEqual(sync.send_codex(self.state, late, self.now + sync.PARENT_WAIT_MS)[0], 1)
        self.assertNotIn("parentSpanId", late.sent[0])  # still counted in its session
        # A resend keeps its place even if the trace has arrived since.
        self.state.execute("update codex_calls set sent_ms=null")
        again = FakeLangfuse([self.span])
        sync.send_codex(self.state, again, self.now + sync.PARENT_WAIT_MS)
        self.assertEqual(again.sent[0], late.sent[0])


if __name__ == "__main__":
    unittest.main()
