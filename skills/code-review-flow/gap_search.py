#!/usr/bin/env python3
"""Run the issue searches for one Pre-existing gap.

  gap_search.py QUERIES

QUERIES holds one search per line; blank lines are skipped. Runs
`gh issue list --state all --search <query> --json number,title,state
--limit 10` for each and prints the results merged into one JSON array, the
input gap_status.py reads. Exits 2 if a `gh` call fails or prints anything but
a JSON array, or if QUERIES is unreadable.
"""

import json
import subprocess
import sys


def main():
    if len(sys.argv) != 2:
        print("usage: gap_search.py QUERIES", file=sys.stderr)
        return 2
    try:
        with open(sys.argv[1], encoding="utf-8") as f:
            queries = [q.strip() for q in f if q.strip()]
        merged = []
        for query in queries:
            # An argv list, not a shell string: a query is passed verbatim.
            proc = subprocess.run(
                ["gh", "issue", "list", "--state", "all", "--search", query,
                 "--json", "number,title,state", "--limit", "10"],
                capture_output=True, text=True, check=True)
            issues = json.loads(proc.stdout)
            if not isinstance(issues, list):
                raise TypeError(type(issues))
            merged.extend(issues)
    except (OSError, ValueError, TypeError, subprocess.CalledProcessError):
        print("gap_search: issue search failed", file=sys.stderr)
        return 2
    print(json.dumps(merged))
    return 0


if __name__ == "__main__":
    sys.exit(main())
