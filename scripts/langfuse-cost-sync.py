#!/usr/bin/env python3
"""Give Langfuse API-equivalent costs, with CPAMP's price book as the source of truth.

Each run does two things:

1. Prices. Every CPAMP price becomes a dated, project-owned Langfuse model
   definition. A changed price adds a newer definition and never edits an old
   one. Langfuse prices a generation when it is ingested and stores the result,
   so costs already recorded keep the price that applied at the time.
2. Codex. Codex reports tokens in log events (Loki), not on its model-call
   spans. Each completed call becomes one child generation under its span,
   carrying the tokens and an explicit cost. The amount is stored in the state
   database before sending and is never recomputed.

Price rules (segments, context tiers, 1-hour cache writes) come from
effective-cost.py, so totals agree with the CPAMP usage exports.
CPAMP is opened read-only. Nothing is ever deleted from Langfuse.

Configuration (environment): CPAMP_DB, STATE_DB, LANGFUSE_URL, LOKI_URL,
LOKI_USERNAME and LOKI_PASSWORD_FILE (if Loki needs a login),
LOKI_USERNAME and LOKI_PASSWORD_FILE (if Loki needs a login),
LANGFUSE_PUBLIC_KEY_FILE, LANGFUSE_SECRET_KEY_FILE.
"""

import argparse
import base64
import datetime as dt
import fcntl
import hashlib
import importlib.util
import json
import os
import pathlib
import re
import sqlite3
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

_spec = importlib.util.spec_from_file_location(
    "effective_cost", pathlib.Path(__file__).resolve().parent / "effective-cost.py")
ec = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ec)

MODEL_ID_PREFIX = "cpamp-"
EFFORT = r"(?:-(?:minimal|low|medium|high|xhigh|max))?"
MINUTE = 60_000
SETTLE_MS = MINUTE // 2            # let Loki and Langfuse finish ingesting a call
OVERLAP_MS = 6 * 60 * MINUTE       # re-read window; the state database removes duplicates
PARENT_WAIT_MS = 15 * MINUTE       # how long to wait for a late trace
PRICE_WAIT_MS = 7 * 24 * 60 * MINUTE  # how long to wait for a missing price
LOKI_PAGE = 5000
LOKI_QUERY = ('{service_name=~"codex.*|T3 Code"} | event_name="codex.sse_event" '
              '| event_kind="response.completed" | input_token_count!=""')

STATE_SCHEMA = """
create table if not exists price_versions (
  name text, effective_ms integer, spec text not null, primary key (name, effective_ms));
create table if not exists codex_calls (
  key text primary key, event_ms integer not null, event text not null,
  cost text, sent_ms integer);
create table if not exists meta (key text primary key, value text not null);
"""


# --- prices -----------------------------------------------------------------

def clean(rate):
    """Drop float noise such as 0.19999999999999998."""
    return float(f"{rate:.10g}")


def rates(price):
    """Per-million rates for one price row, using effective-cost.py's fallbacks."""
    prompt = price["prompt_per_1m"]
    read = price["cache_read_per_1m"] if price.get("cache_read_configured") else (
        price.get("cache_per_1m") or prompt * 0.1)
    write = price["cache_creation_per_1m"] if price.get("cache_creation_configured") else prompt
    return {"input": clean(prompt), "output": clean(price["completion_per_1m"]),
            "cache_read": clean(read), "cache_write": clean(write),
            "cache_write_1h": clean(prompt * ec.CACHE_WRITE_1H_MULTIPLIER)}


def build_specs(prices, tiers, resolved, fast=None):
    """Map each model name an agent may report to its CPAMP price.

    `resolved` maps requested to upstream names as CPA routed them. Like CPAMP,
    the upstream name's price wins over the requested name's. `fast` holds the
    price rows for the priority service tier.
    """
    def spec(book_name):
        value = {"base": rates(prices[book_name]), "tiers": [
            {"above": t["threshold_tokens"], **rates(t)} for t in tiers.get(book_name, [])]}
        if fast and book_name in fast:
            value["fast"] = rates(fast[book_name])
        return value

    priced = {n for n, p in prices.items() if p.get("prompt_configured")}
    specs = {}
    for name in priced | set(resolved):
        # Without an observed route, strip the gateway prefix to find the upstream name.
        upstream = resolved.get(name) or name.partition("/")[2]
        source = upstream if upstream in priced else name
        if source in priced:
            specs[name] = spec(source)
    # An agent may report the upstream name where only prefixed prices exist.
    # Add it when every prefixed price agrees; a guess would be locked in.
    bare = {}
    for name, value in specs.items():
        prefix, _, rest = name.partition("/")
        if rest and rest not in specs:
            bare.setdefault(rest, []).append(value)
    for name, values in bare.items():
        if all(v == values[0] for v in values):
            specs[name] = values[0]
    return specs


def match_patterns(names):
    """Anchored patterns in which each explicit name matches only its own.

    Names also match with a reasoning-effort suffix, and unprefixed names match
    behind an unknown gateway prefix, so a new route is priced on first use.
    """
    bodies = {n: ("" if "/" in n else r"(?:[A-Za-z0-9_.-]+/)?") + re.escape(n) + EFFORT for n in names}
    patterns = {}
    for name, body in bodies.items():
        regex = re.compile(f"^{body}$")
        # Exclude more specific names together with their own suffixes and prefixes.
        others = {n for n in names if n != name and regex.match(n)}
        # `route/m-high` could be `route/m` or `m-high`; the explicit route wins.
        stem = re.sub(EFFORT + "$", "", name)
        if "/" not in name and stem != name:
            others |= {n for n in names if n.partition("/")[2] == stem}
        guard = f"(?!(?:{'|'.join(bodies[n] for n in sorted(others))})$)" if others else ""
        patterns[name] = f"^{guard}{body}$"
    return patterns


def name_resolver(names):
    """Find the priced name for a reported model, by the same rules as Langfuse."""
    names, patterns, cache = set(names), [], {}

    def resolve(model):
        if model in names:
            return model
        if model not in cache:
            if not patterns:
                patterns.extend((n, re.compile(p)) for n, p in match_patterns(names).items())
            cache[model] = next((n for n, p in patterns if p.match(model)), None)
        return cache[model]
    return resolve


def usage_prices(rate):
    """Langfuse usage types to USD per token, covering every agent's key names."""
    per_token = {k: float(f"{v / 1e6:.12g}") for k, v in rate.items() if k != "above"}
    return {
        "input": per_token["input"],
        "input_cached_tokens": per_token["cache_read"],
        "input_cached": per_token["cache_read"],
        "input_cache_read": per_token["cache_read"],
        "input_cache_creation": per_token["cache_write"],
        "input_cache_creation_5m": per_token["cache_write"],
        "input_cache_creation_1h": per_token["cache_write_1h"],
        "output": per_token["output"],
        "output_reasoning_tokens": per_token["output"],
        "output_reasoning": per_token["output"],
    }


def model_request(title, pattern, spec, effective_ms):
    tiers = [{"name": "Standard", "isDefault": True, "priority": 0, "conditions": [],
              "prices": usage_prices(spec["base"])}]
    # Lower priority numbers are tried first: the priority service tier, then the
    # largest threshold. Alloy sets `service_tier` from each agent's own field.
    if "fast" in spec:
        tiers.append({"name": "Priority", "isDefault": False, "priority": 1,
                      "conditions": [{"source": "metadata", "key": "service_tier", "operator": "in",
                                      "values": ["priority", "fast"]}],
                      "prices": usage_prices(spec["fast"])})
    for i, tier in enumerate(sorted(spec["tiers"], key=lambda t: -t["above"]), len(tiers)):
        tiers.append({"name": f"Over {tier['above']} input tokens", "isDefault": False, "priority": i,
                      "conditions": [{"usageDetailPattern": "^input", "operator": "gt",
                                      "value": tier["above"], "caseSensitive": False}],
                      "prices": usage_prices(tier)})
    return {"modelName": title, "matchPattern": pattern, "unit": "TOKENS",
            "startDate": iso(effective_ms), "pricingTiers": tiers}


def record_versions(state, specs, now_ms):
    """Append a version for each new or changed price; return the changed names."""
    changed = []
    for name, spec in sorted(specs.items()):
        text = json.dumps(spec, sort_keys=True)
        last = state.execute("select spec from price_versions where name=? "
                             "order by effective_ms desc limit 1", (name,)).fetchone()
        if last is None or last[0] != text:
            state.execute("insert into price_versions values (?,?,?)", (name, now_ms, text))
            changed.append(name)
    state.commit()
    return changed


def spec_at(state, name, when_ms):
    """The price in force at a moment; before the first record, the first known one."""
    row = state.execute("select spec, effective_ms from price_versions where name=? and effective_ms<=? "
                        "order by effective_ms desc limit 1", (name, when_ms)).fetchone()
    row = row or state.execute("select spec, effective_ms from price_versions where name=? "
                               "order by effective_ms limit 1", (name,)).fetchone()
    return (json.loads(row[0]), row[1]) if row else (None, None)


def model_id_for(name, effective_ms):
    return MODEL_ID_PREFIX + digest(f"{name}|{effective_ms}")[:24]


def sync_models(state, langfuse):
    """Publish the newest version of every price that Langfuse doesn't have yet.

    Returns the number published and an error per price Langfuse refused.
    """
    latest = {n: (ms, json.loads(s)) for n, ms, s in state.execute(
        "select name, max(effective_ms), spec from price_versions group by name")}
    first = dict(state.execute("select name, min(effective_ms) from price_versions group by name"))
    patterns = match_patterns(set(latest))
    # Fingerprints cover the pattern too: a new name can change its neighbours'.
    published = json.loads(get_meta(state, "published", "{}"))
    count, errors = 0, []
    for name, (effective_ms, spec) in sorted(latest.items()):
        fingerprint = digest(json.dumps([patterns[name], spec, effective_ms], sort_keys=True))
        if published.get(name) == fingerprint:
            continue
        model_id = model_id_for(name, effective_ms)
        # Langfuse requires unique model names, so later versions carry their date.
        # Only the pattern is used for matching; the newest start date wins.
        title = name if effective_ms == first[name] else f"{name} @ {iso(effective_ms)}"
        try:
            langfuse.request("PUT", "/api/public/models/" + model_id,
                             model_request(title, patterns[name], spec, effective_ms))
        except RuntimeError as error:
            errors.append(f"{name}: {error}")
            continue
        published[name] = fingerprint
        set_meta(state, "published", json.dumps(published))
        count += 1
    return count, errors


# --- Codex calls ------------------------------------------------------------

def codex_event(stream):
    """Normalize one Loki event; None if it lacks what a cost needs."""
    try:
        total_in = int(stream["input_token_count"])
        read = min(int(stream.get("cached_token_count") or 0), total_in)
        write = min(int(stream.get("cache_write_token_count") or 0), total_in - read)
        output = int(stream["output_token_count"])
        reasoning = min(int(stream.get("reasoning_token_count") or 0), output)
        return {"session": stream["conversation_id"], "model": stream["model"],
                "event_ms": parse_ms(stream["event_timestamp"]), "host": stream.get("host_name") or "",
                "service": stream.get("service_name") or "",
                "usage": {"input": total_in - read - write, "input_cached_tokens": read,
                          "input_cache_creation": write, "output": output - reasoning,
                          "output_reasoning_tokens": reasoning}}
    except (KeyError, TypeError, ValueError):
        return None


def event_key(event):
    return digest(json.dumps([event["session"], event["event_ms"], event["model"], event["usage"]],
                             sort_keys=True))


def cost_details(usage, spec, fast=False):
    total_in = sum(v for k, v in usage.items() if k.startswith("input"))
    rate = spec["base"]
    for tier in sorted(spec["tiers"], key=lambda t: t["above"]):
        if total_in > tier["above"]:
            rate = tier
    if fast and "fast" in spec:
        rate = spec["fast"]
    prices = usage_prices(rate)
    costs = {k: v * prices[k] for k, v in usage.items() if k in prices}
    costs["total"] = sum(costs.values())
    return costs


def pick_parent(event_ms, spans):
    """The sampling span that was open when the response completed."""
    open_spans = [s for s in spans if s["start_ms"] <= event_ms <= s["end_ms"] + 2000]
    return min(open_spans, key=lambda s: abs(s["end_ms"] - event_ms), default=None)


def call_span(key, event, cost, parent):
    """One OTLP span; IDs derive from the call, so a resend replaces, never adds."""
    attributes = {
        "langfuse.observation.type": "generation",
        "langfuse.observation.model.name": event["model"],
        "langfuse.observation.usage_details": json.dumps(
            {**event["usage"], "total": sum(event["usage"].values())}),
        "langfuse.session.id": event["session"],
        "langfuse.user.id": event["host"],
        "langfuse.trace.metadata.harness": "codex",
        "langfuse.trace.tags": ["harness:codex"],
        "langfuse.observation.metadata.usage_source": "codex.sse_event",
    }
    if cost:
        attributes["langfuse.observation.cost_details"] = json.dumps(cost["details"])
        attributes["langfuse.observation.metadata.price_source"] = "cpamp"
        attributes["langfuse.observation.metadata.price_effective"] = iso(cost["effective_ms"])
    start_ms = parent["start_ms"] if parent else event["event_ms"]
    span = {"traceId": parent["trace"] if parent else digest("codex-session|" + event["session"])[:32],
            "spanId": digest("codex-call|" + key)[:16], "name": "codex model usage", "kind": 1,
            "startTimeUnixNano": str(start_ms * 1_000_000),
            "endTimeUnixNano": str(max(event["event_ms"], start_ms) * 1_000_000),
            "attributes": [attribute(k, v) for k, v in attributes.items()]}
    if parent:
        span["parentSpanId"] = parent["span"]
    return span


def attribute(key, value):
    if isinstance(value, list):
        return {"key": key, "value": {"arrayValue": {"values": [{"stringValue": v} for v in value]}}}
    return {"key": key, "value": {"stringValue": value}}


def collect_codex(state, loki, start_ms, end_ms):
    added = 0
    for stream in loki.events(start_ms, end_ms):
        event = codex_event(stream)
        if event and event["event_ms"] >= start_ms:
            added += state.execute("insert or ignore into codex_calls (key, event_ms, event) values (?,?,?)",
                                   (event_key(event), event["event_ms"], json.dumps(event))).rowcount
    state.commit()
    return added


def freeze_cost(state, key, event, resolve, is_fast=lambda event: False):
    """Price a call once. Later runs and resends reuse the stored amount."""
    spec, effective_ms = spec_at(state, resolve(event["model"]), event["event_ms"])
    if spec is None:
        return None
    cost = {"details": cost_details(event["usage"], spec, is_fast(event)), "effective_ms": effective_ms}
    state.execute("update codex_calls set cost=? where key=? and cost is null", (json.dumps(cost), key))
    state.commit()
    return cost


def send_codex(state, langfuse, now_ms, is_fast=lambda event: False):
    pending = [(k, json.loads(e), json.loads(c) if c else None) for k, e, c in state.execute(
        "select key, event, cost from codex_calls where sent_ms is null order by event_ms")]
    resolve = name_resolver(n for (n,) in state.execute("select distinct name from price_versions"))
    spans_by_session, sent, waiting, unpriced = {}, 0, 0, set()
    for key, event, cost in pending:
        age = now_ms - event["event_ms"]
        cost = cost or freeze_cost(state, key, event, resolve, is_fast)
        if cost is None:
            unpriced.add(event["model"])
            if age < PRICE_WAIT_MS:
                waiting += 1
                continue
        session = event["session"]
        if "parent" not in event and session not in spans_by_session:
            events = [e["event_ms"] for _, e, _ in pending if e["session"] == session]
            spans_by_session[session] = langfuse.sampling_spans(
                session, min(events) - 60 * MINUTE, max(events) + MINUTE)
        if "parent" not in event:
            parent = pick_parent(event["event_ms"], spans_by_session[session])
            if parent is None and age < PARENT_WAIT_MS:
                waiting += 1
                continue
            # Fix the call's place before sending, so a resend replaces it.
            event["parent"] = parent
            state.execute("update codex_calls set event=? where key=?", (json.dumps(event), key))
            state.commit()
        parent = event["parent"]
        langfuse.send_span(call_span(key, event, cost, parent), event["service"])
        state.execute("update codex_calls set sent_ms=? where key=?", (now_ms, key))
        state.commit()
        sent += 1
    return sent, waiting, unpriced


# --- clients ----------------------------------------------------------------

class Langfuse:
    def __init__(self, url, public_key, secret_key):
        self.url = url.rstrip("/")
        token = base64.b64encode(f"{public_key}:{secret_key}".encode()).decode()
        self.headers = {"Authorization": "Basic " + token, "Content-Type": "application/json",
                        "x-langfuse-ingestion-version": "4"}

    @classmethod
    def from_env(cls):
        return cls(os.environ["LANGFUSE_URL"],
                   *(pathlib.Path(os.environ[f"LANGFUSE_{k}_KEY_FILE"]).read_text().strip()
                     for k in ("PUBLIC", "SECRET")))

    def request(self, method, path, body=None):
        return http_json(self.url + path, method, self.headers, body)

    def observations(self, **params):
        cursor = None
        while True:
            query = {**params, "limit": 1000, **({"cursor": cursor} if cursor else {})}
            page = self.request("GET", "/api/public/v2/observations?" + urllib.parse.urlencode(query))
            yield from page["data"]
            cursor = (page.get("meta") or {}).get("cursor")
            if not cursor:
                return

    def sampling_spans(self, session, start_ms, end_ms):
        return [{"trace": o["traceId"], "span": o["id"], "start_ms": parse_ms(o["startTime"]),
                 "end_ms": parse_ms(o["endTime"])}
                for o in self.observations(sessionId=session, name="codex.sampling",
                                           fromStartTime=iso(start_ms), toStartTime=iso(end_ms))
                if o.get("endTime")]

    def send_span(self, span, service):
        reply = self.request("POST", "/api/public/otel/v1/traces", {"resourceSpans": [{
            "resource": {"attributes": [attribute("service.name", service)]},
            "scopeSpans": [{"scope": {"name": "langfuse-cost-sync"}, "spans": [span]}]}]})
        rejected = ((reply or {}).get("partialSuccess") or {}).get("rejectedSpans")
        if int(rejected or 0):
            raise RuntimeError("Langfuse rejected a usage span")

    def unpriced_models(self, start_ms, end_ms):
        """Models whose recent calls have tokens but no cost."""
        return {o.get("model") or o.get("providedModelName") or "unknown"
                for o in self.observations(type="GENERATION", fields="core,model,usage",
                                           fromStartTime=iso(start_ms), toStartTime=iso(end_ms))
                if sum((o.get("usageDetails") or {}).values()) and o.get("totalCost") is None
                and not (o.get("costDetails") or {})}


class Loki:
    def __init__(self, url, username=None, password=None):
        self.url = url.rstrip("/")
        self.headers = {}
        if username:
            token = base64.b64encode(f"{username}:{password}".encode()).decode()
            self.headers = {"Authorization": "Basic " + token}

    @classmethod
    def from_env(cls):
        username = os.environ.get("LOKI_USERNAME")
        return cls(os.environ["LOKI_URL"], username,
                   pathlib.Path(os.environ["LOKI_PASSWORD_FILE"]).read_text().strip() if username else None)

    def events(self, start_ms, end_ms):
        start_ns, end_ns = start_ms * 1_000_000, end_ms * 1_000_000
        while start_ns < end_ns:
            query = urllib.parse.urlencode({"query": LOKI_QUERY, "start": start_ns, "end": end_ns,
                                            "limit": LOKI_PAGE, "direction": "forward"})
            result = http_json(f"{self.url}/loki/api/v1/query_range?{query}", headers=self.headers)["data"]["result"]
            rows = [(int(ts), s["stream"]) for s in result for ts, _line in s["values"]]
            yield from (stream for _, stream in rows)
            if len(rows) < LOKI_PAGE:
                return
            # Re-read the last nanosecond; duplicate events are dropped by key.
            newest = max(ts for ts, _ in rows)
            start_ns = newest if newest > start_ns else newest + 1


def http_json(url, method="GET", headers=None, body=None):
    data = None if body is None else json.dumps(body).encode()
    request = urllib.request.Request(url, data=data, headers=headers or {}, method=method)
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            text = response.read()
    except urllib.error.HTTPError as error:
        path = urllib.parse.urlsplit(url).path
        detail = error.read()[:300].decode("utf-8", "replace")
        raise RuntimeError(f"{method} {path} returned HTTP {error.code}: {detail}") from None
    return json.loads(text) if text.strip() else None


# --- helpers ----------------------------------------------------------------

def digest(text):
    return hashlib.sha256(text.encode()).hexdigest()


def iso(ms):
    return dt.datetime.fromtimestamp(ms / 1000, dt.timezone.utc).isoformat(
        timespec="milliseconds").replace("+00:00", "Z")


def parse_ms(text):
    return round(dt.datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp() * 1000)


def get_meta(state, key, default=None):
    row = state.execute("select value from meta where key=?", (key,)).fetchone()
    return row[0] if row else default


def set_meta(state, key, value):
    state.execute("insert or replace into meta values (?,?)", (key, value))
    state.commit()


def load_routes(db):
    """Requested name -> upstream name, from the latest request that CPA routed."""
    return {r[0]: r[1] for r in db.execute(
        "select requested_model, resolved_model, max(id) from usage_events "
        "where coalesce(requested_model,'')<>'' and coalesce(resolved_model,'')<>'' "
        "group by requested_model")}


def load_fast(db):
    """Priority service-tier prices. CPAMP treats "fast" and "priority" alike."""
    return {r["model"]: dict(r) for r in db.execute(
        "select * from model_price_service_tiers where service_tier in ('priority','fast')")}


def load_book(db):
    prices, tiers, _ = ec.load_prices(db)
    return build_specs(prices, tiers, load_routes(db), load_fast(db))


def fast_lookup(db):
    """Codex logs omit the service tier, so take it from CPAMP's matching request."""
    # Read once: CPAMP has no session index.
    requests = {}
    for session, output, total_in, start_ms, latency_ms in db.execute(
            "select session_id, output_tokens, normalized_total_input_tokens, timestamp_ms, latency_ms "
            "from usage_events where failed=0 and service_tier in ('priority','fast')"):
        requests.setdefault((session, output, total_in), []).append(start_ms + (latency_ms or 0))

    def is_fast(event):
        usage = event["usage"]
        ends = requests.get((event["session"], usage["output"] + usage["output_reasoning_tokens"],
                             sum(v for k, v in usage.items() if k.startswith("input"))), ())
        return any(abs(end - event["event_ms"]) < MINUTE for end in ends)
    return is_fast


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--since-hours", type=float, default=0,
                        help="also collect Codex calls this far back (Loki keeps 90 days)")
    parser.add_argument("--dry-run", action="store_true", help="show the price book; write nothing")
    args = parser.parse_args()

    db = ec.open_db(os.environ["CPAMP_DB"])
    specs = load_book(db)
    if not specs:
        raise RuntimeError("CPAMP returned no prices")
    if args.dry_run:
        patterns = match_patterns(set(specs))
        for name, spec in sorted(specs.items()):
            print(json.dumps({"name": name, "pattern": patterns[name], **spec}))
        return

    os.umask(0o077)
    state_path = pathlib.Path(os.environ["STATE_DB"])
    state_path.parent.mkdir(parents=True, exist_ok=True)
    with open(state_path.with_suffix(".lock"), "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        state = sqlite3.connect(state_path)
        state.executescript(STATE_SCHEMA)
        langfuse = Langfuse.from_env()
        now_ms = int(time.time() * 1000)
        changed = record_versions(state, specs, now_ms)
        published, errors = sync_models(state, langfuse)

        # Start at installation time unless asked for history.
        cursor = int(get_meta(state, "codex_cursor", now_ms))
        first = int(get_meta(state, "codex_first", now_ms))
        if args.since_hours:
            first = min(first, now_ms - int(args.since_hours * 60 * MINUTE))
            cursor = first
        # Save both before collecting, so a failed run is retried from here.
        set_meta(state, "codex_first", str(first))
        set_meta(state, "codex_cursor", str(cursor))
        end_ms = now_ms - SETTLE_MS
        collect_codex(state, Loki.from_env(), max(first, cursor - OVERLAP_MS), end_ms)
        sent, waiting, unpriced = send_codex(state, langfuse, now_ms, fast_lookup(db))
        set_meta(state, "codex_cursor", str(end_ms))

        unpriced |= langfuse.unpriced_models(max(first, now_ms - 10 * MINUTE), now_ms)
        summary = {"price_changes": len(changed), "models_published": published, "codex_sent": sent,
                   "codex_waiting": waiting, "unpriced_models": sorted(unpriced)}
        if any(summary.values()):
            print(json.dumps(summary))
        if errors:
            raise RuntimeError(f"{len(errors)} prices not published; first: {errors[0]}")


if __name__ == "__main__":
    try:
        main()
    except (OSError, RuntimeError, ValueError, KeyError, sqlite3.Error) as error:
        print(f"Langfuse cost sync failed: {error!r}", file=sys.stderr)
        sys.exit(1)
