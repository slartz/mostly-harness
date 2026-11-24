"""Tests for the guard hooks. Stdlib only, Python 3.9.

Every test copies the scripts into a fresh temp dir (load_conf reads guard.json from the
script's own directory) and runs them as subprocesses with HOME pointed at a temp home,
so nothing touches the real ~/.claude.
"""
import glob
import importlib.util
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest

SRC = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "hooks")
SRC = os.path.abspath(SRC)

CONF = {
    "mode": {k: "enforce" for k in ("taskoutput", "agentmodel", "readsize", "pdf", "budget", "reread")},
    "exempt_paths": [],
    "read_max_bytes": 1000,
    "budget_calls": 150,
    "budget_allowed_after": ["Write", "Edit", "SendMessage", "SubagentHandback"],
    "reread_window_min": 60,
    "reread_grace_sec": 120,
    "context_soft": 400000,
    "context_hard": 600000,
    "context_critical": 750000,
    "debug": False,
}


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = os.path.realpath(tempfile.mkdtemp(prefix="hooktest-"))
        self.home = os.path.join(self.tmp, "home")
        os.makedirs(self.home)
        self.hookdir = os.path.join(self.tmp, "hooks")
        os.makedirs(self.hookdir)
        for fn in ("guard.py", "context_guard.py", "install.py"):
            shutil.copy2(os.path.join(SRC, fn), self.hookdir)
        self.write_conf(CONF)
        self.env = dict(os.environ, HOME=self.home)
        self.state = os.path.join(self.home, ".claude", "hooks", "state")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def write_conf(self, conf, raw=None):
        with open(os.path.join(self.hookdir, "guard.json"), "w") as f:
            f.write(raw if raw is not None else json.dumps(conf))

    def run_script(self, name, stdin, args=(), cwd=None):
        p = subprocess.run([sys.executable, os.path.join(self.hookdir, name), *args], input=stdin,
                           capture_output=True, text=True, env=self.env, timeout=30, cwd=cwd)
        return p

    def payload(self, tool, inp, session="sess1"):
        return json.dumps({
            "tool_name": tool, "tool_input": inp, "session_id": session,
            "transcript_path": os.path.join(self.tmp, session + ".jsonl"), "tool_use_id": "toolu_1",
        })

    def guard(self, inp, tool="Read"):
        p = self.run_script("guard.py", self.payload(tool, inp))
        return p.returncode, p.stderr

    def make_file(self, name, size, data=b"x"):
        path = os.path.join(self.tmp, name)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as f:
            f.write((data * size)[:size])
        return path

    def guard_log(self):
        try:
            with open(os.path.join(self.state, "guard.log")) as f:
                return f.read()
        except FileNotFoundError:
            return ""


class GuardTests(Base):
    def test_agent_without_model_blocked(self):
        rc, err = self.guard({"description": "x", "prompt": "y"}, tool="Agent")
        self.assertEqual(rc, 2)
        self.assertIn("[guard:agentmodel]", err)
        self.assertIn("fable for judgment deliverables", err)
        self.assertNotIn("user's word", err)

    def test_agent_with_model_allowed(self):
        self.assertEqual(self.guard({"description": "x", "model": "sonnet"}, tool="Agent")[0], 0)

    def test_agent_fork_allowed(self):
        self.assertEqual(self.guard({"description": "x", "subagent_type": "fork"}, tool="Agent")[0], 0)

    def test_large_text_without_limit_blocked(self):
        path = self.make_file("big.txt", 5000)
        rc, err = self.guard({"file_path": path})
        self.assertEqual(rc, 2)
        self.assertIn("[guard:readsize]", err)
        self.assertIn("too large to read whole", err)
        self.assertNotIn("no output ceiling", err)

    def test_large_text_with_limit_allowed(self):
        path = self.make_file("big.txt", 5000)
        self.assertEqual(self.guard({"file_path": path, "limit": 50})[0], 0)

    def test_large_image_allowed(self):
        path = self.make_file("big.png", 5000)
        self.assertEqual(self.guard({"file_path": path})[0], 0)

    def test_pdf_without_pages_blocked(self):
        path = self.make_file("doc.pdf", 100)
        rc, err = self.guard({"file_path": path})
        self.assertEqual(rc, 2)
        self.assertIn("[guard:pdf]", err)
        self.assertNotIn("PDF Tools", err)

    def test_large_pdf_with_pages_allowed(self):
        path = self.make_file("big.pdf", 5000)
        rc, err = self.guard({"file_path": path, "pages": "1-3"})
        self.assertEqual(rc, 0, err)

    def test_pdf_page_ranges_not_rereads(self):
        path = self.make_file("big.pdf", 5000)
        self.assertEqual(self.guard({"file_path": path, "pages": "1-3"})[0], 0)
        self.assertEqual(self.guard({"file_path": path, "pages": "4-6"})[0], 0)
        self.assertEqual(self.guard({"file_path": path, "pages": "1-3"})[0], 0)

    def test_reread_blocked_then_grace_retry_allowed(self):
        path = self.make_file("small.txt", 100)
        self.assertEqual(self.guard({"file_path": path})[0], 0)
        rc, err = self.guard({"file_path": path})
        self.assertEqual(rc, 2)
        self.assertIn("[guard:reread]", err)
        self.assertEqual(self.guard({"file_path": path})[0], 0)  # identical retry inside the grace window

    def test_reread_after_change_allowed(self):
        path = self.make_file("small.txt", 100)
        self.assertEqual(self.guard({"file_path": path})[0], 0)
        st = os.stat(path)
        os.utime(path, (st.st_atime, st.st_mtime + 5))
        self.assertEqual(self.guard({"file_path": path})[0], 0)

    def test_bounded_reread_allowed(self):
        path = self.make_file("small.txt", 100)
        self.assertEqual(self.guard({"file_path": path})[0], 0)
        self.assertEqual(self.guard({"file_path": path, "offset": 1, "limit": 5})[0], 0)

    def test_parallel_reads_keep_all_state(self):
        paths = [self.make_file(f"p/f{i}.txt", 10) for i in range(16)]
        procs = [subprocess.Popen([sys.executable, os.path.join(self.hookdir, "guard.py")],
                                  stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                  text=True, env=self.env) for _ in paths]
        for pr, path in zip(procs, paths):
            pr.stdin.write(self.payload("Read", {"file_path": path}))
            pr.stdin.close()
        for pr in procs:
            self.assertEqual(pr.wait(timeout=30), 0)
            pr.stdout.close()
            pr.stderr.close()
        with open(os.path.join(self.state, "reread-sess1.json")) as f:
            state = json.load(f)
        self.assertEqual(sorted(state), sorted(paths))
        self.assertEqual(glob.glob(os.path.join(self.state, ".reread-tmp-*")), [])

    def test_reread_lock_failure_fails_open(self):
        os.makedirs(os.path.join(self.state, "reread.lock"))  # a directory: open() for append fails
        path = self.make_file("small.txt", 100)
        self.assertEqual(self.guard({"file_path": path})[0], 0)
        self.assertEqual(self.guard({"file_path": path})[0], 0)

    def test_reread_unsaved_state_fails_open(self):
        path = self.make_file("small.txt", 100)
        self.assertEqual(self.guard({"file_path": path})[0], 0)  # first read: state saved
        os.chmod(self.state, 0o555)  # state dir read-only: the denial cannot be persisted
        try:
            rc, err = self.guard({"file_path": path})
        finally:
            os.chmod(self.state, 0o755)
        self.assertEqual(rc, 0, err)
        with open(os.path.join(self.state, "reread-sess1.json")) as f:
            self.assertIsNone(json.load(f)[path]["denied_ts"])
        self.assertEqual(self.guard({"file_path": path})[0], 2)  # writable again: normal block

    def test_reread_unsafe_session_id_skips_check(self):
        path = self.make_file("small.txt", 100)

        def read(session):
            body = json.dumps({"tool_name": "Read", "tool_input": {"file_path": path}, "session_id": session})
            return self.run_script("guard.py", body).returncode

        for sid in ("../evil", "a/b", "x.y"):
            self.assertEqual(read(sid), 0)
            self.assertEqual(read(sid), 0)
        names = os.listdir(self.state) if os.path.isdir(self.state) else []
        self.assertFalse([n for n in names if n.startswith("reread-")], names)
        self.assertFalse(os.path.exists(os.path.join(self.home, ".claude", "hooks", "evil.json")))
        self.assertEqual(read("good-1"), 0)
        self.assertEqual(read("good-1"), 2)  # a clean session id without a transcript is still checked

    def test_taskoutput_read_blocked(self):
        rc, err = self.guard({"file_path": os.path.join(self.tmp, "tasks", "x.output")})
        self.assertEqual(rc, 2)
        self.assertIn("[guard:taskoutput]", err)
        self.assertIn("Do not poll", err)
        self.assertNotIn("run_in_background", err)

    def test_taskoutput_bash_blocked(self):
        rc, _ = self.guard({"command": "tail -5 /private/tmp/x/tasks/abc.output"}, tool="Bash")
        self.assertEqual(rc, 2)

    def test_malformed_stdin_fails_open(self):
        for bad in ("", "not json", "{\"tool_name\": "):
            p = self.run_script("guard.py", bad)
            self.assertEqual(p.returncode, 0, bad)

    def test_malformed_config_fails_open_and_logs(self):
        self.write_conf(None, raw="{ this is not json")
        path = self.make_file("doc.pdf", 100)
        rc, err = self.guard({"file_path": path})  # pdf is "warn" in DEFAULTS
        self.assertEqual(rc, 0, err)
        self.assertIn("CONFIG guard.json could not be read", self.guard_log())

    def test_exempt_path_is_a_path_prefix(self):
        conf = dict(CONF, exempt_paths=["/tmp/a/foo"])
        self.write_conf(conf)
        self.assertEqual(self.guard({"file_path": "/tmp/a/foo/x.pdf"})[0], 0)
        self.assertEqual(self.guard({"file_path": "/tmp/a/foobar.pdf"})[0], 2)
        self.assertEqual(self.guard({"file_path": "/tmp/a/foobar/x.pdf"})[0], 2)
        conf = dict(CONF, exempt_paths=["/tmp/a/foo/"])
        self.write_conf(conf)
        self.assertEqual(self.guard({"file_path": "/tmp/a/foo/x.pdf"})[0], 0)
        self.assertEqual(self.guard({"file_path": "/tmp/a/foobar.pdf"})[0], 2)


class ContextGuardTests(Base):
    def transcript(self, ctx):
        path = os.path.join(self.tmp, "t.jsonl")
        with open(path, "w") as f:
            f.write(json.dumps({"type": "assistant", "message": {"usage": {"input_tokens": ctx}}}) + "\n")
        return path

    def test_unsafe_session_id_skips_state(self):
        t = self.transcript(450000)
        for sid in ("../evil", "a/b", "", None, 123):
            p = self.run_script("context_guard.py", json.dumps({"session_id": sid, "transcript_path": t}))
            self.assertEqual(p.returncode, 0)
            self.assertEqual(p.stdout, "")
        self.assertEqual(glob.glob(os.path.join(self.home, "**", "*.json"), recursive=True), [])

    def test_safe_session_id_nudges_and_keeps_state(self):
        t = self.transcript(450000)
        p = self.run_script("context_guard.py", json.dumps({"session_id": "abc-123_x", "transcript_path": t}))
        self.assertEqual(p.returncode, 0)
        self.assertIn("[context-guard] FYI", p.stdout)
        self.assertTrue(os.path.exists(os.path.join(self.state, "context-abc-123_x.json")))
        p = self.run_script("context_guard.py", json.dumps({"session_id": "abc-123_x", "transcript_path": t}))
        self.assertEqual(p.stdout, "")  # same band: silent

    def test_malformed_stdin_fails_open(self):
        self.assertEqual(self.run_script("context_guard.py", "nope").returncode, 0)


class InstallerTests(Base):
    def settings_path(self):
        return os.path.join(self.home, ".claude", "settings.json")

    def install(self, *args, hookdir=None):
        hookdir = hookdir or self.hookdir
        p = subprocess.run([sys.executable, os.path.join(hookdir, "install.py"), *args],
                           capture_output=True, text=True, env=self.env, timeout=30)
        self.assertEqual(p.returncode, 0, p.stderr)
        return p.stdout

    def settings(self):
        with open(self.settings_path()) as f:
            return json.load(f)

    def commands(self, s, event):
        return [h["command"] for e in s.get("hooks", {}).get(event, []) for h in e.get("hooks", [])]

    def seed(self, obj):
        os.makedirs(os.path.dirname(self.settings_path()), exist_ok=True)
        with open(self.settings_path(), "w") as f:
            json.dump(obj, f)
        os.chmod(self.settings_path(), 0o600)

    def test_fresh_home_creates_settings(self):
        out = self.install()
        self.assertIn("no backup", out)
        s = self.settings()
        pre, ups = self.commands(s, "PreToolUse"), self.commands(s, "UserPromptSubmit")
        self.assertEqual(len(pre), 1)
        self.assertEqual(len(ups), 1)
        self.assertIn(os.path.join(self.hookdir, "guard.py"), pre[0])
        self.assertIn(os.path.join(self.hookdir, "context_guard.py"), ups[0])
        self.assertEqual(s["hooks"]["PreToolUse"][0]["matcher"], ".*")
        self.assertEqual(glob.glob(self.settings_path() + ".backup.*"), [])
        self.assertEqual(stat.S_IMODE(os.stat(self.settings_path()).st_mode), 0o644)

    def test_reinstall_no_duplicates_and_backs_up(self):
        self.install()
        out = self.install()
        self.assertIn("backup at", out)
        s = self.settings()
        self.assertEqual(len(self.commands(s, "PreToolUse")), 1)
        self.assertEqual(len(self.commands(s, "UserPromptSubmit")), 1)
        self.assertEqual(len(s["hooks"]["UserPromptSubmit"]), 1)
        self.assertEqual(len(glob.glob(self.settings_path() + ".backup.*")), 1)
        self.assertEqual(glob.glob(os.path.join(self.home, ".claude", ".settings.*")), [])

    def test_remove_leaves_nothing_empty(self):
        self.install()
        self.install("--remove")
        s = self.settings()
        self.assertNotIn("PreToolUse", s.get("hooks", {}))
        self.assertNotIn("UserPromptSubmit", s.get("hooks", {}))
        self.assertEqual(s.get("hooks", {}), {})

    def test_remove_without_settings_is_noop(self):
        out = self.install("--remove")
        self.assertIn("nothing to remove", out)
        self.assertFalse(os.path.exists(self.settings_path()))

    def test_unrelated_preserved_and_stale_replaced(self):
        self.seed({
            "permissions": {"allow": ["Bash(ls:*)"]},
            "hooks": {
                "PreToolUse": [
                    {"matcher": "Bash", "hooks": [{"type": "command", "command": "echo pre"}]},
                    {"matcher": ".*", "hooks": [{"type": "command", "command": "python3 /old/path/hooks/guard.py", "timeout": 10}]},
                ],
                "UserPromptSubmit": [{"hooks": [
                    {"type": "command", "command": "echo ups"},
                    {"type": "command", "command": "python3 /old/path/hooks/context_guard.py", "timeout": 10},
                ]}],
            },
        })
        self.install()
        s = self.settings()
        pre, ups = self.commands(s, "PreToolUse"), self.commands(s, "UserPromptSubmit")
        self.assertEqual(s["permissions"], {"allow": ["Bash(ls:*)"]})
        self.assertIn("echo pre", pre)
        self.assertIn("echo ups", ups)
        self.assertEqual(len(pre), 2)
        self.assertEqual(len(ups), 2)
        self.assertFalse(any("/old/path" in c for c in pre + ups))
        self.assertEqual(stat.S_IMODE(os.stat(self.settings_path()).st_mode), 0o600)
        self.install()
        s = self.settings()
        self.assertEqual(len(self.commands(s, "PreToolUse")), 2)
        self.assertEqual(len(self.commands(s, "UserPromptSubmit")), 2)
        self.install("--remove")
        s = self.settings()
        self.assertEqual(s["hooks"]["PreToolUse"], [{"matcher": "Bash", "hooks": [{"type": "command", "command": "echo pre"}]}])
        self.assertEqual(s["hooks"]["UserPromptSubmit"], [{"hooks": [{"type": "command", "command": "echo ups"}]}])

    def test_matchers_keep_guard_and_context_apart(self):
        spec = importlib.util.spec_from_file_location("install_under_test", os.path.join(SRC, "install.py"))
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)  # import only: main() is not called
        self.assertTrue(mod.GUARD_RE.search("python3 /x/hooks/guard.py"))
        self.assertTrue(mod.GUARD_RE.search(mod.GUARD))
        self.assertFalse(mod.GUARD_RE.search("python3 /x/hooks/context_guard.py"))
        self.assertFalse(mod.GUARD_RE.search(mod.CTX))
        self.assertFalse(mod.GUARD_RE.search("python3 /x/myguard.py"))
        self.assertTrue(mod.CTX_RE.search("python3 /x/hooks/context_guard.py"))
        self.assertFalse(mod.CTX_RE.search("python3 /x/hooks/guard.py"))

    def sh(self, command, stdin="{}"):
        return subprocess.run(["sh", "-c", command], input=stdin, capture_output=True, text=True,
                              env=self.env, timeout=30).returncode

    def test_installed_command_missing_script_exits_0(self):
        self.install()
        s = self.settings()
        os.remove(os.path.join(self.hookdir, "guard.py"))
        os.remove(os.path.join(self.hookdir, "context_guard.py"))
        self.assertEqual(self.sh(self.commands(s, "PreToolUse")[0]), 0)
        self.assertEqual(self.sh(self.commands(s, "UserPromptSubmit")[0]), 0)
        shutil.rmtree(self.hookdir)  # whole checkout gone
        self.assertEqual(self.sh(self.commands(s, "PreToolUse")[0]), 0)

    def test_installed_command_space_path_keeps_exit_2(self):
        spaced = os.path.join(self.tmp, "dir with space", "it's hooks")
        os.makedirs(spaced)
        shutil.copy2(os.path.join(SRC, "install.py"), spaced)
        with open(os.path.join(spaced, "guard.py"), "w") as f:
            f.write("import json, sys\njson.load(sys.stdin)\nsys.exit(2)\n")
        self.install(hookdir=spaced)
        s = self.settings()
        guard_cmd = self.commands(s, "PreToolUse")[0]
        self.assertEqual(self.sh(guard_cmd, stdin='{"tool_name": "Read"}'), 2)
        self.assertNotEqual(self.sh(guard_cmd, stdin="not json"), 2)  # stdin reaches the script
        self.assertEqual(self.sh(self.commands(s, "UserPromptSubmit")[0]), 0)  # context_guard.py absent

    def test_installed_real_guard_runs_via_sh(self):
        self.install()
        cmd = self.commands(self.settings(), "PreToolUse")[0]
        self.assertEqual(self.sh(cmd, stdin=self.payload("Agent", {"description": "x"})), 2)
        self.assertEqual(self.sh(cmd, stdin=self.payload("Agent", {"description": "x", "model": "opus"})), 0)


if __name__ == "__main__":
    unittest.main()
