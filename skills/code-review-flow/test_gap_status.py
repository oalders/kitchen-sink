#!/usr/bin/env python3
"""Tests for gap_status.py (stdlib unittest).

Run: python3 skills/code-review-flow/test_gap_status.py
"""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

SCRIPT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "gap_status.py")


class GapStatusTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()  # honours $TMPDIR

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def results(self, *issues):
        path = os.path.join(self.tmp, f"search-{len(os.listdir(self.tmp))}.json")
        with open(path, "w", encoding="utf-8") as f:
            json.dump([{"number": n, "title": "t", "state": s} for n, s in issues], f)
        return path

    def run_script(self, matches, *files):
        args = [a for n in matches for a in ("--match", str(n))]
        return subprocess.run([sys.executable, SCRIPT, *args, *files],
                              capture_output=True, text=True)

    def status(self, matches, *files):
        proc = self.run_script(matches, *files)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return json.loads(proc.stdout)

    def test_open_match_beats_closed(self):
        f = self.results((3, "CLOSED"), (7, "OPEN"))
        self.assertEqual(self.status([3, 7], f), {"status": "tracked", "issues": [7]})

    def test_closed_only(self):
        f = self.results((3, "CLOSED"), (7, "OPEN"))
        self.assertEqual(self.status([3], f),
                         {"status": "previously-closed", "issues": [3]})

    def test_no_match_is_untracked(self):
        for f in (self.results((7, "OPEN")), self.results()):
            with self.subTest(f=f):
                self.assertEqual(self.status([], f),
                                 {"status": "untracked", "issues": []})

    def test_match_not_in_results_rejected(self):
        proc = self.run_script([99], self.results((7, "OPEN")))
        self.assertEqual(proc.returncode, 2)
        self.assertEqual(proc.stdout, "")

    def test_invalid_results_rejected(self):
        for name, text in [("missing", None), ("http", "HTTP 502"), ("dict", "{}"),
                           ("no-state", '[{"number": 1}]'),
                           ("bad-state", '[{"number": 1, "state": "weird"}]')]:
            with self.subTest(name=name):
                path = os.path.join(self.tmp, f"{name}.json")
                if text is not None:
                    with open(path, "w", encoding="utf-8") as f:
                        f.write(text)
                proc = self.run_script([], path)
                self.assertEqual(proc.returncode, 2)
                self.assertEqual(proc.stdout, "")

    def test_dedupes_across_files(self):
        a = self.results((7, "OPEN"))
        b = self.results((7, "OPEN"), (8, "CLOSED"))
        self.assertEqual(self.status([7, 7], a, b), {"status": "tracked", "issues": [7]})


if __name__ == "__main__":
    unittest.main()
