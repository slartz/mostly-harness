"""Tests for skills/agentcomms/scripts/comms.py. Stdlib only, Python 3.9.

Every test works in its own temporary project directory. The module is loaded by path for
direct calls, and run as a subprocess for the CLI paths.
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


def run(*args, stdin=""):
    return subprocess.run([sys.executable, COMMS] + list(args), input=stdin,
                          capture_output=True, text=True, timeout=60)


def sha(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def read(path):
    with open(path, encoding="utf-8") as f:
        return f.read()


class Base(unittest.TestCase):
    def setUp(self):
        self.project = os.path.realpath(tempfile.mkdtemp(prefix="agentcomms-test-"))
        self.addCleanup(shutil.rmtree, self.project, True)

    def session(self, topic="topic", agent="a", blind=False, cap=10, checkpoint=6, timeout_min=30):
        return comms.init_session(self.project, topic, agent, "review", "the brief\n", timeout_min=timeout_min,
                                  checkpoint=checkpoint, cap=cap, blind=blind, warn=lambda line: None)

    def seq(self, s, opens, status="counter"):
        """Post one message per open count, alternating a, b, a, b..."""
        for i, n in enumerate(opens):
            comms.post(s, "a" if i % 2 == 0 else "b", status, n, "body %d\n" % i)

    def names(self, s):
        return sorted(n for n in os.listdir(s) if comms.MSG_RE.match(n))

    def verdict(self, s):
        return comms.status(s)["verdict"]


class InitTests(Base):
    def test_slug_and_cli_prints_path(self):
        r = run("init", "--project", self.project, "--topic", "Review: The Auth Flow!!", "--agent", "claude",
                "--mode", "review", stdin="Please review the auth flow.\n")
        self.assertEqual(r.returncode, 0, r.stderr)
        path = r.stdout.strip()
        today = datetime.date.today().isoformat()
        self.assertEqual(path, os.path.join(self.project, "cache", "agentcomms", today + "-review-the-auth-flow"))
        self.assertTrue(os.path.isabs(path) and os.path.isdir(path))

    def test_slug_is_at_most_40_chars_without_trailing_hyphen(self):
        slug = comms.slugify("a" * 39 + " bcd efg")
        self.assertEqual(slug, "a" * 39)
        self.assertEqual(len(comms.slugify("x" * 100)), 40)
        self.assertEqual(comms.slugify("Éclair & Co. 2026"), "clair-co-2026")

    def test_empty_slug_rejected(self):
        r = run("init", "--project", self.project, "--topic", "!!!", "--agent", "a", "--mode", "review")
        self.assertEqual(r.returncode, 2)
        self.assertFalse(os.path.exists(os.path.join(self.project, "cache", "agentcomms")) and
                         os.listdir(os.path.join(self.project, "cache", "agentcomms")))

    def test_duplicate_folder_gets_suffix(self):
        p1, p2, p3 = self.session("same"), self.session("same"), self.session("same")
        self.assertTrue(p2.endswith("-same-2"))
        self.assertTrue(p3.endswith("-same-3"))
        self.assertEqual(len({p1, p2, p3}), 3)

    def test_brief_front_matter_defaults(self):
        r = run("init", "--project", self.project, "--topic", "t", "--agent", "claude", "--mode", "shared-work",
                stdin="line one\nline two\n")
        meta, body = comms.parse_front_matter(read(os.path.join(r.stdout.strip(), "BRIEF.md")))
        self.assertEqual(meta["mode"], "shared-work")
        self.assertEqual(meta["initiator"], "claude")
        self.assertEqual((meta["checkpoint"], meta["cap"], meta["timeout_min"], meta["blind"]),
                         ("6", "10", "120", "false"))
        created = datetime.datetime.strptime(meta["created"], "%Y-%m-%dT%H:%M:%SZ")
        now = datetime.datetime.utcnow()
        self.assertLess(abs((now - created).total_seconds()), 120)
        self.assertEqual(body, "line one\nline two\n")

    def test_brief_front_matter_options(self):
        r = run("init", "--project", self.project, "--topic", "t", "--agent", "codex", "--mode", "brainstorm",
                "--timeout-min", "5", "--checkpoint", "3", "--cap", "4", "--blind", stdin="b\n")
        meta, _ = comms.parse_front_matter(read(os.path.join(r.stdout.strip(), "BRIEF.md")))
        self.assertEqual((meta["checkpoint"], meta["cap"], meta["timeout_min"], meta["blind"]),
                         ("3", "4", "5", "true"))

    def brief_of(self, *extra):
        r = run("init", "--project", self.project, "--topic", "t", "--agent", "a", *extra, stdin="b\n")
        self.assertEqual(r.returncode, 0, r.stderr)
        return comms.parse_front_matter(read(os.path.join(r.stdout.strip(), "BRIEF.md")))[0]

    def test_timeout_default_by_mode(self):
        for mode in ("review", "adversarial-analysis", "diagnosis", "shared-work"):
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
        r = run("init", "--project", self.project, "--topic", "t", "--agent", "a", "--mode", "review",
                "--blind", "--no-blind")
        self.assertEqual(r.returncode, 2)
        s = comms.init_session(self.project, "t", "a", "diagnosis", "b\n", warn=lambda line: None)
        comms.post(s, "b", "propose", 1, "joiner opens in a blind session")
        self.assertEqual(self.names(s), ["001-b.md"])

    def test_invalid_mode_and_agent_rejected(self):
        for extra in (["--agent", "a", "--mode", "Review!"], ["--agent", "A/b", "--mode", "review"],
                      ["--agent", "a", "--mode", "review", "--cap", "0"]):
            r = run("init", "--project", self.project, "--topic", "t", *extra)
            self.assertEqual(r.returncode, 2, extra)
            self.assertIn("error", r.stderr)
        self.assertFalse(os.path.exists(os.path.join(self.project, "cache")))

    @unittest.skipUnless(shutil.which("git"), "git not available")
    def test_git_warning_when_not_ignored(self):
        subprocess.run(["git", "init", "-q", self.project], check=True)
        r = run("init", "--project", self.project, "--topic", "one", "--agent", "a", "--mode", "review")
        self.assertEqual(r.returncode, 0)
        self.assertIn("not git-ignored", r.stderr)
        with open(os.path.join(self.project, ".gitignore"), "w") as f:
            f.write("cache/*\n")
        r = run("init", "--project", self.project, "--topic", "two", "--agent", "a", "--mode", "review")
        self.assertEqual(r.returncode, 0)
        self.assertEqual(r.stderr, "")

    def test_no_warning_outside_git(self):
        r = run("init", "--project", self.project, "--topic", "x", "--agent", "a", "--mode", "review")
        self.assertEqual((r.returncode, r.stderr), (0, ""))


class PostTests(Base):
    def test_numbering_and_front_matter(self):
        s = self.session()
        r = run("post", s, "--agent", "a", "--status", "propose", "--open", "3", stdin="first\n")
        self.assertEqual(r.returncode, 0, r.stderr)
        out = r.stdout.splitlines()
        self.assertEqual(out, [os.path.join(s, "001-a.md"), "verdict: continue"])
        meta, body = comms.parse_front_matter(read(out[0]))
        self.assertEqual(meta, {"from": "a", "round": "1", "status": "propose", "open": "3"})
        self.assertEqual(body, "first\n")
        comms.post(s, "b", "counter", 2, "second")
        p3 = comms.post(s, "a", "counter", 1, "third")
        self.assertEqual(self.names(s), ["001-a.md", "002-b.md", "003-a.md"])
        self.assertEqual(comms.parse_front_matter(read(os.path.join(s, "002-b.md")))[0]["round"], "1")
        self.assertEqual(comms.parse_front_matter(read(p3))[0]["round"], "2")
        self.assertTrue(read(os.path.join(s, "002-b.md")).endswith("second\n"))

    def test_60_line_limit(self):
        s = self.session()
        ok = "".join("line %d\n" % i for i in range(60))
        self.assertEqual(run("post", s, "--agent", "a", "--status", "propose", "--open", "1", stdin=ok).returncode, 0)
        long = ok + "line 61\n"
        r = run("post", s, "--agent", "b", "--status", "counter", "--open", "1", stdin=long)
        self.assertEqual(r.returncode, 2)
        self.assertIn("60", r.stderr)
        self.assertEqual(self.names(s), ["001-a.md"])
        self.assertEqual([n for n in os.listdir(s) if n.startswith(".tmp-")], [])

    def test_invalid_status_and_open(self):
        s = self.session()
        self.assertEqual(run("post", s, "--agent", "a", "--status", "maybe", "--open", "1").returncode, 2)
        self.assertEqual(run("post", s, "--agent", "a", "--status", "propose", "--open", "-1").returncode, 2)
        self.assertEqual(run("post", s, "--agent", "a", "--status", "propose", "--open", "x").returncode, 2)
        self.assertEqual(self.names(s), [])

    def test_turn_order(self):
        s = self.session()
        comms.post(s, "a", "propose", 2, "x")
        with self.assertRaises(comms.CommsError):
            comms.post(s, "a", "counter", 2, "again")
        r = run("post", s, "--agent", "a", "--status", "counter", "--open", "2", stdin="again")
        self.assertEqual(r.returncode, 2)
        self.assertIn("not your turn", r.stderr)
        self.assertEqual(len(r.stderr.strip().splitlines()), 1)
        comms.post(s, "b", "counter", 1, "y")
        comms.post(s, "a", "counter", 1, "z")
        self.assertEqual(self.names(s), ["001-a.md", "002-b.md", "003-a.md"])

    def test_non_blind_joiner_cannot_open(self):
        s = self.session(agent="a")
        with self.assertRaises(comms.CommsError):
            comms.post(s, "b", "propose", 1, "x")
        self.assertEqual(self.names(s), [])

    def test_blind_either_side_opens(self):
        s = self.session(agent="a", blind=True)
        comms.post(s, "b", "propose", 2, "independent view b")
        comms.post(s, "a", "propose", 3, "independent view a")
        self.assertEqual(self.names(s), ["001-b.md", "002-a.md"])
        with self.assertRaises(comms.CommsError):
            comms.post(s, "a", "counter", 1, "x")
        s2 = self.session(agent="a", blind=True)
        comms.post(s2, "a", "propose", 2, "x")
        with self.assertRaises(comms.CommsError):
            comms.post(s2, "a", "propose", 2, "x")

    def test_existing_file_never_overwritten(self):
        s = self.session()
        path = os.path.join(s, "001-a.md")
        comms.write_new(path, "original")
        with self.assertRaises(FileExistsError):
            comms.write_new(path, "replacement")
        self.assertEqual(read(path), "original")
        # A message file written by a writer that bypassed the lock: the post fails cleanly.
        real = comms.list_messages
        with mock.patch.object(comms, "list_messages", side_effect=lambda d: []):
            with self.assertRaises(comms.CommsError):
                comms.post(s, "a", "propose", 1, "new")
        self.assertEqual(read(path), "original")
        self.assertEqual(real(s)[0].path, path)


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
                results[i] = comms.post(s, agent, "propose", 1, "from %s\n" % agent)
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
                                       "--open", "1"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                      stderr=subprocess.PIPE, text=True) for a in ("a", "b", "a", "b")]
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
    def test_final_accept_agreed_and_change_breaks_agreement(self):
        s = self.session()
        self.seq(s, [2, 1])
        with self.assertRaises(comms.CommsError):
            comms.accept(s, "a")
        r = run("final", s, "--agent", "a", stdin="The result.\n")
        self.assertEqual(r.returncode, 0, r.stderr)
        msg = r.stdout.splitlines()[0]
        meta, body = comms.parse_front_matter(read(msg))
        self.assertEqual((meta["status"], meta["open"]), ("final", "0"))
        self.assertEqual(len(body.strip().splitlines()), 1)
        self.assertIn("FINAL.md", body)
        self.assertIn(sha("The result.\n"), body)
        self.assertEqual(read(os.path.join(s, "FINAL.md")), "The result.\n")

        self.assertEqual(read(os.path.join(s, "ACCEPT-a")).strip(), sha("The result.\n"))
        self.assertEqual(r.stdout.splitlines()[1], "verdict: continue")

        r = run("accept", s, "--agent", "b")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(read(os.path.join(s, "ACCEPT-b")).strip(), sha("The result.\n"))
        self.assertEqual(comms.parse_front_matter(read(r.stdout.splitlines()[0]))[0]["status"], "accept")
        self.assertEqual(r.stdout.splitlines()[1], "verdict: agreed")
        st = comms.status(s)
        self.assertEqual(st["verdict"], "agreed")
        self.assertTrue(st["accepts"]["a"]["matches"] and st["accepts"]["b"]["matches"])

    def test_revised_final_needs_the_other_sides_acceptance(self):
        s = self.session()
        self.seq(s, [2, 1])
        comms.final(s, "a", "First result.\n")
        comms.accept(s, "b")
        self.assertEqual(self.verdict(s), "agreed")
        comms.post(s, "a", "counter", 1, "one wording fix, please revise")
        comms.final(s, "b", "A changed result.\n")
        st = comms.status(s)
        self.assertNotEqual(st["verdict"], "agreed")
        self.assertEqual(st["final"]["sha256"], sha("A changed result.\n"))
        self.assertTrue(st["accepts"]["b"]["matches"])
        self.assertFalse(st["accepts"]["a"]["matches"])
        self.assertEqual(read(os.path.join(s, "ACCEPT-b")).strip(), sha("A changed result.\n"))
        comms.accept(s, "a")
        self.assertEqual(self.verdict(s), "agreed")

    def test_single_poster_never_agreed(self):
        s = self.session()
        comms.final(s, "a", "x\n")
        with open(os.path.join(s, "ACCEPT-a"), "w") as f:
            f.write(sha("x\n") + "\n")
        self.assertEqual(self.verdict(s), "continue")

    def test_final_and_accept_follow_turn_order(self):
        s = self.session()
        comms.post(s, "a", "propose", 1, "x")
        with self.assertRaises(comms.CommsError):
            comms.final(s, "a", "result\n")
        self.assertFalse(os.path.exists(os.path.join(s, "FINAL.md")))
        self.assertFalse(os.path.exists(os.path.join(s, "ACCEPT-a")))
        comms.final(s, "b", "result\n")
        with self.assertRaises(comms.CommsError):
            comms.accept(s, "b")
        self.assertEqual(self.names(s), ["001-a.md", "002-b.md"])

    def test_disagree(self):
        s = self.session()
        comms.post(s, "a", "propose", 4, "x")
        r = run("disagree", s, "--agent", "a", "--open", "3", stdin="We differ on X.\n")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(read(os.path.join(s, "DISAGREEMENT-a.md")), "We differ on X.\n")
        meta, body = comms.parse_front_matter(read(r.stdout.splitlines()[0]))
        self.assertEqual((meta["status"], meta["open"], meta["from"]), ("stop", "3", "a"))
        self.assertIn("DISAGREEMENT-a.md", body)
        comms.disagree(s, "a", "Updated.\n", 2)
        self.assertEqual(read(os.path.join(s, "DISAGREEMENT-a.md")), "Updated.\n")
        self.assertEqual(self.names(s), ["001-a.md", "002-a.md", "003-a.md"])
        self.assertEqual(run("disagree", s, "--agent", "b", stdin="x").returncode, 2)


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
        self.seq_more(s, 5, [3])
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
        self.seq_more(s, 5, [3])
        self.assertEqual(self.verdict(s), "cap")

    def test_cap_refuses_propose_allows_final_accept_stop(self):
        s = self.session(cap=2)
        self.seq(s, [5, 5, 4])
        self.assertEqual(self.verdict(s), "continue")
        r = run("post", s, "--agent", "b", "--status", "counter", "--open", "4", stdin="x")
        self.assertEqual(r.returncode, 0)
        self.assertEqual(r.stdout.splitlines()[1], "verdict: cap")
        for status in ("propose", "counter"):
            r = run("post", s, "--agent", "a", "--status", status, "--open", "1", stdin="x")
            self.assertEqual(r.returncode, 2)
            self.assertIn("cap", r.stderr)
        self.assertEqual(len(self.names(s)), 4)
        comms.final(s, "a", "result\n")
        comms.accept(s, "b")
        comms.accept(s, "a")
        self.assertEqual(self.verdict(s), "agreed")
        s2 = self.session(cap=2)
        self.seq(s2, [5, 5, 4, 4])
        comms.disagree(s2, "b", "No agreement.\n", 4)
        comms.post(s2, "a", "stop", 4, "stopping too")
        self.assertEqual(len(self.names(s2)), 6)

    def test_cap_holds_after_a_later_message(self):
        # Round cap completes; a posts final, opening round cap+1. b may still not counter.
        s = self.session(cap=2)
        self.seq(s, [5, 5, 4, 4])
        self.assertEqual(self.verdict(s), "cap")
        comms.final(s, "a", "result\n")
        self.assertEqual(self.verdict(s), "cap")
        for status in ("counter", "propose"):
            with self.assertRaises(comms.CommsError):
                comms.post(s, "b", status, 1, "one more round")
        self.assertEqual(len(self.names(s)), 5)
        comms.accept(s, "b")
        self.assertEqual(self.verdict(s), "agreed")
        s2 = self.session(cap=2)
        self.seq(s2, [5, 5, 4, 4])
        comms.post(s2, "a", "stop", 4, "stopping")
        with self.assertRaises(comms.CommsError):
            comms.post(s2, "b", "counter", 4, "x")
        comms.disagree(s2, "b", "No agreement.\n", 4)
        self.assertEqual(len(self.names(s2)), 6)

    def test_status_cli_text_and_json(self):
        s = self.session()
        self.seq(s, [3, 2, 1])
        comms.final(s, "b", "r\n")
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
        self.assertEqual(st["verdict"], "continue")

    def seq_more(self, s, start, opens):
        for i, n in enumerate(opens, start):
            comms.post(s, "a" if i % 2 == 0 else "b", "counter", n, "body %d\n" % i)


class WaitTests(Base):
    def test_returns_immediately(self):
        s = self.session()
        p = comms.post(s, "a", "propose", 1, "x")
        t0 = time.monotonic()
        r = run("wait", s, "--agent", "b", "--timeout", "10")
        self.assertEqual((r.returncode, r.stdout.strip()), (0, "message: " + p))
        self.assertLess(time.monotonic() - t0, 5)

    def test_returns_after_peer_posts(self):
        s = self.session()
        comms.post(s, "a", "propose", 1, "x")
        posted = []
        timer = threading.Timer(0.5, lambda: posted.append(comms.post(s, "b", "counter", 0, "y")))
        timer.start()
        self.addCleanup(timer.cancel)
        t0 = time.monotonic()
        found = comms.wait(s, "a", timeout=10)
        self.assertLess(time.monotonic() - t0, 5)
        timer.join()
        self.assertEqual(found, "message: " + posted[0])

    def test_returns_agreed(self):
        s = self.session()
        self.seq(s, [1])
        comms.final(s, "b", "r\n")
        comms.accept(s, "a")
        comms.accept(s, "b")
        r = run("wait", s, "--agent", "b", "--timeout", "5")
        self.assertEqual((r.returncode, r.stdout.strip()), (0, "agreed"))

    def test_timeout(self):
        s = self.session()
        comms.post(s, "a", "propose", 1, "x")
        t0 = time.monotonic()
        r = run("wait", s, "--agent", "a", "--timeout", "2")
        elapsed = time.monotonic() - t0
        self.assertEqual((r.returncode, r.stdout.strip()), (3, "timeout"))
        self.assertGreaterEqual(elapsed, 2)
        self.assertLess(elapsed, 10)


class ConfinementTests(Base):
    def test_session_without_brief_rejected(self):
        bare = os.path.join(self.project, "bare")
        os.mkdir(bare)
        for args, stdin in ((["post", bare, "--agent", "a", "--status", "propose", "--open", "1"], "x"),
                            (["final", bare, "--agent", "a"], "x"), (["accept", bare, "--agent", "a"], ""),
                            (["disagree", bare, "--agent", "a", "--open", "1"], "x"),
                            (["wait", bare, "--agent", "a", "--timeout", "0"], ""), (["status", bare], "")):
            r = run(*args, stdin=stdin)
            self.assertEqual(r.returncode, 2, args)
            self.assertIn("BRIEF.md", r.stderr)
        self.assertEqual(os.listdir(bare), [])
        self.assertEqual(run("status", os.path.join(self.project, "missing")).returncode, 2)

    def test_agent_with_slash_rejected(self):
        s = self.session()
        before = sorted(os.listdir(s))
        for agent in ("../x", "a/b", "A", "", "a.b"):
            for args in (["post", s, "--agent", agent, "--status", "propose", "--open", "1"],
                         ["disagree", s, "--agent", agent, "--open", "1"], ["accept", s, "--agent", agent]):
                r = run(*args, stdin="x")
                self.assertEqual(r.returncode, 2, (agent, args))
        self.assertEqual(sorted(os.listdir(s)), before)
        self.assertEqual(sorted(os.listdir(self.project)), ["cache"])

    def test_full_flow_writes_only_inside_session(self):
        s = self.session()
        self.seq(s, [2, 1])
        comms.final(s, "a", "r\n")
        comms.accept(s, "b")
        comms.accept(s, "a")
        comms.disagree(s, "b", "late note\n", 0)
        written = []
        for root, _, files in os.walk(self.project):
            written += [os.path.join(root, f) for f in files]
        self.assertTrue(all(os.path.dirname(p) == s for p in written), written)
        self.assertEqual([p for p in written if os.path.basename(p).startswith(".tmp-")], [])


if __name__ == "__main__":
    unittest.main()
