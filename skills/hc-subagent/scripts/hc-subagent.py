#!/usr/bin/env python3
"""Lightweight zero-dependency launcher for hc-subagent workflows.

Supports:
  - init:    Initialize <repo>/.hc-runs/<task-id>/ (fallback /tmp/hc-runs/<task-id>/)
             with task.md skeleton and meta.json
  - spawn:   Detect herdr.space, match hc templates or build safe CLI args,
             attach standard hc.* / herdr.space labels, launch via hc run --bg,
             and verify first_message.sent
  - status:  List terminals filtered by hc.task=<task-id> and runtime artifacts
  - cleanup: Safely kill/rm task terminals (and optionally clean runtime dir)
  - list:    List managed run directories across project (.hc-runs/) and /tmp/hc-runs/
  - prune:   Safely remove orphan run directories with no live hc terminals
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
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

SUPPORTED_CLIS = ("agy", "pi", "claude", "codex")
SUPPORTED_ROLES = ("coord", "dev", "review", "fix")
READ_ONLY_ROLES = ("review",)
TEMPLATE_CANDIDATES: Dict[str, Tuple[str, ...]] = {
    "review": ("reviewer", "review"),
    "dev": ("dev", "implementer"),
    "fix": ("fix", "implementer"),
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

KNOWN_AGY_EFFORTS = ("none", "low", "medium", "high", "xhigh", "max")
KNOWN_AGY_MODES = ("accept-edits", "auto", "plan")
KNOWN_PI_THINKINGS = ("off", "minimal", "low", "medium", "high", "xhigh", "max")
KNOWN_CLAUDE_EFFORTS = ("low", "medium", "high", "xhigh", "max")
KNOWN_CLAUDE_MODES = (
    "acceptEdits",
    "auto",
    "bypassPermissions",
    "manual",
    "dontAsk",
    "plan",
)

PROJECT_RUNS_DIRNAME = ".hc-runs"
META_FILENAME = "meta.json"
LIST_SCOPES = ("all", "project", "tmp")
DEFAULT_CONFIG_PATH = Path("~/.config/hc-subagent/config.json")
KNOWN_CONFIG_KEYS = ("default_cli", "template_candidates", "cli_overrides", "no_space")
KNOWN_CLI_OVERRIDE_KEYS = ("base_args", "readonly_args")


def get_tmp_runs_root() -> Path:
    """Resolve the non-Git temp runs container, honoring HC_SUBAGENT_TMP_ROOT."""
    override = os.environ.get("HC_SUBAGENT_TMP_ROOT")
    if override and override.strip():
        return Path(override.strip()).expanduser().resolve()
    return Path(tempfile.gettempdir()) / "hc-runs"


TMP_RUNS_ROOT = get_tmp_runs_root()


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


def detect_git_main_root(workdir: Path) -> Optional[Path]:
    """Return the main Git repository root (shared across all worktrees), or None."""
    if not workdir.exists():
        return None
    try:
        proc = subprocess.run(
            ["git", "-C", str(workdir), "rev-parse", "--git-common-dir"],
            capture_output=True,
            text=True,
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

    # Fallback for non-standard git dir layouts (excluding bare repos)
    try:
        top = subprocess.run(
            ["git", "-C", str(workdir), "rev-parse", "--show-toplevel"],
            capture_output=True,
            text=True,
        )
    except OSError:
        return None
    if top.returncode == 0 and top.stdout.strip():
        return Path(top.stdout.strip()).resolve()
    return None


def resolve_task_dir(
    task_id: str,
    workdir: Optional[str] = None,
    explicit_run_dir: Optional[str] = None,
) -> Tuple[Path, str, Optional[Path]]:
    """Resolve the runtime directory for a task.

    Priority:
      1. --run-dir or $HC_SUBAGENT_RUN_DIR (exact directory)
      2. $HC_SUBAGENT_RUNS_ROOT/<task-id>
      3. <git-main-repo-root>/.hc-runs/<task-id> (shared across worktrees)
      4. $HC_SUBAGENT_TMP_ROOT/<task-id> or <tempdir>/hc-runs/<task-id> (non-Git fallback)

    Returns (run_dir, scope, repo_root).
    """
    validate_task_id(task_id)
    wd = Path(workdir or ".").expanduser().resolve()
    repo_root = detect_git_main_root(wd)

    run_dir_override = explicit_run_dir or os.environ.get("HC_SUBAGENT_RUN_DIR")
    if run_dir_override:
        return Path(run_dir_override).expanduser().resolve(), "custom", repo_root

    runs_root_override = os.environ.get("HC_SUBAGENT_RUNS_ROOT")
    if runs_root_override:
        return (
            Path(runs_root_override).expanduser().resolve() / task_id,
            "custom",
            repo_root,
        )

    if repo_root is not None:
        return repo_root / PROJECT_RUNS_DIRNAME / task_id, "project", repo_root
    return get_tmp_runs_root() / task_id, "tmp", None


def resolve_existing_task_dir(
    task_id: str,
    workdir: Optional[str] = None,
    explicit_run_dir: Optional[str] = None,
) -> Tuple[Path, str, Optional[Path]]:
    """Resolve an existing task runtime dir, falling back to /tmp/hc-runs and legacy /tmp/hc-*."""
    run_dir, scope, repo_root = resolve_task_dir(
        task_id, workdir=workdir, explicit_run_dir=explicit_run_dir
    )
    if (
        explicit_run_dir
        or os.environ.get("HC_SUBAGENT_RUN_DIR")
        or os.environ.get("HC_SUBAGENT_RUNS_ROOT")
    ):
        return run_dir, scope, repo_root
    if run_dir.is_dir():
        return run_dir, scope, repo_root

    tmp_cand = get_tmp_runs_root() / task_id
    if tmp_cand != run_dir and tmp_cand.is_dir():
        return tmp_cand, "tmp", repo_root

    legacy_runs_cand = Path("/tmp") / "hc-runs" / task_id
    if (
        legacy_runs_cand != run_dir
        and legacy_runs_cand != tmp_cand
        and legacy_runs_cand.is_dir()
    ):
        return legacy_runs_cand, "tmp", repo_root

    legacy_cand = Path("/tmp") / f"hc-{task_id}"
    if legacy_cand.is_dir():
        return legacy_cand, "tmp-legacy", repo_root

    return run_dir, scope, repo_root


def assert_safe_rmtree_target(target: Path) -> None:
    """Prevent accidental deletion of root, home, temp dirs, /tmp, or container directories."""
    resolved = target.resolve()
    forbidden = {
        Path("/").resolve(),
        Path.home().resolve(),
        Path("/tmp").resolve(),
        Path("/tmp/hc-runs").resolve(),
        Path(tempfile.gettempdir()).resolve(),
        (Path(tempfile.gettempdir()) / "hc-runs").resolve(),
        get_tmp_runs_root().resolve(),
    }
    if resolved in forbidden or resolved.name == PROJECT_RUNS_DIRNAME:
        raise LauncherError(
            f"Refusing to remove protected directory: {resolved}", exit_code=2
        )


def read_task_meta(run_dir: Path) -> Dict[str, Any]:
    meta_path = run_dir / META_FILENAME
    if not meta_path.is_file():
        return {}
    try:
        data = json.loads(meta_path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def parse_iso_timestamp(raw: Optional[str]) -> Optional[datetime]:
    if not raw or not isinstance(raw, str):
        return None
    text = raw.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def format_age(age_days: float) -> str:
    if age_days < 0:
        age_days = 0.0
    if age_days < 1.0 / 24.0:
        mins = max(1, int(age_days * 24 * 60))
        return f"{mins}m"
    if age_days < 1.0:
        return f"{age_days * 24:.1f}h"
    return f"{age_days:.1f}d"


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
        detail = (
            proc.stderr.strip() or proc.stdout.strip() or f"exit code {proc.returncode}"
        )
        raise LauncherError(
            f"{' '.join(cmd)} failed: {detail}", exit_code=proc.returncode
        )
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


def parse_env_bool(var_name: str) -> Optional[bool]:
    """Parse a boolean environment variable; warn and return None if unrecognized."""
    raw = os.environ.get(var_name)
    if raw is None or not raw.strip():
        return None
    lowered = raw.strip().lower()
    if lowered in ("1", "true", "yes", "on"):
        return True
    if lowered in ("0", "false", "no", "off"):
        return False
    eprint(
        f"warning: invalid boolean {var_name}='{raw}' "
        "(expected 1/0/true/false/yes/no/on/off); ignoring"
    )
    return None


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


def _validate_str_list(value: Any, field_name: str) -> List[str]:
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise LauncherError(
            f"Invalid config field '{field_name}': expected list of strings",
            exit_code=2,
        )
    return list(value)


def load_config(explicit_config: Optional[str] = None) -> Dict[str, Any]:
    """Load and validate optional zero-dependency JSON configuration.

    Path priority:
      1. --config <path>
      2. $HC_SUBAGENT_CONFIG (when non-empty)
      3. ~/.config/hc-subagent/config.json (silently ignored if missing)
    """
    env_config = os.environ.get("HC_SUBAGENT_CONFIG")
    if explicit_config is not None:
        if not explicit_config.strip():
            raise LauncherError("Invalid --config: path must not be empty", exit_code=2)
        config_path = Path(explicit_config.strip()).expanduser()
        is_explicit = True
    elif env_config and env_config.strip():
        config_path = Path(env_config.strip()).expanduser()
        is_explicit = True
    else:
        config_path = DEFAULT_CONFIG_PATH.expanduser()
        is_explicit = False

    if not config_path.exists():
        if is_explicit:
            raise LauncherError(f"Config file not found: {config_path}", exit_code=2)
        return {}

    try:
        raw_text = config_path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise LauncherError(
            f"Failed to read config file {config_path}: {exc}", exit_code=2
        ) from exc

    try:
        data = json.loads(raw_text)
    except json.JSONDecodeError as exc:
        raise LauncherError(
            f"Invalid JSON in config file {config_path}: {exc}", exit_code=2
        ) from exc

    if not isinstance(data, dict):
        raise LauncherError(
            f"Invalid config file {config_path}: top-level value must be a JSON object",
            exit_code=2,
        )

    for key in data:
        if key not in KNOWN_CONFIG_KEYS:
            eprint(f"warning: unknown config key '{key}' in {config_path}; ignoring")

    validated: Dict[str, Any] = {}

    if "default_cli" in data:
        raw_cli = data["default_cli"]
        if not isinstance(raw_cli, str):
            raise LauncherError(
                "Invalid config field 'default_cli': expected string", exit_code=2
            )
        validated["default_cli"] = raw_cli

    if "no_space" in data:
        raw_no_space = data["no_space"]
        if not isinstance(raw_no_space, bool):
            raise LauncherError(
                "Invalid config field 'no_space': expected boolean", exit_code=2
            )
        validated["no_space"] = raw_no_space

    if "template_candidates" in data:
        raw_tc = data["template_candidates"]
        if not isinstance(raw_tc, dict):
            raise LauncherError(
                "Invalid config field 'template_candidates': expected object mapping role to list of strings",
                exit_code=2,
            )
        tc: Dict[str, List[str]] = {}
        for role_key, cand_list in raw_tc.items():
            if role_key not in SUPPORTED_ROLES:
                eprint(
                    f"warning: unknown role '{role_key}' in config template_candidates "
                    f"(supported: {', '.join(SUPPORTED_ROLES)})"
                )
            tc[str(role_key)] = _validate_str_list(
                cand_list, f"template_candidates.{role_key}"
            )
        validated["template_candidates"] = tc

    if "cli_overrides" in data:
        raw_co = data["cli_overrides"]
        if not isinstance(raw_co, dict):
            raise LauncherError(
                "Invalid config field 'cli_overrides': expected object mapping CLI name to override object",
                exit_code=2,
            )
        co: Dict[str, Dict[str, List[str]]] = {}
        for cli_key, override_obj in raw_co.items():
            if not isinstance(override_obj, dict):
                raise LauncherError(
                    f"Invalid config field 'cli_overrides.{cli_key}': expected object",
                    exit_code=2,
                )
            if cli_key not in SUPPORTED_CLIS:
                eprint(
                    f"warning: unknown CLI '{cli_key}' in config cli_overrides "
                    f"(supported: {', '.join(SUPPORTED_CLIS)})"
                )
            entry: Dict[str, List[str]] = {}
            for sub_key, sub_val in override_obj.items():
                if sub_key not in KNOWN_CLI_OVERRIDE_KEYS:
                    eprint(
                        f"warning: unknown key 'cli_overrides.{cli_key}.{sub_key}' in config; ignoring"
                    )
                    continue
                entry[sub_key] = _validate_str_list(
                    sub_val, f"cli_overrides.{cli_key}.{sub_key}"
                )
            co[str(cli_key)] = entry
        validated["cli_overrides"] = co

    return validated


def detect_caller_cli_and_model(
    caller_info: Dict[str, Any],
    fallback: bool = True,
    config_default_cli: Optional[str] = None,
) -> Tuple[Optional[str], Optional[str]]:
    """Infer calling CLI and model from caller terminal metadata.

    When fallback=True (default), falls back to HC_DEFAULT_CLI > config.default_cli > 'agy'
    with a stderr warning if the caller CLI cannot be detected.
    When fallback=False, returns (None, model) without warning or fallback.
    """
    fg = (
        caller_info.get("foreground")
        if isinstance(caller_info.get("foreground"), dict)
        else {}
    )
    fg_argv = fg.get("argv") or caller_info.get("argv")
    cli = normalize_cli_name(fg.get("name"))
    if not cli and isinstance(fg_argv, list) and fg_argv:
        cli = normalize_cli_name(str(fg_argv[0]))
    if not cli:
        cli = normalize_cli_name(os.environ.get("HC_CALLER_CLI"))
    if not cli and fallback:
        raw_default = os.environ.get("HC_DEFAULT_CLI")
        if raw_default and raw_default.strip():
            normalized_default = normalize_cli_name(raw_default.strip())
            if normalized_default:
                cli = normalized_default
                eprint(
                    f"warning: could not detect caller CLI from terminal metadata or HC_CALLER_CLI; "
                    f"falling back to HC_DEFAULT_CLI='{cli}'"
                )
            else:
                eprint(
                    f"warning: invalid HC_DEFAULT_CLI='{raw_default}'; "
                    f"trying next fallback"
                )
        if not cli and config_default_cli and config_default_cli.strip():
            normalized_cfg = normalize_cli_name(config_default_cli.strip())
            if normalized_cfg:
                cli = normalized_cfg
                eprint(
                    f"warning: could not detect caller CLI from terminal metadata or HC_CALLER_CLI; "
                    f"falling back to config.default_cli='{cli}'"
                )
            else:
                eprint(
                    f"warning: invalid config.default_cli='{config_default_cli}'; "
                    f"could not detect caller CLI, falling back to default 'agy'"
                )
        if not cli:
            cli = "agy"
            if not (raw_default and raw_default.strip()) and not (
                config_default_cli and config_default_cli.strip()
            ):
                eprint(
                    "warning: could not detect caller CLI from terminal metadata or HC_CALLER_CLI; "
                    "falling back to default 'agy'"
                )
            elif (raw_default and raw_default.strip()) and not (
                config_default_cli and config_default_cli.strip()
            ):
                eprint(
                    "warning: could not detect caller CLI, falling back to default 'agy'"
                )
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
    template_candidates: Optional[Dict[str, List[str]]] = None,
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

    candidates: Tuple[str, ...]
    if template_candidates is not None and role in template_candidates:
        candidates = tuple(template_candidates[role])
    else:
        candidates = TEMPLATE_CANDIDATES.get(role, ())
    if not candidates:
        return None, None

    names, warn = list_hc_templates()
    if not names:
        return None, warn
    for candidate in candidates:
        if candidate in names:
            return candidate, None
    return (
        None,
        f"No matching hc template for role '{role}' (available: {', '.join(names)})",
    )


def resolve_prompt_text(
    prompt: Optional[str], prompt_file: Optional[str]
) -> Tuple[str, Optional[str]]:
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
    no_session: bool = False,
    cli_override: Optional[Dict[str, List[str]]] = None,
    extra_args: Optional[List[str]] = None,
) -> List[str]:
    """Assemble safe interactive CLI arguments for agy, pi, claude, or codex."""
    if cli not in SUPPORTED_CLIS:
        raise LauncherError(
            f"Unsupported --cli '{cli}': expected one of {', '.join(SUPPORTED_CLIS)}",
            exit_code=2,
        )

    is_readonly = role in READ_ONLY_ROLES
    override = cli_override or {}
    has_readonly_override = "readonly_args" in override
    readonly_override = override.get("readonly_args", [])
    extras = list(extra_args or [])

    if "base_args" in override:
        base_args = list(override["base_args"])
    elif cli == "codex":
        base_args = ["--no-daemon"]
    else:
        base_args = []

    if cli == "agy":
        cmd = ["agy", *base_args]
        if model:
            cmd.extend(["--model", model])
        if effort:
            if effort not in KNOWN_AGY_EFFORTS:
                eprint(
                    f"warning: unknown agy --effort '{effort}' "
                    f"(known: {', '.join(KNOWN_AGY_EFFORTS)}); passing through"
                )
            cmd.extend(["--effort", effort])
        if mode:
            if mode not in KNOWN_AGY_MODES:
                eprint(
                    f"warning: unknown agy --mode '{mode}' "
                    f"(known: {', '.join(KNOWN_AGY_MODES)}); passing through"
                )
            cmd.extend(["--mode", mode])
        elif is_readonly:
            cmd.extend(
                readonly_override if has_readonly_override else ["--mode", "plan"]
            )
        if thinking or provider:
            eprint("warning: --thinking/--provider are ignored for agy CLI")
        cmd.extend(extras)
        cmd.extend(["-i", prompt_text])
        return cmd

    if cli == "pi":
        cmd = ["pi", *base_args]
        if provider:
            cmd.extend(["--provider", provider])
        if model:
            cmd.extend(["--model", model])
        if thinking:
            if thinking not in KNOWN_PI_THINKINGS:
                eprint(
                    f"warning: unknown pi --thinking '{thinking}' "
                    f"(known: {', '.join(KNOWN_PI_THINKINGS)}); passing through"
                )
            cmd.extend(["--thinking", thinking])
        if effort:
            eprint("warning: --effort is ignored for pi CLI (use --thinking)")
        if mode:
            eprint("warning: --mode is ignored for pi CLI")
        if no_session:
            cmd.append("--no-session")
        if is_readonly:
            if has_readonly_override and not mode:
                cmd.extend(readonly_override)
            else:
                cmd.extend(["--exclude-tools", "edit,write"])
        cmd.extend(extras)
        cmd.append("--")
        if prompt_file:
            cmd.append(f"@{prompt_file}")
            cmd.append(
                prompt_text
                if prompt_text != f"Read and execute all instructions in {prompt_file}"
                else "Follow the instructions in the attached file."
            )
        else:
            cmd.append(prompt_text)
        return cmd

    if cli == "claude":
        cmd = ["claude", *base_args]
        if model:
            cmd.extend(["--model", model])
        if effort:
            if effort not in KNOWN_CLAUDE_EFFORTS:
                eprint(
                    f"warning: unknown claude --effort '{effort}' "
                    f"(known: {', '.join(KNOWN_CLAUDE_EFFORTS)}); passing through"
                )
            cmd.extend(["--effort", effort])
        if mode:
            if mode not in KNOWN_CLAUDE_MODES:
                eprint(
                    f"warning: unknown claude --permission-mode '{mode}' "
                    f"(known: {', '.join(KNOWN_CLAUDE_MODES)}); passing through"
                )
            cmd.extend(["--permission-mode", mode])
        elif is_readonly:
            cmd.extend(
                readonly_override
                if has_readonly_override
                else ["--permission-mode", "plan"]
            )
        if thinking or provider:
            eprint("warning: --thinking/--provider are ignored for claude CLI")
        cmd.extend(extras)
        cmd.append(prompt_text)
        return cmd

    # codex
    cmd = ["codex", *base_args]
    if model:
        cmd.extend(["--model", model])
    if effort:
        cmd.extend(["-c", f"model_reasoning_effort={effort}"])
    if is_readonly:
        if has_readonly_override and not mode:
            cmd.extend(readonly_override)
        else:
            cmd.extend(["--sandbox", "read-only"])
    if thinking or provider or mode:
        eprint("warning: --thinking/--provider/--mode are ignored for codex CLI")
    cmd.extend(extras)
    cmd.append(prompt_text)
    return cmd


def build_task_md(
    task_id: str,
    goal: str,
    scopes: List[str],
    verifies: List[str],
    workdir: str,
    run_dir: str,
    max_rounds: int,
    parent_id: str,
    created_at: str,
) -> str:
    scope_lines = (
        "\n".join(f"- {s}" for s in scopes)
        if scopes
        else "- <填写允许修改的文件/目录范围及明确排除项>"
    )
    verify_lines = (
        "\n".join(f"- `{v}`" for v in verifies)
        if verifies
        else "- `<填写必须实际跑通的验证命令>`"
    )
    return (
        f"# Task: {task_id}\n\n"
        f"- task_id: `{task_id}`\n"
        f"- parent_id: `{parent_id}`\n"
        f"- workdir: `{workdir}`\n"
        f"- runtime_dir: `{run_dir}`\n"
        f"- max_rounds: `{max_rounds}`\n"
        f"- created_at: `{created_at}`\n\n"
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
        f'- 完成或阻塞时执行反向汇报：`hc send <parent_id> "<状态与一句话摘要>; details in <文件路径>"`。\n'
    )


def cmd_init(args: argparse.Namespace) -> int:
    if args.max_rounds < 1:
        raise LauncherError("--max-rounds must be >= 1", exit_code=2)
    workdir = str(Path(args.workdir).expanduser().resolve())
    run_dir, scope, repo_root = resolve_task_dir(
        args.task,
        workdir=workdir,
        explicit_run_dir=args.run_dir,
    )
    task_file = run_dir / "task.md"
    meta_file = run_dir / META_FILENAME
    if task_file.exists() and not args.force:
        raise LauncherError(
            f"{task_file} already exists (pass --force to overwrite)",
            exit_code=1,
        )

    run_dir.mkdir(parents=True, exist_ok=True)
    parent_id = args.parent or os.environ.get("HC_TERMINAL_ID") or "<L0_TERMINAL_ID>"
    goal = args.goal or "<填写冻结后的任务目标与完成标准>"
    created_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    content = build_task_md(
        task_id=args.task,
        goal=goal,
        scopes=args.scope or [],
        verifies=args.verify or [],
        workdir=workdir,
        run_dir=str(run_dir),
        max_rounds=args.max_rounds,
        parent_id=parent_id,
        created_at=created_at,
    )
    task_file.write_text(content, encoding="utf-8")

    project_name = repo_root.name if repo_root else Path(workdir).name
    meta_payload = {
        "task_id": args.task,
        "runtime_dir": str(run_dir),
        "scope": scope,
        "project": project_name,
        "repo_root": str(repo_root) if repo_root else None,
        "workdir": workdir,
        "parent_id": parent_id,
        "max_rounds": args.max_rounds,
        "created_at": created_at,
    }
    meta_file.write_text(
        json.dumps(meta_payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )

    payload = {
        **meta_payload,
        "task_file": str(task_file),
        "meta_file": str(meta_file),
    }
    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print(f"Initialized task '{args.task}' ({scope}): {task_file}")
    return 0


def cmd_spawn(args: argparse.Namespace) -> int:
    if args.task:
        validate_task_id(args.task)
    if args.space is not None and args.no_space:
        raise LauncherError(
            "--space and --no-space cannot be combined", exit_code=2
        )

    name = validate_terminal_name(
        args.name or default_terminal_name(args.role, args.task or "job")
    )
    cwd = str(Path(args.cwd).expanduser().resolve())
    if not Path(cwd).is_dir():
        raise LauncherError(f"Working directory does not exist: {cwd}", exit_code=2)

    prompt_text, prompt_file = resolve_prompt_text(args.prompt, args.prompt_file)
    config = load_config(args.config)
    extra_args = list(args.extra_arg or [])
    caller_env_id = os.environ.get("HC_TERMINAL_ID")
    parent_id = args.parent or caller_env_id
    caller_info = get_caller_info(caller_env_id)

    if args.no_space:
        effective_no_space = True
    elif args.space:
        effective_no_space = False
    else:
        env_no_space = parse_env_bool("HC_SUBAGENT_NO_SPACE")
        if env_no_space is not None:
            effective_no_space = env_no_space
        else:
            effective_no_space = bool(config.get("no_space", True))

    space_id, space_warn = detect_herdr_space(
        caller_info, args.space, effective_no_space
    )
    if space_warn:
        eprint(f"warning: {space_warn}")

    has_overrides = any(
        [
            args.cli,
            args.model,
            args.effort,
            args.thinking,
            args.provider,
            args.mode,
            extra_args,
        ]
    )
    template_name, tmpl_warn = match_template(
        role=args.role,
        explicit_template=args.template,
        no_template=args.no_template,
        has_overrides=has_overrides,
        template_candidates=config.get("template_candidates"),
    )
    if tmpl_warn:
        eprint(f"warning: {tmpl_warn}")

    if template_name:
        if extra_args:
            eprint("warning: --extra-arg is ignored when --template is specified")
        worker_argv = [template_name, prompt_text]
        resolved_cli = f"template:{template_name}"
        resolved_model = None
    else:
        caller_cli, caller_model = detect_caller_cli_and_model(
            caller_info,
            fallback=not bool(args.cli),
            config_default_cli=config.get("default_cli"),
        )
        resolved_cli = args.cli or caller_cli
        if args.model:
            resolved_model = args.model
        elif (
            not args.no_inherit_model
            and caller_cli
            and resolved_cli == caller_cli
            and caller_model
        ):
            resolved_model = caller_model
        else:
            resolved_model = None

        cli_overrides = config.get("cli_overrides") or {}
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
            no_session=args.no_session,
            cli_override=cli_overrides.get(resolved_cli),
            extra_args=extra_args,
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
        status_obj = (
            detail.get("status") if isinstance(detail.get("status"), dict) else {}
        )
        enriched.append(
            {
                "address": addr,
                "name": t.get("name"),
                "role": labels.get("hc.role") or "-",
                "parent": labels.get("hc.parent") or t.get("parent") or "-",
                "state": detail.get("state") or t.get("state") or "-",
                "status": status_obj.get("state") or t.get("status") or "-",
                "turn": detail.get("turn")
                if detail.get("turn") is not None
                else t.get("turn"),
                "first_message": detail.get("first_message"),
                "cwd": detail.get("cwd") or t.get("cwd"),
                "space": labels.get("herdr.space"),
            }
        )
    return enriched


def list_task_artifacts(run_dir: Path) -> List[str]:
    if not run_dir.is_dir():
        return []
    return sorted(p.name for p in run_dir.iterdir() if p.is_file())


def check_artifact_warnings(artifacts: List[str]) -> List[str]:
    """Check deterministic handoff invariants (e.g. dev-rN/review-rN paired with prompt-rN)."""
    artifact_set = set(artifacts)
    warnings: List[str] = []
    for name in artifacts:
        m = re.match(r"^(dev|review)-r(\d+)\.md$", name)
        if not m:
            continue
        role, round_num = m.group(1), m.group(2)
        expected_prompt = f"{role}-prompt-r{round_num}.md"
        if expected_prompt not in artifact_set:
            warnings.append(f"missing {expected_prompt} for {name}")
    return warnings


def cmd_status(args: argparse.Namespace) -> int:
    run_dir, scope, _ = resolve_existing_task_dir(
        args.task,
        workdir=args.workdir,
        explicit_run_dir=args.run_dir,
    )
    terminals = list_task_terminals(args.task, include_finished=args.all)
    artifacts = list_task_artifacts(run_dir)
    artifact_warnings = check_artifact_warnings(artifacts)
    meta = read_task_meta(run_dir)

    if args.json:
        print(
            json.dumps(
                {
                    "task_id": args.task,
                    "scope": scope,
                    "runtime_dir": str(run_dir) if run_dir.is_dir() else None,
                    "meta": meta or None,
                    "artifacts": artifacts,
                    "artifact_warnings": artifact_warnings,
                    "terminals": terminals,
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0

    print(f"Task: {args.task}")
    if run_dir.is_dir():
        print(
            f"Runtime dir ({scope}): {run_dir} ({', '.join(artifacts) if artifacts else 'empty'})"
        )
    else:
        print(f"Runtime dir ({scope}): {run_dir} (not created)")
    for warn in artifact_warnings:
        print(f"Warning: {warn}")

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

    run_dir, scope, _ = resolve_existing_task_dir(
        args.task,
        workdir=args.workdir,
        explicit_run_dir=args.run_dir,
    )
    will_clean_dir = bool(args.clean_dir and run_dir.is_dir())
    artifact_warnings = (
        check_artifact_warnings(list_task_artifacts(run_dir)) if will_clean_dir else []
    )
    if will_clean_dir:
        assert_safe_rmtree_target(run_dir)

    actions: List[Dict[str, Any]] = []
    for t in targets:
        addr = str(t["address"])
        is_live = t.get("state") == "live"
        cmds = (
            ([["hc", "kill", addr], ["hc", "rm", addr]])
            if is_live
            else ([["hc", "rm", addr]])
        )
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
                        "artifact_warnings": artifact_warnings,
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
            for warn in artifact_warnings:
                print(f"[dry-run] warning: {warn}")
        return 0

    errors: List[str] = []
    cleaned: List[str] = []
    for act in actions:
        addr = act["address"]
        try:
            if act["state"] == "live":
                run_cmd(["hc", "kill", addr], check=True)
            rm_proc = run_cmd(["hc", "rm", addr], check=False)
            if rm_proc.returncode not in (
                0,
                3,
            ):  # 3 = not_found (may already auto-rm with parent)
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
                    "artifact_warnings": artifact_warnings,
                    "errors": errors,
                },
                ensure_ascii=False,
                indent=2,
            )
        )
    else:
        print(
            f"Cleaned terminals for task '{args.task}': {', '.join(cleaned) if cleaned else 'none'}"
        )
        if removed_dir:
            print(f"Removed directory: {removed_dir}")
        for warn in artifact_warnings:
            eprint(f"warning: {warn}")
        if skipped_self:
            print(f"Skipped caller terminal: {self_id}")
        for err in errors:
            eprint(f"warning: {err}")

    return 1 if errors else 0


def list_all_hc_terminals() -> Tuple[
    Optional[Dict[str, Dict[str, int]]], Optional[str]
]:
    """Query `hc ls --all --json` and aggregate live/total terminal counts per hc.task."""
    try:
        data = run_json_cmd(["hc", "ls", "--all", "--json"])
    except LauncherError as exc:
        return None, exc.message

    terminals = data.get("terminals") if isinstance(data, dict) else None
    if not isinstance(terminals, list):
        return {}, None

    counts: Dict[str, Dict[str, int]] = {}
    for t in terminals:
        if not isinstance(t, dict):
            continue
        labels = t.get("labels") if isinstance(t.get("labels"), dict) else None
        if labels is None:
            addr = t.get("address")
            detail = get_caller_info(str(addr)) if addr else {}
            labels = (
                detail.get("labels") if isinstance(detail.get("labels"), dict) else {}
            )
        task_id = labels.get("hc.task")
        if not task_id:
            continue
        bucket = counts.setdefault(str(task_id), {"live": 0, "total": 0})
        bucket["total"] += 1
        if t.get("state") == "live":
            bucket["live"] += 1
    return counts, None


def scan_run_entries(
    workdir: str,
    scope: str,
    runs_root: Optional[str],
) -> Tuple[List[Dict[str, Any]], Optional[Dict[str, Dict[str, int]]], Optional[str]]:
    """Scan managed run directories and join with live/total hc terminal counts."""
    roots: List[Tuple[Path, str]] = []
    if runs_root:
        roots.append((Path(runs_root).expanduser().resolve(), "custom"))
    else:
        wd = Path(workdir or ".").expanduser().resolve()
        repo_root = detect_git_main_root(wd)
        if scope in ("all", "project") and repo_root is not None:
            roots.append((repo_root / PROJECT_RUNS_DIRNAME, "project"))
        if scope in ("all", "tmp"):
            roots.append((get_tmp_runs_root(), "tmp"))

    hc_counts, hc_warn = list_all_hc_terminals()
    now = datetime.now(timezone.utc)
    entries: List[Dict[str, Any]] = []
    seen_paths: set[Path] = set()

    for root, root_scope in roots:
        if not root.is_dir():
            continue
        for child in sorted(root.iterdir()):
            if not child.is_dir():
                continue
            resolved = child.resolve()
            if resolved in seen_paths:
                continue
            seen_paths.add(resolved)

            meta = read_task_meta(child)
            task_id = str(meta.get("task_id") or child.name)
            created_dt = parse_iso_timestamp(meta.get("created_at"))
            if created_dt is None:
                try:
                    created_dt = datetime.fromtimestamp(
                        child.stat().st_mtime, tz=timezone.utc
                    )
                except OSError:
                    created_dt = now
            age_days = max(0.0, (now - created_dt).total_seconds() / 86400.0)
            artifacts = sorted(p.name for p in child.iterdir() if p.is_file())

            if hc_counts is None:
                live_count: Optional[int] = None
                total_count: Optional[int] = None
                state = "unknown"
            else:
                bucket = hc_counts.get(task_id, {"live": 0, "total": 0})
                live_count = bucket["live"]
                total_count = bucket["total"]
                state = "active" if live_count > 0 else "orphan"

            entries.append(
                {
                    "task_id": task_id,
                    "scope": str(meta.get("scope") or root_scope),
                    "state": state,
                    "live_terminals": live_count,
                    "total_terminals": total_count,
                    "artifact_count": len(artifacts),
                    "artifacts": artifacts,
                    "age_days": round(age_days, 3),
                    "age_human": format_age(age_days),
                    "created_at": created_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "project": str(meta.get("project") or "-"),
                    "workdir": meta.get("workdir"),
                    "path": str(child),
                }
            )

    entries.sort(
        key=lambda e: (0 if e["state"] == "active" else 1, e["age_days"], e["task_id"])
    )
    return entries, hc_counts, hc_warn


def cmd_list(args: argparse.Namespace) -> int:
    entries, _, hc_warn = scan_run_entries(
        workdir=args.workdir,
        scope=args.scope,
        runs_root=args.runs_root,
    )
    if hc_warn and not args.json:
        eprint(
            f"warning: could not query hc terminals ({hc_warn}); terminal counts unknown"
        )

    if args.json:
        print(
            json.dumps(
                {
                    "scope": args.scope,
                    "hc_warning": hc_warn,
                    "runs": entries,
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0

    if not entries:
        print("No managed hc-subagent run directories found.")
        return 0

    headers = ("TASK", "SCOPE", "STATE", "LIVE/TOT", "FILES", "AGE", "PROJECT", "PATH")
    rows = [
        (
            e["task_id"],
            e["scope"],
            e["state"],
            f"{e['live_terminals']}/{e['total_terminals']}"
            if e["live_terminals"] is not None
            else "?/?",
            str(e["artifact_count"]),
            e["age_human"],
            e["project"],
            e["path"],
        )
        for e in entries
    ]
    widths = [max(len(h), *(len(r[i]) for r in rows)) for i, h in enumerate(headers)]
    fmt = "  ".join(f"{{:<{w}}}" for w in widths)
    print(fmt.format(*headers))
    for row in rows:
        print(fmt.format(*row))
    return 0


def cmd_prune(args: argparse.Namespace) -> int:
    if args.older_than < 0:
        raise LauncherError("--older-than must be >= 0", exit_code=2)

    entries, hc_counts, hc_warn = scan_run_entries(
        workdir=args.workdir,
        scope=args.scope,
        runs_root=args.runs_root,
    )
    if hc_counts is None and not args.force:
        raise LauncherError(
            f"Cannot verify live hc terminals ({hc_warn}); pass --force to prune without hc check",
            exit_code=1,
        )

    candidates: List[Dict[str, Any]] = []
    skipped_active: List[Dict[str, Any]] = []
    skipped_recent: List[Dict[str, Any]] = []
    for e in entries:
        if e["state"] == "active":
            skipped_active.append(e)
            continue
        if e["age_days"] < args.older_than:
            skipped_recent.append(e)
            continue
        assert_safe_rmtree_target(Path(e["path"]))
        candidates.append(e)

    if args.dry_run:
        if args.json:
            print(
                json.dumps(
                    {
                        "dry_run": True,
                        "older_than_days": args.older_than,
                        "hc_warning": hc_warn,
                        "would_remove": candidates,
                        "skipped_active": skipped_active,
                        "skipped_recent": skipped_recent,
                    },
                    ensure_ascii=False,
                    indent=2,
                )
            )
        else:
            if not candidates:
                print("Nothing to prune.")
            for e in candidates:
                print(
                    f"[dry-run] remove {e['path']} (task={e['task_id']}, scope={e['scope']}, age={e['age_human']})"
                )
            if skipped_active:
                print(
                    f"Skipped active tasks ({len(skipped_active)}): {', '.join(e['task_id'] for e in skipped_active)}"
                )
            if skipped_recent:
                print(
                    f"Skipped recent tasks (< {args.older_than}d): {len(skipped_recent)}"
                )
        return 0

    removed: List[str] = []
    errors: List[str] = []
    for e in candidates:
        target = Path(e["path"])
        try:
            shutil.rmtree(target)
            removed.append(str(target))
        except OSError as exc:
            errors.append(f"{target}: {exc}")

    if args.json:
        print(
            json.dumps(
                {
                    "older_than_days": args.older_than,
                    "hc_warning": hc_warn,
                    "removed": removed,
                    "skipped_active": [e["task_id"] for e in skipped_active],
                    "skipped_recent": [e["task_id"] for e in skipped_recent],
                    "errors": errors,
                },
                ensure_ascii=False,
                indent=2,
            )
        )
    else:
        if removed:
            for p in removed:
                print(f"Removed: {p}")
        else:
            print("Nothing pruned.")
        if skipped_active:
            print(
                f"Skipped active tasks ({len(skipped_active)}): {', '.join(e['task_id'] for e in skipped_active)}"
            )
        for err in errors:
            eprint(f"warning: {err}")
    return 1 if errors else 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="hc-subagent.py",
        description="Manage hc-subagent workflows (init, spawn, status, cleanup, list, prune).",
    )
    sub = parser.add_subparsers(dest="subcommand", required=True)

    # init
    p_init = sub.add_parser(
        "init",
        help="Initialize <repo>/.hc-runs/<task-id>/ (or $HC_SUBAGENT_TMP_ROOT / <tempdir>/hc-runs/<task-id>/) with task.md and meta.json",
    )
    p_init.add_argument("--task", required=True, help="Task ID (e.g. auth-fix)")
    p_init.add_argument("--goal", help="Frozen task goal")
    p_init.add_argument(
        "--scope", action="append", help="Allowed file/dir scope (repeatable)"
    )
    p_init.add_argument(
        "--verify", action="append", help="Required verification command (repeatable)"
    )
    p_init.add_argument(
        "--workdir", default=".", help="Workspace directory (default: current dir)"
    )
    p_init.add_argument(
        "--run-dir",
        help="Override runtime directory (default: <repo>/.hc-runs/<task-id> or $HC_SUBAGENT_TMP_ROOT / <tempdir>/hc-runs/<task-id>)",
    )
    p_init.add_argument(
        "--max-rounds", type=int, default=3, help="Max coord iterations (default: 3)"
    )
    p_init.add_argument(
        "--parent", help="L0 parent terminal ID (default: $HC_TERMINAL_ID)"
    )
    p_init.add_argument(
        "--force", action="store_true", help="Overwrite existing task.md"
    )
    p_init.add_argument("--json", action="store_true", help="Output JSON")
    p_init.set_defaults(func=cmd_init)

    # spawn
    p_spawn = sub.add_parser(
        "spawn", help="Launch a coord/dev/review/fix terminal via hc run --bg"
    )
    p_spawn.add_argument(
        "--role", required=True, choices=SUPPORTED_ROLES, help="Worker role"
    )
    p_spawn.add_argument("--task", help="Task ID for hc.task label and default naming")
    p_spawn.add_argument("--name", help="Terminal name (1-32 chars [a-z0-9_-])")
    p_spawn.add_argument(
        "--cwd", default=".", help="Working directory (default: current dir)"
    )
    p_spawn.add_argument("--prompt", help="Initial prompt text")
    p_spawn.add_argument("--prompt-file", help="Path to instruction file")
    p_spawn.add_argument(
        "--cli", choices=SUPPORTED_CLIS, help="Override CLI (default: inherit caller)"
    )
    p_spawn.add_argument("--model", help="Override model ID")
    p_spawn.add_argument("--effort", help="Reasoning effort (agy/claude/codex)")
    p_spawn.add_argument("--thinking", help="Thinking level (pi)")
    p_spawn.add_argument("--provider", help="Provider name (pi)")
    p_spawn.add_argument(
        "--mode", help="Execution mode (agy --mode / claude --permission-mode)"
    )
    p_spawn.add_argument(
        "--config",
        help="Path to optional JSON config file (default: $HC_SUBAGENT_CONFIG or ~/.config/hc-subagent/config.json)",
    )
    p_spawn.add_argument(
        "--extra-arg",
        action="append",
        default=[],
        help="Extra argument passed to target CLI before prompt/-- (repeatable; prefer --extra-arg=--flag)",
    )
    p_spawn.add_argument("--template", help="Explicit hc template name")
    p_spawn.add_argument(
        "--no-template", action="store_true", help="Disable auto-matching hc templates"
    )
    p_spawn.add_argument(
        "--no-inherit-model", action="store_true", help="Do not inherit caller --model"
    )
    p_spawn.add_argument(
        "--no-session",
        action="store_true",
        help="Pass --no-session to pi (ephemeral, do not persist session JSONL)",
    )
    p_spawn.add_argument("--space", help="Explicit herdr.space ID")
    p_spawn.add_argument(
        "--no-space",
        action="store_true",
        help="Omit herdr.space label (default: true; also configurable via $HC_SUBAGENT_NO_SPACE or config.no_space)",
    )
    p_spawn.add_argument(
        "--parent", help="Override parent terminal ID / hc.parent label"
    )
    p_spawn.add_argument(
        "--outlive-parent", action="store_true", help="Pass --outlive-parent to hc run"
    )
    p_spawn.add_argument(
        "--no-notify", action="store_true", help="Pass --no-notify to hc run"
    )
    p_spawn.add_argument(
        "--dry-run",
        action="store_true",
        help="Print resolved hc command without running",
    )
    p_spawn.add_argument("--json", action="store_true", help="Output JSON")
    p_spawn.set_defaults(func=cmd_spawn)

    # status
    p_status = sub.add_parser("status", help="List terminals and artifacts for a task")
    p_status.add_argument("--task", required=True, help="Task ID")
    p_status.add_argument(
        "--workdir",
        default=".",
        help="Workspace directory for resolving .hc-runs/ (default: current dir)",
    )
    p_status.add_argument("--run-dir", help="Explicit runtime directory override")
    p_status.add_argument(
        "--all", action="store_true", help="Include finished terminals"
    )
    p_status.add_argument("--json", action="store_true", help="Output JSON")
    p_status.set_defaults(func=cmd_status)

    # cleanup
    p_clean = sub.add_parser("cleanup", help="Kill/rm terminals for a task")
    p_clean.add_argument("--task", required=True, help="Task ID")
    p_clean.add_argument(
        "--workdir",
        default=".",
        help="Workspace directory for resolving .hc-runs/ (default: current dir)",
    )
    p_clean.add_argument("--run-dir", help="Explicit runtime directory override")
    p_clean.add_argument(
        "--role", choices=SUPPORTED_ROLES, help="Only clean terminals of this role"
    )
    p_clean.add_argument(
        "--clean-dir",
        action="store_true",
        help="Also delete the task runtime directory",
    )
    p_clean.add_argument(
        "--dry-run",
        action="store_true",
        help="Preview cleanup actions without executing",
    )
    p_clean.add_argument("--json", action="store_true", help="Output JSON")
    p_clean.set_defaults(func=cmd_cleanup)

    # list
    p_list = sub.add_parser(
        "list",
        help="List managed run directories in <repo>/.hc-runs/ and temp hc-runs/ ($HC_SUBAGENT_TMP_ROOT or <tempdir>/hc-runs/)",
    )
    p_list.add_argument(
        "--workdir",
        default=".",
        help="Workspace directory for locating <repo>/.hc-runs/ (default: current dir)",
    )
    p_list.add_argument(
        "--scope",
        choices=LIST_SCOPES,
        default="all",
        help="Which scopes to scan (default: all)",
    )
    p_list.add_argument(
        "--runs-root",
        help="Scan an explicit runs container directory instead of defaults",
    )
    p_list.add_argument("--json", action="store_true", help="Output JSON")
    p_list.set_defaults(func=cmd_list)

    # prune
    p_prune = sub.add_parser(
        "prune", help="Remove orphan run directories with no live hc terminals"
    )
    p_prune.add_argument(
        "--workdir",
        default=".",
        help="Workspace directory for locating <repo>/.hc-runs/ (default: current dir)",
    )
    p_prune.add_argument(
        "--scope",
        choices=LIST_SCOPES,
        default="all",
        help="Which scopes to prune (default: all)",
    )
    p_prune.add_argument(
        "--runs-root",
        help="Prune an explicit runs container directory instead of defaults",
    )
    p_prune.add_argument(
        "--older-than",
        type=float,
        default=0.0,
        help="Only prune orphan dirs older than N days (default: 0)",
    )
    p_prune.add_argument(
        "--force",
        action="store_true",
        help="Allow pruning even if `hc ls` is unavailable",
    )
    p_prune.add_argument(
        "--dry-run",
        action="store_true",
        help="Preview directories to remove without deleting",
    )
    p_prune.add_argument("--json", action="store_true", help="Output JSON")
    p_prune.set_defaults(func=cmd_prune)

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
