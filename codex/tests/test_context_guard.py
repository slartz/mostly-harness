import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "hooks" / "context_guard.py"
SOFT_311 = ("[context-guard] This thread's context is ~311k tokens, above the "
            "300k soft ceiling. Tell the user the number and recommend $savepoint "
            "followed by /compact in the Codex CLI at the next natural break (or "
            "a fresh task). Then continue with their request as normal.\n")
SOFT_406 = SOFT_311.replace("~311k", "~406k")
HARD_521 = ("[context-guard] This thread's context is ~521k tokens, above the "
            "500k hard ceiling. Every call re-reads all of it. Tell the user the "
            "number first. Finish the current request, then STOP: do not start "
            "further work in this thread; recommend $savepoint followed by /compact "
            "in the Codex CLI (or a fresh task). Continue past that only if the "
            "user explicitly says to keep working at this size.\n")


def usage_event(tokens, cached=0, total_input=None, window=700_000):
    last = {
        "input_tokens": tokens,
        "cached_input_tokens": cached,
        "output_tokens": 37,
        "total_tokens": tokens + 37,
    }
    return {
        "type": "event_msg",
        "payload": {
            "type": "token_count",
            "info": {
                "last_token_usage": last,
                "total_token_usage": dict(
                    last, input_tokens=total_input if total_input is not None else tokens),
                "model_context_window": window,
            },
        },
    }


class ContextGuardTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.base = Path(self.temp.name)
        self.state = self.base / "state"
        self.sessions = self.base / "sessions"
        self.sessions.mkdir()
        self.config = self.base / "guard.json"
        self.config.write_text(json.dumps({
            "context_soft": 300_000,
            "context_hard": 500_000,
            "state_dir": str(self.state),
            "sessions_dir": str(self.sessions),
        }))
        self.rollout = self.sessions / "rollout.jsonl"
        self.rollout.touch()
        self.env = os.environ.copy()
        self.env["CODEX_WASTE_GUARD_CONFIG"] = str(self.config)
        self.turn = 0

    def tearDown(self):
        self.temp.cleanup()

    def append(self, event, path=None):
        target = path or self.rollout
        with target.open("a", encoding="utf-8") as stream:
            json.dump(event, stream, separators=(",", ":"))
            stream.write("\n")

    def invoke(self, path=None, session_id="parent-session"):
        self.turn += 1
        hook_input = {
            "transcript_path": str(path or self.rollout),
            "session_id": session_id,
            "turn_id": "turn-{}".format(self.turn),
        }
        result = subprocess.run(
            [sys.executable, str(SCRIPT)],
            input=json.dumps(hook_input),
            text=True,
            capture_output=True,
            env=self.env,
            timeout=10,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr, "")
        return result.stdout

    def test_exact_threshold_sequence(self):
        outputs = []
        self.append(usage_event(120_000, cached=60_000))
        outputs.append(self.invoke())
        self.append(usage_event(311_000, cached=155_500))
        outputs.append(self.invoke())
        outputs.append(self.invoke())
        self.append(usage_event(406_000, cached=203_000))
        outputs.append(self.invoke())
        self.append(usage_event(521_000, cached=260_500))
        outputs.append(self.invoke())
        outputs.append(self.invoke())

        self.append({
            "type": "compacted",
            "payload": {
                "latest_token_usage_record": usage_event(521_000)["payload"]["info"],
            },
        })
        outputs.append(self.invoke())
        self.append(usage_event(91_000, cached=80_000))
        outputs.append(self.invoke())

        self.assertEqual(outputs, [
            "", SOFT_311, "", SOFT_406, HARD_521, HARD_521, "", "",
        ])

    def test_each_compaction_shape_rejects_replayed_usage(self):
        compact_events = [
            {"type": "compacted", "payload": {
                "latest_token_usage_record": usage_event(311_000)["payload"]["info"]}},
            {"type": "event_msg", "payload": {"type": "context_compacted"}},
            {"type": "response_item", "payload": {"type": "compaction"}},
        ]
        for number, compact_event in enumerate(compact_events):
            with self.subTest(compaction=compact_event["type"]):
                rollout = self.sessions / "compact-{}.jsonl".format(number)
                rollout.touch()
                self.append(usage_event(311_000), rollout)
                self.assertEqual(self.invoke(rollout), SOFT_311)
                self.append(compact_event, rollout)
                self.assertEqual(self.invoke(rollout), "")
                self.append(usage_event(311_000), rollout)
                self.assertEqual(self.invoke(rollout), "")
                self.append(usage_event(312_000), rollout)
                self.assertEqual(
                    self.invoke(rollout), SOFT_311.replace("~311k", "~312k"))

    def test_input_tokens_are_inclusive_of_cached_tokens(self):
        self.append(usage_event(311_000, cached=290_000))
        self.assertEqual(self.invoke(), SOFT_311)

    def test_below_soft_resets_the_band(self):
        self.append(usage_event(311_000))
        self.assertEqual(self.invoke(), SOFT_311)
        self.append(usage_event(91_000))
        self.assertEqual(self.invoke(), "")
        self.append(usage_event(311_000, total_input=713_000))
        self.assertEqual(self.invoke(), SOFT_311)

    def test_growing_total_marks_identical_last_usage_as_fresh_after_compaction(self):
        self.append(usage_event(311_000, total_input=311_000))
        self.assertEqual(self.invoke(), SOFT_311)
        self.append({"type": "compacted"})
        self.append(usage_event(311_000, total_input=311_000))
        self.assertEqual(self.invoke(), "")
        self.append(usage_event(311_000, total_input=622_000))
        self.assertEqual(self.invoke(), SOFT_311)

    def test_huge_compacted_record_invalidates_high_context(self):
        self.append(usage_event(521_000))
        self.assertEqual(self.invoke(), HARD_521)
        self.append({
            "timestamp": "2026-09-13T00:00:00Z",
            "type": "compacted",
            "payload": {
                "replacement_history": "x" * (5 * 1024 * 1024),
                "latest_token_usage_record": usage_event(521_000)["payload"]["info"],
            },
        })
        self.assertEqual(self.invoke(), "")

    def test_null_info_and_unknown_rollout_are_silent(self):
        self.append({"type": "event_msg", "payload": {
            "type": "token_count", "info": None}})
        self.assertEqual(self.invoke(), "")

        missing = self.base / "missing.jsonl"
        self.assertEqual(self.invoke(missing), "")

        outside = self.base / "outside.jsonl"
        outside.write_text(json.dumps(usage_event(521_000)) + "\n")
        self.assertEqual(self.invoke(outside), "")

        result = subprocess.run(
            [sys.executable, str(SCRIPT)],
            input=json.dumps({"session_id": "not-enough", "turn_id": "t"}),
            text=True,
            capture_output=True,
            env=self.env,
            timeout=10,
        )
        self.assertEqual((result.returncode, result.stdout, result.stderr), (0, "", ""))

        malformed = subprocess.run(
            [sys.executable, str(SCRIPT)], input="{", text=True,
            capture_output=True, env=self.env, timeout=10,
        )
        self.assertEqual(
            (malformed.returncode, malformed.stdout, malformed.stderr),
            (0, "", ""),
        )

    def test_malformed_tail_is_revisited_without_losing_later_usage(self):
        self.append(usage_event(311_000))
        self.assertEqual(self.invoke(), SOFT_311)
        with self.rollout.open("ab") as stream:
            stream.write(b'{"type":"event_msg"')
        self.assertEqual(self.invoke(), "")
        with self.rollout.open("ab") as stream:
            stream.write(b"\n")
            stream.write((json.dumps(usage_event(406_000)) + "\n").encode("utf-8"))
        self.assertEqual(self.invoke(), SOFT_406)

    def test_parent_session_id_does_not_merge_distinct_agent_rollouts(self):
        second = self.sessions / "agent-rollout.jsonl"
        second.touch()
        self.append(usage_event(311_000), self.rollout)
        self.append(usage_event(311_000), second)
        self.assertEqual(self.invoke(self.rollout, "same-parent"), SOFT_311)
        self.assertEqual(self.invoke(second, "same-parent"), SOFT_311)

    def test_concurrent_prompts_emit_one_soft_band_nudge(self):
        self.append(usage_event(311_000))
        hook_input = json.dumps({
            "transcript_path": str(self.rollout),
            "session_id": "same-parent",
            "turn_id": "concurrent",
        })
        processes = [subprocess.Popen(
            [sys.executable, str(SCRIPT)], stdin=subprocess.PIPE,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            env=self.env,
        ) for _ in range(8)]
        results = [process.communicate(hook_input, timeout=10) for process in processes]
        self.assertTrue(all(process.returncode == 0 for process in processes))
        self.assertTrue(all(stderr == "" for _, stderr in results))
        self.assertEqual([stdout for stdout, _ in results].count(SOFT_311), 1)
        self.assertEqual([stdout for stdout, _ in results].count(""), 7)

    def test_state_contains_only_bounded_metadata(self):
        marker = "private-prompt-marker"
        self.append({"type": "response_item", "payload": {
            "type": "message", "content": marker}})
        self.append(usage_event(311_000))
        self.assertEqual(self.invoke(session_id="sensitive-session"), SOFT_311)
        state_text = "\n".join(
            path.read_text(errors="replace")
            for path in self.state.rglob("*.json")
        )
        self.assertTrue(state_text)
        self.assertNotIn(marker, state_text)
        self.assertNotIn(str(self.rollout), state_text)
        self.assertNotIn("sensitive-session", state_text)
        self.assertIn('"model_context_window":700000', state_text)

        log_text = (self.state / "guard.log").read_text()
        self.assertIn("model_context_window=700000", log_text)
        self.assertNotIn(marker, log_text)
        self.assertNotIn(str(self.rollout), log_text)
        self.assertNotIn("sensitive-session", log_text)

    def test_large_rollout_uses_tail_then_incremental_cursor(self):
        with self.rollout.open("wb") as stream:
            stream.write(b"x" * (17 * 1024 * 1024))
            stream.write(b"\n")
            stream.write((json.dumps(usage_event(311_000)) + "\n").encode("utf-8"))
        self.assertEqual(self.invoke(), SOFT_311)

        state_files = list(self.state.glob("context-*.json"))
        self.assertEqual(len(state_files), 1)
        first_state = json.loads(state_files[0].read_text())
        self.assertEqual(first_state["offset"], self.rollout.stat().st_size)

        self.append(usage_event(406_000))
        self.assertEqual(self.invoke(), SOFT_406)
        second_state = json.loads(state_files[0].read_text())
        self.assertEqual(second_state["offset"], self.rollout.stat().st_size)


if __name__ == "__main__":
    unittest.main()
