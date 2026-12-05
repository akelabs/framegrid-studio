#!/usr/bin/env bash
# FrameGrid Studio - macOS & Linux Installer / Updater
#
# Usage:  bash scripts/install.sh [options]
#   --root DIR        Install root directory (default: ~/framegrid-studio)
#   --data-dir DIR    Runtime data directory (default: <root>/data; existing files preserved)
#   --repo-dir DIR    Use an existing local repository checkout without cloning
#   --test            Run the full pytest suite after installation (0 CCU)
#   --yes, -y         Auto-confirm installing Python 3.12 or ffmpeg when missing
#
# What this script does (safe to re-run for updates; runtime data is untouched):
#   1. Clones or fast-forwards akelabs/framegrid-studio (or uses --repo-dir / current checkout)
#   2. Creates a Python 3.12 virtual environment and installs scripts/requirements.txt
#   3. Verifies full ffmpeg and ffprobe (with libx264 support)
#   4. Initializes runtime data directory and panel_config.json without overwriting existing state
#   5. Checks Colab CLI auth state and generates <root>/start.sh
set -euo pipefail

REPO="akelabs/framegrid-studio"
ROOT="${FRAMEGRID_ROOT:-$HOME/framegrid-studio}"
DATA=""
REPO_DIR=""
RUN_TESTS=0
YES=0

while [ $# -gt 0 ]; do
  case "$1" in
    --root) ROOT="$2"; shift 2 ;;
    --data-dir) DATA="$2"; shift 2 ;;
    --repo-dir) REPO_DIR="$2"; shift 2 ;;
    --test) RUN_TESTS=1; shift ;;
    --yes|-y) YES=1; shift ;;
    -h|--help) sed -n '2,18p' "$0"; exit 0 ;;
    *) echo "Unknown option: $1 (use --help for usage)" >&2; exit 2 ;;
  esac
done

say()  { printf '\n== %s\n' "$*"; }
ok()   { printf '   [OK] %s\n' "$*"; }
warn() { printf '   [WARN] %s\n' "$*"; }
die()  { printf '\n[ERROR] %s\n' "$*" >&2; exit 1; }
has()  { command -v "$1" >/dev/null 2>&1; }
ask()  { [ "$YES" = 1 ] && return 0; [ -t 0 ] || return 1; printf '   %s [y/N] ' "$1"; read -r a; [ "$a" = y ] || [ "$a" = Y ]; }
abspath() { mkdir -p "$1" && (cd "$1" && pwd -P); }

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd -P)"
ROOT="$(abspath "$ROOT")"
VENV="$ROOT/.venv"
PORT=8710

port_busy() { "$1" - "$PORT" <<'PY' 2>/dev/null
import socket, sys
s = socket.socket(); s.settimeout(0.5)
sys.exit(0 if s.connect_ex(("127.0.0.1", int(sys.argv[1]))) == 0 else 1)
PY
}

# ---------- 1. Source Repository ----------
say "1/5 Source repository"
if [ -n "$REPO_DIR" ]; then
  REPO_DIR="$(abspath "$REPO_DIR")"
  [ -f "$REPO_DIR/app/run.py" ] || die "$REPO_DIR does not contain app/run.py"
  ok "Using local repository: $REPO_DIR (auto-update skipped)"
elif [ -f "$(dirname "$SCRIPT_DIR")/app/run.py" ]; then
  REPO_DIR="$(dirname "$SCRIPT_DIR")"
  ok "Using current checkout: $REPO_DIR"
else
  REPO_DIR="$ROOT/repo"
  has git || die "git is required. Install git (macOS: xcode-select --install; Ubuntu: sudo apt-get install -y git)."
  if [ -d "$REPO_DIR/.git" ]; then
    if [ -n "$(git -C "$REPO_DIR" status --porcelain --untracked-files=no)" ]; then
      die "$REPO_DIR has uncommitted local changes. Stash or revert them before updating."
    fi
    before="$(git -C "$REPO_DIR" rev-parse --short HEAD)"
    git -C "$REPO_DIR" fetch -q origin main
    git -C "$REPO_DIR" merge -q --ff-only FETCH_HEAD || die "Fast-forward update failed. Remove $REPO_DIR and re-run."
    after="$(git -C "$REPO_DIR" rev-parse --short HEAD)"
    if [ "$before" = "$after" ]; then ok "Up to date: $after"; else ok "Updated: $before -> $after"; fi
  else
    rm -rf "$REPO_DIR.tmp"
    git clone -q "https://github.com/$REPO.git" "$REPO_DIR.tmp" \
      || die "Failed to clone https://github.com/$REPO.git. Check network access or pass --repo-dir."
    mv "$REPO_DIR.tmp" "$REPO_DIR"
    ok "Cloned repository: $REPO_DIR @ $(git -C "$REPO_DIR" rev-parse --short HEAD)"
  fi
fi

APP="$REPO_DIR/app"
REQ="$REPO_DIR/scripts/requirements.txt"
[ -f "$REQ" ] || REQ="$SCRIPT_DIR/requirements.txt"
[ -f "$REQ" ] || die "Cannot locate scripts/requirements.txt"
VER="$(sed -n 's/^DEFAULT_VERSION = "\(.*\)"/\1/p' "$APP/panel/config.py")"
ok "FrameGrid Studio v$VER"

# ---------- 2. Python 3.12 Virtual Environment ----------
say "2/5 Python 3.12 virtual environment"
is312() { "$1" -c 'import sys; sys.exit(0 if sys.version_info[:2]==(3,12) else 1)' >/dev/null 2>&1; }
PY=""
for c in python3.12 python3 python; do
  if has "$c" && is312 "$(command -v "$c")"; then PY="$(command -v "$c")"; break; fi
done
if [ -z "$PY" ] && has uv; then PY="$(uv python find 3.12 2>/dev/null || true)"; fi
if [ -z "$PY" ]; then
  if has uv && ask "Python 3.12 not found. Install via uv?"; then
    uv python install 3.12 && PY="$(uv python find 3.12)"
  else
    die "Python 3.12 is required (macOS: brew install python@3.12; Ubuntu: sudo apt-get install -y python3.12 python3.12-venv)."
  fi
fi
ok "Python: $PY"
if [ -x "$VENV/bin/python" ] && ! is312 "$VENV/bin/python"; then
  die "$VENV was not created with Python 3.12. Delete it and re-run."
fi
if [ ! -x "$VENV/bin/python" ]; then
  if has uv; then uv venv -q -p "$PY" "$VENV"; else "$PY" -m venv "$VENV" || die "Failed to create venv (on Ubuntu install python3.12-venv)"; fi
  ok "Created virtualenv: $VENV"
fi
if port_busy "$VENV/bin/python"; then
  warn "Port $PORT is in use. Dependencies will install; restart the server to apply updates."
fi
if has uv; then
  uv pip install -q -p "$VENV/bin/python" -r "$REQ"
else
  "$VENV/bin/python" -m pip install -q --disable-pip-version-check -r "$REQ"
fi
"$VENV/bin/python" - <<'PY'
import importlib.metadata as m
names = ["fastapi", "uvicorn", "pillow", "httpx", "google-auth-oauthlib", "numpy", "pytest", "google-colab-cli"]
print("   [OK] " + ", ".join(f"{n} {m.version(n)}" for n in names))
PY
COLAB="$VENV/bin/colab"
[ -x "$COLAB" ] || die "Expected CLI binary not found after install: $COLAB"

# ---------- 3. FFmpeg ----------
say "3/5 Full ffmpeg and ffprobe (libx264)"
ff_ok() { has ffmpeg && has ffprobe || return 1; case "$(ffmpeg -hide_banner -encoders 2>/dev/null)" in *libx264*) return 0 ;; *) return 1 ;; esac; }
if ! ff_ok; then
  if [ "$(uname)" = Darwin ] && has brew && ask "Full ffmpeg not found. Install via brew?"; then
    brew install ffmpeg
  elif has apt-get && { [ "$(id -u)" = 0 ] || sudo -n true 2>/dev/null; } && ask "Full ffmpeg not found. Install via apt?"; then
    SUDO=""; [ "$(id -u)" = 0 ] || SUDO="sudo -n"
    $SUDO apt-get update -qq && $SUDO env DEBIAN_FRONTEND=noninteractive apt-get install -y -qq ffmpeg
  fi
fi
ff_ok || die "Full ffmpeg/ffprobe with libx264 is required (macOS: brew install ffmpeg; Ubuntu: sudo apt-get install -y ffmpeg)."
FFMPEG="$(command -v ffmpeg)"; FFPROBE="$(command -v ffprobe)"
ok "$("$FFMPEG" -hide_banner -version | head -1)"

# ---------- 4. Runtime Data Directory & Config ----------
say "4/5 Runtime data directory"
DATA="$(abspath "${DATA:-$ROOT/data}")"
case "$DATA/" in "$REPO_DIR"/*) warn "Data dir ($DATA) is inside the repository tree. Keep it gitignored or move outside." ;; esac
CFG="$DATA/panel_config.json"
if [ -f "$CFG" ]; then
  ok "Preserving existing panel_config.json: $CFG"
  "$VENV/bin/python" - "$CFG" "$COLAB" <<'PY'
import json, sys
cfg = json.load(open(sys.argv[1], encoding="utf-8-sig"))
print("   Configured keys: " + (", ".join(sorted(cfg)) or "(empty)"))
if cfg.get("colab_exe") and cfg["colab_exe"] != sys.argv[2]:
    print(f"   [WARN] Configured colab_exe is {cfg['colab_exe']}, different from {sys.argv[2]}")
PY
else
  "$VENV/bin/python" - "$CFG" "$COLAB" "$FFMPEG" "$FFPROBE" <<'PY'
import json, os, socket, sys
path, colab, ff, fp = sys.argv[1:5]
cfg = {"colab_exe": colab, "ffmpeg_exe": ff, "ffprobe_exe": fp, "host_alias": socket.gethostname()}
tmp = path + ".tmp"
with open(tmp, "w", encoding="utf-8") as f:
    json.dump(cfg, f, ensure_ascii=False, indent=2)
os.replace(tmp, path)
PY
  ok "Created panel_config.json: $CFG"
fi
[ -f "$DATA/panel.db" ] && ok "Preserving existing panel.db (tasks, canvas, and compute ledger kept intact)" || ok "Database panel.db will be initialized on first launch"

# ---------- 5. Colab Auth, Optional Tests & Launcher ----------
say "5/5 Colab auth check and launcher"
ok "$("$COLAB" version 2>/dev/null | head -1)"
if [ -s "$HOME/.config/colab-cli/token.json" ]; then
  ok "Colab CLI token detected (contents are never read by this script)"
  LOGIN=1
else
  warn "Colab CLI is not signed in yet. Mock demo mode works immediately; for real GPU mode run once (0 CCU):"
  echo "      \"$COLAB\" sessions"
  LOGIN=0
fi

if [ "$RUN_TESTS" = 1 ]; then
  echo "   Running full pytest suite (0 CCU)..."
  TLOG="$ROOT/last-test.log"
  if (cd "$APP" && PYTHONDONTWRITEBYTECODE=1 "$VENV/bin/python" -m pytest -q tests -p no:cacheprovider >"$TLOG" 2>&1); then
    ok "Tests: $(tail -1 "$TLOG")"
  else
    tail -15 "$TLOG"
    die "Test suite failed (full log: $TLOG)."
  fi
fi

START="$ROOT/start.sh"
cat > "$START" <<EOF
#!/usr/bin/env bash
# FrameGrid Studio Launcher (generated by scripts/install.sh)
#   bash start.sh          Auto mode (real if authenticated, else mock)
#   bash start.sh --mock   Mock demo mode (0 CCU, rich sample data)
#   bash start.sh --real   Force real Colab GPU mode
set -euo pipefail
MODE=auto; PORT=$PORT
while [ \$# -gt 0 ]; do
  case "\$1" in
    --mock) MODE=mock; shift ;;
    --real) MODE=real; shift ;;
    --port) PORT="\$2"; shift 2 ;;
    *) echo "Unknown option: \$1" >&2; exit 2 ;;
  esac
done
if "$VENV/bin/python" -c "import socket,sys; s=socket.socket(); s.settimeout(0.5); sys.exit(0 if s.connect_ex(('127.0.0.1', \$PORT)) else 1)"; then :; else
  echo "Port \$PORT is already in use: open http://127.0.0.1:\$PORT/ or pass --port 8719" >&2; exit 1
fi
if [ "\$MODE" = auto ] && [ ! -s "\$HOME/.config/colab-cli/token.json" ]; then
  MODE=mock
  echo "Colab CLI is not signed in; starting in mock demo mode (0 CCU)."
fi
echo "FrameGrid Studio: http://127.0.0.1:\$PORT/   mode=\$MODE   (loopback only; press Ctrl+C to stop)"
cd "$APP"
export PYTHONDONTWRITEBYTECODE=1
exec "$VENV/bin/python" "$APP/run.py" --data-dir "$DATA" --port "\$PORT" --mode "\$MODE"
EOF
chmod +x "$START"
ok "Launcher created: $START"

say "Ready: FrameGrid Studio v$VER"
echo "   Try interactive mock demo (0 CCU): bash \"$START\" --mock"
if [ "$LOGIN" = 1 ]; then
  echo "   Start workbench:                   bash \"$START\""
else
  echo "   Start real GPU workflow:           Sign in with Colab CLI above, then run bash \"$START\""
fi
echo "   Update later:                      Re-run scripts/install.sh (runtime data is preserved)"
