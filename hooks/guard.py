#!/usr/bin/env python3
"""PreToolUse guard — enforces the token-waste rules found in the 2026-09 usage analysis.

Wired from ~/.claude/settings.json as a PreToolUse hook with matcher ".*".
Applies to the main session AND every subagent (hooks are global).

Rules (each independently switchable in guard.json: "enforce" | "warn" | "off"):
  taskoutput  Read of a background task's .output transcript, or a Bash command that reads one
              (the polling loop).
  agentmodel  Agent spawn without an explicit `model` (house rule), unless the agent type's own
              definition in ~/.claude/agents or <cwd>/.claude/agents sets `model:`.
  readsize    Read of a large file with no `limit` or `pages` (images exempt).
  pdf         Read of a .pdf without `pages`.
  budget      Subagent past its API-call budget — only the tools in `budget_allowed_after` remain
              (guard.json: Write/Edit/SendMessage/SubagentHandback).
  reread      Unbounded Read of a file already read, unchanged, in this agent's context.

Exit 2 + stderr = block (the message is shown to the model). Exit 0 = allow.
"warn" logs what would have been blocked without blocking — the dry-run mode.
Log: ~/.claude/hooks/state/guard.log
"""
import fcntl
import json
import os
import re
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
STATE = os.path.expanduser("~/.claude/hooks/state")
LOG = os.path.join(STATE, "guard.log")

DEFAULTS = {
    "mode": {
        "taskoutput": "enforce",
        "agentmodel": "enforce",
        "readsize": "warn",
        "pdf": "warn",
        "budget": "warn",
        "reread": "warn",
    },
    "read_max_bytes": 150000,
    "budget_calls": 150,
    "budget_allowed_after": ["Write", "Edit", "SendMessage"],
    "reread_window_min": 60,
    "reread_grace_sec": 120,
    "debug": False,
}

IMAGE_EXT = (".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".svg")
TASK_OUTPUT_RE = re.compile(r"(?<![^/\s'\"=])tasks/[^/\s'\"]+\.output(?=$|[\s'\";|&)<>])")
READERS = frozenset("cat head tail less more sed awk grep egrep fgrep rg strings nl tac cut jq "
                    "python python3 perl ruby node".split())


def reads_task_output(cmd):
    """True if a simple command reads tasks/<name>.output: a reading program among the words before
    the path, or the path as the target of `<`. Separators inside quotes do not split a command."""
    for m in TASK_OUTPUT_RE.finditer(cmd):
        start = m.start()
        while start > 0 and cmd[start - 1] not in " \t\n'\"<>=()`":
            start -= 1
        seg, quote, i = 0, None, 0
        while i < start:
            c = cmd[i]
            if quote:
                if c == quote:
                    quote = None
                elif c == "\\" and quote == '"':
                    i += 1
            elif c == "\\":
                i += 1
            elif c in "'\"":
                quote = c
            elif c in "\n;|" or cmd.startswith("&&", i):
                seg = i + (2 if cmd.startswith(("&&", "||"), i) else 1)
            i += 1
        prefix = cmd[seg:start]
        before = prefix.rstrip(" \t'\"")
        if before.endswith("<") and not before.endswith("<<"):
            return True
        if any(os.path.basename(w) in READERS for w in re.split(r"[\s()`'\"$=]+", prefix)):
            return True
    return False


def load_conf():
    conf = json.loads(json.dumps(DEFAULTS))
    try:
        with open(os.path.join(HERE, "guard.json")) as f:
            user = json.load(f)
        for k, v in user.items():
            if k == "mode" and isinstance(v, dict):
                conf["mode"].update(v)
            else:
                conf[k] = v
    except Exception as e:
        log(f"CONFIG guard.json could not be read ({type(e).__name__}: {str(e)[:120]}); using built-in defaults")
    return conf


def under(path, prefix):
    """True if path is prefix itself or lies inside it (a path-prefix match, not a string one)."""
    prefix = os.path.expanduser(prefix).rstrip("/")
    return path == prefix or path.startswith(prefix + "/")


def log(line):
    try:
        os.makedirs(STATE, mode=0o700, exist_ok=True)
        with os.fdopen(os.open(LOG, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600), "a") as f:
            f.write(time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()) + " " + line + "\n")
    except Exception:
        pass


def decide(conf, rule, agent, tool, detail, message):
    """Apply the rule's mode. Returns True if the tool call must be blocked."""
    mode = conf["mode"].get(rule, "off")
    if mode == "off":
        return False
    log(f"{mode.upper()} {rule} agent={agent} tool={tool} {detail}")
    if mode == "enforce":
        sys.stderr.write(f"[guard:{rule}] {message}\n")
        return True
    return False


def find_subagent_transcript(session_transcript, tool_use_id):
    """Return the subagent transcript containing this tool_use_id, or None if the caller is main.
    Only the tail of each file is scanned (the id was written milliseconds ago), newest file first."""
    if not session_transcript or not tool_use_id or not session_transcript.endswith(".jsonl"):
        return None
    d = session_transcript[:-6] + "/subagents"
    if not os.path.isdir(d):
        return None
    tid = tool_use_id.encode()
    files = []
    for fn in os.listdir(d):
        if fn.endswith(".jsonl"):
            p = os.path.join(d, fn)
            try:
                files.append((os.path.getmtime(p), p))
            except Exception:
                pass
    files = sorted(files, reverse=True)[:40]
    if not files:
        return None
    # The transcript append is asynchronous and sometimes lands after the hook fires.
    # If any agent wrote within the last minute, re-check briefly before concluding "main".
    active = time.time() - files[0][0] < 60
    for attempt in range(8 if active else 1):
        if attempt:
            time.sleep(0.05)
        for _, p in files:
            try:
                size = os.path.getsize(p)
                with open(p, "rb") as f:
                    f.seek(max(0, size - 65536))
                    if tid in f.read():
                        return p
            except Exception:
                pass
    return None


def count_calls(transcript_path):
    """Distinct API responses in a transcript (assistant records share requestId across splits)."""
    seen = set()
    try:
        with open(transcript_path, "rb") as f:
            for raw in f:
                if not re.search(rb'"type":\s*"assistant"', raw):
                    continue
                m = re.search(rb'"requestId":\s*"([^"]+)"', raw)
                seen.add(m.group(1) if m else raw[:80])
    except Exception:
        return 0
    return len(seen)


def main():
    try:
        data = json.load(sys.stdin)
    except Exception:
        return 0
    conf = load_conf()
    tool = data.get("tool_name", "")
    inp = data.get("tool_input") or {}
    transcript = data.get("transcript_path") or ""
    # Inside a subagent the hook still receives the PARENT's transcript_path. Current
    # Claude Code passes agent_id there; its transcript is <session>/subagents/agent-<id>.jsonl.
    # Older builds carry no id, so fall back to finding this tool_use_id in those files.
    agent_id = data.get("agent_id")
    if agent_id and re.fullmatch(r"[A-Za-z0-9_-]+", str(agent_id)) and transcript.endswith(".jsonl"):
        sub_path = f"{transcript[:-6]}/subagents/agent-{agent_id}.jsonl"
    else:
        sub_path = find_subagent_transcript(transcript, data.get("tool_use_id"))
    is_sub = sub_path is not None
    if is_sub:
        transcript = sub_path
    agent = os.path.basename(transcript).replace(".jsonl", "") if transcript else data.get("session_id", "?")
    if conf.get("debug"):
        log(f"DEBUG is_sub={is_sub} agent={agent} event={data.get('hook_event_name', '?')} tool={tool}")

    path = inp.get("file_path") or ""
    cmd = inp.get("command") or ""

    # 1. Polling a background task's output transcript.
    if (tool == "Read" and re.search(r"/tasks/[^/]+\.output$", path)) or (
        tool == "Bash" and reads_task_output(cmd)
    ):
        if decide(conf, "taskoutput", agent, tool, path or cmd[:120],
                  "Task .output files are the child's full transcript, and reading one per turn is a polling "
                  "loop at full context cost. Do not poll: wait for the task notification, or use Monitor."):
            return 2

    # 2. Agent spawn without an explicit model (an agent type whose definition sets one passes).
    if (tool == "Agent" and inp.get("subagent_type") != "fork" and not inp.get("model")
            and not agent_defines_model(inp.get("subagent_type"), data.get("cwd"))):
        if decide(conf, "agentmodel", agent, tool, (inp.get("description") or "")[:80],
                  "Set `model` explicitly on every Agent spawn (house rule: the cheapest model the task's "
                  "logic needs — haiku or sonnet for sweeps and summaries, opus for execution, the strongest "
                  "model for judgment deliverables such as a plan or a design review). An agent type whose own "
                  "definition sets `model:` (in ~/.claude/agents or .claude/agents) is let through; plugin "
                  "agents are not looked up, so pass `model` for them."):
            return 2

    # 3/4/6. Read guards.
    exempt = any(under(path, p) for p in conf.get("exempt_paths", []))
    if tool == "Read" and path and not exempt:
        if path.lower().endswith(".pdf") and not inp.get("pages"):
            if decide(conf, "pdf", agent, tool, path,
                      "PDF Read without `pages`. Read at most 20 pages per call with `pages`, or extract text "
                      "with a shell pipeline that prints only what you need."):
                return 2
        try:
            st = os.stat(path)
            size, mtime = st.st_size, st.st_mtime
        except Exception:
            size, mtime = 0, None
        # `pages` bounds a Read just as limit/offset do.
        unbounded = not inp.get("limit") and not inp.get("offset") and not inp.get("pages")
        if (size > conf["read_max_bytes"] and not inp.get("limit") and not inp.get("pages")
                and not path.lower().endswith(IMAGE_EXT)):
            if decide(conf, "readsize", agent, tool, f"{path} size={size}",
                      f"File is {size // 1024} KB, too large to read whole: use offset/limit, or grep / "
                      "sed -n / head through the shell to pull only the lines you need."):
                return 2
        if unbounded and mtime is not None and conf["mode"].get("reread", "off") != "off":
            rc = reread_check(conf, agent, tool, path, mtime)
            if rc:
                return rc

    # 5. Subagent call budget.
    if is_sub and tool not in conf["budget_allowed_after"] and conf["mode"].get("budget", "off") != "off":
        n = count_calls(transcript)
        if n >= conf["budget_calls"]:
            if decide(conf, "budget", agent, tool, f"calls={n}",
                      f"This subagent has made {n} API calls (budget {conf['budget_calls']}). Stop exploring. "
                      f"Only {'/'.join(map(str, conf['budget_allowed_after']))} are allowed now: write what you "
                      "have to your deliverable file and end with your report and the context-health line. "
                      "If the task is genuinely "
                      "unfinished, say exactly what remains so the main agent can re-scope it."):
                return 2
    return 0


AGENT_FILES_MAX = 200
AGENT_HEAD_BYTES = 4096


def frontmatter(head):
    """(name, model) from a YAML frontmatter block at the top of head, or None if there is none.
    Simple line matching on top-level keys only; no YAML library."""
    lines = head.lstrip("﻿").splitlines()
    if not lines or lines[0].strip() != "---":
        return None
    found = {}
    for line in lines[1:]:
        if line.strip() == "---":
            break
        m = re.match(r"(name|model):(.*)$", line)
        if m and m.group(1) not in found:
            value = re.sub(r"\s+#.*$", "", m.group(2)).strip().strip("'\"").strip()
            found[m.group(1)] = value
    return found.get("name"), found.get("model")


def agent_defines_model(name, cwd):
    """True if a custom agent definition named `name` sets a model other than inherit.
    Project agents (<cwd>/.claude/agents) are searched before user agents (~/.claude/agents) and the
    first matching definition decides. Plugin agents (plugin:name) are not resolved. Any error: False."""
    if not isinstance(name, str) or not name or ":" in name:
        return False
    try:
        dirs = []
        if isinstance(cwd, str) and cwd:
            dirs.append(os.path.join(cwd, ".claude", "agents"))
        dirs.append(os.path.expanduser("~/.claude/agents"))
        seen = 0
        for d in dirs:
            if not os.path.isdir(d):
                continue
            for root, subdirs, files in os.walk(d):
                subdirs.sort()
                for fn in sorted(files):
                    if not fn.endswith(".md"):
                        continue
                    seen += 1
                    if seen > AGENT_FILES_MAX:
                        return False
                    with open(os.path.join(root, fn), "rb") as f:
                        head = f.read(AGENT_HEAD_BYTES).decode("utf-8", "replace")
                    fm = frontmatter(head)
                    if fm is None:
                        continue
                    fm_name, model = fm
                    if (fm_name or fn[:-3]) == name:
                        return bool(model) and model.lower() != "inherit"
    except Exception:
        return False
    return False


def reread_check(conf, agent, tool, path, mtime):
    """Second unbounded Read of an unchanged file within the window is blocked once;
    an identical re-issue within the grace period passes (post-compaction escape hatch).
    The state update runs under one exclusive lock (parallel Reads must not lose each other's
    records) and is written atomically; if the lock cannot be taken, the check is skipped."""
    if not re.fullmatch(r"[A-Za-z0-9_-]+", str(agent)):
        return 0  # no safe state file name (e.g. an odd session_id): skip the check
    try:
        os.makedirs(STATE, mode=0o700, exist_ok=True)
        lock = open(os.path.join(STATE, "reread.lock"), "a")
    except Exception:
        return 0
    try:
        if not lock_exclusive(lock):
            log(f"LOCKFAIL reread agent={agent} {path}")
            return 0
        block, rec, now = reread_update(conf, agent, path, mtime)
    except Exception:
        return 0
    finally:
        lock.close()  # releases the flock
    if block:
        when = time.strftime("%H:%M UTC", time.gmtime(rec.get("ts", now)))
        if decide(conf, "reread", agent, tool, path,
                  f"You already read this file unchanged at {when}; it is in your context. If it was lost to "
                  "compaction, re-issue this exact Read within 2 minutes and it will pass — otherwise use what "
                  "you have, or read only the range you need with offset/limit."):
            return 2
    return 0


def lock_exclusive(f, timeout=2.0):
    end = time.time() + timeout
    while True:
        try:
            fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except BlockingIOError:
            if time.time() >= end:
                return False
            time.sleep(0.01)
        except Exception:
            return False


def reread_update(conf, agent, path, mtime):
    """Load, update and atomically rewrite this agent's reread state. Caller holds the lock."""
    sf = os.path.join(STATE, f"reread-{agent}.json")
    try:
        with open(sf) as f:
            state = json.load(f)
    except Exception:
        state = {}
    now = time.time()
    rec = state.get(path)
    block = False
    if rec and rec.get("mtime") == mtime and now - rec.get("ts", 0) < conf["reread_window_min"] * 60:
        denied = rec.get("denied_ts")
        if denied and now - denied < conf["reread_grace_sec"]:
            rec["denied_ts"] = None  # grace re-issue: allow
        else:
            rec["denied_ts"] = now
            block = True
    else:
        rec = {"mtime": mtime, "ts": now, "denied_ts": None}
    if not block:
        rec["ts"] = now
    state[path] = rec
    if len(state) > 400:
        state = dict(sorted(state.items(), key=lambda kv: kv[1].get("ts", 0))[-300:])
    tmp = None
    saved = False
    try:
        fd, tmp = tempfile.mkstemp(dir=STATE, prefix=".reread-tmp-")
        with os.fdopen(fd, "w") as f:
            json.dump(state, f)
        os.replace(tmp, sf)
        tmp = None
        saved = True
    except Exception:
        pass
    finally:
        if tmp:
            try:
                os.remove(tmp)
            except Exception:
                pass
    # Occasional prune (at most once an hour) of stale per-agent state files and leaked temp files.
    stamp = os.path.join(STATE, ".reread-prune")
    try:
        last = os.path.getmtime(stamp)
    except Exception:
        last = 0
    if now - last > 3600:
        try:
            with open(stamp, "w"):
                pass
            for fn in os.listdir(STATE):
                if fn.startswith(("reread-", ".reread-tmp-")) and now - os.path.getmtime(os.path.join(STATE, fn)) > 2 * 86400:
                    os.remove(os.path.join(STATE, fn))
        except Exception:
            pass
    if block and not saved:
        # Without the saved denial time the promised retry could never pass: fail open.
        log(f"UNSAVED reread agent={agent} {path}: state not written, allowing")
        block = False
    return block, rec, now


if __name__ == "__main__":
    sys.exit(main())
