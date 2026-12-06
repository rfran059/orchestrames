"""Slash command handler for /orchestrate (CLI and gateway safe: returns strings, never prints)."""

from __future__ import annotations

import json
import re
from typing import Any, Callable

from .health import BasaltHealthMonitor
from .settings import OrchestrateSettings
from .store import OrchestrateStore, next_month_start
from .telemetry.commands import handle_tokens_command

_HELP = """/orchestrate commands:
  /orchestrate status                      Show mode, lane, Basalt status, gates, Sol budget, tier counts, and telemetry
  /orchestrate tokens [session|24h|reset]  Show token spread, cache hit rate, compactions, loop blocks, and escalations
  /orchestrate probe                       Force an immediate live health check against local Basalt
  /orchestrate on | off                    Enable or disable orchestration mode
  /orchestrate lane <quick|standard|high>  Manually set the active lane
  /orchestrate unlock | lock               Temporarily bypass or re-enforce high-lane edit/commit gates
  /orchestrate budget [reset|reset-all]    Inspect or reset Sol budget (reset-all also clears tier counts)
  /orchestrate ledger [N]                  Show the last N route/gate/block events (default 15)
  /orchestrate reset                       Reset lane, gates, failure counter, and session token counters
  /orchestrate help                        Show this message"""


class OrchestrateCommand:
    def __init__(
        self,
        store: OrchestrateStore,
        get_settings: Callable[[], OrchestrateSettings],
        health: BasaltHealthMonitor | None = None,
        telemetry: Any | None = None,
    ) -> None:
        self.store = store
        self.get_settings = get_settings
        self.health = health or BasaltHealthMonitor()
        self.telemetry = telemetry

    def handle(self, raw_args: str = "", **kwargs: Any) -> str:
        parts = (raw_args or "").strip().split()
        sub = parts[0].lower() if parts else "status"
        rest = parts[1:]
        settings = self.get_settings()
        session_id = kwargs.get("session_id") or kwargs.get("session_key")
        conv_id = self.store.resolve_conv_id(
            conversation_id=kwargs.get("conversation_id"),
            session_id=session_id,
        )

        if sub in ("help", "-h", "--help"):
            return _HELP

        if sub == "tokens":
            if self.telemetry is None:
                return "Token telemetry is not attached."
            return handle_tokens_command(
                self.telemetry.ledger,
                " ".join(rest),
                session_id=session_id,
                conversation_id=conv_id,
            )

        if sub == "probe":
            p = self.health.check(
                settings.basalt_health_url,
                timeout_s=settings.basalt_probe_timeout_s,
                ttl_s=settings.basalt_probe_ttl_s,
                force=True,
            )
            # Report the EFFECTIVE map, not the defaults: an operator override of
            # offline_role_tiers is honoured by the router, so naming only the defaults would lie.
            offline_summary = ", ".join(
                f"{role}->{tier}"
                for role, tier in sorted((settings.offline_role_tiers or {}).items())
            ) or "(none configured)"
            if p.online:
                # Name the local tier and its REAL shape. This line used to print
                # `max_parallel_subagents` (the subagent cap) as the engine's slot count, so a
                # 4-slot Basalt read as "8 x 131072" — wrong in a way that matters, because the
                # cap and the engine's concurrency are different numbers.
                tiers = settings.tier_map()
                local = (
                    settings.role_default_tiers.get("scout")
                    if settings.role_default_tiers
                    else settings.default_tier
                )
                if not local or local not in tiers or not settings.is_basalt_tier(local):
                    local = (settings.basalt_tier_names() or [settings.default_tier])[0]
                cfg_local = tiers.get(local, {})
                ctx = int(cfg_local.get("context_length") or settings.local_context_window)
                slots = self._local_slots(local, settings)
                rch = ", ".join(
                    f"{role}->{tier}"
                    for role, tier in sorted(settings.role_default_tiers.items())
                    if settings.is_basalt_tier(tier)
                ) or "(none)"
                return (
                    f"Basalt ONLINE at {p.url} (HTTP {p.status_code}, {p.latency_ms}ms). "
                    f"Local tier `{local}`: {slots} channel(s) x {ctx} ctx. "
                    f"Local roles: {rch}. "
                    f"Up to {settings.max_parallel_subagents} subagents in parallel."
                )
            # OFF is OFF. The URL is already named, so a timeout/latency descriptor adds nothing the
            # operator needs — the routing consequence is the only actionable part.
            return (
                f"Basalt OFFLINE ({p.url}).\n"
                f"Effective offline routes: {offline_summary}."
            )

        if sub == "on":
            self.store.set_enabled(True)
            return "Orchestrate mode is now ON. Active lanes, Basalt probing, and gates apply on the next turn."

        if sub == "off":
            self.store.set_enabled(False)
            return "Orchestrate mode is now OFF. Turn context injection and high-lane blocks are paused."

        if sub == "unlock":
            # Per-conversation: a process-wide bypass used to disarm the gates for every session.
            self.store.migrate_global_unlock(conv_id)
            self.store.set_conv_unlocked(conv_id, True)
            self.store.append_ledger("gates_unlocked", conv_id=conv_id)
            return f"High-lane gates UNLOCKED for this conversation only ({conv_id}). Run /orchestrate lock to re-enable."

        if sub == "lock":
            self.store.set_conv_unlocked(conv_id, False)
            self.store.append_ledger("gates_locked", conv_id=conv_id)
            return f"High-lane gates ENFORCED again for this conversation ({conv_id})."

        if sub == "lane":
            return self._set_lane(conv_id, rest)

        if sub == "reset":
            conv = self.store.get_conv(conv_id)
            # Resetting used to silently drop a gated high lane, which is a way around the guard.
            if conv.get("lane") == "high" and not self.store.is_conv_unlocked(conv_id):
                return (
                    "Refusing to reset: this conversation is in the high-risk lane and its gates are "
                    "still enforced. Run /orchestrate unlock first (or commit the released change)."
                )
            self.store.reset_conv(conv_id)
            if self.telemetry is not None:
                self.telemetry.ledger.reset_session(session_id=session_id, conversation_id=conv_id)
                self.telemetry.loop_guard.clear_session(conv_id)
            return f"Reset lane, gates, failure counter, and token telemetry for session {conv_id}."

        if sub == "budget":
            return self._handle_budget(rest, settings)

        if sub == "cooldowns":
            # A 12-hour route cooldown needs a way out. `clear` takes an optional provider/model, or
            # nothing at all to release every parked route.
            try:
                from .ratelimit import RouteCooldowns

                cd = RouteCooldowns()
            except Exception as exc:                       # pragma: no cover
                return f"Cooldown store unavailable: {type(exc).__name__}: {exc}"
            if rest and rest[0].lower() == "clear":
                target = rest[1:]
                if target:
                    provider, model = target[0], (target[1] if len(target) > 1 else "")
                    n = cd.clear(provider, model)
                    return (f"Cleared the cooldown for {provider}/{model}." if n
                            else f"No active cooldown for {provider}/{model}.")
                n = cd.clear()
                return f"Cleared {n} route cooldown(s)." if n else "No active route cooldowns."
            active = cd.all_active()
            if not active:
                return ("Route cooldowns: none active. (An HTTP 429 parks a route for 12h; "
                        "`/orchestrate cooldowns clear [provider model]` releases one.)")
            lines = ["Route cooldowns (HTTP 429):"]
            for e in active:
                hrs = float(e.get("remaining_s") or 0) / 3600.0
                lines.append(
                    f"  {e.get('provider')}/{e.get('model')}: {hrs:.1f}h remaining "
                    f"({e.get('reason')}) — release with `/orchestrate cooldowns clear "
                    f"{e.get('provider')} {e.get('model')}`"
                )
            return "\n".join(lines)

        if sub == "ledger":
            limit = 15
            if rest:
                try:
                    limit = max(1, min(100, int(rest[0])))
                except ValueError:
                    return "Usage: /orchestrate ledger [N]"
            entries = self.store.read_ledger(limit=limit)
            if not entries:
                return "Ledger is empty."
            return "\n".join(json.dumps(e, ensure_ascii=False) for e in entries)

        if sub == "status":
            return self._handle_status(conv_id, session_id, settings)

        return f"Unknown subcommand {sub!r}.\n\n{_HELP}"

    def _set_lane(self, conv_id: str, rest: list[str]) -> str:
        """Apply a lane change with the same guard the orchestrate_lane tool uses."""
        if not rest or rest[0].lower() not in ("quick", "standard", "high"):
            return "Usage: /orchestrate lane <quick|standard|high>"
        target = rest[0].lower()
        current = self.store.get_conv(conv_id)
        if current.get("lane") == "high" and target != "high":
            if not self.store.is_conv_unlocked(conv_id) and not current.get("committed_after_release"):
                return (
                    "Cannot lower lane from 'high' until the change is released and committed, or "
                    "you run /orchestrate unlock. (The orchestrate_lane tool enforces the same rule.)"
                )
        updates: dict[str, Any] = {"lane": target, "lane_reason": "user_command"}
        if target == "high" and current.get("lane") != "high":
            updates.update(
                {
                    "release_verdict": None,
                    "release_fingerprint": None,
                    "push_approved_sha": None,
                    "committed_after_release": False,
                    "stop_count": 0,
                }
            )
        elif target != "high":
            updates["committed_after_release"] = False
        self.store.update_conv(conv_id, **updates)
        self.store.append_ledger("lane_change", conv_id=conv_id, from_lane=current.get("lane"), to_lane=target, reason="user_command")
        return f"Lane set to '{target}' for session {conv_id}."

    def _tier_dispatch_summary(self, settings: OrchestrateSettings, counts: dict[str, Any],
                               limit: int = 4) -> str:
        """Per-tier lifetime dispatch counts, named from the CONFIGURED ladder.

        The counter was hardcoded as `local/flint/beam/deepseek`, so once the local tiers were
        renamed (local -> qwen4/qwen4x4, and later to qwen4) every local dispatch vanished and 0 was reported
        0 forever. Retired names are folded into their current tier so historical counts are not
        lost, and only tiers with traffic are listed to keep the line short.
        """
        merged: dict[str, int] = {}
        # `deep` was the OLD NAME FOR DEEPSEEK, not a local tier. Folding it into qwen4 made
        # historical DeepSeek dispatches read as free local work — inflating the free share.
        legacy = {"local": "qwen4", "deep": "deepseek", "qwen4x4": "qwen4", "swiftx1": "swift"}
        for name, value in (counts or {}).items():
            try:
                n = int(value)
            except (TypeError, ValueError):
                continue
            if not n:
                continue
            key = legacy.get(str(name), str(name))
            merged[key] = merged.get(key, 0) + n
        if not merged:
            return "none"
        order = [t.get("name") for t in settings.tiers] + ["sol"]
        ranked = sorted(
            merged.items(),
            key=lambda kv: (order.index(kv[0]) if kv[0] in order else len(order), -kv[1]),
        )
        shown = [f"{tier}={n}" for tier, n in ranked[:limit]]
        if len(ranked) > limit:
            shown.append(f"+{len(ranked) - limit} more")
        return ", ".join(shown)

    def _local_slots(self, tier: str, settings: OrchestrateSettings) -> int:
        """How many channels the local engine serves for this tier.

        Not `max_parallel_subagents`: that is how many children the AGENT may run, not how many
        slots the engine has. Conflating them reported the assigned-child cap as local parallelism.

        A single-channel tier reports 1. Otherwise the tier's own `channels`/`slots` key wins, then
        the tier-name convention (``qwen4`` -> 4), then the configured `qwen4_channels`.
        """
        cfg = settings.tier_map().get(tier, {})
        for key in ("channels", "slots", "parallel"):
            try:
                value = int(cfg.get(key))  # type: ignore[arg-type]
                if value > 0:
                    return value
            except (TypeError, ValueError):
                continue
        # `qwen4` names its channel count; trust the tier before the flat default.
        m = re.search(r"x(\d+)$", str(tier))
        if m:
            try:
                return int(m.group(1))
            except ValueError:
                pass
        return max(1, int(settings.qwen4_channels))

    def _format_budget(self, settings: OrchestrateSettings) -> str:
        """Sol spend plus the monthly free-tier allowances and where overflow goes."""
        b = self.store.budget_status(settings.sol_budget_per_day, settings.sol_budget_per_week)
        if b.get("unlimited"):
            budget_block = (
                f"GPT 6.2 Sol spend (no plugin cap — the provider quota is the only limit):\n"
                f"  Today ({b['day']}): {b['used_today']} calls\n"
                f"  Week  ({b['week']}): {b['used_week']} calls\n"
                f"  All-time Sol calls: {b['total_all_time']}\n"
                f"  Every sol_plan/sol_check call tries Sol directly. If the plan is rate\n"
                f"  limited, the result is marked fallback_quota / sol_unavailable."
            )
        else:
            budget_block = (
                f"GPT 6.2 Sol budget (plugin cap active):\n"
                f"  Today ({b['day']}): {b['used_today']}/{b['limit_day']} used "
                f"({b['remaining_today']} remaining)\n"
                f"  Week  ({b['week']}): {b['used_week']}/{b['limit_week']} used "
                f"({b['remaining_week']} remaining)\n"
                f"  All-time Sol calls: {b['total_all_time']} | "
                f"{'AVAILABLE' if b['allowed'] else 'EXHAUSTED (DeepSeek fallback)'}\n"
                f"  Set sol_budget.per_day / .per_week to 0 to remove the cap."
            )
        return f"{budget_block}\n{self._format_monthly_caps(settings)}"

    def _format_offline_routes(self, settings: OrchestrateSettings) -> str:
        """The role -> tier map actually in force while Basalt is down.

        Status printed only `OFFLINE` plus a hardcoded 'Beam/Flint' label, which went stale the
        moment the ladder was re-tiered and never reflected an `offline_role_tiers` override. The
        map below is read from settings, so it is always what the router will really do.
        """
        routes = settings.offline_role_tiers or {}
        if not routes:
            return ""
        pairs = ", ".join(f"{role} -> {tier}" for role, tier in sorted(routes.items()))
        return f"  Basalt offline reroutes: {pairs}"

    @staticmethod
    def _cycle_start_epoch() -> float:
        """Epoch of the current billing cycle start, matching dashboard/_aggregate._cycle_start_epoch."""
        import datetime as _dt
        from .store import billing_cycle
        try:
            start = str(billing_cycle()[0])
            return _dt.datetime.strptime(start, "%Y-%m-%d").replace(
                tzinfo=_dt.timezone.utc).timestamp()
        except (ValueError, TypeError, IndexError):
            return 0.0

    @staticmethod
    def _ts_at_or_after(ts: Any, threshold: float) -> bool:
        """Telemetry rows carry epoch floats; an ISO string is tolerated rather than dropped."""
        import datetime as _dt
        if isinstance(ts, (int, float)):
            return float(ts) >= threshold
        try:
            parsed = _dt.datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
            return parsed.timestamp() >= threshold
        except (ValueError, TypeError):
            return False

    def _api_requests_per_tier(self, settings: OrchestrateSettings) -> dict[str, int]:
        """Real provider request counts per tier, from telemetry.

        Duplicated from `dashboard/_aggregate._api_requests_per_tier` rather than imported: the
        dashboard is loaded by file path in the desktop process and the CLI runs in the gateway. Both
        read the same telemetry file, so they must agree — a test asserts they do.
        """
        try:
            rows = self.store.read_telemetry(limit=200000)
        except Exception:
            return {}
        if not rows:
            return {}
        start = self._cycle_start_epoch()
        models: dict[str, set[str]] = {}
        for t in (settings.tiers or []):
            name = str(t.get("name") or "")
            model = str(t.get("model") or "")
            if name and model:
                models.setdefault(name, set()).add(model)
        out: dict[str, int] = {}
        for tier, ids in models.items():
            n = sum(
                1 for r in rows
                if str(r.get("model") or "") in ids and self._ts_at_or_after(r.get("ts"), start)
            )
            if n:
                out[tier] = n
        return out

    def _format_monthly_caps(self, settings: OrchestrateSettings) -> str:
        """`flint 137/1000 today (13.7%), resets 2026-12-07` per metered tier.

        The WINDOW is per tier: flint and beam allow 1000 requests PER DAY, so reporting them out of
        a monthly bucket understated pressure by up to 30x. The helper now reads each tier's own
        period and names it in the label.
        """
        caps = settings.free_tier_monthly_cap or {}
        metered = {k: int(v or 0) for k, v in caps.items() if int(v or 0) > 0}
        overflow = settings.free_tier_cap_overflow or "refuse"
        if not metered and not any(int(v or 0) <= 0 for v in caps.values()):
            return "Free-tier allowances: none configured (unmetered)."
        # THE CAP IS IN API REQUESTS, NOT DISPATCHES. The provider bills one request per tool turn,
        # so 8 flint dispatches cost 243 requests. This line used to print the dispatch reservation
        # and call it "reserved", which under-reported by ~20x next to a dashboard showing the real
        # figure — the same number meaning two things is worse than one honest number.
        #
        # THE WINDOW IS PER TIER. flint and beam allow 1000 requests PER DAY; a monthly bucket made
        # the same 1000 look like a month's budget, understating how close the day was to the wall.
        periods = dict(settings.free_tier_cap_period or {})
        # ONE calculation, shared with the dashboard. These used to be two implementations and they
        # disagreed in the same session (253 vs 251 for flint, 4 vs 0 for beam).
        totals = self.store.tier_window_totals(metered, periods,
                                              cycle_start_epoch=self._cycle_start_epoch())
        windows = sorted({periods.get(t, "month") for t in metered})
        if len(windows) == 1:
            header = ("Free-tier allowances (per day, resets daily):" if windows[0] == "day"
                      else f"Free-tier allowances (billing cycle, resets {next_month_start()}):")
        else:
            header = "Free-tier allowances (window differs by tier):"
        lines = [header]
        for tier, cap in metered.items():
            t = totals.get(tier) or {}
            period = str(t.get("period") or periods.get(tier, "month")).lower()
            used = int(t.get("used") or 0)
            pct = (used / cap * 100.0) if cap else 0.0
            flag = "  EXHAUSTED" if used >= cap else ""
            basis = "requests" if int(t.get("api_requests") or 0) >= int(t.get("reserved") or 0) \
                else "dispatches"
            when = "today" if period == "day" else "this cycle"
            lines.append(
                f"  {tier}: {used}/{cap} API requests {when} ({pct:.1f}%) [{basis}]{flag}"
            )

        # UNCAPPED tiers that are still being USED must be shown too. `solar` has no plugin-side
        # cap because the Nous plan's quota is the real ceiling and publishes no request counter, so
        # a cap-only listing hid the one tier whose usage is invisible everywhere else — which is
        # exactly the tier that needs watching. Its 429 cooldown is the only boundary, so say so.
        uncapped = {k: 0 for k, v in (settings.free_tier_monthly_cap or {}).items()
                    if int(v or 0) <= 0}
        if uncapped:
            extra = self.store.tier_window_totals(uncapped, periods,
                                                 cycle_start_epoch=self._cycle_start_epoch())
            for tier, t in sorted(extra.items()):
                used = int(t.get("used") or 0)
                if used <= 0:
                    continue
                period = str(t.get("period") or periods.get(tier, "month")).lower()
                when = "today" if period == "day" else "this cycle"
                lines.append(
                    f"  {tier}: {used} API requests {when} (no plugin cap — provider quota is the "
                    f"limit; a 429 parks the route for 12h)"
                )
        lines.append(
            "  (the cap counts API REQUESTS — one per tool call a child makes — so it runs far above"
            " the dispatch count)"
        )
        if overflow and overflow != "refuse":
            lines.append(f"  on exhaustion: overflow to `{overflow}` (paid)")
        else:
            lines.append("  on exhaustion: refuse the task (no overflow configured)")
        return "\n".join(lines)
        if sub == "ledger":
            limit = 15
            if rest:
                try:
                    limit = max(1, min(100, int(rest[0])))
                except ValueError:
                    return "Usage: /orchestrate ledger [N]"
            entries = self.store.read_ledger(limit=limit)
            if not entries:
                return "Ledger is empty."
            return "\n".join(json.dumps(e, ensure_ascii=False) for e in entries)

        if sub == "status":
            conv = self.store.get_conv(conv_id)
            b = self.store.budget_status(settings.sol_budget_per_day, settings.sol_budget_per_week)
            p = self.health.check(
                settings.basalt_health_url,
                timeout_s=settings.basalt_probe_timeout_s,
                ttl_s=settings.basalt_probe_ttl_s,
            )
            tc = self.store.tier_request_counts()
            fp = (conv.get("release_fingerprint") or "")[:12] or "none"
            basalt_str = (
                f"ONLINE ({p.latency_ms}ms)" if p.online else f"OFFLINE -> rerouted ({p.error})"
            )
            lines = [
                f"Orchestrate: {'ON' if self.store.is_enabled() else 'OFF'} | "
                f"Gates: {'UNLOCKED' if self.store.is_unlocked() else 'ENFORCED'}",
                f"Basalt ({p.url}): {basalt_str} | Max parallel subagents: {settings.max_parallel_subagents}",
                f"Session ({conv_id}): lane={conv['lane']} ({conv['lane_reason']})",
                f"  release_verdict={conv['release_verdict']} (fp={fp}) | "
                f"push_approved={conv.get('push_approved_sha') or 'none'}",
                f"  consecutive_failures={conv['consecutive_failures']} | stop_count={conv['stop_count']}",
                f"Sol: {b.get('summary') or 'uncapped'} | "
                f"Dispatches (lifetime): {self._tier_dispatch_summary(settings, tc)}",
            ]
            offline_map = self._format_offline_routes(settings) if not p.online else ""
            if offline_map:
                lines.append(offline_map)
            lines.append(self._format_monthly_caps(settings))
            if self.telemetry is not None:
                snap = self.telemetry.ledger.snapshot(
                    session_id=session_id, conversation_id=conv_id, window="session"
                )
                hit = snap["totals"]["cache_hit_rate"]
                hit_str = f"{round(hit * 100)}%" if hit is not None else "—"
                lines.append(
                    f"Telemetry: {snap['non_primary_pct_int']}% non-{snap['primary_label']} "
                    f"({snap['non_paid_pct_int']}% local/free) | Cache hit: {hit_str} | "
                    f"Compactions: {snap['compactions']} (deferred: {snap['compactions_deferred']}) | "
                    f"Loop blocks: {snap['loop_blocks']} | Escalations: {snap['escalations']}"
                )
            return "\n".join(lines)

    def _handle_budget(self, rest: list[str], settings: OrchestrateSettings) -> str:
        if rest and rest[0].lower() in ("reset", "reset-all"):
            include_tiers = rest[0].lower() == "reset-all"
            self.store.reset_budget(include_tiers=include_tiers)
            return (
                "Sol budget, tier dispatch counters and monthly allowances reset to 0."
                if include_tiers
                else "Sol budget counters reset to 0."
            )
        return self._format_budget(settings)

    def _handle_status(self, conv_id: str, session_id: str | None, settings: OrchestrateSettings) -> str:
        conv = self.store.get_conv(conv_id)
        b = self.store.budget_status(settings.sol_budget_per_day, settings.sol_budget_per_week)
        p = self.health.check(
            settings.basalt_health_url,
            timeout_s=settings.basalt_probe_timeout_s,
            ttl_s=settings.basalt_probe_ttl_s,
        )
        tc = self.store.tier_request_counts()
        fp = (conv.get("release_fingerprint") or "")[:12] or "none"
        basalt_str = (
            f"ONLINE ({p.latency_ms}ms)" if p.online else f"OFFLINE -> rerouted ({p.error})"
        )
        gates = (
            "UNLOCKED (this conversation)" if self.store.is_conv_unlocked(conv_id) else "ENFORCED"
        )
        lines = [
            f"Orchestrate: {'ON' if self.store.is_enabled() else 'OFF'} | Gates: {gates}",
            f"Basalt ({p.url}): {basalt_str} | Max parallel subagents: {settings.max_parallel_subagents}",
            f"Session ({conv_id}): lane={conv['lane']} ({conv['lane_reason']})",
            f"  release_verdict={conv['release_verdict']} (fp={fp}) | "
            f"push_approved={conv.get('push_approved_sha') or 'none'}",
            f"  consecutive_failures={conv['consecutive_failures']} | stop_count={conv['stop_count']}",
            f"Sol: {b.get('summary') or 'uncapped'} | "
            f"Dispatches (lifetime): {self._tier_dispatch_summary(settings, tc)}",
        ]
        offline_map = self._format_offline_routes(settings) if not p.online else ""
        if offline_map:
            lines.append(offline_map)
        lines.append(self._format_monthly_caps(settings))
        if self.telemetry is not None:
            snap = self.telemetry.ledger.snapshot(
                session_id=session_id, conversation_id=conv_id, window="session"
            )
            hit = snap["totals"]["cache_hit_rate"]
            hit_str = f"{round(hit * 100)}%" if hit is not None else "—"
            lines.append(
                f"Telemetry: {snap['non_primary_pct_int']}% non-{snap['primary_label']} "
                f"({snap['non_paid_pct_int']}% local/free) | Cache hit: {hit_str} | "
                f"Compactions: {snap['compactions']} (deferred: {snap['compactions_deferred']}) | "
                f"Loop blocks: {snap['loop_blocks']} | Escalations: {snap['escalations']}"
            )
        return "\n".join(lines)
