"""Tests for skills/savepoint/scripts/savepoint_prep.py. Stdlib only, Python 3.9.

The script runs as a subprocess against temp directories. Git runs with the user's
global and system config switched off so a personal excludes file cannot change results.
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

SCRIPT = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                      "..", "skills", "savepoint", "scripts", "savepoint_prep.py"))
CANONICAL = ["AGENTS.md", "CLAUDE.md", "REQUIREMENTS.md", "DESIGN.md",
             "BACKLOG.md", "TESTS.md", "SECURITY.md", "JOURNAL.md"]
HAVE_GIT = shutil.which("git") is not None


class SavepointPrepTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="savepoint-test-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.dir = os.path.join(self.tmp, "proj")
        os.mkdir(self.dir)
        xdg = os.path.join(self.tmp, "xdg")
        os.mkdir(xdg)
        self.env = dict(os.environ, GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1",
                        XDG_CONFIG_HOME=xdg, GIT_CEILING_DIRECTORIES=self.tmp)

    def write(self, rel, text=""):
        path = os.path.join(self.dir, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            f.write(text)

    def run_script(self, *args, expect=0):
        r = subprocess.run([sys.executable, "-B", SCRIPT, "--project", self.dir] + list(args),
                           capture_output=True, text=True, env=self.env, timeout=30)
        self.assertEqual(r.returncode, expect, r.stderr)
        return json.loads(r.stdout) if expect == 0 else r

    def git_init(self):
        subprocess.run(["git", "init", "-q", self.dir], check=True, env=self.env)

    def test_not_a_project(self):
        out = self.run_script()
        self.assertFalse(out["is_project"])
        self.assertEqual(out["canonical"]["present"], [])
        self.assertEqual(out["canonical"]["missing"], CANONICAL)
        self.assertEqual(out["summaries"], [])
        self.assertIsNone(out["previous"])
        self.assertIsNone(out["next_file"])
        self.assertFalse(out["sessions_dir"]["exists"])
        self.assertRegex(out["utc"], r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")
        self.assertRegex(out["stamp"], r"^\d{4}-\d{2}-\d{2}-\d{4}$")
        self.assertEqual(out["project"], os.path.abspath(self.dir))

    def test_canonical_present_and_missing(self):
        for name in ["JOURNAL.md", "BACKLOG.md", "AGENTS.md", "RUNBOOK.md"]:
            self.write(name, "x\n")
        out = self.run_script()
        self.assertTrue(out["is_project"])
        self.assertEqual(out["canonical"]["present"], ["AGENTS.md", "BACKLOG.md", "JOURNAL.md"])
        self.assertEqual(out["canonical"]["missing"],
                         ["CLAUDE.md", "REQUIREMENTS.md", "DESIGN.md", "TESTS.md", "SECURITY.md"])
        self.assertEqual(out["optional_present"], ["RUNBOOK.md"])

    def test_newest_summary_and_front_matter(self):
        self.write("cache/sessions/2026-01-01-0900-old.md", "---\ndate: old\n---\n")
        self.write("cache/sessions/2026-03-02-1015-new-work.md",
                   "---\ndate: 2026-03-02T10:15:00Z\nproject: p\n"
                   "anchor: 2026-01-01-0900-old.md\nprevious: 2026-01-01-0900-old.md\n"
                   "chain: [2026-01-01-0900-old.md, 2026-03-02-1015-new-work.md]\n"
                   "open-threads: [retry logic, \"cf ticket\"]\n---\nbody\n")
        self.write("cache/sessions/notes.md", "not a summary")
        self.write("cache/sessions/2027-01-01-0000-Bad_Slug.md", "")
        out = self.run_script()
        self.assertTrue(out["sessions_dir"]["exists"])
        self.assertEqual(out["summaries"], ["2026-03-02-1015-new-work.md", "2026-01-01-0900-old.md"])
        prev = out["previous"]
        self.assertEqual(prev["file"], "2026-03-02-1015-new-work.md")
        self.assertEqual(prev["date"], "2026-03-02T10:15:00Z")
        self.assertEqual(prev["anchor"], "2026-01-01-0900-old.md")
        self.assertEqual(prev["chain"], ["2026-01-01-0900-old.md", "2026-03-02-1015-new-work.md"])
        self.assertEqual(prev["open-threads"], ["retry logic", "cf ticket"])

    def test_summaries_capped_at_ten(self):
        for i in range(12):
            self.write("cache/sessions/2026-01-%02d-0000-s.md" % (i + 1), "")
        out = self.run_script()
        self.assertEqual(len(out["summaries"]), 10)
        self.assertEqual(out["summaries"][0], "2026-01-12-0000-s.md")

    def test_missing_fields_and_empty_list(self):
        self.write("cache/sessions/2026-01-01-0000-a.md", "---\ndate: d\nchain: []\n---\n")
        prev = self.run_script()["previous"]
        self.assertEqual(prev["date"], "d")
        self.assertEqual(prev["chain"], [])
        for k in ["anchor", "previous", "open-threads"]:
            self.assertIsNone(prev[k])

    def test_no_or_malformed_front_matter(self):
        for body in ["just text\nchain: [a]\n", "---\ndate: d\nno closing fence\n", ""]:
            self.write("cache/sessions/2026-01-01-0000-a.md", body)
            prev = self.run_script()["previous"]
            self.assertEqual(prev["file"], "2026-01-01-0000-a.md")
            for k in ["date", "anchor", "previous", "chain", "open-threads"]:
                self.assertIsNone(prev[k], (body, k))

    def test_next_file_valid_slug(self):
        out = self.run_script("--slug", "mid-migration-2")
        self.assertEqual(out["next_file"], "cache/sessions/%s-mid-migration-2.md" % out["stamp"])
        self.assertFalse(out["next_file_exists"])

    def test_next_file_exists(self):
        stamp = self.run_script()["stamp"]
        self.write("cache/sessions/%s-x.md" % stamp, "")
        out = self.run_script("--slug", "x")
        if out["stamp"] == stamp:  # minute may have rolled over between runs
            self.assertTrue(out["next_file_exists"])

    def test_invalid_slug(self):
        for slug in ["Bad", "a_b", "-a", "a-", "a--b", "", "a/b"]:
            r = self.run_script("--slug", slug, expect=2)
            self.assertEqual(r.stdout, "")

    def test_invalid_project(self):
        r = subprocess.run([sys.executable, "-B", SCRIPT, "--project", os.path.join(self.dir, "nope")],
                           capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 2)

    def test_non_repo(self):
        g = self.run_script()["git"]
        self.assertFalse(g["is_repo"])
        self.assertIsNone(g["cache_ignored"])
        self.assertEqual(g["remotes"], [])
        self.assertEqual(g["dirty"], [])
        if HAVE_GIT:
            self.assertIsNone(g["error"])

    @unittest.skipUnless(HAVE_GIT, "git not available")
    def test_repo_with_cache_ignored(self):
        self.git_init()
        self.write(".gitignore", "cache/*\n")
        self.write("JOURNAL.md", "j\n")
        subprocess.run(["git", "-C", self.dir, "remote", "add", "origin", "https://example.invalid/r.git"],
                       check=True, env=self.env)
        g = self.run_script()["git"]
        self.assertTrue(g["is_repo"])
        self.assertEqual(os.path.realpath(g["toplevel"]), os.path.realpath(self.dir))
        self.assertIs(g["cache_ignored"], True)
        self.assertEqual(g["remotes"], ["origin"])
        self.assertIn("?? .gitignore", g["dirty"])
        self.assertIsNone(g["error"])

    @unittest.skipUnless(HAVE_GIT, "git not available")
    def test_repo_without_cache_ignored(self):
        self.git_init()
        for i in range(25):
            self.write("f%02d.txt" % i, "x")
        g = self.run_script()["git"]
        self.assertTrue(g["is_repo"])
        self.assertIs(g["cache_ignored"], False)
        self.assertEqual(g["remotes"], [])
        self.assertEqual(len(g["dirty"]), 20)

    @unittest.skipUnless(HAVE_GIT, "git not available")
    def test_git_failure_is_an_error_not_a_clean_tree(self):
        self.git_init()
        self.write("untracked.txt", "x")
        with open(os.path.join(self.dir, ".git", "index"), "w") as f:
            f.write("x")  # a corrupt index: git status exits non-zero
        st = subprocess.run(["git", "-C", self.dir, "status", "--porcelain"],
                            capture_output=True, text=True, env=self.env)
        if st.returncode == 0:
            self.skipTest("this git accepts the corrupt index")
        g = self.run_script()["git"]
        self.assertTrue(g["is_repo"])
        self.assertIsNone(g["dirty"])
        self.assertIsInstance(g["error"], str)
        self.assertRegex(g["error"], r"^[\w-]+ failed: \S")
        self.assertNotIn("\n", g["error"])

    def stamp_tie(self, zebra_date, alpha_date, zebra_mtime, alpha_mtime):
        for name, date, mtime in (("2026-11-26-1200-zebra.md", zebra_date, zebra_mtime),
                                  ("2026-11-26-1200-alpha.md", alpha_date, alpha_mtime)):
            self.write("cache/sessions/" + name, "---\ndate: %s\n---\n" % date if date else "")
            os.utime(os.path.join(self.dir, "cache", "sessions", name), (mtime, mtime))
        self.write("cache/sessions/2026-11-25-0900-older.md", "")
        return self.run_script()

    def test_same_stamp_ordered_by_front_matter_date(self):
        out = self.stamp_tie("2026-11-26T12:00:05Z", "2026-11-26T12:00:55Z", 2000000000, 1000000000)
        self.assertEqual(out["previous"]["file"], "2026-11-26-1200-alpha.md")
        self.assertEqual(out["summaries"], ["2026-11-26-1200-alpha.md", "2026-11-26-1200-zebra.md",
                                            "2026-11-25-0900-older.md"])

    def test_same_stamp_lenient_dates_with_offsets(self):
        # 14:00:30+02:00 is 12:00:30Z: earlier than alpha's 12:00:40 (no zone: UTC) despite the larger clock time
        out = self.stamp_tie("2026-11-26T14:00:30+02:00", "2026-11-26 12:00:40", 2000000000, 1000000000)
        self.assertEqual(out["previous"]["file"], "2026-11-26-1200-alpha.md")

    def test_same_stamp_without_dates_falls_back_to_mtime(self):
        out = self.stamp_tie(None, None, 1000000000, 2000000000)
        self.assertEqual(out["previous"]["file"], "2026-11-26-1200-alpha.md")
        out = self.stamp_tie(None, "not a date", 2000000000, 1000000000)
        self.assertEqual(out["previous"]["file"], "2026-11-26-1200-zebra.md")
        self.assertEqual(out["summaries"][2], "2026-11-25-0900-older.md")

    def snapshot(self):
        listing = {}
        for root, dirs, files in os.walk(self.dir):
            for name in dirs + files:
                path = os.path.join(root, name)
                st = os.lstat(path)
                listing[os.path.relpath(path, self.dir)] = (st.st_size, st.st_mtime_ns)
        return listing

    def test_changes_nothing(self):
        if HAVE_GIT:
            self.git_init()
            self.write(".gitignore", "other\n")
        self.write("JOURNAL.md", "j\n")
        self.write("cache/sessions/2026-01-01-0000-a.md", "---\ndate: d\n---\n")
        before = self.snapshot()
        self.run_script("--slug", "check")
        self.run_script()
        self.assertEqual(self.snapshot(), before)


if __name__ == "__main__":
    unittest.main()
