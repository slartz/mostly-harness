"""Shared code for idle_timer.py and compact_guard.py: config, log, transcript analysis,
project lock and quiet marker. See IDLE.md.
"""
import hashlib
import json
import os
import re
import stat
import sys
import time
from datetime import datetime

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)
from context_guard import last_context

STATE = os.path.expanduser("~/.claude/hooks/state")
LOG = os.path.join(STATE, "idle.log")

DEFAULTS = {
    "idle_timer": {
        "enabled": True,
        "delay_minutes": 45,
        "retry_minutes": 10,
        "ticks": 4,
        "work_hours": {"start": "07:00", "end": "01:00"},
        "min_context": 150000,
        "max_savepoint_attempts": 2,
        "max_deferrals": 3,
        "lock_stale_minutes": 30,
        "tail_minutes": 15,
        "settle_seconds": 20,
        "poll_seconds": 15,
        "compact_after_minutes": 54,
        "idle_compact_min": 300000,
        "skip_entrypoints": ["sdk-cli"],
    },
    "compact_guard": {
        "mode": "log",
        "idle_minutes": 45,
        "active_block_min": 600000,
        "active_block_max": 940000,
        "rewake_seconds": 60,
        "not_twice_minutes": 30,
        "hold_manual_once": True,
        "waiting_after_minutes": 60,
        "manual_override": ["anyway", "force"],
    },
}

SIDE = re.compile(rb'"isSidechain":\s*true')
USER = re.compile(rb'"type":\s*"user"')
ASSISTANT = re.compile(rb'"type":\s*"assistant"')
RESULT = re.compile(rb'"type":\s*"tool_result"')
WRITE = re.compile(rb'"name":\s*"Write"')
SUMMARY = re.compile(rb'"isCompactSummary":\s*true')
TAGS = (("[idle-timer tick", "tick"), ("[idle-timer deferred", "deferred"), ("[idle-timer savepoint", "savepoint-wake"))
COMMAND_PREFIXES = ("<local-command-caveat>", "<command-name>", "<local-command-stdout>")
HOOK_FEEDBACK = "Stop hook feedback:"


def load_conf():
    """Both sections with defaults filled in plus project_map, or None when the file is missing or unreadable."""
    try:
        with open(os.environ.get("IDLE_CONF") or os.path.join(HERE, "idle.json")) as f:
            c = json.load(f)
        conf = {k: dict(v, **(c.get(k) or {})) for k, v in DEFAULTS.items()}
        conf["project_map"] = c["project_map"] if isinstance(c.get("project_map"), dict) else {}
        return conf
    except Exception:
        return None


def read_input():
    try:
        d = json.load(sys.stdin)
    except Exception:
        return None
    return d if isinstance(d, dict) else None


def session_of(data):
    s = data.get("session_id")
    return s if isinstance(s, str) and re.fullmatch(r"[A-Za-z0-9_-]+", s) else None


def session_folder(data):
    p = os.environ.get("CLAUDE_PROJECT_DIR") or data.get("cwd")
    return p if isinstance(p, str) and p else None


def project_of(data, conf=None):
    """The session folder, or the project project_map maps it to; None unless it contains JOURNAL.md."""
    p = session_folder(data)
    if not p:
        return None
    real = os.path.realpath(p)
    for k, v in ((conf or {}).get("project_map") or {}).items():
        if isinstance(k, str) and isinstance(v, str) and v and os.path.realpath(k) == real:
            p = v
            break
    return p if os.path.isfile(os.path.join(p, "JOURNAL.md")) else None


def target(data, project):
    """Text naming the project in a savepoint wake when the session folder was mapped to it."""
    folder = session_folder(data)
    if folder and os.path.realpath(folder) == os.path.realpath(project):
        return ""
    return f" for the project at {project} (this session's folder is mapped to it)"


def is_subagent(data):
    return bool(data.get("agent_id"))


def state(name):
    return os.path.join(STATE, name)


def log(session, script, decision, reason, ctx=None):
    try:
        os.makedirs(STATE, mode=0o700, exist_ok=True)
        with os.fdopen(os.open(LOG, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600), "a") as f:
            f.write(f"{time.strftime('%Y-%m-%dT%H:%M:%S%z')} {session[:8]} {script} {decision} ({reason}) ctx={ctx}\n")
    except Exception:
        pass


def write_file(path, text):
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    with open(path, "w") as f:
        f.write(text)


def remove(path):
    try:
        os.remove(path)
        return True
    except OSError:
        return False


def file_stat(path):
    try:
        s = os.stat(path)
        return (s.st_mtime, s.st_size)
    except OSError:
        return None


def in_work_hours(now, hours):
    """now is a datetime; hours {"start": "HH:MM", "end": "HH:MM"}, start inclusive, end exclusive."""
    def minutes(s):
        h, m = s.split(":")
        return int(h) * 60 + int(m)
    t = now.hour * 60 + now.minute
    start, end = minutes(hours["start"]), minutes(hours["end"])
    if start < end:
        return start <= t < end
    return t >= start or t < end


def record_time(raw):
    try:
        s = json.loads(raw)["timestamp"]
        return datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()
    except Exception:
        return None


def turn_kind(d):
    """Kind of turn this record starts, or None if it does not start one. A meta record starts one only
    when it is a hook wake (headless sessions record those as meta)."""
    if d.get("type") != "user" or d.get("isSidechain") or d.get("isCompactSummary"):
        return None
    content = (d.get("message") or {}).get("content")
    if isinstance(content, list):
        blocks = [b for b in content if isinstance(b, dict)]
        if any(b.get("type") == "tool_result" for b in blocks):
            return None
        texts = [b.get("text") for b in blocks if b.get("type") == "text" and isinstance(b.get("text"), str)]
        if not texts:
            return None
        content = "\n".join(texts)
    if not isinstance(content, str):
        return None
    meta = d.get("isMeta")
    if meta and not content.lstrip().startswith(HOOK_FEEDBACK):
        return None
    for tag, kind in TAGS:
        if tag in content:
            return kind
    return None if meta else "real"


def is_savepoint(path, project):
    """True when path is a regular file, not a link, directly in <real project>/cache/sessions, and neither
    cache nor cache/sessions is a link. Anything else is not a savepoint."""
    try:
        sessions = os.path.join(os.path.realpath(project), "cache", "sessions")
        for folder in (os.path.dirname(sessions), sessions):
            if not stat.S_ISDIR(os.lstat(folder).st_mode):
                return False
        if os.path.realpath(os.path.dirname(os.path.abspath(path))) != sessions:
            return False
        return stat.S_ISREG(os.lstat(path).st_mode)
    except (OSError, TypeError, ValueError):
        return False


def savepoint_write(d, project, names=()):
    """The savepoint file this assistant record wrote, or None: the file_path of its last Write of a .md
    savepoint (is_savepoint); failing that, the file among names (.md files directly under the project's
    cache/sessions) that another tool call names in its input, that is a savepoint, and that was modified
    from 2 s before to 600 s after the record, the one modified last."""
    if d.get("type") != "assistant" or d.get("isSidechain") or not project:
        return None
    sessions = os.path.join(os.path.realpath(project), "cache", "sessions")
    found = None
    others = []
    for b in (d.get("message") or {}).get("content") or []:
        if not isinstance(b, dict) or b.get("type") != "tool_use":
            continue
        if b.get("name") != "Write":
            others.append(json.dumps(b.get("input"), ensure_ascii=False))
            continue
        fp = (b.get("input") or {}).get("file_path")
        if isinstance(fp, str) and fp.endswith(".md") and is_savepoint(fp, project):
            found = fp
    if found or not others or not names:
        return found
    try:
        t = datetime.fromisoformat(d["timestamp"].replace("Z", "+00:00")).timestamp()
    except Exception:
        return None
    best = None
    for name in names:
        if not any(name in text for text in others) or not is_savepoint(os.path.join(sessions, name), project):
            continue
        st = file_stat(os.path.join(sessions, name))
        if st and t - 2 <= st[0] <= t + 600 and (best is None or st[0] > best[0]):
            best = (st[0], os.path.join(sessions, name))
    return best[1] if best else None


def analyse(transcript, project, tail_minutes):
    """Savepoint state of a transcript. Reads line by line; only candidate lines are parsed.
    With no project there is no savepoint; the counts and the last activity time still hold."""
    sessions = os.path.join(os.path.realpath(project), "cache", "sessions") if project else None
    try:
        names = [n for n in os.listdir(sessions)
                 if n.endswith(".md") and is_savepoint(os.path.join(sessions, n), project)]
    except (OSError, TypeError):
        names = []
    named = re.compile(b"|".join(re.escape(n.encode()) for n in names)) if names else None
    kinds = []
    sp = None  # (file_path, turn number, raw record that wrote it)
    sp_last = last = None
    try:
        with open(transcript, "rb") as f:
            for raw in f:
                if SIDE.search(raw):
                    continue
                if (USER.search(raw) and not RESULT.search(raw)) or (
                        ASSISTANT.search(raw) and (WRITE.search(raw) or (named and named.search(raw)))):
                    try:
                        d = json.loads(raw)
                    except Exception:
                        d = None
                    if isinstance(d, dict):
                        kind = turn_kind(d)
                        if kind:
                            kinds.append(kind)
                        fp = savepoint_write(d, project, names)
                        if fp:
                            sp = (fp, len(kinds), raw)
                if b'"timestamp"' in raw:
                    if (USER.search(raw) or ASSISTANT.search(raw)) and not SUMMARY.search(raw):
                        last = raw
                        if sp and sp[1] == len(kinds):
                            sp_last = raw
    except OSError:
        pass

    def trailing(kind):
        n = 0
        for k in reversed(kinds):
            if k != kind:
                break
            n += 1
        return n

    attempts = 0
    for k in reversed(kinds):
        if k == "real":
            break
        attempts += k == "savepoint-wake"
    out = {"savepoint": None, "recent": False, "ticks_done": trailing("tick"), "deferrals": trailing("deferred"),
           "savepoint_attempts": attempts, "last_time": record_time(last) if last else None}
    if sp and is_savepoint(sp[0], project):
        out["savepoint"] = sp[0]
        wrote, end = record_time(sp[2]), record_time(sp_last) if sp_last else None
        tail_ok = wrote is not None and end is not None and end - wrote <= tail_minutes * 60
        out["recent"] = tail_ok and all(k in ("tick", "deferred") for k in kinds[sp[1]:])
    return out


def entrypoint(transcript):
    """The entrypoint of the first record in the transcript's first 200 lines that has one, else
    $CLAUDE_CODE_ENTRYPOINT, else None. Any error gives None."""
    try:
        with open(transcript, "rb") as f:
            for i, raw in enumerate(f):
                if i >= 200:
                    break
                if b'"entrypoint"' in raw:
                    try:
                        ep = json.loads(raw).get("entrypoint")
                    except ValueError:
                        continue
                    if isinstance(ep, str):
                        return ep
        return os.environ.get("CLAUDE_CODE_ENTRYPOINT")
    except Exception:
        return None


def command_record(d):
    """True for a user record that a local command such as /compact writes (caveat, command name, output)."""
    content = (d.get("message") or {}).get("content")
    if isinstance(content, list):
        texts = [b.get("text") for b in content if isinstance(b, dict) and b.get("type") == "text"]
        content = texts[0] if texts else None
    return d.get("type") == "user" and isinstance(content, str) and content.lstrip().startswith(COMMAND_PREFIXES)


def new_activity(path, offset, skip_commands=False):
    """(new offset, found): whether the complete lines after offset hold a main-chain user or
    assistant record (not counting command_record ones when skip_commands). The offset moves past
    the last complete line read."""
    try:
        with open(path, "rb") as f:
            f.seek(offset)
            chunk = f.read()
    except OSError:
        return offset, False
    end = chunk.rfind(b"\n") + 1
    for raw in chunk[:end].split(b"\n"):
        if not (USER.search(raw) or ASSISTANT.search(raw)) or SIDE.search(raw):
            continue
        try:
            d = json.loads(raw)
        except Exception:
            continue
        if isinstance(d, dict) and d.get("type") in ("user", "assistant") and not d.get("isSidechain"):
            if skip_commands and command_record(d):
                continue
            return offset + end, True
    return offset + end, False


def lock_path(project):
    return state("idle-lock-" + hashlib.sha1(os.path.realpath(project).encode()).hexdigest()[:16])


def read_lock(project):
    try:
        with open(lock_path(project)) as f:
            d = json.load(f)
        return d.get("session"), float(d.get("time"))
    except Exception:
        return None, None


def lock_holder(project, stale_minutes):
    """Session holding a fresh lock on this project, or None."""
    holder, t = read_lock(project)
    if holder and t is not None and time.time() - t < stale_minutes * 60:
        return holder
    return None


def take_lock(project, session, stale_minutes, force=False):
    """(taken, holder). Takes over a stale, unreadable or own lock; any lock when force."""
    path = lock_path(project)
    holder = None
    for _ in range(2):
        try:
            os.makedirs(STATE, mode=0o700, exist_ok=True)
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            holder = lock_holder(project, stale_minutes)
            if holder and holder != session and not force:
                return False, holder
            remove(path)
            continue
        with os.fdopen(fd, "w") as f:
            json.dump({"session": session, "time": time.time()}, f)
        return True, session
    return False, holder


def release_lock(project, session):
    if read_lock(project)[0] == session:
        return remove(lock_path(project))
    return False


def quiet_path(session):
    return state(f"idle-quiet-{session}")


def held_path(session):
    return state(f"compact-held-{session}")


def waiting_path(session):
    return state(f"compact-waiting-{session}")
