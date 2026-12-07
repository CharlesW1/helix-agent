#!/usr/bin/env bash
# Helix stop script

HELIX_DIR="$(cd "$(dirname "$0")" && pwd)"
MAIN_PY="$HELIX_DIR/main.py"
PID_FILE="$HOME/.helix/helix.pid"

# True when PID is alive and is this checkout's main.py (not a reused PID).
is_helix() {
    kill -0 "$1" 2>/dev/null && ps -p "$1" -o command= 2>/dev/null | grep -qF "$MAIN_PY"
}

if [ -f "$PID_FILE" ]; then
    PID=$(cat "$PID_FILE")
    if is_helix "$PID"; then
        kill "$PID"
        # Wait for process to fully exit and release ports
        for i in $(seq 1 10); do
            is_helix "$PID" || break
            sleep 1
        done
        if is_helix "$PID"; then
            echo "Helix did not exit after SIGTERM; sending SIGKILL (PID $PID)"
            kill -9 "$PID" 2>/dev/null
            sleep 1
        fi
        if is_helix "$PID"; then
            echo "ERROR: Helix is still running (PID $PID); PID file kept"
            exit 1
        fi
        rm -f "$PID_FILE"
        echo "Helix stopped (PID $PID)"
    else
        rm -f "$PID_FILE"
        echo "Helix was not running (stale PID file cleaned up)"
    fi
else
    echo "No PID file found — Helix may not be running"
fi

# Kill any orphaned Helix processes not tracked by the PID file. Match the
# interpreter followed by this checkout's absolute main.py path (regex-escaped)
# so editors, greps and shells that merely mention the path are left alone.
MAIN_RE=$(printf '%s' "$MAIN_PY" | sed 's/[][\.*^$+?(){}|]/\\&/g')
pkill -f "[Pp]ython[0-9.]* $MAIN_RE( |\$)" 2>/dev/null && echo "Killed orphaned Helix process(es)" || true
