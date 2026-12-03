#!/usr/bin/env python3
"""Preflight free-space guard for bulk copies and Docker/Compose builds.

Enforces a configurable usable free-space reserve (default 50 GiB) BEFORE any
bulk copy or image build starts, and rechecks headroom between phases / after
completion. Unknown or unreadable allocation sizes are refused unless bounded.

Exit codes:
  0  Check passed / wrapped command succeeded
  1  Refused due to insufficient free space
  2  Invalid arguments, unknown allocation size, or unreadable source
  3  Wrapped copy or build command failed
"""

from __future__ import annotations

import argparse
import json
import math
import os
from pathlib import Path
import shutil
import subprocess
import sys

GIB = 1024**3


def fmt_gib(num_bytes: int) -> str:
    return f"{num_bytes / GIB:.2f} GiB"


def _file_bytes(st: os.stat_result) -> int:
    return max(st.st_size, st.st_blocks * 512)


def walk_same_fs_bytes(path: Path) -> int:
    try:
        st = path.lstat()
    except OSError as exc:
        raise OSError(f"cannot stat {path}: {exc}") from exc
    if path.is_symlink():
        return st.st_size
    if path.is_file():
        return _file_bytes(st)
    root_dev, total = st.st_dev, 0
    errors: list[str] = []

    def on_walk_error(exc: OSError) -> None:
        errors.append(str(exc))

    for base, dirs, files in os.walk(path, followlinks=False, onerror=on_walk_error):
        kept_dirs: list[str] = []
        for d in dirs:
            dp = Path(base, d)
            try:
                dst = dp.lstat()
            except OSError as exc:
                errors.append(f"{dp}: {exc}")
                continue
            if not dp.is_symlink() and dst.st_dev == root_dev:
                kept_dirs.append(d)
        dirs[:] = kept_dirs
        for name in files:
            p = Path(base, name)
            try:
                fst = p.lstat()
            except OSError as exc:
                errors.append(f"{p}: {exc}")
                continue
            if not p.is_symlink():
                total += _file_bytes(fst)
    if errors:
        raise OSError(f"unreadable entries under {path}: {errors[0]}")
    return total


def resolve_probe_path(path: Path) -> Path:
    cur = path.expanduser()
    while not cur.exists() and cur != cur.parent:
        cur = cur.parent
    return cur


def validate_args(args: argparse.Namespace) -> None:
    for name, min_val in (
        ("reserve_gib", 0.0),
        ("concurrent_buffer_gib", 0.0),
        ("unknown_estimate_gib", 0.0),
        ("multiplier", 1.0),
    ):
        val = getattr(args, name, None)
        if val is not None and (not math.isfinite(val) or val < min_val):
            print(
                f"storage-guard: invalid --{name.replace('_', '-')}: must be finite and >= {min_val}, got {val!r}",
                file=sys.stderr,
            )
            sys.exit(2)
    if args.estimate_gib is not None and (not math.isfinite(args.estimate_gib) or args.estimate_gib < 0.0):
        print(
            f"storage-guard: invalid --estimate-gib: must be finite and >= 0, got {args.estimate_gib!r}",
            file=sys.stderr,
        )
        sys.exit(2)


def evaluate_space(
    target: Path,
    estimated_bytes: int,
    reserve_bytes: int,
    concurrent_buffer_bytes: int,
) -> dict:
    probe = resolve_probe_path(target)
    usage = shutil.disk_usage(probe)
    needed = estimated_bytes + concurrent_buffer_bytes
    required = needed + reserve_bytes
    projected_free = usage.free - needed
    shortfall = max(0, required - usage.free)
    return {
        "target": str(target),
        "probe_path": str(probe),
        "total_bytes": usage.total,
        "available_bytes": usage.free,
        "estimated_bytes": estimated_bytes,
        "concurrent_buffer_bytes": concurrent_buffer_bytes,
        "needed_bytes": needed,
        "reserve_bytes": reserve_bytes,
        "required_bytes": required,
        "projected_free_bytes": projected_free,
        "shortfall_bytes": shortfall,
        "ok": shortfall == 0,
    }


def compute_estimate(args: argparse.Namespace) -> int:
    if args.sources:
        try:
            raw = sum(walk_same_fs_bytes(Path(s).expanduser()) for s in args.sources)
        except OSError as exc:
            print(f"storage-guard: REFUSED — incomplete source measurement: {exc}", file=sys.stderr)
            sys.exit(2)
        return int(raw * args.multiplier)
    if args.estimate_gib is not None:
        return int(args.estimate_gib * GIB)
    if args.allow_conservative_default:
        return int(args.unknown_estimate_gib * GIB)
    print(
        "storage-guard: REFUSED — allocation size is unknown. Pass --source, "
        "--estimate-gib, or --allow-conservative-default for a conservative bound.",
        file=sys.stderr,
    )
    sys.exit(2)


def format_status_line(result: dict, label: str) -> str:
    status = "PASS" if result["ok"] else "REFUSED"
    return (
        f"storage-guard [{label}] {status}: target={result['probe_path']} "
        f"available={fmt_gib(result['available_bytes'])} "
        f"needed={fmt_gib(result['needed_bytes'])} "
        f"reserve={fmt_gib(result['reserve_bytes'])} "
        f"projected_free={fmt_gib(result['projected_free_bytes'])}"
        + (f" shortfall={fmt_gib(result['shortfall_bytes'])}" if not result["ok"] else "")
    )


def check_or_exit(result: dict, label: str, as_json: bool = False, emit_on_pass: bool = True) -> None:
    if not result["ok"]:
        if as_json:
            print(json.dumps(result, indent=2))
        else:
            print(format_status_line(result, label), file=sys.stderr, flush=True)
        sys.exit(1)
    if emit_on_pass:
        if as_json:
            print(json.dumps(result, indent=2))
        else:
            print(format_status_line(result, label), file=sys.stdout, flush=True)


def add_common_flags(p: argparse.ArgumentParser, default_reserve: float = 50.0) -> None:
    p.add_argument("--reserve-gib", type=float, default=default_reserve)
    p.add_argument("--concurrent-buffer-gib", type=float, default=2.0)
    p.add_argument("--multiplier", type=float, default=1.25)
    p.add_argument("--estimate-gib", type=float, default=None)
    p.add_argument("--unknown-estimate-gib", type=float, default=15.0)
    p.add_argument("--allow-conservative-default", action="store_true")
    p.add_argument("--json", action="store_true")


def cmd_check(args: argparse.Namespace) -> None:
    validate_args(args)
    est = compute_estimate(args)
    res = evaluate_space(
        Path(args.target),
        est,
        int(args.reserve_gib * GIB),
        int(args.concurrent_buffer_gib * GIB),
    )
    check_or_exit(res, "check", as_json=args.json)


def _run_wrapped(cmd: list[str], label: str) -> None:
    try:
        subprocess.run(cmd, check=True)
    except subprocess.CalledProcessError as exc:
        print(
            f"storage-guard [{label}] FAILED: wrapped command exited with code {exc.returncode}",
            file=sys.stderr,
            flush=True,
        )
        sys.exit(3)
    except OSError as exc:
        print(f"storage-guard [{label}] FAILED: cannot execute {cmd[0]}: {exc}", file=sys.stderr, flush=True)
        sys.exit(3)


def _report_postcheck(label: str, before: dict, after: dict, reserve: int, as_json: bool) -> None:
    delta = before["available_bytes"] - after["available_bytes"]
    if as_json:
        print(json.dumps({"preflight": before, "postcheck": after, "delta_bytes": delta}, indent=2))
    else:
        print(
            f"storage-guard [{label}-done]: free_before={fmt_gib(before['available_bytes'])} "
            f"free_after={fmt_gib(after['available_bytes'])} delta={fmt_gib(delta)}",
            flush=True,
        )
    if not after["ok"]:
        print(
            f"storage-guard [{label}-postcheck] WARNING: free space {fmt_gib(after['available_bytes'])} "
            f"dropped below reserve {fmt_gib(reserve)}; review usage before starting more work.",
            file=sys.stderr,
            flush=True,
        )


def cmd_copy(args: argparse.Namespace) -> None:
    validate_args(args)
    dst = Path(args.dest).expanduser()
    args.sources = args.src
    est = compute_estimate(args)
    reserve = int(args.reserve_gib * GIB)
    conc = int(args.concurrent_buffer_gib * GIB)
    before = evaluate_space(dst, est, reserve, conc)
    check_or_exit(before, "copy-preflight", as_json=args.json, emit_on_pass=not args.json)

    # -x keeps copy on a single filesystem to match walk_same_fs_bytes estimation.
    cmd = ["cp", "-ax", "--", *args.src, str(dst)]
    if args.rsync:
        cmd = ["rsync", "-ax", "--", *args.src, str(dst)]
    _run_wrapped(cmd, "copy")

    after = evaluate_space(dst, 0, reserve, 0)
    _report_postcheck("copy", before, after, reserve, as_json=args.json)


def cmd_build(args: argparse.Namespace) -> None:
    validate_args(args)
    build_cmd = args.command
    if build_cmd and build_cmd[0] == "--":
        build_cmd = build_cmd[1:]
    if not build_cmd:
        print("storage-guard: build requires a command after --", file=sys.stderr)
        sys.exit(2)
    args.sources = []
    est = compute_estimate(args)
    target = Path(args.docker_root)
    reserve = int(args.reserve_gib * GIB)
    conc = int(args.concurrent_buffer_gib * GIB)
    before = evaluate_space(target, est, reserve, conc)
    check_or_exit(before, "build-preflight", as_json=args.json, emit_on_pass=not args.json)

    _run_wrapped(build_cmd, "build")

    after = evaluate_space(target, 0, reserve, 0)
    _report_postcheck("build", before, after, reserve, as_json=args.json)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="subcmd", required=True)

    p_check = sub.add_parser("check", help="Check free-space reserve before allocation")
    p_check.add_argument("--target", required=True, help="Destination path/filesystem")
    p_check.add_argument("--source", dest="sources", action="append", default=[])
    add_common_flags(p_check)

    p_copy = sub.add_parser("copy", help="Preflight-guarded bulk copy")
    add_common_flags(p_copy)
    p_copy.add_argument("--rsync", action="store_true", help="Use rsync -ax instead of cp -ax")
    p_copy.add_argument("src", nargs="+")
    p_copy.add_argument("dest")

    p_build = sub.add_parser("build", help="Preflight-guarded Docker/Compose build")
    add_common_flags(p_build)
    p_build.add_argument("--docker-root", default="/var/lib/docker")
    p_build.add_argument("command", nargs=argparse.REMAINDER)

    args = parser.parse_args()
    if args.subcmd == "check":
        cmd_check(args)
    elif args.subcmd == "copy":
        cmd_copy(args)
    else:
        cmd_build(args)


if __name__ == "__main__":
    main()
