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
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
SETTINGS = os.path.expanduser("~/.claude/settings.json")

# The script name only as a whole path component: "context_guard.py", "bash-guard.py" and
# "my.guard.py" all end in "guard.py" and must not match. After the name only the end, a
# space, a quote or ";" may follow, so "guard.py-report" or "guard.py~" is not ours either.
GUARD_RE = re.compile(r"(?:^|[\s/'\"])guard\.py(?=$|[\s'\";])")
CTX_RE = re.compile(r"(?:^|[\s/'\"])context_guard\.py(?=$|[\s'\";])")


def command_for(script):
    q = shlex.quote(script)
    return f"[ -f {q} ] || exit 0; exec python3 {q}"


GUARD = command_for(os.path.join(HERE, "guard.py"))
CTX = command_for(os.path.join(HERE, "context_guard.py"))


def strip(entries, pattern, verb):
    """Drop hooks whose command matches pattern (printing each), then entries left with no hooks."""
    out = []
    for e in entries:
        kept = []
        for h in e.get("hooks", []):
            if pattern.search(str(h.get("command", ""))):
                print(f"{verb}: {h.get('command')}")
            else:
                kept.append(h)
        if kept:
            e["hooks"] = kept
            out.append(e)
    return out


def backup_exclusive(src, base):
    """Copy src to base (or base.1, base.2, ...) without ever overwriting an existing file."""
    st = os.stat(src)
    mode = st.st_mode & 0o7777
    with open(src, "rb") as f:
        data = f.read()
    name, n = base, 0
    while True:
        try:
            fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
            break
        except FileExistsError:
            n += 1
            name = f"{base}.{n}"
    with os.fdopen(fd, "wb") as f:
        f.write(data)
    os.chmod(name, mode)
    os.utime(name, (st.st_atime, st.st_mtime))
    return name


def write_atomic(path, obj, mode):
    # Write through a symlink: the temp file sits beside the real file, the link stays a link.
    path = os.path.realpath(path)
    d = os.path.dirname(path)
    os.makedirs(d, exist_ok=True)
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
    verb = "removed" if remove else "replaced"

    # PreToolUse: one matcher-all entry running guard.py
    pre = strip(hooks.get("PreToolUse", []), GUARD_RE, verb)
    if not remove:
        pre.append({"matcher": ".*", "hooks": [{"type": "command", "command": GUARD, "timeout": 10}]})
    if pre:
        hooks["PreToolUse"] = pre
    else:
        hooks.pop("PreToolUse", None)

    # UserPromptSubmit: append context_guard.py to the existing entry (or create one)
    ups = strip(hooks.get("UserPromptSubmit", []), CTX_RE, verb)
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

    if os.path.islink(SETTINGS):
        print(f"{SETTINGS} is a symlink; writing to {os.path.realpath(SETTINGS)}")
    if existed:
        backup = backup_exclusive(SETTINGS, SETTINGS + ".backup." + time.strftime("%Y%m%d%H%M%S", time.gmtime()))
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
