{ writeShellScriptBin, symlinkJoin, python3 }:
symlinkJoin {
  name = "agent-otel";
  paths = [
    (writeShellScriptBin "agent-otel" ''
      exec ${python3}/bin/python3 ${../../scripts/agy-otel.py} "$@"
    '')
    (writeShellScriptBin "agent-otel-smoke" ''
      exec ${python3}/bin/python3 ${../../scripts/otel-smoke.py} "$@"
    '')
  ];
}
