#!/usr/bin/env python3
"""PreToolUse guard — enforces the token-waste rules found in the 2026-09 usage analysis.

Wired from ~/.claude/settings.json as a PreToolUse hook with matcher ".*".
Applies to the main session AND every subagent (hooks are global).

Rules (each independently switchable in guard.json: "enforce" | "warn" | "off"):
  taskoutput  Read/Bash on a background task's .output transcript (the polling loop).
  agentmodel  Agent spawn without an explicit `model` (house rule).
  readsize    Read of a large file with no `limit` (Read has no output ceiling; Bash does).
  pdf         Read of a .pdf without `pages`.
  budget      Subagent past its API-call budget — only Write/Edit/SendMessage remain.
  reread      Unbounded Read of a file already read, unchanged, in this agent's context.

Exit 2 + stderr = block (the message is shown to the model). Exit 0 = allow.
"warn" logs what would have been blocked without blocking — the dry-run mode.
Log: ~/.claude/hooks/state/guard.log
"""
import json
import os
import re
import sys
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
    except Exception:
        pass
    return conf


def log(line):
    try:
        os.makedirs(STATE, exist_ok=True)
        with open(LOG, "a") as f:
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
        env = {k: v[:60] for k, v in os.environ.items() if "CLAUDE" in k.upper() or "AGENT" in k.upper()}
        log(f"DEBUG is_sub={is_sub} agent={agent} env={json.dumps(env)} " + json.dumps(data)[:600])

    path = inp.get("file_path") or ""
    cmd = inp.get("command") or ""

    # 1. Polling a background task's output transcript.
    if (tool == "Read" and re.search(r"/tasks/[^/]+\.output$", path)) or (
        tool == "Bash" and re.search(r"tasks/[^\s'\"]+\.output", cmd)
    ):
        if decide(conf, "taskoutput", agent, tool, path or cmd[:120],
                  "Task .output files are the child's full transcript, and reading one per turn is a polling "
                  "loop at full context cost. Do not poll. Wait for the task-notification, use Monitor, or "
                  "spawn with run_in_background:false when nothing else can proceed."):
            return 2

    # 2. Agent spawn without an explicit model.
    if tool == "Agent" and inp.get("subagent_type") != "fork" and not inp.get("model"):
        if decide(conf, "agentmodel", agent, tool, (inp.get("description") or "")[:80],
                  "Set `model` explicitly on every Agent spawn (house rule: cheapest tier the task's logic "
                  "needs — sonnet for sweeps/summaries, opus for execution; fable only on the user's word)."):
            return 2

    # 3/4/6. Read guards.
    exempt = any(path.startswith(os.path.expanduser(p)) for p in conf.get("exempt_paths", []))
    if tool == "Read" and path and not exempt:
        if path.lower().endswith(".pdf") and not inp.get("pages"):
            if decide(conf, "pdf", agent, tool, path,
                      "PDF Read without `pages`. Read at most 20 pages per call, or extract text via the PDF "
                      "Tools MCP / a Bash pipeline that prints only what you need."):
                return 2
        try:
            st = os.stat(path)
            size, mtime = st.st_size, st.st_mtime
        except Exception:
            size, mtime = 0, None
        unbounded = not inp.get("limit") and not inp.get("offset")
        if size > conf["read_max_bytes"] and not inp.get("limit") and not path.lower().endswith(IMAGE_EXT):
            if decide(conf, "readsize", agent, tool, f"{path} size={size}",
                      f"File is {size // 1024} KB and Read has no output ceiling (Bash output is capped near "
                      "30k chars). Use offset/limit, or grep / sed -n / head through Bash to pull only the "
                      "lines you need."):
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
                      "Only Write/Edit/SendMessage are allowed now: write what you have to your deliverable "
                      "file and end with your report and the context-health line. If the task is genuinely "
                      "unfinished, say exactly what remains so the main agent can re-scope it."):
                return 2
    return 0


def reread_check(conf, agent, tool, path, mtime):
    """Second unbounded Read of an unchanged file within the window is blocked once;
    an identical re-issue within the grace period passes (post-compaction escape hatch)."""
    os.makedirs(STATE, exist_ok=True)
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
    try:
        with open(sf, "w") as f:
            json.dump(state, f)
    except Exception:
        pass
    # Opportunistic prune of stale per-agent state files.
    try:
        for fn in os.listdir(STATE):
            if fn.startswith("reread-") and now - os.path.getmtime(os.path.join(STATE, fn)) > 2 * 86400:
                os.remove(os.path.join(STATE, fn))
    except Exception:
        pass
    if block:
        when = time.strftime("%H:%M UTC", time.gmtime(rec.get("ts", now)))
        if decide(conf, "reread", agent, tool, path,
                  f"You already read this file unchanged at {when}; it is in your context. If it was lost to "
                  "compaction, re-issue this exact Read within 2 minutes and it will pass — otherwise use what "
                  "you have, or read only the range you need with offset/limit."):
            return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
