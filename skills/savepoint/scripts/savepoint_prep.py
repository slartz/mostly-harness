#!/usr/bin/env python3
"""Read-only preparation for the savepoint skill (steps 1, 2, 3 and 5).

Prints one JSON object: UTC time, project check, latest session summary and its
front matter, the next summary path, and git facts. Never writes anything.
"""
import argparse
import json
import os
import re
import subprocess
import sys
from datetime import datetime, timezone

CANONICAL = ["AGENTS.md", "CLAUDE.md", "REQUIREMENTS.md", "DESIGN.md",
             "BACKLOG.md", "TESTS.md", "SECURITY.md", "JOURNAL.md"]
OPTIONAL = ["RUNBOOK.md", "PIPELINES.md"]
FIELDS = ["date", "anchor", "previous", "chain", "open-threads"]
SLUG_RE = re.compile(r"^[a-z0-9]+(-[a-z0-9]+)*$")
SUMMARY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}-\d{4}-[a-z0-9]+(-[a-z0-9]+)*\.md$")
SESSIONS = os.path.join("cache", "sessions")
GIT_TIMEOUT = 5


def parse_value(raw):
    raw = raw.strip()
    if not raw:
        return None
    if raw.startswith("[") and raw.endswith("]"):
        items = [i.strip().strip("'\"") for i in raw[1:-1].split(",")]
        return [i for i in items if i]
    return raw.strip("'\"")


def front_matter(path):
    result = {k: None for k in FIELDS}
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            lines = f.read().splitlines()
    except OSError:
        return result
    if not lines or lines[0].strip() != "---":
        return result
    try:
        end = next(i for i in range(1, len(lines)) if lines[i].strip() == "---")
    except StopIteration:
        return result
    for line in lines[1:end]:
        m = re.match(r"^([A-Za-z][\w-]*)\s*:(.*)$", line)
        if m and m.group(1) in result:
            result[m.group(1)] = parse_value(m.group(2))
    return result


def git(project, *args):
    env = dict(os.environ, GIT_OPTIONAL_LOCKS="0", GIT_TERMINAL_PROMPT="0")
    return subprocess.run(["git", "--no-optional-locks"] + list(args), cwd=project, env=env,
                          capture_output=True, text=True, timeout=GIT_TIMEOUT)


def git_info(project):
    info = {"is_repo": False, "toplevel": None, "cache_ignored": None,
            "remotes": [], "dirty": [], "error": None}
    try:
        r = git(project, "rev-parse", "--show-toplevel")
        if r.returncode != 0:
            if "not a git repository" not in r.stderr:
                info["error"] = "rev-parse failed: " + r.stderr.strip()
            return info
        info["is_repo"] = True
        info["toplevel"] = r.stdout.strip()
        r = git(project, "check-ignore", "-q", "cache/sessions/x.md")
        info["cache_ignored"] = {0: True, 1: False}.get(r.returncode)
        r = git(project, "remote")
        info["remotes"] = r.stdout.split()
        r = git(project, "status", "--porcelain")
        info["dirty"] = [l for l in r.stdout.splitlines() if l.strip()][:20]
    except FileNotFoundError:
        info["error"] = "git not found"
    except subprocess.TimeoutExpired:
        info["error"] = "git timed out"
    except OSError as e:
        info["error"] = "git failed: %s" % e
    return info


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--project", default=".")
    p.add_argument("--slug")
    a = p.parse_args(argv)
    project = os.path.abspath(a.project)
    if not os.path.isdir(project):
        p.error("--project is not a directory: %s" % a.project)
    if a.slug is not None and not SLUG_RE.match(a.slug):
        p.error("--slug must match [a-z0-9]+(-[a-z0-9]+)*")

    now = datetime.now(timezone.utc)
    stamp = now.strftime("%Y-%m-%d-%H%M")
    exists = lambda name: os.path.isfile(os.path.join(project, name))

    sessions = os.path.join(project, SESSIONS)
    summaries = []
    if os.path.isdir(sessions):
        summaries = sorted((n for n in os.listdir(sessions)
                            if SUMMARY_RE.match(n) and os.path.isfile(os.path.join(sessions, n))),
                           reverse=True)
    previous = None
    if summaries:
        previous = dict(file=summaries[0], **front_matter(os.path.join(sessions, summaries[0])))

    next_file = None
    if a.slug is not None:
        next_file = os.path.join(SESSIONS, "%s-%s.md" % (stamp, a.slug))

    out = {
        "utc": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "stamp": stamp,
        "project": project,
        "is_project": exists("JOURNAL.md"),
        "canonical": {"present": [n for n in CANONICAL if exists(n)],
                      "missing": [n for n in CANONICAL if not exists(n)]},
        "optional_present": [n for n in OPTIONAL if exists(n)],
        "sessions_dir": {"path": sessions, "exists": os.path.isdir(sessions)},
        "summaries": summaries[:10],
        "previous": previous,
        "next_file": next_file,
        "next_file_exists": bool(next_file) and os.path.exists(os.path.join(project, next_file)),
        "git": git_info(project),
    }
    json.dump(out, sys.stdout, indent=2)
    sys.stdout.write("\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
