#!/bin/sh
# Idempotent uninstaller for hc-session.
# Removes only hc-session owned files and the "hc-session" group in hooks.json.
# Updates hooks.json BEFORE removing script files so failures never leave dangling hooks.

set -eu

DRY_RUN=0
for arg in "$@"; do
    case "$arg" in
        --dry-run)
            DRY_RUN=1
            ;;
        -h|--help)
            cat <<'EOF'
Usage: uninstall.sh [--dry-run]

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
SRC_CLI="${SCRIPT_DIR}/hc_session.py"

BIN_DIR="${HC_SESSION_BIN_DIR:-${HOME}/.local/bin}"
HOOKS_CONFIG="${HC_SESSION_HOOKS_CONFIG:-${HOME}/.gemini/config/hooks.json}"
HOOKS_DIR="${HC_SESSION_HOOKS_DIR:-${HOME}/.gemini/config/hooks}"
PI_EXT_DIR="${HC_SESSION_PI_EXT_DIR:-${HOME}/.pi/agent/extensions}"

TARGET_CLI="${BIN_DIR}/hc-session"
TARGET_AGY_HOOK="${HOOKS_DIR}/hc-session-agy.sh"
TARGET_PI_EXT="${PI_EXT_DIR}/hc-session.ts"

printf '[stage:preflight] Checking dependencies and hooks.json\n'

if [ -f "$HOOKS_CONFIG" ] || [ -L "$HOOKS_CONFIG" ]; then
    if ! command -v python3 >/dev/null 2>&1; then
        printf 'uninstall.sh: python3 is required to update %s\n' "$HOOKS_CONFIG" >&2
        exit 1
    fi
    if [ ! -f "$SRC_CLI" ]; then
        printf 'uninstall.sh: missing helper script: %s\n' "$SRC_CLI" >&2
        exit 1
    fi
    if ! python3 "$SRC_CLI" _hooks --action validate --config "$HOOKS_CONFIG"; then
        printf 'uninstall.sh: preflight validation failed\n' >&2
        exit 1
    fi
fi

printf '[stage:execute] Removing hc-session group from hooks.json and installed files\n'

if [ -f "$HOOKS_CONFIG" ] || [ -L "$HOOKS_CONFIG" ]; then
    if [ "$DRY_RUN" -eq 1 ]; then
        python3 "$SRC_CLI" _hooks --action uninstall --config "$HOOKS_CONFIG" --dry-run
    else
        python3 "$SRC_CLI" _hooks --action uninstall --config "$HOOKS_CONFIG"
    fi
fi

remove_file() {
    f="$1"
    if [ -e "$f" ] || [ -L "$f" ]; then
        if [ "$DRY_RUN" -eq 1 ]; then
            printf '[dry-run] rm -f %s\n' "$f"
        else
            rm -f "$f"
            printf 'Removed %s\n' "$f"
        fi
    fi
}

remove_file "$TARGET_CLI"
remove_file "$TARGET_AGY_HOOK"
remove_file "$TARGET_PI_EXT"

if [ "$DRY_RUN" -eq 1 ]; then
    printf '[stage:verify] Skipped removal checks in --dry-run mode\n'
    printf '[dry-run] Complete. No files were modified.\n'
    exit 0
fi

printf '[stage:verify] Verifying hc-session removal\n'

for gone_file in "$TARGET_CLI" "$TARGET_AGY_HOOK" "$TARGET_PI_EXT"; do
    if [ -e "$gone_file" ] || [ -L "$gone_file" ]; then
        printf 'uninstall.sh: verify failed, file still exists: %s\n' "$gone_file" >&2
        exit 1
    fi
done

if [ -f "$HOOKS_CONFIG" ] || [ -L "$HOOKS_CONFIG" ]; then
    if ! python3 "$SRC_CLI" _hooks --action verify --config "$HOOKS_CONFIG"; then
        printf 'uninstall.sh: verify failed for %s\n' "$HOOKS_CONFIG" >&2
        exit 1
    fi
fi

printf 'Uninstalled hc-session successfully.\n'
