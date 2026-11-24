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

    def test_savepoint_adapter_pins_the_shared_workflow_in_the_public_layout(self):
        source_pin = CODEX_ROOT / "skills/savepoint/references/source.sha256"
        digest, filename = source_pin.read_text().strip().split("  ", 1)
        source = CODEX_ROOT.parent / filename
        self.assertEqual(source, harness.ORIGINAL_SAVEPOINT)
        self.assertEqual(hashlib.sha256(source.read_bytes()).hexdigest(), digest)
