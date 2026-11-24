#!/bin/bash
# Cancel this session's attention escalation. Session id from $1, else from hook JSON on stdin.
# Only kills a process whose command line shows it is escalation.sh's sequence; otherwise the
# PID file is stale (the PID may have been reused) and is just removed.
SESSION="$1"
if [ -z "$SESSION" ]; then
  SESSION="$(python3 -c 'import json, sys
try:
    d = json.load(sys.stdin)
except Exception:
    d = {}
print(str((d if isinstance(d, dict) else {}).get("session_id") or ""))' 2>/dev/null)"
fi
SESSION="$(printf '%s' "$SESSION" | tr -cd 'A-Za-z0-9_-')"
T="${TMPDIR:-/tmp}"
PIDFILE="${T%/}/claude-escalation-${SESSION:-nosession}.pid"
PID="$(cat "$PIDFILE" 2>/dev/null)"
case "$PID" in '' | *[!0-9]*) PID="" ;; esac
if [ -n "$PID" ] && ps -o command= -p "$PID" 2>/dev/null | grep -q 'escalation\.sh --run'; then
  CHILDREN="$(pgrep -P "$PID")"
  kill "$PID" 2>/dev/null
  for C in $CHILDREN; do
    pkill -P "$C" 2>/dev/null
    kill "$C" 2>/dev/null
  done
fi
rm -f "$PIDFILE"
exit 0
