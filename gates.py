"""Single-shot model-agnostic plan/deadlock and release judge gates with budget & fallback."""

from __future__ import annotations

import json
import logging
import re
import threading
from typing import Any, Callable
from urllib.parse import urlsplit

from . import gitstate, planfile, vision_policy
from .schemas import JUDGE_CHECK_VERDICT_SCHEMA, JUDGE_PLAN_VERDICT_SCHEMA
from .settings import OrchestrateSettings
from .store import OrchestrateStore

# ── Provider egress / credential guard ────────────────────────────────────────────────────────
#
# HONEST LIMIT: this is a COMMAND-STRING guard on a fixed set of code/shell tool names, not a
# sandbox. It reads the text the model put in `code`/`command` before the tool runs and refuses
# obvious raw HTTP to a model-provider host or a reference to a credential file. A determined
# caller can defeat it (base64, a helper script already on disk, an indirect URL, another tool).
# It exists as a deterrent and an early warning, not as an enforcement boundary; the durable fix
# is host-level credential isolation for subagents (do not mount auth.json/.env into a child) plus
# an egress allowlist that only the model router can reach. Do not mistake this for a sandbox.
#
# Why it is here: on 2026-12-09 subagents whose `vision_analyze` failed with a provider
# `unsupported_model` error opened `execute_code`, read keys out of auth.json/.env, and POSTed
# directly to api.commandcode.ai and inference-api.nousresearch.com, calling six models the
# operator never configured. The router could not see or bill those calls. This guard makes that
# specific shape fail closed and names the configured vision models in the refusal.

_EGRESS_TOOL_NAMES = frozenset({
    "execute_code", "python_repl", "run_code", "code_interpreter",
    "terminal", "bash", "shell", "execute_command",
})

# Hosts that serve model inference for providers this deployment uses or has used. Configured
# base URLs are added at call time; this list covers the well-known endpoints a model might type
# from memory even when the current provider config does not name them.
_STATIC_PROVIDER_HOSTS = (
    "api.commandcode.ai",
    "inference-api.nousresearch.com",
    "api.openai.com",
    "api.anthropic.com",
    "generativelanguage.googleapis.com",
    "openrouter.ai",
)

_CREDENTIAL_TEMPLATE_SUFFIXES = (".example", ".sample", ".template", ".dist", ".defaults")

_BODY_KEYS = ("code", "command", "script", "cmd", "input", "source")


def is_egress_sensitive_tool(tool_name: str) -> bool:
    """True for the code/shell tools this guard inspects. Cheap enough for every hook call."""
    return str(tool_name or "").strip().lower() in _EGRESS_TOOL_NAMES


def _tool_body(tool_args: Any) -> str:
    if isinstance(tool_args, str):
        return tool_args
    if not isinstance(tool_args, dict):
        return str(tool_args or "")
    return "\n".join(str(tool_args.get(key) or "") for key in _BODY_KEYS)


def _host_token(raw: Any) -> str:
    """(host or host:port) for a configured URL. Loopback keeps its port so `127.0.0.1:8081`
    does not block every unrelated local command; public hosts match by name."""
    text = str(raw or "").strip()
    if not text:
        return ""
    if "://" not in text:
        text = "http://" + text
    try:
        parts = urlsplit(text)
        host = (parts.hostname or "").lower()
        port = parts.port
    except ValueError:
        return ""
    if not host:
        return ""
    loopback = host in {"127.0.0.1", "localhost", "::1", "0.0.0.0"}
    if loopback:
        return f"{host}:{port}" if port else host
    if port and port not in (80, 443):
        return f"{host}:{port}"
    return host


def _configured_provider_hosts(
    settings: OrchestrateSettings,
    hermes_config: dict[str, Any] | None,
) -> set[str]:
    hosts = set(_STATIC_PROVIDER_HOSTS)
    for entry in settings.alias_map().values():
        for key in ("base_url", "health_url", "api"):
            token = _host_token(entry.get(key))
            if token:
                hosts.add(token)

    cfg = hermes_config or {}
    model = cfg.get("model")
    if isinstance(model, dict):
        token = _host_token(model.get("base_url"))
        if token:
            hosts.add(token)
    providers = cfg.get("providers")
    if isinstance(providers, dict):
        for entry in providers.values():
            if isinstance(entry, dict):
                for key in ("base_url", "api", "url"):
                    token = _host_token(entry.get(key))
                    if token:
                        hosts.add(token)
    for key in ("fallback_providers", "custom_providers"):
        entries = cfg.get(key)
        if isinstance(entries, list):
            for entry in entries:
                if isinstance(entry, dict):
                    token = _host_token(entry.get("base_url") or entry.get("api"))
                    if token:
                        hosts.add(token)
    aux = cfg.get("auxiliary")
    if isinstance(aux, dict):
        for entry in aux.values():
            if isinstance(entry, dict):
                token = _host_token(entry.get("base_url"))
                if token:
                    hosts.add(token)
    return {h for h in hosts if h}


def _provider_host_in(body: str, hosts: set[str]) -> str:
    low = body.lower()
    for host in sorted(hosts, key=len, reverse=True):
        if host in low:
            return host
    return ""


def _credential_reference(body: str) -> str:
    """First credential-file reference in the body, or "". Templates are exempt so a diff or
    docs command over `.env.example` is not refused."""
    low = body.lower()
    for pattern in (r"(?<![a-z0-9_.-])(\.env)([a-z0-9_.-]*)", r"(?<![a-z0-9_.-])(auth\.json)([a-z0-9_.-]*)"):
        for match in re.finditer(pattern, low):
            suffix = match.group(2)
            if not suffix.startswith(_CREDENTIAL_TEMPLATE_SUFFIXES):
                return match.group(0)
    return ""


def _configured_vision_guidance(
    settings: OrchestrateSettings,
    hermes_config: dict[str, Any] | None,
) -> str:
    try:
        labels = vision_policy.configured_vision_labels(settings, hermes_config=hermes_config)
    except Exception:
        labels = []
    listed = "; ".join(labels) if labels else "(none declared in config)"
    return (
        "Configured vision models — the ONLY models you may use for image work: "
        f"{listed}. Call `vision_analyze`; if it fails, report the error. Never choose or probe "
        "a model id, call a provider endpoint directly, or read auth.json/.env."
    )


def egress_guard_denial(
    tool_name: str,
    tool_args: Any,
    settings: OrchestrateSettings | None = None,
    *,
    hermes_config: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Refuse a code/shell call that reaches a model provider outside the router, or reads keys.

    Returns ``None`` for every other tool and for legitimate commands (the false-positive control
    is deliberately broad: a normal `git status`, test run, or arithmetic cell is never blocked).
    This is a deterrent, not a sandbox — see the block comment above.
    """
    if not is_egress_sensitive_tool(tool_name):
        return None
    body = _tool_body(tool_args)
    if not body.strip():
        return None
    settings = settings or OrchestrateSettings()
    if hermes_config is None:
        try:
            hermes_config = vision_policy.load_hermes_config()
        except Exception:
            hermes_config = {}

    credential = _credential_reference(body)
    if credential:
        return {
            "action": "block",
            "message": (
                f"Blocked by orchestrate egress guard: `{tool_name}` references the credential "
                f"file `{credential}`. API keys must not be read or moved by a subagent. "
                + _configured_vision_guidance(settings, hermes_config)
            ),
        }

    host = _provider_host_in(body, _configured_provider_hosts(settings, hermes_config))
    if host:
        return {
            "action": "block",
            "message": (
                f"Blocked by orchestrate egress guard: `{tool_name}` would send raw HTTP to the "
                f"model provider host `{host}`. Direct provider calls bypass the model router and "
                "are invisible to Token Lens, so they may only reach models the operator "
                "configured. " + _configured_vision_guidance(settings, hermes_config)
            ),
        }
    return None


_PLAN_INSTRUCTIONS = """You are the high-stakes engineering judge for a software task.
You cannot edit files and this is a single-shot review. Be concise, concrete, and ruthless about real risks.
Severity levels:
- A: data loss, security flaw, broken invariant, irreversible migration error, or critical bug (blocks approval)
- B: significant correctness, edge-case, rollback, or concurrency issue (blocks approval)
- C: minor improvement or style note (does not block)

For gate='plan':
- Return verdict='run' if no A/B findings remain and the plan is safe to execute.
- Return verdict='change' if A/B findings require revising the plan first.
- Return verdict='ask_user' if a product requirement, destructive choice, or security tradeoff needs human confirmation.

When you return verdict='change', you MUST also return the AMENDED plan in `revised_plan`: the FULL plan,
not a diff, so the author can adopt it wholesale. Name what you altered and why in `plan_changes` (short
strings). Do not invent new requirements the author did not ask for; only amend to fix the A/B findings.
If you genuinely cannot produce a revised plan, leave `revised_plan` empty and say why in `summary`.
When verdict='run', `revised_plan` may be empty and `plan_changes` empty.

For gate='deadlock':
- Diagnose the root cause of the repeated failures and give a concrete recovery plan.
- Return verdict='run' with the recovery plan if clear, 'change' if the approach must pivot, or 'ask_user' if external input is needed.
"""

_CHECK_INSTRUCTIONS = """You are the final release judge for a high-risk change.
You cannot edit files and this is a single-shot gate. Inspect the diff, test output, and reviewer report carefully.
Severity levels:
- A: critical defect, data/security vulnerability, missing migration safety, unverified claim (MUST stop)
- B: material bug, unhandled error path, incomplete test coverage for risky logic (MUST stop)
- C: minor polish note (does not block release)

Return verdict='release' ONLY if there are zero A or B findings and the proof output supports the change.
Otherwise return verdict='stop' with concrete, actionable findings and a concise blocking_reason.

A PLAN LEDGER may be included. Judge it as a separate question — plan quality, not the diff — and return
it in `plan_verdict`:
- 'approved' only if every requirement is concrete and testable, the plan covers the stated goal, and
  the statuses are honest (nothing marked DONE without recorded evidence, nothing claiming shipped work
  that the diff does not contain).
- 'change' if a requirement is vague, untestable, missing, or a status overstates what is done.
- 'no_plan' when no plan ledger was provided.
An approved plan with dishonest statuses is a worse outcome than no plan: it certifies drift. If the
plan and the diff disagree about what shipped, say so in the findings.
"""


def next_stop_count(conv: dict[str, Any], fingerprint: str) -> tuple[int, dict[str, int]]:
    """Consecutive 'stop' verdicts for THIS change, plus the map to persist.

    The limit is advertised as "on this change", so it has to be keyed by change. A
    conversation-lifetime counter only reset on a release verdict, which meant that after eleven
    unrelated stops in a long session every later verdict looked like it was thrashing one change
    and the number could never fall however much honest work was done.
    """
    prev = dict(conv.get("stop_count_by_change") or {})
    prev_fp = str(conv.get("release_fingerprint") or "")
    count = int(prev.get(fingerprint, 0)) + 1
    counts = {fingerprint: count}
    if prev and prev_fp != fingerprint:
        # Keep the last finished change's count alongside this one, not the whole history.
        for key, value in prev.items():
            if key != fingerprint:
                counts[key] = value
                break
    return count, counts


def _split_guidance(snap: Any) -> str:
    """Tell the agent HOW to split, from the diff it actually produced.

    "Split the change" is useless advice at the moment it is needed: the agent already believes the
    change is atomic. So this works from the snapshot's per-file stat and groups paths by subsystem,
    which is the only decomposition that keeps the test suite importable (cutting a change by LINE
    instead crosses layer boundaries that the tests assert, which is how a previous attempt produced
    a package that would not import).

    The cap is a design constraint, not an obstacle: a change that cannot be sliced along a subsystem
    boundary was built as a monolith.
    """
    limit = getattr(snap, "max_diff_chars", 0) or 0
    total = getattr(snap, "diff_total_chars", 0) or 0
    stat = ""
    try:
        stat = str(getattr(snap, "status_short", "") or "")
    except Exception:
        stat = ""

    parts = [f"Split it into smaller commits — the cap is {limit:,} chars and the change is "
             f"{total:,}."]
    if limit:
        need = max(2, -(-total // limit))
        parts.append(f"That is about {need} commits.")

    # Group changed paths by subsystem: the top-level package/dir that owns each file.
    groups: dict[str, list[str]] = {}
    for line in stat.splitlines():
        path = line[3:].strip() if len(line) > 3 else ""
        if not path:
            continue
        # A rename shows as "old -> new". Using the whole string as a path put the group key on
        # garbage, and skipping the line (as this did) lost the path entirely — so a change that is
        # MOSTLY renames produced no groups at all and silently dropped the no-line-slicing advice
        # below. Take the destination, which is where the content now lives.
        if " -> " in path:
            path = path.split(" -> ", 1)[1].strip()
        if not path:
            continue
        head, _, rest = path.partition("/")
        key = rest and head or "(root)"
        groups.setdefault(key, []).append(path)
    if groups:
        ranked = sorted(groups.items(), key=lambda kv: -len(kv[1]))[:6]
        parts.append(
            "Group by subsystem, largest first: "
            + "; ".join(f"{name} ({len(paths)} files)" for name, paths in ranked)
            + "."
        )
    # OUTSIDE the `if groups` — this advice must survive a stat it cannot parse. Gating it on a
    # successful parse meant the one case where the operator most needs the instruction (an
    # unparseable summary) was the one case that withheld it.
    parts.append(
        "Do NOT slice by line or by hunk — a partial file breaks imports and core tests assert "
        "cross-layer invariants."
    )
    parts.append(
        "Release each slice separately: commit and judge_check it, then start the next. "
        "The cap is intentional; do not raise it to make one large draft fit."
    )
    return " ".join(parts)


def _truncate(text: str | None, limit: int) -> str:
    s = str(text or "")
    if len(s) <= limit:
        return s
    return s[:limit] + f"\n[... truncated at {limit} chars ...]"


def _answered_by(model: str | None, patterns: list[str] | tuple[str, ...]) -> bool:
    """Whether a response model id is one of the configured judge ids.

    The auxiliary ladder answers on the main provider when the requested one is exhausted, so the
    response model — not the request — is what proves which judge actually ruled. Patterns default
    to the resolved judge alias's own model id (see `settings.judge_model_patterns`), so this stays
    correct when the judge is pointed at a non-Sol alias. Matching is on model-id SEGMENTS rather
    than a bare substring: the old ``"sol"`` pattern also matched ``upstage/solar-mini4:free``, so a
    SolarMini verdict was reported as a genuine Sol ruling.
    """
    if not model:
        return False
    low = str(model).lower()
    segments = [s for s in low.replace(":", "/").replace("_", "-").split("/") if s]
    for pattern in patterns or ():
        pat = str(pattern).lower().strip()
        if not pat:
            continue
        if "/" in pat or "." in pat:
            if pat in low:
                return True
            continue
        if any(seg == pat or seg.startswith(pat + "-") or seg.endswith("-" + pat) for seg in segments):
            return True
    return False


def _route_token(value: Any) -> str:
    """A provider/model identity token: trimmed and lowercased; empty when unset."""
    return str(value or "").strip().lower()


def _provider_confirms_route(provider: Any, route_provider: Any) -> bool:
    """Whether observed host metadata names the SELECTED provider INSTANCE.

    FAIL-CLOSED, and deliberately not a family match. ``custom`` is not ``custom:basalt``: two
    ``custom:*`` entries are different configured providers that can serve the same model id, so a
    bare family label cannot establish which instance answered. A route that declares NO provider
    identifies no instance at all, so it confirms nothing — an unresolved identity is a no-match,
    never a wildcard.

    ``_answered_by_judge`` uses this to decide whether a response may be CREDITED (and charged) to
    the judge, and ``_same_route_instance`` uses it to decide whether a persisted retry target may
    be SENT to. Both must fail closed; a permissive attribution check must never be reused as an
    authorisation check.
    """
    want = _route_token(route_provider)
    got = _route_token(provider)
    return bool(want) and bool(got) and got == want


def _same_route_instance(
    persisted_provider: Any,
    persisted_model: Any,
    *,
    selected_provider: Any,
    selected_model: Any,
) -> bool:
    """Whether a PERSISTED route is exactly the selected one: same provider instance AND model.

    This gate authorises SENDING a release-review prompt through a different (task-only) call
    path, so it must fail closed on any missing half: an unresolved provider, a bare family label
    or an empty model is a no-match, never an implicit yes. Unlike an attribution label, a wrong
    answer here ships review material to a route the operator did not select.
    """
    want_model = _route_token(selected_model)
    have_model = _route_token(persisted_model)
    return (
        _provider_confirms_route(persisted_provider, selected_provider)
        and bool(want_model)
        and bool(have_model)
        and have_model == want_model
    )


def _answered_by_judge(
    provider: Any,
    model: Any,
    *,
    judge_provider: Any,
    patterns: list[str] | tuple[str, ...],
) -> bool:
    """A verdict belongs to the judge only when BOTH provider and model match its route.

    The provider half is the same fail-closed instance comparison the retry uses: a bare family
    label or an unresolved route provider proves nothing, so the response is reported as a quota
    fallback rather than credited (and charged) to the selected judge.
    """
    if not _provider_confirms_route(provider, judge_provider):
        return False
    return _answered_by(model, patterns)


def _aux_task_route(settings: OrchestrateSettings, task: str) -> tuple[str, str]:
    """The provider/model pair the HOST routes an auxiliary task from (`auxiliary.<task>`).

    This — not the task's NAME — is the route a task-only judge call actually takes. Reading it
    from the active profile's config is the only way to tell whether the legacy retry is the
    operator's selected route or a different one. Unreadable config yields ("", ""), which never
    verifies.
    """
    try:
        cfg = vision_policy.load_hermes_config() or {}
    except Exception:
        return "", ""
    aux = cfg.get("auxiliary") if isinstance(cfg, dict) else None
    entry = aux.get(str(task)) if isinstance(aux, dict) else None
    if not isinstance(entry, dict):
        return "", ""
    return str(entry.get("provider") or "").strip(), str(entry.get("model") or "").strip()


def _deprecation_warned_once(key: str, message: str) -> None:
    """Emit a deprecation notice ONCE per process.

    The deprecated `sol_plan`/`sol_check` tools forward to their `judge_*` replacements so an old
    prompt, cron entry or skill keeps working. Warning on every call would flood a long session and
    could be turned into an error by a strict test runner, so the notice is a single log line.
    """
    with _DEPRECATION_LOCK:
        if key in _DEPRECATION_WARNED:
            return
        _DEPRECATION_WARNED.add(key)
    logging.getLogger(__name__).warning("orchestrate: %s", message)


_DEPRECATION_LOCK = threading.Lock()
_DEPRECATION_WARNED: set[str] = set()


class _JudgeConfigError(RuntimeError):
    """A judge call cannot be made as CONFIGURED (not a transient model failure).

    Raised instead of silently falling through to the fallback judge: a judge alias the operator
    selected but the host will not let the plugin address is a configuration error they must fix,
    not something to paper over with a different model.
    """


def _is_llm_override_trust_error(exc: BaseException) -> bool:
    """True when *exc* is the host refusing a provider/model override on trust grounds.

    Matched by class NAME so this module does not hard-import the host's private exception type.
    """
    return type(exc).__name__ in {"PluginLlmTrustError", "LlmTrustError"}


def _call_structured_judge(
    ctx: Any,
    store: OrchestrateStore,
    settings: OrchestrateSettings,
    *,
    instructions: str,
    prompt_text: str,
    json_schema: dict[str, Any],
    purpose: str,
) -> dict[str, Any]:
    """Call the configured JUDGE in one shot, then the fallback judge if it cannot answer.

    The judge is an alias, resolved THROUGH THE ALIAS TABLE at call time, so the operator can point
    it at a local Basalt model or another provider without touching code. This is a direct model
    call in the judge role: it deliberately does NOT go through the subagent spawner, which is what
    lets an alias that cannot be delegated (Sol) still judge.
    """
    # RESOLVE FIRST. An unknown judge alias is a configuration error that must be reported, not
    # papered over by calling Sol ("rather than silently falling back").
    route = settings.judge_route()
    judge_alias = str(route.get("name") or settings.judge_alias)
    judge_provider = str(route.get("provider") or "").strip() or None
    judge_model = str(route.get("model") or "").strip() or None
    patterns = settings.judge_model_patterns(route)

    # NO JUDGE BUDGET CAP IS EVER IMPOSED. The counters are still read (the judge's own route/cost
    # accounting stays intact) but always uncapped: a plugin-side ceiling made the gate silently
    # review with a weaker model while reporting success, which is exactly what the gate exists to
    # prevent. The provider quota is the only limit. A fallback now happens only when the judge
    # cannot ANSWER.
    budget = store.budget_status(0, 0)
    use_judge = True
    fallback_reason = ""

    if use_judge:
        try:
            call_kwargs: dict[str, Any] = dict(
                instructions=instructions,
                input=[{"type": "text", "text": prompt_text}],
                json_schema=json_schema,
                task=settings.sol_task,
                purpose=purpose,
            )
            # The alias's own route is passed explicitly so the call follows `judge_alias`, not the
            # aux task's stored pair. Omitted when the alias does not declare one.
            if judge_provider:
                call_kwargs["provider"] = judge_provider
            if judge_model:
                call_kwargs["model"] = judge_model
            try:
                res = ctx.llm.complete_structured(**call_kwargs)
            except Exception as exc:
                if not _is_llm_override_trust_error(exc):
                    raise
                # The host refuses the provider/model override. The plugin-owned aux task is only
                # the SAME route while its persisted pair (`auxiliary.<task>.{provider, model}`,
                # what the host actually routes from) equals the selected judge route — verified
                # here, never inferred from the alias NAME. A repointed alias still called `sol`
                # used to retry through the legacy task purely because of its name, sending the
                # release diff to a model the operator did not select.
                task_provider, task_model = _aux_task_route(settings, settings.sol_task)
                # FAIL-CLOSED authorisation, separate from attribution: the persisted pair must BE
                # the selected route — same provider INSTANCE and same model. A bare family label
                # (`custom` for `custom:basalt`) and an unresolved judge provider are both
                # no-match, because a wrong answer here SENDS the release review somewhere the
                # operator did not select.
                verified = _same_route_instance(
                    task_provider,
                    task_model,
                    selected_provider=judge_provider,
                    selected_model=judge_model,
                )
                if not verified:
                    raise _JudgeConfigError(
                        f"judge_alias={judge_alias!r} resolves to "
                        f"{judge_provider or '?'}/{judge_model or '?'}, but the host refuses that "
                        "provider/model override, and the auxiliary task "
                        f"{settings.sol_task!r} routes to "
                        f"{task_provider or 'unset'}/{task_model or 'unset'} — NOT the selected "
                        "judge route. Retrying through it would review the diff with a model you "
                        "did not choose. Grant llm.provider_override and llm.model_override to the "
                        "orchestrate plugin (hermes plugins capabilities), point judge_alias at the "
                        f"{settings.sol_task!r} route, or update auxiliary.{settings.sol_task} to "
                        f"{judge_provider or '?'}/{judge_model or '?'}."
                    ) from exc
                # VERIFIED: the plugin-owned aux task already routes exactly where the judge was
                # pointed, so the task-only call is the same route without the override. This keeps
                # an install that has not granted override consent working unchanged.
                res = ctx.llm.complete_structured(
                    instructions=instructions,
                    input=[{"type": "text", "text": prompt_text}],
                    json_schema=json_schema,
                    task=settings.sol_task,
                    purpose=purpose,
                )
            model = getattr(res, "model", None)
            provider = getattr(res, "provider", None)
            # The auxiliary ladder silently falls back to the main provider when the judge is rate
            # limited (HTTP 429 on a used-up plan), and another provider can serve the same model
            # id. A call that was not answered by BOTH the selected provider and its model must not
            # be reported as a judge verdict: the gate's whole value is knowing which judge ruled.
            if not _answered_by_judge(
                provider, model, judge_provider=judge_provider, patterns=patterns
            ):
                return {
                    "parsed": res.parsed,
                    "model": model,
                    "provider": provider,
                    "usage": getattr(res, "usage", None),
                    "judge_alias": "fallback_quota",
                    "fallback_used": True,
                    "fallback_reason": (
                        f"{judge_alias}_unavailable: {settings.sol_task} answered by "
                        f"{provider or '?'}/{model or '?'} instead of {judge_alias} "
                        f"({judge_provider or '?'}/{judge_model or '?'})"
                    ),
                }
            # Spend is billed only once the judge is proven to have answered; the old code counted
            # here unconditionally, inflating the counters for every quota fallback.
            store.record_sol_spend(1)
            return {
                "parsed": res.parsed,
                "model": model,
                "provider": provider,
                "usage": getattr(res, "usage", None),
                "judge_alias": judge_alias,
                "fallback_used": False,
                "fallback_reason": "",
            }
        except _JudgeConfigError:
            raise
        except Exception as exc:
            fallback_reason = f"{judge_alias}_call_failed: {type(exc).__name__}: {exc}"

    try:
        res = ctx.llm.complete_structured(
            instructions=instructions,
            input=[{"type": "text", "text": prompt_text}],
            json_schema=json_schema,
            task=settings.fallback_task,
            purpose=f"{purpose}_fallback",
        )
        return {
            "parsed": res.parsed,
            "model": getattr(res, "model", None),
            "provider": getattr(res, "provider", None),
            "usage": getattr(res, "usage", None),
            "judge_alias": "fallback_deepseek",
            "fallback_used": True,
            "fallback_reason": fallback_reason,
        }
    except Exception as exc:
        raise RuntimeError(
            f"The judge alias {judge_alias!r} ({fallback_reason}) and the fallback judge "
            f"({settings.fallback_task}) both failed: {exc}"
        ) from exc


class GateHandlers:
    def __init__(
        self,
        ctx: Any,
        store: OrchestrateStore,
        get_settings: Callable[[], OrchestrateSettings],
    ) -> None:
        self.ctx = ctx
        self.store = store
        self.get_settings = get_settings

    def _check_prompt(
        self,
        snap: Any,
        goal: str,
        test_command: str,
        test_output: str,
        reviewer_report: str,
        notes: str,
        plan_body: str = "",
    ) -> str:
        prompt_parts = [
            f"Repository: {snap.repo_root} (HEAD: {snap.head})",
            f"Diff fingerprint: {snap.fingerprint[:16]}",
            f"Goal: {goal}",
            f"Proof command: {test_command}",
            f"Proof output:\n{test_output}",
        ]
        if reviewer_report:
            prompt_parts.append(f"DeepSeek Reviewer Report:\n{reviewer_report}")
        if notes:
            prompt_parts.append(f"Notes:\n{notes}")
        if plan_body:
            # The plan is judged as its own question (does it say what 'done' means, and are the
            # statuses honest?), so it is presented as its own block rather than buried in notes.
            prompt_parts.append(
                "PLAN LEDGER (the project's request ledger — judge its requirements and statuses; "
                "return plan_verdict):\n" + plan_body
            )
        prompt_parts.append(f"Git Status:\n{snap.status_short}")
        if snap.diff_stat:
            prompt_parts.append(f"Diff Stat:\n{snap.diff_stat}")
        prompt_parts.append(f"Diff:\n{snap.diff_text}")
        if snap.truncated:
            prompt_parts.append(
                f"INCOMPLETE DIFF: the judge is shown {snap.diff_seen_chars:,} of "
                f"{snap.diff_total_chars:,} characters. The diff was truncated before it was sent, "
                "so the change is only partly visible. Do not claim the whole change was reviewed: "
                "report the unseen remainder and treat any release verdict as advisory for it."
            )
        return "\n\n".join(prompt_parts)

    def _apply_verdict(
        self,
        conv_id: str,
        snap: Any,
        parsed: dict[str, Any] | None,
        outcome: dict[str, Any],
        allow_release: bool = True,
        defer_release: bool = False,
    ) -> tuple[str, int, str, bool]:
        """Persist a judge verdict. `allow_release=False` forces a REVIEW-ONLY outcome.

        The commit hook reads a release from conversation state, so anything that writes one is
        granting permission. An automatic caller cannot verify that the tree it reviewed is the tree the
        proof executed against (that observation would have to precede execution), so it passes
        `allow_release=False` and its findings are reported without unlocking a commit.

        `defer_release=True` is different and is used by `judge_check` itself: the verdict still resolves
        to `release`, but the fingerprint is NOT written here. `judge_check` applies further vetoes after
        this returns (the plan gate), and writing the release first left a window in which a concurrent
        commit check could observe a permission that was about to be withdrawn — and an exception in
        the later gate left the provisional release in place for good.
        """
        parsed = parsed or {}
        verdict = str(parsed.get("verdict") or "stop").lower()
        summary = str(parsed.get("summary") or "")
        conv = self.store.get_conv(conv_id)

        review_incomplete = bool(snap.truncated)
        # An UNREADABLE diff is also an incomplete review, and a worse one: truncation at least
        # reviewed a prefix, whereas a failed `git diff` shows the judge NOTHING and would otherwise
        # look like a clean tree. Veto a release on it for the same reason truncation is vetoed.
        if getattr(snap, "diff_unverifiable", False):
            review_incomplete = True
        # A/B findings veto a release EVEN IF the model said "release".
        #
        # The schema asks for a verdict and a findings list, and nothing stopped a response from
        # returning `release` alongside severity-A defects. Persisting that fingerprint would unlock
        # `git commit` for a diff the judge had just flagged — the one failure mode that makes the
        # entire gate worthless, because it is silent and it looks like approval.
        #
        # Trust the FINDINGS over the LABEL: a defect the judge wrote down is evidence; the verdict
        # string is the model's summary opinion of its own evidence.
        _sev = {
            str(f.get("severity") or "").strip().upper()
            for f in (parsed.get("findings") or [])
            if isinstance(f, dict)
        }
        _blocking_sev = sorted(_sev & {"A", "B"})
        if verdict == "release" and review_incomplete:
            verdict = "stop"
            if getattr(snap, "diff_unverifiable", False):
                summary = (
                    "Release verdict rejected by the gate: the diff could not be READ "
                    f"({getattr(snap, 'diff_error', '') or 'git diff failed'}), so the change was "
                    "never reviewed. An unreadable diff is not a clean tree. Judge summary was: "
                    + summary
                )[:1600]
                parsed["blocking_reason"] = "unverifiable diff: git diff failed, nothing was reviewed"
            else:
                summary = (
                    f"Release verdict rejected by the gate: the review was incomplete "
                    f"({snap.diff_seen_chars:,} of {snap.diff_total_chars:,} diff characters seen, "
                    f"{snap.diff_total_chars - snap.diff_seen_chars:,} never shown), so the judge could not "
                    f"have reviewed the whole change. {_split_guidance(snap)} "
                    f"Judge summary was: {summary}"
                )[:1600]
                parsed["blocking_reason"] = (
                    f"incomplete review: {snap.diff_total_chars - snap.diff_seen_chars:,} diff "
                    "characters were never shown to the judge"
                )

        if verdict == "release" and _blocking_sev:
            verdict = "stop"
            summary = (
                f"Release verdict rejected by the gate: the judge's own findings include blocking "
                f"severity {', '.join(_blocking_sev)} defects, so the diff cannot be released on the "
                f"strength of the verdict string alone. Judge summary was: {summary}"
            )[:1200]
            parsed["blocking_reason"] = (
                "judge returned 'release' but its findings include severity "
                + ", ".join(_blocking_sev)
            )

        if verdict == "release" and not allow_release:
            # The judge found nothing blocking, but this caller may not grant a commit. Record the
            # outcome as a CLEAN REVIEW rather than a release: it still clears the stop count so the
            # next turn is not nagged about defects that no longer exist, but no fingerprint is written
            # and `git commit` stays gated until an explicit judge_check releases.
            self.store.update_conv(
                conv_id,
                release_verdict="reviewed_clean",
                release_fingerprint=None,
                release_repo_path=snap.repo_root,
                stop_count=0,
                stop_count_by_change={},
            )
            stop_count = 0
            summary = (
                f"{summary} [advisory review: no blocking findings, but this automatic check cannot "
                f"authorize a commit — call judge_check to release]"
            ).strip()
            # Return the EFFECTIVE verdict. Returning "release" here made the ledger record a
            # permission the commit gate does not honour — an audit trail that disagrees with the gate
            # is worse than no trail.
            verdict = "reviewed_clean"
        elif verdict == "release" and defer_release:
            # RESOLVED to release, but NOT persisted: `judge_check` still has the plan gate to apply.
            # Writing the fingerprint here and revoking it later left a window where a concurrent
            # commit check saw a permission about to be withdrawn, and any exception in the later
            # gate left the provisional release in place permanently. The caller records it once the
            # verdict is final.
            stop_count = 0
        elif verdict == "release":
            self.store.update_conv(
                conv_id,
                release_verdict="release",
                release_fingerprint=snap.fingerprint,
                release_repo_path=snap.repo_root,
                committed_after_release=False,
                stop_count=0,
                stop_count_by_change={},
            )
            stop_count = 0
        else:
            stop_count, new_counts = next_stop_count(conv, snap.fingerprint)
            self.store.update_conv(
                conv_id,
                release_verdict="stop",
                release_fingerprint=None,
                release_repo_path=snap.repo_root,
                stop_count=stop_count,
                stop_count_by_change=new_counts,
                blocking_reason=str(parsed.get("blocking_reason") or "")[:600],
                release_findings=[
                    str(f.get("issue") or "").strip()
                    for f in (parsed.get("findings") or [])
                    if str(f.get("issue") or "").strip()
                ][:6],
            )
        return verdict, stop_count, summary, review_incomplete

    def judge_plan(self, params: dict[str, Any], **kwargs: Any) -> str:
        settings = self.get_settings()
        conv_id = self.store.resolve_conv_id(
            conversation_id=kwargs.get("conversation_id"),
            session_id=kwargs.get("session_id"),
            parent_session_id=kwargs.get("parent_session_id"),
        )
        gate = str(params.get("gate") or "plan")
        goal = str(params.get("goal") or "").strip()
        plan = str(params.get("plan") or "").strip()
        files = params.get("files") or []
        risks = str(params.get("risks") or "").strip()
        excerpts = _truncate(params.get("excerpts"), settings.max_diff_chars)

        if not goal or not plan:
            return json.dumps({"ok": False, "error": "judge_plan requires non-empty 'goal' and 'plan'."})

        prompt_parts = [
            f"Gate: {gate}",
            f"Goal: {goal}",
            f"Plan / Attempts:\n{plan}",
        ]
        # The persisted LEDGER is submitted alongside the plan text. Approving the prose the agent
        # typed in an argument would say nothing about the file the project will actually work from,
        # so the file is read here and its fingerprint captured BEFORE the call: the approval is then
        # bound to the content the judge was shown, not to whatever is on disk afterwards.
        repo_path_hint = params.get("repo_path") or None
        plan_override = str(getattr(settings, "plan_file", "") or "") or None
        submitted_fp = ""
        submitted_truncated = False
        if gate == "plan":
            ledger = planfile.find_plan(repo_path_hint, override=plan_override)
            if ledger is not None:
                # ONE read yields the text, the truncation flag AND the fingerprint, so the three
                # always describe the same version. Reading the text and the fingerprint separately
                # let an edit between the two bind a verdict to content the judge never saw.
                _budget = max(2000, settings.max_diff_chars // 8)
                _body, submitted_truncated, submitted_fp = planfile.plan_review_payload(
                    ledger, _budget
                )
                if submitted_truncated:
                    prompt_parts.append(
                        f"INCOMPLETE PLAN: only the first {_budget:,} characters of the ledger at "
                        f"{ledger} are shown; the remainder was NOT provided. You cannot approve a "
                        "plan you have not fully seen — say so rather than approving it."
                    )
                prompt_parts.append(f"Request ledger on disk ({ledger}):\n{_body}")
        if files:
            prompt_parts.append("Files:\n" + "\n".join(f"- {f}" for f in files))
        if risks:
            prompt_parts.append(f"Risks:\n{risks}")
        if excerpts:
            prompt_parts.append(f"Excerpts / Evidence:\n{excerpts}")

        try:
            outcome = _call_structured_judge(
                self.ctx,
                self.store,
                settings,
                instructions=_PLAN_INSTRUCTIONS,
                prompt_text="\n\n".join(prompt_parts),
                json_schema=JUDGE_PLAN_VERDICT_SCHEMA,
                purpose=f"orchestrate_judge_{gate}",
            )
        except Exception as exc:
            self.store.append_ledger("gate_error", gate=f"judge_{gate}", conv_id=conv_id, error=str(exc))
            return json.dumps({"ok": False, "error": str(exc)})

        parsed = outcome["parsed"] or {}
        verdict = str(parsed.get("verdict") or "change").lower()
        summary = str(parsed.get("summary") or "")
        revised_plan = str(parsed.get("revised_plan") or "")
        plan_changes = [str(x) for x in (parsed.get("plan_changes") or [])]

        if gate == "plan":
            plan_override = str(getattr(settings, "plan_file", "") or "") or None
            plan_ledger = planfile.find_plan(repo_path_hint, override=plan_override)
            ledger_approved: bool | None = None
            ledger_fp = ""
            if plan_ledger is not None:
                # GUARDED: a ledger that became unreadable WHILE the judge was running must produce a
                # structured rejection, not an OSError escaping after the call was billed.
                try:
                    ledger_fp = str(planfile.parse_plan(plan_ledger).get("fingerprint") or "")
                except OSError:
                    ledger_fp = ""
                    submitted_truncated = True   # unreadable is never approvable
                # Approve the LEDGER only when the review approved it AND the content just read is
                # the content submitted. `repo_path_hint` is the cwd the file was read from, so a
                # concurrent edit cannot be approved by reading a different version than was sent.
                # Approve the LEDGER only when the judge approved it, the content just read is the
                # content submitted, AND the judge saw all of it. `submitted_truncated` closes the
                # last hole: a plan longer than the review budget was shown as a PREFIX, so a `run`
                # verdict on it approved text nobody examined.
                #
                # BLOCKING FINDINGS VETO THE LABEL, exactly as they do on the diff path. A response
                # that says `run` while listing a severity A/B defect has not approved anything, and
                # trusting the string let this path persist an approval the findings contradicted.
                _plan_sev = {
                    str(f.get("severity") or "").strip().upper()
                    for f in ((parsed or {}).get("findings") or [])
                    if isinstance(f, dict)
                }
                _plan_blocking = sorted(_plan_sev & {"A", "B"})
                ledger_approved = (
                    verdict == "run"
                    and ledger_fp == submitted_fp
                    and bool(ledger_fp)
                    and not submitted_truncated
                    and not _plan_blocking
                )
            # ONE EFFECTIVE VERDICT. `verdict` is the judge's LABEL; `effective_verdict` is what this
            # gate actually permits. A `run` label alongside blocking findings, a truncated plan or a
            # fingerprint mismatch is not an approval, and reporting "run" plus edits_unblocked=true
            # in that case promised a permission the stored state denied.
            effective_verdict = verdict
            if gate == "plan" and verdict == "run" and ledger_approved is False:
                effective_verdict = "stop"
            updates: dict[str, Any] = {
                "plan_verdict": verdict,
                "plan_summary": summary,
                "plan_questions": list(parsed.get("questions") or []),
                # Recorded for diagnostics only: nothing reads plan_scope_files, and the per-edit
                # plan gate was removed because a pre_tool_call hook cannot enforce one soundly.
                "plan_scope_files": [str(f) for f in (files or [])],
                "plan_revised": bool(revised_plan),
                # Submitting a NEW plan revision voids the outstanding release, exactly as before —
                # the release fingerprint described a diff whose plan was not this one.
                "release_verdict": None,
                "release_fingerprint": None,
            }
            if ledger_approved is not None:
                updates.update(
                    plan_judged_fingerprint=ledger_fp,
                    plan_approval_verdict="approved" if ledger_approved else "rejected",
                    plan_approval_path=str(plan_ledger),
                    plan_approval_summary=summary[:600],
                    plan_approval_fingerprint=ledger_fp if ledger_approved else None,
                    plan_required=True,
                )
            self.store.update_conv(conv_id, **updates)
        else:
            self.store.update_conv(conv_id, escalated_to_sol=True)

        budget_after = self.store.budget_status(settings.sol_budget_per_day, settings.sol_budget_per_week)
        self.store.append_ledger(
            "gate",
            gate=f"judge_{gate}",
            conv_id=conv_id,
            verdict=effective_verdict,
            summary=summary[:1200],
            findings=[{
                "severity": f.get("severity"),
                "file": f.get("file"),
                "issue": str(f.get("issue") or "")[:400],
                "fix": str(f.get("fix") or "")[:400],
            } for f in (parsed.get("findings") or [])][:12],
            judge_alias=outcome["judge_alias"],
            fallback_used=outcome["fallback_used"],
            fallback_reason=outcome["fallback_reason"],
            model=outcome["model"],
            provider=outcome["provider"],
        )

        return json.dumps(
            {
                "ok": True,
                "gate": gate,
                "verdict": effective_verdict,
                "judge_verdict": verdict,
                "summary": summary,
                "findings": parsed.get("findings", []),
                "questions": parsed.get("questions", []),
                "approved_scope": parsed.get("approved_scope", ""),
                "revised_plan": revised_plan,
                "plan_changes": plan_changes,
                "plan_revised": bool(revised_plan),
                # Derived from the APPROVAL, not the label. A rejected ledger can never unblock.
                "edits_unblocked": bool(
                    gate == "plan" and effective_verdict == "run" and ledger_approved is not False
                ),
                "judge_alias": outcome["judge_alias"],
                "fallback_used": outcome["fallback_used"],
                "fallback_reason": outcome["fallback_reason"],
                "sol_unavailable": bool(outcome["fallback_used"]),
                "model": outcome["model"],
                "provider": outcome["provider"],
                "budget": {
                    # `unlimited` is the honest report when NO cap exists: the plugin imposes no
                    # judge budget, so "remaining_today: None" must not read as "unknown".
                    "remaining_today": budget_after["remaining_today"],
                    "remaining_week": budget_after["remaining_week"],
                    "unlimited": bool(budget_after.get("unlimited")),
                },
                **({"revision_missing": True, "warning": (
                    "judge_plan returned verdict='change' but the judge supplied no revised_plan; "
                    "re-ask the judge (or revise manually) rather than guessing."
                )} if (verdict == "change" and not revised_plan) else {}),
            },
            ensure_ascii=False,
        )

    def judge_check(self, params: dict[str, Any], **kwargs: Any) -> str:
        settings = self.get_settings()
        conv_id = self.store.resolve_conv_id(
            conversation_id=kwargs.get("conversation_id"),
            session_id=kwargs.get("session_id"),
            parent_session_id=kwargs.get("parent_session_id"),
        )
        goal = str(params.get("goal") or "").strip()
        test_command = str(params.get("test_command") or "").strip()
        test_output = _truncate(params.get("test_output"), settings.max_output_chars)
        reviewer_report = _truncate(params.get("reviewer_report"), settings.max_output_chars)
        notes = str(params.get("notes") or "").strip()
        repo_arg = params.get("repo_path")
        plan_override = str(getattr(settings, "plan_file", "") or "") or None
        plan_enabled = bool(getattr(settings, "plan_gate_enabled", True))

        snap = gitstate.collect_snapshot(repo_arg, max_diff_chars=settings.max_diff_chars)
        if snap is None:
            return json.dumps(
                {
                    "ok": False,
                    "error": (
                        f"Could not locate a git repository at {repo_arg or gitstate.resolve_cwd()}. "
                        "Pass repo_path pointing to the repository root."
                    ),
                }
            )
        if not snap.has_changes:
            return json.dumps(
                {
                    "ok": False,
                    "error": "No uncommitted git changes found to review. Make and test your changes before calling judge_check.",
                    "repo_root": snap.repo_root,
                }
            )

        # THE PLAN IS PART OF THE RELEASE REVIEW.
        #
        # Judging the diff alone checks "is this change built correctly"; it says nothing about "is
        # this the change that was asked for", which is the drift this plugin keeps producing. The
        # plan is therefore handed to the same single-shot judge with the same call, and its verdict
        # is recorded against a fingerprint of the plan's CONTENT — the mechanism the release gate
        # already uses for the diff (see _apply_verdict). Nothing here makes an extra model call.
        plan_path = planfile.find_plan(snap.repo_root, override=plan_override)
        plan_body = ""
        plan_fp = ""
        plan_truncated = False
        plan_read_failed = False
        _conv_before = self.store.get_conv(conv_id)
        # A GOVERNED PLAN THAT VANISHES IS A VETO, NOT A SKIP.
        #
        # This previously gated on `plan_path is not None`, so when the ledger was DELETED the whole
        # plan block was skipped, nothing revoked the diff verdict, and judge_check persisted a release
        # with `commit_unblocked=true` — while the commit hook, which reads `plan_required` off the
        # conversation, still refused the commit. An audit trail that promises a permission the gate
        # will not honour is worse than no trail at all.
        #
        # Three independent signals, because each one alone has a hole:
        #   * a ledger exists on disk — the normal case;
        #   * this CONVERSATION has required a plan — covers a deleted ledger mid-project;
        #   * this REPOSITORY has ever adopted a plan — covers deletion before the first review, and
        #     deletion followed by a check from a FRESH conversation, where the conversation flag is
        #     empty but the project plainly governs.
        try:
            _repo_adopted = self.store.plan_repo_requires_plan(snap.repo_root)
        except Exception:
            _repo_adopted = False
        plan_governed = (
            plan_path is not None
            or bool(_conv_before.get("plan_required"))
            or _repo_adopted
        )
        if plan_path is not None and plan_enabled:
            budget_chars = max(2000, min(60_000, settings.max_diff_chars // 8))
            # ONE read gives body + truncation + fingerprint, so they cannot disagree.
            plan_body, plan_truncated, plan_fp = planfile.plan_review_payload(
                plan_path, budget_chars
            )
            # An unreadable ledger must surface as a structured veto, not an exception raised after
            # the judge returned and after credits were spent on it.
            if plan_truncated and not plan_body:
                plan_read_failed = True

        prompt_text = self._check_prompt(
            snap, goal, test_command, test_output, reviewer_report, notes, plan_body
        )

        try:
            outcome = _call_structured_judge(
                self.ctx,
                self.store,
                settings,
                instructions=_CHECK_INSTRUCTIONS,
                prompt_text=prompt_text,
                json_schema=JUDGE_CHECK_VERDICT_SCHEMA,
                purpose="orchestrate_judge_check",
            )
        except Exception as exc:
            self.store.append_ledger("gate_error", gate="judge_check", conv_id=conv_id, error=str(exc))
            return json.dumps({"ok": False, "error": str(exc)})

        parsed = outcome["parsed"] or {}
        # A RELEASE MAY NOT BE PERSISTED BEFORE THE PLAN VERDICT IS SETTLED.
        #
        # `_apply_verdict` used to write the release fingerprint immediately and the plan gate then
        # revoked it. That left a window in which a concurrent commit check could observe a RELEASE
        # that was about to be withdrawn — and if the later plan read raised, the provisional release
        # stayed in state permanently. So the diff verdict is computed here with the release
        # suppressed, and recorded only after the plan gate has had its say.
        verdict, stop_count, summary, review_incomplete = self._apply_verdict(
            conv_id, snap, parsed, outcome, defer_release=True
        )

        # ---- PLAN VERDICT: bind the judge's opinion of the ledger to the ledger's CONTENT. ----
        #
        # Same shape as the diff verdict: a label is not enough, the label plus the exact content it
        # was passed. `plan_fp` was read BEFORE the judge was called, so a plan edited in between
        # cannot inherit this approval; re-reading here and comparing is what detects that.
        plan_report: dict[str, Any] = {
            "path": str(plan_path) if plan_path else None,
            "fingerprint": plan_fp or None,
            "verdict": None,
            "ok": True,
            "state": "inactive",
            "findings": [],
        }
        if plan_governed and plan_enabled:
            if plan_path is None or plan_read_failed:
                # Missing (deleted) or unreadable: there is no current fingerprint to compare against,
                # so `approved` cannot be true and the veto below applies.
                live_fp = ""
                live_plan = {}
            else:
                # ONE post-judge read, reused for the fingerprint AND the counts. Two separate
                # `parse_plan` calls could describe different revisions, and an OSError between them
                # raised out of the handler instead of producing the structured veto this path
                # promises. An unreadable ledger degrades to the veto above.
                try:
                    live_plan = planfile.parse_plan(plan_path)
                    live_fp = str(live_plan.get("fingerprint") or "")
                except OSError:
                    live_plan = {}
                    live_fp = ""
                    plan_read_failed = True
            plan_findings = [f for f in (parsed.get("plan_findings") or []) if isinstance(f, dict)]
            blocking_plan = sorted({
                str(f.get("severity") or "").strip().upper() for f in plan_findings
            } & {"A", "B"})
            raw_plan = str(parsed.get("plan_verdict") or "").strip().lower()
            # Trust the FINDINGS over the LABEL, as the diff path does. A response that says
            # 'approved' while listing an A/B defect in the plan has not approved it.
            #
            # AND a truncated plan cannot be approved. A plan longer than the review budget was shown
            # to the judge as a PREFIX, so "approved" would mean "the part I read was fine" while the
            # unread remainder — which is where the risky steps live — was never examined. The diff
            # path already downgrades a release over a truncated diff for exactly this reason; the
            # plan path computed `plan_truncated` and then ignored it, which is the same fail-open in
            # a quieter form. Refuse, and say how to fix it (shorten the plan, or raise the plan
            # budget), rather than granting release for a document nobody fully read.
            approved = (
                raw_plan == "approved"
                and not blocking_plan
                and live_fp == plan_fp
                and plan_fp
                and not plan_truncated
            )
            if plan_path is None:
                state = "missing"        # governed plan deleted: same veto as a rejection
            elif plan_read_failed:
                state = "unreadable"     # present but could not be read: also a veto
            elif plan_truncated:
                state = "truncated"      # the judge saw a prefix, so approval is meaningless
            elif live_fp != plan_fp:
                state = "stale"          # the file changed while it was being judged
            elif not raw_plan:
                state = "never_submitted"  # the judge returned no plan verdict at all
            elif approved:
                state = "approved"
            else:
                state = "rejected"
            # Counts/entries reuse the SAME parse as the fingerprint, so a report can never describe a
            # revision other than the one that was approved.
            if plan_path is None or plan_read_failed:
                _counts, _entries_n = {}, 0
            else:
                _counts = live_plan.get("counts") or {}
                _entries_n = len(live_plan.get("entries") or [])
            plan_report.update(
                verdict=raw_plan or None,
                ok=bool(approved),
                state=state,
                findings=plan_findings[:8],
                counts=_counts,
                entries=_entries_n,
                truncated=plan_truncated,
            )
            if blocking_plan:
                plan_report["blocking_severity"] = blocking_plan
            self.store.update_conv(
                conv_id,
                plan_judged_fingerprint=plan_fp,
                plan_approval_fingerprint=live_fp if approved else None,
                plan_approval_verdict="approved" if approved else "rejected",
                plan_approval_path=str(plan_path),
                plan_approval_summary=(
                    str(parsed.get("summary") or "")[:600] if approved
                    else " ".join(str(f.get("issue") or "") for f in plan_findings)[:600]
                ),
                plan_required=True,
            )

            # An unapproved plan must not leave a release standing. Writing `release` here while the
            # commit gate refuses it would make the audit trail promise a permission the gate does
            # not honour — the exact discrepancy the release gate exists to prevent.
            if verdict == "release" and not approved:
                verdict = "stop"
                stop_count, new_counts = next_stop_count(self.store.get_conv(conv_id), snap.fingerprint)
                summary = (
                    f"Release rejected by the plan gate: the plan at {plan_path} was not approved "
                    f"({state}"
                    + (f"; blocking plan findings {', '.join(blocking_plan)}" if blocking_plan else "")
                    + "). Fix the plan, then call judge_check again. Judge summary was: " + summary
                )[:1200]
                self.store.update_conv(
                    conv_id, release_verdict="stop", release_fingerprint=None,
                    stop_count=stop_count, stop_count_by_change=new_counts,
                    blocking_reason=f"plan not approved ({state}) at {plan_path}",
                )

        # ---- RELEASE, RECORDED ONLY NOW ------------------------------------------------------
        # Every veto has been applied (incomplete/unreadable diff, blocking findings, plan gate), so
        # this is the first moment the verdict is final. One atomic write, and only when the END state
        # is `release` — never provisionally.
        if verdict == "release" and not review_incomplete:
            self.store.update_conv(
                conv_id,
                release_verdict="release",
                release_fingerprint=snap.fingerprint,
                # REQUIRED by the commit gate: it looks up the released repo to decide whether a
                # `git commit` targets the reviewed tree. Omitting it makes the gate report "no
                # released git repository is recorded" and block a commit that WAS approved.
                release_repo_path=snap.repo_root,
                committed_after_release=False,
                stop_count=0,
                stop_count_by_change={},
                blocking_reason=None,
            )
        elif verdict != "release":
            self.store.update_conv(conv_id, release_verdict="stop", release_fingerprint=None)

        budget_after = self.store.budget_status(settings.sol_budget_per_day, settings.sol_budget_per_week)
        self.store.append_ledger(
            "gate",
            gate="judge_check",
            conv_id=conv_id,
            verdict=verdict,
            # The verdict alone is not actionable. A "stop" with no reason forces a re-run just to
            # learn why, and the panel can only ever show a red badge. Keep the prose and a compact
            # form of the findings — this is the only record of what the judge objected to.
            summary=summary[:1200],
            findings=[{
                "severity": f.get("severity"),
                "file": f.get("file"),
                "issue": str(f.get("issue") or "")[:400],
                "fix": str(f.get("fix") or "")[:400],
            } for f in (parsed.get("findings") or [])][:12],
            blocking_reason=str(parsed.get("blocking_reason") or "")[:600],
            stop_count=stop_count,
            fingerprint=snap.fingerprint[:16],
            diff_truncated=snap.truncated,
            diff_total_chars=snap.diff_total_chars,
            diff_seen_chars=snap.diff_seen_chars,
            diff_incomplete=bool(snap.truncated),
            judge_alias=outcome["judge_alias"],
            fallback_used=outcome["fallback_used"],
            fallback_reason=outcome["fallback_reason"],
            model=outcome["model"],
            provider=outcome["provider"],
            plan_state=plan_report.get("state"),
            plan_verdict=plan_report.get("verdict"),
            plan_path=plan_report.get("path"),
            plan_fingerprint=(plan_fp or "")[:16] or None,
        )

        resp: dict[str, Any] = {
            "ok": True,
            "verdict": verdict,
            "summary": summary,
            "findings": parsed.get("findings", []),
            "blocking_reason": parsed.get("blocking_reason", ""),
            "fingerprint": snap.fingerprint[:16],
            "repo_root": snap.repo_root,
            # The plan half of the verdict. `plan.state` is the load-bearing field: 'approved' is the
            # only value that lets a commit through.
            "plan": plan_report,
            "plan_approved": bool(plan_report.get("ok")) and plan_report.get("state") == "approved",
            "diff_truncated": snap.truncated,
            "diff_incomplete": bool(snap.truncated),
            "diff_total_chars": snap.diff_total_chars,
            "diff_seen_chars": snap.diff_seen_chars,
            # Distinguishes "the judge said stop" from "the gate refused to accept a release verdict
            # because the review was incomplete". Without this a caller cannot tell whether a better
            # argument would help or a larger max_diff_chars is required.
            "review_incomplete": review_incomplete,
            "release_rejected_incomplete": review_incomplete and str(parsed.get("verdict") or "").lower() == "release",
            "warning": (
                f"judge_check did not see the whole change: only {snap.diff_seen_chars:,} of "
                f"{snap.diff_total_chars:,} diff characters were provided, so this verdict cannot "
                f"unblock a commit. {_split_guidance(snap)}"
                if snap.truncated
                else ""
            ),
            "commit_unblocked": verdict == "release",
            "stop_count": stop_count,
            "judge_alias": outcome["judge_alias"],
            "fallback_used": outcome["fallback_used"],
            "fallback_reason": outcome["fallback_reason"],
            "sol_unavailable": bool(outcome["fallback_used"]),
            "model": outcome["model"],
            "provider": outcome["provider"],
            "budget": {
                "remaining_today": budget_after["remaining_today"],
                "remaining_week": budget_after["remaining_week"],
                "unlimited": bool(budget_after.get("unlimited")),
            },
        }
        if stop_count >= 2:
            resp["ask_user_required"] = (
                "judge_check returned 'stop' twice on this change. Escalate to the user before retrying."
            )
        return json.dumps(resp, ensure_ascii=False)

    # ---- DEPRECATED ALIASES ---------------------------------------------------------------
    # Kept so an old prompt, cron entry or skill does not break on the rename. Identical
    # parameters, identical return shape, and each warns ONCE per process rather than per call.
    def sol_plan(self, params: dict[str, Any], **kwargs: Any) -> str:
        """Deprecated alias for `judge_plan`. Forwards unchanged; use `judge_plan`."""
        _deprecation_warned_once(
            "sol_plan",
            "sol_plan is deprecated and will be removed in a future release; use judge_plan. "
            "Forwarding this call to judge_plan.",
        )
        return self.judge_plan(params, **kwargs)

    def sol_check(self, params: dict[str, Any], **kwargs: Any) -> str:
        """Deprecated alias for `judge_check`. Forwards unchanged; use `judge_check`."""
        _deprecation_warned_once(
            "sol_check",
            "sol_check is deprecated and will be removed in a future release; use judge_check. "
            "Forwarding this call to judge_check.",
        )
        return self.judge_check(params, **kwargs)
