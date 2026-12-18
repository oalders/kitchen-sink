#!/usr/bin/env python3
"""Classify, verify and look up SHA pins for GitHub Actions `uses:` refs.

  pin_actions.py classify FILE...
  pin_actions.py verify FILE...
  pin_actions.py latest OWNER/REPO

Prints JSON Lines, one object per line. Run from the repository root. In-scope
lines are `uses: owner/repo[/path]@ref`, quoted or not; `./` and `docker://`
refs are skipped. Every `report` is built from the file path, the line number
and fixed wording, never from the ref, comment or any `gh api` output.

classify: one record {file, line, kind} per in-scope line, where `kind` is
  invalid  the owner/repo, a path segment, the ref or the `# <tag>` comment of
           a SHA ref fails validation; the record carries only `report`.
  pinned   `@<40-hex> # <tag>` and <tag> resolves to that SHA: leave it.
  sha      a 40-hex ref with no comment, or one whose tag doesn't resolve to it.
  tag      the ref is a tag.
  branch   the ref is not a tag but is a branch; the target is the latest
           release (or, with no releases, the highest semver tag).
  missing  neither a tag nor a branch, or the repository does not exist.
Every record but `invalid` has `uses`, the current value without quotes. A
`sha`, `tag` or `branch` record has either `sha`, `tag` and `replacement`, or a
`report`, and `missing` always has a `report`. `replacement` is
`owner/repo[/path]@<sha> # <tag>`: it replaces the `uses:` value and any
trailing comment, dropping quotes. The tag is the most specific one on the
commit: a given tag is kept unless a semver-shaped (`v?N(.N)*`) tag on the same
commit has more components; with no given tag, semver-shaped tags win, then the
name decides.

verify: one record {file, line, report} per failure, nothing else. A line fails
unless it is `@<40-hex> # <tag>` with <tag> resolving to that SHA; resolving by
tag, not by SHA, catches fork-only commits. `.github/dependabot.yml` (or
`.yaml`) fails (`line` null) unless it has an `updates` entry with
`package-ecosystem: github-actions`.

latest: {repo, tag, sha} for the latest release, chosen and narrowed as for
`branch`, or {report}.

Exit 0 when done (classify and latest reports don't fail); verify exits 1 when
it printed a failure. Exit 2, with one fixed line on stderr and no stdout, on
bad arguments, when a file can't be read or parsed, or when `gh api` fails other
than with HTTP 404/422.
"""

import json
import os
import re
import subprocess
import sys

import yaml

# Anchored at line start so prose such as "`uses:` at job level" is ignored.
USES = re.compile(r"^\s*(?:-\s+)?uses:\s*([^\s#]+)(.*)$")
QUOTED = re.compile(r"""^(["'])(.*)\1$""")
PINNED = re.compile(r"@[0-9a-f]{40}$")
VERSION_COMMENT = re.compile(r"^\s+#\s*(\S+)")
SHA = re.compile(r"^[0-9a-f]{40}$")
# A repo name or path segment may start with `.` (`org/.github`, `.github/workflows`)
# but may not be `.` or `..`, which would walk the `gh api` path.
NAME = r"(?!\.\.?$)[A-Za-z0-9_.-]+"
REPO = re.compile(rf"^[A-Za-z0-9_-][A-Za-z0-9_.-]*/{NAME}$")
SEGMENT = re.compile(rf"^{NAME}$")
TAG = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+-]*(/[A-Za-z0-9][A-Za-z0-9._+-]*)*$")
SEMVER = re.compile(r"^v?[0-9]+(\.[0-9]+)*$")
DEPENDABOT = (".github/dependabot.yml", ".github/dependabot.yaml")


class Invalid(Exception):
    """A value failed validation before reaching a `gh api` path."""


class RepoMissing(Exception):
    """`gh api` answered HTTP 404 for the repository."""


class GhError(Exception):
    """`gh api` failed for any other reason."""


def uses_lines(path):
    """Yield (lineno, value, comment_tag or None) for each in-scope `uses:` line."""
    with open(path, encoding="utf-8") as fh:
        for lineno, line in enumerate(fh, 1):
            m = USES.match(line)
            if not m:
                continue
            value = m.group(1)
            q = QUOTED.match(value)
            if q:
                value = q.group(2)
            if value.startswith(("./", "docker://")):
                continue
            c = VERSION_COMMENT.match(m.group(2))
            yield lineno, value, c.group(1) if c else None


def pinned_shape(value, comment):
    return bool(PINNED.search(value)) and comment is not None


def split_uses(value):
    """Return (repo, path, ref); raise Invalid when a path segment is malformed."""
    left, at, ref = value.rpartition("@")
    parts = left.split("/")
    if not at or len(parts) < 2 or not all(SEGMENT.match(p) for p in parts[2:]):
        raise Invalid
    return "/".join(parts[:2]), "".join("/" + p for p in parts[2:]), ref


def check_repo(repo):
    if not REPO.match(repo):
        raise Invalid


def check_tag(tag):
    if not TAG.match(tag) or ".." in tag:
        raise Invalid


def semver(name):
    return tuple(int(x) for x in name.lstrip("v").split(".")) if SEMVER.match(name) else None


def specificity(name):
    v = semver(name)
    return (1, len(v), v, name) if v else (0, 0, (), name)


def most_specific(names, given=None):
    """The tag to comment with, among `names` on one commit; None when there is none."""
    if given is None:
        return max(names, key=specificity, default=None)
    g = semver(given)
    longer = [n for n in names if g and semver(n) and len(semver(n)) > len(g)]
    return max(longer, key=specificity, default=given)


class Resolver:
    """Wraps `gh api`, memoised per run; validates every value it puts in a path."""

    def __init__(self, run=subprocess.run):
        self.run = run
        self.cache = {}

    def _api(self, *args):
        """Return stdout, or None on HTTP 422; raise RepoMissing on 404, else GhError."""
        if args not in self.cache:
            try:
                p = self.run(["gh", "api", *args], capture_output=True, text=True)
            except OSError as e:  # gh missing or not executable, not a file read
                raise GhError from e
            if p.returncode == 0:
                self.cache[args] = p.stdout
            elif "(HTTP 422)" in p.stderr:
                self.cache[args] = None
            elif "(HTTP 404)" in p.stderr:
                self.cache[args] = RepoMissing
            else:
                raise GhError
        if self.cache[args] is RepoMissing:
            raise RepoMissing
        return self.cache[args]

    def tag_sha(self, repo, tag):
        check_repo(repo)
        check_tag(tag)
        out = self._api(f"repos/{repo}/commits/refs/tags/{tag}", "--jq", ".sha")
        if out is None:
            return None
        if not SHA.match(out.strip()):
            raise GhError
        return out.strip()

    def branch_exists(self, repo, ref):
        check_repo(repo)
        check_tag(ref)
        return self._api(f"repos/{repo}/commits/refs/heads/{ref}", "--jq", ".sha") is not None

    def latest_release(self, repo):
        """The latest release's tag name, or None when the repo has no releases."""
        check_repo(repo)
        try:
            out = self._api(f"repos/{repo}/releases/latest", "--jq", ".tag_name")
        except RepoMissing:
            return None
        return out.strip() if out is not None else None

    def tags(self, repo):
        """[(name, sha)] for every tag whose name and SHA pass validation."""
        check_repo(repo)
        out = self._api("--paginate", f"repos/{repo}/tags", "--jq", ".[] | [.name, .commit.sha] | @tsv") or ""
        pairs = (line.split("\t") for line in out.splitlines())
        return [(p[0], p[1]) for p in pairs if len(p) == 2 and TAG.match(p[0]) and ".." not in p[0] and SHA.match(p[1])]


def tags_on(resolver, repo, sha):
    return [n for n, s in resolver.tags(repo) if s == sha]


def latest_target(resolver, repo):
    """(tag, sha) of the latest release narrowed to its most specific tag; Invalid if none."""
    tag = resolver.latest_release(repo)
    if tag is None:
        tag = max((n for n, _ in resolver.tags(repo) if semver(n)), key=lambda n: (semver(n), n), default=None)
        if tag is None:
            raise Invalid
    sha = resolver.tag_sha(repo, tag)  # validates a release's tag_name
    if sha is None:
        raise Invalid
    return most_specific(tags_on(resolver, repo, sha), tag), sha


def classify_line(resolver, file, lineno, value, comment):
    where = f"{file}:{lineno}"
    rec = {"file": file, "line": lineno}
    try:
        repo, path, ref = split_uses(value)
        check_repo(repo)
        check_tag(ref)
        if SHA.match(ref) and comment is not None:
            check_tag(comment)
    except Invalid:
        return {**rec, "kind": "invalid", "report": f"{where}: the ref or its # comment fails validation; left unchanged"}
    rec["uses"] = value
    try:
        if SHA.match(ref):
            if comment is not None and resolver.tag_sha(repo, comment) == ref:
                return {**rec, "kind": "pinned"}
            rec["kind"] = "sha"
            sha, tag = ref, most_specific(tags_on(resolver, repo, ref))
            if tag is None:
                return {**rec, "report": f"{where}: no tag points at the pinned commit; left unchanged"}
        else:
            sha = resolver.tag_sha(repo, ref)
            if sha is not None:
                rec["kind"] = "tag"
                tag = most_specific(tags_on(resolver, repo, sha), ref)
            elif resolver.branch_exists(repo, ref):
                rec["kind"] = "branch"
                try:
                    tag, sha = latest_target(resolver, repo)
                except Invalid:
                    return {**rec, "report": f"{where}: the repository has no valid release or semver tag to pin"}
            else:
                return {**rec, "kind": "missing", "report": f"{where}: the ref is neither a tag nor a branch"}
    except RepoMissing:
        return {**rec, "kind": "missing", "report": f"{where}: the repository does not exist"}
    return {**rec, "sha": sha, "tag": tag, "replacement": f"{repo}{path}@{sha} # {tag}"}


def classify(resolver, files):
    return [classify_line(resolver, f, *hit) for f in files for hit in uses_lines(f)]


def verify_line(resolver, file, lineno, value, comment):
    where = f"{file}:{lineno}"
    if not pinned_shape(value, comment):
        return f"{where}: not pinned as @<40-hex sha> # <tag>"
    try:
        repo, _, sha = split_uses(value)
        if resolver.tag_sha(repo, comment) != sha:
            return f"{where}: the # <tag> comment does not resolve to the pinned SHA"
    except Invalid:
        return f"{where}: the ref or its # comment fails validation"
    except RepoMissing:
        return f"{where}: the repository does not exist"
    return None


def dependabot_ok(path):
    try:
        with open(path, encoding="utf-8") as fh:
            doc = yaml.safe_load(fh)
    except FileNotFoundError:
        return False
    updates = doc.get("updates") if isinstance(doc, dict) else None
    return any(isinstance(u, dict) and u.get("package-ecosystem") == "github-actions" for u in updates or [])


def verify(resolver, files):
    out = []
    for f in files:
        for lineno, value, comment in uses_lines(f):
            report = verify_line(resolver, f, lineno, value, comment)
            if report:
                out.append({"file": f, "line": lineno, "report": report})
    path = next((p for p in DEPENDABOT if os.path.exists(p)), DEPENDABOT[0])
    if not dependabot_ok(path):
        out.append({"file": path, "line": None, "report": f"{path}: no package-ecosystem: github-actions entry"})
    return out


def latest(resolver, repo):
    try:
        tag, sha = latest_target(resolver, repo)
    except Invalid:
        return {"report": "the repository fails validation or has no valid release or semver tag to pin"}
    except RepoMissing:
        return {"report": "the repository does not exist"}
    return {"repo": repo, "tag": tag, "sha": sha}


def main(argv=None, resolver=None):
    argv = sys.argv[1:] if argv is None else argv
    if len(argv) < 2 or argv[0] not in ("classify", "verify", "latest") or (argv[0] == "latest" and len(argv) != 2):
        print("usage: pin_actions.py classify|verify FILE... | latest OWNER/REPO", file=sys.stderr)
        return 2
    resolver = resolver or Resolver()
    cmd, args = argv[0], argv[1:]
    try:
        if cmd == "latest":
            records = [latest(resolver, args[0])]
        else:
            records = (classify if cmd == "classify" else verify)(resolver, args)
    except GhError:
        print("pin_actions: gh api failed", file=sys.stderr)
        return 2
    except (OSError, UnicodeDecodeError, yaml.YAMLError):
        print("pin_actions: a file can't be read or parsed", file=sys.stderr)
        return 2
    for r in records:
        print(json.dumps(r))
    return 1 if cmd == "verify" and records else 0


if __name__ == "__main__":
    sys.exit(main())
