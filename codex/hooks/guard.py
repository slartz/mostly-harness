#!/usr/bin/env python3
"""Conservative PreToolUse guard for six verified token-waste patterns."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import sys
import time
from typing import Any

import runtime


IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".svg"}
TASK_OUTPUT = re.compile(r"(?:^|/)tasks/[^/\s'\"]+\.output$")
SPAWN_TOOLS = {"Agent", "spawn_agent", "collaboration.spawn_agent"}

# These are deliberately exact. Unknown local/MCP schemas are not guessed.
READ_ADAPTERS = {
    "Read": {"paths": ("file_path",), "bounds": ("limit",)},
    "read_file": {"paths": ("path", "file_path"), "bounds": ("limit", "max_bytes", "length")},
    "functions.read_file": {"paths": ("path", "file_path"), "bounds": ("limit", "max_bytes", "length")},
    "mcp__filesystem__read_file": {"paths": ("path",), "bounds": ("limit", "max_bytes", "length", "head", "tail")},
    "mcp__filesystem__read_text_file": {"paths": ("path",), "bounds": ("limit", "max_bytes", "length", "head", "tail")},
    "mcp__fs__read": {"paths": ("path",), "bounds": ("limit", "max_bytes", "length")},
    "mcp__fs__read_file": {"paths": ("path",), "bounds": ("limit", "max_bytes", "length", "head", "tail")},
}


def _positive(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0


def _simple_cat(command: str) -> str | None:
    """Return the sole path read by a plain cat command, otherwise None."""
    if not command or "\n" in command or "\r" in command:
        return None
    try:
        words = shlex.split(command, posix=True)
    except ValueError:
        return None
    if not words or words[0] not in {"cat", "/bin/cat", "/usr/bin/cat"}:
        return None
    if any(word in {"|", "||", "&&", ";", ">", ">>", "<", "2>", "&"} for word in words):
        return None
    paths = []
    options_done = False
    for word in words[1:]:
        if not options_done and word == "--":
            options_done = True
        elif not options_done and word.startswith("-"):
            if word == "-":
                return None
        else:
            paths.append(word)
    return paths[0] if len(paths) == 1 else None


def _read_request(tool: str, tool_input: dict[str, Any], cwd: str) -> dict[str, Any] | None:
    spec = READ_ADAPTERS.get(tool)
    if spec:
        raw_path = next(
            (tool_input.get(key) for key in spec["paths"] if isinstance(tool_input.get(key), str)),
            None,
        )
        if not raw_path:
            return None
        bounded = any(_positive(tool_input.get(key)) for key in spec["bounds"])
        pages = tool_input.get("pages")
        if isinstance(pages, str):
            pages = bool(pages.strip())
        else:
            pages = bool(pages)
        path = _absolute(raw_path, cwd)
        size_bounded = bounded or (path.suffix.lower() == ".pdf" and pages)
        return {
            "raw_path": raw_path,
            "path": path,
            "size_bounded": size_bounded,
            "reread_unbounded": not size_bounded and not _positive(tool_input.get("offset")),
            "pages": pages,
        }
    if tool == "Bash":
        raw_path = _simple_cat(str(tool_input.get("command") or ""))
        if raw_path:
            return {
                "raw_path": raw_path,
                "path": _absolute(raw_path, cwd),
                "size_bounded": False,
                "reread_unbounded": True,
                "pages": False,
            }
    return None


def _absolute(path: str, cwd: str) -> Path:
    expanded = Path(os.path.expanduser(path))
    if not expanded.is_absolute():
        expanded = Path(cwd or os.getcwd()) / expanded
    return expanded.resolve(strict=False)


def _under(path: Path, directory: str) -> bool:
    try:
        path.relative_to(Path(os.path.expanduser(directory)).resolve(strict=False))
        return True
    except (ValueError, OSError):
        return False


def _read_exempt(config: dict[str, Any], path: Path) -> bool:
    return any(
        isinstance(directory, str) and _under(path, directory)
        for directory in config.get("exempt_paths", [])
    )


def _task_output_path(path: str) -> bool:
    return bool(TASK_OUTPUT.search(path.replace("\\", "/")))


def _bash_mentions_task_output(command: str) -> bool:
    try:
        words = shlex.split(command, posix=True)
    except ValueError:
        return False
    return any(_task_output_path(word.rstrip(";,")) for word in words)


def _agent_label(identity: str) -> str:
    return hashlib.sha256(identity.encode("utf-8", "surrogatepass")).hexdigest()[:12]


def _decision(
    config: dict[str, Any], rule: str, identity: str, tool: str, message: str, detail: str = ""
) -> bool:
    mode = config.get("mode", {}).get(rule, "off")
    if mode not in {"warn", "enforce"}:
        return False
    safe_tool = re.sub(r"[^A-Za-z0-9_.-]", "?", tool)[:100]
    record = f"{mode.upper()} rule={rule} agent={_agent_label(identity)} tool={safe_tool}"
    if detail:
        record += " " + detail[:100]
    runtime.append_log(config, record)
    if mode == "enforce":
        sys.stderr.write(f"[guard:{rule}] {message}\n")
        return True
    return False


def _session_metadata(path: Path, head_bytes: int) -> dict[str, Any] | None:
    try:
        with path.open("rb") as handle:
            remaining = max(1, head_bytes)
            while remaining > 0:
                raw = handle.readline(min(remaining, 65_536))
                if not raw:
                    break
                remaining -= len(raw)
                try:
                    value = json.loads(raw)
                except (ValueError, TypeError):
                    continue
                if value.get("type") == "session_meta" and isinstance(value.get("payload"), dict):
                    return value["payload"]
    except OSError:
        pass
    return None


def _meta_identity(meta: dict[str, Any]) -> str | None:
    value = meta.get("id") or meta.get("session_id")
    return value if isinstance(value, str) and value else None


def _child_parent(meta: dict[str, Any]) -> str | None:
    source = meta.get("source")
    if not isinstance(source, dict):
        return None
    subagent = source.get("subagent")
    if subagent == "guardian":
        return None
    if not isinstance(subagent, dict):
        return None
    if subagent.get("other") == "guardian" or subagent.get("kind") == "guardian":
        return None
    spawn = subagent.get("thread_spawn")
    if not isinstance(spawn, dict):
        return None
    parent = spawn.get("parent_thread_id") or spawn.get("parent") or meta.get("parent_thread_id")
    return parent if isinstance(parent, str) and parent else None


def _candidate_files(config: dict[str, Any], transcript_path: str) -> list[Path]:
    root = Path(os.path.expanduser(str(config.get("sessions_dir") or "~/.codex/sessions"))).resolve()
    max_files = max(1, int(config.get("attribution_max_files", 96)))
    found: dict[str, tuple[float, Path]] = {}
    if root.is_dir():
        try:
            for directory, _, names in os.walk(root):
                for name in names:
                    if not name.endswith(".jsonl"):
                        continue
                    path = Path(directory) / name
                    try:
                        found[str(path)] = (path.stat().st_mtime, path)
                    except OSError:
                        pass
        except OSError:
            pass
    if transcript_path:
        path = Path(os.path.expanduser(transcript_path)).resolve(strict=False)
        if _under(path, str(root)) and path.suffix == ".jsonl":
            try:
                found[str(path)] = (path.stat().st_mtime, path)
            except OSError:
                pass
    return [item[1] for item in sorted(found.values(), reverse=True)[:max_files]]


def _tail_has_call(path: Path, call_id: str, tail_bytes: int) -> bool:
    try:
        size = path.stat().st_size
        start = max(0, size - max(1, tail_bytes))
        with path.open("rb") as handle:
            handle.seek(start)
            chunk = handle.read(max(1, tail_bytes))
    except OSError:
        return False
    lines = chunk.splitlines()
    if start and lines:
        lines = lines[1:]
    for raw in lines:
        try:
            value = json.loads(raw)
        except (ValueError, TypeError):
            continue
        if value.get("type") != "response_item":
            continue
        payload = value.get("payload")
        if (
            isinstance(payload, dict)
            and payload.get("type") in {"function_call", "custom_tool_call"}
            and payload.get("call_id") == call_id
        ):
            return True
    return False


def attribute_call(data: dict[str, Any], config: dict[str, Any]) -> dict[str, Any] | None:
    """Resolve an exact call to main/child rollout, or return None on uncertainty."""
    if not (config.get("attribution_verified") or config.get("attribution_probe")):
        return None
    session_id = data.get("session_id")
    call_id = data.get("tool_use_id")
    if not isinstance(session_id, str) or not session_id or not isinstance(call_id, str) or not call_id:
        return None
    attempts = max(1, int(config.get("attribution_retry_count", 6)))
    delay = max(0.0, float(config.get("attribution_retry_delay_sec", 0.05)))
    head_bytes = int(config.get("attribution_head_bytes", 65_536))
    tail_bytes = int(config.get("attribution_tail_bytes", 262_144))
    for attempt in range(attempts):
        eligible = []
        for path in _candidate_files(config, str(data.get("transcript_path") or "")):
            meta = _session_metadata(path, head_bytes)
            if not meta:
                continue
            identity = _meta_identity(meta)
            if identity == session_id:
                eligible.append(("main", identity, path))
            elif identity and _child_parent(meta) == session_id:
                eligible.append(("subagent", identity, path))
        matches = [item for item in eligible if _tail_has_call(item[2], call_id, tail_bytes)]
        unique = {(kind, identity, str(path)) for kind, identity, path in matches}
        if len(unique) == 1:
            kind, identity, path_string = unique.pop()
            return {"kind": kind, "identity": identity, "path": Path(path_string)}
        if len(unique) > 1:
            return None
        if attempt + 1 < attempts and delay:
            time.sleep(delay)
    return None


def _is_compaction(value: dict[str, Any]) -> bool:
    record_type = value.get("type")
    if record_type == "compacted":
        return True
    payload = value.get("payload")
    if not isinstance(payload, dict):
        return False
    return (record_type == "event_msg" and payload.get("type") == "context_compacted") or (
        record_type == "response_item" and payload.get("type") == "compaction"
    )


def _usage_total(value: Any) -> int | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return int(value) if value >= 0 else None
    if not isinstance(value, dict):
        return None
    total = value.get("total_tokens")
    if isinstance(total, (int, float)) and not isinstance(total, bool) and total >= 0:
        return int(total)
    # Cached input is included in input_tokens; reasoning is included in output_tokens.
    keys = ("input_tokens", "output_tokens")
    numbers = [value.get(key) for key in keys]
    if not any(isinstance(number, (int, float)) and not isinstance(number, bool) for number in numbers):
        return None
    return int(sum(number for number in numbers if isinstance(number, (int, float)) and not isinstance(number, bool)))


def _usage_fingerprint(value: Any) -> str:
    packed = json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(packed.encode("utf-8", "surrogatepass")).hexdigest()


def _large_record_kind(prefix: bytes) -> str:
    """Classify only the small top-level header of an oversized JSONL record."""
    top = re.search(rb'"type"\s*:\s*"([^"]+)"', prefix)
    if not top:
        return "unknown"
    top_type = top.group(1)
    payload_at = prefix.find(b'"payload"', top.end())
    payload_type = None
    if payload_at >= 0:
        match = re.search(rb'"type"\s*:\s*"([^"]+)"', prefix[payload_at:])
        if match:
            payload_type = match.group(1)
    if top_type == b"compacted":
        return "compaction"
    if top_type == b"event_msg" and payload_type == b"context_compacted":
        return "compaction"
    if top_type == b"response_item" and payload_type == b"compaction":
        return "compaction"
    if top_type == b"event_msg" and payload_type == b"token_count":
        return "unknown"
    return "nonusage" if payload_type is not None or top_type != b"event_msg" else "unknown"


def _discard_through_newline(handle) -> bool:
    """Discard a known oversized record in bounded chunks; false means append is partial."""
    while True:
        chunk = handle.readline(65_536)
        if not chunk:
            return False
        if chunk.endswith(b"\n"):
            return True


def count_api_responses(config: dict[str, Any], identity: str, transcript: Path) -> int | None:
    """Incrementally count distinct cumulative token events, including reset epochs."""
    target = runtime.state_path(config, "usage", identity)

    def update(state: dict[str, Any]) -> int | None:
        try:
            stat = transcript.stat()
            signature = f"{stat.st_dev}:{stat.st_ino}"
        except OSError:
            return None
        if state.get("signature") != signature or int(state.get("offset", 0)) > stat.st_size:
            state.clear()
            state.update({"signature": signature, "offset": 0, "calls": 0, "epoch": 0, "last_total": None})
        offset = max(0, int(state.get("offset", 0)))
        calls = max(0, int(state.get("calls", 0)))
        last_total = state.get("last_total")
        last_total_fp = state.get("last_total_fp")
        last_usage_fp = state.get("last_usage_fp")
        epoch = max(0, int(state.get("epoch", 0)))
        pending_compaction = bool(state.get("pending_compaction", False))
        skipping_large = bool(state.get("skipping_large", False))
        uncertain = bool(state.get("uncertain", False))
        max_record = max(1024, int(config.get("usage_record_max_bytes", 262_144)))
        new_offset = offset
        try:
            with transcript.open("rb") as handle:
                handle.seek(offset)
                while True:
                    if skipping_large:
                        complete = _discard_through_newline(handle)
                        new_offset = handle.tell()
                        if not complete:
                            break
                        skipping_large = False
                        continue
                    line_start = handle.tell()
                    raw = handle.readline(max_record + 1)
                    if not raw:
                        break
                    if len(raw) > max_record and not raw.endswith(b"\n"):
                        kind = _large_record_kind(raw)
                        if kind == "compaction":
                            pending_compaction = True
                        elif kind == "unknown":
                            uncertain = True
                        complete = _discard_through_newline(handle)
                        new_offset = handle.tell()
                        skipping_large = not complete
                        if not complete:
                            break
                        continue
                    if not raw.endswith(b"\n"):
                        try:
                            value = json.loads(raw)
                        except (ValueError, TypeError):
                            new_offset = line_start
                            break
                    else:
                        try:
                            value = json.loads(raw)
                        except (ValueError, TypeError):
                            new_offset = handle.tell()
                            continue
                    new_offset = handle.tell()
                    if not isinstance(value, dict):
                        continue
                    if _is_compaction(value):
                        pending_compaction = True
                        continue
                    if value.get("type") != "event_msg":
                        continue
                    payload = value.get("payload")
                    if not isinstance(payload, dict) or payload.get("type") != "token_count":
                        continue
                    info = payload.get("info")
                    if (
                        not isinstance(info, dict)
                        or "last_token_usage" not in info
                        or info.get("last_token_usage") is None
                    ):
                        continue
                    total_usage = info.get("total_token_usage")
                    total = _usage_total(total_usage)
                    if total is None:
                        continue
                    total_fp = _usage_fingerprint(total_usage)
                    usage_fp = _usage_fingerprint(info.get("last_token_usage"))
                    if last_total is None:
                        calls += 1
                    elif total > last_total:
                        calls += 1
                    elif total < last_total:
                        epoch += 1
                        calls += 1
                    elif total_fp != last_total_fp or usage_fp != last_usage_fp:
                        calls += 1
                    last_total = total
                    last_total_fp = total_fp
                    last_usage_fp = usage_fp
                    pending_compaction = False
        except OSError:
            return None
        state.update(
            {
                "signature": signature,
                "offset": new_offset,
                "calls": calls,
                "epoch": epoch,
                "last_total": last_total,
                "last_total_fp": last_total_fp,
                "last_usage_fp": last_usage_fp,
                "pending_compaction": pending_compaction,
                "skipping_large": skipping_large,
                "uncertain": uncertain,
            }
        )
        return None if uncertain else calls

    result = runtime.update_json(target, update)
    return int(result) if result is not None else None


def _fingerprint(tool: str, tool_input: dict[str, Any]) -> str:
    packed = json.dumps({"tool": tool, "input": tool_input}, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(packed.encode("utf-8", "surrogatepass")).hexdigest()


def _reread(
    config: dict[str, Any], identity: str, tool: str, tool_input: dict[str, Any], request: dict[str, Any]
) -> bool:
    path = request["path"]
    try:
        stat = path.stat()
    except OSError:
        return False
    now = time.time()
    window = max(0.0, float(config.get("reread_window_min", 60))) * 60
    grace = max(0.0, float(config.get("reread_grace_sec", 120)))
    path_key = hashlib.sha256(os.fspath(path).encode("utf-8", "surrogatepass")).hexdigest()
    input_fp = _fingerprint(tool, tool_input)
    target = runtime.state_path(config, "reread", identity)

    def update(state: dict[str, Any]) -> bool:
        records = state.setdefault("records", {})
        if not isinstance(records, dict):
            records = {}
            state["records"] = records
        signature = f"{stat.st_dev}:{stat.st_ino}:{stat.st_size}:{stat.st_mtime_ns}"
        record = records.get(path_key)
        block = False
        if isinstance(record, dict) and record.get("signature") == signature and now - float(record.get("read_at", 0)) < window:
            denied_at = record.get("denied_at")
            if denied_at and now - float(denied_at) < grace and record.get("denied_input") == input_fp:
                record["denied_at"] = None
                record["denied_input"] = None
                record["read_at"] = now
            else:
                record["denied_at"] = now
                record["denied_input"] = input_fp
                block = True
        else:
            record = {"signature": signature, "read_at": now, "denied_at": None, "denied_input": None}
        records[path_key] = record
        if len(records) > 400:
            keep = sorted(records.items(), key=lambda item: float(item[1].get("read_at", 0)))[-300:]
            state["records"] = dict(keep)
        return block

    block = bool(runtime.update_json(target, update))
    if block:
        return _decision(
            config,
            "reread",
            identity,
            tool,
            "This unchanged file was already read unbounded in this agent within 60 minutes. If context was compacted, repeat this exact tool input within 120 seconds; otherwise use a bounded range.",
        )
    return False


def handle(data: dict[str, Any], config: dict[str, Any] | None = None) -> int:
    config = config or runtime.load_config()
    tool = data.get("tool_name")
    tool_input = data.get("tool_input")
    if not isinstance(tool, str) or not isinstance(tool_input, dict):
        runtime.append_log(config, "SKIP reason=unknown-schema")
        return 0
    fallback_identity = str(data.get("session_id") or "unknown")
    cwd = str(data.get("cwd") or os.getcwd())
    request = _read_request(tool, tool_input, cwd)

    if request and _task_output_path(request["raw_path"]):
        if _decision(
            config,
            "taskoutput",
            fallback_identity,
            tool,
            "Do not poll a background task's .output transcript. Wait for its notification or use the supported task monitor.",
        ):
            return 2
    if tool == "Bash" and _bash_mentions_task_output(str(tool_input.get("command") or "")):
        if _decision(
            config,
            "taskoutput",
            fallback_identity,
            tool,
            "Do not poll a background task's .output transcript. Wait for its notification or use the supported task monitor.",
        ):
            return 2

    if tool in SPAWN_TOOLS and tool_input.get("subagent_type") != "fork" and not tool_input.get("model"):
        if _decision(
            config,
            "agentmodel",
            fallback_identity,
            tool,
            "Set model explicitly: Astra for planning or complex reasoning, Sol for coding and tests, and Terra for summaries or simple analysis.",
        ):
            return 2

    if request:
        exempt = _read_exempt(config, request["path"])
        if request["path"].suffix.lower() == ".pdf" and not request["pages"] and not exempt:
            if _decision(
                config,
                "pdf",
                fallback_identity,
                tool,
                "Specify PDF pages explicitly and keep each read bounded.",
            ):
                return 2
        try:
            size = request["path"].stat().st_size
        except OSError:
            size = 0
        if (
            size > int(config.get("read_max_bytes", 150_000))
            and not request["size_bounded"]
            and request["path"].suffix.lower() not in IMAGE_EXTENSIONS
            and not exempt
        ):
            if _decision(
                config,
                "readsize",
                fallback_identity,
                tool,
                f"This file is {size} bytes. Use a positive limit or a bounded head/sed range; offset alone is not a bound.",
                f"bytes={size}",
            ):
                return 2

    attribution = None
    attribution_relevant = (
        config.get("mode", {}).get("budget") != "off" or config.get("mode", {}).get("reread") != "off"
    )
    if attribution_relevant and (config.get("attribution_verified") or config.get("attribution_probe")):
        attribution = attribute_call(data, config)
        if config.get("attribution_probe"):
            if attribution:
                runtime.append_log(
                    config,
                    f"PROBE attribution={attribution['kind']} agent={_agent_label(attribution['identity'])} "
                    f"call={_agent_label(str(data.get('tool_use_id') or 'unknown'))} "
                    f"parent={_agent_label(fallback_identity)}",
                )
            else:
                runtime.append_log(config, "SKIP reason=unknown-attribution probe=true "
                                   f"call={_agent_label(str(data.get('tool_use_id') or 'unknown'))}")
    elif attribution_relevant:
        runtime.append_log(config, "SKIP reason=attribution-gate")

    if not config.get("attribution_verified"):
        attribution = None
    elif attribution_relevant and attribution is None:
        runtime.append_log(config, "SKIP reason=unknown-attribution")

    if attribution and attribution["kind"] == "subagent" and tool not in set(config.get("budget_allowed_after", [])):
        calls = count_api_responses(config, attribution["identity"], attribution["path"])
        if calls is not None and calls >= int(config.get("budget_calls", 150)):
            if _decision(
                config,
                "budget",
                attribution["identity"],
                tool,
                f"This subagent has reached {calls} API responses. Stop exploring; only write, edit, or report the result now.",
                f"calls={calls}",
            ):
                return 2

    if request and request["reread_unbounded"] and attribution:
        if _reread(config, attribution["identity"], tool, tool_input, request):
            return 2
    return 0


def main() -> int:
    try:
        data = json.load(sys.stdin)
    except (ValueError, TypeError):
        return 0
    if not isinstance(data, dict):
        return 0
    return handle(data)


if __name__ == "__main__":
    raise SystemExit(main())
