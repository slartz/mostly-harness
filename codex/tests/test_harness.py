import contextlib
import base64
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

import harness
from harness import tomli


class HarnessTests(unittest.TestCase):
    def setUp(self):
        harness.CACHE.mkdir(exist_ok=True)
        self.home_temp = tempfile.TemporaryDirectory(prefix="codex-harness-home-")
        self.artifact_temp = tempfile.TemporaryDirectory(
            prefix="test-", dir=str(harness.CACHE)
        )
        self.home = Path(self.home_temp.name).resolve()
        self.artifacts = Path(self.artifact_temp.name).resolve()
        self.lock_patch = mock.patch.object(harness, "LOCK_ROOT", self.artifacts / "locks")
        self.lock_patch.start()

    def tearDown(self):
        self.lock_patch.stop()
        self.artifact_temp.cleanup()
        self.home_temp.cleanup()

    def write_config(self, raw):
        target = self.home / ".codex" / "config.toml"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(raw)
        return target

    def make_plan(self, name="plan.json"):
        path = self.artifacts / name
        plan, actual = harness.create_plan(str(self.home), str(path))
        self.assertEqual(actual, path)
        return plan, path

    def test_plan_apply_status_and_rollback_preserve_unmanaged_config_bytes(self):
        original = (
            b'# personal config\n'
            b'approval_policy = "on-request"\n'
            b'model = "old-model"  # retain this comment\n'
            b'unrelated = { token = "DO_NOT_COPY" }\n'
            b'\n'
            b'[agents]\n'
            b'enabled=false # worker switch\n'
            b'extra = "keep"\n'
            b'\n'
            b'[features]\n'
            b'web_search = true\n'
        )
        config = self.write_config(original)
        os.chmod(config, 0o640)
        plan, plan_path = self.make_plan()

        plan_text = plan_path.read_text()
        self.assertNotIn("DO_NOT_COPY", plan_text)
        self.assertNotIn("approval_policy", plan_text)
        self.assertEqual(
            {entry["name"] for entry in plan["targets"]},
            {
                "agents",
                "config",
                "agent:harness-planner.toml",
                "agent:harness-builder.toml",
                "agent:harness-summarizer.toml",
                "skill",
            },
        )
        self.assertEqual(stat_mode(plan_path), 0o600)
        self.assertTrue(all("sha256" in source for source in plan["sources"]))
        source_names = {source["name"] for source in plan["sources"]}
        self.assertIn("codex/harness.py", source_names)
        self.assertIn("shared/rules/shared.md", source_names)
        self.assertIn("shared/skills/savepoint/SKILL.md", source_names)
        self.assertIn("codex/model_contract.py", source_names)
        self.assertEqual(
            {item["key"] for item in plan["changes"]["config"]},
            {
                "model",
                "model_reasoning_effort",
                "agents.enabled",
                "agents.max_concurrent_threads_per_session",
            },
        )

        with contextlib.redirect_stdout(io.StringIO()):
            receipt_path = harness.apply_plan(str(plan_path))
        active = config.read_bytes()
        parsed = tomli.loads(active.decode("utf-8"))
        desired = harness._desired_config()
        self.assertEqual(parsed["model"], desired["model"])
        self.assertEqual(
            parsed["model_reasoning_effort"], desired["model_reasoning_effort"]
        )
        self.assertIs(parsed["agents"]["enabled"], True)
        self.assertEqual(parsed["agents"]["max_concurrent_threads_per_session"], 3)
        self.assertEqual(parsed["approval_policy"], "on-request")
        self.assertEqual(parsed["unrelated"]["token"], "DO_NOT_COPY")
        self.assertEqual(parsed["agents"]["extra"], "keep")
        self.assertIn(b'# personal config\n', active)
        self.assertIn(b'  # retain this comment\n', active)
        self.assertIn(b'# worker switch\n', active)
        self.assertIn(b'[features]\nweb_search = true\n', active)
        self.assertEqual(stat_mode(config), 0o640)

        agents = self.home / ".codex" / "AGENTS.md"
        self.assertTrue(agents.read_bytes().startswith(harness.MANAGED_HTML.encode()))
        expected_agents = harness._agent_outputs()
        for name in harness.AGENT_NAMES:
            target = self.home / ".codex" / "agents" / name
            self.assertEqual(target.read_bytes(), expected_agents[name])
        skill = self.home / ".agents" / "skills" / "savepoint"
        self.assertTrue(skill.is_symlink())
        self.assertEqual(os.readlink(skill), str(harness.SKILL_SOURCE))

        receipt_text = receipt_path.read_text()
        self.assertNotIn("DO_NOT_COPY", receipt_text)
        self.assertNotIn("approval_policy", receipt_text)
        self.assertNotIn(original.decode("utf-8"), receipt_text)
        self.assertEqual(stat_mode(receipt_path), 0o600)

        with contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertTrue(harness.status(str(self.home)))
        status = json.loads(output.getvalue())
        self.assertTrue(status["active"])
        self.assertTrue(all(value == "active" for value in status["targets"].values()))

        with contextlib.redirect_stdout(io.StringIO()) as output:
            repeated = harness.apply_plan(str(plan_path))
        self.assertEqual(repeated, receipt_path)
        self.assertIn("Already applied", output.getvalue())

        with contextlib.redirect_stdout(io.StringIO()):
            harness.rollback_receipt(str(receipt_path))
        self.assertEqual(config.read_bytes(), original)
        self.assertEqual(stat_mode(config), 0o640)
        self.assertFalse(agents.exists())
        self.assertFalse(skill.exists())
        with contextlib.redirect_stdout(io.StringIO()) as output:
            harness.rollback_receipt(str(receipt_path))
        self.assertIn("Already rolled back", output.getvalue())

    def test_empty_config_and_missing_parents_round_trip_exactly(self):
        config = self.write_config(b"")
        plan, path = self.make_plan()
        receipt = harness.apply_plan(str(path))
        parsed = tomli.loads(config.read_text())
        self.assertEqual(parsed["model"], harness._desired_config()["model"])
        self.assertEqual(parsed["agents"]["max_concurrent_threads_per_session"], 3)
        harness.rollback_receipt(str(receipt))
        self.assertEqual(config.read_bytes(), b"")

    def test_rollback_restores_prior_managed_file_and_relative_skill_link(self):
        agents = self.home / ".codex" / "AGENTS.md"
        agents.parent.mkdir()
        original_agents = harness._managed_output(b"prior instructions\n", "html")
        agents.write_bytes(original_agents)
        agents.chmod(0o640)
        skill = self.home / ".agents" / "skills" / "savepoint"
        skill.parent.mkdir(parents=True)
        original_link = os.path.relpath(harness.SKILL_SOURCE, skill.parent)
        skill.symlink_to(original_link, target_is_directory=True)
        unused_plan, path = self.make_plan()
        receipt = harness.apply_plan(str(path))

        self.assertNotEqual(agents.read_bytes(), original_agents)
        self.assertEqual(os.readlink(skill), str(harness.SKILL_SOURCE))
        harness.rollback_receipt(str(receipt))
        self.assertEqual(agents.read_bytes(), original_agents)
        self.assertEqual(stat_mode(agents), 0o640)
        self.assertEqual(os.readlink(skill), original_link)

    def test_plan_refuses_unmanaged_generated_file(self):
        target = self.home / ".codex" / "AGENTS.md"
        target.parent.mkdir(parents=True)
        target.write_text("user-owned instructions\n")
        with self.assertRaisesRegex(harness.HarnessError, "unmanaged file conflicts"):
            self.make_plan()
        self.assertEqual(target.read_text(), "user-owned instructions\n")

    def test_plan_refuses_edited_prior_managed_output(self):
        target = self.home / ".codex" / "AGENTS.md"
        target.parent.mkdir(parents=True)
        target.write_bytes(harness._render_agents() + b"user edit\n")
        with self.assertRaisesRegex(harness.HarnessError, "unmanaged file conflicts"):
            self.make_plan()

    def test_plan_refuses_symlinked_target_ancestor(self):
        outside_temp = tempfile.TemporaryDirectory(prefix="codex-harness-outside-")
        self.addCleanup(outside_temp.cleanup)
        os.symlink(outside_temp.name, self.home / ".codex")
        with self.assertRaisesRegex(harness.HarnessError, "symlinked target path"):
            self.make_plan()

    def test_home_symlink_and_protected_claude_home_are_rejected(self):
        real_home = self.home / "real"
        real_home.mkdir()
        link_home = self.home / "linked"
        os.symlink(real_home, link_home)
        with self.assertRaisesRegex(harness.HarnessError, "symlinked path component"):
            harness.create_plan(str(link_home), str(self.artifacts / "linked.json"))

        protected = self.home / "protected-claude"
        protected.mkdir()
        with mock.patch.object(harness, "CLAUDE_HOME", protected):
            with self.assertRaisesRegex(harness.HarnessError, "Claude runtime"):
                harness.create_plan(str(protected), str(self.artifacts / "protected.json"))

    def test_apply_refuses_target_drift_before_any_write(self):
        config = self.write_config(b'model = "old"\n')
        unused_plan, path = self.make_plan()
        changed = b'model = "changed-after-plan"\n'
        config.write_bytes(changed)
        with self.assertRaisesRegex(harness.HarnessError, "target drift"):
            harness.apply_plan(str(path))
        self.assertEqual(config.read_bytes(), changed)
        self.assertFalse((self.home / ".codex" / "AGENTS.md").exists())
        self.assertFalse(Path(str(path) + ".receipt.json").exists())

    def test_rollback_restores_clean_targets_and_retries_after_config_drift(self):
        original = b'approval_policy = "on-request"\n'
        config = self.write_config(original)
        unused_plan, path = self.make_plan()
        receipt = harness.apply_plan(str(path))
        activated = config.read_bytes()
        drifted = activated + b'# intervening edit\n'
        config.write_bytes(drifted)
        agents = self.home / ".codex" / "AGENTS.md"
        roles = self.home / ".codex" / "agents"
        unrelated = roles / "unrelated.toml"
        unrelated.write_bytes(b'description = "unrelated"\n')
        args = ["rollback", "--receipt", str(receipt)]

        with contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(io.StringIO()) as err:
            self.assertEqual(harness.main(args), 2)
        self.assertIn("Rolled back 5 target(s).", out.getvalue())
        self.assertIn("retry the same receipt", err.getvalue())
        self.assertIn(str(config) + ": refusing to overwrite intervening target change", err.getvalue())
        self.assertEqual(config.read_bytes(), drifted)
        self.assertFalse(agents.exists())
        self.assertEqual(list(roles.iterdir()), [unrelated])
        self.assertEqual(unrelated.read_bytes(), b'description = "unrelated"\n')
        self.assertFalse((self.home / ".agents").exists())

        with contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(io.StringIO()) as err:
            self.assertEqual(harness.main(args), 2)
        self.assertEqual(out.getvalue(), "")
        self.assertIn(str(config), err.getvalue())
        self.assertEqual(config.read_bytes(), drifted)

        config.write_bytes(activated)
        with contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(harness.main(args), 0)
        self.assertIn("Rolled back 1 target(s).", out.getvalue())
        self.assertEqual(config.read_bytes(), original)
        with contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(harness.main(args), 0)
        self.assertIn("Already rolled back.", out.getvalue())

    def test_rollback_skips_targets_below_a_symlinked_ancestor(self):
        unused_plan, path = self.make_plan()
        receipt = harness.apply_plan(str(path))
        codex = self.home / ".codex"
        moved = self.home / "elsewhere"
        codex.rename(moved)
        codex.symlink_to(moved, target_is_directory=True)
        agents = moved / "AGENTS.md"
        activated_agents = agents.read_bytes()

        with self.assertRaisesRegex(harness.HarnessError, "symlinked target path component"):
            harness.rollback_receipt(str(receipt))
        self.assertTrue(codex.is_symlink())
        self.assertEqual(agents.read_bytes(), activated_agents)
        self.assertFalse((self.home / ".agents").exists())

    def test_rollback_leaves_a_mode_only_change_in_place(self):
        config = self.write_config(b"")
        config.chmod(0o600)
        unused_plan, path = self.make_plan()
        receipt = harness.apply_plan(str(path))
        activated = config.read_bytes()
        config.chmod(0o640)

        with self.assertRaisesRegex(harness.HarnessError, "intervening target change"):
            harness.rollback_receipt(str(receipt))
        self.assertEqual(config.read_bytes(), activated)
        self.assertEqual(stat_mode(config), 0o640)
        self.assertFalse((self.home / ".codex" / "AGENTS.md").exists())

    def test_receipt_excludes_managed_inline_comment_and_restricts_created_dirs(self):
        secret = "INLINE_SECRET_MUST_NOT_BE_RETAINED"
        config = self.write_config(
            ('model = "old" # {}\n[agents]\nenabled = false\n'.format(secret)).encode()
        )
        unused_plan, path = self.make_plan()
        receipt_path = harness.apply_plan(str(path))
        self.assertIn(secret.encode(), config.read_bytes())
        receipt = json.loads(receipt_path.read_text())
        config_entry = next(item for item in receipt["targets"] if item["name"] == "config")
        inverse_text = b"".join(
            base64.b64decode(edit[field])
            for edit in config_entry["inverse_managed_edits"]
            for field in ("before_b64", "after_b64")
        )
        self.assertNotIn(secret.encode(), inverse_text)

        receipt["created_dirs"].append(str(self.home / "unrelated"))
        receipt["digest"] = harness._digest_record(receipt)
        receipt_path.write_text(json.dumps(receipt))
        with self.assertRaisesRegex(harness.HarnessError, "directory allowlist mismatch"):
            harness.rollback_receipt(str(receipt_path))
        self.assertTrue((self.home / ".codex" / "AGENTS.md").exists())

    def test_partial_apply_failure_recovers_only_touched_targets(self):
        original = b'approval_policy = "on-request"\n'
        config = self.write_config(original)
        unused_plan, path = self.make_plan()
        original_atomic_write = harness._atomic_write
        calls = {"count": 0}

        def fail_second_write(target, data, mode=None):
            calls["count"] += 1
            if calls["count"] == 2:
                raise OSError("injected failure")
            return original_atomic_write(target, data, mode)

        with mock.patch.object(harness, "_atomic_write", side_effect=fail_second_write):
            with self.assertRaisesRegex(harness.HarnessError, "touched targets were recovered"):
                harness.apply_plan(str(path))
        self.assertEqual(config.read_bytes(), original)
        self.assertFalse((self.home / ".codex" / "AGENTS.md").exists())
        self.assertFalse((self.home / ".codex" / "agents").exists())
        self.assertFalse((self.home / ".agents").exists())
        self.assertFalse(Path(str(path) + ".receipt.json").exists())

    def test_apply_recovery_preserves_intervening_target_edit(self):
        original = b'approval_policy = "on-request"\n'
        config = self.write_config(original)
        unused_plan, path = self.make_plan()
        agents = self.home / ".codex" / "AGENTS.md"
        original_atomic_write = harness._atomic_write
        calls = {"count": 0}

        def intervene_before_second_write(target, data, mode=None):
            calls["count"] += 1
            if calls["count"] == 2:
                agents.write_bytes(b"intervening edit\n")
                raise OSError("injected failure")
            return original_atomic_write(target, data, mode)

        with mock.patch.object(
            harness, "_atomic_write", side_effect=intervene_before_second_write
        ):
            with self.assertRaisesRegex(harness.HarnessError, "target changed"):
                harness.apply_plan(str(path))
        self.assertEqual(agents.read_bytes(), b"intervening edit\n")
        self.assertEqual(config.read_bytes(), original)
        self.assertFalse(Path(str(path) + ".receipt.json").exists())

    def test_rollback_checks_for_edits_after_staging_replacement(self):
        config = self.write_config(b'approval_policy = "on-request"\n')
        unused_plan, path = self.make_plan()
        receipt = harness.apply_plan(str(path))
        edited = config.read_bytes() + b'# intervening rollback edit\n'
        original_fsync = os.fsync

        def edit_while_replacement_is_staged(descriptor):
            original_fsync(descriptor)
            config.write_bytes(edited)

        with mock.patch.object(harness.os, "fsync", side_effect=edit_while_replacement_is_staged):
            with self.assertRaisesRegex(harness.HarnessError, "intervening target change"):
                harness.rollback_receipt(str(receipt))
        self.assertEqual(config.read_bytes(), edited)
        self.assertEqual(list((self.home / ".codex").iterdir()), [config])
        self.assertFalse((self.home / ".agents").exists())

    def test_rollback_write_error_leaves_clean_restorations_in_place(self):
        config = self.write_config(b'approval_policy = "on-request"\n')
        unused_plan, path = self.make_plan()
        receipt = harness.apply_plan(str(path))
        active = config.read_bytes()
        agents = self.home / ".codex" / "AGENTS.md"

        with mock.patch.object(harness, "_atomic_write", side_effect=OSError("injected rollback error")):
            with self.assertRaisesRegex(harness.HarnessError, "injected rollback error"):
                harness.rollback_receipt(str(receipt))
        self.assertFalse(agents.exists())
        self.assertFalse((self.home / ".agents").exists())
        self.assertEqual(config.read_bytes(), active)
        harness.rollback_receipt(str(receipt))
        self.assertEqual(config.read_bytes(), b'approval_policy = "on-request"\n')

    def test_new_plan_over_active_state_can_record_noop_receipt(self):
        self.write_config(b"")
        unused_first, first_path = self.make_plan("first.json")
        harness.apply_plan(str(first_path))
        second, second_path = self.make_plan("second.json")
        self.assertTrue(all(item["before"] == item["after"] for item in second["targets"]))
        receipt = harness.apply_plan(str(second_path))
        value = json.loads(receipt.read_text())
        self.assertEqual(value["targets"], [])
        harness.rollback_receipt(str(receipt))
        self.assertTrue(harness.status(str(self.home)))

    def test_plan_and_receipt_must_stay_in_cache(self):
        outside = self.home / "plan.json"
        with self.assertRaisesRegex(harness.HarnessError, "must live under"):
            harness.create_plan(str(self.home), str(outside))

    def test_apply_refuses_symlinked_plan_artifact(self):
        unused_plan, path = self.make_plan()
        link = self.artifacts / "plan-link.json"
        os.symlink(path.name, link)
        with self.assertRaisesRegex(harness.HarnessError, "symlinked artifact"):
            harness.apply_plan(str(link))


def stat_mode(path):
    return path.stat().st_mode & 0o777


if __name__ == "__main__":
    unittest.main()
