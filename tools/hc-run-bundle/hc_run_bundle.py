#!/usr/bin/env python3
"""hc-run-bundle: Bind hc terminal sessions persistently and pack case bundles.

Bridges:
  - tools/hc-session/hc_session.py (live terminal_id -> agent/session_id lookup)
  - tools/agy-session-extract/agy_extract.py (Antigravity session extraction)
  - tools/pi-session-extract/pi_extract.py (pi session extraction)
  - hc-subagent runtime directories (<repo>/.hc-runs/<task-id>/ or /tmp/hc-runs/<task-id>/)

Zero third-party dependencies (Python 3 standard library only).
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
from typing import Any
import zipfile

REPO_ROOT = Path(__file__).resolve().parents[2]
HC_SESSION_DIR = REPO_ROOT / "tools" / "hc-session"
AGY_EXTRACT_SCRIPT = REPO_ROOT / "tools" / "agy-session-extract" / "agy_extract.py"
PI_EXTRACT_SCRIPT = REPO_ROOT / "tools" / "pi-session-extract" / "pi_extract.py"

PROJECT_RUNS_DIRNAME = ".hc-runs"
TMP_RUNS_ROOT = Path("/tmp") / "hc-runs"
SESSIONS_FILENAME = "sessions.json"
META_FILENAME = "meta.json"
CASE_SCHEMA_VERSION = 1

TASK_ID_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_-]{0,47}$")
SAFE_NAME_RE = re.compile(r"[^A-Za-z0-9._-]+")
PRESETS = ("review", "full", "raw", "showcase")


class BundleError(Exception):
    """Raised on validation or operational errors."""

    def __init__(self, message: str, exit_code: int = 1) -> None:
        super().__init__(message)
        self.message = message
        self.exit_code = exit_code


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def eprint(msg: str) -> None:
    print(msg, file=sys.stderr)


def sanitize_segment(value: str, fallback: str = "item") -> str:
    cleaned = SAFE_NAME_RE.sub("_", value.strip()).strip("._-")
    return cleaned or fallback


def validate_task_id(task_id: str) -> str:
    if not TASK_ID_RE.match(task_id):
        raise BundleError(
            f"Invalid --task '{task_id}': must match {TASK_ID_RE.pattern}",
            exit_code=2,
        )
    return task_id


def redact_home_text(text: str, enabled: bool) -> str:
    if not enabled or not text:
        return text
    home = str(Path.home())
    if home and home != "/":
        text = text.replace(home, "~")
    return text


def detect_git_main_root(workdir: Path) -> Path | None:
    if not workdir.exists():
        return None
    try:
        proc = subprocess.run(
            ["git", "-C", str(workdir), "rev-parse", "--git-common-dir"],
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError:
        return None
    if proc.returncode != 0:
        return None
    raw = proc.stdout.strip()
    if not raw:
        return None
    common = Path(raw)
    if not common.is_absolute():
        common = (workdir / common).resolve()
    else:
        common = common.resolve()
    if common.name == ".git" and common.parent.is_dir():
        return common.parent
    try:
        top = subprocess.run(
            ["git", "-C", str(workdir), "rev-parse", "--show-toplevel"],
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError:
        return None
    if top.returncode == 0 and top.stdout.strip():
        return Path(top.stdout.strip()).resolve()
    return None


def resolve_task_dir(
    task_id: str,
    workdir: str | None = None,
    explicit_run_dir: str | None = None,
) -> Path:
    validate_task_id(task_id)
    override = explicit_run_dir or os.environ.get("HC_SUBAGENT_RUN_DIR")
    if override:
        return Path(override).expanduser().resolve()

    root_override = os.environ.get("HC_SUBAGENT_RUNS_ROOT")
    if root_override:
        return Path(root_override).expanduser().resolve() / task_id

    wd = Path(workdir or ".").expanduser().resolve()
    repo_root = detect_git_main_root(wd)
    if repo_root is not None:
        cand = repo_root / PROJECT_RUNS_DIRNAME / task_id
        if cand.is_dir():
            return cand
        tmp_cand = TMP_RUNS_ROOT / task_id
        if tmp_cand.is_dir():
            return tmp_cand
        return cand
    return TMP_RUNS_ROOT / task_id


def load_json_file(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None


def atomic_write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=".tmp.", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(payload)
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def hc_bin_path() -> str | None:
    return os.environ.get("HC_BIN") or shutil.which("hc")


def query_hc_ls() -> list[dict[str, Any]]:
    hc_bin = hc_bin_path()
    if not hc_bin:
        return []
    try:
        proc = subprocess.run(
            [hc_bin, "ls", "--json"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return []
    if proc.returncode != 0:
        return []
    try:
        data = json.loads(proc.stdout)
    except json.JSONDecodeError:
        return []
    if isinstance(data, list):
        return [item for item in data if isinstance(item, dict)]
    if isinstance(data, dict):
        items = data.get("terminals")
        if isinstance(items, list):
            return [item for item in items if isinstance(item, dict)]
    return []


def query_hc_get(terminal_id: str) -> dict[str, Any] | None:
    hc_bin = hc_bin_path()
    if not hc_bin:
        return None
    try:
        proc = subprocess.run(
            [hc_bin, "get", "--json", "--", terminal_id],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    try:
        data = json.loads(proc.stdout)
    except json.JSONDecodeError:
        return None
    return data if isinstance(data, dict) else None


def terminal_address(info: dict[str, Any]) -> str:
    for key in ("address", "id", "name"):
        val = info.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return ""


def query_hc_session(
    terminal_id: str,
    wait_s: float = 0.0,
    socket_path: str | None = None,
) -> tuple[dict[str, Any] | None, str]:
    """Query active agent session via `hc-session` binary or sibling hc_session.py."""
    bin_path = os.environ.get("HC_SESSION_BIN") or shutil.which("hc-session")
    cmd: list[str]
    if bin_path:
        cmd = [bin_path, "get", terminal_id, "--wait", str(wait_s)]
    else:
        script = HC_SESSION_DIR / "hc_session.py"
        if not script.is_file():
            return None, "hc-session command not found"
        cmd = [sys.executable, str(script), "get", terminal_id, "--wait", str(wait_s)]
    if socket_path:
        cmd.extend(["--socket", socket_path])

    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=max(10.0, wait_s + 10.0),
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return None, str(exc)

    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout).strip()
        return None, err or f"hc-session exited with {proc.returncode}"

    try:
        data = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        return None, f"invalid hc-session JSON: {exc}"
    if not isinstance(data, dict):
        return None, "invalid hc-session output: expected JSON object"
    return data, ""


def load_sessions_store(path: Path) -> list[dict[str, Any]]:
    data = load_json_file(path)
    if isinstance(data, dict):
        items = data.get("sessions")
        if isinstance(items, list):
            return [item for item in items if isinstance(item, dict)]
    if isinstance(data, list):
        return [item for item in data if isinstance(item, dict)]
    return []


def merge_session_entries(
    existing: list[dict[str, Any]],
    new_entries: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], int, int]:
    """Append-only merge deduplicated by (terminal_id, agent, session_id)."""
    index: dict[tuple[str, str, str], int] = {}
    merged: list[dict[str, Any]] = []
    for item in existing:
        key = (
            str(item.get("terminal_id") or ""),
            str(item.get("agent") or ""),
            str(item.get("session_id") or ""),
        )
        index[key] = len(merged)
        merged.append(dict(item))

    added = 0
    updated = 0
    for item in new_entries:
        key = (
            str(item.get("terminal_id") or ""),
            str(item.get("agent") or ""),
            str(item.get("session_id") or ""),
        )
        if key in index:
            cur = merged[index[key]]
            changed = False
            for field in ("role", "parent", "name", "cwd", "pid", "agent_updated_at"):
                new_val = item.get(field)
                if new_val and not cur.get(field):
                    cur[field] = new_val
                    changed = True
            if item.get("last_seen_at") and cur.get("last_seen_at") != item.get("last_seen_at"):
                cur["last_seen_at"] = item["last_seen_at"]
                changed = True
            if changed:
                updated += 1
        else:
            index[key] = len(merged)
            merged.append(dict(item))
            added += 1
    return merged, added, updated


def _valid_parent_id(value: Any) -> str:
    if not isinstance(value, str):
        return ""
    val = value.strip()
    if not val or (val.startswith("<") and val.endswith(">")):
        return ""
    return val


def discover_task_terminals(
    task_id: str | None,
    explicit_terminals: list[str],
    *,
    run_dir: Path | None = None,
    include_parent: bool = True,
) -> list[dict[str, Any]]:
    discovered: list[dict[str, Any]] = []
    seen: set[str] = set()

    if task_id:
        for info in query_hc_ls():
            addr = terminal_address(info)
            if not addr or addr in seen:
                continue
            labels = info.get("labels")
            if not isinstance(labels, dict):
                full_info = query_hc_get(addr)
                if full_info is None:
                    continue
                info = full_info
                labels = info.get("labels")
            if not isinstance(labels, dict):
                continue
            if str(labels.get("hc.task") or "") != task_id:
                continue
            seen.add(addr)
            discovered.append(info)

    if include_parent and task_id:
        parent_candidates: list[str] = []
        if run_dir is not None:
            meta = load_json_file(run_dir / META_FILENAME)
            if isinstance(meta, dict):
                pid = _valid_parent_id(meta.get("parent_id"))
                if pid:
                    parent_candidates.append(pid)
        for info in discovered:
            labels = info.get("labels") if isinstance(info.get("labels"), dict) else {}
            pid = _valid_parent_id(labels.get("hc.parent") or info.get("parent"))
            if pid:
                parent_candidates.append(pid)
        for pid in parent_candidates:
            if pid in seen:
                continue
            seen.add(pid)
            parent_info = query_hc_get(pid)
            if parent_info is None:
                continue
            info = dict(parent_info)
            info["_default_role"] = "parent"
            discovered.append(info)

    for tid in explicit_terminals:
        if tid in seen:
            continue
        seen.add(tid)
        info = query_hc_get(tid) or {"address": tid}
        discovered.append(info)

    return discovered


def build_binding_entry(
    info: dict[str, Any],
    rec: dict[str, Any],
    task_id: str | None,
    now_iso: str,
) -> dict[str, Any]:
    labels = info.get("labels") if isinstance(info.get("labels"), dict) else {}
    tid = str(rec.get("terminal_id") or terminal_address(info))
    default_role = str(info.get("_default_role") or "session")
    return {
        "terminal_id": tid,
        "name": str(info.get("name") or ""),
        "task_id": task_id or str(labels.get("hc.task") or ""),
        "role": str(labels.get("hc.role") or default_role),
        "parent": str(labels.get("hc.parent") or ""),
        "agent": str(rec.get("agent") or ""),
        "session_id": str(rec.get("session_id") or ""),
        "pid": rec.get("pid"),
        "cwd": str(rec.get("cwd") or info.get("cwd") or ""),
        "agent_updated_at": str(rec.get("updated_at") or ""),
        "bound_at": now_iso,
        "last_seen_at": now_iso,
    }


def bind_sessions(
    *,
    task_id: str | None,
    terminals: list[str],
    run_dir: Path | None,
    wait_s: float = 0.0,
    socket_path: str | None = None,
    dry_run: bool = False,
    include_parent: bool = True,
) -> dict[str, Any]:
    targets = discover_task_terminals(
        task_id,
        terminals,
        run_dir=run_dir,
        include_parent=include_parent,
    )
    now_iso = utc_now_iso()
    new_entries: list[dict[str, Any]] = []
    skipped: list[dict[str, str]] = []

    for info in targets:
        tid = terminal_address(info)
        if not tid:
            continue
        rec, err = query_hc_session(tid, wait_s=wait_s, socket_path=socket_path)
        if rec is None:
            skipped.append({"terminal_id": tid, "reason": err})
            continue
        new_entries.append(build_binding_entry(info, rec, task_id, now_iso))

    sessions_path = (run_dir / SESSIONS_FILENAME) if run_dir is not None else None
    existing = load_sessions_store(sessions_path) if (sessions_path and sessions_path.is_file()) else []
    merged, added, updated = merge_session_entries(existing, new_entries)

    if sessions_path is not None and not dry_run and (added > 0 or updated > 0 or not sessions_path.is_file()):
        atomic_write_json(
            sessions_path,
            {
                "task_id": task_id or "",
                "updated_at": now_iso,
                "sessions": merged,
            },
        )

    return {
        "task_id": task_id or "",
        "run_dir": str(run_dir) if run_dir is not None else "",
        "sessions_file": str(sessions_path) if sessions_path is not None else "",
        "matched_terminals": len(targets),
        "added": added,
        "updated": updated,
        "skipped": skipped,
        "sessions": merged,
        "dry_run": dry_run,
    }


# ---------------------------------------------------------------------------
# pi session adapter (delegates to tools/pi-session-extract)
# ---------------------------------------------------------------------------


def _export_via_extract_script(
    script_path: Path,
    dir_flag: str,
    dir_value: str | None,
    binding: dict[str, Any],
    dest_dir: Path,
    *,
    preset: str,
    redact_home: bool,
    missing_status: str,
    missing_hint: str = "",
) -> dict[str, Any]:
    if not script_path.is_file():
        return {
            "status": "error",
            "detail": f"{script_path.name} not found at {script_path}",
        }

    sid = str(binding.get("session_id") or "")
    sub_preset = "review" if preset == "showcase" else preset

    with tempfile.TemporaryDirectory(prefix="hc-bundle-extract-") as tmp:
        tmp_out = Path(tmp) / "bundle"
        cmd = [sys.executable, str(script_path)]
        if dir_value:
            cmd.extend([dir_flag, dir_value])
        cmd.extend(
            [
                "bundle",
                "--id",
                sid,
                "--preset",
                sub_preset,
                "--out",
                str(tmp_out),
            ]
        )
        if redact_home:
            cmd.append("--redact-home")

        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=60,
                check=False,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            return {"status": "error", "detail": str(exc)}

        if proc.returncode != 0:
            err = (proc.stderr or proc.stdout).strip()
            detail = f"{err} {missing_hint}".strip() if err else (missing_hint or f"{script_path.name} exited with {proc.returncode}")
            return {
                "status": missing_status,
                "detail": detail,
            }

        dest_dir.mkdir(parents=True, exist_ok=True)
        exported_files: list[str] = []

        # Flatten single dialogue file to dialogue.md for uniform case layout
        dialogue_dir = tmp_out / "dialogue"
        if dialogue_dir.is_dir():
            md_files = sorted(p for p in dialogue_dir.glob("*.md") if p.name != "index.md")
            if len(md_files) == 1:
                shutil.copy2(md_files[0], dest_dir / "dialogue.md")
                exported_files.append("dialogue.md")
            elif md_files:
                shutil.copytree(dialogue_dir, dest_dir / "dialogue", dirs_exist_ok=True)
                exported_files.append("dialogue/")

        for name in ("full-trace.json", "sessions-index.json"):
            cand = tmp_out / name
            if cand.is_file() and (preset != "showcase" or name != "sessions-index.json"):
                shutil.copy2(cand, dest_dir / name)
                exported_files.append(name)

        raw_src = tmp_out / "raw"
        if raw_src.is_dir() and preset in ("full", "raw"):
            shutil.copytree(raw_src, dest_dir / "raw", dirs_exist_ok=True)
            exported_files.append("raw/")

    return {
        "status": "ok",
        "files": exported_files,
    }


def export_pi_session(
    binding: dict[str, Any],
    dest_dir: Path,
    *,
    preset: str,
    redact_home: bool,
    pi_dir: str | None,
) -> dict[str, Any]:
    return _export_via_extract_script(
        PI_EXTRACT_SCRIPT,
        "--pi-dir",
        pi_dir,
        binding,
        dest_dir,
        preset=preset,
        redact_home=redact_home,
        missing_status="no_session_flag",
        missing_hint="(pi may have been started with --no-session)",
    )


# ---------------------------------------------------------------------------
# Antigravity (agy) session adapter (delegates to tools/agy-session-extract)
# ---------------------------------------------------------------------------


def export_agy_session(
    binding: dict[str, Any],
    dest_dir: Path,
    *,
    preset: str,
    redact_home: bool,
    gemini_dir: str | None,
) -> dict[str, Any]:
    return _export_via_extract_script(
        AGY_EXTRACT_SCRIPT,
        "--gemini-dir",
        gemini_dir,
        binding,
        dest_dir,
        preset=preset,
        redact_home=redact_home,
        missing_status="missing_session",
    )


# ---------------------------------------------------------------------------
# Code diff snapshot
# ---------------------------------------------------------------------------


def collect_git_snapshot(workdir: Path, dest_dir: Path, redact_home: bool) -> dict[str, Any]:
    repo_root = detect_git_main_root(workdir)
    if repo_root is None:
        return {"status": "skipped", "reason": "not a git repository"}

    def _run_git(*git_args: str) -> str:
        try:
            proc = subprocess.run(
                ["git", "-C", str(workdir), *git_args],
                capture_output=True,
                text=True,
                timeout=15,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            return ""
        return proc.stdout if proc.returncode == 0 else ""

    head = _run_git("rev-parse", "--short", "HEAD").strip()
    branch = _run_git("rev-parse", "--abbrev-ref", "HEAD").strip()
    status_out = redact_home_text(_run_git("status", "--short"), redact_home)
    diff_out = redact_home_text(_run_git("diff", "HEAD"), redact_home)

    dest_dir.mkdir(parents=True, exist_ok=True)
    (dest_dir / "git-status.txt").write_text(status_out, encoding="utf-8")
    (dest_dir / "changes.patch").write_text(diff_out, encoding="utf-8")
    return {
        "status": "ok",
        "branch": branch,
        "head": head,
        "dirty": bool(status_out.strip()),
        "files": ["git-status.txt", "changes.patch"],
    }


# ---------------------------------------------------------------------------
# Artifacts copy and bundle packing
# ---------------------------------------------------------------------------


def copy_run_artifacts(run_dir: Path, dest_dir: Path, redact_home: bool) -> list[str]:
    if not run_dir.is_dir():
        return []
    dest_dir.mkdir(parents=True, exist_ok=True)
    copied: list[str] = []
    for entry in sorted(run_dir.iterdir()):
        if not entry.is_file():
            continue
        if entry.name.startswith(".tmp."):
            continue
        target = dest_dir / entry.name
        if redact_home and entry.suffix in (".md", ".json", ".txt", ".log"):
            try:
                content = entry.read_text(encoding="utf-8", errors="replace")
                target.write_text(redact_home_text(content, True), encoding="utf-8")
            except OSError:
                shutil.copy2(entry, target)
        else:
            shutil.copy2(entry, target)
        copied.append(entry.name)
    return copied


def write_zip_from_dir(src_dir: Path, zip_path: Path) -> None:
    """Write src_dir to a sibling temporary zip and atomically replace zip_path."""
    zip_path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{zip_path.name}.tmp.",
        suffix=".zip",
        dir=zip_path.parent,
    )
    os.close(fd)
    tmp_path = Path(tmp_name)
    try:
        with zipfile.ZipFile(tmp_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            for path in sorted(src_dir.rglob("*")):
                if path.is_file():
                    arcname = path.relative_to(src_dir).as_posix()
                    zf.write(path, arcname=arcname)
        os.replace(tmp_path, zip_path)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise


def write_dir_from_dir(src_dir: Path, out_dir: Path) -> None:
    """Stage src_dir into a sibling temp dir and atomically swap into out_dir."""
    if out_dir.is_symlink() or (out_dir.exists() and not out_dir.is_dir()):
        raise BundleError(f"Output path exists and is not a directory: {out_dir}")
    out_dir.parent.mkdir(parents=True, exist_ok=True)
    tmp_dir = Path(tempfile.mkdtemp(prefix=f".{out_dir.name}.tmp.", dir=out_dir.parent))
    backup_dir = out_dir.parent / f".{out_dir.name}.bak.{os.getpid()}.{id(tmp_dir)}"
    moved_to_backup = False
    try:
        shutil.copytree(src_dir, tmp_dir, dirs_exist_ok=True)
        if out_dir.exists():
            os.replace(out_dir, backup_dir)
            moved_to_backup = True
        os.replace(tmp_dir, out_dir)
    except BaseException:
        if moved_to_backup and backup_dir.exists() and not out_dir.exists():
            try:
                os.replace(backup_dir, out_dir)
            except OSError:
                pass
        shutil.rmtree(tmp_dir, ignore_errors=True)
        raise
    if moved_to_backup and backup_dir.exists():
        shutil.rmtree(backup_dir, ignore_errors=True)


def build_session_dirname(binding: dict[str, Any]) -> str:
    role = sanitize_segment(str(binding.get("role") or "session"), "session")
    tid = sanitize_segment(str(binding.get("terminal_id") or "term"), "term")
    sid = sanitize_segment(str(binding.get("session_id") or "")[:8], "nosid")
    return f"{role}__{tid}__{sid}"


def cmd_bind(args: argparse.Namespace) -> int:
    if not args.task and not args.terminal:
        raise BundleError("Must specify --task or at least one --terminal", exit_code=2)

    run_dir: Path | None = None
    if args.task:
        run_dir = resolve_task_dir(args.task, workdir=args.cwd, explicit_run_dir=args.run_dir)
    elif args.run_dir:
        run_dir = Path(args.run_dir).expanduser().resolve()

    summary = bind_sessions(
        task_id=args.task,
        terminals=args.terminal or [],
        run_dir=run_dir,
        wait_s=args.wait,
        socket_path=args.socket,
        dry_run=args.dry_run,
        include_parent=not args.no_parent,
    )

    if args.json:
        print(json.dumps(summary, ensure_ascii=False, indent=2))
    else:
        prefix = "DRY RUN: " if args.dry_run else ""
        suffix = " (read-only hc/hc-session probe, no files written)" if args.dry_run else ""
        print(
            f"{prefix}bind task={summary['task_id'] or '(none)'} "
            f"matched={summary['matched_terminals']} "
            f"added={summary['added']} updated={summary['updated']} "
            f"skipped={len(summary['skipped'])}{suffix}"
        )
        if summary["sessions_file"]:
            print(f"sessions_file: {summary['sessions_file']}")
        for item in summary["skipped"]:
            eprint(f"  skipped {item['terminal_id']}: {item['reason']}")
    return 0


def cmd_inspect(args: argparse.Namespace) -> int:
    run_dir = resolve_task_dir(args.task, workdir=args.cwd, explicit_run_dir=args.run_dir)
    sessions_path = run_dir / SESSIONS_FILENAME
    meta_path = run_dir / META_FILENAME
    sessions = load_sessions_store(sessions_path) if sessions_path.is_file() else []
    artifacts = sorted(p.name for p in run_dir.iterdir() if p.is_file()) if run_dir.is_dir() else []

    payload = {
        "task_id": args.task,
        "run_dir": str(run_dir),
        "exists": run_dir.is_dir(),
        "has_meta": meta_path.is_file(),
        "artifacts": artifacts,
        "sessions": sessions,
    }
    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print(f"task: {args.task}")
        print(f"run_dir: {run_dir} ({'exists' if run_dir.is_dir() else 'missing'})")
        print(f"artifacts: {', '.join(artifacts) if artifacts else '(none)'}")
        print(f"sessions: {len(sessions)}")
        for s in sessions:
            print(
                f"  - role={s.get('role')} tid={s.get('terminal_id')} "
                f"agent={s.get('agent')} session_id={s.get('session_id')}"
            )
    return 0


def cmd_pack(args: argparse.Namespace) -> int:
    if not args.task and not args.terminal:
        raise BundleError("Must specify --task or at least one --terminal", exit_code=2)

    preset: str = args.preset
    redact_home = bool(args.redact_home or preset == "showcase")
    with_diff = bool(args.with_diff or preset == "showcase")

    run_dir: Path | None = None
    if args.task:
        run_dir = resolve_task_dir(args.task, workdir=args.cwd, explicit_run_dir=args.run_dir)
    elif args.run_dir:
        run_dir = Path(args.run_dir).expanduser().resolve()

    if not args.no_live_bind:
        bind_summary = bind_sessions(
            task_id=args.task,
            terminals=args.terminal or [],
            run_dir=run_dir,
            wait_s=args.wait,
            socket_path=args.socket,
            dry_run=args.dry_run,
            include_parent=not args.no_parent,
        )
        sessions = bind_summary["sessions"]
    else:
        sessions_path = (run_dir / SESSIONS_FILENAME) if run_dir is not None else None
        sessions = load_sessions_store(sessions_path) if (sessions_path and sessions_path.is_file()) else []

    case_name = sanitize_segment(
        args.case_name or args.task or (args.terminal[0] if args.terminal else "hc-case"),
        "hc-case",
    )
    out_path = Path(args.out).expanduser().resolve() if args.out else Path.cwd() / f"{case_name}.zip"
    is_zip = out_path.suffix.lower() == ".zip"

    if args.dry_run:
        plan = {
            "dry_run": True,
            "live_probe": not args.no_live_bind,
            "case_name": case_name,
            "task_id": args.task or "",
            "preset": preset,
            "redact_home": redact_home,
            "with_diff": with_diff,
            "run_dir": str(run_dir) if run_dir is not None else "",
            "out": str(out_path),
            "format": "zip" if is_zip else "dir",
            "sessions": [
                {
                    "dir": build_session_dirname(s),
                    "role": s.get("role"),
                    "terminal_id": s.get("terminal_id"),
                    "agent": s.get("agent"),
                    "session_id": s.get("session_id"),
                }
                for s in sessions
            ],
        }
        if args.json:
            print(json.dumps(plan, ensure_ascii=False, indent=2))
        else:
            probe_note = "read-only hc/hc-session probe" if not args.no_live_bind else "no live probe (--no-live-bind)"
            print(f"DRY RUN: {case_name} -> {out_path} (preset={preset}, sessions={len(sessions)}, {probe_note}, no files written)")
            for item in plan["sessions"]:
                print(
                    f"  - sessions/{item['dir']} "
                    f"({item['agent']}:{item['session_id']})"
                )
        return 0

    with tempfile.TemporaryDirectory(prefix="hc-run-bundle-") as stage_tmp:
        stage_root = Path(stage_tmp) / case_name
        stage_root.mkdir(parents=True, exist_ok=True)

        artifacts_copied: list[str] = []
        if run_dir is not None and run_dir.is_dir():
            artifacts_copied = copy_run_artifacts(run_dir, stage_root / "artifacts", redact_home=redact_home)

        session_reports: list[dict[str, Any]] = []
        used_names: set[str] = set()
        for binding in sessions:
            base_name = build_session_dirname(binding)
            name = base_name
            idx = 2
            while name in used_names:
                name = f"{base_name}-{idx}"
                idx += 1
            used_names.add(name)

            dest = stage_root / "sessions" / name
            agent = str(binding.get("agent") or "")
            if agent == "agy":
                export_info = export_agy_session(
                    binding,
                    dest,
                    preset=preset,
                    redact_home=redact_home,
                    gemini_dir=args.gemini_dir,
                )
            elif agent == "pi":
                export_info = export_pi_session(
                    binding,
                    dest,
                    preset=preset,
                    redact_home=redact_home,
                    pi_dir=args.pi_dir,
                )
            else:
                export_info = {
                    "status": "unsupported_agent",
                    "detail": f"agent '{agent}' is not yet supported by hc-run-bundle",
                }

            session_reports.append(
                {
                    "dir": f"sessions/{name}",
                    "role": binding.get("role"),
                    "terminal_id": binding.get("terminal_id"),
                    "parent": binding.get("parent"),
                    "agent": agent,
                    "session_id": binding.get("session_id"),
                    "cwd": redact_home_text(str(binding.get("cwd") or ""), redact_home),
                    **export_info,
                }
            )

        code_info: dict[str, Any] = {"status": "skipped", "reason": "disabled"}
        if with_diff:
            diff_cwd = Path(args.cwd or ".").expanduser().resolve()
            if run_dir is not None and (run_dir / META_FILENAME).is_file():
                meta = load_json_file(run_dir / META_FILENAME)
                if isinstance(meta, dict):
                    wd = meta.get("workdir") or meta.get("repo_root")
                    if isinstance(wd, str) and Path(wd).is_dir():
                        diff_cwd = Path(wd)
            code_info = collect_git_snapshot(diff_cwd, stage_root / "code", redact_home=redact_home)

        case_manifest = {
            "schema_version": CASE_SCHEMA_VERSION,
            "case_name": case_name,
            "task_id": args.task or "",
            "created_at": utc_now_iso(),
            "preset": preset,
            "redacted": redact_home,
            "artifacts": artifacts_copied,
            "sessions": session_reports,
            "code": code_info,
        }
        atomic_write_json(stage_root / "case.json", case_manifest)

        if is_zip:
            write_zip_from_dir(stage_root, out_path)
        else:
            write_dir_from_dir(stage_root, out_path)

    ok_count = sum(1 for r in session_reports if r.get("status") == "ok")
    result = {
        "case_name": case_name,
        "out": str(out_path),
        "format": "zip" if is_zip else "dir",
        "preset": preset,
        "artifacts_count": len(artifacts_copied),
        "sessions_total": len(session_reports),
        "sessions_ok": ok_count,
        "sessions": session_reports,
        "code": code_info,
    }
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print(
            f"packed {out_path} (preset={preset}, artifacts={len(artifacts_copied)}, "
            f"sessions={ok_count}/{len(session_reports)})"
        )
        for r in session_reports:
            if r.get("status") != "ok":
                eprint(f"  warning {r['dir']}: {r['status']} - {r.get('detail', '')}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="hc-run-bundle",
        description="Persist hc terminal->session bindings and pack multi-agent case bundles.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    # bind
    p_bind = sub.add_parser("bind", help="Bind live hc terminals to session IDs in sessions.json")
    p_bind.add_argument("--task", help="hc.task ID")
    p_bind.add_argument("--terminal", action="append", help="Explicit terminal ID (repeatable)")
    p_bind.add_argument("--cwd", default=".", help="Working directory used to locate .hc-runs/<task>")
    p_bind.add_argument("--run-dir", help="Explicit runtime directory override")
    p_bind.add_argument("--wait", type=float, default=0.0, help="Seconds to wait per terminal")
    p_bind.add_argument("--socket", help="Override hc socket path")
    p_bind.add_argument(
        "--no-parent",
        action="store_true",
        help="Do not automatically include parent terminal from meta.json or hc.parent",
    )
    p_bind.add_argument(
        "--dry-run",
        action="store_true",
        help="Preview bind plan without writing sessions.json (still runs read-only hc/hc-session probes)",
    )
    p_bind.add_argument("--json", action="store_true", help="Output JSON")
    p_bind.set_defaults(func=cmd_bind)

    # inspect
    p_insp = sub.add_parser("inspect", help="Inspect bound sessions and artifacts for a task")
    p_insp.add_argument("--task", required=True, help="hc.task ID")
    p_insp.add_argument("--cwd", default=".", help="Working directory used to locate .hc-runs/<task>")
    p_insp.add_argument("--run-dir", help="Explicit runtime directory override")
    p_insp.add_argument("--json", action="store_true", help="Output JSON")
    p_insp.set_defaults(func=cmd_inspect)

    # pack
    p_pack = sub.add_parser("pack", help="Pack an hc run case bundle (dir or .zip)")
    p_pack.add_argument("--task", help="hc.task ID")
    p_pack.add_argument("--terminal", action="append", help="Explicit terminal ID (repeatable)")
    p_pack.add_argument("--case-name", help="Override case name inside bundle/manifest")
    p_pack.add_argument("--cwd", default=".", help="Working directory used to locate .hc-runs/<task>")
    p_pack.add_argument("--run-dir", help="Explicit runtime directory override")
    p_pack.add_argument("--out", help="Output directory or .zip path (default: ./<case>.zip)")
    p_pack.add_argument("--preset", choices=PRESETS, default="full", help="Bundle preset")
    p_pack.add_argument("--redact-home", action="store_true", help="Replace home dir prefix with ~")
    p_pack.add_argument("--with-diff", action="store_true", help="Include git status & diff HEAD")
    p_pack.add_argument("--no-live-bind", action="store_true", help="Skip live hc-session lookup")
    p_pack.add_argument(
        "--no-parent",
        action="store_true",
        help="Do not automatically include parent terminal from meta.json or hc.parent",
    )
    p_pack.add_argument("--wait", type=float, default=0.0, help="Seconds to wait per live terminal")
    p_pack.add_argument("--socket", help="Override hc socket path")
    p_pack.add_argument("--gemini-dir", help="Override ~/.gemini root for agy_extract")
    p_pack.add_argument("--pi-dir", help="Override ~/.pi/agent root for pi sessions")
    p_pack.add_argument(
        "--dry-run",
        action="store_true",
        help="Preview bundle plan without writing output (still runs read-only hc/hc-session probes unless --no-live-bind is set)",
    )
    p_pack.add_argument("--json", action="store_true", help="Output JSON")
    p_pack.set_defaults(func=cmd_pack)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except BundleError as exc:
        eprint(f"hc-run-bundle: {exc.message}")
        return exc.exit_code


if __name__ == "__main__":
    raise SystemExit(main())
