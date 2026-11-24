#!/usr/bin/env python3
"""Wire the guard hooks into ~/.claude/settings.json (idempotent; backs up first).

Run:  python3 ~/claude-harness/hooks/install.py
Undo: python3 ~/claude-harness/hooks/install.py --remove
"""
import json
import os
import shutil
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
SETTINGS = os.path.expanduser("~/.claude/settings.json")
GUARD = f"python3 {HERE}/guard.py"
CTX = f"python3 {HERE}/context_guard.py"


def main():
    remove = "--remove" in sys.argv
    with open(SETTINGS) as f:
        s = json.load(f)
    hooks = s.setdefault("hooks", {})

    # PreToolUse: one matcher-all entry running guard.py
    pre = [e for e in hooks.get("PreToolUse", []) if not any(GUARD in h.get("command", "") for h in e.get("hooks", []))]
    if not remove:
        pre.append({"matcher": ".*", "hooks": [{"type": "command", "command": GUARD, "timeout": 10}]})
    if pre:
        hooks["PreToolUse"] = pre
    else:
        hooks.pop("PreToolUse", None)

    # UserPromptSubmit: append context_guard.py to the existing entry (or create one)
    ups = hooks.setdefault("UserPromptSubmit", [])
    for e in ups:
        e["hooks"] = [h for h in e.get("hooks", []) if CTX not in h.get("command", "")]
    if not remove:
        if not ups:
            ups.append({"hooks": []})
        ups[0]["hooks"].append({"type": "command", "command": CTX, "timeout": 10})
    hooks["UserPromptSubmit"] = [e for e in ups if e.get("hooks")]

    backup = SETTINGS + ".backup." + time.strftime("%Y%m%d%H%M%S", time.gmtime())
    shutil.copy2(SETTINGS, backup)
    with open(SETTINGS, "w") as f:
        json.dump(s, f, indent=2)
        f.write("\n")
    os.makedirs(os.path.expanduser("~/.claude/hooks/state"), exist_ok=True)
    print(("removed" if remove else "installed") + f" — backup at {backup}")
    print("PreToolUse:", json.dumps(hooks.get("PreToolUse", []), indent=1))
    print("UserPromptSubmit:", json.dumps(hooks.get("UserPromptSubmit", []), indent=1))


if __name__ == "__main__":
    main()
