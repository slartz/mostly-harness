#!/usr/bin/env python3
"""Read effective config and skill discovery through the installed Codex app server.

Print only harness metadata; never persist raw config responses or server logs.
"""
import argparse
import json
import os
from pathlib import Path
import queue
import shutil
import subprocess
import threading
import time

if __package__:
    from .model_contract import DEFAULT_MODEL, DEFAULT_REASONING_EFFORT
else:
    from model_contract import DEFAULT_MODEL, DEFAULT_REASONING_EFFORT


BUNDLED_CODEX_BINARY = Path(
    "/Applications/ChatGPT.app/Contents/Resources/codex-cli/"
    "CodexCLI.app/Contents/MacOS/codex"
)


def resolve_codex_binary(explicit=None):
    """Resolve an explicit binary, then Codex on PATH or the macOS app bundle."""
    candidate = Path(explicit).expanduser() if explicit else Path(
        shutil.which("codex") or BUNDLED_CODEX_BINARY
    )
    if candidate.is_file() and os.access(candidate, os.X_OK):
        return candidate.resolve()
    raise RuntimeError("Codex binary is missing or not executable: " + str(candidate))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--expect-installed", action="store_true",
                        help="require the configured model, effort and enabled savepoint skill")
    parser.add_argument("--binary", help="path to the Codex CLI executable")
    parser.add_argument("--home", type=Path, help="use this home and its .codex directory")
    parser.add_argument("--cwd", type=Path, default=Path.cwd(),
                        help="project directory for discovery (defaults to the current directory)")
    args = parser.parse_args()
    root = Path(__file__).resolve().parent
    binary = resolve_codex_binary(args.binary)
    cwd = args.cwd.expanduser().resolve()
    env = None
    if args.home is not None:
        home = args.home.expanduser().resolve()
        if not home.is_dir():
            raise RuntimeError("Home is not a directory: " + str(home))
        env = dict(os.environ, HOME=str(home), CODEX_HOME=str(home / ".codex"))
    proc = subprocess.Popen(
        [str(binary), "app-server", "--listen", "stdio://"], cwd=str(cwd), env=env,
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        text=True, bufsize=1,
    )
    messages = queue.Queue()

    def read():
        for line in proc.stdout:
            try:
                messages.put(json.loads(line))
            except json.JSONDecodeError:
                pass
        messages.put(None)

    threading.Thread(target=read, daemon=True).start()

    def request(identifier, method, params):
        proc.stdin.write(json.dumps({"id": identifier, "method": method, "params": params}) + "\n")
        proc.stdin.flush()
        deadline = time.monotonic() + 20
        while True:
            try:
                item = messages.get(timeout=max(0.01, deadline - time.monotonic()))
            except queue.Empty:
                raise RuntimeError("App-server request timed out: " + method)
            if item is None:
                raise RuntimeError("App server exited before responding: " + method)
            if item.get("id") == identifier:
                if "error" in item:
                    raise RuntimeError("App server rejected " + method + " (code " + str(item["error"].get("code")) + ")")
                return item.get("result", {})
            if time.monotonic() >= deadline:
                raise RuntimeError("App-server request timed out: " + method)

    try:
        request(1, "initialize", {"clientInfo": {"name": "codex_harness_verifier", "version": "1.0"}})
        proc.stdin.write(json.dumps({"method": "initialized"}) + "\n")
        proc.stdin.flush()
        config = request(2, "config/read", {"cwd": str(cwd), "includeLayers": False}).get("config", {})
        skills = request(3, "skills/list", {"cwds": [str(cwd)], "forceReload": True})
        matches = [
            {key: skill.get(key) for key in ("name", "path", "scope", "enabled")}
            for entry in skills.get("data", []) for skill in entry.get("skills", [])
            if skill.get("name") == "savepoint"
        ]
        result = {
            "model": config.get("model"),
            "model_reasoning_effort": config.get("model_reasoning_effort"),
            "skills": matches,
            "skill_scan_error_count": sum(len(entry.get("errors", [])) for entry in skills.get("data", [])),
        }
        print(json.dumps(result, indent=2))
        if args.expect_installed:
            if (
                result["model"] != DEFAULT_MODEL
                or result["model_reasoning_effort"] != DEFAULT_REASONING_EFFORT
            ):
                raise RuntimeError("Effective model/effort do not match the activated harness")
            expected = root / "skills" / "savepoint" / "SKILL.md"
            if (len(matches) != 1 or not matches[0]["enabled"] or not matches[0]["path"]
                    or Path(matches[0]["path"]).resolve() != expected):
                raise RuntimeError("Expected exactly one enabled harness skill: savepoint")
            print("Installed Codex reports the intended model, effort and harness discovery.")
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()


if __name__ == "__main__":
    try:
        main()
    except (RuntimeError, OSError) as exc:
        raise SystemExit(str(exc))
