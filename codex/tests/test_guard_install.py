import importlib.util
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

SPEC = importlib.util.spec_from_file_location('guard_install', Path(__file__).resolve().parents[1] / 'hooks/install.py')
install = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(install)


class InstallTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name).resolve()
        self.root = self.base / 'harness fixture' / 'codex'
        self.home = self.base / 'home'
        (self.home / '.codex').mkdir(parents=True)
        (self.root / 'hooks').mkdir(parents=True)
        (self.root / 'hooks/guard.json').write_text('{}')
        (self.root / 'hooks/guard.py').write_text('# fixture')
        (self.root / 'hooks/context_guard.py').write_text('# fixture')
        (self.root / 'hooks/runtime.py').write_text('# fixture')
        (self.root / 'hooks/attribution.py').write_text('# fixture')
        self.patcher = patch.object(install, 'ROOT', self.root)
        self.patcher.start()
        self.addCleanup(self.patcher.stop)
        self.config = self.home / '.codex/config.toml'
        self.original = b'model = "existing"\n[hooks.state."existing"]\ntrusted_hash = "keep"\n'
        self.config.write_bytes(self.original)
        self.agents = self.home / '.codex/AGENTS.md'
        self.prior_body = b'# Existing instructions\n'
        self.agents.write_bytes(self.prior_body)

    def test_plan_no_mutations_and_apply_backups_idempotent(self):
        plan = install.build_plan(self.home)
        self.assertEqual(self.original, self.config.read_bytes())
        self.assertFalse((self.root / 'cache').exists())
        receipt = install.apply(plan)
        saved = Path(receipt['backup']) / 'config.toml'
        self.assertEqual(saved.read_bytes(), self.original)
        self.assertEqual(saved.stat().st_mode & 0o777, 0o600)
        self.assertTrue(self.config.read_bytes().startswith(self.original))
        self.assertEqual(self.config.read_text().count('[[hooks.PreToolUse]]'), 1)
        self.assertEqual(set(plan['targets']), {'config.toml'})
        self.assertFalse((saved.parent / 'AGENTS.md').exists())
        self.assertEqual(install.apply(install.build_plan(self.home))['changed'], [])
        self.assertEqual(self.agents.read_bytes(), self.prior_body)

    def test_protected_directories_cannot_be_config_homes(self):
        for home in (self.root.parent, self.root, self.root / 'nested', self.base / '.claude' / 'nested'):
            with self.subTest(home=home):
                with self.assertRaisesRegex(ValueError, 'read-only'):
                    install.build_plan(home)

    def test_preserves_existing_json_hooks(self):
        path = self.home / '.codex/hooks.json'
        raw = b'{"hooks":{"Stop":[]}}'
        path.write_bytes(raw)
        install.apply(install.build_plan(self.home))
        self.assertEqual(path.read_bytes(), raw)

    def test_source_and_target_drift_refused(self):
        plan = install.build_plan(self.home)
        self.config.write_bytes(self.original + b'# owner edit\n')
        with self.assertRaisesRegex(ValueError, 'drift'):
            install.apply(plan)
        self.config.write_bytes(self.original)
        (self.root / 'hooks/guard.py').write_text('# changed')
        with self.assertRaisesRegex(ValueError, 'drift'):
            install.apply(plan)

    def test_instructions_changed_after_hook_preview_are_preserved(self):
        plan = install.build_plan(self.home)
        self.agents.write_bytes(b'owner edit')
        install.apply(plan)
        self.assertEqual(self.agents.read_bytes(), b'owner edit')

    def test_secret_config_never_backed_up(self):
        for raw in (b'api_key = "fixture"', b'github_token = "fixture"', b'auth_token = "fixture"',
                    b'[mcp_servers.demo.env]\nCUSTOM = "fixture"',
                    b'env = { UNUSUAL = "fixture" }', b'headers = { Authorization = "fixture" }'):
            self.config.write_bytes(raw)
            with self.assertRaisesRegex(ValueError, 'credentials'):
                install.build_plan(self.home)
        self.assertFalse((self.root / 'cache').exists())

    def test_nested_environment_and_header_forms_are_rejected(self):
        for entry in (
                b'[mcp_servers."local".env]\nNAME = "fixture"',
                b'mcp_servers.local."env".NAME = "fixture"',
                b'[[mcp_servers.local.http_headers]]\nNAME = "fixture"',
                b'[mcp_servers.local]\n"headers" = { NAME = "fixture" }',
                b'[mcp_servers.local]\noptions = { Api_Key = "fixture" }'):
            with self.subTest(entry=entry):
                self.config.write_bytes(entry)
                with self.assertRaisesRegex(ValueError, 'credentials'):
                    install.build_plan(self.home)
        self.assertFalse((self.root / 'cache').exists())

    def test_context_settings_are_allowed(self):
        raw = b'model_context_window = 128000\nmodel_auto_compact_token_limit = 100000\n'
        self.config.write_bytes(raw + self.original)
        self.assertTrue(install.build_plan(self.home)['targets']['config.toml']['changed'])

    def test_invalid_toml_is_rejected_before_backup(self):
        self.config.write_bytes(b'model = [')
        with self.assertRaisesRegex(ValueError, 'Unsupported TOML'):
            install.build_plan(self.home)
        self.assertFalse((self.root / 'cache').exists())

    def test_hook_install_does_not_require_or_follow_instructions(self):
        self.agents.unlink()
        plan = install.build_plan(self.home)
        self.agents.symlink_to(self.root / 'absent-file')
        install.apply(plan)
        self.assertTrue(self.agents.is_symlink())
        self.assertFalse(self.agents.exists())

    def test_claude_template_is_not_read_or_pinned(self):
        before = install.build_plan(self.home)
        template = self.root.parent / 'rules/host-claude.md'
        template.parent.mkdir(parents=True)
        template.write_bytes(b'x' * 100000)
        after = install.build_plan(self.home)
        self.assertEqual(before, after)
        template.write_text('changed again')
        install.apply(before)

    def test_unsupported_toml_and_changed_managed_block_refused(self):
        for raw in (b'hooks = {}', b'[hooks.PreToolUse]\n', b'prompt = """abc"""',
                    b'[hooks."PreToolUse"]\n', b'[hooks . PreToolUse]\n', b'[hooks]\n"PreToolUse" = []'):
            with self.assertRaises(ValueError):
                install.merge(raw)
        raw = install.merge(self.original).replace(b'timeout = 10', b'timeout = 20')
        with self.assertRaisesRegex(ValueError, 'differ'):
            install.merge(raw)

    def test_mid_install_failure_restores_config(self):
        plan = install.build_plan(self.home)
        original_atomic = install.atomic
        def fail_receipt(path, data):
            if path.name == 'receipt.json':
                raise OSError('fixture failure')
            return original_atomic(path, data)
        with patch.object(install, 'atomic', side_effect=fail_receipt):
            with self.assertRaisesRegex(OSError, 'fixture failure'):
                install.apply(plan)
        self.assertEqual(self.config.read_bytes(), self.original)
        self.assertEqual(self.agents.read_bytes(), self.prior_body)

    def test_trusted_definition_detects_later_source_drift(self):
        import shlex
        import subprocess
        source = install.fragment().decode()
        line = next(line for line in source.splitlines() if line.startswith('command = '))
        command = json.loads(line.split('=', 1)[1].strip())
        (self.root / 'hooks/guard.py').write_text('raise RuntimeError("must not execute")')
        result = subprocess.run(shlex.split(command), input='{}', text=True, capture_output=True)
        self.assertEqual(result.returncode, 2)
        self.assertIn('Source changed', result.stderr)
        self.assertNotIn('must not execute', result.stderr)

    def test_explicit_upgrade_preserves_surrounding_config_and_instructions(self):
        old = install.fragment().decode().replace('timeout = 10', 'timeout = 20')
        suffix = b'\n[hooks.state."existing-after"]\ntrusted_hash = "keep-after"\n'
        raw = self.original + b'\n' + old.encode() + suffix
        self.config.write_bytes(raw)
        with self.assertRaisesRegex(ValueError, 'differ'):
            install.build_plan(self.home)
        before_agents = self.agents.read_bytes()
        plan = install.build_plan(self.home, old)
        receipt = install.apply(plan)
        self.assertEqual(receipt['changed'], ['config.toml'])
        self.assertEqual(self.config.read_bytes(), self.original + b'\n' + install.fragment() + suffix)
        self.assertEqual(self.agents.read_bytes(), before_agents)
        self.assertEqual(install.apply(install.build_plan(self.home, old))['changed'], [])

    def test_upgrade_rejects_wrong_or_missing_previous_block(self):
        old = install.fragment().decode().replace('timeout = 10', 'timeout = 20')
        with self.assertRaisesRegex(ValueError, 'missing'):
            install.build_plan(self.home, old)
        self.config.write_bytes(self.original + old.encode())
        with self.assertRaisesRegex(ValueError, 'differ'):
            install.build_plan(self.home, old.replace('timeout = 20', 'timeout = 30'))


if __name__ == '__main__':
    unittest.main()
