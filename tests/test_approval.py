"""Tests for the approval hook scripts. Stdlib only, Python 3.9.

The scripts run as subprocesses with HOME pointed at a temp dir; throwaway keys are made
there with the system openssl. AGENTCOMMS_APPROVAL_ASKPASS always points at a test script,
so the osascript dialog is never reached.
"""
import base64
import glob
import importlib.util
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
SRC = os.path.abspath(os.path.join(HERE, "..", "hooks", "approval"))
CAPTURE = os.path.join(SRC, "approve_capture.py")
VERIFY = os.path.join(SRC, "approve_verify.py")
KEYGEN = os.path.join(SRC, "approval_keygen.sh")
OPENSSL = "/usr/bin/openssl"
PASS = "correct-horse-7319"
SID = "sess-1234_abcd"
PID = "prompt-5678"


def load(path, name):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def ssl(*args, **kw):
    return subprocess.run([OPENSSL] + list(args), check=True, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, **kw)


def make_keypair(key, pub, passphrase=None):
    plain = ssl("ecparam", "-name", "prime256v1", "-genkey", "-noout").stdout
    ssl("ec", "-pubout", "-out", pub, input=plain)
    if passphrase is None:
        ssl("ec", "-out", key, input=plain)
    else:
        env = dict(os.environ, TEST_KEY_PASS=passphrase)
        ssl("ec", "-aes256", "-out", key, "-passout", "env:TEST_KEY_PASS", input=plain, env=env)
    os.chmod(key, 0o600)


def ts_now(delta=timedelta()):
    return (datetime.now(timezone.utc) + delta).strftime("%Y-%m-%dT%H:%M:%SZ")


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = os.path.realpath(tempfile.mkdtemp(prefix="approvaltest-"))
        self.home = os.path.join(self.tmp, "home")
        self.hooks = os.path.join(self.home, ".claude", "hooks")
        os.makedirs(self.hooks)
        self.key = os.path.join(self.hooks, "approval-key.pem")
        self.pub = os.path.join(self.hooks, "approval-pub.pem")
        make_keypair(self.key, self.pub)
        self.state = os.path.join(self.hooks, "state")
        self.approvals = os.path.join(self.state, "approvals")
        self.logfile = os.path.join(self.state, "approval.log")
        self.transcript = os.path.join(self.tmp, "transcript.jsonl")
        self.fail_askpass = self.script("askpass-fail", "#!/bin/sh\nexit 1\n")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def script(self, name, body):
        p = os.path.join(self.tmp, name)
        with open(p, "w") as f:
            f.write(body)
        os.chmod(p, 0o700)
        return p

    def env(self, **extra):
        env = {k: v for k, v in os.environ.items() if not k.startswith("AGENTCOMMS_")}
        env["HOME"] = self.home
        env["AGENTCOMMS_APPROVAL_ASKPASS"] = self.fail_askpass
        env.update(extra)
        return env

    def write_transcript(self, records):
        with open(self.transcript, "w") as f:
            for r in records:
                f.write(json.dumps(r) + "\n")

    def human(self, pid=PID, kind="human", key="promptId"):
        rec = {"type": "user", key: pid, "message": {"role": "user", "content": "approve push"}}
        if kind is not None:
            rec["origin"] = {"kind": kind}
        return rec

    def hook_input(self, prompt="approve push", sid=SID, pid=PID):
        return json.dumps({"prompt": prompt, "prompt_id": pid, "session_id": sid,
                           "transcript_path": self.transcript, "cwd": self.tmp})

    def capture(self, stdin, **env):
        if isinstance(stdin, str):
            stdin = stdin.encode()
        return subprocess.run([sys.executable, CAPTURE], input=stdin, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, env=self.env(**env), timeout=30)

    def tokens(self):
        return sorted(glob.glob(os.path.join(self.approvals, "*.json")))

    def log_text(self):
        try:
            with open(self.logfile) as f:
                return f.read()
        except FileNotFoundError:
            return ""

    def assert_not_recorded(self, p, reason=None):
        self.assertEqual(p.returncode, 0)
        self.assertEqual(p.stderr, b"")
        lines = p.stdout.decode().splitlines()
        self.assertEqual(len(lines), 1, p.stdout)
        self.assertTrue(lines[0].startswith("[approval] not recorded:"), lines[0])
        if reason:
            self.assertIn(reason, lines[0])
        self.assertEqual(self.tokens(), [])
        self.assertIn("not recorded", self.log_text())

    def assert_recorded(self, p, keyword="push"):
        self.assertEqual(p.returncode, 0)
        self.assertEqual(p.stderr, b"")
        lines = p.stdout.decode().splitlines()
        self.assertEqual(len(lines), 1, p.stdout)
        toks = self.tokens()
        self.assertEqual(len(toks), 1)
        self.assertEqual(lines[0], '[approval] The user typed "approve %s". Signed token: %s'
                         % (keyword, toks[0]))
        return toks[0]


class PhraseMatching(Base):
    def test_matching_variants(self):
        mod = load(CAPTURE, "capture_mod")
        for prompt, kw in [("approve push", "push"), ("approve release \U0001F642", "release"),
                           ("Approve push.", "push"), ("APPROVE   Push", "push"),
                           ("  approve\tdeploy-prod!!  ", "deploy-prod"), ("**approve push**", "push")]:
            self.assertEqual(mod.parse_keyword(prompt), kw, prompt)
        for prompt in ["please approve push", "approve", "approve push now", "approve\npush",
                       "approve push\nnow", "approve 123", "approve push--now", "approve push_now","approve puKsh",
                       "approve " + "a" * 65, "", None, 5]:
            self.assertIsNone(mod.parse_keyword(prompt), repr(prompt))

    def test_end_to_end_matches(self):
        self.write_transcript([self.human()])
        for prompt in ["approve release \U0001F642", "Approve push."]:
            p = self.capture(self.hook_input(prompt))
            self.assertEqual(p.returncode, 0)
            self.assertIn("[approval] The user typed", p.stdout.decode())
        self.assertEqual(len(self.tokens()), 2)

    def test_non_matching_is_silent(self):
        self.write_transcript([self.human()])
        for prompt in ["please approve push", "approve", "approve push now",
                       "approve push\nand then deploy", "line one\napprove push"]:
            p = self.capture(self.hook_input(prompt))
            self.assertEqual((p.returncode, p.stdout, p.stderr), (0, b"", b""), prompt)
        self.assertEqual(self.tokens(), [])
        self.assertFalse(os.path.exists(self.logfile))


class Capture(Base):
    def test_human_origin_writes_token(self):
        self.write_transcript([{"type": "assistant", "promptId": "other"}, self.human()])
        p = self.capture(self.hook_input())
        path = self.assert_recorded(p)
        self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(os.stat(self.approvals).st_mode), 0o700)
        with open(path) as f:
            tok = json.load(f)
        self.assertEqual(list(tok), ["v", "keyword", "session_id", "prompt_id", "ts", "nonce", "sig"])
        self.assertEqual((tok["v"], tok["keyword"], tok["session_id"], tok["prompt_id"]),
                         (1, "push", SID, PID))
        self.assertRegex(tok["nonce"], r"^[0-9a-f]{16}$")
        self.assertEqual(os.path.basename(path),
                         "%s-%s.json" % (tok["ts"].replace("-", "").replace(":", ""), tok["nonce"]))
        self.assertEqual([f for f in os.listdir(self.approvals) if f.startswith(".")], [])

    def test_turn_prompt_id_field(self):
        self.write_transcript([self.human(key="turnPromptId")])
        self.assert_recorded(self.capture(self.hook_input()))

    def test_missing_record(self):
        self.write_transcript([self.human(pid="someone-else")])
        t0 = time.monotonic()
        p = self.capture(self.hook_input())
        self.assertGreaterEqual(time.monotonic() - t0, 1.9)
        self.assert_not_recorded(p, "the prompt's source could not be confirmed")

    def test_missing_transcript_file(self):
        self.assert_not_recorded(self.capture(self.hook_input()),
                                 "the prompt's source could not be confirmed")

    def test_non_human_origins(self):
        for kind in ["task-notification", "peer", None]:
            self.write_transcript([self.human(kind=kind)])
            self.assert_not_recorded(self.capture(self.hook_input()),
                                     "this prompt was not typed by the user")

    def test_non_user_record_with_prompt_id_is_ignored(self):
        self.write_transcript([{"type": "assistant", "promptId": PID, "origin": {"kind": "human"}}])
        self.assert_not_recorded(self.capture(self.hook_input()), "could not be confirmed")

    def test_bad_ids(self):
        self.write_transcript([self.human()])
        for sid, pid in [("../etc", PID), (SID, "has space"), ("x" * 81, PID), (SID, ""), (5, PID)]:
            self.assert_not_recorded(self.capture(self.hook_input(sid=sid, pid=pid)),
                                     "session or prompt id is not valid")

    def test_missing_key(self):
        self.write_transcript([self.human()])
        os.unlink(self.key)
        self.assert_not_recorded(self.capture(self.hook_input()), "no signing key")

    def test_loose_key_permissions(self):
        self.write_transcript([self.human()])
        for mode in (0o640, 0o604, 0o644):
            os.chmod(self.key, mode)
            self.assert_not_recorded(self.capture(self.hook_input()), "key file permissions")

    def test_key_file_env_override(self):
        self.write_transcript([self.human()])
        other = os.path.join(self.tmp, "other-key.pem")
        os.rename(self.key, other)
        self.assert_recorded(self.capture(self.hook_input(), AGENTCOMMS_APPROVAL_KEY_FILE=other))

    def test_record_appears_later(self):
        self.write_transcript([{"type": "assistant", "promptId": "earlier"}])

        def late():
            time.sleep(0.5)
            with open(self.transcript, "a") as f:
                f.write(json.dumps(self.human()) + "\n")

        t = threading.Thread(target=late)
        t.start()
        try:
            p = self.capture(self.hook_input())
        finally:
            t.join()
        self.assert_recorded(p)

    def test_record_outside_last_2mb_not_found(self):
        filler = {"type": "assistant", "text": "x" * 1000}
        self.write_transcript([self.human()] + [filler] * 2200)
        self.assert_not_recorded(self.capture(self.hook_input()), "could not be confirmed")

    def test_malformed_stdin_exits_zero(self):
        self.write_transcript([self.human()])
        for raw in [b"", b"not json", b"[]", b"\xff\xfe\x00garbage", b'{"prompt": 5}',
                    b'{"prompt": "approve push"}', b'{"prompt": "approve push", "session_id": "a",'
                    b' "prompt_id": "b", "transcript_path": 7}']:
            p = self.capture(raw)
            self.assertEqual(p.returncode, 0, raw)
            self.assertEqual(p.stderr, b"", raw)
            out = p.stdout.decode().splitlines()
            self.assertLessEqual(len(out), 1, raw)
            for line in out:
                self.assertTrue(line.startswith("[approval] not recorded:"), line)
            self.assertNotIn("Traceback", p.stdout.decode())
        self.assertEqual(self.tokens(), [])


class EncryptedKey(Base):
    def setUp(self):
        super().setUp()
        make_keypair(self.key, self.pub, passphrase=PASS)
        self.write_transcript([self.human()])

    def askpass(self, answer):
        return self.script("askpass-" + str(abs(hash(answer))), "#!/bin/sh\nprintf '%%s\\n' '%s'\n" % answer)

    def test_askpass_works_and_passphrase_not_leaked(self):
        p = self.capture(self.hook_input(), AGENTCOMMS_APPROVAL_ASKPASS=self.askpass(PASS))
        path = self.assert_recorded(p)
        with open(path) as f:
            self.assertNotIn(PASS, f.read())
        self.assertNotIn(PASS, self.log_text())
        self.assertNotIn(PASS, p.stdout.decode())
        q = subprocess.run([sys.executable, VERIFY, path, "--keyword", "push"],
                           stdout=subprocess.PIPE, env=self.env())
        self.assertEqual(q.stdout.decode().strip(), "valid")

    def test_wrong_passphrase(self):
        p = self.capture(self.hook_input(), AGENTCOMMS_APPROVAL_ASKPASS=self.askpass("wrong-pass"))
        self.assert_not_recorded(p, "signing failed")
        self.assertNotIn("wrong-pass", self.log_text())

    def test_cancelled_or_empty_passphrase(self):
        self.assert_not_recorded(self.capture(self.hook_input()), "no passphrase given")
        empty = self.script("askpass-empty", "#!/bin/sh\necho\n")
        self.assert_not_recorded(self.capture(self.hook_input(), AGENTCOMMS_APPROVAL_ASKPASS=empty),
                                 "no passphrase given")

    def test_passphrase_never_in_argv_or_env(self):
        mod = load(CAPTURE, "capture_mod2")
        self.assertNotIn(PASS, " ".join(mod.build_sign_cmd(self.key, 7)))
        calls = []
        real_run = subprocess.run

        def spy(cmd, *a, **kw):
            calls.append((list(cmd), dict(kw.get("env") or os.environ)))
            return real_run(cmd, *a, **kw)

        with mock.patch.object(mod.subprocess, "run", side_effect=spy):
            sig = mod.sign(self.key, b"v1|push|a|b|c|d", PASS.encode())
        self.assertTrue(sig)
        self.assertEqual(len(calls), 1)
        cmd, env = calls[0]
        self.assertEqual(cmd[0], OPENSSL)
        self.assertRegex(cmd[-1], r"^fd:\d+$")
        self.assertFalse(any(PASS in arg for arg in cmd))
        self.assertFalse(any(PASS in v for v in env.values()))


class Verify(Base):
    def setUp(self):
        super().setUp()
        self.write_transcript([self.human()])

    def make(self, ts=None, keyword="push", sid=SID, pid=PID, nonce="0123456789abcdef", key=None):
        ts = ts or ts_now()
        payload = "v1|%s|%s|%s|%s|%s" % (keyword, sid, pid, ts, nonce)
        sig = ssl("dgst", "-sha256", "-sign", key or self.key, input=payload.encode()).stdout
        return {"v": 1, "keyword": keyword, "session_id": sid, "prompt_id": pid, "ts": ts,
                "nonce": nonce, "sig": base64.b64encode(sig).decode()}

    def put(self, tok, raw=None):
        path = os.path.join(self.tmp, "token.json")
        with open(path, "w") as f:
            f.write(raw if raw is not None else json.dumps(tok))
        return path

    def verify(self, path, *args):
        p = subprocess.run([sys.executable, VERIFY, path] + list(args), stdout=subprocess.PIPE,
                           stderr=subprocess.PIPE, env=self.env(), timeout=30)
        return p.returncode, p.stdout.decode().strip()

    def assert_invalid(self, path, *args, reason=""):
        rc, out = self.verify(path, *args)
        self.assertEqual(rc, 1, out)
        self.assertTrue(out.startswith("invalid: "), out)
        self.assertIn(reason, out)

    def test_valid_token_from_capture(self):
        path = self.assert_recorded(self.capture(self.hook_input()))
        self.assertEqual(self.verify(path, "--keyword", "push"), (0, "valid"))
        self.assertEqual(self.verify(path, "--keyword", "push", "--session-id", SID,
                                     "--pubkey", self.pub, "--max-age-min", "5"), (0, "valid"))
        self.assertEqual(glob.glob(os.path.join(tempfile.gettempdir(), "approval-sig-*")), [])

    def test_wrong_keyword(self):
        self.assert_invalid(self.put(self.make()), "--keyword", "release", reason="keyword")

    def test_wrong_session_id(self):
        self.assert_invalid(self.put(self.make()), "--keyword", "push", "--session-id", "other",
                            reason="session id")

    def test_expired(self):
        path = self.put(self.make(ts=ts_now(timedelta(minutes=-121))))
        self.assert_invalid(path, "--keyword", "push", reason="expired")
        path = self.put(self.make(ts=ts_now(timedelta(minutes=-10))))
        self.assert_invalid(path, "--keyword", "push", "--max-age-min", "5", reason="expired")
        self.assertEqual(self.verify(path, "--keyword", "push"), (0, "valid"))

    def test_future_dated(self):
        self.assert_invalid(self.put(self.make(ts=ts_now(timedelta(minutes=5)))), "--keyword", "push",
                            reason="future")
        self.assertEqual(self.verify(self.put(self.make(ts=ts_now(timedelta(seconds=60)))),
                                     "--keyword", "push"), (0, "valid"))

    def test_tampered_field(self):
        for field, val in [("prompt_id", "prompt-9999"), ("session_id", "sess-other"),
                           ("nonce", "fedcba9876543210"), ("ts", ts_now(timedelta(seconds=-5)))]:
            tok = self.make(ts=ts_now(timedelta(minutes=-1)))
            tok[field] = val
            self.assert_invalid(self.put(tok), "--keyword", "push", reason="signature")
        tok = self.make(keyword="release")
        tok["keyword"] = "push"
        self.assert_invalid(self.put(tok), "--keyword", "push", reason="signature")

    def test_tampered_signature(self):
        tok = self.make()
        raw = bytearray(base64.b64decode(tok["sig"]))
        raw[-5] ^= 0x01
        tok["sig"] = base64.b64encode(bytes(raw)).decode()
        self.assert_invalid(self.put(tok), "--keyword", "push", reason="signature")
        tok["sig"] = "not*base64"
        self.assert_invalid(self.put(tok), "--keyword", "push", reason="sig")

    def test_wrong_public_key(self):
        other_key = os.path.join(self.tmp, "k2.pem")
        other_pub = os.path.join(self.tmp, "p2.pem")
        make_keypair(other_key, other_pub)
        path = self.put(self.make())
        self.assert_invalid(path, "--keyword", "push", "--pubkey", other_pub, reason="signature")
        self.assert_invalid(path, "--keyword", "push", "--pubkey", os.path.join(self.tmp, "none.pem"),
                            reason="public key")

    def test_oversized_file(self):
        raw = json.dumps(self.make()) + " " * 4096
        self.assert_invalid(self.put(None, raw=raw), "--keyword", "push", reason="too large")

    def test_extra_or_missing_field(self):
        tok = self.make()
        tok["extra"] = "x"
        self.assert_invalid(self.put(tok), "--keyword", "push", reason="fields")
        tok = self.make()
        del tok["nonce"]
        self.assert_invalid(self.put(tok), "--keyword", "push", reason="fields")

    def test_malformed_values(self):
        tok = self.make()
        tok["v"] = True
        self.assert_invalid(self.put(tok), "--keyword", "push", reason="version")
        tok = self.make()
        tok["session_id"] = "../x"
        self.assert_invalid(self.put(tok), "--keyword", "push", reason="session_id")
        raw = json.dumps(self.make())[:-1] + ', "v": 1}'
        self.assert_invalid(self.put(None, raw=raw), "--keyword", "push", reason="duplicate")
        self.assert_invalid(self.put(None, raw="[1, 2]"), "--keyword", "push", reason="object")
        self.assert_invalid(self.put(None, raw="{nope"), "--keyword", "push", reason="JSON")
        self.assert_invalid(os.path.join(self.tmp, "missing.json"), "--keyword", "push")

    def test_usage_errors(self):
        path = self.put(self.make())
        self.assertEqual(self.verify(path)[0], 2)
        self.assertEqual(self.verify(path, "--keyword", "push", "--max-age-min", "abc")[0], 2)
        self.assertEqual(self.verify(path, "--keyword", "push", "--max-age-min", "0")[0], 2)
        p = subprocess.run([sys.executable, VERIFY], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                           env=self.env())
        self.assertEqual(p.returncode, 2)


class Keygen(unittest.TestCase):
    def test_syntax(self):
        p = subprocess.run(["bash", "-n", KEYGEN], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.assertEqual((p.returncode, p.stderr), (0, b""))


if __name__ == "__main__":
    unittest.main()
