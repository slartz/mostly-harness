import contextlib
import io
import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest import mock

import harness


class InstructionHarnessTests(unittest.TestCase):
    def setUp(self):
        harness.CACHE.mkdir(exist_ok=True)
        self.home_temp = tempfile.TemporaryDirectory(prefix="codex-instructions-home-")
        self.artifact_temp = tempfile.TemporaryDirectory(
            prefix="instructions-test-", dir=str(harness.CACHE)
        )
        self.home = Path(self.home_temp.name).resolve()
        self.artifacts = Path(self.artifact_temp.name).resolve()
        self.lock_patch = mock.patch.object(harness, "LOCK_ROOT", self.artifacts / "locks")
        self.lock_patch.start()

    def tearDown(self):
        self.lock_patch.stop()
        self.artifact_temp.cleanup()
        self.home_temp.cleanup()

    def test_renderer_concatenates_exact_sources_and_one_guard_block(self):
        rendered = harness._render_agents()
        unused_header, separator, payload = rendered.partition(b"\n")
        self.assertTrue(separator)
        self.assertEqual(
            payload,
            harness.SHARED_RULES.read_bytes()
            + harness.RULES.read_bytes()
            + harness.INSTRUCTION_FALLBACK.read_bytes(),
        )
        self.assertEqual(payload.count(harness.GUARD_BEGIN), 1)
        self.assertEqual(payload.count(harness.GUARD_HEADING), 1)
        self.assertEqual(payload.count(harness.GUARD_END), 1)
        self.assertLess(len(rendered), 32768)
        self.assertTrue(harness._valid_managed_output(rendered, "html"))

    def test_renderer_rejects_reserved_guard_section_in_overlay(self):
        with tempfile.TemporaryDirectory(prefix="instruction-sources-") as raw_directory:
            directory = Path(raw_directory).resolve()
            shared = directory / "shared.md"
            overlay = directory / "rules.md"
            fallback = directory / "fallback.md"
            shared.write_bytes(b"# Shared\n")
            overlay.write_bytes(b"# Overlay\n" + harness.GUARD_HEADING + b"\n")
            fallback.write_bytes(harness.INSTRUCTION_FALLBACK.read_bytes())
            with mock.patch.object(harness, "SHARED_RULES", shared), mock.patch.object(
                harness, "RULES", overlay
            ), mock.patch.object(harness, "INSTRUCTION_FALLBACK", fallback):
                with self.assertRaisesRegex(harness.HarnessError, "reserved guard section"):
                    harness._render_agents()

    def test_renderer_rejects_symlinked_source_ancestor(self):
        with tempfile.TemporaryDirectory(prefix="instruction-symlink-") as raw_directory:
            directory = Path(raw_directory).resolve()
            real = directory / "real"
            real.mkdir()
            (real / "shared.md").write_bytes(b"# Shared\n")
            linked = directory / "linked"
            linked.symlink_to(real, target_is_directory=True)
            with mock.patch.object(harness, "SHARED_RULES", linked / "shared.md"):
                with self.assertRaisesRegex(harness.HarnessError, "source path contains a symlink"):
                    harness._render_agents()

    def test_renderer_enforces_exact_32k_byte_boundary(self):
        with tempfile.TemporaryDirectory(prefix="instruction-boundary-") as raw_directory:
            directory = Path(raw_directory).resolve()
            shared = directory / "shared.md"
            overlay = directory / "rules.md"
            fallback = directory / "fallback.md"
            shared.write_bytes(b"# Shared\n")
            fallback.write_bytes(
                harness.GUARD_BEGIN
                + b"\n"
                + harness.GUARD_HEADING
                + b"\n"
                + harness.GUARD_END
                + b"\n"
            )
            fixed_size = (len(harness._managed_output(b"", "html"))
                          + shared.stat().st_size + fallback.stat().st_size)
            overlay_size = 32767 - fixed_size
            overlay.write_bytes(b"x" * (overlay_size - 1) + b"\n")
            with mock.patch.object(harness, "SHARED_RULES", shared), mock.patch.object(
                harness, "RULES", overlay
            ), mock.patch.object(harness, "INSTRUCTION_FALLBACK", fallback):
                self.assertEqual(len(harness._render_agents()), 32767)
                overlay.write_bytes(b"x" + overlay.read_bytes())
                with self.assertRaisesRegex(harness.HarnessError, "32 KiB"):
                    harness._render_agents()

    def test_instruction_only_plan_preview_apply_and_rollback_touch_only_agents(self):
        config = self.home / ".codex" / "config.toml"
        config.parent.mkdir(parents=True)
        original_config = b'model = "keep-me"\n'
        config.write_bytes(original_config)
        role = self.home / ".codex" / "agents" / "harness-planner.toml"
        role.parent.mkdir(parents=True)
        role.write_bytes(b"user role\n")

        plan_path = self.artifacts / "instructions.json"
        rendered_path = self.artifacts / "AGENTS.preview.md"
        diff_path = self.artifacts / "AGENTS.diff"
        plan, actual = harness.create_plan(
            str(self.home),
            str(plan_path),
            instructions_only=True,
            rendered_out_value=str(rendered_path),
            diff_out_value=str(diff_path),
        )

        self.assertEqual(actual, plan_path)
        self.assertEqual(plan["scope"], harness.INSTRUCTIONS_SCOPE)
        self.assertRegex(plan["shared_source_commit"], r"^[0-9a-f]{40,64}$")
        self.assertEqual([target["name"] for target in plan["targets"]], ["agents"])
        self.assertEqual(plan["changes"]["config"], [])
        self.assertEqual(
            {source["name"] for source in plan["sources"]},
            {
                "codex/harness.py",
                "shared/rules/shared.md",
                "codex/rules.md",
                "codex/hooks/instruction-fallback.md",
            },
        )
        self.assertEqual(rendered_path.read_bytes(), harness._render_agents())
        self.assertIn(b"preview/.codex/AGENTS.md", diff_path.read_bytes())
        self.assertEqual(
            harness.check_plan_shared_sources(str(plan_path)),
            plan["shared_source_commit"],
        )

        with contextlib.redirect_stdout(io.StringIO()):
            receipt_path = harness.apply_plan(str(plan_path))
        self.assertEqual(config.read_bytes(), original_config)
        self.assertEqual(role.read_bytes(), b"user role\n")
        agents = self.home / ".codex" / "AGENTS.md"
        self.assertEqual(agents.read_bytes(), rendered_path.read_bytes())
        receipt = json.loads(receipt_path.read_text())
        self.assertEqual(receipt["scope"], harness.INSTRUCTIONS_SCOPE)
        self.assertEqual([target["name"] for target in receipt["targets"]], ["agents"])

        with contextlib.redirect_stdout(io.StringIO()):
            harness.rollback_receipt(str(receipt_path))
        self.assertFalse(agents.exists())
        self.assertEqual(config.read_bytes(), original_config)
        self.assertEqual(role.read_bytes(), b"user role\n")

    def test_instruction_only_cli_writes_bound_preview_artifacts(self):
        plan_path = self.artifacts / "cli.json"
        rendered_path = self.artifacts / "cli.AGENTS.md"
        diff_path = self.artifacts / "cli.diff"
        with contextlib.redirect_stdout(io.StringIO()):
            result = harness.main(
                [
                    "plan",
                    "--instructions-only",
                    "--home",
                    str(self.home),
                    "--out",
                    str(plan_path),
                    "--rendered-out",
                    str(rendered_path),
                    "--diff-out",
                    str(diff_path),
                ]
            )
        self.assertEqual(result, 0)
        plan = json.loads(plan_path.read_text())
        self.assertEqual(plan["scope"], harness.INSTRUCTIONS_SCOPE)
        self.assertEqual(rendered_path.read_bytes(), harness._render_agents())
        self.assertEqual(
            harness._identity(diff_path), plan["preview_artifacts"]["diff"]["identity"]
        )

    def test_apply_refuses_preview_artifact_drift(self):
        plan_path = self.artifacts / "preview-drift.json"
        rendered_path = self.artifacts / "preview.md"
        harness.create_plan(
            str(self.home),
            str(plan_path),
            instructions_only=True,
            rendered_out_value=str(rendered_path),
        )
        rendered_path.write_bytes(rendered_path.read_bytes() + b"changed\n")
        with self.assertRaisesRegex(harness.HarnessError, "preview artifact drift"):
            harness.apply_plan(str(plan_path))
        self.assertFalse((self.home / ".codex" / "AGENTS.md").exists())

    def test_no_change_instruction_plan_is_idempotent(self):
        agents = self.home / ".codex" / "AGENTS.md"
        agents.parent.mkdir(parents=True)
        agents.write_bytes(harness._render_agents())
        plan_path = self.artifacts / "no-change.json"
        plan, unused = harness.create_plan(
            str(self.home), str(plan_path), instructions_only=True
        )
        self.assertEqual(plan["targets"][0]["before"], plan["targets"][0]["after"])
        with contextlib.redirect_stdout(io.StringIO()):
            first = harness.apply_plan(str(plan_path))
        with contextlib.redirect_stdout(io.StringIO()) as output:
            second = harness.apply_plan(str(plan_path))
        self.assertEqual(first, second)
        self.assertIn("Already applied", output.getvalue())
        self.assertEqual(agents.read_bytes(), harness._render_agents())

    def test_overlapping_same_plan_apply_serializes_and_preserves_winner(self):
        plan_path = self.artifacts / "overlap.json"
        unused_plan, unused = harness.create_plan(
            str(self.home), str(plan_path), instructions_only=True
        )
        agents = self.home / ".codex" / "AGENTS.md"
        first_write_started = threading.Event()
        release_first_write = threading.Event()
        second_finished = threading.Event()
        original_atomic_write = harness._atomic_write
        gate = threading.Lock()
        delayed = {"used": False}
        results = []
        errors = []

        def delayed_atomic_write(path, data, mode=None):
            should_delay = False
            if path == agents:
                with gate:
                    if not delayed["used"]:
                        delayed["used"] = True
                        should_delay = True
            if should_delay:
                first_write_started.set()
                if not release_first_write.wait(2):
                    raise RuntimeError("test synchronization timeout")
            return original_atomic_write(path, data, mode)

        def apply(second=False):
            try:
                results.append(harness.apply_plan(str(plan_path)))
            except Exception as exc:
                errors.append(exc)
            finally:
                if second:
                    second_finished.set()

        with mock.patch.object(harness, "_atomic_write", side_effect=delayed_atomic_write):
            first = threading.Thread(target=apply)
            first.start()
            self.assertTrue(first_write_started.wait(2))
            second = threading.Thread(target=apply, kwargs={"second": True})
            second.start()
            self.assertFalse(second_finished.wait(0.1))
            release_first_write.set()
            first.join(2)
            second.join(2)

        self.assertFalse(first.is_alive())
        self.assertFalse(second.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(len(results), 2)
        self.assertEqual(results[0], results[1])
        self.assertEqual(agents.read_bytes(), harness._render_agents())

    def test_preview_cleanup_preserves_intervening_edit(self):
        plan_path = self.artifacts / "cleanup.json"
        rendered_path = self.artifacts / "cleanup.preview.md"

        def fail_plan_write(unused_path, unused_value, exclusive=False):
            self.assertTrue(exclusive)
            rendered_path.write_bytes(b"intervening edit\n")
            raise harness.HarnessError("injected plan failure")

        with mock.patch.object(harness, "_write_json", side_effect=fail_plan_write):
            with self.assertRaisesRegex(harness.HarnessError, "injected plan failure"):
                harness.create_plan(
                    str(self.home),
                    str(plan_path),
                    instructions_only=True,
                    rendered_out_value=str(rendered_path),
                )
        self.assertEqual(rendered_path.read_bytes(), b"intervening edit\n")

    def test_scope_less_full_receipt_still_rolls_back(self):
        plan_path = self.artifacts / "full.json"
        unused_plan, unused = harness.create_plan(str(self.home), str(plan_path))
        with contextlib.redirect_stdout(io.StringIO()):
            receipt_path = harness.apply_plan(str(plan_path))
        receipt = json.loads(receipt_path.read_text())
        receipt.pop("scope")
        receipt["digest"] = harness._digest_record(receipt)
        receipt_path.write_text(json.dumps(receipt))
        with contextlib.redirect_stdout(io.StringIO()):
            harness.rollback_receipt(str(receipt_path))
        self.assertFalse((self.home / ".codex" / "AGENTS.md").exists())


if __name__ == "__main__":
    unittest.main()
