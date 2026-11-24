#!/bin/bash
# Deploy the global Claude rules to ~/.claude/CLAUDE.md
# Source of truth: rules/ in this repo, rendered by build.py (which backs up the target first)

set -e

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
exec python3 "$SCRIPT_DIR/build.py" --deploy
