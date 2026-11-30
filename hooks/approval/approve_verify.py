#!/usr/bin/env python3
"""Check an approval token written by approve_capture.py.

usage: approve_verify.py TOKEN.json --keyword K [--max-age-min N] [--pubkey PEM] [--session-id ID]

Prints `valid` and exits 0, or `invalid: <reason>` and exits 1. Usage errors exit 2.
The signature is checked with the system openssl against ~/.claude/hooks/approval-pub.pem
unless --pubkey is given.
"""
import argparse
import base64
import json
import os
import re
import stat
import subprocess
import sys
import tempfile
from datetime import datetime, timezone

OPENSSL = "/usr/bin/openssl"
MAX_TOKEN_BYTES = 4096
FUTURE_SKEW_SEC = 120
FIELDS = ("v", "keyword", "session_id", "prompt_id", "ts", "nonce", "sig")
PATTERNS = {
    "keyword": re.compile(r"[a-z]+(?:-[a-z]+)*"),
    "session_id": re.compile(r"[A-Za-z0-9_-]{1,80}"),
    "prompt_id": re.compile(r"[A-Za-z0-9_-]{1,80}"),
    "ts": re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z"),
    "nonce": re.compile(r"[0-9a-f]{16}"),
    "sig": re.compile(r"[A-Za-z0-9+/]{4,256}={0,2}"),
}
MAX_KEYWORD = 64


class Invalid(Exception):
    pass


def no_duplicates(pairs):
    out = {}
    for k, v in pairs:
        if k in out:
            raise Invalid("duplicate field %s" % k)
        out[k] = v
    return out


def load_token(path):
    try:
        st = os.stat(path)
    except OSError:
        raise Invalid("token file not readable")
    if not stat.S_ISREG(st.st_mode):
        raise Invalid("token is not a regular file")
    if st.st_size > MAX_TOKEN_BYTES:
        raise Invalid("token file too large")
    try:
        with open(path, "rb") as f:
            raw = f.read(MAX_TOKEN_BYTES + 1)
    except OSError:
        raise Invalid("token file not readable")
    if len(raw) > MAX_TOKEN_BYTES:
        raise Invalid("token file too large")
    try:
        tok = json.loads(raw.decode("utf-8"), object_pairs_hook=no_duplicates)
    except Invalid:
        raise
    except ValueError:
        raise Invalid("token is not JSON")
    if not isinstance(tok, dict):
        raise Invalid("token is not a JSON object")
    if set(tok) != set(FIELDS):
        raise Invalid("token fields are not exactly %s" % ",".join(FIELDS))
    if type(tok["v"]) is not int or tok["v"] != 1:
        raise Invalid("unsupported version")
    for name, pat in PATTERNS.items():
        val = tok[name]
        if not isinstance(val, str) or not pat.fullmatch(val):
            raise Invalid("malformed field %s" % name)
    if len(tok["keyword"]) > MAX_KEYWORD:
        raise Invalid("malformed field keyword")
    return tok


def check_time(ts, max_age_min):
    try:
        when = datetime.strptime(ts, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except ValueError:
        raise Invalid("malformed field ts")
    delta = (datetime.now(timezone.utc) - when).total_seconds()
    if delta > max_age_min * 60:
        raise Invalid("token expired")
    if -delta > FUTURE_SKEW_SEC:
        raise Invalid("token is dated in the future")


def check_sig(tok, pubkey):
    if not os.path.isfile(pubkey):
        raise Invalid("public key not found")
    try:
        sig = base64.b64decode(tok["sig"], validate=True)
    except ValueError:
        raise Invalid("malformed field sig")
    payload = "v1|%s|%s|%s|%s|%s" % (tok["keyword"], tok["session_id"], tok["prompt_id"],
                                      tok["ts"], tok["nonce"])
    fd, sigfile = tempfile.mkstemp(prefix="approval-sig-")
    try:
        try:
            os.write(fd, sig)
        finally:
            os.close(fd)
        try:
            p = subprocess.run([OPENSSL, "dgst", "-sha256", "-verify", pubkey, "-signature", sigfile],
                               input=payload.encode("ascii"), stdout=subprocess.PIPE,
                               stderr=subprocess.PIPE, timeout=30)
        except (OSError, subprocess.SubprocessError):
            raise Invalid("signature could not be checked")
    finally:
        try:
            os.unlink(sigfile)
        except OSError:
            pass
    if p.returncode != 0 or p.stdout.strip() != b"Verified OK":
        raise Invalid("signature does not verify")


def main(argv):
    ap = argparse.ArgumentParser(prog="approve_verify.py", description="Check an approval token.")
    ap.add_argument("token")
    ap.add_argument("--keyword", required=True)
    ap.add_argument("--max-age-min", type=int, default=120)
    ap.add_argument("--pubkey", default=os.path.join(os.path.expanduser("~"), ".claude", "hooks",
                                                     "approval-pub.pem"))
    ap.add_argument("--session-id")
    args = ap.parse_args(argv)
    if args.max_age_min <= 0:
        ap.error("--max-age-min must be a positive number of minutes")
    try:
        tok = load_token(args.token)
        if tok["keyword"] != args.keyword:
            raise Invalid("keyword does not match")
        if args.session_id is not None and tok["session_id"] != args.session_id:
            raise Invalid("session id does not match")
        check_time(tok["ts"], args.max_age_min)
        check_sig(tok, args.pubkey)
    except Invalid as e:
        print("invalid: %s" % e)
        return 1
    except Exception as e:
        print("invalid: internal error (%s)" % type(e).__name__)
        return 1
    print("valid")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
