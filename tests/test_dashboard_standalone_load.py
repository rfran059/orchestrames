"""The dashboard must work when the HOST loads it by path, with no package parent on sys.path.

The host loads `dashboard/_aggregate.py` TWO ways: as ``orchestrate.dashboard._aggregate`` (package
parent present) and STANDALONE by absolute path. In the standalone mode neither the plugin
directory nor its parent needs to be on sys.path. A bare
``from orchestrate.settings import ...`` inside a request handler therefore succeeded under this
suite and raised ``ModuleNotFoundError`` in the running plugin: the Config page 500s on every call
and reads as a page that vanished.

This test reproduces the host's load mode in a SEPARATE interpreter (an in-process test cannot: the
suite itself imports ``orchestrate``, which would make the bare import succeed and prove nothing),
then drives the real read and write paths through it.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

PLUGIN_ROOT = Path(__file__).resolve().parents[1]

_SCRIPT = r"""
import importlib.util
import json
import os
import sys

plugin_dir = os.path.abspath(sys.argv[1])
parent = os.path.dirname(plugin_dir)

# Model the standalone host: neither the plugin directory nor its parent is importable.
# A .pth file can put either back on this machine, so remove both explicitly.
sys.path = [p for p in sys.path if os.path.abspath(p or ".") not in (parent, plugin_dir)]
expected_path = tuple(sys.path)
for name in [n for n in sys.modules if n == "orchestrate" or n.startswith("orchestrate.")]:
    del sys.modules[name]

out = {"orchestrate_importable": importlib.util.find_spec("orchestrate") is not None}

spec = importlib.util.spec_from_file_location(
    "_standalone_aggregate", os.path.join(plugin_dir, "dashboard", "_aggregate.py")
)
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)
assert tuple(sys.path) == expected_path, "standalone import modified sys.path"

out["package"] = mod.__package__
out["module_imported"] = mod.__name__

# 1. READ: read_settings() walks the alias table, the judge seed and the legacy key table.
settings = mod.read_settings()
out["read_settings_type"] = type(settings).__name__
out["read_settings_keys"] = sorted(settings)
out["judge_name"] = mod._default_judge_entry()["name"]
out["legacy_key"] = mod._legacy_key_for("role_default_aliases")

# Resolve a subpackage module with a dependency at the plugin root.
assert mod._plugin_module("telemetry/config").TelemetryConfig().resolved_data_dir().name == "orchestrate"

# 2. PAIRING: the health row and its remedy load telemetry/dispatch_pairing.py.
pairing = mod._pairing_module().pair_dispatches([])
out["pairing_type"] = type(pairing).__name__
out["pairing_judged"] = pairing["judged"]

# 3. WRITE INTENT: the only write path in the plugin must validate and answer, not raise.
out["write_ttl"] = mod.apply_setting("basalt_probe_ttl_s", 15)
out["write_judge"] = mod.apply_setting("judge_alias", "sol")

# 4. The health panel's own payload, built from those settings in the same process.
health = mod._health(mod.read_settings(), {}, [], {})
out["health_type"] = type(health).__name__
out["health_checks"] = len(health.get("checks") or [])
assert tuple(sys.path) == expected_path, "lazy dashboard imports modified sys.path"

print("__RESULT__" + json.dumps(out, default=str))
"""


class StandaloneLoad(unittest.TestCase):
    def test_read_and_write_paths_work_without_the_package_parent(self) -> None:
        tmp = Path(tempfile.mkdtemp(prefix="orch-standalone-"))
        config = tmp / "config.yaml"
        config.write_text(
            "delegation:\n"
            "  backends:\n"
            "    orchestrate:\n"
            "      aliases:\n"
            "        - name: qwen4\n"
            "          provider: custom:basalt\n"
            f"          model: qwen4-35b-a3b-512k\n"
            "      escalation_ladder: [qwen4]\n",
            encoding="utf-8",
        )
        env = dict(os.environ)
        env["HERMES_HOME"] = str(tmp)
        env.pop("ORCHESTRATE_DATA_DIR", None)

        proc = subprocess.run(
            [sys.executable, "-c", _SCRIPT, str(PLUGIN_ROOT)],
            capture_output=True, text=True, env=env, cwd=str(tmp), timeout=120,
        )
        self.assertEqual(proc.returncode, 0, f"standalone load crashed:\n{proc.stderr}")
        payload = [line for line in proc.stdout.splitlines() if line.startswith("__RESULT__")]
        self.assertTrue(payload, f"no result from the standalone probe:\n{proc.stdout}\n{proc.stderr}")
        out = json.loads(payload[-1][len("__RESULT__"):])

        # The premise: this really is the mode where `orchestrate` cannot be imported.
        self.assertFalse(out["orchestrate_importable"],
                         "the probe must run WITHOUT the plugin's package parent on sys.path")
        self.assertEqual(out["package"], "", "the dashboard must have been loaded standalone")

        # READ paths (the Config page's first call) answer rather than raising.
        self.assertEqual(out["read_settings_type"], "dict")
        self.assertIn("aliases", out["read_settings_keys"])
        self.assertIn("judge_alias", out["read_settings_keys"])
        self.assertTrue(out["judge_name"], "the shipped judge seed must resolve standalone")
        self.assertTrue(out["legacy_key"], "the legacy key table must resolve standalone")

        # The pairing module resolves by file path too.
        self.assertEqual(out["pairing_type"], "dict")
        self.assertIs(out["pairing_judged"], False, "an empty ledger is not judged")

        # WRITE intent: validation ran and returned a structured answer (a temp HERMES_HOME means
        # any successful write lands in the fixture, never the operator's config).
        self.assertIsInstance(out["write_ttl"], dict)
        self.assertIn("ok", out["write_ttl"])
        self.assertTrue(out["write_ttl"]["ok"], out["write_ttl"])
        self.assertIsInstance(out["write_judge"], dict)
        self.assertIn("ok", out["write_judge"],
                      "judge_alias validation must answer, not raise ModuleNotFoundError")

        # The health panel's payload is built by the SAME standalone process.
        self.assertEqual(out["health_type"], "dict")
        self.assertGreater(out["health_checks"], 0, "the invariant panel must still populate")


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
