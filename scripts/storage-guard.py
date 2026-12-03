#!/usr/bin/env python3
"""Preflight free-space guard for bulk copies and Docker/Compose builds.

Enforces a configurable usable free-space reserve (default 50 GiB) BEFORE any
bulk copy or image build starts, and rechecks headroom between phases / after
completion. Unknown allocation sizes are refused unless an explicit conservative
default is requested.
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

GIB = 1024**3


def fmt_gib(num_bytes: int) -> str:
    return f"{num_bytes / GIB:.2f} GiB"


def walk_same_fs_bytes(path: Path) -> int:
    if not path.exists() or path.is_symlink():
        return 0
    if path.is_file():
        return path.lstat().st_size
    root_dev, total = path.lstat().st_dev, 0
    for base, dirs, files in os.walk(path, followlinks=False):
        dirs[:] = [d for d in dirs if not Path(base, d).is_symlink() and _dev(Path(base, d)) == root_dev]
        for name in files:
            p = Path(base, name)
            if not p.is_symlink():
                try:
                    total += p.lstat().st_size
                except OSError:
                    pass
    return total


def _dev(p: Path) -> int | None:
    try:
        return p.lstat().st_dev
    except OSError:
        return None


def resolve_probe_path(path: Path) -> Path:
    cur = path.expanduser()
    while not cur.exists() and cur != cur.parent:
        cur = cur.parent
    return cur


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
        raw = sum(walk_same_fs_bytes(Path(s).expanduser()) for s in args.sources)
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


def check_or_exit(result: dict, label: str, as_json: bool = False) -> None:
    if as_json:
        print(json.dumps(result, indent=2))
    else:
        status = "PASS" if result["ok"] else "REFUSED"
        out = sys.stdout if result["ok"] else sys.stderr
        print(
            f"storage-guard [{label}] {status}: target={result['probe_path']} "
            f"available={fmt_gib(result['available_bytes'])} "
            f"needed={fmt_gib(result['needed_bytes'])} "
            f"reserve={fmt_gib(result['reserve_bytes'])} "
            f"projected_free={fmt_gib(result['projected_free_bytes'])}"
            + (f" shortfall={fmt_gib(result['shortfall_bytes'])}" if not result["ok"] else ""),
            file=out,
            flush=True,
        )
    if not result["ok"]:
        sys.exit(1)


def add_common_flags(p: argparse.ArgumentParser, default_reserve: float = 50.0) -> None:
    p.add_argument("--reserve-gib", type=float, default=default_reserve)
    p.add_argument("--concurrent-buffer-gib", type=float, default=2.0)
    p.add_argument("--multiplier", type=float, default=1.25)
    p.add_argument("--estimate-gib", type=float, default=None)
    p.add_argument("--unknown-estimate-gib", type=float, default=15.0)
    p.add_argument("--allow-conservative-default", action="store_true")
    p.add_argument("--json", action="store_true")


def cmd_check(args: argparse.Namespace) -> None:
    est = compute_estimate(args)
    res = evaluate_space(
        Path(args.target),
        est,
        int(args.reserve_gib * GIB),
        int(args.concurrent_buffer_gib * GIB),
    )
    check_or_exit(res, "check", as_json=args.json)


def cmd_copy(args: argparse.Namespace) -> None:
    dst = Path(args.dest).expanduser()
    args.sources = args.src
    est = compute_estimate(args)
    reserve = int(args.reserve_gib * GIB)
    conc = int(args.concurrent_buffer_gib * GIB)
    before = evaluate_space(dst, est, reserve, conc)
    check_or_exit(before, "copy-preflight", as_json=args.json)

    cmd = ["cp", "-a", "--", *args.src, str(dst)]
    if args.rsync:
        cmd = ["rsync", "-a", "--", *args.src, str(dst)]
    subprocess.run(cmd, check=True)

    after = evaluate_space(dst, 0, reserve, 0)
    delta = before["available_bytes"] - after["available_bytes"]
    print(
        f"storage-guard [copy-done]: free_before={fmt_gib(before['available_bytes'])} "
        f"free_after={fmt_gib(after['available_bytes'])} delta={fmt_gib(delta)}",
        flush=True,
    )


def cmd_build(args: argparse.Namespace) -> None:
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
    check_or_exit(before, "build-preflight", as_json=args.json)

    subprocess.run(build_cmd, check=True)

    after = evaluate_space(target, 0, reserve, 0)
    delta = before["available_bytes"] - after["available_bytes"]
    print(
        f"storage-guard [build-done]: free_before={fmt_gib(before['available_bytes'])} "
        f"free_after={fmt_gib(after['available_bytes'])} delta={fmt_gib(delta)}",
        flush=True,
    )
    if not after["ok"]:
        print(
            f"storage-guard [build-postcheck] WARNING: free space {fmt_gib(after['available_bytes'])} "
            f"dropped below reserve {fmt_gib(reserve)}; review build cache/images before starting more work.",
            file=sys.stderr,
            flush=True,
        )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="subcmd", required=True)

    p_check = sub.add_parser("check", help="Check free-space reserve before allocation")
    p_check.add_argument("--target", required=True, help="Destination path/filesystem")
    p_check.add_argument("--source", dest="sources", action="append", default=[])
    add_common_flags(p_check)

    p_copy = sub.add_parser("copy", help="Preflight-guarded bulk copy")
    add_common_flags(p_copy)
    p_copy.add_argument("--rsync", action="store_true", help="Use rsync -a instead of cp -a")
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
