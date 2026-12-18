#!/usr/bin/env python3
"""Every `uses:` step line in shipped docs and workflows is SHA-pinned.

Run: python3 skills/pin-gh-actions/test_uses_pinned.py

Agents copy the templates in the repo's Markdown verbatim, so a tag pin
there spreads to every repo they touch. Scans every *.md outside docs/
(historical plans) and .git, plus .github/workflows/*.yml and *.yaml.
It checks pin shape only, not that each SHA matches its tag: that needs
the network and is `pin_actions.py verify`.
"""

import glob
import os
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))
sys.path.insert(0, HERE)
from pin_actions import pinned_shape, uses_lines  # noqa: E402


def unpinned(path):
    rel = os.path.relpath(path, ROOT)
    return [f"{rel}:{n}: {value}" for n, value, comment in uses_lines(path) if not pinned_shape(value, comment)]


def scanned_paths():
    md = [
        p
        for p in glob.glob(os.path.join(ROOT, "**", "*.md"), recursive=True)
        if os.path.relpath(p, ROOT).split(os.sep)[0] not in ("docs", ".git")
    ]
    workflows = os.path.join(ROOT, ".github", "workflows")
    return sorted(md + glob.glob(os.path.join(workflows, "*.yml")) + glob.glob(os.path.join(workflows, "*.yaml")))


class TestUsesPinned(unittest.TestCase):
    def test_every_uses_ref_is_sha_pinned_with_version_comment(self):
        paths = scanned_paths()
        self.assertTrue(paths)
        bad = [hit for path in paths for hit in unpinned(path)]
        self.assertFalse(bad, "uses: refs not pinned as @<40-hex sha> # <tag>:\n" + "\n".join(bad))

    def test_unpinned_flags_tag_and_uncommented_sha(self):
        sha = "3d3c42e5aac5ba805825da76410c181273ba90b1"
        lines = [
            "      - uses: actions/checkout@v4\n",
            f"      - uses: actions/checkout@{sha}\n",
            f'      - uses: "actions/checkout@{sha}" # v7.0.1\n',
            '      - uses: "./local-action"\n',
            "      - uses: docker://alpine:3.20\n",
        ]
        with tempfile.NamedTemporaryFile("w", suffix=".yml", delete=False) as fh:
            fh.writelines(lines)
        try:
            bad = unpinned(fh.name)
        finally:
            os.unlink(fh.name)
        self.assertEqual([b.split(":")[1] for b in bad], ["1", "2"])


if __name__ == "__main__":
    unittest.main()
