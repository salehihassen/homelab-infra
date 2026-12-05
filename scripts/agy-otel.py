#!/usr/bin/env python3
"""Export Antigravity CLI lifecycle metadata via OTLP/HTTP."""
import argparse
import base64
import getpass
import json
import os
from pathlib import Path
import secrets
import shlex
import socket
import sqlite3
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import warnings
from uuid import UUID

CONFIG = Path.home() / ".config/agent-otel"
STATE = Path.home() / ".local/state/agy-otel"
DAY = 86400 * 10**9
EVENTS = ("SessionStart", "PreInvocation", "PostInvocation", "PostToolUse", "Stop")


def database():
    STATE.mkdir(mode=0o700, parents=True, exist_ok=True)
    db = sqlite3.connect(STATE / "queue.sqlite3", timeout=0.25)
    db.executescript("""
        CREATE TABLE IF NOT EXISTS turns (session TEXT PRIMARY KEY, started INTEGER, data TEXT);
        CREATE TABLE IF NOT EXISTS outbox (
            id INTEGER PRIMARY KEY AUTOINCREMENT, created INTEGER, signal TEXT, data TEXT
        );
    """)
    return db


def attrs(values):
    return [{"key": key, "value": {"stringValue": value}} for key, value in values.items()]


def resource():
    label = CONFIG / "agy-host"
    host = label.read_text().strip() if label.exists() else socket.gethostname()
    return {"attributes": attrs({"service.name": "agy", "host.name": host, "harness": "agy"})}


def enqueue(db, now, signal, payload):
    db.execute("INSERT INTO outbox(created, signal, data) VALUES (?, ?, ?)",
               (now, signal, json.dumps(payload)))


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


def record(event):
    name = event.get("hookEventName")
    if name not in EVENTS:
        return
    session = str(UUID(event["conversationId"]))
    now = time.time_ns()
    common = {"conversation.id": session, "langfuse.session.id": session}
    with database() as db:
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
        if name == "PreInvocation" and (not turn or now - turn["start"] > DAY):
            turn = {"trace": secrets.token_hex(16), "root": secrets.token_hex(8),
                    "start": now, "invocations": {}, "children": []}
        if not turn:
            return
        model = str(event.get("modelName", ""))[:100]
        if name == "PreInvocation" and len(turn["invocations"]) < 256:
            key = str(event.get("invocationNum", ""))[:80]
            turn["invocations"][key] = now
        if name == "PostInvocation":
            key = str(event.get("invocationNum", ""))[:80]
            start = turn["invocations"].pop(key, None)
            # PostInvocation can include tool execution.
            if start is not None and len(turn["children"]) < 256:
                turn["children"].append(span(
                    turn, "agy invocation", start, now,
                    {**common, "gen_ai.request.model": model}, turn["root"],
                    bool(event.get("error")),
                ))
        if name == "PostToolUse" and len(turn["children"]) < 256:
            # A pre-tool hook requires a permission decision. Record only
            # completion so telemetry does not participate in authorization.
            tool = event.get("toolCall") or {}
            tool_name = str(tool.get("name", "unknown"))[:100]
            turn["children"].append(span(
                turn, "tool " + tool_name, now, now,
                {**common, "gen_ai.tool.name": tool_name, "langfuse.observation.type": "tool"},
                turn["root"], bool(event.get("error")),
            ))
        if name == "Stop":
            root = span(turn, "agy turn", turn["start"], now,
                        {**common, "agy.termination_reason": reason, "gen_ai.request.model": model},
                        failed=bool(event.get("error")) or reason == "ERROR")
            root["spanId"] = turn["root"]
            enqueue(db, now, "traces", {"resourceSpans": [{
                "resource": resource(),
                "scopeSpans": [{"spans": [root, *turn["children"]]}],
            }]})
            db.execute("DELETE FROM turns WHERE session = ?", (session,))
        else:
            db.execute("INSERT OR REPLACE INTO turns VALUES (?, ?, ?)",
                       (session, turn["start"], json.dumps(turn)))


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, request, *args, **kwargs):
        return None


def configured_endpoint():
    override = CONFIG / "agy-endpoint"
    return (override if override.exists() else CONFIG / "endpoint").read_text().strip()


def sender(endpoint, credential):
    endpoint = endpoint.rstrip("/")
    url = urllib.parse.urlsplit(endpoint)
    if url.scheme != "https" or not url.hostname or url.path or url.username or url.query or url.fragment:
        raise ValueError("configure an HTTPS OTLP base endpoint")
    user, _, password = credential.partition(b":")
    if not user or not password:
        raise ValueError("configure an OTLP writer credential")
    auth = "Basic " + base64.b64encode(credential).decode()
    # Keep Tailnet ingress direct and never forward Basic auth on redirects.
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())

    def send(signal, data):
        request = urllib.request.Request(
            f"{endpoint}/v1/{signal}", data=data.encode(),
            headers={"Content-Type": "application/json", "Authorization": auth},
        )
        with opener.open(request, timeout=5) as response:
            result = json.load(response)
            if any(int(value) for key, value in result.get("partialSuccess", {}).items()
                   if key.startswith("rejected")):
                raise ValueError("collector rejected telemetry")

    return send


def drain():
    send = sender(configured_endpoint(), (CONFIG / "credentials").read_bytes().strip())
    cutoff = time.time_ns() - DAY
    with database() as db:
        db.execute("DELETE FROM turns WHERE started < ?", (cutoff,))
        db.execute("DELETE FROM outbox WHERE created < ?", (cutoff,))
        db.execute("DELETE FROM outbox WHERE id IN (SELECT id FROM outbox ORDER BY id DESC LIMIT -1 OFFSET 1000)")
    rows = db.execute("SELECT id, signal, data FROM outbox ORDER BY id LIMIT 100").fetchall()
    for row_id, signal, data in rows:
        send(signal, data)
        with db:
            db.execute("DELETE FROM outbox WHERE id = ?", (row_id,))


def install(endpoint, host_label):
    endpoint = endpoint or configured_endpoint()
    credentials = CONFIG / "credentials"
    new_writer = not credentials.exists()
    if new_writer:
        # Refuse getpass's echoed fallback when a private terminal is unavailable.
        with warnings.catch_warnings():
            warnings.simplefilter("error", getpass.GetPassWarning)
            credential = getpass.getpass("OTLP writer (name:password): ").strip().encode()
    else:
        credential = credentials.read_bytes().strip()
    send = sender(endpoint, credential)
    for signal in ("logs", "traces"):
        send(signal, "{}")
    hooks = Path.home() / ".gemini/config/hooks.json"
    hooks.parent.mkdir(parents=True, exist_ok=True)
    config = json.loads(hooks.read_text()) if hooks.exists() else {}
    subprocess.run(["systemctl", "--user", "show-environment"],
                   stdout=subprocess.DEVNULL, check=True)
    CONFIG.mkdir(mode=0o700, parents=True, exist_ok=True)
    if new_writer:
        atomic_write(credentials, credential.decode() + "\n")
    atomic_write(CONFIG / "agy-endpoint", endpoint.rstrip("/") + "\n")
    if host_label:
        atomic_write(CONFIG / "agy-host", host_label + "\n")
    interpreter = Path(sys.executable).resolve()
    command = f'{shlex.quote(str(interpreter))} "$HOME/.local/lib/agy-otel/agy-otel.py" hook'
    handler = {"type": "command", "command": command, "timeout": 2}
    config["agent-otel"] = {
        event: [{"matcher": "*", "hooks": [handler]}] if event.endswith("ToolUse") else [handler]
        for event in EVENTS
    }
    program = Path.home() / ".local/lib/agy-otel/agy-otel.py"
    program.parent.mkdir(parents=True, exist_ok=True)
    source = Path(__file__).read_text()
    atomic_write(program, source)
    units = Path.home() / ".config/systemd/user"
    units.mkdir(parents=True, exist_ok=True)
    # Quote the executable for systemd and escape its specifier expansion.
    executable = json.dumps(str(interpreter).replace("%", "%%"), ensure_ascii=False)
    atomic_write(units / "agy-otel.service", f"""[Unit]
Description=Forward Antigravity CLI telemetry

[Service]
Type=oneshot
ExecStart={executable} "%h/.local/lib/agy-otel/agy-otel.py" drain
TimeoutStartSec=55
""")
    atomic_write(units / "agy-otel.timer", """[Unit]
Description=Flush Antigravity CLI telemetry

[Timer]
OnStartupSec=15s
OnUnitInactiveSec=30s
AccuracySec=5s

[Install]
WantedBy=timers.target
""")
    subprocess.run(["systemctl", "--user", "daemon-reload"], check=True)
    subprocess.run(["systemctl", "--user", "enable", "--now", "agy-otel.timer"], check=True)
    atomic_write(hooks.resolve(), json.dumps(config, indent=2) + "\n")


def atomic_write(path, data):
    import tempfile

    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as temporary:
        temporary.write(data)
    os.replace(temporary.name, path)


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("hook", "drain", "install"))
    parser.add_argument("--endpoint", help="HTTPS OTLP base URL for agy")
    parser.add_argument("--host-label", help="source label, defaults to the machine hostname")
    args = parser.parse_args()
    if args.action != "install" and (args.endpoint or args.host_label):
        parser.error("--endpoint and --host-label apply only to install")
    if args.action == "hook":
        try:
            record(json.load(sys.stdin))
        except (OSError, sqlite3.Error, ValueError, KeyError, TypeError):
            # Telemetry cannot change the outcome of a user turn.
            pass
        print("{}")
        return
    try:
        if args.action == "install":
            install(args.endpoint, args.host_label)
        else:
            drain()
    except FileNotFoundError as error:
        sys.exit(f"agy telemetry {args.action}: missing {error.filename}")
    except (OSError, sqlite3.Error, ValueError, subprocess.CalledProcessError,
            EOFError, getpass.GetPassWarning) as error:
        status = f" (HTTP {error.code})" if isinstance(error, urllib.error.HTTPError) else ""
        sys.exit(f"agy telemetry {args.action} failed: {type(error).__name__}{status}")


if __name__ == "__main__":
    main()
