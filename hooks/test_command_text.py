#!/usr/bin/env python3
"""Tests for command_text, the hooks' shared Bash command parsing.

Run: python3 hooks/test_command_text.py
"""

import unittest

from command_text import runs_git_commit


class RunsGitCommit(unittest.TestCase):
    def test_cases(self):
        cases = [
            # Unterminated quote: bash would not run the command.
            ('echo "oops && git commit -m x', False),
            # Empty quotes are kept so the global flag still has an argument.
            ('git -C "" commit -m x', True),
            ("git -c 'user.name=A B' commit -m x", True),
            # `<<` with no terminator line is not a heredoc.
            ("x=$((1<<2)) && git commit -m y", True),
            # `#` mid-word does not start a comment.
            ("echo a#b && git commit -m y", True),
            ("echo ${#x} && git commit -m y", True),
            ('echo "say \\"hi\\" ; git commit"', False),
            ("echo 'don'\\''t' && git commit -m y", True),
            ("echo 'x && git commit'", False),
            ("# git commit -m x", False),
            ('cat <<< "x" && git commit -m y', True),
        ]
        for command, expected in cases:
            with self.subTest(command=command):
                self.assertEqual(runs_git_commit(command), expected)


if __name__ == "__main__":
    unittest.main()
