"""Renaming an alias must not launder quota, and must not silently re-enable a disabled route.

Two defects the judge found in the first implementation:

  * A (blocking) — usage migration ran AFTER the config write and reported any failure as a note on a
    successful save. A rename whose migration failed still wrote config pointing at a name with no
    accrued usage, so an exhausted cap silently reopened: the exact outcome the migration exists to
    prevent.
  * B — `disabled_aliases` was not cascaded. Renaming a DISABLED route left the old name in the list
    (a name that no longer exists, so the toggle did nothing) and the new name absent, therefore
    ENABLED. A route deliberately switched off came back into rotation.
"""
from __future__ import annotations

import importlib.util as ilu
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT.parent) not in sys.path:
    sys.path.insert(0, str(ROOT.parent))


def _load_agg():
    path = ROOT / "dashboard" / "_aggregate.py"
    spec = ilu.spec_from_file_location("orch_rename_guard", path)
    mod = ilu.module_from_spec(spec)
    spec.loader.exec_module(mod)  # type: ignore[union-attr]
    return mod


CONFIG = """delegation:
  backend: orchestrate
  backends:
    orchestrate:
      default_alias: qwen4
      disabled_aliases:
        - swift
      aliases:
        - name: qwen4
          model: qwen4-35b-a3b
          provider: custom:basalt
          channels: 4
          billing: unmetered
        - name: swift
          model: swift15-nvfp4-lamina
          provider: custom:basalt
          channels: 1
          billing: unmetered
        - name: flint
          model: recursive/flint-v1.1:free
          provider: commandcode
          channels: 4
          billing: request_cap
"""


class RenameGuardTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        (self.tmp / "plugin-data" / "orchestrate").mkdir(parents=True)
        self.data = self.tmp / "plugin-data" / "orchestrate"
        (self.tmp / "config.yaml").write_text(CONFIG, encoding="utf-8")
        self._old_home = os.environ.get("HERMES_HOME")
        self._old_data = os.environ.get("ORCHESTRATE_DATA_DIR")
        os.environ["HERMES_HOME"] = str(self.tmp)
        os.environ["ORCHESTRATE_DATA_DIR"] = str(self.data)
        self.agg = _load_agg()

    def tearDown(self) -> None:
        for k, v in (("HERMES_HOME", self._old_home),
                     ("ORCHESTRATE_DATA_DIR", self._old_data)):
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _disabled(self) -> list[str]:
        import yaml
        d = yaml.safe_load((self.tmp / "config.yaml").read_text(encoding="utf-8"))
        block = d["delegation"]["backends"]["orchestrate"]
        return list(block.get("disabled_aliases") or [])

    def test_renaming_a_disabled_alias_keeps_it_disabled(self) -> None:
        """B: the disabled flag must follow the rename."""
        self.assertIn("swift", self._disabled())
        res = self.agg.apply_setting("alias_rename", {"swift": "swift2"})
        self.assertTrue(res.get("ok"), f"rename failed: {res.get('error')}")
        disabled = self._disabled()
        self.assertNotIn("swift", disabled, "the retired name must not linger in disabled_aliases")
        self.assertIn("swift2", disabled,
                      "a renamed DISABLED route must stay disabled, or it silently returns to use")

    def test_a_failed_usage_migration_writes_nothing(self) -> None:
        """A: fail closed. The config must be untouched if usage cannot be carried across."""
        original = (self.tmp / "config.yaml").read_text(encoding="utf-8")

        # Break the usage store the way a real failure would.
        def _boom(*_a, **_k):
            raise RuntimeError("store offline")

        real = self.agg._usage_store
        try:
            self.agg._usage_store = _boom  # type: ignore[assignment]
            res = self.agg.apply_setting("alias_rename", {"qwen4": "qwen4x"})
        finally:
            self.agg._usage_store = real  # type: ignore[assignment]

        self.assertFalse(res.get("ok"), "a rename that cannot move usage must NOT report success")
        self.assertIn("refusing to rename", str(res.get("error") or "").lower())
        self.assertEqual((self.tmp / "config.yaml").read_text(encoding="utf-8"), original,
                         "the config was written despite the usage migration failing")

    def test_a_missing_usage_store_also_refuses(self) -> None:
        original = (self.tmp / "config.yaml").read_text(encoding="utf-8")
        real = self.agg._usage_store
        try:
            self.agg._usage_store = lambda *a, **k: None  # type: ignore[assignment]
            res = self.agg.apply_setting("alias_rename", {"qwen4": "qwen4x"})
        finally:
            self.agg._usage_store = real  # type: ignore[assignment]
        self.assertFalse(res.get("ok"))
        self.assertEqual((self.tmp / "config.yaml").read_text(encoding="utf-8"), original)

    def test_enabling_after_rename_works(self) -> None:
        """The cascade must leave a usable state: the new name can be re-enabled."""
        self.agg.apply_setting("alias_rename", {"swift": "swift2"})
        res = self.agg.apply_setting("route_disable", {"alias": "swift2", "disabled": False})
        self.assertTrue(res.get("ok"), f"re-enable failed: {res.get('error')}")
        self.assertNotIn("swift2", self._disabled())


if __name__ == "__main__":
    unittest.main()
