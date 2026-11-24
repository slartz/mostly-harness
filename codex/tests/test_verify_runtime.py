import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from model_contract import DEFAULT_MODEL, DEFAULT_REASONING_EFFORT


CODEX_ROOT = Path(__file__).resolve().parents[1]
FAKE_SERVER = '''#!/usr/bin/env python3
import json
import os
import sys

assert sys.argv[1:] == ["app-server", "--listen", "stdio://"]
assert os.environ["HOME"] == os.environ["EXPECTED_HOME"]
assert os.environ["CODEX_HOME"] == os.environ["EXPECTED_CODEX_HOME"]
cwd = os.environ["EXPECTED_CWD"]
assert os.getcwd() == cwd

request = json.loads(input())
assert request["method"] == "initialize"
assert request["params"]["clientInfo"]["name"] == "codex_harness_verifier"
print(json.dumps({"id": request["id"], "result": {}}), flush=True)
assert json.loads(input()) == {"method": "initialized"}

request = json.loads(input())
assert request["method"] == "config/read"
assert request["params"] == {"cwd": cwd, "includeLayers": False}
config = {
    "model": os.environ["FAKE_MODEL"],
    "model_reasoning_effort": os.environ["FAKE_EFFORT"],
    "other_config_value": "fixture-omission-marker",
}
print(json.dumps({"id": request["id"], "result": {"config": config}}), flush=True)

request = json.loads(input())
assert request["method"] == "skills/list"
assert request["params"] == {"cwds": [cwd], "forceReload": True}
skill = {
    "name": "savepoint",
    "enabled": os.environ["FAKE_SKILL_ENABLED"] == "yes",
    "path": os.environ["FAKE_SKILL_PATH"],
    "scope": "user",
    "description": "fixture-omission-marker",
}
skills = [skill, {"name": "other-skill", "path": "fixture-omission-marker"}]
if os.environ["FAKE_DUPLICATE_SKILL"] == "yes":
    skills.append(skill)
result = {"data": [{"skills": skills, "errors": ["fixture-omission-marker"]}]}
print(json.dumps({"id": request["id"], "result": result}), flush=True)
sys.stdin.read()
'''


class RuntimeVerifierTests(unittest.TestCase):
    def setUp(self):
        fixture = tempfile.TemporaryDirectory()
        self.addCleanup(fixture.cleanup)
        self.root = Path(fixture.name).resolve()
        self.home = self.root / "home"
        self.codex_home = self.home / ".codex"
        self.codex_home.mkdir(parents=True)
        self.cwd = self.root / "project"
        self.cwd.mkdir()
        self.bin = self.root / "bin"
        self.bin.mkdir()
        (self.bin / "python3").symlink_to(sys.executable)
        self.binary = self.bin / "codex"
        self.binary.write_text(FAKE_SERVER, encoding="utf-8")
        self.binary.chmod(0o700)
        skills = self.home / ".agents" / "skills"
        skills.mkdir(parents=True)
        self.skill = skills / "savepoint"
        self.skill.symlink_to(CODEX_ROOT / "skills" / "savepoint", target_is_directory=True)
        self.env = {
            "PATH": str(self.bin),
            "HOME": str(self.home),
            "CODEX_HOME": str(self.codex_home),
            "EXPECTED_HOME": str(self.home),
            "EXPECTED_CODEX_HOME": str(self.codex_home),
            "EXPECTED_CWD": str(self.cwd),
            "FAKE_MODEL": DEFAULT_MODEL,
            "FAKE_EFFORT": DEFAULT_REASONING_EFFORT,
            "FAKE_SKILL_ENABLED": "yes",
            "FAKE_SKILL_PATH": str(self.skill / "SKILL.md"),
            "FAKE_DUPLICATE_SKILL": "no",
        }

    def _verify(self, *arguments, cwd=None):
        return subprocess.run(
            [sys.executable, "-B", str(CODEX_ROOT / "verify_runtime.py"), *arguments],
            env=self.env, cwd=cwd or self.cwd, capture_output=True, text=True, timeout=25,
        )

    def test_reports_installed_mapping_and_discovered_skill(self):
        self.env.update(HOME=str(self.root / "other-home"), CODEX_HOME=str(self.root / "other-config"))
        result = self._verify(
            "--binary", str(self.binary), "--home", str(self.home), "--cwd", str(self.cwd),
            "--expect-installed", cwd=self.root,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Installed Codex reports", result.stdout)
        self.assertTrue((self.skill / "SKILL.md").is_file())

    def test_path_lookup_and_reduced_report(self):
        custom_config = str(self.root / "custom-codex-home")
        self.env.update(CODEX_HOME=custom_config, EXPECTED_CODEX_HOME=custom_config)
        result = self._verify()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("fixture-omission-marker", result.stdout)
        self.assertEqual(json.loads(result.stdout), {
            "model": DEFAULT_MODEL,
            "model_reasoning_effort": DEFAULT_REASONING_EFFORT,
            "skill_scan_error_count": 1,
            "skills": [{"enabled": True, "name": "savepoint", "path": str(self.skill / "SKILL.md"),
                        "scope": "user"}],
        })

    def test_expect_installed_rejects_model_or_effort_drift(self):
        for name in ("FAKE_MODEL", "FAKE_EFFORT"):
            with self.subTest(field=name):
                original = self.env[name]
                self.env[name] = "different"
                result = self._verify("--expect-installed")
                self.env[name] = original
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertIn("Effective model/effort do not match", result.stderr)

    def test_expect_installed_rejects_wrong_disabled_or_duplicate_skill(self):
        for name, value in (
            ("FAKE_SKILL_PATH", str(self.cwd / "SKILL.md")),
            ("FAKE_SKILL_ENABLED", "no"),
            ("FAKE_DUPLICATE_SKILL", "yes"),
        ):
            with self.subTest(field=name):
                original = self.env[name]
                self.env[name] = value
                result = self._verify("--expect-installed")
                self.env[name] = original
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertIn("Expected exactly one enabled harness skill: savepoint", result.stderr)

    def test_explicit_missing_binary_is_an_error(self):
        result = self._verify("--binary", str(self.root / "missing-codex"))
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("Codex binary is missing or not executable", result.stderr)
