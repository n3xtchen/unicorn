#!/bin/sh
# Idempotent installer for hc-session.
# Preserves existing groups in ~/.gemini/config/hooks.json and backs it up before modification.
# Supports --dry-run to preview actions without modifying files.

set -eu

DRY_RUN=0
for arg in "$@"; do
    case "$arg" in
        --dry-run)
            DRY_RUN=1
            ;;
        -h|--help)
            cat <<'EOF'
Usage: install.sh [--dry-run]

Environment overrides (optional, useful for isolated tests):
  HC_SESSION_BIN_DIR        Target directory for hc-session command (default: ~/.local/bin)
  HC_SESSION_HOOKS_CONFIG   Target hooks.json path (default: ~/.gemini/config/hooks.json)
  HC_SESSION_HOOKS_DIR      Target agy hook script dir (default: ~/.gemini/config/hooks)
  HC_SESSION_PI_EXT_DIR     Target pi extensions dir (default: ~/.pi/agent/extensions)
EOF
            exit 0
            ;;
        *)
            printf 'Unknown option: %s\n' "$arg" >&2
            exit 2
            ;;
    esac
done

SCRIPT_DIR="$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)"
BIN_DIR="${HC_SESSION_BIN_DIR:-${HOME}/.local/bin}"
HOOKS_CONFIG="${HC_SESSION_HOOKS_CONFIG:-${HOME}/.gemini/config/hooks.json}"
HOOKS_DIR="${HC_SESSION_HOOKS_DIR:-${HOME}/.gemini/config/hooks}"
PI_EXT_DIR="${HC_SESSION_PI_EXT_DIR:-${HOME}/.pi/agent/extensions}"

SRC_CLI="${SCRIPT_DIR}/hc_session.py"
SRC_AGY_HOOK="${SCRIPT_DIR}/agy-hook.sh"
SRC_PI_EXT="${SCRIPT_DIR}/pi-hc-session.ts"

TARGET_CLI="${BIN_DIR}/hc-session"
TARGET_AGY_HOOK="${HOOKS_DIR}/hc-session-agy.sh"
TARGET_PI_EXT="${PI_EXT_DIR}/hc-session.ts"

CURRENT_TMP=""
cleanup() {
    if [ -n "${CURRENT_TMP:-}" ] && [ -e "$CURRENT_TMP" ]; then
        rm -f "$CURRENT_TMP" 2>/dev/null || :
    fi
    CURRENT_TMP=""
}
trap cleanup EXIT
trap 'cleanup; exit 130' INT
trap 'cleanup; exit 143' TERM

printf '[stage:preflight] Checking dependencies, sources, targets, and hooks.json\n'

if ! command -v python3 >/dev/null 2>&1; then
    printf 'install.sh: python3 is required\n' >&2
    exit 1
fi

for src_file in "$SRC_CLI" "$SRC_AGY_HOOK" "$SRC_PI_EXT"; do
    if [ ! -f "$src_file" ]; then
        printf 'install.sh: missing source file: %s\n' "$src_file" >&2
        exit 1
    fi
done

if ! python3 "$SRC_CLI" _hooks \
    --action validate \
    --config "$HOOKS_CONFIG" \
    --check-parent "$TARGET_CLI" \
    --check-parent "$TARGET_AGY_HOOK" \
    --check-parent "$TARGET_PI_EXT" \
    --check-parent "$HOOKS_CONFIG"; then
    printf 'install.sh: preflight validation failed\n' >&2
    exit 1
fi

install_atomic() {
    src="$1"
    dst="$2"
    mode="$3"
    dst_dir="$(dirname -- "$dst")"
    if [ "$DRY_RUN" -eq 1 ]; then
        printf '[dry-run] mkdir -p %s\n' "$dst_dir"
        printf '[dry-run] install -m %s %s %s\n' "$mode" "$src" "$dst"
        return 0
    fi
    mkdir -p "$dst_dir"
    tmp="$(mktemp "${dst_dir}/.hc-session.tmp.XXXXXX")"
    CURRENT_TMP="$tmp"
    if ! cp "$src" "$tmp" || ! chmod "$mode" "$tmp" || ! mv -f "$tmp" "$dst"; then
        rm -f "$tmp" 2>/dev/null || :
        CURRENT_TMP=""
        printf 'install.sh: failed to install %s -> %s\n' "$src" "$dst" >&2
        exit 1
    fi
    CURRENT_TMP=""
}

printf '[stage:execute] Installing hc-session files and updating hooks.json\n'

install_atomic "$SRC_CLI" "$TARGET_CLI" 0755
install_atomic "$SRC_AGY_HOOK" "$TARGET_AGY_HOOK" 0755
install_atomic "$SRC_PI_EXT" "$TARGET_PI_EXT" 0644

if [ "$DRY_RUN" -eq 1 ]; then
    printf '[dry-run] mkdir -p %s\n' "$(dirname -- "$HOOKS_CONFIG")"
    python3 "$SRC_CLI" _hooks \
        --action install \
        --config "$HOOKS_CONFIG" \
        --hook-script "$TARGET_AGY_HOOK" \
        --dry-run
    printf '[stage:verify] Skipped write checks in --dry-run mode\n'
    printf '[dry-run] Complete. No files were modified.\n'
    exit 0
fi

python3 "$SRC_CLI" _hooks \
    --action install \
    --config "$HOOKS_CONFIG" \
    --hook-script "$TARGET_AGY_HOOK"

printf '[stage:verify] Verifying installed files and hooks.json\n'

if [ ! -f "$TARGET_CLI" ] || [ ! -x "$TARGET_CLI" ]; then
    printf 'install.sh: verify failed, not an executable file: %s\n' "$TARGET_CLI" >&2
    exit 1
fi
if [ ! -f "$TARGET_AGY_HOOK" ] || [ ! -x "$TARGET_AGY_HOOK" ]; then
    printf 'install.sh: verify failed, not an executable file: %s\n' "$TARGET_AGY_HOOK" >&2
    exit 1
fi
if [ ! -f "$TARGET_PI_EXT" ] || [ ! -r "$TARGET_PI_EXT" ]; then
    printf 'install.sh: verify failed, not a readable file: %s\n' "$TARGET_PI_EXT" >&2
    exit 1
fi
if ! python3 "$SRC_CLI" _hooks --action verify --config "$HOOKS_CONFIG" --present; then
    printf 'install.sh: verify failed for %s\n' "$HOOKS_CONFIG" >&2
    exit 1
fi

printf 'Installed hc-session successfully.\n'
printf '  CLI:        %s\n' "$TARGET_CLI"
printf '  agy hook:   %s\n' "$TARGET_AGY_HOOK"
printf '  pi ext:     %s\n' "$TARGET_PI_EXT"
printf '  hooks.json: %s\n' "$HOOKS_CONFIG"
