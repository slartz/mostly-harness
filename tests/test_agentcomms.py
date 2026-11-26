"""Tests for skills/agentcomms/scripts/comms.py. Stdlib only, Python 3.9.

Every test works in its own temporary project directory. The module is loaded by path for
direct calls, and run as a subprocess for the CLI paths. Sessions made with init have agents
a (initiator) and b (peer); legacy sessions get a hand-written BRIEF.md without `peer:`.
"""
import datetime
import hashlib
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

COMMS = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                     "..", "skills", "agentcomms", "scripts", "comms.py"))
_spec = importlib.util.spec_from_file_location("agentcomms_comms", COMMS)
comms = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(comms)

LEGACY_BRIEF = """---
mode: review
initiator: %s
created: 2026-01-01T00:00:00Z
checkpoint: 6
cap: 10
timeout_min: 30
blind: false
---
A legacy brief.
"""


def run(*args, stdin=""):
    return subprocess.run([sys.executable, COMMS] + list(args), input=stdin,
                          capture_output=True, text=True, timeout=60)


def runw(*args, stdin="", summary="a summary"):
    """Run a writing command with --summary."""
    return run(*(list(args) + ["--summary", summary]), stdin=stdin)


def sha(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def read(path):
    with open(path, encoding="utf-8") as f:
        return f.read()


def post(s, agent, status, n, body, summary="sum"):
    return comms.post(s, agent, status, n, body, summary)


def final(s, agent, text, summary="final"):
    return comms.final(s, agent, text, summary)


def accept(s, agent, summary="accept"):
    return comms.accept(s, agent, summary)


def disagree(s, agent, text, n, summary="disagree"):
    return comms.disagree(s, agent, text, n, summary)


def owner(s, agent, text, n, summary="owner decision"):
    return comms.owner(s, agent, text, n, summary)


def close(s, agent, summary="closing"):
    return comms.close(s, agent, summary)


class Base(unittest.TestCase):
    def setUp(self):
        self.project = os.path.realpath(tempfile.mkdtemp(prefix="agentcomms-test-"))
        self.addCleanup(shutil.rmtree, self.project, True)

    def session(self, topic="topic", agent="a", peer="b", blind=False, cap=10, checkpoint=6, timeout_min=30,
                mode="review", role=None, linger_min=120, relayable=None):
        return comms.init_session(self.project, topic, agent, mode, "the brief\n", peer=peer,
                                  timeout_min=timeout_min, checkpoint=checkpoint, cap=cap, blind=blind,
                                  role=role, linger_min=linger_min, relayable=relayable, warn=lambda line: None)

    def legacy(self, initiator="a", name="legacy"):
        s = os.path.join(self.project, "cache", "agentcomms", name)
        os.makedirs(s)
        with open(os.path.join(s, "BRIEF.md"), "w") as f:
            f.write(LEGACY_BRIEF % initiator)
        return s

    def seq(self, s, opens, status="counter", start=0):
        """Post one message per open count, alternating a, b, a, b... (a at even indexes)."""
        for i, n in enumerate(opens, start):
            post(s, "a" if i % 2 == 0 else "b", status, n, "body %d\n" % i)

    def names(self, s):
        return sorted(n for n in os.listdir(s) if comms.MSG_RE.match(n))

    def verdict(self, s):
        return comms.status(s)["verdict"]

    def meta(self, path):
        return comms.parse_front_matter(read(path))[0]


class InitTests(Base):
    def init(self, *extra, stdin="b\n"):
        return run("init", "--project", self.project, "--topic", "t", "--agent", "a", "--peer", "b", *extra,
                   stdin=stdin)

    def brief_of(self, *extra):
        r = self.init(*extra)
        self.assertEqual(r.returncode, 0, r.stderr)
        return self.meta(os.path.join(r.stdout.strip(), "BRIEF.md"))

    def test_slug_and_cli_prints_path(self):
        r = run("init", "--project", self.project, "--topic", "Review: The Auth Flow!!", "--agent", "claude",
                "--peer", "codex", "--mode", "review", stdin="Please review the auth flow.\n")
        self.assertEqual(r.returncode, 0, r.stderr)
        path = r.stdout.strip()
        today = datetime.date.today().isoformat()
        self.assertEqual(path, os.path.join(self.project, "cache", "agentcomms", today + "-review-the-auth-flow"))
        self.assertTrue(os.path.isabs(path) and os.path.isdir(path))

    def test_slug_is_at_most_40_chars_without_trailing_hyphen(self):
        self.assertEqual(comms.slugify("a" * 39 + " bcd efg"), "a" * 39)
        self.assertEqual(len(comms.slugify("x" * 100)), 40)
        self.assertEqual(comms.slugify("Éclair & Co. 2026"), "clair-co-2026")

    def test_empty_slug_rejected(self):
        r = run("init", "--project", self.project, "--topic", "!!!", "--agent", "a", "--peer", "b", "--mode", "review")
        self.assertEqual(r.returncode, 2)
        self.assertFalse(os.path.exists(os.path.join(self.project, "cache")))

    def test_duplicate_folder_gets_suffix(self):
        p1, p2, p3 = self.session("same"), self.session("same"), self.session("same")
        self.assertTrue(p2.endswith("-same-2"))
        self.assertTrue(p3.endswith("-same-3"))
        self.assertEqual(len({p1, p2, p3}), 3)

    def test_brief_front_matter_defaults(self):
        r = run("init", "--project", self.project, "--topic", "t", "--agent", "claude", "--peer", "codex",
                "--mode", "shared-work", stdin="line one\nline two\n")
        meta, body = comms.parse_front_matter(read(os.path.join(r.stdout.strip(), "BRIEF.md")))
        self.assertEqual((meta["mode"], meta["initiator"], meta["peer"]), ("shared-work", "claude", "codex"))
        self.assertEqual((meta["checkpoint"], meta["cap"], meta["timeout_min"], meta["linger_min"], meta["blind"]),
                         ("6", "10", "120", "120", "false"))
        self.assertNotIn("requester", meta)
        created = datetime.datetime.strptime(meta["created"], "%Y-%m-%dT%H:%M:%SZ")
        self.assertLess(abs((datetime.datetime.utcnow() - created).total_seconds()), 120)
        self.assertEqual(body, "line one\nline two\n")

    def test_brief_front_matter_options(self):
        meta = self.brief_of("--mode", "brainstorm", "--timeout-min", "5", "--checkpoint", "3", "--cap", "4",
                             "--linger-min", "9", "--blind")
        self.assertEqual((meta["checkpoint"], meta["cap"], meta["timeout_min"], meta["linger_min"], meta["blind"]),
                         ("3", "4", "5", "9", "true"))

    def test_peer_required_and_distinct(self):
        r = run("init", "--project", self.project, "--topic", "t", "--agent", "a", "--mode", "review")
        self.assertEqual(r.returncode, 2)
        for peer in ("a", "B", "x/y", ""):
            r = run("init", "--project", self.project, "--topic", "t", "--agent", "a", "--peer", peer,
                    "--mode", "review")
            self.assertEqual(r.returncode, 2, peer)
        with self.assertRaises(comms.CommsError):
            comms.init_session(self.project, "t", "a", "review", "")
        self.assertFalse(os.path.exists(os.path.join(self.project, "cache")))

    def test_timeout_default_by_mode(self):
        for mode in ("review", "adversarial-analysis", "diagnosis", "shared-work", "commission"):
            self.assertEqual(self.brief_of("--mode", mode)["timeout_min"], "120", mode)
        for mode in ("brainstorm", "architecture", "other-mode"):
            self.assertEqual(self.brief_of("--mode", mode)["timeout_min"], "30", mode)
        self.assertEqual(self.brief_of("--mode", "review", "--timeout-min", "7")["timeout_min"], "7")
        self.assertEqual(self.brief_of("--mode", "brainstorm", "--timeout-min", "45")["timeout_min"], "45")

    def test_blind_default_by_mode(self):
        self.assertEqual(self.brief_of("--mode", "diagnosis")["blind"], "true")
        self.assertEqual(self.brief_of("--mode", "diagnosis", "--no-blind")["blind"], "false")
        self.assertEqual(self.brief_of("--mode", "diagnosis", "--blind")["blind"], "true")
        self.assertEqual(self.brief_of("--mode", "review")["blind"], "false")
        self.assertEqual(self.brief_of("--mode", "review", "--blind")["blind"], "true")
        self.assertEqual(self.brief_of("--mode", "review", "--no-blind")["blind"], "false")
        self.assertEqual(self.init("--mode", "review", "--blind", "--no-blind").returncode, 2)
        s = self.session(mode="diagnosis", blind=None)
        post(s, "b", "propose", 1, "joiner opens in a blind session")
        self.assertEqual(self.names(s), ["001-b.md"])

    def test_commission_roles(self):
        meta = self.brief_of("--mode", "commission")
        self.assertEqual((meta["requester"], meta["producer"]), ("a", "b"))
        meta = self.brief_of("--mode", "commission", "--role", "requester")
        self.assertEqual((meta["requester"], meta["producer"]), ("a", "b"))
        meta = self.brief_of("--mode", "commission", "--role", "producer")
        self.assertEqual((meta["requester"], meta["producer"]), ("b", "a"))
        self.assertEqual(meta["timeout_min"], "120")
        before = sorted(os.listdir(os.path.join(self.project, "cache", "agentcomms")))
        for extra in (["--mode", "review", "--role", "producer"], ["--mode", "commission", "--role", "boss"]):
            r = self.init(*extra)
            self.assertEqual(r.returncode, 2, extra)
        self.assertEqual(sorted(os.listdir(os.path.join(self.project, "cache", "agentcomms"))), before)

    def test_invalid_mode_and_agent_rejected(self):
        for extra in (["--agent", "a", "--mode", "Review!"], ["--agent", "A/b", "--mode", "review"],
                      ["--agent", "a", "--mode", "review", "--cap", "0"],
                      ["--agent", "a", "--mode", "review", "--linger-min", "0"]):
            r = run("init", "--project", self.project, "--topic", "t", "--peer", "z", *extra)
            self.assertEqual(r.returncode, 2, extra)
            self.assertIn("error", r.stderr)
        self.assertFalse(os.path.exists(os.path.join(self.project, "cache")))

    @unittest.skipUnless(shutil.which("git"), "git not available")
    def test_git_warning_when_not_ignored(self):
        subprocess.run(["git", "init", "-q", self.project], check=True)
        r = run("init", "--project", self.project, "--topic", "one", "--agent", "a", "--peer", "b", "--mode", "review")
        self.assertEqual(r.returncode, 0)
        self.assertIn("not git-ignored", r.stderr)
        with open(os.path.join(self.project, ".gitignore"), "w") as f:
            f.write("cache/*\n")
        r = run("init", "--project", self.project, "--topic", "two", "--agent", "a", "--peer", "b", "--mode", "review")
        self.assertEqual(r.returncode, 0)
        self.assertEqual(r.stderr, "")

    def test_no_warning_outside_git(self):
        r = self.init("--mode", "review")
        self.assertEqual((r.returncode, r.stderr), (0, ""))


class PostTests(Base):
    def test_numbering_front_matter_and_number_line(self):
        s = self.session()
        r = runw("post", s, "--agent", "a", "--status", "propose", "--open", "3", stdin="first\n",
                 summary="opening position")
        self.assertEqual(r.returncode, 0, r.stderr)
        out = r.stdout.splitlines()
        self.assertEqual(out, [os.path.join(s, "001-a.md"), "verdict: continue", "number: 1"])
        meta, body = comms.parse_front_matter(read(out[0]))
        self.assertEqual(meta, {"from": "a", "round": "1", "status": "propose", "open": "3",
                                "summary": "opening position"})
        self.assertEqual(body, "first\n")
        post(s, "b", "counter", 2, "second")
        p3 = post(s, "a", "counter", 1, "third")
        self.assertEqual(self.names(s), ["001-a.md", "002-b.md", "003-a.md"])
        self.assertEqual(self.meta(os.path.join(s, "002-b.md"))["round"], "1")
        self.assertEqual(self.meta(p3)["round"], "2")
        self.assertTrue(read(os.path.join(s, "002-b.md")).endswith("second\n"))

    def test_number_line_on_every_writing_command(self):
        s = self.session()
        post(s, "a", "propose", 1, "x")
        r = runw("final", s, "--agent", "b", stdin="r\n")
        self.assertEqual(r.stdout.splitlines()[2], "number: 2")
        r = runw("accept", s, "--agent", "a")
        self.assertEqual(r.stdout.splitlines()[1:], ["verdict: agreed", "number: 3"])
        r = runw("owner", s, "--agent", "a", "--open", "1", stdin="Owner: one more point.\n")
        self.assertEqual(r.stdout.splitlines()[2], "number: 4")
        r = runw("disagree", s, "--agent", "b", "--open", "1", stdin="d\n")
        self.assertEqual(r.stdout.splitlines()[2], "number: 5")
        r = runw("close", s, "--agent", "b")
        self.assertEqual(r.stdout.splitlines()[1:], ["verdict: closed", "number: 6"])

    def test_60_line_limit(self):
        s = self.session()
        ok = "".join("line %d\n" % i for i in range(60))
        self.assertEqual(runw("post", s, "--agent", "a", "--status", "propose", "--open", "1", stdin=ok).returncode, 0)
        r = runw("post", s, "--agent", "b", "--status", "counter", "--open", "1", stdin=ok + "line 61\n")
        self.assertEqual(r.returncode, 2)
        self.assertIn("60", r.stderr)
        self.assertEqual(self.names(s), ["001-a.md"])
        self.assertEqual([n for n in os.listdir(s) if n.startswith(".tmp-")], [])

    def test_invalid_status_and_open(self):
        s = self.session()
        for status, n in (("maybe", "1"), ("propose", "-1"), ("propose", "x"), ("owner", "1"), ("closed", "1")):
            r = runw("post", s, "--agent", "a", "--status", status, "--open", n)
            self.assertEqual(r.returncode, 2, (status, n))
        self.assertEqual(self.names(s), [])

    def test_summary_required_and_limited(self):
        s = self.session()
        r = run("post", s, "--agent", "a", "--status", "propose", "--open", "1", stdin="x")
        self.assertEqual(r.returncode, 2)
        self.assertIn("summary", r.stderr)
        for bad in ("", "   ", "x" * 121, "two\nlines"):
            with self.assertRaises(comms.CommsError):
                comms.post(s, "a", "propose", 1, "x", bad)
        for cmd in (["final", s, "--agent", "a"], ["accept", s, "--agent", "a"], ["close", s, "--agent", "a"],
                    ["disagree", s, "--agent", "a", "--open", "1"], ["owner", s, "--agent", "a", "--open", "1"]):
            self.assertEqual(run(*cmd, stdin="text\n").returncode, 2, cmd)
        self.assertEqual(sorted(os.listdir(s)), ["BRIEF.md"])
        p = comms.post(s, "a", "propose", 1, "x", "y" * 120)
        self.assertEqual(self.meta(p)["summary"], "y" * 120)

    def test_unregistered_agent_refused_on_every_writing_command(self):
        s = self.session()
        post(s, "a", "propose", 1, "x")
        final(s, "b", "r\n")
        before = {n: read(os.path.join(s, n)) for n in os.listdir(s)}
        for cmd in (["post", s, "--agent", "c", "--status", "counter", "--open", "1"],
                    ["final", s, "--agent", "c"], ["accept", s, "--agent", "c"],
                    ["disagree", s, "--agent", "c", "--open", "1"], ["owner", s, "--agent", "c", "--open", "1"],
                    ["close", s, "--agent", "c"]):
            r = runw(*cmd, stdin="text\n")
            self.assertEqual(r.returncode, 2, cmd)
            self.assertIn("not registered", r.stderr)
        self.assertEqual({n: read(os.path.join(s, n)) for n in os.listdir(s)}, before)

    def test_turn_order(self):
        s = self.session()
        post(s, "a", "propose", 2, "x")
        with self.assertRaises(comms.CommsError):
            post(s, "a", "counter", 2, "again")
        r = runw("post", s, "--agent", "a", "--status", "counter", "--open", "2", stdin="again")
        self.assertEqual(r.returncode, 2)
        self.assertIn("not your turn", r.stderr)
        self.assertEqual(len(r.stderr.strip().splitlines()), 1)
        post(s, "b", "counter", 1, "y")
        post(s, "a", "counter", 1, "z")
        self.assertEqual(self.names(s), ["001-a.md", "002-b.md", "003-a.md"])

    def test_non_blind_joiner_cannot_open(self):
        s = self.session(agent="a")
        with self.assertRaises(comms.CommsError):
            post(s, "b", "propose", 1, "x")
        self.assertEqual(self.names(s), [])

    def test_blind_either_side_opens(self):
        s = self.session(agent="a", blind=True)
        post(s, "b", "propose", 2, "independent view b")
        post(s, "a", "propose", 3, "independent view a")
        self.assertEqual(self.names(s), ["001-b.md", "002-a.md"])
        with self.assertRaises(comms.CommsError):
            post(s, "a", "counter", 1, "x")
        s2 = self.session(agent="a", blind=True)
        post(s2, "a", "propose", 2, "x")
        with self.assertRaises(comms.CommsError):
            post(s2, "a", "propose", 2, "x")

    def test_existing_file_never_overwritten(self):
        s = self.session()
        path = os.path.join(s, "001-a.md")
        comms.write_new(path, "original")
        with self.assertRaises(FileExistsError):
            comms.write_new(path, "replacement")
        self.assertEqual(read(path), "original")
        # A message file written by a writer that bypassed the lock: the post fails cleanly.
        with mock.patch.object(comms, "list_messages", side_effect=lambda d: []):
            with self.assertRaises(comms.CommsError):
                post(s, "a", "propose", 1, "new")
        self.assertEqual(read(path), "original")


class LogTests(Base):
    def test_log_new_session(self):
        s = self.session()
        post(s, "a", "propose", 3, "x", summary="three points on the parser")
        final(s, "b", "r\n", summary="parser fix as agreed")
        r = run("log", s)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout.splitlines(), ["001 a propose 3 three points on the parser",
                                                 "002 b final 0 parser fix as agreed"])
        self.assertEqual(run("log", self.session("empty")).stdout, "")

    def test_log_legacy_session(self):
        s = self.legacy()
        comms.post(s, "a", "propose", 2, "x")
        comms.post(s, "other-tool", "counter", 1, "y", "legacy summaries are optional")
        r = run("log", s)
        self.assertEqual(r.stdout.splitlines(), ["001 a propose 2", "002 other-tool counter 1 legacy summaries are optional"])


class RaceTests(Base):
    def _race(self, s, agents):
        real = comms.list_messages

        def slow(d):
            msgs = real(d)
            time.sleep(0.3)
            return msgs

        results = [None] * len(agents)
        start = threading.Barrier(len(agents))

        def worker(i, agent):
            start.wait()
            try:
                results[i] = post(s, agent, "propose", 1, "from %s\n" % agent)
            except comms.CommsError as e:
                results[i] = e

        with mock.patch.object(comms, "list_messages", side_effect=slow):
            threads = [threading.Thread(target=worker, args=(i, a)) for i, a in enumerate(agents)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(30)
        return results

    def test_two_agents_race_for_first_number(self):
        s = self.session(blind=True)
        results = self._race(s, ["a", "b"])
        self.assertTrue(all(isinstance(r, str) for r in results), results)
        names = self.names(s)
        self.assertEqual([n[:3] for n in names], ["001", "002"])
        self.assertEqual({n[4:5] for n in names}, {"a", "b"})
        for n in names:
            self.assertTrue(read(os.path.join(s, n)).endswith("from %s\n" % n[4:5]))

    def test_same_agent_race_one_succeeds(self):
        s = self.session()
        results = self._race(s, ["a", "a"])
        self.assertEqual(sum(isinstance(r, str) for r in results), 1, results)
        self.assertEqual(sum(isinstance(r, comms.CommsError) for r in results), 1, results)
        self.assertEqual(self.names(s), ["001-a.md"])

    def test_subprocess_race(self):
        for _ in range(3):
            s = self.session(blind=True)
            procs = [subprocess.Popen([sys.executable, COMMS, "post", s, "--agent", a, "--status", "propose",
                                       "--open", "1", "--summary", "race"], stdin=subprocess.PIPE,
                                      stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                     for a in ("a", "b", "a", "b")]
            outs = [p.communicate("from %d\n" % i, timeout=60) for i, p in enumerate(procs)]
            codes = [p.returncode for p in procs]
            self.assertTrue(all(c in (0, 2) for c in codes), (codes, outs))
            names = self.names(s)
            self.assertEqual(len(names), codes.count(0))
            self.assertEqual([n[:3] for n in names], ["%03d" % (i + 1) for i in range(len(names))])
            for prev, cur in zip(names, names[1:]):
                self.assertNotEqual(prev[4:], cur[4:])
            bodies = {read(os.path.join(s, n)).rsplit("---\n", 1)[1] for n in names}
            self.assertEqual(len(bodies), len(names))


class ConclusionTests(Base):
    def test_final_by_one_accept_by_other_is_agreed(self):
        s = self.session()
        self.seq(s, [2, 1])
        with self.assertRaises(comms.CommsError):
            accept(s, "a")
        r = runw("final", s, "--agent", "a", stdin="The result.\n")
        self.assertEqual(r.returncode, 0, r.stderr)
        meta, body = comms.parse_front_matter(read(r.stdout.splitlines()[0]))
        self.assertEqual((meta["status"], meta["open"]), ("final", "0"))
        self.assertEqual(len(body.strip().splitlines()), 1)
        self.assertIn("FINAL.md", body)
        self.assertIn(sha("The result.\n"), body)
        self.assertEqual(read(os.path.join(s, "FINAL.md")), "The result.\n")
        self.assertEqual(read(os.path.join(s, "ACCEPT-a")).strip(), sha("The result.\n"))
        self.assertEqual(r.stdout.splitlines()[1], "verdict: continue")

        r = runw("accept", s, "--agent", "b")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(read(os.path.join(s, "ACCEPT-b")).strip(), sha("The result.\n"))
        self.assertEqual(self.meta(r.stdout.splitlines()[0])["status"], "accept")
        self.assertEqual(r.stdout.splitlines()[1], "verdict: agreed")
        st = comms.status(s)
        self.assertTrue(st["accepts"]["a"]["matches"] and st["accepts"]["b"]["matches"])

    def test_revised_final_needs_the_other_sides_acceptance(self):
        s = self.session()
        self.seq(s, [2, 1])
        final(s, "a", "First result.\n")
        accept(s, "b")
        self.assertEqual(self.verdict(s), "agreed")
        post(s, "a", "counter", 1, "one wording fix, please revise")
        final(s, "b", "A changed result.\n")
        st = comms.status(s)
        self.assertNotEqual(st["verdict"], "agreed")
        self.assertTrue(st["accepts"]["b"]["matches"])
        self.assertFalse(st["accepts"]["a"]["matches"])
        accept(s, "a")
        self.assertEqual(self.verdict(s), "agreed")

    def test_counter_after_agreement_reopens(self):
        s = self.session()
        self.seq(s, [1])
        final(s, "b", "r\n")
        accept(s, "a")
        self.assertEqual(run("wait", s, "--agent", "a", "--timeout", "0").stdout.strip(), "agreed")
        post(s, "b", "counter", 1, "I found one more problem")
        self.assertEqual(self.verdict(s), "continue")
        r = run("wait", s, "--agent", "b", "--timeout", "0")
        self.assertEqual((r.returncode, r.stdout.strip()), (3, "timeout"))
        r = run("wait", s, "--agent", "a", "--timeout", "0")
        self.assertEqual(r.stdout.strip(), "message: " + os.path.join(s, "004-b.md"))

    def test_reopen_then_final_with_same_bytes_needs_new_acceptance(self):
        s = self.session()
        self.seq(s, [1])
        final(s, "b", "same bytes\n")
        accept(s, "a")
        self.assertEqual(self.verdict(s), "agreed")
        post(s, "b", "counter", 1, "reconsidering")
        final(s, "a", "same bytes\n")
        st = comms.status(s)
        self.assertTrue(st["accepts"]["a"]["matches"] and st["accepts"]["b"]["matches"])
        self.assertEqual(st["verdict"], "continue")
        accept(s, "b")
        self.assertEqual(self.verdict(s), "agreed")

    def test_owner_message_after_agreement_reopens(self):
        s = self.session()
        self.seq(s, [1])
        final(s, "b", "r\n")
        accept(s, "a")
        owner(s, "a", "The owner wants section 2 redone.\n", 1)
        self.assertEqual(self.verdict(s), "continue")
        accept(s, "b")
        self.assertEqual(self.verdict(s), "continue")
        accept(s, "a")
        self.assertEqual(self.verdict(s), "agreed")

    def test_single_poster_never_agreed(self):
        s = self.session()
        final(s, "a", "x\n")
        self.assertEqual(self.verdict(s), "continue")

    def test_final_and_accept_follow_turn_order(self):
        s = self.session()
        post(s, "a", "propose", 1, "x")
        with self.assertRaises(comms.CommsError):
            final(s, "a", "result\n")
        self.assertFalse(os.path.exists(os.path.join(s, "FINAL.md")))
        self.assertFalse(os.path.exists(os.path.join(s, "ACCEPT-a")))
        final(s, "b", "result\n")
        with self.assertRaises(comms.CommsError):
            accept(s, "b")
        self.assertEqual(self.names(s), ["001-a.md", "002-b.md"])

    def test_disagree(self):
        s = self.session()
        post(s, "a", "propose", 4, "x")
        r = runw("disagree", s, "--agent", "a", "--open", "3", stdin="We differ on X.\n")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(read(os.path.join(s, "DISAGREEMENT-a.md")), "We differ on X.\n")
        meta, body = comms.parse_front_matter(read(r.stdout.splitlines()[0]))
        self.assertEqual((meta["status"], meta["open"], meta["from"]), ("stop", "3", "a"))
        self.assertIn("DISAGREEMENT-a.md", body)
        disagree(s, "a", "Updated.\n", 2)
        self.assertEqual(read(os.path.join(s, "DISAGREEMENT-a.md")), "Updated.\n")
        self.assertEqual(self.names(s), ["001-a.md", "002-a.md", "003-a.md"])
        self.assertEqual(runw("disagree", s, "--agent", "b", stdin="x").returncode, 2)


class CommissionTests(Base):
    def test_producer_final_refused_requester_final_accepted_by_producer(self):
        for role, requester, producer in ((None, "a", "b"), ("producer", "b", "a")):
            s = self.session(topic="c-%s" % role, mode="commission", role=role)
            meta = self.meta(os.path.join(s, "BRIEF.md"))
            self.assertEqual((meta["requester"], meta["producer"]), (requester, producer))
            post(s, "a", "propose", 1, "opening")
            if requester == "a":
                post(s, "b", "counter", 1, "draft ready")
            before = sorted(os.listdir(s))
            r = runw("final", s, "--agent", producer, stdin="the product\n")
            self.assertEqual(r.returncode, 2, role)
            self.assertIn("producer", r.stderr)
            with self.assertRaises(comms.CommsError):
                post(s, producer, "final", 0, "x")
            self.assertEqual(sorted(os.listdir(s)), before)
            final(s, requester, "the product\n")
            accept(s, producer)
            self.assertEqual(self.verdict(s), "agreed", role)


class OwnerCloseTests(Base):
    def test_owner_out_of_turn_then_either_side_then_alternation(self):
        s = self.session()
        post(s, "a", "propose", 2, "x")
        r = runw("owner", s, "--agent", "a", "--open", "2", stdin="Decision: keep option A.\n")
        self.assertEqual(r.returncode, 0, r.stderr)
        meta, body = comms.parse_front_matter(read(r.stdout.splitlines()[0]))
        self.assertEqual((meta["status"], meta["open"], meta["from"]), ("owner", "2", "a"))
        self.assertEqual(body, "Decision: keep option A.\n")
        post(s, "a", "counter", 1, "a may post right after the owner message")
        with self.assertRaises(comms.CommsError):
            post(s, "a", "counter", 1, "but not twice")
        post(s, "b", "counter", 1, "b's turn")
        owner(s, "b", "Another decision.\n", 1)
        post(s, "b", "counter", 0, "b may also go first after an owner message")
        with self.assertRaises(comms.CommsError):
            post(s, "b", "counter", 0, "then alternation")
        self.assertEqual(self.names(s), ["001-a.md", "002-a.md", "003-a.md", "004-b.md", "005-b.md", "006-b.md"])
        self.assertEqual(runw("owner", s, "--agent", "a", "--open", "1", stdin="").returncode, 2)
        self.assertEqual(run("owner", s, "--agent", "a", "--summary", "x", stdin="d").returncode, 2)

    def test_close_refuses_everything_and_wait_returns_closed(self):
        s = self.session()
        self.seq(s, [2, 1])
        final(s, "a", "r\n")
        r = runw("close", s, "--agent", "a")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.meta(r.stdout.splitlines()[0])["status"], "closed")
        self.assertEqual(self.verdict(s), "closed")
        before = {n: read(os.path.join(s, n)) for n in os.listdir(s)}
        for cmd in (["post", s, "--agent", "b", "--status", "counter", "--open", "1"],
                    ["post", s, "--agent", "b", "--status", "stop", "--open", "1"],
                    ["final", s, "--agent", "b"], ["accept", s, "--agent", "b"],
                    ["disagree", s, "--agent", "b", "--open", "1"], ["owner", s, "--agent", "b", "--open", "1"],
                    ["close", s, "--agent", "b"], ["close", s, "--agent", "a"]):
            r = runw(*cmd, stdin="text\n")
            self.assertEqual(r.returncode, 2, cmd)
            self.assertIn("session is closed", r.stderr)
        self.assertEqual({n: read(os.path.join(s, n)) for n in os.listdir(s)}, before)
        for extra in ([], ["--after", "0"], ["--after", "99"]):
            for agent in ("a", "b"):
                r = run("wait", s, "--agent", agent, "--timeout", "5", *extra)
                self.assertEqual((r.returncode, r.stdout.strip()), (0, "closed"), (agent, extra))

    def test_close_beats_agreed(self):
        s = self.session()
        self.seq(s, [1])
        final(s, "b", "r\n")
        accept(s, "a")
        close(s, "b")
        self.assertEqual(self.verdict(s), "closed")
        self.assertEqual(json.loads(run("status", s, "--json").stdout)["verdict"], "closed")


class VerdictTests(Base):
    def test_continue(self):
        s = self.session()
        self.assertEqual(self.verdict(s), "continue")
        self.seq(s, [5, 5, 4, 4])
        self.assertEqual(self.verdict(s), "continue")

    def test_stall(self):
        s = self.session()
        self.seq(s, [3, 3, 3, 3, 3])
        self.assertEqual(self.verdict(s), "continue")
        self.seq(s, [3], start=5)
        self.assertEqual(self.verdict(s), "stall")

    def test_stall_needs_two_non_falling_rounds(self):
        s = self.session()
        self.seq(s, [9, 5, 9, 4, 9, 4])
        self.assertEqual(comms.status(s)["open_per_round"], {"1": 5, "2": 4, "3": 4})
        self.assertEqual(self.verdict(s), "continue")
        s = self.session()
        self.seq(s, [9, 4, 9, 5, 9, 6])
        self.assertEqual(self.verdict(s), "stall")

    def test_checkpoint_stop(self):
        s = self.session()
        self.seq(s, [0, 9, 0, 8, 0, 7, 0, 6, 0, 5, 0, 6])
        self.assertEqual(self.verdict(s), "checkpoint-stop")
        s = self.session()
        self.seq(s, [0, 9, 0, 8, 0, 7, 0, 6, 0, 5, 0, 4])
        self.assertEqual(self.verdict(s), "continue")
        s = self.session(checkpoint=3)
        self.seq(s, [0, 5, 0, 4, 0, 5])
        self.assertEqual(self.verdict(s), "checkpoint-stop")

    def test_cap_and_precedence(self):
        s = self.session(cap=3)
        self.seq(s, [3, 3, 3, 3, 3])
        self.assertEqual(self.verdict(s), "continue")
        self.seq(s, [3], start=5)
        self.assertEqual(self.verdict(s), "cap")

    def test_cap_refuses_propose_allows_final_accept_stop(self):
        s = self.session(cap=2)
        self.seq(s, [5, 5, 4])
        self.assertEqual(self.verdict(s), "continue")
        r = runw("post", s, "--agent", "b", "--status", "counter", "--open", "4", stdin="x")
        self.assertEqual(r.returncode, 0)
        self.assertEqual(r.stdout.splitlines()[1], "verdict: cap")
        for status in ("propose", "counter"):
            r = runw("post", s, "--agent", "a", "--status", status, "--open", "1", stdin="x")
            self.assertEqual(r.returncode, 2)
            self.assertIn("cap", r.stderr)
        self.assertEqual(len(self.names(s)), 4)
        final(s, "a", "result\n")
        accept(s, "b")
        self.assertEqual(self.verdict(s), "agreed")
        s2 = self.session(cap=2)
        self.seq(s2, [5, 5, 4, 4])
        disagree(s2, "b", "No agreement.\n", 4)
        post(s2, "a", "stop", 4, "stopping too")
        self.assertEqual(len(self.names(s2)), 6)

    def test_cap_holds_after_a_later_message(self):
        # Round cap completes; a posts final, opening round cap+1. b may still not counter.
        s = self.session(cap=2)
        self.seq(s, [5, 5, 4, 4])
        self.assertEqual(self.verdict(s), "cap")
        final(s, "a", "result\n")
        self.assertEqual(self.verdict(s), "cap")
        for status in ("counter", "propose"):
            with self.assertRaises(comms.CommsError):
                post(s, "b", status, 1, "one more round")
        self.assertEqual(len(self.names(s)), 5)
        accept(s, "b")
        self.assertEqual(self.verdict(s), "agreed")
        s2 = self.session(cap=2)
        self.seq(s2, [5, 5, 4, 4])
        post(s2, "a", "stop", 4, "stopping")
        with self.assertRaises(comms.CommsError):
            post(s2, "b", "counter", 4, "x")
        disagree(s2, "b", "No agreement.\n", 4)
        self.assertEqual(len(self.names(s2)), 6)

    def test_owner_starts_new_phase_after_cap(self):
        s = self.session(cap=2)
        self.seq(s, [5, 5, 4, 4])
        st = comms.status(s)
        self.assertEqual((st["verdict"], st["phase"], st["round"]), ("cap", 1, 2))
        p_owner = owner(s, "a", "Owner: try a narrower scope.\n", 4)
        self.assertEqual(self.meta(p_owner)["round"], "0")
        r = runw("post", s, "--agent", "b", "--status", "propose", "--open", "3", stdin="narrower scope\n")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout.splitlines()[1:], ["verdict: continue", "number: 6"])
        self.assertEqual(self.meta(r.stdout.splitlines()[0])["round"], "1")
        st = json.loads(run("status", s, "--json").stdout)
        self.assertEqual((st["verdict"], st["phase"], st["round"], st["messages"]), ("continue", 2, 1, 6))
        self.assertEqual(st["open_per_round"], {"1": 3})
        self.assertIn("phase: 2\nround: 1\n", run("status", s).stdout)
        post(s, "a", "counter", 2, "x")
        post(s, "b", "counter", 2, "x")
        self.assertEqual(self.meta(os.path.join(s, "008-b.md"))["round"], "2")
        self.assertEqual(self.verdict(s), "continue")
        post(s, "a", "counter", 1, "x")
        self.assertEqual(self.verdict(s), "cap")
        with self.assertRaises(comms.CommsError):
            post(s, "b", "counter", 1, "x")

    def test_stall_ignores_previous_phase(self):
        s = self.session()
        self.seq(s, [3, 3, 3, 3, 3, 3])
        self.assertEqual(self.verdict(s), "stall")
        owner(s, "b", "Owner: one more pass.\n", 3)
        self.assertEqual(comms.status(s)["phase"], 2)
        for i, n in enumerate([3, 3, 3, 3]):
            post(s, "a" if i % 2 == 0 else "b", "counter", n, "x")
        st = comms.status(s)
        self.assertEqual((st["verdict"], st["round"], st["open_per_round"]), ("continue", 2, {"1": 3, "2": 3}))
        post(s, "a", "counter", 3, "x")
        post(s, "b", "counter", 3, "x")
        self.assertEqual(self.verdict(s), "stall")
        owner(s, "a", "Owner: again.\n", 3)
        self.assertEqual((comms.status(s)["phase"], self.verdict(s)), (3, "continue"))

    def test_status_cli_text_and_json(self):
        s = self.session()
        self.seq(s, [3, 2, 1])
        final(s, "b", "r\n")
        r = run("status", s)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("messages: 4", r.stdout)
        self.assertIn("round: 2", r.stdout)
        self.assertIn("open per round: 1=2 2=0", r.stdout)
        self.assertIn("final: yes sha256 " + sha("r\n"), r.stdout)
        self.assertTrue(r.stdout.rstrip().endswith("verdict: continue"))
        st = json.loads(run("status", s, "--json").stdout)
        self.assertEqual(st["messages"], 4)
        self.assertEqual(st["open_per_round"], {"1": 2, "2": 0})
        self.assertEqual(st["final"], {"exists": True, "sha256": sha("r\n")})
        self.assertEqual(st["agents"], ["a", "b"])
        self.assertEqual(st["verdict"], "continue")


class WaitTests(Base):
    def test_returns_immediately(self):
        s = self.session()
        p = post(s, "a", "propose", 1, "x")
        t0 = time.monotonic()
        r = run("wait", s, "--agent", "b", "--timeout", "10")
        self.assertEqual((r.returncode, r.stdout.strip()), (0, "message: " + p))
        self.assertLess(time.monotonic() - t0, 5)

    def test_returns_after_peer_posts(self):
        s = self.session()
        post(s, "a", "propose", 1, "x")
        posted = []
        timer = threading.Timer(0.5, lambda: posted.append(post(s, "b", "counter", 0, "y")))
        timer.start()
        self.addCleanup(timer.cancel)
        t0 = time.monotonic()
        found = comms.wait(s, "a", timeout=10)
        self.assertLess(time.monotonic() - t0, 5)
        timer.join()
        self.assertEqual(found, ("message: " + posted[0], 0))

    def test_returns_agreed(self):
        s = self.session()
        self.seq(s, [1])
        final(s, "b", "r\n")
        accept(s, "a")
        r = run("wait", s, "--agent", "b", "--timeout", "5")
        self.assertEqual((r.returncode, r.stdout.strip()), (0, "agreed"))

    def test_timeout(self):
        s = self.session()
        post(s, "a", "propose", 1, "x")
        t0 = time.monotonic()
        r = run("wait", s, "--agent", "a", "--timeout", "2")
        elapsed = time.monotonic() - t0
        self.assertEqual((r.returncode, r.stdout.strip()), (3, "timeout"))
        self.assertGreaterEqual(elapsed, 2)
        self.assertLess(elapsed, 10)


class CursorWaitTests(Base):
    def test_returns_on_higher_peer_message(self):
        s = self.session()
        self.seq(s, [2, 1, 1])
        r = run("wait", s, "--agent", "a", "--after", "1", "--timeout", "5")
        self.assertEqual((r.returncode, r.stdout.strip()), (0, "message: " + os.path.join(s, "002-b.md")))
        posted = []
        timer = threading.Timer(0.5, lambda: posted.append(post(s, "b", "counter", 0, "y")))
        timer.start()
        self.addCleanup(timer.cancel)
        t0 = time.monotonic()
        found = comms.wait(s, "a", timeout=10, after=2)
        timer.join()
        self.assertLess(time.monotonic() - t0, 5)
        self.assertEqual(found, ("message: " + os.path.join(s, "004-b.md"), 0))
        self.assertEqual(posted, [os.path.join(s, "004-b.md")])

    def test_own_messages_do_not_count_and_timeout_wording(self):
        s = self.session()
        self.seq(s, [2, 1, 1])
        t0 = time.monotonic()
        r = run("wait", s, "--agent", "a", "--after", "2", "--timeout", "2")
        self.assertEqual((r.returncode, r.stdout.strip()), (3, "timeout"))
        self.assertGreaterEqual(time.monotonic() - t0, 2)

    def test_does_not_return_on_old_agreement_and_says_idle(self):
        s = self.session()
        self.seq(s, [1])
        final(s, "b", "r\n")
        accept(s, "a")
        self.assertEqual(self.verdict(s), "agreed")
        for agent in ("a", "b"):
            r = run("wait", s, "--agent", agent, "--after", "3", "--timeout", "2")
            self.assertEqual((r.returncode, r.stdout.strip()), (3, "idle"), agent)

    def test_stop_latest_says_idle(self):
        s = self.session()
        self.seq(s, [2])
        disagree(s, "b", "We differ.\n", 2)
        r = run("wait", s, "--agent", "b", "--after", "2", "--timeout", "2")
        self.assertEqual((r.returncode, r.stdout.strip()), (3, "idle"))

    def test_linger_deadline_selection(self):
        s = self.session(timeout_min=30, linger_min=7)
        self.seq(s, [2])
        self.assertEqual(comms.wait_plan(s, after=1), (1800, "timeout"))
        final(s, "b", "r\n")
        accept(s, "a")
        self.assertEqual(comms.wait_plan(s, after=3), (420, "idle"))
        self.assertEqual(comms.wait_plan(s, after=None), (1800, "timeout"))
        s2 = self.session(timeout_min=30, linger_min=7)
        self.seq(s2, [2])
        disagree(s2, "b", "x\n", 2)
        self.assertEqual(comms.wait_plan(s2, after=2), (420, "idle"))
        post(s2, "a", "counter", 1, "one more try")
        self.assertEqual(comms.wait_plan(s2, after=3), (1800, "timeout"))
        legacy = self.legacy()
        self.assertEqual(comms.wait_plan(legacy, after=0), (1800, "timeout"))

    def test_invalid_after(self):
        s = self.session()
        self.assertEqual(run("wait", s, "--agent", "a", "--after", "-1", "--timeout", "0").returncode, 2)


class ApprovalTests(Base):
    def agreed_session(self, relayable="deploy, publish-docs"):
        s = self.session(relayable=relayable)
        post(s, "a", "propose", 1, "x")
        final(s, "b", "The result.\n")
        accept(s, "a")
        self.assertEqual(self.verdict(s), "agreed")
        return s

    def snapshot(self, s):
        return {n: read(os.path.join(s, n)) for n in os.listdir(s)}

    def test_init_relayable_parsing_and_validation(self):
        r = run("init", "--project", self.project, "--topic", "t", "--agent", "a", "--peer", "b", "--mode", "review",
                "--relayable", "deploy, publish-docs,deploy,,merge")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.meta(os.path.join(r.stdout.strip(), "BRIEF.md"))["relayable"],
                         "deploy, publish-docs, merge")
        self.assertEqual(comms.read_brief(r.stdout.strip())["relayable"], ["deploy", "publish-docs", "merge"])
        for value in (None, ""):
            s = self.session(topic="none-%s" % value, relayable=value)
            self.assertNotIn("relayable", self.meta(os.path.join(s, "BRIEF.md")))
            self.assertEqual(comms.read_brief(s)["relayable"], [])
        before = sorted(os.listdir(os.path.join(self.project, "cache", "agentcomms")))
        for bad in ("Deploy", "a_b", "-x", "a--b", "x-", "deploy,ok1"):
            r = run("init", "--project", self.project, "--topic", "bad", "--agent", "a", "--peer", "b",
                    "--mode", "review", "--relayable", bad)
            self.assertEqual(r.returncode, 2, bad)
        self.assertEqual(sorted(os.listdir(os.path.join(self.project, "cache", "agentcomms"))), before)

    def test_approve_refused_with_nothing_written(self):
        s = self.agreed_session()
        before = self.snapshot(s)
        r = runw("owner", s, "--agent", "a", "--open", "0", "--approve", "deploy", "--approve", "rm-rf",
                 stdin="Owner approves.\n")
        self.assertEqual(r.returncode, 2)
        self.assertIn("approval 'rm-rf' is not relayable in this session", r.stderr)
        self.assertEqual(self.snapshot(s), before)

        no_list = self.agreed_session(relayable=None)
        before = self.snapshot(no_list)
        r = runw("owner", no_list, "--agent", "a", "--open", "0", "--approve", "deploy", stdin="Owner approves.\n")
        self.assertEqual(r.returncode, 2)
        self.assertIn("not relayable", r.stderr)
        self.assertEqual(self.snapshot(no_list), before)

        legacy = self.legacy()
        comms.post(legacy, "a", "propose", 1, "x")
        comms.final(legacy, "b", "r\n")
        before = self.snapshot(legacy)
        r = run("owner", legacy, "--agent", "a", "--open", "0", "--approve", "deploy", stdin="Owner approves.\n")
        self.assertEqual(r.returncode, 2)
        self.assertIn("not relayable", r.stderr)
        self.assertEqual(self.snapshot(legacy), before)

        no_final = self.session(topic="nofinal", relayable="deploy")
        post(no_final, "a", "propose", 1, "x")
        before = self.snapshot(no_final)
        r = runw("owner", no_final, "--agent", "a", "--open", "0", "--approve", "deploy", stdin="Owner approves.\n")
        self.assertEqual(r.returncode, 2)
        self.assertIn("FINAL.md", r.stderr)
        self.assertEqual({k: v for k, v in self.snapshot(no_final).items() if k != ".lock"},
                         {k: v for k, v in before.items() if k != ".lock"})
        self.assertEqual(self.names(no_final), ["001-a.md"])

    def test_approval_front_matter_keeps_agreement_and_phase(self):
        s = self.agreed_session()
        r = runw("owner", s, "--agent", "a", "--open", "0", "--approve", "publish-docs", "--approve", "deploy",
                 "--approve", "deploy", stdin="Owner approves deploy and docs.\n", summary="owner approves")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout.splitlines()[1:], ["verdict: agreed", "number: 4"])
        meta = self.meta(r.stdout.splitlines()[0])
        self.assertEqual((meta["status"], meta["round"], meta["approve"], meta["final"]),
                         ("owner", "0", "publish-docs, deploy", sha("The result.\n")))
        st = comms.status(s)
        self.assertEqual((st["verdict"], st["phase"], st["round"]), ("agreed", 1, 2))
        self.assertEqual(st["approvals"], [{"number": 4, "agent": "a", "keywords": ["publish-docs", "deploy"],
                                            "final": sha("The result.\n"), "state": "valid"}])
        self.assertIn("approvals: 004 a [publish-docs, deploy] valid", run("status", s).stdout)
        self.assertEqual(json.loads(run("status", s, "--json").stdout)["approvals"][0]["state"], "valid")
        self.assertEqual(run("log", s).stdout.splitlines()[-1],
                         "004 a owner 0 owner approves [approve: publish-docs, deploy]")
        owner(s, "b", "Owner: actually, change section 2.\n", 1)
        st = comms.status(s)
        self.assertEqual((st["verdict"], st["phase"]), ("continue", 2))

    def test_approval_turns_stale_and_approved_exit_codes(self):
        s = self.agreed_session()
        r = run("approved", s, "deploy")
        self.assertEqual((r.returncode, r.stdout.strip()), (1, "not approved"))
        owner(s, "a", "Owner approves deploy.\n", 0)
        self.assertEqual(run("approved", s, "deploy").returncode, 1)
        comms.owner(s, "a", "Owner approves deploy.\n", 0, "approve", ["deploy"])
        r = run("approved", s, "deploy")
        self.assertEqual((r.returncode, r.stdout.strip()), (0, "5"))
        r = run("approved", s, "publish-docs")
        self.assertEqual((r.returncode, r.stdout.strip()), (1, "not approved"))
        self.assertEqual(run("approved", s, "Not_A_Keyword").returncode, 2)
        post(s, "b", "counter", 1, "one more fix")
        final(s, "a", "The revised result.\n")
        self.assertEqual(comms.status(s)["approvals"][0]["state"], "stale")
        self.assertIn("approvals: 005 a [deploy] stale", run("status", s).stdout)
        r = run("approved", s, "deploy")
        self.assertEqual((r.returncode, r.stdout.strip()), (1, "not approved"))
        before = self.snapshot(s)
        run("approved", s, "deploy")
        self.assertEqual(self.snapshot(s), before)

    def test_cursor_wait_wakes_peer_on_approval(self):
        s = self.agreed_session()
        posted = []
        timer = threading.Timer(0.5, lambda: posted.append(
            comms.owner(s, "a", "Owner approves deploy.\n", 0, "approve", ["deploy"])))
        timer.start()
        self.addCleanup(timer.cancel)
        t0 = time.monotonic()
        found = comms.wait(s, "b", timeout=10, after=3)
        timer.join()
        self.assertLess(time.monotonic() - t0, 5)
        self.assertEqual(found, ("message: " + posted[0], 0))
        self.assertEqual(self.verdict(s), "agreed")


class LegacyTests(Base):
    def test_legacy_end_to_end(self):
        s = self.legacy(initiator="claude")
        r = run("post", s, "--agent", "claude", "--status", "propose", "--open", "2", stdin="opening\n")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout.splitlines()[:2], [os.path.join(s, "001-claude.md"), "verdict: continue"])
        self.assertEqual(self.meta(os.path.join(s, "001-claude.md")),
                         {"from": "claude", "round": "1", "status": "propose", "open": "2"})
        r = run("wait", s, "--agent", "any-other-name", "--timeout", "0")
        self.assertEqual(r.stdout.strip(), "message: " + os.path.join(s, "001-claude.md"))
        self.assertEqual(run("post", s, "--agent", "codex", "--status", "counter", "--open", "1",
                             stdin="reply\n").returncode, 0)
        self.assertEqual(run("final", s, "--agent", "claude", stdin="The result.\n").returncode, 0)
        r = run("accept", s, "--agent", "codex")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout.splitlines()[1], "verdict: agreed")
        r = run("wait", s, "--agent", "codex", "--timeout", "0")
        self.assertEqual((r.returncode, r.stdout.strip()), (0, "agreed"))
        self.assertEqual(run("disagree", s, "--agent", "third", "--open", "0", stdin="note\n").returncode, 0)
        self.assertEqual(self.names(s), ["001-claude.md", "002-codex.md", "003-claude.md", "004-codex.md",
                                         "005-third.md"])

    def test_legacy_agreement_rule_applies(self):
        s = self.legacy()
        comms.post(s, "a", "propose", 1, "x")
        comms.final(s, "b", "r\n")
        comms.accept(s, "a")
        self.assertEqual(self.verdict(s), "agreed")
        comms.post(s, "b", "counter", 1, "reopened")
        self.assertEqual(self.verdict(s), "continue")
        r = run("wait", s, "--agent", "b", "--timeout", "0")
        self.assertEqual((r.returncode, r.stdout.strip()), (3, "timeout"))


class ConfinementTests(Base):
    def test_session_without_brief_rejected(self):
        bare = os.path.join(self.project, "bare")
        os.mkdir(bare)
        for args, stdin in ((["post", bare, "--agent", "a", "--status", "propose", "--open", "1"], "x"),
                            (["final", bare, "--agent", "a"], "x"), (["accept", bare, "--agent", "a"], ""),
                            (["disagree", bare, "--agent", "a", "--open", "1"], "x"),
                            (["owner", bare, "--agent", "a", "--open", "1"], "x"), (["close", bare, "--agent", "a"], "")):
            r = runw(*args, stdin=stdin)
            self.assertEqual(r.returncode, 2, args)
            self.assertIn("BRIEF.md", r.stderr)
        for args in (["wait", bare, "--agent", "a", "--timeout", "0"], ["status", bare], ["log", bare]):
            r = run(*args)
            self.assertEqual(r.returncode, 2, args)
            self.assertIn("BRIEF.md", r.stderr)
        self.assertEqual(os.listdir(bare), [])
        self.assertEqual(run("status", os.path.join(self.project, "missing")).returncode, 2)

    def test_agent_with_slash_rejected(self):
        s = self.session()
        before = sorted(os.listdir(s))
        for agent in ("../x", "a/b", "A", "", "a.b"):
            for args in (["post", s, "--agent", agent, "--status", "propose", "--open", "1"],
                         ["disagree", s, "--agent", agent, "--open", "1"], ["accept", s, "--agent", agent],
                         ["owner", s, "--agent", agent, "--open", "1"], ["close", s, "--agent", agent]):
                r = runw(*args, stdin="x")
                self.assertEqual(r.returncode, 2, (agent, args))
        self.assertEqual(sorted(os.listdir(s)), before)
        self.assertEqual(sorted(os.listdir(self.project)), ["cache"])

    def test_full_flow_writes_only_inside_session(self):
        s = self.session()
        self.seq(s, [2, 1])
        final(s, "a", "r\n")
        accept(s, "b")
        owner(s, "a", "decision\n", 0)
        disagree(s, "b", "late note\n", 0)
        close(s, "a")
        written = []
        for root, _, files in os.walk(self.project):
            written += [os.path.join(root, f) for f in files]
        self.assertTrue(all(os.path.dirname(p) == s for p in written), written)
        self.assertEqual([p for p in written if os.path.basename(p).startswith(".tmp-")], [])


if __name__ == "__main__":
    unittest.main()
