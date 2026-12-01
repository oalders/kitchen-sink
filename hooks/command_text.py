"""Shared Bash command parsing for the hooks: find a real `git commit`.

Imported by suggest-review-after-commit.py and require-review-before-pr.py so
both agree on what counts as a commit (#70), while ignoring `git commit` that
only appears in data: heredoc bodies, quoted strings and comments (#264).
"""

import re

# A `git commit` invocation: `git` (with optional global flags like -C path,
# -c key=val, --git-dir=...) followed by the `commit` subcommand. Anchored so it
# does not match `commit` appearing inside a commit message or an unrelated
# string. Word-boundary on `commit` so `git commit-tree` does not match.
GIT_COMMIT_RE = re.compile(
    r"""(?:^|[;&|]|\bthen\b|\bdo\b|&&|\|\|)   # statement boundary
        \s*git\b                               # the git binary
        (?:\s+-{1,2}[^\s]+(?:\s+[^\s-][^\s]*)?)*  # optional global flags/args
        \s+commit(?![-\w])                     # the commit subcommand (not commit-tree)
    """,
    re.VERBOSE,
)

# `<<WORD`, `<<-'WORD'`, `<< "WORD"`, `<<\WORD`; `<<<` is a here-string.
HEREDOC_RE = re.compile(r"""(?<!<)<<(-?)[ \t]*(?:'(\w+)'|"(\w+)"|\\?(\w+))""")

# Characters after which a `#` starts a word (and so a comment).
WORD_START = " \t\n;&|()"


def _strip_heredocs(text: str) -> str:
    pos = 0
    while m := HEREDOC_RE.search(text, pos):
        pos = m.end()
        body = text.find("\n", pos) + 1
        if not body:
            break
        word = m.group(2) or m.group(3) or m.group(4)
        indent = r"\t*" if m.group(1) else ""
        end = re.compile(rf"^{indent}{word}$", re.M).search(text, body)
        # No terminator line: not a heredoc (e.g. `$((1<<2))`), leave it.
        if end:
            text = text[:body] + text[end.end():]
    return text


def strip_data(command: str) -> str:
    """Return command with quoted text emptied (quotes kept), heredoc bodies and comments removed."""
    text = _strip_heredocs(command)
    out = []
    i, n = 0, len(text)
    while i < n:
        c = text[i]
        if c == "\\":
            out.append(text[i:i + 2])
            i += 2
        elif c in "'\"":
            j = i + 1
            while j < n and text[j] != c:
                j += 2 if c == '"' and text[j] == "\\" else 1
            if j >= n:
                break  # unterminated quote: bash would not run the command
            # Keep empty quotes so `git -C "" commit` still has a flag argument.
            out.append(c + c)
            i = j + 1
        elif c == "#" and (i == 0 or text[i - 1] in WORD_START):
            i = text.find("\n", i)
            if i < 0:
                break
        else:
            out.append(c)
            i += 1
    return "".join(out)


def runs_git_commit(command: str) -> bool:
    """True when the command runs `git commit` outside quoted text, heredoc bodies and comments."""
    return bool(GIT_COMMIT_RE.search(strip_data(command)))
