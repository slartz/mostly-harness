#!/bin/bash
# Claude Code attention escalation script
# Reads hook JSON from stdin to determine timing

# Kill any existing escalation (full process tree)
source ~/.claude/hooks/kill-escalation.sh

# Read hook input to check if this is plan mode
INPUT=$(cat)
TOOL_NAME=$(echo "$INPUT" | grep -o '"tool_name":"[^"]*"' | head -1 | cut -d'"' -f4)

# Play initial Pop
afplay /System/Library/Sounds/Pop.aiff &

if [ "$TOOL_NAME" = "ExitPlanMode" ] || [ "$TOOL_NAME" = "AskUserQuestion" ]; then
  # Needs reading/thinking: longer timings (120s / 300s)
  ( sleep 120 && afplay /System/Library/Sounds/Hero.aiff \
    && sleep 180 && afplay /System/Library/Sounds/Hero.aiff && sleep 0.8 && afplay /System/Library/Sounds/Hero.aiff \
  ) & echo $! > /tmp/claude-escalation.pid
else
  # Quick approval (permissions, MCP tools): 30 / 90 / 180
  ( sleep 30 && afplay /System/Library/Sounds/Hero.aiff \
    && sleep 60 && afplay /System/Library/Sounds/Hero.aiff && sleep 0.8 && afplay /System/Library/Sounds/Hero.aiff \
    && sleep 90 && afplay /System/Library/Sounds/Hero.aiff && sleep 0.8 && afplay /System/Library/Sounds/Hero.aiff && sleep 0.8 && afplay /System/Library/Sounds/Hero.aiff \
  ) & echo $! > /tmp/claude-escalation.pid
fi
