#!/usr/bin/env python3
"""Report coverage metrics and enforce minimum statement coverage."""

from __future__ import annotations

import json
import sys

MIN_STATEMENT_PERCENT = 90


def main() -> int:
    path = sys.argv[1]
    with open(path, encoding="utf-8") as handle:
        totals = json.load(handle)["totals"]
    statements = int(totals["num_statements"])
    covered_lines = int(totals["covered_lines"])
    branches = int(totals.get("num_branches", 0))
    covered_branches = int(totals.get("covered_branches", 0))
    combined = float(totals["percent_covered"])
    stmt_pct = (covered_lines * 100.0 / statements) if statements else 0.0
    branch_pct = (covered_branches * 100.0 / branches) if branches else 0.0
    print(f"Statement coverage: {covered_lines}/{statements} ({stmt_pct:.2f}%)")
    print(f"Branch coverage: {covered_branches}/{branches} ({branch_pct:.2f}%)")
    print(f"Combined statement/branch coverage: {combined:.2f}%")
    if not statements or stmt_pct < MIN_STATEMENT_PERCENT:
        print(
            f"Statement coverage must be at least {MIN_STATEMENT_PERCENT}%",
            file=sys.stderr,
        )
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
