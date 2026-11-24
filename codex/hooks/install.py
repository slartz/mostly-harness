#!/usr/bin/env python3
"""Preview and apply waste-guard config. Global instructions belong to harness.py."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import sys
import tempfile
from datetime import datetime, timezone

try:
    import tomllib
except ModuleNotFoundError:
    import tomli as tomllib

ROOT = Path(__file__).resolve().parents[1]
BEGIN = '# BEGIN Codex harness waste guards v1'
END = '# END Codex harness waste guards v1'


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


SENSITIVE_KEY = re.compile(r'password|secret|credential|authorization|api[_-]?key|token|bearer')
CONTEXT_KEYS = {'model_context_window', 'model_auto_compact_token_limit', 'tool_output_token_limit'}


def parse_config(text):
    try:
        return tomllib.loads(text)
    except tomllib.TOMLDecodeError:
        raise ValueError('Unsupported TOML configuration; no mutation attempted.') from None


def contains_sensitive_fields(value):
    if isinstance(value, dict):
        for key, field in value.items():
            key = key.lower()
            if key in {'env', 'http_headers', 'headers'} or (
                    key not in CONTEXT_KEYS and SENSITIVE_KEY.search(key)):
                return True
            if contains_sensitive_fields(field):
                return True
    elif isinstance(value, list):
        return any(contains_sensitive_fields(field) for field in value)
    return False


def secret_check(raw):
    # Refuse to back up authentication-bearing config; never print matched values.
    text = raw.decode('utf-8')
    if (contains_sensitive_fields(parse_config(text))
            or re.search(r'\bsk-[A-Za-z0-9_-]{16,}|Bearer\s+\S+', text)):
        raise ValueError('Config may contain credentials: backup and installation refused; no values copied.')


def fragment():
    parts = [BEGIN]
    expected = {name: digest(regular(ROOT / 'hooks' / name)) for name in ('guard.py', 'context_guard.py', 'runtime.py', 'attribution.py')}
    for event, filename in (('PreToolUse', 'attribution.py'), ('UserPromptSubmit', 'context_guard.py')):
        # The verifier is inside the trusted definition, not another mutable file.
        code = ('import hashlib,pathlib,runpy,sys; p=pathlib.Path(' + repr(str(ROOT / 'hooks')) + '); '
                'expected=' + repr(expected) + '; '
                'ok=all((p/n).is_file() and not (p/n).is_symlink() and hashlib.sha256((p/n).read_bytes()).hexdigest()==h '
                'for n,h in expected.items()); '
                'sys.stderr.write("[waste-guard] Source changed; review a new hook plan.\\n") if not ok else None; '
                'sys.exit(2) if not ok else None; sys.path.insert(0,str(p)); '
                'runpy.run_path(str(p/' + repr(filename) + '),run_name="__main__")')
        command = shlex.join([sys.executable, '-I', '-c', code])
        parts += ['[[hooks.' + event + ']]']
        if event == 'PreToolUse':
            parts += ['matcher = ".*"']
        parts += ['[[hooks.' + event + '.hooks]]', 'type = "command"',
                  'command = ' + json.dumps(command), 'timeout = 10', '']
    return ('\n'.join(parts) + END + '\n').encode()


def merge(raw, previous_fragment=None):
    text = (raw or b'').decode('utf-8')
    block = fragment().decode()
    if BEGIN in text or END in text:
        if text.count(BEGIN) != 1 or text.count(END) != 1:
            raise ValueError('Ambiguous managed hook markers.')
        before, rest = text.split(BEGIN, 1)
        old, after = rest.split(END, 1)
        existing = BEGIN + old + END + '\n'
        if existing == block:
            return raw
        if not isinstance(previous_fragment, str) or existing != previous_fragment:
            raise ValueError('Existing managed hooks differ; review an explicit update before replacing.')
        return (before + block.rstrip('\n') + after).encode()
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
    paths = list((ROOT / 'hooks').glob('*.py')) + [ROOT / 'hooks/guard.json']
    return {str(p): digest(regular(p)) for p in sorted(paths)}


def build_plan(home, previous_fragment=None):
    home = Path(home)
    if not home.is_absolute() or '..' in home.parts:
        raise ValueError('Home must be an absolute normalized path.')
    if ROOT.parent == home or ROOT.parent in home.parents:
        raise ValueError('The harness checkout is read-only for configuration targets.')
    if '.claude' in home.parts:
        raise ValueError('Claude paths are read-only.')
    codex = home / '.codex'
    config = regular(codex / 'config.toml', missing=True)
    secret_check(config or b'')
    output = merge(config, previous_fragment)
    parse_config(output.decode('utf-8'))
    return {'schema': 'codex-waste-guards-plan-v4', 'home': str(home), 'sources': source_hashes(),
            'previous_hook_fragment': previous_fragment,
            'targets': {'config.toml': {'before': digest(config) if config is not None else None,
                                        'after': digest(output), 'changed': config != output}},
            'hook_fragment': fragment().decode(),
            'notes': ['Backup config before changing it (0600, local ignored cache); abort if suspected secrets.',
                      'Preserve existing hooks.json and all trust/permission/model values.',
                      'Both hooks.json and inline hooks load; Codex may warn about two representations.',
                      'New definitions require normal /hooks review. No trust bypass or trust-state writes.',
                      'Attribution-dependent enforcement requires recorded live proof before enabling.']}


def atomic(path, raw):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    regular(path, missing=True)
    fd, tmp = tempfile.mkstemp(prefix='.waste-', dir=str(path.parent))
    try:
        with os.fdopen(fd, 'wb') as stream:
            os.fchmod(stream.fileno(), 0o600)
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def apply(plan):
    home = Path(plan['home'])
    if build_plan(home, plan.get('previous_hook_fragment')) != plan:
        raise ValueError('Source or target drift since preview; make and review a fresh plan.')
    codex = home / '.codex'
    before = {name: regular(codex / name, missing=True) for name in plan['targets']}
    outputs = {'config.toml': merge(before['config.toml'], plan.get('previous_hook_fragment'))}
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
            atomic(codex / name, outputs[name])
            written.append(name)
        atomic(backup / 'receipt.json', json.dumps(receipt, indent=2).encode())
    except Exception:
        for name in reversed(written):
            if regular(codex / name, missing=True) != outputs[name]:
                raise ValueError('Concurrent edit prevents rollback; backups at ' + str(backup))
            if before[name] is None:
                (codex / name).unlink()
            else:
                atomic(codex / name, before[name])
        raise
    return receipt


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('action', choices=('plan', 'apply'))
    parser.add_argument('--home', type=Path, default=Path.home())
    parser.add_argument('--out', type=Path)
    parser.add_argument('--plan', type=Path)
    parser.add_argument('--upgrade-from', type=Path,
                        help='Previously reviewed plan whose exact hook block may be replaced.')
    args = parser.parse_args()
    try:
        if args.action == 'plan':
            previous = None
            if args.upgrade_from:
                prior = json.loads(regular(args.upgrade_from.absolute()))
                if prior.get('home') != str(args.home.absolute()) or prior.get('schema') not in (
                        'codex-waste-guards-plan-v2', 'codex-waste-guards-plan-v3', 'codex-waste-guards-plan-v4'):
                    raise ValueError('Previous plan has the wrong home or schema.')
                previous = prior.get('hook_fragment')
                if not isinstance(previous, str) or not previous.startswith(BEGIN + '\n') or not previous.endswith(END + '\n'):
                    raise ValueError('Previous plan lacks a valid hook fragment.')
            result = build_plan(args.home.absolute(), previous)
            if args.out:
                if args.out.exists() or args.out.is_symlink():
                    raise ValueError('Plan output already exists; choose a new file.')
                atomic(args.out.absolute(), json.dumps(result, indent=2).encode())
        else:
            if not args.plan:
                raise ValueError('--plan is required; review a plan and obtain approval first.')
            result = apply(json.loads(regular(args.plan)))
        print(json.dumps(result, indent=2))
    except (OSError, ValueError, KeyError) as error:
        print('ERROR: ' + str(error), file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
