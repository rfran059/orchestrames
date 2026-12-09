"""Tool parameter schemas and structured LLM verdict schemas."""

from __future__ import annotations

from typing import Any

# The status vocabulary lives in planfile.py, which enforces the transitions. Imported rather than
# retyped so the schema the model reads can never advertise a status the gate would refuse.
from .planfile import STATUSES as _PLAN_STATUSES

JUDGE_PLAN_TOOL_SCHEMA: dict[str, Any] = {
    "name": "judge_plan",
    "description": (
        "Single-shot judge call to the configured judge alias (falls back to DeepSeek if daily/weekly "
        "budget is spent; the judge alias is delegation.backends.orchestrate.judge_alias). "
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

JUDGE_CHECK_TOOL_SCHEMA: dict[str, Any] = {
    "name": "judge_check",
    "description": (
        "Single-shot release gate call to the configured judge alias (falls back to DeepSeek if budget "
        "is spent). "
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

ORCHESTRATE_PLAN_TOOL_SCHEMA: dict[str, Any] = {
    "name": "orchestrate_plan",
    "description": (
        "The project's request/plan ledger. 'ensure' creates docs/REQUEST-LEDGER.md with the canonical "
        "header when absent; 'append' APPENDS a new numbered request (R<n+1>) and never rewrites "
        "existing entries, so a request that arrives mid-work is never lost; 'status' moves ONE entry "
        "between TODO/BUILD/DONE/? and refuses a transition that would manufacture a claim (TODO -> "
        "DONE needs evidence); 'show' returns the parsed entries and their content fingerprint. The "
        "plan must be APPROVED BY THE JUDGE (judge_check reviews it alongside the diff); an unapproved, "
        "stale or missing plan blocks git commit in the high-risk lane."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "action": {
                "type": "string",
                "enum": ["ensure", "append", "status", "show"],
                "description": "'ensure' the file exists; 'append' a new request; 'status' set one"
                               " entry's status; 'show' the current entries and fingerprint.",
            },
            "title": {"type": "string", "description": "Short imperative title (action='append')."},
            "body": {"type": "string", "description": "What the operator asked, ideally verbatim (action='append')."},
            "source": {"type": "string", "description": "Who asked — 'operator' unless relaying."},
            "entry_id": {"type": "string", "description": "Entry id such as R13 (action='status')."},
            "status": {
                "type": "string",
                "enum": list(_PLAN_STATUSES),
                "description": "Target status (action='status').",
            },
            "evidence": {
                "type": "string",
                "description": "Proof required to move an entry to DONE — a command and its result, or "
                               "an operator confirmation. A green suite is not evidence a request shipped.",
            },
            "repo_path": {
                "type": "string",
                "description": "Project root to locate the ledger in (defaults to the active working directory).",
            },
        },
        "required": ["action"],
    },
}

ORCHESTRATE_STATUS_TOOL_SCHEMA: dict[str, Any] = {
    "name": "orchestrate_status",
    "description": (
        "Return current orchestration state: active lane, live Basalt availability, gate approvals, "
        "escalation failure count, judge budget remaining, and free-alias request counters."
    ),
    "parameters": {
        "type": "object",
        "properties": {},
    },
}

JUDGE_PLAN_VERDICT_SCHEMA: dict[str, Any] = {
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
        "revised_plan": {
            "type": "string",
            "description": (
                "OPTIONAL at schema level but REQUIRED-BY-CONTRACT when verdict='change': the FULL "
                "amended plan (not a diff) the author can adopt wholesale. Empty when verdict='run' "
                "or when the judge cannot produce a revision (in which case say so in 'summary')."
            ),
        },
        "plan_changes": {
            "type": "array",
            "items": {"type": "string"},
            "description": "Short strings naming what was altered in revised_plan and why; empty when no changes.",
        },
    },
    "required": ["verdict", "summary", "findings"],
}

JUDGE_CHECK_VERDICT_SCHEMA: dict[str, Any] = {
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
        "plan_verdict": {
            "type": "string",
            "enum": ["approved", "change", "no_plan"],
            "description": (
                "The separate verdict on the PLAN LEDGER, when one was included: are the requirements "
                "concrete, testable and complete, and are the statuses honest? 'no_plan' when no "
                "ledger was provided. This is independent of the diff verdict."
            ),
        },
        "plan_findings": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "severity": {"type": "string", "enum": ["A", "B", "C"]},
                    "entry": {"type": "string"},
                    "issue": {"type": "string"},
                    "fix": {"type": "string"},
                },
                "required": ["severity", "issue", "fix"],
            },
            "description": "Defects found in the plan itself (vague requirement, dishonest status, gap).",
        },
    },
    "required": ["verdict", "summary", "findings"],
}


# ---------------------------------------------------------------------------- deprecated schemas
# The tools `sol_plan` / `sol_check` are deprecated in favour of `judge_plan` / `judge_check`, but are
# still registered and forward to the new handlers. Their TOOL schemas therefore carry the old tool
# name (the host rejects a handler whose schema name does not match the registration) while sharing
# the exact same parameter contract. The VERDICT schemas are identical objects.
SOL_PLAN_TOOL_SCHEMA: dict[str, Any] = {**JUDGE_PLAN_TOOL_SCHEMA, "name": "sol_plan"}
SOL_CHECK_TOOL_SCHEMA: dict[str, Any] = {**JUDGE_CHECK_TOOL_SCHEMA, "name": "sol_check"}
SOL_PLAN_TOOL_SCHEMA["description"] = "DEPRECATED — use judge_plan. " + str(JUDGE_PLAN_TOOL_SCHEMA["description"])
SOL_CHECK_TOOL_SCHEMA["description"] = "DEPRECATED — use judge_check. " + str(JUDGE_CHECK_TOOL_SCHEMA["description"])

SOL_PLAN_VERDICT_SCHEMA = JUDGE_PLAN_VERDICT_SCHEMA
SOL_CHECK_VERDICT_SCHEMA = JUDGE_CHECK_VERDICT_SCHEMA
