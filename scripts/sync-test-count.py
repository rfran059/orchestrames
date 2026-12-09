#!/usr/bin/env python
"""Rewrite the "N tests" figure in README.md to the suite's real size.

`tests/test_orchestrate.py::test_no_shipped_text_asserts_something_we_disproved` asserts the README
count equals the discovered suite size. Its own comment says the count should be "pinned mechanically
instead of trusting a human to bump it" — but the assertion alone does not do that: adding a test turns
the suite red and someone still has to edit README by hand.

This is that mechanical step. Run it after adding or removing tests:

    python scripts/sync-test-count.py          # rewrite
    python scripts/sync-test-count.py --check  # exit 1 if stale (use in CI)

Why the count matters at all: a stale "N tests" is a small lie that makes the whole document suspect,
and this repo has already shipped a README that disagreed with the suite twice.
"""

from __future__ import annotations

import argparse
import re
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
README = ROOT / "README.md"
PATTERN = re.compile(r"(#\s*)(\d+)(\s+tests)")


def real_count() -> int:
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))
    return unittest.defaultTestLoader.discover(str(ROOT / "tests")).countTestCases()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--check", action="store_true",
                    help="do not write; exit 1 if README is stale")
    args = ap.parse_args()

    text = README.read_text(encoding="utf-8")
    m = PATTERN.search(text)
    if not m:
        print("README quotes no test count — nothing to sync", file=sys.stderr)
        return 0

    actual = real_count()
    quoted = int(m.group(2))
    if quoted == actual:
        print(f"OK  README says {quoted} tests, suite has {actual}")
        return 0

    if args.check:
        print(f"STALE  README says {quoted} tests, suite has {actual}", file=sys.stderr)
        return 1

    README.write_text(PATTERN.sub(rf"\g<1>{actual}\g<3>", text, count=1), encoding="utf-8")
    print(f"SYNCED  README {quoted} -> {actual} tests")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
