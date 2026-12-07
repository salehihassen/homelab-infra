#!/usr/bin/env python3
"""Export Antigravity CLI lifecycle metadata via OTLP/HTTP."""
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
    """)
    return db


def attrs(values):
    return [{"key": key, "value": {"stringValue": value}} for key, value in values.items()]


def resource():
    label = CONFIG / "agy-host"
    host = (label.read_text().strip() if label.exists() else "") or socket.gethostname()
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
        if not turn:
            return
        model = str(event.get("modelName", ""))[:100]
        if name == "PreInvocation" and len(turn["invocations"]) < 256:
            key = str(event.get("invocationNum", ""))[:80]
            turn["invocations"][key] = now
            turn["last_invocation"] = invocation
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


class ConfigError(ValueError):
    pass


class RejectedTelemetry(ValueError):
    pass


def configured_endpoint():
    override = CONFIG / "agy-endpoint"
    return (override if override.exists() else CONFIG / "endpoint").read_text().strip()


def sender(endpoint, credential):
    import base64
    import ssl
    import urllib.parse
    import urllib.request

    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, request, *args, **kwargs):
            return None

    endpoint = endpoint.rstrip("/")
    url = urllib.parse.urlsplit(endpoint)
    if url.scheme != "https" or not url.hostname or url.path or url.username or url.query or url.fragment:
        raise ConfigError("configure an HTTPS OTLP base endpoint")
    user, _, password = credential.partition(b":")
    if not user or not password:
        raise ConfigError("configure an OTLP writer credential")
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

    return send


def drain():
    import urllib.error

    cutoff = time.time_ns() - DAY
    deadline = time.monotonic() + 40
    with closing(database()) as db:
        with db:
            db.execute("DELETE FROM turns WHERE started < ?", (cutoff,))
            db.execute("DELETE FROM outbox WHERE created < ?", (cutoff,))
            db.execute("DELETE FROM outbox WHERE id IN (SELECT id FROM outbox ORDER BY id DESC LIMIT -1 OFFSET 1000)")
        send = sender(configured_endpoint(), (CONFIG / "credentials").read_bytes().strip())
        rows = db.execute("SELECT id, signal, data FROM outbox ORDER BY id LIMIT 100").fetchall()
        for row_id, signal, data in rows:
            if time.monotonic() >= deadline:
                break
            try:
                send(signal, data)
            except RejectedTelemetry:
                print(f"Discarding {signal} row {row_id}: OTLP partial rejection", file=sys.stderr)
            except urllib.error.HTTPError as error:
                if error.code not in (400, 413, 422):
                    raise
                print(f"Discarding {signal} row {row_id}: HTTP {error.code}", file=sys.stderr)
            with db:
                db.execute("DELETE FROM outbox WHERE id = ?", (row_id,))


def editable_hooks():
    import tempfile

    hooks = (Path.home() / ".gemini/config/hooks.json").resolve()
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


def install(endpoint, host_label):
    import getpass
    import re
    import shlex
    import subprocess
    import warnings

    if host_label is not None and not re.fullmatch(r"[A-Za-z0-9._-]+", host_label):
        raise ConfigError("host label must use only letters, numbers, dots, underscores or hyphens")
    interpreter = Path(os.path.abspath(sys.executable))
    if interpreter.is_relative_to("/nix/store"):
        print("Python points into the Nix store. Rerun the installer before garbage-collecting "
              "this interpreter, or use a persistent profile or uv-managed Python.", file=sys.stderr)
    hooks, config = editable_hooks()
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
    subprocess.run(["systemctl", "--user", "show-environment"],
                   stdout=subprocess.DEVNULL, check=True)
    CONFIG.mkdir(mode=0o700, parents=True, exist_ok=True)
    if new_writer:
        atomic_write(credentials, credential.decode())
    atomic_write(CONFIG / "agy-endpoint", endpoint.rstrip("/") + "\n")
    if host_label:
        atomic_write(CONFIG / "agy-host", host_label + "\n")
    env = {"XDG_CONFIG_HOME": str(CONFIG_HOME), "XDG_STATE_HOME": str(STATE.parent)}
    shell_env = " ".join(f"{key}={shlex.quote(value)}" for key, value in env.items())
    command = f'{shell_env} {shlex.quote(str(interpreter))} "$HOME/.local/lib/agy-otel/agy-otel.py" hook'
    handler = {"type": "command", "command": command, "timeout": 2}
    config["agent-otel"] = {
        event: [{"matcher": "*", "hooks": [handler]}] if event.endswith("ToolUse") else [handler]
        for event in EVENTS
    }
    program = Path.home() / ".local/lib/agy-otel/agy-otel.py"
    program.parent.mkdir(parents=True, exist_ok=True)
    source = Path(__file__).read_text()
    atomic_write(program, source)
    units = CONFIG_HOME / "systemd/user"
    units.mkdir(parents=True, exist_ok=True)
    # Quote the executable for systemd and escape its specifier expansion.
    executable = json.dumps(str(interpreter).replace("%", "%%"), ensure_ascii=False)
    service_env = "\n".join(
        "Environment=" + json.dumps(f"{key}={value}".replace("%", "%%"), ensure_ascii=False)
        for key, value in env.items()
    )
    atomic_write(units / "agy-otel.service", f"""[Unit]
Description=Forward Antigravity CLI telemetry

[Service]
Type=oneshot
{service_env}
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
            install(args.endpoint, args.host_label)
        else:
            drain()
    except FileNotFoundError as error:
        sys.exit(f"agy telemetry {args.action}: missing {error.filename}")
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
        sys.exit(f"agy telemetry {args.action} failed: {detail}")


if __name__ == "__main__":
    main()
