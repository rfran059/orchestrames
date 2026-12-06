"""7-tier Hermes DelegationProvider with live Basalt health AND load probing, offline rerouting,
task-level escalation, single-slot local exclusivity, and image-aware routing (Flint/Beam are
text-only)."""

from __future__ import annotations

import json
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Any, Callable

from .health import BasaltHealthMonitor
from .settings import (
    BUSY_POLICIES,
    VISION_CAPABLE_TIERS,
    VISION_FALLBACK_TIER,
    OrchestrateSettings,
    canonical_tier,
    exclusive_conflicts,
    load_settings,
    normalize_billing,
)

try:
    from agent.delegation_provider import DelegationProvider, DelegationRouteError  # type: ignore
except Exception:

    class DelegationRouteError(RuntimeError):
        pass

    class DelegationProvider:  # type: ignore
        @property
        def name(self) -> str:
            raise NotImplementedError

        def settings(self, config: dict[str, Any]) -> dict[str, Any]:
            backends = (config or {}).get("backends") or {}
            block = backends.get(self.name)
            return dict(block) if isinstance(block, dict) else {}


#: Load states. `unknown` is a first-class outcome, not a synonym for idle or busy: an inconclusive
#: probe must not move work off the cheap local tier, and must not be reported as if it were sure.
LOAD_IDLE = "idle"
LOAD_BUSY = "busy"
LOAD_UNKNOWN = "unknown"


@dataclass(frozen=True)
class LoadProbe:
    """What the local rig is doing RIGHT NOW, not merely whether it answers.

    The health probe answers "can I reach it", which is why two simultaneous scout tasks both got a
    local route and then serialised behind one slot. `is_processing` on /slots is the occupancy
    signal that makes the second dispatch's decision correct.
    """

    #: LOAD_IDLE / LOAD_BUSY / LOAD_UNKNOWN.
    state: str
    #: Slots the engine advertises. This is the REAL local ceiling (1 on this rig, measured), so it is
    #: read rather than hardcoded — a 4-slot engine must not be treated as single-slot.
    slots: int = 0
    #: Slots currently generating.
    busy_slots: int = 0
    #: The profile in memory. A request for a different one pays a ~20-25s reload even when idle.
    loaded_model: str = ""
    #: Where the answer came from: "slots", "liveness" or "" (unknown).
    source: str = ""
    detail: str = ""

    @property
    def busy(self) -> bool:
        return self.state == LOAD_BUSY

    @property
    def idle(self) -> bool:
        return self.state == LOAD_IDLE



_BASE_ROUTE_KEYS = (
    "provider",
    "model",
    "base_url",
    "api_key",
    "api_mode",
    "request_overrides",
    "fallback_providers",
    "service_tier",
    "profile",
)


class OrchestrateDelegationProvider(DelegationProvider):
    """Routes delegate_task children across local (live-probed), flint, beam, and deepseek; never exposes Sol."""

    def __init__(
        self,
        health: BasaltHealthMonitor | None = None,
        on_route: Callable[[dict[str, Any]], None] | None = None,
        escalation: Any | None = None,
        quota: Any | None = None,
    ) -> None:
        self._health = health or BasaltHealthMonitor()
        self._on_route = on_route
        self._escalation = escalation
        # OrchestrateStore used for monthly free-tier reservations; None disables metering.
        self._quota_store = quota
        self._vision_cache: dict[str, tuple[bool, float]] = {}
        # /slots results, TTL-cached exactly like the health probe: this runs on the dispatch path,
        # so a batch of 8 tasks must not pay 8 round trips to answer one question.
        self._load_cache: dict[str, tuple[LoadProbe, float]] = {}
        # Basalt tier -> monotonic deadline of the local dispatch handed out since the last probe.
        # The probe alone is racy: two route_task() calls in the same millisecond both see "idle"
        # from the same cached answer, which is precisely how two tasks were sent to qwen4 at once.
        # A lease makes the second call refresh the evidence instead of trusting a stale idle.
        self._local_lease: dict[str, float] = {}
        self._lease_lock = threading.Lock()

    @property
    def name(self) -> str:
        return "orchestrate"

    @property
    def display_name(self) -> str:
        return "Orchestrate (Basalt + Flint + Beam + DeepSeek)"

    @property
    def summary(self) -> str:
        return (
            "Probes local Basalt before dispatch; routes research/mapped edits locally when online "
            "and auto-skips to free Flint (262k) & Beam (1M) when offline, escalating failed tasks "
            "up the ladder to DeepSeek (1M). Keeps GPT 6.2 Sol strictly out of agent loops."
        )

    def _load(self, config: dict[str, Any]) -> OrchestrateSettings:
        block = self.settings(config)
        return load_settings(block if block else config)

    def task_parameters(self, config: dict[str, Any]) -> dict[str, Any]:
        settings = self._load(config)
        tier_names = [t["name"] for t in settings.tiers]
        tier_desc = "; ".join(f"{t['name']}: {t.get('description', '')}" for t in settings.tiers)
        role_names = list(settings.role_default_tiers.keys())
        role_desc = ", ".join(f"{r}->{t}" for r, t in settings.role_default_tiers.items())
        vision_names = ", ".join(VISION_CAPABLE_TIERS)
        caps = settings.free_tier_monthly_cap or {}
        cap_desc = ", ".join(f"{t} {c}/month" for t, c in caps.items() if int(c or 0) > 0)
        overflow = settings.free_tier_cap_overflow or "refuse"
        return {
            "agent_role": {
                "type": "string",
                "enum": role_names,
                "description": f"Team role (default tier: {role_desc}).",
            },
            "tier": {
                "type": "string",
                "enum": tier_names,
                "description": (
                    f"Optional explicit tier override ({tier_desc}). "
                    "If `local` is offline, tasks automatically reroute to `beam`/`flint`. "
                    "Failed tasks automatically escalate up the ladder on retry. "
                    + (
                        f"Monthly free-tier allowances ({cap_desc}) overflow to `{overflow}` when "
                        f"exhausted. "
                        if cap_desc
                        else ""
                    )
                    + "Sol is only callable via sol_plan/sol_check."
                ),
            },
            "vision_required": {
                "type": "boolean",
                "description": (
                    "Set true when this task forwards images (screenshots, diagrams, photos) in its "
                    f"`images` list. `flint` and `beam` are text-only and reject images, so the task is "
                    f"routed to a vision-capable tier instead ({vision_names}); `local` counts only "
                    f"while it is serving a vision-capable model."
                ),
            },
        }

    def description(self, config: dict[str, Any]) -> str:
        settings = self._load(config)
        cap = settings.max_parallel_subagents
        local_names = ", ".join(f"`{n}`" for n in settings.basalt_tier_names()) or "`qwen4`"
        vision_names = " or ".join(
            f"`{n}`" for n in settings.basalt_tier_names()
        ) or " or ".join(f"`{n}`" for n in VISION_CAPABLE_TIERS)
        return (
            f"Orchestrate routing is active (max {cap} parallel subagents). Pick `agent_role` per task. "
            f"The ladder runs low intelligence first: {local_names} (Qwen-class, local) -> "
            "`flint` (the local model's OVERFLOW, not a specialty: same intelligence class, 262k) -> "
            "`beam` (larger, 1M) -> `deepseek`. "
            "`scout` (read-only research), `worker` (explicitly mapped disjoint edits) and `coder` "
            "(multi-turn coding, tests, lint/build fixes) all run on local Basalt when it is up. "
            "When Basalt is offline they DEFAULT to FLINT (262k) — the same intelligence class — "
            "so local work never escalates to a bigger model; `offline_role_tiers` may override "
            "this, and /orchestrate probe reports the routes actually in force. "
            "`thinker` runs on free Beam 1.0 Contributor (1M) and is RESERVED for work the small models "
            "cannot hold: long-context synthesis, multi-file refactors, cross-module reasoning. "
            "`specialist` and `reviewer` run on DeepSeek V4.1 Flash (1M) for hard thinking, vision, and review. "
            f"IMPORTANT: Flint and Beam are text-only and cannot accept images; any task carrying images must set "
            f"`vision_required: true` so it runs on {vision_names} (or `deepseek` when Basalt is down)."
        )

    def _probe_vision(
        self, models_url: str, settings: OrchestrateSettings, model_id: str = ""
    ) -> bool:
        """Ask the live endpoint whether THIS TIER's model accepts images.

        Basalt's ``/v1/models`` lists ``architecture.input_modalities`` per model and marks the
        resident one with ``status.value == "loaded"``. The distinction matters: the loaded model and
        the tier's configured model are not necessarily the same. Probing "whichever model is loaded"
        reported text-only for every Basalt tier while Swift happened to be resident — even though the
        tier routes to Qwen4, which advertises image input — so image tasks were pushed to the paid
        tier while a free local model could have taken them.

        The tier's own ``model`` is therefore looked up by id first. Only when that id is absent from
        the listing does it fall back to the loaded-model heuristic. Any failure resolves to False
        (text-only): sending an image to a text-only model is the outcome this guard exists to stop.
        """
        base = models_url.rstrip("/")
        for url in (base, base.rsplit("/v1", 1)[0] + "/health" if "/v1" in base else base):
            try:
                req = urllib.request.Request(
                    url,
                    headers={"Accept": "application/json", "User-Agent": "hermes-orchestrate-probe/3.0"},
                )
                with urllib.request.urlopen(req, timeout=settings.basalt_probe_timeout_s) as resp:
                    payload = json.loads(resp.read(200_000).decode("utf-8", errors="replace"))
            except Exception:
                continue
            if not isinstance(payload, dict):
                continue
            models = payload.get("data") or payload.get("models") or []
            if isinstance(models, list) and models:

                def _sees_images(entry: Any) -> bool:
                    arch = (entry or {}).get("architecture") if isinstance(entry, dict) else None
                    return isinstance(arch, dict) and "image" in (arch.get("input_modalities") or [])

                if model_id:
                    for model in models:
                        if isinstance(model, dict) and str(model.get("id") or "") == model_id:
                            return _sees_images(model)
                loaded = [
                    m
                    for m in models
                    if isinstance(m, dict)
                    and str(
                        ((m.get("status") or {}) if isinstance(m.get("status"), dict) else {}).get(
                            "value", ""
                        )
                    ).lower()
                    == "loaded"
                ]
                for model in loaded or models:
                    if _sees_images(model):
                        return True
                return False
            # /health reports a single boolean and names no model; only trust it when the caller did
            # not name a model, since it describes whatever is resident.
            if not model_id and isinstance(payload.get("images"), bool):
                return bool(payload["images"])
            continue
        return False

    @staticmethod
    def _avoidable_free_spend(
        *, tier: str, requested_tier: str, basalt_offline: bool, basalt_busy: bool = False
    ) -> bool:
        """True when a metered free tier was chosen although the local rig was healthy.

        flint and beam are capped at 1000 API REQUESTS a month, counted per tool call, so choosing
        one while qwen4 could have taken the work is the failure mode that drained 243 requests on a
        single audit batch. It is legitimate only for light parallelism, so this classifies rather
        than blocks: a Basalt-offline reroute is never avoidable, and explicitly asking for flint is
        a deliberate parallelism choice.

        A BUSY reroute is deliberately NOT flagged. The label already says `basalt-busy-rerouted`,
        and a deliberate parallelism spill is this path's whole purpose — flagging it would make the
        signal fire on the one case it is designed for and drown out the accidental one.
        """
        if basalt_offline:
            return False
        if tier not in ("flint", "beam", "solar"):
            return False
        return requested_tier in ("qwen4", "swift") and not basalt_busy

    def _route_cooldown(self, provider: str, model: str) -> dict[str, Any] | None:
        """The active 429 cooldown for a route, or None. Never raises into the dispatch path."""
        try:
            from .ratelimit import RouteCooldowns

            return RouteCooldowns().active(provider, model)
        except Exception:
            # A cooldown is an optimisation; failing to read it must not fail the dispatch.
            return None

    def _pick_cooldown_alternative(self, tier: str, tiers: dict[str, dict[str, Any]],
                                   settings: OrchestrateSettings,
                                   require_vision: bool = False) -> str:
        """Deterministic tier to use while *tier* is rate-limited, or "".

        Order: the configured overflow target, then the other free tiers, then the paid tier last.
        Same-intelligence-class free capacity first, because a cooldown is precisely the moment not
        to start paying. Vision tasks may only move to a vision-capable tier; a task that needs an
        image must never be rerouted somewhere that cannot read one.
        """
        cands: list[str] = []
        overflow = str(settings.free_tier_cap_overflow or "").strip().lower()
        if overflow and overflow not in ("refuse", "sol") and overflow in tiers:
            cands.append(overflow)
        for name in ("flint", "solar", "beam"):
            if name in tiers and name not in cands:
                cands.append(name)
        if "deepseek" in tiers and "deepseek" not in cands:
            cands.append("deepseek")
        for name in tiers:
            if name not in cands and not settings.is_basalt_tier(name):
                cands.append(name)

        for name in cands:
            if name == tier:
                continue
            cfg = tiers.get(name) or {}
            if require_vision and not self._tier_supports_vision(name, cfg, settings):
                continue
            if self._route_cooldown(str(cfg.get("provider") or ""), str(cfg.get("model") or "")):
                continue      # that route is cooling too
            return name
        return ""

    def _pick_offline_tier(
        self,
        agent_role: str | None,
        settings: OrchestrateSettings,
        tiers: dict[str, dict[str, Any]],
    ) -> str:
        if agent_role and agent_role in settings.offline_role_tiers:
            candidate = settings.offline_role_tiers[agent_role]
            # "Basalt is down" must not reroute onto another Basalt tier: they share the endpoint,
            # so the reroute would land on the thing that just failed.
            if candidate in tiers and not settings.is_basalt_tier(candidate):
                return candidate
        # A role whose default tier is NOT Basalt does not need an offline fallback at all —
        # `specialist`/`reviewer` are already on deepseek. Falling through to local_offline_tier
        # silently DOWNGRADED them to flint whenever Basalt was down, and it did so for every task
        # that explicitly asked for a Basalt tier too: a vision-hard architecture task landed on the
        # weakest free model with no notice.
        if agent_role:
            intended = settings.role_default_tiers.get(agent_role)
            if intended and intended in tiers and not settings.is_basalt_tier(intended):
                return intended
        if settings.local_offline_tier in tiers and not settings.is_basalt_tier(
            settings.local_offline_tier
        ):
            return settings.local_offline_tier
        # Never reroute "Basalt is down" onto another Basalt tier: they share the endpoint.
        # solar before flint: same free class, double the window. flint then beam.
        for fallback_name in ("solar", "flint", "beam"):
            if fallback_name in tiers and not settings.is_basalt_tier(fallback_name):
                return fallback_name
        raise DelegationRouteError(
            "Local Basalt is offline and neither `flint` nor `beam` fallback tier is configured."
        )

    # ----------------------------------------------------------------- local load probe
    def _slots_url(self, settings: OrchestrateSettings, tier_cfg: dict[str, Any] | None) -> str:
        """/slots for the endpoint this tier is served by.

        Derived from the tier's health_url so the SAME override that makes the health probe testable
        also makes the load probe testable — no second env var or config key to keep in sync. llama.cpp
        serves /slots beside /v1/models on the same origin.
        """
        probe_url = str((tier_cfg or {}).get("health_url") or settings.basalt_health_url)
        base = probe_url.rstrip("/")
        for suffix in ("/v1/models", "/models", "/v1", "/health"):
            if base.endswith(suffix):
                base = base[: -len(suffix)]
                break
        return base.rstrip("/") + "/slots"

    def _probe_load(
        self,
        settings: OrchestrateSettings,
        tier_cfg: dict[str, Any] | None = None,
        *,
        force: bool = False,
    ) -> LoadProbe:
        """Occupancy of the local rig, from /slots, then liveness, else UNKNOWN.

        The online probe answers "does it respond", and two concurrent dispatches both got a 200 and
        both went to qwen4 — then serialised behind one slot. This asks the question that actually
        decides the route: is the single slot already generating.

        Degradation order matters. /slots sees load from ANY client, so it is authoritative. An older
        server without it falls back to a bounded 1-token completion where "accepts but does not
        answer within the timeout" means BUSY. Anything inconclusive is UNKNOWN, and UNKNOWN never
        reroutes: an inconclusive probe must not silently move work off the cheap local tier.
        """
        url = self._slots_url(settings, tier_cfg)
        now = time.monotonic()
        cached = self._load_cache.get(url)
        if not force and cached is not None and settings.basalt_probe_ttl_s > 0:
            if (now - cached[1]) < settings.basalt_probe_ttl_s:
                return cached[0]

        probe = self._probe_slots(url, settings.basalt_probe_timeout_s)
        if probe.state == LOAD_UNKNOWN:
            liveness = self._probe_liveness(url, settings.basalt_probe_timeout_s)
            # Only replace UNKNOWN: /slots already gave a better answer when it worked.
            if liveness.state != LOAD_UNKNOWN:
                probe = liveness
        self._load_cache[url] = (probe, time.monotonic())
        return probe

    def _probe_slots(self, url: str, timeout_s: float) -> LoadProbe:
        """Parse /slots, treating ANY unexpected shape as UNKNOWN rather than guessing."""
        try:
            req = urllib.request.Request(
                url,
                headers={"Accept": "application/json", "User-Agent": "hermes-orchestrate-probe/3.0"},
            )
            with urllib.request.urlopen(req, timeout=timeout_s) as resp:
                code = getattr(resp, "status", None) or resp.getcode()
                body = resp.read(200_000)
        except urllib.error.HTTPError as exc:
            # 404/405 = this engine has no /slots (older llama.cpp); that is UNKNOWN, not idle.
            return LoadProbe(LOAD_UNKNOWN, detail=f"/slots HTTP {exc.code}")
        except Exception as exc:
            return LoadProbe(LOAD_UNKNOWN, detail=f"{type(exc).__name__}: {exc}")
        try:
            code_int = int(code) if code is not None else 0
        except (TypeError, ValueError):
            code_int = 0
        if not 200 <= code_int < 300:
            return LoadProbe(LOAD_UNKNOWN, detail=f"/slots HTTP {code}")
        try:
            payload = json.loads(body.decode("utf-8", "replace"))
        except Exception:
            return LoadProbe(LOAD_UNKNOWN, detail="/slots was not JSON")
        # A LIST of slots is the llama.cpp shape. A dict is another engine's shape (or an error
        # object) and carries no slot occupancy we can read, so it is UNKNOWN.
        if not isinstance(payload, list):
            return LoadProbe(LOAD_UNKNOWN, detail=f"/slots returned {type(payload).__name__}")
        if not payload:
            # No slots advertised at all: not evidence of idleness on a rig we know has one.
            return LoadProbe(LOAD_UNKNOWN, detail="/slots listed no slots")

        slots = [s for s in payload if isinstance(s, dict)]
        if not slots:
            return LoadProbe(LOAD_UNKNOWN, detail="/slots entries were not objects")
        busy = 0
        loaded_model = ""
        for slot in slots:
            flag = slot.get("is_processing")
            state = str(slot.get("state") or "").strip().lower()
            # `state` is the finer read: an engine mid-prefill reports is_processing but a build that
            # only fills `state` must not be counted idle while it is actively decoding.
            if flag is True or (flag is None and state in ("decoding", "prefill")):
                busy += 1
            if not loaded_model:
                loaded_model = str(slot.get("model") or "")
        # BUSY means NO FREE SLOT, not "some slot is working". `any(is_processing)` would report a
        # 4-slot engine with one busy slot as saturated and reroute three tasks it could have served;
        # on this rig the two coincide (one slot), so the real hardware answer is unchanged. The
        # per-slot counts stay in the probe so occupancy is still visible either way.
        saturated = busy >= len(slots)
        return LoadProbe(
            LOAD_BUSY if saturated else LOAD_IDLE,
            slots=len(slots),
            busy_slots=busy,
            loaded_model=loaded_model,
            source="slots",
            detail=f"{busy}/{len(slots)} slot(s) processing",
        )

    def _probe_liveness(self, slots_url: str, timeout_s: float) -> LoadProbe:
        """Fallback for a server with no /slots: a tiny completion with a short timeout.

        "Accepted the connection but did not answer in time" is the only load signal available there,
        and it means BUSY: a free slot answers a 1-token request in milliseconds. A refusal or a
        connection error means the endpoint is not usable, which is the offline path's job, so it
        stays UNKNOWN here rather than double-reporting an outage as load. The whole probe is capped
        at one timeout: it runs on the dispatch path and must never stack a second wait.
        """
        base = slots_url[: -len("/slots")] if slots_url.endswith("/slots") else slots_url
        url = base + "/v1/completions"
        payload = json.dumps(
            {"model": "any", "prompt": "1", "max_tokens": 1, "stream": False}
        ).encode("utf-8")
        try:
            req = urllib.request.Request(
                url,
                data=payload,
                method="POST",
                headers={
                    "Content-Type": "application/json",
                    "Accept": "application/json",
                    "User-Agent": "hermes-orchestrate-probe/3.0",
                },
            )
            with urllib.request.urlopen(req, timeout=timeout_s) as resp:
                resp.read(4096)
                return LoadProbe(LOAD_IDLE, source="liveness", detail="liveness answered")
        except urllib.error.HTTPError as exc:
            # The server SPOKE — it is not stuck on another request. A 4xx/5xx here is a request
            # problem (wrong model id, no such route), not occupancy, so it must not read as BUSY.
            if 500 <= int(getattr(exc, "code", 0) or 0) < 600:
                return LoadProbe(LOAD_UNKNOWN, detail=f"liveness HTTP {exc.code}")
            return LoadProbe(LOAD_IDLE, source="liveness", detail=f"liveness HTTP {exc.code}")
        except urllib.error.URLError as exc:
            # A timeout against a socket that CONNECTED means the rig took the request and did not
            # finish it: that is the busy signal. A refused connection did not connect at all.
            reason = getattr(exc, "reason", None)
            if isinstance(reason, TimeoutError) or "timed out" in str(reason).lower():
                return LoadProbe(LOAD_BUSY, source="liveness", detail="liveness timed out")
            return LoadProbe(LOAD_UNKNOWN, detail=f"liveness unreachable: {reason}")
        except TimeoutError:
            return LoadProbe(LOAD_BUSY, source="liveness", detail="liveness timed out")
        except Exception as exc:
            if "timed out" in str(exc).lower():
                return LoadProbe(LOAD_BUSY, source="liveness", detail="liveness timed out")
            return LoadProbe(LOAD_UNKNOWN, detail=f"{type(exc).__name__}: {exc}")

    # ----------------------------------------------------------------- local slot lease
    def _local_lease_active(self) -> bool:
        """Whether a local dispatch handed out moments ago is still presumed in flight.

        The /slots probe is cached for basalt_probe_ttl_s, so a second dispatch inside that window
        reads the same IDLE the first one read — and that is exactly the reported bug: two tasks
        routed to qwen4. The lease closes that window by making the local tier claim its slot for
        one TTL, and a second caller then refreshes /slots instead of trusting the cached idle.
        """
        now = time.monotonic()
        with self._lease_lock:
            for tier, deadline in list(self._local_lease.items()):
                if deadline <= now:
                    self._local_lease.pop(tier, None)
            return bool(self._local_lease)

    def _claim_local_slot(self, tier: str, settings: OrchestrateSettings) -> None:
        """Mark the local slot as taken for one probe TTL.

        Never longer than that: the host releases the slot when the child finishes, and nothing tells
        this provider, so the lease must expire on its own or the second task would be rerouted
        forever. A zero TTL disables the lease (the probe alone drives the decision), which is what the
        tests set to exercise the pure /slots path.
        """
        ttl = float(settings.basalt_probe_ttl_s or 0.0)
        if ttl <= 0:
            return
        with self._lease_lock:
            # Canonicalise so a legacy name and its current identity share one slot. Keying on the
            # alias let `local` and `qwen4` each claim a lease on the same physical slot.
            self._local_lease[canonical_tier(tier)] = time.monotonic() + ttl

    def _release_local_lease(self) -> None:
        """Drop every lease — called after a route that did NOT end up on a Basalt tier."""
        with self._lease_lock:
            self._local_lease.clear()

    def _overflow_order(
        self,
        avoid: str | None,
        settings: OrchestrateSettings,
        tiers: dict[str, dict[str, Any]],
        *,
        allow_basalt: bool = False,
        require_vision: bool = False,
    ) -> list[str]:
        """The deterministic order overflow candidates are tried in, cheapest-intelligence first.

        This is the ladder the user asked for, stated ONCE instead of being implied by dict
        insertion order: the configured `free_tier_cap_overflow` (the operator's own preference for
        "where does surplus work go") first, then flint, solar, beam, then deepseek as the paid last
        resort. `solar` outranks `flint` by context window, matching `_pick_offline_tier`.

        Basalt is excluded by default: this list exists for "the local slot is not available", and
        proposing a sibling would ask the rig for a different profile — a 20-25s reload to reach a
        slot that is just as exclusive. That is the swap the rig must never be made to do for load.
        """
        configured = str(settings.free_tier_cap_overflow or "").strip().lower()
        configured_canon = canonical_tier(configured)
        free_first = ["flint", "solar", "beam"]
        order: list[str] = []
        # The operator's configured overflow leads the free list WHEN IT IS A FREE TIER: that is the
        # stated preference for where surplus work goes, and honouring it is cheap. A PAID overflow
        # (`deepseek` is the shipped default) must never lead: billing for work a free tier could do
        # is the exact spend this plugin exists to prevent, so paid stays last regardless of config.
        if configured_canon in free_first:
            order.append(configured_canon)
        order.extend(t for t in free_first if t != configured_canon)
        order.append("deepseek")
        out: list[str] = []
        seen: set[str] = set()
        for name in order:
            name = canonical_tier(name)
            if not name or name in seen or name not in tiers:
                continue
            if name.lower() == "sol":
                continue
            seen.add(name)
            if not allow_basalt and settings.is_basalt_tier(name):
                continue
            # `avoid` is the tier being left behind; a reroute that returns it is not a reroute.
            if avoid and name == canonical_tier(avoid):
                continue
            if require_vision and not self._tier_supports_vision(name, tiers[name], settings):
                continue
            out.append(name)
        return out

    @staticmethod
    def _is_paid_tier(name: str, tiers: dict[str, dict[str, Any]]) -> bool:
        """Whether `name` bills real money.

        Read from the tier's own declaration rather than a name list: a config that adds a paid tier,
        or makes deepseek a plan entitlement, must be respected without editing this module. Absent a
        declaration the tier is treated as free, matching `DEFAULT_BILLING`.
        """
        cfg = tiers.get(name) or {}
        # normalize_billing maps the retired "free" spelling AND treats an unknown class as metered,
        # so a typo in a tier's billing declaration cannot make paid work look free.
        return normalize_billing(cfg.get("billing")) == "metered"

    def _next_overflow_tier(
        self,
        candidates: list[str],
        settings: OrchestrateSettings,
        *,
        tiers: dict[str, dict[str, Any]] | None = None,
    ) -> str:
        """First candidate whose monthly allowance still has room.

        Taking `candidates[0]` blindly overflowed into an EXHAUSTED free tier on every busy task,
        which the provider then refuses — a reroute that fails is worse than one that queues. The
        allowance is only consulted when a quota store is wired, so a storeless provider (and the
        tests) route purely on the deterministic order.
        """
        store = self._quota_store
        caps = settings.free_tier_monthly_cap or {}
        for name in candidates:
            cap = int(caps.get(name) or 0)
            if store is None or cap <= 0:
                return name
            try:
                # READ-ONLY: `reserve_tier_slot` would charge the alternative for a task that may
                # never run on it, and `_apply_monthly_cap` reserves the real one a moment later.
                res = store.quota_status(name, cap)
            except Exception:
                # An unreadable budget file must not make every alternative look exhausted; the
                # reservation that actually matters still runs in `_apply_monthly_cap`.
                return name
            if not res.get("exhausted"):
                return name
        return candidates[0]

    def route_task(self, task: dict[str, Any], config: dict[str, Any]) -> dict[str, Any]:
        settings = self._load(config)
        tiers = settings.tier_map()

        agent_role = task.get("agent_role")
        explicit_tier = task.get("tier")

        if explicit_tier is not None and str(explicit_tier).strip().lower() == "sol":
            raise DelegationRouteError(
                "GPT 6.2 Sol cannot run as a delegated subagent. Use single-shot sol_plan or sol_check instead."
            )

        role_tier_missing = ""
        if explicit_tier:
            requested_tier = str(explicit_tier)
        elif agent_role:
            role_key = str(agent_role)
            if role_key not in settings.role_default_tiers:
                raise DelegationRouteError(
                    f"Unknown agent_role {role_key!r}. Valid roles: {', '.join(settings.role_default_tiers)}."
                )
            requested_tier = settings.role_default_tiers[role_key]
            if requested_tier not in tiers:
                # A role whose default tier is absent from THIS config used to raise and abort every
                # dispatch for that role — so a config listing only a subset of tiers silently produced
                # no delegation at all, which is the opposite of this plugin's purpose. Fall back to the
                # configured default tier, then walk the DETERMINISTIC overflow order, and record that
                # it happened so the mismatch is visible instead of silent.
                #
                # It used to fall through to `*tiers`, i.e. dict insertion order: which tier a role landed
                # on was decided by the order the operator happened to write the YAML in, so moving a
                # block up one screen changed routing. The order below is stated explicitly for that
                # reason, and `role_tier_missing` reaches the label and tags so the substitution is
                # never invisible.
                role_tier_missing = requested_tier
                if settings.default_tier in tiers:
                    requested_tier = settings.default_tier
                else:
                    fallback_order = self._overflow_order(
                        role_tier_missing, settings, tiers, allow_basalt=True
                    )
                    # allow_basalt keeps a local-class role on a local tier when the config has one but
                    # not the one the role names (a rename mid-migration): the closest substitute for a
                    # Basalt role is another Basalt tier, not a hosted free tier.
                    if not fallback_order:
                        raise DelegationRouteError(
                            f"Role {role_key!r} wants tier {role_tier_missing!r}, which is not in this "
                            f"config, and no configured tier can stand in for it. Configured tiers: "
                            f"{', '.join(tiers)}."
                        )
                    requested_tier = fallback_order[0]
        else:
            requested_tier = settings.default_tier

        if requested_tier not in tiers:
            raise DelegationRouteError(
                f"Unknown tier {requested_tier!r}. Configured tiers: {', '.join(tiers)}."
            )

        # Sol is a single-shot judge, never a subagent, no matter HOW the tier was chosen. Only the
        # explicit `tier="sol"` path used to be refused, so a `role_default_tiers` map or a
        # `default_tier: sol` could reach gpt-6.2-sol through a role — contradicting the class
        # docstring and the guard the escalation and overflow paths already implement.
        if requested_tier == "sol":
            raise DelegationRouteError(
                "GPT 6.2 Sol cannot run as a delegated subagent. Use single-shot sol_plan or sol_check instead."
            )

        # -- image routing ------------------------------------------------------
        # Flint and Beam are text-only APIs: an image forwarded to either is dropped, so a task that
        # carries images must run on a vision-capable tier. Capability is a property of the MODEL
        # that is actually loaded, not of the tier name: a Basalt slot can serve a text-only quant,
        # so its advertised flag is verified against the live endpoint.
        vision_required = bool(task.get("vision_required"))
        vision_reroute = False
        original_tier = requested_tier

        def _vision_home(preferred: str) -> str | None:
            """First tier that can accept an image AND is reachable right now.

            Basalt tiers are vision-capable but share one endpoint: when it is down they cannot
            receive anything, so they must be skipped rather than chosen and then failed. DeepSeek is
            the only remaining vision tier, which is why an image task with Basalt offline lands
            on deepseek instead of erroring out.
            """
            order = [preferred, VISION_FALLBACK_TIER.get(preferred, ""), "deepseek", *VISION_CAPABLE_TIERS]
            seen: set[str] = set()
            for name in order:
                if not name or name in seen or name not in tiers:
                    continue
                seen.add(name)
                if not self._tier_supports_vision(name, tiers[name], settings):
                    continue
                if settings.is_basalt_tier(name) and not self._basalt_online(settings):
                    continue
                return name
            return None

        if vision_required and not self._tier_supports_vision(requested_tier, tiers[requested_tier], settings):
            fallback = _vision_home(requested_tier)
            if fallback is None:
                raise DelegationRouteError(
                    f"Task requires vision but no reachable tier can accept images "
                    f"(requested {requested_tier!r}). Flint and Beam are text-only, and the local "
                    f"Basalt endpoint is currently "
                    f"{'online' if self._basalt_online(settings) else 'offline'}."
                )
            if fallback != requested_tier:
                requested_tier = fallback
                vision_reroute = True

        chosen_tier = requested_tier
        task_escalated = False
        if self._escalation is not None:
            try:
                esc_tier, was_esc = self._escalation.resolve_route(
                    session_id=(
                        task.get("parent_session_id")
                        or task.get("session_id")
                        or task.get("conversation_id")
                    ),
                    conversation_id=task.get("conversation_id"),
                    task=task,
                    requested_tier=requested_tier,
                    role_hint=str(agent_role) if agent_role else None,
                )
                if was_esc and esc_tier in tiers and esc_tier.lower() != "sol":
                    chosen_tier = esc_tier
                    task_escalated = True
            except Exception:
                pass

        basalt_offline_reroute = False
        probe_error = ""

        if settings.is_basalt_tier(chosen_tier):
            basalt_cfg = tiers[chosen_tier]
            probe_url = str(basalt_cfg.get("health_url") or settings.basalt_health_url)
            probe = self._health.check(
                probe_url,
                timeout_s=settings.basalt_probe_timeout_s,
                ttl_s=settings.basalt_probe_ttl_s,
            )
            if not probe.online:
                chosen_tier = self._pick_offline_tier(
                    str(agent_role) if agent_role else None, settings, tiers
                )
                basalt_offline_reroute = True
                probe_error = probe.error

        # -- local slot occupancy (ONLINE but BUSY) -----------------------------
        # Being reachable is not being available. The rig holds one profile with one slot, so a
        # second task handed to it while the first is generating does not run in parallel — it waits,
        # and that is the reported bug: two scouts both "succeeded" at being routed to qwen4 and then
        # took turns. The decision here is made in code from measured occupancy, not left to the host
        # to serialise.
        basalt_busy = False
        busy_queued = False
        busy_no_alternative = False
        swap_required = False
        load_state = ""
        load_detail: dict[str, Any] = {}
        busy_policy = str(settings.busy_policy or "prefer_other").strip().lower()
        if busy_policy not in BUSY_POLICIES:
            # An unrecognised policy must not silently disable the reroute: prefer_other is the
            # default, and a typo falling back to "queue" is how the bug comes back.
            busy_policy = "prefer_other"
        # `basalt_load_probe: false` skips occupancy entirely. The lease is still consulted below, so
        # turning the probe off cannot re-open the burst window it exists to close.
        if settings.is_basalt_tier(chosen_tier) and settings.basalt_load_probe:
            leased = self._local_lease_active()
            load = self._probe_load(settings, tiers[chosen_tier], force=leased)
            load_state = load.state
            # A profile swap costs a 20-25s reload, so it is reported even when the slot is free:
            # routing to the non-resident local model is a cost decision the operator should see.
            requested_model = str(tiers[chosen_tier].get("model") or "")
            swap_required = bool(load.loaded_model and requested_model) and (
                load.loaded_model != requested_model
            )
            load_detail = {
                "state": load.state,
                "slots": load.slots,
                "busy_slots": load.busy_slots,
                "loaded_model": load.loaded_model,
                "source": load.source,
                "detail": load.detail,
                "swap_required": swap_required,
                "lease_held": leased,
            }
            # Occupancy is the probe's count OR an unexpired claim from this process. The lease is
            # what makes the burst case hard: tasks in one delegate_task call are routed microseconds
            # apart, before ANY child has started, so /slots still reads idle for each of them. The
            # in-process claim is the only evidence available in that window, and it is bound to the
            # probe TTL so it cannot outlive the burst.
            ceiling = load.slots if load.slots > 0 else 1
            occupied = max(load.busy_slots, 1 if leased else 0)
            # BUSY IS ONLY BUSY WHEN IT IS KNOWN TO BE BUSY.
            #
            # `slots == 0` means the /slots probe did not report occupancy — the endpoint is missing,
            # the engine is an older build, or the probe came back inconclusive. Treating that as
            # "saturated" made an IDLE rig look busy and moved every task to a metered free tier:
            # measured here, `state=idle slots=0 busy=0 src=liveness` rerouted a coder task to flint.
            # The whole point of the UNKNOWN state is that it must NOT move work off the free tier,
            # and that has to apply to occupancy too, not just to the state field.
            # Two independent signals count, and neither may be inferred from the other:
            #  - OCCUPANCY, from /slots. Only authoritative when the probe actually reported slots.
            #  - LIVENESS, from the bounded completion probe. A connection that accepts but does not
            #    answer IS evidence of busy, so `state == busy` must reroute even with no slot data.
            # Only the UNKNOWN/idle-without-slot-data combination is excluded, which is the case where
            # the rig is reachable and nothing said it was working.
            occupancy_known = load.slots > 0
            basalt_busy = (occupancy_known and occupied >= ceiling) or load.busy
            if basalt_busy:
                if busy_policy == "queue_local":
                    busy_queued = True
                else:
                    alternatives = self._overflow_order(
                        chosen_tier, settings, tiers, require_vision=vision_required
                    )
                    # VISION IS A HARD FILTER, and it must be re-checked HERE rather than inherited:
                    # a text-only tier that receives an image drops it, so the child answers without
                    # the visual context and nothing in its output says so. `require_vision` above
                    # asks `_tier_supports_vision` per candidate (which also probes a Basalt tier),
                    # and this second gate makes the rule unconditional — the busy path may never be
                    # the one place an image silently disappears.
                    if vision_required:
                        alternatives = [
                            n
                            for n in alternatives
                            if self._tier_supports_vision(n, tiers[n], settings)
                        ]
                    # Never spend money to dodge a WAIT. If the only tiers left are metered
                    # (deepseek), the free local slot is still the cheapest place for this task, so it
                    # queues instead of being billed. This is what keeps the busy path from turning
                    # "the rig is generating" into "charge the API allowance", and it is why an image
                    # task queues locally rather than buying vision.
                    free_alternatives = [
                        n for n in alternatives if not self._is_paid_tier(n, tiers)
                    ]
                    if not free_alternatives:
                        # No free hosted tier can take it (for an image task that is guaranteed: the
                        # free hosted tiers are text-only). Refusing would fail the task outright,
                        # which is worse than waiting on the free local slot: queue it and say so.
                        busy_no_alternative = True
                    else:
                        chosen_tier = self._next_overflow_tier(free_alternatives, settings)
                        load_detail["rerouted_from"] = canonical_tier(requested_tier)
        # NOTE: the lease is deliberately NOT released when a route leaves Basalt. It records what was
        # recently handed to the local slot, not where this route went — releasing it here meant the
        # SECOND task of a burst (rerouted to flint) cleared the claim, the THIRD task saw an idle rig
        # and took the slot too, and the burst reproduced the very bug this fixes. It expires on its
        # own after one probe TTL.

        # A vision task must not land on a text-only tier through escalation, the Basalt-offline
        # reroute, or a free-tier overflow; promote it to the nearest REACHABLE vision-capable tier.
        if vision_required and chosen_tier in tiers and not self._tier_supports_vision(
            chosen_tier, tiers[chosen_tier], settings
        ):
            fallback = _vision_home(chosen_tier)
            if fallback is None:
                raise DelegationRouteError(
                    f"Task requires vision but it was routed through {chosen_tier!r} and no "
                    f"reachable tier can accept images. Refusing rather than sending an image to "
                    f"a text-only model."
                )
            chosen_tier = fallback
            vision_reroute = True

        # -- monthly free-tier allowance ---------------------------------------
        # Reserve BEFORE the route is handed back, so two concurrent children cannot both claim the
        # last slot. Failed attempts still consume a slot: they reached the provider.
        cap_overflow = False
        cap_detail: dict[str, Any] = {}
        chosen_tier, cap_overflow, cap_detail = self._apply_monthly_cap(
            chosen_tier, tiers, settings, str(agent_role) if agent_role else None
        )
        if cap_overflow and vision_required and not self._tier_supports_vision(
            chosen_tier, tiers[chosen_tier], settings
        ):
            fallback = _vision_home(chosen_tier)
            if fallback:
                chosen_tier = fallback
                vision_reroute = True
            else:
                # The pre-cap path RAISES here. Silently continuing sent a vision task to a text-only
                # tier with no image, so the child answered blind and its output looked authoritative.
                raise DelegationRouteError(
                    f"Task requires vision but the overflow tier `{chosen_tier}` cannot accept "
                    "images and no vision-capable fallback is configured."
                )

        # RATE-LIMIT COOLDOWN, checked on the final tier and BEFORE `tier_cfg` is captured: changing
        # chosen_tier afterwards left the route dict describing the old tier (label said `flint`,
        # model still said solar). Some free tiers publish no usage counter at all (Solar Mini on the
        # Nous plan), so an HTTP 429 is the ONLY evidence the allowance is gone. Without this the
        # router keeps picking the free tier, burns a request rediscovering the same 429, and repeats
        # on every dispatch. A cooled route is skipped deterministically, like a busy or offline tier.
        cooldown_detail: dict[str, Any] = {}
        if chosen_tier in tiers:
            _cfg = tiers[chosen_tier]
            _cool = self._route_cooldown(str(_cfg.get("provider") or ""), str(_cfg.get("model") or ""))
            if _cool:
                cooldown_detail = dict(_cool)
                _alt = self._pick_cooldown_alternative(
                    chosen_tier, tiers, settings,
                    require_vision=vision_required,
                )
                if _alt:
                    cooldown_detail["rerouted_to"] = _alt
                    chosen_tier = _alt
                else:
                    cooldown_detail["no_alternative"] = True

        tier_cfg = tiers[chosen_tier]

        # Claim the slot only once the route is FINAL. Claiming before the cap/vision paths could
        # hand out a local lease for a task that ends up on another tier, which would make the next
        # genuinely local task believe the rig was occupied.
        if settings.is_basalt_tier(chosen_tier):
            self._claim_local_slot(chosen_tier, settings)

        # LOCAL FIRST, as a signal rather than a reminder. A free tier chosen while Basalt is up is
        # only ever justified by light parallelism; anything else means work that could have been
        # free is being charged to a 1000-request monthly cap. Surfacing it on the route is how a
        # pattern of that becomes visible instead of quietly draining the month.
        avoidable_free_spend = self._avoidable_free_spend(
            tier=chosen_tier,
            requested_tier=requested_tier,
            basalt_offline=basalt_offline_reroute,
            basalt_busy=basalt_busy,
        )

        route: dict[str, Any] = {}
        allowed_keys = _BASE_ROUTE_KEYS + (
            ("context_length",) if settings.pass_context_length_in_route else ()
        )
        for key in allowed_keys:
            if key in tier_cfg and tier_cfg[key] is not None:
                route[key] = list(tier_cfg[key]) if isinstance(tier_cfg[key], list) else tier_cfg[key]

        if cooldown_detail:
            route["rate_limited"] = cooldown_detail

        if role_tier_missing:
            # The substitution is reported on the ROUTE, not just logged: a role silently routed to a
            # tier its config never named is the kind of drift that hides a broken config for weeks.
            route["role_tier_missing"] = role_tier_missing

        suffix = f"{chosen_tier}:{agent_role}" if agent_role else chosen_tier
        tags: list[str] = []
        if cooldown_detail:
            tags.append("rate-limited-cooldown")
        if task_escalated:
            tags.append("escalated")
        if basalt_offline_reroute:
            tags.append("basalt-offline")
        if vision_reroute:
            tags.append("vision-rerouted")
        if basalt_busy and settings.is_basalt_tier(chosen_tier):
            # The task STAYED local: labelled with the queue tags below, not this one.
            pass
        elif basalt_busy:
            # TWO label families, because they mean opposite things and must be distinguishable in
            # the ledger: `basalt-busy-rerouted` is work that LEFT the rig, `basalt-busy-queued` /
            # `basalt-busy-no-alternative` is work that stayed and will wait for the slot.
            tags.append("basalt-busy-rerouted")
        if avoidable_free_spend:
            tags.append("free-tier-despite-basalt")
            route["avoidable_free_spend"] = True
        if cap_overflow:
            tags.append("cap-overflow")
        if role_tier_missing:
            tags.append("role-tier-missing")
        if swap_required:
            tags.append("local-swap-required")
        if busy_queued:
            # Distinguishes "the operator asked to wait" from "there was nowhere else to go", which
            # are the same route but a different decision to review.
            tags.append("basalt-busy-queued")
        if busy_no_alternative:
            tags.append("basalt-busy-no-alternative")
        label = f"{suffix}({','.join(tags)})" if tags else suffix
        route["label"] = label

        # Occupancy metadata travels WITH the route so a caller can see why it was moved without
        # re-probing. Only present when a Basalt tier was considered, so a deepseek route does not
        # carry a misleading "idle local rig" note.
        if load_state:
            route["basalt_load"] = load_detail
            route["busy_policy"] = busy_policy
            if basalt_busy:
                route["basalt_busy"] = True
            if busy_queued or busy_no_alternative:
                # Both mean "kept the local route and will wait"; the two keys below say WHICH.
                route["basalt_busy_queued"] = True
            if busy_no_alternative:
                # Queued because there was nowhere else to go, not because the operator asked.
                route["basalt_busy_no_alternative"] = True
        if swap_required:
            route["swap_required"] = True

        if self._on_route is not None:
            try:
                self._on_route(
                    {
                        "tier": chosen_tier,
                        "requested_tier": original_tier,
                        "agent_role": agent_role or "default",
                        "label": label,
                        "provider": route.get("provider", "<inherit>"),
                        "model": route.get("model", "<inherit>"),
                        "context_length": tier_cfg.get("context_length"),
                        "fallback_providers": route.get("fallback_providers"),
                        "basalt_offline_reroute": basalt_offline_reroute,
                        "task_escalated": task_escalated,
                        "vision_required": vision_required,
                        "vision_rerouted": vision_reroute,
                        "cap_overflow": cap_overflow,
                        "basalt_busy": basalt_busy,
                        "basalt_busy_queued": busy_queued or busy_no_alternative,
                        "basalt_load": load_detail or None,
                        "swap_required": swap_required,
                        "busy_policy": busy_policy if load_state else "",
                        "role_tier_missing": role_tier_missing,
                        "quota": cap_detail or None,
                        "probe_error": probe_error,
                        "goal_preview": str(task.get("goal", ""))[:160],
                    }
                )
            except Exception:
                pass

        return route

    def _apply_monthly_cap(
        self,
        tier: str,
        tiers: dict[str, dict[str, Any]],
        settings: OrchestrateSettings,
        agent_role: str | None,
        _depth: int = 0,
    ) -> tuple[str, bool, dict[str, Any]]:
        """Reserve one request against ``tier``'s monthly allowance, overflowing when exhausted.

        ``_depth`` bounds overflow chaining: one hop only.
        """
        caps = settings.free_tier_monthly_cap or {}
        if tier not in caps:
            return tier, False, {}
        cap = int(caps.get(tier) or 0)
        if cap <= 0:
            return tier, False, {}

        store = self._quota_store
        if store is None:
            return tier, False, {}

        # The cap window differs per tier: flint and beam are 1000 requests PER DAY, not per month.
        period = str((settings.free_tier_cap_period or {}).get(tier, "month")).lower()
        try:
            res = store.reserve_tier_slot(tier, cap, period=period)
        except OSError as exc:
            # The budget file could not be written (locked, read-only, full disk). Refusing here
            # would turn a bookkeeping failure into a total dispatch outage, so the free tier is
            # allowed through and the failure is surfaced in the route metadata instead.
            return tier, False, {
                "cap_unenforced": True,
                "reason": f"could not record the monthly reservation ({type(exc).__name__}: {exc})",
            }
        if res.get("granted"):
            return tier, False, res

        overflow = str(settings.free_tier_cap_overflow or "").strip().lower()
        if not overflow or overflow == "refuse" or overflow not in tiers or overflow == "sol":
            window = "Daily" if res.get("period") == "day" else "Monthly"
            raise DelegationRouteError(
                f"{window} allowance for `{tier}` is exhausted ({res['used']}/{cap} requests in "
                f"{res['bucket']}); it resets on {res['resets']}. No overflow tier is configured "
                f"(free_tier_cap_overflow={settings.free_tier_cap_overflow!r})."
            )
        if overflow == tier:
            raise DelegationRouteError(
                f"Monthly allowance for `{tier}` is exhausted ({res['used']}/{cap}) and it is also "
                f"the configured overflow tier; refusing rather than looping."
            )
        # Meter the OVERFLOW TARGET too. It used to be handed back unreserved, so once the first
        # tier was exhausted every subsequent task overflowed into it without limit — and the
        # default overflow tier (`deepseek`) plus `beam` are both quota-limited at the provider.
        # `_depth` guarantees one hop, so flint -> beam -> flint cannot loop.
        if _depth >= 1:
            raise DelegationRouteError(
                f"Monthly allowance for `{tier}` is exhausted and the overflow tier `{overflow}` "
                f"is also exhausted; refusing rather than overflowing twice."
            )
        target, target_overflowed, target_res = self._apply_monthly_cap(
            overflow, tiers, settings, agent_role, _depth=_depth + 1
        )
        if target_overflowed:
            raise DelegationRouteError(
                f"Monthly allowance for `{tier}` is exhausted and `{overflow}` overflowed again; "
                f"refusing rather than chaining overflows."
            )
        res["overflow_to"] = target
        res["overflow_quota"] = target_res
        return target, True, res

    def _tier_supports_vision(
        self, tier_name: str, tier_cfg: dict[str, Any] | None, settings: OrchestrateSettings
    ) -> bool:
        """Whether the tier can actually receive images right now.

        A statically configured ``supports_vision`` is only a claim; for a Basalt tier the live
        endpoint is asked, because whichever quant is resident decides it. Basalt membership is
        decided by provider, not by the tier being named "local" — a renamed Basalt tier used to
        lose vision entirely and image tasks were refused.
        """
        if not self._declares_vision(tier_name, tier_cfg):
            return False
        if not settings.is_basalt_tier(tier_name):
            return True
        # The endpoint's metadata is not always right: a quant can accept images while advertising
        # text-only. `trust_supports_vision` makes the tier's configured claim authoritative and skips
        # the probe. It must be set deliberately per tier — the default stays "verify", because
        # trusting a stale claim is how an image reaches a text-only model and is silently dropped.
        if bool((tier_cfg or {}).get("trust_supports_vision", False)):
            return True
        probe_url = str((tier_cfg or {}).get("health_url") or settings.basalt_health_url)
        model_id = str((tier_cfg or {}).get("model") or "")
        # Cache key includes WHAT was probed. Keying on the tier name alone meant a positive result
        # from one endpoint (or one model) survived a config change to another, so a tier pointing at a
        # text-only quant could keep receiving images because an earlier probe of a different model
        # said yes.
        cache_key = f"{tier_name}|{model_id}|{probe_url}"
        cached = self._vision_cache.get(cache_key)
        if cached is not None:
            capability, checked_at = cached
            # Honour the probe TTL. Caching forever meant a vision-capable quant seen once kept
            # receiving images after Basalt swapped in a text-only one — the module's own comment
            # ("whichever quant is resident decides it") held only until the first probe.
            if (time.monotonic() - checked_at) < settings.basalt_probe_ttl_s:
                return capability
        capability = self._probe_vision(probe_url, settings, model_id)
        self._vision_cache[cache_key] = (capability, time.monotonic())
        return capability

    def _basalt_online(self, settings: OrchestrateSettings) -> bool:
        """Whether the local Basalt endpoint is answering right now.

        Every Basalt tier shares one endpoint, so this is asked once per route and cached by the
        health monitor's own TTL. A routing decision that proposed a Basalt tier while the endpoint is
        down would simply fail at dispatch, which for a vision task means an image with nowhere to go.
        """
        try:
            probe = self._health.check(
                settings.basalt_health_url,
                timeout_s=settings.basalt_probe_timeout_s,
                ttl_s=settings.basalt_probe_ttl_s,
            )
            return bool(probe.online)
        except Exception:
            # A probe that cannot run is not evidence of health. Treat it as offline so a vision task
            # is routed to a tier that can actually take it rather than one that may not exist.
            return False

    def _declares_vision(self, tier_name: str, tier_cfg: dict[str, Any] | None) -> bool:
        """Whether the tier claims image support, by capability rather than by name.

        An explicit ``supports_vision`` in the tier's own config WINS, including an explicit
        ``false`` — a config that says a tier is text-only must never be overridden by the module's
        default list. Only when the key is absent does `VISION_CAPABLE_TIERS` supply the answer. This
        keeps a renamed or newly added tier working without editing module constants.
        """
        cfg = tier_cfg or {}
        if "supports_vision" in cfg:
            return bool(cfg["supports_vision"])
        return tier_name in VISION_CAPABLE_TIERS
