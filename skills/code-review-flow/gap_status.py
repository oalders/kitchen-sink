#!/usr/bin/env python3
"""Annotate one Pre-existing gap from its issue searches.

  gap_status.py [--match N]... FILE...

Each FILE holds one `gh issue list --json number,title,state` array. Each
--match names an issue the caller judged to cover the gap; it must appear in
the results. Prints {"status": ..., "issues": [N, ...]}: `tracked` citing the
open matches if any is open, else `previously-closed` citing the closed ones,
else `untracked`. Exits 2 on an unreadable file, a state other than OPEN or
CLOSED, or an unknown --match.
"""

import argparse
import json
import sys


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--match", type=int, action="append", default=[])
    parser.add_argument("files", nargs="+")
    args = parser.parse_args()

    states = {}
    for path in args.files:
        try:
            with open(path, encoding="utf-8") as f:
                issues = json.load(f)
                if not isinstance(issues, list):
                    raise TypeError(type(issues))
                for issue in issues:
                    if issue["state"] not in ("OPEN", "CLOSED"):
                        raise ValueError(issue["state"])
                    states[int(issue["number"])] = issue["state"]
        except (OSError, ValueError, TypeError, KeyError):
            print("gap_status: unreadable search results", file=sys.stderr)
            return 2

    matched = sorted(set(args.match))
    if any(n not in states for n in matched):
        # Only issues the search returned may be cited.
        print("gap_status: --match not in search results", file=sys.stderr)
        return 2

    open_ = [n for n in matched if states[n] == "OPEN"]
    if open_:
        status, issues = "tracked", open_
    elif matched:
        status, issues = "previously-closed", matched
    else:
        status, issues = "untracked", []
    print(json.dumps({"status": status, "issues": issues}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
