#!/usr/bin/env python3
"""Pipe real guard entrypoints against disposable synthetic inputs; print exact outputs."""
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile

HERE = Path(__file__).resolve().parent


def record(typ, payload):
    return json.dumps({'type': typ, 'payload': payload}) + '\n'


def usage(total, last):
    return record('event_msg', {'type': 'token_count', 'info': {
        'total_token_usage': {'input_tokens': total, 'output_tokens': 1, 'total_tokens': total + 1},
        'last_token_usage': {'input_tokens': last, 'cached_input_tokens': max(0, last - 1000), 'output_tokens': 1},
        'model_context_window': 258400}})


def main():
    failures = 0
    with tempfile.TemporaryDirectory(prefix='codex-guard-verification-') as directory:
        root = Path(directory).resolve()
        sessions = root / 'sessions'
        sessions.mkdir()
        config = json.loads((HERE / 'guard.json').read_text())
        config['mode'] = dict.fromkeys(config['mode'], 'enforce')
        config.update(state_dir=str(root / 'state'), sessions_dir=str(sessions),
                      attribution_verified=True, attribution_retry_count=1)
        conf = root / 'guard.json'
        conf.write_text(json.dumps(config))
        env = dict(os.environ, HOME=str(root), CODEX_WASTE_GUARD_CONFIG=str(conf))
        parent = sessions / 'rollout-parent.jsonl'
        child = sessions / 'rollout-child.jsonl'
        parent.write_text(record('session_meta', {'id': 'parent', 'source': 'cli'}))
        child.write_text(record('session_meta', {'id': 'child', 'parent_thread_id': 'parent',
                         'source': {'subagent': {'thread_spawn': {'parent_thread_id': 'parent'}}}})
                         + ''.join(usage((i + 1) * 1000, 1000) for i in range(150)))
        large = root / 'large.txt'
        large.write_bytes(b'x' * 150001)
        small = root / 'small.txt'
        small.write_text('synthetic content\n')
        pdf = root / 'fixture.pdf'
        pdf.write_bytes(b'%PDF-1.4\n')

        def run(label, filename, data, expected_code, expected_text=None):
            nonlocal failures
            result = subprocess.run([sys.executable, '-B', str(HERE / filename)], input=json.dumps(data),
                                    capture_output=True, text=True, env=env)
            print(label + ': exit=' + str(result.returncode))
            print('stdout:')
            print(result.stdout, end='' if result.stdout.endswith('\n') else '\n')
            print('stderr:')
            print(result.stderr, end='' if result.stderr.endswith('\n') else '\n')
            good = result.returncode == expected_code
            if expected_text is not None:
                good = good and expected_text in result.stdout + result.stderr
            print('expectation: ' + ('PASS' if good else 'FAIL'))
            failures += not good
            return result

        def tool(label, name, args, expected, caller='parent'):
            call = 'call-' + label
            target = child if caller == 'child' else parent
            with target.open('a') as out:
                out.write(record('response_item', {'type': 'function_call', 'call_id': call, 'name': name}))
            data = {'hook_event_name': 'PreToolUse', 'session_id': 'parent', 'transcript_path': str(parent),
                    'cwd': str(root), 'turn_id': 'synthetic-turn', 'tool_use_id': call,
                    'tool_name': name, 'tool_input': args}
            return run(label, 'attribution.py', data, expected, '[guard:' + label + ']' if expected == 2 else None)

        print('SYNTHETIC PIPE TESTS — real entrypoints, fake home/state; NOT LIVE CODEX')
        tool('taskoutput', 'Bash', {'command': 'cat /tmp/tasks/child.output'}, 2)
        tool('agentmodel', 'spawn_agent', {'message': 'fixture'}, 2)
        tool('readsize', 'Bash', {'command': shlex.join(['cat', str(large)])}, 2)
        tool('pdf', 'Read', {'file_path': str(pdf)}, 2)
        tool('budget', 'Bash', {'command': 'pwd'}, 2, caller='child')
        tool('reread-first', 'Read', {'file_path': str(small)}, 0)
        tool('reread', 'Read', {'file_path': str(small)}, 2)
        tool('reread-identical-retry', 'Read', {'file_path': str(small)}, 0)
        context = sessions / 'rollout-context.jsonl'
        context.write_text(record('session_meta', {'id': 'context', 'source': 'cli'}))
        data = {'hook_event_name': 'UserPromptSubmit', 'session_id': 'context', 'transcript_path': str(context)}
        total = 0
        for index, tokens in enumerate((120000, 181000, 181000, 230000, 233000, 233000, None, 91000)):
            with context.open('a') as out:
                if tokens is None:
                    out.write(record('compacted', {'message': 'synthetic compaction'}))
                else:
                    total += tokens
                    out.write(usage(total, tokens))
            result = run('context-' + str(index + 1) + '-' + str(tokens), 'context_guard.py', data, 0)
            should_speak = index in (1, 4, 5)
            if bool(result.stdout.strip()) != should_speak:
                print('sequence expectation: FAIL')
                failures += 1
        print('PIPE VERDICT: ' + ('PASS' if not failures else 'FAIL (' + str(failures) + ')'))
    return bool(failures)


if __name__ == '__main__':
    sys.exit(main())
