"""Offline unit tests for plan revision channel in orchestrate plugin."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Any

PLUGIN_ROOT = Path(__file__).resolve().parents[1]

import importlib.util as _ilu

_INIT = PLUGIN_ROOT / "__init__.py"
assert _INIT.exists(), f"not a plugin package: {_INIT}"

if str(PLUGIN_ROOT.parent) not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT.parent))

if PLUGIN_ROOT.name != "orchestrate":
    _spec = _ilu.spec_from_file_location(
        "orchestrate", _INIT, submodule_search_locations=[str(PLUGIN_ROOT)]
    )
    _mod = _ilu.module_from_spec(_spec)
    sys.modules["orchestrate"] = _mod
    _spec.loader.exec_module(_mod)  # type: ignore[union-attr]
else:
    import orchestrate  # noqa: F401

import orchestrate  # noqa: E402

_resolved = Path(getattr(orchestrate, "__file__", "") or "").resolve()
if _resolved != _INIT.resolve():
    raise RuntimeError("tests imported the WRONG copy of the plugin")

from orchestrate.gates import GateHandlers  # noqa: E402
from orchestrate.settings import load_settings  # noqa: E402
from orchestrate.store import OrchestrateStore  # noqa: E402


class FakeLlm:
    def __init__(self, responses: list[Any]) -> None:
        self.responses = list(responses)
        self.calls: list[dict[str, Any]] = []

    def complete_structured(self, **kwargs: Any) -> Any:
        self.calls.append(kwargs)
        if not self.responses:
            raise RuntimeError("No stub response left")
        nxt = self.responses.pop(0)
        if isinstance(nxt, Exception):
            raise nxt
        return nxt


class FakeCtx:
    def __init__(self, llm: Any = None) -> None:
        self.llm = llm or FakeLlm([])


class TestPlanRevision(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="plan_rev_"))
        cfg = {"delegation": {"backend": "orchestrate", "backends": {"orchestrate": {}}}}
        self.settings = load_settings(cfg)
        self.store = OrchestrateStore(data_dir=self.tmp / "data")
        self.llm = FakeLlm([])
        self.gates = GateHandlers(ctx=FakeCtx(llm=self.llm), store=self.store, get_settings=lambda: self.settings)

    def tearDown(self) -> None:
        import shutil
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_change_with_revised_plan_returns_it(self) -> None:
        self.llm.responses.append(SimpleNamespace(
            parsed={"verdict": "change", "summary": "needs hmac", "findings": [],
                    "revised_plan": "1. Use hmac.compare_digest\n2. Add test",
                    "plan_changes": ["switch to constant-time compare"]},
            model="gpt-6.2-sol", provider="openai-codex", usage={},
        ))
        out = json.loads(self.gates.judge_plan(
            {"gate": "plan", "goal": "Fix auth", "plan": "1. Edit auth.py"},
            conversation_id="c1",
        ))
        self.assertTrue(out["ok"])
        self.assertEqual(out["verdict"], "change")
        self.assertEqual(out["revised_plan"], "1. Use hmac.compare_digest\n2. Add test")
        self.assertEqual(out["plan_changes"], ["switch to constant-time compare"])
        self.assertTrue(out["plan_revised"])
        self.assertFalse(out.get("revision_missing", False))
        conv = self.store.get_conv("c1")
        self.assertTrue(conv.get("plan_revised"))

    def test_change_without_revised_plan_sets_revision_missing(self) -> None:
        self.llm.responses.append(SimpleNamespace(
            parsed={"verdict": "change", "summary": "needs work", "findings": []},
            model="gpt-6.2-sol", provider="openai-codex", usage={},
        ))
        out = json.loads(self.gates.judge_plan(
            {"gate": "plan", "goal": "Fix auth", "plan": "1. Edit auth.py"},
            conversation_id="c2",
        ))
        self.assertEqual(out["verdict"], "change")
        self.assertEqual(out["revised_plan"], "")
        self.assertFalse(out["plan_revised"])
        self.assertTrue(out["revision_missing"])
        self.assertTrue(out["warning"])

    def test_run_verdict_empty_revised_plan_no_warning(self) -> None:
        self.llm.responses.append(SimpleNamespace(
            parsed={"verdict": "run", "summary": "fine", "findings": [], "revised_plan": "", "plan_changes": []},
            model="gpt-6.2-sol", provider="openai-codex", usage={},
        ))
        out = json.loads(self.gates.judge_plan(
            {"gate": "plan", "goal": "Fix auth", "plan": "1. Use hmac"},
            conversation_id="c3",
        ))
        self.assertEqual(out["verdict"], "run")
        self.assertEqual(out["revised_plan"], "")
        self.assertFalse(out["plan_revised"])
        self.assertFalse(out.get("revision_missing", False))
        self.assertFalse(out.get("warning", ""))
        conv = self.store.get_conv("c3")
        self.assertFalse(conv.get("plan_revised"))

    def test_preexisting_response_keys_present(self) -> None:
        self.llm.responses.append(SimpleNamespace(
            parsed={"verdict": "run", "summary": "fine", "findings": []},
            model="gpt-6.2-sol", provider="openai-codex", usage={},
        ))
        out = json.loads(self.gates.judge_plan(
            {"gate": "plan", "goal": "Fix auth", "plan": "1. Use hmac"},
            conversation_id="c4",
        ))
        expected = {"ok", "gate", "verdict", "summary", "findings", "questions", "approved_scope",
                    "edits_unblocked", "judge_alias", "fallback_used", "fallback_reason",
                    "sol_unavailable", "model", "provider", "budget"}
        self.assertTrue(expected.issubset(set(out.keys())))


if __name__ == "__main__":
    unittest.main()
