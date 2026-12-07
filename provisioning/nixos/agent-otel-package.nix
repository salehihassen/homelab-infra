{ runCommand, python3, runtimeShell }:
let
  client = builtins.path { path = ../../scripts/agy-otel.py; name = "agy-otel.py"; };
  smoke = builtins.path { path = ../../scripts/otel-smoke.py; name = "otel-smoke.py"; };
in
runCommand "agent-otel" { } ''
  install -Dm644 ${client} "$out/libexec/agent-otel/agy-otel.py"
  install -Dm644 ${smoke} "$out/libexec/agent-otel/otel-smoke.py"
  mkdir -p "$out/bin"
  cat > "$out/bin/agent-otel" <<EOF_WRAPPER
  #!${runtimeShell}
  export AGENT_OTEL_ENTRYPOINT="\$0"
  exec ${python3}/bin/python3 "$out/libexec/agent-otel/agy-otel.py" "\$@"
  EOF_WRAPPER
  cat > "$out/bin/agent-otel-smoke" <<EOF_WRAPPER
  #!${runtimeShell}
  exec ${python3}/bin/python3 "$out/libexec/agent-otel/otel-smoke.py" "\$@"
  EOF_WRAPPER
  chmod 755 "$out/bin/"*
''
