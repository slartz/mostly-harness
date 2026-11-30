#!/usr/bin/env python3
"""UserPromptSubmit hook: record a signed approval token when the human types `approve <keyword>`.

The prompt is normalised (strip, lowercase ASCII, drop non-alphanumeric characters at both
ends, collapse inner whitespace) and acted on only when it reads `approve <keyword>`, where
the keyword is lowercase letters, optionally hyphenated. The transcript record for the
hook's prompt_id must carry origin.kind == "human". The token is signed with the ECDSA key
at ~/.claude/hooks/approval-key.pem (or $AGENTCOMMS_APPROVAL_KEY_FILE) through the system
openssl and written to ~/.claude/hooks/state/approvals/.

Never blocks: always exit 0. On failure at most one stdout line starting with
`[approval] not recorded:` and a line in ~/.claude/hooks/state/approval.log.
A passphrase for an encrypted key comes from $AGENTCOMMS_APPROVAL_ASKPASS or an osascript
dialog, and reaches openssl only through an inherited pipe (-passin fd:N).
"""
import base64
import json
import os
import re
import subprocess
import sys
import time
from datetime import datetime, timezone

OPENSSL = "/usr/bin/openssl"
OSASCRIPT = "/usr/bin/osascript"
TAIL_BYTES = 2 * 1024 * 1024
RETRY_SEC = 2.0
RETRY_STEP = 0.1
MAX_STDIN = 4 * 1024 * 1024
MAX_KEY_BYTES = 64 * 1024
MAX_PASS_BYTES = 1024
ASKPASS_TIMEOUT = 60
SIGN_TIMEOUT = 30

PHRASE_RE = re.compile(r"approve ([a-z]+(?:-[a-z]+)*)")
ID_RE = re.compile(r"[A-Za-z0-9_-]{1,80}")
EDGE_RE = re.compile(r"^[^A-Za-z0-9]+|[^A-Za-z0-9]+$")
MAX_KEYWORD = 64
ASCII_LOWER = str.maketrans("ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz")


class NotRecorded(Exception):
    pass


def state_dir():
    return os.path.join(os.path.expanduser("~"), ".claude", "hooks", "state")


def key_path():
    return os.environ.get("AGENTCOMMS_APPROVAL_KEY_FILE") or os.path.join(
        os.path.expanduser("~"), ".claude", "hooks", "approval-key.pem")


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


def say(line):
    try:
        sys.stdout.write(line + "\n")
        sys.stdout.flush()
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


def find_record(path, prompt_id):
    """First user record in the last 2 MB whose promptId or turnPromptId equals prompt_id."""
    try:
        lines = read_tail(path)
    except OSError:
        return None
    for raw in lines:
        if prompt_id.encode() not in raw:
            continue
        try:
            rec = json.loads(raw)
        except ValueError:
            continue
        if not isinstance(rec, dict) or rec.get("type") != "user":
            continue
        if rec.get("promptId") == prompt_id or rec.get("turnPromptId") == prompt_id:
            return rec
    return None


def check_source(transcript, prompt_id):
    if not isinstance(transcript, str) or not transcript:
        raise NotRecorded("the prompt's source could not be confirmed")
    deadline = time.monotonic() + RETRY_SEC
    while True:
        rec = find_record(transcript, prompt_id)
        if rec is not None:
            break
        if time.monotonic() >= deadline:
            raise NotRecorded("the prompt's source could not be confirmed")
        time.sleep(RETRY_STEP)
    origin = rec.get("origin")
    if not isinstance(origin, dict) or origin.get("kind") != "human":
        raise NotRecorded("this prompt was not typed by the user")


def load_key(path):
    try:
        st = os.stat(path)
    except FileNotFoundError:
        raise NotRecorded("no signing key")
    except OSError:
        raise NotRecorded("signing key could not be read")
    if st.st_mode & 0o077:
        raise NotRecorded("key file permissions")
    try:
        with open(path, "rb") as f:
            data = f.read(MAX_KEY_BYTES + 1)
    except OSError:
        raise NotRecorded("signing key could not be read")
    if len(data) > MAX_KEY_BYTES or b"PRIVATE KEY" not in data:
        raise NotRecorded("signing key could not be read")
    return b"ENCRYPTED" in data


def ask_passphrase(keyword):
    text = "Passphrase to sign: approve %s" % keyword
    askpass = os.environ.get("AGENTCOMMS_APPROVAL_ASKPASS")
    if askpass:
        cmd = [askpass, text]
    else:
        cmd = [OSASCRIPT,
               "-e", 'display dialog "%s" default answer "" with hidden answer with title "Approval"' % text,
               "-e", "text returned of result"]
    try:
        p = subprocess.run(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                           stderr=subprocess.DEVNULL, timeout=ASKPASS_TIMEOUT)
    except (OSError, subprocess.SubprocessError):
        raise NotRecorded("no passphrase given")
    if p.returncode != 0:
        raise NotRecorded("no passphrase given")
    pw = p.stdout
    if pw.endswith(b"\n"):
        pw = pw[:-1]
    if pw.endswith(b"\r"):
        pw = pw[:-1]
    if not pw or b"\n" in pw or b"\r" in pw or len(pw) > MAX_PASS_BYTES:
        raise NotRecorded("no passphrase given")
    return pw


def build_sign_cmd(key, pass_fd=None):
    cmd = [OPENSSL, "dgst", "-sha256", "-sign", key]
    if pass_fd is not None:
        cmd += ["-passin", "fd:%d" % pass_fd]
    return cmd


def sign(key, payload, passphrase=None):
    r = w = None
    try:
        if passphrase is not None:
            r, w = os.pipe()
            os.write(w, passphrase + b"\n")
            os.close(w)
            w = None
        cmd = build_sign_cmd(key, r)
        p = subprocess.run(cmd, input=payload, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                           pass_fds=(r,) if r is not None else (), timeout=SIGN_TIMEOUT)
    except (OSError, subprocess.SubprocessError):
        raise NotRecorded("signing failed")
    finally:
        for fd in (r, w):
            if fd is not None:
                try:
                    os.close(fd)
                except OSError:
                    pass
    if p.returncode != 0 or not p.stdout:
        raise NotRecorded("signing failed")
    return base64.b64encode(p.stdout).decode("ascii")


def write_token(token, stamp, nonce):
    d = os.path.join(state_dir(), "approvals")
    try:
        os.makedirs(d, mode=0o700, exist_ok=True)
        os.chmod(d, 0o700)
        final = os.path.join(d, "%s-%s.json" % (stamp, nonce))
        tmp = os.path.join(d, ".tmp-%s-%d" % (nonce, os.getpid()))
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        try:
            os.fchmod(fd, 0o600)
            os.write(fd, json.dumps(token, separators=(",", ":")).encode("ascii") + b"\n")
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(tmp, final)
    except OSError:
        raise NotRecorded("token could not be written")
    return os.path.abspath(final)


def main():
    try:
        raw = sys.stdin.buffer.read(MAX_STDIN)
        data = json.loads(raw.decode("utf-8"))
    except Exception:
        log("ignored: hook input could not be read")
        return
    if not isinstance(data, dict):
        log("ignored: hook input is not an object")
        return
    keyword = parse_keyword(data.get("prompt"))
    if keyword is None:
        return
    session_id = data.get("session_id")
    prompt_id = data.get("prompt_id")
    ctx = "keyword=%s" % keyword
    try:
        if not (isinstance(session_id, str) and ID_RE.fullmatch(session_id)
                and isinstance(prompt_id, str) and ID_RE.fullmatch(prompt_id)):
            raise NotRecorded("session or prompt id is not valid")
        ctx += " session=%s prompt=%s" % (session_id, prompt_id)
        check_source(data.get("transcript_path"), prompt_id)
        key = key_path()
        encrypted = load_key(key)
        passphrase = ask_passphrase(keyword) if encrypted else None
        now = datetime.now(timezone.utc)
        ts = now.strftime("%Y-%m-%dT%H:%M:%SZ")
        stamp = now.strftime("%Y%m%dT%H%M%SZ")
        nonce = os.urandom(8).hex()
        payload = "v1|%s|%s|%s|%s|%s" % (keyword, session_id, prompt_id, ts, nonce)
        sig = sign(key, payload.encode("ascii"), passphrase)
        passphrase = None
        token = {"v": 1, "keyword": keyword, "session_id": session_id, "prompt_id": prompt_id,
                 "ts": ts, "nonce": nonce, "sig": sig}
        path = write_token(token, stamp, nonce)
    except NotRecorded as e:
        log("not recorded: %s %s" % (e, ctx))
        say("[approval] not recorded: %s" % e)
        return
    except Exception as e:
        log("not recorded: internal error (%s) %s" % (type(e).__name__, ctx))
        say("[approval] not recorded: internal error")
        return
    log("recorded %s token=%s" % (ctx, path))
    say('[approval] The user typed "approve %s". Signed token: %s' % (keyword, path))


if __name__ == "__main__":
    try:
        sys.stderr = open(os.devnull, "w")
    except Exception:
        pass
    try:
        main()
    except BaseException:
        pass
    os._exit(0)
