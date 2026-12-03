#!/usr/bin/env python3
"""Safe staging lifecycle, fail-closed mount checks, and peak-space preflight."""

from __future__ import annotations

import argparse
import datetime
import json
import math
import os
from pathlib import Path
import shutil
import subprocess
import sys
import uuid

KNOWN_ENTRIES = frozenset({
    ".run-meta.json", "plan.json", "excludes.txt", "sqlite-excludes.txt",
    "databases", "database-files", "database-containers", "quiesced",
    "archived-state", "images", "inventory", "database.dump", "globals.sql",
    "database-attributes.sql", "postgres-counts.sql", "postgres-counts.txt",
})
IGNORED_ENTRIES = frozenset({"lost+found"})
SQLITE_SKIP = frozenset({".git", "node_modules", "Cache", ".cache", "__pycache__"})
PG_REPOS = ("postgres", "docker.io/library/postgres", "pgvector/pgvector", "ghcr.io/ferretdb/postgres-documentdb")
MIB, GIB = 1024 * 1024, 1024**3
DIAG_MAX_BYTES, META_FLOOR_BYTES, PG_FALLBACK_BYTES = 10 * MIB, 64 * MIB, 512 * MIB


def fail(msg: str) -> None:
    print(f"backup staging: {msg}", file=sys.stderr, flush=True)
    sys.exit(1)


def utc_now() -> str:
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


def env_num(name: str, default: float, kind=int, min_val: float = 0):
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        val = kind(raw)
    except ValueError:
        fail(f"{name} must be a valid {kind.__name__}, got {raw!r}")
    if isinstance(val, float) and not math.isfinite(val):
        fail(f"{name} must be a finite {kind.__name__}, got {raw!r}")
    if val < min_val:
        fail(f"{name} must be >= {min_val}, got {raw!r}")
    return val


def validate_config() -> None:
    env_num("BACKUP_ESTIMATE_MULTIPLIER", 1.25, float, 1.0)
    env_num("BACKUP_STAGING_RESERVE_MIB", 4096, int, 0)
    env_num("BACKUP_CACHE_RESERVE_MIB", 1024, int, 0)
    env_num("BACKUP_TEMP_RESERVE_MIB", 1024, int, 0)
    env_num("BACKUP_ROOT_RESERVE_MIB", 4096, int, 0)
    env_num("BACKUP_CONCURRENT_WRITER_BUFFER_MIB", 1024, int, 0)
    env_num("BACKUP_FAILED_DIAG_KEEP", 5, int, 1)


def fmt_gib(n: int) -> str:
    return f"{n / GIB:.2f} GiB"


def state_dir_for(stage: Path) -> Path:
    return Path(os.environ.get("BACKUP_STATE_DIR") or str(stage.parent))


def _unescape_mountinfo(path: str) -> str:
    return path.replace("\\040", " ").replace("\\011", "\t").replace("\\012", "\n").replace("\\134", "\\")


def _mountinfo_is_dedicated(stage: Path, mountinfo: Path = Path("/proc/self/mountinfo")) -> bool | None:
    try:
        lines = mountinfo.read_text().splitlines()
    except OSError:
        return None
    resolved = str(stage.resolve())
    parent_resolved = str(stage.resolve().parent)
    stage_entry: tuple[str, str, str] | None = None
    parent_entry: tuple[str, str, str] | None = None
    parent_len = -1
    for line in lines:
        head, sep, tail = line.partition(" - ")
        parts = head.split()
        tparts = tail.split() if sep else []
        if len(parts) < 5:
            continue
        major_minor, mountpoint = parts[2], _unescape_mountinfo(parts[4])
        fstype = tparts[0] if len(tparts) >= 1 else ""
        source = tparts[1] if len(tparts) >= 2 else ""
        if mountpoint == resolved:
            stage_entry = (major_minor, fstype, source)
        if mountpoint == "/" or parent_resolved == mountpoint or parent_resolved.startswith(mountpoint + "/"):
            if len(mountpoint) > parent_len:
                parent_len = len(mountpoint)
                parent_entry = (major_minor, fstype, source)
    if stage_entry is None or parent_entry is None:
        return False
    if stage_entry[0] == parent_entry[0]:
        return False
    if stage_entry[1] == "btrfs" and stage_entry[2] and stage_entry[2] == parent_entry[2]:
        return False
    return True


def is_dedicated_mount(stage: Path) -> bool:
    if stage.is_symlink() or not stage.is_dir():
        return False
    try:
        if not (os.path.ismount(stage) and stage.stat().st_dev != stage.parent.stat().st_dev):
            return False
    except OSError:
        return False
    mi = _mountinfo_is_dedicated(stage)
    return True if mi is None else mi


def verify_mount(stage: Path) -> bool:
    if stage.is_symlink():
        fail(f"Refusing symlink staging path: {stage}")
    mounted = is_dedicated_mount(stage)
    if os.environ.get("BACKUP_STAGING_REQUIRE_MOUNT", "0") == "1" and not mounted:
        fail(f"Dedicated staging filesystem is not mounted at {stage} (BACKUP_STAGING_REQUIRE_MOUNT=1); refusing to stage on parent/root filesystem")
    return mounted


def walk_bytes(path: Path) -> int:
    if not path.exists() or path.is_symlink():
        return 0
    if path.is_file():
        return path.lstat().st_size
    try:
        root_dev = path.lstat().st_dev
    except OSError:
        return 0
    total = 0
    for base, dirs, files in os.walk(path, followlinks=False):
        dirs[:] = [
            d for d in dirs
            if not (Path(base, d).is_symlink())
            and _safe_dev(Path(base, d)) == root_dev
        ]
        for f in files:
            p = Path(base, f)
            if not p.is_symlink():
                try:
                    total += p.lstat().st_size
                except OSError:
                    pass
    return total


def _safe_dev(path: Path) -> int | None:
    try:
        return path.lstat().st_dev
    except OSError:
        return None


def stage_used_bytes(stage: Path) -> int:
    if not stage.is_dir():
        return 0
    return sum(walk_bytes(c) for c in stage.iterdir() if c.name not in IGNORED_ENTRIES)


def stage_tree(stage: Path, limit: int = 500) -> list[str]:
    lines: list[str] = []
    if not stage.is_dir():
        return lines
    for child in sorted(stage.iterdir(), key=lambda p: p.name):
        if child.name in IGNORED_ENTRIES:
            continue
        if len(lines) >= limit:
            lines.append("... (truncated)")
            return lines
        if child.is_dir() and not child.is_symlink():
            lines.append(f"dir  {walk_bytes(child):12d}  {child.name}/")
            for sub in sorted(child.rglob("*")):
                if len(lines) >= limit:
                    lines.append("... (truncated)")
                    return lines
                try:
                    st = sub.lstat()
                except OSError:
                    continue
                kind = "dir " if sub.is_dir() and not sub.is_symlink() else "file"
                lines.append(f"  {kind} {st.st_size:12d}  {sub.relative_to(stage)}")
        else:
            sz = child.lstat().st_size if child.exists() else 0
            lines.append(f"file {sz:12d}  {child.name}")
    return lines


def _diag_keep_count() -> int:
    raw = os.environ.get("BACKUP_FAILED_DIAG_KEEP", "").strip()
    if not raw:
        return 5
    try:
        val = int(raw)
        if val >= 1:
            return val
    except ValueError:
        pass
    print(f"backup staging: warning: invalid BACKUP_FAILED_DIAG_KEEP={raw!r}; defaulting to 5", file=sys.stderr, flush=True)
    return 5


def archive_diagnostics(stage: Path, reason: str, run_id: str) -> Path:
    diag_root = state_dir_for(stage) / "failed-diagnostics"
    diag_root.mkdir(parents=True, exist_ok=True, mode=0o700)
    stamp = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    clean = lambda s: "".join(c if c.isalnum() or c in "-_" else "-" for c in s)[:24] or "x"
    bundle = diag_root / f"{stamp}-{clean(reason)}-{clean(run_id)}"
    bundle.mkdir(parents=True, exist_ok=True, mode=0o700)

    copied = 0

    def copy_small(src: Path, rel: str) -> None:
        nonlocal copied
        if not src.is_file() or src.is_symlink():
            return
        size = src.stat().st_size
        if copied + size > DIAG_MAX_BYTES:
            return
        dst = bundle / rel
        dst.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        shutil.copy2(src, dst)
        os.chmod(dst, 0o600)
        copied += size

    for name in (".run-meta.json", "plan.json", "excludes.txt", "sqlite-excludes.txt"):
        copy_small(stage / name, name)
    inv = stage / "inventory"
    if inv.is_dir() and not inv.is_symlink():
        for item in sorted(inv.iterdir(), key=lambda p: p.name):
            copy_small(item, f"inventory/{item.name}")

    for name, text in [
        ("staging-tree.txt", "\n".join(stage_tree(stage)) + "\n"),
        ("space-snapshot.json", json.dumps(space_snapshot(stage), indent=2) + "\n"),
    ]:
        out = bundle / name
        out.write_text(text)
        os.chmod(out, 0o600)

    keep = _diag_keep_count()
    bundles = sorted([p for p in diag_root.iterdir() if p.is_dir()], key=lambda p: p.name)
    for old in bundles[:-keep]:
        shutil.rmtree(old, ignore_errors=True)
    return bundle


def try_archive_diagnostics(stage: Path, reason: str, run_id: str) -> tuple[Path | None, str | None]:
    try:
        return archive_diagnostics(stage, reason, run_id), None
    except Exception as exc:
        print(f"backup staging: warning: failed to archive diagnostics ({reason}): {exc}", file=sys.stderr, flush=True)
        return None, str(exc)


def clean_known_entries(stage: Path, remove_empty_dir: bool) -> None:
    if not stage.is_dir() or stage.is_symlink():
        return
    for child in list(stage.iterdir()):
        if child.name in IGNORED_ENTRIES:
            continue
        if child.name not in KNOWN_ENTRIES:
            fail(f"Refusing to remove unexpected non-staging path: {child}")
        if child.is_dir() and not child.is_symlink():
            shutil.rmtree(child)
        else:
            child.unlink(missing_ok=True)
    if remove_empty_dir and not is_dedicated_mount(stage) and not any(stage.iterdir()):
        stage.rmdir()


def prepare_stage(stage: Path) -> None:
    validate_config()
    mounted = verify_mount(stage)
    stage.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(stage, 0o700)

    entries = [p for p in stage.iterdir() if p.name not in IGNORED_ENTRIES]
    unknown = sorted(p.name for p in entries if p.name not in KNOWN_ENTRIES)
    if unknown:
        fail(f"Unexpected non-staging entries in {stage}: {', '.join(unknown)}; inspect and move them before retrying")

    if entries:
        prior_id = "legacy-unmarked"
        meta_path = stage / ".run-meta.json"
        if meta_path.is_file():
            try:
                prior_id = str(json.loads(meta_path.read_text()).get("run_id") or "interrupted")
            except (OSError, ValueError):
                prior_id = "corrupt-meta"
        bundle, diag_err = try_archive_diagnostics(stage, "recovered", prior_id)
        clean_known_entries(stage, remove_empty_dir=False)
        if bundle is not None:
            print(f"Recovered stale staging ({prior_id}); saved bounded diagnostics to {bundle}", flush=True)
        else:
            print(f"Recovered stale staging ({prior_id}); cleaned bulk payload (diagnostics skipped: {diag_err})", flush=True)

    run_id = uuid.uuid4().hex[:12]
    meta = {"run_id": run_id, "pid": os.getpid(), "started_at": utc_now(),
            "stage": str(stage), "dedicated_mount": mounted, "status": "running"}
    (stage / ".run-meta.json").write_text(json.dumps(meta, indent=2) + "\n")
    os.chmod(stage / ".run-meta.json", 0o600)
    print(f"Prepared staging directory {stage} (run_id={run_id}, dedicated_mount={mounted})", flush=True)


def run_cmd(args: list[str], timeout: int = 30) -> str | None:
    try:
        return subprocess.check_output(args, text=True, stderr=subprocess.DEVNULL, timeout=timeout)
    except (OSError, subprocess.SubprocessError):
        return None


def is_pg_image(name: str) -> bool:
    return any(name == r or name.startswith((r + ":", r + "@")) for r in PG_REPOS)


def mounts_excluded(container: dict, excluded: list[str]) -> bool:
    if (container.get("Config", {}).get("Labels") or {}).get("infra.backup") != "disabled":
        return False
    persistent = [m for m in container.get("Mounts", []) if m.get("Type") in ("bind", "volume")]
    return bool(persistent) and all(
        any(Path(m["Source"]).resolve().is_relative_to(Path(p).resolve()) for p in excluded)
        for m in persistent
    )


def estimate_breakdown(plan: dict) -> dict[str, int | float]:
    quiesced_roots = sorted({p for q in (plan.get("quiesce") or {}).values() for p in q.get("copy", [])})
    quiesced_bytes = sum(walk_bytes(Path(p)) for p in quiesced_roots)

    sqlite_paths = {Path(p) for p in plan.get("sqlite", [])}
    for root_str in plan.get("sqlite_scan", []):
        root = Path(root_str)
        if not root.exists():
            continue
        for base, dirs, files in os.walk(root, followlinks=False):
            dirs[:] = [d for d in dirs if d not in SQLITE_SKIP]
            for name in files:
                if name.endswith((".db", ".sqlite", ".sqlite3")):
                    p = Path(base, name)
                    if not p.is_symlink():
                        try:
                            with p.open("rb") as f:
                                if f.read(16) == b"SQLite format 3\x00":
                                    sqlite_paths.add(p)
                        except OSError:
                            pass
    sqlite_bytes = 0
    for src in sqlite_paths:
        for suf in ("", "-wal", "-shm", "-journal"):
            c = Path(str(src) + suf)
            if c.is_file() and not c.is_symlink():
                sqlite_bytes += c.stat().st_size

    running: list[dict] = []
    if os.environ.get("BACKUP_PREFLIGHT_SKIP_DOCKER", "0") != "1":
        ids = (run_cmd(["docker", "ps", "-q"]) or "").split()
        if ids:
            try:
                running = json.loads(run_cmd(["docker", "inspect", *ids]) or "[]")
            except ValueError:
                running = []

    pg_bytes = 0
    if any((plan.get("postgres") or {}).values()):
        out = run_cmd(["docker", "exec", "postgres", "sh", "-ec",
                       'exec psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -Atc '
                       '"SELECT COALESCE(SUM(pg_database_size(datname)), 0) FROM pg_database WHERE NOT datistemplate;"'])
        if out and out.strip().isdigit():
            pg_bytes += int(out.strip())
        else:
            print(f"backup preflight: warning: failed to query PostgreSQL size for postgres; using {fmt_gib(PG_FALLBACK_BYTES)} fallback", file=sys.stderr, flush=True)
            pg_bytes += PG_FALLBACK_BYTES
    for c in running:
        name = c.get("Name", "").lstrip("/")
        labels = c.get("Config", {}).get("Labels") or {}
        if name == "postgres" or labels.get("infra.recovery-drill") == "true":
            continue
        if not is_pg_image(c.get("Config", {}).get("Image", "")) or mounts_excluded(c, plan.get("excluded_paths", [])):
            continue
        out = run_cmd(["docker", "exec", c["Id"], "sh", "-ec",
                       'exec psql -U "${POSTGRES_USER:-postgres}" -Atc '
                       '"SELECT COALESCE(SUM(pg_database_size(datname)), 0) FROM pg_database WHERE NOT datistemplate;"'])
        if out and out.strip().isdigit():
            pg_bytes += int(out.strip())
        else:
            print(f"backup preflight: warning: failed to query PostgreSQL size for {name}; using {fmt_gib(PG_FALLBACK_BYTES)} fallback", file=sys.stderr, flush=True)
            pg_bytes += PG_FALLBACK_BYTES

    offline_roots = [Path(p) for p in plan.get("offline", [])]
    if os.environ.get("BACKUP_ARCHIVE_DETACHED", "1") == "1" and os.environ.get("BACKUP_PREFLIGHT_SKIP_DOCKER", "0") != "1":
        names = (run_cmd(["docker", "volume", "ls", "-q"]) or "").split()
        if names:
            try:
                vols = json.loads(run_cmd(["docker", "volume", "inspect", *names]) or "[]")
            except ValueError:
                vols = []
            active = {str(Path(m["Source"]).resolve()) for c in running for m in c.get("Mounts", []) if m.get("Source")}
            for v in vols:
                if v.get("Driver") != "local":
                    continue
                mp = Path(v["Mountpoint"])
                res = str(mp.resolve())
                if not any(res == s or res.startswith(s + "/") or s.startswith(res + "/") for s in active):
                    offline_roots.append(mp)
    offline_bytes = int(sum(walk_bytes(p) for p in offline_roots) * 1.05)

    proj, built, local_svcs = plan.get("project", "opt"), set(plan.get("local_image_names", [])), set(plan.get("local_image_services", []))
    img_ids: set[str] = set()
    for c in running:
        labels = c.get("Config", {}).get("Labels") or {}
        if labels.get("com.docker.compose.project") != proj or not c.get("Image"):
            continue
        if labels.get("com.docker.compose.service", "") in local_svcs or c.get("Config", {}).get("Image", "") in built:
            img_ids.add(c["Image"])
        else:
            raw = run_cmd(["docker", "image", "inspect", c["Image"]])
            try:
                if raw and not json.loads(raw)[0].get("RepoDigests"):
                    img_ids.add(c["Image"])
            except (ValueError, IndexError):
                pass
    images_bytes = 0
    if img_ids:
        raw = run_cmd(["docker", "image", "inspect", *sorted(img_ids)])
        try:
            images_bytes = sum(int(i.get("Size", 0)) for i in json.loads(raw or "[]"))
        except ValueError:
            images_bytes = 0

    raw_total = quiesced_bytes + sqlite_bytes + pg_bytes + offline_bytes + images_bytes + META_FLOOR_BYTES
    mult = env_num("BACKUP_ESTIMATE_MULTIPLIER", 1.25, float, 1.0)
    return {
        "quiesced_bytes": quiesced_bytes, "sqlite_bytes": sqlite_bytes, "postgres_bytes": pg_bytes,
        "offline_bytes": offline_bytes, "local_images_bytes": images_bytes,
        "metadata_floor_bytes": META_FLOOR_BYTES, "raw_total_bytes": raw_total,
        "multiplier": mult, "estimated_peak_bytes": int(raw_total * mult),
    }


def checked_targets(stage: Path) -> list[tuple[str, Path]]:
    targets: list[tuple[str, Path]] = [("staging", stage)]
    cache = Path(os.environ.get("RESTIC_CACHE_DIR") or "/var/cache/infra-backup")
    probe = cache if cache.exists() else cache.parent
    if probe.exists():
        targets.append(("restic_cache", probe))
    in_container = os.environ.get("BACKUP_CONTAINER", "0") == "1"
    if not in_container:
        tmp = Path(os.environ.get("TMPDIR") or "/tmp")
        if tmp.exists():
            targets.append(("temp", tmp))
        root = Path(os.environ.get("BACKUP_ROOT_CHECK_PATH") or "/")
        if root.exists():
            targets.append(("root", root))
    elif os.environ.get("TMPDIR"):
        tmp = Path(os.environ["TMPDIR"])
        if tmp.exists() and tmp.resolve() != Path("/tmp"):
            targets.append(("temp", tmp))
    return targets


def evaluate_filesystems(
    stage: Path,
    payload_bytes: int,
    check_staging_reserve: bool = True,
) -> tuple[list[dict], list[str]]:
    stg_res = env_num("BACKUP_STAGING_RESERVE_MIB", 4096, int, 0) * MIB
    cache_res = env_num("BACKUP_CACHE_RESERVE_MIB", 1024, int, 0) * MIB
    temp_res = env_num("BACKUP_TEMP_RESERVE_MIB", 1024, int, 0) * MIB
    root_res = env_num("BACKUP_ROOT_RESERVE_MIB", 4096, int, 0) * MIB
    conc_buf = env_num("BACKUP_CONCURRENT_WRITER_BUFFER_MIB", 1024, int, 0) * MIB

    by_dev: dict[int, dict] = {}
    for role, path in checked_targets(stage):
        try:
            st, usage = path.stat(), shutil.disk_usage(path)
        except OSError as exc:
            fail(f"Cannot inspect filesystem for {role} ({path}): {exc}")
        grp = by_dev.setdefault(st.st_dev, {"roles": [], "paths": [], "total_bytes": usage.total,
                                            "used_bytes": usage.used, "free_bytes": usage.free})
        grp["roles"].append(role)
        grp["paths"].append(str(path))

    reports, errors = [], []
    for grp in by_dev.values():
        roles = set(grp["roles"])
        payload = payload_bytes if "staging" in roles else 0
        if not check_staging_reserve and roles == {"staging"}:
            reserve = 0
        else:
            floor = max(
                stg_res if ("staging" in roles and check_staging_reserve) else 0,
                root_res if "root" in roles else 0,
                temp_res if "temp" in roles else 0,
            )
            reserve = floor + (cache_res if "restic_cache" in roles else 0) + conc_buf
        required = payload + reserve
        shortfall = max(0, required - grp["free_bytes"])
        rep = {
            "roles": grp["roles"], "paths": grp["paths"], "total_bytes": grp["total_bytes"],
            "free_bytes": grp["free_bytes"], "payload_bytes": payload, "reserve_bytes": reserve,
            "required_bytes": required, "projected_free_bytes": grp["free_bytes"] - payload, "ok": shortfall == 0,
        }
        reports.append(rep)
        if shortfall > 0:
            errors.append(
                f"Filesystem [{','.join(grp['roles'])}] ({grp['paths'][0]}): available {fmt_gib(grp['free_bytes'])} "
                f"< required {fmt_gib(required)} (payload {fmt_gib(payload)} + reserve {fmt_gib(reserve)}; shortfall {fmt_gib(shortfall)})"
            )
    return reports, errors


def space_snapshot(stage: Path) -> dict:
    mounts = {}
    for role, path in checked_targets(stage):
        try:
            u = shutil.disk_usage(path)
            mounts[role] = {"path": str(path), "total_bytes": u.total, "used_bytes": u.used, "free_bytes": u.free}
        except OSError:
            pass
    return {"recorded_at": utc_now(), "staging_used_bytes": stage_used_bytes(stage), "mounts": mounts}


def metrics_path(stage: Path) -> Path:
    return state_dir_for(stage) / "last-space-metrics.json"


def load_metrics(stage: Path) -> dict:
    p = metrics_path(stage)
    try:
        return json.loads(p.read_text()) if p.is_file() else {"phases": {}}
    except (OSError, ValueError):
        return {"phases": {}}


def save_metrics(stage: Path, data: dict) -> None:
    p = metrics_path(stage)
    p.write_text(json.dumps(data, indent=2) + "\n")
    os.chmod(p, 0o600)


def preflight(stage: Path) -> None:
    verify_mount(stage)
    plan_file = stage / "plan.json"
    if not plan_file.is_file():
        fail(f"Missing plan file: {plan_file}")
    breakdown = estimate_breakdown(json.loads(plan_file.read_text()))
    reports, errors = evaluate_filesystems(stage, int(breakdown["estimated_peak_bytes"]))
    inv = stage / "inventory"
    inv.mkdir(parents=True, exist_ok=True, mode=0o700)
    (inv / "space-preflight.json").write_text(json.dumps({
        "checked_at": utc_now(), "stage": str(stage), "dedicated_mount": is_dedicated_mount(stage),
        "estimate": breakdown, "filesystems": reports, "passed": not errors,
    }, indent=2) + "\n")

    print(
        f"Space preflight: estimated peak {fmt_gib(int(breakdown['estimated_peak_bytes']))} "
        f"(raw {fmt_gib(int(breakdown['raw_total_bytes']))} x {breakdown['multiplier']}; "
        f"quiesced={fmt_gib(int(breakdown['quiesced_bytes']))}, sqlite={fmt_gib(int(breakdown['sqlite_bytes']))}, "
        f"pg={fmt_gib(int(breakdown['postgres_bytes']))}, offline={fmt_gib(int(breakdown['offline_bytes']))}, "
        f"images={fmt_gib(int(breakdown['local_images_bytes']))})",
        flush=True,
    )
    for rep in reports:
        print(f"  FS [{','.join(rep['roles'])}] {rep['paths'][0]}: free={fmt_gib(rep['free_bytes'])}, "
              f"required={fmt_gib(rep['required_bytes'])}, projected_free={fmt_gib(rep['projected_free_bytes'])}", flush=True)
    if errors:
        for err in errors:
            print(f"backup preflight FAILED: {err}", file=sys.stderr, flush=True)
        sys.exit(1)

    save_metrics(stage, {
        "started_at": utc_now(), "stage": str(stage), "dedicated_mount": is_dedicated_mount(stage),
        "estimate": breakdown, "phases": {"before": space_snapshot(stage)}, "peak_staging_bytes": 0,
    })


def measure(stage: Path, phase: str) -> None:
    verify_mount(stage)
    metrics = load_metrics(stage)
    snap = space_snapshot(stage)
    metrics.setdefault("phases", {})[phase] = snap
    metrics["peak_staging_bytes"] = max(int(metrics.get("peak_staging_bytes", 0)), int(snap["staging_used_bytes"]))
    save_metrics(stage, metrics)

    if phase != "after":
        if phase == "peak":
            _, errors = evaluate_filesystems(stage, payload_bytes=0, check_staging_reserve=False)
        else:
            est_peak = int((metrics.get("estimate") or {}).get("estimated_peak_bytes", 0))
            remaining = max(0, est_peak - int(snap["staging_used_bytes"]))
            _, errors = evaluate_filesystems(stage, payload_bytes=remaining, check_staging_reserve=True)
        if errors:
            for err in errors:
                print(f"backup headroom FAILED ({phase}): {err}", file=sys.stderr, flush=True)
            sys.exit(1)
    if phase == "peak" and (stage / "inventory").is_dir():
        (stage / "inventory" / "space-metrics.json").write_text(json.dumps(metrics, indent=2) + "\n")

    stg_free = snap["mounts"].get("staging", {}).get("free_bytes", 0)
    root_free = snap["mounts"].get("root", {}).get("free_bytes")
    root_note = f", root_free={fmt_gib(root_free)}" if root_free is not None else ""
    print(f"Space [{phase}]: staging_used={fmt_gib(snap['staging_used_bytes'])}, staging_free={fmt_gib(stg_free)}{root_note}", flush=True)


def finalize(stage: Path, status: str, exit_code: int) -> None:
    meta_file = stage / ".run-meta.json"
    run_id = "unknown"
    if meta_file.is_file():
        try:
            meta = json.loads(meta_file.read_text())
            run_id = str(meta.get("run_id") or "unknown")
            meta.update({"status": status, "exit_code": exit_code, "finished_at": utc_now()})
            meta_file.write_text(json.dumps(meta, indent=2) + "\n")
        except (OSError, ValueError):
            pass

    if status == "success":
        clean_known_entries(stage, remove_empty_dir=True)
        metrics = load_metrics(stage)
        metrics.update({"status": "success", "finished_at": utc_now()})
        metrics.setdefault("phases", {})["after"] = space_snapshot(stage)
        save_metrics(stage, metrics)
        print(f"Space [after]: peak_staging={fmt_gib(int(metrics.get('peak_staging_bytes', 0)))}, "
              f"staging_used={fmt_gib(metrics['phases']['after']['staging_used_bytes'])}", flush=True)
        return

    if stage.is_dir() and not stage.is_symlink():
        bundle, diag_err = try_archive_diagnostics(stage, status, run_id)
        if os.environ.get("BACKUP_KEEP_FAILED_STAGING", "0") == "1":
            note = f"Saved diagnostics to {bundle}" if bundle else f"Diagnostics failed ({diag_err})"
            print(f"{note}; keeping payload (BACKUP_KEEP_FAILED_STAGING=1)", file=sys.stderr, flush=True)
        else:
            clean_known_entries(stage, remove_empty_dir=True)
            note = f"Saved bounded failure diagnostics to {bundle}" if bundle else f"Diagnostics failed ({diag_err})"
            print(f"{note} and cleaned bulk staging payload", file=sys.stderr, flush=True)
        metrics = load_metrics(stage)
        metrics.update({"status": status, "exit_code": exit_code, "finished_at": utc_now()})
        if bundle is not None:
            metrics["diagnostics_dir"] = str(bundle)
        if diag_err is not None:
            metrics["diagnostics_error"] = diag_err
        metrics.setdefault("phases", {})["after"] = space_snapshot(stage)
        try:
            save_metrics(stage, metrics)
        except OSError as exc:
            print(f"backup staging: warning: failed to update metrics: {exc}", file=sys.stderr, flush=True)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("prepare-stage").add_argument("stage")
    sub.add_parser("preflight").add_argument("stage")
    p_m = sub.add_parser("measure")
    p_m.add_argument("stage")
    p_m.add_argument("phase")
    p_f = sub.add_parser("finalize")
    p_f.add_argument("stage")
    p_f.add_argument("status", choices=["success", "failed", "interrupted"])
    p_f.add_argument("exit_code", type=int)
    args = parser.parse_args()
    stage = Path(args.stage)
    if args.cmd == "prepare-stage":
        prepare_stage(stage)
    elif args.cmd == "preflight":
        preflight(stage)
    elif args.cmd == "measure":
        measure(stage, args.phase)
    else:
        finalize(stage, args.status, args.exit_code)


if __name__ == "__main__":
    main()
