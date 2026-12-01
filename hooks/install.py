#!/usr/bin/env python3
"""Wire the guard hooks into ~/.claude/settings.json (idempotent; backs up first).

Run:  python3 ~/claude-harness/hooks/install.py
Undo: python3 ~/claude-harness/hooks/install.py --remove

Each hook command is `[ -f PATH ] || exit 0; exec python3 PATH` with PATH shell-quoted:
if the checkout is moved or deleted the hook exits 0 (allow) instead of python's exit 2
(which would block every tool call). Only entries that run this checkout's own scripts are
replaced or removed; entries left behind by a checkout at another path must be deleted by hand.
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

USAGE = """usage: install.py [--remove]

Wires guard.py (PreToolUse) and context_guard.py (UserPromptSubmit) into ~/.claude/settings.json.
  --remove    remove this checkout's entries instead
  -h, --help  show this text
"""

# A hook is ours only if its command runs this checkout's own script (the same resolved
# absolute path), in the form command_for writes or the older bare `python3 PATH`, with the
# path quoted or not. Every other hook is left as it was, including same-named scripts from
# another tool or another checkout. The name patterns below only count those others, for a
# one-line notice: the script name as a whole path component ("context_guard.py",
# "bash-guard.py" and "my.guard.py" all end in "guard.py" and do not match), followed only by
# the end, a space, a quote or ";" (so "guard.py-report" or "guard.py~" does not match).
GUARD_RE = re.compile(r"(?:^|[\s/'\"])guard\.py(?=$|[\s'\";])")
CTX_RE = re.compile(r"(?:^|[\s/'\"])context_guard\.py(?=$|[\s'\";])")


def command_for(script):
    q = shlex.quote(script)
    return f"[ -f {q} ] || exit 0; exec python3 {q}"


GUARD_PATH = os.path.join(HERE, "guard.py")
CTX_PATH = os.path.join(HERE, "context_guard.py")
GUARD = command_for(GUARD_PATH)
CTX = command_for(CTX_PATH)
WRAPPER = ["]", "||", "exit", "0;", "exec", "python3"]


def ours(command, script):
    """True if command is `[ -f P ] || exit 0; exec python3 P` or `python3 P` with P resolving to script."""
    try:
        t = shlex.split(command)
    except ValueError:
        return False
    if len(t) == 2 and t[0] == "python3":
        p = t[1]
    elif len(t) == 10 and t[:2] == ["[", "-f"] and t[3:9] == WRAPPER and t[2] == t[9]:
        p = t[2]
    else:
        return False
    return os.path.isabs(p) and os.path.realpath(p) == os.path.realpath(script)


def strip(entries, script, pattern, verb):
    """Drop hooks that run script (printing each), then entries left with no hooks.
    Returns the kept entries and the number of other hooks that match pattern (left in place)."""
    out, others = [], 0
    for e in entries:
        kept = []
        for h in e.get("hooks", []):
            command = str(h.get("command", ""))
            if ours(command, script):
                print(f"{verb}: {h.get('command')}")
            else:
                others += bool(pattern.search(command))
                kept.append(h)
        if kept:
            e["hooks"] = kept
            out.append(e)
    return out, others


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
    args = sys.argv[1:]
    if args in (["-h"], ["--help"]):
        print(USAGE, end="")
        return 0
    if args not in ([], ["--remove"]):
        sys.stderr.write(USAGE)
        return 2
    remove = args == ["--remove"]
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
    pre, others = strip(hooks.get("PreToolUse", []), GUARD_PATH, GUARD_RE, verb)
    if not remove:
        pre.append({"matcher": ".*", "hooks": [{"type": "command", "command": GUARD, "timeout": 10}]})
    if pre:
        hooks["PreToolUse"] = pre
    else:
        hooks.pop("PreToolUse", None)

    # UserPromptSubmit: append context_guard.py to the existing entry (or create one)
    ups, n = strip(hooks.get("UserPromptSubmit", []), CTX_PATH, CTX_RE, verb)
    others += n
    if others:
        print(f"left in place: {others} other hook(s) named guard.py or context_guard.py, not this checkout's")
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
    sys.exit(main())
