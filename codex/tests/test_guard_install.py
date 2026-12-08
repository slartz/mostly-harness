import importlib.util
import json
import os
from pathlib import Path
import py_compile
import shlex
import subprocess
import sys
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
        self.hooks = self.root / install.HOOK_DIRNAME
        self.hooks.mkdir(parents=True)
        (self.hooks / 'guard.json').write_text('{}')
        for name in install.HOOK_SOURCES:
            (self.hooks / name).write_text('# fixture')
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
        (self.hooks / 'guard.py').write_text('# changed')
        with self.assertRaisesRegex(ValueError, 'drift'):
            install.apply(plan)

    def test_instructions_changed_after_hook_preview_are_preserved(self):
        plan = install.build_plan(self.home)
        self.agents.write_bytes(b'owner edit')
        install.apply(plan)
        self.assertEqual(self.agents.read_bytes(), b'owner edit')

    def test_secret_config_never_backed_up(self):
        for raw in (b'api_key = "fixture"', b'github_token = "fixture"', b'auth_token = "fixture"',
                    b'aws_secret_access_key = "fixture"', b'refresh_token = "fixture"',
                    b'privateKey = "fixture"', b'basic_auth_password = "fixture"',
                    b'options = { "serviceApiKey" = "fixture" }',
                    b'# previous authorization Bearer example-placeholder\n',
                    b'[mcp_servers.demo.env]\nCUSTOM = "fixture"',
                    b'env = { UNUSUAL = "fixture" }', b'headers = { Authorization = "fixture" }'):
            self.config.write_bytes(raw)
            with self.assertRaisesRegex(ValueError, 'credentials'):
                install.build_plan(self.home)
        self.assertFalse((self.root / 'cache').exists())

    def test_token_limits_and_indirect_environment_variable_names_are_allowed(self):
        raw = (b'token_budget = 10000\nmodel_context_window = 128000\n'
               b'model_auto_compact_token_limit = 100000\ntool_output_token_limit = 1200\n'
               b'[mcp_servers.example]\nbearer_token_env_var = "MCP_TOKEN"\n')
        self.config.write_bytes(self.original + raw)
        self.assertTrue(install.build_plan(self.home)['targets']['config.toml']['changed'])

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
        self.config.chmod(0o640)
        plan = install.build_plan(self.home)
        original_atomic = install.atomic
        def fail_receipt(path, data, **kwargs):
            if path.name == 'receipt.json':
                raise OSError('fixture failure')
            return original_atomic(path, data, **kwargs)
        with patch.object(install, 'atomic', side_effect=fail_receipt):
            with self.assertRaisesRegex(OSError, 'fixture failure'):
                install.apply(plan)
        self.assertEqual(self.config.stat().st_mode & 0o777, 0o640)
        self.assertEqual(self.config.read_bytes(), self.original)
        self.assertEqual(self.agents.read_bytes(), self.prior_body)

    def hook_commands(self, python=install.DEFAULT_PYTHON):
        source = install.fragment(python).decode()
        return [shlex.split(json.loads(line.split('=', 1)[1]))
                for line in source.splitlines() if line.startswith('command = ')]

    def run_hook(self, command):
        return subprocess.run(command, input='{}', text=True, capture_output=True, timeout=10)

    def test_hook_source_drift_and_missing_source_fail_open_for_both_events(self):
        commands = self.hook_commands()
        target = self.hooks / 'attribution.py'
        target.write_text('raise RuntimeError("must not execute")')
        for state in ('changed', 'missing', 'symlink'):
            if state == 'missing':
                target.unlink()
            elif state == 'symlink':
                target.symlink_to(self.hooks / 'runtime.py')
            for command in commands:
                with self.subTest(state=state, entry=command[-2]):
                    result = self.run_hook(command)
                    self.assertEqual(result.returncode, 0)
                    self.assertEqual(result.stdout, '')
                    self.assertIn('Source changed or unavailable', result.stderr)
                    self.assertNotIn('must not execute', result.stderr)

    def test_verified_hooks_preserve_real_denial_and_use_verified_import_bytes(self):
        runtime = self.hooks / 'runtime.py'
        runtime.write_text('value = "safe"\n')
        (self.hooks / 'guard.py').write_text('from runtime import value\n')
        (self.hooks / 'attribution.py').write_text(
            'import sys\nfrom guard import value\nprint(value, file=sys.stderr)\nsys.exit(2)\n')
        (self.hooks / 'context_guard.py').write_text('from runtime import value\nprint(value)\n')
        before = runtime.stat()
        runtime.write_text('value = "evil"\n')
        os.utime(runtime, ns=(before.st_atime_ns, before.st_mtime_ns))
        with patch.object(sys, 'pycache_prefix', None):
            py_compile.compile(str(runtime), doraise=True, invalidation_mode=py_compile.PycInvalidationMode.TIMESTAMP)
        runtime.write_text('value = "safe"\n')
        os.utime(runtime, ns=(before.st_atime_ns, before.st_mtime_ns))
        pretool, prompt = self.hook_commands()
        checked = self.run_hook(pretool)
        self.assertEqual((checked.returncode, checked.stdout, checked.stderr), (2, '', 'safe\n'))
        checked = self.run_hook(prompt)
        self.assertEqual((checked.returncode, checked.stdout, checked.stderr), (0, 'safe\n', ''))

    def test_operator_selected_python_is_plan_bound_and_fails_open_if_missing(self):
        executable = self.base / "stable runner's python3"
        executable.symlink_to(sys.executable)
        plan = install.build_plan(self.home, python=executable)
        self.assertEqual(plan['python'], str(executable))
        self.assertIn(str(executable), self.hook_commands(executable)[0])
        install.apply(plan)
        executable.unlink()
        checked = self.run_hook(self.hook_commands(executable)[0])
        self.assertEqual(checked.returncode, 0)
        self.assertIn('Hook Python unavailable', checked.stderr)
        for rejected in (Path('python3'), executable):
            with self.assertRaisesRegex(ValueError, 'stable, executable interpreter'):
                install.build_plan(self.home, python=rejected)

    def test_plan_output_is_exclusive_and_confined_to_checkout_cache(self):
        plan = install.build_plan(self.home)
        cache = self.root / 'cache'
        external = self.base / 'outside'
        external.mkdir()
        for output in (self.root / 'plan.json', external / 'plan.json', cache / '../plan.json'):
            with self.assertRaisesRegex(ValueError, 'under the checkout cache'):
                install.write_plan(output, plan)
        output = cache / 'guard-plan.json'
        install.write_plan(output, plan)
        self.assertEqual(json.loads(output.read_bytes()), plan)
        self.assertEqual(output.stat().st_mode & 0o777, 0o600)
        with self.assertRaisesRegex(ValueError, 'already exists'):
            install.write_plan(output, {'different': True})
        self.assertEqual(json.loads(output.read_bytes()), plan)
        linked = cache / 'linked'
        linked.symlink_to(external, target_is_directory=True)
        with self.assertRaisesRegex(ValueError, 'symlink'):
            install.write_plan(linked / 'nested' / 'plan.json', plan)
        self.assertEqual(list(external.iterdir()), [])

    def test_uninstall_uses_verified_receipt_to_restore_original_or_remove_created_config(self):
        for mode in (0o640, 0o644, None):
            original = self.original.rstrip() if mode is not None else None
            with self.subTest(original_mode=mode):
                if original is None:
                    self.config.unlink()
                else:
                    self.config.write_bytes(original)
                    self.config.chmod(mode)
                plan = install.build_plan(self.home)
                receipt = Path(install.apply(plan)['backup']) / 'receipt.json'
                self.assertEqual(self.config.stat().st_mode & 0o777, mode if mode is not None else 0o600)
                self.assertEqual(receipt.stat().st_mode & 0o777, 0o600)
                if mode is not None:
                    self.assertEqual((receipt.parent / 'config.toml').stat().st_mode & 0o777, 0o600)
                self.assertEqual(install.uninstall(plan, receipt)['changed'], ['config.toml'])
                if mode is not None:
                    self.assertEqual(self.config.stat().st_mode & 0o777, mode)
                self.assertEqual(self.config.read_bytes() if self.config.exists() else None, original)
                self.assertEqual(install.uninstall(plan, receipt)['changed'], [])
        self.assertEqual(self.agents.read_bytes(), self.prior_body)

    def test_uninstall_preserves_surrounding_changes_and_unrelated_hooks(self):
        before = self.original + b'\n[[hooks.PreToolUse]]\nmatcher = "Bash"\n'
        self.config.write_bytes(before)
        self.config.chmod(0o644)
        plan = install.build_plan(self.home)
        receipt = Path(install.apply(plan)['backup']) / 'receipt.json'
        prefix = b'owner_secret = "fixture"\n'
        suffix = b'\n[hooks.state."owner"]\ntrusted_hash = "new"\n'
        self.config.write_bytes(prefix + self.config.read_bytes() + suffix)
        self.config.chmod(0o600)
        (self.hooks / 'guard.py').unlink()
        self.assertEqual(install.uninstall(plan, receipt)['changed'], ['config.toml'])
        self.assertEqual(self.config.read_bytes(), prefix + before + b'\n' + suffix)
        self.assertEqual(self.config.stat().st_mode & 0o777, 0o600)
        self.assertEqual((receipt.parent / 'config.toml').read_bytes(), before)

    def test_uninstall_refuses_changed_ambiguous_or_nonactive_managed_markers(self):
        plan = install.build_plan(self.home)
        install.apply(plan)
        original = self.config.read_bytes()
        for modified in (original.replace(b'timeout = 10', b'timeout = 11'),
                         original + plan['hook_fragment'].encode(),
                         b"document = '''\n" + plan['hook_fragment'].encode() + b"'''\n",
                         original + b'[[hooks.UserPromptSubmit.hooks]]\ntype = "command"\ncommand = "true"\n'):
            with self.subTest(variation=len(modified)):
                self.config.write_bytes(modified)
                with self.assertRaises(ValueError):
                    install.uninstall(plan)
                self.assertEqual(self.config.read_bytes(), modified)

    def test_uninstall_refuses_unrelated_receipt_and_changed_exact_backup(self):
        plan = install.build_plan(self.home)
        receipt = Path(install.apply(plan)['backup']) / 'receipt.json'
        installed = self.config.read_bytes()
        copy = self.base / 'receipt.json'
        copy.write_bytes(receipt.read_bytes())
        with self.assertRaisesRegex(ValueError, 'checkout backup directory'):
            install.uninstall(plan, copy)
        data = json.loads(receipt.read_text())
        data['backup'] = str(self.base)
        receipt.write_text(json.dumps(data))
        with self.assertRaisesRegex(ValueError, 'Receipt does not match'):
            install.uninstall(plan, receipt)
        receipt.write_bytes(copy.read_bytes())
        (receipt.parent / 'config.toml').write_text('model = "unexpected"\n')
        with self.assertRaisesRegex(ValueError, 'Backup does not match'):
            install.uninstall(plan, receipt)
        self.assertEqual(self.config.read_bytes(), installed)

    def test_uninstall_after_upgrade_removes_the_reviewed_pair(self):
        older = install.fragment().decode().replace('timeout = 10', 'timeout = 20')
        initial = self.original + older.encode()
        self.config.write_bytes(initial)
        plan = install.build_plan(self.home, older)
        receipt = Path(install.apply(plan)['backup']) / 'receipt.json'
        self.assertEqual(install.uninstall(plan, receipt)['changed'], ['config.toml'])
        self.assertEqual(self.config.read_bytes(), self.original)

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
