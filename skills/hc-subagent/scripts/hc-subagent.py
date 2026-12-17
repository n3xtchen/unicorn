#!/usr/bin/env python3
"""Lightweight zero-dependency launcher for hc-subagent workflows.

Supports:
  - init:    Initialize /tmp/hc-<task-id>/ and generate task.md skeleton
  - spawn:   Detect herdr.space, match hc templates or build safe CLI args,
             attach standard hc.* / herdr.space labels, launch via hc run --bg,
             and verify first_message.sent
  - status:  List terminals filtered by hc.task=<task-id> and runtime artifacts
  - cleanup: Safely kill/rm task terminals (and optionally clean runtime dir)
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

SUPPORTED_CLIS = ("agy", "pi", "claude", "codex")
SUPPORTED_ROLES = ("coord", "dev", "review", "fix")
READ_ONLY_ROLES = ("review",)
TEMPLATE_CANDIDATES: Dict[str, Tuple[str, ...]] = {
    "review": ("reviewer", "review"),
    "dev": ("implementer", "dev", "fix"),
    "fix": ("implementer", "fix", "dev"),
    "coord": ("coordinator", "coord"),
}
ROLE_CLEANUP_ORDER: Dict[str, int] = {
    "review": 0,
    "dev": 1,
    "fix": 2,
    "coord": 100,
}

TASK_ID_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_-]{0,47}$")
TERMINAL_NAME_RE = re.compile(r"^[a-z0-9_-]{1,32}$")

AGY_EFFORTS = ("none", "low", "medium", "high", "xhigh", "max")
AGY_MODES = ("accept-edits", "auto", "plan")
PI_THINKINGS = ("off", "minimal", "low", "medium", "high", "xhigh", "max")
CLAUDE_EFFORTS = ("low", "medium", "high", "xhigh", "max")
CLAUDE_MODES = ("acceptEdits", "auto", "bypassPermissions", "manual", "dontAsk", "plan")


class LauncherError(Exception):
    """Raised on validation or command execution errors."""

    def __init__(self, message: str, exit_code: int = 1) -> None:
        super().__init__(message)
        self.message = message
        self.exit_code = exit_code


def eprint(msg: str) -> None:
    print(msg, file=sys.stderr)


def validate_task_id(task_id: str) -> str:
    if not TASK_ID_RE.match(task_id):
        raise LauncherError(
            f"Invalid --task '{task_id}': must match {TASK_ID_RE.pattern}",
            exit_code=2,
        )
    return task_id


def task_dir_for(task_id: str) -> Path:
    validate_task_id(task_id)
    return Path("/tmp") / f"hc-{task_id}"


def default_terminal_name(role: str, task_id: str) -> str:
    raw = f"{role}-{task_id}".lower()
    sanitized = re.sub(r"[^a-z0-9_-]+", "-", raw).strip("-")
    if not sanitized:
        sanitized = role
    return sanitized[:32]


def validate_terminal_name(name: str) -> str:
    if not TERMINAL_NAME_RE.match(name):
        raise LauncherError(
            f"Invalid --name '{name}': must be 1-32 chars of [a-z0-9_-]",
            exit_code=2,
        )
    return name


def run_cmd(cmd: List[str], check: bool = True) -> subprocess.CompletedProcess:
    """Execute a subprocess and wrap OS/exit failures into LauncherError."""
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True)
    except FileNotFoundError as exc:
        raise LauncherError(f"Command not found: {cmd[0]}", exit_code=127) from exc
    except OSError as exc:
        raise LauncherError(f"Failed to execute {cmd[0]}: {exc}", exit_code=1) from exc

    if check and proc.returncode != 0:
        detail = proc.stderr.strip() or proc.stdout.strip() or f"exit code {proc.returncode}"
        raise LauncherError(f"{' '.join(cmd)} failed: {detail}", exit_code=proc.returncode)
    return proc


def run_json_cmd(cmd: List[str]) -> Any:
    """Execute a command expecting JSON output."""
    proc = run_cmd(cmd, check=True)
    raw = proc.stdout.strip()
    if not raw:
        return {}
    try:
        return json.loads(raw)
    except json.JSONDecodeError as exc:
        raise LauncherError(
            f"Invalid JSON from {' '.join(cmd)}: {exc}\nRaw output: {raw[:300]}",
            exit_code=1,
        ) from exc


def get_caller_info(caller_id: Optional[str]) -> Dict[str, Any]:
    """Fetch caller terminal JSON via hc get; returns empty dict if unavailable."""
    if not caller_id:
        return {}
    try:
        data = run_json_cmd(["hc", "get", caller_id, "--json"])
        return data if isinstance(data, dict) else {}
    except LauncherError:
        return {}


def detect_herdr_space(
    caller_info: Dict[str, Any],
    explicit_space: Optional[str],
    no_space: bool,
) -> Tuple[Optional[str], Optional[str]]:
    """Resolve herdr.space ID from explicit arg, caller terminal, or herdr-app ls.

    Returns (space_id, warning_message).
    """
    if no_space:
        return None, None
    if explicit_space:
        return explicit_space, None

    labels = caller_info.get("labels") or {}
    if isinstance(labels, dict) and labels.get("herdr.space"):
        return str(labels["herdr.space"]), None

    try:
        data = run_json_cmd(["herdr-app", "ls"])
        spaces = data.get("spaces") if isinstance(data, dict) else None
        if isinstance(spaces, list):
            for sp in spaces:
                if isinstance(sp, dict) and sp.get("active") and not sp.get("machine"):
                    if sp.get("id"):
                        return str(sp["id"]), None
            for sp in spaces:
                if isinstance(sp, dict) and sp.get("active") and sp.get("id"):
                    return str(sp["id"]), None
    except LauncherError as exc:
        return None, f"Could not detect herdr.space automatically ({exc.message})"

    return None, "No active herdr.space found; launching without herdr.space label"


def normalize_cli_name(raw_name: Optional[str]) -> Optional[str]:
    if not raw_name:
        return None
    base = Path(raw_name).name.lower()
    aliases = {
        "antigravity": "agy",
        "agy": "agy",
        "pi": "pi",
        "claude": "claude",
        "claude-code": "claude",
        "codex": "codex",
    }
    return aliases.get(base)


def extract_model_from_argv(argv: Any) -> Optional[str]:
    if not isinstance(argv, list):
        return None
    for idx, token in enumerate(argv):
        if token in ("--model", "-m") and idx + 1 < len(argv):
            return str(argv[idx + 1])
        if isinstance(token, str) and token.startswith("--model="):
            return token.split("=", 1)[1]
    return None


def detect_caller_cli_and_model(caller_info: Dict[str, Any]) -> Tuple[str, Optional[str]]:
    """Infer calling CLI and model from caller terminal metadata, defaulting to agy."""
    fg = caller_info.get("foreground") if isinstance(caller_info.get("foreground"), dict) else {}
    fg_argv = fg.get("argv") or caller_info.get("argv")
    cli = normalize_cli_name(fg.get("name"))
    if not cli and isinstance(fg_argv, list) and fg_argv:
        cli = normalize_cli_name(str(fg_argv[0]))
    if not cli:
        cli = normalize_cli_name(os.environ.get("HC_CALLER_CLI")) or "agy"
    model = extract_model_from_argv(fg_argv)
    return cli, model


def list_hc_templates() -> Tuple[List[str], Optional[str]]:
    """Query `hc templates --json` and return template names plus optional warning."""
    try:
        data = run_json_cmd(["hc", "templates", "--json"])
    except LauncherError as exc:
        return [], exc.message

    items = data.get("templates") if isinstance(data, dict) else data
    names: List[str] = []
    if isinstance(items, list):
        for item in items:
            if isinstance(item, str):
                names.append(item)
            elif isinstance(item, dict) and item.get("name"):
                names.append(str(item["name"]))
    return names, None


def match_template(
    role: str,
    explicit_template: Optional[str],
    no_template: bool,
    has_overrides: bool,
) -> Tuple[Optional[str], Optional[str]]:
    """Select an hc template when eligible. Returns (template_name, warning)."""
    if no_template:
        return None, None
    if explicit_template:
        names, warn = list_hc_templates()
        if names and explicit_template not in names:
            raise LauncherError(
                f"Template '{explicit_template}' not found in `hc templates`: {', '.join(names)}",
                exit_code=2,
            )
        return explicit_template, warn
    if has_overrides:
        return None, None

    names, warn = list_hc_templates()
    if not names:
        return None, warn
    for candidate in TEMPLATE_CANDIDATES.get(role, ()):
        if candidate in names:
            return candidate, None
    return None, None


def resolve_prompt_text(prompt: Optional[str], prompt_file: Optional[str]) -> Tuple[str, Optional[str]]:
    """Validate prompt inputs and return (inline_prompt_text, prompt_file_path)."""
    resolved_file: Optional[str] = None
    if prompt_file:
        p = Path(prompt_file).expanduser().resolve()
        if not p.is_file():
            raise LauncherError(f"Prompt file not found: {p}", exit_code=2)
        resolved_file = str(p)

    if prompt and resolved_file:
        if resolved_file in prompt:
            return prompt, resolved_file
        return f"Read and follow {resolved_file}. {prompt}", resolved_file
    if resolved_file:
        return f"Read and execute all instructions in {resolved_file}", resolved_file
    if prompt:
        return prompt, None
    raise LauncherError("Either --prompt or --prompt-file is required", exit_code=2)


def build_cli_command(
    cli: str,
    role: str,
    model: Optional[str],
    effort: Optional[str],
    thinking: Optional[str],
    provider: Optional[str],
    mode: Optional[str],
    prompt_text: str,
    prompt_file: Optional[str],
    keep_session: bool,
) -> List[str]:
    """Assemble safe interactive CLI arguments for agy, pi, claude, or codex."""
    if cli not in SUPPORTED_CLIS:
        raise LauncherError(
            f"Unsupported --cli '{cli}': expected one of {', '.join(SUPPORTED_CLIS)}",
            exit_code=2,
        )

    is_readonly = role in READ_ONLY_ROLES

    if cli == "agy":
        cmd = ["agy"]
        if model:
            cmd.extend(["--model", model])
        if effort:
            if effort not in AGY_EFFORTS:
                raise LauncherError(f"Invalid agy --effort '{effort}': {', '.join(AGY_EFFORTS)}", 2)
            cmd.extend(["--effort", effort])
        if mode:
            if mode not in AGY_MODES:
                raise LauncherError(f"Invalid agy --mode '{mode}': {', '.join(AGY_MODES)}", 2)
            cmd.extend(["--mode", mode])
        elif is_readonly:
            cmd.extend(["--mode", "plan"])
        if thinking or provider:
            eprint("warning: --thinking/--provider are ignored for agy CLI")
        cmd.extend(["-i", prompt_text])
        return cmd

    if cli == "pi":
        cmd = ["pi"]
        if provider:
            cmd.extend(["--provider", provider])
        if model:
            cmd.extend(["--model", model])
        if thinking:
            if thinking not in PI_THINKINGS:
                raise LauncherError(f"Invalid pi --thinking '{thinking}': {', '.join(PI_THINKINGS)}", 2)
            cmd.extend(["--thinking", thinking])
        if effort:
            eprint("warning: --effort is ignored for pi CLI (use --thinking)")
        if mode:
            eprint("warning: --mode is ignored for pi CLI")
        if not keep_session:
            cmd.append("--no-session")
        if is_readonly:
            cmd.extend(["--exclude-tools", "edit,write"])
        cmd.append("--")
        if prompt_file:
            cmd.append(f"@{prompt_file}")
            cmd.append(prompt_text if prompt_text != f"Read and execute all instructions in {prompt_file}" else "Follow the instructions in the attached file.")
        else:
            cmd.append(prompt_text)
        return cmd

    if cli == "claude":
        cmd = ["claude"]
        if model:
            cmd.extend(["--model", model])
        if effort:
            if effort not in CLAUDE_EFFORTS:
                raise LauncherError(f"Invalid claude --effort '{effort}': {', '.join(CLAUDE_EFFORTS)}", 2)
            cmd.extend(["--effort", effort])
        if mode:
            if mode not in CLAUDE_MODES:
                raise LauncherError(f"Invalid claude --permission-mode '{mode}': {', '.join(CLAUDE_MODES)}", 2)
            cmd.extend(["--permission-mode", mode])
        elif is_readonly:
            cmd.extend(["--permission-mode", "plan"])
        if thinking or provider:
            eprint("warning: --thinking/--provider are ignored for claude CLI")
        cmd.append(prompt_text)
        return cmd

    # codex
    cmd = ["codex", "--no-daemon"]
    if model:
        cmd.extend(["--model", model])
    if effort:
        cmd.extend(["-c", f"model_reasoning_effort={effort}"])
    if is_readonly:
        cmd.extend(["--sandbox", "read-only"])
    if thinking or provider or mode:
        eprint("warning: --thinking/--provider/--mode are ignored for codex CLI")
    cmd.append(prompt_text)
    return cmd


def build_task_md(
    task_id: str,
    goal: str,
    scopes: List[str],
    verifies: List[str],
    workdir: str,
    max_rounds: int,
    parent_id: str,
) -> str:
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    scope_lines = "\n".join(f"- {s}" for s in scopes) if scopes else "- <填写允许修改的文件/目录范围及明确排除项>"
    verify_lines = "\n".join(f"- `{v}`" for v in verifies) if verifies else "- `<填写必须实际跑通的验证命令>`"
    run_dir = f"/tmp/hc-{task_id}"
    return (
        f"# Task: {task_id}\n\n"
        f"- task_id: `{task_id}`\n"
        f"- parent_id: `{parent_id}`\n"
        f"- workdir: `{workdir}`\n"
        f"- runtime_dir: `{run_dir}`\n"
        f"- max_rounds: `{max_rounds}`\n"
        f"- created_at: `{now}`\n\n"
        f"## 1. 任务目标\n\n"
        f"{goal}\n\n"
        f"## 2. 允许修改范围与排除项\n\n"
        f"{scope_lines}\n\n"
        f"## 3. 验收命令\n\n"
        f"{verify_lines}\n\n"
        f"## 4. 硬性约束与交接协议\n\n"
        f"- 严禁执行 `git commit`、`git push`、`git worktree add` 或任何分支写操作。\n"
        f"- 严禁 L2（`dev` / `review`）拉起嵌套子代理。\n"
        f"- 严格串行：`dev` 停稳后才允许唤醒 `review` 共享同一工作区。\n"
        f"- 运行产物统一写入 `{run_dir}/`：`dev-r<N>.md`、`review-r<N>.md`、`final.md`。\n"
        f"- 完成或阻塞时执行反向汇报：`hc send <parent_id> \"<状态与一句话摘要>; details in <文件路径>\"`。\n"
    )


def cmd_init(args: argparse.Namespace) -> int:
    if args.max_rounds < 1:
        raise LauncherError("--max-rounds must be >= 1", exit_code=2)
    run_dir = task_dir_for(args.task)
    task_file = run_dir / "task.md"
    if task_file.exists() and not args.force:
        raise LauncherError(
            f"{task_file} already exists (pass --force to overwrite)",
            exit_code=1,
        )

    run_dir.mkdir(parents=True, exist_ok=True)
    workdir = str(Path(args.workdir).expanduser().resolve())
    parent_id = args.parent or os.environ.get("HC_TERMINAL_ID") or "<L0_TERMINAL_ID>"
    goal = args.goal or "<填写冻结后的任务目标与完成标准>"
    content = build_task_md(
        task_id=args.task,
        goal=goal,
        scopes=args.scope or [],
        verifies=args.verify or [],
        workdir=workdir,
        max_rounds=args.max_rounds,
        parent_id=parent_id,
    )
    task_file.write_text(content, encoding="utf-8")

    payload = {
        "task_id": args.task,
        "runtime_dir": str(run_dir),
        "task_file": str(task_file),
        "workdir": workdir,
        "max_rounds": args.max_rounds,
        "parent_id": parent_id,
    }
    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print(f"Initialized task '{args.task}': {task_file}")
    return 0


def cmd_spawn(args: argparse.Namespace) -> int:
    if args.task:
        validate_task_id(args.task)

    name = validate_terminal_name(
        args.name or default_terminal_name(args.role, args.task or "job")
    )
    cwd = str(Path(args.cwd).expanduser().resolve())
    if not Path(cwd).is_dir():
        raise LauncherError(f"Working directory does not exist: {cwd}", exit_code=2)

    prompt_text, prompt_file = resolve_prompt_text(args.prompt, args.prompt_file)
    caller_env_id = os.environ.get("HC_TERMINAL_ID")
    parent_id = args.parent or caller_env_id
    caller_info = get_caller_info(caller_env_id)

    space_id, space_warn = detect_herdr_space(caller_info, args.space, args.no_space)
    if space_warn:
        eprint(f"warning: {space_warn}")

    has_overrides = any([args.cli, args.model, args.effort, args.thinking, args.provider, args.mode])
    template_name, tmpl_warn = match_template(
        role=args.role,
        explicit_template=args.template,
        no_template=args.no_template,
        has_overrides=has_overrides,
    )
    if tmpl_warn and not args.dry_run:
        eprint(f"warning: {tmpl_warn}")

    caller_cli, caller_model = detect_caller_cli_and_model(caller_info)

    if template_name:
        worker_argv = [template_name, prompt_text]
        resolved_cli = f"template:{template_name}"
        resolved_model = None
    else:
        resolved_cli = args.cli or caller_cli
        if args.model:
            resolved_model = args.model
        elif not args.no_inherit_model and resolved_cli == caller_cli and caller_model:
            resolved_model = caller_model
        else:
            resolved_model = None

        worker_argv = build_cli_command(
            cli=resolved_cli,
            role=args.role,
            model=resolved_model,
            effort=args.effort,
            thinking=args.thinking,
            provider=args.provider,
            mode=args.mode,
            prompt_text=prompt_text,
            prompt_file=prompt_file,
            keep_session=args.keep_session,
        )

    hc_cmd: List[str] = ["hc", "run", "--bg", "--json", "--name", name, "--cwd", cwd]
    labels: Dict[str, str] = {"hc.role": args.role}
    if args.task:
        labels["hc.task"] = args.task
    if parent_id:
        labels["hc.parent"] = parent_id
    if space_id:
        labels["herdr.space"] = space_id

    for k, v in labels.items():
        hc_cmd.extend(["--label", f"{k}={v}"])

    if args.parent:
        hc_cmd.extend(["--parent", args.parent])
    if args.outlive_parent:
        hc_cmd.append("--outlive-parent")
    if args.no_notify:
        hc_cmd.append("--no-notify")

    hc_cmd.append("--")
    hc_cmd.extend(worker_argv)

    if args.dry_run:
        if args.json:
            print(
                json.dumps(
                    {
                        "dry_run": True,
                        "name": name,
                        "role": args.role,
                        "task": args.task,
                        "cwd": cwd,
                        "cli": resolved_cli,
                        "model": resolved_model,
                        "labels": labels,
                        "command": hc_cmd,
                        "shell_command": shlex.join(hc_cmd),
                    },
                    ensure_ascii=False,
                    indent=2,
                )
            )
        else:
            print(shlex.join(hc_cmd))
        return 0

    run_data = run_json_cmd(hc_cmd)
    address = str(run_data.get("address") or name)
    detail = get_caller_info(address) or run_data
    first_msg = detail.get("first_message") or run_data.get("first_message")

    result: Dict[str, Any] = {
        "address": address,
        "name": name,
        "role": args.role,
        "task": args.task,
        "cwd": cwd,
        "cli": resolved_cli,
        "model": resolved_model,
        "labels": detail.get("labels") or labels,
        "state": detail.get("state") or run_data.get("state"),
        "first_message": first_msg,
    }

    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        fm_state = "n/a"
        if isinstance(first_msg, dict):
            fm_state = f"sent={first_msg.get('sent')}"
            if first_msg.get("reason"):
                fm_state += f" ({first_msg['reason']})"
        print(
            f"Spawned {args.role}: address={address} name={name} cli={resolved_cli}"
            + (f" model={resolved_model}" if resolved_model else "")
            + (f" space={space_id}" if space_id else "")
            + f" first_message={fm_state}"
        )

    if isinstance(first_msg, dict) and first_msg.get("sent") is False:
        reason = first_msg.get("reason", "unknown")
        eprint(
            f"ERROR: first_message was NOT sent to {address} (reason: {reason}). "
            f"Inspect with `hc read {address}` before resending."
        )
        return 4
    return 0


def list_task_terminals(task_id: str, include_finished: bool) -> List[Dict[str, Any]]:
    validate_task_id(task_id)
    cmd = ["hc", "ls", "--label", f"hc.task={task_id}", "--json"]
    if include_finished:
        cmd.insert(2, "--all")
    data = run_json_cmd(cmd)
    terminals = data.get("terminals") if isinstance(data, dict) else None
    if not isinstance(terminals, list):
        return []
    enriched: List[Dict[str, Any]] = []
    for t in terminals:
        if not isinstance(t, dict):
            continue
        addr = t.get("address")
        detail = get_caller_info(str(addr)) if addr else {}
        labels = detail.get("labels") if isinstance(detail.get("labels"), dict) else {}
        status_obj = detail.get("status") if isinstance(detail.get("status"), dict) else {}
        enriched.append(
            {
                "address": addr,
                "name": t.get("name"),
                "role": labels.get("hc.role") or "-",
                "parent": labels.get("hc.parent") or t.get("parent") or "-",
                "state": detail.get("state") or t.get("state") or "-",
                "status": status_obj.get("state") or t.get("status") or "-",
                "turn": detail.get("turn") if detail.get("turn") is not None else t.get("turn"),
                "first_message": detail.get("first_message"),
                "cwd": detail.get("cwd") or t.get("cwd"),
                "space": labels.get("herdr.space"),
            }
        )
    return enriched


def list_task_artifacts(task_id: str) -> List[str]:
    run_dir = task_dir_for(task_id)
    if not run_dir.is_dir():
        return []
    return sorted(p.name for p in run_dir.iterdir() if p.is_file())


def cmd_status(args: argparse.Namespace) -> int:
    terminals = list_task_terminals(args.task, include_finished=args.all)
    artifacts = list_task_artifacts(args.task)
    run_dir = task_dir_for(args.task)

    if args.json:
        print(
            json.dumps(
                {
                    "task_id": args.task,
                    "runtime_dir": str(run_dir) if run_dir.is_dir() else None,
                    "artifacts": artifacts,
                    "terminals": terminals,
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0

    print(f"Task: {args.task}")
    if run_dir.is_dir():
        print(f"Runtime dir: {run_dir} ({', '.join(artifacts) if artifacts else 'empty'})")
    else:
        print(f"Runtime dir: {run_dir} (not created)")

    if not terminals:
        print("Terminals: none")
        return 0

    headers = ("ADDR", "NAME", "ROLE", "STATE", "STATUS", "TURN", "PARENT", "CWD")
    rows = [
        (
            str(t.get("address") or "-"),
            str(t.get("name") or "-"),
            str(t.get("role") or "-"),
            str(t.get("state") or "-"),
            str(t.get("status") or "-"),
            str(t.get("turn") if t.get("turn") is not None else "-"),
            str(t.get("parent") or "-"),
            str(t.get("cwd") or "-"),
        )
        for t in terminals
    ]
    widths = [max(len(h), *(len(r[i]) for r in rows)) for i, h in enumerate(headers)]
    fmt = "  ".join(f"{{:<{w}}}" for w in widths)
    print(fmt.format(*headers))
    for row in rows:
        print(fmt.format(*row))
    return 0


def cmd_cleanup(args: argparse.Namespace) -> int:
    if args.clean_dir and args.role:
        raise LauncherError(
            "--clean-dir cannot be combined with --role (shared artifacts may still be in use)",
            exit_code=2,
        )

    self_id = os.environ.get("HC_TERMINAL_ID")
    terminals = list_task_terminals(args.task, include_finished=True)
    if args.role:
        terminals = [t for t in terminals if t.get("role") == args.role]

    targets: List[Dict[str, Any]] = []
    skipped_self = False
    for t in terminals:
        if self_id and t.get("address") == self_id:
            skipped_self = True
            continue
        targets.append(t)

    # Kill L2 workers before L1 coordinator to avoid cascading race errors
    targets.sort(key=lambda t: ROLE_CLEANUP_ORDER.get(str(t.get("role")), 99))

    run_dir = task_dir_for(args.task)
    will_clean_dir = bool(args.clean_dir and run_dir.is_dir())

    actions: List[Dict[str, Any]] = []
    for t in targets:
        addr = str(t["address"])
        is_live = t.get("state") == "live"
        cmds = ([[ "hc", "kill", addr ], [ "hc", "rm", addr ]]) if is_live else ([[ "hc", "rm", addr ]])
        actions.append(
            {
                "address": addr,
                "name": t.get("name"),
                "role": t.get("role"),
                "state": t.get("state"),
                "commands": [shlex.join(c) for c in cmds],
            }
        )

    if args.dry_run:
        if args.json:
            print(
                json.dumps(
                    {
                        "dry_run": True,
                        "task_id": args.task,
                        "skipped_self": skipped_self,
                        "targets": actions,
                        "clean_dir": str(run_dir) if will_clean_dir else None,
                    },
                    ensure_ascii=False,
                    indent=2,
                )
            )
        else:
            if not actions and not will_clean_dir:
                print(f"Nothing to clean up for task '{args.task}'.")
            for act in actions:
                print(
                    f"[dry-run] {act['address']} ({act['name'] or '-'}, role={act['role']}, state={act['state']}): "
                    + " && ".join(act["commands"])
                )
            if will_clean_dir:
                print(f"[dry-run] remove directory {run_dir}")
        return 0

    errors: List[str] = []
    cleaned: List[str] = []
    for act in actions:
        addr = act["address"]
        try:
            if act["state"] == "live":
                run_cmd(["hc", "kill", addr], check=True)
            rm_proc = run_cmd(["hc", "rm", addr], check=False)
            if rm_proc.returncode not in (0, 3):  # 3 = not_found (may already auto-rm with parent)
                detail = rm_proc.stderr.strip() or rm_proc.stdout.strip()
                errors.append(f"hc rm {addr}: {detail}")
            else:
                cleaned.append(addr)
        except LauncherError as exc:
            errors.append(exc.message)

    removed_dir: Optional[str] = None
    if will_clean_dir:
        shutil.rmtree(run_dir)
        removed_dir = str(run_dir)

    if args.json:
        print(
            json.dumps(
                {
                    "task_id": args.task,
                    "cleaned": cleaned,
                    "skipped_self": skipped_self,
                    "removed_dir": removed_dir,
                    "errors": errors,
                },
                ensure_ascii=False,
                indent=2,
            )
        )
    else:
        print(f"Cleaned terminals for task '{args.task}': {', '.join(cleaned) if cleaned else 'none'}")
        if removed_dir:
            print(f"Removed directory: {removed_dir}")
        if skipped_self:
            print(f"Skipped caller terminal: {self_id}")
        for err in errors:
            eprint(f"warning: {err}")

    return 1 if errors else 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="hc-subagent.py",
        description="Manage hc-subagent workflows (init, spawn, status, cleanup).",
    )
    sub = parser.add_subparsers(dest="subcommand", required=True)

    # init
    p_init = sub.add_parser("init", help="Initialize /tmp/hc-<task-id>/ and task.md skeleton")
    p_init.add_argument("--task", required=True, help="Task ID (e.g. auth-fix)")
    p_init.add_argument("--goal", help="Frozen task goal")
    p_init.add_argument("--scope", action="append", help="Allowed file/dir scope (repeatable)")
    p_init.add_argument("--verify", action="append", help="Required verification command (repeatable)")
    p_init.add_argument("--workdir", default=".", help="Workspace directory (default: current dir)")
    p_init.add_argument("--max-rounds", type=int, default=3, help="Max coord iterations (default: 3)")
    p_init.add_argument("--parent", help="L0 parent terminal ID (default: $HC_TERMINAL_ID)")
    p_init.add_argument("--force", action="store_true", help="Overwrite existing task.md")
    p_init.add_argument("--json", action="store_true", help="Output JSON")
    p_init.set_defaults(func=cmd_init)

    # spawn
    p_spawn = sub.add_parser("spawn", help="Launch a coord/dev/review/fix terminal via hc run --bg")
    p_spawn.add_argument("--role", required=True, choices=SUPPORTED_ROLES, help="Worker role")
    p_spawn.add_argument("--task", help="Task ID for hc.task label and default naming")
    p_spawn.add_argument("--name", help="Terminal name (1-32 chars [a-z0-9_-])")
    p_spawn.add_argument("--cwd", default=".", help="Working directory (default: current dir)")
    p_spawn.add_argument("--prompt", help="Initial prompt text")
    p_spawn.add_argument("--prompt-file", help="Path to instruction file")
    p_spawn.add_argument("--cli", choices=SUPPORTED_CLIS, help="Override CLI (default: inherit caller)")
    p_spawn.add_argument("--model", help="Override model ID")
    p_spawn.add_argument("--effort", help="Reasoning effort (agy/claude/codex)")
    p_spawn.add_argument("--thinking", help="Thinking level (pi)")
    p_spawn.add_argument("--provider", help="Provider name (pi)")
    p_spawn.add_argument("--mode", help="Execution mode (agy --mode / claude --permission-mode)")
    p_spawn.add_argument("--template", help="Explicit hc template name")
    p_spawn.add_argument("--no-template", action="store_true", help="Disable auto-matching hc templates")
    p_spawn.add_argument("--no-inherit-model", action="store_true", help="Do not inherit caller --model")
    p_spawn.add_argument("--keep-session", action="store_true", help="Do not pass --no-session to pi")
    p_spawn.add_argument("--space", help="Explicit herdr.space ID")
    p_spawn.add_argument("--no-space", action="store_true", help="Omit herdr.space label")
    p_spawn.add_argument("--parent", help="Override parent terminal ID / hc.parent label")
    p_spawn.add_argument("--outlive-parent", action="store_true", help="Pass --outlive-parent to hc run")
    p_spawn.add_argument("--no-notify", action="store_true", help="Pass --no-notify to hc run")
    p_spawn.add_argument("--dry-run", action="store_true", help="Print resolved hc command without running")
    p_spawn.add_argument("--json", action="store_true", help="Output JSON")
    p_spawn.set_defaults(func=cmd_spawn)

    # status
    p_status = sub.add_parser("status", help="List terminals and artifacts for a task")
    p_status.add_argument("--task", required=True, help="Task ID")
    p_status.add_argument("--all", action="store_true", help="Include finished terminals")
    p_status.add_argument("--json", action="store_true", help="Output JSON")
    p_status.set_defaults(func=cmd_status)

    # cleanup
    p_clean = sub.add_parser("cleanup", help="Kill/rm terminals for a task")
    p_clean.add_argument("--task", required=True, help="Task ID")
    p_clean.add_argument("--role", choices=SUPPORTED_ROLES, help="Only clean terminals of this role")
    p_clean.add_argument("--clean-dir", action="store_true", help="Also delete /tmp/hc-<task-id>/")
    p_clean.add_argument("--dry-run", action="store_true", help="Preview cleanup actions without executing")
    p_clean.add_argument("--json", action="store_true", help="Output JSON")
    p_clean.set_defaults(func=cmd_cleanup)

    return parser


def main(argv: Optional[List[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except LauncherError as exc:
        eprint(f"error: {exc.message}")
        return exc.exit_code


if __name__ == "__main__":
    sys.exit(main())
