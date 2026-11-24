#!/bin/bash
# Setup script for a Claude Code cloud environment.
# Installs the rendered global rules as user-level instructions inside the container,
# so cloud sessions follow the same rules as local ones.
#
# Replace the URL with your own copy and pin it to a commit or tag:
# whoever controls this URL controls the agent's standing instructions.
# The host must be on the environment's network allowlist.

set -euo pipefail

RULES_URL="${HARNESS_RULES_URL:-https://raw.githubusercontent.com/OWNER/REPO/main/dist/CLAUDE.md}"

mkdir -p "$HOME/.claude"
curl -fsSL "$RULES_URL" -o "$HOME/.claude/CLAUDE.md.tmp"
mv "$HOME/.claude/CLAUDE.md.tmp" "$HOME/.claude/CLAUDE.md"
echo "Installed global rules from $RULES_URL ($(wc -c < "$HOME/.claude/CLAUDE.md") bytes)"
