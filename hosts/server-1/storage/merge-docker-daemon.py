#!/usr/bin/env python3
"""Safely deep-merge desired Docker daemon.json storage settings into an existing config."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys


def deep_merge(base: dict, desired: dict) -> dict:
    merged = dict(base)
    for key, value in desired.items():
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = deep_merge(merged[key], value)
        else:
            merged[key] = value
    return merged


def merge_daemon_config(base: dict, desired: dict, force_log_driver: bool = False) -> dict:
    if not isinstance(base, dict):
        raise ValueError("Existing daemon.json must be a JSON object")
    if not isinstance(desired, dict):
        raise ValueError("Desired daemon.json must be a JSON object")
    existing_driver = base.get("log-driver")
    desired_driver = desired.get("log-driver")
    if (
        existing_driver is not None
        and desired_driver is not None
        and existing_driver != desired_driver
        and not force_log_driver
    ):
        raise ValueError(
            f"Refusing to replace existing Docker log-driver {existing_driver!r} with {desired_driver!r}; "
            "pass --force-log-driver to override."
        )
    return deep_merge(base, desired)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--force-log-driver", action="store_true")
    parser.add_argument("existing", type=Path)
    parser.add_argument("desired", type=Path)
    args = parser.parse_args()

    base: dict = {}
    if args.existing.is_file():
        try:
            raw = args.existing.read_text().strip()
            base = json.loads(raw) if raw else {}
        except (OSError, ValueError) as exc:
            print(f"merge-docker-daemon: invalid existing config {args.existing}: {exc}", file=sys.stderr)
            sys.exit(1)
    try:
        desired = json.loads(args.desired.read_text())
        merged = merge_daemon_config(base, desired, force_log_driver=args.force_log_driver)
    except (OSError, ValueError) as exc:
        print(f"merge-docker-daemon: {exc}", file=sys.stderr)
        sys.exit(1)
    print(json.dumps(merged, indent=2))


if __name__ == "__main__":
    main()
