#!/bin/bash
# Kill any running escalation and ALL descendant processes
PID=$(cat /tmp/claude-escalation.pid 2>/dev/null)
if [ -n "$PID" ]; then
  # Kill entire process tree rooted at PID
  pgrep -P $PID | while read CHILD; do
    pgrep -P $CHILD | xargs kill 2>/dev/null
    kill $CHILD 2>/dev/null
  done
  kill $PID 2>/dev/null
fi
rm -f /tmp/claude-escalation.pid
