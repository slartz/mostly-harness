from datetime import date, timedelta
import fcntl
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stderr
from unittest.mock import patch

from test_context_guard import usage_event


HOOKS = Path(__file__).resolve().parents[1] / "hooks"
sys.path.insert(0, str(HOOKS))
import attribution
import guard
import runtime


class PublicGuardRuntimeTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name).resolve()
        self.state = self.root / "state"
        self.sessions = self.root / "sessions"
        self.sessions.mkdir()
        self.config_path = self.root / "guard.json"
        self.config = runtime.load_config(HOOKS / "guard.json")
        self.config.update({"state_dir": str(self.state), "sessions_dir": str(self.sessions)})

    def rollout(self, identity, day, call_id, parent=None):
        directory = attribution._dated_directory(self.sessions, day)
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / f"rollout-{identity}.jsonl"
        source = "cli" if parent is None else {
            "subagent": {"thread_spawn": {"parent_thread_id": parent}}
        }
        events = [
            {"type": "session_meta", "payload": {"id": identity, "source": source}},
            {"type": "response_item", "payload": {"type": "function_call", "call_id": call_id}},
        ]
        path.write_text("".join(json.dumps(event) + "\n" for event in events))
        return path

    def test_addressed_old_directory_is_included_with_recent_dates(self):
        today = date.today()
        parent = self.rollout("parent", today - timedelta(days=31), "parent-id")
        child = self.rollout("old-child", today - timedelta(days=31), "child-id", parent="parent")
        new = self.rollout("new-child", today - timedelta(days=1), "new-id", parent="parent")
        unrelated = self.rollout("other", today - timedelta(days=30), "child-id", parent="parent")
        payload = {"session_id": "parent", "tool_use_id": "child-id", "transcript_path": str(parent)}
        self.config["attribution_verified"] = True
        scanned = attribution._candidate_files(self.config, str(parent))
        self.assertEqual(set(scanned), {parent, child, new})
        self.assertNotIn(unrelated, scanned)
        self.assertEqual(attribution.attribute_call(payload, self.config)["path"], child)
        payload["transcript_path"] = ""
        self.assertIsNone(attribution.attribute_call(payload, self.config))

    def test_overflow_is_unresolved_even_with_an_exact_match(self):
        parent = self.rollout("parent", date.today(), "exact")
        self.rollout("unrelated", date.today(), "second")
        self.config.update(attribution_verified=True, attribution_max_files=1)
        data = {"session_id": "parent", "tool_use_id": "exact", "transcript_path": str(parent)}
        self.assertIsNone(attribution.attribute_call(data, self.config))
        self.config["attribution_max_files"] = 96
        with patch.object(attribution, "MAX_DISCOVERY_ENTRIES", 1):
            self.assertIsNone(attribution.attribute_call(data, self.config))

    def test_discovery_once_and_bounded_tail_retries(self):
        self.rollout("parent", date.today(), "present")
        self.config.update(
            attribution_verified=True, attribution_retry_count=100, attribution_retry_delay_sec=30
        )
        data = {"session_id": "parent", "tool_use_id": "missing"}
        with (patch.object(attribution, "_candidate_files", wraps=attribution._candidate_files) as discover,
              patch.object(attribution, "_tail_has_call", wraps=attribution._tail_has_call) as tail,
              patch.object(attribution.time, "sleep") as sleep):
            self.assertIsNone(attribution.attribute_call(data, self.config))
        discover.assert_called_once()
        self.assertEqual(tail.call_count, 3)
        self.assertEqual([event.args for event in sleep.call_args_list], [(0.05,), (0.05,)])

    def test_prune_skips_fresh_and_locked_state(self):
        self.state.mkdir()
        stale = runtime.state_path(self.config, "usage", "done")
        locked = runtime.state_path(self.config, "context", "locked")
        fresh = runtime.state_path(self.config, "reread", "in-use")
        unowned = self.state / "other.json"
        self.assertNotEqual(runtime._state_lock(stale), runtime._state_lock(locked))
        now = time.time()
        old = now - runtime.STATE_RETENTION_SEC - 100
        for path in (stale, locked, fresh, unowned):
            path.write_text("{}")
        for path in (stale, locked, unowned):
            os.utime(path, (old, old))
        stripe = runtime._state_lock(locked)
        with stripe.open("a+b") as lock:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
            runtime.prune_state(self.config)
            self.assertFalse(stale.exists())
            self.assertTrue(locked.exists())
            self.assertTrue(fresh.exists())
            self.assertTrue(unowned.exists())
        runtime.prune_state(self.config)
        self.assertTrue(locked.exists())
        stamp = self.state / ".prune.lock"
        os.utime(stamp, (old, old))
        runtime.prune_state(self.config)
        self.assertFalse(locked.exists())
        self.assertTrue(stripe.is_file())

    def test_prune_keeps_configured_reread_horizon(self):
        self.state.mkdir()
        path = runtime.state_path(self.config, "reread", "extended")
        path.write_text("{}")
        old = time.time() - runtime.STATE_RETENTION_SEC - 100
        os.utime(path, (old, old))
        self.config["reread_window_min"] = (runtime.STATE_RETENTION_SEC + 1000) / 60
        runtime.prune_state(self.config)
        self.assertTrue(path.exists())

    def test_warn_defaults_and_errors_leave_tool_use_unblocked(self):
        expected = {
            "taskoutput": "warn", "agentmodel": "warn", "readsize": "warn", "pdf": "warn",
            "budget": "off", "reread": "off",
        }
        self.config_path.write_text("{malformed")
        self.assertEqual(runtime.load_config(HOOKS / "guard.json")["mode"], expected)
        self.assertEqual(runtime.load_config(self.config_path)["mode"], expected)
        self.assertEqual(runtime.load_config(self.root / "missing.json")["mode"], expected)
        self.config_path.write_text(json.dumps({"mode": "unusable"}))
        self.assertEqual(runtime.load_config(self.config_path)["mode"], expected)
        data = {"tool_name": "spawn_agent", "tool_input": {"message": "fixture"}}
        with redirect_stderr(io.StringIO()) as stderr:
            self.assertEqual(guard.handle(data, self.config), 0)
        self.assertEqual(stderr.getvalue(), "")
        log = self.state / "guard.log"
        self.assertIn("WARN rule=agentmodel", log.read_text())
        self.assertEqual(guard.handle({}, self.config), 0)
        self.assertNotIn("SKIP", log.read_text())
        self.config["attribution_verified"] = True
        self.config["mode"]["budget"] = "enforce"
        with patch.object(guard, "_read_request", side_effect=RuntimeError("fixture")):
            self.assertEqual(guard.handle(data, self.config), 0)
        self.assertNotIn("SKIP", log.read_text())

    def test_old_log_rotates_under_its_stable_lock(self):
        self.state.mkdir()
        target = self.state / "guard.log"
        target.write_bytes(b"x" * runtime.LOG_MAX_BYTES)
        runtime.append_log(self.config, "WARN fixture")
        self.assertEqual((self.state / "guard.log.1").stat().st_size, runtime.LOG_MAX_BYTES)
        self.assertIn("WARN fixture", target.read_text())

    def test_context_ceilings_are_reachable_in_258400_window(self):
        self.config_path.write_text(json.dumps(self.config))
        rollout = self.sessions / "context.jsonl"
        env = dict(os.environ, HOME=str(self.root), CODEX_WASTE_GUARD_CONFIG=str(self.config_path))
        payload = json.dumps({"transcript_path": str(rollout)})

        def prompt(tokens):
            with rollout.open("a") as stream:
                stream.write(json.dumps(usage_event(tokens, window=258_400)) + "\n")
            result = subprocess.run(
                [sys.executable, "-B", str(HOOKS / "context_guard.py")], input=payload,
                env=env, capture_output=True, text=True, timeout=10, check=True,
            )
            self.assertEqual(result.stderr, "")
            return result.stdout

        self.assertEqual(prompt(180_879), "")
        self.assertIn("180.88k soft ceiling", prompt(180_880))
        self.assertEqual(prompt(232_559), "")
        self.assertIn("232.56k hard ceiling", prompt(232_560))
        log = (self.state / "guard.log").read_text()
        self.assertIn("NUDGE context-soft ctx=180880", log)
        self.assertIn("NUDGE context-hard ctx=232560", log)


if __name__ == "__main__":
    unittest.main()
