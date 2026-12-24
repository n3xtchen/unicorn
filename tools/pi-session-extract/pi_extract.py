#!/usr/bin/env python3
"""pi 会话提取工具。

从本机 ~/.pi/agent/sessions（或 $PI_CODING_AGENT_DIR/sessions）下的 JSONL 文件
只读检索并提取会话，支持按 ID / 项目 / 目录 / 时间窗口定位、多粒度视图
（prompts/dialogue/full）与 Markdown / JSON / JSONL / Bundle 导出，
与 tools/agy-session-extract/agy_extract.py 保持一致的接口与产物约定。
"""

from __future__ import annotations

import argparse
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import re
import shutil
import sys
import tempfile
from typing import Any
import zipfile

RELATIVE_DURATION_RE = re.compile(r"^(\d+)\s*(m|min|mins|h|hr|hrs|d|day|days)$", re.IGNORECASE)


@dataclass
class SessionMeta:
    session_id: str
    path: Path
    cwd: str = ""
    name: str = ""
    preview: str = ""
    entry_count: int = 0
    started_at: datetime | None = None
    last_modified_time: datetime | None = None
    version: int | None = None
    parent_session: str = ""
    models: list[str] | None = None

    @property
    def clean_title(self) -> str:
        return self.name.strip()

    @property
    def is_named(self) -> bool:
        return bool(self.clean_title)

    @property
    def display_title(self) -> str:
        if self.clean_title:
            return self.clean_title
        if self.preview.strip():
            return self.preview.strip().splitlines()[0][:80]
        return f"(untitled:{self.session_id[:8]})"

    @property
    def workspaces(self) -> list[str]:
        return [self.cwd] if self.cwd else []


def default_pi_agent_dir(explicit: str | None = None) -> Path:
    if explicit:
        return Path(explicit).expanduser().resolve()
    env = os.environ.get("PI_CODING_AGENT_DIR")
    if env:
        return Path(env).expanduser().resolve()
    return Path.home() / ".pi" / "agent"


def _parse_iso_datetime(value: str | None) -> datetime | None:
    if not value:
        return None
    text = str(value).strip()
    if not text or text.startswith("0001-01-01"):
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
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


def _redact_text(text: str, home_dir: str) -> str:
    if not home_dir or not text or home_dir == "/":
        return text
    return text.replace(home_dir, "~")


def _extract_content_parts(content: Any) -> tuple[list[str], list[str], list[dict[str, Any]], list[dict[str, str]]]:
    """提取 (texts, thinkings, tool_calls, media)。"""
    texts: list[str] = []
    thinkings: list[str] = []
    tool_calls: list[dict[str, Any]] = []
    media: list[dict[str, str]] = []

    if isinstance(content, str):
        if content.strip():
            texts.append(content)
        return texts, thinkings, tool_calls, media
    if not isinstance(content, list):
        return texts, thinkings, tool_calls, media

    for part in content:
        if not isinstance(part, dict):
            continue
        ptype = str(part.get("type") or "")
        if ptype == "text":
            txt = part.get("text")
            if isinstance(txt, str) and txt.strip():
                texts.append(txt)
        elif ptype == "thinking":
            th = part.get("thinking")
            if isinstance(th, str) and th.strip():
                thinkings.append(th)
        elif ptype in ("toolCall", "tool_use"):
            raw_args = part.get("arguments")
            if raw_args is None:
                raw_args = part.get("input")
            tool_calls.append(
                {
                    "id": str(part.get("id") or ""),
                    "name": str(part.get("name") or "tool"),
                    "args": raw_args if isinstance(raw_args, dict) else {"value": raw_args},
                }
            )
        elif ptype == "image":
            media.append(
                {
                    "mime_type": str(part.get("mimeType") or part.get("mime_type") or "image"),
                    "uri": str(part.get("uri") or "(inline)"),
                }
            )
    return texts, thinkings, tool_calls, media


def _scan_session_file(path: Path) -> SessionMeta | None:
    """扫描单个 pi 会话 JSONL 文件，提取轻量元数据。"""
    header: dict[str, Any] | None = None
    name = ""
    preview = ""
    entry_count = 0
    started_at: datetime | None = None
    last_dt: datetime | None = None
    models: list[str] = []

    try:
        with path.open("r", encoding="utf-8", errors="replace") as fh:
            for raw_line in fh:
                line = raw_line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(obj, dict):
                    continue
                etype = str(obj.get("type") or "")
                if etype == "session" and header is None:
                    header = obj
                    started_at = _parse_iso_datetime(obj.get("timestamp"))
                    if started_at is not None:
                        last_dt = started_at
                    continue

                entry_count += 1
                ets = _parse_iso_datetime(obj.get("timestamp"))
                if ets is not None and (last_dt is None or ets > last_dt):
                    last_dt = ets

                if etype == "session_info":
                    cand_name = str(obj.get("name") or "").strip()
                    if cand_name:
                        name = cand_name
                elif etype == "model_change":
                    provider = str(obj.get("provider") or "").strip()
                    model_id = str(obj.get("modelId") or "").strip()
                    full = f"{provider}/{model_id}" if (provider and model_id) else (model_id or provider)
                    if full and full not in models:
                        models.append(full)
                elif etype == "message" and not preview:
                    msg = obj.get("message")
                    if isinstance(msg, dict) and msg.get("role") == "user":
                        texts, _, _, _ = _extract_content_parts(msg.get("content"))
                        if texts:
                            preview = texts[0].strip().splitlines()[0][:120]
    except OSError:
        return None

    if header is None:
        return None

    sid = str(header.get("id") or "").strip()
    if not sid:
        return None

    if last_dt is None:
        try:
            last_dt = datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc)
        except OSError:
            pass

    ver = header.get("version")
    return SessionMeta(
        session_id=sid,
        path=path,
        cwd=str(header.get("cwd") or "").strip(),
        name=name,
        preview=preview,
        entry_count=entry_count,
        started_at=started_at,
        last_modified_time=last_dt,
        version=int(ver) if isinstance(ver, int) else None,
        parent_session=str(header.get("parentSession") or "").strip(),
        models=models,
    )


def load_sessions(pi_dir: Path) -> dict[str, SessionMeta]:
    """扫描 <pi_dir>/sessions 下全部 JSONL 会话文件并按 session_id 去重合并。"""
    sessions_root = pi_dir / "sessions"
    if not sessions_root.is_dir():
        return {}

    sessions: dict[str, SessionMeta] = {}
    for child in sorted(sessions_root.iterdir()):
        if not child.is_dir():
            continue
        for jsonl in sorted(child.glob("*.jsonl")):
            if not jsonl.is_file():
                continue
            meta = _scan_session_file(jsonl)
            if meta is None:
                continue
            existing = sessions.get(meta.session_id)
            if existing is None:
                sessions[meta.session_id] = meta
            else:
                old_dt = existing.last_modified_time or datetime(1970, 1, 1, tzinfo=timezone.utc)
                new_dt = meta.last_modified_time or datetime(1970, 1, 1, tzinfo=timezone.utc)
                if new_dt >= old_dt:
                    sessions[meta.session_id] = meta
    return sessions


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
    """解析时间边界：支持 YYYY-MM-DD、YYYY-MM-DD HH:MM[:SS]（本地时间）与 ISO-8601。"""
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
    case_sensitive: bool = False,
    sort_by: str = "time",
    ascending: bool = False,
) -> list[SessionMeta]:
    """按多条件过滤并排序 pi 会话。"""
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

        title_target = meta.clean_title

        if ids:
            sid_low = meta.session_id.lower()
            if not any(sid_low.startswith(i.strip().lower()) for i in ids):
                continue

        if prefixes:
            t_cmp = title_target if case_sensitive else title_target.lower()
            matched = False
            for p in prefixes:
                p_cmp = p.strip() if case_sensitive else p.strip().lower()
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

        if compiled_re is not None and not compiled_re.search(title_target):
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
        result.sort(
            key=lambda m: (m.display_title.lower(), m.last_modified_time or min_dt),
            reverse=not ascending,
        )
    elif sort_by == "steps":
        result.sort(
            key=lambda m: (m.entry_count, m.last_modified_time or min_dt),
            reverse=not ascending,
        )
    else:
        result.sort(
            key=lambda m: (m.last_modified_time or min_dt, m.display_title.lower()),
            reverse=not ascending,
        )

    return result


def parse_pi_jsonl(path: Path) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    header: dict[str, Any] = {}
    entries: list[dict[str, Any]] = []
    with path.open("r", encoding="utf-8", errors="replace") as fh:
        for raw_line in fh:
            line = raw_line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(obj, dict):
                continue
            if obj.get("type") == "session" and not header:
                header = obj
            else:
                entries.append(obj)
    return header, entries


def _redact_obj(val: Any, home_dir: str) -> Any:
    if isinstance(val, str):
        return _redact_text(val, home_dir)
    if isinstance(val, list):
        return [_redact_obj(x, home_dir) for x in val]
    if isinstance(val, dict):
        return {str(k): _redact_obj(v, home_dir) for k, v in val.items()}
    return val


def parse_session(meta: SessionMeta, *, redact_home: bool = False) -> dict[str, Any]:
    """解析单个 pi 会话为结构化的元信息、统计指标与逐轮对话。"""
    home_dir = str(Path.home())

    def maybe_redact(s: str) -> str:
        return _redact_text(s, home_dir) if redact_home else s

    header, entries = parse_pi_jsonl(meta.path)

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
    first_dt: datetime | None = _parse_iso_datetime(header.get("timestamp"))
    last_dt: datetime | None = first_dt
    prev_user_dt: datetime | None = None
    active_model = ""
    active_thinking = ""

    def ensure_turn(dt: datetime | None, entry_id: str, settings_note: str | None = None) -> dict[str, Any]:
        nonlocal current_turn
        if current_turn is not None:
            if settings_note:
                current_turn["settings_changes"].append(settings_note)
            return current_turn
        current_turn = {
            "turn_index": len(turns) + 1,
            "entry_id": entry_id,
            "created_at": dt.isoformat() if dt else "",
            "created_at_local": _format_local_dt(dt),
            "gap_from_prev_sec": None,
            "prompt": "",
            "settings_changes": [settings_note] if settings_note else [],
            "media": [],
            "models": [active_model] if active_model else [],
            "tool_calls": [],
            "tool_counts": {},
            "thinking": [],
            "assistant_messages": [],
            "tool_outputs": [],
            "bash_executions": [],
            "custom_messages": [],
            "errors": [],
            "checkpoints": [],
            "tokens": {"input": 0, "cache_read": 0, "output": 0},
            "step_count": 0,
        }
        turns.append(current_turn)
        return current_turn

    for entry in entries:
        etype = str(entry.get("type") or "")
        entry_id = str(entry.get("id") or "")
        dt = _parse_iso_datetime(entry.get("timestamp"))
        if dt is not None:
            if first_dt is None or dt < first_dt:
                first_dt = dt
            if last_dt is None or dt > last_dt:
                last_dt = dt

        if etype == "model_change":
            provider = str(entry.get("provider") or "").strip()
            model_id = str(entry.get("modelId") or "").strip()
            model_label = f"{provider}/{model_id}" if (provider and model_id) else (model_id or provider)
            active_model = model_label
            if model_label and model_label not in all_models:
                all_models.append(model_label)
            note = f"Model changed to `{model_label}`"
            if current_turn is not None:
                current_turn["settings_changes"].append(note)
                if model_label and model_label not in current_turn["models"]:
                    current_turn["models"].append(model_label)
            else:
                preamble_events.append({"type": etype, "detail": note, "created_at": dt.isoformat() if dt else ""})
            continue

        if etype == "thinking_level_change":
            level = str(entry.get("thinkingLevel") or "").strip()
            active_thinking = level
            note = f"Thinking level changed to `{level}`"
            if current_turn is not None:
                current_turn["settings_changes"].append(note)
            else:
                preamble_events.append({"type": etype, "detail": note, "created_at": dt.isoformat() if dt else ""})
            continue

        if etype == "compaction":
            total_checkpoints += 1
            turn = ensure_turn(dt, entry_id)
            turn["step_count"] += 1
            summary = maybe_redact(str(entry.get("summary") or "").strip())
            turn["checkpoints"].append(
                {
                    "entry_id": entry_id,
                    "created_at_local": _format_local_dt(dt),
                    "tokens_before": entry.get("tokensBefore"),
                    "summary": summary,
                }
            )
            continue

        if etype == "custom_message" and entry.get("display", True):
            texts, _, _, _ = _extract_content_parts(entry.get("content"))
            if texts:
                turn = ensure_turn(dt, entry_id)
                turn["step_count"] += 1
                turn["custom_messages"].append(
                    {
                        "entry_id": entry_id,
                        "custom_type": str(entry.get("customType") or "custom"),
                        "created_at_local": _format_local_dt(dt),
                        "text": maybe_redact("\n\n".join(texts)),
                    }
                )
            continue

        if etype != "message":
            continue

        msg = entry.get("message")
        if not isinstance(msg, dict):
            continue
        mrole = str(msg.get("role") or "")

        if mrole == "user":
            texts, _, _, media = _extract_content_parts(msg.get("content"))
            gap_sec = (
                (dt - prev_user_dt).total_seconds()
                if (dt is not None and prev_user_dt is not None)
                else None
            )
            if dt is not None:
                prev_user_dt = dt
            settings_changes: list[str] = []
            if not turns and preamble_events:
                settings_changes = [e["detail"] for e in preamble_events if e.get("detail")]
            current_turn = {
                "turn_index": len(turns) + 1,
                "entry_id": entry_id,
                "created_at": dt.isoformat() if dt else "",
                "created_at_local": _format_local_dt(dt),
                "gap_from_prev_sec": gap_sec,
                "prompt": maybe_redact("\n\n".join(texts)),
                "settings_changes": settings_changes,
                "media": [
                    {"mime_type": m["mime_type"], "uri": maybe_redact(m["uri"])}
                    for m in media
                ],
                "models": [active_model] if active_model else [],
                "tool_calls": [],
                "tool_counts": {},
                "thinking": [],
                "assistant_messages": [],
                "tool_outputs": [],
                "bash_executions": [],
                "custom_messages": [],
                "errors": [],
                "checkpoints": [],
                "tokens": {"input": 0, "cache_read": 0, "output": 0},
                "step_count": 1,
            }
            turns.append(current_turn)
            continue

        turn = ensure_turn(dt, entry_id)
        turn["step_count"] += 1

        if mrole == "assistant":
            model_raw = str(msg.get("model") or "").strip()
            provider_raw = str(msg.get("provider") or "").strip()
            model_label = (
                f"{provider_raw}/{model_raw}"
                if (provider_raw and model_raw and "/" not in model_raw)
                else (model_raw or active_model)
            )
            if model_label:
                if model_label not in turn["models"]:
                    turn["models"].append(model_label)
                if model_label not in all_models:
                    all_models.append(model_label)

            usage = msg.get("usage")
            if isinstance(usage, dict):
                in_tok = int(usage.get("input") or 0)
                cache_tok = int(usage.get("cacheRead") or 0)
                out_tok = int(usage.get("output") or 0)
                turn["tokens"]["input"] += in_tok
                turn["tokens"]["cache_read"] += cache_tok
                turn["tokens"]["output"] += out_tok
                total_input_tokens += in_tok
                total_cache_read_tokens += cache_tok
                total_output_tokens += out_tok

            texts, thinkings, tool_calls, _ = _extract_content_parts(msg.get("content"))
            for th in thinkings:
                turn["thinking"].append({"entry_id": entry_id, "text": maybe_redact(th)})
            for tc in tool_calls:
                tname = tc["name"]
                redacted_args = _redact_obj(tc["args"], home_dir) if redact_home else tc["args"]
                turn["tool_calls"].append(
                    {"entry_id": entry_id, "name": tname, "args": redacted_args}
                )
                turn["tool_counts"][tname] = turn["tool_counts"].get(tname, 0) + 1
                all_tools[tname] += 1
            if texts:
                turn["assistant_messages"].append(
                    {
                        "entry_id": entry_id,
                        "created_at_local": _format_local_dt(dt),
                        "text": maybe_redact("\n\n".join(texts)),
                    }
                )
            err_msg = str(msg.get("errorMessage") or "").strip()
            if msg.get("stopReason") == "error" or err_msg:
                total_errors += 1
                turn["errors"].append(
                    {
                        "entry_id": entry_id,
                        "type": "assistant_error",
                        "text": maybe_redact(err_msg or "assistant stopped with error"),
                    }
                )
        elif mrole == "toolResult":
            texts, _, _, _ = _extract_content_parts(msg.get("content"))
            is_err = bool(msg.get("isError"))
            if is_err:
                total_errors += 1
            text_joined = maybe_redact("\n\n".join(texts).strip())
            if text_joined:
                turn["tool_outputs"].append(
                    {
                        "entry_id": entry_id,
                        "type": str(msg.get("toolName") or "toolResult"),
                        "status": "ERROR" if is_err else "DONE",
                        "text": text_joined,
                    }
                )
        elif mrole == "bashExecution":
            cmd = maybe_redact(str(msg.get("command") or "").strip())
            out = maybe_redact(str(msg.get("output") or "").strip())
            exit_code = msg.get("exitCode")
            if cmd:
                turn["bash_executions"].append(
                    {
                        "entry_id": entry_id,
                        "created_at_local": _format_local_dt(dt),
                        "command": cmd,
                        "output": out,
                        "exit_code": exit_code,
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
        "session_id": meta.session_id,
        "conversation_id": meta.session_id,
        "title": maybe_redact(meta.clean_title),
        "display_title": maybe_redact(meta.display_title),
        "is_named": meta.is_named,
        "preview": maybe_redact(meta.preview),
        "workspaces": workspaces,
        "cwd": maybe_redact(meta.cwd),
        "transcript_source": "jsonl",
        "transcript_path": maybe_redact(str(meta.path)),
        "version": meta.version,
        "parent_session": maybe_redact(meta.parent_session),
        "thinking_level": active_thinking,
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
            "steps_parsed": len(entries),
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


def _summarize_tool_args(args: Any, limit: int = 120) -> str:
    if not isinstance(args, dict):
        s = str(args).replace("\n", "\\n")
        return s[:limit] + "..." if len(s) > limit else s
    parts = []
    for k, v in args.items():
        val = json.dumps(v, ensure_ascii=False) if isinstance(v, (dict, list)) else str(v).strip()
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
    """将单个解析后的 pi 会话渲染为 Markdown。"""
    h1 = "#" * (1 + heading_offset)
    h2 = "#" * (2 + heading_offset)
    h3 = "#" * (3 + heading_offset)
    h4 = "#" * (4 + heading_offset)

    stats = session["stats"]
    sid_short = session["session_id"][:8]
    title_clean = session["display_title"].rstrip(".:;!,。：；！，")
    lines: list[str] = []

    lines.append(f"{h1} {title_clean} ({sid_short})")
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
    lines.append(f"| 会话 ID | `{session['session_id']}` |")
    lines.append(f"| 标题 | {_escape_table_cell(session['display_title'])} |")
    lines.append(
        f"| 时间 | {session['started_at_local']} → {session['last_modified_local']} ({session['duration_human']}) |"
    )
    lines.append(f"| 工作区 | {_escape_table_cell(ws_str)} |")
    lines.append(
        f"| 规模 | {stats['user_turns']} 轮用户对话 / {stats['steps_parsed']} 条记录 / "
        f"{stats['tool_calls_total']} 次工具调用 / {stats['checkpoints']} 次压缩 / {stats['errors']} 次报错 |"
    )
    lines.append(f"| 模型 | {_escape_table_cell(models_str)} |")
    lines.append(f"| Token | {_escape_table_cell(tok_str)} |")
    lines.append(f"| 高频工具 | {_escape_table_cell(top_tools_str)} |")
    lines.append(f"| 数据来源 | `{session['transcript_source']}` |")
    lines.append("")

    if not session["turns"]:
        lines.append("> 未提取到用户轮次（可能为空会话）。")
        lines.append("")
        return "\n".join(lines)

    for turn in session["turns"]:
        t_idx = turn["turn_index"]
        t_time = turn["created_at_local"]
        gap = turn["gap_from_prev_sec"]
        meta_parts = [t_time]
        if gap is not None:
            meta_parts.append(f"+{_format_duration(gap)}")
        meta_parts.append(f"{turn['step_count']} entries")
        if turn["tool_counts"]:
            tc_summary = ", ".join(
                f"{k}×{v}"
                for k, v in sorted(turn["tool_counts"].items(), key=lambda x: (-x[1], x[0]))[:4]
            )
            meta_parts.append(f"tools: {tc_summary}")
        if turn["checkpoints"]:
            meta_parts.append(f"compaction×{len(turn['checkpoints'])}")
        if turn["errors"]:
            meta_parts.append(f"errors×{len(turn['errors'])}")

        lines.append(f"{h2} {sid_short} Turn {t_idx}")
        lines.append("")
        lines.append(f"- 元信息：{' · '.join(meta_parts)}")
        for sc in turn["settings_changes"]:
            lines.append(f"- 设置变更：{sc}")
        if turn["media"]:
            media_desc = ", ".join(f"`{m['mime_type']}` ({m['uri']})" for m in turn["media"])
            lines.append(f"- 附件：{media_desc}")
        lines.append("")

        if turn["prompt"]:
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
            lines.append(f"{h3} {sid_short} Turn {t_idx} Thinking")
            lines.append("")
            joined_th = "\n\n---\n\n".join(
                f"[{th['entry_id']}]\n{th['text']}" for th in turn["thinking"]
            )
            lines.append(_safe_fence(joined_th, "text"))
            lines.append("")

        if turn["tool_calls"]:
            if view == "full":
                lines.append(f"{h3} {sid_short} Turn {t_idx} Tool Calls")
                lines.append("")
                for tc in turn["tool_calls"]:
                    arg_str = _summarize_tool_args(tc["args"])
                    lines.append(f"- `[{tc['entry_id']}]` `{tc['name']}` ({arg_str})")
                lines.append("")
            else:
                tool_names = ", ".join(f"`{tc['name']}`" for tc in turn["tool_calls"])
                lines.append(f"- Tools: {tool_names}")
                lines.append("")

        if view == "full" and turn["tool_outputs"]:
            lines.append(f"{h3} {sid_short} Turn {t_idx} Tool Outputs")
            lines.append("")
            out_blocks = []
            for to in turn["tool_outputs"]:
                header = f"[{to['entry_id']} | {to['type']} | {to['status']}]"
                out_blocks.append(f"{header}\n{_truncate_text(to['text'], max_tool_chars)}")
            lines.append(_safe_fence("\n\n".join(out_blocks), "log"))
            lines.append("")

        for bx in turn["bash_executions"]:
            code_part = f" (exit={bx['exit_code']})" if bx["exit_code"] is not None else ""
            lines.append(f"- Bash: `{bx['command']}`{code_part}")
            if view == "full" and bx["output"]:
                lines.append("")
                lines.append(_safe_fence(_truncate_text(bx["output"], max_tool_chars), "log"))
            lines.append("")

        for cm in turn["custom_messages"]:
            lines.append(f"> Custom ({cm['custom_type']}) {cm['created_at_local']}：{cm['text'][:200]}")
            lines.append("")

        for cp in turn["checkpoints"]:
            tok_info = f" (tokensBefore={cp['tokens_before']})" if cp["tokens_before"] is not None else ""
            lines.append(f"> 上下文压缩（Compaction）{tok_info} 发生于 {cp['created_at_local']}")
            if cp["summary"]:
                lines.append(f"> {cp['summary']}")
            lines.append("")

        for err in turn["errors"]:
            err_line = re.sub(r"\s+", " ", err["text"]).strip()[:240]
            lines.append(f"> 报错：{err_line}")
            lines.append("")

        if turn["assistant_messages"]:
            lines.append(f"{h3} {sid_short} Turn {t_idx} Assistant")
            lines.append("")
            if len(turn["assistant_messages"]) == 1:
                lines.append(_safe_fence(turn["assistant_messages"][0]["text"], "markdown"))
                lines.append("")
            else:
                for idx_m, msg in enumerate(turn["assistant_messages"], 1):
                    lines.append(f"{h4} {sid_short} Turn {t_idx} Reply {idx_m} ({msg['entry_id']})")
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
    total_turns = sum(s["stats"]["user_turns"] for s in sessions)
    total_steps = sum(s["stats"]["steps_parsed"] for s in sessions)
    total_tools = sum(s["stats"]["tool_calls_total"] for s in sessions)
    total_errors = sum(s["stats"]["errors"] for s in sessions)
    total_cp = sum(s["stats"]["checkpoints"] for s in sessions)

    lines = [
        "# pi 会话提取汇总",
        "",
        f"- 筛选条件：{query_desc}",
        f"- 导出视图：`{view}`",
        f"- 命中会话：{len(sessions)} 个（共 {total_turns} 轮用户 Prompt、{total_steps} 条记录、{total_tools} 次工具调用、{total_cp} 次压缩、{total_errors} 次报错）",
        f"- 导出时间：{datetime.now().astimezone().strftime('%Y-%m-%d %H:%M:%S')}",
        "",
        "## 会话索引",
        "",
        "| 序号 | 最后修改 | 标题 | ID | 轮次 | 记录 | 压缩 | 报错 |",
        "| --- | --- | --- | --- | --- | --- | --- | --- |",
    ]
    for i, s in enumerate(sessions, 1):
        st = s["stats"]
        lines.append(
            f"| {i} | {s['last_modified_local']} | {_escape_table_cell(s['display_title'])} | "
            f"`{s['session_id'][:8]}` | {st['user_turns']} | {st['steps_parsed']} | "
            f"{st['checkpoints']} | {st['errors']} |"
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
    return (cleaned or "untitled")[:max_len]


def _display_width(s: str) -> int:
    return sum(2 if ord(ch) > 0x7F else 1 for ch in s)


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


def _print_table(headers: list[str], rows: list[list[str]]) -> None:
    if not rows:
        print("（无匹配会话）")
        return
    widths = [len(h) for h in headers]
    for r in rows:
        for i, cell in enumerate(r):
            widths[i] = max(widths[i], _display_width(cell))

    def fmt_row(cols: list[str]) -> str:
        return "  ".join(
            c + " " * max(0, widths[i] - _display_width(c))
            for i, c in enumerate(cols)
        ).rstrip()

    print(fmt_row(headers))
    print("  ".join("-" * w for w in widths))
    for r in rows:
        print(fmt_row(r))


def _session_index_payload(matched: list[SessionMeta]) -> list[dict[str, Any]]:
    return [
        {
            "session_id": m.session_id,
            "conversation_id": m.session_id,
            "title": m.clean_title,
            "display_title": m.display_title,
            "is_named": m.is_named,
            "entry_count": m.entry_count,
            "last_modified_local": _format_local_dt(m.last_modified_time),
            "cwd": m.cwd,
            "workspaces": m.workspaces,
            "models": m.models or [],
            "transcript_kind": "jsonl",
            "path": str(m.path),
        }
        for m in matched
    ]


def _print_sessions_table(matched: list[SessionMeta]) -> None:
    rows = []
    for m in matched:
        ws_short = Path(m.cwd).name if m.cwd else "-"
        rows.append(
            [
                _format_local_dt(m.last_modified_time, "%Y-%m-%d %H:%M"),
                m.session_id[:8],
                str(m.entry_count),
                _truncate_display(ws_short, 20),
                _truncate_display(m.display_title, 54),
            ]
        )
    _print_table(["UPDATED", "ID", "ENTRIES", "WORKSPACE", "TITLE"], rows)


def _add_filter_args(parser: argparse.ArgumentParser, default_asc: bool) -> None:
    parser.add_argument("--prefix", action="append", help="按会话名称前缀匹配（可重复指定）")
    parser.add_argument("--contains", action="append", help="按名称或预览子串匹配（可重复指定）")
    parser.add_argument("--regex", help="按正则匹配会话名称")
    parser.add_argument("--id", dest="ids", action="append", help="按会话 ID 或 ID 前缀匹配（可重复指定）")
    parser.add_argument("--workspace", help="按工作区路径子串过滤")
    parser.add_argument("--project", help="按工作区项目名精确匹配（末级目录名）")
    parser.add_argument("--dir", dest="directory", help="按目录路径匹配工作区（自动解析绝对路径，支持 .）")
    parser.add_argument("--since", help="起始时间（含），支持 YYYY-MM-DD、YYYY-MM-DD HH:MM 或 ISO-8601")
    parser.add_argument("--until", help="结束时间（含），支持 YYYY-MM-DD、YYYY-MM-DD HH:MM 或 ISO-8601")
    parser.add_argument("--last", help="相对时间窗口（如 30m、2h、1d）")
    parser.add_argument("--named-only", action="store_true", help="仅保留有 session_info 名称的会话")
    parser.add_argument("--case-sensitive", action="store_true", help="区分大小写")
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
    return " ; ".join(parts) if parts else "全部会话"


def _apply_filters(args: argparse.Namespace) -> list[SessionMeta]:
    sessions = load_sessions(default_pi_agent_dir(args.pi_dir))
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
        case_sensitive=args.case_sensitive,
        sort_by=args.sort,
        ascending=bool(args.ascending),
    )
    if args.limit > 0:
        matched = matched[: args.limit]
    return matched


def cmd_list(args: argparse.Namespace) -> int:
    matched = _apply_filters(args)

    if args.format == "ids":
        for m in matched:
            print(m.session_id)
        return 0

    if args.format == "json":
        print(json.dumps(_session_index_payload(matched), ensure_ascii=False, indent=2))
        return 0

    _print_sessions_table(matched)
    print(f"\n共命中 {len(matched)} 个会话。", file=sys.stderr)
    return 0


def cmd_extract(args: argparse.Namespace) -> int:
    matched = _apply_filters(args)
    if not matched:
        print("未找到匹配的会话。", file=sys.stderr)
        return 1

    parsed = [parse_session(m, redact_home=args.redact_home) for m in matched]

    if args.out_dir:
        out_dir = Path(args.out_dir)
        out_dir.mkdir(parents=True, exist_ok=True)
        index_lines = [
            "# pi 会话提取目录",
            "",
            f"- 筛选条件：{_describe_query(args)}",
            f"- 导出视图：`{args.view}`",
            f"- 导出格式：`{args.format}`",
            f"- 会话数量：{len(parsed)}",
            "",
            "| 序号 | 最后修改 | 标题 | 轮次 | 记录 | 文件 |",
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
            fname = f"{i:02d}_{date_tag}_{slug}_{s['session_id'][:8]}.{ext}"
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


def _write_dialogue_dir(parsed: list[dict[str, Any]], out_dir: Path, query_desc: str) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    index_lines = [
        "# pi 会话提取目录",
        "",
        f"- 筛选条件：{query_desc}",
        "- 导出视图：`dialogue`",
        "- 导出格式：`md`",
        f"- 会话数量：{len(parsed)}",
        "",
        "| 序号 | 最后修改 | 标题 | 轮次 | 记录 | 文件 |",
        "| --- | --- | --- | --- | --- | --- |",
    ]
    for i, s in enumerate(parsed, 1):
        date_tag = (
            s["last_modified_local"][:10].replace("-", "")
            if s["last_modified_local"] != "-"
            else "00000000"
        )
        slug = _slugify_filename(s["display_title"])
        fname = f"{i:02d}_{date_tag}_{slug}_{s['session_id'][:8]}.md"
        md = render_session_markdown(s, view="dialogue", heading_offset=0)
        (out_dir / fname).write_text(md.rstrip() + "\n", encoding="utf-8")
        st = s["stats"]
        index_lines.append(
            f"| {i} | {s['last_modified_local']} | {_escape_table_cell(s['display_title'])} | "
            f"{st['user_turns']} | {st['steps_parsed']} | [{fname}]({fname}) |"
        )
    (out_dir / "index.md").write_text("\n".join(index_lines) + "\n", encoding="utf-8")


def cmd_bundle(args: argparse.Namespace) -> int:
    matched = _apply_filters(args)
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
            parsed = [parse_session(m, redact_home=args.redact_home) for m in matched]
        if include_dialogue and parsed is not None:
            _write_dialogue_dir(parsed, target_root / "dialogue", query_desc)
        if include_full and parsed is not None:
            (target_root / "full-trace.json").write_text(
                json.dumps(parsed, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )
        if include_raw:
            raw_root = target_root / "raw"
            for meta in matched:
                dst = raw_root / meta.session_id
                dst.mkdir(parents=True, exist_ok=True)
                shutil.copy2(meta.path, dst / meta.path.name)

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
        prog="pi_extract.py",
        description="按条件检索并提取本机 pi 会话（~/.pi/agent/sessions），用于复盘与经验沉淀。",
    )
    parser.add_argument(
        "--pi-dir",
        default=None,
        help="pi agent 数据根目录（默认 $PI_CODING_AGENT_DIR 或 ~/.pi/agent）",
    )

    sub = parser.add_subparsers(dest="command", required=True)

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
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
