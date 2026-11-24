from datetime import date
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
HOOKS = ROOT / "hooks"
SCRIPT = HOOKS / "attribution.py"
sys.path.insert(0, str(HOOKS))
import attribution  # noqa: E402


def record(kind, payload):
    return json.dumps({"type": kind, "payload": payload}, separators=(",", ":")) + "\n"


def turn(turn_id, root_turn_id="shared-root"):
    return record(
        "turn_context",
        {"turn_id": turn_id, "root_turn_id": root_turn_id, "model": "synthetic"},
    )


def call(call_id):
    return record("response_item", {"type": "function_call", "call_id": call_id})


class AttributionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.sessions = self.root / "sessions"
        self.sessions.mkdir()
        self.state = self.root / "state"
        self.config = {
            "sessions_dir": str(self.sessions),
            "state_dir": str(self.state),
            "attribution_verified": True,
            "attribution_probe": False,
            "attribution_head_bytes": 65_536,
            "attribution_tail_bytes": 4096,
            "attribution_max_files": 96,
            "attribution_retry_count": 1,
            "attribution_retry_delay_sec": 0,
        }

    def tearDown(self):
        self.temp.cleanup()

    def rollout(self, identity, *lines, parent=None):
        today = date.today()
        directory = self.sessions / f"{today.year:04d}" / f"{today.month:02d}" / f"{today.day:02d}"
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / f"rollout-{identity}.jsonl"
        source = {"origin": "cli"}
        if parent:
            source = {
                "subagent": {
                    "thread_spawn": {"parent_thread_id": parent, "agent_path": f"/root/{identity}"}
                }
            }
        meta = {"id": identity, "session_id": identity, "source": source}
        path.write_text(record("session_meta", meta) + "".join(lines), encoding="utf-8")
        return path

    def data(self, turn_id="hook-turn", call_id="nested-hook-call", transcript=None):
        return {
            "session_id": "parent",
            "turn_id": turn_id,
            "tool_use_id": call_id,
            "transcript_path": str(transcript) if transcript else None,
        }

    def resolve(self, **changes):
        data = self.data(**changes)
        return attribution.attribute_call(data, self.config)

    def test_unique_child_turn_isolates_sibling_and_main(self):
        main = self.rollout("parent", turn("main-turn"))
        self.rollout("sibling", turn("sibling-turn"), parent="parent")
        child = self.rollout("child", turn("child-turn"), parent="parent")
        result = self.resolve(turn_id="child-turn", transcript=main)
        self.assertEqual((result["kind"], result["identity"], result["path"], result["method"]),
                         ("subagent", "child", child.resolve(), "turn_id"))

    def test_parent_turn_resolves_main(self):
        main = self.rollout("parent", turn("parent-turn"))
        self.rollout("child", turn("child-turn"), parent="parent")
        result = self.resolve(turn_id="parent-turn")
        self.assertEqual((result["kind"], result["identity"], result["path"]),
                         ("main", "parent", main.resolve()))

    def test_missing_duplicate_and_conflicting_turns_fail_safe(self):
        self.rollout("parent", turn("main-turn"))
        one = self.rollout("one", turn("duplicate"), parent="parent")
        self.rollout("two", turn("duplicate"), parent="parent")
        self.assertIsNone(self.resolve(turn_id="missing"))
        self.assertIsNone(self.resolve(turn_id="duplicate"))
        one.write_text(one.read_text(encoding="utf-8") + call("exact"), encoding="utf-8")
        self.assertIsNone(self.resolve(turn_id="main-turn", call_id="exact"))

    def test_root_turn_id_is_never_attribution_evidence(self):
        self.rollout("parent", turn("main-active", "shared"))
        self.rollout("one", turn("one-active", "shared"), parent="parent")
        self.rollout("two", turn("two-active", "shared"), parent="parent")
        self.assertIsNone(self.resolve(turn_id="shared"))

    def test_only_latest_uncompleted_turn_is_active(self):
        child = self.rollout("child", turn("stale"), turn("current"), parent="parent")
        self.assertIsNone(self.resolve(turn_id="stale"))
        self.assertEqual(self.resolve(turn_id="current")["identity"], "child")
        child.write_text(
            child.read_text(encoding="utf-8")
            + record("event_msg", {"type": "task_complete", "turn_id": "current"}),
            encoding="utf-8",
        )
        self.assertIsNone(self.resolve(turn_id="current"))

    def test_cursor_keeps_turn_after_marker_falls_outside_tail(self):
        child = self.rollout("child", turn("long-turn"), parent="parent")
        self.config["attribution_tail_bytes"] = 256
        self.assertEqual(self.resolve(turn_id="long-turn")["identity"], "child")
        for index in range(8):
            with child.open("a", encoding="utf-8") as handle:
                handle.write(record("response_item", {"type": "message", "text": "x" * 80,
                                                       "index": index}))
            self.assertEqual(self.resolve(turn_id="long-turn")["identity"], "child")
        self.assertNotIn(b"long-turn", child.read_bytes()[-256:])
        state_text = "".join(
            path.read_text(encoding="utf-8") for path in self.state.glob("attribution-turn-*.json")
        )
        self.assertNotIn("long-turn", state_text)
        self.assertNotIn(str(child), state_text)

    def test_cursor_invalidates_on_new_turn_completion_and_replacement(self):
        child = self.rollout("child", turn("first"), parent="parent")
        self.assertEqual(self.resolve(turn_id="first")["identity"], "child")
        with child.open("a", encoding="utf-8") as handle:
            handle.write(turn("second"))
        self.assertIsNone(self.resolve(turn_id="first"))
        self.assertEqual(self.resolve(turn_id="second")["identity"], "child")
        with child.open("a", encoding="utf-8") as handle:
            handle.write(record("event_msg", {"type": "task_complete"}))
        self.assertIsNone(self.resolve(turn_id="second"))
        replacement = child.with_suffix(".replacement")
        meta = {"id": "child", "session_id": "child", "source": {"subagent": {
            "thread_spawn": {"parent_thread_id": "parent"}}}}
        replacement.write_text(record("session_meta", meta) + turn("replacement"), encoding="utf-8")
        os.replace(replacement, child)
        self.assertIsNone(self.resolve(turn_id="second"))
        self.assertEqual(self.resolve(turn_id="replacement")["identity"], "child")

    def test_cursor_discards_stale_turn_after_unread_gap_beyond_bound(self):
        child = self.rollout("child", turn("cached"), parent="parent")
        self.config["attribution_tail_bytes"] = 256
        self.assertEqual(self.resolve(turn_id="cached")["identity"], "child")
        with child.open("a", encoding="utf-8") as handle:
            handle.write(record("response_item", {"type": "message", "text": "x" * 2000}))
        self.assertIsNone(self.resolve(turn_id="cached"))
        with child.open("a", encoding="utf-8") as handle:
            handle.write(turn("fresh"))
        self.assertEqual(self.resolve(turn_id="fresh")["identity"], "child")

    def test_malformed_and_oversized_records_are_bounded_and_conservative(self):
        huge = record("response_item", {"type": "message", "text": "x" * 10_000})
        child = self.rollout("child", huge, "not-json\n", turn("visible"), parent="parent")
        self.config["attribution_tail_bytes"] = 512
        self.assertEqual(self.resolve(turn_id="visible")["identity"], "child")
        with child.open("a", encoding="utf-8") as handle:
            handle.write("malformed\n")
        self.assertIsNone(self.resolve(turn_id="visible"))
        with child.open("a", encoding="utf-8") as handle:
            handle.write(turn("visible-again"))
        self.assertEqual(self.resolve(turn_id="visible-again")["identity"], "child")
        with child.open("a", encoding="utf-8") as handle:
            handle.write("{" + "x" * 10_000)
        self.assertIsNone(self.resolve(turn_id="visible-again"))

    def test_existing_exact_call_path_is_retained_and_ambiguity_is_rejected(self):
        child = self.rollout("child", call("exact"), parent="parent")
        result = self.resolve(turn_id="missing", call_id="exact")
        self.assertEqual((result["identity"], result["method"]), ("child", "call_id"))
        self.rollout("sibling", call("exact"), turn("missing"), parent="parent")
        self.assertIsNone(self.resolve(turn_id="missing", call_id="exact"))

    def test_exact_scanner_ignores_valid_json_with_unexpected_shapes(self):
        child = self.rollout(
            "child", "[]\n", record("response_item", []), call("exact"), parent="parent"
        )
        result = self.resolve(turn_id="missing", call_id="exact")
        self.assertEqual((result["identity"], result["path"]), ("child", child.resolve()))

    def test_probe_logs_only_hashed_hook_metadata_for_resolved_and_unknown(self):
        self.config.update({"attribution_verified": False, "attribution_probe": True})
        self.rollout("child-secret", turn("turn-secret"), parent="parent")
        resolved = self.resolve(turn_id="turn-secret", call_id="call-secret")
        self.assertEqual(resolved["method"], "turn_id")
        self.assertIsNone(self.resolve(turn_id="absent-secret", call_id="missing-secret"))
        log = (self.state / "guard.log").read_text(encoding="utf-8")
        self.assertIn("PROBE_RESOLVE resolution=resolved kind=subagent method=turn_id", log)
        self.assertIn("PROBE_RESOLVE resolution=unknown kind=unknown method=none", log)
        for raw in ("turn-secret", "call-secret", "parent", "child-secret", "absent-secret"):
            self.assertNotIn(raw, log)
        for raw in ("turn-secret", "call-secret", "parent"):
            digest = hashlib.sha256(raw.encode()).hexdigest()[:12]
            self.assertIn(digest, log)

    def test_entrypoint_delegates_guard_stdin_stdout_and_exit_behavior(self):
        target = self.root / "large.txt"
        target.write_text("oversized", encoding="utf-8")
        config_path = self.root / "guard.json"
        config = dict(self.config)
        config.update(
            {
                "mode": {"readsize": "enforce", "budget": "off", "reread": "off"},
                "read_max_bytes": 4,
                "attribution_verified": False,
            }
        )
        config_path.write_text(json.dumps(config), encoding="utf-8")
        env = dict(os.environ)
        env["CODEX_WASTE_GUARD_CONFIG"] = str(config_path)
        payload = {
            "session_id": "parent",
            "turn_id": "turn",
            "tool_use_id": "call",
            "tool_name": "read_file",
            "tool_input": {"path": str(target)},
            "cwd": str(self.root),
        }
        denied = subprocess.run(
            [sys.executable, str(SCRIPT)], input=json.dumps(payload), text=True,
            capture_output=True, env=env, check=False,
        )
        malformed = subprocess.run(
            [sys.executable, str(SCRIPT)], input="not-json", text=True,
            capture_output=True, env=env, check=False,
        )
        self.assertEqual((denied.returncode, denied.stdout), (2, ""))
        self.assertIn("[guard:readsize]", denied.stderr)
        self.assertEqual((malformed.returncode, malformed.stdout, malformed.stderr), (0, "", ""))


if __name__ == "__main__":
    unittest.main()
