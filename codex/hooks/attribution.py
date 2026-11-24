#!/usr/bin/env python3
"""PreToolUse guard entrypoint with active-turn rollout attribution."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import time
from typing import Any

import guard


def _eligible_calls(
    data: dict[str, Any], config: dict[str, Any]
) -> list[tuple[str, str, Path]]:
    session_id = data.get("session_id")
    if not isinstance(session_id, str) or not session_id:
        return []
    eligible = []
    for path in guard._candidate_files(config, str(data.get("transcript_path") or "")):
        meta = guard._session_metadata(
            path, int(config.get("attribution_head_bytes", 65_536))
        )
        if not meta:
            continue
        identity = guard._meta_identity(meta)
        if identity == session_id:
            eligible.append(("main", identity, path))
        elif identity and guard._child_parent(meta) == session_id:
            eligible.append(("subagent", identity, path))
    return eligible


def _fingerprint(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8", "surrogatepass")).hexdigest()


def _tail_has_call(path: Path, call_id: str, tail_bytes: int) -> bool:
    """Safely inspect the same bounded call tail as the core resolver."""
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
        if not isinstance(value, dict) or value.get("type") != "response_item":
            continue
        payload = value.get("payload")
        if (
            isinstance(payload, dict)
            and payload.get("type") in {"function_call", "custom_tool_call"}
            and payload.get("call_id") == call_id
        ):
            return True
    return False


def _active_turn(
    config: dict[str, Any], identity: str, path: Path, tail_bytes: int
) -> str | None:
    """Return a hashed active turn using a bounded, metadata-only rollout cursor."""
    path_key = _fingerprint(os.fspath(path))
    target = guard.runtime.state_path(config, "attribution-turn", identity + ":" + path_key)
    limit = max(1, tail_bytes)

    def update(state: dict[str, Any]) -> tuple[dict[str, Any], str | None]:
        try:
            stat = path.stat()
        except OSError:
            return state, None
        same_file = (
            state.get("device") == stat.st_dev
            and state.get("inode") == stat.st_ino
            and 0 <= int(state.get("offset", -1)) <= stat.st_size
        )
        if same_file:
            offset = int(state["offset"])
            active = state.get("active_turn")
            active = active if isinstance(active, str) else None
            uncertain = bool(state.get("uncertain", False))
        else:
            state.clear()
            offset = 0
            active = None
            uncertain = False
        unread = stat.st_size - offset
        overflow = unread > limit
        start = max(0, stat.st_size - limit) if overflow else offset
        if overflow:
            active = None
            uncertain = True
        try:
            with path.open("rb") as handle:
                handle.seek(start)
                chunk = handle.read(min(limit, stat.st_size - start))
        except OSError:
            return state, None
        base = start
        if overflow and start:
            newline = chunk.find(b"\n")
            if newline < 0:
                state.update(
                    {"device": stat.st_dev, "inode": stat.st_ino, "offset": stat.st_size,
                     "active_turn": None, "uncertain": True}
                )
                return state, None
            base += newline + 1
            chunk = chunk[newline + 1 :]
        final_newline = chunk.rfind(b"\n")
        incomplete = bool(chunk) and final_newline != len(chunk) - 1
        complete = chunk[: final_newline + 1] if final_newline >= 0 else b""
        new_offset = base + len(complete)
        for raw in complete.splitlines():
            try:
                value = json.loads(raw)
            except (ValueError, TypeError):
                uncertain = True
                continue
            if not isinstance(value, dict):
                continue
            payload = value.get("payload")
            if value.get("type") == "turn_context":
                turn_id = payload.get("turn_id") if isinstance(payload, dict) else None
                active = _fingerprint(turn_id) if isinstance(turn_id, str) and turn_id else None
                uncertain = active is None
            elif value.get("type") == "task_complete" or (
                isinstance(payload, dict) and payload.get("type") == "task_complete"
            ):
                active = None
                uncertain = False
        state.update(
            {"device": stat.st_dev, "inode": stat.st_ino, "offset": new_offset,
             "active_turn": active, "uncertain": uncertain}
        )
        return state, None if incomplete or uncertain else active

    result = guard.runtime.update_json(target, update)
    return result if isinstance(result, str) else None


def _result(item: tuple[str, str, Path], method: str) -> dict[str, Any]:
    kind, identity, path = item
    return {"kind": kind, "identity": identity, "path": path, "method": method}


def _probe(data: dict[str, Any], config: dict[str, Any], result: dict[str, Any] | None) -> None:
    if not config.get("attribution_probe"):
        return
    label = guard._agent_label
    guard.runtime.append_log(
        config,
        "PROBE_RESOLVE "
        f"resolution={'resolved' if result else 'unknown'} "
        f"kind={result['kind'] if result else 'unknown'} "
        f"method={result['method'] if result else 'none'} "
        f"agent={label(result['identity'] if result else 'unknown')} "
        f"turn={label(str(data.get('turn_id') or 'unknown'))} "
        f"call={label(str(data.get('tool_use_id') or 'unknown'))} "
        f"session={label(str(data.get('session_id') or 'unknown'))}",
    )


def attribute_call(data: dict[str, Any], config: dict[str, Any]) -> dict[str, Any] | None:
    """Resolve a call by persisted call ID, then by a unique active turn ID."""
    if not (config.get("attribution_verified") or config.get("attribution_probe")):
        return None
    session_id = data.get("session_id")
    call_id = data.get("tool_use_id")
    if not isinstance(session_id, str) or not session_id or not isinstance(call_id, str) or not call_id:
        _probe(data, config, None)
        return None
    turn_id = data.get("turn_id")
    usable_turn = turn_id if isinstance(turn_id, str) and turn_id else None
    attempts = max(1, int(config.get("attribution_retry_count", 6)))
    delay = max(0.0, float(config.get("attribution_retry_delay_sec", 0.05)))
    tail_bytes = int(config.get("attribution_tail_bytes", 262_144))
    for attempt in range(attempts):
        eligible = _eligible_calls(data, config)
        exact = {
            item for item in eligible if _tail_has_call(item[2], call_id, tail_bytes)
        }
        turn_fingerprint = _fingerprint(usable_turn) if usable_turn else None
        turns = {
            item for item in eligible
            if turn_fingerprint
            and _active_turn(config, item[1], item[2], tail_bytes) == turn_fingerprint
        }
        if len(exact) > 1 or len(turns) > 1:
            _probe(data, config, None)
            return None
        exact_item = next(iter(exact), None)
        turn_item = next(iter(turns), None)
        if exact_item and turn_item and exact_item != turn_item:
            _probe(data, config, None)
            return None
        if exact_item:
            result = _result(exact_item, "call_id")
            _probe(data, config, result)
            return result
        if turn_item:
            result = _result(turn_item, "turn_id")
            _probe(data, config, result)
            return result
        if attempt + 1 < attempts and delay:
            time.sleep(delay)
    _probe(data, config, None)
    return None


def handle(data: dict[str, Any], config: dict[str, Any] | None = None) -> int:
    original = guard.attribute_call
    guard.attribute_call = attribute_call
    try:
        return guard.handle(data, config)
    finally:
        guard.attribute_call = original


def main() -> int:
    original = guard.attribute_call
    guard.attribute_call = attribute_call
    try:
        return guard.main()
    finally:
        guard.attribute_call = original


if __name__ == "__main__":
    raise SystemExit(main())
