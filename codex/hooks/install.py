#!/usr/bin/env python3
"""Preview and apply waste-guard config. Global instructions belong to harness.py."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import stat
import sys
import tempfile
from datetime import datetime, timezone

try:
    import tomllib
except ModuleNotFoundError:
    import tomli as tomllib

ROOT = Path(__file__).resolve().parents[1]
HOOK_DIRNAME = 'hooks'
BEGIN = '# BEGIN Codex harness waste guards v1'
END = '# END Codex harness waste guards v1'
PLAN_SCHEMA = 'codex-waste-guards-plan-v5'
REVIEWED_SCHEMAS = {'codex-waste-guards-plan-v2', 'codex-waste-guards-plan-v3',
                    'codex-waste-guards-plan-v4', PLAN_SCHEMA}
DEFAULT_PYTHON = Path('/usr/bin/python3')
EVENTS = {'PreToolUse': ('runtime', 'guard', 'attribution'),
          'UserPromptSubmit': ('runtime', 'context_guard')}
HOOK_SOURCES = ('guard.py', 'context_guard.py', 'runtime.py', 'attribution.py')
HOOK_VERIFIER = r'''
import hashlib
import os
from pathlib import Path
import stat
import sys
import types

root = Path(sys.argv[1])
expected = EXPECTED
modules = MODULES

def read_flags(path, flags):
    return os.open(path, flags | os.O_NOFOLLOW | os.O_NONBLOCK)

try:
    if any(path.is_symlink() for path in (root, *root.parents)):
        raise OSError()
    sources = {}
    for name, (size, digest) in expected.items():
        filename = root / name
        with open(filename, 'rb', opener=read_flags) as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                raise OSError()
            raw = stream.read(size + 1)
        if hashlib.sha256(raw).hexdigest() != digest:
            raise OSError()
        sources[name] = compile(raw, str(filename), 'exec')
except (OSError, SyntaxError):
    sys.stderr.write('[waste-guard] Source changed or unavailable; review a new hook plan.\n')
    sys.exit(0)

for name in modules:
    module = types.ModuleType('__main__' if name == modules[-1] else name)
    module.__file__ = str(root / (name + '.py'))
    sys.modules[module.__name__] = module
    exec(sources[name + '.py'], vars(module))
'''


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


def regular(path, missing=False):
    for node in (path,) + tuple(path.parents):
        if node.is_symlink():
            raise ValueError('Refusing symlink: ' + str(node))
    if not path.exists() and missing:
        return None
    if not path.is_file():
        raise ValueError('Expected regular file: ' + str(path))
    return path.read_bytes()


SENSITIVE_KEY = re.compile(
    r'(?:^|[_-])(?:password|passwd|passphrase|secret(?:[_-]?key)?|credentials?|authorization|'
    r'(?:api|access|private)[_-]?key|bearer|token)(?:[_-](?:value|string))?$')
SENSITIVE_VALUE = re.compile(
    r'\b(?:sk-[a-z0-9_-]{16,}|gh[pousr]_[a-z0-9_]{20,}|github_pat_[a-z0-9_]{20,})'
    r'|\bBearer\s+\S+|-----BEGIN (?:[A-Z]+ )*PRIVATE KEY-----', re.IGNORECASE)


def parse_config(text):
    try:
        return tomllib.loads(text)
    except tomllib.TOMLDecodeError:
        raise ValueError('Unsupported TOML configuration; no mutation attempted.') from None


def contains_sensitive_fields(value):
    if isinstance(value, dict):
        for key, field in value.items():
            key = re.sub(r'([A-Z]+)([A-Z][a-z])', r'\1_\2', key)
            key = re.sub(r'([a-z0-9])([A-Z])', r'\1_\2', key).lower()
            if key in {'env', 'http_headers', 'headers'} or SENSITIVE_KEY.search(key):
                return True
            if contains_sensitive_fields(field):
                return True
    if isinstance(value, list):
        return any(contains_sensitive_fields(field) for field in value)
    return isinstance(value, str) and bool(SENSITIVE_VALUE.search(value))


def secret_check(raw):
    # Refuse to back up authentication-bearing config; never print matched values.
    text = raw.decode('utf-8')
    config = parse_config(text)
    if SENSITIVE_VALUE.search(text) or contains_sensitive_fields(config):
        raise ValueError('Config environment/header maps or values may contain credentials; '
                         'backup refused; no values copied.')


def python_path(value):
    path = Path(value)
    if not path.is_absolute() or '..' in path.parts or not path.is_file() or not os.access(path, os.X_OK):
        raise ValueError('Hook Python must be an absolute path to a stable, executable interpreter.')
    return path


def fragment(python=DEFAULT_PYTHON):
    parts = [BEGIN]
    hooks = ROOT / HOOK_DIRNAME
    expected = {}
    for name in HOOK_SOURCES:
        raw = regular(hooks / name)
        expected[name] = (len(raw), digest(raw))
    launcher = ('if [ ! -f "$1" ] || [ ! -x "$1" ]; then '
                'printf "%s\\n" "[waste-guard] Hook Python unavailable; review a new hook plan." >&2; '
                'exit 0; fi; exec "$@"')
    for event, modules in EVENTS.items():
        # Load the verified bytes directly so imports cannot use stale bytecode or changed files.
        code = HOOK_VERIFIER.replace('EXPECTED', repr(expected)).replace('MODULES', repr(modules))
        command = shlex.join(['/bin/sh', '-c', launcher, 'waste-guard', str(python),
                              '-I', '-B', '-S', '-c', code, str(hooks)])
        parts += ['[[hooks.' + event + ']]']
        if event == 'PreToolUse':
            parts += ['matcher = ".*"']
        parts += ['[[hooks.' + event + '.hooks]]', 'type = "command"',
                  'command = ' + json.dumps(command), 'timeout = 10', '']
    return ('\n'.join(parts) + END + '\n').encode()


def managed_parts(text):
    if BEGIN not in text and END not in text:
        return None
    if text.count(BEGIN) != 1 or text.count(END) != 1:
        raise ValueError('Ambiguous managed hook markers.')
    start, stop = text.index(BEGIN), text.index(END) + len(END)
    if (start >= stop or (start and text[start - 1] != '\n') or
            text[start + len(BEGIN):start + len(BEGIN) + 1] != '\n' or text[stop:stop + 1] != '\n'):
        raise ValueError('Invalid managed hook marker lines.')
    return text[:start], text[start:stop + 1], text[stop + 1:]


def remove_fragment(parts):
    before, fragment_text, after = parts
    output = before + after
    current = parse_config(before + fragment_text + after)
    remaining = parse_config(output)
    managed = parse_config(fragment_text)
    error = 'Managed hook block does not contain exactly the two reviewed TOML entries.'
    if (set(managed) != {'hooks'} or not isinstance(managed['hooks'], dict)
            or set(managed['hooks']) != set(EVENTS)):
        raise ValueError(error)
    hooks = current.get('hooks', {})
    remaining_hooks = remaining.get('hooks', {})
    if not all(isinstance(value, dict) for value in (hooks, remaining_hooks)):
        raise ValueError(error)
    for event, entries in managed['hooks'].items():
        existing = hooks.get(event, [])
        kept = remaining_hooks.get(event, [])
        if (not all(isinstance(value, list) for value in (entries, existing, kept))
                or len(entries) != 1
                or not any(existing[i:i + 1] == entries and existing[:i] + existing[i + 1:] == kept
                           for i in range(len(existing)))):
            raise ValueError(error)
        if event in remaining_hooks:
            hooks[event] = kept
        else:
            del hooks[event]
    if not hooks and 'hooks' not in remaining:
        current.pop('hooks', None)
    if current != remaining:
        raise ValueError('Removing the managed hook block would alter unrelated TOML settings.')
    return output.encode()


def merge(raw, previous_fragment=None, *, block=None):
    text = (raw or b'').decode('utf-8')
    block = fragment().decode() if block is None else block
    parts = managed_parts(text)
    if parts is not None:
        before, existing, after = parts
        if existing != block and existing != previous_fragment:
            raise ValueError('Existing managed hooks differ; review an explicit update before replacing.')
        remove_fragment(parts)
        if existing == block:
            return raw
        return (before + block + after).encode()
    if previous_fragment is not None:
        raise ValueError('The previously reviewed hook block is missing; refusing an upgrade.')
    # Append-only TOML arrays preserve unrelated bytes. Refuse representations
    # that could leave the appended block inside a string or conflict with tables.
    if '\"\"\"' in text or "'''" in text:
        raise ValueError('Multiline TOML requires manual review; no mutation attempted.')
    if re.search(r'(?m)^\s*(?:hooks\s*=|hooks\.(?:PreToolUse|UserPromptSubmit)\s*=|\[hooks\.(?:PreToolUse|UserPromptSubmit)\])', text):
        raise ValueError('Unsupported inline/dotted hook representation; no mutation attempted.')
    section = ''
    for line in text.splitlines():
        clean = line.strip()
        header = re.match(r'^(\[+)(.*?)(\]+)\s*(?:#.*)?$', clean)
        if header:
            section = re.sub(r'[\s\"\x27]', '', header.group(2))
            if section in ('hooks.PreToolUse', 'hooks.UserPromptSubmit') and len(header.group(1)) != 2:
                raise ValueError('Unsupported quoted/spaced hook table; no mutation attempted.')
        elif '=' in clean and not clean.startswith('#'):
            key = re.sub(r'[\s\"\x27]', '', clean.split('=', 1)[0])
            effective = (section + '.' if section else '') + key
            if effective in ('hooks', 'hooks.PreToolUse', 'hooks.UserPromptSubmit'):
                raise ValueError('Unsupported hook assignment; no mutation attempted.')
    return (text + ('\n' if text and not text.endswith('\n') else '') + '\n' + block).encode()


def source_hashes():
    paths = [ROOT / HOOK_DIRNAME / name for name in (*HOOK_SOURCES, 'guard.json')]
    paths.append(Path(__file__).resolve())
    return {str(p): digest(regular(p)) for p in sorted(paths)}


def validate_home(home):
    home = Path(home)
    if not home.is_absolute() or '..' in home.parts:
        raise ValueError('Home must be an absolute normalized path.')
    if ROOT.parent == home or ROOT.parent in home.parents:
        raise ValueError('The harness checkout is read-only for configuration targets.')
    if '.claude' in home.parts:
        raise ValueError('Claude paths are read-only.')
    return home


def build_plan(home, previous_fragment=None, python=DEFAULT_PYTHON):
    home = validate_home(home)
    python = python_path(python)
    config = regular(home / '.codex/config.toml', missing=True)
    secret_check(config or b'')
    hook_fragment = fragment(python).decode()
    output = merge(config, previous_fragment, block=hook_fragment)
    parse_config(output.decode('utf-8'))
    return {'schema': PLAN_SCHEMA, 'home': str(home), 'python': str(python), 'sources': source_hashes(),
            'previous_hook_fragment': previous_fragment,
            'targets': {'config.toml': {'before': digest(config) if config is not None else None,
                                        'after': digest(output), 'changed': config != output}},
            'hook_fragment': hook_fragment,
            'notes': ['Backup config before changing it (0600, local ignored cache); abort if suspected secrets.',
                      'Preserve existing hooks.json and all trust/permission/model values.',
                      'Both hooks.json and inline hooks load; Codex may warn about two representations.',
                      'New definitions require normal /hooks review. No trust bypass or trust-state writes.',
                      'Review the mutable guard policy and any process-scoped overrides before using them.',
                      'Attribution-dependent enforcement requires recorded live proof before enabling.']}


def atomic(path, raw, *, exclusive=False, preserve_mode=False):
    mode = 0o600
    if regular(path, missing=True) is not None and preserve_mode:
        mode = stat.S_IMODE(path.lstat().st_mode)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, tmp = tempfile.mkstemp(prefix='.waste-', dir=str(path.parent))
    try:
        with os.fdopen(fd, 'wb') as stream:
            stream.write(raw)
            stream.flush()
            os.fchmod(stream.fileno(), mode)
            os.fsync(stream.fileno())
        if exclusive:
            os.link(tmp, path)
        else:
            os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def apply(plan):
    if not isinstance(plan, dict) or plan.get('schema') != PLAN_SCHEMA:
        raise ValueError('Unsupported install plan; make and review a fresh plan.')
    home = Path(plan['home'])
    if build_plan(home, plan.get('previous_hook_fragment'), plan.get('python', DEFAULT_PYTHON)) != plan:
        raise ValueError('Source or target drift since preview; make and review a fresh plan.')
    codex = home / '.codex'
    before = {name: regular(codex / name, missing=True) for name in plan['targets']}
    current_fragment = fragment(Path(plan['python'])).decode()
    outputs = {'config.toml': merge(before['config.toml'], plan.get('previous_hook_fragment'),
                                    block=current_fragment)}
    if any((digest(raw) if raw is not None else None) != plan['targets'][name]['before']
           for name, raw in before.items()):
        raise ValueError('Target drift since preview.')
    if any(digest(raw) != plan['targets'][name]['after'] for name, raw in outputs.items()):
        raise ValueError('Source drift during final rendering; no mutation attempted.')
    changed = [name for name in outputs if before[name] != outputs[name]]
    if not changed:
        return {'status': 'already installed', 'changed': []}
    stamp = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%fZ')
    backup = ROOT / 'cache/waste-guards/backups' / stamp
    regular(backup, missing=True)
    backup.mkdir(parents=True, mode=0o700)
    for name, data in before.items():
        if data is not None:
            atomic(backup / name, data)
    written = []
    receipt = {'status': 'installed; hook trust still required', 'backup': str(backup),
               'changed': changed, 'targets': plan['targets']}
    try:
        for name in changed:
            if regular(codex / name, missing=True) != before[name]:
                raise ValueError('Target changed during install: ' + name)
            atomic(codex / name, outputs[name], preserve_mode=True)
            written.append(name)
        atomic(backup / 'receipt.json', json.dumps(receipt, indent=2).encode())
    except Exception:
        for name in reversed(written):
            if regular(codex / name, missing=True) != outputs[name]:
                raise ValueError('Concurrent edit prevents rollback; backups at ' + str(backup))
            if before[name] is None:
                (codex / name).unlink()
            else:
                atomic(codex / name, before[name], preserve_mode=True)
        raise
    return receipt


def reviewed_fragment(plan):
    if not isinstance(plan, dict) or plan.get('schema') not in REVIEWED_SCHEMAS:
        raise ValueError('Unsupported reviewed hook plan.')
    block = plan.get('hook_fragment')
    parts = managed_parts(block) if isinstance(block, str) else None
    if parts is None or parts[0] or parts[2]:
        raise ValueError('Reviewed plan lacks a valid hook fragment.')
    return block


def receipt_backup(path, plan):
    path = Path(path).absolute()
    backup_root = ROOT / 'cache/waste-guards/backups'
    if ('..' in path.parts or path.parent.parent != backup_root or path.name != 'receipt.json'
            or not re.fullmatch(r'[0-9]{8}T[0-9]{12}Z', path.parent.name)):
        raise ValueError('Receipt must be an install receipt under the checkout backup directory.')
    receipt = json.loads(regular(path))
    if (not isinstance(receipt, dict) or receipt.get('targets') != plan['targets']
            or receipt.get('backup') != str(path.parent)
            or not isinstance(receipt.get('changed'), list) or 'config.toml' not in receipt['changed']):
        raise ValueError('Receipt does not match config installation in the reviewed plan.')
    return path.parent / 'config.toml'


def uninstall(plan, receipt_path=None):
    block = reviewed_fragment(plan)
    config = validate_home(plan['home']) / '.codex/config.toml'
    raw = regular(config, missing=True)
    parts = managed_parts((raw or b'').decode('utf-8'))
    if parts is None:
        return {'status': 'already uninstalled', 'changed': []}
    if parts[1] != block:
        raise ValueError('Managed hook block differs from the reviewed plan; nothing removed.')
    output = remove_fragment(parts)
    backup = receipt_backup(receipt_path, plan) if receipt_path is not None else None
    if backup is not None and not plan.get('previous_hook_fragment'):
        target = plan['targets']['config.toml']
        if digest(raw) == target['after']:
            saved = regular(backup, missing=target['before'] is None)
            saved_hash = None if saved is None else digest(saved)
            if saved_hash != target['before'] or merge(saved, block=block) != raw:
                raise ValueError('Backup does not match the original config in the reviewed plan.')
            output = saved
    if regular(config, missing=True) != raw:
        raise ValueError('Config changed during uninstall; nothing removed.')
    if output is None:
        config.unlink()
    else:
        atomic(config, output, preserve_mode=True)
    return {'status': 'uninstalled', 'changed': ['config.toml']}


def write_plan(path, plan):
    path = Path(path).absolute()
    if '..' in path.parts or ROOT / 'cache' not in path.parents:
        raise ValueError('Plan output must be under the checkout cache directory.')
    if path.exists() or path.is_symlink():
        raise ValueError('Plan output already exists; choose a new file.')
    atomic(path, json.dumps(plan, indent=2).encode(), exclusive=True)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('action', choices=('plan', 'apply', 'uninstall'))
    parser.add_argument('--home', type=Path, default=Path.home())
    parser.add_argument('--out', type=Path)
    parser.add_argument('--plan', type=Path)
    parser.add_argument('--python', type=Path, help='Absolute hook interpreter path (default /usr/bin/python3).')
    parser.add_argument('--receipt', type=Path, help='Optional install receipt for an exact uninstall.')
    parser.add_argument('--upgrade-from', type=Path,
                        help='Previously reviewed plan whose exact hook block may be replaced.')
    args = parser.parse_args()
    try:
        if args.action == 'plan':
            if args.plan or args.receipt:
                raise ValueError('--plan and --receipt cannot be used when creating a plan.')
            previous = None
            if args.upgrade_from:
                prior = json.loads(regular(args.upgrade_from.absolute()))
                previous = reviewed_fragment(prior)
                if prior.get('home') != str(args.home.absolute()):
                    raise ValueError('Previous plan has the wrong home.')
            result = build_plan(args.home.absolute(), previous, args.python or DEFAULT_PYTHON)
            if args.out:
                write_plan(args.out, result)
        else:
            if not args.plan:
                raise ValueError('--plan is required; review a plan and obtain approval first.')
            if args.out or args.upgrade_from or args.python:
                raise ValueError('--out, --upgrade-from and --python are only available when planning.')
            plan = json.loads(regular(args.plan.absolute()))
            if args.action == 'apply':
                if args.receipt:
                    raise ValueError('--receipt is only available when uninstalling.')
                result = apply(plan)
            else:
                result = uninstall(plan, args.receipt)
        print(json.dumps(result, indent=2))
    except (OSError, ValueError, KeyError) as error:
        print('ERROR: ' + str(error), file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
