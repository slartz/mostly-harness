#!/bin/bash
# Claude Code attention escalation: Pop now, then Hero sounds after growing delays until
# kill-escalation.sh (next to this script) cancels it. Hook JSON on stdin gives session_id
# and tool_name; one PID file per session. CLAUDE_ESCALATION_SCALE multiplies every delay.
DIR="$(cd "$(dirname "$0")" && pwd)"
SELF="$DIR/$(basename "$0")"
T="${TMPDIR:-/tmp}"
SCALE="${CLAUDE_ESCALATION_SCALE:-1}"
[[ "$SCALE" =~ ^[0-9]*\.?[0-9]+$ ]] || SCALE=1
play() { command -v afplay >/dev/null 2>&1 && afplay "/System/Library/Sounds/$1.aiff" >/dev/null 2>&1; return 0; }
pause() { sleep "$(awk -v a="$1" -v s="$SCALE" 'BEGIN { printf "%.3f", a * s }')"; }

if [ "$1" = "--run" ]; then
  # Background sequence. Removes its own PID file when it finishes (unless a newer one replaced it).
  PIDFILE="${T%/}/claude-escalation-$2.pid"
  echo "$$" > "$PIDFILE"
  if [ "$3" = "ExitPlanMode" ] || [ "$3" = "AskUserQuestion" ]; then
    # Needs reading/thinking: 120 s, then 180 s more
    pause 120 && play Hero && pause 180 && play Hero && pause 0.8 && play Hero
  else
    # Quick approval (permissions, MCP tools): 30 s, then 60 s, then 90 s more
    pause 30 && play Hero && pause 60 && play Hero && pause 0.8 && play Hero \
      && pause 90 && play Hero && pause 0.8 && play Hero && pause 0.8 && play Hero
  fi
  [ "$(cat "$PIDFILE" 2>/dev/null)" = "$$" ] && rm -f "$PIDFILE"
  exit 0
fi

read -r SESSION TOOL_NAME <<EOF
$(python3 -c 'import json, re, sys
try:
    d = json.load(sys.stdin)
except Exception:
    d = {}
d = d if isinstance(d, dict) else {}
c = lambda k: re.sub(r"[^A-Za-z0-9_-]", "", str(d.get(k) or ""))
print(c("session_id") or "nosession", c("tool_name"))' 2>/dev/null)
EOF
SESSION="${SESSION:-nosession}"
# Silent while the idle timer has woken this session (see ../IDLE.md).
[ -e "$HOME/.claude/hooks/state/idle-quiet-$SESSION" ] && exit 0

bash "$DIR/kill-escalation.sh" "$SESSION" </dev/null >/dev/null 2>&1
play Pop </dev/null >/dev/null 2>&1 &
bash "$SELF" --run "$SESSION" "$TOOL_NAME" </dev/null >/dev/null 2>&1 &
echo "$!" > "${T%/}/claude-escalation-$SESSION.pid"
exit 0
