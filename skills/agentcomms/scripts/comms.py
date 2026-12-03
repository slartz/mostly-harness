#!/usr/bin/env python3
"""Helper for the agentcomms folder protocol (see ../SKILL.md). Stdlib only, Python 3.9.

Subcommands: init, post, final, accept, disagree, owner, close, wait, status, log, grant, approved, done.
Run with --help for usage. Exit codes: 0 success, 1 `approved` found no valid approval,
2 usage or validation error, 3 wait deadline.

Only `owner --approve` creates an approval; no message body is ever read for keywords. Only
`commit` and `push` can be relayed: any other keyword is refused at init and ignored in a brief. An approval
is effective for one agent only when the owner also granted that keyword to it directly (GRANT-<agent>),
and each approval is spent once per agent and keyword (USED-<agent>).

A BRIEF.md without a `peer:` field is a legacy session: any agent names, no summary
required. The agreement rule (see compute_status) applies to every session.
"""
import argparse
import datetime
import fcntl
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import time

AGENT_RE = re.compile(r"^[a-z0-9-]+$")
MODE_RE = re.compile(r"^[a-z-]+$")
MSG_RE = re.compile(r"^(\d{3,})-([a-z0-9-]+)\.md$")
STATUSES = ("propose", "counter", "accept", "final", "stop")
KEYWORD_RE = re.compile(r"^[a-z]+(-[a-z]+)*$")
RELAYABLE = ("commit", "push")
MAX_BODY_LINES = 60
MAX_SUMMARY = 120
MAX_TARGET = 200
MAX_RESULT = 200
MAX_TOKEN_BYTES = 4096
LOCK_NAME = ".lock"
LONG_TIMEOUT_MODES = ("review", "adversarial-analysis", "diagnosis", "shared-work", "commission")
LONG_TIMEOUT_MIN = 120
DEFAULT_LINGER_MIN = 120
BLIND_MODES = ("diagnosis",)
ROLES = ("requester", "producer")

_umask = os.umask(0)
os.umask(_umask)
FILE_MODE = 0o666 & ~_umask


class CommsError(Exception):
    pass


class Message:
    def __init__(self, num, agent, path):
        self.num = num
        self.agent = agent
        self.path = path
        self._meta = None

    @property
    def meta(self):
        if self._meta is None:
            with open(self.path, encoding="utf-8") as f:
                self._meta = parse_front_matter(f.read())[0]
        return self._meta

    @property
    def status(self):
        return self.meta.get("status", "")

    @property
    def approvals(self):
        return [k.strip() for k in self.meta.get("approve", "").split(",") if k.strip()]

    @property
    def plain_owner(self):
        """An owner message without approvals: it reopens the session and starts a new phase."""
        return self.status == "owner" and not self.approvals

    @property
    def reopens(self):
        return self.status in ("propose", "counter") or self.plain_owner

    @property
    def open_count(self):
        try:
            return int(self.meta.get("open", ""))
        except ValueError:
            return None


def check_agent(name, what="agent"):
    if not name or not AGENT_RE.match(name):
        raise CommsError("invalid %s name %r: use lowercase letters, digits and hyphens" % (what, name))
    return name


def parse_front_matter(text):
    lines = text.split("\n")
    if not lines or lines[0].strip() != "---":
        return {}, text
    meta = {}
    for i in range(1, len(lines)):
        if lines[i].strip() == "---":
            return meta, "\n".join(lines[i + 1:])
        key, sep, value = lines[i].partition(":")
        if sep:
            meta[key.strip()] = value.strip()
    return {}, text


def front_matter(pairs, body):
    head = "".join("%s: %s\n" % (k, v) for k, v in pairs)
    if body and not body.endswith("\n"):
        body += "\n"
    return "---\n" + head + "---\n" + body


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _temp_with(dirpath, data):
    fd, tmp = tempfile.mkstemp(dir=dirpath, prefix=".tmp-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, FILE_MODE)
    except BaseException:
        os.unlink(tmp)
        raise
    return tmp


def write_replace(path, data):
    """Atomically create or replace path (temp file in the same directory, then rename)."""
    tmp = _temp_with(os.path.dirname(path), data)
    try:
        os.replace(tmp, path)
    except BaseException:
        os.unlink(tmp)
        raise


def write_new(path, data):
    """Atomically create path; raises FileExistsError and leaves it untouched if it exists."""
    tmp = _temp_with(os.path.dirname(path), data)
    try:
        os.link(tmp, path)
    finally:
        os.unlink(tmp)


class _SessionLock:
    """Exclusive lock on SESSION/.lock, serialising read-check-write sequences."""

    def __init__(self, session):
        self.path = os.path.join(session, LOCK_NAME)
        self.fd = None

    def __enter__(self):
        self.fd = os.open(self.path, os.O_RDWR | os.O_CREAT, FILE_MODE)
        fcntl.flock(self.fd, fcntl.LOCK_EX)
        return self

    def __exit__(self, *exc):
        fcntl.flock(self.fd, fcntl.LOCK_UN)
        os.close(self.fd)


def parse_keywords(value, what="keyword"):
    """Comma-separated keywords, validated, duplicates removed, order kept."""
    if isinstance(value, (list, tuple)):
        value = ",".join(value)
    items = []
    for part in (value or "").split(","):
        k = part.strip()
        if not k:
            continue
        if not KEYWORD_RE.match(k):
            raise CommsError("invalid %s %r: use lowercase words joined by hyphens" % (what, k))
        if k not in items:
            items.append(k)
    return items


def check_session(session):
    if not session or not os.path.isdir(session):
        raise CommsError("session %r is not a directory" % session)
    session = os.path.realpath(session)
    if not os.path.isfile(os.path.join(session, "BRIEF.md")):
        raise CommsError("session %s has no BRIEF.md" % session)
    return session


def read_brief(session):
    with open(os.path.join(session, "BRIEF.md"), encoding="utf-8") as f:
        meta, _ = parse_front_matter(f.read())
    brief = {"initiator": meta.get("initiator", ""), "mode": meta.get("mode", ""),
             "peer": meta.get("peer") or None, "requester": meta.get("requester") or None,
             "producer": meta.get("producer") or None,
             "relayable": [k for k in parse_keywords(meta.get("relayable", ""), "BRIEF.md: relayable keyword")
                           if k in RELAYABLE]}
    for key, default in (("checkpoint", 6), ("cap", 10), ("timeout_min", 30), ("linger_min", DEFAULT_LINGER_MIN)):
        raw = meta.get(key, str(default))
        try:
            brief[key] = int(raw)
        except ValueError:
            raise CommsError("BRIEF.md: %s is not a number: %r" % (key, raw))
    blind = meta.get("blind", "false").lower()
    if blind not in ("true", "false"):
        raise CommsError("BRIEF.md: blind must be true or false, not %r" % blind)
    brief["blind"] = blind == "true"
    return brief


def registered(brief):
    """The two agents of a session with a peer, or None for a legacy session."""
    if brief["peer"]:
        return (brief["initiator"], brief["peer"])
    return None


def list_messages(session):
    msgs = []
    for name in os.listdir(session):
        m = MSG_RE.match(name)
        if m:
            msgs.append(Message(int(m.group(1)), m.group(2), os.path.join(session, name)))
    msgs.sort(key=lambda m: m.num)
    return msgs


def slugify(topic):
    slug = re.sub(r"[^a-z0-9]+", "-", topic.lower()).strip("-")
    return slug[:40].strip("-")


# ---------------------------------------------------------------- status and verdict

def current_phase(msgs):
    """(phase number, the phase's round messages). A phase starts after each plain owner message;
    owner messages, approvals included, belong to no round."""
    owners = [i for i, m in enumerate(msgs) if m.plain_owner]
    rest = msgs[owners[-1] + 1:] if owners else msgs
    return len(owners) + 1, [m for m in rest if m.status != "owner"]


def _cap_reached(brief, msgs):
    return len(current_phase(msgs)[1]) // 2 >= brief["cap"]


def compute_status(session):
    brief = read_brief(session)
    msgs = list_messages(session)
    phase, phase_msgs = current_phase(msgs)
    n = len(phase_msgs)
    current_round = (n + 1) // 2
    open_by_round = {}
    for k, m in enumerate(phase_msgs, 1):
        open_by_round[(k + 1) // 2] = m.open_count

    final_path = os.path.join(session, "FINAL.md")
    final_sha = sha256_file(final_path) if os.path.isfile(final_path) else None
    accepts = {}
    for name in sorted(os.listdir(session)):
        if name.startswith("ACCEPT-") and AGENT_RE.match(name[len("ACCEPT-"):]):
            with open(os.path.join(session, name), encoding="utf-8") as f:
                sha = f.read().strip()
            accepts[name[len("ACCEPT-"):]] = {"sha256": sha, "matches": final_sha is not None and sha == final_sha}

    posters = sorted({m.agent for m in msgs})
    agents = registered(brief)
    required = list(agents) if agents else posters
    reopened_at = max([m.num for m in msgs if m.reopens] or [0])
    approvals = [{"number": m.num, "agent": m.agent, "keywords": m.approvals, "final": m.meta.get("final", ""),
                  "target": m.meta.get("target") or None, "token": m.meta.get("token") or None,
                  "state": "valid" if final_sha and m.meta.get("final") == final_sha else "stale"}
                 for m in msgs if m.status == "owner" and m.approvals]
    concluded_at = {}
    for m in msgs:
        if m.status in ("final", "accept"):
            concluded_at[m.agent] = m.num
    closed = any(m.status == "closed" for m in msgs)
    last_complete = n // 2

    def op(r):
        return open_by_round.get(r)

    verdict = "continue"
    if closed:
        verdict = "closed"
    elif len(posters) >= 2 and final_sha and all(
            accepts.get(a, {}).get("matches") and concluded_at.get(a, 0) > reopened_at for a in required):
        verdict = "agreed"
    elif _cap_reached(brief, msgs):
        verdict = "cap"
    elif last_complete >= 3 and None not in (op(last_complete), op(last_complete - 1), op(last_complete - 2)) \
            and op(last_complete) >= op(last_complete - 1) >= op(last_complete - 2):
        verdict = "stall"
    elif last_complete >= brief["checkpoint"] and last_complete >= 3 \
            and None not in (op(last_complete), op(last_complete - 2)) \
            and op(last_complete) >= op(last_complete - 2):
        verdict = "checkpoint-stop"

    return {
        "messages": len(msgs),
        "phase": phase,
        "round": current_round,
        "open_per_round": {str(r): open_by_round[r] for r in sorted(open_by_round)},
        "final": {"exists": final_sha is not None, "sha256": final_sha},
        "accepts": accepts,
        "approvals": approvals,
        "agents": list(agents) if agents else None,
        "posters": posters,
        "closed": closed,
        "waiting_for_owner": verdict == "agreed" or (verdict != "closed" and bool(msgs) and msgs[-1].status == "stop"),
        "verdict": verdict,
    }


# ---------------------------------------------------------------- commands

def init_session(project, topic, agent, mode, body, peer=None, timeout_min=None, checkpoint=6, cap=10,
                 blind=None, role=None, linger_min=DEFAULT_LINGER_MIN, relayable=None, warn=None):
    check_agent(agent)
    relayable = parse_keywords(relayable, "relayable keyword")
    other = [k for k in relayable if k not in RELAYABLE]
    if other:
        raise CommsError("only %s can be relayed, not %s" % (" and ".join(RELAYABLE), ", ".join(other)))
    if peer is None:
        raise CommsError("--peer is required")
    check_agent(peer, "peer")
    if peer == agent:
        raise CommsError("--peer must differ from --agent")
    if not MODE_RE.match(mode or ""):
        raise CommsError("invalid mode %r: use lowercase letters and hyphens" % mode)
    if role is not None and mode != "commission":
        raise CommsError("--role is only valid with --mode commission")
    if role is not None and role not in ROLES:
        raise CommsError("--role must be requester or producer")
    if timeout_min is None:
        timeout_min = LONG_TIMEOUT_MIN if mode in LONG_TIMEOUT_MODES else 30
    if blind is None:
        blind = mode in BLIND_MODES
    for name, value in (("timeout-min", timeout_min), ("checkpoint", checkpoint), ("cap", cap),
                        ("linger-min", linger_min)):
        if value < 1:
            raise CommsError("--%s must be at least 1" % name)
    if not os.path.isdir(project):
        raise CommsError("project %r is not a directory" % project)
    slug = slugify(topic or "")
    if not slug:
        raise CommsError("topic %r gives an empty slug" % topic)
    project = os.path.realpath(project)
    parent = os.path.join(project, "cache", "agentcomms")
    os.makedirs(parent, exist_ok=True)
    base = "%s-%s" % (datetime.date.today().isoformat(), slug)
    suffix = 1
    while True:
        path = os.path.join(parent, base if suffix == 1 else "%s-%d" % (base, suffix))
        try:
            os.mkdir(path)
            break
        except FileExistsError:
            suffix += 1
    created = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    pairs = [("mode", mode), ("initiator", agent), ("peer", peer)]
    if mode == "commission":
        requester, producer = (peer, agent) if role == "producer" else (agent, peer)
        pairs += [("requester", requester), ("producer", producer)]
    pairs += [("created", created), ("checkpoint", checkpoint), ("cap", cap), ("timeout_min", timeout_min),
              ("linger_min", linger_min), ("blind", "true" if blind else "false")]
    if relayable:
        pairs.append(("relayable", ", ".join(relayable)))
    write_replace(os.path.join(path, "BRIEF.md"), front_matter(pairs, body))
    _git_warning(project, path, warn or (lambda line: print(line, file=sys.stderr)))
    return path


def _git_warning(project, path, warn):
    try:
        r = subprocess.run(["git", "-C", project, "rev-parse", "--is-inside-work-tree"],
                           capture_output=True, text=True)
        if r.returncode != 0 or r.stdout.strip() != "true":
            return
        r = subprocess.run(["git", "-C", project, "check-ignore", "-q", path], capture_output=True)
    except OSError:
        return
    if r.returncode == 1:
        warn("comms: warning: %s is not git-ignored (add cache/* to .gitignore)" % path)


def _prepare(session, agent, summary):
    """Validate a writing command before anything is written. Returns (session, brief, summary)."""
    session = check_session(session)
    check_agent(agent)
    brief = read_brief(session)
    agents = registered(brief)
    if agents and agent not in agents:
        raise CommsError("agent %s is not registered in this session (%s)" % (agent, ", ".join(agents)))
    if summary is None or not summary.strip():
        if agents:
            raise CommsError("--summary is required in this session")
        summary = None
    else:
        if "\n" in summary or "\r" in summary:
            raise CommsError("--summary must be one line")
        if len(summary) > MAX_SUMMARY:
            raise CommsError("--summary has %d characters; the limit is %d" % (len(summary), MAX_SUMMARY))
    return session, brief, summary


def _check_turn(brief, msgs, agent):
    # Without blind, only the initiator may open; with blind, either side may post its first
    # message before the other has posted. Either side may post right after an owner message.
    # Otherwise the sides alternate.
    if not msgs:
        if not brief["blind"] and agent != brief["initiator"]:
            raise CommsError("the initiator (%s) posts the first message" % brief["initiator"])
        return
    if msgs[-1].status == "owner":
        return
    if msgs[-1].agent == agent:
        raise CommsError("not your turn: the latest message (%s) is yours" % os.path.basename(msgs[-1].path))


def _precheck(session, brief, agent, status, check_turn):
    """Checks made under the session lock, before any file is written."""
    msgs = list_messages(session)
    if any(m.status == "closed" for m in msgs):
        raise CommsError("session is closed")
    if status == "final" and brief["peer"] and brief["mode"] == "commission" and agent == brief["producer"]:
        raise CommsError("in commission mode the producer (%s) may not post final" % agent)
    if check_turn:
        _check_turn(brief, msgs, agent)
    if status in ("propose", "counter") and _cap_reached(brief, msgs):
        raise CommsError("round cap reached: only final, accept, stop, owner or close may be posted")
    return msgs


def _post_locked(session, brief, agent, status, open_count, body, summary, check_turn=True, extra=()):
    """Post one message; the caller holds the session lock."""
    msgs = _precheck(session, brief, agent, status, check_turn)
    num = msgs[-1].num + 1 if msgs else 1
    path = os.path.join(session, "%03d-%s.md" % (num, agent))
    # An owner message belongs to no round (round 0); after a plain one, rounds restart at 1.
    round_no = 0 if status == "owner" else (len(current_phase(msgs)[1]) + 2) // 2
    pairs = [("from", agent), ("round", round_no), ("status", status), ("open", open_count)]
    if summary is not None:
        pairs.append(("summary", summary))
    pairs.extend(extra)
    try:
        write_new(path, front_matter(pairs, body))
    except FileExistsError:
        raise CommsError("message number %03d was taken by another writer; retry" % num)
    return path


def _check_body(body):
    if len(body.splitlines()) > MAX_BODY_LINES:
        raise CommsError("message body has %d lines; the limit is %d" % (len(body.splitlines()), MAX_BODY_LINES))


def _check_open(open_count):
    if open_count < 0:
        raise CommsError("--open must be 0 or more")


def post(session, agent, status, open_count, body, summary=None):
    session, brief, summary = _prepare(session, agent, summary)
    if status not in STATUSES:
        raise CommsError("invalid status %r" % status)
    _check_open(open_count)
    _check_body(body)
    with _SessionLock(session):
        return _post_locked(session, brief, agent, status, open_count, body, summary)


def final(session, agent, text, summary=None):
    session, brief, summary = _prepare(session, agent, summary)
    if not text.strip():
        raise CommsError("FINAL.md text on stdin is empty")
    with _SessionLock(session):
        _precheck(session, brief, agent, "final", True)
        final_path = os.path.join(session, "FINAL.md")
        write_replace(final_path, text)
        sha = sha256_file(final_path)
        # Writing FINAL.md is the author's acceptance of it.
        write_replace(os.path.join(session, "ACCEPT-%s" % agent), sha + "\n")
        return _post_locked(session, brief, agent, "final", 0,
                            "Proposed conclusion: FINAL.md sha256 %s\n" % sha, summary)


def accept(session, agent, summary=None):
    session, brief, summary = _prepare(session, agent, summary)
    with _SessionLock(session):
        _precheck(session, brief, agent, "accept", True)
        final_path = os.path.join(session, "FINAL.md")
        if not os.path.isfile(final_path):
            raise CommsError("there is no FINAL.md to accept")
        sha = sha256_file(final_path)
        write_replace(os.path.join(session, "ACCEPT-%s" % agent), sha + "\n")
        return _post_locked(session, brief, agent, "accept", 0, "Accepted FINAL.md sha256 %s\n" % sha, summary)


def disagree(session, agent, text, open_count, summary=None):
    session, brief, summary = _prepare(session, agent, summary)
    _check_open(open_count)
    if not text.strip():
        raise CommsError("disagreement text on stdin is empty")
    with _SessionLock(session):
        _precheck(session, brief, agent, "stop", False)
        name = "DISAGREEMENT-%s.md" % agent
        path = os.path.join(session, name)
        write_replace(path, text)
        return _post_locked(session, brief, agent, "stop", open_count,
                            "Stopping: see %s sha256 %s\n" % (name, sha256_file(path)), summary, check_turn=False)


def _one_line(value, flag, limit):
    if value is None or "\n" in value or "\r" in value:
        raise CommsError("%s is required and must be one line" % flag)
    value = value.strip()
    if not value or len(value) > limit:
        raise CommsError("%s must have 1 to %d characters" % (flag, limit))
    return value


def _check_keyword(keyword):
    if not KEYWORD_RE.match(keyword or ""):
        raise CommsError("invalid approval keyword %r: use lowercase words joined by hyphens" % keyword)
    return keyword


def _check_registered(brief, agent):
    agents = registered(brief)
    if not agents or agent not in agents:
        raise CommsError("agent %s is not registered in this session" % agent)


def _read_token(path):
    """The text of a token file: at most MAX_TOKEN_BYTES, a JSON object."""
    if not os.path.isfile(path):
        raise CommsError("--token-file %r is not a file" % path)
    try:
        with open(path, "rb") as f:
            data = f.read(MAX_TOKEN_BYTES + 1)
    except OSError as e:
        raise CommsError("--token-file cannot be read: %s" % e)
    if len(data) > MAX_TOKEN_BYTES:
        raise CommsError("--token-file is larger than %d bytes" % MAX_TOKEN_BYTES)
    try:
        text = data.decode("utf-8")
        obj = json.loads(text)
    except ValueError:
        raise CommsError("--token-file is not valid JSON")
    if not isinstance(obj, dict):
        raise CommsError("--token-file must hold a JSON object")
    return text


def owner(session, agent, text, open_count, summary=None, approve=None, target=None, token_file=None):
    """Post the owner's decision. With approve, it records relayable named approvals bound to
    the current FINAL.md of an agreed session, with the target they are for and an optional token;
    such a message neither reopens the session nor starts a phase."""
    session, brief, summary = _prepare(session, agent, summary)
    _check_open(open_count)
    approve = parse_keywords(approve or [], "approval keyword")
    for k in approve:
        if not brief["peer"] or k not in brief["relayable"]:
            raise CommsError("approval '%s' is not relayable in this session" % k)
    token = None
    if approve:
        target = _one_line(target, "--target", MAX_TARGET)
        if token_file is not None:
            token = _read_token(token_file)
    elif target is not None or token_file is not None:
        raise CommsError("--target and --token-file are only valid with --approve")
    if not text.strip():
        raise CommsError("owner decision text on stdin is empty")
    _check_body(text)
    with _SessionLock(session):
        extra = []
        token_path = None
        if approve:
            msgs = _precheck(session, brief, agent, "owner", False)
            st = compute_status(session)
            if st["verdict"] != "agreed":
                raise CommsError("--approve needs an agreed session (verdict is %s): an approval is bound to "
                                 "an agreed FINAL.md" % st["verdict"])
            extra = [("approve", ", ".join(approve)), ("final", st["final"]["sha256"]), ("target", target)]
            if token is not None:
                name = "TOKEN-%03d.json" % (msgs[-1].num + 1 if msgs else 1)
                try:
                    write_new(os.path.join(session, name), token)
                except FileExistsError:
                    raise CommsError("%s already exists" % name)
                token_path = os.path.join(session, name)
                extra.append(("token", name))
        try:
            return _post_locked(session, brief, agent, "owner", open_count, text, summary, check_turn=False,
                                extra=extra)
        except BaseException:
            if token_path:
                os.unlink(token_path)
            raise


def read_grant(session, agent):
    path = os.path.join(session, "GRANT-%s" % agent)
    if not os.path.isfile(path):
        return []
    with open(path, encoding="utf-8") as f:
        return parse_keywords(f.read().strip(), "GRANT-%s keyword" % agent)


def read_used(session, agent):
    path = os.path.join(session, "USED-%s" % agent)
    if not os.path.isfile(path):
        return []
    used = []
    with open(path, encoding="utf-8") as f:
        for i, line in enumerate(f.read().splitlines(), 1):
            parts = line.split(" ", 3)
            if len(parts) != 4 or not parts[0].isdigit() or not KEYWORD_RE.match(parts[1]):
                raise CommsError("USED-%s line %d is malformed" % (agent, i))
            used.append({"number": int(parts[0]), "keyword": parts[1], "time": parts[2], "result": parts[3]})
    return used


def grant(session, agent, keywords):
    """Record the approvals the owner granted to this agent directly (replaces an earlier grant)."""
    session = check_session(session)
    check_agent(agent)
    keywords = parse_keywords(keywords, "grant keyword")
    if not keywords:
        raise CommsError("--keywords needs at least one keyword")
    brief = read_brief(session)
    if not brief["relayable"]:
        raise CommsError("this session has no relayable list: nothing can be granted")
    _check_registered(brief, agent)
    with _SessionLock(session):
        path = os.path.join(session, "GRANT-%s" % agent)
        write_replace(path, ", ".join(keywords) + "\n")
    return path


def approved(session, keyword, agent):
    """{"approved": True, "number", "target", "token"} for the newest approval of keyword, posted by
    the other side and naming a target, that agent may act on; or {"approved": False, "reason"}."""
    session = check_session(session)
    check_agent(agent)
    _check_keyword(keyword)
    brief = read_brief(session)
    agents = registered(brief)
    if agents and agent not in agents:
        raise CommsError("agent %s is not registered in this session (%s)" % (agent, ", ".join(agents)))
    st = compute_status(session)

    def no(reason):
        return {"approved": False, "reason": reason}

    candidates = [a for a in st["approvals"] if keyword in a["keywords"]]
    if not candidates:
        return no("no approval")
    # An approval is relayed: a side acts only on one the other side posted.
    relayed = [a for a in candidates if a["agent"] != agent]
    if not relayed:
        return no("own approval")
    fresh = [a for a in relayed if a["state"] == "valid"]
    if not fresh:
        return no("stale")
    if st["verdict"] != "agreed":
        return no("not agreed")
    if keyword not in brief["relayable"]:
        return no("not relayable")
    if keyword not in read_grant(session, agent):
        return no("not granted")
    # Recording one approval as used spends it and every older approval of the same keyword.
    last_used = max([u["number"] for u in read_used(session, agent) if u["keyword"] == keyword] or [0])
    unused = [a for a in fresh if a["number"] > last_used]
    if not unused:
        return no("used")
    a = unused[-1]
    if not a["target"]:
        return no("no target")
    return {"approved": True, "number": a["number"], "target": a["target"], "token": a["token"] or "none"}


def done(session, agent, number, keyword, result):
    """Record that agent carried out keyword under the approval in message number."""
    session = check_session(session)
    check_agent(agent)
    _check_keyword(keyword)
    if number < 1:
        raise CommsError("--approval must be a message number of 1 or more")
    result = _one_line(result, "--result", MAX_RESULT)
    brief = read_brief(session)
    _check_registered(brief, agent)
    with _SessionLock(session):
        m = next((m for m in list_messages(session) if m.num == number), None)
        if m is None or m.status != "owner" or keyword not in m.approvals:
            raise CommsError("message %03d is not an owner message approving %s" % (number, keyword))
        if any(u["number"] == number and u["keyword"] == keyword for u in read_used(session, agent)):
            raise CommsError("approval %03d for %s is already recorded as used by %s" % (number, keyword, agent))
        path = os.path.join(session, "USED-%s" % agent)
        old = ""
        if os.path.isfile(path):
            with open(path, encoding="utf-8") as f:
                old = f.read()
        if old and not old.endswith("\n"):
            old += "\n"
        when = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        write_replace(path, old + "%d %s %s %s\n" % (number, keyword, when, result))
    return path


def close(session, agent, summary=None):
    session, brief, summary = _prepare(session, agent, summary)
    with _SessionLock(session):
        msgs = list_messages(session)
        last_open = msgs[-1].open_count if msgs and msgs[-1].open_count is not None else 0
        return _post_locked(session, brief, agent, "closed", last_open, "Session closed by %s.\n" % agent,
                            summary, check_turn=False)


def check_attention(session, agent, after=None):
    """What needs this agent's attention now: 'closed', 'agreed' (bare wait only),
    'message: <path>', or None."""
    st = compute_status(session)
    if st["closed"]:
        return "closed"
    msgs = list_messages(session)
    if after is None:
        if st["verdict"] == "agreed":
            return "agreed"
        if msgs and msgs[-1].agent != agent:
            return "message: %s" % msgs[-1].path
        return None
    for m in msgs:
        if m.num > after and m.agent != agent:
            return "message: %s" % m.path
    return None


def wait_plan(session, after=None):
    """(deadline in seconds, word printed on the deadline) for a wait started now."""
    brief = read_brief(session)
    if after is not None and compute_status(session)["waiting_for_owner"]:
        return brief["linger_min"] * 60, "idle"
    return brief["timeout_min"] * 60, "timeout"


def wait(session, agent, timeout=None, after=None, interval=2.0):
    """Returns (line, exit code): the found line and 0, or 'timeout'/'idle' and 3."""
    session = check_session(session)
    check_agent(agent)
    if after is not None and after < 0:
        raise CommsError("--after must be 0 or more")
    if timeout is not None and timeout < 0:
        raise CommsError("--timeout must be 0 or more")
    default, word = wait_plan(session, after)
    deadline = time.monotonic() + (default if timeout is None else timeout)
    while True:
        found = check_attention(session, agent, after)
        if found:
            return found, 0
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return word, 3
        time.sleep(min(interval, remaining))


def status(session):
    """compute_status plus each side's grant (and its effective part) and used approvals."""
    session = check_session(session)
    st = compute_status(session)
    brief = read_brief(session)
    names = list(registered(brief) or [])
    for name in sorted(os.listdir(session)):
        for prefix in ("GRANT-", "USED-"):
            a = name[len(prefix):]
            if name.startswith(prefix) and AGENT_RE.match(a) and a not in names:
                names.append(a)
    st["grants"] = {}
    for a in names:
        keywords = read_grant(session, a)
        st["grants"][a] = {"keywords": keywords, "effective": [k for k in keywords if k in brief["relayable"]]}
    st["used"] = {a: read_used(session, a) for a in names}
    return st


def log_lines(session):
    session = check_session(session)
    lines = []
    for m in list_messages(session):
        open_count = m.meta.get("open", "-")
        line = ("%03d %s %s %s %s" % (m.num, m.agent, m.status or "-", open_count,
                                      m.meta.get("summary", ""))).rstrip()
        if m.status == "owner" and m.approvals:
            line += " [approve: %s]" % ", ".join(m.approvals)
        lines.append(line)
    return lines


def format_status(st):
    lines = ["messages: %d" % st["messages"], "phase: %d" % st["phase"], "round: %d" % st["round"]]
    lines.append("open per round: " + (" ".join("%s=%s" % kv for kv in st["open_per_round"].items()) or "none"))
    lines.append("final: " + ("yes sha256 %s" % st["final"]["sha256"] if st["final"]["exists"] else "no"))
    if st["accepts"]:
        lines.append("accepted: " + ", ".join(
            "%s (%s)" % (a, "matches" if v["matches"] else "does not match FINAL.md")
            for a, v in st["accepts"].items()))
    else:
        lines.append("accepted: none")
    if st["approvals"]:
        lines.append("approvals: " + "; ".join(
            "%03d %s [%s] %s" % (a["number"], a["agent"], ", ".join(a["keywords"]), a["state"])
            for a in st["approvals"]))
    else:
        lines.append("approvals: none")
    if "grants" in st:
        lines.append("grants: " + ("; ".join(
            "%s [%s] effective [%s]" % (a, ", ".join(g["keywords"]), ", ".join(g["effective"]))
            if g["keywords"] else "%s none" % a for a, g in st["grants"].items()) or "none"))
        lines.append("used: " + ("; ".join(
            "%s %s" % (a, ", ".join("%03d %s (%s)" % (u["number"], u["keyword"], u["result"]) for u in used)
                       if used else "none") for a, used in st["used"].items()) or "none"))
    lines.append("verdict: %s" % st["verdict"])
    return "\n".join(lines)


# ---------------------------------------------------------------- CLI

class _Parser(argparse.ArgumentParser):
    def __init__(self, *args, **kwargs):
        kwargs["allow_abbrev"] = False
        argparse.ArgumentParser.__init__(self, *args, **kwargs)

    def error(self, message):
        print("comms: error: %s" % message, file=sys.stderr)
        sys.exit(2)


def build_parser():
    p = _Parser(prog="comms.py", description="agentcomms session helper")
    sub = p.add_subparsers(dest="cmd", parser_class=_Parser)
    sub.required = True

    s = sub.add_parser("init", help="create a session folder and BRIEF.md (body on stdin)")
    s.add_argument("--project", required=True)
    s.add_argument("--topic", required=True)
    s.add_argument("--agent", required=True)
    s.add_argument("--peer", required=True)
    s.add_argument("--mode", required=True)
    s.add_argument("--role", choices=ROLES, default=None, help="commission mode only (default requester)")
    s.add_argument("--timeout-min", type=int, default=None,
                   help="default 120 for review, adversarial-analysis, diagnosis, shared-work, commission; else 30")
    s.add_argument("--linger-min", type=int, default=DEFAULT_LINGER_MIN)
    s.add_argument("--checkpoint", type=int, default=6)
    s.add_argument("--cap", type=int, default=10)
    g = s.add_mutually_exclusive_group()
    g.add_argument("--blind", dest="blind", action="store_true", default=None,
                   help="either side may open (default for mode diagnosis)")
    g.add_argument("--no-blind", dest="blind", action="store_false")
    s.add_argument("--relayable", default=None,
                   help="approvals the owner may relay through `owner --approve`: commit, push or both, "
                        "comma-separated")

    def writer(name, helptext, with_open=False, status=False):
        s = sub.add_parser(name, help=helptext)
        s.add_argument("session")
        s.add_argument("--agent", required=True)
        if status:
            s.add_argument("--status", required=True, choices=STATUSES)
        if with_open:
            s.add_argument("--open", required=True, type=int)
        s.add_argument("--summary", default=None, help="one line, at most %d characters" % MAX_SUMMARY)
        return s

    writer("post", "post a message (body on stdin)", with_open=True, status=True)
    writer("final", "write FINAL.md from stdin, accept it, and post status final")
    writer("accept", "accept the current FINAL.md")
    writer("disagree", "write DISAGREEMENT-<agent>.md from stdin and post status stop", with_open=True)
    s = writer("owner", "post the owner's decision (body on stdin), status owner", with_open=True)
    s.add_argument("--approve", action="append", default=None, metavar="KEYWORD",
                   help="relay a named approval of the current, agreed FINAL.md (repeatable)")
    s.add_argument("--target", default=None,
                   help="with --approve (required): the revision or result approved, one line, at most %d "
                        "characters" % MAX_TARGET)
    s.add_argument("--token-file", default=None,
                   help="with --approve: a JSON object of at most %d bytes, copied as TOKEN-<NNN>.json"
                        % MAX_TOKEN_BYTES)
    writer("close", "close the session, status closed")

    s = sub.add_parser("grant", help="record the approvals the owner granted to this agent directly")
    s.add_argument("session")
    s.add_argument("--agent", required=True)
    s.add_argument("--keywords", required=True, help="comma-separated; replaces an earlier grant")

    s = sub.add_parser("done", help="record that the agent carried out KEYWORD under approval N")
    s.add_argument("session")
    s.add_argument("--agent", required=True)
    s.add_argument("--approval", required=True, type=int, metavar="N")
    s.add_argument("--keyword", required=True)
    s.add_argument("--result", required=True, help="one line, at most %d characters" % MAX_RESULT)

    s = sub.add_parser("wait", help="block until something needs this agent's attention")
    s.add_argument("session")
    s.add_argument("--agent", required=True)
    s.add_argument("--after", type=int, default=None, help="cursor: wait for a peer message numbered above N")
    s.add_argument("--timeout", type=float, default=None)

    s = sub.add_parser("status", help="summarise the session and its verdict")
    s.add_argument("session")
    s.add_argument("--json", action="store_true")

    s = sub.add_parser("log", help="one line per message: number, agent, status, open, summary")
    s.add_argument("session")

    s = sub.add_parser("approved", help="exit 0 if the agent may act on an approval of KEYWORD, else exit 1")
    s.add_argument("session")
    s.add_argument("keyword")
    s.add_argument("--agent", required=True)
    return p


def main(argv=None):
    args = build_parser().parse_args(argv)
    try:
        if args.cmd == "init":
            print(init_session(args.project, args.topic, args.agent, args.mode, sys.stdin.read(), peer=args.peer,
                               timeout_min=args.timeout_min, checkpoint=args.checkpoint, cap=args.cap,
                               blind=args.blind, role=args.role, linger_min=args.linger_min,
                               relayable=args.relayable))
            return 0
        if args.cmd == "approved":
            r = approved(args.session, args.keyword, args.agent)
            if not r["approved"]:
                print("not approved: %s" % r["reason"])
                return 1
            print("approved: %d target: %s token: %s" % (r["number"], r["target"], r["token"]))
            return 0
        if args.cmd == "grant":
            print(grant(args.session, args.agent, args.keywords))
            return 0
        if args.cmd == "done":
            print(done(args.session, args.agent, args.approval, args.keyword, args.result))
            return 0
        if args.cmd == "wait":
            line, code = wait(args.session, args.agent, args.timeout, args.after)
            print(line)
            return code
        if args.cmd == "status":
            st = status(args.session)
            print(json.dumps(st, indent=2) if args.json else format_status(st))
            return 0
        if args.cmd == "log":
            for line in log_lines(args.session):
                print(line)
            return 0
        if args.cmd == "post":
            path = post(args.session, args.agent, args.status, args.open, sys.stdin.read(), args.summary)
        elif args.cmd == "final":
            path = final(args.session, args.agent, sys.stdin.read(), args.summary)
        elif args.cmd == "accept":
            path = accept(args.session, args.agent, args.summary)
        elif args.cmd == "disagree":
            path = disagree(args.session, args.agent, sys.stdin.read(), args.open, args.summary)
        elif args.cmd == "owner":
            path = owner(args.session, args.agent, sys.stdin.read(), args.open, args.summary, args.approve,
                         args.target, args.token_file)
        else:
            path = close(args.session, args.agent, args.summary)
        print(path)
        print("verdict: %s" % compute_status(os.path.dirname(path))["verdict"])
        print("number: %d" % int(MSG_RE.match(os.path.basename(path)).group(1)))
        return 0
    except CommsError as e:
        print("comms: error: %s" % e, file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
