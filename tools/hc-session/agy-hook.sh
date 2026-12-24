#!/bin/sh
# hc-session hook for agy (Antigravity CLI)
# Registered under ~/.gemini/config/hooks.json for SessionStart and PreInvocation.
# Contract: always output exactly "{}" on stdout and exit 0.

finish() {
    printf '{}\n'
    exit 0
}

# Fast path: skip silently when not inside an hc terminal.
if [ -z "${HC_TERMINAL_ID:-}" ]; then
    finish
fi

CACHE_DIR="${HC_SESSION_CACHE_DIR:-${HOME}/.cache/hc-session}"
LOG_FILE="${CACHE_DIR}/error.log"

log_err() {
    ts="$(date -u '+%Y-%m-%dT%H:%M:%SZ' 2>/dev/null || printf 'unknown')"
    mkdir -p "$CACHE_DIR" 2>/dev/null || return 0
    printf '%s [agy-hook] %s\n' "$ts" "$1" >> "$LOG_FILE" 2>/dev/null || :
}

# Resolve agent PID. hooks.json passes HC_SESSION_AGENT_PID="$PPID" from sh -c.
AGENT_PID="${HC_SESSION_AGENT_PID:-$PPID}"
case "$AGENT_PID" in
    ''|0*|*[!0-9]*)
        log_err "invalid agent pid: $AGENT_PID"
        finish
        ;;
esac

if ! command -v python3 >/dev/null 2>&1; then
    log_err "python3 not found"
    finish
fi

if ! AGENT_PID="$AGENT_PID" \
    CACHE_DIR="$CACHE_DIR" \
    LOG_FILE="$LOG_FILE" \
    python3 -c '
import datetime, hashlib, json, os, re, subprocess, sys, tempfile

def log_err(msg):
    try:
        os.makedirs(os.environ["CACHE_DIR"], exist_ok=True)
        ts = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        with open(os.environ["LOG_FILE"], "a", encoding="utf-8") as f:
            f.write(f"{ts} [agy-hook] {msg}\n")
    except Exception:
        pass

def resolve_socket():
    for key in ("HC_TERMINAL_SOCKET", "HC_SOCKET"):
        val = os.environ.get(key)
        if val:
            return val
    base = (
        os.environ.get("XDG_RUNTIME_DIR")
        or os.environ.get("XDG_STATE_HOME")
        or os.path.join(os.path.expanduser("~"), ".local", "state")
    )
    session = os.environ.get("HC_SESSION") or "default"
    return os.path.join(base, "herdr-core", session, "default.sock")

def is_pid_alive(pid):
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True

def is_descendant(pid, ancestor_pid):
    cur = pid
    for _ in range(32):
        try:
            proc = subprocess.run(
                ["ps", "-o", "ppid=", "-p", str(cur)],
                capture_output=True, text=True, timeout=2, check=False,
            )
            raw = proc.stdout.strip()
            if proc.returncode != 0 or not raw.isdigit():
                return False
            ppid = int(raw)
            if ppid <= 1:
                return False
            if ppid == ancestor_pid:
                return True
            cur = ppid
        except Exception:
            return False
    return False

raw_in = sys.stdin.read()
if not raw_in.strip():
    sys.exit(0)
try:
    data = json.loads(raw_in)
except Exception:
    sys.exit(0)
if not isinstance(data, dict):
    sys.exit(0)

sid = data.get("conversationId")
if not isinstance(sid, str) or not sid:
    sys.exit(0)

cwd = data.get("cwd")
if not isinstance(cwd, str) or not cwd:
    wps = data.get("workspacePaths")
    if isinstance(wps, list) and wps and isinstance(wps[0], str):
        cwd = wps[0]
    else:
        cwd = ""

agent_pid = int(os.environ["AGENT_PID"])
terminal_id = os.environ["HC_TERMINAL_ID"]
cache_dir = os.environ["CACHE_DIR"]

sock_hash = hashlib.sha256(resolve_socket().encode("utf-8")).hexdigest()[:16]
safe_tid = re.sub(r"[^A-Za-z0-9._-]", "_", terminal_id)
target = os.path.join(cache_dir, f"{sock_hash}__{safe_tid}.json")

existing = None
if os.path.isfile(target):
    try:
        with open(target, "r", encoding="utf-8") as f:
            loaded = json.load(f)
        if isinstance(loaded, dict):
            existing = loaded
    except Exception:
        existing = None

if existing is not None:
    ex_pid = existing.get("pid")
    if isinstance(ex_pid, int) and not isinstance(ex_pid, bool) and ex_pid > 0 and ex_pid != agent_pid:
        if is_pid_alive(ex_pid) and is_descendant(agent_pid, ex_pid):
            sys.exit(0)
    if (
        existing.get("agent") == "agy"
        and existing.get("session_id") == sid
        and ex_pid == agent_pid
        and existing.get("cwd") == cwd
    ):
        sys.exit(0)

updated_at = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
os.makedirs(cache_dir, exist_ok=True)
fd, tmp = tempfile.mkstemp(dir=cache_dir, prefix=".tmp.")
try:
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(
            {
                "agent": "agy",
                "session_id": sid,
                "terminal_id": terminal_id,
                "pid": agent_pid,
                "cwd": cwd,
                "updated_at": updated_at,
            },
            f,
            ensure_ascii=False,
        )
        f.write("\n")
    os.replace(tmp, target)
except Exception as exc:
    try:
        os.unlink(tmp)
    except OSError:
        pass
    log_err(f"write failed: {exc}")
' >/dev/null 2>&1; then
    log_err "python3 hook execution failed"
fi

finish
