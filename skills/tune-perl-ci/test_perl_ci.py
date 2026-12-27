#!/usr/bin/env python3
"""Tests for perl_ci.py (stdlib unittest + PyYAML).

Run: python3 skills/tune-perl-ci/test_perl_ci.py

Each test writes a workflow to a temp dir ($TMPDIR honoured) and checks what a
transform writes, or what verify, detect or summary report.
"""

import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import textwrap
import unittest
from contextlib import redirect_stderr, redirect_stdout

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import perl_ci  # noqa: E402

LINUX = """\
on:
  push:
  pull_request:
jobs:
  test:
    container:
      image: perldocker/perl-tester:${{ matrix.perl-version }}
    strategy:
      matrix:
        perl-version:
          - "5.10"
          - "5.34"
"""
MACOS = """\
on: [pull_request]
jobs:
  test:
    runs-on: ${{{{ matrix.os }}}}
    strategy:
      fail-fast: false
      matrix:
        os: {os}
        perl-version: {perls}
"""


class PerlCI(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.cwd = os.getcwd()
        os.chdir(self.tmp)  # transform writes only under the working directory
        self.path = "ci.yml"

    def tearDown(self):
        os.chdir(self.cwd)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def write(self, text, newline=None):
        with open(self.path, "w", encoding="utf-8", newline=newline) as fh:
            fh.write(textwrap.dedent(text))

    def read(self):
        with open(self.path, encoding="utf-8", newline="") as fh:
            return fh.read()

    def apply(self, n, text, branch="main"):
        """(verdict, file text after) for transform n on text."""
        self.write(text)
        return perl_ci.transform(self.path, n, branch), self.read()

    def cli(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = perl_ci.main(list(args))
        return code, out.getvalue(), err.getvalue()

    def verify(self, n, text, branch="main"):
        self.write(text)
        return perl_ci.verify(n, self.path, branch)

    def assert_idempotent(self, n, branch="main"):
        self.assertEqual(perl_ci.transform(self.path, n, branch)["action"], "unchanged")

    def git(self, *args):
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *args], check=True, capture_output=True)

    # detect

    def test_detect_lists_perl_yml_workflows_only(self):
        os.makedirs(".github/workflows")
        for name, body in [("a.yml", "uses: shogo82148/actions-setup-perl@x"), ("b.yaml", "perldocker/perl-tester"), ("c.yml", "uses: actions/setup-node@x")]:
            with open(f".github/workflows/{name}", "w") as fh:
                fh.write(body)
        self.assertEqual(perl_ci.detect(), [".github/workflows/a.yml"])

    def test_detect_file_that_is_not_perl_is_exit_2(self):
        self.write("jobs: {}\n")
        code, _, err = self.cli("detect", "--file", self.path)
        self.assertEqual(code, 2)
        self.assertIn("not a Perl workflow", err)

    # 1. fail-fast

    def test_1_inserts_and_flips_fail_fast(self):
        v, out = self.apply(1, LINUX + "  other:\n    strategy:\n      fail-fast: true\n      matrix:\n        os: [a]\n")
        self.assertEqual(v["action"], "edit")
        self.assertIn("    strategy:\n      fail-fast: false\n      matrix:\n        perl-version:", out)
        self.assertNotIn("true", out)
        self.assert_idempotent(1)

    def test_1_flow_strategy(self):
        _, out = self.apply(1, "jobs:\n  t:\n    strategy: {matrix: {os: [a]}}\n")
        self.assertIn("strategy: {fail-fast: false, matrix:", out)

    def test_1_leaves_strategy_without_matrix(self):
        v, _ = self.apply(1, "jobs:\n  t:\n    strategy:\n      max-parallel: 2\n")
        self.assertEqual(v["action"], "unchanged")

    # 2. extend perl-version

    def test_2_extends_container_job_block_list_with_double_quotes(self):
        _, out = self.apply(2, LINUX)
        self.assertIn('          - "5.34"\n          - "5.36"\n          - "5.38"\n          - "5.40"\n          - "5.42"\n          - "5.44"\n', out)
        self.assert_idempotent(2)

    def test_2_extends_flow_list_and_quotes_unquoted_entries(self):
        _, out = self.apply(2, MACOS.format(os="[macos-latest]", perls="[5.30, 5.36]"))
        self.assertIn('perl-version: [5.30, 5.36, "5.38", "5.40", "5.42", "5.44"]', out)

    def test_2_keeps_single_quotes_and_compares_numerically(self):
        _, out = self.apply(2, MACOS.format(os="[macos-latest]", perls="['5.36', '5.38', '5.40', '5.42']"))
        self.assertIn("        perl-version: ['5.36', '5.38', '5.40', '5.42', '5.44']\n", out)

    def test_2_targets_a_matrix_with_any_macos_entry(self):
        v, out = self.apply(2, MACOS.format(os="[ubuntu-latest, macos-latest]", perls='["5.34"]'))
        self.assertEqual(v["action"], "edit")
        self.assertIn('perl-version: ["5.34", "5.36", "5.38", "5.40", "5.42", "5.44"]\n', out)
        text = MACOS.format(os="[windows-latest]", perls='["5.34"]')
        v, out = self.apply(2, text)
        self.assertEqual((v["action"], out), ("unchanged", text))

    def test_2_skips_a_block_list_ending_in_a_non_scalar(self):
        text = MACOS.format(os="[macos-latest]", perls='\n          - "5.34"\n          - {v: "5.30"}')
        v, out = self.apply(2, text)
        self.assertEqual((v["action"], out), ("skip", text))
        self.assertIn("not a plain `- value` line", v["reason"])

    def test_2_warns_on_a_perl_version_expression(self):
        v, _ = self.apply(2, MACOS.format(os="[macos-latest]", perls="${{ fromJSON(inputs.perls) }}"))
        self.assertEqual(v["action"], "unchanged")
        self.assertEqual(v["warnings"], ["job `test`: perl-version is not a list; not extended"])

    # 3. container image

    def test_3_bumps_literal_tags_only(self):
        text = "jobs:\n  a:\n    container:\n      image: 'perldocker/perl-tester:5.34'\n  b:\n    container: perldocker/perl-tester:5.30\n"
        _, out = self.apply(3, text + LINUX.split("jobs:\n")[1])
        self.assertIn("image: 'perldocker/perl-tester:5.44'", out)
        self.assertIn("container: perldocker/perl-tester:5.44", out)
        self.assertIn("perl-tester:${{ matrix.perl-version }}", out)
        self.assert_idempotent(3)

    # 4. push branches

    def test_4_replaces_block_branches_and_keeps_pull_request(self):
        text = 'on:\n  push:\n    branches:\n      - "*"\n      - dev\n  pull_request:\n    branches: ["*"]\njobs: {}\n'
        _, out = self.apply(4, text)
        self.assertEqual(out, 'on:\n  push:\n    branches:\n      - main\n  pull_request:\n    branches: ["*"]\njobs: {}\n')
        self.assert_idempotent(4)

    def test_4_flow_branches_and_missing_branches(self):
        _, out = self.apply(4, "on:\n  push:\n    branches: ['*']\njobs: {}\n")
        self.assertIn("branches: [main]", out)
        _, out = self.apply(4, "on:\n  push:\n    types: [x]\njobs: {}\n", branch="trunk")
        self.assertIn("  push:\n    branches:\n      - trunk\n    types:", out)

    def test_4_empty_push_becomes_a_mapping(self):
        _, out = self.apply(4, LINUX)
        self.assertIn("  push:\n    branches:\n      - main\n  pull_request:\n", out)
        _, out = self.apply(4, "on:\n  push: ~\njobs: {}\n")
        self.assertEqual(out, "on:\n  push:\n    branches:\n      - main\njobs: {}\n")

    def test_4_skips(self):
        cases = {
            "on: push\n": "on: is a scalar or list",
            "on: [push, pull_request]\n": "on: is a scalar or list",
            "on:\n  push:\n    branches-ignore: [x]\n": "branches-ignore",
            "on:\n  push:\n    tags: ['v*']\n": "tags or paths without branches",
        }
        for on, reason in cases.items():
            v, out = self.apply(4, on + "jobs: {}\n")
            self.assertEqual(v["action"], "skip", on)
            self.assertIn(reason, v["reason"])
            self.assertEqual(out, on + "jobs: {}\n")
        for on in ("on: pull_request\n", "on:\n  workflow_dispatch:\n", "on: {push: {branches: [main]}}\n"):
            self.assertEqual(self.apply(4, on + "jobs: {}\n")[0]["action"], "unchanged")

    def test_4_skips_shapes_it_cannot_edit(self):
        cases = {
            "on: {push, pull_request}\n": "not followed by a colon",
            "on: {push: {branches: ['*']}}\n": "not a block mapping",
            "on:\n  push: {branches: ['*']}\n": "not a block mapping",
            "on:\n  push:\n    branches:\n": "empty or a mapping",
            "on:\n  push:\n    branches:\n      - [x]\n": "not a plain `- value` line",
            "on:\n  push:\n    branches: []\n": "empty or a mapping",
            "on:\n  push:\n    branches: {a: b}\n": "empty or a mapping",
        }
        for on, reason in cases.items():
            v, out = self.apply(4, on + "jobs: {}\n")
            self.assertEqual((v["action"], out), ("skip", on + "jobs: {}\n"), on)
            self.assertIn(reason, v["reason"])

    def test_4_leaves_branches_already_the_default(self):
        for on in ("on:\n  push:\n    branches:\n      - main\n", "on:\n  push:\n    branches: [main]\n"):
            v, out = self.apply(4, on + "jobs: {}\n")
            self.assertEqual((v["action"], out), ("unchanged", on + "jobs: {}\n"), on)
        _, out = self.apply(4, "on:\n  push:\n    branches: main\njobs: {}\n")  # a scalar is not a list, as verify 4 sees it
        self.assertIn("    branches: [main]\n", out)

    def test_4_quotes_a_branch_yaml_would_retype(self):
        _, out = self.apply(4, "on:\n  push:\njobs: {}\n", branch="true")
        self.assertIn('- "true"', out)

    def test_default_branch_resolution(self):
        self.git("init", "-q", "-b", "trunk")
        self.git("commit", "-q", "--allow-empty", "-m", "x")
        self.assertIsNone(perl_ci.default_branch())
        self.git("branch", "master")
        self.assertEqual(perl_ci.default_branch(), "master")
        self.git("update-ref", "refs/remotes/origin/dev", "HEAD")
        self.git("symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/dev")
        self.assertEqual(perl_ci.default_branch(), "dev")
        self.assertEqual(perl_ci.default_branch("given"), "given")

    def test_no_default_branch_skips_4_and_fails_verify_4(self):
        self.git("init", "-q", "-b", "trunk")
        v, _ = self.apply(4, LINUX, branch=None)
        self.assertEqual((v["action"], v["reason"]), ("skip", "no default branch found; left as is"))
        code, _, err = self.cli("verify", "4", self.path)
        self.assertEqual(code, 2)
        self.assertIn("no default branch", err)

    # 5. concurrency

    def test_5_inserts_after_the_on_block(self):
        _, out = self.apply(5, "name: x\non:\n  push:\n\njobs: {}\n")
        self.assertEqual(out, "name: x\non:\n  push:\n\nconcurrency:\n  group: ${{ github.workflow }}-${{ github.ref }}\n  cancel-in-progress: true\n\njobs: {}\n")
        self.assert_idempotent(5)

    def test_5_appends_when_on_is_the_last_key(self):
        appended = "\n\nconcurrency:\n  group: ${{ github.workflow }}-${{ github.ref }}\n  cancel-in-progress: true\n"
        for end in ("", "\n"):
            _, out = self.apply(5, "jobs: {}\non: push" + end)
            self.assertEqual(out, "jobs: {}\non: push" + appended, repr(end))
            self.assert_idempotent(5)

    def test_5_skips_a_flow_style_workflow(self):
        v, out = self.apply(5, "{on: push, jobs: {}}\n")
        self.assertEqual((v["action"], out), ("skip", "{on: push, jobs: {}}\n"))

    def test_5_leaves_existing_concurrency(self):
        v, _ = self.apply(5, "on: push\nconcurrency: ci\njobs: {}\n")
        self.assertEqual(v["action"], "skip")
        v, _ = self.apply(5, "on: push\nconcurrency:\n  group: g\n  cancel-in-progress: true\njobs: {}\n")
        self.assertEqual(v["action"], "unchanged")

    # 7. drop old Perls on macOS and Windows

    def test_7_trims_macos_only_block_and_flow_lists(self):
        _, out = self.apply(7, MACOS.format(os="[macos-latest]", perls="\n          - '5.22'\n          - '5.24'\n          - 5.8"))
        self.assertEqual(out, MACOS.format(os="[macos-latest]", perls="\n          - '5.24'"))
        self.assert_idempotent(7)
        _, out = self.apply(7, MACOS.format(os="[macos-latest]", perls="\n          - [5.10]\n          - '5.22'\n          - '5.24'"))
        self.assertEqual(out, MACOS.format(os="[macos-latest]", perls="\n          - [5.10]\n          - '5.24'"))
        _, out = self.apply(7, "jobs:\n  w:\n    runs-on: windows-latest\n    strategy:\n      matrix:\n        perl-version: [5.10, '5.30']\n")
        self.assertIn("perl-version: ['5.30']", out)

    def test_7_leaves_linux_and_warns_on_mixed_os(self):
        v, out = self.apply(7, LINUX)
        self.assertEqual(v["action"], "unchanged")
        v, out = self.apply(7, MACOS.format(os="[ubuntu-latest, macos-latest]", perls='["5.10", "5.30"]'))
        self.assertEqual(v["action"], "unchanged")
        self.assertEqual(v["warnings"], ["job `test`: matrix.os mixes OSes; perl-version not trimmed, use matrix.exclude: by hand"])

    def test_7_skips_a_job_left_with_no_perl(self):
        text = MACOS.format(os="[macos-latest]", perls='["5.10"]')
        v, out = self.apply(7, text)
        self.assertEqual(v["action"], "skip")
        self.assertEqual(out, text)

    def test_7_skips_an_entry_to_remove_that_is_not_a_plain_item_line(self):
        text = MACOS.format(os="[macos-latest]", perls="\n          -\n            5.22\n          - '5.30'")
        v, out = self.apply(7, text)
        self.assertEqual((v["action"], out), ("skip", text))
        self.assertIn("not a plain `- value` line", v["reason"])

    # Safety

    def test_aliases_refused_and_nothing_written(self):
        text = "x: &v [5.34]\njobs:\n  t:\n    runs-on: macos-14\n    strategy:\n      matrix:\n        perl-version: *v\n"
        self.write(text)
        code, out, err = self.cli("transform", "2", "--file", self.path)
        self.assertEqual((code, out), (2, ""))
        self.assertIn("aliases", err)
        self.assertEqual(self.read(), text)

    def test_unparseable_file_is_exit_2(self):
        self.write("jobs: [\n")
        for args in (["transform", "1", "--file", self.path], ["verify", "1", self.path]):
            code, _, err = self.cli(*args)
            self.assertEqual(code, 2)
            self.assertIn("ci.yml", err)

    def test_crlf_and_comments_preserved(self):
        self.write(LINUX.replace("          - \"5.34\"", '          - "5.34" # newest').replace("\n", "\r\n"), newline="")
        perl_ci.transform(self.path, 2, None)
        out = self.read()
        self.assertNotIn("\n", out.replace("\r\n", ""))
        self.assertIn('- "5.34" # newest\r\n          - "5.36"', out)

    def test_cli_transform_json(self):
        self.write(LINUX)
        code, out, _ = self.cli("transform", "1", "--file", self.path)
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out), {"file": self.path, "transform": 1, "action": "edit", "reason": None, "warnings": []})

    # verify

    def test_verify_rows(self):
        cpm = "- uses: perl-actions/setup-cpm@x\n        with:\n          version: compat\n      - run: cpm install -g {args}\n"
        cases = {
            1: ("jobs:\n  t:\n    strategy:\n      fail-fast: false\n      matrix: {}\n", "jobs:\n  t:\n    strategy:\n      matrix: {}\n", "lacks fail-fast: false"),
            2: (MACOS.format(os="[macos-14]", perls="[5.36, 5.38, 5.40, 5.42, 5.44]"), MACOS.format(os="[macos-14]", perls="[5.36]"), "perl-version lacks"),
            3: ("jobs:\n  t:\n    container: perldocker/perl-tester:5.44\n", "jobs:\n  t:\n    container: perldocker/perl-tester:5.42\n", "literal tag other than 5.44"),
            4: ("on:\n  push:\n    branches: [main]\njobs: {}\n", "on:\n  push:\n    branches: [main, dev]\njobs: {}\n", "not exactly the default branch"),
            5: ("concurrency:\n  group: g\n  cancel-in-progress: true\njobs: {}\n", "concurrency:\n  group: g\njobs: {}\n", "cancel-in-progress: true"),
            6: (
                "jobs:\n  t:\n    runs-on: macos-14\n    steps:\n      " + cpm.format(args="--with-test"),
                "jobs:\n  t:\n    runs-on: macos-14\n    steps:\n      " + cpm.format(args="--with-develop"),
                "passes --with-develop",
            ),
            7: (MACOS.format(os="[macos-14]", perls="[5.24]"), MACOS.format(os="[windows-2022]", perls="[5.22, 5.24]"), "below 5.24"),
        }
        for n, (good, bad, rule) in cases.items():
            self.assertEqual(self.verify(n, good), [], n)
            failures = self.verify(n, bad)
            self.assertEqual(len(failures), 1, n)
            self.assertIn(rule, failures[0])

    def test_verify_6_flags_leftover_and_unprepared_cpm_steps(self):
        text = "jobs:\n  t:\n    steps:\n      - uses: perl-actions/install-with-cpanm@v1\n      - run: cpm install\n"
        self.assertEqual(
            self.verify(6, text),
            [
                "`ci.yml`: job `t` steps[0]: install-with-cpm or install-with-cpanm step remains",
                "`ci.yml`: job `t` steps[1]: cpm install has no earlier setup-cpm step with version: compat",
            ],
        )

    def test_verify_6_needs_an_earlier_setup_not_an_adjacent_one(self):
        setup = "jobs:\n  t:\n    steps:\n      - uses: perl-actions/setup-cpm@x\n        with:\n          version: compat\n"
        self.assertEqual(self.verify(6, setup + "      - run: perl -v\n      - run: cpm install\n"), [])
        self.assertEqual(self.verify(6, setup + "      - run: cpm install -g\n      - run: |\n          cd sub\n          cpm install\n"), [])

    def test_verify_6_counts_only_a_line_starting_with_cpm_install(self):
        text = "jobs:\n  t:\n    runs-on: macos-14\n    steps:\n      - run: |\n          echo cpm install --with-develop\n          # cpm install\n"
        self.assertEqual(self.verify(6, text), [])

    def test_verify_6_failure_cases(self):
        setup = "      - uses: perl-actions/setup-cpm@x\n        with:\n          version: {v}\n"
        cases = {
            "jobs:\n  a:\n    steps:\n" + setup.format(v="compat") + "  b:\n    steps:\n      - run: cpm install\n": "job `b` steps[0]: cpm install has no earlier",
            "jobs:\n  t:\n    steps:\n      - run: cpm install\n" + setup.format(v="compat"): "cpm install has no earlier",
            "jobs:\n  t:\n    steps:\n" + setup.format(v="latest") + "      - run: cpm install\n": "cpm install has no earlier",
            "jobs:\n  t:\n    runs-on: macos-14\n    steps:\n" + setup.format(v="compat") + "      - run: |\n          cpm install -g \\\n            --with-develop\n": "passes --with-develop",
        }
        for text, rule in cases.items():
            failures = self.verify(6, text)
            self.assertEqual(len(failures), 1, text)
            self.assertIn(rule, failures[0])

    def test_verify_cli_exit_1_lists_failures(self):
        self.write("jobs:\n  t:\n    strategy:\n      matrix: {}\n")
        code, out, _ = self.cli("verify", "1", self.path)
        self.assertEqual((code, out), (1, "`ci.yml`: job `t`: strategy with a matrix lacks fail-fast: false\n"))

    # summary

    def test_summary_counts_commits_and_distinct_files(self):
        self.git("init", "-q")
        shas = []
        for files in (["a.yml"], ["a.yml", "dependabot.yml"]):
            for f in files:
                with open(f, "a") as fh:
                    fh.write("x\n")
            self.git("add", *files)
            self.git("commit", "-q", "-m", "x")
            shas.append(subprocess.run(["git", "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip())
        self.assertEqual(perl_ci.summary(shas), "Applied 2 transforms across 2 files in 2 commits")
        self.assertEqual(self.cli("summary", "0" * 40)[0], 2)

    def test_summary_rejects_an_option_as_a_sha(self):
        self.git("init", "-q")
        self.git("commit", "-q", "--allow-empty", "-m", "x")
        self.assertEqual(self.cli("summary", "--", "--output=out")[0], 2)
        self.assertFalse(os.path.exists("out"))

    # The SKILL.md worked example

    def test_worked_example(self):
        with open(os.path.join(HERE, "SKILL.md"), encoding="utf-8") as fh:
            skill = fh.read()
        before = re.search(r"## Worked Example.*?### Before\s+```yaml\n(.*?)```", skill, re.S)[1]
        self.write(before)
        for n in (1, 2, 3, 4, 5, 7):
            self.assertEqual(perl_ci.transform(self.path, n, "main")["action"], "edit", n)
        for n in (1, 2, 3, 4, 5, 7):
            self.assertEqual(perl_ci.verify(n, self.path, "main"), [], n)
            self.assertEqual(perl_ci.transform(self.path, n, "main")["action"], "unchanged", n)
        out = self.read()
        self.assertIn("    branches:\n      - main\n", out)
        self.assertEqual(out.count("perldocker/perl-tester:5.44"), 2)
        macos, linux = out.split("  test_macos:")[1], out.split("  test_linux:")[1].split("  test_macos:")[0]
        self.assertNotIn('"5.20"', macos)
        self.assertIn('"5.10"', linux)


if __name__ == "__main__":
    unittest.main()
