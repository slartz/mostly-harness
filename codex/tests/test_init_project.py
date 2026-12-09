import contextlib
import io
import shlex
import stat
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest import mock

import init_project


class ProjectScaffolderTests(unittest.TestCase):
    SOURCE_COMMIT = "a" * 40

    def setUp(self):
        # Resolve macOS's /var symlink so normal temporary paths do not themselves
        # exercise the explicit symlink-refusal behavior.
        self.temporary = tempfile.TemporaryDirectory(dir=str(Path(tempfile.gettempdir()).resolve()))
        self.root = Path(self.temporary.name).resolve()
        home = self.root / "home"
        home.mkdir()
        home_environment = mock.patch.dict("os.environ", HOME=str(home))
        home_environment.start()
        self.addCleanup(home_environment.stop)
        self.commit_patcher = mock.patch.object(
            init_project, "_git_source_commit", return_value=self.SOURCE_COMMIT
        )
        self.git_commit = self.commit_patcher.start()

    def tearDown(self):
        self.commit_patcher.stop()
        self.temporary.cleanup()

    def _fake_sources(self):
        source = self.root / "source"
        templates = source / "templates"
        templates.mkdir(parents=True)
        fixtures = {
            "templates/agents.md": """# [Project Name]

## Project Overview
[One paragraph: what this project does and who it's for]

## Tech Stack
[Languages, frameworks, key dependencies]

## Project Structure
[Key directories and their purpose]

## Commands
[How to build, test, run — exact commands]
""",
            "templates/requirements.md": """# [Project Name] — Requirements

## Purpose
[What problem does this solve? For whom? Why does it matter?]

## Goals
[Detailed requirements]
""",
            "templates/design.md": """# [Project Name] — Design

## Architecture
[Components, data flow, dependencies]
""",
            "templates/backlog.md": """# [Project Name] — Backlog

Claude flags in chat before adding bugs here.
""",
            "templates/tests.md": """# [Project Name] — Tests

[Test suites and acceptance criteria]
""",
            "templates/security.md": """# [Project Name] — Security

## Universal Defaults
- Services MUST bind to 127.0.0.1.
- No secrets in cleartext — use environment variables or .env files (.gitignored)

## Project-Specific Security
[Additional security rules for this specific project]
""",
            "templates/journal.md": """# [Project Name] — Journal

This file captures deliberation, decisions, problems, and lessons.
Auto-maintained by Claude. Committed to git. Newest entries first.

---
""",
        }
        for relative, content in fixtures.items():
            destination = source / relative
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_text(content, encoding="utf-8")
        return source

    def _plan(self, target, source):
        return init_project.plan_project(
            target,
            "Example Tool",
            "Helps maintainers review local reports.",
            "Python 3.9 standard library",
            source,
        )

    def _apply(self, target, source):
        preview = self._plan(target, source)
        return init_project.apply_project(
            target,
            "Example Tool",
            "Helps maintainers review local reports.",
            "Python 3.9 standard library",
            source,
            preview_token=preview.preview_token,
        )

    def test_dry_run_renders_facts_and_keeps_useful_placeholders(self):
        source = self._fake_sources()
        target = self.root / "new-project"

        plan = self._plan(target, source)

        self.assertFalse(target.exists())
        self.assertEqual(set(init_project.OUTPUT_ORDER), set(plan.files))
        agents = plan.files["AGENTS.md"]
        self.assertIn("# Example Tool", agents)
        self.assertIn("Helps maintainers review local reports.", agents)
        self.assertIn("Python 3.9 standard library", agents)
        self.assertIn("[REQUIREMENTS.md](REQUIREMENTS.md)", agents)
        self.assertIn("[JOURNAL.md](JOURNAL.md)", agents)
        self.assertIn("[How to build, test, run — exact commands]", agents)
        self.assertIn("Helps maintainers review local reports.", plan.files["REQUIREMENTS.md"])
        security = plan.files["SECURITY.md"]
        self.assertIn("## Universal Defaults", security)
        self.assertIn("Services MUST bind to 127.0.0.1.", security)
        self.assertIn("read secrets inline from the OS credential store", security)
        self.assertNotIn("use environment variables or .env files", security)
        self.assertNotIn(str(source), security)
        self.assertIn("Agents flag in chat", plan.files["BACKLOG.md"])
        self.assertIn("[Additional security rules for this specific project]", security)
        self.assertIn("Auto-maintained by Claude. Committed to git.", plan.files["JOURNAL.md"])
        self.assertEqual("@AGENTS.md\n", plan.files["CLAUDE.md"])
        self.assertTrue(plan.placeholders)
        self.assertRegex(plan.preview_token, r"^[0-9a-f]{64}$")
        self.assertEqual(self.SOURCE_COMMIT, plan.source_commit)

    def test_apply_creates_exact_files_and_portable_ignore_rules(self):
        source = self._fake_sources()
        target = self.root / "empty-project"
        target.mkdir()
        target.chmod(0o750)

        plan = self._apply(target, source)

        self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o750)
        self.assertEqual(set(plan.files), {entry.name for entry in target.iterdir()})
        self.assertEqual("@AGENTS.md\n", (target / "CLAUDE.md").read_text(encoding="utf-8"))
        self.assertFalse((target / ".git").exists())
        ignore = (target / ".gitignore").read_text(encoding="utf-8")
        self.assertIn("cache/*", ignore.splitlines())
        self.assertNotIn("cache/", ignore.splitlines())
        self.assertIn("!.env.example", ignore.splitlines())

    def test_existing_contents_are_never_clobbered(self):
        source = self._fake_sources()
        target = self.root / "existing-project"
        target.mkdir()
        marker = target / "keep.txt"
        marker.write_text("owned by user\n", encoding="utf-8")

        with self.assertRaisesRegex(init_project.ScaffoldError, "existing project contents"):
            self._apply(target, source)

        self.assertEqual("owned by user\n", marker.read_text(encoding="utf-8"))
        self.assertEqual([marker], list(target.iterdir()))

    def test_existing_file_is_never_clobbered(self):
        source = self._fake_sources()
        target = self.root / "project-name"
        target.write_text("user data\n", encoding="utf-8")

        with self.assertRaisesRegex(init_project.ScaffoldError, "not a directory"):
            self._apply(target, source)

        self.assertEqual("user data\n", target.read_text(encoding="utf-8"))

    def test_symlinked_target_and_ancestor_are_rejected(self):
        source = self._fake_sources()
        real = self.root / "real"
        real.mkdir()
        target_link = self.root / "target-link"
        target_link.symlink_to(real, target_is_directory=True)

        with self.assertRaisesRegex(init_project.ScaffoldError, "symlinked target"):
            self._plan(target_link, source)

        parent_link = self.root / "parent-link"
        parent_link.symlink_to(real, target_is_directory=True)
        with self.assertRaisesRegex(init_project.ScaffoldError, "symlinked target"):
            self._plan(parent_link / "child", source)
        self.assertEqual([], list(real.iterdir()))

    def test_source_tree_is_a_protected_target(self):
        source = self._fake_sources()
        target = source / "nested-project"

        with self.assertRaisesRegex(init_project.ScaffoldError, "protected source or global path"):
            self._plan(target, source)

        self.assertFalse(target.exists())

    def test_template_drift_aborts_before_target_creation(self):
        source = self._fake_sources()
        target = self.root / "drift-project"
        preview = self._plan(target, source)
        agents = source / "templates" / "agents.md"
        agents.write_text(agents.read_text(encoding="utf-8") + "drift\n", encoding="utf-8")

        with self.assertRaisesRegex(init_project.ScaffoldError, "Preview token does not match"):
            init_project.apply_project(
                target,
                "Example Tool",
                "Helps maintainers review local reports.",
                "Python 3.9 standard library",
                source,
                preview_token=preview.preview_token,
            )

        self.assertFalse(target.exists())

    def test_commit_input_and_target_drift_each_invalidate_preview_token(self):
        source = self._fake_sources()

        commit_target = self.root / "commit-drift"
        commit_preview = self._plan(commit_target, source)
        self.git_commit.return_value = "b" * 40
        with self.assertRaisesRegex(init_project.ScaffoldError, "Preview token does not match"):
            init_project.apply_project(
                commit_target,
                "Example Tool",
                "Helps maintainers review local reports.",
                "Python 3.9 standard library",
                source,
                preview_token=commit_preview.preview_token,
            )
        self.assertFalse(commit_target.exists())

        self.git_commit.return_value = self.SOURCE_COMMIT
        input_target = self.root / "input-drift"
        input_preview = self._plan(input_target, source)
        with self.assertRaisesRegex(init_project.ScaffoldError, "Preview token does not match"):
            init_project.apply_project(
                input_target,
                "Example Tool",
                "A different purpose.",
                "Python 3.9 standard library",
                source,
                preview_token=input_preview.preview_token,
            )
        self.assertFalse(input_target.exists())

        target = self.root / "target-drift"
        target_preview = self._plan(target, source)
        target.mkdir()
        with self.assertRaisesRegex(init_project.ScaffoldError, "Preview token does not match"):
            init_project.apply_project(
                target,
                "Example Tool",
                "Helps maintainers review local reports.",
                "Python 3.9 standard library",
                source,
                preview_token=target_preview.preview_token,
            )
        self.assertEqual([], list(target.iterdir()))

    def test_apply_requires_token_and_rejects_unexpected_plan_entries(self):
        source = self._fake_sources()
        target = self.root / "token-required"

        with self.assertRaisesRegex(init_project.ScaffoldError, "preview token is required"):
            init_project.apply_project(
                target,
                "Example Tool",
                "Helps maintainers review local reports.",
                "Python 3.9 standard library",
                source,
            )

        preview = self._plan(target, source)
        extra_output = replace(preview, files={**preview.files, "../outside": "unsafe\n"})
        with self.assertRaisesRegex(init_project.ScaffoldError, "unexpected output files"):
            init_project.apply_plan(extra_output)

        extra_source = replace(
            preview,
            sources={**preview.sources, "UNEXPECTED.md": source / "templates" / "agents.md"},
        )
        with self.assertRaisesRegex(init_project.ScaffoldError, "unexpected template sources"):
            init_project.apply_plan(extra_source)

        self.assertFalse(target.exists())
        self.assertFalse((self.root / "outside").exists())

    def test_apply_plan_checks_target_before_creating_staging(self):
        source = self._fake_sources()
        target = self.root / "target-changed"
        preview = self._plan(target, source)
        target.mkdir()

        with mock.patch.object(init_project.tempfile, "mkdtemp") as make_staging:
            with self.assertRaisesRegex(init_project.ScaffoldError, "Target changed since preview"):
                init_project.apply_plan(preview)

        make_staging.assert_not_called()

    def test_final_rename_failure_preserves_an_existing_empty_target(self):
        source = self._fake_sources()
        target = self.root / "empty-project"
        target.mkdir()
        target.chmod(0o550)
        before = target.stat()

        with mock.patch.object(init_project.os, "rename", side_effect=OSError("simulated failure")):
            with self.assertRaisesRegex(init_project.ScaffoldError, "no project files were installed"):
                self._apply(target, source)

        self.assertTrue(target.is_dir())
        self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o550)
        self.assertEqual(target.stat().st_ino, before.st_ino)
        self.assertEqual([], list(target.iterdir()))
        self.assertEqual([], list(self.root.glob(".empty-project.init-*")))

    def test_cli_defaults_to_a_no_write_mapping(self):
        source = self._fake_sources()
        target = self.root / "cli-project"
        stdout = io.StringIO()
        with mock.patch.object(init_project, "DEFAULT_SOURCE_ROOT", source):
            with contextlib.redirect_stdout(stdout):
                result = init_project.main(
                    [
                        str(target),
                        "--name",
                        "CLI Tool",
                        "--purpose",
                        "Checks proposed output.",
                        "--stack",
                        "Python 3.9",
                    ]
                )

        self.assertEqual(0, result)
        self.assertFalse(target.exists())
        output = stdout.getvalue()
        self.assertIn("Proposed project file mapping (dry run)", output)
        self.assertIn(str(target / "AGENTS.md"), output)
        self.assertIn(str(target / "CLAUDE.md"), output)
        self.assertIn("No files changed", output)
        self.assertIn("Unfilled placeholders", output)
        self.assertIn("Source commit: {}".format(self.SOURCE_COMMIT), output)
        self.assertRegex(output, r"Preview token: [0-9a-f]{64}")
        self.assertIn("--apply --preview-token", output)

    def test_printed_cli_apply_command_creates_the_reviewed_preview(self):
        source = self._fake_sources()
        target = self.root / "cli-apply"
        stdout = io.StringIO()
        with mock.patch.object(init_project, "DEFAULT_SOURCE_ROOT", source):
            with contextlib.redirect_stdout(stdout):
                self.assertEqual(
                    0,
                    init_project.main(
                        [
                            str(target),
                            "--name",
                            "CLI Tool",
                            "--purpose",
                            "Checks proposed output.",
                            "--stack",
                            "Python 3.9",
                        ]
                    ),
                )
            command = shlex.split(stdout.getvalue().splitlines()[-1].strip())
            self.assertEqual("python3", command[0])
            self.assertEqual(str(Path(init_project.__file__).resolve()), command[1])
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(0, init_project.main(command[2:]))

        self.assertEqual("@AGENTS.md\n", (target / "CLAUDE.md").read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
