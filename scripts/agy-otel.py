#!/usr/bin/env python3
"""Configure agent OTLP transport and export Antigravity lifecycle metadata."""
import argparse
from contextlib import closing
import json
import os
from pathlib import Path
import secrets
import socket
import sqlite3
import sys
import time
from uuid import UUID

def xdg_home(variable, default):
    path = Path(os.environ.get(variable, ""))
    return path if path.is_absolute() else Path.home() / default


CONFIG_HOME = xdg_home("XDG_CONFIG_HOME", ".config")
CONFIG = CONFIG_HOME / "agent-otel"
STATE = xdg_home("XDG_STATE_HOME", ".local/state") / "agy-otel"
DAY = 86400 * 10**9
CONTENT_LIMIT = 8192
TOOL_CONTENT_LIMIT = 32
CONTENT_SETTLE_NS = 15 * 10**9
TRANSCRIPT_READ_LIMIT = 2 * 1024 * 1024
APP_DATA_DIRS = ("antigravity-cli", "antigravity-acp")
TRANSCRIPT_NAMES = ("transcript.jsonl", "transcript_full.jsonl")
TOKEN_FIELDS = (
    ("input_tokens", "gen_ai.usage.input_tokens"),
    ("output_tokens", "gen_ai.usage.output_tokens"),
    ("cache_read_tokens", "gen_ai.usage.cache_read_input_tokens"),
)
EVENTS = ("SessionStart", "PreInvocation", "PostInvocation", "PostToolUse", "Stop")


def database():
    STATE.mkdir(mode=0o700, parents=True, exist_ok=True)
    db = sqlite3.connect(STATE / "queue.sqlite3", timeout=1.0)
    db.executescript("""
        PRAGMA journal_mode=WAL;
        PRAGMA synchronous=NORMAL;
        CREATE TABLE IF NOT EXISTS turns (session TEXT PRIMARY KEY, started INTEGER, data TEXT);
        CREATE TABLE IF NOT EXISTS outbox (
            id INTEGER PRIMARY KEY AUTOINCREMENT, created INTEGER, signal TEXT, data TEXT
        );
        CREATE TABLE IF NOT EXISTS outbox_content (
            id INTEGER PRIMARY KEY, session TEXT NOT NULL, prompt_step INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS outbox_transcript (
            id INTEGER PRIMARY KEY, path TEXT NOT NULL
        );
        CREATE TRIGGER IF NOT EXISTS outbox_content_cleanup AFTER DELETE ON outbox
        BEGIN DELETE FROM outbox_content WHERE id = OLD.id; END;
        CREATE TRIGGER IF NOT EXISTS outbox_transcript_cleanup AFTER DELETE ON outbox
        BEGIN DELETE FROM outbox_transcript WHERE id = OLD.id; END;
    """)
    return db


def attrs(values):
    result = []
    for key, value in values.items():
        if type(value) is int:
            result.append({"key": key, "value": {"intValue": str(value)}})
        else:
            result.append({"key": key, "value": {"stringValue": value}})
    return result


def resource():
    host = configured_host("agy-host")
    return {"attributes": attrs({"service.name": "agy", "host.name": host, "harness": "agy"})}


def prune_outbox(db, now):
    db.execute("DELETE FROM outbox WHERE created < ?", (now - DAY,))
    db.execute("DELETE FROM outbox WHERE id IN (SELECT id FROM outbox ORDER BY id DESC LIMIT -1 OFFSET 1000)")


def enqueue(db, now, signal, payload, content=None):
    row = db.execute("INSERT INTO outbox(created, signal, data) VALUES (?, ?, ?)",
                     (now, signal, json.dumps(payload)))
    if content:
        session, prompt_step, transcript_path = content
        db.execute(
            "INSERT INTO outbox_content(id, session, prompt_step) VALUES (?, ?, ?)",
            (row.lastrowid, session, prompt_step),
        )
        if transcript_path:
            db.execute(
                "INSERT INTO outbox_transcript(id, path) VALUES (?, ?)",
                (row.lastrowid, transcript_path),
            )
    prune_outbox(db, now)


def t3_antigravity_root():
    return xdg_home("T3CODE_HOME", ".t3") / "userdata/providers/antigravity"


def t3_gemini_dirs():
    root = t3_antigravity_root()
    if not root.is_dir() or root.is_symlink():
        return []
    result = []
    for entry in sorted(root.iterdir()):
        if entry.is_symlink() or not entry.is_dir():
            continue
        config = entry / "config"
        if config.is_symlink():
            continue
        if config.is_dir() or (entry / "antigravity-acp").is_dir():
            result.append(entry)
    return result


def cli_transcript(session):
    return (Path.home() / ".gemini/antigravity-cli/brain" / session
            / ".system_generated/logs/transcript.jsonl")


def allowed_transcript(session, transcript_path):
    if not isinstance(transcript_path, str) or not transcript_path:
        return None
    session = str(UUID(session))
    path = Path(transcript_path)
    if not path.is_absolute() or path.name not in TRANSCRIPT_NAMES:
        return None
    parts = path.parts
    if len(parts) < 7:
        return None
    app_data_dir, brain, sid, sysgen, logs, _ = parts[-6:]
    if (app_data_dir not in APP_DATA_DIRS or brain != "brain"
            or sid != session or sysgen != ".system_generated" or logs != "logs"):
        return None
    gemini_dir = Path(*parts[:-6])
    default_dir = Path.home() / ".gemini"
    t3_root = t3_antigravity_root()
    is_default = gemini_dir == default_dir and not gemini_dir.is_symlink()
    is_t3 = (gemini_dir.parent == t3_root
             and gemini_dir.name not in ("", ".", "..")
             and not t3_root.is_symlink()
             and not gemini_dir.is_symlink() and gemini_dir.is_dir())
    if not (is_default or is_t3):
        return None
    compact = gemini_dir / app_data_dir / "brain" / session / ".system_generated/logs/transcript.jsonl"
    if transcript_path not in (str(compact), str(compact.with_name("transcript_full.jsonl"))):
        return None
    return compact


def same_transcript(turn, transcript):
    return turn.get("transcript") in (None, str(transcript))


def content_text(value):
    import re

    # Redact complete and already-truncated keys before clipping for OTLP.
    value = re.sub(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?(?:-----END [A-Z ]*PRIVATE KEY-----|\Z)",
                   "[REDACTED:private-key]", value, flags=re.DOTALL)
    return value[:CONTENT_LIMIT]


def span(turn, name, start, end, attributes, parent=None, failed=False):
    result = {
        "traceId": turn["trace"], "spanId": secrets.token_hex(8), "name": name,
        "startTimeUnixNano": str(start), "endTimeUnixNano": str(max(start, end)),
        "kind": 1, "attributes": attrs(attributes),
    }
    if parent:
        result["parentSpanId"] = parent
    if failed:
        result["status"] = {"code": 2}
    return result


def record(event, capture_content=False):
    name = event.get("hookEventName")
    if name not in EVENTS:
        return
    session = str(UUID(event["conversationId"]))
    transcript = allowed_transcript(session, event.get("transcriptPath"))
    capture_content = (capture_content and os.environ.get("AGY_OTEL_CAPTURE_CONTENT") != "0"
                       and transcript is not None)
    now = time.time_ns()
    common = {"conversation.id": session, "langfuse.session.id": session}
    with closing(database()) as db, db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("SELECT data FROM turns WHERE session = ?", (session,)).fetchone()
        turn = json.loads(row[0]) if row else None
        reason = str(event.get("terminationReason", ""))[:80]
        if name in ("SessionStart", "Stop"):
            log = {"timeUnixNano": str(now), "body": {"stringValue": name},
                   "attributes": attrs({**common, "agy.termination_reason": reason})}
            if turn:
                log.update(traceId=turn["trace"], spanId=turn["root"])
            enqueue(db, now, "logs", {"resourceLogs": [{
                "resource": resource(), "scopeLogs": [{"logRecords": [log]}],
            }]})
        invocation = event.get("invocationNum")
        previous = turn.get("last_invocation") if turn else None
        restarted = isinstance(invocation, int) and isinstance(previous, int) and invocation <= previous
        if name == "PreInvocation" and (not turn or now - turn["start"] > DAY or restarted):
            turn = {"trace": secrets.token_hex(16), "root": secrets.token_hex(8),
                    "start": now, "invocations": {}, "children": []}
            initial_steps = event.get("initialNumSteps")
            if capture_content and type(initial_steps) is int and initial_steps > 0:
                turn["prompt_step"] = initial_steps - 1
                turn["transcript"] = str(transcript)
        if not turn:
            return
        model = str(event.get("modelName", ""))[:100]
        if name == "PreInvocation" and len(turn["invocations"]) < 256:
            key = str(event.get("invocationNum", ""))[:80]
            turn["invocations"][key] = now
            initial_steps = event.get("initialNumSteps")
            if (capture_content and "prompt_step" in turn and same_transcript(turn, transcript)
                    and type(initial_steps) is int and initial_steps > turn["prompt_step"]):
                turn.setdefault("invocation_steps", {})[key] = initial_steps
            turn["last_invocation"] = invocation
        if name == "PostInvocation":
            key = str(event.get("invocationNum", ""))[:80]
            start = turn["invocations"].pop(key, None)
            start_step = (turn.get("invocation_steps") or {}).pop(key, None)
            # PostInvocation can include tool execution.
            if start is not None and len(turn["children"]) < 256:
                details = {
                    **common,
                    "gen_ai.request.model": model,
                    "langfuse.observation.type": "generation",
                }
                if (capture_content and "prompt_step" in turn and same_transcript(turn, transcript)
                        and type(start_step) is int and start_step > turn["prompt_step"]):
                    details["agy.invocation_start_step"] = str(start_step)
                turn["children"].append(span(
                    turn, "agy invocation", start, now, details, turn["root"],
                    bool(event.get("error")),
                ))
        if name == "PostToolUse" and len(turn["children"]) < 256:
            # A pre-tool hook requires a permission decision. Record only
            # completion so telemetry does not participate in authorization.
            tool = event.get("toolCall") or {}
            tool_name = str(tool.get("name", "unknown"))[:100]
            details = {**common, "gen_ai.tool.name": tool_name, "langfuse.observation.type": "tool"}
            if (capture_content and "prompt_step" in turn
                    and same_transcript(turn, transcript)
                    and turn.get("content_tools", 0) < TOOL_CONTENT_LIMIT):
                turn["content_tools"] = turn.get("content_tools", 0) + 1
                step = event.get("stepIdx")
                if type(step) is int and step > turn["prompt_step"]:
                    details["agy.step_index"] = str(step)
                if isinstance(tool.get("args"), dict):
                    details["langfuse.observation.input"] = content_text(json.dumps(tool["args"], ensure_ascii=False))
            turn["children"].append(span(
                turn, "tool " + tool_name, now, now, details,
                turn["root"], bool(event.get("error")),
            ))
        if name == "Stop":
            root = span(turn, "agy turn", turn["start"], now,
                        {**common, "agy.termination_reason": reason, "gen_ai.request.model": model},
                        failed=bool(event.get("error")) or reason == "ERROR")
            root["spanId"] = turn["root"]
            payload = {"resourceSpans": [{
                "resource": resource(),
                "scopeSpans": [{"spans": [root, *turn["children"]]}],
            }]}
            content = (
                (session, turn["prompt_step"], str(transcript))
                if capture_content and "prompt_step" in turn and same_transcript(turn, transcript)
                else None
            )
            enqueue(db, now, "traces", payload, content)
            db.execute("DELETE FROM turns WHERE session = ?", (session,))
        else:
            db.execute("INSERT OR REPLACE INTO turns VALUES (?, ?, ?)",
                       (session, turn["start"], json.dumps(turn)))


class ConfigError(ValueError):
    pass


class RejectedTelemetry(ValueError):
    pass


def saved_value(*names):
    for name in names:
        path = CONFIG / name
        value = path.read_text().strip() if path.exists() else ""
        if value:
            return value
    return ""


def configured_host(override=None):
    return saved_value(*([override, "host"] if override else ["host"])) or socket.gethostname()


def configured_endpoint(override=None):
    value = saved_value(*([override, "endpoint"] if override else ["endpoint"]))
    if not value:
        raise ConfigError("no OTLP endpoint saved; run configure with --endpoint")
    return value


def writer():
    import getpass
    import warnings

    credentials = CONFIG / "credentials"
    if credentials.exists():
        return credentials.read_bytes().strip()
    with warnings.catch_warnings():
        warnings.simplefilter("error", getpass.GetPassWarning)
        return getpass.getpass("OTLP writer (name:password): ").strip().encode()


def preflight(endpoint, credential, signals=("logs", "traces", "metrics")):
    send = sender(endpoint, credential)
    for signal in signals:
        send(signal, "{}")


def configure(endpoint, host_label):
    endpoint = endpoint or configured_endpoint()
    credential = writer()
    preflight(endpoint, credential)
    CONFIG.mkdir(mode=0o700, parents=True, exist_ok=True)
    credentials = CONFIG / "credentials"
    if not credentials.exists():
        atomic_write(credentials, credential.decode())
    atomic_write(CONFIG / "endpoint", endpoint.rstrip("/") + "\n")
    if host_label:
        atomic_write(CONFIG / "host", host_label + "\n")
    if saved_value("agy-endpoint", "agy-host"):
        print("Existing agy-endpoint or agy-host overrides still apply to agy.", file=sys.stderr)


def run(command):
    import base64

    endpoint = configured_endpoint()
    credential = (CONFIG / "credentials").read_bytes().strip()
    endpoint = validate_transport(endpoint, credential)
    header = base64.b64encode(credential).decode()
    for signal in ("TRACES", "LOGS", "METRICS"):
        for setting in ("ENDPOINT", "HEADERS", "PROTOCOL"):
            os.environ.pop(f"OTEL_EXPORTER_OTLP_{signal}_{setting}", None)
    os.environ["OTEL_EXPORTER_OTLP_ENDPOINT"] = endpoint
    os.environ["OTEL_EXPORTER_OTLP_PROTOCOL"] = "http/protobuf"
    os.environ["OTEL_CREDENTIALS_FILE"] = str(CONFIG / "credentials")
    os.environ["OTEL_EXPORTER_OTLP_HEADERS"] = "Authorization=Basic%20" + header
    attributes = os.environ.get("OTEL_RESOURCE_ATTRIBUTES", "").split(",")
    inherited_host = next((value.removeprefix("host.name=") for value in attributes
                           if value.startswith("host.name=") and value != "host.name="), "")
    host = saved_value("host") or inherited_host or socket.gethostname()
    attributes = [value for value in attributes if value and not value.startswith("host.name=")]
    os.environ["OTEL_RESOURCE_ATTRIBUTES"] = ",".join([*attributes, "host.name=" + host])
    os.execvp(command[0], command)


def validate_transport(endpoint, credential):
    import urllib.parse

    endpoint = endpoint.rstrip("/")
    url = urllib.parse.urlsplit(endpoint)
    if url.scheme != "https" or not url.hostname or url.path or url.username or url.query or url.fragment:
        raise ConfigError("configure an HTTPS OTLP base endpoint")
    user, _, password = credential.partition(b":")
    if not user or not password:
        raise ConfigError("configure an OTLP writer credential")
    return endpoint


def sender(endpoint, credential):
    import base64
    import ssl
    import urllib.request

    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, request, *args, **kwargs):
            return None

    endpoint = validate_transport(endpoint, credential)
    auth = "Basic " + base64.b64encode(credential).decode()
    # Keep Tailnet ingress direct and never forward Basic auth on redirects.
    context = ssl.create_default_context()
    # Managed Python may point OpenSSL at a CA file absent on the host.
    paths = ssl.get_default_verify_paths()
    system_bundle = Path("/etc/ssl/certs/ca-certificates.crt")
    if not paths.cafile and not os.environ.get(paths.openssl_cafile_env) and system_bundle.is_file():
        context.load_verify_locations(cafile=str(system_bundle))
    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler({}), NoRedirect(),
        urllib.request.HTTPSHandler(context=context),
    )

    def send(signal, data):
        request = urllib.request.Request(
            f"{endpoint}/v1/{signal}", data=data.encode(),
            headers={"Content-Type": "application/json", "Authorization": auth},
        )
        with opener.open(request, timeout=5) as response:
            result = json.load(response)
            if any(int(value) for key, value in (result.get("partialSuccess") or {}).items()
                   if key.startswith("rejected")):
                raise RejectedTelemetry("collector reported partial rejection")
            return response.status, json.dumps(result)

    return send


def add_transcript_content(payload, session, prompt_step, transcript_path=None):
    from datetime import datetime
    from stat import S_ISREG

    spans = payload["resourceSpans"][0]["scopeSpans"][0]["spans"]
    root = spans[0]
    stopped = int(root["endTimeUnixNano"]) // 10**9
    session = str(UUID(session))
    transcript = (allowed_transcript(session, transcript_path)
                  if transcript_path is not None else cli_transcript(session))
    if transcript is None:
        return
    gemini_dir = Path(*transcript.parts[:-6])
    expected = gemini_dir.resolve() / Path(*transcript.parts[-6:])
    if gemini_dir.is_symlink() or transcript.resolve() != expected:
        return
    try:
        fd = os.open(transcript, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
        with os.fdopen(fd, "rb") as handle:
            info = os.fstat(handle.fileno())
            if not S_ISREG(info.st_mode):
                return
            offset = max(0, info.st_size - TRANSCRIPT_READ_LIMIT)
            handle.seek(offset)
            lines = handle.read(TRANSCRIPT_READ_LIMIT).splitlines()
            if offset:
                lines = lines[1:]
    except OSError:
        return

    rows = []
    for line in lines:
        try:
            step = json.loads(line)
            index = step["step_index"]
            created = int(datetime.fromisoformat(step["created_at"].replace("Z", "+00:00")).timestamp())
            if type(index) is int and index >= prompt_step and created <= stopped + 2:
                rows.append(step)
        except (ValueError, TypeError, KeyError, AttributeError, OverflowError, RecursionError):
            continue
    if not rows:
        return
    first = rows[0]
    if (first["step_index"] != prompt_step or first.get("type") != "USER_INPUT"
            or first.get("source") != "USER_EXPLICIT"):
        return
    prompt = first.get("content")
    if isinstance(prompt, str):
        request = prompt.removeprefix("<USER_REQUEST>\n").rsplit("\n</USER_REQUEST>", 1)[0]
        root["attributes"].extend(attrs({"langfuse.observation.input": content_text(request)}))

    reply = None
    tool_results = {}
    planner_usage = []
    for step in rows[1:]:
        if step.get("type") == "USER_INPUT":
            break
        if step.get("source") != "MODEL":
            continue
        if step.get("type") == "PLANNER_RESPONSE":
            usage = {
                attr_key: step[field]
                for field, attr_key in TOKEN_FIELDS
                if type(step.get(field)) is int and step[field] >= 0
            }
            if usage:
                planner_usage.append((step["step_index"], usage))
        content = step.get("content") or step.get("error")
        if not isinstance(content, str) or not content.strip():
            continue
        if step.get("type") == "PLANNER_RESPONSE":
            reply = content
        else:
            tool_results[str(step["step_index"])] = content_text(content)
    if reply:
        root["attributes"].extend(attrs({"langfuse.observation.output": content_text(reply)}))
    invocations = []
    for order, child in enumerate(spans[1:]):
        index = next((attr["value"].get("stringValue") for attr in child["attributes"]
                      if attr["key"] == "agy.step_index"), None)
        if index in tool_results:
            child["attributes"].extend(attrs({"langfuse.observation.output": tool_results[index]}))
        if child.get("name") == "agy invocation":
            raw_step = next((attr["value"].get("stringValue") for attr in child["attributes"]
                             if attr["key"] == "agy.invocation_start_step"), None)
            if raw_step is not None and raw_step.isascii() and raw_step.isdigit():
                invocations.append((int(raw_step), order, child))
    if invocations and planner_usage:
        invocations.sort(key=lambda item: (item[0], item[1]))
        totals = {}
        for step_index, usage in planner_usage:
            target = None
            for start_step, _, child in invocations:
                if start_step <= step_index:
                    target = child
                else:
                    break
            if target is None:
                continue
            bucket = totals.setdefault(id(target), (target, {}))[1]
            for key, count in usage.items():
                bucket[key] = bucket.get(key, 0) + count
        for child, usage in totals.values():
            existing = {attr["key"] for attr in child["attributes"]}
            fresh = {key: count for key, count in usage.items() if key not in existing}
            if fresh:
                child["attributes"].extend(attrs(fresh))


def drain():
    import urllib.error

    now = time.time_ns()
    cutoff = now - DAY
    deadline = time.monotonic() + 40
    with closing(database()) as db:
        with db:
            db.execute("DELETE FROM turns WHERE started < ?", (cutoff,))
            prune_outbox(db, now)
        send = sender(configured_endpoint("agy-endpoint"), (CONFIG / "credentials").read_bytes().strip())
        rows = db.execute("""
            SELECT outbox.id, signal, data, session, prompt_step, outbox_transcript.path
            FROM outbox
            LEFT JOIN outbox_content USING (id)
            LEFT JOIN outbox_transcript USING (id)
            WHERE session IS NULL OR created <= ?
            ORDER BY outbox.id LIMIT 100
        """, (now - CONTENT_SETTLE_NS,)).fetchall()
        for row_id, signal, data, session, prompt_step, transcript_path in rows:
            if time.monotonic() >= deadline:
                break
            try:
                if signal == "traces":
                    try:
                        payload = json.loads(data)
                        # Discard the marker from earlier test builds.
                        legacy = payload.pop("_agy_content_session", None)
                        if legacy is not None:
                            data = json.dumps(payload)
                        if session:
                            add_transcript_content(payload, session, prompt_step, transcript_path)
                            data = json.dumps(payload)
                    except Exception:
                        print(f"Skipping transcript enrichment for trace row {row_id}", file=sys.stderr)
                send(signal, data)
            except RejectedTelemetry:
                print(f"Discarding {signal} row {row_id}: OTLP partial rejection", file=sys.stderr)
            except urllib.error.HTTPError as error:
                if error.code not in (400, 413, 422):
                    raise
                print(f"Discarding {signal} row {row_id}: HTTP {error.code}", file=sys.stderr)
            with db:
                db.execute("DELETE FROM outbox WHERE id = ?", (row_id,))


def editable_hooks(gemini_dir=None):
    import tempfile

    base = Path(gemini_dir) if gemini_dir is not None else Path.home() / ".gemini"
    hooks = (base / "config/hooks.json").resolve()
    if hooks.is_relative_to("/nix/store"):
        raise ConfigError("hooks.json is managed by Nix; configure it in its owning source")
    text = hooks.read_text().strip() if hooks.exists() else ""
    config = json.loads(text) if text else {}
    if not isinstance(config, dict):
        raise ConfigError("hooks.json must contain a JSON object")
    hooks.parent.mkdir(parents=True, exist_ok=True)
    # Verify we can create an atomic replacement in the destination directory.
    with tempfile.NamedTemporaryFile(dir=hooks.parent):
        pass
    return hooks, config


def install(endpoint, host_label, capture_content=False):
    explicit_endpoint = endpoint is not None
    import shlex
    import subprocess

    interpreter = Path(os.path.abspath(sys.executable))
    entrypoint = Path(os.environ.get("AGENT_OTEL_ENTRYPOINT", ""))
    packaged = entrypoint.is_absolute() and not entrypoint.is_relative_to("/nix/store") and entrypoint.is_file()
    if not packaged and interpreter.is_relative_to("/nix/store"):
        print("Python points into the Nix store. Rerun the installer before garbage-collecting "
              "this interpreter, or use a persistent profile or uv-managed Python.", file=sys.stderr)
    primary_hooks, primary_config = editable_hooks()
    targets = [(primary_hooks, primary_config)]
    seen = {primary_hooks}
    for gemini_dir in t3_gemini_dirs():
        try:
            hooks, config = editable_hooks(gemini_dir)
        except (ConfigError, OSError, json.JSONDecodeError) as error:
            print(f"Skipping T3 Antigravity hooks in {gemini_dir}: {error}", file=sys.stderr)
            continue
        if hooks not in seen:
            seen.add(hooks)
            targets.append((hooks, config))
    endpoint = endpoint or configured_endpoint("agy-endpoint")
    credentials = CONFIG / "credentials"
    credential = writer()
    preflight(endpoint, credential, ("logs", "traces"))
    subprocess.run(["systemctl", "--user", "show-environment"],
                   stdout=subprocess.DEVNULL, check=True)
    CONFIG.mkdir(mode=0o700, parents=True, exist_ok=True)
    if not credentials.exists():
        atomic_write(credentials, credential.decode())
    if explicit_endpoint:
        atomic_write(CONFIG / "agy-endpoint", endpoint.rstrip("/") + "\n")
    if host_label:
        atomic_write(CONFIG / "agy-host", host_label + "\n")
    env = {
        "XDG_CONFIG_HOME": str(CONFIG_HOME),
        "XDG_STATE_HOME": str(STATE.parent),
        "T3CODE_HOME": str(xdg_home("T3CODE_HOME", ".t3")),
    }
    shell_env = " ".join(f"{key}={shlex.quote(value)}" for key, value in env.items())
    program = Path.home() / ".local/lib/agy-otel/agy-otel.py"
    invocation = [str(entrypoint)] if packaged else [str(interpreter), str(program)]
    command = f"{shell_env} {shlex.join(invocation)} hook"
    if capture_content:
        command += " --capture-content"
    handler = {"type": "command", "command": command, "timeout": 2}
    agent_otel_hook = {
        event: [{"matcher": "*", "hooks": [handler]}] if event.endswith("ToolUse") else [handler]
        for event in EVENTS
    }
    if not packaged:
        program.parent.mkdir(parents=True, exist_ok=True)
        atomic_write(program, Path(__file__).read_text())
    units = CONFIG_HOME / "systemd/user"
    units.mkdir(parents=True, exist_ok=True)
    # Quote the executable for systemd and escape its specifier expansion.
    executable = " ".join(
        json.dumps(argument.replace("%", "%%"), ensure_ascii=False) for argument in invocation
    )
    service_env = "\n".join(
        "Environment=" + json.dumps(f"{key}={value}".replace("%", "%%"), ensure_ascii=False)
        for key, value in env.items()
    )
    atomic_write(units / "agy-otel.service", f"""[Unit]
Description=Forward Antigravity telemetry

[Service]
Type=oneshot
{service_env}
ExecStart=:{executable} drain
TimeoutStartSec=55
""")
    atomic_write(units / "agy-otel.timer", """[Unit]
Description=Flush Antigravity telemetry

[Timer]
OnStartupSec=15s
OnUnitInactiveSec=30s
AccuracySec=5s

[Install]
WantedBy=timers.target
""")
    subprocess.run(["systemctl", "--user", "daemon-reload"], check=True)
    subprocess.run(["systemctl", "--user", "enable", "--now", "agy-otel.timer"], check=True)
    for hooks, config in targets:
        config["agent-otel"] = agent_otel_hook
        atomic_write(hooks, json.dumps(config, indent=2) + "\n")


def atomic_write(path, data):
    import tempfile

    temporary = tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False)
    temp_path = Path(temporary.name)
    try:
        with temporary:
            temporary.write(data)
        os.replace(temp_path, path)
    finally:
        temp_path.unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__, epilog="Run with OTLP transport: %(prog)s run -- COMMAND [ARG ...]")
    # Split at -- so the downstream command owns all of its own flags.
    arguments = sys.argv[1:]
    if arguments[:1] == ["run"]:
        if arguments[1:2] != ["--"] or len(arguments) < 3:
            parser.error("expected run -- COMMAND [ARG ...]")
        try:
            run(arguments[2:])
        except (OSError, ConfigError, ValueError) as error:
            sys.exit(f"agent telemetry run failed: {error}")
    os.umask(0o077)
    parser.add_argument("action", choices=("hook", "drain", "install", "configure"))
    parser.add_argument("--endpoint", help="HTTPS OTLP base URL")
    parser.add_argument("--host-label", help="source label, defaults to the machine hostname")
    parser.add_argument("--capture-content", action="store_true",
                        help="include agy prompts, replies and tool content in Langfuse")
    args = parser.parse_args()
    if args.capture_content and args.action not in ("install", "hook"):
        parser.error("--capture-content applies only to install and hook")
    if args.action not in ("install", "configure") and (args.endpoint or args.host_label):
        parser.error("--endpoint and --host-label apply only to install and configure")
    if args.host_label is not None:
        import re

        if not re.fullmatch(r"[A-Za-z0-9._-]+", args.host_label):
            parser.error("host label must use only letters, numbers, dots, underscores or hyphens")
    if args.action == "hook":
        try:
            record(json.load(sys.stdin), args.capture_content)
        except Exception:
            # Telemetry cannot change the outcome of a user turn.
            pass
        print("{}")
        return
    import getpass
    import subprocess
    import urllib.error

    try:
        if args.action == "install":
            install(args.endpoint, args.host_label, args.capture_content)
        elif args.action == "configure":
            configure(args.endpoint, args.host_label)
        else:
            drain()
    except FileNotFoundError as error:
        sys.exit(f"agent telemetry {args.action}: missing {error.filename}")
    except (OSError, sqlite3.Error, ValueError, subprocess.CalledProcessError,
            EOFError, getpass.GetPassWarning) as error:
        detail = type(error).__name__
        if isinstance(error, urllib.error.HTTPError):
            detail = f"HTTP {error.code}"
        elif isinstance(error, urllib.error.URLError):
            detail = f"connection failed ({error.reason})"
        elif isinstance(error, (ConfigError, RejectedTelemetry, json.JSONDecodeError)):
            detail = str(error)
        elif isinstance(error, OSError) and error.strerror:
            detail = error.strerror
        sys.exit(f"agent telemetry {args.action} failed: {detail}")


if __name__ == "__main__":
    main()
