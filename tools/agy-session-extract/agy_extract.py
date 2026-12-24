#!/usr/bin/env python3
"""Antigravity 会话提取工具。

从本机 ~/.gemini/{antigravity-cli,antigravity,antigravity-ide} 的
conversation_summaries.db、annotations/*.pbtxt 与 brain/*/.system_generated/logs/
只读检索并提取会话，支持按标题前缀定位、多粒度视图（prompts/dialogue/full）
与 Markdown / JSON / JSONL 导出，便于 Prompt 复盘与经验沉淀。
"""

from __future__ import annotations

import argparse
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import sys
import tempfile
from typing import Any
from urllib.parse import unquote, urlparse
import zipfile

DEFAULT_SOURCES = ("antigravity-cli", "antigravity", "antigravity-ide")
SOURCE_ALIASES = {
    "all": DEFAULT_SOURCES,
    "cli": ("antigravity-cli",),
    "app": ("antigravity",),
    "ide": ("antigravity-ide",),
}

USER_REQUEST_RE = re.compile(r"<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>", re.DOTALL)
METADATA_RE = re.compile(r"<ADDITIONAL_METADATA>\s*(.*?)\s*</ADDITIONAL_METADATA>", re.DOTALL)
SETTINGS_CHANGE_RE = re.compile(
    r"<USER_SETTINGS_CHANGE>\s*(.*?)\s*</USER_SETTINGS_CHANGE>", re.DOTALL
)
LOCAL_TIME_RE = re.compile(r"The current local time is:\s*([^\n<]+)")
PBTXT_TITLE_RE = re.compile(r'\btitle\s*:\s*"((?:\\.|[^"\\])*)"')

TOOL_RESULT_TYPES = {
    "GENERIC",
    "VIEW_FILE",
    "RUN_COMMAND",
    "CODE_ACTION",
    "LIST_DIRECTORY",
    "GREP_SEARCH",
    "SEARCH_WEB",
    "GENERATE_IMAGE",
    "ASK_QUESTION",
}


@dataclass
class SessionMeta:
    conversation_id: str
    annotation_title: str = ""
    db_title: str = ""
    preview: str = ""
    step_count: int = 0
    last_modified_time: datetime | None = None
    last_user_input_time: datetime | None = None
    workspace_uris: list[str] = field(default_factory=list)
    status: str = ""
    source: str = ""
    project_id: str = ""
    agent_name: str = ""
    parent_conversation_id: str = ""
    nesting_depth: int = 0
    app_data_dir: str = ""
    group_id: str = ""
    db_sources: list[str] = field(default_factory=list)
    transcript_full_path: Path | None = None
    transcript_compact_path: Path | None = None
    fts_db_path: Path | None = None

    @property
    def raw_title(self) -> str:
        """annotations/*.pbtxt 为用户手动命名的真源，优先级高于 DB 自动摘要标题。"""
        if self.annotation_title.strip():
            return self.annotation_title
        return self.db_title

    @property
    def clean_title(self) -> str:
        return self.raw_title.strip()

    @property
    def is_manual_named(self) -> bool:
        return bool(self.annotation_title.strip())

    @property
    def is_named(self) -> bool:
        return bool(self.clean_title)

    @property
    def display_title(self) -> str:
        if self.clean_title:
            return self.clean_title
        if self.preview.strip():
            return self.preview.strip().splitlines()[0][:80]
        return f"(untitled:{self.conversation_id[:8]})"

    @property
    def has_transcript(self) -> bool:
        return self.transcript_full_path is not None or self.transcript_compact_path is not None

    @property
    def transcript_kind(self) -> str:
        if self.transcript_full_path is not None:
            return "full"
        if self.transcript_compact_path is not None:
            return "compact"
        if self.fts_db_path is not None:
            return "fts"
        return "none"

    @property
    def workspaces(self) -> list[str]:
        return [_uri_to_path(u) for u in self.workspace_uris]


def _uri_to_path(uri: str) -> str:
    if uri.startswith("file://"):
        parsed = urlparse(uri)
        return unquote(parsed.path)
    return uri


def _parse_iso_datetime(value: str | None) -> datetime | None:
    if not value:
        return None
    text = value.strip()
    if not text or text.startswith("0001-01-01"):
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    # Python fromisoformat handles up to 6 fractional digits; trim nanoseconds if present
    text = re.sub(r"(\.\d{6})\d+", r"\1", text)
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def _format_local_dt(dt: datetime | None, fmt: str = "%Y-%m-%d %H:%M:%S") -> str:
    if dt is None:
        return "-"
    return dt.astimezone().strftime(fmt)


def _format_duration(seconds: float | None) -> str:
    if seconds is None or seconds < 0:
        return "-"
    total = int(round(seconds))
    if total < 60:
        return f"{total}s"
    mins, secs = divmod(total, 60)
    if mins < 60:
        return f"{mins}m{secs:02d}s"
    hours, mins = divmod(mins, 60)
    if hours < 24:
        return f"{hours}h{mins:02d}m"
    days, hours = divmod(hours, 24)
    return f"{days}d{hours}h"


def _decode_pbtxt_string(raw: str) -> str:
    """解码 protobuf text 字符串字面量（支持八进制 UTF-8 字节与常见转义）。"""
    out = bytearray()
    i = 0
    n = len(raw)
    simple_escapes = {
        "a": b"\a",
        "b": b"\b",
        "f": b"\f",
        "n": b"\n",
        "r": b"\r",
        "t": b"\t",
        "v": b"\v",
        "\\": b"\\",
        '"': b'"',
        "'": b"'",
    }
    while i < n:
        ch = raw[i]
        if ch != "\\":
            out.extend(ch.encode("utf-8"))
            i += 1
            continue
        if i + 1 >= n:
            out.extend(b"\\")
            break
        nxt = raw[i + 1]
        if nxt in simple_escapes:
            out.extend(simple_escapes[nxt])
            i += 2
        elif nxt in "01234567":
            j = i + 1
            while j < n and j < i + 4 and raw[j] in "01234567":
                j += 1
            out.append(int(raw[i + 1 : j], 8) & 0xFF)
            i = j
        elif nxt == "x" and i + 3 < n:
            hex_part = raw[i + 2 : i + 4]
            try:
                out.append(int(hex_part, 16))
                i += 4
            except ValueError:
                out.extend(raw[i : i + 2].encode("utf-8"))
                i += 2
        elif nxt == "u" and i + 5 < n:
            hex_part = raw[i + 2 : i + 6]
            try:
                out.extend(chr(int(hex_part, 16)).encode("utf-8"))
                i += 6
            except ValueError:
                out.extend(raw[i : i + 2].encode("utf-8"))
                i += 2
        else:
            out.extend(nxt.encode("utf-8"))
            i += 2
    return out.decode("utf-8", errors="replace")


def _open_sqlite_ro(db_path: Path) -> sqlite3.Connection:
    # sqlite3.connect 是惰性的：WAL 库在只读打开失败时不会在 connect 抛错，
    # 而是拖到第一次查询才报 "unable to open database file"。
    # 因此这里用一次探针查询把错误提前，确认可用后才返回。
    try:
        con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=3.0)
        con.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchall()
        return con
    except sqlite3.OperationalError:
        return sqlite3.connect(
            f"file:{db_path}?mode=ro&immutable=1", uri=True, timeout=3.0
        )


def _parse_workspace_uris(raw: str | None) -> list[str]:
    if not raw:
        return []
    text = raw.strip()
    if not text:
        return []
    try:
        parsed = json.loads(text)
        if isinstance(parsed, list):
            return [str(x) for x in parsed if x]
    except json.JSONDecodeError:
        pass
    return [text]


def _resolve_transcript_paths(
    gemini_dir: Path,
    cid: str,
    preferred_dir: str,
    roots: tuple[str, ...],
) -> tuple[Path | None, Path | None]:
    search_order: list[str] = []
    if preferred_dir:
        search_order.append(preferred_dir)
    for r in roots:
        if r not in search_order:
            search_order.append(r)
    for r in DEFAULT_SOURCES:
        if r not in search_order:
            search_order.append(r)

    full_path: Path | None = None
    compact_path: Path | None = None
    for r in search_order:
        logs_dir = gemini_dir / r / "brain" / cid / ".system_generated" / "logs"
        cand_full = logs_dir / "transcript_full.jsonl"
        cand_compact = logs_dir / "transcript.jsonl"
        if full_path is None and cand_full.is_file():
            full_path = cand_full
        if compact_path is None and cand_compact.is_file():
            compact_path = cand_compact
        if full_path is not None and compact_path is not None:
            break
    return full_path, compact_path


def load_sessions(gemini_dir: Path, source: str = "all") -> dict[str, SessionMeta]:
    """从各 Antigravity 数据目录加载并合并会话元数据。"""
    roots = SOURCE_ALIASES[source]
    sessions: dict[str, SessionMeta] = {}

    for root_name in roots:
        root_dir = gemini_dir / root_name
        if not root_dir.is_dir():
            continue

        db_path = root_dir / "conversation_summaries.db"
        if db_path.is_file():
            con = _open_sqlite_ro(db_path)
            try:
                cur = con.cursor()
                tables = {
                    row[0]
                    for row in cur.execute(
                        "SELECT name FROM sqlite_master WHERE type IN ('table', 'view')"
                    ).fetchall()
                }
                if "conversation_summaries" in tables:
                    cols_info = cur.execute("PRAGMA table_info(conversation_summaries)").fetchall()
                    existing_cols = {c[1] for c in cols_info}
                    wanted = [
                        "conversation_id",
                        "title",
                        "preview",
                        "step_count",
                        "last_modified_time",
                        "workspace_uris",
                        "status",
                        "source",
                        "project_id",
                        "agent_name",
                        "parent_conversation_id",
                        "nesting_depth",
                        "last_user_input_time",
                        "app_data_dir",
                        "group_id",
                    ]
                    select_cols = [c for c in wanted if c in existing_cols]
                    rows = cur.execute(
                        f"SELECT {', '.join(select_cols)} FROM conversation_summaries"
                    ).fetchall()
                    for row in rows:
                        rec = dict(zip(select_cols, row))
                        cid = str(rec.get("conversation_id") or "").strip()
                        if not cid:
                            continue
                        meta = sessions.get(cid)
                        if meta is None:
                            meta = SessionMeta(conversation_id=cid)
                            sessions[cid] = meta
                        if root_name not in meta.db_sources:
                            meta.db_sources.append(root_name)

                        title = str(rec.get("title") or "")
                        if title.strip() and not meta.db_title.strip():
                            meta.db_title = title

                        preview = str(rec.get("preview") or "")
                        if preview.strip() and not meta.preview.strip():
                            meta.preview = preview

                        step_count = int(rec.get("step_count") or 0)
                        if step_count > meta.step_count:
                            meta.step_count = step_count

                        lmt = _parse_iso_datetime(rec.get("last_modified_time"))
                        if lmt and (meta.last_modified_time is None or lmt > meta.last_modified_time):
                            meta.last_modified_time = lmt

                        luit = _parse_iso_datetime(rec.get("last_user_input_time"))
                        if luit and (
                            meta.last_user_input_time is None or luit > meta.last_user_input_time
                        ):
                            meta.last_user_input_time = luit

                        uris = _parse_workspace_uris(rec.get("workspace_uris"))
                        if uris and not meta.workspace_uris:
                            meta.workspace_uris = uris

                        for attr in (
                            "status",
                            "source",
                            "project_id",
                            "agent_name",
                            "parent_conversation_id",
                            "group_id",
                        ):
                            val = str(rec.get(attr) or "")
                            if val and not getattr(meta, attr):
                                setattr(meta, attr, val)

                        nd = int(rec.get("nesting_depth") or 0)
                        if nd > meta.nesting_depth:
                            meta.nesting_depth = nd

                        app_dir = str(rec.get("app_data_dir") or "")
                        if app_dir and not meta.app_data_dir:
                            meta.app_data_dir = app_dir

                if "conversations_fts" in tables:
                    fts_ids = cur.execute(
                        "SELECT DISTINCT conversation_id FROM conversations_fts WHERE chunk_index >= 0"
                    ).fetchall()
                    for (cid,) in fts_ids:
                        if cid in sessions and sessions[cid].fts_db_path is None:
                            sessions[cid].fts_db_path = db_path
            finally:
                con.close()

        # 补充扫描 annotations/*.pbtxt 的标题
        ann_dir = root_dir / "annotations"
        if ann_dir.is_dir():
            for entry in ann_dir.iterdir():
                if not entry.is_file() or entry.suffix != ".pbtxt":
                    continue
                cid = entry.stem
                try:
                    txt = entry.read_text(encoding="utf-8", errors="replace")
                except OSError:
                    continue
                m = PBTXT_TITLE_RE.search(txt)
                if not m:
                    continue
                decoded = _decode_pbtxt_string(m.group(1))
                if not decoded.strip():
                    continue
                meta = sessions.get(cid)
                if meta is None:
                    meta = SessionMeta(conversation_id=cid, app_data_dir=root_name)
                    sessions[cid] = meta
                if not meta.annotation_title.strip():
                    meta.annotation_title = decoded

        # 补充扫描 brain 目录，避免孤立会话漏掉
        brain_dir = root_dir / "brain"
        if brain_dir.is_dir():
            for entry in brain_dir.iterdir():
                if not entry.is_dir():
                    continue
                logs_dir = entry / ".system_generated" / "logs"
                if not logs_dir.is_dir():
                    continue
                if not ((logs_dir / "transcript_full.jsonl").is_file() or (logs_dir / "transcript.jsonl").is_file()):
                    continue
                cid = entry.name
                meta = sessions.get(cid)
                if meta is None:
                    meta = SessionMeta(conversation_id=cid, app_data_dir=root_name)
                    sessions[cid] = meta
                if meta.last_modified_time is None:
                    tr_file = logs_dir / "transcript_full.jsonl"
                    if not tr_file.is_file():
                        tr_file = logs_dir / "transcript.jsonl"
                    try:
                        mtime = tr_file.stat().st_mtime
                        meta.last_modified_time = datetime.fromtimestamp(mtime, tz=timezone.utc)
                    except OSError:
                        pass

    for meta in sessions.values():
        full_p, compact_p = _resolve_transcript_paths(
            gemini_dir, meta.conversation_id, meta.app_data_dir, roots
        )
        meta.transcript_full_path = full_p
        meta.transcript_compact_path = compact_p

    return sessions


RELATIVE_DURATION_RE = re.compile(r"^(\d+)\s*(m|min|mins|h|hr|hrs|d|day|days)$", re.IGNORECASE)


def _parse_relative_duration(spec: str) -> timedelta:
    m = RELATIVE_DURATION_RE.match(spec.strip())
    if not m:
        raise ValueError(f"无效的相对时间窗口: {spec!r}（示例：30m、2h、1d）")
    val = int(m.group(1))
    if val <= 0:
        raise ValueError(f"相对时间窗口必须为正整数: {spec!r}（示例：30m、2h、1d）")
    unit = m.group(2).lower()
    if unit.startswith("m"):
        return timedelta(minutes=val)
    if unit.startswith("h"):
        return timedelta(hours=val)
    return timedelta(days=val)


def _parse_date_bound(date_str: str, is_end: bool) -> datetime:
    """解析时间边界：支持 YYYY-MM-DD、YYYY-MM-DD HH:MM[:SS]（本地时间）与 ISO-8601 带时区时间戳。"""
    raw = date_str.strip()
    local_tz = datetime.now().astimezone().tzinfo

    for fmt, has_sec, date_only in (
        ("%Y-%m-%d", False, True),
        ("%Y-%m-%d %H:%M", False, False),
        ("%Y-%m-%dT%H:%M", False, False),
        ("%Y-%m-%d %H:%M:%S", True, False),
        ("%Y-%m-%dT%H:%M:%S", True, False),
    ):
        try:
            dt = datetime.strptime(raw, fmt)
            if date_only:
                dt = dt.replace(
                    hour=23 if is_end else 0,
                    minute=59 if is_end else 0,
                    second=59 if is_end else 0,
                    microsecond=999999 if is_end else 0,
                    tzinfo=local_tz,
                )
            elif not has_sec:
                dt = dt.replace(
                    second=59 if is_end else 0,
                    microsecond=999999 if is_end else 0,
                    tzinfo=local_tz,
                )
            else:
                dt = dt.replace(microsecond=999999 if is_end else 0, tzinfo=local_tz)
            return dt.astimezone(timezone.utc)
        except ValueError:
            continue

    iso_dt = _parse_iso_datetime(raw)
    if iso_dt is not None:
        return iso_dt.astimezone(timezone.utc)
    raise ValueError(f"无法解析时间参数: {date_str!r}（支持 YYYY-MM-DD、YYYY-MM-DD HH:MM 或 ISO-8601）")


def _normalize_dir_path(path_str: str) -> str:
    return str(Path(path_str).expanduser().resolve()).rstrip(os.sep) or os.sep


def _workspace_matches_dir(workspace_path: str, target_dir: str, case_sensitive: bool) -> bool:
    ws = workspace_path.rstrip(os.sep) or os.sep
    tgt = target_dir.rstrip(os.sep) or os.sep
    if not case_sensitive:
        ws, tgt = ws.lower(), tgt.lower()
    if ws == tgt:
        return True
    prefix = tgt if tgt == os.sep else tgt + os.sep
    return ws.startswith(prefix)


def filter_sessions(
    sessions: dict[str, SessionMeta],
    *,
    prefixes: list[str] | None = None,
    contains: list[str] | None = None,
    regex: str | None = None,
    ids: list[str] | None = None,
    workspace: str | None = None,
    project: str | None = None,
    directory: str | None = None,
    since: str | None = None,
    until: str | None = None,
    last: str | None = None,
    now: datetime | None = None,
    named_only: bool = False,
    manual_only: bool = False,
    with_transcript_only: bool = False,
    case_sensitive: bool = False,
    strict_whitespace: bool = False,
    sort_by: str = "time",
    ascending: bool = False,
) -> list[SessionMeta]:
    """按多条件过滤并排序会话。"""
    since_dt = _parse_date_bound(since, is_end=False) if since else None
    until_dt = _parse_date_bound(until, is_end=True) if until else None
    if last:
        ref_now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
        last_dt = ref_now - _parse_relative_duration(last)
        since_dt = max(since_dt, last_dt) if since_dt is not None else last_dt

    dir_norm = _normalize_dir_path(directory) if directory else None
    regex_flags = 0 if case_sensitive else re.IGNORECASE
    compiled_re = re.compile(regex, regex_flags) if regex else None

    result: list[SessionMeta] = []
    for meta in sessions.values():
        if named_only and not meta.is_named:
            continue
        if manual_only and not meta.is_manual_named:
            continue
        if with_transcript_only and meta.transcript_kind == "none":
            continue

        title_target = meta.raw_title if strict_whitespace else meta.clean_title

        if ids:
            cid_low = meta.conversation_id.lower()
            if not any(cid_low.startswith(i.strip().lower()) for i in ids):
                continue

        if prefixes:
            t_cmp = title_target if case_sensitive else title_target.lower()
            matched = False
            for p in prefixes:
                p_norm = p if strict_whitespace else p.strip()
                p_cmp = p_norm if case_sensitive else p_norm.lower()
                if t_cmp.startswith(p_cmp):
                    matched = True
                    break
            if not matched:
                continue

        if contains:
            haystack = f"{title_target}\n{meta.preview}"
            h_cmp = haystack if case_sensitive else haystack.lower()
            if not any((q if case_sensitive else q.lower()) in h_cmp for q in contains):
                continue

        if compiled_re is not None:
            if not compiled_re.search(title_target):
                continue

        if workspace:
            ws_q = workspace if case_sensitive else workspace.lower()
            ws_list = meta.workspaces
            if not any(ws_q in (w if case_sensitive else w.lower()) for w in ws_list):
                continue

        if project:
            proj_q = project.strip() if case_sensitive else project.strip().lower()
            ws_names = [Path(w).name for w in meta.workspaces if w]
            if not any((n if case_sensitive else n.lower()) == proj_q for n in ws_names):
                continue

        if dir_norm:
            if not any(_workspace_matches_dir(w, dir_norm, case_sensitive) for w in meta.workspaces):
                continue

        if since_dt is not None:
            if meta.last_modified_time is None or meta.last_modified_time < since_dt:
                continue
        if until_dt is not None:
            if meta.last_modified_time is None or meta.last_modified_time > until_dt:
                continue

        result.append(meta)

    min_dt = datetime(1970, 1, 1, tzinfo=timezone.utc)
    if sort_by == "title":
        result.sort(key=lambda m: (m.display_title.lower(), m.last_modified_time or min_dt), reverse=not ascending)
    elif sort_by == "steps":
        result.sort(key=lambda m: (m.step_count, m.last_modified_time or min_dt), reverse=not ascending)
    else:
        result.sort(key=lambda m: (m.last_modified_time or min_dt, m.display_title.lower()), reverse=not ascending)

    return result


def detect_prefix(title: str, separators: str = ":：/-") -> str:
    """从会话标题提取前缀（按分隔符优先级依次匹配，返回含分隔符的前缀）。"""
    cleaned = title.strip()
    if not cleaned:
        return "(unnamed)"
    for sep in separators:
        idx = cleaned.find(sep)
        if idx <= 0:
            continue
        head = cleaned[:idx]
        # 避免把英文句子中的普通连字符（如 "Organizing Non-Git..."）误判为命名空间前缀
        if sep == "-" and (" " in head or "\t" in head):
            continue
        return cleaned[: idx + 1]
    return "(no-prefix)"


def _extract_user_input(content: str) -> dict[str, Any]:
    req_match = USER_REQUEST_RE.search(content)
    prompt = req_match.group(1) if req_match else content.strip()
    meta_match = METADATA_RE.search(content)
    local_time = None
    if meta_match:
        tm = LOCAL_TIME_RE.search(meta_match.group(1))
        if tm:
            local_time = tm.group(1).strip()
    settings_changes = [m.strip() for m in SETTINGS_CHANGE_RE.findall(content) if m.strip()]
    return {
        "prompt": prompt,
        "local_time_hint": local_time,
        "settings_changes": settings_changes,
        "has_wrapper": req_match is not None,
    }


def _load_steps_from_jsonl(path: Path) -> list[dict[str, Any]]:
    steps: list[dict[str, Any]] = []
    with path.open("r", encoding="utf-8", errors="replace") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(obj, dict):
                steps.append(obj)
    return steps


def _slice_fts_body(body: str, offsets_raw: Any) -> list[tuple[int, str]]:
    if not body or not offsets_raw:
        return []
    raw_str = offsets_raw.decode("utf-8", errors="replace") if isinstance(offsets_raw, bytes) else str(offsets_raw)
    try:
        pairs = json.loads(raw_str)
    except json.JSONDecodeError:
        return []
    if not isinstance(pairs, list) or not pairs:
        return []
    body_bytes = body.encode("utf-8")
    out: list[tuple[int, str]] = []
    for idx, item in enumerate(pairs):
        if not isinstance(item, list) or len(item) < 2:
            continue
        step_idx, start_off = int(item[0]), int(item[1])
        end_off = int(pairs[idx + 1][1]) if idx + 1 < len(pairs) else len(body_bytes)
        chunk = body_bytes[start_off:end_off].decode("utf-8", errors="replace").strip()
        if chunk:
            out.append((step_idx, chunk))
    return out


def _load_steps_from_fts(db_path: Path, cid: str) -> list[dict[str, Any]]:
    con = _open_sqlite_ro(db_path)
    try:
        rows = con.execute(
            """
            SELECT chunk_index, user_step_byte_offsets, agent_step_byte_offsets, user_body, agent_body
            FROM conversations_fts
            WHERE conversation_id = ? AND chunk_index >= 0
            ORDER BY chunk_index ASC
            """,
            (cid,),
        ).fetchall()
    finally:
        con.close()

    steps: list[dict[str, Any]] = []
    for _cidx, u_off, a_off, u_body, a_body in rows:
        for sidx, text in _slice_fts_body(u_body or "", u_off):
            steps.append(
                {
                    "step_index": sidx,
                    "source": "USER_EXPLICIT",
                    "type": "USER_INPUT",
                    "status": "DONE",
                    "created_at": "",
                    "content": text,
                }
            )
        for sidx, text in _slice_fts_body(a_body or "", a_off):
            steps.append(
                {
                    "step_index": sidx,
                    "source": "MODEL",
                    "type": "PLANNER_RESPONSE",
                    "status": "DONE",
                    "created_at": "",
                    "content": text,
                }
            )
    steps.sort(key=lambda s: int(s.get("step_index", 0)))
    return steps


def _redact_text(text: str, home_dir: str) -> str:
    if not home_dir or not text:
        return text
    return text.replace(home_dir, "~")


def parse_session(
    meta: SessionMeta,
    *,
    prefer_compact: bool = False,
    allow_fts_fallback: bool = True,
    redact_home: bool = False,
) -> dict[str, Any]:
    """解析单个会话为结构化的元信息、统计指标与逐轮对话。"""
    home_dir = str(Path.home())
    transcript_source = "none"
    transcript_path: Path | None = None
    steps: list[dict[str, Any]] = []

    if prefer_compact:
        candidates = [
            ("compact", meta.transcript_compact_path),
            ("full", meta.transcript_full_path),
        ]
    else:
        candidates = [
            ("full", meta.transcript_full_path),
            ("compact", meta.transcript_compact_path),
        ]

    for kind, p in candidates:
        if p is not None and p.is_file():
            transcript_source = kind
            transcript_path = p
            steps = _load_steps_from_jsonl(p)
            break

    if not steps and allow_fts_fallback and meta.fts_db_path is not None and meta.fts_db_path.is_file():
        transcript_source = "fts_fallback"
        transcript_path = meta.fts_db_path
        steps = _load_steps_from_fts(meta.fts_db_path, meta.conversation_id)

    def maybe_redact(s: str) -> str:
        return _redact_text(s, home_dir) if redact_home else s

    turns: list[dict[str, Any]] = []
    preamble_events: list[dict[str, Any]] = []
    current_turn: dict[str, Any] | None = None

    all_models: list[str] = []
    all_tools: Counter[str] = Counter()
    total_input_tokens = 0
    total_cache_read_tokens = 0
    total_output_tokens = 0
    total_errors = 0
    total_checkpoints = 0
    first_dt: datetime | None = None
    last_dt: datetime | None = None
    prev_user_dt: datetime | None = None

    for step in steps:
        stype = str(step.get("type") or "")
        source = str(step.get("source") or "")
        sidx = step.get("step_index")
        dt = _parse_iso_datetime(step.get("created_at"))
        if dt is not None:
            if first_dt is None or dt < first_dt:
                first_dt = dt
            if last_dt is None or dt > last_dt:
                last_dt = dt

        if stype == "USER_INPUT":
            raw_content = str(step.get("content") or "")
            parsed_u = _extract_user_input(raw_content)
            gap_sec = (
                (dt - prev_user_dt).total_seconds()
                if (dt is not None and prev_user_dt is not None)
                else None
            )
            if dt is not None:
                prev_user_dt = dt

            media_items = []
            for m in step.get("media") or []:
                if isinstance(m, dict):
                    media_items.append(
                        {
                            "mime_type": str(m.get("mime_type") or ""),
                            "uri": maybe_redact(str(m.get("uri") or "")),
                        }
                    )

            current_turn = {
                "turn_index": len(turns) + 1,
                "step_index": sidx,
                "created_at": dt.isoformat() if dt else "",
                "created_at_local": _format_local_dt(dt) if dt else (parsed_u["local_time_hint"] or "-"),
                "gap_from_prev_sec": gap_sec,
                "prompt": maybe_redact(parsed_u["prompt"]),
                "settings_changes": [maybe_redact(x) for x in parsed_u["settings_changes"]],
                "media": media_items,
                "models": [],
                "tool_calls": [],
                "tool_counts": {},
                "thinking": [],
                "assistant_messages": [],
                "tool_outputs": [],
                "errors": [],
                "checkpoints": [],
                "tokens": {"input": 0, "cache_read": 0, "output": 0},
                "step_count": 1,
            }
            turns.append(current_turn)
            continue

        if current_turn is None:
            preamble_events.append(
                {
                    "step_index": sidx,
                    "type": stype,
                    "source": source,
                    "created_at": dt.isoformat() if dt else "",
                }
            )
            continue

        current_turn["step_count"] += 1

        if stype == "PLANNER_RESPONSE":
            model = str(step.get("model") or "").strip()
            if model:
                if model not in current_turn["models"]:
                    current_turn["models"].append(model)
                if model not in all_models:
                    all_models.append(model)

            in_tok = int(step.get("input_tokens") or 0)
            cache_tok = int(step.get("cache_read_tokens") or 0)
            out_tok = int(step.get("output_tokens") or 0)
            current_turn["tokens"]["input"] += in_tok
            current_turn["tokens"]["cache_read"] += cache_tok
            current_turn["tokens"]["output"] += out_tok
            total_input_tokens += in_tok
            total_cache_read_tokens += cache_tok
            total_output_tokens += out_tok

            thinking = str(step.get("thinking") or "").strip()
            if thinking:
                current_turn["thinking"].append(
                    {"step_index": sidx, "text": maybe_redact(thinking)}
                )

            for tc in step.get("tool_calls") or []:
                if not isinstance(tc, dict):
                    continue
                tname = str(tc.get("name") or "unknown")
                targs = tc.get("args") if isinstance(tc.get("args"), dict) else {}
                redacted_args = {
                    str(k): maybe_redact(str(v)) for k, v in targs.items()
                }
                current_turn["tool_calls"].append(
                    {"step_index": sidx, "name": tname, "args": redacted_args}
                )
                current_turn["tool_counts"][tname] = current_turn["tool_counts"].get(tname, 0) + 1
                all_tools[tname] += 1

            content = str(step.get("content") or "").strip()
            if content:
                current_turn["assistant_messages"].append(
                    {
                        "step_index": sidx,
                        "created_at_local": _format_local_dt(dt),
                        "text": maybe_redact(content),
                    }
                )
        elif stype == "CHECKPOINT":
            total_checkpoints += 1
            current_turn["checkpoints"].append(
                {
                    "step_index": sidx,
                    "created_at_local": _format_local_dt(dt),
                    "content": maybe_redact(str(step.get("content") or "").strip()),
                }
            )
        elif stype == "ERROR_MESSAGE" or step.get("error"):
            total_errors += 1
            err_text = str(step.get("error") or step.get("content") or "").strip()
            current_turn["errors"].append(
                {
                    "step_index": sidx,
                    "type": stype,
                    "error_code": step.get("error_code"),
                    "text": maybe_redact(err_text),
                }
            )
        elif stype in TOOL_RESULT_TYPES:
            content = str(step.get("content") or "").strip()
            if content:
                current_turn["tool_outputs"].append(
                    {
                        "step_index": sidx,
                        "type": stype,
                        "status": str(step.get("status") or ""),
                        "truncated": bool(step.get("truncated_fields")),
                        "text": maybe_redact(content),
                    }
                )

    duration_sec = (
        (last_dt - first_dt).total_seconds()
        if (first_dt is not None and last_dt is not None)
        else None
    )
    total_prompt_tokens = total_input_tokens + total_cache_read_tokens
    cache_hit_rate = (
        round(total_cache_read_tokens / total_prompt_tokens * 100, 1)
        if total_prompt_tokens > 0
        else None
    )

    workspaces = [maybe_redact(w) for w in meta.workspaces]

    return {
        "conversation_id": meta.conversation_id,
        "title": meta.clean_title,
        "raw_title": meta.raw_title,
        "annotation_title": meta.annotation_title,
        "db_title": meta.db_title,
        "display_title": meta.display_title,
        "is_named": meta.is_named,
        "is_manual_named": meta.is_manual_named,
        "had_title_whitespace": meta.raw_title != meta.clean_title,
        "preview": maybe_redact(meta.preview),
        "workspaces": workspaces,
        "app_data_dir": meta.app_data_dir,
        "db_sources": meta.db_sources,
        "transcript_source": transcript_source,
        "transcript_path": maybe_redact(str(transcript_path)) if transcript_path else "",
        "started_at": first_dt.isoformat() if first_dt else "",
        "started_at_local": _format_local_dt(first_dt),
        "last_modified_at": (meta.last_modified_time or last_dt).isoformat()
        if (meta.last_modified_time or last_dt)
        else "",
        "last_modified_local": _format_local_dt(meta.last_modified_time or last_dt),
        "duration_sec": duration_sec,
        "duration_human": _format_duration(duration_sec),
        "stats": {
            "user_turns": len(turns),
            "steps_parsed": len(steps),
            "steps_db": meta.step_count,
            "models": all_models,
            "tool_calls_total": sum(all_tools.values()),
            "top_tools": all_tools.most_common(8),
            "errors": total_errors,
            "checkpoints": total_checkpoints,
            "input_tokens": total_input_tokens,
            "cache_read_tokens": total_cache_read_tokens,
            "output_tokens": total_output_tokens,
            "cache_hit_rate_pct": cache_hit_rate,
        },
        "preamble_count": len(preamble_events),
        "turns": turns,
    }


def _safe_fence(text: str, lang: str = "text") -> str:
    """动态计算比正文内最长连续反引号更长的围栏，防止代码块冲突。"""
    max_ticks = 0
    for m in re.finditer(r"`+", text):
        if len(m.group(0)) > max_ticks:
            max_ticks = len(m.group(0))
    fence = "`" * max(3, max_ticks + 1)
    body = text.rstrip("\n")
    return f"{fence}{lang}\n{body}\n{fence}"


def _escape_table_cell(text: str) -> str:
    return text.replace("|", "\\|").replace("\n", " ").strip()


def _truncate_text(text: str, max_chars: int) -> str:
    if max_chars <= 0 or len(text) <= max_chars:
        return text
    omitted = len(text) - max_chars
    return f"{text[:max_chars]}\n... (已截断 {omitted} 字符)"


def _summarize_tool_args(args: dict[str, Any], limit: int = 120) -> str:
    parts = []
    for k, v in args.items():
        val = str(v).strip()
        if len(val) >= 2 and val[0] == '"' and val[-1] == '"':
            val = val[1:-1]
        val = val.replace("\n", "\\n")
        if len(val) > limit:
            val = val[:limit] + "..."
        parts.append(f"{k}={val}")
    return ", ".join(parts)


def render_session_markdown(
    session: dict[str, Any],
    *,
    view: str = "prompts",
    heading_offset: int = 0,
    reply_preview: int = 0,
    include_thinking: bool = False,
    max_tool_chars: int = 1200,
) -> str:
    """将单个解析后的会话渲染为结构清晰、符合 markdownlint 习惯的 Markdown。"""
    h1 = "#" * (1 + heading_offset)
    h2 = "#" * (2 + heading_offset)
    h3 = "#" * (3 + heading_offset)
    h4 = "#" * (4 + heading_offset)

    stats = session["stats"]
    cid_short = session["conversation_id"][:8]
    title_clean = session["display_title"].rstrip(".:;!,。：；！，")
    lines: list[str] = []

    lines.append(f"{h1} {title_clean} ({cid_short})")
    lines.append("")

    top_tools_str = (
        ", ".join(f"`{name}`×{cnt}" for name, cnt in stats["top_tools"][:5])
        if stats["top_tools"]
        else "-"
    )
    models_str = ", ".join(f"`{m}`" for m in stats["models"]) if stats["models"] else "-"
    ws_str = ", ".join(f"`{w}`" for w in session["workspaces"]) if session["workspaces"] else "-"
    tok_str = (
        f"in={stats['input_tokens']:,} / cache={stats['cache_read_tokens']:,} "
        f"({stats['cache_hit_rate_pct']}%) / out={stats['output_tokens']:,}"
        if stats["cache_hit_rate_pct"] is not None
        else "-"
    )

    lines.append("| 项 | 值 |")
    lines.append("| --- | --- |")
    lines.append(f"| 会话 ID | `{session['conversation_id']}` |")
    lines.append(f"| 标题 | {_escape_table_cell(session['display_title'])} |")
    lines.append(
        f"| 时间 | {session['started_at_local']} → {session['last_modified_local']} ({session['duration_human']}) |"
    )
    lines.append(f"| 工作区 | {_escape_table_cell(ws_str)} |")
    lines.append(
        f"| 规模 | {stats['user_turns']} 轮用户对话 / {stats['steps_parsed']} 步 / "
        f"{stats['tool_calls_total']} 次工具调用 / {stats['checkpoints']} 次压缩 / {stats['errors']} 次报错 |"
    )
    lines.append(f"| 模型 | {_escape_table_cell(models_str)} |")
    lines.append(f"| Token | {_escape_table_cell(tok_str)} |")
    lines.append(f"| 高频工具 | {_escape_table_cell(top_tools_str)} |")
    lines.append(f"| 数据来源 | `{session['transcript_source']}` |")
    lines.append("")

    if not session["turns"]:
        lines.append("> 未提取到用户轮次（可能缺少 transcript 文件或为空会话）。")
        lines.append("")
        return "\n".join(lines)

    for turn in session["turns"]:
        t_idx = turn["turn_index"]
        t_time = turn["created_at_local"]
        gap = turn["gap_from_prev_sec"]
        meta_parts = [t_time]
        if gap is not None:
            meta_parts.append(f"+{_format_duration(gap)}")
        meta_parts.append(f"{turn['step_count']} steps")
        if turn["tool_counts"]:
            tc_summary = ", ".join(
                f"{k}×{v}" for k, v in sorted(turn["tool_counts"].items(), key=lambda x: (-x[1], x[0]))[:4]
            )
            meta_parts.append(f"tools: {tc_summary}")
        if turn["checkpoints"]:
            meta_parts.append(f"compaction×{len(turn['checkpoints'])}")
        if turn["errors"]:
            meta_parts.append(f"errors×{len(turn['errors'])}")

        lines.append(f"{h2} {cid_short} Turn {t_idx}")
        lines.append("")
        lines.append(f"- 元信息：{' · '.join(meta_parts)}")
        if turn["settings_changes"]:
            for sc in turn["settings_changes"]:
                lines.append(f"- 设置变更：{sc.splitlines()[0]}")
        if turn["media"]:
            media_desc = ", ".join(f"`{m['mime_type']}` ({m['uri']})" for m in turn["media"])
            lines.append(f"- 附件：{media_desc}")
        lines.append("")

        lines.append(_safe_fence(turn["prompt"], "text"))
        lines.append("")

        if view == "prompts":
            if reply_preview > 0 and turn["assistant_messages"]:
                final_reply = turn["assistant_messages"][-1]["text"]
                one_line = re.sub(r"\s+", " ", final_reply).strip()
                if len(one_line) > reply_preview:
                    one_line = one_line[:reply_preview] + "..."
                lines.append(f"> 助手回复预览：{one_line}")
                lines.append("")
            continue

        if view == "full" and include_thinking and turn["thinking"]:
            lines.append(f"{h3} {cid_short} Turn {t_idx} Thinking")
            lines.append("")
            joined_th = "\n\n---\n\n".join(
                f"[step {th['step_index']}]\n{th['text']}" for th in turn["thinking"]
            )
            lines.append(_safe_fence(joined_th, "text"))
            lines.append("")

        if view == "full" and turn["tool_calls"]:
            lines.append(f"{h3} {cid_short} Turn {t_idx} Tool Calls")
            lines.append("")
            for tc in turn["tool_calls"]:
                arg_str = _summarize_tool_args(tc["args"])
                lines.append(f"- `[step {tc['step_index']}]` `{tc['name']}` ({arg_str})")
            lines.append("")

        if view == "full" and turn["tool_outputs"]:
            lines.append(f"{h3} {cid_short} Turn {t_idx} Tool Outputs")
            lines.append("")
            out_blocks = []
            for to in turn["tool_outputs"]:
                header = f"[step {to['step_index']} | {to['type']} | {to['status']}]"
                out_blocks.append(f"{header}\n{_truncate_text(to['text'], max_tool_chars)}")
            lines.append(_safe_fence("\n\n".join(out_blocks), "log"))
            lines.append("")

        if turn["checkpoints"]:
            for cp in turn["checkpoints"]:
                lines.append(f"> [step {cp['step_index']}] 上下文压缩（Compaction）发生于 {cp['created_at_local']}")
            lines.append("")

        if turn["errors"]:
            for err in turn["errors"]:
                err_line = re.sub(r"\s+", " ", err["text"]).strip()[:240]
                lines.append(f"> [step {err['step_index']}] 报错：{err_line}")
            lines.append("")

        if turn["assistant_messages"]:
            lines.append(f"{h3} {cid_short} Turn {t_idx} Assistant")
            lines.append("")
            if len(turn["assistant_messages"]) == 1:
                lines.append(_safe_fence(turn["assistant_messages"][0]["text"], "markdown"))
                lines.append("")
            else:
                for idx_m, msg in enumerate(turn["assistant_messages"], 1):
                    lines.append(f"{h4} {cid_short} Turn {t_idx} Reply {idx_m} (step {msg['step_index']})")
                    lines.append("")
                    lines.append(_safe_fence(msg["text"], "markdown"))
                    lines.append("")

    return "\n".join(lines)


def render_bundle_markdown(
    sessions: list[dict[str, Any]],
    *,
    view: str,
    query_desc: str,
    reply_preview: int = 0,
    include_thinking: bool = False,
    max_tool_chars: int = 1200,
) -> str:
    """将多个会话合并渲染为一个汇总 Markdown 文档。"""
    total_turns = sum(s["stats"]["user_turns"] for s in sessions)
    total_steps = sum(s["stats"]["steps_parsed"] for s in sessions)
    total_tools = sum(s["stats"]["tool_calls_total"] for s in sessions)
    total_errors = sum(s["stats"]["errors"] for s in sessions)
    total_cp = sum(s["stats"]["checkpoints"] for s in sessions)

    lines = [
        "# Antigravity 会话提取汇总",
        "",
        f"- 筛选条件：{query_desc}",
        f"- 导出视图：`{view}`",
        f"- 命中会话：{len(sessions)} 个（共 {total_turns} 轮用户 Prompt、{total_steps} 步、{total_tools} 次工具调用、{total_cp} 次压缩、{total_errors} 次报错）",
        f"- 导出时间：{datetime.now().astimezone().strftime('%Y-%m-%d %H:%M:%S')}",
        "",
        "## 会话索引",
        "",
        "| 序号 | 最后修改 | 标题 | ID | 轮次 | 步数 | 压缩 | 报错 | 来源 |",
        "| --- | --- | --- | --- | --- | --- | --- | --- | --- |",
    ]
    for i, s in enumerate(sessions, 1):
        st = s["stats"]
        lines.append(
            f"| {i} | {s['last_modified_local']} | {_escape_table_cell(s['display_title'])} | "
            f"`{s['conversation_id'][:8]}` | {st['user_turns']} | {st['steps_parsed']} | "
            f"{st['checkpoints']} | {st['errors']} | `{s['transcript_source']}` |"
        )
    lines.append("")

    for s in sessions:
        lines.append(
            render_session_markdown(
                s,
                view=view,
                heading_offset=1,
                reply_preview=reply_preview,
                include_thinking=include_thinking,
                max_tool_chars=max_tool_chars,
            )
        )

    return "\n".join(lines).rstrip() + "\n"


def _slugify_filename(text: str, max_len: int = 60) -> str:
    cleaned = text.strip()
    cleaned = re.sub(r'[\\/:*?"<>|\s]+', "_", cleaned)
    cleaned = re.sub(r"_+", "_", cleaned).strip("_")
    if not cleaned:
        cleaned = "untitled"
    return cleaned[:max_len]


def _print_table(headers: list[str], rows: list[list[str]]) -> None:
    if not rows:
        print("（无匹配会话）")
        return
    widths = [len(h) for h in headers]
    for r in rows:
        for i, cell in enumerate(r):
            widths[i] = max(widths[i], _display_width(cell))

    def fmt_row(cols: list[str]) -> str:
        out = []
        for i, c in enumerate(cols):
            pad = widths[i] - _display_width(c)
            out.append(c + " " * max(0, pad))
        return "  ".join(out).rstrip()

    print(fmt_row(headers))
    print("  ".join("-" * w for w in widths))
    for r in rows:
        print(fmt_row(r))


def _display_width(s: str) -> int:
    width = 0
    for ch in s:
        width += 2 if ord(ch) > 0x7F else 1
    return width


def _truncate_display(s: str, max_width: int) -> str:
    w = 0
    out = []
    for ch in s:
        cw = 2 if ord(ch) > 0x7F else 1
        if w + cw > max_width - 1:
            return "".join(out) + "…"
        out.append(ch)
        w += cw
    return "".join(out)


def _add_filter_args(parser: argparse.ArgumentParser, default_asc: bool) -> None:
    parser.add_argument(
        "--prefix",
        action="append",
        help="按标题前缀匹配（可重复指定，默认忽略首尾空格且大小写不敏感）",
    )
    parser.add_argument("--contains", action="append", help="按标题或预览子串匹配（可重复指定）")
    parser.add_argument("--regex", help="按正则匹配标题")
    parser.add_argument("--id", dest="ids", action="append", help="按会话 ID 或 ID 前缀匹配（可重复指定）")
    parser.add_argument("--workspace", help="按工作区路径子串过滤")
    parser.add_argument("--project", help="按工作区项目名精确匹配（末级目录名，如 my-project）")
    parser.add_argument("--dir", dest="directory", help="按目录路径匹配工作区（自动解析绝对路径，支持 .）")
    parser.add_argument("--since", help="起始时间（含），支持 YYYY-MM-DD、YYYY-MM-DD HH:MM 或 ISO-8601")
    parser.add_argument("--until", help="结束时间（含），支持 YYYY-MM-DD、YYYY-MM-DD HH:MM 或 ISO-8601")
    parser.add_argument("--last", help="相对时间窗口（如 30m、2h、1d）")
    parser.add_argument("--named-only", action="store_true", help="仅保留有标题的会话")
    parser.add_argument("--manual-only", action="store_true", help="仅保留通过 annotations 手动命名的会话")
    parser.add_argument("--with-transcript-only", action="store_true", help="仅保留有可读记录的会话")
    parser.add_argument("--case-sensitive", action="store_true", help="区分大小写")
    parser.add_argument("--strict-whitespace", action="store_true", help="保留标题首尾空白进行严格匹配")
    parser.add_argument(
        "--sort",
        choices=("time", "title", "steps"),
        default="time",
        help="排序字段（默认 time）",
    )
    order_group = parser.add_mutually_exclusive_group()
    order_group.add_argument("--asc", dest="ascending", action="store_true", help="升序排列")
    order_group.add_argument("--desc", dest="ascending", action="store_false", help="降序排列")
    parser.set_defaults(ascending=default_asc)
    parser.add_argument("--limit", type=int, default=0, help="最多返回条数（0 表示不限）")


def _describe_query(args: argparse.Namespace) -> str:
    parts = []
    if args.prefix:
        parts.append("prefix=" + ", ".join(repr(p) for p in args.prefix))
    if args.contains:
        parts.append("contains=" + ", ".join(repr(c) for c in args.contains))
    if args.regex:
        parts.append(f"regex={args.regex!r}")
    if args.ids:
        parts.append("id=" + ", ".join(args.ids))
    if args.workspace:
        parts.append(f"workspace={args.workspace!r}")
    if getattr(args, "project", None):
        parts.append(f"project={args.project!r}")
    if getattr(args, "directory", None):
        parts.append(f"dir={args.directory!r}")
    if args.since:
        parts.append(f"since={args.since}")
    if args.until:
        parts.append(f"until={args.until}")
    if getattr(args, "last", None):
        parts.append(f"last={args.last}")
    if args.named_only:
        parts.append("named-only")
    if args.manual_only:
        parts.append("manual-only")
    return " ; ".join(parts) if parts else "全部会话"


def cmd_prefixes(args: argparse.Namespace) -> int:
    sessions = load_sessions(Path(args.gemini_dir), source=args.source)
    groups: dict[str, list[SessionMeta]] = {}
    for m in sessions.values():
        if not m.is_named:
            continue
        p = detect_prefix(m.clean_title, separators=args.sep)
        groups.setdefault(p, []).append(m)

    summary = []
    for p, items in groups.items():
        latest = max((x.last_modified_time for x in items if x.last_modified_time), default=None)
        summary.append(
            {
                "prefix": p,
                "count": len(items),
                "total_steps": sum(x.step_count for x in items),
                "latest_local": _format_local_dt(latest, "%Y-%m-%d %H:%M"),
                "latest_ts": latest.timestamp() if latest else 0,
                "sample_titles": [x.clean_title for x in sorted(items, key=lambda k: k.clean_title)[:3]],
            }
        )
    summary.sort(key=lambda x: (-x["count"], -x["latest_ts"], x["prefix"]))

    if args.format == "json":
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        return 0

    rows = [
        [
            item["prefix"],
            str(item["count"]),
            str(item["total_steps"]),
            item["latest_local"],
            _truncate_display(" | ".join(item["sample_titles"]), 64),
        ]
        for item in summary
    ]
    _print_table(["PREFIX", "COUNT", "STEPS", "LATEST", "SAMPLES"], rows)
    return 0


def _session_index_payload(matched: list[SessionMeta]) -> list[dict[str, Any]]:
    return [
        {
            "conversation_id": m.conversation_id,
            "title": m.clean_title,
            "raw_title": m.raw_title,
            "annotation_title": m.annotation_title,
            "db_title": m.db_title,
            "display_title": m.display_title,
            "is_named": m.is_named,
            "is_manual_named": m.is_manual_named,
            "step_count": m.step_count,
            "last_modified_local": _format_local_dt(m.last_modified_time),
            "workspaces": m.workspaces,
            "transcript_kind": m.transcript_kind,
            "db_sources": m.db_sources,
        }
        for m in matched
    ]


def _print_sessions_table(matched: list[SessionMeta]) -> None:
    rows = []
    for m in matched:
        ws_short = Path(m.workspaces[0]).name if m.workspaces else "-"
        rows.append(
            [
                _format_local_dt(m.last_modified_time, "%Y-%m-%d %H:%M"),
                m.conversation_id[:8],
                str(m.step_count),
                m.transcript_kind,
                _truncate_display(ws_short, 20),
                _truncate_display(m.display_title, 54),
            ]
        )
    _print_table(["UPDATED", "ID", "STEPS", "SRC", "WORKSPACE", "TITLE"], rows)


def cmd_list(args: argparse.Namespace) -> int:
    sessions = load_sessions(Path(args.gemini_dir), source=args.source)
    ascending = bool(args.ascending)
    matched = filter_sessions(
        sessions,
        prefixes=args.prefix,
        contains=args.contains,
        regex=args.regex,
        ids=args.ids,
        workspace=args.workspace,
        project=args.project,
        directory=args.directory,
        since=args.since,
        until=args.until,
        last=args.last,
        named_only=args.named_only,
        manual_only=args.manual_only,
        with_transcript_only=args.with_transcript_only,
        case_sensitive=args.case_sensitive,
        strict_whitespace=args.strict_whitespace,
        sort_by=args.sort,
        ascending=ascending,
    )
    if args.limit > 0:
        matched = matched[: args.limit]

    if args.format == "ids":
        for m in matched:
            print(m.conversation_id)
        return 0

    if args.format == "json":
        print(json.dumps(_session_index_payload(matched), ensure_ascii=False, indent=2))
        return 0

    _print_sessions_table(matched)
    print(f"\n共命中 {len(matched)} 个会话。", file=sys.stderr)
    return 0


def cmd_extract(args: argparse.Namespace) -> int:
    sessions = load_sessions(Path(args.gemini_dir), source=args.source)
    ascending = bool(args.ascending)
    matched = filter_sessions(
        sessions,
        prefixes=args.prefix,
        contains=args.contains,
        regex=args.regex,
        ids=args.ids,
        workspace=args.workspace,
        project=args.project,
        directory=args.directory,
        since=args.since,
        until=args.until,
        last=args.last,
        named_only=args.named_only,
        manual_only=args.manual_only,
        with_transcript_only=args.with_transcript_only,
        case_sensitive=args.case_sensitive,
        strict_whitespace=args.strict_whitespace,
        sort_by=args.sort,
        ascending=ascending,
    )
    if args.limit > 0:
        matched = matched[: args.limit]

    if not matched:
        print("未找到匹配的会话。", file=sys.stderr)
        return 1

    parsed = [
        parse_session(
            m,
            prefer_compact=args.compact,
            allow_fts_fallback=not args.no_fts_fallback,
            redact_home=args.redact_home,
        )
        for m in matched
    ]

    if args.out_dir:
        out_dir = Path(args.out_dir)
        out_dir.mkdir(parents=True, exist_ok=True)
        index_lines = [
            "# Antigravity 会话提取目录",
            "",
            f"- 筛选条件：{_describe_query(args)}",
            f"- 导出视图：`{args.view}`",
            f"- 导出格式：`{args.format}`",
            f"- 会话数量：{len(parsed)}",
            "",
            "| 序号 | 最后修改 | 标题 | 轮次 | 步数 | 文件 |",
            "| --- | --- | --- | --- | --- | --- |",
        ]
        ext = "jsonl" if args.format == "jsonl" else ("json" if args.format == "json" else "md")
        for i, s in enumerate(parsed, 1):
            date_tag = (
                s["last_modified_local"][:10].replace("-", "")
                if s["last_modified_local"] != "-"
                else "00000000"
            )
            slug = _slugify_filename(s["display_title"])
            fname = f"{i:02d}_{date_tag}_{slug}_{s['conversation_id'][:8]}.{ext}"
            fpath = out_dir / fname
            if args.format == "json":
                fpath.write_text(json.dumps(s, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            elif args.format == "jsonl":
                fpath.write_text(json.dumps(s, ensure_ascii=False) + "\n", encoding="utf-8")
            else:
                md = render_session_markdown(
                    s,
                    view=args.view,
                    heading_offset=0,
                    reply_preview=args.reply_preview,
                    include_thinking=args.include_thinking,
                    max_tool_chars=args.max_tool_chars,
                )
                fpath.write_text(md.rstrip() + "\n", encoding="utf-8")

            st = s["stats"]
            index_lines.append(
                f"| {i} | {s['last_modified_local']} | {_escape_table_cell(s['display_title'])} | "
                f"{st['user_turns']} | {st['steps_parsed']} | [{fname}]({fname}) |"
            )

        (out_dir / "index.md").write_text("\n".join(index_lines) + "\n", encoding="utf-8")
        print(f"已导出 {len(parsed)} 个会话至目录：{out_dir}（含 index.md）", file=sys.stderr)
        return 0

    if args.format == "json":
        output_text = json.dumps(parsed, ensure_ascii=False, indent=2) + "\n"
    elif args.format == "jsonl":
        output_text = "\n".join(json.dumps(s, ensure_ascii=False) for s in parsed) + "\n"
    else:
        if len(parsed) == 1:
            output_text = (
                render_session_markdown(
                    parsed[0],
                    view=args.view,
                    heading_offset=0,
                    reply_preview=args.reply_preview,
                    include_thinking=args.include_thinking,
                    max_tool_chars=args.max_tool_chars,
                ).rstrip()
                + "\n"
            )
        else:
            output_text = render_bundle_markdown(
                parsed,
                view=args.view,
                query_desc=_describe_query(args),
                reply_preview=args.reply_preview,
                include_thinking=args.include_thinking,
                max_tool_chars=args.max_tool_chars,
            )

    if args.out:
        out_path = Path(args.out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(output_text, encoding="utf-8")
        print(f"已导出 {len(parsed)} 个会话至文件：{out_path}", file=sys.stderr)
    else:
        sys.stdout.write(output_text)
    return 0


def _backup_raw_session_files(
    gemini_dir: Path,
    source: str,
    matched: list[SessionMeta],
    raw_root: Path,
) -> int:
    roots = SOURCE_ALIASES[source]
    copied = 0
    for meta in matched:
        cid = meta.conversation_id
        dst = raw_root / cid
        dst.mkdir(parents=True, exist_ok=True)
        for src in (meta.transcript_full_path, meta.transcript_compact_path):
            if src is not None and src.is_file() and not (dst / src.name).exists():
                shutil.copy2(src, dst / src.name)
                copied += 1
        for r in roots:
            ann = gemini_dir / r / "annotations" / f"{cid}.pbtxt"
            if ann.is_file() and not (dst / ann.name).exists():
                shutil.copy2(ann, dst / ann.name)
                copied += 1
    return copied


def _write_dialogue_dir(parsed: list[dict[str, Any]], out_dir: Path, query_desc: str) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    index_lines = [
        "# Antigravity 会话提取目录",
        "",
        f"- 筛选条件：{query_desc}",
        "- 导出视图：`dialogue`",
        "- 导出格式：`md`",
        f"- 会话数量：{len(parsed)}",
        "",
        "| 序号 | 最后修改 | 标题 | 轮次 | 步数 | 文件 |",
        "| --- | --- | --- | --- | --- | --- |",
    ]
    for i, s in enumerate(parsed, 1):
        date_tag = (
            s["last_modified_local"][:10].replace("-", "")
            if s["last_modified_local"] != "-"
            else "00000000"
        )
        slug = _slugify_filename(s["display_title"])
        fname = f"{i:02d}_{date_tag}_{slug}_{s['conversation_id'][:8]}.md"
        md = render_session_markdown(s, view="dialogue", heading_offset=0)
        (out_dir / fname).write_text(md.rstrip() + "\n", encoding="utf-8")
        st = s["stats"]
        index_lines.append(
            f"| {i} | {s['last_modified_local']} | {_escape_table_cell(s['display_title'])} | "
            f"{st['user_turns']} | {st['steps_parsed']} | [{fname}]({fname}) |"
        )
    (out_dir / "index.md").write_text("\n".join(index_lines) + "\n", encoding="utf-8")


def cmd_bundle(args: argparse.Namespace) -> int:
    gemini_dir = Path(args.gemini_dir)
    sessions = load_sessions(gemini_dir, source=args.source)
    matched = filter_sessions(
        sessions,
        prefixes=args.prefix,
        contains=args.contains,
        regex=args.regex,
        ids=args.ids,
        workspace=args.workspace,
        project=args.project,
        directory=args.directory,
        since=args.since,
        until=args.until,
        last=args.last,
        named_only=args.named_only,
        manual_only=args.manual_only,
        with_transcript_only=args.with_transcript_only,
        case_sensitive=args.case_sensitive,
        strict_whitespace=args.strict_whitespace,
        sort_by=args.sort,
        ascending=bool(args.ascending),
    )
    if args.limit > 0:
        matched = matched[: args.limit]

    if not matched:
        print("未找到匹配的会话。", file=sys.stderr)
        return 1

    include_dialogue = args.preset in ("review", "full")
    include_full = args.preset == "full"
    include_raw = args.preset in ("full", "raw")

    if args.dry_run:
        _print_sessions_table(matched)
        sections = ["sessions-index.json"]
        if include_dialogue:
            sections.append("dialogue/")
        if include_full:
            sections.append("full-trace.json")
        if include_raw:
            sections.append("raw/")
        print(
            f"\n[dry-run] 将打包 {len(matched)} 个会话 | preset={args.preset} | "
            f"内容={', '.join(sections)} | 输出={args.out or '(未指定 --out)'}",
            file=sys.stderr,
        )
        return 0

    if not args.out:
        print("错误：执行 bundle 必须指定 --out <目录或 .zip 路径>（或先加 --dry-run 预览）。", file=sys.stderr)
        return 2

    out_path = Path(args.out).expanduser().resolve()
    is_zip = out_path.suffix.lower() == ".zip"
    query_desc = _describe_query(args)

    def populate(target_root: Path) -> None:
        target_root.mkdir(parents=True, exist_ok=True)
        (target_root / "sessions-index.json").write_text(
            json.dumps(_session_index_payload(matched), ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        parsed: list[dict[str, Any]] | None = None
        if include_dialogue or include_full:
            parsed = [
                parse_session(
                    m,
                    prefer_compact=args.compact,
                    allow_fts_fallback=not args.no_fts_fallback,
                    redact_home=args.redact_home,
                )
                for m in matched
            ]
        if include_dialogue and parsed is not None:
            _write_dialogue_dir(parsed, target_root / "dialogue", query_desc)
        if include_full and parsed is not None:
            (target_root / "full-trace.json").write_text(
                json.dumps(parsed, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )
        if include_raw:
            _backup_raw_session_files(gemini_dir, args.source, matched, target_root / "raw")

    if is_zip:
        out_path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=out_path.parent) as tmp_dir:
            bundle_root = Path(tmp_dir) / out_path.stem
            populate(bundle_root)
            tmp_zip = Path(tmp_dir) / out_path.name
            with zipfile.ZipFile(tmp_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
                for p in sorted(bundle_root.rglob("*")):
                    if p.is_file():
                        zf.write(p, p.relative_to(bundle_root.parent))
            os.replace(tmp_zip, out_path)
        print(f"已打包 {len(matched)} 个会话至压缩包：{out_path}（preset={args.preset}）", file=sys.stderr)
    else:
        populate(out_path)
        print(f"已打包 {len(matched)} 个会话至目录：{out_path}（preset={args.preset}）", file=sys.stderr)
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="agy_extract.py",
        description="按前缀或条件检索并提取本机 Antigravity 会话，用于 Prompt 复盘与经验沉淀。",
    )
    parser.add_argument(
        "--gemini-dir",
        default=str(Path.home() / ".gemini"),
        help="Gemini 数据根目录（默认 ~/.gemini）",
    )
    parser.add_argument(
        "--source",
        choices=("all", "cli", "app", "ide"),
        default="all",
        help="会话来源目录（默认 all）",
    )

    sub = parser.add_subparsers(dest="command", required=True)

    p_pref = sub.add_parser("prefixes", help="汇总已命名会话的前缀分组")
    p_pref.add_argument("--sep", default=":：/-", help="按优先级排列的前缀分隔符（默认 :：/-）")
    p_pref.add_argument("--format", choices=("table", "json"), default="table")
    p_pref.set_defaults(func=cmd_prefixes)

    p_list = sub.add_parser("list", help="检索并列出匹配的会话")
    _add_filter_args(p_list, default_asc=False)
    p_list.add_argument("--format", choices=("table", "json", "ids"), default="table")
    p_list.set_defaults(func=cmd_list)

    p_ext = sub.add_parser("extract", help="提取匹配会话的 Prompt / 对话 / 完整轨迹")
    _add_filter_args(p_ext, default_asc=True)
    p_ext.add_argument(
        "--view",
        choices=("prompts", "dialogue", "full"),
        default="prompts",
        help="提取粒度：prompts（纯用户 Prompt+轮次统计）、dialogue（人机对话）、full（含工具轨迹）",
    )
    p_ext.add_argument("--format", choices=("md", "json", "jsonl"), default="md", help="输出格式（默认 md）")
    out_group = p_ext.add_mutually_exclusive_group()
    out_group.add_argument("--out", help="合并输出到单个文件")
    out_group.add_argument("--out-dir", help="按会话分别输出到目录（附带 index.md）")
    p_ext.add_argument(
        "--reply-preview",
        type=int,
        default=0,
        help="在 prompts 视图中附带助手最终回复前 N 字摘要（默认 0 不显示）",
    )
    p_ext.add_argument("--include-thinking", action="store_true", help="在 full 视图中包含模型思考过程")
    p_ext.add_argument(
        "--max-tool-chars",
        type=int,
        default=1200,
        help="full 视图中单次工具输出最大字符数（0 表示不截断，默认 1200）",
    )
    p_ext.add_argument("--compact", action="store_true", help="优先读取紧凑版 transcript.jsonl")
    p_ext.add_argument("--no-fts-fallback", action="store_true", help="禁用无 transcript 时的 FTS 兜底还原")
    p_ext.add_argument("--redact-home", action="store_true", help="将本机家目录前缀替换为 ~")
    p_ext.set_defaults(func=cmd_extract)

    p_bun = sub.add_parser("bundle", help="一键导出并备份会话包（支持输出目录或 .zip）")
    _add_filter_args(p_bun, default_asc=True)
    p_bun.add_argument("--out", help="输出目录路径，或以 .zip 结尾直接打包压缩")
    p_bun.add_argument(
        "--preset",
        choices=("review", "full", "raw"),
        default="full",
        help="打包预设：review（dialogue）、full（dialogue+full-trace+raw）、raw（仅原始文件）（默认 full）",
    )
    p_bun.add_argument("--compact", action="store_true", help="优先读取紧凑版 transcript.jsonl")
    p_bun.add_argument("--no-fts-fallback", action="store_true", help="禁用无 transcript 时的 FTS 兜底还原")
    p_bun.add_argument(
        "--redact-home",
        action="store_true",
        help="将本机家目录前缀替换为 ~（仅作用于 dialogue/ 与 full-trace.json，不改写 raw/ 和 sessions-index.json）",
    )
    p_bun.add_argument("--dry-run", action="store_true", help="仅预览命中会话与打包内容，不写盘")
    p_bun.set_defaults(func=cmd_bundle)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
