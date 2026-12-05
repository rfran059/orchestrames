"""Tool parameter schemas and structured LLM verdict schemas."""

from __future__ import annotations

from typing import Any

SOL_PLAN_TOOL_SCHEMA: dict[str, Any] = {
    "name": "sol_plan",
    "description": (
        "Single-shot judge call to GPT 6.2 Sol (falls back to DeepSeek if daily/weekly budget is spent). "
        "gate='plan' is an OPTIONAL advisory plan review — it blocks nothing — or gate='deadlock' after "
        "repeated specialist failures on the same fault. Note that calling gate='plan' voids an "
        "outstanding release verdict. Returns a structured verdict (run/change/ask_user) and findings."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "gate": {
                "type": "string",
                "enum": ["plan", "deadlock"],
                "description": (
                    "'plan' for an optional advisory plan review (gates nothing, but voids an "
                    "outstanding release); 'deadlock' for diagnosing repeated failures."
                ),
            },
            "goal": {
                "type": "string",
                "description": "What needs to be accomplished and why.",
            },
            "plan": {
                "type": "string",
                "description": "Numbered plan steps (for gate='plan') or summary of attempts so far (for gate='deadlock').",
            },
            "files": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Target file paths expected to be touched or involved.",
            },
            "risks": {
                "type": "string",
                "description": "Data, security, migration, rollback, or compatibility risks.",
            },
            "excerpts": {
                "type": "string",
                "description": "Relevant code/schema excerpts, failing command output, or constraints.",
            },
        },
        "required": ["gate", "goal", "plan"],
    },
}

SOL_CHECK_TOOL_SCHEMA: dict[str, Any] = {
    "name": "sol_check",
    "description": (
        "Single-shot release gate call to GPT 6.2 Sol (falls back to DeepSeek if budget is spent). "
        "Collects the current git diff and hashes the repo state. A 'release' verdict unlocks git commit "
        "and git push in the high-risk lane until any further file change voids the fingerprint."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "repo_path": {
                "type": "string",
                "description": "Path to the git repository (defaults to the active session working directory).",
            },
            "goal": {
                "type": "string",
                "description": "The user goal and acceptance criteria being verified.",
            },
            "test_command": {
                "type": "string",
                "description": "The proof/test command that was run.",
            },
            "test_output": {
                "type": "string",
                "description": "Concise output from the passing proof/test command.",
            },
            "reviewer_report": {
                "type": "string",
                "description": "Findings and resolution summary from the DeepSeek reviewer.",
            },
            "notes": {
                "type": "string",
                "description": "Optional extra context, migration steps, or rollback notes.",
            },
        },
        "required": ["goal", "test_command", "test_output"],
    },
}

ORCHESTRATE_LANE_TOOL_SCHEMA: dict[str, Any] = {
    "name": "orchestrate_lane",
    "description": (
        "Set or inspect the active risk lane ('quick', 'standard', 'high') for this conversation. "
        "Lowering from 'high' is only allowed after a released commit or when gates are unlocked."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "lane": {
                "type": "string",
                "enum": ["quick", "standard", "high"],
                "description": "Target lane for the current request.",
            },
            "reason": {
                "type": "string",
                "description": "Short justification for selecting or changing the lane.",
            },
        },
        "required": ["lane"],
    },
}

ORCHESTRATE_STATUS_TOOL_SCHEMA: dict[str, Any] = {
    "name": "orchestrate_status",
    "description": (
        "Return current orchestration state: active lane, live Basalt availability, gate approvals, "
        "escalation failure count, Sol budget remaining, and free-tier request counters."
    ),
    "parameters": {
        "type": "object",
        "properties": {},
    },
}

SOL_PLAN_VERDICT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "verdict": {
            "type": "string",
            "enum": ["run", "change", "ask_user"],
            "description": (
                "'run' to approve proceeding, 'change' if the plan must be revised first, "
                "'ask_user' if a product/risk ambiguity requires human input."
            ),
        },
        "summary": {
            "type": "string",
            "description": "Concise 1-3 sentence judgment or diagnosis.",
        },
        "findings": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "severity": {"type": "string", "enum": ["A", "B", "C"]},
                    "area": {"type": "string"},
                    "issue": {"type": "string"},
                    "fix": {"type": "string"},
                },
                "required": ["severity", "area", "issue", "fix"],
            },
        },
        "questions": {
            "type": "array",
            "items": {"type": "string"},
            "description": "Questions for the user when verdict is 'ask_user'.",
        },
        "approved_scope": {
            "type": "string",
            "description": "Short boundary of what is approved when verdict is 'run'.",
        },
    },
    "required": ["verdict", "summary", "findings"],
}

SOL_CHECK_VERDICT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "verdict": {
            "type": "string",
            "enum": ["release", "stop"],
            "description": "'release' if safe to commit/push; 'stop' if any A/B issue blocks release.",
        },
        "summary": {
            "type": "string",
            "description": "Concise 1-3 sentence release judgment.",
        },
        "findings": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "severity": {"type": "string", "enum": ["A", "B", "C"]},
                    "file": {"type": "string"},
                    "issue": {"type": "string"},
                    "fix": {"type": "string"},
                },
                "required": ["severity", "file", "issue", "fix"],
            },
        },
        "blocking_reason": {
            "type": "string",
            "description": "Primary blocker when verdict is 'stop', empty string when 'release'.",
        },
    },
    "required": ["verdict", "summary", "findings"],
}
