#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
PLATFORM=auto
DATA_DIR="${XDG_DATA_HOME:-$HOME/.local/share}/field-research"
BIN_DIR="$HOME/.local/bin"
TARGET_DIR=""
WITH_GOOGLE=1
ASSUME_YES=0
ADOPT_DATA=0

resolve_agent_cli() {
  local name="$1" override="${2:-}" candidate
  local -a candidates=()
  [[ -n "$override" ]] && candidates+=("$override")
  candidate="$(command -v "$name" 2>/dev/null || true)"
  [[ -n "$candidate" ]] && candidates+=("$candidate")
  if [[ "$name" == hermes ]]; then
    candidates+=(
      "${VIRTUAL_ENV:-}/bin/hermes"
      "$HOME/.local/bin/hermes"
      "${HERMES_HOME:-$HOME/.hermes}/.venv/bin/hermes"
      "/opt/hermes/.venv/bin/hermes"
      "/opt/hermes/bin/hermes"
    )
  else
    candidates+=(
      "${VIRTUAL_ENV:-}/bin/openclaw"
      "$HOME/.local/bin/openclaw"
      "${OPENCLAW_HOME:-$HOME/.openclaw}/bin/openclaw"
      "/opt/openclaw/bin/openclaw"
      "/usr/local/bin/openclaw"
    )
  fi
  for candidate in "${candidates[@]}"; do
    [[ -n "$candidate" && -f "$candidate" && -x "$candidate" ]] || continue
    (cd -- "$(dirname -- "$candidate")" && printf '%s/%s\n' "$PWD" "$(basename -- "$candidate")")
    return 0
  done
  return 1
}

HERMES_CLI="$(resolve_agent_cli hermes "${FR_HERMES:-}" || true)"
OPENCLAW_CLI="$(resolve_agent_cli openclaw "${FR_OPENCLAW:-}" || true)"

usage() {
  cat <<'EOF'
Usage: ./install.sh [options]
  --platform auto|hermes|openclaw
  --target-dir PATH
  --data-dir PATH
  --bin-dir PATH
  --no-google
  --adopt-data     Adopt an existing unmarked data directory after making a backup
  --yes

The installer does not change agent credentials, channels, approval policy or
system services. Existing skill/config/wrapper files are backed up first.
EOF
}

while (($#)); do
  case "$1" in
    --platform) PLATFORM="${2:?missing platform}"; shift 2 ;;
    --target-dir) TARGET_DIR="${2:?missing target directory}"; shift 2 ;;
    --data-dir) DATA_DIR="${2:?missing data directory}"; shift 2 ;;
    --bin-dir) BIN_DIR="${2:?missing bin directory}"; shift 2 ;;
    --no-google) WITH_GOOGLE=0; shift ;;
    --adopt-data) ADOPT_DATA=1; shift ;;
    --yes) ASSUME_YES=1; shift ;;
    -h|--help) usage; exit 0 ;;
    *) echo "Unknown option: $1" >&2; usage >&2; exit 2 ;;
  esac
done

case "$PLATFORM" in
  auto)
    have_h=0; have_o=0
    [[ -n "$HERMES_CLI" ]] && have_h=1
    [[ -n "$OPENCLAW_CLI" ]] && have_o=1
    if (( have_h + have_o != 1 )); then
      echo "Auto-detection needs exactly one of Hermes/OpenClaw; pass --platform explicitly." >&2
      exit 2
    fi
    (( have_h )) && PLATFORM=hermes || PLATFORM=openclaw
    ;;
  hermes|openclaw) ;;
  *) echo "Unsupported platform: $PLATFORM" >&2; exit 2 ;;
esac

command -v python3 >/dev/null 2>&1 || { echo "Python 3 is required." >&2; exit 2; }
python3 - <<'PY'
import sys
if sys.version_info < (3, 10):
    raise SystemExit("Python 3.10 or newer is required")
PY

HERMES_TARGET="${HERMES_HOME:-$HOME/.hermes}/skills/research/field-research"
OPENCLAW_TARGET="${OPENCLAW_STATE_DIR:-$HOME/.openclaw}/skills/field-research"
[[ -n "$TARGET_DIR" ]] || { [[ "$PLATFORM" == hermes ]] && TARGET_DIR="$HERMES_TARGET" || TARGET_DIR="$OPENCLAW_TARGET"; }
case "$TARGET_DIR" in */field-research) ;; *) echo "Target must end with /field-research: $TARGET_DIR" >&2; exit 2 ;; esac
OTHER_TARGET="$OPENCLAW_TARGET"; [[ "$PLATFORM" == openclaw ]] && OTHER_TARGET="$HERMES_TARGET"
if [[ -d "$OTHER_TARGET" && "$OTHER_TARGET" != "$TARGET_DIR" ]]; then
  echo "A field-research skill is already installed for the other platform at $OTHER_TARGET." >&2
  echo "This package intentionally refuses a shared wrapper/database; uninstall that copy first." >&2
  exit 2
fi

for file in SKILL.md scripts/fr.py scripts/self_test.py references/verification.md references/google-sheets.md references/background.md; do
  [[ -f "$ROOT/$file" ]] || { echo "Package is incomplete: $file is missing" >&2; exit 2; }
done

printf 'Platform: %s\nSkill:    %s\nData:     %s\n' "$PLATFORM" "$TARGET_DIR" "$DATA_DIR"
if [[ "$PLATFORM" == hermes && -n "$HERMES_CLI" ]]; then
  printf 'Agent CLI: %s\n' "$HERMES_CLI"
elif [[ "$PLATFORM" == openclaw && -n "$OPENCLAW_CLI" ]]; then
  printf 'Agent CLI: %s\n' "$OPENCLAW_CLI"
else
  echo "Agent CLI was not found in PATH or a supported installation directory; manual collection will still work." >&2
fi
if (( ! ASSUME_YES )) && [[ -t 0 ]]; then
  read -r -p "Install field-research? [y/N] " answer
  [[ "$answer" =~ ^[Yy]$ ]] || { echo "Cancelled."; exit 1; }
fi

if [[ -d "$DATA_DIR" && ! -f "$DATA_DIR/.field-research-data" ]]; then
  if find "$DATA_DIR" -mindepth 1 -maxdepth 1 -print -quit | grep -q .; then
    (( ADOPT_DATA )) || {
      echo "Existing unmarked data directory refused: $DATA_DIR (use --adopt-data after reviewing it)." >&2
      exit 2
    }
  fi
fi
mkdir -p "$DATA_DIR/backups" "$DATA_DIR/exports" "$DATA_DIR/runs" "$DATA_DIR/secrets" "$BIN_DIR"
printf 'field-research-data-v1\n' > "$DATA_DIR/.field-research-data"
chmod 700 "$DATA_DIR" "$DATA_DIR/backups" "$DATA_DIR/runs" "$DATA_DIR/secrets" 2>/dev/null || true

stamp="$(date -u +%Y%m%dT%H%M%SZ)"
backup="$DATA_DIR/backups/install-$stamp"
mkdir -p "$backup"

VENV="$DATA_DIR/.venv"
PYTHON="$(command -v python3)"
if (( WITH_GOOGLE )); then
  [[ -x "$VENV/bin/python3" ]] || python3 -m venv "$VENV"
  "$VENV/bin/python3" -m pip install --disable-pip-version-check -r "$ROOT/requirements-google.txt"
  PYTHON="$VENV/bin/python3"
fi

parent="$(dirname "$TARGET_DIR")"
mkdir -p "$parent"
stage="$parent/.field-research.stage.$$"
trap 'rm -rf -- "$stage"' EXIT
mkdir -p "$stage/scripts" "$stage/references"
install -m 0644 "$ROOT/SKILL.md" "$stage/SKILL.md"
install -m 0755 "$ROOT/scripts/fr.py" "$stage/scripts/fr.py"
install -m 0644 "$ROOT/references/"*.md "$stage/references/"
printf 'installed-by=field-research-install.sh\nplatform=%s\n' "$PLATFORM" > "$stage/.field-research-install"

# Validate the staged helper before replacing anything currently installed.
"$PYTHON" -m py_compile "$stage/scripts/fr.py"
python3 "$ROOT/scripts/self_test.py" --python "$PYTHON" --helper "$stage/scripts/fr.py"

CONFIG_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/field-research"
CONFIG_FILE="$CONFIG_DIR/env"
mkdir -p "$CONFIG_DIR"
chmod 700 "$CONFIG_DIR" 2>/dev/null || true
[[ -f "$CONFIG_FILE" ]] && cp -p "$CONFIG_FILE" "$backup/env"
config_stage="$CONFIG_DIR/.env.stage.$$"
{
  printf 'export FR_PLATFORM=%q\n' "$PLATFORM"
  printf 'export FR_HOME=%q\n' "$DATA_DIR"
  printf 'export FR_DB=%q\n' "$DATA_DIR/field_research.db"
  printf 'export FR_EXPORTS=%q\n' "$DATA_DIR/exports"
  printf 'export FR_RUN_DIR=%q\n' "$DATA_DIR/runs"
  printf 'export FR_NOTIFY_FILE=%q\n' "$DATA_DIR/notify.txt"
  printf 'export FR_GOOGLE_SA_FILE=%q\n' "$DATA_DIR/secrets/google-service-account.json"
  printf 'export FR_SHEETS_PYTHON=%q\n' "$VENV/bin/python3"
  [[ "$PLATFORM" == hermes && -n "$HERMES_CLI" ]] && printf 'export FR_HERMES=%q\n' "$HERMES_CLI"
  [[ "$PLATFORM" == openclaw && -n "$OPENCLAW_CLI" ]] && printf 'export FR_OPENCLAW=%q\n' "$OPENCLAW_CLI"
  if [[ -f "$CONFIG_FILE" ]]; then
    managed='PLATFORM|HOME|DB|EXPORTS|RUN_DIR|NOTIFY_FILE|GOOGLE_SA_FILE|SHEETS_PYTHON'
    [[ "$PLATFORM" == hermes && -n "$HERMES_CLI" ]] && managed="$managed|HERMES"
    [[ "$PLATFORM" == openclaw && -n "$OPENCLAW_CLI" ]] && managed="$managed|OPENCLAW"
    grep -Ev "^export FR_($managed)=" "$CONFIG_FILE" || true
  fi
} > "$config_stage"
chmod 600 "$config_stage" 2>/dev/null || true

WRAPPER="$BIN_DIR/field-research"
wrapper_stage="$BIN_DIR/.field-research.stage.$$"
if [[ -e "$WRAPPER" ]]; then
  cp -p "$WRAPPER" "$backup/field-research-wrapper"
  grep -q '^# field-research-managed-wrapper-v1$' "$WRAPPER" ||
    echo "An unrelated wrapper was backed up to $backup/field-research-wrapper"
fi
cat > "$wrapper_stage" <<EOF
#!/usr/bin/env bash
# field-research-managed-wrapper-v1
set -euo pipefail
[[ -f $(printf '%q' "$CONFIG_FILE") ]] && source $(printf '%q' "$CONFIG_FILE")
exec $(printf '%q' "$PYTHON") $(printf '%q' "$TARGET_DIR/scripts/fr.py") "\$@"
EOF
chmod 0755 "$wrapper_stage"

[[ -e "$TARGET_DIR" ]] && cp -a "$TARGET_DIR" "$backup/field-research-skill"
previous="$parent/.field-research.previous.$$"
[[ -e "$TARGET_DIR" ]] && mv "$TARGET_DIR" "$previous"
if ! mv "$stage" "$TARGET_DIR"; then
  [[ -e "$previous" ]] && mv "$previous" "$TARGET_DIR"
  exit 1
fi
mv "$config_stage" "$CONFIG_FILE"
mv "$wrapper_stage" "$WRAPPER"
rm -rf -- "$previous"
trap - EXIT

"$WRAPPER" --version
echo "Installed successfully. Backup: $backup"
echo "Run: $WRAPPER doctor"
[[ ":$PATH:" == *":$BIN_DIR:"* ]] || echo "Add $BIN_DIR to PATH, or call $WRAPPER explicitly."
echo "Research data is preserved at: $DATA_DIR"
