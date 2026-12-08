"""Concurrent PROCESSES appending to one ledger must not lose a request or reuse an id.

`_ledger_lock` is a `threading.RLock`, which serialises threads inside ONE process. The gateway and a
CLI are separate processes with their own RLocks: both read the ledger, both grant the next `R<n>`, and
the later write erases the earlier request — the operator files a request and it silently disappears.
`set_status` has the same read-modify-write exposure.

Measured with the process-local lock only: 4 processes x 6 appends produced 18 of 24 entries and just
6 unique ids. With `_ledger_file_lock` added: 24 of 24, all unique.

This spawns real subprocesses, because a thread-based test cannot observe the defect at all — that is
exactly why it survived.
"""
from __future__ import annotations

import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT.parent) not in sys.path:
    sys.path.insert(0, str(ROOT.parent))

from orchestrate import planfile  # noqa: E402

WORKERS = 4
PER_WORKER = 5


class CrossProcessLedgerLockTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="orch_ledgerrace_"))
        self.project = self.tmp / "orchestrate"
        (self.project / "docs").mkdir(parents=True)
        for cmd in (["git", "init", "-q"],
                    ["git", "config", "user.email", "t@example.com"],
                    ["git", "config", "user.name", "t"]):
            subprocess.run(cmd, cwd=self.project, check=True)

        child = textwrap.dedent(f"""
            import sys
            sys.path.insert(0, r"{ROOT.parent}")
            from orchestrate import planfile
            cwd, tag, n = sys.argv[1], sys.argv[2], int(sys.argv[3])
            ledger = planfile.ensure_plan(cwd)
            for i in range(n):
                planfile.append_request(ledger, title=f"{{tag}}-{{i}}", body="racing append")
        """)
        self.script = self.tmp / "child.py"
        self.script.write_text(child, encoding="utf-8")

    def tearDown(self) -> None:
        import shutil
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_concurrent_processes_do_not_lose_a_request(self) -> None:
        procs = [
            subprocess.Popen([sys.executable, str(self.script), str(self.project),
                              f"w{i}", str(PER_WORKER)],
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            for i in range(WORKERS)
        ]
        for p in procs:
            _out, err = p.communicate(timeout=300)
            self.assertEqual(p.returncode, 0, f"child failed: {err[-400:]}")

        ledger = next(self.project.rglob("REQUEST-LEDGER.md"))
        entries = planfile.parse_plan(ledger)["entries"]
        ids = [e.get("id") for e in entries]
        expected = WORKERS * PER_WORKER

        self.assertEqual(
            len(entries), expected,
            f"{expected - len(entries)} of {expected} requests were lost — the write is not "
            "serialised across processes, so one process overwrote another's append",
        )
        self.assertEqual(
            len(set(ids)), len(ids),
            f"duplicate ids {sorted(i for i in set(ids) if ids.count(i) > 1)} — two processes granted "
            "the same next id because they read the ledger concurrently",
        )

    def test_ids_are_contiguous_with_no_gaps(self) -> None:
        """A lost write can also leave a gap; the sequence must be exactly 1..N."""
        procs = [
            subprocess.Popen([sys.executable, str(self.script), str(self.project),
                              f"g{i}", str(PER_WORKER)],
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            for i in range(2)
        ]
        for p in procs:
            p.communicate(timeout=300)

        ledger = next(self.project.rglob("REQUEST-LEDGER.md"))
        entries = planfile.parse_plan(ledger)["entries"]
        numbers = sorted(int(e["id"].lstrip("R")) for e in entries)
        self.assertEqual(numbers, list(range(1, len(numbers) + 1)),
                         f"the id sequence has a gap or duplicate: {numbers}")


if __name__ == "__main__":
    unittest.main()
