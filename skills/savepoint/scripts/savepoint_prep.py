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
from datetime import datetime, timedelta, timezone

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


ISO_RE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})(?:[Tt ](\d{2}):(\d{2})(?::(\d{2})(?:[.,](\d+))?)?)?"
                    r"\s*([Zz]|[+-]\d{2}(?::?\d{2})?)?$")


def iso_timestamp(value):
    """Seconds since the epoch for an ISO 8601 date or date-time (no zone means UTC), else None."""
    if not isinstance(value, str):
        return None
    m = ISO_RE.match(value.strip())
    if not m:
        return None
    y, mo, d, h, mi, s, frac, zone = m.groups()
    tz = timezone.utc
    if zone and zone not in "Zz":
        digits = zone[1:].replace(":", "")
        offset = timedelta(hours=int(digits[:2]), minutes=int(digits[2:] or 0))
        tz = timezone(offset if zone[0] == "+" else -offset)
    try:
        dt = datetime(int(y), int(mo), int(d), int(h or 0), int(mi or 0), int(s or 0),
                      int((frac or "0")[:6].ljust(6, "0")), tzinfo=tz)
    except ValueError:
        return None
    return dt.timestamp()


def newest_first(sessions, names):
    """Filename stamp first; equal stamps by front matter date, then modification time, then name."""
    stamps = {}
    for n in names:
        stamps[n[:15]] = stamps.get(n[:15], 0) + 1

    def key(n):
        if stamps[n[:15]] == 1:
            return (n[:15], False, 0.0, 0, n)
        path = os.path.join(sessions, n)
        ts = iso_timestamp(front_matter(path)["date"])
        try:
            mtime = os.stat(path).st_mtime_ns
        except OSError:
            mtime = 0
        return (n[:15], ts is not None, ts or 0.0, mtime, n)

    return sorted(names, key=key, reverse=True)


def git(project, *args):
    env = dict(os.environ, GIT_OPTIONAL_LOCKS="0", GIT_TERMINAL_PROMPT="0")
    return subprocess.run(["git", "--no-optional-locks"] + list(args), cwd=project, env=env,
                          capture_output=True, text=True, timeout=GIT_TIMEOUT)


def git_info(project):
    info = {"is_repo": False, "toplevel": None, "cache_ignored": None,
            "remotes": [], "dirty": [], "error": None}

    def fail(cmd, r):
        # A failed command leaves its field null; the first failure is the one reported.
        if info["error"] is None:
            lines = r.stderr.strip().splitlines()
            info["error"] = "%s failed: %s" % (cmd, lines[0] if lines else "exit %d" % r.returncode)

    try:
        r = git(project, "rev-parse", "--show-toplevel")
        if r.returncode != 0:
            if "not a git repository" not in r.stderr:
                fail("rev-parse", r)
                info["remotes"] = info["dirty"] = None
            return info
        info.update(is_repo=True, toplevel=r.stdout.strip(), remotes=None, dirty=None)
        r = git(project, "check-ignore", "-q", "cache/sessions/x.md")
        if r.returncode in (0, 1):
            info["cache_ignored"] = r.returncode == 0
        else:
            fail("check-ignore", r)
        r = git(project, "remote")
        if r.returncode == 0:
            info["remotes"] = r.stdout.split()
        else:
            fail("remote", r)
        r = git(project, "status", "--porcelain")
        if r.returncode == 0:
            info["dirty"] = [l for l in r.stdout.splitlines() if l.strip()][:20]
        else:
            fail("status", r)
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
        summaries = newest_first(sessions, [n for n in os.listdir(sessions)
                                            if SUMMARY_RE.match(n) and os.path.isfile(os.path.join(sessions, n))])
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
