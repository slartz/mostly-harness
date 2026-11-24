#!/usr/bin/env python3
"""Plan, apply, inspect, and roll back the global Codex harness."""

import argparse
import base64
import contextlib
import copy
import difflib
import errno
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import tempfile
from datetime import datetime, timezone

try:
    import tomllib as tomli
except ModuleNotFoundError:
    import tomli


ROOT = Path(__file__).resolve().parent
CACHE = ROOT.parent / "cache"
LOCK_ROOT = CACHE / "harness-operation-locks"
SHARED_ROOT = ROOT.parent
CLAUDE_HOME = Path.home() / ".claude"
CLAUDE_SHARED_PATH = "rules/shared.md"
SHARED_RULES = SHARED_ROOT / CLAUDE_SHARED_PATH
ORIGINAL_SAVEPOINT = SHARED_ROOT / "skills" / "savepoint" / "SKILL.md"
RULES = ROOT / "rules.md"
INSTRUCTION_FALLBACK = ROOT / "hooks" / "instruction-fallback.md"
MODEL_CONTRACT_SOURCE = ROOT / "model_contract.py"
AGENT_NAMES = (
    "harness-planner.toml",
    "harness-builder.toml",
    "harness-summarizer.toml",
)
SKILL_SOURCE = ROOT / "skills" / "savepoint"
PLAN_SCHEMA = "codex-harness-plan-v2"
LEGACY_PLAN_SCHEMA = "codex-harness-plan-v1"
RECEIPT_SCHEMA = "codex-harness-receipt-v1"
FULL_SCOPE = "full"
INSTRUCTIONS_SCOPE = "instructions-only"
MANAGED_HTML = "<!-- Managed by Codex harness.py; payload-sha256: "
MANAGED_TOML = "# Managed by Codex harness.py; payload-sha256: "
GUARD_BEGIN = b"<!-- BEGIN Codex harness token-waste instruction fallbacks v1 -->"
GUARD_HEADING = b"## Token-waste guards and instruction fallbacks"
GUARD_END = b"<!-- END Codex harness token-waste instruction fallbacks v1 -->"
MANAGED_KEYS = (
    ((), "model", "model"),
    ((), "model_reasoning_effort", "model_reasoning_effort"),
    (("agents",), "enabled", "agents.enabled"),
    (
        ("agents",),
        "max_concurrent_threads_per_session",
        "agents.max_concurrent_threads_per_session",
    ),
)


class HarnessError(Exception):
    pass


def _sha256(data):
    return hashlib.sha256(data).hexdigest()


def _read_bytes(path):
    try:
        return path.read_bytes()
    except OSError as exc:
        raise HarnessError("cannot read {}: {}".format(path, exc)) from exc


def _regular_source(path):
    path = Path(os.path.abspath(str(path)))
    current = Path(path.anchor)
    for index, part in enumerate(path.parts[1:]):
        current = current / part
        try:
            mode = current.lstat().st_mode
        except OSError as exc:
            raise HarnessError("cannot inspect source {}: {}".format(current, exc)) from exc
        if stat.S_ISLNK(mode):
            raise HarnessError("source path contains a symlink: {}".format(current))
        if index < len(path.parts[1:]) - 1 and not stat.S_ISDIR(mode):
            raise HarnessError("source ancestor is not a directory: {}".format(current))
    try:
        mode = path.lstat().st_mode
    except OSError as exc:
        raise HarnessError("cannot inspect source {}: {}".format(path, exc)) from exc
    if not stat.S_ISREG(mode):
        raise HarnessError("source must be a regular, non-symlink file: {}".format(path))
    return _read_bytes(path)


def _plan_scope(record):
    scope = record.get("scope", FULL_SCOPE)
    if scope not in (FULL_SCOPE, INSTRUCTIONS_SCOPE):
        raise HarnessError("unsupported plan/receipt scope")
    return scope


def _claude_defaults_commit():
    try:
        result = subprocess.run(
            [
                "git", "--no-replace-objects", "-C", str(SHARED_ROOT),
                "rev-parse", "--verify", "HEAD^{commit}",
            ],
            check=False,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
    except OSError as exc:
        raise HarnessError("cannot inspect shared source commit: {}".format(exc)) from exc
    commit = result.stdout.strip()
    if result.returncode != 0 or re.fullmatch(r"[0-9a-f]{40,64}", commit) is None:
        detail = result.stderr.strip() or "git rev-parse failed"
        raise HarnessError("cannot inspect shared source commit: {}".format(detail))
    return commit


def _committed_shared_rules(commit):
    source = "{}:{}".format(commit, CLAUDE_SHARED_PATH)
    try:
        result = subprocess.run(
            ["git", "--no-replace-objects", "-C", str(SHARED_ROOT), "cat-file", "blob", source],
            check=False,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
    except OSError as exc:
        raise HarnessError("cannot read committed {}: {}".format(source, exc)) from exc
    if result.returncode != 0:
        detail = result.stderr.decode("utf-8", errors="replace").strip() or "git cat-file failed"
        raise HarnessError("cannot read committed {}: {}".format(source, detail))
    return result.stdout


def _instruction_source_bytes():
    return (
        _regular_source(SHARED_RULES),
        _regular_source(RULES),
        _regular_source(INSTRUCTION_FALLBACK),
    )


def _claude_source_manifest(scope, shared=None):
    if shared is None:
        shared = _regular_source(SHARED_RULES)
    paths = [("shared/" + CLAUDE_SHARED_PATH, SHARED_RULES, shared)]
    if scope == FULL_SCOPE:
        paths.append(
            (
                "shared/skills/savepoint/SKILL.md",
                ORIGINAL_SAVEPOINT,
                _regular_source(ORIGINAL_SAVEPOINT),
            )
        )
    return [
        {"name": name, "path": str(path), "sha256": _sha256(raw)}
        for name, path, raw in paths
    ]


def _source_manifest(scope, instruction_sources=None):
    if instruction_sources is None:
        instruction_sources = _instruction_source_bytes()
    shared, overlay, fallback = instruction_sources
    harness_source = Path(__file__).resolve()
    paths = [
        ("codex/harness.py", harness_source, _regular_source(harness_source)),
        ("codex/rules.md", RULES, overlay),
        ("codex/hooks/instruction-fallback.md", INSTRUCTION_FALLBACK, fallback),
    ]
    if scope == FULL_SCOPE:
        paths.append(
            (
                "codex/model_contract.py",
                MODEL_CONTRACT_SOURCE,
                _regular_source(MODEL_CONTRACT_SOURCE),
            )
        )
    try:
        skill_entries = sorted(SKILL_SOURCE.rglob("*")) if scope == FULL_SCOPE else []
    except OSError as exc:
        raise HarnessError("cannot enumerate savepoint source: {}".format(exc)) from exc
    if scope == FULL_SCOPE and not skill_entries:
        raise HarnessError("savepoint source is empty: {}".format(SKILL_SOURCE))
    for path in skill_entries:
        if path.is_dir() and not path.is_symlink():
            continue
        relative = path.relative_to(ROOT.parent).as_posix()
        paths.append((relative, path, _regular_source(path)))
    codex_sources = [
        {"name": name, "path": str(path), "sha256": _sha256(raw)}
        for name, path, raw in paths
    ]
    return _claude_source_manifest(scope, shared) + codex_sources


def _source_snapshot(scope):
    before = _claude_defaults_commit()
    sources = _source_manifest(scope)
    after = _claude_defaults_commit()
    if before != after:
        raise HarnessError("shared source commit changed while creating source snapshot")
    return before, sources


def _claude_source_snapshot(scope):
    before = _claude_defaults_commit()
    sources = _claude_source_manifest(scope)
    after = _claude_defaults_commit()
    if before != after:
        raise HarnessError("shared source commit changed while checking source snapshot")
    return before, sources


def _verify_source_manifest(planned, current, timing):
    if planned == current:
        return
    if not isinstance(planned, list) or any(
        not isinstance(source, dict) or not isinstance(source.get("name"), str)
        for source in planned
    ):
        raise HarnessError("invalid plan source manifest")
    remaining = {source["name"]: source for source in current}
    for source in planned:
        name = source["name"]
        if remaining.pop(name, None) != source:
            raise HarnessError("source drift {}: {}".format(timing, name))
    if remaining:
        raise HarnessError("source drift {}: {}".format(timing, next(iter(remaining))))
    raise HarnessError("invalid plan source manifest order")


def _render_agents(instruction_sources=None):
    if instruction_sources is None:
        instruction_sources = _instruction_source_bytes()
    shared, overlay, fallback = instruction_sources
    try:
        shared.decode("utf-8")
        overlay.decode("utf-8")
        fallback.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise HarnessError("instruction sources must be UTF-8") from exc
    for name, raw in (("shared rules", shared), ("Codex overlay", overlay)):
        if not raw.endswith(b"\n"):
            raise HarnessError("{} must end with a newline".format(name))
        for reserved in (GUARD_BEGIN, GUARD_HEADING, GUARD_END):
            if reserved in raw:
                raise HarnessError("{} contains the reserved guard section".format(name))
    if not fallback.endswith(b"\n"):
        raise HarnessError("guard fallback must end with a newline")
    lines = fallback.splitlines()
    if (
        not lines
        or lines[0] != GUARD_BEGIN
        or lines[-1] != GUARD_END
        or fallback.count(GUARD_BEGIN) != 1
        or fallback.count(GUARD_HEADING) != 1
        or fallback.count(GUARD_END) != 1
    ):
        raise HarnessError("guard fallback must contain exactly one reserved section")
    body = shared + overlay + fallback
    result = _managed_output(body, "html")
    if len(result) >= 32768:
        raise HarnessError("rendered AGENTS.md reaches Codex's 32 KiB instruction limit")
    return result


def _agent_outputs():
    model_contract = _load_model_contract()
    rendered = model_contract.render_role_files()
    if not isinstance(rendered, dict) or set(rendered) != set(AGENT_NAMES):
        raise HarnessError("model contract returned an invalid role file mapping")
    result = {}
    for name in AGENT_NAMES:
        value = rendered[name]
        if not isinstance(value, str):
            raise HarnessError("model contract role output must be text: {}".format(name))
        result[name] = _managed_output(value.encode("utf-8"), "toml")
    return result


def _load_model_contract():
    try:
        if __package__:
            from . import model_contract
        else:
            import model_contract
    except (ImportError, OSError) as exc:
        raise HarnessError("cannot load model contract: {}".format(exc)) from exc
    return model_contract


def _managed_output(payload, kind):
    digest = _sha256(payload)
    if kind == "html":
        header = MANAGED_HTML + digest + " -->\n"
    elif kind == "toml":
        header = MANAGED_TOML + digest + "\n"
    else:
        raise HarnessError("unknown managed output kind")
    return header.encode("utf-8") + payload


def _valid_managed_output(raw, kind):
    first, separator, payload = raw.partition(b"\n")
    if not separator:
        return False
    try:
        line = first.decode("ascii")
    except UnicodeDecodeError:
        return False
    if kind == "html":
        match = re.fullmatch(re.escape(MANAGED_HTML) + r"([0-9a-f]{64}) -->", line)
    elif kind == "toml":
        match = re.fullmatch(re.escape(MANAGED_TOML) + r"([0-9a-f]{64})", line)
    else:
        return False
    return match is not None and match.group(1) == _sha256(payload)


def _desired_config():
    raw = _load_model_contract().render_config_fragment()
    if not isinstance(raw, str):
        raise HarnessError("model contract config output must be text")
    try:
        value = tomli.loads(raw)
    except tomli.TOMLDecodeError as exc:
        raise HarnessError("invalid config fragment: {}".format(exc)) from exc
    expected_root = {"model", "model_reasoning_effort", "agents"}
    if set(value) != expected_root or not isinstance(value.get("agents"), dict):
        raise HarnessError("config fragment contains fields outside the managed allowlist")
    expected_agents = {"enabled", "max_concurrent_threads_per_session"}
    if set(value["agents"]) != expected_agents:
        raise HarnessError("config fragment contains fields outside the managed allowlist")
    return {
        "model": value["model"],
        "model_reasoning_effort": value["model_reasoning_effort"],
        "agents.enabled": value["agents"]["enabled"],
        "agents.max_concurrent_threads_per_session": value["agents"][
            "max_concurrent_threads_per_session"
        ],
    }


def _toml_literal(value):
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, str):
        return json.dumps(value, ensure_ascii=False)
    raise HarnessError("unsupported managed config value type: {}".format(type(value).__name__))


def _line_comment_suffix(rhs):
    quote = None
    escaped = False
    for index, char in enumerate(rhs):
        if quote == '"':
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                quote = None
        elif quote == "'":
            if char == "'":
                quote = None
        elif char in ('"', "'"):
            quote = char
        elif char == "#":
            prefix = rhs[:index]
            spaces = prefix[len(prefix.rstrip(" \t")) :]
            return spaces + rhs[index:]
    return rhs[len(rhs.rstrip(" \t")) :]


def _section_name(line):
    body = line.rstrip("\r\n")
    match = re.match(r"^\s*\[([^\[\]]+)\]\s*(?:#.*)?$", body)
    if not match:
        return None
    raw = match.group(1).strip()
    if raw == "agents" or raw in ('"agents"', "'agents'"):
        return ("agents",)
    return (raw,)


def _managed_line(line, section):
    for wanted_section, key, dotted in MANAGED_KEYS:
        if section != wanted_section:
            continue
        pattern = r"^(\s*{}\s*=\s*)(.*?)(\r?\n)?$".format(re.escape(key))
        match = re.match(pattern, line)
        if match:
            return dotted, match
    return None, None


def _config_patch(raw, desired):
    try:
        text = raw.decode("utf-8")
        parsed = tomli.loads(text) if text.strip() else {}
    except (UnicodeDecodeError, tomli.TOMLDecodeError) as exc:
        raise HarnessError("existing config.toml is invalid: {}".format(exc)) from exc
    if not isinstance(parsed, dict):
        raise HarnessError("existing config.toml has an unsupported structure")
    agents = parsed.get("agents", {})
    if agents is None:
        agents = {}
    if not isinstance(agents, dict):
        raise HarnessError("existing agents config is not a table")

    before_values = {
        "model": ("model" in parsed, parsed.get("model")),
        "model_reasoning_effort": (
            "model_reasoning_effort" in parsed,
            parsed.get("model_reasoning_effort"),
        ),
        "agents.enabled": ("enabled" in agents, agents.get("enabled")),
        "agents.max_concurrent_threads_per_session": (
            "max_concurrent_threads_per_session" in agents,
            agents.get("max_concurrent_threads_per_session"),
        ),
    }

    lines = text.splitlines(keepends=True)
    offsets = []
    position = 0
    for line in lines:
        offsets.append(position)
        position += len(line)
    section = ()
    found = {}
    agents_section_index = None
    first_section_index = None
    next_after_agents = None
    for index, line in enumerate(lines):
        section_found = _section_name(line)
        any_section = re.match(r"^\s*\[", line) is not None
        if section_found is not None:
            if first_section_index is None:
                first_section_index = index
            if section == ("agents",) and next_after_agents is None:
                next_after_agents = index
            section = section_found
            if section == ("agents",):
                if agents_section_index is not None:
                    raise HarnessError("multiple [agents] tables are unsupported")
                agents_section_index = index
            continue
        if any_section:
            if first_section_index is None:
                first_section_index = index
            if section == ("agents",) and next_after_agents is None:
                next_after_agents = index
            section = ("unsupported table",)
            continue
        dotted, match = _managed_line(line, section)
        if dotted:
            if dotted in found:
                raise HarnessError("duplicate managed config assignment: {}".format(dotted))
            found[dotted] = (index, match)
    if section == ("agents",) and next_after_agents is None:
        next_after_agents = len(lines)
    for dotted, (present, unused) in before_values.items():
        if present != (dotted in found):
            raise HarnessError(
                "managed key {} uses an unsupported quoted, dotted, or multiline assignment".format(
                    dotted
                )
            )

    newline = "\r\n" if "\r\n" in text else "\n"
    edits = []
    for dotted, (index, match) in found.items():
        current_value = before_values[dotted][1]
        if type(current_value) is type(desired[dotted]) and current_value == desired[dotted]:
            continue
        old_line = lines[index]
        prefix, rhs, ending = match.group(1), match.group(2), match.group(3) or ""
        suffix = _line_comment_suffix(rhs)
        old_scalar = rhs[: len(rhs) - len(suffix)] if suffix else rhs
        new_scalar = _toml_literal(desired[dotted])
        if new_scalar != old_scalar:
            start = offsets[index] + len(prefix)
            edits.append(
                {
                    "start": start,
                    "end": start + len(old_scalar),
                    "before": old_scalar,
                    "after": new_scalar,
                    "key": dotted,
                }
            )

    missing_root = [name for section_name, key, name in MANAGED_KEYS if not section_name and name not in found]
    if missing_root:
        insert_index = first_section_index if first_section_index is not None else len(lines)
        start = offsets[insert_index] if insert_index < len(lines) else len(text)
        prefix = "" if start == 0 or text[:start].endswith(("\n", "\r")) else newline
        snippet = prefix + "".join(
            "{} = {}{}".format(name, _toml_literal(desired[name]), newline)
            for name in missing_root
        )
        edits.append(
            {"start": start, "end": start, "before": "", "after": snippet, "key": "root insertion"}
        )

    missing_agents = [
        name for section_name, key, name in MANAGED_KEYS if section_name == ("agents",) and name not in found
    ]
    if missing_agents:
        if agents_section_index is None:
            start = len(text)
            prefix = "" if not text or text.endswith(("\n", "\r")) else newline
            if text and not text.endswith(newline * 2):
                prefix += newline
            snippet = prefix + "[agents]" + newline
        else:
            insert_index = next_after_agents
            start = offsets[insert_index] if insert_index < len(lines) else len(text)
            prefix = "" if start == 0 or text[:start].endswith(("\n", "\r")) else newline
            snippet = prefix
        snippet += "".join(
            "{} = {}{}".format(name.split(".", 1)[1], _toml_literal(desired[name]), newline)
            for name in missing_agents
        )
        edits.append(
            {"start": start, "end": start, "before": "", "after": snippet, "key": "agents insertion"}
        )

    edits.sort(key=lambda item: (item["start"], item["end"]))
    for left, right in zip(edits, edits[1:]):
        if left["end"] > right["start"]:
            raise HarnessError("overlapping config edits")
    output = text
    for edit in reversed(edits):
        output = output[: edit["start"]] + edit["after"] + output[edit["end"] :]
    try:
        check = tomli.loads(output) if output.strip() else {}
    except tomli.TOMLDecodeError as exc:
        raise HarnessError("managed patch would produce invalid TOML: {}".format(exc)) from exc
    for dotted, wanted in desired.items():
        if dotted.startswith("agents."):
            actual = check.get("agents", {}).get(dotted.split(".", 1)[1])
        else:
            actual = check.get(dotted)
        if actual != wanted or type(actual) is not type(wanted):
            raise HarnessError("managed patch did not set {} exactly".format(dotted))
    if _without_managed(parsed) != _without_managed(check):
        raise HarnessError("managed patch would alter unrelated TOML values")

    inverse = []
    delta = 0
    for edit in edits:
        after_start = edit["start"] + delta
        inverse.append(
            {
                "start": after_start,
                "before_b64": base64.b64encode(edit["before"].encode("utf-8")).decode("ascii"),
                "after_b64": base64.b64encode(edit["after"].encode("utf-8")).decode("ascii"),
                "key": edit["key"],
            }
        )
        delta += len(edit["after"]) - (edit["end"] - edit["start"])
    summary = [
        {
            "key": dotted,
            "before_present": before_values[dotted][0],
            "before": _summary_value(before_values[dotted][1]),
            "after": desired[dotted],
            "changed": (not before_values[dotted][0] or before_values[dotted][1] != desired[dotted]),
        }
        for unused_section, unused_key, dotted in MANAGED_KEYS
    ]
    return output.encode("utf-8"), inverse, summary


def _summary_value(value):
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, (list, tuple)):
        return [_summary_value(item) for item in value]
    if isinstance(value, dict):
        return {str(key): _summary_value(item) for key, item in value.items()}
    if hasattr(value, "isoformat"):
        return value.isoformat()
    return "<{}>".format(type(value).__name__)


def _without_managed(value):
    result = copy.deepcopy(value)
    result.pop("model", None)
    result.pop("model_reasoning_effort", None)
    agents = result.get("agents")
    if isinstance(agents, dict):
        agents.pop("enabled", None)
        agents.pop("max_concurrent_threads_per_session", None)
        if not agents:
            result.pop("agents", None)
    return result


def _identity(path):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return {"kind": "absent"}
    except OSError as exc:
        raise HarnessError("cannot inspect target {}: {}".format(path, exc)) from exc
    if stat.S_ISLNK(info.st_mode):
        try:
            link = os.readlink(str(path))
        except OSError as exc:
            raise HarnessError("cannot read target link {}: {}".format(path, exc)) from exc
        return {"kind": "symlink", "link": link}
    if stat.S_ISREG(info.st_mode):
        return {"kind": "file", "sha256": _sha256(_read_bytes(path)), "size": info.st_size}
    if stat.S_ISDIR(info.st_mode):
        return {"kind": "directory"}
    return {"kind": "other"}


def _canonical_home(value):
    supplied = Path(value).expanduser()
    if not supplied.is_absolute():
        supplied = Path.cwd() / supplied
    supplied = Path(os.path.abspath(str(supplied)))
    current = Path(supplied.anchor)
    for part in supplied.parts[1:]:
        current = current / part
        try:
            if current.is_symlink():
                raise HarnessError("home contains a symlinked path component: {}".format(current))
        except OSError as exc:
            raise HarnessError("cannot inspect home path {}: {}".format(current, exc)) from exc
    try:
        home = supplied.resolve(strict=True)
    except OSError as exc:
        raise HarnessError("home must be an existing directory: {}".format(exc)) from exc
    if not home.is_dir() or home.is_symlink():
        raise HarnessError("home must be an existing, non-symlink directory")
    protected = (CLAUDE_HOME.resolve(strict=False), SHARED_ROOT.resolve(strict=False))
    if any(home == root or root in home.parents for root in protected):
        raise HarnessError("refusing a harness source or Claude runtime path as --home: {}".format(home))
    return home


def _target_paths(home):
    return {
        "agents": home / ".codex" / "AGENTS.md",
        "config": home / ".codex" / "config.toml",
        "agent:harness-planner.toml": home / ".codex" / "agents" / "harness-planner.toml",
        "agent:harness-builder.toml": home / ".codex" / "agents" / "harness-builder.toml",
        "agent:harness-summarizer.toml": home / ".codex" / "agents" / "harness-summarizer.toml",
        "skill": home / ".agents" / "skills" / "savepoint",
    }


def _paths_for_scope(home, scope):
    paths = _target_paths(home)
    if scope == INSTRUCTIONS_SCOPE:
        return {"agents": paths["agents"]}
    if scope == FULL_SCOPE:
        return paths
    raise HarnessError("unsupported plan/receipt scope")


@contextlib.contextmanager
def _home_operation_lock(home):
    try:
        LOCK_ROOT.mkdir(parents=True, exist_ok=True)
        mode = LOCK_ROOT.lstat().st_mode
    except OSError as exc:
        raise HarnessError("cannot prepare harness operation lock: {}".format(exc)) from exc
    if stat.S_ISLNK(mode) or not stat.S_ISDIR(mode):
        raise HarnessError("harness operation lock root is not a regular directory")
    lock_path = LOCK_ROOT / ("{}.lock".format(_sha256(str(home).encode("utf-8"))))
    flags = os.O_RDWR | os.O_CREAT
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    try:
        descriptor = os.open(str(lock_path), flags, 0o600)
    except OSError as exc:
        raise HarnessError("cannot open harness operation lock: {}".format(exc)) from exc
    try:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise HarnessError("harness operation lock is not a regular file")
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        yield
    finally:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_UN)
        finally:
            os.close(descriptor)


def _assert_safe_ancestors(home, path, include_target=True):
    try:
        relative = path.relative_to(home)
    except ValueError as exc:
        raise HarnessError("target escapes planned home: {}".format(path)) from exc
    current = home
    parts = relative.parts if include_target else relative.parts[:-1]
    for part in parts:
        current = current / part
        try:
            mode = current.lstat().st_mode
        except FileNotFoundError:
            continue
        except OSError as exc:
            raise HarnessError("cannot inspect target path {}: {}".format(current, exc)) from exc
        if stat.S_ISLNK(mode):
            raise HarnessError("refusing symlinked target path component: {}".format(current))
        if current != path and not stat.S_ISDIR(mode):
            raise HarnessError("target ancestor is not a directory: {}".format(current))


def _file_target_before(path, managed_kind):
    identity = _identity(path)
    if identity["kind"] == "absent":
        return identity
    if identity["kind"] != "file":
        raise HarnessError("target is not an absent or regular managed file: {}".format(path))
    if not _valid_managed_output(_read_bytes(path), managed_kind):
        raise HarnessError("existing unmanaged file conflicts with harness target: {}".format(path))
    return identity


def _skill_before(path):
    identity = _identity(path)
    if identity["kind"] == "absent":
        return identity
    if identity["kind"] != "symlink":
        raise HarnessError("existing savepoint target is not this harness link: {}".format(path))
    raw = Path(identity["link"])
    resolved = (path.parent / raw).resolve(strict=False) if not raw.is_absolute() else raw.resolve(strict=False)
    if resolved != SKILL_SOURCE.resolve():
        raise HarnessError("existing savepoint link points outside this harness: {}".format(path))
    return identity


def _after_file(data):
    return {"kind": "file", "sha256": _sha256(data), "size": len(data)}


def _artifact_path(value, label, must_exist=False):
    path = Path(value).expanduser()
    if not path.is_absolute():
        path = Path.cwd() / path
    path = Path(os.path.abspath(str(path)))
    try:
        path.relative_to(CACHE.resolve())
    except ValueError as exc:
        raise HarnessError("{} must live under {}".format(label, CACHE)) from exc
    _assert_no_symlink_to_root(CACHE.resolve(), path, include_target=must_exist)
    return path.resolve(strict=must_exist)


def _assert_no_symlink_to_root(root, path, include_target):
    current = root
    try:
        relative = path.relative_to(root)
    except ValueError as exc:
        raise HarnessError("artifact escapes cache: {}".format(path)) from exc
    parts = relative.parts if include_target else relative.parts[:-1]
    for part in parts:
        current = current / part
        try:
            mode = current.lstat().st_mode
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(mode):
            raise HarnessError("refusing symlinked artifact path: {}".format(current))
        if current != path and not stat.S_ISDIR(mode):
            raise HarnessError("artifact ancestor is not a directory: {}".format(current))


def _digest_record(record):
    body = {key: value for key, value in record.items() if key != "digest"}
    return _sha256(json.dumps(body, sort_keys=True, separators=(",", ":")).encode("utf-8"))


def _atomic_write(path, data, mode=None, *, before_replace=None):
    if before_replace is None:
        path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=".harness-", dir=str(path.parent))
    try:
        if mode is not None:
            os.fchmod(fd, mode)
        with os.fdopen(fd, "wb", closefd=False) as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        if before_replace is not None:
            before_replace()
        os.replace(temporary, str(path))
    except Exception:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise
    finally:
        os.close(fd)


def _atomic_symlink(path, link, *, before_replace=None):
    fd, temporary = tempfile.mkstemp(prefix=".harness-link-", dir=str(path.parent))
    os.close(fd)
    os.unlink(temporary)
    try:
        os.symlink(link, temporary)
        if before_replace is not None:
            before_replace()
        os.replace(temporary, str(path))
    finally:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass


def _exclusive_write(path, data, mode):
    fd, temporary = tempfile.mkstemp(prefix=".harness-exclusive-", dir=str(path.parent))
    try:
        os.fchmod(fd, mode)
        with os.fdopen(fd, "wb", closefd=False) as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        try:
            os.link(temporary, str(path))
        except FileExistsError as exc:
            raise HarnessError("refusing to overwrite existing artifact: {}".format(path)) from exc
    finally:
        os.close(fd)
        try:
            os.unlink(temporary)
        except OSError:
            pass


def _write_json(path, value, exclusive=False):
    if exclusive and path.exists():
        raise HarnessError("refusing to overwrite existing artifact: {}".format(path))
    raw = (json.dumps(value, indent=2, sort_keys=True) + "\n").encode("utf-8")
    if exclusive:
        _exclusive_write(path, raw, 0o600)
    else:
        _atomic_write(path, raw, 0o600)


def _fresh_preview_path(value, label):
    if value is None:
        return None
    path = _artifact_path(value, label)
    if path.exists() or path.is_symlink():
        raise HarnessError("refusing to overwrite existing {}: {}".format(label, path))
    if not path.parent.is_dir():
        raise HarnessError("{} parent directory must already exist: {}".format(label, path.parent))
    return path


def _instruction_diff(before, after):
    return b"".join(
        difflib.diff_bytes(
            difflib.unified_diff,
            before.splitlines(keepends=True),
            after.splitlines(keepends=True),
            fromfile=b"installed/.codex/AGENTS.md",
            tofile=b"preview/.codex/AGENTS.md",
        )
    )


def create_plan(
    home_value,
    out_value,
    instructions_only=False,
    rendered_out_value=None,
    diff_out_value=None,
):
    scope = INSTRUCTIONS_SCOPE if instructions_only else FULL_SCOPE
    if scope != INSTRUCTIONS_SCOPE and (rendered_out_value is not None or diff_out_value is not None):
        raise HarnessError("instruction preview artifacts require --instructions-only")
    home = _canonical_home(home_value)
    out = _artifact_path(out_value, "plan output")
    if out.exists() or out.is_symlink():
        raise HarnessError("refusing to overwrite existing plan: {}".format(out))
    out.parent.mkdir(parents=True, exist_ok=True)
    receipt = out.with_name(out.name + ".receipt.json")
    rendered_out = _fresh_preview_path(rendered_out_value, "rendered preview output")
    diff_out = _fresh_preview_path(diff_out_value, "diff preview output")
    selected_outputs = [path for path in (out, receipt, rendered_out, diff_out) if path is not None]
    if len(selected_outputs) != len(set(selected_outputs)):
        raise HarnessError("plan and preview output paths must be distinct")
    try:
        claude_commit = _claude_defaults_commit()
    except HarnessError as exc:
        raise HarnessError(
            "cannot establish committed provenance for {}: {}".format(SHARED_RULES, exc)
        ) from exc
    instruction_sources = _instruction_source_bytes()
    if instruction_sources[0] != _committed_shared_rules(claude_commit):
        raise HarnessError(
            "{} does not match committed bytes at {}".format(SHARED_RULES, claude_commit)
        )
    sources = _source_manifest(scope, instruction_sources)
    rendered_agents = _render_agents(instruction_sources)
    paths = _paths_for_scope(home, scope)
    for name, path in paths.items():
        _assert_safe_ancestors(home, path, include_target=(name != "skill"))

    before_agents = _file_target_before(paths["agents"], "html")
    targets = [
        {
            "name": "agents",
            "path": str(paths["agents"]),
            "before": before_agents,
            "after": _after_file(rendered_agents),
        }
    ]
    file_changes = [
        {
            "target": "agents",
            "action": "unchanged" if before_agents == _after_file(rendered_agents) else "write",
            "before": before_agents,
            "after": _after_file(rendered_agents),
        }
    ]
    config_summary = []
    if scope == FULL_SCOPE:
        desired = _desired_config()
        agent_outputs = _agent_outputs()
        before_config = _identity(paths["config"])
        if before_config["kind"] not in ("absent", "file"):
            raise HarnessError(
                "config target must be absent or a regular file: {}".format(paths["config"])
            )
        config_raw = b"" if before_config["kind"] == "absent" else _read_bytes(paths["config"])
        config_output, unused_inverse, config_summary = _config_patch(config_raw, desired)
        targets.append(
            {
                "name": "config",
                "path": str(paths["config"]),
                "before": before_config,
                "after": _after_file(config_output),
            }
        )
        for name in AGENT_NAMES:
            key = "agent:" + name
            before = _file_target_before(paths[key], "toml")
            after = _after_file(agent_outputs[name])
            targets.append(
                {"name": key, "path": str(paths[key]), "before": before, "after": after}
            )
            file_changes.append(
                {
                    "target": key,
                    "action": "unchanged" if before == after else "write",
                    "before": before,
                    "after": after,
                }
            )
        before_skill = _skill_before(paths["skill"])
        after_skill = {"kind": "symlink", "link": str(SKILL_SOURCE)}
        targets.append(
            {
                "name": "skill",
                "path": str(paths["skill"]),
                "before": before_skill,
                "after": after_skill,
            }
        )
        file_changes.append(
            {
                "target": "skill",
                "action": "unchanged" if before_skill == after_skill else "link",
                "before": before_skill,
                "after": after_skill,
            }
        )
    plan = {
        "schema": PLAN_SCHEMA,
        "scope": scope,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "repo_root": str(ROOT),
        "home": str(home),
        "receipt": str(receipt),
        "shared_source_commit": claude_commit,
        "sources": sources,
        "targets": targets,
        "changes": {"config": config_summary, "files": file_changes},
    }
    preview_artifacts = {}
    preview_data = {}
    if rendered_out is not None:
        preview_data["rendered"] = (rendered_out, rendered_agents)
    if diff_out is not None:
        installed = b"" if before_agents["kind"] == "absent" else _read_bytes(paths["agents"])
        preview_data["diff"] = (diff_out, _instruction_diff(installed, rendered_agents))
    for name, (path, data) in preview_data.items():
        preview_artifacts[name] = {"path": str(path), "identity": _after_file(data)}
    if preview_artifacts:
        plan["preview_artifacts"] = preview_artifacts
    plan["digest"] = _digest_record(plan)
    written_previews = []
    try:
        for path, data in preview_data.values():
            _exclusive_write(path, data, 0o600)
            written_previews.append(path)
        for target in targets:
            if _identity(Path(target["path"])) != target["before"]:
                raise HarnessError("target drift while creating plan: {}".format(target["path"]))
        _verify_source_manifest(sources, _source_manifest(scope), "while creating plan")
        _write_json(out, plan, exclusive=True)
    except Exception:
        for path in reversed(written_previews):
            try:
                expected = next(
                    _after_file(data)
                    for candidate, data in preview_data.values()
                    if candidate == path
                )
                if _identity(path) == expected:
                    path.unlink()
            except (OSError, HarnessError, StopIteration):
                pass
        raise
    return plan, out


def _load_record(path_value, label, *schemas):
    path = _artifact_path(path_value, label, must_exist=True)
    identity = _identity(path)
    if identity["kind"] != "file":
        raise HarnessError("{} must be a regular file".format(label))
    try:
        record = json.loads(_read_bytes(path).decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise HarnessError("invalid {}: {}".format(label, exc)) from exc
    if not isinstance(record, dict) or record.get("schema") not in schemas:
        raise HarnessError("unsupported {} schema".format(label))
    if record.get("digest") != _digest_record(record):
        raise HarnessError("{} digest mismatch".format(label))
    return record, path


def _planned_claude_commit(plan):
    planned_commit = plan.get("shared_source_commit")
    if not isinstance(planned_commit, str) or re.fullmatch(
        r"[0-9a-f]{40,64}", planned_commit
    ) is None:
        raise HarnessError("plan does not contain a valid shared source commit")
    return planned_commit


def check_plan_shared_sources(plan_value):
    plan, unused_path = _load_record(plan_value, "plan", PLAN_SCHEMA, LEGACY_PLAN_SCHEMA)
    scope = _plan_scope(plan)
    planned_commit = _planned_claude_commit(plan)
    planned_sources = plan.get("sources")
    if not isinstance(planned_sources, list):
        raise HarnessError("invalid plan source manifest")
    planned_claude = [
        source
        for source in planned_sources
        if isinstance(source, dict) and str(source.get("name", "")).startswith("shared/")
    ]
    if plan["schema"] == LEGACY_PLAN_SCHEMA:
        current_commit, current_claude = _claude_source_snapshot(scope)
        if current_commit != planned_commit:
            raise HarnessError("shared source drift since plan creation: HEAD changed")
    else:
        current_claude = _claude_source_manifest(scope)
    _verify_source_manifest(planned_claude, current_claude, "since plan creation")
    return planned_commit


def _validate_preview_artifacts(plan, targets):
    artifacts = plan.get("preview_artifacts")
    if artifacts is None:
        return
    if _plan_scope(plan) != INSTRUCTIONS_SCOPE:
        raise HarnessError("preview artifacts are only supported for instructions-only plans")
    if not isinstance(artifacts, dict) or not artifacts or not set(artifacts) <= {
        "rendered",
        "diff",
    }:
        raise HarnessError("invalid plan preview artifact mapping")
    seen = set()
    for name, entry in artifacts.items():
        if not isinstance(entry, dict) or set(entry) != {"path", "identity"}:
            raise HarnessError("invalid {} preview artifact".format(name))
        path = _artifact_path(entry.get("path", ""), "{} preview artifact".format(name), True)
        if path in seen:
            raise HarnessError("duplicate plan preview artifact path")
        seen.add(path)
        identity = entry.get("identity")
        if _identity(path) != identity:
            raise HarnessError("{} preview artifact drift since plan creation: {}".format(name, path))
        if name == "rendered" and identity != targets["agents"].get("after"):
            raise HarnessError("rendered preview does not match planned AGENTS.md")


def _validate_plan(plan):
    if plan.get("repo_root") != str(ROOT):
        raise HarnessError("plan belongs to a different harness repository")
    scope = _plan_scope(plan)
    home = _canonical_home(plan.get("home", ""))
    receipt = _artifact_path(plan.get("receipt", ""), "receipt output")
    planned_commit = _planned_claude_commit(plan)
    instruction_sources = None
    if plan["schema"] == LEGACY_PLAN_SCHEMA:
        current_commit, current_sources = _source_snapshot(scope)
        if current_commit != planned_commit:
            raise HarnessError("shared source drift since plan creation: HEAD changed")
    else:
        instruction_sources = _instruction_source_bytes()
        current_sources = _source_manifest(scope, instruction_sources)
    _verify_source_manifest(plan.get("sources"), current_sources, "since plan creation")
    expected_paths = _paths_for_scope(home, scope)
    targets = plan.get("targets")
    if not isinstance(targets, list) or len(targets) != len(expected_paths):
        raise HarnessError("plan target allowlist mismatch")
    by_name = {}
    for target in targets:
        if not isinstance(target, dict) or target.get("name") in by_name:
            raise HarnessError("invalid or duplicate plan target")
        by_name[target.get("name")] = target
    if set(by_name) != set(expected_paths):
        raise HarnessError("plan target allowlist mismatch")
    for name, path in expected_paths.items():
        target = by_name[name]
        if target.get("path") != str(path):
            raise HarnessError("plan target path mismatch for {}".format(name))
        _assert_safe_ancestors(home, path, include_target=(name != "skill"))
    _validate_preview_artifacts(plan, by_name)
    return scope, home, receipt, by_name, instruction_sources


def _ensure_parents(home, targets, created):
    parents = sorted({path.parent for path in targets}, key=lambda value: len(value.parts))
    for parent in parents:
        relative = parent.relative_to(home)
        current = home
        for part in relative.parts:
            current = current / part
            try:
                mode = current.lstat().st_mode
            except FileNotFoundError:
                os.mkdir(str(current))
                created.append(current)
                continue
            if stat.S_ISLNK(mode) or not stat.S_ISDIR(mode):
                raise HarnessError("unsafe target ancestor: {}".format(current))


def _allowed_created_dirs(home, target_paths):
    allowed = set()
    for target in target_paths:
        current = target.parent
        while current != home:
            try:
                current.relative_to(home)
            except ValueError as exc:
                raise HarnessError("target parent escapes home: {}".format(current)) from exc
            allowed.add(current)
            current = current.parent
    return allowed


def _restore_snapshot(path, identity, data=None, mode=None):
    current = _identity(path)
    if identity["kind"] == "absent":
        if current["kind"] != "absent":
            if current["kind"] == "directory":
                raise HarnessError("recovery target unexpectedly became a directory: {}".format(path))
            path.unlink()
        return
    if identity["kind"] == "file":
        _atomic_write(path, data, 0o600 if mode is None else mode)
        return
    if identity["kind"] == "symlink":
        _atomic_symlink(path, identity["link"])
        return
    raise HarnessError("cannot restore unsupported target type: {}".format(identity["kind"]))


def apply_plan(plan_value):
    plan, plan_path = _load_record(plan_value, "plan", PLAN_SCHEMA, LEGACY_PLAN_SCHEMA)
    if plan.get("repo_root") != str(ROOT):
        raise HarnessError("plan belongs to a different harness repository")
    home = _canonical_home(plan.get("home", ""))
    with _home_operation_lock(home):
        return _apply_plan_locked(plan, plan_path)


def _apply_plan_locked(plan, plan_path):
    scope, home, receipt_path, targets, instruction_sources = _validate_plan(plan)
    rendered_agents = _render_agents(instruction_sources)
    paths = _paths_for_scope(home, scope)
    current = {name: _identity(path) for name, path in paths.items()}
    all_after = all(current[name] == targets[name]["after"] for name in paths)
    if all_after and (receipt_path.exists() or receipt_path.is_symlink()):
        prior_receipt, unused_receipt_path = _load_record(
            receipt_path, "receipt", RECEIPT_SCHEMA
        )
        if prior_receipt.get("plan_digest") != plan["digest"]:
            raise HarnessError("existing receipt does not belong to this plan")
        print("Already applied; receipt: {}".format(receipt_path))
        return receipt_path
    if all_after and any(targets[name]["before"] != targets[name]["after"] for name in paths):
        if not receipt_path.exists() and not receipt_path.is_symlink():
            raise HarnessError("targets are active but the planned rollback receipt is missing")
    for name in paths:
        if current[name] != targets[name]["before"]:
            raise HarnessError("target drift since plan creation: {}".format(paths[name]))
    if receipt_path.exists() or receipt_path.is_symlink():
        raise HarnessError("refusing to overwrite existing receipt: {}".format(receipt_path))

    config_inverse = []
    outputs = {"agents": ("file", rendered_agents)}
    if scope == FULL_SCOPE:
        desired = _desired_config()
        agent_outputs = _agent_outputs()
        config_before_raw = (
            b""
            if targets["config"]["before"]["kind"] == "absent"
            else _read_bytes(paths["config"])
        )
        config_output, config_inverse, unused_summary = _config_patch(config_before_raw, desired)
        outputs["config"] = ("file", config_output)
        for name in AGENT_NAMES:
            outputs["agent:" + name] = ("file", agent_outputs[name])
        outputs["skill"] = ("symlink", str(SKILL_SOURCE))
    for name, (kind, value) in outputs.items():
        expected_after = _after_file(value) if kind == "file" else {"kind": "symlink", "link": value}
        if targets[name].get("after") != expected_after:
            raise HarnessError("planned output hash mismatch for {}".format(name))

    changed = [name for name in paths if targets[name]["before"] != targets[name]["after"]]
    created_dirs = []
    snapshots = {}
    written = []
    try:
        _ensure_parents(home, [paths[name] for name in changed], created_dirs)
        for name in changed:
            path = paths[name]
            _assert_safe_ancestors(home, path, include_target=(name != "skill"))
            if _identity(path) != targets[name]["before"]:
                raise HarnessError("target drift during apply: {}".format(path))
            before = targets[name]["before"]
            snapshots[name] = (
                (_read_bytes(path), path.stat().st_mode & 0o777)
                if before["kind"] == "file"
                else (None, None)
            )
            kind, value = outputs[name]
            if kind == "file":
                old_mode = path.stat().st_mode & 0o777 if before["kind"] == "file" else (0o600 if name == "config" else 0o644)
                _atomic_write(path, value, old_mode)
            else:
                _atomic_symlink(path, value)
            written.append(name)
            if _identity(path) != targets[name]["after"]:
                raise HarnessError("target write verification failed: {}".format(path))

        receipt_targets = []
        for name in changed:
            before = targets[name]["before"]
            entry = {
                "name": name,
                "path": str(paths[name]),
                "before": before,
                "after": targets[name]["after"],
            }
            if name == "config":
                entry["inverse_managed_edits"] = config_inverse
            elif before["kind"] == "file":
                entry["previous_file_b64"] = base64.b64encode(snapshots[name][0]).decode("ascii")
            if before["kind"] == "file":
                entry["previous_mode"] = snapshots[name][1]
            receipt_targets.append(entry)
        receipt = {
            "schema": RECEIPT_SCHEMA,
            "scope": scope,
            "created_at": datetime.now(timezone.utc).isoformat(),
            "repo_root": str(ROOT),
            "home": str(home),
            "plan": str(plan_path),
            "plan_digest": plan["digest"],
            "targets": receipt_targets,
            "created_dirs": [str(path) for path in created_dirs],
        }
        receipt["digest"] = _digest_record(receipt)
        _write_json(receipt_path, receipt, exclusive=True)
    except Exception as exc:
        recovery_errors = []
        for name in reversed(written):
            try:
                if _identity(paths[name]) != targets[name]["after"]:
                    recovery_errors.append(
                        "{}: not recovered because the target changed after this attempt's write".format(
                            paths[name]
                        )
                    )
                    continue
                _restore_snapshot(
                    paths[name],
                    targets[name]["before"],
                    snapshots[name][0],
                    snapshots[name][1],
                )
            except Exception as recovery_exc:
                recovery_errors.append("{}: {}".format(paths[name], recovery_exc))
        for directory in reversed(created_dirs):
            try:
                directory.rmdir()
            except OSError:
                pass
        if recovery_errors:
            message = "apply failed; safe recovery was incomplete: {}; recovery errors: {}".format(
                exc, "; ".join(recovery_errors)
            )
        else:
            message = "apply failed and touched targets were recovered: {}".format(exc)
        raise HarnessError(message) from exc
    print("Applied {} target(s); receipt: {}".format(len(changed), receipt_path))
    return receipt_path


def _decode_inverse(value, label):
    try:
        return base64.b64decode(value, validate=True).decode("utf-8")
    except (TypeError, ValueError) as exc:
        raise HarnessError("invalid receipt {} data".format(label)) from exc


def _inverse_config(raw, edits):
    if not isinstance(edits, list):
        raise HarnessError("invalid config inverse edit list")
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise HarnessError("active config is not UTF-8") from exc
    decoded = []
    for edit in edits:
        if not isinstance(edit, dict) or not isinstance(edit.get("start"), int):
            raise HarnessError("invalid config inverse edit")
        before = _decode_inverse(edit.get("before_b64", ""), "before")
        after = _decode_inverse(edit.get("after_b64", ""), "after")
        decoded.append((edit["start"], before, after))
    for start, before, after in reversed(decoded):
        if text[start : start + len(after)] != after:
            raise HarnessError("active config no longer matches managed inverse patch")
        text = text[:start] + before + text[start + len(after) :]
    try:
        if text.strip():
            tomli.loads(text)
    except tomli.TOMLDecodeError as exc:
        raise HarnessError("config rollback would produce invalid TOML: {}".format(exc)) from exc
    return text.encode("utf-8")


def rollback_receipt(receipt_value):
    receipt, unused_path = _load_record(receipt_value, "receipt", RECEIPT_SCHEMA)
    if receipt.get("repo_root") != str(ROOT):
        raise HarnessError("receipt belongs to a different harness repository")
    home = _canonical_home(receipt.get("home", ""))
    with _home_operation_lock(home):
        return _rollback_receipt_locked(receipt)


def _rollback_target(home, path, name, entry):
    before, after = entry["before"], entry["after"]
    previous_mode = entry.get("previous_mode")
    active_mode = previous_mode
    if after["kind"] == "file" and active_mode is None:
        active_mode = 0o600 if name == "config" else 0o644

    def state():
        _assert_safe_ancestors(home, path, include_target=(name != "skill"))
        identity = _identity(path)
        mode = stat.S_IMODE(path.lstat().st_mode) if identity["kind"] == "file" else None
        return identity, mode

    expected_before = (before, previous_mode if before["kind"] == "file" else None)
    expected_after = (after, active_mode if after["kind"] == "file" else None)

    def require_active(current):
        if current != expected_after:
            raise HarnessError("refusing to overwrite intervening target change")

    current = state()
    if current == expected_before:
        return False
    require_active(current)

    def before_replace():
        require_active(state())

    if before["kind"] == "absent":
        path.unlink()
    elif before["kind"] == "symlink":
        _atomic_symlink(path, before["link"], before_replace=before_replace)
    else:
        if name == "config":
            raw = _read_bytes(path)
            require_active((_after_file(raw), current[1]))
            previous = _inverse_config(raw, entry.get("inverse_managed_edits", []))
        else:
            try:
                previous = base64.b64decode(entry["previous_file_b64"], validate=True)
            except (KeyError, TypeError, ValueError) as exc:
                raise HarnessError("invalid previous file data") from exc
        if _after_file(previous) != before:
            raise HarnessError("previous file data does not reproduce the recorded pre-activation identity")
        before_replace()
        _atomic_write(path, previous, previous_mode, before_replace=before_replace)
    if state() != expected_before:
        raise HarnessError("target changed during rollback verification")
    return True


def _rollback_receipt_locked(receipt):
    scope = _plan_scope(receipt)
    home = _canonical_home(receipt.get("home", ""))
    allowed = _paths_for_scope(home, scope)
    entries = receipt.get("targets")
    if not isinstance(entries, list):
        raise HarnessError("invalid receipt target list")
    by_name = {}
    for entry in entries:
        name = entry.get("name") if isinstance(entry, dict) else None
        if (
            not isinstance(name, str)
            or name not in allowed
            or name in by_name
            or entry.get("path") != str(allowed[name])
        ):
            raise HarnessError("receipt target allowlist mismatch")
        before, after = entry.get("before"), entry.get("after")
        active_kind = "symlink" if name == "skill" else "file"
        if (
            not isinstance(before, dict)
            or before.get("kind") not in ("absent", active_kind)
            or not isinstance(after, dict)
            or after.get("kind") != active_kind
        ):
            raise HarnessError("invalid receipt target identity for {}".format(name))
        if before["kind"] == "absent" and before != {"kind": "absent"}:
            raise HarnessError("invalid absent target identity for {}".format(name))
        elif before["kind"] == "file":
            mode = entry.get("previous_mode")
            if type(mode) is not int or not 0 <= mode <= 0o777:
                raise HarnessError("invalid previous file mode for {}".format(name))
        elif before["kind"] == "symlink":
            link = before.get("link")
            if (
                not isinstance(link, str)
                or not link
                or "\0" in link
                or before != {"kind": "symlink", "link": link}
            ):
                raise HarnessError("invalid previous link for {}".format(name))
        by_name[name] = entry

    created_dirs = receipt.get("created_dirs")
    if not isinstance(created_dirs, list) or not all(isinstance(item, str) for item in created_dirs):
        raise HarnessError("invalid receipt created directory list")
    if len(created_dirs) != len(set(created_dirs)):
        raise HarnessError("duplicate receipt created directory")
    allowed_dirs = _allowed_created_dirs(home, allowed.values())
    if any(Path(item) not in allowed_dirs for item in created_dirs):
        raise HarnessError("receipt created directory allowlist mismatch")

    restored = 0
    issues = {}
    for name, entry in by_name.items():
        path = allowed[name]
        try:
            if _rollback_target(home, path, name, entry):
                restored += 1
        except (HarnessError, OSError) as exc:
            issues[path] = str(exc)

    for raw_directory in reversed(created_dirs):
        directory = Path(raw_directory)
        if any(directory in path.parents for path in issues):
            continue
        try:
            _assert_safe_ancestors(home, directory)
            directory.rmdir()
        except HarnessError as exc:
            issues[directory] = str(exc)
        except OSError as exc:
            if exc.errno not in (errno.ENOENT, errno.ENOTEMPTY, errno.EEXIST):
                issues[directory] = str(exc)

    if restored:
        print("Rolled back {} target(s).".format(restored))
    if issues:
        details = "\n".join("  {}: {}".format(path, issue) for path, issue in issues.items())
        raise HarnessError("rollback incomplete; review these paths and retry the same receipt:\n" + details)
    if not restored:
        print("Already rolled back.")


def status(home_value):
    home = _canonical_home(home_value)
    desired = _desired_config()
    sources_ok = True
    source_error = None
    try:
        _source_snapshot(FULL_SCOPE)
        rendered_agents = _render_agents()
        agent_outputs = _agent_outputs()
    except HarnessError as exc:
        sources_ok = False
        source_error = str(exc)
        rendered_agents = b""
        agent_outputs = {}
    paths = _target_paths(home)
    for name, path in paths.items():
        _assert_safe_ancestors(home, path, include_target=(name != "skill"))
    states = {}
    expected_files = {
        "agents": rendered_agents,
        **{"agent:" + name: data for name, data in agent_outputs.items()},
    }
    for name, data in expected_files.items():
        current = _identity(paths[name])
        expected = _after_file(data)
        states[name] = "active" if sources_ok and current == expected else current["kind"]
    skill = _identity(paths["skill"])
    expected_skill = {"kind": "symlink", "link": str(SKILL_SOURCE)}
    states["skill"] = "active" if skill == expected_skill else skill["kind"]
    config_identity = _identity(paths["config"])
    if config_identity["kind"] == "file":
        try:
            parsed = tomli.loads(_read_bytes(paths["config"]).decode("utf-8"))
            values = {
                "model": parsed.get("model"),
                "model_reasoning_effort": parsed.get("model_reasoning_effort"),
                "agents.enabled": parsed.get("agents", {}).get("enabled"),
                "agents.max_concurrent_threads_per_session": parsed.get("agents", {}).get(
                    "max_concurrent_threads_per_session"
                ),
            }
            states["config"] = "active" if values == desired else "different"
        except (UnicodeDecodeError, tomli.TOMLDecodeError, AttributeError):
            states["config"] = "invalid"
    else:
        states["config"] = config_identity["kind"]
    active = sources_ok and all(value == "active" for value in states.values())
    result = {
        "schema": "codex-harness-status-v1",
        "home": str(home),
        "active": active,
        "sources_ok": sources_ok,
        "targets": states,
    }
    if source_error:
        result["source_error"] = source_error
    print(json.dumps(result, indent=2, sort_keys=True))
    return active


def _parser():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    plan = commands.add_parser("plan", help="write a hash-bound, managed-only activation plan")
    plan.add_argument("--home", default=str(Path.home()), help="home directory to target")
    plan.add_argument("--out", required=True, help="plan JSON path under this repository's cache/")
    plan.add_argument(
        "--instructions-only",
        action="store_true",
        help="plan only the rendered .codex/AGENTS.md target",
    )
    plan.add_argument(
        "--rendered-out",
        help="write the reviewed rendered AGENTS.md to a fresh path under cache/",
    )
    plan.add_argument(
        "--diff-out",
        help="write its unified diff from the installed target to a fresh path under cache/",
    )
    apply = commands.add_parser("apply", help="apply an unchanged reviewed plan")
    apply.add_argument("--plan", required=True, help="plan JSON path under cache/")
    inspect = commands.add_parser("status", help="report managed target state")
    inspect.add_argument("--home", default=str(Path.home()), help="home directory to inspect")
    rollback = commands.add_parser("rollback", help="roll back unchanged activation outputs")
    rollback.add_argument("--receipt", required=True, help="receipt JSON path under cache/")
    return parser


def main(argv=None):
    args = _parser().parse_args(argv)
    try:
        if args.command == "plan":
            plan, path = create_plan(
                args.home,
                args.out,
                instructions_only=args.instructions_only,
                rendered_out_value=args.rendered_out,
                diff_out_value=args.diff_out,
            )
            print("Wrote plan: {}".format(path))
            print(json.dumps(plan["changes"], indent=2, sort_keys=True))
            return 0
        if args.command == "apply":
            apply_plan(args.plan)
            return 0
        if args.command == "status":
            return 0 if status(args.home) else 1
        if args.command == "rollback":
            rollback_receipt(args.receipt)
            return 0
    except HarnessError as exc:
        print("error: {}".format(exc), file=sys.stderr)
        return 2
    return 2


if __name__ == "__main__":
    sys.exit(main())
