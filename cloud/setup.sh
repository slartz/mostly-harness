#!/bin/bash
# Setup script for a Claude Code cloud environment.
# Installs the rendered global rules as user-level instructions inside the container,
# so cloud sessions follow the same rules as local ones.
#
# Replace the URL with your own copy and pin it to a commit or tag:
# whoever controls this URL controls the agent's standing instructions.
# Set HARNESS_RULES_SHA256 to the expected checksum and the file is installed
# only if it matches. The host must be on the environment's network allowlist.
# The URL must be readable without a login: the raw URL of a private repository
# is not. For a copy already inside the container, use its file:// path.

set -euo pipefail

RULES_URL="${HARNESS_RULES_URL:-https://raw.githubusercontent.com/OWNER/REPO/main/dist/CLAUDE.md}"

mkdir -p "$HOME/.claude"
curl -fsSL "$RULES_URL" -o "$HOME/.claude/CLAUDE.md.tmp"
if [ -n "${HARNESS_RULES_SHA256:-}" ]; then
  ACTUAL="$( (sha256sum "$HOME/.claude/CLAUDE.md.tmp" 2>/dev/null || shasum -a 256 "$HOME/.claude/CLAUDE.md.tmp") | cut -d' ' -f1)"
  if [ "$ACTUAL" != "$HARNESS_RULES_SHA256" ]; then
    rm -f "$HOME/.claude/CLAUDE.md.tmp"
    echo "Checksum mismatch for $RULES_URL: rules not installed" >&2
    exit 1
  fi
else
  echo "Warning: HARNESS_RULES_SHA256 is not set; installing unverified rules" >&2
fi
mv "$HOME/.claude/CLAUDE.md.tmp" "$HOME/.claude/CLAUDE.md"
echo "Installed global rules from $RULES_URL ($(wc -c < "$HOME/.claude/CLAUDE.md") bytes)"
