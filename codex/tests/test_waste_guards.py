import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
HOOKS = ROOT / "hooks"
SCRIPT = HOOKS / "guard.py"
sys.path.insert(0, str(HOOKS))
import guard  # noqa: E402
import runtime  # noqa: E402


def record(kind, payload):
    return json.dumps({"type": kind, "payload": payload}, separators=(",", ":")) + "\n"


def token(total):
    return record(
        "event_msg",
        {
            "type": "token_count",
            "info": {
                "last_token_usage": {"input_tokens": 1},
                "total_token_usage": {"total_tokens": total},
            },
        },
    )


def call(call_id, name="read_file"):
    return record("response_item", {"type": "function_call", "name": name, "call_id": call_id})


class WasteGuardTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.sessions = self.root / "sessions"
        self.sessions.mkdir()
        self.state = self.root / "state"
        self.config_path = self.root / "guard.json"
        self.config = {
            "mode": {
                "taskoutput": "enforce",
                "agentmodel": "enforce",
                "readsize": "enforce",
                "pdf": "enforce",
                "budget": "enforce",
                "reread": "enforce",
            },
            "read_max_bytes": 100,
            "budget_calls": 2,
            "budget_allowed_after": ["Write", "Edit", "apply_patch", "send_message"],
            "reread_window_min": 60,
            "reread_grace_sec": 120,
            "exempt_paths": [],
            "state_dir": str(self.state),
            "sessions_dir": str(self.sessions),
            "attribution_verified": False,
            "attribution_retry_count": 1,
            "attribution_retry_delay_sec": 0,
        }
        self.write_config()

    def tearDown(self):
        self.temp.cleanup()

    def write_config(self, **changes):
        for key, value in changes.items():
            if key == "mode":
                self.config["mode"].update(value)
            else:
                self.config[key] = value
        self.config_path.write_text(json.dumps(self.config), encoding="utf-8")

    def invoke(self, tool, tool_input, call_id="hook-call", session_id="parent", transcript_path=None):
        payload = {
            "hook_event_name": "PreToolUse",
            "session_id": session_id,
            "turn_id": "turn",
            "tool_use_id": call_id,
            "tool_name": tool,
            "tool_input": tool_input,
            "cwd": str(self.root),
            "transcript_path": str(transcript_path) if transcript_path else None,
        }
        env = dict(os.environ)
        env["CODEX_WASTE_GUARD_CONFIG"] = str(self.config_path)
        return subprocess.run(
            [sys.executable, str(SCRIPT)],
            input=json.dumps(payload),
            text=True,
            capture_output=True,
            env=env,
            check=False,
        )

    def rollout(self, identity, lines, parent=None, guardian=False):
        directory = self.sessions / "2026" / "09" / "13"
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / f"rollout-{identity}.jsonl"
        if parent:
            if guardian:
                subagent = {"other": "guardian"}
            else:
                subagent = {
                    "thread_spawn": {
                        "parent_thread_id": parent,
                        "depth": 1,
                        "agent_path": f"/root/{identity}",
                    }
                }
            source = {"subagent": subagent}
        else:
            source = {"origin": "cli"}
        meta = {
            "id": identity,
            "session_id": identity,
            "parent_thread_id": parent,
            "source": source,
        }
        path.write_text(record("session_meta", meta) + "".join(lines), encoding="utf-8")
        return path

    def append(self, path, *lines):
        with path.open("a", encoding="utf-8") as handle:
            handle.write("".join(lines))

    def assertDenied(self, result, rule):
        self.assertEqual(result.returncode, 2, result)
        self.assertIn(f"[guard:{rule}]", result.stderr)
        self.assertEqual(result.stdout, "")

    def test_taskoutput_denies_read_and_shell_polling(self):
        task = self.root / "tasks" / "worker.output"
        task.parent.mkdir()
        task.write_text("synthetic", encoding="utf-8")
        self.assertDenied(self.invoke("Read", {"file_path": str(task), "limit": 1}), "taskoutput")
        self.assertDenied(self.invoke("Bash", {"command": shlex.join(["tail", "-n", "1", str(task)])}), "taskoutput")

    def test_agent_spawn_requires_explicit_model_except_genuine_fork(self):
        self.assertDenied(
            self.invoke("Agent", {"task_name": "worker", "message": "synthetic"}),
            "agentmodel",
        )
        explicit = self.invoke(
            "Agent", {"task_name": "worker", "message": "synthetic", "model": "gpt-5.6-sol"}
        )
        fork = self.invoke("Agent", {"subagent_type": "fork", "message": "synthetic"})
        self.assertEqual(explicit.returncode, 0)
        self.assertEqual(fork.returncode, 0)

    def test_large_read_needs_positive_limit_and_offset_is_not_enough(self):
        large = self.root / "large.txt"
        large.write_text("x" * 101, encoding="utf-8")
        self.assertDenied(self.invoke("Read", {"file_path": str(large), "offset": 50}), "readsize")
        self.assertEqual(self.invoke("Read", {"file_path": str(large), "limit": 10}).returncode, 0)
        self.assertDenied(self.invoke("Bash", {"command": shlex.join(["cat", "--", str(large)])}), "readsize")
        self.assertEqual(self.invoke("Bash", {"command": shlex.join(["head", "-n", "2", str(large)])}).returncode, 0)

    def test_pdf_needs_pages_for_adapter_and_plain_cat(self):
        pdf = self.root / "sample.pdf"
        pdf.write_bytes(b"%PDF synthetic")
        self.assertDenied(self.invoke("read_file", {"path": str(pdf)}), "pdf")
        self.assertEqual(self.invoke("read_file", {"path": str(pdf), "pages": "1-2"}).returncode, 0)
        self.assertDenied(self.invoke("Bash", {"command": shlex.join(["cat", str(pdf)])}), "pdf")

    def test_subagent_budget_counts_api_responses_and_allows_only_report_tools(self):
        self.write_config(attribution_verified=True)
        child = self.rollout("child", [token(10), token(20), call("budget-call")], parent="parent")
        result = self.invoke("read_file", {"path": str(self.root / "missing.txt")}, "budget-call", transcript_path=child)
        self.assertDenied(result, "budget")
        self.append(child, call("patch-call", "apply_patch"))
        allowed = self.invoke("apply_patch", {"command": "*** Begin Patch\n*** End Patch"}, "patch-call", transcript_path=child)
        self.assertEqual(allowed.returncode, 0)
        self.append(child, call("shell-call", "Bash"))
        shell = self.invoke("Bash", {"command": "echo report > result.txt"}, "shell-call", transcript_path=child)
        self.assertDenied(shell, "budget")

    def test_unchanged_reread_denies_second_and_exact_retry_passes(self):
        self.write_config(attribution_verified=True)
        target = self.root / "small.txt"
        target.write_text("synthetic", encoding="utf-8")
        main = self.rollout("parent", [call("read-1")])
        args = {"path": str(target)}
        self.assertEqual(self.invoke("read_file", args, "read-1", transcript_path=main).returncode, 0)
        self.append(main, call("read-2"))
        self.assertDenied(self.invoke("read_file", args, "read-2", transcript_path=main), "reread")
        self.append(main, call("read-3"))
        self.assertEqual(self.invoke("read_file", args, "read-3", transcript_path=main).returncode, 0)

    def test_reread_grace_requires_identical_tool_input(self):
        self.write_config(attribution_verified=True)
        target = self.root / "small.txt"
        target.write_text("synthetic", encoding="utf-8")
        main = self.rollout("parent", [call("read-1")])
        args = {"path": str(target)}
        self.assertEqual(self.invoke("read_file", args, "read-1", transcript_path=main).returncode, 0)
        self.append(main, call("read-2"))
        self.assertDenied(self.invoke("read_file", args, "read-2", transcript_path=main), "reread")
        self.append(main, call("read-3"))
        changed = {"path": str(target), "encoding": "utf-8"}
        self.assertDenied(self.invoke("read_file", changed, "read-3", transcript_path=main), "reread")

    def test_offset_only_small_read_is_not_an_unbounded_reread(self):
        self.write_config(attribution_verified=True)
        target = self.root / "small.txt"
        target.write_text("synthetic", encoding="utf-8")
        main = self.rollout("parent", [call("read-1")])
        args = {"path": str(target), "offset": 1}
        self.assertEqual(self.invoke("read_file", args, "read-1", transcript_path=main).returncode, 0)
        self.append(main, call("read-2"))
        self.assertEqual(self.invoke("read_file", args, "read-2", transcript_path=main).returncode, 0)
        self.assertFalse(list(self.state.glob("reread-*.json")))

    def test_attribution_gate_defaults_off_for_budget_and_reread(self):
        child = self.rollout("child", [token(10), token(20), call("read-1"), call("read-2")], parent="parent")
        target = self.root / "small.txt"
        target.write_text("synthetic", encoding="utf-8")
        first = self.invoke("read_file", {"path": str(target)}, "read-1", transcript_path=child)
        second = self.invoke("read_file", {"path": str(target)}, "read-2", transcript_path=child)
        self.assertEqual(first.returncode, 0)
        self.assertEqual(second.returncode, 0)
        self.assertFalse(list(self.state.glob("usage-*.json")))
        self.assertFalse(list(self.state.glob("reread-*.json")))
        self.assertFalse(runtime.load_config(self.root / "missing.json")["attribution_verified"])

    def test_public_policy_has_portable_and_conservative_defaults(self):
        for path in (HOOKS / "guard.json", self.root / "missing.json"):
            with self.subTest(path=path):
                config = runtime.load_config(path)
                self.assertEqual(config["exempt_paths"], [])
                self.assertFalse(config["attribution_verified"])
                self.assertFalse(config["attribution_probe"])
                self.assertEqual(runtime.state_root(config), ROOT / "cache" / "waste-guards")

    def test_exact_child_match_isolated_from_high_usage_sibling(self):
        self.write_config(attribution_verified=True)
        high = self.rollout("high", [token(10), token(20), call("other")], parent="parent")
        low = self.rollout("low", [token(10), call("target")], parent="parent")
        result = self.invoke("read_file", {"path": str(self.root / "missing")}, "target", transcript_path=high)
        self.assertEqual(result.returncode, 0)
        self.assertTrue(list(self.state.glob("usage-*.json")))
        self.assertNotIn("low", next(self.state.glob("usage-*.json")).name)

    def test_no_match_unrelated_family_guardian_and_nested_id_never_assume_main(self):
        self.write_config(attribution_verified=True)
        self.rollout(
            "nested",
            [token(10), token(20), record("event_msg", {"type": "message", "call_id": "target"})],
            parent="parent",
        )
        self.rollout("unrelated", [token(10), token(20), call("target")], parent="other-parent")
        self.rollout("guardian", [token(10), token(20), call("target")], parent="parent", guardian=True)
        result = self.invoke("read_file", {"path": str(self.root / "missing")}, "target")
        self.assertEqual(result.returncode, 0)
        self.assertFalse(list(self.state.glob("usage-*.json")))

    def test_function_call_output_with_same_id_is_not_attributed(self):
        self.write_config(attribution_verified=True)
        self.rollout(
            "child",
            [token(10), token(20), record("response_item", {"type": "function_call_output", "call_id": "target"})],
            parent="parent",
        )
        result = self.invoke("read_file", {"path": str(self.root / "missing")}, "target")
        self.assertEqual(result.returncode, 0)
        self.assertFalse(list(self.state.glob("usage-*.json")))

    def test_repeated_totals_deduplicate_and_incremental_compaction_counts_new_epoch(self):
        self.write_config(attribution_verified=True)
        child = self.rollout("child", [token(10), token(10), call("first")], parent="parent")
        first = self.invoke("read_file", {"path": str(self.root / "missing")}, "first", transcript_path=child)
        self.assertEqual(first.returncode, 0)
        self.append(child, json.dumps({"type": "compacted"}) + "\n", token(5), call("second"))
        second = self.invoke("read_file", {"path": str(self.root / "missing")}, "second", transcript_path=child)
        self.assertDenied(second, "budget")
        usage = runtime.read_json(next(self.state.glob("usage-*.json")))
        self.assertEqual(usage["calls"], 2)

    def test_all_compaction_record_shapes_start_a_new_usage_epoch(self):
        conf = dict(self.config)
        conf["state_dir"] = str(self.state)
        markers = [
            json.dumps({"type": "compacted"}) + "\n",
            record("event_msg", {"type": "context_compacted"}),
            record("response_item", {"type": "compaction"}),
        ]
        for index, marker in enumerate(markers):
            with self.subTest(index=index):
                path = self.root / f"usage-{index}.jsonl"
                path.write_text(token(10) + token(10) + marker + token(5), encoding="utf-8")
                self.assertEqual(guard.count_api_responses(conf, f"agent-{index}", path), 2)
                self.assertEqual(guard.count_api_responses(conf, f"agent-{index}", path), 2)

    def test_stale_token_total_after_compaction_is_not_a_new_response(self):
        conf = dict(self.config)
        conf["state_dir"] = str(self.state)
        path = self.root / "stale.jsonl"
        path.write_text(
            token(10) + record("event_msg", {"type": "context_compacted"}) + token(10),
            encoding="utf-8",
        )
        self.assertEqual(guard.count_api_responses(conf, "stale-agent", path), 1)

    def test_usage_scan_skips_large_partial_nonusage_record_in_bounded_chunks(self):
        conf = dict(self.config)
        conf.update({"state_dir": str(self.state), "usage_record_max_bytes": 1024})
        path = self.root / "large-record.jsonl"
        huge = record("response_item", {"type": "message", "text": "x" * 3000}).rstrip("\n")
        split = 2000
        path.write_text(token(10) + huge[:split], encoding="utf-8")
        self.assertEqual(guard.count_api_responses(conf, "large-agent", path), 1)
        with path.open("a", encoding="utf-8") as handle:
            handle.write(huge[split:] + "\n" + token(20))
        self.assertEqual(guard.count_api_responses(conf, "large-agent", path), 2)

    def test_directory_exemption_applies_only_to_size_and_pdf(self):
        exempt = self.root / "exempt"
        exempt.mkdir()
        pdf = exempt / "large.pdf"
        pdf.write_bytes(b"%PDF" + b"x" * 200)
        self.write_config(attribution_verified=True, exempt_paths=[str(exempt)])
        main = self.rollout("parent", [call("read-1")])
        args = {"path": str(pdf)}
        first = self.invoke("read_file", args, "read-1", transcript_path=main)
        self.assertEqual(first.returncode, 0)
        self.append(main, call("read-2"))
        self.assertDenied(self.invoke("read_file", args, "read-2", transcript_path=main), "reread")

    def test_pages_field_does_not_bound_a_non_pdf_read(self):
        target = self.root / "large.txt"
        target.write_text("x" * 200, encoding="utf-8")
        self.assertDenied(self.invoke("read_file", {"path": str(target), "pages": "1-2"}), "readsize")

    def test_probe_resolves_attribution_without_enforcing_gated_rules(self):
        self.write_config(attribution_probe=True)
        child = self.rollout("child", [token(10), token(20), call("probe-call")], parent="parent")
        result = self.invoke(
            "read_file",
            {"path": str(self.root / "missing")},
            "probe-call",
            transcript_path=child,
        )
        self.assertEqual(result.returncode, 0)
        log = (self.state / "guard.log").read_text(encoding="utf-8")
        self.assertIn("PROBE attribution=subagent", log)
        self.assertFalse(list(self.state.glob("usage-*.json")))

    def test_read_denied_by_another_rule_does_not_poison_reread_state(self):
        target = self.root / "large.txt"
        target.write_text("x" * 200, encoding="utf-8")
        self.write_config(attribution_verified=True)
        main = self.rollout("parent", [call("read-1")])
        args = {"path": str(target)}
        self.assertDenied(self.invoke("read_file", args, "read-1", transcript_path=main), "readsize")
        self.assertFalse(list(self.state.glob("reread-*.json")))
        self.write_config(mode={"readsize": "off"})
        self.append(main, call("read-2"))
        self.assertEqual(self.invoke("read_file", args, "read-2", transcript_path=main).returncode, 0)
        self.append(main, call("read-3"))
        self.assertDenied(self.invoke("read_file", args, "read-3", transcript_path=main), "reread")

    def test_unknown_adapters_and_arbitrary_shell_readers_are_not_claimed(self):
        large = self.root / "large.txt"
        large.write_text("x" * 200, encoding="utf-8")
        unknown = self.invoke("mcp__unknown__read_file", {"path": str(large)})
        shell = self.invoke("Bash", {"command": f"python3 -c 'open(\"{large}\").read()'"})
        self.assertEqual(unknown.returncode, 0)
        self.assertEqual(shell.returncode, 0)

    def test_malformed_stdin_and_schema_fail_open_without_echoing_input(self):
        env = dict(os.environ)
        env["CODEX_WASTE_GUARD_CONFIG"] = str(self.config_path)
        malformed = subprocess.run(
            [sys.executable, str(SCRIPT)], input="not-json", text=True, capture_output=True, env=env
        )
        unknown = subprocess.run(
            [sys.executable, str(SCRIPT)],
            input=json.dumps({"tool_name": "Read", "tool_input": "private-synthetic"}),
            text=True,
            capture_output=True,
            env=env,
        )
        self.assertEqual(malformed.returncode, 0)
        self.assertEqual(unknown.returncode, 0)
        self.assertNotIn("private-synthetic", (self.state / "guard.log").read_text(encoding="utf-8"))

    def test_update_json_tuple_contract_and_hashed_state_identity(self):
        conf = dict(self.config)
        path = runtime.state_path(conf, "context", "sensitive-agent-id")
        result = runtime.update_json(path, lambda state: ({"band": 3}, "ok"))
        self.assertEqual(result, "ok")
        self.assertEqual(runtime.read_json(path), {"band": 3})
        self.assertNotIn("sensitive-agent-id", path.name)


if __name__ == "__main__":
    unittest.main()
