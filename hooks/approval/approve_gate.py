#!/usr/bin/env python3
"""PreToolUse hook (Bash): block an agentcomms approval relay the owner did not type.

A Bash command is gated when, after heredoc bodies are removed, it has an `--approve` token
(or a prefix of it down to `--ap`, which argparse once accepted as an abbreviation; each also
as `<flag>=`) and either a `comms.py` token or an `owner` token. This is a conservative check
of the literal forms, not a shell parser: line continuations are removed and quotes and
backslashes are resolved before the flag is looked for, so a literal flag split by them is
still gated, and a command the shell would read differently may be gated too. The command
string of `sh -c` (also bash, zsh, dash, ksh) and the words after `eval` are checked as well,
to three levels. A flag built from a variable or a command substitution is not followed. A gated command is
allowed only when every keyword is written literally, the call comes from the main session
(no agent_id), and the owner's latest typed message in the transcript reads exactly
`approve <keyword>` (normalised as in approve_capture.py) and is at most 30 minutes old.
Every other command passes untouched.

Exit 2 + one stderr line starting with `[approval-gate]` = block. Exit 0 = allow.
Gated decisions are logged to ~/.claude/hooks/state/approval.log; command and transcript
text never are.
It relies on undocumented transcript fields (`origin.kind`, the `queued_command` attachment). It
skips every line that is not a JSON object, every record that is not a `user` record with text
content or a `queued_command` attachment, and every record whose `origin.kind` is not `human` (a
missing `origin` included); the last record left is the owner's latest typed message. It blocks when
no record is left, when that record's text is not `approve <keyword>`, or when its timestamp is
missing or invalid. It can fail open: if a Claude Code update leaves newer typed messages
unrecognised, an older `approve <keyword>` under 30 minutes old counts as the latest.
Heredoc bodies are found by a scan that does not follow quotes inside `$(( ))`: it counts
parentheses, so a quoted `)` there ends it early, a `<<` after it is read as a heredoc, and the
lines taken as its body are not checked.
"""
import json
import os
import re
import shlex
import sys
from datetime import datetime, timedelta, timezone

TAIL_BYTES = 2 * 1024 * 1024
MAX_AGE_MIN = 30
MAX_FUTURE_MIN = 2

PHRASE_RE = re.compile(r"approve ([a-z]+(?:-[a-z]+)*)")
KEYWORD_RE = re.compile(r"[a-z]+(?:-[a-z]+)*")
ID_RE = re.compile(r"[A-Za-z0-9_-]{1,80}")
EDGE_RE = re.compile(r"^[^A-Za-z0-9]+|[^A-Za-z0-9]+$")
MAX_KEYWORD = 64
ASCII_LOWER = str.maketrans("ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz")
HEREDOC_RE = re.compile(r"<<(-?)[ \t]*((?:[^\s;&|<>()'\"\\]|\\.|'[^'\n]*'|\"[^\"\n]*\")+)")
TS_RE = re.compile(r"(\d{4})-(\d\d)-(\d\d)T(\d\d):(\d\d):(\d\d)(\.\d+)?(Z|[+-]\d\d:?\d\d)")
FLAG_PREFIX = "--ap"
QUOTE_RE = re.compile(r"[\"'\\]")
APPROVE_FLAGS = frozenset("--approve"[:n] for n in range(len(FLAG_PREFIX), len("--approve") + 1))
SHELLS = frozenset(("sh", "bash", "zsh", "dash", "ksh"))
OPERATORS = frozenset((";", "&&", "||", "|", "&"))
MAX_DEPTH = 3

MSG_LITERAL = "Write the approval keyword literally (e.g. --approve push)."
MSG_SUBAGENT = "An approval can be relayed only by the main session, not by a subagent."
MSG_NONE = ("The owner's approval could not be confirmed (no typed message found). "
            "Ask the owner to type: approve %s")
MSG_OTHER = ('The owner\'s latest message is not "approve %s". Only an approval typed by the owner '
             "as its own message can be relayed. Ask the owner to type: approve %s")
MSG_OLD = 'The owner\'s "approve %s" is more than 30 minutes old. Ask the owner to type it again.'
MSG_TIME = ("The owner's approval could not be confirmed (the message has no valid time). "
            "Ask the owner to type: approve %s")
MSG_INTERNAL = "internal error; the approval was not confirmed."


class Blocked(Exception):
    def __init__(self, reason, message):
        Exception.__init__(self, reason)
        self.reason = reason
        self.message = message


def state_dir():
    return os.path.join(os.path.expanduser("~"), ".claude", "hooks", "state")


def log(msg):
    try:
        d = state_dir()
        os.makedirs(d, mode=0o700, exist_ok=True)
        ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        fd = os.open(os.path.join(d, "approval.log"), os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        try:
            os.write(fd, ("%s %s\n" % (ts, msg)).encode("utf-8", "replace"))
        finally:
            os.close(fd)
    except Exception:
        pass


def parse_keyword(prompt):
    """Return the keyword if the prompt is exactly `approve <keyword>` after normalising, else None."""
    if not isinstance(prompt, str):
        return None
    s = EDGE_RE.sub("", prompt.strip().translate(ASCII_LOWER))
    if "\n" in s or "\r" in s:
        return None
    s = re.sub(r"\s+", " ", s)
    m = PHRASE_RE.fullmatch(s)
    if not m or len(m.group(1)) > MAX_KEYWORD:
        return None
    return m.group(1)


def read_tail(path):
    with open(path, "rb") as f:
        f.seek(0, os.SEEK_END)
        size = f.tell()
        start = max(0, size - TAIL_BYTES)
        f.seek(start)
        data = f.read(TAIL_BYTES)
    lines = data.split(b"\n")
    if start > 0 and lines:
        lines = lines[1:]
    return lines


def skip_bodies(cmd, i, pending):
    """(end of the bodies, start of a body whose delimiter line never comes, else None)."""
    n = len(cmd)
    for dash, delim in pending:
        start, found = i, False
        while i < n:
            j = cmd.find("\n", i)
            if j < 0:
                j = n
            line = cmd[i:j]
            i = j + 1
            if (line.lstrip("\t") if dash else line) == delim:
                found = True
                break
        if not found:
            return n, min(start, n)
    return min(i, n), None


def strip_heredocs(cmd):
    """Remove heredoc bodies. `<<` is recognised only outside quotes and outside `$(( ))`. The `$(( ))`
    scan counts parentheses and does not follow quotes, so a quoted `)` inside it ends it early and
    a later `<<` is then read as a heredoc whose body is removed. A body with an unquoted delimiter
    is kept when it contains `$(` or a backtick, since the shell expands
    those, and a body whose delimiter line never comes is kept as well."""
    out = []
    pending = []
    quote = None
    i, n = 0, len(cmd)
    while i < n:
        c = cmd[i]
        if quote == "'":
            out.append(c)
            if c == "'":
                quote = None
            i += 1
            continue
        if cmd.startswith("$((", i):
            depth, j = 0, i + 1
            while j < n:
                if cmd[j] == "(":
                    depth += 1
                elif cmd[j] == ")":
                    depth -= 1
                    if depth == 0:
                        break
                j += 1
            out.append(cmd[i:j + 1])
            i = j + 1
            continue
        if quote == '"':
            if c == "\\" and i + 1 < n:
                out.append(cmd[i:i + 2])
                i += 2
                continue
            out.append(c)
            if c == '"':
                quote = None
            i += 1
            continue
        if c == "\\" and i + 1 < n:
            out.append(cmd[i:i + 2])
            i += 2
            continue
        if c in "'\"":
            quote = c
            out.append(c)
            i += 1
            continue
        if c == "\n" and pending:
            out.append(c)
            end, open_at = skip_bodies(cmd, i + 1, [(d, w) for d, w, _ in pending])
            body = cmd[i + 1:end]
            if any(not q for _, _, q in pending) and ("$(" in body or "`" in body):
                out.append(body)
            elif open_at is not None:
                out.append(cmd[open_at:end])
            pending = []
            i = end
            continue
        if cmd.startswith("<<<", i):
            out.append("<<<")
            i += 3
            continue
        if cmd.startswith("<<", i):
            m = HEREDOC_RE.match(cmd, i)
            if m:
                word = m.group(2)
                quoted = "'" in word or '"' in word or "\\" in word
                delim = re.sub(r"\\(.)", r"\1", word.replace("'", "").replace('"', ""))
                pending.append((m.group(1) == "-", delim, quoted))
                out.append(m.group(0))
                i = m.end()
                continue
        out.append(c)
        i += 1
    return "".join(out)


def tokenize(text):
    try:
        lex = shlex.shlex(text, posix=True, punctuation_chars=True)
        lex.whitespace_split = True
        lex.commenters = ""
        return list(lex)
    except ValueError:
        return text.split()


def code_strings(tokens):
    """The strings the shell runs as code: the argument of `sh -c` (and the other shells) and the
    words after `eval` up to the next operator."""
    found = []
    for i, t in enumerate(tokens):
        if os.path.basename(t) in SHELLS:
            for j in range(i + 1, len(tokens) - 1):
                o = tokens[j]
                if o.startswith("-") and not o.startswith("--") and "c" in o:
                    found.append(tokens[j + 1])
                    break
        elif t == "eval":
            words = []
            for w in tokens[i + 1:]:
                if w in OPERATORS:
                    break
                words.append(w)
            found.append(" ".join(words))
    return found


def expand(tokens, depth=MAX_DEPTH):
    """The tokens followed by the tokens of every string they run as code, to `depth` levels."""
    out = list(tokens)
    if depth > 0:
        for s in code_strings(tokens):
            out.extend(expand(tokenize(strip_heredocs(s)), depth - 1))
    return out


def is_gated(tokens):
    has_flag = any(t.partition("=")[0] in APPROVE_FLAGS for t in tokens)
    has_target = any(os.path.basename(t) == "comms.py" or t == "owner" for t in tokens)
    return has_flag and has_target


def keywords(tokens):
    """The literal keywords of all --approve flags, or None when any cannot be read."""
    found = []
    for i, t in enumerate(tokens):
        flag, eq, value = t.partition("=")
        if flag not in APPROVE_FLAGS:
            continue
        if not eq:
            if i + 1 >= len(tokens):
                return None
            value = tokens[i + 1]
        for part in value.split(","):
            part = part.strip()
            if len(part) > MAX_KEYWORD or not KEYWORD_RE.fullmatch(part):
                return None
            if part not in found:
                found.append(part)
    return found or None


def prompt_event(rec):
    """(origin, text, timestamp, prompt_id) for a prompt record, else None."""
    kind = rec.get("type")
    if kind == "user":
        msg = rec.get("message")
        content = msg.get("content") if isinstance(msg, dict) else None
        if isinstance(content, str):
            text = content
        elif isinstance(content, list):
            items = [it for it in content if isinstance(it, dict) and it.get("type") == "text"]
            if not items:
                return None
            text = "".join(it["text"] for it in items if isinstance(it.get("text"), str))
        else:
            return None
        return rec.get("origin"), text, rec.get("timestamp"), rec.get("promptId")
    if kind == "attachment":
        att = rec.get("attachment")
        if isinstance(att, dict) and att.get("type") == "queued_command":
            ts = att["timestamp"] if "timestamp" in att else rec.get("timestamp")
            return att.get("origin"), att.get("prompt"), ts, rec.get("promptId")
    return None


def latest_human(path):
    if not isinstance(path, str) or not path:
        return None
    try:
        lines = read_tail(path)
    except OSError:
        return None
    last = None
    for raw in lines:
        try:
            rec = json.loads(raw)
        except ValueError:
            continue
        if not isinstance(rec, dict):
            continue
        ev = prompt_event(rec)
        if ev is None:
            continue
        origin = ev[0]
        if isinstance(origin, dict) and origin.get("kind") == "human":
            last = ev
    return last


def parse_ts(value):
    if not isinstance(value, str):
        return None
    m = TS_RE.fullmatch(value.strip())
    if not m:
        return None
    y, mo, d, h, mi, s = (int(x) for x in m.groups()[:6])
    frac = m.group(7)
    micro = int((frac[1:] + "000000")[:6]) if frac else 0
    zone = m.group(8)
    if zone == "Z":
        tz = timezone.utc
    else:
        sign = 1 if zone[0] == "+" else -1
        digits = zone[1:].replace(":", "")
        tz = timezone(sign * timedelta(hours=int(digits[:2]), minutes=int(digits[2:])))
    try:
        return datetime(y, mo, d, h, mi, s, micro, tzinfo=tz)
    except ValueError:
        return None


def check(data, tokens):
    """Return the log context on allow; raise Blocked otherwise."""
    kws = keywords(tokens)
    if kws is None:
        raise Blocked("literal", MSG_LITERAL)
    agent_id = data.get("agent_id")
    if agent_id:
        raise Blocked("subagent", MSG_SUBAGENT)
    ev = latest_human(data.get("transcript_path"))
    if ev is None:
        raise Blocked("no-message", MSG_NONE % kws[0])
    _, text, ts, prompt_id = ev
    typed = parse_keyword(text)
    for kw in kws:
        if typed != kw:
            raise Blocked("mismatch", MSG_OTHER % (kw, kw))
    when = parse_ts(ts)
    now = datetime.now(timezone.utc)
    if when is None or when - now > timedelta(minutes=MAX_FUTURE_MIN):
        raise Blocked("bad-time", MSG_TIME % kws[0])
    if now - when > timedelta(minutes=MAX_AGE_MIN):
        raise Blocked("too-old", MSG_OLD % kws[0])
    if isinstance(prompt_id, str) and ID_RE.fullmatch(prompt_id):
        return " prompt=%s" % prompt_id
    return ""


def main():
    try:
        data = json.loads(sys.stdin.buffer.read().decode("utf-8"))
        if not isinstance(data, dict) or data.get("tool_name") != "Bash":
            return 0
        tool_input = data.get("tool_input")
        cmd = tool_input.get("command") if isinstance(tool_input, dict) else None
        if not isinstance(cmd, str):
            return 0
        cmd = cmd.replace("\\\n", "")
        if FLAG_PREFIX not in QUOTE_RE.sub("", cmd):
            return 0
        tokens = expand(tokenize(strip_heredocs(cmd)))
        if not is_gated(tokens):
            return 0
    except Exception:
        return 0
    sid = data.get("session_id")
    ctx = " session=%s" % (sid if isinstance(sid, str) and ID_RE.fullmatch(sid) else "invalid")
    kw_text = "?"
    try:
        kws = keywords(tokens)
        if kws:
            kw_text = ",".join(kws)
        extra = check(data, tokens)
    except Blocked as e:
        log("gate blocked keyword=%s reason=%s%s" % (kw_text, e.reason, ctx))
        sys.stderr.write("[approval-gate] %s\n" % e.message)
        return 2
    except Exception as e:
        log("gate blocked keyword=%s reason=internal(%s)%s" % (kw_text, type(e).__name__, ctx))
        sys.stderr.write("[approval-gate] %s\n" % MSG_INTERNAL)
        return 2
    log("gate allowed keyword=%s%s%s" % (kw_text, ctx, extra))
    return 0


if __name__ == "__main__":
    sys.exit(main())
