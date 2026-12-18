---
name: tune-precious
description: Use when adding, migrating to, or auditing `precious.toml` in a Perl repo (or any repo with a `typos.toml`), or when a repo still lints with Code::TidyAll (`.tidyallrc`, `tidyall.ini`, or `Test::TidyAll`, a tidyall prereqs block, or `[PerlCritic]` in `dist.ini`).
version: 1.10.0
---

# Tune Precious

## Overview

**Eight idempotent transforms that land [precious](https://github.com/houseabsolute/precious) as the canonical tidy/lint driver for a Perl repo (or any repo that has opted into `typos`):**

1. Generate or refresh `precious.toml` with `perltidy`, `perlvars`, `omegasort-gitignore`, `omegasort-stopwords`, optionally `perlcritic`, and optionally `typos`.
2. Consolidate the `perltidy` profile to the hidden `.perltidyrc` and strip `-b` (precious manages backup mode).
3. Delete `Code::TidyAll` config (`.tidyallrc`, `tidyall.ini`, `.tidyall.d/` ignore line).
4. Edit `dist.ini` to remove the tidyall plugin + prereqs via the bundle's `PluginRemover` and a trailing `[RemovePrereqs]` block.
5. Add a `.github/workflows/lint.yml` job that installs `precious` + `omegasort` (+ `typos` when wired) via ubi and runs `precious lint` — incrementally (`--git-diff-from` the PR base) on `pull_request` events, `--all` on every other event.
6. Add a self-installing `.githooks/pre-commit` shell hook — a checked-in `.githooks/` directory activated with a relative `core.hooksPath` (worktree-safe) — that runs `precious lint --staged` and blocks direct commits to the default branch, so contributors catch tidy/lint drift before pushing. Optionally wire a `make init` target that activates it.
7. SHA-pin every `uses:` ref in `.github/workflows/lint.yml` and ensure `.github/dependabot.yml` bumps them, via `kitchen-sink:pin-gh-actions`.
8. Give `.github/workflows/lint.yml` a least-privilege token and checkout, via `kitchen-sink:least-privilege-gh-actions`.

**Core principle:** apply the canonical recipe without changing the user's tidy/lint intent. Each transform is its own commit so any single change is revertable. Re-running on an already-tuned repo is a no-op.

**Four modes** the skill handles transparently:

| Mode | Trigger | What changes |
|---|---|---|
| Migrate | Repo has `.tidyallrc`, `tidyall.ini`, or `[Test::TidyAll]` in `dist.ini` | All eight transforms apply |
| Greenfield | Perl repo, no tidyall config, no `precious.toml` | T1 + T2 (consolidate any visible `perltidyrc`) + T5 + T6 + T7 + T8 |
| Tune | `precious.toml` already exists | T1–T6 run as no-ops, surfacing drift between current config and canonical recipe; T7 (skipped when `lint.yml` does not exist) still pins any unpinned `lint.yml` refs and adds the Dependabot entry if missing; T8 (same skip) still sets least-privilege token and checkout defaults |
| Typos-only | No Perl files, but `typos.toml` / `_typos.toml` / `.typos.toml` is present | T1 (typos block only) + T5 + T7 + T8; T2/T3/T4 are no-ops |

## Dispatch this skill to a subagent

When this skill is invoked, dispatch the work to a `general-purpose` subagent via the `Agent` tool. **Do not run the eight transforms inline in the caller's context.**

Why:
- Each transform reads several files, computes a diff, writes the files, verifies with `precious config list` / TOML parse / YAML parse / `dzil build --no-tgz`, then stages and commits. Across eight transforms and several files, that is a lot of `Read`/`Edit`/`Bash` tool traffic — none of it useful to the caller's session.
- The caller only needs the final summary line (`Applied N transforms across M files in K commits`) and the list of commit SHAs. Everything else is intermediate state.

How to dispatch:
- Brief the subagent with this SKILL.md's path as its working spec, and tell it that it is the dispatched worker: it follows the skill inline and does not dispatch again.
- Tell the subagent the working directory, which is the repository root.
- Require the subagent to report back only: the summary line, the per-transform commit SHAs, and any skipped transforms with reason.
- If a transform's verification fails, the subagent must stop and surface the failure rather than continuing or auto-reverting.

If the user explicitly asks to run inline (e.g. "do it here so I can watch"), honour that — the subagent dispatch is the default, not a hard requirement.

## When to Use

- User asks to migrate from `Code::TidyAll` to `precious`
- User asks to set up `precious` from scratch in a Perl repo
- User asks to audit / refresh an existing `precious.toml` against the canonical recipe
- Repo contains `.tidyallrc` or `tidyall.ini`
- `dist.ini` includes `Test::TidyAll`, `[@Author::*]` with a tidyall prereqs block, or `[PerlCritic]` you want to migrate behind precious

**Skip when:**
- Not a Perl repo (no `*.pm`, `*.pl`, `*.t`, `*.psgi`, or `dist.ini`) **and** no typos config (`typos.toml`, `_typos.toml`, `.typos.toml`) at repo root
- The user has deliberately customised `precious.toml` for tools outside the canonical set (e.g. they run `prettier` over Mojolicious templates) — idempotency preserves their commands; only report drift in the six canonical commands.

## Workflow

```dot
digraph tune_precious {
    "Detect mode" [shape=box];
    "Migrate, Greenfield, Tune, or Typos-only?" [shape=diamond];
    "T1: precious.toml" [shape=box];
    "Verify + commit T1" [shape=box];
    "T2: consolidate .perltidyrc" [shape=box];
    "Verify + commit T2" [shape=box];
    "T3: delete tidyall config" [shape=box];
    "Verify + commit T3" [shape=box];
    "T4: edit dist.ini" [shape=box];
    "Verify + commit T4" [shape=box];
    "T5: add CI lint job" [shape=box];
    "Verify + commit T5" [shape=box];
    "T6: add pre-commit hook" [shape=box];
    "Verify + commit T6" [shape=box];
    "T7: SHA-pin uses: refs" [shape=box];
    "Verify + commit T7" [shape=box];
    "T8: least-privilege token + checkout" [shape=box];
    "Verify + commit T8" [shape=box];
    "Report summary" [shape=box];

    "Detect mode" -> "Migrate, Greenfield, Tune, or Typos-only?";
    "Migrate, Greenfield, Tune, or Typos-only?" -> "T1: precious.toml";
    "T1: precious.toml" -> "Verify + commit T1";
    "Verify + commit T1" -> "T2: consolidate .perltidyrc";
    "T2: consolidate .perltidyrc" -> "Verify + commit T2";
    "Verify + commit T2" -> "T3: delete tidyall config";
    "T3: delete tidyall config" -> "Verify + commit T3";
    "Verify + commit T3" -> "T4: edit dist.ini";
    "T4: edit dist.ini" -> "Verify + commit T4";
    "Verify + commit T4" -> "T5: add CI lint job";
    "T5: add CI lint job" -> "Verify + commit T5";
    "Verify + commit T5" -> "T6: add pre-commit hook";
    "T6: add pre-commit hook" -> "Verify + commit T6";
    "Verify + commit T6" -> "T7: SHA-pin uses: refs";
    "T7: SHA-pin uses: refs" -> "Verify + commit T7";
    "Verify + commit T7" -> "T8: least-privilege token + checkout";
    "T8: least-privilege token + checkout" -> "Verify + commit T8";
    "Verify + commit T8" -> "Report summary";
}
```

## Scope Detection

Before running, fingerprint the repo:

| Probe | Implication |
|---|---|
| `.tidyallrc` or `tidyall.ini` present | Mode = migrate; T3 will delete |
| `dist.ini` mentions `Test::TidyAll`, `tidyall`, or has a `[Prereqs / *]` block named for tidyall | Mode = migrate; T4 will rewrite |
| `precious.toml` present | Mode = tune; T1 audits-only and reports drift |
| Neither tidyall nor precious config present, but `*.pm` files exist | Mode = greenfield; T3 + T4 are no-ops |
| `typos.toml`, `_typos.toml`, or `.typos.toml` present at repo root | T1 wires up `typos`; T5 adds `crate-ci/typos` to the ubi `projects:` list |
| No Perl files AND no typos config | Exit cleanly with "no Perl or typos config found" |

`perlcritic` detection (drives whether T1 wires up a `perlcritic` command):

- `.tidyallrc` / `tidyall.ini` has `[PerlCritic]` → auto-enforced; wire up.
- `dist.ini` has `[Test::Perl::Critic]` → auto-enforced; wire up.
- `dist.ini` has `[PerlCritic]` (Dist::Zilla plugin) → auto-enforced; wire up.
- `.perlcriticrc` exists but no auto-enforcement → leave for manual use; do NOT wire up.

**Rule:** don't widen the scan set. If perlcritic wasn't enforced before, precious shouldn't enforce it after.

`typos` detection (drives whether T1 wires up a `typos` command):

- `typos.toml`, `_typos.toml`, or `.typos.toml` exists at repo root → wire up.
- None of the above → do NOT wire up.

**Rule:** only wire `typos` when the user has already opted in by writing a typos config. Don't introduce a new lint dimension on a previously-clean tree.

## The Eight Transforms

### 1. Generate or refresh `precious.toml`

**What:** write `precious.toml` at repo root with the canonical commands. Skip blocks whose source file/binary isn't present (no `.stopwords` → skip `omegasort-stopwords`).

**Canonical template:**

```toml
[commands.perltidy]
type    = "both"
include = ["**/*.{pl,pm,t,psgi}"]
cmd     = ["perltidy", "--profile=$PRECIOUS_ROOT/.perltidyrc"]
lint-flags = ["--assert-tidy", "--no-standard-output", "--outfile=/dev/null"]
tidy-flags = ["--backup-and-modify-in-place", "--backup-file-extension=/"]
ok-exit-codes = [0]
lint-failure-exit-codes = [2]

[commands.perlvars]
type    = "lint"
include = ["**/*.pm"]
cmd     = ["perlvars"]
ok-exit-codes = [0]
lint-failure-exit-codes = [1]

[commands.omegasort-gitignore]
type    = "both"
include = [".gitignore"]
cmd     = ["omegasort", "--sort", "path", "--unique"]
lint-flags = ["--check"]
ok-exit-codes = [0]
lint-failure-exit-codes = [1]

[commands.omegasort-stopwords]
type    = "both"
include = [".stopwords"]
cmd     = ["omegasort", "--sort", "text", "--unique"]
lint-flags = ["--check"]
ok-exit-codes = [0]
lint-failure-exit-codes = [1]

# Wired only when perlcritic was already auto-enforced (see scope detection).
[commands.perlcritic]
type    = "lint"
include = ["**/*.{pl,pm,t,psgi}"]
cmd     = ["perlcritic", "--profile=$PRECIOUS_ROOT/.perlcriticrc"]
ok-exit-codes = [0]
lint-failure-exit-codes = [2]

# Wired only when a typos config exists at repo root (see scope detection).
[commands.typos]
type      = "both"
include   = ["**/*"]
invoke    = "once"
path-args = "none"
cmd       = ["typos"]
tidy-flags = ["--write-changes"]
ok-exit-codes = [0]
lint-failure-exit-codes = [2]
```

**Key naming:** precious uses kebab-case for all config keys (`lint-flags`, `tidy-flags`, `ok-exit-codes`, `lint-failure-exit-codes`, `path-args`, `working-dir`, `ignore-stderr`, …). Do NOT use snake_case (`lint_flags`, `ok_exit_codes`) — precious's serde deserializer does not register snake_case aliases and `precious config list` will fail with a parse error.

**Why each block:**

- `perltidy` runs as both tidy and lint. `--assert-tidy` makes lint mode return non-zero when the file would change; `--outfile=/dev/null` keeps lint mode from rewriting. The `--backup-file-extension=/` trick deletes perltidy's `.bak` file by writing it to `/` (a directory perltidy can't open), so tidy mode leaves a clean tree.
- `perlvars` (from `App::perlvars`) is the lint-time replacement for `Code::TidyAll::Plugin::Test::Vars`. Wire it up **even when Test::Vars wasn't previously enforced** — it's cheap, catches unused lexicals, and is the canonical successor.
- `omegasort-gitignore` keeps `.gitignore` sorted and de-duplicated. Sort mode `path` understands directory hierarchy.
- `omegasort-stopwords` keeps `.stopwords` (the Pod::Wordlist source for `Test::Spelling`) sorted and de-duplicated. Sort mode `text`.
- `perlcritic` is only emitted when previously enforced — see Scope Detection above.
- `typos` ([crate-ci/typos](https://github.com/crate-ci/typos)) is a fast, content-agnostic spell checker. `invoke = "once"` + `path-args = "none"` lets typos walk the tree itself, applying its own `.gitignore` + `extend-exclude` logic from the user's `typos.toml`. `--write-changes` is typos' in-place fixer (no path arg needed; works at the tree level). typos exits `0` clean and `2` on findings — matches the exit-code contract used by perltidy. Only emitted when a typos config exists at repo root — see Scope Detection above.

**Idempotency rule (tune mode):** if `precious.toml` already exists, parse it; for each canonical block, if the user's version matches the template exactly, leave it alone; if it differs, report drift (per-key diff) but do not auto-rewrite. Only insert blocks that are missing.

**Verify:** `precious config list` exits 0. If precious isn't on `PATH`, fall back to `python3 -c 'import tomllib; tomllib.loads(open("precious.toml","rb").read().decode())'` for a syntax check.

**dist.ini exclusion (dzil repos only):**

If `dist.ini` exists at repo root, the `precious.toml` you just wrote is a developer-only config and must not ship in the CPAN tarball — exactly the same problem T6 handles for `.githooks/pre-commit`. `precious.toml` is a root config file that never belongs in the dist, so prefer `exclude_filename`; fall back to `[PruneFiles]` when `[Git::GatherDir]` is bundle-owned (the common `@Author::*` case, where you can't pass `exclude_filename` from `dist.ini`).

- If `dist.ini` has an explicit, configurable `[Git::GatherDir]` (or `[GatherDir]`) block, add `exclude_filename = precious.toml` to it.
- Otherwise (the `[Git::GatherDir]` is owned by an `[@Author::*]` bundle), append `filename = precious.toml` to the `[PruneFiles]` block. If no `[PruneFiles]` block exists, add one; do NOT introduce a second `[PruneFiles]` section if one already exists.
- **Idempotency:** if `precious.toml` is already excluded — via an `exclude_filename = precious.toml`, a `[PruneFiles] filename = precious.toml`, or a covering `match =` regex (e.g. `match = \.toml$`) — **NO-OP** on the dist.ini edit.
- Skip this sub-step entirely if `dist.ini` does not exist (greenfield / typos-only / non-dzil Perl repo).
- Bundle the dist.ini edit into the same T1 commit as `precious.toml` — they're a logical unit.

After editing `dist.ini`, re-run `dzil build --no-tgz` and confirm `precious.toml` is absent from the build output (`find <DistName>-*/ -name precious.toml` returns nothing). Then revert regenerated build artefacts the way T4 does (`git checkout -- META.json Makefile.PL README.md Changes`; `rm -rf <DistName>-*/ <DistName>-*.tar.gz`).

See the `working-with-dist-zilla` skill's §7 for the canonical exclusion list and the `exclude_filename` vs `[PruneFiles]` decision.

### 2. Consolidate `.perltidyrc`

**What:** ensure the perltidy profile lives at the hidden `.perltidyrc` (what perltidy itself defaults to). Three sub-cases:

| State | Action |
|---|---|
| Only `.perltidyrc` exists | Strip `-b` if present (precious manages backups via `--backup-file-extension=/`). Otherwise no-op. |
| Only `perltidyrc` exists | `git mv perltidyrc .perltidyrc`. Strip `-b`. |
| Both exist | Diff them. The visible `perltidyrc` is usually the tidyall-managed copy, which typically lacks `-b` (tidyall handles backups itself); the hidden `.perltidyrc` is what humans use for manual `perltidy` runs and is more likely to carry `-b`. Keep `.perltidyrc` (after stripping `-b` if present); `git rm perltidyrc`. If the diff shows non-trivial divergence beyond `-b`, stop and surface the diff for human resolution. |
| Neither exists | Greenfield: write a minimal `.perltidyrc` (`-pbp`, `-nst`, `-se` is a common starting point) — but only if the user explicitly asks for greenfield setup. Otherwise skip and warn. |

**Why strip `-b`:** in a tidyall world `-b` told perltidy to write a backup before in-place modification, and tidyall cleaned it up. Under precious, the `--backup-file-extension=/` trick in T1's tidy-flags does the cleanup. Leaving `-b` in the profile creates duplicate-backup confusion.

**Verify:** `perltidy --version` exits 0 with the resolved profile loaded (run `perltidy -DEBUG -dump-options` and grep for the profile path).

**dist.ini exclusion (dzil repos only):** `.perltidyrc` (and any visible `perltidyrc`) is likewise a developer-only config that must not ship to CPAN. In a dzil repo, exclude it the same way T1 excludes `precious.toml` — prefer `exclude_filename` on an explicit `[Git::GatherDir]`, else append to `[PruneFiles]`; NO-OP if it's already excluded. See T1's dist.ini-exclusion sub-step and the `working-with-dist-zilla` skill's §7 for the mechanism and canonical list. Bundle the dist.ini edit into the same T2 commit.

### 3. Delete `Code::TidyAll` config files

**What:**
- `git rm .tidyallrc tidyall.ini` (only the ones present).
- Edit `.gitignore`: remove the `.tidyall.d/` line (and `tidyall.d/` if present without the leading dot). The cache directory is gone with the tidyall plugin.
- If `.tidyall.d/` itself exists in the working tree as a cached directory, `git rm -r .tidyall.d/`.

**Verify:** `git ls-files | grep -E '(^|/)tidyall' || true` returns nothing.

**Critical:** stage the deletions (`git add -u`) before running `dzil build` in T4. `Dist::Zilla::Plugin::Git::GatherDir` reads `git ls-files`; unstaged deletions mean ghost files still appear in the list, and `dzil` errors with `file does not exist`.

### 4. Edit `dist.ini`

Skip this transform entirely if there is no `dist.ini`.

**4a.i. Read the bundle source for plugin/prereqs-block names.**

`dist.ini` usually begins with a single `[@Author::Foo]` line. Find the bundle source:

```bash
perldoc -lm Dist::Zilla::PluginBundle::Author::Foo
```

Read the `configure` / `bundle_config` sub. You're looking for:

- The plugin instance that adds the tidyall test — typically `Test::TidyAll`.
- The named `[ 'Prereqs' => 'NAME' => { ... } ]` block that lists tidyall modules — in `@Author::OALDERS` this is `'Modules for use with tidyall'`. Other bundles pick different names.

**4a.ii. Cross-check the moniker against `META.json` before editing.**

Bundle-author monikers are the highest-risk free-text part of this transform. Capture the pre-edit baseline:

```bash
dzil build --no-tgz
grep -A2 '"develop"' <DistName>-*/META.json | head -30
grep -E '(Code::TidyAll|Test::TidyAll|Test::Vars)' <DistName>-*/META.json
```

If the prereqs you see in the `develop` section don't match the moniker you guessed from the bundle source, fix the moniker before proceeding. After T4 lands, re-running the grep should return nothing.

**4b. Use the bundle's `PluginRemover`:**

```ini
[@Author::Foo]
-remove = Test::TidyAll
-remove = Modules for use with tidyall
```

The first form (`Test::TidyAll`) is a class-name remove and is reliable — it matches `Dist::Zilla::Plugin::Test::TidyAll`. The second form is an instance-name remove against the named Prereqs block; **the moniker is bundle-specific** — if your bundle calls it something else, use that exact string.

**4c. Append `[RemovePrereqs]` after the bundle:**

```ini
[RemovePrereqs]
remove = Code::TidyAll
remove = Code::TidyAll::Plugin::SortLines::Naturally
remove = Code::TidyAll::Plugin::Test::Vars
remove = Code::TidyAll::Plugin::UniqueLines
remove = Test::Code::TidyAll
remove = Test::Vars
remove = Pod::Wordlist
remove = Parallel::ForkManager
```

Two things to remember about `[RemovePrereqs]`:

- **Plugin order matters.** `[RemovePrereqs]` only sees prereqs added by plugins listed earlier in `dist.ini`. The bundle line goes first, `[RemovePrereqs]` second.
- **`remove =` not `-remove =`.** The leading-dash form is for PluginBundle `PluginRemover`; inside `[RemovePrereqs]`, Config::MVP raises `multiple values given for property -remove` on the dash form.

**4d. Add develop-phase prereq for `App::perlvars`:**

```ini
[Prereqs / DevelopRequires]
App::perlvars = 0
```

Append to an existing `[Prereqs / DevelopRequires]` block if one already exists. **Skip this sub-step entirely if `App::perlvars` already appears under `prereqs.develop.requires` in the pre-edit `META.json`** (some bundles inject it themselves; a duplicate is harmless but noisy).

**4e. Run `dzil build --no-tgz` and verify.**

```bash
dzil build --no-tgz
diff -u cpanfile <DistName>-*/cpanfile        # should be empty after edits
grep -E '(Code::TidyAll|Test::TidyAll|Test::Vars|Pod::Wordlist|Parallel::ForkManager)' <DistName>-*/META.json
# above grep should return nothing
```

**4f. Clean up build artefacts before committing.**

`dzil build` regenerates `META.json`, `Makefile.PL`, `README.md`, and friends via `[CopyFilesFromBuild]`. For non-release commits, these are noise — revert them:

```bash
git checkout -- META.json Makefile.PL README.md Changes
rm -rf <DistName>-*/ <DistName>-*.tar.gz
```

Commit only `dist.ini` and `cpanfile`. The next release commit regenerates the rest cleanly.

(See the `working-with-dist-zilla` skill for the broader rationale.)

### 5. Add CI lint job

**What:** add (or update) `.github/workflows/lint.yml`:

**Before emitting the file, resolve the default branch:**

```bash
git symbolic-ref --short refs/remotes/origin/HEAD 2>/dev/null | sed 's@^origin/@@'
```

Substitute the resolved name (or fall back to `main`) into the `branches:` list below. Repos still on `master` need `master` here, or the push trigger silently never fires.

**Before emitting the file, re-resolve every `uses:` pin per `kitchen-sink:pin-gh-actions`** — the SHAs below were current when this skill was written; don't copy them.

```yaml
name: lint

on:
  push:
    branches:
      - main            # ← replace with resolved default branch
  pull_request:
  merge_group:
  workflow_dispatch:

concurrency:
  group: ${{ github.workflow }}-${{ github.ref }}
  cancel-in-progress: true

permissions:
  contents: read

jobs:
  precious:
    runs-on: ubuntu-latest
    timeout-minutes: 15   # default, not measured; see tune-gh-actions-timeouts
    steps:
      - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1 # v7.0.1
        with:
          fetch-depth: 0   # full history so `precious lint --git-diff-from <base>` can resolve the merge base
          persist-credentials: false
      - uses: shogo82148/actions-setup-perl@eebc5c886de14ebbfcd2493d49a12007d2c30477 # v1.44.5
        with:
          perl-version: "5.42"
      - uses: oalders/install-ubi-action@27bdce90e4b0e0a6c26023610ab03e375c6ed3e3 # v0.0.6
        with:
          GITHUB_TOKEN: ${{ secrets.GITHUB_TOKEN }}
          projects: |
            houseabsolute/precious
            houseabsolute/omegasort
            crate-ci/typos
      - uses: perl-actions/setup-cpm@fffc509393becdb9b4d894af16591b7757afe94e # v1.0.1
      - name: install CPAN tools
        run: cpm install -g App::perlvars Perl::Tidy
      - name: precious lint
        env:
          EVENT_NAME: ${{ github.event_name }}
          BASE_REF: ${{ github.base_ref }}
        run: |
          if [ "$EVENT_NAME" = "pull_request" ]; then
            precious lint -q --git-diff-from "origin/$BASE_REF"
          else
            precious lint -q --all
          fi
```

**Conditional lines:**

- Add the `crate-ci/typos` line to `projects:` **only when T1 wired the `[commands.typos]` block.** Otherwise omit it so the install step doesn't pull a tool the lint run won't use.
- Skip the `shogo82148/actions-setup-perl`, `perl-actions/setup-cpm`, and `cpm install` steps entirely in typos-only mode (no Perl files in the repo means there are no CPAN tools to install).

**Why the lint command is gated on `github.event_name`:**

The step lints **incrementally on pull requests** (`--git-diff-from` the PR base) and **`--all` on every other event** (`push`, `merge_group`, `workflow_dispatch`, scheduled). Two failure modes this avoids:

- **`--all` on every PR is the wrong default.** It re-lints the whole tree, so unrelated pre-existing lint debt fails an otherwise-clean PR, and it's slower than checking only what the PR changed. `--all` is right for `push`/`merge_group`/scheduled runs — where you *do* want the whole tree green — not for PRs.
- **Gate on `github.event_name`, never on `github.ref`.** `github.base_ref` is populated **only for `pull_request` events**. In a `merge_group` event the ref is `refs/heads/gh-readonly-queue/<branch>/pr-...` and `base_ref` is empty, so a ref-based gate falls through to the incremental arm and runs `precious lint -q --git-diff-from origin/` → `git diff … origin/` → `fatal: ambiguous argument 'origin/': unknown revision`, exit 128, **blocking the merge queue**. Gating on `github.event_name == "pull_request"` keeps the incremental arm scoped to the only event where `base_ref` exists.
- **Pass the GHA context through `env:`, never interpolate `${{ … }}` straight into `run:`.** `github.base_ref` is a branch name, and although GitHub's ref-name validation rejects shell metacharacters today, a template that substitutes `${{ github.base_ref }}` as literal text into the script body is only safe because of that *external* validation — a `"` in the value would close the template's quotes and the rest would execute. Binding the context to `EVENT_NAME` / `BASE_REF` under `env:` and referencing `"$EVENT_NAME"` / `"$BASE_REF"` makes the step safe by construction: the shell receives the values from the environment and never re-parses them as script. This is GitHub's documented hardening guidance for untrusted `${{ }}` values in `run:` steps.
- **`fetch-depth: 0` on `actions/checkout`, and no `git fetch`.** The PR arm's `--git-diff-from "origin/$BASE_REF"` needs full history; see the shallow-checkout and `git fetch` rows in Common Mistakes.
- **`permissions: contents: read` and `persist-credentials: false`.** Per `kitchen-sink:least-privilege-gh-actions`.
- **`merge_group:` is in the trigger list so the merge-queue arm is real.** When a repo enables a merge queue, GitHub fires `merge_group` events; the `else` arm lints `--all` there (a full-tree green gate before the merge lands). The trigger is inert on repos without a merge queue, so it costs nothing to include and keeps the `event_name` gate meaningful. `schedule:` is intentionally omitted — it needs a cron the maintainer must choose; the `else` arm already handles it if they add one.

**Why this shape:**

- `precious` is the single entry point — no per-tool step.
- `oalders/install-ubi-action` installs precompiled binaries (precious + omegasort + typos are Rust/Go); skips compile time. The input is `projects:` (newline-delimited list of `owner/repo` slugs passed to `ubi --project`). Always pass `GITHUB_TOKEN: ${{ secrets.GITHUB_TOKEN }}` under `with:` — ubi pulls binaries through the GitHub releases API, and without an authenticated token the unauthenticated rate limit fails the install step intermittently.
- `setup-cpm` installs `cpm`, and the explicit `cpm install -g` run step installs the two CPAN tools precious shells out to.
- A single recent stable Perl is enough for the lint job; nothing in this job exercises older Perls.
- The `timeout-minutes` line carries the default marker defined in `tune-gh-actions-timeouts`; write the comment verbatim so that skill can later tighten the value.
- `branches: [<default>]` + workflow-level `concurrency:` block — same conventions as `tune-perl-ci`. Resolve the default branch with the `git symbolic-ref` command shown above and substitute before writing the file.

**Lint job and build jobs:** the generated `lint.yml` is a standalone workflow with no build job, so the `precious` job declares no `needs:`. If you instead add a precious-lint job to a workflow that already contains a build job, that lint job **must** declare `needs: <build-job>` — running lint against a tree whose build is already failing wastes a runner and clutters the failure signal.

**Idempotency:** if `.github/workflows/lint.yml` already exists, parse it and classify the lint step:

- **Already the gated form** (an `event_name == "pull_request"` branch running `--git-diff-from`, with an `--all` else arm, and no `git fetch` in the incremental arm): leave it alone — no-op.
- **The gated form whose incremental arm still runs `git fetch origin "$BASE_REF:refs/remotes/origin/$BASE_REF"`** (what earlier versions of this skill emitted): drift. Remove that line in place and commit. If that job's checkout doesn't already set `fetch-depth: 0`, add it in the same edit: without the fetch, only a full-history checkout provides `origin/$BASE_REF` for the diff. The fetch fails on a private repo once T8 stops checkout persisting credentials.
- **Plain unconditional `precious lint --all`** (the shape earlier versions of this skill emitted): this is now **drift, not canonical.** Upgrade it in place to the gated `github.event_name` pattern above, preserving the rest of the workflow, and commit. If you cannot edit it safely without disturbing surrounding customisation, surface the drift line (`T5: lint step runs unconditional 'precious lint --all'; upgrade to the event_name-gated incremental pattern`) and skip rather than guess.
- **A ref-gated incremental pattern** (`if [ "${{ github.ref }}" = … ]` choosing between `--all` and `--git-diff-from`): flag as drift — this is the merge-queue-breaking shape (`base_ref` is empty outside `pull_request`). Upgrade it to gate on `github.event_name`, or surface the drift line and skip if it's entangled with other customisation.
- **Any other shape** (e.g. installs precious from source, per-tool steps): surface the drift and skip — do not overwrite a hand-rolled workflow.

T5 writes `timeout-minutes` only in a freshly written `lint.yml`; it never adds or changes one in an existing file — `tune-gh-actions-timeouts` sets that from run history.

**Verify:** `python3 -c 'import yaml; yaml.safe_load(open(".github/workflows/lint.yml"))'` exits 0; the lint step gates on `github.event_name` (not `github.ref`), binds the GHA context to `env:` (`EVENT_NAME` / `BASE_REF`) rather than interpolating `${{ … }}` into `run:`, and its incremental arm diffs against `origin/$BASE_REF` with no `git fetch`; the `checkout` step sets `fetch-depth: 0`; if T5 wrote the file fresh, the `precious` job sets `timeout-minutes`.

### 6. Add `.githooks/pre-commit` hook for `precious lint`

**What:** add a checked-in shell script at `.githooks/pre-commit` that runs `precious lint --staged` and blocks direct commits to the default branch. The hook lives in a tracked `.githooks/` directory; contributors activate it by pointing git at that directory with a **relative** `core.hooksPath`. The script self-installs via `.githooks/pre-commit --init`, which runs `git config core.hooksPath .githooks`. No symlink into `.git/hooks`, and no external hook framework (no `pre-commit` Python package, no lefthook).

**Canonical script:**

```sh
#!/bin/sh
# Pre-commit hook: enforce `precious lint` on staged files and
# block direct commits to the default branch.
#
# Install (run once per clone):
#   .githooks/pre-commit --init
# which is shorthand for:
#   git config core.hooksPath .githooks

set -eu

if [ "${1:-}" = "--init" ]; then
    # Point git at the checked-in hooks directory with a RELATIVE path.
    # git chdir's into each worktree's own root before running a hook, so a
    # relative core.hooksPath resolves to .githooks inside whichever worktree
    # is committing -- including a sandboxed linked worktree, where `.git` is
    # a file and an absolute path would point outside the sandbox (or at
    # another worktree's tree). core.hooksPath lives in the shared common
    # .git config, so this one command covers every current and future
    # worktree of this repo on this machine.
    git config core.hooksPath .githooks
    echo "Configured core.hooksPath=.githooks (covers every worktree of this repo)."
    exit 0
fi

# Anchor to the working-tree root before doing anything else. Git exports
# GIT_DIR into the hook environment, so `--show-toplevel` resolves the right
# tree even when a wrapper invokes `git commit` from a directory outside (or
# beside) the repo. Without this, `precious lint --staged` runs from that
# foreign cwd, fails to find precious.toml, and the hook breaks.
cd "$(git rev-parse --show-toplevel)"

# Block direct commits to the default branch.
default_branch="main"   # ← skill substitutes the resolved default branch here
branch=$(git symbolic-ref --short HEAD 2>/dev/null || true)
if [ "$branch" = "$default_branch" ]; then
    echo "ERROR: Direct commits to '$default_branch' branch are not allowed." >&2
    echo "Please create a feature branch instead:" >&2
    echo "  git checkout -b feature/your-feature-name" >&2
    exit 1
fi

# Run precious lint on staged files
if ! precious lint -q --staged; then
    echo "pre-commit hook failed: precious lint found issues with staged files" >&2
    echo "Please run 'precious tidy -q --staged' and try again" >&2
    exit 1
fi
```

**Resolve the default branch before writing the script.** Use the same recipe as T5:

```bash
git symbolic-ref --short refs/remotes/origin/HEAD 2>/dev/null | sed 's@^origin/@@'
```

Substitute the resolved name (or fall back to `main`) into `default_branch="..."`. A repo on `master` with `default_branch="main"` would silently never trigger the guard.

**Why this shape:**

- **Native POSIX `sh`, no framework.** Contributors don't need to install the `pre-commit` Python package, lefthook, or husky. The only requirement is `precious` on `PATH` — same as CI.
- **Checked-in `.githooks/` + relative `core.hooksPath`, not a symlink into `.git/hooks`.** This is the [git-worktree-gotchas](https://www.olafalders.com/2026/09/16/git-worktree-gotchas/#git-hooks-in-a-sandboxed-linked-worktree) fix. `.git/hooks` is not a checked-in directory, and the old approach symlinked into it — which breaks in a sandboxed linked worktree, where `.git` is a *file* pointing into the common git dir and the resolved hooks path may sit outside the sandbox (or point at the wrong worktree). Keeping the hook in a tracked `.githooks/` directory and setting a **relative** `core.hooksPath` sidesteps this: git chdir's into each worktree's own root before running a hook, so `.githooks` resolves to a directory inside that same worktree, inside the sandbox.
- **`.githooks/pre-commit --init` self-installs — it runs `git config core.hooksPath .githooks`.** One command per clone. The skill mentions it in the commit body; no extra setup script, Makefile target, or README surgery required (leave docs to the maintainer's judgment).
- **Set the RELATIVE path, never an absolute one.** `--init` hardcodes the literal `.githooks` so a contributor can't accidentally set an absolute path (e.g. `git config core.hooksPath "$(pwd)/.githooks"`), which would bind every worktree's hooks to one worktree's directory and defeat the whole point. The path in `core.hooksPath` must stay relative.
- **`core.hooksPath` lives in the shared common `.git` config.** Setting it once covers every worktree of the repo — current and future — on that machine. Contributors don't re-run `--init` per worktree.
- **Default-branch guard.** Mirrors the same "no direct commits to main" policy that CI's branch-protection rules enforce server-side. Catches it before the push, with a clearer error message.
- **`precious lint -q --staged`, not `--all`.** Fast on every commit; matches what's about to land. `--all` is CI's job (T5).
- **Lint, not tidy.** A hook that rewrites files behind the contributor is surprising. Lint fails loudly; the contributor runs `precious tidy` themselves and re-stages — same UX as CI failures.
- **`|| true` on `git symbolic-ref`.** `set -eu` would otherwise abort the script on a detached HEAD (rebase, bisect). The branch guard then sees `branch=""`, which never matches `default_branch`, so the lint check still runs.
- **`cd "$(git rev-parse --show-toplevel)"` before the checks.** Git runs hooks from the worktree root in the common case, but wrapper scripts that invoke `git commit` from a directory outside (or beside) the repo — relying on `GIT_DIR`/`GIT_WORK_TREE` in the environment — leave the hook's cwd outside the tree. `precious lint --staged` then walks up from a foreign cwd, never finds `precious.toml`, and the hook fails. The `cd` anchors every subsequent command to the repo root; `--show-toplevel` resolves correctly because git exports `GIT_DIR` into the hook environment.

**Activation:** writing `.githooks/pre-commit` does NOT enable the hook. Each contributor runs `.githooks/pre-commit --init` (equivalently, `git config core.hooksPath .githooks`) once after clone. Because `core.hooksPath` lives in the shared common `.git` config, that single run covers every worktree. Mention this in the commit body.

**Optional: `make init` convenience target.** Offer the maintainer a `Makefile` `init` target so activation is a memorable `make init` instead of the raw `git config` line:

```makefile
.PHONY: init
init:
	git config core.hooksPath .githooks
```

- **Recipe lines are tab-indented**, not spaces — a leading-space recipe fails with `missing separator`.
- **If a `Makefile` (or `GNUmakefile`) already exists at repo root:** fold the `git config core.hooksPath .githooks` line into it. If there's no `init` target, append the target above (and a `.PHONY: init` line). If an `init` target already exists, add the `git config` line to its recipe unless it already runs it (**NO-OP** in that case) — and add `init` to any existing `.PHONY:` list. Do NOT clobber other targets or a hand-written `init`; if the existing `init` does something unrelated and folding the line in is ambiguous, surface a drift line and leave it.
- **If no `Makefile` exists:** don't create one unprompted — a whole Makefile for a single target is heavier than the `--init` command already provides. Note it as an available option in the report (and offer to add it if the user wants the `make init` route). Create the one-target Makefile only when the user opts in.
- **dzil repos:** a hand-written root `Makefile` sits next to the dzil-generated `Makefile.PL` build flow and `Git::GatherDir` will sweep it into the tarball. Prefer the `.githooks/pre-commit --init` route here; only add a `Makefile` if the user asks, and if you do, prune it the same way (`filename = Makefile` in `[PruneFiles]`).
- **Idempotency:** if `make init` (or an existing `init` target) already runs `git config core.hooksPath .githooks`, **NO-OP**.

**Idempotency:**

- If `.githooks/pre-commit` already exists and `grep -q 'precious lint' .githooks/pre-commit` returns true, **NO-OP** (assume the user's version is canonical-equivalent; do not auto-rewrite).
- If `.githooks/pre-commit` exists but does NOT mention `precious lint`, surface a drift line (`T6 skipped: .githooks/pre-commit exists but does not invoke precious lint; review manually`) and skip — don't overwrite a hand-rolled hook.
- If `.githooks/pre-commit` does not exist, write it.

**Other-framework / legacy-location detection — skip T6 with a drift line if any of these is present:**

- `.pre-commit-config.yaml` (Python `pre-commit` framework)
- `lefthook.yml` or `.lefthook.yml` at repo root
- `.husky/` directory at repo root
- `scripts/pre-commit` that invokes `precious lint` — the **legacy symlink-based hook** an earlier version of this skill emitted. Surface a drift line recommending migration to `.githooks/pre-commit` + a relative `core.hooksPath` (`T6 skipped: legacy scripts/pre-commit found; migrate to .githooks/pre-commit and 'git config core.hooksPath .githooks'`) and skip — don't run two competing hook setups.
- `core.hooksPath` git config already set to a value **other than** `.githooks` (`git config --get core.hooksPath`) where that directory contains a `pre-commit` script — a competing setup owns the hooks path.

Surface a drift entry naming the conflicting framework or path; do NOT write `.githooks/pre-commit`. Two competing hook setups is worse than none. (A `core.hooksPath` already set to `.githooks` is this skill's own target, not a conflict — proceed.)

**dist.ini exclusion (dzil repos only):**

If `dist.ini` exists at repo root, `.githooks/pre-commit` is a developer-only file and must not ship in the CPAN tarball. Add (or extend) a `[PruneFiles]` block in `dist.ini` so dzil drops it from the manifest:

```ini
[PruneFiles]
filename = .githooks/pre-commit
```

- If `[PruneFiles]` already exists, append `filename = .githooks/pre-commit` to it. Do NOT introduce a second `[PruneFiles]` section — `Config::MVP` accepts it but the duplicate-section noise is confusing.
- If an existing `[PruneFiles]` block already lists `.githooks/pre-commit` (exact match) or a `match =` regex that covers it (e.g. `match = ^\.githooks/`), **NO-OP** on the dist.ini edit.
- Skip this sub-step entirely if `dist.ini` does not exist (greenfield / typos-only / non-dzil Perl repo).
- Bundle the dist.ini edit into the same T6 commit as `.githooks/pre-commit` — they're a logical unit, and the exclusion is meaningless without the file it excludes.

After editing `dist.ini`, re-run `dzil build --no-tgz` and confirm `.githooks/pre-commit` is absent from the build output (`find <DistName>-*/ -path '*/.githooks/pre-commit'` returns nothing). Then revert regenerated build artefacts the same way T4 does (`git checkout -- META.json Makefile.PL README.md Changes`; `rm -rf <DistName>-*/ <DistName>-*.tar.gz`) — commit only `dist.ini` and `.githooks/pre-commit`.

**Why prune, not gitignore:** dzil's `Git::GatherDir` reads `git ls-files`, and the script is intentionally tracked (contributors need it on clone; `core.hooksPath=.githooks` points at a directory that must contain the `pre-commit` file). Gitignoring it would untrack it, so the hook would be missing on a fresh clone and never run. `[PruneFiles]` is the right lever: tracked in git, omitted from the dist.

**Verify:**

- `sh -n .githooks/pre-commit` exits 0 (POSIX syntax check).
- `[ -x .githooks/pre-commit ]` — executable bit set (the skill must `chmod +x` before staging; with `core.hooksPath` set, git silently skips a non-executable hook file).
- `grep -q 'default_branch="' .githooks/pre-commit && ! grep -q 'default_branch="main"   # ←' .githooks/pre-commit` if the resolved branch was anything other than `main` — ensures the placeholder substitution actually happened.
- `grep -q 'precious lint' .githooks/pre-commit` — the precious invocation survived.
- If `dist.ini` exists: `dzil build --no-tgz` exits 0 AND `find <DistName>-*/ -path '*/.githooks/pre-commit'` returns nothing — confirms the prune landed.

### 7. SHA-pin `uses:` refs

**What:** apply `kitchen-sink:pin-gh-actions` to the whole of `.github/workflows/lint.yml`, including its `.github/dependabot.yml` step; both files' edits go in this transform's one commit. Load that skill with the Skill tool; it prints `Base directory for this skill: <dir>`, the `<skill base dir>` of its `pin_actions.py`. Skip when `.github/workflows/lint.yml` does not exist.

**Why its own transform:** an existing `lint.yml` that T5 leaves alone (already gated, or drift) still needs its tag pins fixed, and a separate commit keeps that revertable.

**Verify:** the `kitchen-sink:pin-gh-actions` Verify checks pass for `lint.yml` and `.github/dependabot.yml`.

### 8. Least-privilege token and checkout

**What:** apply `kitchen-sink:least-privilege-gh-actions` to `.github/workflows/lint.yml` as this transform's one commit. Skip when `.github/workflows/lint.yml` does not exist. T8 covers only `lint.yml`; for a lint job T5 adds to another workflow file, run `kitchen-sink:least-privilege-gh-actions` on that file separately. Load that skill with the Skill tool; it prints `Base directory for this skill: <dir>`, the `<skill base dir>` of its `check_workflow.py`. Pass the judgement inputs from its step 1.

**Why its own transform:** an existing `lint.yml` that T5 leaves alone (already gated, or drift) still needs a least-privilege token and checkout, and a separate commit keeps that revertable.

**Outcome:** from that skill's `--apply` run: DRIFT when its `action` is `skip`, else APPLY when the skill changes `lint.yml`, else NO-OP. Add the `drift` field of that skill's last run (its step 4 `--verify` if that ran, else the `--apply` run) to the drift count D in Algorithm step 3, per the drift rule in the `check_workflow.py` docstring, whatever the outcome; each counted entry is one drift item.

**Verify:** the `kitchen-sink:least-privilege-gh-actions` Verify passes for `lint.yml`.

## Algorithm

```
1. Detect mode (migrate / greenfield / tune / typos-only). Exit clean if no Perl files AND no typos config.
2. For each transform T1..T8, classify into one of:
   - NO-OP:   change set is empty; skip silently.
   - APPLY:   change set is non-empty AND it is safe to write
              (the transform's per-step rules don't say "report drift").
              Apply, verify, stage, commit.
   - DRIFT:   change set is non-empty BUT the transform's per-step rules
              say "surface drift and skip" (e.g. T1 in tune mode when a
              block exists but differs from canonical; T5 when an
              existing lint.yml uses a different shape). Record the
              per-key diff for the final report; do NOT write or commit.
   On verification failure during APPLY: STOP, leave files unstaged,
   surface the error.
3. Report: "Applied N transforms across M files in K commits; surfaced D drift items."
```

Each transform produces at most one commit. NO-OP and DRIFT outcomes produce no commit; DRIFT outcomes are accumulated and printed at the end of the report.

Suggested commit subjects:

| # | Commit subject |
|---|---|
| 1 | `precious: add canonical config` (greenfield) / `precious: refresh canonical config` (migrate) |
| 2 | `perltidy: consolidate profile to .perltidyrc and drop -b` |
| 3 | `tidyall: delete config files and ignore entries` |
| 4 | `dist.ini: drop Code::TidyAll plugin and prereqs` |
| 5 | `ci: add precious lint job` |
| 6 | `hooks: add .githooks/pre-commit for precious lint` |
| 7 | `ci: SHA-pin lint.yml actions` (or `dependabot: add github-actions updates` when only `dependabot.yml` changes) |
| 8 | `ci: least-privilege lint.yml token and checkout` |

Every commit ends with a blank line then the `Co-authored-by` trailer from `docs/attribution.md`
(display name = the model running at runtime).

## Worked Example

Repo: a `@Author::OALDERS`-shaped Perl distribution mid-migration.

### Before

```
dist.ini
perltidyrc            # visible duplicate, tidyall-managed (no -b)
.perltidyrc           # canonical, contains -b from manual perltidy use
.tidyallrc
.tidyall.d/           # cache, gitignored
.gitignore            # includes ".tidyall.d/"
.github/workflows/dzil-build-and-test.yml
```

`dist.ini`:

```ini
name    = Acme-Foo
author  = Olaf Alders <olaf@example.com>
version = 1.23

[@Author::OALDERS]
```

`.tidyallrc`:

```
[PerlTidy]
select = **/*.{pl,pm,t}
argv = --profile=$ROOT/perltidyrc

[Test::Vars]
select = lib/**/*.pm

[SortLines::Naturally]
select = .gitignore

[UniqueLines]
select = .stopwords
```

### After

Seven commits land (T8 is a no-op, see item 8):

1. `precious: add canonical config` — new `precious.toml` at repo root with four canonical blocks (no `perlcritic` block, since the tidyall config didn't have `[PerlCritic]`; no `typos` block, since the repo has no typos config). Because this is a dzil repo and the `[@Author::OALDERS]` bundle owns `[Git::GatherDir]`, the same commit also keeps `precious.toml` out of the dist by appending `filename = precious.toml` to a `[PruneFiles]` block — `exclude_filename` isn't reachable from `dist.ini` when the bundle owns the gather step (see `working-with-dist-zilla` §7). Its commit message ends with a blank line then the trailer from `docs/attribution.md`:

   ```
   precious: add canonical config

   Co-authored-by: Claude <running model> <noreply@anthropic.com>
   ```
2. `perltidy: consolidate profile to .perltidyrc and drop -b` — `perltidyrc` removed (it was the tidyall-managed copy and matched `.perltidyrc` modulo formatting); `.perltidyrc` kept with `-b` stripped, and kept out of the dist the same way — `filename = .perltidyrc` appended to the same `[PruneFiles]` block.
3. `tidyall: delete config files and ignore entries` — `.tidyallrc` removed; `.gitignore` no longer mentions `.tidyall.d/`.
4. `dist.ini: drop Code::TidyAll plugin and prereqs` — bundle line + `[RemovePrereqs]` + `[Prereqs / DevelopRequires]`:

   ```ini
   [@Author::OALDERS]
   -remove = Test::TidyAll
   -remove = Modules for use with tidyall

   [RemovePrereqs]
   remove = Code::TidyAll
   remove = Code::TidyAll::Plugin::SortLines::Naturally
   remove = Code::TidyAll::Plugin::Test::Vars
   remove = Code::TidyAll::Plugin::UniqueLines
   remove = Test::Code::TidyAll
   remove = Test::Vars
   remove = Pod::Wordlist
   remove = Parallel::ForkManager

   [Prereqs / DevelopRequires]
   App::perlvars = 0
   ```

5. `ci: add precious lint job` — new `.github/workflows/lint.yml` as specified above.
6. `hooks: add .githooks/pre-commit for precious lint` — new `.githooks/pre-commit` (executable bit set) with `default_branch="main"` substituted from the resolved default branch, plus `filename = .githooks/pre-commit` appended to the same `[PruneFiles]` block that T1/T2 started, so the hook script doesn't ship in the CPAN tarball. By now the block lists all three dev-only files:

   ```ini
   [PruneFiles]
   filename = precious.toml
   filename = .perltidyrc
   filename = .githooks/pre-commit
   ```

   Commit body notes that contributors activate the hook once per clone with `.githooks/pre-commit --init` (or `git config core.hooksPath .githooks`), which the shared `.git` config then applies to every worktree.
7. `dependabot: add github-actions updates` — T5 already wrote SHA pins, so this commit only adds the `github-actions` entry to `.github/dependabot.yml` (the repo had none), tuned per `kitchen-sink:tune-dependabot-config`.
8. No commit — T5 wrote `permissions: contents: read` and `persist-credentials: false` into the fresh `lint.yml`, so T8 is a no-op.

`cpanfile` is regenerated by T4's `dzil build` and is the only build-output file committed alongside `dist.ini`; `META.json`, `Makefile.PL`, `README.md` are reverted.

## Verification

After **each** transform, before committing:

| # | Verification |
|---|---|
| 1 | `precious config list` exits 0; otherwise `python3 -c 'import tomllib; tomllib.loads(open("precious.toml","rb").read().decode())'` |
| 2 | `grep -E '(^\|\s)(-b\|--backup-and-modify-in-place)(\s\|$)' .perltidyrc` returns nothing; `git ls-files perltidyrc` returns nothing |
| 3 | `git ls-files \| grep -E '(^\|/)tidyall'` returns nothing; `.gitignore` has no `tidyall` line |
| 4 | `dzil build --no-tgz` exits 0; `grep -E '(Code::TidyAll\|Test::Vars\|Pod::Wordlist\|Parallel::ForkManager)' <DistName>-*/META.json` returns nothing |
| 5 | `python3 -c 'import yaml; yaml.safe_load(open(".github/workflows/lint.yml"))'` exits 0; the lint step gates on `github.event_name` (not `github.ref`), binds `EVENT_NAME`/`BASE_REF` via `env:` (no `${{ … }}` in `run:`), has a `--git-diff-from origin/$BASE_REF` PR arm with no `git fetch` and an `--all` else arm, and `checkout` uses `fetch-depth: 0`; if T5 wrote the file fresh, the `precious` job sets `timeout-minutes` |
| 6 | `sh -n .githooks/pre-commit` exits 0; `[ -x .githooks/pre-commit ]`; `grep -q 'precious lint' .githooks/pre-commit`; if a `make init` target was added, it runs `git config core.hooksPath .githooks`; if `dist.ini` exists, `dzil build --no-tgz` exits 0 and `find <DistName>-*/ -path '*/.githooks/pre-commit'` returns nothing |
| 7 | the `kitchen-sink:pin-gh-actions` Verify checks pass for `lint.yml` and `.github/dependabot.yml` |
| 8 | the `kitchen-sink:least-privilege-gh-actions` Verify passes for `lint.yml`; a relayed violation is counted per T8's Outcome and does not stop the run, and only exit 2 fails it |

Do not auto-revert on failure — that hides bugs in the skill. Stop and surface the failure for human inspection.

## Common Mistakes

| Mistake | Why it's wrong | Fix |
|---|---|---|
| `dzil build` errors with `file does not exist` after T3 | `Git::GatherDir` reads `git ls-files`; unstaged deletions still show up | `git add -u` (or `git rm`) the tidyall files **before** running `dzil build` in T4 |
| `[RemovePrereqs]` placed before the bundle | `[RemovePrereqs]` only sees prereqs from plugins listed earlier | Move `[RemovePrereqs]` **after** the `[@Author::*]` line |
| `[RemovePrereqs]` uses `-remove =` | Dash-form is PluginBundle syntax; Config::MVP raises `multiple values given for property -remove` | Use `remove =` (no dash) inside `[RemovePrereqs]` |
| Committing regenerated `META.json` / `Makefile.PL` / `README.md` after T4 | These are build-output noise; the next release commit regenerates cleanly | Revert them; commit only `dist.ini` and `cpanfile` |
| Leaving `-b` in `.perltidyrc` | precious manages backups via `--backup-file-extension=/`; `-b` produces stray backup files | Strip `-b` in T2 |
| Keeping both `perltidyrc` and `.perltidyrc` | perltidy reads `.perltidyrc` by default; the visible duplicate is the tidyall-managed copy | Delete the visible duplicate; keep `.perltidyrc` |
| Wiring up `perlcritic` in `precious.toml` when it wasn't enforced before | Widens the scan set; suddenly fails a previously-clean tree on style nits | Only add the `perlcritic` block when tidyall/dist.ini already auto-enforced it (see Scope Detection for the four distinct cases — `.perlcriticrc` alone is NOT enforcement) |
| Wiring up `typos` in `precious.toml` without a typos config | Introduces a new lint dimension on a previously-clean tree; users get noisy false positives | Only emit the `typos` block when `typos.toml` / `_typos.toml` / `.typos.toml` exists at repo root |
| Adding `crate-ci/typos` to the ubi `projects:` list without wiring the `typos` command | CI installs a tool the lint run won't use; wastes a download and confuses readers | Add `crate-ci/typos` to T5 only when T1 wired the typos block |
| Using `tools:` for the ubi-action input | `oalders/install-ubi-action` reads `inputs.projects`, not `inputs.tools` — unknown inputs are silently dropped, so no binaries get installed and `precious lint --all` fails on missing commands | Use `projects:` (the documented input name) |
| Pinning an action to a tag (`@v1`, `@v0.0.6`) | A tag can be moved to different code, and not every action has a `v1` | Pin a commit SHA with a version comment per `kitchen-sink:pin-gh-actions` |
| Omitting `GITHUB_TOKEN` from the `install-ubi-action` step | ubi hits the GitHub releases API unauthenticated; the lower rate limit fails the install step intermittently | Pass `GITHUB_TOKEN: ${{ secrets.GITHUB_TOKEN }}` under the action's `with:` |
| Adding a precious-lint job to a workflow that has a build job, with no `needs:` | Lint burns a runner while the build is already broken; the failure signal is muddied | Give the lint job `needs: <build-job>` whenever it shares a workflow with a build job |
| Running `precious lint --all` unconditionally on every event | Re-lints the whole tree on every PR, so unrelated pre-existing lint debt fails an otherwise-clean PR, and it's slower than checking only the diff | Gate on `github.event_name == "pull_request"` (bind it to `EVENT_NAME` via `env:`): incremental `--git-diff-from "origin/$BASE_REF"` on PRs, `--all` otherwise |
| Gating the incremental arm on `github.ref` instead of `github.event_name` | `github.base_ref` is empty outside `pull_request`, so in a `merge_group` event the diff arm runs `--git-diff-from origin/` → `fatal: ambiguous argument 'origin/'`, exit 128, blocking the merge queue | Gate on `github.event_name`; only `pull_request` events populate `base_ref` |
| Adding a `git fetch` of the base branch before the incremental diff | With `persist-credentials: false` the fetch has no credentials and fails on a private repo; `fetch-depth: 0` already fetched `origin/<base_ref>` for a PR against any base | Drop the fetch and diff against `"origin/$BASE_REF"` |
| Interpolating `${{ github.base_ref }}` directly into the lint step's `run:` block | Untrusted context substituted as literal script text is only safe because GitHub's ref-name validation happens to reject shell metacharacters — a template that relies on that external check is fragile | Bind `BASE_REF`/`EVENT_NAME` under `env:` and reference `"$BASE_REF"` / `"$EVENT_NAME"`; safe by construction (GitHub's documented hardening guidance) |
| Leaving `actions/checkout` at the default shallow depth | `--git-diff-from <base>` needs the merge base; a `fetch-depth: 1` clone can omit it, so the diff fails or over-reports on long-lived branches | Set `fetch-depth: 0` on the `checkout` step |
| Adding `App::perlvars` to runtime prereqs | It's a develop-only tool | Use `[Prereqs / DevelopRequires]` |
| Bundling all eight transforms into one commit | Can't revert one transform without the others | One commit per transform |
| Overwriting an existing `.github/workflows/lint.yml` | The user may have a custom lint shape | Detect drift, surface it, skip — don't overwrite hand-rolled workflows |
| Guessing the tidyall prereqs-block moniker | Bundle authors pick these ad-hoc; `'Modules for use with tidyall'` is `@Author::OALDERS`-specific | `perldoc -lm Dist::Zilla::PluginBundle::Author::Foo` and read the source |
| Hardcoding `default_branch="main"` in `.githooks/pre-commit` on a `master` repo | The branch guard silently never fires; direct commits to `master` slip through | Resolve via `git symbolic-ref --short refs/remotes/origin/HEAD` before writing T6 — same recipe as T5 |
| Forgetting `chmod +x .githooks/pre-commit` before staging | With `core.hooksPath` set, git silently skips a non-executable hook file; `git commit` skips it with no warning | `chmod +x .githooks/pre-commit` before `git add` in T6; verify with `[ -x .githooks/pre-commit ]` |
| Writing `.githooks/pre-commit` when `.pre-commit-config.yaml` or `lefthook.yml` already exists | Two competing hook frameworks; contributors don't know which one is authoritative | Detect competing frameworks in T6's pre-write check; surface drift and skip |
| Adding `.githooks/pre-commit` to a dzil repo without pruning it | `Git::GatherDir` picks it up and ships a dev-only hook in the CPAN tarball; CPAN users get a useless script in their installed share dir | Append `filename = .githooks/pre-commit` to `[PruneFiles]` in `dist.ini` as part of T6, then re-run `dzil build --no-tgz` and confirm the file is absent from the build output |
| Writing `precious.toml` / `.perltidyrc` to a dzil repo without excluding them | `Git::GatherDir` sweeps the generated dev configs into the CPAN tarball, where they're dead weight | Exclude in T1/T2: `exclude_filename` on an explicit `[Git::GatherDir]`, else append to `[PruneFiles]`; rebuild and confirm absence (see `working-with-dist-zilla` §7) |
| Gitignoring `.githooks/pre-commit` instead of pruning it | `core.hooksPath=.githooks` points at the directory; untracking the file means contributors don't get it on clone and the hook never runs | Keep it tracked; use `[PruneFiles]` to drop it from the dist only |
| Symlinking into `.git/hooks`, or setting an **absolute** `core.hooksPath` | `.git/hooks` isn't checked in, and in a sandboxed linked worktree `.git` is a file whose resolved hooks path can sit outside the sandbox or point at another worktree; an absolute `core.hooksPath` binds every worktree to one directory | Keep the hook in a tracked `.githooks/` dir and set a **relative** `core.hooksPath` (`git config core.hooksPath .githooks`); git chdir's into each worktree root first, so it resolves inside that worktree (see [git-worktree-gotchas](https://www.olafalders.com/2026/09/16/git-worktree-gotchas/#git-hooks-in-a-sandboxed-linked-worktree)) |
| Using tabs vs spaces wrong in the optional `make init` target | A space-indented Makefile recipe fails with `missing separator` | Indent recipe lines with a literal tab |
| Runtime hook assumes cwd is the repo root | A wrapper that runs `git commit` from a directory outside/beside the repo (via `GIT_DIR`/`GIT_WORK_TREE`) leaves the hook's cwd outside the tree; `precious lint --staged` can't find `precious.toml` and the hook breaks | `cd "$(git rev-parse --show-toplevel)"` at the top of the runtime path, after the `--init` block |

## Red Flags

- **`multiple values given for property -remove`** → `-remove =` used inside `[RemovePrereqs]`; drop the dash.
- **`dzil build` says "file does not exist"** → tidyall files deleted from disk but not staged; `git add -u`.
- **PR diff includes ~100 lines of regenerated `META.json` / `Makefile.PL`** → T4's cleanup step skipped; revert those files.
- **`precious lint --all` passes locally but the new CI job fails on `omegasort` (or any other binary)** → `oalders/install-ubi-action` step missing, using `tools:` instead of `projects:` (silently dropped → nothing installed), or wrong slug in `projects:`; check the input key is `projects:` and the slug is `houseabsolute/omegasort`.
- **The merge queue fails with `fatal: ambiguous argument 'origin/': unknown revision or path not in the working tree`** → the lint step's incremental arm is gated on `github.ref` (or runs unconditionally) instead of `github.event_name`. `github.base_ref` is empty in `merge_group`/`push`, so `--git-diff-from origin/` has no ref. Gate on `github.event_name == "pull_request"` so the diff arm only runs where `base_ref` is populated.
- **`--git-diff-from origin/<base>` fails with `unknown revision`** → the checkout is shallow; set `fetch-depth: 0` (see the shallow-checkout and `git fetch` rows in Common Mistakes).
- **A workflow run fails immediately with `Unable to resolve action owner/repo@vN, repository or version not found`** → the pinned ref does not exist (e.g. `install-ubi-action@v1` — there is no `v1`); re-pin per `kitchen-sink:pin-gh-actions`.
- **The `install-ubi-action` step fails intermittently with a GitHub API 403 / rate-limit error** → `GITHUB_TOKEN` is missing from the step's `with:`; add `GITHUB_TOKEN: ${{ secrets.GITHUB_TOKEN }}`.
- **`precious config list` errors with TOML parse failure after T1** → quoting issue in the heredoc that generated the file; re-emit `precious.toml` from a real template, not string concatenation.
- **`Test::Vars` still appears in `develop_requires` of `META.json`** → the bundle's tidyall Prereqs block uses a moniker different from `'Modules for use with tidyall'`; read the bundle source and use the right name in `-remove`.
- **`precious lint --all` fails because the `typos` block matches no files** → `path-args = "none"` was dropped from the typos block, so precious is passing per-file paths and typos can't reconcile them with its own tree walk; restore `invoke = "once"` + `path-args = "none"`.
- **`precious config list` errors with a TOML deserialization / unknown-field error** → keys are snake_case (`lint_flags`, `ok_exit_codes`, …). precious uses kebab-case — rewrite with hyphens (`lint-flags`, `ok-exit-codes`).
- **CI installs `typos` but the lint run never invokes it** → T1 didn't emit a `[commands.typos]` block; either remove `crate-ci/typos` from the ubi `projects:` list or add the missing block.
- **Contributor commits directly to `main` and the branch guard never fires** → `.githooks/pre-commit`'s `default_branch=` was set to `main` but the repo is on `master`, OR the hook was never activated on that clone; check that `git config --get core.hooksPath` prints `.githooks` (a *relative* path) and that `.githooks/pre-commit` is executable.
- **Hook fails with `precious.toml` not found (or lints the wrong tree) only under a commit wrapper** → the wrapper runs `git commit` from outside the repo, so the hook's cwd is foreign; the `cd "$(git rev-parse --show-toplevel)"` line is missing from the runtime path. Add it after the `--init` block.
- **`git commit` succeeds despite obvious tidy violations** → either `core.hooksPath` isn't set to `.githooks` (run `.githooks/pre-commit --init` / `git config core.hooksPath .githooks`), or `.githooks/pre-commit` isn't executable so git silently skips it; `chmod +x .githooks/pre-commit` and try again.
- **The hook runs in the main checkout but not in a linked worktree (or vice versa)** → `core.hooksPath` was set to an *absolute* path, so it resolves to one worktree's directory for all of them; reset it to the relative `.githooks` (`git config core.hooksPath .githooks`).
- **`.githooks/pre-commit` shows up in `<DistName>-*/MANIFEST` or the released tarball** → T6's `[PruneFiles]` step was skipped on a dzil repo; append `filename = .githooks/pre-commit` to `[PruneFiles]` in `dist.ini` and rebuild.
- **`precious.toml` or `.perltidyrc` shows up in `<DistName>-*/MANIFEST` or the released tarball** → T1/T2's dist.ini-exclusion step was skipped on a dzil repo; exclude via `exclude_filename` (or `[PruneFiles]` when the bundle owns `[Git::GatherDir]`) and rebuild (see `working-with-dist-zilla` §7).

## Related

- `kitchen-sink:working-with-dist-zilla` — `dzil` patterns this skill leans on (PluginRemover vs RemovePrereqs, `CopyFilesFromBuild` rule, `dzil test --release --author`, and §7's tooling-config exclusion — the canonical `exclude_filename` vs `[PruneFiles]` list this skill defers to for `precious.toml` / `.perltidyrc` / `.githooks/pre-commit`).
- `kitchen-sink:tune-perl-ci` — sister skill for the test workflow; the lint job in T5 follows its conventions (concurrency, default-branch push, `setup-cpm` + an explicit `cpm install` run step). The lint job pins Perl 5.42, so the `version: compat` selector from `tune-perl-ci` transform 6 (which pins cpm `0.998003` for Perls ≤ 5.22) is intentionally omitted here — on 5.42 `setup-cpm` installs the latest cpm anyway.
- `kitchen-sink:tune-gh-actions-timeouts` — owns the `timeout-minutes` marker heuristic.
- [precious on GitHub](https://github.com/houseabsolute/precious) — tool homepage.
- [omegasort on GitHub](https://github.com/houseabsolute/omegasort) — sorter used by `omegasort-gitignore` / `omegasort-stopwords`.
- [App::perlvars on metacpan](https://metacpan.org/pod/App::perlvars) — lint-time replacement for `Test::Vars`.
- [typos on GitHub](https://github.com/crate-ci/typos) — fast content-agnostic spell checker; wired into T1 when a typos config exists.
- [ubi-action](https://github.com/oalders/install-ubi-action) — universal binary installer used by the CI lint job.
- Reference PR: [libwww-perl/WWW-Mechanize-Cached#35](https://github.com/libwww-perl/WWW-Mechanize-Cached/pull/35) — the migration this skill was extracted from.
