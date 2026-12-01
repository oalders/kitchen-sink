#!/usr/bin/env python3
"""Tests for the suggest-review-after-commit PostToolUse hook.

Run: python3 hooks/test_suggest_review_after_commit.py
"""

import importlib.util
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout

_MOD_PATH = os.path.join(os.path.dirname(__file__), "suggest-review-after-commit.py")
_spec = importlib.util.spec_from_file_location("suggest_review", _MOD_PATH)
sr = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(sr)
GATE = os.path.join(os.path.dirname(__file__), "require-review-before-pr.py")


def ok(stdout="", stderr="", interrupted=False):
    return {"stdout": stdout, "stderr": stderr, "interrupted": interrupted}


class IsSuccessfulCommit(unittest.TestCase):
    def test_plain_commit(self):
        self.assertTrue(sr.is_successful_commit('git commit -m "x"', ok()))

    def test_commit_with_global_flags(self):
        self.assertTrue(sr.is_successful_commit('git -C /repo commit -m "x"', ok()))
        self.assertTrue(sr.is_successful_commit('git --no-pager commit -am "x"', ok()))

    def test_commit_in_compound_command(self):
        self.assertTrue(sr.is_successful_commit('git add -A && git commit -m "x"', ok()))
        self.assertTrue(sr.is_successful_commit('git add . ; git commit -m "x"', ok()))

    def test_non_commit_commands_silent(self):
        for cmd in [
            "git status",
            "git diff HEAD~1 --name-only",
            "git log --oneline",
            "top -l 2 -o cpu",
            "iostat -d -w 1",
            'echo "run git commit later"',
            "gh issue view 3739",
        ]:
            self.assertFalse(sr.is_successful_commit(cmd, ok()), cmd)

    def test_commit_help_and_dry_run_skipped(self):
        self.assertFalse(sr.is_successful_commit("git commit --help", ok()))
        self.assertFalse(sr.is_successful_commit("git commit -h", ok()))
        self.assertFalse(sr.is_successful_commit('git commit --dry-run', ok()))

    def test_commit_tree_not_matched(self):
        self.assertFalse(sr.is_successful_commit("git commit-tree abc123", ok()))

    def test_failed_commit_skipped(self):
        self.assertFalse(
            sr.is_successful_commit('git commit -m "x"', ok(stdout="nothing to commit, working tree clean"))
        )
        self.assertFalse(
            sr.is_successful_commit('git commit -m "x"', ok(stderr="error: pathspec did not match"))
        )
        self.assertFalse(
            sr.is_successful_commit('git commit -m "x"', ok(stderr="fatal: not a git repository"))
        )

    def test_interrupted_commit_skipped(self):
        self.assertFalse(sr.is_successful_commit('git commit -m "x"', ok(interrupted=True)))

    def test_string_response_supported(self):
        self.assertTrue(sr.is_successful_commit('git commit -m "x"', "[main abc123] x"))
        self.assertFalse(sr.is_successful_commit('git commit -m "x"', "nothing to commit"))

    def test_empty_command(self):
        self.assertFalse(sr.is_successful_commit("", ok()))
        self.assertFalse(sr.is_successful_commit(None, ok()))

    def test_commit_in_data_text_skipped(self):
        # #264: `git commit` inside a heredoc body or a quoted string is data.
        heredoc = ("gh issue create --title t --body \"$(cat <<'EOF'\n"
                   "Don't say \"done\" && git commit -m x\nEOF\n)\"")
        self.assertFalse(sr.is_successful_commit(heredoc, ok()))
        self.assertFalse(sr.is_successful_commit('gh pr create --body "x ; git commit y"', ok()))

    def test_commit_after_stripped_data_detected(self):
        msg = "git add f && git commit -m \"$(cat <<'EOF'\nmsg\nEOF\n)\""
        self.assertTrue(sr.is_successful_commit(msg, ok()))
        self.assertTrue(sr.is_successful_commit("# don't\ngit add x && git commit -m m", ok()))


class MainOutput(unittest.TestCase):
    def _run(self, payload):
        stdin = io.StringIO(json.dumps(payload))
        out = io.StringIO()
        old = sr.sys.stdin
        sr.sys.stdin = stdin
        try:
            with redirect_stdout(out):
                rc = sr.main()
        finally:
            sr.sys.stdin = old
        return rc, out.getvalue()

    def test_silent_on_non_commit(self):
        rc, out = self._run(
            {"tool_input": {"command": "top -l 2"}, "tool_response": ok()}
        )
        self.assertEqual(rc, 0)
        self.assertEqual(out, "")

    def test_emits_context_on_commit(self):
        rc, out = self._run(
            {"tool_input": {"command": 'git commit -m "x"'}, "tool_response": ok(stdout="[main abc] x")}
        )
        self.assertEqual(rc, 0)
        data = json.loads(out)
        self.assertEqual(data["hookSpecificOutput"]["hookEventName"], "PostToolUse")
        self.assertIn("AskUserQuestion", data["hookSpecificOutput"]["additionalContext"])

    def test_generic_menu_lists_intense_flow_first(self):
        rc, out = self._run(
            {"tool_input": {"command": 'git commit -m "x"'}, "tool_response": ok()}
        )
        ctx = json.loads(out)["hookSpecificOutput"]["additionalContext"]
        self.assertIn("/code-review-intense-flow", ctx)
        self.assertLess(ctx.index("/code-review-intense-flow"), ctx.index("/frontend-review"))

    def _repo_on(self, branch):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        for args in (
            ["init", "-q", "-b", "main"],
            ["config", "user.name", "Test"],
            ["config", "user.email", "test@example.com"],
            ["config", "commit.gpgsign", "false"],
            ["commit", "-q", "--allow-empty", "-m", "one"],
            ["checkout", "-q", "-B", branch],
        ):
            subprocess.run(["git", "-C", tmp, *args], check=True, capture_output=True)
        return tmp

    def _ctx_in(self, cwd):
        rc, out = self._run(
            {"tool_input": {"command": 'git commit -m "x"'}, "tool_response": ok(), "cwd": cwd}
        )
        self.assertEqual(rc, 0)
        return json.loads(out)["hookSpecificOutput"]["additionalContext"]

    def test_fix_branch_points_only_at_intense_flow(self):
        ctx = self._ctx_in(self._repo_on("fix-123"))
        self.assertIn("/code-review-intense-flow", ctx)
        self.assertIn("require-review-before-pr", ctx)
        self.assertNotIn("AskUserQuestion", ctx)
        self.assertNotIn("/frontend-review", ctx)

    def _reviewed_then_squashed(self, extra):
        """fix-123 with two commits reviewed by the gate hook, then squashed (adding `extra`)."""
        repo = self._repo_on("fix-123")
        for name in ("a.txt", "b.txt"):
            with open(os.path.join(repo, name), "w", encoding="utf-8") as fh:
                fh.write("x\n")
            subprocess.run(["git", "-C", repo, "add", name], check=True)
            subprocess.run(["git", "-C", repo, "commit", "-q", "-m", name], check=True)
        subprocess.run([sys.executable, GATE], check=True, text=True, input=json.dumps({
            "hook_event_name": "PostToolUse", "tool_name": "Skill",
            "tool_input": {"skill": "code-review-intense-flow"}, "cwd": repo,
        }))
        if extra:
            with open(os.path.join(repo, "c.txt"), "w", encoding="utf-8") as fh:
                fh.write("y\n")
            subprocess.run(["git", "-C", repo, "add", "c.txt"], check=True)
        subprocess.run(["git", "-C", repo, "reset", "-q", "--soft", "main"], check=True)
        subprocess.run(["git", "-C", repo, "commit", "-q", "-m", "squashed"], check=True)
        return repo

    def test_fix_branch_silent_after_reviewed_squash(self):
        rc, out = self._run({"tool_input": {"command": 'git commit -m "x"'}, "tool_response": ok(),
                             "cwd": self._reviewed_then_squashed(extra=False)})
        self.assertEqual((rc, out), (0, ""))

    def test_fix_branch_squash_changing_diff_still_suggests(self):
        ctx = self._ctx_in(self._reviewed_then_squashed(extra=True))
        self.assertIn("/code-review-intense-flow", ctx)

    def test_fix_branch_suggests_when_diff_check_raises(self):
        def boom(cwd, branch):
            raise RuntimeError("boom")

        self.addCleanup(setattr, sr, "diff_reviewed", sr.diff_reviewed)
        sr.diff_reviewed = boom
        self.assertEqual(self._ctx_in(self._repo_on("fix-123")), sr.FIX_BRANCH_SUGGESTION)

    def test_non_fix_branch_gets_menu(self):
        for branch in ("main", "fix-123-extra"):
            ctx = self._ctx_in(self._repo_on(branch))
            self.assertIn("AskUserQuestion", ctx, branch)

    def test_unknown_branch_falls_back_to_menu(self):
        ctx = self._ctx_in("/nonexistent/dir")
        self.assertIn("AskUserQuestion", ctx)

    def test_bad_json_fails_silent(self):
        sr.sys.stdin = io.StringIO("not json{")
        out = io.StringIO()
        with redirect_stdout(out):
            rc = sr.main()
        self.assertEqual(rc, 0)
        self.assertEqual(out.getvalue(), "")


if __name__ == "__main__":
    unittest.main()
