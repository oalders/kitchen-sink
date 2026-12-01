#!/usr/bin/env python3
"""PostToolUse Bash hook: suggest reviews after a successful git commit.

This replaces an earlier ``prompt``-type hook that ran an LLM evaluation after
*every* Bash command. Even when that hook correctly decided a command was not a
commit and "stayed silent", the harness still surfaced a
"PostToolUse:Bash hook stopped continuation" notice, which interrupted every
multi-step workflow (fix-gh-issue, debugging sweeps, etc.) after each Bash call.

The gate is now deterministic and cheap: this script reads the PostToolUse
payload on stdin and, for anything that is not a *successful* ``git commit``,
exits silently with no output (zero interruption). Only on a real commit does it
emit ``additionalContext`` asking the model to categorize the changed files and
offer the relevant ``/*-review`` commands via AskUserQuestion, with
``/code-review-intense-flow`` listed first as the default. On ``fix-NNN``
branches (the fix-gh-issue workflow) it instead points only at
``/code-review-intense-flow``, which that workflow requires before a PR and the
require-review-before-pr hook enforces. It stays silent there when that hook
already recorded a review of the branch's diff (``git patch-id``), e.g. after
a squash or reword; patch-id ignores whitespace, so an indentation-only
follow-up commit also counts as reviewed (the same accepted gap as the gate).
If the branch cannot be determined it falls back to the generic menu.

Bias: when in doubt, stay silent. A missed suggestion is harmless; a false
positive re-introduces the interruption this hook exists to remove.
"""

import importlib.util
import json
import os
import re
import subprocess
import sys
import time

# Explicit path: the hook dir is not on sys.path under PYTHONSAFEPATH.
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from command_text import runs_git_commit  # noqa: E402

FIX_BRANCH_RE = re.compile(r"^fix-\d+$")

# Flags that mean "not an actual commit was created", so we skip the suggestion.
NON_COMMITTING = re.compile(r"(?<!\S)(--help|-h|--dry-run)(?!\S)")

# Substrings in git output that indicate the commit did not happen.
FAILURE_MARKERS = (
    "nothing to commit",
    "no changes added to commit",
    "nothing added to commit",
    "fatal:",
    "error:",
)


def is_successful_commit(command: str, response) -> bool:
    """True only when the command created a commit that appears to have succeeded."""
    if not command or not runs_git_commit(command):
        return False
    if NON_COMMITTING.search(command):
        return False

    # tool_response may be a dict (Bash) or a string; normalize to text we scan.
    text = ""
    if isinstance(response, dict):
        if response.get("interrupted"):
            return False
        text = f"{response.get('stdout', '')}\n{response.get('stderr', '')}"
    elif isinstance(response, str):
        text = response

    lowered = text.lower()
    if any(marker in lowered for marker in FAILURE_MARKERS):
        return False
    return True


SUGGESTION = """A git commit just succeeded. Suggest relevant reviews before moving on:

1. Run `git diff HEAD~1 --name-only` to list the committed files.
2. Categorize them:
   - frontend: `.tsx`/`.jsx`/`.vue`/`.svelte`/`.css`/`.scss`/`.sass`/`.less`/`.html`, or under `components/`/`pages/`/`app/`/`assets/`/`src/components/`/`public/`/`static/`;
   - security: paths with `auth`/`login`/`password`/`token`/`session`/`crypto`/`api/`/`permissions`/`roles`, plus `.env*`/`secrets.*`/`credentials.*`/`.htaccess`/`security.txt`/`.env.example`;
   - playwright/e2e: `.spec.`/`.test.` files or `e2e/`/`playwright/`/`__tests__/e2e/` dirs;
   - agent-instructions: `CLAUDE.md`/`AGENTS.md`/`.cursorrules`/`.github/copilot-instructions.md`, or under `.cursor/rules/`/`.claude/` (any `.md`), or `.md` under a `commands/`/`skills/`/`agents/` dir that has a sibling `.claude-plugin/plugin.json` (per plugin subdirectory in a marketplace repo);
   - other: everything else.
3. Use the AskUserQuestion tool (multiSelect: true). List Intense-flow `/code-review-intense-flow` FIRST as the default option (it routes to the general reviewer, security, and the path-matched specialists automatically), then ONLY the specialist review types whose files are present, plus Generic as a fallback: Frontend `/frontend-review`, Playwright `/playwright-review`, Security `/security-review`, Agent-Instructions `/agent-instructions-review`, Generic `/request-review`.
4. Run each selected review sequentially and summarize the findings afterward.
5. List file categories, not every file. If the user declines, drop it and continue — do not nag.

If you are in the middle of another workflow (e.g. fix-gh-issue) that has its own review step, defer to that workflow instead of interrupting it here."""


FIX_BRANCH_SUGGESTION = """A git commit just succeeded on a fix-NNN branch (the fix-gh-issue workflow).

That workflow requires `/code-review-intense-flow` (run it via the Skill tool) against the current HEAD before `gh pr create` / `gh pr ready`, and the require-review-before-pr hook enforces it: the PR command is denied until intense-flow has been run on this HEAD, or on an identical branch diff. Any later commit that changes the branch diff needs a re-review. Do not substitute a single specialist review (e.g. `/security-review`) or offer a menu of reviewers — intense-flow already routes to them.

If you are mid-way through the workflow's own review step, continue it; otherwise run `/code-review-intense-flow` before opening or readying the PR."""


def fix_branch(cwd):
    """The fix-<digits> branch git positively reports in cwd, else None."""
    if not isinstance(cwd, str) or not os.path.isdir(cwd):
        return None
    try:
        proc = subprocess.run(
            ["git", "-C", cwd, "rev-parse", "--abbrev-ref", "HEAD"],
            capture_output=True,
            text=True,
            timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    branch = proc.stdout.strip()
    return branch if FIX_BRANCH_RE.match(branch) else None


def diff_reviewed(cwd, branch) -> bool:
    """True when require-review-before-pr recorded a review of this branch's diff."""
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "require-review-before-pr.py")
    spec = importlib.util.spec_from_file_location("require_review_before_pr", path)
    gate = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(gate)
    # fix_branch's 5s plus this must stay under the 10s hooks.json timeout.
    gate._deadline = time.monotonic() + 3
    mdir, pid = gate.marker_dir(cwd), gate.branch_patch_id(cwd)
    return bool(mdir and pid) and os.path.isfile(os.path.join(mdir, "patch", branch, pid))


def main() -> int:
    try:
        payload = json.load(sys.stdin)
    except (json.JSONDecodeError, ValueError):
        return 0  # fail silent

    command = (payload.get("tool_input") or {}).get("command", "")
    response = payload.get("tool_response")

    if not is_successful_commit(command, response):
        return 0  # silent no-op for everything that is not a successful commit

    cwd = payload.get("cwd")
    branch = fix_branch(cwd)
    if branch:
        try:
            if diff_reviewed(cwd, branch):
                return 0
        except Exception:  # fail open: suggest the review
            pass

    json.dump(
        {
            "hookSpecificOutput": {
                "hookEventName": "PostToolUse",
                "additionalContext": FIX_BRANCH_SUGGESTION if branch else SUGGESTION,
            }
        },
        sys.stdout,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
