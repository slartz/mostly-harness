#!/usr/bin/env python3
"""Inject a context-size nudge for Codex ``UserPromptSubmit`` hooks.

The rollout is JSONL.  Only ``event_msg/token_count`` records are usage
evidence, and their ``last_token_usage.input_tokens`` value already includes
cached input.  Compaction records invalidate the preceding usage until a
different usage record appears.
"""

import hashlib
import json
import os
import sys
from pathlib import Path

from runtime import append_log, load_config, prune_state, state_path, update_json


BAND_TOKENS = 100_000
DEFAULT_SOFT = 300_000
DEFAULT_HARD = 500_000
INITIAL_TAIL_BYTES = 16 * 1024 * 1024
MAX_LINE_BYTES = 4 * 1024 * 1024
READ_CHUNK_BYTES = 64 * 1024
ENVELOPE_PREFIX_BYTES = 64 * 1024


def _discard_through_newline(stream):
    """Discard one possibly huge line without holding it in memory."""
    while True:
        chunk = stream.read(READ_CHUNK_BYTES)
        if not chunk:
            return
        newline = chunk.find(b"\n")
        if newline >= 0:
            stream.seek(newline + 1 - len(chunk), os.SEEK_CUR)
            return


def _parse_json_string(data, offset):
    if offset >= len(data) or data[offset] != ord('"'):
        return None, offset
    escaped = False
    for index in range(offset + 1, len(data)):
        byte = data[index]
        if escaped:
            escaped = False
        elif byte == ord("\\"):
            escaped = True
        elif byte == ord('"'):
            try:
                return json.loads(data[offset:index + 1]), index + 1
            except (UnicodeDecodeError, ValueError):
                return None, offset
    return None, offset


def _skip_json_value(data, offset):
    while offset < len(data) and data[offset] in b" \t\r\n":
        offset += 1
    if offset >= len(data):
        return None
    if data[offset] == ord('"'):
        unused, end = _parse_json_string(data, offset)
        return end if end != offset else None
    if data[offset] in (ord("{"), ord("[")):
        opening = data[offset]
        closing = ord("}") if opening == ord("{") else ord("]")
        depth = 1
        offset += 1
        while offset < len(data):
            if data[offset] == ord('"'):
                unused, end = _parse_json_string(data, offset)
                if end == offset:
                    return None
                offset = end
                continue
            if data[offset] == opening:
                depth += 1
            elif data[offset] == closing:
                depth -= 1
                if depth == 0:
                    return offset + 1
            offset += 1
        return None
    while offset < len(data) and data[offset] not in b",}":
        offset += 1
    return offset


def _top_level_type(prefix):
    """Extract a leading envelope's top-level type from bounded bytes."""
    offset = 0
    while offset < len(prefix) and prefix[offset] in b" \t\r\n":
        offset += 1
    if offset >= len(prefix) or prefix[offset] != ord("{"):
        return None
    offset += 1
    while offset < len(prefix):
        while offset < len(prefix) and prefix[offset] in b" \t\r\n,":
            offset += 1
        key, end = _parse_json_string(prefix, offset)
        if end == offset:
            return None
        offset = end
        while offset < len(prefix) and prefix[offset] in b" \t\r\n":
            offset += 1
        if offset >= len(prefix) or prefix[offset] != ord(":"):
            return None
        offset += 1
        while offset < len(prefix) and prefix[offset] in b" \t\r\n":
            offset += 1
        if key == "type":
            value, unused = _parse_json_string(prefix, offset)
            return value
        offset = _skip_json_value(prefix, offset)
        if offset is None:
            return None
    return None


def _read_events(path, offset):
    """Return complete JSON events and the next safe incremental offset."""
    events = []
    with path.open("rb") as stream:
        stream.seek(offset)
        while True:
            line_start = stream.tell()
            raw = stream.readline(MAX_LINE_BYTES + 1)
            if not raw:
                return events, stream.tell()
            if len(raw) > MAX_LINE_BYTES:
                if _top_level_type(raw[:ENVELOPE_PREFIX_BYTES]) == "compacted":
                    events.append({"type": "compacted"})
                if not raw.endswith(b"\n"):
                    _discard_through_newline(stream)
                # Oversized rollout records are not bounded metadata.
                continue
            complete = raw.endswith(b"\n")
            try:
                event = json.loads(raw)
            except (UnicodeDecodeError, ValueError):
                if complete:
                    continue
                # A writer may still be appending this record. Revisit it.
                return events, line_start
            if isinstance(event, dict):
                events.append(event)
            if not complete:
                return events, stream.tell()


def _is_compaction(event):
    top_type = event.get("type")
    if top_type == "compacted":
        return True
    payload = event.get("payload")
    if not isinstance(payload, dict):
        return False
    payload_type = payload.get("type")
    return ((top_type == "event_msg" and payload_type == "context_compacted") or
            (top_type == "response_item" and payload_type == "compaction"))


def _usage(event):
    if event.get("type") != "event_msg":
        return None
    payload = event.get("payload")
    if not isinstance(payload, dict) or payload.get("type") != "token_count":
        return None
    info = payload.get("info")
    if not isinstance(info, dict):
        return None
    usage = info.get("last_token_usage")
    if not isinstance(usage, dict):
        return None
    tokens = usage.get("input_tokens")
    if isinstance(tokens, bool) or not isinstance(tokens, int) or tokens < 0:
        return None
    total = info.get("total_token_usage")
    fingerprint_source = {
        "last_token_usage": usage,
        "total_token_usage": total if isinstance(total, dict) else None,
    }
    encoded = json.dumps(fingerprint_source, sort_keys=True, separators=(",", ":"),
                         ensure_ascii=True).encode("utf-8")
    window = info.get("model_context_window")
    if isinstance(window, bool) or not isinstance(window, int) or window <= 0:
        window = None
    return tokens, hashlib.sha256(encoded).hexdigest(), window


def _initial_offset(size):
    return max(0, size - INITIAL_TAIL_BYTES)


def _effective_limits(state, soft, hard):
    window = state.get("model_context_window")
    if isinstance(window, int) and not isinstance(window, bool) and window > 0:
        return min(soft, max(1, window * 70 // 100)), min(hard, max(1, window * 90 // 100))
    return soft, hard


def _scan(state, transcript, stat_result, soft, hard):
    same_file = (state.get("device") == stat_result.st_dev and
                 state.get("inode") == stat_result.st_ino)
    old_offset = state.get("offset")
    incremental = (same_file and isinstance(old_offset, int) and
                   not isinstance(old_offset, bool) and
                   0 <= old_offset <= stat_result.st_size)
    offset = old_offset if incremental else _initial_offset(stat_result.st_size)

    if not incremental:
        # A new/truncated rollout is a new context history. Preserve no band.
        state = {"version": 1, "band": 0, "context": None,
                 "usage_fingerprint": "", "awaiting_fresh_usage": False}

    with transcript.open("rb") as stream:
        stream.seek(offset)
        if offset and not incremental:
            _discard_through_newline(stream)
        aligned_offset = stream.tell()
    events, next_offset = _read_events(transcript, aligned_offset)

    for event in events:
        # A compacted record may carry a stale latest_token_usage_record.
        # Classify the envelope before considering any nested usage metadata.
        if _is_compaction(event):
            state["context"] = None
            state["band"] = 0
            state["awaiting_fresh_usage"] = True
            continue
        usage = _usage(event)
        if usage is None:
            continue
        tokens, fingerprint, window = usage
        if state.get("awaiting_fresh_usage"):
            if not state.get("usage_fingerprint"):
                # The bounded initial tail saw a compaction but not the usage
                # before it. Remember one candidate; do not guess that it is
                # fresh until a different record arrives.
                state["usage_fingerprint"] = fingerprint
                continue
            if fingerprint == state.get("usage_fingerprint"):
                continue
            state["awaiting_fresh_usage"] = False
        state["context"] = tokens
        state["usage_fingerprint"] = fingerprint
        if window is not None:
            state["model_context_window"] = window
        effective_soft, _ = _effective_limits(state, soft, hard)
        if tokens < effective_soft or effective_soft != state.get("soft_ceiling"):
            state["soft_ceiling"] = effective_soft
            state["band"] = 0

    state.update(version=1, device=stat_result.st_dev,
                 inode=stat_result.st_ino, offset=next_offset)
    return state


def _decision(state, soft, hard):
    context = state.get("context")
    if isinstance(context, bool) or not isinstance(context, int):
        return ""
    if context < soft:
        state["band"] = 0
        return ""
    thousands = context // 1000
    if context >= hard:
        previous = state.get("band")
        if not isinstance(previous, int) or isinstance(previous, bool):
            previous = 0
        state["band"] = max(previous, (context - soft) // BAND_TOKENS + 1)
        return (f"[context-guard] This thread's context is ~{thousands}k tokens, "
                f"above the {hard / 1000:g}k hard ceiling. Every call re-reads all "
                "of it. Tell the user the number first. Finish the current request, "
                "then STOP: do not start further work in this thread; recommend "
                "$savepoint followed by /compact in the Codex CLI (or a fresh task). "
                "Continue past "
                "that only if the user explicitly says to keep working at this size.")
    band = (context - soft) // BAND_TOKENS + 1
    previous = state.get("band")
    if not isinstance(previous, int) or isinstance(previous, bool):
        previous = 0
    if band <= previous:
        return ""
    state["band"] = band
    return (f"[context-guard] This thread's context is ~{thousands}k tokens, "
            f"above the {soft / 1000:g}k soft ceiling. Tell the user the number and "
            "recommend $savepoint followed by /compact in the Codex CLI at the "
            "next natural break (or a fresh task). "
            "Then continue with their request as normal.")


def main():
    try:
        hook_input = json.load(sys.stdin)
        raw_path = hook_input.get("transcript_path")
        if not isinstance(raw_path, str) or not raw_path:
            return 0
        config = load_config()
        sessions_root = Path(os.path.expanduser(
            os.fspath(config.get("sessions_dir", "~/.codex/sessions"))
        )).resolve(strict=True)
        transcript = Path(raw_path).expanduser().resolve(strict=True)
        try:
            transcript.relative_to(sessions_root)
        except ValueError:
            return 0
        if not sessions_root.is_dir() or not transcript.is_file() or transcript.suffix != ".jsonl":
            return 0
        stat_result = transcript.stat()

        soft = int(config.get("context_soft", DEFAULT_SOFT))
        hard = int(config.get("context_hard", DEFAULT_HARD))
        if soft < 0 or hard < soft:
            return 0

        # The path identifies the actual rollout. Codex may pass a parent's
        # session_id to an agent hook, so session_id is deliberately not a key.
        guard_state = state_path(config, "context", str(transcript))

        def update(current):
            scanned = _scan(current, transcript, stat_result, soft, hard)
            effective_soft, effective_hard = _effective_limits(scanned, soft, hard)
            message = _decision(scanned, effective_soft, effective_hard)
            metadata = {
                "message": message,
                "level": "hard" if message and scanned["context"] >= effective_hard else "soft",
                "context": scanned.get("context"),
                "band": scanned.get("band"),
                "model_context_window": scanned.get("model_context_window"),
            }
            return scanned, metadata

        result = update_json(guard_state, update)
        prune_state(config)
        message = result.get("message") if isinstance(result, dict) else ""
        if message:
            append_log(
                config,
                "NUDGE context-{} ctx={} band={} model_context_window={}".format(
                    result["level"], result.get("context"), result.get("band"),
                    result.get("model_context_window"),
                ),
            )
            print(message)
    except Exception:
        # A prompt hook must never prevent prompt submission.
        return 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
