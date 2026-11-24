#!/usr/bin/env python3
"""Wire the guard hooks into ~/.claude/settings.json (idempotent; backs up first).

Run:  python3 ~/claude-harness/hooks/install.py
Undo: python3 ~/claude-harness/hooks/install.py --remove

Each hook command is `[ -f PATH ] || exit 0; exec python3 PATH` with PATH shell-quoted:
if the checkout is moved or deleted the hook exits 0 (allow) instead of python's exit 2
(which would block every tool call). Entries from any earlier install are recognised by
script name, so a reinstall from a new path replaces them instead of adding duplicates.
"""
import json
import os
import re
import shlex
import shutil
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
SETTINGS = os.path.expanduser("~/.claude/settings.json")

# "context_guard.py" contains "guard.py": the guard matcher must not be preceded by a word char.
GUARD_RE = re.compile(r"(?<!\w)guard\.py(?!\w)")
CTX_RE = re.compile(r"(?<!\w)context_guard\.py(?!\w)")


def command_for(script):
    q = shlex.quote(script)
    return f"[ -f {q} ] || exit 0; exec python3 {q}"


GUARD = command_for(os.path.join(HERE, "guard.py"))
CTX = command_for(os.path.join(HERE, "context_guard.py"))


def strip(entries, pattern):
    """Drop hooks whose command matches pattern, then entries left with no hooks."""
    out = []
    for e in entries:
        kept = [h for h in e.get("hooks", []) if not pattern.search(str(h.get("command", "")))]
        if kept:
            e["hooks"] = kept
            out.append(e)
    return out


def write_atomic(path, obj, mode):
    d = os.path.dirname(path)
    fd, tmp = tempfile.mkstemp(dir=d, prefix=".settings.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(obj, f, indent=2)
            f.write("\n")
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise


def main():
    remove = "--remove" in sys.argv
    existed = os.path.exists(SETTINGS)
    if existed:
        with open(SETTINGS) as f:
            s = json.load(f)
        mode = os.stat(SETTINGS).st_mode & 0o7777
    elif remove:
        print(f"nothing to remove — {SETTINGS} does not exist")
        return
    else:
        os.makedirs(os.path.dirname(SETTINGS), exist_ok=True)
        s = {}
        mode = 0o644
    hooks = s.setdefault("hooks", {})

    # PreToolUse: one matcher-all entry running guard.py
    pre = strip(hooks.get("PreToolUse", []), GUARD_RE)
    if not remove:
        pre.append({"matcher": ".*", "hooks": [{"type": "command", "command": GUARD, "timeout": 10}]})
    if pre:
        hooks["PreToolUse"] = pre
    else:
        hooks.pop("PreToolUse", None)

    # UserPromptSubmit: append context_guard.py to the existing entry (or create one)
    ups = strip(hooks.get("UserPromptSubmit", []), CTX_RE)
    if not remove:
        if not ups:
            ups.append({"hooks": []})
        ups[0]["hooks"].append({"type": "command", "command": CTX, "timeout": 10})
    if ups:
        hooks["UserPromptSubmit"] = ups
    else:
        hooks.pop("UserPromptSubmit", None)
    if not hooks:
        s.pop("hooks", None)

    if existed:
        backup = SETTINGS + ".backup." + time.strftime("%Y%m%d%H%M%S", time.gmtime())
        shutil.copy2(SETTINGS, backup)
        note = f"backup at {backup}"
    else:
        note = f"created {SETTINGS} (no backup: it did not exist)"
    write_atomic(SETTINGS, s, mode)
    os.makedirs(os.path.expanduser("~/.claude/hooks/state"), exist_ok=True)
    print(("removed" if remove else "installed") + f" — {note}")
    print("PreToolUse:", json.dumps(hooks.get("PreToolUse", []), indent=1))
    print("UserPromptSubmit:", json.dumps(hooks.get("UserPromptSubmit", []), indent=1))


if __name__ == "__main__":
    main()
