#!/bin/bash
# Claude Code Stop sound: cancel this session's attention escalation (kill-escalation.sh, next to
# this script), then play Purr, unless the idle timer's quiet marker exists for the session
# (~/.claude/hooks/state/idle-quiet-<session>, see ../IDLE.md). Hook JSON on stdin gives session_id.
DIR="$(cd "$(dirname "$0")" && pwd)"
play() { command -v afplay >/dev/null 2>&1 && afplay "/System/Library/Sounds/$1.aiff" >/dev/null 2>&1; return 0; }

SESSION="$(python3 -c 'import json, re, sys
try:
    d = json.load(sys.stdin)
except Exception:
    d = {}
d = d if isinstance(d, dict) else {}
print(re.sub(r"[^A-Za-z0-9_-]", "", str(d.get("session_id") or "")))' 2>/dev/null)"
SESSION="${SESSION:-nosession}"

bash "$DIR/kill-escalation.sh" "$SESSION" </dev/null >/dev/null 2>&1
[ -e "$HOME/.claude/hooks/state/idle-quiet-$SESSION" ] && exit 0
play Purr </dev/null >/dev/null 2>&1 &
exit 0
