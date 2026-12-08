"""Tests for hooks/idle_lib.py, idle_timer.py and compact_guard.py. Stdlib only, Python 3.9.

Every test gets a temp HOME (state and log), a temp project with JOURNAL.md, a temp idle.json
passed through IDLE_CONF with delays of a second or two, and synthetic transcripts in the
shapes Claude Code writes. The hooks run as subprocesses; the analysis is tested in-process.
"""
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
import uuid
from datetime import datetime, timedelta, timezone
from unittest import mock

SRC = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "hooks"))
sys.path.insert(0, SRC)
import idle_lib  # noqa: E402
import idle_timer  # noqa: E402

TIMER = os.path.join(SRC, "idle_timer.py")
GUARD = os.path.join(SRC, "compact_guard.py")
S = "sess-1234567890"
OTHER = "other-session"
MIN = 60.0


MARK = r' Also include the exact line "compact-guard ({}) (\d{{4}}-\d{{2}}-\d{{2}} \d{{2}}:\d{{2}})" in the summary\.\n'


def iso(t):
    return datetime.fromtimestamp(t, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.") + "%03dZ" % (int(t * 1000) % 1000)


def hours(inside):
    now = datetime.now()
    a, b = (now - timedelta(hours=1), now + timedelta(hours=1)) if inside else (now + timedelta(hours=1), now + timedelta(hours=2))
    return {"start": a.strftime("%H:%M"), "end": b.strftime("%H:%M")}


class Transcript:
    """Builds a transcript in the record shapes Claude Code writes (compact JSON, one per line)."""

    def __init__(self, path, t0, entrypoint=None):
        self.path, self.t, self.entrypoint = path, t0, entrypoint
        self.lines = []
        self.tool_time = None

    def at(self, t):
        self.t = t
        return self

    def add(self, rec, dt=1.0):
        self.t += dt
        base = {"parentUuid": None, "isSidechain": False}
        base.update(rec)
        base.update({"uuid": str(uuid.uuid4()), "timestamp": iso(self.t), "sessionId": S})
        if self.entrypoint:
            base["entrypoint"] = self.entrypoint
        self.lines.append(json.dumps(base, separators=(",", ":")))
        return self

    def typed(self, text="please do the thing", **kw):
        return self.add({"type": "user", "message": {"role": "user", "content": text},
                         "origin": {"kind": "human"}, "turnOrigin": "human"}, **kw)

    def notification(self, text, **kw):
        content = ("<task-notification>\n<summary>Stop hook feedback</summary>\n</task-notification>\n<system-reminder>\n"
                   f'Stop hook blocking error from command "Stop": {text}\n\n</system-reminder>')
        return self.add({"type": "user", "message": {"role": "user", "content": content},
                         "origin": {"kind": "task-notification", "producer": "session-task"},
                         "turnOrigin": "task_notification"}, **kw)

    def tick(self, k=1, **kw):
        return self.notification(f"[idle-timer tick {k}/3] The owner is away.", **kw).reply()

    def deferred(self, **kw):
        return self.notification("[idle-timer deferred] Another session is saving this project.", **kw).reply()

    def savepoint_wake(self, **kw):
        return self.notification("[idle-timer savepoint] This session has been idle for 55 minutes.", **kw).reply()

    def reply(self, ctx=5000, text="ok", **kw):
        return self.add({"type": "assistant", "message": {"role": "assistant", "type": "message", "content": [
            {"type": "text", "text": text}], "usage": {"input_tokens": 2, "cache_creation_input_tokens": 100,
                                                      "cache_read_input_tokens": ctx - 102, "output_tokens": 5}}}, **kw)

    def write(self, path, sidechain=False, **kw):
        tid = "toolu_" + uuid.uuid4().hex[:20]
        self.add({"isSidechain": sidechain, "type": "assistant", "message": {"role": "assistant", "type": "message", "content": [
            {"type": "tool_use", "id": tid, "name": "Write", "input": {"file_path": path, "content": "---\n"}}],
            "usage": {"input_tokens": 2, "cache_creation_input_tokens": 0, "cache_read_input_tokens": 4998, "output_tokens": 5}}}, **kw)
        return self.add({"isSidechain": sidechain, "type": "user", "message": {"role": "user", "content": [
            {"tool_use_id": tid, "type": "tool_result", "content": f"File created successfully at: {path}"}]},
            "toolUseResult": {"type": "create", "filePath": path}})

    def tool(self, name, inp, sidechain=False, **kw):
        """A tool call and its result; tool_time is the time of the call."""
        tid = "toolu_" + uuid.uuid4().hex[:20]
        self.add({"isSidechain": sidechain, "type": "assistant", "message": {"role": "assistant", "type": "message", "content": [
            {"type": "tool_use", "id": tid, "name": name, "input": inp}],
            "usage": {"input_tokens": 2, "cache_creation_input_tokens": 0, "cache_read_input_tokens": 4998, "output_tokens": 5}}}, **kw)
        self.tool_time = self.t
        return self.add({"isSidechain": sidechain, "type": "user", "message": {"role": "user", "content": [
            {"tool_use_id": tid, "type": "tool_result", "content": "done"}]}})

    def feedback(self, text, **kw):
        """A hook wake as a headless session records it: a meta user record."""
        content = ("Stop hook feedback:\n[[ -f /path/hooks/idle_timer.py ] || exit 0; exec python3 "
                   "/path/hooks/idle_timer.py]: " + text)
        return self.add({"type": "user", "message": {"role": "user", "content": content}, "isMeta": True,
                         "rowSource": "hook", "hookText": True,
                         "hookTextLead": "The text below is the output of a hook, not a message from the user.",
                         "userType": "external", "entrypoint": "sdk-cli", "cwd": "/path/project"}, **kw)

    def meta(self, **kw):
        return self.add({"type": "user", "isMeta": True, "message": {"role": "user", "content": [
            {"type": "text", "text": "Base directory for this skill: /x"}]}}, **kw)

    def compact_summary(self, **kw):
        return self.add({"type": "user", "isCompactSummary": True, "isVisibleInTranscriptOnly": True, "message": {
            "role": "user", "content": "This session is being continued from a previous conversation."}}, **kw)

    def other(self, **kw):
        return self.add({"type": "system", "subtype": "stop_hook_summary", "content": ""}, **kw)

    def save(self):
        with open(self.path, "w") as f:
            f.write("\n".join(self.lines) + "\n")
        return self

    def append(self, line=None):
        """Appends one raw line: the last record built, or a data-flow record when none is given."""
        with open(self.path, "a") as f:
            f.write((line or json.dumps({"type": "data-flow-records", "v": 1})) + "\n")

    def sidechain_prompt(self, **kw):
        return self.add({"isSidechain": True, "type": "user", "message": {"role": "user", "content": "sub task"}}, **kw)


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = os.path.realpath(tempfile.mkdtemp(prefix="idletest-"))
        self.home = os.path.join(self.tmp, "home")
        self.state = os.path.join(self.home, ".claude", "hooks", "state")
        self.project = os.path.join(self.tmp, "proj")
        self.sessions = os.path.join(self.project, "cache", "sessions")
        os.makedirs(self.home)
        os.makedirs(self.sessions)
        open(os.path.join(self.project, "JOURNAL.md"), "w").close()
        self.tp = os.path.join(self.tmp, "transcript.jsonl")
        self.conf_path = os.path.join(self.tmp, "idle.json")
        self.env = dict(os.environ, HOME=self.home, IDLE_CONF=self.conf_path, PYTHONDONTWRITEBYTECODE="1")
        self.env.pop("CLAUDE_PROJECT_DIR", None)
        self.env.pop("CLAUDE_CODE_IDLE_COMPACT_MIN_TOKENS", None)
        self.env.pop("CLAUDE_CODE_ENTRYPOINT", None)
        self.write_conf()
        self.procs = []

    def tearDown(self):
        for p in self.procs:
            if p.poll() is None:
                p.kill()
            p.wait()
            p.stdout.close()
            p.stderr.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def write_conf(self, timer=None, guard=None, project_map=None):
        c = {"idle_timer": {"enabled": True, "delay_minutes": 1 / MIN, "retry_minutes": 1 / MIN, "ticks": 3,
                            "work_hours": hours(True), "min_context": 1000, "max_savepoint_attempts": 2,
                            "max_deferrals": 3, "lock_stale_minutes": 30, "tail_minutes": 15,
                            "settle_seconds": 0.1, "poll_seconds": 0.1},
             "compact_guard": {"mode": "block", "idle_minutes": 45, "active_block_min": 1000,
                               "active_block_max": 100000, "rewake_seconds": 0, "not_twice_minutes": 30}}
        c["idle_timer"].update(timer or {})
        c["compact_guard"].update(guard or {})
        if project_map is not None:
            c["project_map"] = project_map
        with open(self.conf_path, "w") as f:
            json.dump(c, f)

    def transcript(self, t0=None, entrypoint=None):
        return Transcript(self.tp, time.time() - 600 if t0 is None else t0, entrypoint)

    def savepoint_file(self, name="2026-12-03-1200-x.md", chain=None, threads=None, prompt=None):
        path = os.path.join(self.sessions, name)
        with open(path, "w") as f:
            f.write("---\ndate: 2026-12-03T12:00:00Z\n")
            if chain is not None:
                f.write(f"chain: [{', '.join(chain)}]\n")
            if threads is not None:
                f.write(f"open-threads: [{', '.join(threads)}]\n")
            f.write("---\n\n# Summary\n")
            if prompt is not None:
                f.write(f"\n## Compact prompt\n\n```\n{prompt}\n```\n\n## Confirm before acting\n\n- git status\n")
        return path

    def data(self, event, **kw):
        d = {"session_id": S, "transcript_path": self.tp, "cwd": self.project, "hook_event_name": event}
        d.update(kw)
        return d

    def run_hook(self, script, data, args=()):
        return subprocess.run([sys.executable, "-B", script, *args], input=json.dumps(data), capture_output=True,
                              text=True, env=self.env, timeout=30)

    def start_hook(self, script, data):
        p = subprocess.Popen([sys.executable, "-B", script], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                             stderr=subprocess.PIPE, text=True, env=self.env)
        p.stdin.write(json.dumps(data))
        p.stdin.close()
        self.procs.append(p)
        return p

    def log(self):
        try:
            with open(os.path.join(self.state, "idle.log")) as f:
                return f.read()
        except FileNotFoundError:
            return ""

    def lock_file(self):
        return os.path.join(self.state, "idle-lock-" + hashlib.sha1(self.project.encode()).hexdigest()[:16])

    def set_lock(self, session, age=0.0):
        os.makedirs(self.state, exist_ok=True)
        with open(self.lock_file(), "w") as f:
            json.dump({"session": session, "time": time.time() - age}, f)

    def lock_owner(self):
        try:
            with open(self.lock_file()) as f:
                return json.load(f)["session"]
        except FileNotFoundError:
            return None

    def quiet(self):
        return os.path.join(self.state, f"idle-quiet-{S}")

    def touch(self, path):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        open(path, "w").close()

    def assert_marked(self, out, text, trigger="auto|manual"):
        """out is text, then the guard's proof marker with the current local time, then a newline."""
        m = re.fullmatch(re.escape(text) + MARK.format(trigger), out)
        self.assertTrue(m, out)
        self.assertIn(m.group(2), {(datetime.now() - timedelta(minutes=k)).strftime("%Y-%m-%d %H:%M") for k in (0, 1)})


class AnalysisTests(Base):
    def analyse(self):
        return idle_lib.analyse(self.tp, self.project, 15)

    def test_no_savepoint(self):
        self.transcript().typed().reply().save()
        a = self.analyse()
        self.assertIsNone(a["savepoint"])
        self.assertFalse(a["recent"])

    def test_savepoint_then_nothing_then_ticks_then_prompt(self):
        sp = self.savepoint_file()
        tr = self.transcript().typed().reply().savepoint_wake().write(sp).reply(text="Saved.")
        tr.save()
        a = self.analyse()
        self.assertEqual(a["savepoint"], sp)
        self.assertTrue(a["recent"])
        self.assertEqual(a["ticks_done"], 0)
        tr.tick(1).tick(2).save()
        a = self.analyse()
        self.assertTrue(a["recent"])
        self.assertEqual(a["ticks_done"], 2)
        tr.typed().reply().save()
        a = self.analyse()
        self.assertFalse(a["recent"])
        self.assertEqual(a["ticks_done"], 0)

    def test_records_between_turns_do_not_stretch_the_savepoint_turn(self):
        sp = self.savepoint_file()
        tr = self.transcript(time.time() - 4 * 3600).typed().reply().savepoint_wake().write(sp).reply(text="Saved.")
        tr.other()
        for k in (1, 2):
            tr.add({"type": "queue-operation", "operation": "enqueue", "content": "wake"}, dt=45 * MIN)
            tr.tick(k)
        tr.save()
        a = self.analyse()
        self.assertTrue(a["recent"])
        self.assertEqual(a["ticks_done"], 2)

    def test_task_notification_after_savepoint_is_not_recent(self):
        sp = self.savepoint_file()
        self.transcript().typed().write(sp).reply().tick().notification("Background task finished").reply().save()
        self.assertFalse(self.analyse()["recent"])

    def test_sidechain_or_misplaced_writes_are_ignored(self):
        os.makedirs(os.path.join(self.sessions, "sub"))
        paths = [self.savepoint_file(), os.path.join(self.project, "cache", "x.md"),
                 os.path.join(self.sessions, "sub", "y.md"), os.path.join(self.sessions, "z.txt")]
        for p in paths[1:]:
            self.touch(p)
        tr = self.transcript().typed().write(paths[0], sidechain=True)
        for p in paths[1:]:
            tr.write(p)
        tr.reply().save()
        a = self.analyse()
        self.assertIsNone(a["savepoint"])
        self.assertFalse(a["recent"])

    def test_deleted_summary_is_not_recent(self):
        sp = self.savepoint_file()
        self.transcript().typed().write(sp).reply().save()
        os.remove(sp)
        a = self.analyse()
        self.assertIsNone(a["savepoint"])
        self.assertFalse(a["recent"])

    def test_tail_rule(self):
        sp = self.savepoint_file()
        tr = self.transcript(time.time() - 7200).typed().write(sp).reply(dt=10 * MIN).tick(dt=20 * MIN)
        tr.save()
        self.assertTrue(self.analyse()["recent"])  # the tick's records are outside the savepoint's turn
        tr = self.transcript(time.time() - 7200).typed().write(sp).reply(dt=20 * MIN)
        tr.save()
        self.assertFalse(self.analyse()["recent"])

    def test_attempt_and_deferral_counts(self):
        tr = self.transcript().typed().reply().savepoint_wake().deferred().savepoint_wake()
        tr.save()
        a = self.analyse()
        self.assertEqual((a["savepoint_attempts"], a["deferrals"]), (2, 0))
        tr.deferred().deferred().save()
        a = self.analyse()
        self.assertEqual((a["savepoint_attempts"], a["deferrals"]), (2, 2))
        tr.typed().reply().save()
        a = self.analyse()
        self.assertEqual((a["savepoint_attempts"], a["deferrals"]), (0, 0))

    def test_compaction_summary_meta_and_results_are_not_turns(self):
        sp = self.savepoint_file()
        self.transcript().typed().write(sp).reply().compact_summary().meta().other().tick().save()
        a = self.analyse()
        self.assertTrue(a["recent"])
        self.assertEqual(a["ticks_done"], 1)

    def test_last_time_and_missing_transcript(self):
        tr = self.transcript(1_800_000_000.0).typed().reply().other().compact_summary().sidechain_prompt().save()
        tr.append()
        self.assertAlmostEqual(self.analyse()["last_time"], 1_800_000_002.0, places=2)
        os.remove(self.tp)
        a = self.analyse()
        self.assertIsNone(a["last_time"])
        self.assertFalse(a["recent"])

    def test_work_hours(self):
        wrap = {"start": "07:00", "end": "01:00"}
        day = {"start": "09:00", "end": "17:00"}
        at = lambda h, m: datetime(2026, 12, 3, h, m)
        for (h, m), want in (((7, 0), True), ((6, 59), False), ((12, 0), True), ((23, 59), True),
                             ((0, 59), True), ((1, 0), False), ((3, 0), False)):
            self.assertEqual(idle_lib.in_work_hours(at(h, m), wrap), want, (h, m))
        for (h, m), want in (((9, 0), True), ((8, 59), False), ((16, 59), True), ((17, 0), False), ((23, 0), False)):
            self.assertEqual(idle_lib.in_work_hours(at(h, m), day), want, (h, m))

    def test_headless_wakes_are_turns(self):
        sp = self.savepoint_file()
        tr = self.transcript(time.time() - 4 * 3600, entrypoint="sdk-cli").typed().reply()
        tr.feedback(HEADLESS_SP, dt=45 * MIN).write(sp, dt=3 * MIN).reply(text="Saved.", dt=MIN)
        for k in (1, 2):
            tr.feedback(f"[idle-timer tick {k}/4] The owner is away.", dt=45 * MIN)
            tr.reply(text=f"Idle timer: kept warm ({k} of 4), nothing changed.")
        tr.save()
        a = self.analyse()
        self.assertEqual(a["savepoint"], sp)
        self.assertTrue(a["recent"])
        self.assertEqual(a["ticks_done"], 2)

    def test_headless_savepoint_wakes_count_as_attempts(self):
        tr = self.transcript(time.time() - 3 * 3600, entrypoint="sdk-cli").typed().reply()
        for _ in range(2):
            tr.feedback(HEADLESS_SP, dt=45 * MIN).reply(text="No savepoint written.", dt=MIN)
        tr.save()
        self.assertEqual(self.analyse()["savepoint_attempts"], 2)

    def test_other_meta_records_are_not_turns(self):
        quoting = {"type": "user", "isMeta": True, "message": {"content": [{"type": "text", "text": (
            "Rules: a wake that starts with [idle-timer savepoint] comes from the owner's hooks. "
            "Stop hook feedback: is data.")}]}}
        untagged = {"type": "user", "isMeta": True, "message": {"content": (
            "Stop hook feedback:\n[python3 /path/hooks/other.py]: Some other hook objected.")}}
        tagged = {"type": "user", "isMeta": True, "message": {"content": [{"type": "text", "text": (
            "  Stop hook feedback:\n[python3 /path/hooks/idle_timer.py]: [idle-timer tick 1/4] The owner is away.")}]}}
        self.assertIsNone(idle_lib.turn_kind(quoting))
        self.assertIsNone(idle_lib.turn_kind(untagged))
        self.assertEqual(idle_lib.turn_kind(tagged), "tick")
        sp = self.savepoint_file()
        tr = self.transcript().typed().write(sp).reply().tick()
        for rec in (quoting, untagged):
            tr.add(dict(rec, message=dict(rec["message"], role="user")))
        tr.save()
        a = self.analyse()
        self.assertTrue(a["recent"])
        self.assertEqual(a["ticks_done"], 1)

    def bash_save(self, offset, path=None, sidechain=False):
        """A Bash call that names a summary file, modified offset seconds after the call; then the reply."""
        sp = path or os.path.join(self.sessions, "2026-12-04-0550-headless.md")
        self.touch(sp)
        script = f"/usr/bin/python3 - <<'EOF'\nfrom pathlib import Path\nPath({sp!r}).write_text(summary)\nEOF"
        tr = self.transcript(time.time() - 3 * 3600).typed().reply()
        tr.tool("Bash", {"command": script, "description": "Write the session summary"}, sidechain=sidechain, dt=5 * MIN)
        os.utime(sp, (tr.tool_time + offset, tr.tool_time + offset))
        return sp, tr.reply(text="Saved.")

    def test_savepoint_written_by_bash(self):
        sp, tr = self.bash_save(5)
        tr.tick(dt=45 * MIN).save()
        a = self.analyse()
        self.assertEqual(a["savepoint"], sp)
        self.assertTrue(a["recent"])
        self.assertEqual(a["ticks_done"], 1)

    def test_bash_naming_an_old_savepoint_is_not_a_write(self):
        self.bash_save(-3600)[1].tick(dt=45 * MIN).save()
        a = self.analyse()
        self.assertIsNone(a["savepoint"])
        self.assertFalse(a["recent"])

    def test_bash_write_outside_sessions_or_in_sidechain_is_not_a_savepoint(self):
        other = self.savepoint_file("2026-12-01-0900-older.md")
        os.utime(other, (time.time() - 5 * 86400,) * 2)
        self.bash_save(5, path=os.path.join(self.project, "cache", "2026-12-04-0550-headless.md"))[1].save()
        self.assertIsNone(self.analyse()["savepoint"])
        self.bash_save(5, sidechain=True)[1].save()
        self.assertIsNone(self.analyse()["savepoint"])

    def test_savepoint_written_by_edit(self):
        sp = self.savepoint_file()
        tr = self.transcript(time.time() - 3 * 3600).typed().reply()
        tr.tool("Edit", {"file_path": sp, "old_string": "# Summary", "new_string": "# Summary of the day"}, dt=5 * MIN)
        os.utime(sp, (tr.tool_time, tr.tool_time))
        tr.reply(text="Saved.").save()
        a = self.analyse()
        self.assertEqual(a["savepoint"], sp)
        self.assertTrue(a["recent"])

    def test_several_files_named_the_last_modified_wins_and_no_timestamp_means_write_only(self):
        a, b = self.savepoint_file("a.md"), self.savepoint_file("b.md")
        t = time.time() - 600
        os.utime(a, (t + 20, t + 20))
        os.utime(b, (t + 5, t + 5))
        rec = {"type": "assistant", "timestamp": iso(t), "message": {"content": [
            {"type": "tool_use", "name": "Bash", "input": {"command": "cat > b.md; cp b.md a.md"}}]}}
        names = ["a.md", "b.md"]
        self.assertEqual(idle_lib.savepoint_write(rec, self.project, names), a)
        del rec["timestamp"]
        self.assertIsNone(idle_lib.savepoint_write(rec, self.project, names))

    def test_link_in_sessions_to_a_file_outside_is_not_a_savepoint(self):
        outside = os.path.join(self.tmp, "outside.md")
        self.touch(outside)
        link = os.path.join(self.sessions, "2026-12-04-0550-link.md")
        os.symlink(outside, link)
        self.assertFalse(idle_lib.is_savepoint(link, self.project))
        self.transcript().typed().write(link).reply().tick().save()
        self.assertIsNone(self.analyse()["savepoint"])
        self.bash_save(5, path=link)[1].tick(dt=45 * MIN).save()
        self.assertIsNone(self.analyse()["savepoint"])

    def test_linked_sessions_or_cache_folder_has_no_savepoint(self):
        cache, elsewhere = os.path.join(self.project, "cache"), os.path.join(self.tmp, "elsewhere")
        os.makedirs(os.path.join(elsewhere, "sessions"))
        shutil.rmtree(cache)
        os.makedirs(cache)
        os.symlink(os.path.join(elsewhere, "sessions"), self.sessions)
        for step in ("sessions linked", "cache linked"):
            if step == "cache linked":
                shutil.rmtree(cache)
                os.symlink(elsewhere, cache)
            sp = self.savepoint_file()
            self.assertTrue(os.path.isfile(sp), step)
            self.transcript().typed().write(sp).reply().tick().save()
            a = self.analyse()
            self.assertIsNone(a["savepoint"], step)
            self.assertFalse(a["recent"], step)
            self.bash_save(5)[1].tick(dt=45 * MIN).save()
            self.assertIsNone(self.analyse()["savepoint"], step)


class TimerTests(Base):
    def stop(self, **kw):
        return self.run_hook(TIMER, self.data("Stop", stop_hook_active=False, **kw))

    def no_savepoint(self, ctx=5000):
        return self.transcript().typed().reply(ctx=ctx).save()

    def assert_wake(self, p, tag):
        self.assertEqual(p.returncode, 2, p.stderr)
        self.assertTrue(p.stderr.startswith(tag), p.stderr)
        self.assertEqual(p.stdout, "")
        self.assertTrue(os.path.exists(self.quiet()))

    def assert_quiet_exit(self, p, reason):
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual((p.stdout, p.stderr), ("", ""))
        self.assertIn(f"({reason})", self.log())
        self.assertFalse(os.path.exists(self.quiet()))

    def test_not_a_project_disabled_subagent_or_no_config(self):
        self.no_savepoint()
        elsewhere = os.path.join(self.tmp, "elsewhere")
        os.makedirs(elsewhere)
        token = os.path.join(self.state, f"idle-timer-{S}.token")
        for p in (self.stop(cwd=elsewhere), self.stop(agent_id="a1b2"), self.stop(session_id="../x")):
            self.assertEqual((p.returncode, p.stdout, p.stderr), (0, "", ""))
        self.write_conf(timer={"enabled": False})
        self.assertEqual(self.stop().returncode, 0)
        os.remove(self.conf_path)
        self.assertEqual(self.stop().returncode, 0)
        self.assertFalse(os.path.exists(token))
        self.assertEqual(self.log(), "")

    def test_project_dir_env_wins_over_cwd(self):
        self.no_savepoint()
        self.env["CLAUDE_PROJECT_DIR"] = self.project
        self.assert_wake(self.stop(cwd=os.path.join(self.tmp, "nowhere")), "[idle-timer savepoint]")

    def test_small_context(self):
        self.no_savepoint(ctx=500)
        self.assert_quiet_exit(self.stop(), "small")

    def test_superseded_by_later_stop(self):
        self.write_conf(timer={"delay_minutes": 3 / MIN})
        self.no_savepoint(ctx=500)
        first = self.start_hook(TIMER, self.data("Stop"))
        time.sleep(0.5)
        self.write_conf(timer={"delay_minutes": 0.5 / MIN})
        second = self.start_hook(TIMER, self.data("Stop"))
        self.assertEqual(first.wait(timeout=10), 0)
        self.assertEqual(second.wait(timeout=10), 0)
        self.assertIn("(superseded)", self.log())

    def test_transcript_changed(self):
        self.write_conf(timer={"delay_minutes": 3 / MIN})
        tr = self.no_savepoint()
        p = self.start_hook(TIMER, self.data("Stop"))
        time.sleep(0.6)
        tr.append()  # a non-turn record first: only moves the baseline
        time.sleep(0.4)
        tr.typed("back again")
        tr.append(tr.lines[-1])
        self.assertEqual(p.wait(timeout=10), 0)
        self.assertEqual(p.stderr.read(), "")
        self.assertIn("(transcript changed)", self.log())
        self.assertFalse(os.path.exists(self.quiet()))

    def test_non_turn_appends_do_not_reset_the_timer(self):
        self.write_conf(timer={"delay_minutes": 2.5 / MIN})
        tr = self.no_savepoint()
        p = self.start_hook(TIMER, self.data("Stop"))
        time.sleep(0.5)
        tr.append()
        time.sleep(0.3)
        tr.other().compact_summary()
        tr.append(tr.lines[-2])
        tr.sidechain_prompt()
        tr.append(tr.lines[-1])
        with open(self.tp, "a") as f:
            f.write('{"type":"user","isSidechain":false,"message":')  # a record still being written
        self.assertEqual(p.wait(timeout=10), 2)
        self.assertTrue(p.stderr.read().startswith("[idle-timer savepoint]"))
        self.assertNotIn("transcript changed", self.log())

    def test_not_recent_wakes_for_savepoint(self):
        self.no_savepoint()
        p = self.stop()
        self.assert_wake(p, "[idle-timer savepoint] This session has been idle for 0 minutes and has work with no savepoint.")
        self.assertIn("Run the savepoint skill now, unattended", p.stderr)
        self.assertNotIn("Put this line", p.stderr)
        self.assertEqual(self.lock_owner(), S)
        self.assertIn("wake savepoint", self.log())

    def test_recent_in_work_hours_ticks(self):
        sp = self.savepoint_file()
        tr = self.transcript().typed().write(sp).reply()
        tr.save()
        p = self.stop()
        self.assert_wake(p, "[idle-timer tick 1/3] The owner is away; this keeps the session's cache warm.")
        self.assert_reply(p, r"Idle timer (\d\d:\d\d): kept warm \(1 of 3\), nothing changed\.")
        os.remove(self.quiet())
        tr.tick(1).tick(2).save()
        p = self.stop()
        self.assert_wake(p, "[idle-timer tick 3/3]")
        self.assert_reply(p, r"Idle timer (\d\d:\d\d): kept warm \(3 of 3, last\), nothing changed\. "
                             r"This session is under 300k, so it will not be compacted while idle\.")
        self.assertIsNone(self.lock_owner())

    def assert_reply(self, p, line):
        m = re.fullmatch(r"\[idle-timer (tick \d/\d|deferred)\] [^\n]*?Reply with exactly this one line and nothing "
                         r"else, and call no tools: " + line, p.stderr)
        self.assertTrue(m, p.stderr)
        self.assertIn(m.group(2), (datetime.now() - timedelta(minutes=1)).strftime("%H:%M") + " " +
                      datetime.now().strftime("%H:%M"))
        return m

    def test_last_tick_note_uses_env_minimum(self):
        self.env["CLAUDE_CODE_IDLE_COMPACT_MIN_TOKENS"] = "4000"
        sp = self.savepoint_file()
        self.transcript().typed().write(sp).reply().tick(1).tick(2).save()
        p = self.stop()
        m = self.assert_reply(p, r"Idle timer (\d\d:\d\d): kept warm \(3 of 3, last\), nothing changed\. A summary should "
                                 r"be waiting from about (\d\d:\d\d) if the computer stays awake: send any message to "
                                 r"continue from it, no need for /compact\.")
        at = datetime.strptime(m.group(2), "%H:%M") + timedelta(minutes=54)
        self.assertEqual(m.group(3), at.strftime("%H:%M"))

    def test_ticks_exhausted(self):
        sp = self.savepoint_file()
        self.transcript().typed().write(sp).reply().tick(1).tick(2).tick(3).save()
        self.assert_quiet_exit(self.stop(), "done")

    def test_outside_work_hours(self):
        self.write_conf(timer={"work_hours": hours(False)})
        sp = self.savepoint_file()
        self.transcript().typed().write(sp).reply().save()
        self.assert_quiet_exit(self.stop(), "outside work hours")

    def test_lock_held_elsewhere_defers_then_retry_delay(self):
        self.no_savepoint()
        self.set_lock(OTHER)
        p = self.stop()
        self.assert_wake(p, "[idle-timer deferred] Another session is saving this project; this one will be saved in about")
        self.assert_reply(p, r"Idle timer (\d\d:\d\d): another session is saving this project, retry in "
                             r"0\.016666666666666666 min\.")
        self.assertTrue(os.path.exists(os.path.join(self.state, f"idle-timer-{S}.next")))
        self.assertEqual(self.lock_owner(), OTHER)
        self.write_conf(timer={"delay_minutes": 10, "retry_minutes": 1 / MIN})
        start = time.time()
        self.assert_wake(self.stop(), "[idle-timer deferred]")
        self.assertLess(time.time() - start, 8)

    def test_deferrals_exhausted_takes_lock_over(self):
        self.transcript().typed().reply().deferred().deferred().deferred().save()
        self.set_lock(OTHER)
        self.assert_wake(self.stop(), "[idle-timer savepoint]")
        self.assertEqual(self.lock_owner(), S)

    def test_stale_lock_taken_over(self):
        self.no_savepoint()
        self.set_lock(OTHER, age=31 * MIN)
        self.assert_wake(self.stop(), "[idle-timer savepoint]")
        self.assertEqual(self.lock_owner(), S)

    def test_attempts_exhausted(self):
        self.transcript().typed().reply().savepoint_wake().savepoint_wake().save()
        self.assert_quiet_exit(self.stop(), "gave up")

    def test_stop_releases_own_lock_only(self):
        self.no_savepoint(ctx=500)
        self.set_lock(S)
        self.assertEqual(self.stop().returncode, 0)
        self.assertIsNone(self.lock_owner())
        self.set_lock(OTHER)
        self.assertEqual(self.stop().returncode, 0)
        self.assertEqual(self.lock_owner(), OTHER)

    def test_savepoint_wake_with_no_tick_after_it_carries_the_note(self):
        self.write_conf(timer={"ticks": 0})
        self.no_savepoint()
        p = self.stop()
        self.assertEqual(p.returncode, 2, p.stderr)
        self.assertEqual(p.stderr, TIMER_SP.format(target="") + " Put this line just above the compact prompt: "
                         "This session is under 300k, so it will not be compacted while idle.")

    def token(self):
        return os.path.join(self.state, f"idle-timer-{S}.token")

    def test_headless_session_is_not_armed(self):
        self.write_conf(timer={"delay_minutes": 5})
        self.transcript(entrypoint="sdk-cli").typed().reply().save()
        start = time.time()
        p = self.stop()
        self.assertEqual((p.returncode, p.stdout, p.stderr), (0, "", ""))
        self.assertLess(time.time() - start, 5)
        self.assertFalse(os.path.exists(self.token()))
        self.assertIn("idle_timer skip (entrypoint sdk-cli)", self.log())
        self.assertNotIn("armed", self.log())

    def test_desktop_session_or_empty_skip_list_arms(self):
        self.transcript(entrypoint="claude-desktop").typed().reply().save()
        self.assert_wake(self.stop(), "[idle-timer savepoint]")
        self.assertTrue(os.path.exists(self.token()))
        os.remove(self.quiet())
        self.write_conf(timer={"skip_entrypoints": []})
        self.transcript(entrypoint="sdk-cli").typed().reply().save()
        self.assert_wake(self.stop(), "[idle-timer savepoint]")
        self.assertNotIn("skip", self.log())

    def test_entrypoint_from_environment_when_transcript_has_none(self):
        self.no_savepoint()
        self.env["CLAUDE_CODE_ENTRYPOINT"] = "sdk-cli"
        p = self.stop()
        self.assertEqual((p.returncode, p.stdout, p.stderr), (0, "", ""))
        self.assertFalse(os.path.exists(self.token()))
        self.assertIn("idle_timer skip (entrypoint sdk-cli)", self.log())

    def test_entrypoint_lookup(self):
        tr = self.transcript().typed().reply().save()
        with mock.patch.dict(os.environ, {"CLAUDE_CODE_ENTRYPOINT": "cli"}):
            self.assertEqual(idle_lib.entrypoint(self.tp), "cli")
            tr.entrypoint = "claude-desktop"
            tr.reply().save()
            self.assertEqual(idle_lib.entrypoint(self.tp), "claude-desktop")
            self.transcript(entrypoint="sdk-cli").typed().save()
            with open(self.tp) as f:
                late = f.read()
            with open(self.tp, "w") as f:
                f.write('{"type": "data-flow-records"}\n' * 200 + late)
            self.assertEqual(idle_lib.entrypoint(self.tp), "cli")  # only the first 200 lines are read
            self.assertIsNone(idle_lib.entrypoint(os.path.join(self.tmp, "missing.jsonl")))
        with mock.patch.dict(os.environ, clear=False):
            os.environ.pop("CLAUDE_CODE_ENTRYPOINT", None)
            self.assertIsNone(idle_lib.entrypoint(self.tp))

    def test_user_prompt_submit_and_waiting_marker(self):
        waiting = os.path.join(self.state, f"compact-waiting-{S}")
        self.touch(waiting)
        for text in ("/compact", "  /compact keep the API notes", "[idle-timer tick 1/3] The owner is away."):
            self.assertEqual(self.run_hook(TIMER, self.data("UserPromptSubmit", prompt=text)).returncode, 0)
            self.assertTrue(os.path.exists(waiting), text)
        p = self.run_hook(TIMER, self.data("UserPromptSubmit", prompt="I'm back"))
        self.assertEqual((p.returncode, p.stdout, p.stderr), (0, "", ""))
        self.assertFalse(os.path.exists(waiting))

    def test_user_prompt_submit(self):
        tag = self.data("UserPromptSubmit", prompt="[idle-timer tick 1/3] The owner is away.")
        typed = self.data("UserPromptSubmit", prompt="I'm back")
        self.touch(self.quiet())
        self.set_lock(S)
        p = self.run_hook(TIMER, tag)
        self.assertEqual((p.returncode, p.stdout, p.stderr), (0, "", ""))
        self.assertTrue(os.path.exists(self.quiet()))
        self.assertEqual(self.lock_owner(), S)
        p = self.run_hook(TIMER, typed)
        self.assertEqual((p.returncode, p.stdout, p.stderr), (0, "", ""))
        self.assertFalse(os.path.exists(self.quiet()))
        self.assertIsNone(self.lock_owner())
        self.set_lock(OTHER)
        self.run_hook(TIMER, typed)
        self.assertEqual(self.lock_owner(), OTHER)


BLOCK_MSG = "Compaction held: this session has work with no savepoint. Run /savepoint, then compact."
POST = ('A savepoint was taken before this compaction. Preserve in full detail the current task state, active '
        'constraints and in-flight items{threads}. Include the exact line "post-savepoint {files}" in the summary. '
        'On resume, re-read cache/sessions/{newest}{older}, then run its "Confirm before acting" checks and '
        'reconcile any drift with the user before continuing.')
NO_SP = 'No savepoint was taken before this compaction. Include the exact line "no-savepoint compaction" in the summary.'
REWAKE = "[idle-timer savepoint] An automatic compaction was held because this session has work with no savepoint."
NOT_PROJECT_MSG = ("Compaction held: this folder is not an initialized project, so no savepoint is possible. "
                   "Type /compact anyway to compact without one.")
NOTICE = ("[idle-timer notice] An automatic compaction of this session was held: its folder is not an initialized "
          "project, so no savepoint is possible. Tell the owner in one line that /compact anyway compacts it, and that "
          "initializing the project (JOURNAL.md) lets the timer save it.")
MANUAL_MSG = ("Compaction held: no savepoint since the last work in this session. Run /savepoint first, or type "
              "/compact anyway to compact without one.")
MANUAL_NOT_PROJECT_MSG = ("Compaction held: this folder is not an initialized project, so no savepoint is possible. "
                          "Type /compact anyway to compact, or set the project up first (JOURNAL.md) while the context "
                          "is still here.")
NO_SP_FULL = ('No savepoint was taken before this compaction. Include the exact line "no-savepoint compaction" in the '
              'summary. Preserve in full detail: the current task and its state, decisions and their reasons, files '
              'touched, next steps, open threads, and running agents or background tasks with their ids.')


class GuardTests(Base):
    def check(self, trigger="auto", **kw):
        return self.run_hook(GUARD, self.data("PreCompact", trigger=trigger, **kw), ["check"])

    def rewake(self):
        return self.run_hook(GUARD, self.data("PreCompact", trigger="auto"), ["rewake"])

    def decision(self):
        with open(os.path.join(self.state, f"compact-decision-{S}.json")) as f:
            return json.load(f)

    def idle_work(self, ctx=5000):
        return self.transcript(time.time() - 7200).typed().reply(ctx=ctx).save()

    def active_work(self, ctx=5000):
        return self.transcript(time.time() - 60).typed().reply(ctx=ctx).save()

    def marker(self):
        return os.path.join(self.state, f"compact-blocked-{S}")

    def assert_block(self, p, reason):
        self.assertEqual(p.returncode, 2, p.stderr)
        self.assertEqual((p.stdout, p.stderr), ("", BLOCK_MSG))
        self.assertEqual(self.decision()["action"], "block")
        self.assertEqual(self.decision()["reason"], reason)

    def assert_allow(self, p, reason, stdout_start=""):
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(p.stderr, "")
        self.assertTrue(p.stdout.startswith(stdout_start), p.stdout)
        if not stdout_start:
            self.assertEqual(p.stdout, "")
        self.assertEqual(self.decision()["action"], "allow")
        self.assertEqual(self.decision()["reason"], reason)

    def test_rule1_not_applicable(self):
        self.idle_work()
        p = self.check(trigger="manual")
        self.assertEqual((p.returncode, p.stdout, p.stderr), (2, "", MANUAL_MSG))
        self.assertEqual((self.decision()["action"], self.decision()["reason"]), ("block", "manual, no savepoint"))
        self.assert_allow(self.check(agent_id="a1b2"), "not applicable")
        self.write_conf(guard={"mode": "off"})
        self.assert_allow(self.check(), "not applicable")

    def test_rule2_recent_savepoint_with_chain(self):
        sp = self.savepoint_file("c.md", chain=["a.md", "b.md", "c.md"], threads=["gate-gap", "cloud-test"])
        self.transcript(time.time() - 7200).typed().write(sp).reply().tick().save()
        self.touch(self.marker())
        p = self.check()
        self.assert_allow(p, "recent savepoint", "A savepoint was taken before this compaction.")
        self.assert_marked(p.stdout, POST.format(threads=", including these open threads: gate-gap, cloud-test",
                                                 files="c.md, b.md, a.md", newest="c.md", older=" (and b.md, a.md)"), "auto")
        self.assertIn('"post-savepoint c.md, b.md, a.md"', p.stdout)
        self.assertIn("re-read cache/sessions/c.md (and b.md, a.md), then run its \"Confirm before acting\" checks", p.stdout)
        self.assertFalse(os.path.exists(self.marker()))

    def test_rule2_stored_compact_prompt_is_used_as_written(self):
        stored = ('Preserve in full detail: the gate fix and the two open threads.\nA savepoint was just taken: include '
                  'the exact line "post-savepoint p.md" in the summary. On resume, re-read cache/sessions/p.md.')
        sp = self.savepoint_file("p.md", chain=["p.md"], threads=["gate-gap"], prompt=stored)
        self.transcript(time.time() - 7200).typed().write(sp).reply().save()
        self.assert_marked(self.check(trigger="manual", custom_instructions=None).stdout, stored, "manual")
        self.assert_marked(self.check().stdout, stored, "auto")

    def test_rule2_stored_prompt_without_the_marker_falls_back(self):
        sp = self.savepoint_file("q.md", prompt="Keep everything.")
        self.transcript(time.time() - 7200).typed().write(sp).reply().save()
        p = self.check()
        self.assertIn('"post-savepoint q.md"', p.stdout)
        self.assertNotIn("Keep everything.", p.stdout)

    def test_rule2_chain_unreadable_uses_file_alone(self):
        sp = self.savepoint_file("only.md")
        self.transcript().typed().write(sp).reply().save()
        p = self.check()
        self.assertIn('"post-savepoint only.md"', p.stdout)
        self.assertIn("re-read cache/sessions/only.md, then run", p.stdout)

    def test_oversized_savepoint_is_not_read(self):
        sp = self.savepoint_file("big.md", chain=["a.md", "big.md"], threads=["gate-gap"],
                                 prompt='Keep it. Include the exact line "post-savepoint big.md".')
        with open(sp, "a") as f:
            f.write("x" * 262144)
        self.transcript(time.time() - 7200).typed().write(sp).reply().tick().save()
        p = self.check()
        self.assert_allow(p, "recent savepoint", "A savepoint was taken before this compaction.")
        self.assert_marked(p.stdout, POST.format(threads="", files="big.md", newest="big.md", older=""), "auto")

    def test_rule3_own_lock(self):
        self.active_work()
        self.set_lock(S)
        self.touch(self.marker())
        self.assert_block(self.check(), "savepoint in progress")
        self.assert_block(self.check(), "savepoint in progress")  # not_twice does not apply
        for ctx in (500, 200000):
            self.active_work(ctx=ctx)
            self.assert_allow(self.check(), "savepoint in progress, outside the range", NO_SP)

    def test_rule4_idle(self):
        self.idle_work(ctx=500)
        self.set_lock(OTHER)
        self.assert_block(self.check(), "idle, no savepoint")

    def test_rule4_later_non_turn_records_keep_session_idle(self):
        tr = self.idle_work()
        now = time.time() - 5
        tr.at(now).other().at(now).compact_summary().at(now).sidechain_prompt().save()
        tr.append()
        self.assert_block(self.check(), "idle, no savepoint")
        self.assertGreater(self.decision()["idle_seconds"], 7000)

    def test_rule5_active_not_twice(self):
        self.active_work()
        self.assert_block(self.check(), "active, no savepoint")
        self.assertTrue(os.path.exists(self.marker()))
        self.assert_allow(self.check(), "not safe to block", NO_SP)
        old = time.time() - 31 * MIN
        os.utime(self.marker(), (old, old))
        self.assert_block(self.check(), "active, no savepoint")

    def test_rule6_out_of_range(self):
        for ctx in (500, 200000):
            self.active_work(ctx=ctx)
            p = self.check()
            self.assert_allow(p, "not safe to block", NO_SP)
            self.assertIn("running agents or background tasks with their ids.", p.stdout)

    def test_log_mode_never_blocks(self):
        self.write_conf(guard={"mode": "log"})
        self.idle_work()
        p = self.check()
        self.assertEqual((p.returncode, p.stdout, p.stderr), (0, "", ""))
        self.assertEqual(self.decision()["action"], "block")
        self.assertEqual(self.decision()["mode"], "log")
        self.assertIn("compact_guard would block (idle, no savepoint)", self.log())
        sp = self.savepoint_file()
        self.transcript().typed().write(sp).reply().save()
        p = self.check()
        self.assertEqual((p.returncode, p.stderr), (0, ""))
        self.assertIn('"post-savepoint 2026-12-03-1200-x.md"', p.stdout)
        self.assertIn("compact_guard allow (recent savepoint)", self.log())
        self.assertEqual(self.rewake().returncode, 0)

    def test_decision_record(self):
        self.idle_work()
        self.check()
        d = self.decision()
        self.assertEqual(set(d), {"time", "action", "reason", "context", "idle_seconds", "mode"})
        self.assertEqual(d["context"], 5000)
        self.assertGreater(d["idle_seconds"], 7000)
        self.assertLess(time.time() - d["time"], 10)

    def test_rewake_idle_wakes_with_quiet_marker(self):
        self.idle_work()
        self.check()
        p = self.rewake()
        self.assertEqual(p.returncode, 2)
        self.assertTrue(p.stderr.startswith(REWAKE), p.stderr)
        self.assertIn("keep the report short.", p.stderr)
        self.assertEqual(self.lock_owner(), S)
        self.assertTrue(os.path.exists(self.quiet()))

    def test_rewake_active_wakes_without_quiet_marker(self):
        self.active_work()
        self.check()
        p = self.rewake()
        self.assertEqual(p.returncode, 2)
        self.assertTrue(p.stderr.startswith(REWAKE))
        self.assertEqual(self.lock_owner(), S)
        self.assertFalse(os.path.exists(self.quiet()))

    def test_rewake_skips(self):
        self.active_work(ctx=500)
        self.check()  # allow
        self.assertEqual((self.rewake().returncode, self.lock_owner()), (0, None))
        self.idle_work()
        self.check()
        d = self.decision()
        d["time"] -= 60
        with open(os.path.join(self.state, f"compact-decision-{S}.json"), "w") as f:
            json.dump(d, f)
        self.assertEqual((self.rewake().returncode, self.lock_owner()), (0, None))  # stale decision
        self.check()
        self.set_lock(OTHER)
        self.assertEqual((self.rewake().returncode, self.lock_owner()), (0, OTHER))  # lock held
        os.remove(self.lock_file())
        self.check()
        sp = self.savepoint_file()
        self.transcript(time.time() - 7200).typed().write(sp).reply().save()
        self.assertEqual((self.rewake().returncode, self.lock_owner()), (0, None))  # savepoint became recent
        self.assertFalse(os.path.exists(self.quiet()))


HEADLESS_SP = "[idle-timer savepoint] This session has been idle for 45 minutes and has work with no savepoint."
TIMER_SP = ("[idle-timer savepoint] This session has been idle for 0 minutes and has work with no savepoint. "
            "The owner set this timer up (hooks/idle_timer.py). Run the savepoint skill now{target}, unattended: "
            "commit the doc updates, do not push, ask no questions, keep the report short. Do not compact, but end "
            "the report with the skill's compact prompt so the owner can paste it when he returns. "
            "If a step needs the owner's decision, skip it and say so in the report.")
GUARD_SP = ("[idle-timer savepoint] An automatic compaction was held because this session has work with no savepoint. "
            "The owner set this guard up (hooks/compact_guard.py). Run the savepoint skill now{target}, unattended: "
            "commit the doc updates, do not push, ask no questions, keep the report short. Do not compact, but end "
            "the report with the skill's compact prompt.")


class ProjectMapTests(Base):
    def setUp(self):
        super().setUp()
        self.folder = os.path.join(self.tmp, "harness")
        os.makedirs(self.folder)
        self.write_conf(project_map={self.folder: self.project})
        self.target = f" for the project at {self.project} (this session's folder is mapped to it)"

    def stop(self, cwd):
        return self.run_hook(TIMER, self.data("Stop", cwd=cwd))

    def guard(self, cwd, mode):
        return self.run_hook(GUARD, self.data("PreCompact", trigger="auto", cwd=cwd), [mode])

    def test_mapped_folder_wakes_for_mapped_project(self):
        self.transcript().typed().reply().save()
        p = self.stop(self.folder)
        self.assertEqual(p.returncode, 2, p.stderr)
        self.assertEqual(p.stderr, TIMER_SP.format(target=self.target))
        self.assertEqual(self.lock_owner(), S)
        self.assertEqual(self.run_hook(TIMER, self.data("UserPromptSubmit", cwd=self.folder, prompt="back")).returncode, 0)
        self.assertIsNone(self.lock_owner())

    def test_map_key_matched_by_real_path(self):
        link = os.path.join(self.tmp, "link")
        os.symlink(self.folder, link)
        self.write_conf(project_map={link: self.project})
        self.transcript().typed().reply().save()
        self.assertEqual(self.stop(self.folder).stderr, TIMER_SP.format(target=self.target))

    def test_savepoint_under_mapped_project_counts(self):
        sp = self.savepoint_file()
        self.transcript().typed().write(sp).reply().save()
        p = self.stop(self.folder)
        self.assertEqual(p.returncode, 2, p.stderr)
        self.assertTrue(p.stderr.startswith("[idle-timer tick 1/3]"), p.stderr)
        p = self.guard(self.folder, "check")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn('"post-savepoint 2026-12-03-1200-x.md"', p.stdout)

    def test_no_project_without_journal(self):
        target = os.path.join(self.tmp, "nojournal")
        unmapped = os.path.join(self.tmp, "unmapped")
        os.makedirs(target)
        os.makedirs(unmapped)
        self.write_conf(project_map={self.folder: target})
        self.transcript().typed().reply().save()
        for cwd in (self.folder, unmapped):
            p = self.stop(cwd)
            self.assertEqual((p.returncode, p.stdout, p.stderr), (0, "", ""), cwd)
            if os.path.exists(os.path.join(self.state, f"compact-blocked-{S}")):
                os.remove(os.path.join(self.state, f"compact-blocked-{S}"))
            p = self.guard(cwd, "check")
            self.assertEqual((p.returncode, p.stdout, p.stderr), (2, "", NOT_PROJECT_MSG), cwd)
        self.assertNotIn("idle_timer", self.log())
        self.assertNotIn("idle, no savepoint", self.log())

    def test_unmapped_project_folder_unchanged(self):
        self.transcript().typed().reply().save()
        p = self.stop(self.project)
        self.assertEqual(p.returncode, 2, p.stderr)
        self.assertEqual(p.stderr, TIMER_SP.format(target=""))
        self.assertEqual(self.lock_owner(), S)

    def test_guard_uses_map_and_rewake_wording(self):
        self.transcript(time.time() - 7200).typed().reply().save()
        p = self.guard(self.folder, "check")
        self.assertEqual((p.returncode, p.stderr), (2, BLOCK_MSG))
        p = self.guard(self.folder, "rewake")
        self.assertEqual(p.returncode, 2)
        self.assertEqual(p.stderr, GUARD_SP.format(target=self.target))
        self.assertEqual(self.lock_owner(), S)
        os.remove(self.lock_file())
        self.guard(self.project, "check")
        p = self.guard(self.project, "rewake")
        self.assertEqual((p.returncode, p.stderr), (2, GUARD_SP.format(target="")))

    def test_load_conf_project_map(self):
        for value, want in (({"/a": "/b"}, {"/a": "/b"}), ("not an object", {}), (None, {})):
            c = {"idle_timer": {}}
            if value is not None:
                c["project_map"] = value
            with open(self.conf_path, "w") as f:
                json.dump(c, f)
            with mock.patch.dict(os.environ, {"IDLE_CONF": self.conf_path}):
                self.assertEqual(idle_lib.load_conf()["project_map"], want, value)


class NotProjectTests(Base):
    def setUp(self):
        super().setUp()
        self.scratch = os.path.join(self.tmp, "scratch")
        os.makedirs(self.scratch)

    def check(self, trigger="auto", **kw):
        kw.setdefault("cwd", self.scratch)
        return self.run_hook(GUARD, self.data("PreCompact", trigger=trigger, **kw), ["check"])

    def prompt(self, text="I'm back", cwd=None):
        return self.run_hook(TIMER, self.data("UserPromptSubmit", prompt=text, cwd=cwd or self.scratch))

    def decision(self):
        with open(os.path.join(self.state, f"compact-decision-{S}.json")) as f:
            return json.load(f)

    def held(self):
        return os.path.join(self.state, f"compact-held-{S}")

    def test_idle_blocks_holds_and_notifies_once(self):
        self.transcript(time.time() - 7200).typed().reply(ctx=500).save()
        p = self.check()
        self.assertEqual((p.returncode, p.stdout, p.stderr), (2, "", NOT_PROJECT_MSG))
        self.assertEqual((self.decision()["action"], self.decision()["reason"]), ("block", "not a project"))
        self.assertTrue(os.path.exists(self.held()))
        self.assertIn("compact_guard block (not a project)", self.log())
        p = self.prompt()
        self.assertEqual((p.returncode, p.stdout, p.stderr), (0, NOTICE + "\n", ""))
        self.assertFalse(os.path.exists(self.held()))
        self.assertEqual(self.prompt().stdout, "")

    def test_tagged_prompt_keeps_held_marker_and_project_folder_also_notifies(self):
        self.touch(self.held())
        p = self.prompt("[idle-timer tick 1/4] The owner is away.")
        self.assertEqual((p.returncode, p.stdout), (0, ""))
        self.assertTrue(os.path.exists(self.held()))
        p = self.prompt(cwd=self.project)
        self.assertEqual(p.stdout, NOTICE + "\n")
        self.assertFalse(os.path.exists(self.held()))

    def test_active_in_range_blocks_but_not_twice(self):
        self.transcript(time.time() - 60).typed().reply(ctx=5000).save()
        p = self.check()
        self.assertEqual((p.returncode, p.stderr), (2, NOT_PROJECT_MSG))
        self.assertEqual(self.decision()["reason"], "not a project")
        os.remove(self.held())
        p = self.check()
        self.assertEqual((p.returncode, p.stderr), (0, ""))
        self.assertTrue(p.stdout.startswith(NO_SP), p.stdout)
        self.assertEqual((self.decision()["action"], self.decision()["reason"]), ("allow", "not safe to block"))
        self.assertFalse(os.path.exists(self.held()))
        marker = os.path.join(self.state, f"compact-blocked-{S}")
        old = time.time() - 31 * MIN
        os.utime(marker, (old, old))
        self.assertEqual(self.check().returncode, 2)

    def test_active_out_of_range_allows(self):
        for ctx in (500, 200000):
            self.transcript(time.time() - 60).typed().reply(ctx=ctx).save()
            p = self.check()
            self.assertEqual((p.returncode, p.stderr), (0, ""))
            self.assertTrue(p.stdout.startswith(NO_SP), p.stdout)
            self.assertEqual(self.decision()["reason"], "not safe to block")
        self.assertFalse(os.path.exists(self.held()))

    def test_log_mode(self):
        self.write_conf(guard={"mode": "log"})
        self.transcript(time.time() - 7200).typed().reply().save()
        p = self.check()
        self.assertEqual((p.returncode, p.stdout, p.stderr), (0, "", ""))
        self.assertEqual((self.decision()["action"], self.decision()["mode"]), ("block", "log"))
        self.assertIn("compact_guard would block (not a project)", self.log())
        self.assertFalse(os.path.exists(self.held()))
        self.transcript(time.time() - 60).typed().reply(ctx=500).save()
        p = self.check()
        self.assertEqual((p.returncode, p.stdout, p.stderr), (0, "", ""))
        self.assertIn("compact_guard allow (not safe to block)", self.log())
        self.assertEqual(self.prompt().stdout, "")

    def test_not_applicable_unchanged(self):
        self.transcript(time.time() - 7200).typed().reply().save()
        p = self.check(trigger="manual")
        self.assertEqual((p.returncode, p.stdout, p.stderr), (2, "", MANUAL_NOT_PROJECT_MSG))
        p = self.check(agent_id="a1b2")
        self.assertEqual((p.returncode, p.stdout, p.stderr), (0, "", ""))
        self.assertEqual(self.decision()["reason"], "not applicable")
        self.write_conf(guard={"mode": "off"})
        self.assertEqual(self.check().returncode, 0)
        self.assertEqual(self.decision()["reason"], "not applicable")
        self.assertFalse(os.path.exists(self.held()))

    def test_rewake_without_project_is_quiet(self):
        self.transcript(time.time() - 7200).typed().reply().save()
        self.assertEqual(self.check().returncode, 2)
        p = self.run_hook(GUARD, self.data("PreCompact", trigger="auto", cwd=self.scratch), ["rewake"])
        self.assertEqual((p.returncode, p.stdout, p.stderr), (0, "", ""))
        self.assertIsNone(self.lock_owner())
        self.assertFalse(os.path.exists(self.quiet()))
        self.assertNotIn("rewake", self.log())


class ManualCompactTests(Base):
    def check(self, cwd=None, args=("check",), **kw):
        d = self.data("PreCompact", trigger="manual", custom_instructions=None, cwd=cwd or self.project)
        d.update(kw)
        return self.run_hook(GUARD, d, list(args))

    def decision(self):
        with open(os.path.join(self.state, f"compact-decision-{S}.json")) as f:
            return json.load(f)

    def markers(self):
        return [os.path.join(self.state, f"compact-blocked-{S}"), os.path.join(self.state, f"compact-held-{S}")]

    def assert_manual(self, p, reason, stdout=""):
        self.assertEqual((p.returncode, p.stderr), (0, ""))
        if stdout:
            self.assert_marked(p.stdout, stdout, "manual")
        else:
            self.assertEqual(p.stdout, "")
        self.assertEqual((self.decision()["action"], self.decision()["reason"]), ("allow", reason))

    def test_three_cases_in_both_modes(self):
        sp = self.savepoint_file("s.md", chain=["s.md"], threads=["one", "two"])
        want = POST.format(threads=", including these open threads: one, two", files="s.md", newest="s.md", older="")
        for mode in ("log", "block"):
            self.write_conf(guard={"mode": mode})
            for m in self.markers():
                self.touch(m)
            self.transcript(time.time() - 7200).typed().write(sp).reply().save()
            self.assert_manual(self.check(), "manual, recent savepoint", want)
            self.assert_manual(self.check(custom_instructions="  \n"), "manual, recent savepoint", want)
            self.assert_manual(self.check(custom_instructions="keep the API notes"), "manual, own instructions")
            self.transcript(time.time() - 7200).typed().write(sp).reply().typed().reply().save()
            p = self.check()
            self.assertEqual((p.returncode, p.stdout, p.stderr), (0, "", "") if mode == "log" else (2, "", MANUAL_MSG))
            self.assertEqual((self.decision()["action"], self.decision()["reason"]), ("block", "manual, no savepoint"))
            self.assertIn(f"compact_guard {'would block' if mode == 'log' else 'block'} (manual, no savepoint)", self.log())
            self.assertTrue(all(os.path.exists(m) for m in self.markers()), mode)

    def test_manual_block_does_not_rewake(self):
        self.transcript(time.time() - 7200).typed().reply().save()
        p = self.run_hook(GUARD, self.data("PreCompact", trigger="auto"), ["check"])
        self.assertEqual(p.returncode, 2)
        p = self.check()
        self.assertEqual((p.returncode, p.stdout, p.stderr), (2, "", MANUAL_MSG))
        self.assertEqual(self.decision()["action"], "block")
        for rewake in (self.check(args=("rewake",)), self.run_hook(GUARD, self.data("PreCompact", trigger="auto"), ["rewake"])):
            self.assertEqual((rewake.returncode, rewake.stdout, rewake.stderr), (0, "", ""))
        self.assertIsNone(self.lock_owner())
        self.assertFalse(os.path.exists(self.quiet()))
        self.assertNotIn("wake savepoint", self.log())

    def test_not_a_project_and_subagent(self):
        scratch = os.path.join(self.tmp, "scratch")
        os.makedirs(scratch)
        self.transcript(time.time() - 7200).typed().reply().save()
        p = self.check(cwd=scratch)
        self.assertEqual((p.returncode, p.stdout, p.stderr), (2, "", MANUAL_NOT_PROJECT_MSG))
        self.assertEqual((self.decision()["action"], self.decision()["reason"]), ("block", "manual, no savepoint"))
        self.assertFalse(os.path.exists(self.markers()[1]))
        self.assert_manual(self.check(cwd=scratch, custom_instructions="anyway"), "manual, override", NO_SP_FULL)
        self.assertFalse(os.path.exists(self.markers()[1]))
        sp = self.savepoint_file()
        self.transcript().typed().write(sp).reply().save()
        self.assert_manual(self.check(agent_id="a1b2"), "not applicable")

    def test_threads_missing_empty_and_capped(self):
        self.transcript().typed().write(os.path.join(self.sessions, "t.md")).reply().save()
        plain = POST.format(threads="", files="t.md", newest="t.md", older="")
        for threads in (None, []):
            self.savepoint_file("t.md", threads=threads)
            self.assert_manual(self.check(), "manual, recent savepoint", plain)
        self.savepoint_file("t.md", threads=[f"thread-{i:04d}" for i in range(400)])
        p = self.check()
        part = p.stdout.split("including these open threads: ")[1].split(". Include the exact line")[0]
        self.assertEqual(len(part), 2000)
        self.assertTrue(part.startswith("thread-0000, thread-0001"))

    def test_no_savepoint_held_without_an_override_word(self):
        self.transcript(time.time() - 7200).typed().reply().save()
        for own in (None, "", "keep the migration details", "forced", "please force it"):
            p = self.check(custom_instructions=own)
            self.assertEqual((p.returncode, p.stdout, p.stderr), (2, "", MANUAL_MSG), own)
            self.assertIn("/compact anyway", p.stderr)
            self.assertEqual((self.decision()["action"], self.decision()["reason"]), ("block", "manual, no savepoint"))
        self.assertIn("compact_guard block (manual, no savepoint)", self.log())
        self.assertFalse(any(os.path.exists(m) for m in self.markers()))

    def test_override_word_compacts_without_a_savepoint(self):
        self.transcript(time.time() - 7200).typed().reply().save()
        for own in ("anyway", "force", "FORCE", "  Anyway \n"):
            self.assert_manual(self.check(custom_instructions=own), "manual, override", NO_SP_FULL)
        self.assertIn("compact_guard allow (manual, override)", self.log())
        self.assert_manual(self.check(custom_instructions="force keep the migration details"), "manual, override")
        self.assertFalse(any(os.path.exists(m) for m in self.markers()))

    def test_override_word_with_a_recent_savepoint_gets_the_stored_prompt(self):
        stored = 'Keep the plan. Include the exact line "post-savepoint s.md".'
        sp = self.savepoint_file("s.md", prompt=stored)
        self.transcript(time.time() - 7200).typed().write(sp).reply().save()
        self.assert_manual(self.check(), "manual, recent savepoint", stored)
        self.assert_manual(self.check(custom_instructions="force"), "manual, recent savepoint", stored)
        self.assert_manual(self.check(custom_instructions="keep x"), "manual, own instructions")
        self.assert_manual(self.check(custom_instructions="anyway keep x"), "manual, own instructions")

    def test_log_mode_only_logs_the_manual_block(self):
        self.write_conf(guard={"mode": "log"})
        self.transcript(time.time() - 7200).typed().reply().save()
        p = self.check()
        self.assertEqual((p.returncode, p.stdout, p.stderr), (0, "", ""))
        self.assertEqual((self.decision()["action"], self.decision()["mode"]), ("block", "log"))
        self.assertIn("compact_guard would block (manual, no savepoint)", self.log())
        self.assert_manual(self.check(custom_instructions="anyway"), "manual, override")

    def test_empty_override_list_turns_the_rule_off(self):
        self.write_conf(guard={"manual_override": []})
        self.transcript(time.time() - 7200).typed().reply().save()
        self.assert_manual(self.check(), "manual, no savepoint")
        self.assert_manual(self.check(custom_instructions="anyway"), "manual, own instructions")
        self.assertNotIn("block", self.log())


WAITING_NOTE = ("A summary should be waiting from about {} if the computer stays awake: send any message to "
                "continue from it, no need for /compact.")
SMALL_NOTE = "This session is under {}k, so it will not be compacted while idle."


class ReplyLineTests(unittest.TestCase):
    C = {"delay_minutes": 45, "ticks": 4, "work_hours": {"start": "07:00", "end": "01:00"},
         "compact_after_minutes": 54, "idle_compact_min": 300000}
    NOON = datetime(2026, 12, 3, 12, 0)
    LATE = datetime(2026, 12, 4, 0, 15)  # the next wake, at 01:00, is outside work hours

    def line(self, now, k, ctx=400000, minimum=300000, **c):
        return idle_timer.tick_line(now, k, ctx, dict(self.C, **c), minimum)

    def test_tick_not_last(self):
        self.assertEqual(self.line(self.NOON, 1), "Idle timer 12:00: kept warm (1 of 4), nothing changed.")
        self.assertEqual(self.line(self.LATE - timedelta(minutes=1), 3), "Idle timer 00:14: kept warm (3 of 4), nothing changed.")

    def test_tick_last_by_count(self):
        want = "Idle timer 12:00: kept warm (4 of 4, last), nothing changed. " + WAITING_NOTE.format("12:54")
        self.assertEqual(self.line(self.NOON, 4), want)
        self.assertEqual(self.line(self.NOON, 2, ticks=2), want.replace("4 of 4", "2 of 2"))

    def test_tick_last_because_next_wake_is_outside_work_hours(self):
        self.assertEqual(self.line(self.LATE, 2),
                         "Idle timer 00:15: kept warm (2 of 4, last), nothing changed. " + WAITING_NOTE.format("01:09"))
        self.assertTrue(self.line(datetime(2026, 12, 3, 16, 30), 1, work_hours={"start": "09:00", "end": "17:00"})
                        .endswith(WAITING_NOTE.format("17:24")))

    def test_note_above_and_below_the_minimum(self):
        for ctx, note in ((300000, WAITING_NOTE.format("12:54")), (299999, SMALL_NOTE.format(300)),
                          (None, SMALL_NOTE.format(300))):
            self.assertTrue(self.line(self.NOON, 4, ctx=ctx).endswith("nothing changed. " + note), ctx)
        self.assertTrue(self.line(self.NOON, 4, ctx=120000, minimum=150000).endswith(SMALL_NOTE.format(150)))
        self.assertTrue(self.line(self.NOON, 4, compact_after_minutes=30).endswith(WAITING_NOTE.format("12:30")))

    def test_minimum_env_then_config_then_default(self):
        env = "CLAUDE_CODE_IDLE_COMPACT_MIN_TOKENS"
        self.assertEqual(idle_timer.compact_min(self.C, {env: "250000"}), 250000)
        for value in ("", "lots", None):
            self.assertEqual(idle_timer.compact_min(self.C, {env: value} if value is not None else {}), 300000, value)
        bare = {k: v for k, v in self.C.items() if k != "idle_compact_min"}
        self.assertEqual(idle_timer.compact_min(bare, {}), 200000)
        self.assertEqual(idle_timer.compact_min(bare, {env: "100000"}), 100000)

    def test_savepoint_wake_note_only_when_no_tick_follows(self):
        plain = idle_timer.SAVEPOINT_MSG.format(n=45, target="")
        self.assertEqual(idle_timer.savepoint_msg(self.NOON, 45, "", 400000, self.C, 300000), plain)
        extra = " Put this line just above the compact prompt: "
        self.assertEqual(idle_timer.savepoint_msg(self.NOON, 45, "", 400000, dict(self.C, ticks=0), 300000),
                         plain + extra + WAITING_NOTE.format("12:54"))
        self.assertEqual(idle_timer.savepoint_msg(self.LATE, 45, "", 400000, self.C, 300000),
                         plain + extra + WAITING_NOTE.format("01:09"))
        self.assertEqual(idle_timer.savepoint_msg(self.LATE, 45, "", 200000, self.C, 300000),
                         plain + extra + SMALL_NOTE.format(300))

    def test_deferred_message(self):
        self.assertEqual(idle_timer.DEFERRED_MSG.format(r=10, hm="14:30"),
                         "[idle-timer deferred] Another session is saving this project; this one will be saved in "
                         "about 10 minutes. Reply with exactly this one line and nothing else, and call no tools: "
                         "Idle timer 14:30: another session is saving this project, retry in 10 min.")

    def test_wake_prefixes_still_classify(self):
        for msg, kind in ((idle_timer.TICK_MSG.format(k=1, m=4, line="x"), "tick"),
                          (idle_timer.DEFERRED_MSG.format(r=10, hm="14:30"), "deferred"),
                          (idle_timer.SAVEPOINT_MSG.format(n=45, target=""), "savepoint-wake")):
            self.assertEqual(idle_lib.turn_kind({"type": "user", "message": {"content": msg}}), kind)


STORED_W = 'Keep the task state. Include the exact line "post-savepoint w.md".'
HOLD = re.compile(r"Compaction held once: a summary written while you were away \(about (\d\d:\d\d)\) should be "
                  r"waiting\. Send any message to continue from it; if it is there, that costs nothing extra\. Type "
                  r"/compact again to compact the full conversation now\.")


class WaitingSummaryTests(Base):
    def setUp(self):
        super().setUp()
        self.write_conf(guard={"mode": "log"})

    def auto(self, **kw):
        return self.run_hook(GUARD, self.data("PreCompact", trigger="auto", **kw), ["check"])

    def manual(self, **kw):
        d = self.data("PreCompact", trigger="manual", custom_instructions=None)
        d.update(kw)
        return self.run_hook(GUARD, d, ["check"])

    def waiting(self):
        return os.path.join(self.state, f"compact-waiting-{S}")

    def marker(self):
        with open(self.waiting()) as f:
            return json.load(f)

    def decision(self):
        with open(os.path.join(self.state, f"compact-decision-{S}.json")) as f:
            return json.load(f)

    def idle_session(self, savepoint=False, idle=3 * 3600):
        """Work that ended `idle` seconds ago, with a recent savepoint if asked."""
        end = time.time() - idle
        tr = self.transcript(end - 20 * MIN).typed()
        if savepoint:
            sp = self.savepoint_file("w.md", prompt=STORED_W)
            tr.savepoint_wake(dt=5 * MIN).write(sp, dt=3 * MIN)
        return tr.reply(ctx=400000, dt=end - tr.t)

    def command_records(self, tr, at):
        """Appends what /compact itself writes: caveat, command name, command output, a queue operation."""
        n = len(tr.lines)
        tr.at(at)
        tr.add({"type": "queue-operation", "operation": "enqueue", "content": "/compact"})
        tr.add({"type": "user", "isMeta": True, "message": {"role": "user", "content": (
            "<local-command-caveat>Caveat: The messages below were generated by the user while running local "
            "commands.</local-command-caveat>")}})
        tr.add({"type": "user", "message": {"role": "user", "content": (
            "<command-name>/compact</command-name>\n            <command-message>compact</command-message>\n"
            "            <command-args></command-args>")}})
        tr.add({"type": "user", "message": {"role": "user", "content": [
            {"type": "text", "text": "<local-command-stdout>Error: Compaction held once</local-command-stdout>"}]}})
        for line in tr.lines[n:]:
            tr.append(line)

    def assert_held(self, p):
        self.assertEqual((p.returncode, p.stdout), (2, ""), p.stderr)
        m = HOLD.fullmatch(p.stderr)
        self.assertTrue(m, p.stderr)
        self.assertEqual(m.group(1), datetime.fromtimestamp(self.marker()["time"]).strftime("%H:%M"))
        d = self.decision()
        self.assertEqual((d["action"], d["reason"]), ("hold", "manual, idle summary waiting"))
        self.assertGreater(d["idle_seconds"], 3 * 3600 - 60)
        self.assertIn("compact_guard hold (manual, idle summary waiting)", self.log())
        self.assertTrue(self.marker()["warned"])

    def test_marker_written_on_idle_auto_let_through(self):
        for mode, savepoint in (("log", False), ("log", True), ("block", True)):
            self.write_conf(guard={"mode": mode})
            tr = self.idle_session(savepoint).save()
            p = self.auto()
            self.assertEqual((p.returncode, p.stderr), (0, ""), (mode, savepoint))
            self.assertEqual('"post-savepoint w.md"' in p.stdout, savepoint, p.stdout)
            if not savepoint:
                self.assertEqual(p.stdout, "")
            m = self.marker()
            self.assertEqual(set(m), {"time", "last_time", "offset", "warned", "savepoint"})
            self.assertEqual(m["savepoint"], os.path.join(self.sessions, "w.md") if savepoint else None)
            self.assertEqual(m["offset"], os.path.getsize(self.tp))
            self.assertEqual(m["last_time"], idle_lib.analyse(self.tp, self.project, 15)["last_time"])
            self.assertAlmostEqual(m["last_time"], tr.t, places=2)
            self.assertLess(time.time() - m["time"], 10)
            self.assertFalse(m["warned"])
            os.remove(self.waiting())

    def test_marker_removed_when_not_idle_or_held(self):
        self.write_conf(guard={"mode": "log"})
        self.idle_session().save()
        self.auto()
        self.transcript(time.time() - 10 * MIN).typed().reply(dt=5 * MIN).save()
        p = self.auto()
        self.assertEqual((p.returncode, p.stdout, p.stderr), (0, "", ""))
        self.assertFalse(os.path.exists(self.waiting()))
        self.write_conf(guard={"mode": "block"})
        self.idle_session().save()
        self.touch(self.waiting())
        self.assertEqual(self.auto().returncode, 2)
        self.assertFalse(os.path.exists(self.waiting()))

    def test_manual_held_once_then_second_passes_with_stored_prompt(self):
        self.idle_session(savepoint=True).save()
        self.assertEqual(self.auto().returncode, 0)
        self.assert_held(self.manual())
        p = self.manual()
        self.assertEqual((p.returncode, p.stderr), (0, ""))
        self.assert_marked(p.stdout, STORED_W, "manual")
        self.assertEqual(self.decision()["reason"], "manual, recent savepoint")
        self.assertFalse(os.path.exists(self.waiting()))
        self.assert_marked(self.manual().stdout, STORED_W, "manual")

    def test_second_compact_after_command_records_gets_the_stored_prompt(self):
        tr = self.idle_session(savepoint=True).save()
        self.auto()
        self.assert_held(self.manual())
        self.command_records(tr, time.time() - 5)
        self.assertFalse(idle_lib.analyse(self.tp, self.project, 15)["recent"])  # what decide alone would see
        p = self.manual()
        self.assertEqual((p.returncode, p.stderr), (0, ""))
        self.assert_marked(p.stdout, STORED_W, "manual")
        self.assertEqual((self.decision()["action"], self.decision()["reason"]), ("allow", "manual, recent savepoint"))
        self.assertIn("compact_guard allow (manual, recent savepoint)", self.log())
        self.assertFalse(os.path.exists(self.waiting()))

    def test_second_compact_with_text_uses_own_instructions(self):
        tr = self.idle_session(savepoint=True).save()
        self.auto()
        self.assert_held(self.manual())
        self.command_records(tr, time.time() - 5)
        p = self.manual(custom_instructions="keep the API notes")
        self.assertEqual((p.returncode, p.stdout, p.stderr), (0, "", ""))
        self.assertEqual(self.decision()["reason"], "manual, own instructions")
        self.assertFalse(os.path.exists(self.waiting()))

    def test_second_compact_without_stored_savepoint_prints_nothing(self):
        tr = self.idle_session().save()
        self.auto()
        self.assertIsNone(self.marker()["savepoint"])
        self.assert_held(self.manual())
        self.command_records(tr, time.time() - 5)
        p = self.manual()
        self.assertEqual((p.returncode, p.stdout, p.stderr), (0, "", ""))
        self.assertEqual(self.decision()["reason"], "manual, no savepoint")

    def test_second_compact_with_stored_savepoint_deleted_prints_nothing(self):
        tr = self.idle_session(savepoint=True).save()
        self.auto()
        self.assert_held(self.manual())
        self.command_records(tr, time.time() - 5)
        os.remove(self.marker()["savepoint"])
        p = self.manual()
        self.assertEqual((p.returncode, p.stdout, p.stderr), (0, "", ""))
        self.assertEqual(self.decision()["reason"], "manual, no savepoint")
        self.assertFalse(os.path.exists(self.waiting()))

    def test_marker_without_savepoint_key(self):
        self.idle_session().save()
        base = {"time": time.time() - 2 * 3600, "last_time": time.time() - 3 * 3600, "offset": os.path.getsize(self.tp)}
        os.makedirs(self.state, exist_ok=True)
        for warned, code in ((False, 2), (True, 0)):
            with open(self.waiting(), "w") as f:
                json.dump(dict(base, warned=warned), f)
            p = self.manual()
            self.assertEqual((p.returncode, p.stdout), (code, ""), p.stderr)
        self.assertEqual(self.decision()["reason"], "manual, no savepoint")
        self.assertFalse(os.path.exists(self.waiting()))

    def test_command_records_do_not_make_the_marker_stale(self):
        tr = self.idle_session().save()
        self.auto()
        offset = self.marker()["offset"]
        self.command_records(tr, time.time() - 5)
        self.assertTrue(idle_lib.new_activity(self.tp, offset)[1])  # the timer still counts them
        self.assertFalse(idle_lib.new_activity(self.tp, offset, skip_commands=True)[1])
        self.assert_held(self.manual())

    def test_hold_with_text_typed_after_compact(self):
        self.idle_session().save()
        self.auto()
        self.assert_held(self.manual(custom_instructions="keep the API notes"))
        p = self.manual(custom_instructions="keep the API notes")
        self.assertEqual((p.returncode, p.stdout, p.stderr), (0, "", ""))
        self.assertEqual(self.decision()["reason"], "manual, own instructions")

    def test_stale_marker_after_new_activity(self):
        tr = self.idle_session(savepoint=True).save()
        self.auto()
        tr.at(time.time() - 2 * MIN).typed("back again").reply(dt=MIN)
        for line in tr.lines[-2:]:
            tr.append(line)
        p = self.manual()
        self.assertEqual((p.returncode, p.stdout, p.stderr), (0, "", ""))
        self.assertEqual(self.decision()["reason"], "manual, no savepoint")
        self.assertFalse(os.path.exists(self.waiting()))

    def test_under_waiting_minutes_no_hold_and_the_compaction_removes_the_marker(self):
        self.idle_session(idle=50 * MIN).save()
        self.auto()
        self.assertTrue(os.path.exists(self.waiting()))
        p = self.manual()
        self.assertEqual((p.returncode, p.stdout, p.stderr), (0, "", ""))
        self.assertEqual(self.decision()["reason"], "manual, no savepoint")
        self.assertFalse(os.path.exists(self.waiting()))

    def test_hold_off_mode_off_and_unreadable_marker(self):
        self.idle_session().save()
        self.auto()
        self.write_conf(guard={"mode": "off"})
        p = self.manual()
        self.assertEqual((p.returncode, p.stderr), (0, ""))
        self.assertFalse(self.marker()["warned"])  # mode off leaves the marker alone
        self.write_conf(guard={"mode": "log", "hold_manual_once": False})
        p = self.manual()
        self.assertEqual((p.returncode, p.stderr), (0, ""))
        self.assertFalse(os.path.exists(self.waiting()))  # not held, and the compaction removes it
        self.write_conf(guard={"mode": "off"})
        self.assertEqual(self.auto().returncode, 0)
        self.assertFalse(os.path.exists(self.waiting()))  # mode off writes nothing
        self.write_conf(guard={"mode": "log"})
        for text in ("not json", "[1, 2]", '{"time": 1}'):
            with open(self.waiting(), "w") as f:
                f.write(text)
            p = self.manual()
            self.assertEqual((p.returncode, p.stderr), (0, ""), text)

    def test_proof_marker_on_auto_and_on_second_compact_after_hold(self):
        self.idle_session(savepoint=True).save()
        p = self.auto()
        self.assertEqual((p.returncode, p.stderr), (0, ""))
        self.assert_marked(p.stdout, STORED_W, "auto")
        self.assertRegex(p.stdout, r"compact-guard (auto|manual) \d{4}-\d{2}-\d{2} \d{2}:\d{2}")
        self.assert_held(self.manual())
        p = self.manual()
        self.assert_marked(p.stdout, STORED_W, "manual")

    def test_proof_marker_on_manual_with_recent_savepoint(self):
        sp = self.savepoint_file("m.md", prompt='Keep it. Include the exact line "post-savepoint m.md".')
        self.transcript(time.time() - 20 * MIN).typed().write(sp).reply().save()
        p = self.manual()
        self.assertEqual(self.decision()["reason"], "manual, recent savepoint")
        self.assert_marked(p.stdout, 'Keep it. Include the exact line "post-savepoint m.md".', "manual")

    def test_block_mode_plain_compact_held_once_and_override_word_after_the_hold(self):
        self.write_conf(guard={"mode": "block"})
        tr = self.idle_session(savepoint=True).save()
        self.assertEqual(self.auto().returncode, 0)
        self.assert_held(self.manual())
        self.command_records(tr, time.time() - 5)
        p = self.manual(custom_instructions="force")
        self.assertEqual((p.returncode, p.stderr), (0, ""))
        self.assert_marked(p.stdout, STORED_W, "manual")
        self.assertEqual(self.decision()["reason"], "manual, recent savepoint")
        self.assertFalse(os.path.exists(self.waiting()))

    def test_block_mode_override_word_is_not_held(self):
        self.write_conf(guard={"mode": "block"})
        self.idle_session(savepoint=True).save()
        self.auto()
        p = self.manual(custom_instructions="force")
        self.assertEqual((p.returncode, p.stderr), (0, ""))
        self.assert_marked(p.stdout, STORED_W, "manual")
        self.assertEqual(self.decision()["reason"], "manual, recent savepoint")
        self.assertFalse(os.path.exists(self.waiting()))

    def test_block_mode_compact_after_the_hold_needs_no_override_word(self):
        self.write_conf(guard={"mode": "block"})
        self.idle_session().save()
        os.makedirs(self.state, exist_ok=True)
        with open(self.waiting(), "w") as f:
            json.dump({"time": time.time() - 2 * 3600, "last_time": time.time() - 3 * 3600,
                       "offset": os.path.getsize(self.tp), "warned": True, "savepoint": None}, f)
        p = self.manual()
        self.assertEqual((p.returncode, p.stdout, p.stderr), (0, "", ""))
        self.assertEqual((self.decision()["action"], self.decision()["reason"]), ("allow", "manual, no savepoint"))

    def test_marker_savepoint_outside_the_sessions_folder_is_ignored(self):
        self.idle_session().save()
        text = f"---\n---\n\n## Compact prompt\n\n```\n{STORED_W}\n```\n"
        outside, inside = os.path.join(self.tmp, "w.md"), os.path.join(self.sessions, "w.md")
        for path in (outside, inside):
            with open(path, "w") as f:
                f.write(text)
        link = os.path.join(self.sessions, "l.md")
        os.symlink(outside, link)
        os.makedirs(self.state, exist_ok=True)
        for path, stored in ((outside, False), (link, False), (inside, True)):
            with open(self.waiting(), "w") as f:
                json.dump({"time": time.time() - 2 * 3600, "last_time": time.time() - 3 * 3600,
                           "offset": os.path.getsize(self.tp), "warned": True, "savepoint": path}, f)
            p = self.manual()
            self.assertEqual((p.returncode, p.stderr), (0, ""), path)
            if stored:
                self.assert_marked(p.stdout, STORED_W, "manual")
            else:
                self.assertEqual(p.stdout, "", path)
                self.assertEqual(self.decision()["reason"], "manual, no savepoint")
            self.assertFalse(os.path.exists(self.waiting()))

    def test_manual_compaction_let_through_removes_the_marker(self):
        self.idle_session().save()
        self.auto()
        self.assertTrue(os.path.exists(self.waiting()))
        p = self.manual(custom_instructions="force")
        self.assertEqual((p.returncode, p.stderr), (0, ""))
        self.assertEqual(self.decision()["reason"], "manual, override")
        self.assertFalse(os.path.exists(self.waiting()))
        p = self.manual()
        self.assertEqual((p.returncode, p.stdout, p.stderr), (0, "", ""))
        self.assertEqual(self.decision()["reason"], "manual, no savepoint")
        self.assertNotIn("idle summary waiting", self.log())

    def test_stdout_stays_under_the_cap_with_a_long_stored_prompt(self):
        prompt = 'Include the exact line "post-savepoint l.md". ' + "x" * 9000
        sp = self.savepoint_file("l.md", prompt=prompt)
        self.transcript(time.time() - 20 * MIN).typed().write(sp).reply().save()
        for p in (self.auto(), self.manual()):
            self.assertEqual(p.returncode, 0, p.stderr)
            self.assertLessEqual(len(p.stdout), 9900)
            self.assert_marked(p.stdout, prompt[:9000])


if __name__ == "__main__":
    unittest.main()
