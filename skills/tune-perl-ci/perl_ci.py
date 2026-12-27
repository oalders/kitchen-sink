#!/usr/bin/env python3
"""Detect Perl CI workflows, apply and verify tune-perl-ci's mechanical transforms, count the result.

  perl_ci.py detect [--file FILE]
  perl_ci.py transform {1,2,3,4,5,7} --file FILE [--default-branch BRANCH]
  perl_ci.py verify {1,2,3,4,5,6,7} [--default-branch BRANCH] FILE...
  perl_ci.py summary SHA...

detect: a workflow is a Perl workflow when its text mentions any of
`perldocker/perl-tester`, `shogo82148/actions-setup-perl`,
`perl-actions/install-with-cpm` or `perl-actions/install-with-cpanm`. With no
--file, prints a JSON list of the Perl workflows among `.github/workflows/*.yml`
(an empty list when there are none). With --file, prints `[FILE]`, or exits 2
when FILE is not a Perl workflow.

transform edits FILE as text, keeping comments, layout and CRLF line endings,
and prints JSON {file, transform, action, reason, warnings}. `action` is `edit`,
`unchanged` (already conformant) or `skip` (left as is; `reason` says why,
otherwise null). `reason` and each warning are fixed wording plus fenced job
keys, never other workflow content. It writes nothing when the file uses YAML
aliases, is a link or lies outside the working directory, when the result
doesn't parse, when a second pass finds more to edit, or when the result fails
this transform's verify.

  1  Every `strategy:` with a `matrix:` gets `fail-fast: false`; any other
     value becomes false.
  2  A job is targeted when its `container:` (or `container.image:`) starts
     with `perldocker/perl-tester`, its `runs-on:` starts with `macos-`, or its
     `matrix.os` lists any `macos-` entry, even beside other OSes. Its
     `matrix.perl-version` list gains each of 5.36, 5.38, 5.40, 5.42, 5.44 it
     lacks (compared as major.minor numbers), appended in order, single-quoted
     if the list's first entry is, else double-quoted. A perl-version that is
     not a list is left as is, with a warning. A block list whose last entry
     is not a plain `- value` line skips the file.
  3  A perl-tester image whose tag is a literal major.minor version becomes
     `perldocker/perl-tester:5.44`; other tags, such as `${{ ... }}`, are left.
  4  `on.push.branches` becomes a one-entry list of the default branch, added
     when missing; an empty `push:` becomes a mapping. No `push` trigger:
     unchanged; already exactly [default branch], in any shape: unchanged.
     Otherwise skipped: `on:` is a scalar or list naming push, push has
     `branches-ignore`, push filters tags or paths with no `branches`, push
     is a flow mapping or in one, `branches` is empty (`[]` runs no push), a
     mapping or a block
     list whose first entry is not a plain `- value` line, or no default
     branch resolves. Other triggers are never touched.
  5  When there is no top-level `concurrency:`, one with
     `group: ${{ github.workflow }}-${{ github.ref }}` and
     `cancel-in-progress: true` goes directly after the `on:` block, at the
     end of the file when `on:` is the last key. An existing one is left:
     unchanged if it passes verify 5, else skipped. A flow-style workflow is
     skipped.
  7  A job is macOS-only (Windows-only) when `runs-on:` starts with `macos-`
     (`windows-`), or is `${{ matrix.os }}` and every `matrix.os` entry does.
     Its perl-version entries below 5.24 are removed. A `matrix.os` mixing such
     an entry with others gets a warning and no edit; a job whose every entry
     is below 5.24 skips the file, as does a block entry to remove that is
     not a plain `- value` line. Entries that are not scalars are kept.

The default branch is --default-branch, else `git symbolic-ref --short
refs/remotes/origin/HEAD` without `origin/`, else `master` when
refs/remotes/origin/master or refs/heads/master exists.

verify checks each FILE parses and passes one assertion, printing one line per
failure:
  1  every `strategy:` with a `matrix:` sets `fail-fast: false`
  2  every targeted job's perl-version list holds 5.36 through 5.44
  3  no perl-tester image has a literal version tag other than 5.44
  4  where transform 4 applies, `on.push.branches` is exactly [default branch]
  5  top-level `concurrency:` sets a `group:` and `cancel-in-progress: true`
  6  no `perl-actions/install-with-cpm` or `install-with-cpanm` step remains;
     each step whose `run:` has a line starting with `cpm install` (shell
     comments dropped) comes after a `perl-actions/setup-cpm` step with
     `version: compat` in the same job; no such line in a macOS-only or
     Windows-only job passes `--with-develop`; only a line starting with
     `cpm install` counts, so `x && cpm install` or `sudo cpm install` is
     not seen
  7  no macOS-only or Windows-only job lists a perl-version below 5.24

summary takes the transforms' commit SHAs and prints
`Applied N transforms across M files in K commits`: N and K count the SHAs, M
the distinct paths they touch.

Exit 0 when done; 1 when verify finds a failure; 2, with a fixed line on
stderr, when a file can't be read, parsed or edited safely, detect --file is not
a Perl workflow, verify 4 has no default branch, or git fails.
"""

import argparse
import glob
import json
import os
import re
import subprocess
import sys

import yaml

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "least-privilege-gh-actions"))
from check_workflow import Unsupported, apply_ops, compose, fence, get, item, keys, line_start, set_key, shell_lines, uses, write  # noqa: E402

SIGNATURES = ("perldocker/perl-tester", "shogo82148/actions-setup-perl", "perl-actions/install-with-cpm", "perl-actions/install-with-cpanm")
TESTER = "perldocker/perl-tester"
TARGET = "5.44"
NEW_PERLS = ["5.36", "5.38", "5.40", "5.42", "5.44"]
OLDEST = (5, 24)
LITERAL_TAG = re.compile(r"perldocker/perl-tester:\d+\.\d+")
MATRIX_OS = re.compile(r"\$\{\{\s*matrix\.os\s*\}\}")
CPM_INSTALL = re.compile(r"cpm\s+install\b")
ITEM_PREFIX = re.compile(r" *- +")
CONCURRENCY = "concurrency:\n  group: ${{ github.workflow }}-${{ github.ref }}\n  cancel-in-progress: true\n\n"


class Skip(Exception):
    """A valid shape a transform can't edit: the file is skipped with this reason, not exit 2."""


def read(path):
    with open(path, encoding="utf-8", newline="") as fh:  # keep CRLF line endings
        return fh.read()


def is_perl(text):
    return any(s in text for s in SIGNATURES)


def jobs(root):
    node = item(root, "jobs")[1]
    if not isinstance(node, yaml.MappingNode):
        raise Unsupported("no jobs: mapping")
    if any(not isinstance(v, yaml.MappingNode) for _, v in node.value):
        raise Unsupported("a job is not a mapping")
    return list(zip(keys(node), (v for _, v in node.value)))


def strategy_matrix(job):
    strategy = item(job, "strategy")[1]
    return strategy, item(strategy, "matrix")[1]


def perl_versions(job):
    return item(strategy_matrix(job)[1], "perl-version")[1]


def values(seq):
    """The string of each scalar entry in a sequence node; None for other entries."""
    return [n.value if isinstance(n, yaml.ScalarNode) else None for n in seq.value]


def version(value):
    """(major, minor) of a string like 5.36, else None."""
    m = re.fullmatch(r"(\d+)\.(\d+)", value or "")
    return (int(m[1]), int(m[2])) if m else None


def missing(seq):
    """The NEW_PERLS entries a perl-version sequence node lacks, compared as numbers."""
    have = set(map(version, values(seq)))
    return [v for v in NEW_PERLS if version(v) not in have]


def old(seq):
    """The entries of a perl-version sequence node below 5.24."""
    return [n for n, v in zip(seq.value, values(seq)) if (version(v) or OLDEST) < OLDEST]


def matrix_os(job):
    node = item(strategy_matrix(job)[1], "os")[1]
    return [n.value.lower() for n in node.value if isinstance(n, yaml.ScalarNode)] if isinstance(node, yaml.SequenceNode) else []


def labels(job):
    """The OS labels the job runs on: its runs-on, or matrix.os when runs-on is ${{ matrix.os }}."""
    runs = get(job, "runs-on")
    return matrix_os(job) if MATRIX_OS.fullmatch(runs.strip()) else [runs.lower()] if runs else []


def only(job):
    """'macos-' or 'windows-' when every label the job runs on starts with it, else None."""
    found = labels(job)
    return next((fam for fam in ("macos-", "windows-") if found and all(x.startswith(fam) for x in found)), None)


def image(job):
    """The perl-tester image scalar node of the job's container, else None."""
    c = item(job, "container")[1]
    node = item(c, "image")[1] if isinstance(c, yaml.MappingNode) else c
    return node if isinstance(node, yaml.ScalarNode) and node.value.startswith(TESTER) else None


def targeted(job):
    return image(job) is not None or get(job, "runs-on").lower().startswith("macos-") or any(x.startswith("macos-") for x in matrix_os(job))


def line_end(text, index):
    """Index of the line ending after index (before any \\r), or len(text)."""
    at = text.find("\n", index)
    return len(text) if at < 0 else at - (text[at - 1] == "\r")


def item_prefix(text, node):
    """The `  - ` text before a block-sequence entry on its line."""
    prefix = text[node.start_mark.index - node.start_mark.column : node.start_mark.index]
    if not ITEM_PREFIX.fullmatch(prefix) or not isinstance(node, yaml.ScalarNode):
        raise Skip("a list entry to edit is not a plain `- value` line; left as is")
    return prefix


class Plan:
    def __init__(self):
        self.ops, self.warnings, self.reason = [], [], None


def plan_1(text, root, branch, p):
    for _, job in jobs(root):
        strategy, matrix = strategy_matrix(job)
        if matrix is not None and get(strategy, "fail-fast").lower() != "false":
            p.ops.append(set_key(text, strategy, "fail-fast", "false"))


def plan_2(text, root, branch, p):
    for key, job in jobs(root):
        seq = perl_versions(job)
        if seq is None or not targeted(job):
            continue
        if not isinstance(seq, yaml.SequenceNode):
            p.warnings.append(f"job {fence(key)}: perl-version is not a list; not extended")
            continue
        if not missing(seq):
            continue
        q = "'" if seq.value and getattr(seq.value[0], "style", None) == "'" else '"'
        new = [f"{q}{v}{q}" for v in missing(seq)]
        if seq.flow_style:
            at = seq.value[-1].end_mark.index if seq.value else seq.start_mark.index + 1
            p.ops.append((at, at, (", " if seq.value else "") + ", ".join(new)))
        else:
            last = seq.value[-1]
            prefix = item_prefix(text, last)
            at = line_end(text, last.end_mark.index)
            p.ops.append((at, at, "".join(f"\n{prefix}{v}" for v in new)))


def plan_3(text, root, branch, p):
    for _, job in jobs(root):
        node = image(job)
        if node is not None and LITERAL_TAG.fullmatch(node.value) and node.value != f"{TESTER}:{TARGET}" and node.style in (None, '"', "'"):
            q = node.style or ""
            p.ops.append((node.start_mark.index, node.end_mark.index, f"{q}{TESTER}:{TARGET}{q}"))


def push_trigger(root):
    """(push key node, push value node), a skip reason string, or None when there is no push trigger."""
    on = item(root, "on")[1]
    if isinstance(on, (yaml.ScalarNode, yaml.SequenceNode)):
        names = [on.value] if isinstance(on, yaml.ScalarNode) else values(on)
        return "on: is a scalar or list, not a mapping; push not restricted" if "push" in names else None
    k, push = item(on, "push")
    if k is None:
        return None
    if item(push, "branches-ignore")[0] is not None:
        return "push: has branches-ignore; left as is"
    if item(push, "branches")[0] is None and any(item(push, f)[0] is not None for f in ("tags", "tags-ignore", "paths", "paths-ignore")):
        return "push: filters tags or paths without branches; adding branches would change which pushes run"
    return k, push


def branch_text(branch):
    plain = re.fullmatch(r"[A-Za-z][A-Za-z0-9._/-]*", branch) and yaml.safe_load(branch) == branch
    return branch if plain else json.dumps(branch)


def plan_4(text, root, branch, p):
    found = push_trigger(root)
    if found is None:
        return
    if isinstance(found, str):
        p.reason = found
        return
    if branch is None:
        p.reason = "no default branch found; left as is"
        return
    k, push = found
    b = branch_text(branch)
    branches = item(push, "branches")[1]
    if isinstance(branches, yaml.SequenceNode) and values(branches) == [branch]:
        return  # conformant in any shape, as verify 4 sees it
    if isinstance(push, yaml.ScalarNode) and push.tag.endswith(":null"):
        if text[k.end_mark.index] != ":":
            raise Skip("push: is not followed by a colon; left as is")
        pad = " " * k.start_mark.column
        p.ops.append((k.end_mark.index, push.end_mark.index, f":\n{pad}  branches:\n{pad}    - {b}"))
    elif not isinstance(push, yaml.MappingNode) or push.flow_style:
        raise Skip("on.push is not a block mapping; left as is")
    elif branches is None:
        first = push.value[0][0].start_mark
        pad = " " * first.column
        at = line_start(text, first)
        p.ops.append((at, at, f"{pad}branches:\n{pad}  - {b}\n"))
    elif isinstance(branches, yaml.SequenceNode) and branches.value and not branches.flow_style:
        first, last = branches.value[0], branches.value[-1]
        item_prefix(text, first)
        p.ops.append((first.start_mark.index, line_end(text, last.end_mark.index), b))
    elif isinstance(branches, (yaml.SequenceNode, yaml.ScalarNode)) and branches.value:  # `[]` runs no push, so it skips
        p.ops.append((branches.start_mark.index, branches.end_mark.index, f"[{b}]"))
    else:
        raise Skip("on.push.branches is empty or a mapping; left as is")


def plan_5(text, root, branch, p):
    if item(root, "concurrency")[0] is not None:
        if verify_5(root, branch):
            p.reason = "workflow-level concurrency: is already customised; left as is"
        return
    if not isinstance(root, yaml.MappingNode) or root.flow_style:
        raise Skip("the workflow is not a block mapping; left as is")
    names = keys(root)
    if "on" not in names:
        raise Unsupported("no on: key")
    after = names.index("on") + 1
    if after == len(names):  # nothing follows the on: block, so append at the end
        p.ops.append((len(text), len(text), ("" if text.endswith("\n") else "\n") + "\n" + CONCURRENCY.rstrip("\n") + "\n"))
        return
    at = line_start(text, root.value[after][0].start_mark)
    p.ops.append((at, at, CONCURRENCY))


def plan_7(text, root, branch, p):
    for key, job in jobs(root):
        seq = perl_versions(job)
        if not isinstance(seq, yaml.SequenceNode):
            continue
        drop = old(seq)
        if not drop:
            continue
        if only(job) is None:
            if any(x.startswith(("macos-", "windows-")) for x in labels(job)):
                p.warnings.append(f"job {fence(key)}: matrix.os mixes OSes; perl-version not trimmed, use matrix.exclude: by hand")
            continue
        if len(drop) == len(seq.value):
            p.reason = f"job {fence(key)}: every perl-version entry is below 5.24; left as is"
            p.ops = []
            return
        if seq.flow_style:
            kept = [text[n.start_mark.index : n.end_mark.index] for n in seq.value if n not in drop]
            p.ops.append((seq.start_mark.index, seq.end_mark.index, "[" + ", ".join(kept) + "]"))
            continue
        for n in drop:
            start = n.start_mark.index - len(item_prefix(text, n))
            end = text.find("\n", n.end_mark.index)
            p.ops.append((start, len(text) if end < 0 else end + 1, ""))


PLANS = {1: plan_1, 2: plan_2, 3: plan_3, 4: plan_4, 5: plan_5, 7: plan_7}


def verify_1(root, branch):
    return [f"job {fence(k)}: strategy with a matrix lacks fail-fast: false" for k, job in jobs(root)
            if strategy_matrix(job)[1] is not None and get(strategy_matrix(job)[0], "fail-fast").lower() != "false"]


def verify_2(root, branch):
    out = []
    for k, job in jobs(root):
        seq = perl_versions(job)
        if targeted(job) and isinstance(seq, yaml.SequenceNode) and missing(seq):
            out.append(f"job {fence(k)}: perl-version lacks an entry from 5.36 to 5.44")
    return out


def verify_3(root, branch):
    return [f"job {fence(k)}: perl-tester image has a literal tag other than 5.44" for k, job in jobs(root)
            if image(job) is not None and LITERAL_TAG.fullmatch(image(job).value) and image(job).value != f"{TESTER}:{TARGET}"]


def verify_4(root, branch):
    found = push_trigger(root)
    if found is None or isinstance(found, str):
        return []
    branches = item(found[1], "branches")[1]
    ok = isinstance(branches, yaml.SequenceNode) and values(branches) == [branch]
    return [] if ok else ["on.push.branches is not exactly the default branch"]


def verify_5(root, branch):
    c = item(root, "concurrency")[1]
    return [] if get(c, "group") and get(c, "cancel-in-progress").lower() == "true" else ["top-level concurrency: lacks a group: or cancel-in-progress: true"]


def verify_6(root, branch):
    out = []
    for k, job in jobs(root):
        steps = item(job, "steps")[1]
        steps = steps.value if isinstance(steps, yaml.SequenceNode) else []
        ready = False
        for i, step in enumerate(steps):
            if uses(step).startswith(("perl-actions/install-with-cpm@", "perl-actions/install-with-cpanm@")):
                out.append(f"job {fence(k)} steps[{i}]: install-with-cpm or install-with-cpanm step remains")
            if uses(step).startswith("perl-actions/setup-cpm@") and get(item(step, "with")[1], "version") == "compat":
                ready = True
            installs = [line for line in shell_lines(step) if CPM_INSTALL.match(line.strip())]
            if not installs:
                continue
            if not ready:
                out.append(f"job {fence(k)} steps[{i}]: cpm install has no earlier setup-cpm step with version: compat")
            if only(job) and any("--with-develop" in line for line in installs):
                out.append(f"job {fence(k)} steps[{i}]: cpm install passes --with-develop in a macOS-only or Windows-only job")
    return out


def verify_7(root, branch):
    out = []
    for k, job in jobs(root):
        seq = perl_versions(job)
        if only(job) and isinstance(seq, yaml.SequenceNode) and old(seq):
            out.append(f"job {fence(k)}: macOS-only or Windows-only job lists a perl-version below 5.24")
    return out


VERIFY = {1: verify_1, 2: verify_2, 3: verify_3, 4: verify_4, 5: verify_5, 6: verify_6, 7: verify_7}


def git(*args):
    return subprocess.run(["git", *args], capture_output=True, text=True)


def default_branch(given=None):
    if given:
        return given
    head = git("symbolic-ref", "--short", "refs/remotes/origin/HEAD").stdout.strip()
    if head:
        return head.removeprefix("origin/")
    if any(git("show-ref", "--verify", "--quiet", ref).returncode == 0 for ref in ("refs/remotes/origin/master", "refs/heads/master")):
        return "master"
    return None


def make_plan(n, text, root, branch):
    p = Plan()
    try:
        PLANS[n](text, root, branch, p)
    except Skip as exc:
        p.ops, p.reason = [], str(exc)
    return p


def transform(path, n, branch=None):
    text = read(path)
    root = compose(text)
    branch = default_branch(branch) if n == 4 else None
    p = make_plan(n, text, root, branch)
    action = "skip" if p.reason else "edit" if p.ops else "unchanged"
    if action == "edit":
        text = apply_ops(text, p.ops)
        after = compose(text)
        again = make_plan(n, text, after, branch)
        if again.ops or again.reason:
            raise Unsupported("edits did not converge; file not written")
        if VERIFY[n](after, branch):
            raise Unsupported(f"the edited file fails verify {n}; file not written")
        write(path, text)
    return {"file": path, "transform": n, "action": action, "reason": p.reason, "warnings": p.warnings}


def verify(n, path, branch):
    return [f"{fence(path)}: {line}" for line in VERIFY[n](compose(read(path)), branch)]


def detect(path=None):
    if path is not None:
        if not is_perl(read(path)):
            raise Unsupported("not a Perl workflow")
        return [path]
    return [p for p in sorted(glob.glob(".github/workflows/*.yml")) if is_perl(read(p))]


def summary(shas):
    paths = set()
    for sha in shas:
        if not re.fullmatch(r"[0-9a-f]{7,64}", sha):
            raise Unsupported("summary takes commit SHAs only")
        r = git("show", "--name-only", "--format=", "--end-of-options", sha)
        if r.returncode:
            raise Unsupported("git show failed for a SHA")
        paths.update(filter(None, r.stdout.splitlines()))
    return f"Applied {len(shas)} transforms across {len(paths)} files in {len(shas)} commits"


def run(args, at):
    """Run the subcommand, putting each file it opens in at[0] for the error line; return the exit code."""
    if args.cmd == "detect":
        at[0] = args.file
        print(json.dumps(detect(args.file)))
    elif args.cmd == "transform":
        at[0] = args.file
        print(json.dumps(transform(args.file, args.n, args.default_branch), indent=2))
    elif args.cmd == "verify":
        branch = default_branch(args.default_branch) if args.n == 4 else None
        if args.n == 4 and branch is None:
            raise Unsupported("no default branch found; pass --default-branch")
        failures = []
        for path in args.files:
            at[0] = path
            failures += verify(args.n, path, branch)
        for line in failures:
            print(line)
        return 1 if failures else 0
    else:
        print(summary(args.shas))
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("detect").add_argument("--file")
    t = sub.add_parser("transform")
    t.add_argument("n", type=int, choices=sorted(PLANS))
    t.add_argument("--file", required=True)
    t.add_argument("--default-branch")
    v = sub.add_parser("verify")
    v.add_argument("n", type=int, choices=sorted(VERIFY))
    v.add_argument("--default-branch")
    v.add_argument("files", nargs="+")
    sub.add_parser("summary").add_argument("shas", nargs="*")
    args = ap.parse_args(argv)
    at = [None]
    try:
        return run(args, at)
    except Exception as exc:  # any failure is exit 2 with fixed text, never a traceback
        detail = str(exc) if isinstance(exc, Unsupported) else "can't read, parse or write the file safely"
        print(f"perl_ci: {fence(at[0])}: {detail}" if at[0] else f"perl_ci: {detail}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
