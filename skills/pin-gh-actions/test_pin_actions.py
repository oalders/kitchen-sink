#!/usr/bin/env python3
"""Tests for pin_actions.py (stdlib unittest + PyYAML), with a fake `gh api`.

Run: python3 skills/pin-gh-actions/test_pin_actions.py

Each test writes files to a temp dir ($TMPDIR honoured), runs from there, and
answers `gh api` from an in-memory model of each repository: a missing ref
fails with HTTP 422, a missing repository or release with HTTP 404.
"""

import contextlib
import io
import json
import os
import shutil
import sys
import tempfile
import unittest
from types import SimpleNamespace

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import pin_actions  # noqa: E402

A, B, C = "a" * 40, "b" * 40, "c" * 40


class FakeGh:
    """Stands in for subprocess.run; `repos` maps owner/repo to {tags, branches, release}."""

    def __init__(self, repos):
        self.repos = repos
        self.calls = []

    def __call__(self, argv, **_):
        self.calls.append(argv)
        path = next(a for a in argv if a.startswith("repos/"))
        _, owner, name, *rest = path.split("/")
        if owner == "broken":
            return SimpleNamespace(returncode=1, stdout="", stderr="gh: Server Error (HTTP 500)")
        repo = self.repos.get(f"{owner}/{name}")
        rest = "/".join(rest)
        if repo is None:
            return self.fail(404)
        if rest == "tags":
            return self.ok("".join(f"{n}\t{s}\n" for n, s in repo.get("tags", {}).items()))
        if rest == "releases/latest":
            return self.ok(repo["release"] + "\n") if repo.get("release") else self.fail(404)
        kind, ref = rest.split("/", 3)[2:]
        found = repo.get(kind, {}).get(ref)
        return self.ok(found + "\n") if found else self.fail(422)

    @staticmethod
    def ok(out):
        return SimpleNamespace(returncode=0, stdout=out, stderr="")

    @staticmethod
    def fail(status):
        return SimpleNamespace(returncode=1, stdout="", stderr=f"gh: Not Found (HTTP {status})")


REPOS = {
    "o/r": {
        "tags": {"v7": A, "v7.0.1": A, "v7.0": A, "v6.1.0": B, "z;x": C},
        "heads": {"main": B},
        "release": "v7",
    },
}


class PinActionsTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp)
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(tmp)

    def run_main(self, *argv, repos=REPOS, lines=()):
        with open("wf.yml", "w", encoding="utf-8") as fh:
            fh.writelines(f"      - uses: {ln}\n" for ln in lines)
        self.gh = FakeGh(repos)
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            code = pin_actions.main(list(argv), pin_actions.Resolver(self.gh))
        return code, [json.loads(line) for line in out.getvalue().splitlines()]

    def classify(self, *lines, repos=REPOS):
        code, recs = self.run_main("classify", "wf.yml", repos=repos, lines=lines)
        self.assertEqual(code, 0)
        return recs

    def test_pinned_with_moving_major_is_left(self):
        (rec,) = self.classify(f"o/r@{A} # v7")
        self.assertEqual(rec["kind"], "pinned")
        self.assertNotIn("replacement", rec)

    def test_sha_takes_most_specific_tag_on_its_commit(self):
        (bare, fork) = self.classify(f"o/r@{A}", f"o/r@{B} # v7.0.1")
        self.assertEqual((bare["kind"], bare["tag"]), ("sha", "v7.0.1"))
        self.assertEqual((fork["kind"], fork["sha"], fork["tag"]), ("sha", B, "v6.1.0"))

    def test_sha_whose_only_tag_fails_validation_is_reported(self):
        (rec,) = self.classify(f"o/r@{C}")
        self.assertEqual(rec["kind"], "sha")
        self.assertNotIn("replacement", rec)
        self.assertIn("report", rec)

    def test_tag_moving_major_becomes_specific_and_specific_tag_is_kept(self):
        major, partial = self.classify("o/r@v7", "o/r@v7.0")
        self.assertEqual((major["kind"], major["sha"], major["tag"]), ("tag", A, "v7.0.1"))
        self.assertEqual(partial["tag"], "v7.0.1")
        repos = {"o/r": {"tags": {"v2.1": A, "v2": A, "stable": A}}}
        kept, named = self.classify("o/r@v2.1", "o/r@stable", repos=repos)
        self.assertEqual((kept["tag"], named["tag"]), ("v2.1", "stable"))

    def test_equal_versions_tie_break_by_name(self):
        repos = {"o/r": {"tags": {"v1.2.3": A, "1.2.3": A, "v1": A}}}
        (rec,) = self.classify("o/r@v1", repos=repos)
        self.assertEqual(rec["tag"], "v1.2.3")

    def test_branch_targets_latest_release(self):
        (rec,) = self.classify("o/r@main")
        self.assertEqual((rec["kind"], rec["sha"], rec["tag"]), ("branch", A, "v7.0.1"))

    def test_branch_without_releases_takes_highest_semver_tag(self):
        tags = {"v1.9.0": A, "v1.10.0": B, "v2.0.0-rc1": C}
        repos = {"o/r": {"tags": tags, "heads": {"main": A}}}
        (rec,) = self.classify("o/r@main", repos=repos)
        self.assertEqual((rec["tag"], rec["sha"]), ("v1.10.0", B))

    def test_release_tag_name_failing_validation_is_reported(self):
        repos = {"o/r": {"tags": {"v1": A}, "heads": {"main": A}, "release": "v1;evil"}}
        (rec,) = self.classify("o/r@main", repos=repos)
        self.assertEqual(rec["kind"], "branch")
        self.assertNotIn("replacement", rec)
        self.assertIn("report", rec)

    def test_branch_with_no_release_or_semver_tag_is_reported(self):
        repos = {"o/r": {"tags": {"stable": A}, "heads": {"main": A}}}
        (rec,) = self.classify("o/r@main", repos=repos)
        self.assertEqual(rec["kind"], "branch")
        self.assertNotIn("replacement", rec)
        self.assertIn("no valid release", rec["report"])

    def test_missing_ref_and_missing_repo(self):
        (ref, repo, again) = self.classify("o/r@nope", "gone/r@v1", "gone/r@v1")
        self.assertEqual((ref["kind"], repo["kind"]), ("missing", "missing"))
        self.assertIn("neither a tag nor a branch", ref["report"])
        self.assertIn("repository does not exist", repo["report"])
        self.assertEqual(again["report"], repo["report"].replace(":2:", ":3:"))
        self.assertEqual(sum(c[2].startswith("repos/gone/") for c in self.gh.calls), 1)

    def test_reusable_workflow_path_is_classified_and_verified(self):
        repos = {"o/.github": {"tags": {"v1": A}}}
        (rec,) = self.classify("o/.github/.github/workflows/x.yml@v1", repos=repos)
        self.assertEqual(rec["replacement"], f"o/.github/.github/workflows/x.yml@{A} # v1")
        self.write_dependabot("github-actions")
        code, recs = self.run_main("verify", "wf.yml", repos=repos, lines=[rec["replacement"]])
        self.assertEqual((code, recs), (0, []))

    def test_invalid_emits_no_ref_text_and_calls_nothing(self):
        recs = self.classify("o/r@$(evil)", f"o/r@{A} # v1;evil", "o/r/../evil@v1", "o/../evil@v1", "o/r/./evil@v1")
        self.assertEqual([sorted(r) for r in recs], [["file", "kind", "line", "report"]] * 5)
        self.assertEqual({r["kind"] for r in recs}, {"invalid"})
        self.assertFalse(any("evil" in r["report"] for r in recs))
        self.assertEqual(self.gh.calls, [])

    def test_replacement_drops_quotes_and_keeps_path(self):
        (rec,) = self.classify('"o/r/sub/dir@v7"')
        self.assertEqual(rec["uses"], "o/r/sub/dir@v7")
        self.assertEqual(rec["replacement"], f"o/r/sub/dir@{A} # v7.0.1")

    def test_tag_listing_is_fetched_once(self):
        self.classify("o/r@v7", "o/r@v7", f"o/r@{A}")
        self.assertEqual(sum("repos/o/r/tags" in c for c in self.gh.calls), 1)
        self.assertIn(["gh", "api", "repos/o/r/commits/refs/tags/v7", "--jq", ".sha"], self.gh.calls)
        tags_call = ["gh", "api", "--paginate", "repos/o/r/tags", "--jq", ".[] | [.name, .commit.sha] | @tsv"]
        self.assertIn(tags_call, self.gh.calls)

    def test_gh_failure_exits_2_with_no_output(self):
        code, recs = self.run_main("classify", "wf.yml", lines=["o/r@v7", "broken/r@v1"])
        self.assertEqual((code, recs), (2, []))

    def test_gh_not_installed_is_a_gh_failure(self):
        def run(*_, **__):
            raise FileNotFoundError("gh")

        err = io.StringIO()
        with open("wf.yml", "w", encoding="utf-8") as fh:
            fh.write("- uses: o/r@v7\n")
        with contextlib.redirect_stderr(err):
            code = pin_actions.main(["classify", "wf.yml"], pin_actions.Resolver(run))
        self.assertEqual((code, err.getvalue()), (2, "pin_actions: gh api failed\n"))

    def write_dependabot(self, ecosystem, name="dependabot.yml"):
        os.makedirs(".github", exist_ok=True)
        with open(f".github/{name}", "w", encoding="utf-8") as fh:
            fh.write(f"version: 2\nupdates:\n  - package-ecosystem: {ecosystem}\n    directory: /\n")

    def test_verify(self):
        self.write_dependabot("github-actions")
        code, recs = self.run_main("verify", "wf.yml", lines=[f"o/r@{A} # v7.0.1"])
        self.assertEqual((code, recs), (0, []))
        lines = [f"o/r@{B} # v7.0.1", f"o/r@{A} # v1;evil", "o/r@v7"]
        code, recs = self.run_main("verify", "wf.yml", lines=lines)
        self.assertEqual(code, 1)
        self.assertEqual([r["line"] for r in recs], [1, 2, 3])
        for rec, word in zip(recs, ["does not resolve", "fails validation", "not pinned"]):
            self.assertIn(word, rec["report"])
        self.assertFalse(any("evil" in r["report"] for r in recs))

    def test_verify_requires_dependabot_github_actions_entry(self):
        self.write_dependabot("pip")
        code, recs = self.run_main("verify", "wf.yml", lines=[f"o/r@{A} # v7.0.1"])
        self.assertEqual((code, [(r["file"], r["line"]) for r in recs]), (1, [(".github/dependabot.yml", None)]))

    def test_verify_fails_without_dependabot_file(self):
        code, recs = self.run_main("verify", "wf.yml", lines=[f"o/r@{A} # v7.0.1"])
        self.assertEqual((code, [(r["file"], r["line"]) for r in recs]), (1, [(".github/dependabot.yml", None)]))

    def test_verify_accepts_dependabot_yaml_extension(self):
        self.write_dependabot("github-actions", name="dependabot.yaml")
        code, recs = self.run_main("verify", "wf.yml", lines=[f"o/r@{A} # v7.0.1"])
        self.assertEqual((code, recs), (0, []))

    def test_latest(self):
        code, recs = self.run_main("latest", "o/r")
        self.assertEqual((code, recs), (0, [{"repo": "o/r", "tag": "v7.0.1", "sha": A}]))


if __name__ == "__main__":
    unittest.main()
