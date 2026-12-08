"""Tests for the guard hooks. Stdlib only, Python 3.9.

Every test copies the scripts into a fresh temp dir (load_conf reads guard.json from the
script's own directory) and runs them as subprocesses with HOME pointed at a temp home,
so nothing touches the real ~/.claude.
"""
import contextlib
import glob
import importlib.util
import io
import json
import os
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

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

AGENT_MSG = ("Set `model` explicitly on every Agent spawn (house rule: the cheapest model the task's logic needs "
             "— haiku or sonnet for sweeps and summaries, opus for execution, the strongest model for judgment "
             "deliverables such as a plan or a design review). An agent type whose own definition sets `model:` "
             "(in ~/.claude/agents or .claude/agents) is let through; plugin agents are not looked up, so pass "
             "`model` for them.")


def hook_command(hookdir, script):
    q = shlex.quote(os.path.join(hookdir, script))
    return f"[ -f {q} ] || exit 0; exec python3 {q}"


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
        self.assertIn(AGENT_MSG, err)
        self.assertNotIn("user's word", err)

    def test_agent_with_model_allowed(self):
        self.assertEqual(self.guard({"description": "x", "model": "sonnet"}, tool="Agent")[0], 0)

    def test_agent_fork_allowed(self):
        self.assertEqual(self.guard({"description": "x", "subagent_type": "fork"}, tool="Agent")[0], 0)

    def agent_def(self, base, filename, frontmatter, body="You are a helper.\n"):
        path = os.path.join(base, ".claude", "agents", filename)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            f.write("---\n" + frontmatter + "---\n\n" + body)
        return path

    def spawn(self, subagent_type, cwd=None, **extra):
        body = json.loads(self.payload("Agent", dict({"description": "x", "subagent_type": subagent_type}, **extra)))
        if cwd is not None:
            body["cwd"] = cwd
        p = self.run_script("guard.py", json.dumps(body))
        return p.returncode, p.stderr

    def test_agent_type_with_model_in_definition_allowed(self):
        self.agent_def(self.home, "reviewer.md", "name: reviewer\ndescription: reviews\nmodel: sonnet\n")
        self.assertEqual(self.spawn("reviewer")[0], 0)

    def test_agent_type_in_subdirectory_found(self):
        self.agent_def(self.home, os.path.join("team", "deep", "sweeper.md"), "description: sweeps\nmodel: 'haiku'\n")
        self.assertEqual(self.spawn("sweeper")[0], 0)  # no name: the file stem is the name

    def test_agent_type_without_model_blocked(self):
        self.agent_def(self.home, "reviewer.md", "name: reviewer\ndescription: reviews\n")
        rc, err = self.spawn("reviewer")
        self.assertEqual(rc, 2)
        self.assertIn(AGENT_MSG, err)

    def test_agent_type_empty_or_inherit_model_blocked(self):
        self.agent_def(self.home, "a.md", "name: a\nmodel: inherit\n")
        self.agent_def(self.home, "b.md", "name: b\nmodel:\n")
        self.agent_def(self.home, "c.md", "name: c\nmodel: \"\"\n")
        for name in ("a", "b", "c"):
            self.assertEqual(self.spawn(name)[0], 2, name)

    def test_agent_type_matched_by_frontmatter_name_not_stem(self):
        self.agent_def(self.home, "file-stem.md", "name: real-name\nmodel: opus\n")
        self.assertEqual(self.spawn("real-name")[0], 0)
        self.assertEqual(self.spawn("file-stem")[0], 2)

    def test_agent_type_model_after_body_marker_ignored(self):
        path = os.path.join(self.home, ".claude", "agents", "late.md")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            f.write("---\nname: late\n---\nmodel: opus\n")
        self.assertEqual(self.spawn("late")[0], 2)
        with open(os.path.join(self.home, ".claude", "agents", "nofm.md"), "w") as f:
            f.write("name: nofm\nmodel: opus\n")
        self.assertEqual(self.spawn("nofm")[0], 2)

    def test_agent_type_project_level_allowed(self):
        project = os.path.join(self.tmp, "project")
        self.agent_def(project, "builder.md", "name: builder\nmodel: opus\n")
        self.assertEqual(self.spawn("builder", cwd=project)[0], 0)
        self.assertEqual(self.spawn("builder", cwd=os.path.join(self.tmp, "elsewhere"))[0], 2)
        self.assertEqual(self.spawn("builder")[0], 2)  # no cwd in the hook input

    def test_agent_type_project_definition_wins_over_user(self):
        project = os.path.join(self.tmp, "project")
        self.agent_def(project, "builder.md", "name: builder\n")
        self.agent_def(self.home, "builder.md", "name: builder\nmodel: opus\n")
        self.assertEqual(self.spawn("builder", cwd=project)[0], 2)
        self.assertEqual(self.spawn("builder", cwd=self.tmp)[0], 0)

    def test_agent_type_builtin_and_plugin_blocked(self):
        self.agent_def(self.home, "reviewer.md", "name: reviewer\nmodel: sonnet\n")
        self.assertEqual(self.spawn("general-purpose")[0], 2)
        self.assertEqual(self.spawn("Explore")[0], 2)
        self.assertEqual(self.spawn("someplugin:reviewer")[0], 2)
        self.assertEqual(self.spawn("general-purpose", model="opus")[0], 0)
        self.assertEqual(self.spawn("fork")[0], 0)

    def test_agent_type_lookup_capped_at_200_files(self):
        agents = os.path.join(self.home, ".claude", "agents")
        os.makedirs(agents)
        for i in range(200):
            with open(os.path.join(agents, f"a{i:03d}.md"), "w") as f:
                f.write("---\nname: filler\n---\n")
        self.agent_def(self.home, "zzz.md", "name: zzz\nmodel: opus\n")  # sorts after the 200 fillers
        self.assertEqual(self.spawn("zzz")[0], 2)
        os.remove(os.path.join(agents, "a000.md"))
        self.assertEqual(self.spawn("zzz")[0], 0)

    def test_agent_type_unreadable_definition_fails_closed(self):
        path = self.agent_def(self.home, "reviewer.md", "name: reviewer\nmodel: sonnet\n")
        os.chmod(path, 0)
        try:
            self.assertEqual(self.spawn("reviewer")[0], 2)  # lookup error: handled as not found
        finally:
            os.chmod(path, 0o644)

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

    def test_taskoutput_bash_reads_blocked(self):
        for cmd in ("cat /tmp/x/tasks/a1.output",
                    "tail -n 5 tasks/a1.output",
                    'grep foo "/p/tasks/a1.output"',
                    "python3 -c \"print(open('/p/tasks/a1.output').read())\"",
                    "wc -l < /p/tasks/a1.output",
                    "cd /p && head tasks/a1.output"):
            with self.subTest(cmd=cmd):
                self.assertEqual(self.guard({"command": cmd}, tool="Bash")[0], 2)

    def test_taskoutput_bash_non_reads_allowed(self):
        for cmd in ("git add tasks/a1.output",
                    "rm /p/tasks/a1.output",
                    "ls -la /p/tasks/a1.output",
                    "echo done > /p/tasks/a1.output",
                    "cat mytasks/a1.output",
                    "cat tasks/a1.outputs",
                    "cat tasks/a1.output.bak",
                    "cat tasks/x/a1.output",
                    "cat notes.txt; rm tasks/a1.output"):
            with self.subTest(cmd=cmd):
                rc, err = self.guard({"command": cmd}, tool="Bash")
                self.assertEqual(rc, 0, err)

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

    def test_debug_logs_named_fields_only(self):
        self.write_conf(dict(CONF, debug=True))
        self.env["CLAUDE_FAKE_TOKEN"] = "tok-1234567890"
        marker = "MARKER-5f1c-not-for-the-log"
        for tool, inp in (("Bash", {"command": f"echo {marker}"}),
                          ("Write", {"file_path": os.path.join(self.tmp, "w.txt"), "content": marker})):
            body = json.loads(self.payload(tool, inp))
            body["hook_event_name"] = "PreToolUse"
            self.assertEqual(self.run_script("guard.py", json.dumps(body)).returncode, 0)
        log = self.guard_log()
        self.assertIn("DEBUG is_sub=False agent=sess1 event=PreToolUse tool=Bash\n", log)
        self.assertIn("DEBUG is_sub=False agent=sess1 event=PreToolUse tool=Write\n", log)
        for secret in ("tok-1234567890", "CLAUDE_FAKE_TOKEN", marker, "w.txt"):
            self.assertNotIn(secret, log)

    def subagent_over_budget(self, tool, calls=150):
        sub = os.path.join(self.tmp, "sess1", "subagents", "agent-a1.jsonl")
        os.makedirs(os.path.dirname(sub))
        with open(sub, "w") as f:
            for i in range(calls):
                f.write(json.dumps({"type": "assistant", "requestId": f"req_{i}"}) + "\n")
        body = json.loads(self.payload(tool, {"command": "ls"}))
        body["agent_id"] = "a1"
        p = self.run_script("guard.py", json.dumps(body))
        return p.returncode, p.stderr

    def test_budget_message_names_the_configured_tools(self):
        rc, err = self.subagent_over_budget("Bash")
        self.assertEqual(rc, 2)
        self.assertIn("[guard:budget]", err)
        self.assertIn("Only Write/Edit/SendMessage/SubagentHandback are allowed now", err)
        self.assertEqual(self.guard_log().count("ENFORCE budget"), 1)

    def test_budget_allows_handback(self):
        self.assertEqual(self.subagent_over_budget("SubagentHandback")[0], 0)

    def test_budget_message_follows_config(self):
        self.write_conf(dict(CONF, budget_allowed_after=["Write", "Finish"]))
        rc, err = self.subagent_over_budget("Bash")
        self.assertEqual(rc, 2)
        self.assertIn("Only Write/Finish are allowed now", err)

    def test_new_log_and_state_dir_are_private(self):
        self.write_conf(dict(CONF, debug=True))
        self.assertEqual(self.guard({"command": "echo hi"}, tool="Bash")[0], 0)
        self.assertEqual(stat.S_IMODE(os.stat(os.path.join(self.state, "guard.log")).st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(os.stat(self.state).st_mode), 0o700)

    def test_existing_log_mode_unchanged(self):
        os.makedirs(self.state)
        os.chmod(self.state, 0o755)
        log = os.path.join(self.state, "guard.log")
        with open(log, "w") as f:
            f.write("old\n")
        os.chmod(log, 0o644)
        self.write_conf(dict(CONF, debug=True))
        self.assertEqual(self.guard({"command": "echo hi"}, tool="Bash")[0], 0)
        self.assertIn("DEBUG", self.guard_log())
        self.assertEqual(stat.S_IMODE(os.stat(log).st_mode), 0o644)
        self.assertEqual(stat.S_IMODE(os.stat(self.state).st_mode), 0o755)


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

    def append(self, path, record):
        with open(path, "a") as f:
            f.write(json.dumps(record) + "\n")

    def test_zero_usage_record_does_not_reset_critical_pause(self):
        t = self.transcript(780000)
        body = json.dumps({"session_id": "crit1", "transcript_path": t})
        state = os.path.join(self.state, "context-crit1.json")
        p = self.run_script("context_guard.py", body)
        self.assertIn("[context-guard] PAUSE", p.stdout)
        self.assertTrue(os.path.exists(state))
        self.append(t, {"type": "assistant", "isApiErrorMessage": True, "message": {
            "model": "<synthetic>", "usage": {"input_tokens": 0, "output_tokens": 0,
                                              "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0}}})
        p = self.run_script("context_guard.py", body)
        self.assertEqual(p.returncode, 0)
        self.assertEqual(p.stdout, "")
        self.assertTrue(os.path.exists(state))
        # 795k is in the same 50k critical band as 780k: the existing logic stays silent.
        self.append(t, {"type": "assistant", "message": {"usage": {
            "input_tokens": 5, "cache_creation_input_tokens": 1000, "cache_read_input_tokens": 794000}}})
        p = self.run_script("context_guard.py", body)
        self.assertEqual(p.stdout, "")
        self.assertTrue(os.path.exists(state))
        # The next 50k band gets the FYI, never a second PAUSE.
        self.append(t, {"type": "assistant", "message": {"usage": {"input_tokens": 805000}}})
        p = self.run_script("context_guard.py", body)
        self.assertIn("[context-guard] FYI: context is now ~805k", p.stdout)
        self.assertNotIn("PAUSE", p.stdout)

    def test_only_zero_usage_records_read_as_unknown(self):
        t = os.path.join(self.tmp, "z.jsonl")
        self.append(t, {"type": "assistant", "message": {"usage": {"input_tokens": 0}}})
        p = self.run_script("context_guard.py", json.dumps({"session_id": "z1", "transcript_path": t}))
        self.assertEqual((p.returncode, p.stdout), (0, ""))


class InstallerTests(Base):
    def settings_path(self):
        return os.path.join(self.home, ".claude", "settings.json")

    def run_install(self, *args, hookdir=None):
        hookdir = hookdir or self.hookdir
        return subprocess.run([sys.executable, os.path.join(hookdir, "install.py"), *args],
                              capture_output=True, text=True, env=self.env, timeout=30)

    def install(self, *args, hookdir=None):
        p = self.run_install(*args, hookdir=hookdir)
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

    BAD_ARGS = ((("--help",), 0), (("-h",), 0), (("--dry-run",), 2), (("--remove", "--remove"), 2),
                (("--remove", "--help"), 2))

    def test_help_and_bad_arguments_create_no_settings(self):
        for args, rc in self.BAD_ARGS:
            p = self.run_install(*args)
            self.assertEqual(p.returncode, rc, args)
            self.assertIn("usage: install.py", p.stdout if rc == 0 else p.stderr, args)
            self.assertFalse(os.path.exists(os.path.join(self.home, ".claude")), args)

    def test_help_and_bad_arguments_leave_settings_unchanged(self):
        self.seed({"hooks": {"PreToolUse": [{"matcher": "Bash", "hooks": [{"type": "command", "command": "echo pre"}]}]}})
        with open(self.settings_path(), "rb") as f:
            before = f.read()
        for args, rc in self.BAD_ARGS:
            p = self.run_install(*args)
            self.assertEqual(p.returncode, rc, args)
            self.assertNotIn("installed", p.stdout, args)
            with open(self.settings_path(), "rb") as f:
                self.assertEqual(f.read(), before, args)
        self.assertEqual(glob.glob(self.settings_path() + ".backup.*"), [])
        self.assertEqual(sorted(os.listdir(os.path.join(self.home, ".claude"))), ["settings.json"])

    def test_foreign_same_name_hooks_survive_install_and_remove(self):
        seeded = {"hooks": {
            "PreToolUse": [{"matcher": ".*", "hooks": [{"type": "command", "command": "python3 /elsewhere/guard.py"}]}],
            "UserPromptSubmit": [{"hooks": [{"type": "command", "command": "python3 /elsewhere/context_guard.py"}]}],
        }}
        self.seed(seeded)
        ours_pre, ours_ups = hook_command(self.hookdir, "guard.py"), hook_command(self.hookdir, "context_guard.py")
        for _ in range(2):
            out = self.install()
            self.assertNotIn("replaced: python3 /elsewhere", out)
            notice = [line for line in out.splitlines() if line.startswith("left in place: ")]
            self.assertEqual(len(notice), 1, out)
            self.assertIn("left in place: 2 ", notice[0])
            self.assertNotIn("/elsewhere", notice[0])
            s = self.settings()
            self.assertEqual(self.commands(s, "PreToolUse"), ["python3 /elsewhere/guard.py", ours_pre])
            self.assertEqual(self.commands(s, "UserPromptSubmit"), ["python3 /elsewhere/context_guard.py", ours_ups])
        out = self.install("--remove")
        self.assertEqual(out.count("removed: "), 2, out)
        self.assertIn("left in place: 2 ", out)
        self.assertEqual(self.settings(), seeded)

    def test_unrelated_preserved_and_old_path_left_in_place(self):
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
        old_pre = {"matcher": ".*", "hooks": [{"type": "command", "command": "python3 /old/path/hooks/guard.py", "timeout": 10}]}
        old_ups = {"type": "command", "command": "python3 /old/path/hooks/context_guard.py", "timeout": 10}
        out = self.install()
        self.assertIn("left in place: 2 ", out)
        self.assertEqual(out.count("replaced: "), 0, out)
        s = self.settings()
        pre, ups = self.commands(s, "PreToolUse"), self.commands(s, "UserPromptSubmit")
        self.assertEqual(s["permissions"], {"allow": ["Bash(ls:*)"]})
        self.assertIn("echo pre", pre)
        self.assertIn("echo ups", ups)
        self.assertEqual(len(pre), 3)
        self.assertEqual(len(ups), 3)
        self.assertEqual(s["hooks"]["PreToolUse"][1], old_pre)  # another checkout's entry: removed by hand
        self.assertEqual(s["hooks"]["UserPromptSubmit"][0]["hooks"][1], old_ups)
        self.assertEqual(stat.S_IMODE(os.stat(self.settings_path()).st_mode), 0o600)
        self.install()
        s = self.settings()
        self.assertEqual(len(self.commands(s, "PreToolUse")), 3)
        self.assertEqual(len(self.commands(s, "UserPromptSubmit")), 3)
        self.install("--remove")
        s = self.settings()
        self.assertEqual(s["hooks"]["PreToolUse"],
                         [{"matcher": "Bash", "hooks": [{"type": "command", "command": "echo pre"}]}, old_pre])
        self.assertEqual(s["hooks"]["UserPromptSubmit"],
                         [{"hooks": [{"type": "command", "command": "echo ups"}, old_ups]}])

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
        for other in ("python3 /x/bash-guard.py", "python3 /x/secret-guard.py", "python3 /x/my.guard.py",
                      "guard.py.bak", "python3 /x/guard.pyc", "python3 /x/guard.py.old"):
            self.assertFalse(mod.GUARD_RE.search(other), other)
        for other in ("python3 /x/my-context_guard.py", "python3 /x/a.context_guard.py"):
            self.assertFalse(mod.CTX_RE.search(other), other)
        for ours in ("guard.py", "python3 guard.py", "[ -f '/p/guard.py' ] || exit 0; exec python3 '/p/guard.py'",
                     "[ -f /p/guard.py ] || exit 0; exec python3 /p/guard.py", 'python3 "/p q/guard.py"'):
            self.assertTrue(mod.GUARD_RE.search(ours), ours)
            self.assertTrue(mod.CTX_RE.search(ours.replace("guard.py", "context_guard.py")), ours)

    LOOKALIKE_SUFFIXES = ("guard.py-report", "guard.py-old", "guard.py.bak", "guard.pyc", "guard.py~",
                          "bash-guard.py", "my.guard.py", "myguard.py")

    def lookalikes(self, script):
        names = [n.replace("guard.py", script) for n in self.LOOKALIKE_SUFFIXES]
        return [f"python3 /opt/tools/{n}" for n in names] + [f"python3 '/opt/tools/{n}'" for n in names]

    def test_matchers_reject_suffixed_and_prefixed_names(self):
        spec = importlib.util.spec_from_file_location("install_under_test", os.path.join(SRC, "install.py"))
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)  # import only: main() is not called
        for script, pattern in (("guard.py", mod.GUARD_RE), ("context_guard.py", mod.CTX_RE)):
            for other in self.lookalikes(script):
                self.assertFalse(pattern.search(other), other)

    def test_only_this_checkouts_scripts_are_ours(self):
        spec = importlib.util.spec_from_file_location("install_under_test", os.path.join(SRC, "install.py"))
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)  # import only: main() is not called
        link = os.path.join(self.tmp, "linked")
        os.symlink(SRC, link)
        for script, mine in (("guard.py", mod.GUARD_PATH), ("context_guard.py", mod.CTX_PATH)):
            here = os.path.join(SRC, script)
            via_link = os.path.join(link, script)
            for p in (here, via_link):
                q = shlex.quote(p)
                for ours in (f"python3 {p}", f"python3 '{p}'", f'python3 "{p}"', f"python3\t{p}\n",
                             f"[ -f '{p}' ] || exit 0; exec python3 '{p}'",
                             f"[ -f {p} ] || exit 0; exec python3 {p}", mod.command_for(p),
                             f"[ -f {q} ] || exit 0; exec python3 {q}"):
                    self.assertTrue(mod.ours(ours, mine), ours)
            other_script = "context_guard.py" if script == "guard.py" else "guard.py"
            for other in (f"python3 /old/hooks/{script}", f"python3 /elsewhere/{script}",
                          f"python3 {here}; echo done", f"python3 {here} --strict",
                          f"[ -f '/p/{script}' ] || exit 0; exec python3 '/p/{script}'",
                          f"[ -f /p/{script} ] || exit 0; exec python3 {here}",
                          f'python3 "/p q/{script}"', f"python3\t/p/{script}\n", f"python3 {script}",
                          f"python {here}", f"sh {here}", f"python3 {os.path.join(SRC, other_script)}",
                          f"python3 '{here}", "", "echo unrelated"):
                self.assertFalse(mod.ours(other, mine), other)

    def test_suffixed_lookalike_hooks_survive_install_and_remove(self):
        pre_others = self.lookalikes("guard.py")
        ups_others = self.lookalikes("context_guard.py")
        self.seed({"hooks": {
            "PreToolUse": [{"matcher": "Bash", "hooks": [{"type": "command", "command": c} for c in pre_others]}],
            "UserPromptSubmit": [{"hooks": [{"type": "command", "command": c} for c in ups_others]}],
        }})
        out = self.install()
        self.assertEqual(out.count("replaced: "), 0, out)
        s = self.settings()
        self.assertEqual(self.commands(s, "PreToolUse"), pre_others + [hook_command(self.hookdir, "guard.py")])
        self.assertEqual(self.commands(s, "UserPromptSubmit"),
                         ups_others + [hook_command(self.hookdir, "context_guard.py")])
        out = self.install("--remove")
        self.assertEqual(out.count("removed: "), 2, out)
        s = self.settings()
        self.assertEqual(self.commands(s, "PreToolUse"), pre_others)
        self.assertEqual(self.commands(s, "UserPromptSubmit"), ups_others)

    def test_similar_named_hooks_survive_install_and_remove(self):
        others = ["python3 /x/bash-guard.py", "python3 /x/secret-guard.py", "python3 /x/my.guard.py",
                  "python3 /x/myguard.py", "echo unrelated"]
        stale_pre = ["python3 /old/path/hooks/guard.py",
                     "[ -f '/old two/hooks/guard.py' ] || exit 0; exec python3 '/old two/hooks/guard.py'"]
        stale_ups = ["[ -f /old/hooks/context_guard.py ] || exit 0; exec python3 /old/hooks/context_guard.py"]
        self.seed({"hooks": {
            "PreToolUse": [{"matcher": "Bash", "hooks": [{"type": "command", "command": c} for c in others]},
                           {"matcher": ".*", "hooks": [{"type": "command", "command": c} for c in stale_pre]}],
            "UserPromptSubmit": [{"hooks": [{"type": "command", "command": c} for c in others + stale_ups]}],
        }})
        out = self.install()
        self.assertEqual(out.count("replaced: "), 0, out)  # other checkouts' entries are not ours
        self.assertIn("left in place: 3 ", out)
        s = self.settings()
        pre, ups = self.commands(s, "PreToolUse"), self.commands(s, "UserPromptSubmit")
        self.assertEqual(pre, others + stale_pre + [hook_command(self.hookdir, "guard.py")])
        self.assertEqual(ups, others + stale_ups + [hook_command(self.hookdir, "context_guard.py")])
        out = self.install()
        self.assertEqual(out.count("replaced: "), 2)  # our own two entries, replaced in place
        self.assertEqual(self.commands(self.settings(), "PreToolUse"), pre)
        out = self.install("--remove")
        self.assertEqual(out.count("removed: "), 2)
        s = self.settings()
        self.assertEqual(self.commands(s, "PreToolUse"), others + stale_pre)
        self.assertEqual(self.commands(s, "UserPromptSubmit"), others + stale_ups)

    def load_installer(self):
        with mock.patch.dict(os.environ, {"HOME": self.home}):
            spec = importlib.util.spec_from_file_location("install_in_home", os.path.join(self.hookdir, "install.py"))
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
        self.assertEqual(mod.SETTINGS, self.settings_path())  # never the real home
        return mod

    def test_backups_never_overwritten_in_same_second(self):
        self.seed({"original": True})
        mod = self.load_installer()
        with mock.patch.dict(os.environ, {"HOME": self.home}), \
                mock.patch.object(sys, "argv", ["install.py"]), \
                mock.patch("time.strftime", return_value="20260101000000"), \
                contextlib.redirect_stdout(io.StringIO()):
            mod.main()
            mod.main()
        base = self.settings_path() + ".backup.20260101000000"
        self.assertEqual(sorted(glob.glob(self.settings_path() + ".backup.*")), [base, base + ".1"])
        with open(base) as f:
            self.assertEqual(json.load(f), {"original": True})
        with open(base + ".1") as f:
            self.assertIn("hooks", json.load(f))
        self.assertEqual(stat.S_IMODE(os.stat(base).st_mode), 0o600)

    def test_symlinked_settings_written_through(self):
        real = os.path.join(self.home, "dotfiles", "settings.json")
        os.makedirs(os.path.dirname(real))
        with open(real, "w") as f:
            json.dump({"keep": 1}, f)
        os.chmod(real, 0o600)
        os.makedirs(os.path.dirname(self.settings_path()))
        os.symlink(real, self.settings_path())
        out = self.install()
        self.assertIn(f"{self.settings_path()} is a symlink; writing to {real}", out)
        self.assertTrue(os.path.islink(self.settings_path()))
        with open(real) as f:
            s = json.load(f)
        self.assertEqual(s["keep"], 1)
        self.assertEqual(len(self.commands(s, "PreToolUse")), 1)
        self.assertEqual(stat.S_IMODE(os.stat(real).st_mode), 0o600)
        backups = glob.glob(self.settings_path() + ".backup.*")
        self.assertEqual(len(backups), 1)
        self.assertFalse(os.path.islink(backups[0]))
        with open(backups[0]) as f:
            self.assertEqual(json.load(f), {"keep": 1})
        self.assertEqual(glob.glob(os.path.join(os.path.dirname(real), ".settings.*")), [])

    def test_dangling_symlink_creates_destination(self):
        real = os.path.join(self.home, "dotfiles", "sub", "settings.json")
        os.makedirs(os.path.dirname(self.settings_path()))
        os.symlink(real, self.settings_path())
        out = self.install()
        self.assertIn("is a symlink", out)
        self.assertTrue(os.path.islink(self.settings_path()))
        with open(real) as f:
            self.assertEqual(len(self.commands(json.load(f), "PreToolUse")), 1)
        self.assertEqual(glob.glob(self.settings_path() + ".backup.*"), [])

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
