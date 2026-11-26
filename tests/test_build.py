"""Tests for build.py --deploy. Stdlib only, Python 3.9.

build.py renders rules/ from beside itself; every run points HOME at a fresh temp home, so
the deploy target (~/.claude/CLAUDE.md) is always inside the temp dir.
"""
import contextlib
import glob
import importlib.util
import io
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

BUILD = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "build.py"))


class BuildDeployTests(unittest.TestCase):
    def setUp(self):
        self.tmp = os.path.realpath(tempfile.mkdtemp(prefix="buildtest-"))
        self.home = os.path.join(self.tmp, "home")
        os.makedirs(os.path.join(self.home, ".claude"))
        self.target = os.path.join(self.home, ".claude", "CLAUDE.md")
        self.env = dict(os.environ, HOME=self.home)
        self.mod = self.load()
        self.render = self.mod.render(self.mod.CLAUDE_PARTS)
        self.header_line = self.mod.HEADER.split("\n", 1)[0]

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def load(self):
        with mock.patch.dict(os.environ, {"HOME": self.home}):
            spec = importlib.util.spec_from_file_location("build_under_test", BUILD)
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)  # import only: main() is not called
        self.assertEqual(mod.TARGET, self.target)  # never the real home
        return mod

    def build(self, *args):
        return subprocess.run([sys.executable, BUILD, *args], capture_output=True, text=True,
                              env=self.env, timeout=60, cwd=self.tmp)

    def write(self, path, text):
        with open(path, "w", encoding="utf-8") as f:
            f.write(text)

    def read(self, path):
        with open(path, encoding="utf-8") as f:
            return f.read()

    def backups(self):
        return sorted(glob.glob(self.target + ".backup.*"))

    def test_hand_written_target_refused_without_force(self):
        self.write(self.target, "# My own rules\n\nhand-written\n")
        p = self.build("--deploy")
        self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
        self.assertIn("REFUSED", p.stderr)
        self.assertIn("--deploy --force", p.stderr)
        self.assertEqual(self.read(self.target), "# My own rules\n\nhand-written\n")
        self.assertEqual(self.backups(), [])

    def test_force_replaces_and_backs_up_in_either_order(self):
        for args in (("--deploy", "--force"), ("--force", "--deploy")):
            self.write(self.target, "# My own rules\n")
            p = self.build(*args)
            self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
            self.assertEqual(self.read(self.target), self.render)
            self.assertIn("--- deployed", p.stdout)
            self.assertIn("+++ rendered", p.stdout)
        self.assertEqual(len(self.backups()), 2)
        for b in self.backups():
            self.assertEqual(self.read(b), "# My own rules\n")

    def test_redeploy_over_generated_file_needs_no_force(self):
        self.write(self.target, self.header_line + "\n\nold generated text\n")
        p = self.build("--deploy")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertEqual(self.read(self.target), self.render)
        self.assertEqual(len(self.backups()), 1)
        self.assertEqual(self.read(self.backups()[0]), self.header_line + "\n\nold generated text\n")
        p = self.build("--deploy")  # identical content: still fine
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertIn("no differences", p.stdout)

    def test_empty_target_needs_no_force(self):
        self.write(self.target, "")
        self.assertEqual(self.build("--deploy").returncode, 0)
        self.assertEqual(self.read(self.target), self.render)

    def test_missing_target_deploys_without_force(self):
        p = self.build("--deploy")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertEqual(self.read(self.target), self.render)
        self.assertEqual(self.backups(), [])
        self.assertNotIn("--- deployed", p.stdout)

    def test_diff_is_zero_context_and_capped(self):
        self.write(self.target, self.header_line + "\n\nold generated text\n")
        p = self.build("--deploy")
        lines = p.stdout.splitlines()
        start = lines.index("--- deployed")
        end = next(i for i, line in enumerate(lines) if line.startswith("backed up existing file to"))
        shown = lines[start:end]
        self.assertGreater(len(self.render.splitlines()), 90)  # the render is long enough to be cut
        self.assertEqual(len(shown), 81)
        self.assertRegex(shown[-1], r"^\.\.\. \d+ more diff lines cut$")
        self.assertTrue(all(line[:1] in "+-@" for line in shown[:-1]), shown[:5])
        self.assertNotIn("@@ -1 ", p.stdout)  # the unchanged header line is not shown: zero context

    def test_check_still_reports(self):
        p = self.build("--check")
        self.assertIn("DRIFT", p.stdout)
        self.build("--deploy")
        p = self.build("--check")
        self.assertIn("OK:", p.stdout)

    def test_unknown_argument_combinations_print_usage(self):
        for args in ((), ("--check", "--force"), ("--force",), ("--deploy", "--deploy"), ("--deploy", "--force", "x")):
            p = self.build(*args)
            self.assertEqual(p.returncode, 2, args)
            self.assertIn("build.py --check", p.stdout)
        self.assertFalse(os.path.exists(self.target))

    def test_symlinked_target_written_through(self):
        real = os.path.join(self.home, "dotfiles", "CLAUDE.md")
        os.makedirs(os.path.dirname(real))
        self.write(real, self.header_line + "\n\nold\n")
        os.symlink(real, self.target)
        p = self.build("--deploy")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertIn(f"{self.target} is a symlink; writing to {real}", p.stdout)
        self.assertTrue(os.path.islink(self.target))
        self.assertEqual(os.readlink(self.target), real)
        self.assertEqual(self.read(real), self.render)
        backups = self.backups()
        self.assertEqual(len(backups), 1)
        self.assertEqual(os.path.dirname(backups[0]), os.path.dirname(self.target))
        self.assertFalse(os.path.islink(backups[0]))
        self.assertEqual(self.read(backups[0]), self.header_line + "\n\nold\n")
        self.assertEqual(glob.glob(os.path.join(os.path.dirname(real), ".build-tmp-*")), [])

    def test_symlink_to_hand_written_file_refused(self):
        real = os.path.join(self.home, "dotfiles", "CLAUDE.md")
        os.makedirs(os.path.dirname(real))
        self.write(real, "hand-written\n")
        os.symlink(real, self.target)
        self.assertEqual(self.build("--deploy").returncode, 1)
        self.assertEqual(self.read(real), "hand-written\n")
        self.assertTrue(os.path.islink(self.target))

    def test_dangling_symlink_creates_destination(self):
        real = os.path.join(self.home, "dotfiles", "new", "CLAUDE.md")
        os.symlink(real, self.target)
        p = self.build("--deploy")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertIn("is a symlink", p.stdout)
        self.assertTrue(os.path.islink(self.target))
        self.assertEqual(self.read(real), self.render)
        self.assertEqual(self.backups(), [])

    def mode(self, path):
        return stat.S_IMODE(os.stat(path).st_mode)

    def test_deploy_keeps_existing_permission_bits(self):
        self.write(self.target, self.header_line + "\n\nold\n")
        os.chmod(self.target, 0o600)
        self.assertEqual(self.build("--deploy").returncode, 0)
        self.assertEqual(self.read(self.target), self.render)
        self.assertEqual(self.mode(self.target), 0o600)

    def test_deploy_keeps_permission_bits_behind_symlink(self):
        real = os.path.join(self.home, "dotfiles", "CLAUDE.md")
        os.makedirs(os.path.dirname(real))
        self.write(real, self.header_line + "\n\nold\n")
        os.chmod(real, 0o600)
        os.symlink(real, self.target)
        self.assertEqual(self.build("--deploy").returncode, 0)
        self.assertTrue(os.path.islink(self.target))
        self.assertEqual(self.read(real), self.render)
        self.assertEqual(self.mode(real), 0o600)

    def test_new_file_is_0644(self):
        self.assertEqual(self.build("--deploy").returncode, 0)
        self.assertEqual(self.mode(self.target), 0o644)
        dangling = os.path.join(self.home, "dotfiles", "new", "CLAUDE.md")
        os.remove(self.target)
        os.symlink(dangling, self.target)
        self.assertEqual(self.build("--deploy").returncode, 0)
        self.assertEqual(self.mode(dangling), 0o644)

    def test_write_atomic_mode_for_preview_and_dist_paths(self):
        p = os.path.join(self.tmp, "out", "CLAUDE.md")
        self.mod.write_atomic(p, "one\n")  # the helper --preview and --dist use; temp path, not the repo
        self.assertEqual(self.mode(p), 0o644)
        os.chmod(p, 0o600)
        self.mod.write_atomic(p, "two\n")
        self.assertEqual((self.read(p), self.mode(p)), ("two\n", 0o600))

    UTF16 = "# My own rules\n\nhand-written café\n".encode("utf-16")

    def write_bytes(self, path, data):
        with open(path, "wb") as f:
            f.write(data)

    def read_bytes(self, path):
        with open(path, "rb") as f:
            return f.read()

    def test_non_utf8_target_refused_without_force(self):
        self.write_bytes(self.target, self.UTF16)
        p = self.build("--deploy")
        self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
        self.assertIn("REFUSED", p.stderr)
        self.assertNotIn("Traceback", p.stderr)
        self.assertEqual(self.read_bytes(self.target), self.UTF16)
        self.assertEqual(self.backups(), [])

    def test_non_utf8_target_force_backs_up_bytes_and_replaces(self):
        self.write_bytes(self.target, self.UTF16)
        p = self.build("--deploy", "--force")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertNotIn("Traceback", p.stderr)
        self.assertIn("--- deployed", p.stdout)
        self.assertEqual(self.read(self.target), self.render)
        self.assertEqual(len(self.backups()), 1)
        self.assertEqual(self.read_bytes(self.backups()[0]), self.UTF16)

    def test_check_reports_drift_on_non_utf8_target(self):
        self.write_bytes(self.target, self.UTF16)
        p = self.build("--check")
        self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
        self.assertNotIn("Traceback", p.stderr)
        self.assertIn("DRIFT", p.stdout)
        self.assertEqual(self.read_bytes(self.target), self.UTF16)

    def test_backups_never_overwritten_in_same_second(self):
        self.write(self.target, self.header_line + "\n\noriginal\n")
        os.chmod(self.target, 0o640)
        with mock.patch.dict(os.environ, {"HOME": self.home}), \
                mock.patch("time.strftime", return_value="20260101000000"), \
                contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(self.mod.deploy(self.render), 0)
            self.assertEqual(self.mod.deploy(self.render), 0)
        base = self.target + ".backup.20260101000000"
        self.assertEqual(self.backups(), [base, base + ".1"])
        self.assertEqual(self.read(base), self.header_line + "\n\noriginal\n")
        self.assertEqual(self.read(base + ".1"), self.render)
        self.assertEqual(stat.S_IMODE(os.stat(base).st_mode), 0o640)


if __name__ == "__main__":
    unittest.main()
