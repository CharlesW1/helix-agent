#!/usr/bin/env bash
# Helix start script — runs in background. Python's logging owns
# ~/.helix/logs/helix.log; launcher stdout/stderr (uncaught tracebacks,
# prints) goes to helix.out so log records aren't written twice.

HELIX_DIR="$(cd "$(dirname "$0")" && pwd)"
OUT_FILE="$HOME/.helix/logs/helix.out"
PID_FILE="$HOME/.helix/helix.pid"

# Ensure user-local bin paths are in PATH (cron environments have a minimal PATH)
export PATH="$HOME/.local/bin:$HOME/.npm-global/bin:$HOME/bin:$HOME/.volta/bin:$PATH"

mkdir -p "$HOME/.helix/logs"

# Don't start if already running. A stale PID file can name a PID the OS has
# since reused, so the process must also be this checkout's main.py.
if [ -f "$PID_FILE" ]; then
    PID=$(cat "$PID_FILE")
    if kill -0 "$PID" 2>/dev/null \
        && ps -p "$PID" -o command= 2>/dev/null | grep -qF "$HELIX_DIR/main.py"; then
        echo "Helix already running (PID $PID)"
        exit 0
    fi
fi

cd "$HELIX_DIR"

# ── Preflight checks ──────────────────────────────────────────────────────────

# Venv check
if [ ! -f "$HELIX_DIR/.venv/bin/python" ]; then
    echo "ERROR: Virtual environment not found."
    echo "Fix: Run the setup wizard first: python3 main.py setup"
    exit 1
fi

PYTHON="$HELIX_DIR/.venv/bin/python"

# Python version check (3.10+)
PYTHON_INFO=$("$PYTHON" -c "import sys; print(sys.version_info.major, sys.version_info.minor)" 2>/dev/null)
PYTHON_MAJOR=$(echo "$PYTHON_INFO" | cut -d' ' -f1)
PYTHON_MINOR=$(echo "$PYTHON_INFO" | cut -d' ' -f2)

if [ -z "$PYTHON_MAJOR" ]; then
    echo "ERROR: Could not determine Python version."
    echo "Fix: Recreate the venv: python3 main.py setup"
    exit 1
fi

if [ "$PYTHON_MAJOR" -lt 3 ] || ([ "$PYTHON_MAJOR" -eq 3 ] && [ "$PYTHON_MINOR" -lt 10 ]); then
    echo "ERROR: Python $PYTHON_MAJOR.$PYTHON_MINOR is too old. Helix requires Python 3.10+."
    echo "Fix: Install Python 3.10+ from https://python.org then re-run: python3 main.py setup"
    exit 1
fi

# Claude Code CLI check
if ! command -v claude &>/dev/null; then
    echo "ERROR: Claude Code CLI not found."
    echo "Fix: Install Claude Code from https://docs.anthropic.com/claude-code"
    exit 1
fi

# Dependencies check: every requirements.txt line must be installed at a
# matching version. If the checker itself fails it warns on stderr and lets
# Helix start, so a checker bug never blocks a boot-time launch.
DEP_ISSUES=$("$PYTHON" -W ignore - <<'PY'
import re
import sys
from importlib import metadata

try:
    try:
        from packaging.requirements import Requirement
    except ImportError:
        Requirement = None
    with open("requirements.txt") as f:
        lines = [line.split("#", 1)[0].strip() for line in f]
    for line in filter(None, lines):
        if Requirement is not None:
            req = Requirement(line)
            name, spec = req.name, req.specifier
        else:
            name, spec = re.split(r"[\s\[<>=!~;]", line, maxsplit=1)[0], None
        try:
            version = metadata.version(name)
        except metadata.PackageNotFoundError:
            print("  Missing: " + line)
            continue
        if spec is not None and not spec.contains(version, prereleases=True):
            print(f"  Wrong version: {line} (have {version})")
except Exception as exc:
    print(f"WARNING: dependency check skipped: {exc}", file=sys.stderr)
PY
)

if [ -n "$DEP_ISSUES" ]; then
    echo "ERROR: Missing or outdated dependencies:"
    echo "$DEP_ISSUES"
    echo ""
    echo "Fix: source .venv/bin/activate && pip install --upgrade -r requirements.txt"
    exit 1
fi

# ── Launch ──────────────────────────────────────────────────────────────────────
nohup env PYTHONUNBUFFERED=1 "$PYTHON" "$HELIX_DIR/main.py" >> "$OUT_FILE" 2>&1 &
echo $! > "$PID_FILE"
echo "Helix started (PID $(cat "$PID_FILE"))"
