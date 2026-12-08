"""Tests for hooks/attention/escalation.sh, kill-escalation.sh and stop-sound.sh. Stdlib only, Python 3.9.

Each test gets its own TMPDIR (where the PID files live), its own HOME (where the idle timer's
quiet marker lives) and a stub `afplay` first on PATH that only logs what it would play.
Every process a test starts is killed in tearDown.
"""
import json
import os
import shutil
import signal
import subprocess
import tempfile
import time
import unittest

HOOKS = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "hooks", "attention"))
ESC = os.path.join(HOOKS, "escalation.sh")
KILL = os.path.join(HOOKS, "kill-escalation.sh")
STOP = os.path.join(HOOKS, "stop-sound.sh")


def alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    # A zombie still answers kill(0); ask ps for its state.
    st = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True).stdout.strip()
    return bool(st) and not st.startswith("Z")


def children(pid):
    out = subprocess.run(["pgrep", "-P", str(pid)], capture_output=True, text=True).stdout
    return [int(x) for x in out.split()]


def until(pred, timeout=5.0):
    end = time.time() + timeout
    while time.time() < end:
        if pred():
            return True
        time.sleep(0.05)
    return pred()


class AttentionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = os.path.realpath(tempfile.mkdtemp(prefix="attntest-"))
        self.tmpdir = os.path.join(self.tmp, "t")
        self.bin = os.path.join(self.tmp, "bin")
        os.makedirs(self.tmpdir)
        os.makedirs(self.bin)
        self.home = os.path.join(self.tmp, "home")
        os.makedirs(self.home)
        self.afplay_log = os.path.join(self.tmp, "afplay.log")
        self.stub("afplay", 'echo "$1" >> "$AFPLAY_LOG"\n')
        self.env = dict(os.environ, TMPDIR=self.tmpdir + "/", AFPLAY_LOG=self.afplay_log, HOME=self.home,
                        PATH=self.bin + os.pathsep + os.environ.get("PATH", ""))
        self.env.pop("CLAUDE_ESCALATION_SCALE", None)
        self.pids = set()
        self.procs = []

    def tearDown(self):
        for fn in os.listdir(self.tmpdir):
            if fn.startswith("claude-escalation-"):
                try:
                    with open(os.path.join(self.tmpdir, fn)) as f:
                        self.pids.add(int(f.read().strip()))
                except Exception:
                    pass
        for pid in list(self.pids):
            for c in children(pid):
                for g in children(c):
                    self.kill(g)
                self.kill(c)
            self.kill(pid)
        for p in self.procs:
            if p.poll() is None:
                p.kill()
            p.wait()
        # The detached initial Pop may still be running; let it finish before removing its log dir.
        until(lambda: subprocess.run(["pgrep", "-f", ESC], capture_output=True).returncode != 0)
        until(lambda: subprocess.run(["pgrep", "-f", STOP], capture_output=True).returncode != 0)
        shutil.rmtree(self.tmp, ignore_errors=True)

    @staticmethod
    def kill(pid):
        try:
            os.kill(pid, signal.SIGKILL)
        except Exception:
            pass

    def stub(self, name, body):
        path = os.path.join(self.bin, name)
        with open(path, "w") as f:
            f.write("#!/bin/sh\n" + body)
        os.chmod(path, 0o755)

    def run_sh(self, script, stdin="", args=(), env=None):
        return subprocess.run([script, *args], input=stdin, capture_output=True, text=True,
                              env=env or self.env, timeout=20)

    def pidfile(self, session):
        return os.path.join(self.tmpdir, f"claude-escalation-{session}.pid")

    def start(self, session, tool="Bash", env=None):
        p = self.run_sh(ESC, json.dumps({"session_id": session, "tool_name": tool}), env=env)
        self.assertEqual(p.returncode, 0, p.stderr)
        with open(self.pidfile(session)) as f:
            pid = int(f.read().strip())
        self.pids.add(pid)
        return pid

    def sounds(self):
        try:
            with open(self.afplay_log) as f:
                return [os.path.basename(x).replace(".aiff", "") for x in f.read().split()]
        except FileNotFoundError:
            return []

    def test_two_sessions_two_pidfiles_and_kill_is_per_session(self):
        a, b = self.start("sessA"), self.start("sessB")
        self.assertNotEqual(a, b)
        self.assertTrue(alive(a) and alive(b))
        cmd = subprocess.run(["ps", "-o", "command=", "-p", str(a)], capture_output=True, text=True).stdout
        self.assertIn("escalation.sh --run", cmd)
        self.assertTrue(until(lambda: children(a)))
        a_kids = children(a)
        p = self.run_sh(KILL, json.dumps({"session_id": "sessA", "tool_name": "Bash"}))
        self.assertEqual(p.returncode, 0)
        self.assertTrue(until(lambda: not alive(a)))
        self.assertTrue(until(lambda: not any(alive(k) for k in a_kids)))
        self.assertFalse(os.path.exists(self.pidfile("sessA")))
        self.assertTrue(alive(b))
        self.assertTrue(os.path.exists(self.pidfile("sessB")))
        self.assertEqual(self.run_sh(KILL, args=("sessB",)).returncode, 0)  # session as $1
        self.assertTrue(until(lambda: not alive(b)))
        self.assertFalse(os.path.exists(self.pidfile("sessB")))

    def test_restart_cancels_previous_in_same_session(self):
        first = self.start("sessR")
        second = self.start("sessR")
        self.assertTrue(until(lambda: not alive(first)))
        self.assertTrue(alive(second))

    def test_unrelated_process_not_killed_and_stale_file_removed(self):
        p = subprocess.Popen(["sleep", "30"])
        self.procs.append(p)
        with open(self.pidfile("sessU"), "w") as f:
            f.write(f"{p.pid}\n")
        self.assertEqual(self.run_sh(KILL, args=("sessU",)).returncode, 0)
        time.sleep(0.2)
        self.assertIsNone(p.poll())
        self.assertFalse(os.path.exists(self.pidfile("sessU")))
        with open(self.pidfile("sessU"), "w") as f:  # same via stdin JSON
            f.write(f"{p.pid}\n")
        self.assertEqual(self.run_sh(KILL, json.dumps({"session_id": "sessU"})).returncode, 0)
        time.sleep(0.2)
        self.assertIsNone(p.poll())
        self.assertFalse(os.path.exists(self.pidfile("sessU")))

    def test_sequence_finishes_and_removes_own_pidfile(self):
        env = dict(self.env, CLAUDE_ESCALATION_SCALE="0.001")
        pid = self.start("sessF", env=env)
        self.assertTrue(until(lambda: not os.path.exists(self.pidfile("sessF"))))
        self.assertTrue(until(lambda: not alive(pid)))
        self.assertTrue(until(lambda: self.sounds().count("Hero") == 6))
        self.assertEqual(self.sounds().count("Pop"), 1)

    def test_timings_unchanged(self):
        sleeps = os.path.join(self.tmp, "sleep.log")
        self.stub("sleep", f'echo "$1" >> {sleeps!r}\n')  # records the duration, returns at once
        for tool, expected in (("Bash", [30, 60, 0.8, 90, 0.8, 0.8]),
                               ("ExitPlanMode", [120, 180, 0.8]),
                               ("AskUserQuestion", [120, 180, 0.8])):
            if os.path.exists(sleeps):
                os.remove(sleeps)
            self.start("sessT", tool=tool)
            self.assertTrue(until(lambda: not os.path.exists(self.pidfile("sessT"))), tool)
            with open(sleeps) as f:
                got = [float(x) for x in f.read().split()]
            self.assertEqual(got, expected, tool)

    def test_bad_stdin_exits_0(self):
        env = dict(self.env, CLAUDE_ESCALATION_SCALE="0.001")
        for bad in ("", "not json", "[1, 2]", '{"session_id": 5'):
            self.assertEqual(self.run_sh(KILL, bad).returncode, 0, bad)
            p = self.run_sh(ESC, bad, env=env)
            self.assertEqual(p.returncode, 0, bad)
            self.assertEqual(p.stderr, "", bad)
        self.assertTrue(until(lambda: not os.path.exists(self.pidfile("nosession"))))

    def test_session_id_is_sanitised(self):
        p = self.run_sh(ESC, json.dumps({"session_id": "../x y"}))
        self.assertEqual(p.returncode, 0)
        self.assertTrue(os.path.exists(self.pidfile("xy")))
        self.assertEqual(os.listdir(self.tmpdir), ["claude-escalation-xy.pid"])
        self.run_sh(KILL, json.dumps({"session_id": "../x y"}))
        self.assertFalse(os.path.exists(self.pidfile("xy")))

    def quiet(self, session):
        state = os.path.join(self.home, ".claude", "hooks", "state")
        os.makedirs(state, exist_ok=True)
        open(os.path.join(state, f"idle-quiet-{session}"), "w").close()

    def test_escalation_silent_with_quiet_marker(self):
        env = dict(self.env, CLAUDE_ESCALATION_SCALE="0.001")
        self.quiet("sessQ")
        p = self.run_sh(ESC, json.dumps({"session_id": "sessQ", "tool_name": "Bash"}), env=env)
        self.assertEqual(p.returncode, 0, p.stderr)
        time.sleep(0.5)
        self.assertFalse(os.path.exists(self.pidfile("sessQ")))
        self.assertEqual(self.sounds(), [])
        self.start("sessL", env=env)  # another session, no marker: audible
        self.assertTrue(until(lambda: self.sounds().count("Hero") == 6))
        self.assertEqual(self.sounds().count("Pop"), 1)

    def test_stop_sound_plays_purr_and_cancels_escalation(self):
        pid = self.start("sessS")
        p = self.run_sh(STOP, json.dumps({"session_id": "sessS"}))
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertTrue(until(lambda: not alive(pid)))
        self.assertFalse(os.path.exists(self.pidfile("sessS")))
        self.assertTrue(until(lambda: "Purr" in self.sounds()))

    def test_stop_sound_silent_with_quiet_marker(self):
        pid = self.start("sessQ")
        self.quiet("sessQ")
        p = self.run_sh(STOP, json.dumps({"session_id": "sessQ"}))
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertTrue(until(lambda: not alive(pid)))
        self.assertFalse(os.path.exists(self.pidfile("sessQ")))
        time.sleep(0.5)
        self.assertNotIn("Purr", self.sounds())

    def test_stop_sound_bad_stdin_exits_0(self):
        for bad in ("", "not json", "[1, 2]"):
            p = self.run_sh(STOP, bad)
            self.assertEqual(p.returncode, 0, bad)
            self.assertEqual(p.stderr, "", bad)
        self.assertTrue(until(lambda: self.sounds().count("Purr") == 3))

    def test_missing_afplay_is_not_an_error(self):
        # /usr/bin holds the real afplay, so build a PATH with only the tools the scripts use.
        nob = os.path.join(self.tmp, "noafplay")
        os.makedirs(nob)
        for tool in ("bash", "sh", "python3", "awk", "sleep", "cat", "ps", "pgrep", "pkill", "rm", "tr",
                     "dirname", "basename", "grep"):
            os.symlink(shutil.which(tool), os.path.join(nob, tool))
        env = dict(self.env, CLAUDE_ESCALATION_SCALE="0.001", PATH=nob)
        self.assertNotEqual(subprocess.run(["/bin/bash", "-c", "command -v afplay"], env=env).returncode, 0)
        p = self.run_sh(ESC, json.dumps({"session_id": "sessN"}), env=env)
        self.assertEqual(p.returncode, 0)
        self.assertEqual(p.stderr, "")
        self.assertTrue(until(lambda: not os.path.exists(self.pidfile("sessN"))))


if __name__ == "__main__":
    unittest.main()
