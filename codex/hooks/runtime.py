#!/usr/bin/env python3
"""Shared stdlib-only runtime helpers for the Codex waste guards."""

from __future__ import annotations

import copy
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import tempfile
import time
from typing import Any, Callable


HERE = Path(__file__).resolve().parent
DEFAULT_CONFIG = HERE / "guard.json"
DEFAULT_STATE = HERE.parent / "cache" / "waste-guards" / "runtime-v2"

STATE_NAME = re.compile(r"(?:attribution-turn|context|reread|usage)-[a-f0-9]{24}\.json")
STATE_LOCKS = 64
STATE_RETENTION_SEC = 30 * 86400
STATE_PRUNE_INTERVAL_SEC = 6 * 3600
LOG_MAX_BYTES = 1024 * 1024


def _state_lock(target: Path) -> Path:
    stripe = hashlib.sha256(os.fsencode(target.name)).digest()[0] % STATE_LOCKS
    return target.parent / f".state-{stripe:02x}.lock"


def prune_state(config: dict[str, Any]) -> None:
    """Retire inactive metadata, leaving lock files stable across invocations."""
    try:
        root = state_root(config)
        if not root.is_dir():
            return
        now = time.time()
        retention = max(
            STATE_RETENTION_SEC,
            float(config.get("reread_window_min", 60)) * 60 + float(config.get("reread_grace_sec", 120)),
        )
        with (root / ".prune.lock").open("a+b") as maintenance:
            try:
                fcntl.flock(maintenance.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return
            previous = os.fstat(maintenance.fileno())
            if previous.st_size and now - previous.st_mtime < STATE_PRUNE_INTERVAL_SEC:
                return
            cutoff = now - retention
            with os.scandir(root) as entries:
                for entry in entries:
                    if not STATE_NAME.fullmatch(entry.name):
                        continue
                    try:
                        if not entry.is_file(follow_symlinks=False) or entry.stat(
                            follow_symlinks=False
                        ).st_mtime >= cutoff:
                            continue
                        path = Path(entry.path)
                        with _state_lock(path).open("a+b") as lock:
                            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                            if path.lstat().st_mtime < cutoff:
                                path.unlink()
                    except OSError:
                        continue
            maintenance.seek(0)
            maintenance.truncate()
            maintenance.write(b"1")
            maintenance.flush()
    except (OSError, ValueError, TypeError, OverflowError, RuntimeError):
        pass


DEFAULTS: dict[str, Any] = {
    "mode": {
        "taskoutput": "warn",
        "agentmodel": "warn",
        "readsize": "warn",
        "pdf": "warn",
        "budget": "off",
        "reread": "off",
    },
    "read_max_bytes": 150_000,
    "budget_calls": 150,
    "budget_allowed_after": [
        "Write",
        "Edit",
        "apply_patch",
        "write_file",
        "mcp__filesystem__write_file",
        "SendMessage",
        "send_message",
        "collaboration.send_message",
    ],
    "reread_window_min": 60,
    "reread_grace_sec": 120,
    "context_soft": 300_000,
    "context_hard": 500_000,
    "exempt_paths": [],
    "state_dir": str(DEFAULT_STATE),
    "sessions_dir": "~/.codex/sessions",
    "attribution_verified": False,
    "attribution_probe": False,
    "attribution_tail_bytes": 262_144,
    "attribution_head_bytes": 65_536,
    "attribution_max_files": 96,
    "attribution_retry_count": 2,
    "attribution_retry_delay_sec": 0.05,
    "usage_record_max_bytes": 262_144,
    "debug": False,
}


def load_config(path: str | os.PathLike[str] | None = None) -> dict[str, Any]:
    """Load guard settings, retaining safe defaults on missing or invalid input."""
    config = copy.deepcopy(DEFAULTS)
    selected = path or os.environ.get("CODEX_WASTE_GUARD_CONFIG") or DEFAULT_CONFIG
    try:
        with open(selected, encoding="utf-8") as handle:
            supplied = json.load(handle)
        if not isinstance(supplied, dict):
            return config
        for key, value in supplied.items():
            if key == "mode":
                if isinstance(value, dict):
                    config["mode"].update({rule: mode for rule, mode in value.items()
                                           if rule in config["mode"] and mode in ("off", "warn", "enforce")})
            else:
                config[key] = value
    except (OSError, ValueError, TypeError):
        pass
    return config


def state_root(config: dict[str, Any]) -> Path:
    raw = config.get("state_dir") or DEFAULT_STATE
    return Path(os.path.expanduser(os.fspath(raw))).resolve()


def state_path(config: dict[str, Any], namespace: str, identity: str) -> Path:
    """Return a non-identifying state filename for one namespace and identity."""
    safe_namespace = "".join(c for c in namespace if c.isalnum() or c in "-_") or "state"
    digest = hashlib.sha256(str(identity).encode("utf-8", "surrogatepass")).hexdigest()[:24]
    return state_root(config) / f"{safe_namespace}-{digest}.json"


def _load_object(path: Path) -> dict[str, Any]:
    try:
        with path.open(encoding="utf-8") as handle:
            value = json.load(handle)
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError, TypeError):
        return {}


def read_json(path: str | os.PathLike[str]) -> dict[str, Any]:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    lock_path = _state_lock(target)
    with lock_path.open("a+", encoding="utf-8") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_SH)
        try:
            return _load_object(target)
        finally:
            fcntl.flock(lock.fileno(), fcntl.LOCK_UN)


def update_json(
    path: str | os.PathLike[str],
    updater: Callable[[dict[str, Any]], Any],
) -> Any:
    """Atomically persist state; updater may mutate it or return (new_state, result)."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    lock_path = _state_lock(target)
    with lock_path.open("a+", encoding="utf-8") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        temp_name = None
        try:
            state = _load_object(target)
            updated = updater(state)
            if (
                isinstance(updated, tuple)
                and len(updated) == 2
                and isinstance(updated[0], dict)
            ):
                state, result = updated
            else:
                result = updated
            fd, temp_name = tempfile.mkstemp(prefix=f".{target.name}.", dir=target.parent)
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(state, handle, sort_keys=True, separators=(",", ":"))
                handle.write("\n")
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temp_name, target)
            temp_name = None
            return result
        finally:
            if temp_name:
                try:
                    os.unlink(temp_name)
                except OSError:
                    pass
            fcntl.flock(lock.fileno(), fcntl.LOCK_UN)


def append_log(config: dict[str, Any], fields: str) -> None:
    """Append one metadata-only decision line without exposing hook inputs."""
    try:
        root = state_root(config)
        root.mkdir(parents=True, exist_ok=True)
        target = root / "guard.log"
        lock_path = root / "guard.log.lock"
        stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        with lock_path.open("a+", encoding="utf-8") as lock:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
            if target.is_file() and target.stat().st_size >= LOG_MAX_BYTES:
                os.replace(target, root / "guard.log.1")
            with target.open("a", encoding="utf-8") as handle:
                handle.write(f"{stamp} {fields[:500]}\n")
            fcntl.flock(lock.fileno(), fcntl.LOCK_UN)
    except (OSError, TypeError, ValueError, RuntimeError):
        pass
