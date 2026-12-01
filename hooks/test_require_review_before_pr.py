#!/usr/bin/env python3
"""Tests for require-review-before-pr.py (stdlib unittest).

Run: python3 hooks/test_require_review_before_pr.py

Each test builds a real temporary git repo, invokes the hook as a subprocess
with a JSON payload on stdin, and asserts on markers written or on whether a
`deny` decision was emitted.
"""

import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
HOOK = os.path.join(HERE, "require-review-before-pr.py")
ENV_BYPASS = "KITCHEN_SINK_ALLOW_UNREVIEWED_PR"


def hook_env(**extra):
    env = {k: v for k, v in os.environ.items() if k != ENV_BYPASS}
    env.update(extra)
    return env


def run_hook(payload, env=None, raw=None):
    proc = subprocess.run(
        [sys.executable, HOOK],
        input=raw if raw is not None else json.dumps(payload),
        capture_output=True,
        text=True,
        env=env if env is not None else hook_env(),
    )
    return proc


def is_deny(proc):
    out = proc.stdout.strip()
    if not out:
        return False
    data = json.loads(out)
    return data["hookSpecificOutput"]["permissionDecision"] == "deny"


class RepoCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()  # honours $TMPDIR
        self.repo = os.path.join(self.tmp, "repo")
        os.mkdir(self.repo)
        self.git("init", "-q", "-b", "main")
        self.git("config", "user.name", "Test")
        self.git("config", "user.email", "test@example.com")
        self.git("config", "commit.gpgsign", "false")
        self.commit("one")
        self.git("checkout", "-q", "-b", "fix-123")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def git(self, *args, cwd=None):
        return subprocess.run(
            ["git", "-C", cwd or self.repo, *args],
            check=True, capture_output=True, text=True,
        ).stdout.strip()

    def commit(self, msg, cwd=None):
        self.git("commit", "-q", "--allow-empty", "-m", msg, cwd=cwd)

    def head(self, cwd=None):
        return self.git("rev-parse", "HEAD", cwd=cwd)

    def marker(self, sha=None):
        return os.path.join(
            self.repo, ".git", "kitchen-sink", "reviewed", sha or self.head()
        )

    def write(self, name, text):
        with open(os.path.join(self.repo, name), "w", encoding="utf-8") as fh:
            fh.write(text)

    def change(self, name, text, msg):
        self.write(name, text)
        self.git("add", name)
        self.commit(msg)

    def skill(self, name, cwd=None, args=None):
        tool_input = {"skill": name}
        if args is not None:
            tool_input["args"] = args
        return run_hook({
            "hook_event_name": "PostToolUse",
            "tool_name": "Skill",
            "tool_input": tool_input,
            "cwd": cwd or self.repo,
        })

    def prompt(self, text, cwd=None):
        return run_hook({
            "hook_event_name": "UserPromptSubmit",
            "prompt": text,
            "cwd": cwd or self.repo,
        })

    def bash(self, command, env=None, cwd=None):
        return run_hook({
            "hook_event_name": "PreToolUse",
            "tool_name": "Bash",
            "tool_input": {"command": command},
            "cwd": cwd or self.repo,
        }, env=env)


class Record(RepoCase):
    def test_skill_short_name_records(self):
        proc = self.skill("code-review-intense-flow")
        self.assertEqual(proc.stdout, "")
        self.assertTrue(os.path.isfile(self.marker()))

    def test_skill_namespaced_name_records(self):
        self.skill("kitchen-sink:code-review-intense-flow")
        self.assertTrue(os.path.isfile(self.marker()))

    def test_skill_leading_slash_records(self):
        self.skill("/code-review-intense-flow")
        self.assertTrue(os.path.isfile(self.marker()))

    def test_other_skill_records_nothing(self):
        for name in ("code-review-flow", "security-review",
                     "code-review-intense-flow-x"):
            self.skill(name)
        self.assertFalse(os.path.exists(self.marker()))

    def test_prompt_records_and_prints_nothing(self):
        for text in ("/code-review-intense-flow",
                     "  /kitchen-sink:code-review-intense-flow please"):
            if os.path.exists(self.marker()):
                os.remove(self.marker())
            proc = self.prompt(text)
            self.assertEqual(proc.returncode, 0)
            self.assertEqual(proc.stdout, "")
            self.assertTrue(os.path.isfile(self.marker()), text)

    def test_non_matching_prompt_records_nothing(self):
        for text in ("/code-review-intense-flowx", "/code-review-flow",
                     "please run /code-review-intense-flow", "hello"):
            proc = self.prompt(text)
            self.assertEqual(proc.stdout, "")
        self.assertFalse(os.path.exists(self.marker()))


class Gate(RepoCase):
    def test_denies_without_marker(self):
        for cmd in ("gh pr create --draft --title t --body b",
                    "gh pr ready",
                    "gh pr ready 42",
                    "git push -u origin fix-123 && gh pr create --draft",
                    "gh -R o/r pr create --fill",
                    "gh --repo=o/r pr ready"):
            proc = self.bash(cmd)
            self.assertTrue(is_deny(proc), cmd)
        self.assertIn(self.head(), self.bash("gh pr ready").stdout)

    def test_allows_with_marker(self):
        self.skill("code-review-intense-flow")
        self.assertFalse(is_deny(self.bash("gh pr create --draft")))
        self.assertFalse(is_deny(self.bash("gh pr ready")))

    def test_new_commit_after_marker_denies_again(self):
        self.skill("code-review-intense-flow")
        self.commit("review fix")
        self.assertTrue(is_deny(self.bash("gh pr create --draft")))

    def test_ready_undo_allowed(self):
        self.assertFalse(is_deny(self.bash("gh pr ready --undo")))
        self.assertFalse(is_deny(self.bash("gh pr ready 42 --undo")))

    def test_non_fix_branch_allowed(self):
        for branch in ("main", "fix-123-extra", "feature"):
            self.git("checkout", "-q", "-B", branch)
            self.assertFalse(is_deny(self.bash("gh pr create")), branch)

    def test_detached_head_allowed(self):
        self.git("checkout", "-q", "--detach")
        self.assertFalse(is_deny(self.bash("gh pr create")))

    def test_non_gated_commands_allowed(self):
        for cmd in ("git status", "gh pr view 3", "gh pr list",
                    "gh issue create --title t", "gh pr checks",
                    "gh pr created", 'echo "gh pr create"',
                    "echo 'gh pr create'", "git commit -m x"):
            self.assertFalse(is_deny(self.bash(cmd)), cmd)

    def test_unquoted_mention_false_positive_denied(self):
        # Documented accepted gap: unquoted mentions look like a real call.
        self.assertTrue(is_deny(self.bash("echo gh pr create")))

    def test_chained_commit_and_pr_denied_even_with_marker(self):
        self.skill("code-review-intense-flow")
        proc = self.bash('git commit -am x && git push && gh pr create --draft')
        self.assertTrue(is_deny(proc))
        self.assertIn("pre-commit SHA", proc.stdout)

    def test_commit_in_pr_body_not_chained(self):
        # #264: `git commit` in a heredoc or quoted body is data, not a commit.
        self.skill("code-review-intense-flow")
        for cmd in ("gh pr create --body \"$(cat <<'EOF'\nDon't && git commit\nEOF\n)\"",
                    'gh pr create --body "x && git commit -m y"'):
            self.assertFalse(is_deny(self.bash(cmd)), cmd)

    def test_commit_after_heredoc_still_chained(self):
        self.skill("code-review-intense-flow")
        for cmd in ("cat <<'EOF' >f\nx\nEOF\ngit add f && git commit -m y && gh pr create",
                    "cat <<-EOF >f\n\tx\n\tEOF\ngit add f && git commit -m y && gh pr create"):
            self.assertIn("pre-commit SHA", self.bash(cmd).stdout, cmd)

    def test_env_escape_hatch_allows(self):
        proc = self.bash("gh pr create", env=hook_env(**{ENV_BYPASS: "1"}))
        self.assertFalse(is_deny(proc))

    def test_env_escape_hatch_requires_exactly_one(self):
        proc = self.bash("gh pr create", env=hook_env(**{ENV_BYPASS: "true"}))
        self.assertTrue(is_deny(proc))

    def test_inline_env_prefix_does_not_bypass(self):
        self.assertTrue(is_deny(self.bash(f"{ENV_BYPASS}=1 gh pr create")))
        self.assertTrue(is_deny(self.bash(f"export {ENV_BYPASS}=1; gh pr create")))

    def test_worktree_shares_markers(self):
        wt = os.path.join(self.tmp, "wt")
        self.git("worktree", "add", "-q", "-b", "fix-456", wt)
        self.assertTrue(is_deny(self.bash("gh pr create", cwd=wt)))
        self.skill("code-review-intense-flow", cwd=wt)
        # Marker lands in the common dir, not the worktree's private git dir.
        self.assertTrue(os.path.isfile(self.marker(self.head(cwd=wt))))
        self.assertFalse(is_deny(self.bash("gh pr create", cwd=wt)))


class Rebase(RepoCase):
    """Patch-id fallback: a clean rebase keeps a reviewed diff reviewed."""

    def setUp(self):
        super().setUp()
        self.git("checkout", "-q", "main")
        self.change("shared.txt", "".join(f"line {i}\n" for i in range(20)), "base")
        self.git("checkout", "-q", "-B", "fix-123")
        self.change("feature.txt", "feature\n", "feature")
        self.skill("code-review-intense-flow")

    def advance_main(self, name, text):
        self.git("checkout", "-q", "main")
        self.change(name, text, "upstream")
        self.git("checkout", "-q", "fix-123")

    def test_records_patch_marker(self):
        pdir = os.path.join(self.repo, ".git", "kitchen-sink", "reviewed",
                            "patch", "fix-123")
        self.assertEqual(len(os.listdir(pdir)), 1)

    def test_identical_diff_on_other_branch_denied(self):
        self.git("checkout", "-q", "-b", "fix-456", "main")
        self.change("feature.txt", "feature\n", "same change, other issue")
        self.assertTrue(is_deny(self.bash("gh pr create --draft")))

    def test_non_fix_branch_records_no_patch_marker(self):
        self.git("checkout", "-q", "-b", "feature", "main")
        self.change("other.txt", "x\n", "feature work")
        self.skill("code-review-intense-flow")
        pdir = os.path.join(self.repo, ".git", "kitchen-sink", "reviewed", "patch")
        self.assertEqual(os.listdir(pdir), ["fix-123"])

    def test_clean_rebase_allowed(self):
        reviewed = self.head()
        self.advance_main("upstream.txt", "unrelated\n")
        self.git("rebase", "-q", "main")
        self.assertNotEqual(self.head(), reviewed)
        self.assertFalse(is_deny(self.bash("gh pr create --draft")))

    def test_squash_allowed(self):
        self.change("feature2.txt", "more\n", "feature 2")
        self.skill("code-review-intense-flow")
        self.git("reset", "-q", "--soft", "main")
        self.commit("squashed")
        self.assertFalse(is_deny(self.bash("gh pr create --draft")))

    def test_conflict_resolution_denied(self):
        self.change("shared.txt", "branch\n", "branch edit")
        self.skill("code-review-intense-flow")
        self.advance_main("shared.txt", "upstream\n")
        proc = subprocess.run(["git", "-C", self.repo, "rebase", "-q", "main"],
                              capture_output=True, text=True)
        self.assertNotEqual(proc.returncode, 0)
        self.write("shared.txt", "resolved\n")
        self.git("add", "shared.txt")
        self.git("-c", "core.editor=true", "rebase", "--continue")
        self.assertTrue(is_deny(self.bash("gh pr create --draft")))

    def test_new_change_after_rebase_denied(self):
        self.advance_main("upstream.txt", "unrelated\n")
        self.git("rebase", "-q", "main")
        self.change("feature.txt", "changed\n", "post-rebase edit")
        self.assertTrue(is_deny(self.bash("gh pr create --draft")))

    def test_origin_head_preferred_over_stale_local_main(self):
        # A remote whose default branch has moved on; local main is stale.
        remote = os.path.join(self.tmp, "remote.git")
        subprocess.run(["git", "clone", "-q", "--bare", self.repo, remote],
                       check=True, capture_output=True)
        self.git("remote", "add", "origin", remote)
        self.git("fetch", "-q", "origin")
        self.git("remote", "set-head", "origin", "main")
        reviewed = self.head()
        self.git("checkout", "-q", "-b", "upstream-work", "origin/main")
        self.change("upstream.txt", "unrelated\n", "upstream")
        self.git("push", "-q", "origin", "upstream-work:main")
        self.git("fetch", "-q", "origin")
        self.git("checkout", "-q", "fix-123")
        self.git("rebase", "-q", "origin/main")
        self.assertNotEqual(self.head(), reviewed)
        self.assertFalse(is_deny(self.bash("gh pr create --draft")))

    def test_no_base_ref_falls_back_to_sha_only(self):
        self.git("branch", "-q", "-m", "main", "trunk")
        self.change("feature.txt", "changed\n", "edit")
        self.assertTrue(is_deny(self.bash("gh pr create --draft")))


class Incremental(RepoCase):
    """A scope=<path> review of since..HEAD passes only when the chain reaches a full review."""

    def setUp(self):
        super().setUp()
        self.change("feature.txt", "feature\n", "feature")
        self.r = self.head()
        self.skill("code-review-intense-flow")
        self.change("fix.txt", "fix\n", "review fix")

    def scope(self, **data):
        path = os.path.join(self.repo, ".git", "kitchen-sink", "scope", "scope.json")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(data, fh)
        return path

    def incremental(self, since=None, head=None):
        path = self.scope(mode="incremental", since=since or self.r, head=head or self.head())
        self.skill("code-review-intense-flow", args=f"scope={path}")

    def tokens(self):
        with open(self.marker(), encoding="utf-8") as fh:
            return fh.read().split()

    def test_complete_chain_allows(self):
        self.incremental()
        self.assertEqual(self.tokens()[2:], ["incremental", self.r, "complete"])
        self.assertFalse(is_deny(self.bash("gh pr create --draft")))

    def test_chain_of_increments_allows(self):
        self.incremental()
        r2 = self.head()
        self.change("fix2.txt", "fix 2\n", "second fix")
        self.incremental(since=r2)
        self.assertFalse(is_deny(self.bash("gh pr create --draft")))

    def test_prompt_with_scope_records_incremental(self):
        path = self.scope(mode="incremental", since=self.r, head=self.head())
        self.prompt(f"/code-review-intense-flow scope={path}")
        self.assertEqual(self.tokens()[2:], ["incremental", self.r, "complete"])

    def test_unreviewed_since_denies(self):
        os.remove(self.marker(self.r))
        self.incremental()
        self.assertEqual(self.tokens()[-1], "partial")
        self.assertTrue(is_deny(self.bash("gh pr create --draft")))

    def test_partial_since_denies(self):
        with open(self.marker(self.r), "w", encoding="utf-8") as fh:
            fh.write(f"t skill incremental {'0' * 40} partial\n")
        self.incremental()
        self.assertTrue(is_deny(self.bash("gh pr create --draft")))

    def test_non_ancestor_since_denies(self):
        self.git("checkout", "-q", "-b", "side", "main")
        self.change("side.txt", "side\n", "side")
        side = self.head()
        self.skill("code-review-intense-flow")
        self.git("checkout", "-q", "fix-123")
        self.incremental(since=side)
        self.assertTrue(is_deny(self.bash("gh pr create --draft")))

    def test_stale_head_denies(self):
        self.incremental(head=self.r)
        self.assertTrue(is_deny(self.bash("gh pr create --draft")))

    def test_non_canonical_scope_path_denies(self):
        good = self.scope(mode="incremental", since=self.r, head=self.head())
        copy = os.path.join(self.tmp, "scope.json")
        shutil.copy(good, copy)
        for args in (f"scope={copy}", f"scope={self.tmp}/missing.json"):
            if os.path.exists(self.marker()):
                os.remove(self.marker())
            self.skill("code-review-intense-flow", args=args)
            self.assertEqual(self.tokens()[2:], ["partial"], args)
            self.assertTrue(is_deny(self.bash("gh pr create --draft")), args)

    def test_symlinked_canonical_scope_denies(self):
        good = self.scope(mode="incremental", since=self.r, head=self.head())
        elsewhere = os.path.join(self.tmp, "scope.json")
        shutil.move(good, elsewhere)
        os.symlink(elsewhere, good)
        self.skill("code-review-intense-flow", args=f"scope={good}")
        self.assertEqual(self.tokens()[2:], ["partial"])
        self.assertTrue(is_deny(self.bash("gh pr create --draft")))

    def test_unreadable_scope_denies(self):
        path = self.scope(mode="incremental", since=self.r, head=self.head())
        head = self.head()
        # A complete marker sits wherever each malformed since resolves; the SHA guard and the
        # merge-base check both reject these values. Pinned: an unverifiable since is recorded
        # as a bare "partial", with no "incremental <since>" tokens.
        reviewed = os.path.dirname(self.marker())
        for since in ("../x", self.r[:7], self.r.upper()):
            shutil.copy(self.marker(self.r), os.path.normpath(os.path.join(reviewed, since)))
        for text in ("not json{", "[]", '{"mode": "bogus"}',
                     json.dumps({"mode": "incremental", "since": "../x", "head": head}),
                     json.dumps({"mode": "incremental", "since": self.r[:7], "head": head}),
                     json.dumps({"mode": "incremental", "since": self.r.upper(), "head": head})):
            if os.path.exists(self.marker()):
                os.remove(self.marker())
            with open(path, "w", encoding="utf-8") as fh:
                fh.write(text)
            self.skill("code-review-intense-flow", args=f"scope={path}")
            self.assertEqual(self.tokens()[2:], ["partial"], text)
            self.assertTrue(is_deny(self.bash("gh pr create --draft")), text)

    def test_full_scope_records_full(self):
        path = self.scope(mode="full", reason="since is not an ancestor of HEAD")
        self.skill("code-review-intense-flow", args=f"scope={path}")
        self.assertEqual(len(self.tokens()), 2)
        self.assertFalse(is_deny(self.bash("gh pr create --draft")))

    def test_rebase_delta_scope_records_full(self):
        path = self.scope(mode="rebase-delta", old_head=self.r)
        self.skill("code-review-intense-flow", args=f"scope={path}")
        self.assertEqual(len(self.tokens()), 2)
        self.assertFalse(is_deny(self.bash("gh pr create --draft")))

    def test_malformed_marker_denies(self):
        with open(self.marker(), "w", encoding="utf-8") as fh:
            fh.write("garbage\n")
        self.assertTrue(is_deny(self.bash("gh pr create --draft")))

    def test_partial_never_downgrades_complete(self):
        self.skill("code-review-intense-flow")
        before = self.tokens()
        self.incremental(head=self.r)
        self.assertEqual(self.tokens(), before)
        self.assertFalse(is_deny(self.bash("gh pr create --draft")))

    def test_clean_rebase_after_complete_chain_allows(self):
        self.incremental()
        self.git("checkout", "-q", "main")
        self.change("upstream.txt", "unrelated\n", "upstream")
        self.git("checkout", "-q", "fix-123")
        self.git("rebase", "-q", "main")
        self.assertFalse(is_deny(self.bash("gh pr create --draft")))


class MarkerGrammar(unittest.TestCase):
    """complete(), which review_scope.py also loads, on well-formed and malformed markers."""

    def test_complete(self):
        spec = importlib.util.spec_from_file_location("require_review_before_pr", HOOK)
        hook = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(hook)
        sha = "a" * 40
        cases = {
            b"t skill\n": True,
            f"t skill incremental {sha} complete\n".encode(): True,
            f"t skill incremental {sha} partial\n".encode(): False,
            f"t skill incremental {sha}\n".encode(): False,
            b"t skill incremental complete\n": False,
            f"t skill other {sha} complete\n".encode(): False,
            f"t skill incremental {sha} complete extra\n".encode(): False,
            b"t skill partial\n": False,
            b"t\n": False,
            b"": False,
            b"t \xff\n": False,
        }
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "marker")
            for raw, want in cases.items():
                with open(path, "wb") as fh:
                    fh.write(raw)
                self.assertEqual(hook.complete(path), want, raw)
            self.assertFalse(hook.complete(os.path.join(tmp, "missing")))


class FailOpen(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_not_a_git_repo(self):
        env = hook_env(GIT_CEILING_DIRECTORIES=os.path.dirname(self.tmp))
        for payload in (
            {"hook_event_name": "PreToolUse", "tool_name": "Bash",
             "tool_input": {"command": "gh pr create"}, "cwd": self.tmp},
            {"hook_event_name": "PostToolUse", "tool_name": "Skill",
             "tool_input": {"skill": "code-review-intense-flow"}, "cwd": self.tmp},
            {"hook_event_name": "UserPromptSubmit",
             "prompt": "/code-review-intense-flow", "cwd": self.tmp},
        ):
            proc = run_hook(payload, env=env)
            self.assertEqual(proc.returncode, 0)
            self.assertEqual(proc.stdout, "")
            self.assertEqual(proc.stderr, "")

    def test_bad_json(self):
        for raw in ("not json{", "", "[]", "null"):
            proc = run_hook(None, raw=raw)
            self.assertEqual(proc.returncode, 0)
            self.assertEqual(proc.stdout, "")

    def test_missing_fields(self):
        for payload in (
            {},
            {"hook_event_name": "PreToolUse"},
            {"hook_event_name": "PreToolUse", "tool_input": {"command": "gh pr create"}},
            {"hook_event_name": "PreToolUse", "cwd": "/nonexistent/x",
             "tool_input": {"command": "gh pr create"}},
            {"hook_event_name": "PostToolUse", "cwd": self.tmp, "tool_input": None},
        ):
            proc = run_hook(payload)
            self.assertEqual(proc.returncode, 0)
            self.assertEqual(proc.stdout, "")


if __name__ == "__main__":
    unittest.main()
