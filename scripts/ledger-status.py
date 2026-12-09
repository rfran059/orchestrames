#!/usr/bin/env python
"""Print the ledger's status distribution, read from the entries themselves.

The document used to assert its own tallies in prose ("26 are VERIFIED-MARKUP, 4 are BUILD"), which is
exactly how it drifted out of agreement with the entries twice. This derives the numbers instead:

    python scripts/ledger-status.py           # tally + per-entry list
    python scripts/ledger-status.py --check   # exit 1 if any entry claims DONE without recorded
                                              # operator confirmation, a status is undefined, or an
                                              # entry heading carries no status line at all
"""

from __future__ import annotations

import argparse
import re
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
LEDGER = ROOT / "docs" / "REQUEST-LEDGER.md"

# Every status the legend defines. A row using anything else is a typo, and a typo in a status is how
# an unverified entry gets read as verified.
DEFINED = {
    "DONE",
    "VERIFIED-LIVE",
    "VERIFIED-TEST",
    "VERIFIED-MARKUP",
    "BUILD",
    "TODO",
    "?",
}

# Request entries are ###/#### headings. R31/R32/R33 are ##-level judge review-round sections: each
# is a table of defects, not a request with one status. Matching them as entries made the
# missing-status sweep report R31/R32 as forgotten, when the document never meant them to carry a
# single status. R33's status TABLE and R30's second status are still read by the branches below.
ENTRY = re.compile(r"^#{3,4} (R\d+(?:[a-z]|\.\d+)?)\b")
TABLE_ROW = re.compile(r"^\|\s*(R\d+(?:[a-z]|\.\d+)?)\s*\|(.*)$")
STATUS = re.compile(r"^\*\*Status:\*\*\s*`([^`]+)`")
# A backticked capitalised word in a table cell is a STATUS CLAIM, right or wrong. Matching only the
# tokens we happen to define would let an undefined one through as "not a status".
INLINE_STATUS = re.compile(r"`([A-Z][A-Z0-9_-]{1,30})`")
# A DONE may only stand with POSITIVE recorded operator confirmation, and the statement must not
# report a NEGATIVE outcome. "confirmed that it does not work" contains a confirmation verb but
# describes a failure, and matching only the verb certified it.
CONFIRMED = re.compile(r"operator (confirmed|observed|verified)|confirmed by the operator", re.I)
NEGATED = re.compile(
    r"\b(not|never|un|isn't|wasn't|doesn't|is not|was not|does not)\s*"
    r"(yet\s*)?(confirmed|observed|verified|working|work|correct|passing|passes)\b",
    re.I,
)
# A confirmation must also state an AFFIRMATIVE OUTCOME for the specific claim. "operator observed it"
# says nothing about whether it worked. NOTE: `confirmed`/`observed`/`verified` are ALSO the confirmation
# verbs, so they cannot count as the outcome — "operator confirmed" alone matched both regexes and
# certified a claim with no result attached. The outcome words below are deliberately disjoint from
# CONFIRMED, and `_operator_confirmed` strips the confirmation phrase before looking for one.
AFFIRMATIVE = re.compile(
    r"\b(works?|working|passed|passes|passing|green|succeeded|success|ok|fixed|functional|"
    r"resolved)\b",
    re.I,
)
NEGATIVE_OUTCOME = re.compile(
    r"\b(does not work|doesn't work|broken|fails?|failing|failed|regress\w*|"
    r"still wrong|still broken|not working|incorrect|crash\w*)\b",
    re.I,
)
# Most status lines carry an italic aside: *(...the ledger's bar for `DONE` is operator-observed
# behaviour...)*. That aside is prose ABOUT the status vocabulary, not a claim that THIS entry is
# DONE. Scanning inline tokens without stripping it would read every such footnote as an unconfirmed
# DONE and fail the whole ledger, so the aside is removed before inline tokens are collected.
ANNOTATION = re.compile(r"\*\(.*?\)\*")


def _operator_confirmed(line: str) -> bool:
    """One rule for every DONE claim: the line records positive confirmation, and no negation of it.

    The primary status line, a secondary inline token, and every table cell call this same helper, so
    the three cannot drift into accepting different definitions of "confirmed". Checking a branch
    separately is how an inline DONE slipped through unconfirmed while the primary was guarded.

    The confirmation phrase is STRIPPED before looking for an outcome, so "operator confirmed" on its
    own cannot satisfy both halves with one word: it states who checked, not what they found.
    """
    _match = CONFIRMED.search(line)
    if not _match:
        return False
    # ONLY the text AFTER the confirmation is examined. Searching before it let "tests passed, operator
    # confirmed receipt" satisfy the check with a test result that says nothing about the deployed
    # behaviour — a positive word that merely PRECEDES the confirmation is not the outcome of it.
    _after = line[_match.end():].split(";")[0]
    return (bool(AFFIRMATIVE.search(_after))
            and not NEGATED.search(line)
            and not NEGATIVE_OUTCOME.search(line))


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--check", action="store_true")
    args = ap.parse_args()

    text = LEDGER.read_text(encoding="utf-8")
    cur = None
    order: list[str] = []              # entry ids in heading order, for the missing-status sweep
    rows: dict[str, str] = {}          # entry -> its PRIMARY status, present only when one was read
    extra: list[tuple[str, str]] = []  # subentry / table / second-line statuses that also exist
    table_ids: set[str] = set()        # ids seen as table rows, to spot parents delegating status
    unconfirmed_done: list[str] = []
    _STATUSLESS_ROWS: list[str] = []   # request-index rows carrying no status claim at all
    bad_status: dict[str, str] = {}    # entry -> a claim that is not a defined status

    for ln in text.splitlines():
        m = ENTRY.match(ln)
        if m:
            cur = m.group(1)
            if cur not in order:
                order.append(cur)
            continue

        # R33 carries its statuses in a table row, not a `**Status:**` line.
        t = TABLE_ROW.match(ln)
        if t:
            found = INLINE_STATUS.findall(t.group(2))
            # A row in the AUTHORITATIVE request index with no status token is a defect, not a row to
            # skip: it silently drops a claim from the tally and leaves the request unclassified.
            # Previously it `continue`d, so the checker could report "consistent" while a row carried
            # no status at all.
            if not found:
                table_ids.add(t.group(1))
                _STATUSLESS_ROWS.append(t.group(1))
                continue
            table_ids.add(t.group(1))
            # A row may carry SEVERAL scoped claims (R12 has a `VERIFIED-LIVE` context claim and a
            # `BUILD` model/parallelism claim). Recording only the LAST token tallied the qualifier in
            # place of the leading claim, so the primary claim vanished from the report. Every token is
            # validated, and the FIRST one is recorded as the row's primary status because it opens the
            # status cell.
            extra.append((t.group(1), found[0]))
            for _scoped in found[1:]:
                extra.append((t.group(1), _scoped))
            if "DONE" in found and not _operator_confirmed(ln):
                unconfirmed_done.append(t.group(1))
            for token in found:
                if token not in DEFINED:
                    bad_status[t.group(1)] = token
            continue

        s = STATUS.match(ln)
        if s and cur:
            status = s.group(1).strip()
            if cur in rows:
                # A second status line for the same entry: record, don't overwrite.
                extra.append((cur, status))
            else:
                rows[cur] = status
            if status == "DONE" and not _operator_confirmed(ln):
                unconfirmed_done.append(cur)
            # A secondary inline status on the same line is a claim too: it must be defined, and a
            # DONE there must carry confirmation exactly like the primary. Vocabulary-only checking
            # is how a secondary DONE slipped through while the primary was guarded. The italic
            # aside is stripped first so its prose DONE is not read as a claim.
            claim_text = ANNOTATION.sub("", ln)
            for token in INLINE_STATUS.findall(claim_text)[1:]:
                if token not in DEFINED:
                    bad_status[f"{cur} (inline)"] = token
                elif token == "DONE" and not _operator_confirmed(ln):
                    unconfirmed_done.append(f"{cur} (inline)")
            continue

    # An entry heading that never received a status line is MISSING: the document forgot it. This is
    # deliberately NOT folded into the defined "?" value, because "?" means "interpretation unclear"
    # and would let a forgotten status hide as a legitimate one. An entry that delegates its status
    # to sub-entries (table rows named <entry>.<n>) is a parent and is not held to a status line.
    missing = [
        e for e in order
        if e not in rows and not any(tid.startswith(e + ".") for tid in table_ids)
    ]

    tally = Counter(list(rows.values()) + [s for _k, s in extra])
    bad_status.update({k: v for k, v in rows.items() if v not in DEFINED})
    bad_status.update({k: v for k, v in extra if v not in DEFINED})

    for status, n in sorted(tally.items(), key=lambda kv: -kv[1]):
        print(f"{status:18s} {n:3d}")
    # TOTAL covers BOTH ways an entry can carry a status: a `**Status:**` line and a status inside an
    # index/journal TABLE CELL. Counting only `rows` reported TOTAL 0 for a ledger that had moved its
    # per-request statuses into an index table, which read as "no entries" when there were 34 claims.
    _all_claims = set(rows) | {k for k, _s in extra}
    print(f"{'TOTAL':18s} {len(_all_claims):3d}")

    if not args.check:
        print()
        for k in sorted(rows, key=lambda s: (len(s), s)):
            print(f"  {k:8s} {rows[k]}")

    problems = []
    if missing:
        problems.append(f"entries missing a status line: {sorted(missing)}")
    if _STATUSLESS_ROWS:
        # Every row of the authoritative index must carry a status. A row with none silently drops a
        # claim from the tally and leaves the request unclassified, while the checker still reports
        # "consistent".
        problems.append(
            f"request-index rows with NO status claim: {sorted(set(_STATUSLESS_ROWS))}")
    for k, v in bad_status.items():
        problems.append(f"{k}: undefined status {v!r}")
    if unconfirmed_done:
        # DONE means the operator watched it work, and the line must SAY so. An entry that records that
        # confirmation is legitimately DONE; one that does not is a claim the evidence cannot support.
        problems.append(
            "entries claim DONE without recorded operator confirmation: "
            f"{sorted(set(unconfirmed_done))}"
        )

    if problems:
        print("\nPROBLEMS:")
        for p in problems:
            print("  -", p)
        return 1 if args.check else 0
    print("\nstatuses are consistent; prose syntax check passed. NOTE: this is a SYNTAX LINT of the")
    print("ledger's status lines, not evidence validation — it cannot verify a DONE claim against the")
    print("deployed artifact, and a confirmation it accepts is only one that states a result after the")
    print("confirmation phrase. Review those claims by hand.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
