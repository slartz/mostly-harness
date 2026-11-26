import hashlib
from pathlib import Path
import unittest

import harness
import model_contract
from harness import tomli


CODEX_ROOT = Path(__file__).resolve().parents[1]


class PublicModelContractTests(unittest.TestCase):
    def test_reviewed_role_mapping(self):
        self.assertEqual(
            {role: (choice.model, choice.reasoning_effort)
             for role, choice in model_contract.ROLE_MODELS.items()},
            {
                "planner": ("gpt-6.2-astra", "high"),
                "executor": ("gpt-6.2-sol", "high"),
                "summarizer": ("gpt-6.1-terra", "high"),
            },
        )

    def test_exported_roles_and_config_match_the_contract(self):
        rendered = model_contract.render_role_files()
        self.assertEqual(set(rendered), set(harness.AGENT_NAMES))
        for name, value in rendered.items():
            with self.subTest(role=name):
                self.assertEqual((CODEX_ROOT / "agents" / name).read_text(), value)
                self.assertIn(tomli.loads(value)["model"], {
                    selection.model for selection in model_contract.ROLE_MODELS.values()
                })

        fragment = (CODEX_ROOT / "config.fragment.toml").read_text()
        self.assertEqual(fragment, model_contract.render_config_fragment())
        parsed = tomli.loads(fragment)
        self.assertEqual(parsed["model"], model_contract.DEFAULT_MODEL)
        self.assertEqual(parsed["model_reasoning_effort"], model_contract.DEFAULT_REASONING_EFFORT)
        self.assertEqual(parsed["agents"], {"enabled": True, "max_concurrent_threads_per_session": 3})

    def test_adapters_pin_all_shared_skill_sources_in_the_public_layout(self):
        self.assertEqual(harness.ORIGINAL_SAVEPOINT, CODEX_ROOT.parent / "skills/savepoint/SKILL.md")
        for name, script in (("savepoint", "savepoint_prep.py"), ("agentcomms", "comms.py")):
            with self.subTest(skill=name):
                skill = Path("skills") / name
                self.assertTrue((CODEX_ROOT / skill / "SKILL.md").is_file())
                source_pin = CODEX_ROOT / skill / "references/source.sha256"
                entries = [line.split("  ", 1) for line in source_pin.read_text().splitlines()]
                self.assertEqual([Path(filename) for _, filename in entries], [
                    skill / "SKILL.md", skill / "scripts" / script, skill / "evals/evals.json",
                ])
                for digest, filename in entries:
                    source = CODEX_ROOT.parent / filename
                    self.assertEqual(hashlib.sha256(source.read_bytes()).hexdigest(), digest)
