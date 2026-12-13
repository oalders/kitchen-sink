#!/usr/bin/env python3
"""Tests for gap_search.py (stdlib unittest).

Run: python3 skills/code-review-flow/test_gap_search.py
"""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

SCRIPT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "gap_search.py")

# Logs its argv as one JSON line, then answers as $FAKE_GH_OUT/$FAKE_GH_EXIT say.
FAKE_GH = """#!{python}
import json, os, sys
with open(os.environ["FAKE_GH_LOG"], "a", encoding="utf-8") as f:
    f.write(json.dumps(sys.argv[1:]) + "\\n")
sys.stdout.write(os.environ.get("FAKE_GH_OUT", '[{{"number": 7, "title": "t", "state": "OPEN"}}]'))
sys.exit(int(os.environ.get("FAKE_GH_EXIT", "0")))
"""


class GapSearchTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()  # honours $TMPDIR
        bin_dir = os.path.join(self.tmp, "bin")
        os.mkdir(bin_dir)
        gh = os.path.join(bin_dir, "gh")
        with open(gh, "w", encoding="utf-8") as f:
            f.write(FAKE_GH.format(python=sys.executable))
        os.chmod(gh, 0o755)
        self.log = os.path.join(self.tmp, "gh.log")
        self.env = dict(os.environ, PATH=bin_dir + os.pathsep + os.environ["PATH"],
                        FAKE_GH_LOG=self.log)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def run_script(self, text, **env):
        path = os.path.join(self.tmp, "queries")
        with open(path, "w", encoding="utf-8") as f:
            f.write(text)
        return subprocess.run([sys.executable, SCRIPT, path], capture_output=True,
                              text=True, env=dict(self.env, **env))

    def gh_calls(self):
        if not os.path.exists(self.log):
            return []
        with open(self.log, encoding="utf-8") as f:
            return [json.loads(line) for line in f]

    def test_query_is_one_argv_element(self):
        hostile = "it's; touch pwned $(id) `id`"
        proc = self.run_script(f"auth token leak\n{hostile}\n")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual([c[c.index("--search") + 1] for c in self.gh_calls()],
                         ["auth token leak", hostile])
        self.assertEqual(self.gh_calls()[0],
                         ["issue", "list", "--state", "all", "--search", "auth token leak",
                          "--json", "number,title,state", "--limit", "10"])
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "pwned")))

    def test_results_merged(self):
        proc = self.run_script("a\nb\n")
        self.assertEqual(json.loads(proc.stdout),
                         [{"number": 7, "title": "t", "state": "OPEN"}] * 2)

    def test_blank_lines_skipped(self):
        proc = self.run_script("\n  \na\n\n")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(len(self.gh_calls()), 1)

    def test_failures_exit_nonzero(self):
        for name, env in [("gh-fails", {"FAKE_GH_EXIT": "1"}),
                          ("not-json", {"FAKE_GH_OUT": "HTTP 502"}),
                          ("not-array", {"FAKE_GH_OUT": "{}"})]:
            with self.subTest(name=name):
                proc = self.run_script("a\n", **env)
                self.assertEqual(proc.returncode, 2)
                self.assertEqual(proc.stdout, "")

    def test_missing_queries_file(self):
        proc = subprocess.run([sys.executable, SCRIPT, os.path.join(self.tmp, "nope")],
                              capture_output=True, text=True, env=self.env)
        self.assertEqual(proc.returncode, 2)
        self.assertEqual(proc.stdout, "")


if __name__ == "__main__":
    unittest.main()
