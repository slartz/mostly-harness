import contextlib
import hashlib
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest import mock

import check_shared_sources
import harness


class PlanSourceTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="codex-plan-sources-")
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name).resolve()
        self.artifacts = self.directory / "cache"
        self.artifacts.mkdir()
        self.claude_root = self.directory / "shared-source"
        self.claude_root.mkdir()
        self.shared = self.claude_root / "rules" / "shared.md"
        self.savepoint = self.claude_root / "skills" / "savepoint" / "SKILL.md"
        self.unrelated = self.claude_root / "README.md"
        self.shared.parent.mkdir()
        self.savepoint.parent.mkdir(parents=True)
        self.shared.write_bytes(b"# Shared rules\n")
        self.savepoint.write_bytes(b"# Savepoint workflow\n")
        self.unrelated.write_text("initial\n")

        git_environment = {
            key: value for key, value in os.environ.items() if not key.startswith("GIT_")
        }
        git_environment["GIT_CONFIG_GLOBAL"] = os.devnull
        git_environment["GIT_CONFIG_NOSYSTEM"] = "1"
        environment = mock.patch.dict(os.environ, git_environment, clear=True)
        environment.start()
        self.addCleanup(environment.stop)
        self.git("init", "--quiet", "--template=")
        self.git("config", "user.name", "Fixture")
        self.git("config", "user.email", "fixture@example.invalid")
        self.git("add", "--", ".")
        self.git("commit", "--quiet", "-m", "Initial sources")

        paths = mock.patch.multiple(
            harness,
            CACHE=self.artifacts,
            LOCK_ROOT=self.directory / "locks",
            SHARED_ROOT=self.claude_root,
            SHARED_RULES=self.shared,
            ORIGINAL_SAVEPOINT=self.savepoint,
        )
        paths.start()
        self.addCleanup(paths.stop)

    def git(self, *args):
        return subprocess.run(
            ["git", "-C", str(self.claude_root), *args],
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()

    def commit_unrelated(self, text):
        self.unrelated.write_text(text + "\n")
        self.git("add", "--", "README.md")
        self.git("commit", "--quiet", "-m", text)
        return self.git("rev-parse", "HEAD")

    def make_plan(self, instructions_only):
        name = "instructions" if instructions_only else "full"
        home = self.directory / (name + "-home")
        home.mkdir(exist_ok=True)
        plan_path = self.artifacts / (name + ".json")
        preview_args = {}
        if instructions_only:
            preview_args = {
                "rendered_out_value": str(self.artifacts / "AGENTS.preview.md"),
                "diff_out_value": str(self.artifacts / "AGENTS.diff"),
            }
        return harness.create_plan(str(home), str(plan_path), instructions_only, **preview_args)

    def verify(self, plan_path):
        stdout = io.StringIO()
        stderr = io.StringIO()
        argv = ["check_shared_sources.py", "--plan", str(plan_path)]
        with mock.patch("sys.argv", argv):
            with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
                status = check_shared_sources.main()
        return status, stdout.getvalue(), stderr.getvalue()

    def assert_rejected(self, plan, plan_path, diagnostic):
        status, unused_stdout, error = self.verify(plan_path)
        self.assertEqual(status, 1, error)
        self.assertRegex(error, diagnostic)
        with self.assertRaisesRegex(harness.HarnessError, diagnostic):
            harness.apply_plan(str(plan_path))
        self.assertFalse(Path(plan["receipt"]).exists())
        self.assertEqual(list(Path(plan["home"]).iterdir()), [])

    def assert_creation_rejected(self):
        for instructions_only in (True, False):
            with self.subTest(instructions_only=instructions_only):
                with self.assertRaisesRegex(harness.HarnessError, r"rules/shared\.md"):
                    self.make_plan(instructions_only)
                self.assertEqual(list(self.artifacts.iterdir()), [])

    def rewrite_schema(self, plan, plan_path, schema):
        plan["schema"] = schema
        plan["digest"] = harness._digest_record(plan)
        plan_path.write_text(json.dumps(plan))

    def test_v2_verifies_and_applies_after_unrelated_commits(self):
        commit = self.git("rev-parse", "HEAD")
        plans = [self.make_plan(instructions_only) for instructions_only in (True, False)]
        self.assertNotEqual(self.commit_unrelated("Before verification"), commit)
        for plan, plan_path in plans:
            with self.subTest(scope=plan["scope"]):
                self.assertEqual(plan["schema"], "codex-harness-plan-v2")
                self.assertEqual(plan["shared_source_commit"], commit)
                status, output, error = self.verify(plan_path)
                self.assertEqual(status, 0, error)
                self.assertIn(commit, output)

        self.commit_unrelated("Before apply")
        for plan, plan_path in plans:
            with self.subTest(scope=plan["scope"]):
                with contextlib.redirect_stdout(io.StringIO()):
                    receipt_path = harness.apply_plan(str(plan_path))
                self.assertEqual(receipt_path, Path(plan["receipt"]))
                installed = Path(plan["home"]) / ".codex" / "AGENTS.md"
                self.assertEqual(installed.read_bytes(), harness._render_agents())

    def test_v2_rejects_shared_file_drift_without_a_new_commit(self):
        plans = [self.make_plan(instructions_only) for instructions_only in (True, False)]
        self.shared.write_bytes(b"# Unreviewed shared rules\n")
        for plan, plan_path in plans:
            with self.subTest(scope=plan["scope"]):
                self.assertEqual(self.git("rev-parse", "HEAD"), plan["shared_source_commit"])
                self.assert_rejected(plan, plan_path, r"rules/shared\.md")

    def test_creation_rejects_unstaged_and_staged_shared_edits(self):
        self.shared.write_bytes(b"# Uncommitted shared rules\n")
        with self.subTest(index="unstaged"):
            self.assert_creation_rejected()
        self.git("add", "--", "rules/shared.md")
        with self.subTest(index="staged"):
            self.assert_creation_rejected()

    def test_creation_uses_committed_blob_even_if_index_differs(self):
        original = self.shared.read_bytes()
        self.shared.write_bytes(b"# Staged shared rules\n")
        self.git("add", "--", "rules/shared.md")
        self.shared.write_bytes(original)
        for instructions_only in (True, False):
            with self.subTest(instructions_only=instructions_only):
                plan, unused_path = self.make_plan(instructions_only)
                self.assertEqual(plan["shared_source_commit"], self.git("rev-parse", "HEAD"))
                by_name = {source["name"]: source["sha256"] for source in plan["sources"]}
                self.assertEqual(
                    by_name["shared/rules/shared.md"], hashlib.sha256(original).hexdigest()
                )
                if instructions_only:
                    rendered = (self.artifacts / "AGENTS.preview.md").read_bytes()
                    self.assertTrue(rendered.split(b"\n", 1)[1].startswith(original))

    def test_creation_rejects_shared_file_missing_from_recorded_commit(self):
        self.git("rm", "--cached", "--", "rules/shared.md")
        self.git("commit", "--quiet", "-m", "Remove shared blob")
        self.assertTrue(self.shared.is_file())
        self.assert_creation_rejected()

    def test_savepoint_drift_blocks_only_the_full_scope(self):
        instructions, instructions_path = self.make_plan(instructions_only=True)
        full, full_path = self.make_plan(instructions_only=False)
        self.savepoint.write_bytes(b"# Unreviewed savepoint workflow\n")
        self.assert_rejected(full, full_path, r"skills/savepoint/SKILL\.md")

        status, unused_output, error = self.verify(instructions_path)
        self.assertEqual(status, 0, error)
        with contextlib.redirect_stdout(io.StringIO()):
            receipt_path = harness.apply_plan(str(instructions_path))
        self.assertEqual(receipt_path, Path(instructions["receipt"]))

    def test_codex_overlay_drift_blocks_apply_after_claude_check_passes(self):
        overlay = self.directory / "codex-rules.md"
        overlay.write_bytes(b"# Codex overlay\n")
        with mock.patch.object(harness, "RULES", overlay):
            plans = [self.make_plan(instructions_only) for instructions_only in (True, False)]
            overlay.write_bytes(b"# Unreviewed Codex overlay\n")
            for plan, plan_path in plans:
                with self.subTest(scope=plan["scope"]):
                    status, unused_output, error = self.verify(plan_path)
                    self.assertEqual(status, 0, error)
                    with self.assertRaisesRegex(harness.HarnessError, r"codex/rules\.md"):
                        harness.apply_plan(str(plan_path))
                    self.assertFalse(Path(plan["receipt"]).exists())

    def test_v1_still_rejects_unrelated_commit_drift(self):
        plans = [self.make_plan(instructions_only) for instructions_only in (True, False)]
        for plan, plan_path in plans:
            self.rewrite_schema(plan, plan_path, "codex-harness-plan-v1")
            status, unused_output, error = self.verify(plan_path)
            self.assertEqual(status, 0, error)

        self.commit_unrelated("Legacy plan invalidation")
        for plan, plan_path in plans:
            with self.subTest(scope=plan["scope"]):
                self.assert_rejected(plan, plan_path, r"source drift|commit drift|HEAD drift")

    def test_unknown_plan_schema_is_rejected(self):
        plan, plan_path = self.make_plan(instructions_only=True)
        self.rewrite_schema(plan, plan_path, "codex-harness-plan-v999")
        self.assert_rejected(plan, plan_path, "unsupported plan schema")


if __name__ == "__main__":
    unittest.main()
