#!/usr/bin/env bash
set -euo pipefail

PLATFORM="auto"
TARGET_DIR=""
DATA_DIR="${XDG_DATA_HOME:-$HOME/.local/share}/field-research"
BIN_DIR="$HOME/.local/bin"
PURGE=0
CONFIRM_PURGE=0

while (($#)); do
  case "$1" in
    --platform) PLATFORM="${2:?missing platform}"; shift 2 ;;
    --target-dir) TARGET_DIR="${2:?missing target directory}"; shift 2 ;;
    --data-dir) DATA_DIR="${2:?missing data directory}"; shift 2 ;;
    --bin-dir) BIN_DIR="${2:?missing bin directory}"; shift 2 ;;
    --purge-data) PURGE=1; shift ;;
    --confirm-purge) CONFIRM_PURGE=1; shift ;;
    -h|--help)
      echo "Usage: ./uninstall.sh --platform hermes|openclaw [--purge-data --confirm-purge]"
      exit 0 ;;
    *) echo "Unknown option: $1" >&2; exit 2 ;;
  esac
done

if [[ "$PLATFORM" == auto ]]; then
  [[ -d "${HERMES_HOME:-$HOME/.hermes}/skills/research/field-research" ]] && PLATFORM=hermes
  [[ -d "${OPENCLAW_STATE_DIR:-$HOME/.openclaw}/skills/field-research" ]] && {
    [[ "$PLATFORM" == auto ]] || { echo "Both installations exist; pass --platform." >&2; exit 2; }
    PLATFORM=openclaw
  }
fi
case "$PLATFORM" in hermes|openclaw) ;; *) echo "Pass --platform hermes|openclaw" >&2; exit 2 ;; esac

if [[ -z "$TARGET_DIR" ]]; then
  [[ "$PLATFORM" == hermes ]] \
    && TARGET_DIR="${HERMES_HOME:-$HOME/.hermes}/skills/research/field-research" \
    || TARGET_DIR="${OPENCLAW_STATE_DIR:-$HOME/.openclaw}/skills/field-research"
fi

case "$TARGET_DIR" in */field-research) ;; *) echo "Refusing unexpected target: $TARGET_DIR" >&2; exit 2 ;; esac
if [[ -d "$TARGET_DIR" ]]; then
  [[ -f "$TARGET_DIR/.field-research-install" ]] || {
    echo "Refusing to remove an installation not created by this package: $TARGET_DIR" >&2
    exit 2
  }
  rm -rf -- "$TARGET_DIR"
  echo "Removed skill: $TARGET_DIR"
fi
WRAPPER="$BIN_DIR/field-research"
if [[ -f "$WRAPPER" ]] && grep -q '^# field-research-managed-wrapper-v1$' "$WRAPPER"; then
  rm -f -- "$WRAPPER"
  echo "Removed managed wrapper: $WRAPPER"
elif [[ -e "$WRAPPER" ]]; then
  echo "Preserved unrelated wrapper: $WRAPPER"
fi

if (( PURGE )); then
  (( CONFIRM_PURGE )) || {
    echo "Data was preserved. To delete SQLite, exports and backups, repeat with --purge-data --confirm-purge." >&2
    exit 2
  }
  command -v python3 >/dev/null 2>&1 || { echo "Python 3 is required for purge path validation." >&2; exit 2; }
  REAL_DATA="$(python3 -c 'import os,sys; print(os.path.realpath(os.path.expanduser(sys.argv[1])))' "$DATA_DIR")"
  REAL_HOME="$(python3 -c 'import os; print(os.path.realpath(os.path.expanduser("~")))')"
  case "$REAL_DATA" in */field-research) ;; *) echo "Refusing unexpected data path: $REAL_DATA" >&2; exit 2 ;; esac
  [[ "$REAL_DATA" != "/" && "$REAL_DATA" != "$REAL_HOME" && -f "$REAL_DATA/.field-research-data" ]] || {
    echo "Refusing unmarked or broad data path: $REAL_DATA" >&2
    exit 2
  }
  rm -rf -- "$REAL_DATA"
  rm -f -- "${XDG_CONFIG_HOME:-$HOME/.config}/field-research/env"
  echo "Deleted research data: $DATA_DIR"
else
  echo "Preserved research data: $DATA_DIR"
fi
