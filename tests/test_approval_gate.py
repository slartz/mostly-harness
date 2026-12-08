"""Tests for the approval gate (PreToolUse hook). Stdlib only, Python 3.9.

The hook runs as a subprocess with HOME pointed at a temp dir; transcripts are temp .jsonl
files with timestamps relative to now.
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
GATE = os.path.abspath(os.path.join(HERE, "..", "hooks", "approval", "approve_gate.py"))
SID = "sess-1234_abcd"
COMMS = "python3 /x/skills/agentcomms/scripts/comms.py"
OWNER_CMD = COMMS + ' owner S1 --agent claude --open 0 --summary "relay" --approve push --target abc1234'
FLAG_SPELLINGS = ["--ap", "--app", "--appr", "--appro", "--approv", "--approve"]


def spelled_cmds(keyword="push"):
    cmds = []
    for flag in FLAG_SPELLINGS:
        for sep in (" ", "="):
            cmds.append(OWNER_CMD.replace("--approve push", flag + sep + keyword))
    return cmds


def ts(delta=timedelta()):
    return (datetime.now(timezone.utc) + delta).strftime("%Y-%m-%dT%H:%M:%S.123Z")


def user(text="approve push", kind="human", delta=timedelta(), pid="prompt-1", content=None):
    rec = {"type": "user", "promptId": pid, "timestamp": ts(delta),
           "message": {"role": "user", "content": text if content is None else content}}
    if kind is not None:
        rec["origin"] = {"kind": kind}
    return rec


def queued(text="approve push", kind="human", delta=timedelta()):
    att = {"type": "queued_command", "prompt": text, "timestamp": ts(delta)}
    if kind is not None:
        att["origin"] = {"kind": kind}
    return {"type": "attachment", "timestamp": ts(delta), "attachment": att}


def tool_result():
    return {"type": "user", "timestamp": ts(), "origin": {"kind": "human"},
            "message": {"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": "t1", "content": "approve commit"}]}}


class GateTest(unittest.TestCase):
    def setUp(self):
        self.tmp = os.path.realpath(tempfile.mkdtemp(prefix="gatetest-"))
        self.home = os.path.join(self.tmp, "home")
        os.makedirs(self.home)
        self.logfile = os.path.join(self.home, ".claude", "hooks", "state", "approval.log")
        self.transcript = os.path.join(self.tmp, "transcript.jsonl")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def write(self, records):
        with open(self.transcript, "w") as f:
            for r in records:
                f.write((r if isinstance(r, str) else json.dumps(r)) + "\n")

    def run_gate(self, command=OWNER_CMD, tool="Bash", raw=None, **extra):
        if raw is None:
            data = {"session_id": SID, "transcript_path": self.transcript, "cwd": self.tmp,
                    "hook_event_name": "PreToolUse", "tool_name": tool,
                    "tool_input": {"command": command}}
            data.update(extra)
            raw = json.dumps(data).encode()
        env = dict(os.environ, HOME=self.home)
        return subprocess.run([sys.executable, GATE], input=raw, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, env=env, timeout=30)

    def log_lines(self):
        try:
            with open(self.logfile) as f:
                return f.read().splitlines()
        except FileNotFoundError:
            return []

    def assert_allowed(self, p):
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(p.stdout, b"")
        self.assertEqual(p.stderr, b"")

    def assert_blocked(self, p, fragment=None):
        self.assertEqual(p.returncode, 2, p.stderr)
        err = p.stderr.decode()
        self.assertTrue(err.startswith("[approval-gate] "), err)
        self.assertEqual(err.count("\n"), 1)
        if fragment:
            self.assertIn(fragment, err)

    def assert_untouched(self, p):
        self.assert_allowed(p)
        self.assertEqual(self.log_lines(), [])

    # commands that are not gated

    def test_not_gated(self):
        self.write([user("ok")])
        heredoc = (COMMS + " post S1 --agent claude --body-file - <<'EOF'\n"
                   "Please run --approve push owner when ready.\nEOF\necho done")
        cases = [
            ("Read", OWNER_CMD),
            ("Bash", "ls -la"),
            ("Bash", "gh pr review 12 --approve"),
            ("Bash", heredoc),
            ("Bash", heredoc.replace("<<'EOF'", "<<EOF")),
            ("Bash", heredoc.replace("<<'EOF'", '<<"EOF"')),
            ("Bash", heredoc.replace("<<'EOF'", "<<-EOF").replace("\nEOF\n", "\n\t\tEOF\n")),
            ("Bash", COMMS + ' post S1 --agent claude --summary "relay --approve push later"'),
            ("Bash", "gh pr review 12 --approve --body ok"),
            ("Bash", "terraform apply -auto-approve"),
            ("Bash", "chown owner f && tool --apply push"),
            ("Bash", COMMS + " owner S1 --agent claude --approver push --target x"),
            ("Bash", COMMS + " owner S1 --agent claude --a push --target x"),
            ("Bash", COMMS + ' post S1 --agent claude --summary "relay --ap push later"'),
        ]
        for tool, cmd in cases:
            with self.subTest(cmd=cmd):
                self.assert_untouched(self.run_gate(cmd, tool=tool))

    def test_non_string_command_and_garbage_stdin(self):
        self.assert_untouched(self.run_gate(None))
        for raw in [b"", b"not json", b"[]", b"\xff\xfe\x00", b'{"tool_name": "Bash"}',
                    b'{"tool_name": "Bash", "tool_input": "x"}']:
            with self.subTest(raw=raw):
                self.assert_untouched(self.run_gate(raw=raw))

    # allowed

    def test_allowed_variants(self):
        cmds = [
            OWNER_CMD,
            '$C owner S1 --agent claude --approve push --target x',
            OWNER_CMD.replace("--approve push", "--approve=push"),
            OWNER_CMD + " && echo sent",
            OWNER_CMD.replace("--approve push", "--approve push --approve push"),
        ]
        for text in ["approve push", "Approve push \U0001F642", "  APPROVE   PUSH!  "]:
            self.write([user("hello", delta=timedelta(minutes=-5)), user(text)])
            for cmd in cmds:
                with self.subTest(text=text, cmd=cmd):
                    self.assert_allowed(self.run_gate(cmd))

    def test_allowed_with_text_list_content(self):
        self.write([user(content=[{"type": "image", "source": {}},
                                  {"type": "text", "text": "approve push"}])])
        self.assert_allowed(self.run_gate())

    def test_non_human_events_after_approval_are_ignored(self):
        self.write([
            user("approve push"),
            user("approve commit", kind="task-notification"),
            user("approve commit", kind="peer"),
            user("This session is being continued", kind=None),
            tool_result(),
            queued("approve commit", kind="peer"),
            {"type": "assistant", "message": {"content": "approve commit"}},
            "not json at all",
        ])
        self.assert_allowed(self.run_gate())

    def test_queued_command_human(self):
        self.write([user("something else", delta=timedelta(minutes=-2)), queued("approve push")])
        self.assert_allowed(self.run_gate())

    def test_queued_command_falls_back_to_record_timestamp(self):
        rec = queued("approve push")
        del rec["attachment"]["timestamp"]
        self.write([rec])
        self.assert_allowed(self.run_gate())

    def test_allow_logs_one_line_without_command(self):
        self.write([user("approve push", pid="prompt-77")])
        self.assert_allowed(self.run_gate())
        lines = self.log_lines()
        self.assertEqual(len(lines), 1)
        self.assertIn("gate allowed keyword=push session=%s prompt=prompt-77" % SID, lines[0])
        self.assertNotIn("comms.py", lines[0])
        self.assertNotIn("abc1234", lines[0])

    # blocked

    def test_blocked_other_text(self):
        for text in ["don't approve push yet", "approve push and commit", "ok", "approve\npush"]:
            with self.subTest(text=text):
                self.write([user(text)])
                self.assert_blocked(self.run_gate(), 'is not "approve push"')

    def test_blocked_later_human_message(self):
        self.write([user("approve push", delta=timedelta(minutes=-3)), user("thanks")])
        self.assert_blocked(self.run_gate(), 'is not "approve push"')

    def test_blocked_keyword_mismatch(self):
        self.write([user("approve commit")])
        self.assert_blocked(self.run_gate(), 'is not "approve push"')

    def test_blocked_non_human_origin(self):
        for kind in ["task-notification", "peer", None]:
            with self.subTest(kind=kind):
                self.write([user("approve push", kind=kind)])
                self.assert_blocked(self.run_gate(), "no typed message found")

    def test_blocked_queued_non_human(self):
        self.write([user("ok", delta=timedelta(minutes=-1)), queued("approve push", kind="peer")])
        self.assert_blocked(self.run_gate(), 'is not "approve push"')

    def test_blocked_too_old(self):
        self.write([user("approve push", delta=timedelta(minutes=-31))])
        self.assert_blocked(self.run_gate(), "more than 30 minutes old")

    def test_blocked_bad_timestamp(self):
        for value in [None, "yesterday", ts(timedelta(minutes=5))]:
            with self.subTest(value=value):
                rec = user("approve push")
                if value is None:
                    del rec["timestamp"]
                else:
                    rec["timestamp"] = value
                self.write([rec])
                self.assert_blocked(self.run_gate(), "[approval-gate] ")

    def test_blocked_no_transcript(self):
        self.assert_blocked(self.run_gate(), "no typed message found")
        self.assert_blocked(self.run_gate(transcript_path=None), "no typed message found")
        self.assert_blocked(self.run_gate(transcript_path=""), "no typed message found")

    def test_blocked_subagent(self):
        self.write([user("approve push")])
        self.assert_blocked(self.run_gate(agent_id="agent-9"), "not by a subagent")

    def test_blocked_non_literal_keyword(self):
        self.write([user("approve push")])
        cmds = [
            COMMS + ' owner S1 --approve "$K" --target x',
            COMMS + " owner S1 --target x --approve",
            COMMS + " owner S1 --approve --target x",
            COMMS + " owner S1 --approve= --target x",
            COMMS + " owner S1 --approve push, --target x",
            COMMS + " owner S1 --approve Push --target x",
        ]
        for cmd in cmds:
            with self.subTest(cmd=cmd):
                self.assert_blocked(self.run_gate(cmd), "literally")

    def test_every_flag_spelling_is_gated(self):
        cmds = spelled_cmds()
        self.assertEqual(len(cmds), 12)
        for text in ["looks good, but hold off on pushing for now", "approve commit"]:
            self.write([user(text)])
            for cmd in cmds:
                with self.subTest(text=text, cmd=cmd):
                    self.assert_blocked(self.run_gate(cmd), 'is not "approve push"')
        self.write([user("ok", delta=timedelta(minutes=-5)), user("approve push")])
        for cmd in cmds:
            with self.subTest(cmd=cmd):
                self.assert_allowed(self.run_gate(cmd))

    def test_abbreviated_flag_needs_literal_keyword(self):
        self.write([user("approve push")])
        for cmd in spelled_cmds('"$K"') + spelled_cmds("Push") + [COMMS + " owner S1 --target x --appr",
                                                                  COMMS + " owner S1 --ap= --target x"]:
            with self.subTest(cmd=cmd):
                self.assert_blocked(self.run_gate(cmd), "literally")

    def test_blocked_two_keywords(self):
        self.write([user("approve push")])
        cmd = OWNER_CMD.replace("--approve push", "--approve push,commit")
        self.assert_blocked(self.run_gate(cmd), 'is not "approve commit"')

    def test_blocked_approval_outside_last_2mb(self):
        filler = json.dumps({"type": "assistant", "text": "x" * 1000})
        self.write([user("approve push")] + [filler] * 2200)
        self.assert_blocked(self.run_gate(), "no typed message found")

    def test_flag_split_by_quoting_still_gated(self):
        self.write([user("ok")])
        for flag in ("--a''pprove", '--a""pprove', "-''-approve", '"--appr"ove', "'--approve'",
                     "--a\\pprove", "\\--approve", "--a\\\npprove", "--appro\\\nve"):
            cmd = OWNER_CMD.replace("--approve", flag)
            self.assertNotEqual(cmd, OWNER_CMD)
            with self.subTest(cmd=cmd):
                self.assert_blocked(self.run_gate(cmd), 'is not "approve push"')
        cmd = OWNER_CMD.replace("comms.py", "comms''.py").replace("--approve", "--a''pprove")
        self.assert_blocked(self.run_gate(cmd), 'is not "approve push"')
        self.write([user("approve push")])
        self.assert_allowed(self.run_gate(OWNER_CMD.replace("--approve", "--a''pprove")))

    def test_fake_heredoc_inside_quotes_still_gated(self):
        self.write([user("ok")])
        cmd = 'echo "<<EOF"\n' + OWNER_CMD + "\nEOF"
        self.assert_blocked(self.run_gate(cmd), 'is not "approve push"')

    def test_expanding_heredoc_body_still_gated(self):
        self.write([user("ok")])
        cmd = "cat <<EOF\n$(" + OWNER_CMD + ")\nEOF"
        self.assert_blocked(self.run_gate(cmd), 'is not "approve push"')

    def test_nested_shell_string_gated(self):
        inner = COMMS + " owner S1 --agent claude --approve push --target x"
        cmds = ['bash -c "%s"' % inner, "sh -c '%s'" % inner, 'zsh -lc "%s"' % inner,
                'eval "%s"' % inner, "bash -c \"sh -c '%s'\"" % inner]
        for text in ["ok", "approve commit"]:
            self.write([user(text)])
            for cmd in cmds:
                with self.subTest(text=text, cmd=cmd):
                    self.assert_blocked(self.run_gate(cmd), 'is not "approve push"')
        self.write([user("ok", delta=timedelta(minutes=-5)), user("approve push")])
        for cmd in cmds:
            with self.subTest(cmd=cmd):
                self.assert_allowed(self.run_gate(cmd))
        self.assertTrue(all("gate allowed keyword=push " in line for line in self.log_lines()[-len(cmds):]))

    def test_mention_inside_message_not_gated(self):
        self.write([user("ok")])
        msg = COMMS + ' post S1 --agent claude --summary "we discussed --approve push"'
        for cmd in (msg, "bash -c '%s'" % msg):
            with self.subTest(cmd=cmd):
                self.assert_untouched(self.run_gate(cmd))

    def test_arithmetic_shift_is_not_a_heredoc(self):
        self.write([user("ok")])
        self.assert_blocked(self.run_gate("echo $((1<<2))\n" + OWNER_CMD), 'is not "approve push"')

    def test_unterminated_heredoc_body_still_gated(self):
        self.write([user("ok")])
        for opener in ("cat <<'EOF'\n", "cat <<EOF\n"):
            with self.subTest(opener=opener):
                self.assert_blocked(self.run_gate(opener + OWNER_CMD), 'is not "approve push"')

    def test_terminated_quoted_heredoc_with_relay_not_gated(self):
        self.write([user("ok")])
        cmd = COMMS + " post S1 --agent claude --body-file - <<'EOF'\n" + OWNER_CMD + "\nEOF\necho done"
        self.assert_untouched(self.run_gate(cmd))

    def test_block_logs_one_line_without_command(self):
        self.write([user("ok")])
        self.assert_blocked(self.run_gate())
        lines = self.log_lines()
        self.assertEqual(len(lines), 1)
        self.assertIn("gate blocked keyword=push reason=mismatch", lines[0])
        self.assertNotIn("comms.py", lines[0])
        self.assertNotIn("abc1234", lines[0])


if __name__ == "__main__":
    unittest.main()
