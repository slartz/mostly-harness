import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import unittest


PUBLIC_ROOT = Path(__file__).resolve().parents[2]


class PublicScaffoldTests(unittest.TestCase):
    def test_preview_and_apply_with_the_public_templates(self):
        git = shutil.which("git")
        self.assertIsNotNone(git, "Git is required to verify template provenance")

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            home = root / "home"
            home.mkdir()
            checkout = root / "harness"
            codex = checkout / "codex"
            codex.mkdir(parents=True)
            shutil.copytree(PUBLIC_ROOT / "templates", checkout / "templates")
            script = codex / "init_project.py"
            shutil.copyfile(PUBLIC_ROOT / "codex" / script.name, script)
            env = {
                "HOME": str(home),
                "PATH": os.pathsep.join((str(Path(git).parent), os.defpath)),
                "GIT_CONFIG_NOSYSTEM": "1",
                "GIT_CONFIG_GLOBAL": os.devnull,
            }
            git_command = [git, "-C", str(checkout), "-c", "core.hooksPath=/dev/null"]
            subprocess.run([*git_command, "init", "--quiet", "--template="], env=env, check=True)
            subprocess.run([*git_command, "add", "templates", "codex"], env=env, check=True)
            subprocess.run(
                [*git_command, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                 "commit", "--quiet", "-m", "Fixture templates"], env=env, check=True,
            )
            target = root / "new project"
            command = [sys.executable, "-B", str(script), str(target), "--name", "Example Tool",
                       "--purpose", "Review local reports.", "--stack", "Python"]
            preview = subprocess.run(command, env=env, cwd=root, text=True, capture_output=True)
            self.assertEqual(preview.returncode, 0, preview.stderr)
            self.assertFalse(target.exists())
            token = re.search(r"^Preview token: ([0-9a-f]{64})$", preview.stdout, re.M)
            self.assertIsNotNone(token, preview.stdout)
            self.assertIn(str(checkout / "templates" / "agents.md"), preview.stdout)
            apply = [*command, "--apply", "--preview-token", token.group(1)]

            template = checkout / "templates" / "design.md"
            original = template.read_bytes()
            template.write_bytes(original + b"\nDrift\n")
            rejected = subprocess.run(apply, env=env, cwd=root, text=True, capture_output=True)
            self.assertEqual(rejected.returncode, 2, rejected.stderr)
            self.assertIn("Preview token does not match", rejected.stderr)
            self.assertFalse(target.exists())
            template.write_bytes(original)

            created = subprocess.run(apply, env=env, cwd=root, text=True, capture_output=True)
            self.assertEqual(created.returncode, 0, created.stderr)
            self.assertEqual({entry.name for entry in target.iterdir()}, {
                ".gitignore", "AGENTS.md", "CLAUDE.md", "REQUIREMENTS.md", "DESIGN.md",
                "BACKLOG.md", "TESTS.md", "SECURITY.md", "JOURNAL.md",
            })
            agents = (target / "AGENTS.md").read_text(encoding="utf-8")
            self.assertIn("# Example Tool", agents)
            self.assertIn("Review local reports.", agents)
            self.assertIn("[JOURNAL.md](JOURNAL.md)", agents)
            security = (target / "SECURITY.md").read_text(encoding="utf-8")
            template = (checkout / "templates/security.md").read_text(encoding="utf-8")
            self.assertEqual(security, template.replace("[Project Name]", "Example Tool", 1))
            self.assertIn("## Universal Defaults", security)
            self.assertIn("OS credential store", security)
            self.assertNotIn(str(root), security)
            self.assertEqual((target / "CLAUDE.md").read_bytes(), b"@AGENTS.md\n")
            status = subprocess.check_output([*git_command, "status", "--porcelain"], env=env)
            self.assertEqual(status, b"")
