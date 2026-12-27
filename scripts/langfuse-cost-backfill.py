#!/usr/bin/env python3
"""One-time repair of Langfuse history: token counts and API-equivalent costs.

Uses the environment of langfuse-cost-sync.py and its newest recorded prices.
Langfuse prices a call only when it is ingested, so older calls need this:

- Calls that carry tokens get corrected counts (see docs/agent-telemetry.md) and
  a cost. Langfuse has no API to change them, so a newer version of each row is
  inserted into ClickHouse; its ReplacingMergeTree keeps the newest version.
- Codex calls get `codex model usage` children, as in the live sync, from
  CPAMP's request log and then from Codex's local session files.

Calls the sync already priced are left alone, so running this twice is safe and
a price that arrives late can be applied by running it again. Without --apply it
only reports. --apply first saves the original rows to --originals; they contain
prompts and replies. Stop langfuse-cost-sync.timer while it runs.
"""

import argparse
import collections
import fcntl
import importlib.util
import json
import os
import pathlib
import sqlite3
import subprocess
import sys
import time

_spec = importlib.util.spec_from_file_location(
    "langfuse_cost_sync", pathlib.Path(__file__).resolve().parent / "langfuse-cost-sync.py")
sync = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(sync)

CONTAINER = "langfuse-clickhouse"
SKIP_SERVICES = ("otel-smoke", "langfuse-cost-sync", "condenseit-otel-demo")
UNCACHED_INPUT = ("pi", "agy")  # agents that report input without cached tokens
PLAN = ("trace_id String, span_id String, model_id String, tier String, "
        "usage Map(String, UInt64), cost Map(String, Float64)")
ROWS = f"""
select trace_id, span_id, service_name, session_id, provided_model_name as model, model_id,
       usage_details as usage, mapFromArrays(metadata_names, metadata_values) as metadata
from events_full final
where type = 'GENERATION' and is_deleted = 0 and usage_details['total'] > 0
  and not startsWith(model_id, '{sync.MODEL_ID_PREFIX}') and name != 'codex model usage'
  and service_name not in {SKIP_SERVICES}
format JSONEachRow"""
SPANS = """
select trace_id as trace, span_id as span, service_name as service, session_id as session, user_id as host,
       toUnixTimestamp64Milli(start_time) as start_ms, toUnixTimestamp64Milli(end_time) as end_ms
from events_core final
where name = 'codex.sampling' and is_deleted = 0 and session_id != '' and end_time is not null
format JSONEachRow"""


def clickhouse(query, data=None, output=None, plan=False):
    """Run a query inside the ClickHouse container; its password never leaves it."""
    command = 'exec clickhouse-client --user langfuse --password "$CLICKHOUSE_PASSWORD" "$@"'
    external = ["--external", "--file=-", "--name=plan", f"--structure={PLAN}",
                "--format=JSONEachRow"] if plan else []
    return subprocess.run(
        ["docker", "exec", "-i", CONTAINER, "sh", "-c", command, "sh",
         "--output_format_json_quote_64bit_integers=0", "--query", query, *external],
        input=data, stdout=output or subprocess.PIPE, check=True).stdout


def read_rows(query):
    return [json.loads(line) for line in clickhouse(query).splitlines()]


# --- calls that carry tokens ------------------------------------------------

def corrected_usage(row, one_hour_writes):
    """Undo the mapping that subtracted cached tokens from uncached input."""
    usage = {k: v for k, v in row["usage"].items() if k != "total"}
    meta = row["metadata"]

    def number(key):
        return int(float(meta.get("attributes." + key) or 0))

    if row["service_name"] == "claude-code" and "attributes.input_tokens" in meta:
        read, write = number("cache_read_tokens"), number("cache_creation_tokens")
        usage = {k: v for k, v in usage.items() if not k.startswith("input")}
        usage["input"], usage["input_cached_tokens"] = number("input_tokens"), read
        ttl = meta.get("attributes.cache_ttl")
        hour = {"1h": write, "5m": 0}.get(ttl)
        if hour is None:
            output = usage.get("output", 0) + usage.get("output_reasoning_tokens", 0)
            hour = min(one_hour_writes(row["session_id"], read, write, output), write)
        usage["input_cache_creation"], usage["input_cache_creation_1h"] = write - hour, hour
    elif row["service_name"] in UNCACHED_INPUT and "attributes.usage.uncached_input_tokens" not in meta:
        if "attributes.gen_ai.usage.input_tokens" in meta:
            usage["input"] = number("gen_ai.usage.input_tokens")
    usage = {k: v for k, v in usage.items() if v or k in ("input", "output")}
    return usage


def one_hour_lookup(db):
    """Older Claude Code versions omit the cache lifetime; CPAMP recorded it."""
    # Read once: CPAMP has no session index, so a query per call is far too slow.
    hours = {tuple(r)[:4]: r[4] for r in db.execute(
        "select session_id, normalized_cache_read_tokens, normalized_cache_creation_tokens, output_tokens, "
        "json_extract(raw_json, '$.tokens.cache_creation_1h_tokens') from usage_events "
        "where normalized_cache_creation_tokens > 0 and json_valid(raw_json)")}
    return lambda *call: hours.get(call) or 0


def latest_prices(state):
    return {n: (json.loads(s), ms) for n, ms, s in state.execute(
        "select name, max(effective_ms), spec from price_versions group by name")}


def plan_rows(rows, prices, one_hour_writes):
    resolve = sync.name_resolver(prices)
    plan, unpriced = [], collections.Counter()
    for row in rows:
        name = resolve(row["model"])
        if name is None:
            unpriced[row["model"]] += 1
            continue
        spec, effective_ms = prices[name]
        usage = corrected_usage(row, one_hour_writes)
        meta = row["metadata"]
        fast = meta.get("attributes.speed") == "fast" or meta.get("service_tier") in ("priority", "fast")
        cost = sync.cost_details(usage, spec, fast)
        plan.append({"trace_id": row["trace_id"], "span_id": row["span_id"],
                     "model_id": sync.model_id_for(name, effective_ms),
                     "tier": "Priority" if fast and "fast" in spec else "Backfill",
                     "usage": {**usage, "total": sum(usage.values())}, "cost": cost})
    return plan, unpriced


def apply_rows(plan, backup):
    """Save the original rows, then insert a corrected version of each."""
    data = "\n".join(map(json.dumps, plan)).encode()
    chosen = "(trace_id, span_id) in (select trace_id, span_id from plan)"
    with open(backup, "xb") as output:
        clickhouse(f"select * from events_full final where {chosen} format Native", data, output, plan=True)
    columns = [r["name"] for r in read_rows(
        "select name from system.columns where database = currentDatabase() and table = 'events_full' "
        "and default_kind not in ('MATERIALIZED', 'ALIAS') order by position format JSONEachRow")]
    replaced = {
        "model_id": "plan.model_id", "usage_details": "plan.usage",
        "cost_details": "mapApply((k, v) -> (k, toDecimal64(v, 12)), plan.cost)",
        "usage_pricing_tier_id": "null", "usage_pricing_tier_name": "plan.tier",
        "metadata_names": "arrayConcat(e.metadata_names, ['cost_backfilled_at'])",
        "metadata_values": "arrayConcat(e.metadata_values, [toString(now())])",
        "updated_at": "now64(6)", "event_ts": "now64(6)"}
    values = ", ".join(replaced.get(c, f"e.{c}") for c in columns)
    clickhouse(f"insert into events_full ({', '.join(columns)}) select {values} from events_full as e final "
               # External tables work only for selects, so the insert reads the plan with input().
               f"inner join (select * from input('{PLAN}')) as plan "
               "on e.trace_id = plan.trace_id and e.span_id = plan.span_id format JSONEachRow", data)


# --- Codex calls ------------------------------------------------------------

def call_identity(event):
    usage = event["usage"]
    return (event["session"], sum(v for k, v in usage.items() if k.startswith("input")),
            usage["input_cached_tokens"], usage["output"] + usage["output_reasoning_tokens"])


def make_event(span, model, event_ms, total_in, read, write, output, reasoning):
    return sync.codex_event({
        "conversation_id": span["session"], "model": model, "event_timestamp": sync.iso(event_ms),
        "input_token_count": total_in, "cached_token_count": read, "cache_write_token_count": write,
        "output_token_count": output, "reasoning_token_count": reasoning,
        "host_name": span["host"], "service_name": span["service"]})


def cpamp_events(db, sessions, before_ms):
    """Successful CPAMP requests in sessions Langfuse knows. timestamp_ms is the start."""
    for r in db.execute("select * from usage_events where failed=0 and session_id != '' "
                        "and timestamp_ms+coalesce(latency_ms,0)<? order by timestamp_ms", (before_ms,)):
        if r["session_id"] not in sessions:
            continue
        parts = sync.ec.token_parts(dict(r))
        event = make_event(sessions[r["session_id"]], r["requested_model"], r["timestamp_ms"] + (r["latency_ms"] or 0),
                           parts["input"], parts["cache_read"], parts["cache_write"], parts["output"],
                           r["reasoning_tokens"] or 0)
        if event and sum(event["usage"].values()):
            yield event


def rollout_events(path, span):
    """Per-call token counts from one Codex session file."""
    model, seen = None, None
    with open(path, encoding="utf-8") as lines:
        for line in lines:
            if '"turn_context"' not in line and '"token_count"' not in line:
                continue
            try:
                record = json.loads(line)
            except ValueError:
                continue  # a line cut short by a crash
            payload = record.get("payload") or {}
            if record.get("type") == "turn_context":
                model = payload.get("model") or model
            elif payload.get("type") == "token_count" and payload.get("info") and model:
                info = payload["info"]
                total, last = info.get("total_token_usage"), info.get("last_token_usage") or {}
                if total == seen:
                    continue  # rate-limit updates repeat the previous counts
                seen = total
                event = make_event(span, model, sync.parse_ms(record["timestamp"]), last.get("input_tokens"),
                                   last.get("cached_input_tokens"), last.get("cache_write_input_tokens"),
                                   last.get("output_tokens"), last.get("reasoning_output_tokens"))
                if event:
                    yield event


def plan_codex(state, db, spans, codex_home, before_ms):
    """Events to add. Session files only fill calls that CPAMP doesn't cover."""
    sessions, by_session = {}, collections.defaultdict(list)
    for span in spans:
        sessions.setdefault(span["session"], span)
        by_session[span["session"]].append(span)
    known = collections.Counter(call_identity(json.loads(e)) for (e,) in state.execute(
        "select event from codex_calls"))
    events, covered = [], set()

    def add(event):
        identity = call_identity(event)
        if known[identity]:
            known[identity] -= 1  # already sent by the live sync or an earlier run
        else:
            events.append(event)

    for event in cpamp_events(db, sessions, before_ms):
        parent = sync.pick_parent(event["event_ms"], by_session[event["session"]])
        if parent:
            covered.add(parent["span"])
        add(event)
    # A CPAMP call that matched no span must not be added again from a session file.
    known.update(call_identity(event) for event in events)
    for path in sorted(pathlib.Path(codex_home).glob("*sessions/**/rollout-*.jsonl")):
        session = path.stem[-36:]
        missing = [s for s in by_session.get(session, []) if s["span"] not in covered]
        for event in rollout_events(path, sessions[session]) if missing else ():
            parent = sync.pick_parent(event["event_ms"], [s for s in missing if s["span"] not in covered])
            if parent and event["event_ms"] < before_ms:
                covered.add(parent["span"])
                add(event)
    return events, sum(s["span"] not in covered and s["end_ms"] < before_ms for s in spans)


def price_codex(state, events, prices, is_fast):
    """Pair events with a cost at the newest price, and return the unpriced ones.

    Includes calls the live sync gave up waiting for and sent without a cost.
    """
    resolve, priced, unpriced = sync.name_resolver(prices), [], collections.Counter()
    unsent = [json.loads(e) for (e,) in state.execute(
        "select event from codex_calls where cost is null and sent_ms is not null")]
    for event in events + unsent:
        name = resolve(event["model"])
        if name is None:
            unpriced[event["model"]] += 1
            continue
        spec, effective_ms = prices[name]
        priced.append((event, {"details": sync.cost_details(event["usage"], spec, is_fast(event)),
                               "effective_ms": effective_ms}))
    return priced, unpriced


def queue_codex(state, priced):
    """Store frozen costs and mark the calls for sending."""
    for event, cost in priced:
        key = sync.event_key(event)
        state.execute("insert or ignore into codex_calls (key, event_ms, event) values (?,?,?)",
                      (key, event["event_ms"], json.dumps(event)))
        state.execute("update codex_calls set cost=?, sent_ms=null where key=? and cost is null",
                      (json.dumps(cost), key))
    state.commit()


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--apply", action="store_true", help="write the changes (default: report only)")
    parser.add_argument("--originals", type=pathlib.Path, help="directory for the original rows (with --apply)")
    parser.add_argument("--codex-home", default=os.path.expanduser("~/.codex"))
    args = parser.parse_args()
    if args.apply and not args.originals:
        parser.error("--apply needs --originals")

    os.umask(0o077)
    state_path = pathlib.Path(os.environ["STATE_DB"])
    db = sync.ec.open_db(os.environ["CPAMP_DB"])
    with open(state_path.with_suffix(".lock"), "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        state = sqlite3.connect(state_path)
        prices = latest_prices(state)
        plan, unpriced = plan_rows(read_rows(ROWS), prices, one_hour_lookup(db))
        first = sync.get_meta(state, "codex_first") if prices else None
        if first is None:
            raise RuntimeError("run langfuse-cost-sync.py first; it records the prices")
        before_ms, is_fast = int(first), sync.fast_lookup(db)
        events, uncovered = plan_codex(state, db, read_rows(SPANS), args.codex_home, before_ms)
        priced, codex_unpriced = price_codex(state, events, prices, is_fast)
        unpriced.update(codex_unpriced)
        codex_usd = sum(cost["details"]["total"] for _, cost in priced)
        print(json.dumps({"rows": len(plan), "rows_usd": round(sum(p["cost"]["total"] for p in plan), 2),
                          "codex_calls": len(priced), "codex_usd": round(codex_usd, 2),
                          "codex_calls_without_a_source": uncovered,
                          "unpriced": dict(unpriced)}, indent=1))
        if not args.apply:
            return
        if plan:
            args.originals.mkdir(parents=True, exist_ok=True)
            backup = args.originals / f"backfill-originals-{int(time.time())}.native"
            apply_rows(plan, backup)
            print("original rows saved to", backup)
        queue_codex(state, priced)
        langfuse = sync.Langfuse.from_env()
        sent, waiting, _ = sync.send_codex(state, langfuse, int(time.time() * 1000), is_fast)
        print(json.dumps({"codex_sent": sent, "codex_waiting": waiting}))


if __name__ == "__main__":
    try:
        main()
    except (OSError, RuntimeError, ValueError, KeyError, sqlite3.Error, subprocess.CalledProcessError) as error:
        print(f"Langfuse cost backfill failed: {error!r}", file=sys.stderr)
        sys.exit(1)
