"""The rollback guard must reject the ACTUAL prior build's writer, not a hand-built imitation.

The sibling test (``test_rollback_seal_detects_foreign_write.py``) SIMULATES a prior build by
editing budget.json directly. This test runs the real one. It materialises the tree of commit
``03844e6`` — the build immediately before the sealed candidate ``41f0e05`` — with ``git archive``,
imports that build's ``store`` module from the copied tree, instantiates ITS store class against a
COPY of a data dir the current candidate populated with one real reservation, and calls the prior
build's real budget-write path.

Why the prior write is ``reserve_alias_slot`` and not a bare ``_write_budget``: the prior build's
``_write_budget`` is IDEMPOTENT over the candidate's file. Loading folds the legacy mirror into the
modern counters and re-publishing reproduces the same mirror, so the seal digest still matches and
the file is (correctly) accepted — a plain re-write proves nothing. The write that actually moves a
mirrored balance is a reservation, which is the prior build's genuine persist path (load+fold ->
increment -> prior ``_write_budget`` -> seal-less atomic write). That is what is run here.

Observed against the real prior build — this test asserts exactly these values:

* the mirrored balance in ``tier_requests_month`` CHANGES: the reserved alias goes ``1 -> 2``;
* the ``__mirror__`` sentinel SURVIVES (the prior build knows nothing of it, folds it back in as if
  it were data) and ``writer_build`` SURVIVES untouched — so the old sentinel-only guard would call
  this file native and accept a balance it cannot reconcile;
* the candidate's ``__mirror_seal__`` survives byte-identical, i.e. STALE: its digest no longer
  matches the changed mirror;
* reloading the prior-written file with the current ``OrchestrateStore`` raises
  ``BudgetRollbackConflict``; the untouched candidate file still loads; and with the seal lookup
  disabled the prior-written file is silently ACCEPTED — proving the seal, not the sentinel, is what
  catches the rollback.
"""
from __future__ import annotations

import importlib.util
import io
import json
import shutil
import subprocess
import sys
import tarfile
import tempfile
import types
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PKG_PARENT = str(ROOT.parent)
if PKG_PARENT not in sys.path:
    sys.path.insert(0, PKG_PARENT)

from orchestrate import store as store_mod  # noqa: E402
from orchestrate.store import BudgetRollbackConflict, OrchestrateStore  # noqa: E402

# The exact rollback target: the build immediately before the sealed candidate.
PRIOR_COMMIT = "03844e6"
PRIOR_PKG = "orchestrate_prior"          # package name the copied tree is imported under
ALIAS = "solar"
CAP = 1000
SENTINEL = store_mod._MIRROR_SENTINEL
SEAL = store_mod._MIRROR_SEAL
WRITER_KEY = store_mod._WRITER_KEY
WRITER_BUILD = store_mod.WRITER_BUILD


def _materialise_prior_store(tmpdir: Path):
    """Copy the FULL prior tree with ``git archive`` and import its ``store`` module from there.

    The prior ``store.py`` uses relative imports (``from .settings import ...``), so a lone file
    cannot be imported — its siblings must be present. The whole tree is therefore extracted, and a
    stub package whose ``__path__`` points at the tree is registered so relative imports resolve
    while the old ``__init__.py`` (heavy, side-effectful) is never executed.
    """
    tree = tmpdir / PRIOR_PKG
    tree.mkdir(parents=True)
    archive = subprocess.run(
        ["git", "-C", ROOT.as_posix(), "archive", "--format=tar", PRIOR_COMMIT],
        check=True, capture_output=True,
    ).stdout
    with tarfile.open(fileobj=io.BytesIO(archive)) as tf:
        tf.extractall(tree, filter="data")

    # Drop any stale registration from a previous run in this process.
    for name in [n for n in sys.modules
                 if n == PRIOR_PKG or n.startswith(PRIOR_PKG + ".")]:
        del sys.modules[name]
    stub = types.ModuleType(PRIOR_PKG)
    stub.__path__ = [str(tree)]
    sys.modules[PRIOR_PKG] = stub
    spec = importlib.util.spec_from_file_location(
        f"{PRIOR_PKG}.store", str(tree / "store.py"))
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


class PriorWriterRollbackRejectedTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._mod_tmp = Path(tempfile.mkdtemp(prefix="prior_writer_mod_"))
        cls.prior = _materialise_prior_store(cls._mod_tmp)

    @classmethod
    def tearDownClass(cls) -> None:
        for name in [n for n in sys.modules
                     if n == PRIOR_PKG or n.startswith(PRIOR_PKG + ".")]:
            del sys.modules[name]
        shutil.rmtree(cls._mod_tmp, ignore_errors=True)

    def setUp(self) -> None:
        self.dir = Path(tempfile.mkdtemp(prefix="prior_writer_"))
        # The CURRENT candidate populates a data dir with ONE real reservation, so budget.json
        # exists in the new shape (seal + marked mirror + writer_build).
        self.candidate_dir = self.dir / "candidate"
        self.candidate_dir.mkdir()
        self.candidate = OrchestrateStore(data_dir=self.candidate_dir)
        self.candidate.reserve_alias_slot(ALIAS, CAP, period="month")
        self.candidate_on_disk = json.loads(
            (self.candidate_dir / "budget.json").read_text(encoding="utf-8"))

        # The prior writer runs against a COPY, leaving the candidate dir untouched as the control.
        self.prior_dir = self.dir / "prior"
        shutil.copytree(self.candidate_dir, self.prior_dir)
        prior_store = self.prior.OrchestrateStore(data_dir=self.prior_dir)
        # The prior build's REAL budget-write path (load+fold -> increment -> its _write_budget).
        self.prior_result = prior_store.reserve_alias_slot(ALIAS, CAP, period="month")
        self.budget = self.prior_dir / "budget.json"
        self.on_disk = json.loads(self.budget.read_text(encoding="utf-8"))

    def tearDown(self) -> None:
        shutil.rmtree(self.dir, ignore_errors=True)

    # --- the rollback target is pinned: a pre-seal build that still writes tier_requests_month ---

    def test_the_prior_build_is_pinned_as_a_pre_seal_writer(self) -> None:
        src = (self._mod_tmp / PRIOR_PKG / "store.py").read_text(encoding="utf-8")
        self.assertIn("tier_requests_month", src,
                      "the pinned prior build must write the legacy month mirror")
        self.assertNotIn("__mirror_seal__", src,
                         "the pinned prior build must PREDATE the file-level seal concept")
        self.assertNotIn(WRITER_KEY, src,
                         "the pinned prior build must not know the writer identity stamp")

    # --- (a) the real prior write CHANGES the mirrored balance ---

    def test_the_real_prior_write_changes_the_mirrored_balance(self) -> None:
        bucket = store_mod._month_key()          # the candidate's mirrored month bucket
        cand_month = self.candidate_on_disk["tier_requests_month"]
        prior_month = self.on_disk["tier_requests_month"]
        self.assertIn(bucket, cand_month, "the candidate must mirror a month bucket")
        self.assertIn(bucket, prior_month,
                      "the prior writer re-published the same month bucket under a different key")
        cand_count = cand_month[bucket][ALIAS]
        prior_count = prior_month[bucket][ALIAS]
        self.assertNotEqual(
            cand_count, prior_count,
            f"the mirrored balance must move under the real prior writer "
            f"(candidate={cand_count}, prior={prior_count})")
        self.assertEqual(prior_count, self.prior_result["used"],
                         "the mirrored balance equals the count the prior build's reserve wrote")

    # --- (b) the sentinel and writer_build both SURVIVE the prior write ---

    def test_the_prior_write_leaves_the_sentinel_and_writer_build_in_place(self) -> None:
        bucket = store_mod._month_key()
        prior_bucket = self.on_disk["tier_requests_month"][bucket]
        # Observed: the prior build folds the mirror (sentinel and all) into the modern counter and
        # re-publishes it, so BOTH markers survive the write.
        self.assertEqual(prior_bucket.get(SENTINEL), 1,
                         "the __mirror__ sentinel survives the prior writer (folded back as data)")
        self.assertEqual(self.on_disk.get(WRITER_KEY), WRITER_BUILD,
                         "writer_build survives: the prior build passes it through untouched")
        # The seal survives too, but byte-identical to the candidate's — i.e. now STALE, because the
        # mirrored balance moved while the digest did not. That staleness is what the guard catches.
        self.assertIn(SEAL, self.on_disk, "the prior build leaves the candidate's seal in place")
        self.assertEqual(self.on_disk[SEAL], self.candidate_on_disk[SEAL],
                         "the seal is unchanged and therefore stale over a moved mirror")

    # --- (c) the candidate REFUSES to reload the prior-written file ---

    def test_the_candidate_refuses_to_reload_the_prior_written_file(self) -> None:
        with self.assertRaises(BudgetRollbackConflict,
                               msg="a mirrored balance moved by the real prior writer must be refused"):
            OrchestrateStore(data_dir=self.prior_dir)._load_budget()

    # --- (d) CONTROL: the same file, NOT touched by the prior writer, loads fine ---

    def test_the_unchanged_candidate_file_still_loads(self) -> None:
        data = OrchestrateStore(data_dir=self.candidate_dir)._load_budget()   # must not raise
        self.assertIsInstance(data, dict)

    # --- (e) with the seal guard DISABLED the prior write is silently ACCEPTED ---

    def test_with_the_seal_guard_disabled_the_prior_write_is_silently_accepted(self) -> None:
        # Disable ONLY the file-level seal lookup, leaving the sentinel fallback intact. With the
        # seal gone the old sentinel-only check finds __mirror__ and a matching writer_build and
        # calls the file native — proving the seal, not the sentinel, is what catches this write.
        real = store_mod._MIRROR_SEAL
        store_mod._MIRROR_SEAL = "__mirror_seal__DISABLED_for_test__"
        try:
            data = OrchestrateStore(data_dir=self.prior_dir)._load_budget()   # must NOT raise
        finally:
            store_mod._MIRROR_SEAL = real
        self.assertIsInstance(data, dict, "with the seal disabled the prior write is accepted")
        # Restored: the same file is refused again — the seal is what catches it.
        with self.assertRaises(BudgetRollbackConflict):
            OrchestrateStore(data_dir=self.prior_dir)._load_budget()


if __name__ == "__main__":
    unittest.main()