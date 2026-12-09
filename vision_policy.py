"""Configured-only vision model resolution.

The operator's rule: when a vision model is unusable, a caller may fall back ONLY to models that
are declared in configuration — never to a model id invented at runtime, and never by probing a
provider to see which names it will accept.

Two sources of truth are read, both local files:

* ``auxiliary.vision`` from the Hermes profile config (the model the host will actually call), and
* every alias in the orchestrate alias table whose entry declares ``supports_vision`` (or, for a
  legacy entry without the key, one of the historically vision-capable aliases).

``resolve_vision_candidate`` walks exactly that list. It performs no network I/O of any kind; a
caller that has evidence a candidate is unusable supplies it through the ``usable`` predicate
(e.g. a 400 from a previous call). If nothing declared is usable it raises
``NoConfiguredVisionModel`` naming every configured candidate, so the next step is a config edit,
not improvisation.

There is deliberately no code path here that builds a model id from a provider name, a catalog, or
a response body. The model strings returned by this module are the verbatim configured strings.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from .settings import OrchestrateSettings, VISION_CAPABLE_ALIASES, canonical_alias


class NoConfiguredVisionModel(RuntimeError):
    """No declared vision model is usable. The message names every configured candidate."""


@dataclass(frozen=True)
class VisionCandidate:
    """One model declared in configuration, with the place it was declared."""

    alias: str
    provider: str
    model: str
    source: str  # "auxiliary.vision" or "alias"

    @property
    def label(self) -> str:
        route = f"{self.provider}/{self.model}" if self.provider else self.model
        if self.source == "auxiliary.vision":
            return f"auxiliary.vision [{route}]"
        return f"{self.alias} [{route}]"


def _default_hermes_home() -> Path:
    env = os.environ.get("HERMES_HOME")
    if env:
        return Path(env)
    local = os.environ.get("LOCALAPPDATA")
    if local:
        return Path(local) / "hermes"
    return Path.home() / ".hermes"


def load_hermes_config() -> dict[str, Any]:
    """Read the active profile's config WITHOUT network. Empty dict when unavailable.

    Uses the host loader when it is importable (the plugin normally runs inside the host), then a
    direct read of ``$HERMES_HOME/config.yaml``. A failure here must not block the guard: the
    alias table alone still yields the configured vision candidates.
    """
    try:
        from hermes_cli.config import load_config_readonly

        cfg = load_config_readonly()
        if isinstance(cfg, dict):
            return cfg
    except Exception:
        pass
    path = _default_hermes_home() / "config.yaml"
    try:
        import yaml  # type: ignore

        parsed = yaml.safe_load(path.read_text(encoding="utf-8"))
        return parsed if isinstance(parsed, dict) else {}
    except Exception:
        return {}


def _auxiliary_vision(hermes_config: Mapping[str, Any] | None) -> tuple[str, str]:
    aux = (hermes_config or {}).get("auxiliary")
    vision = aux.get("vision") if isinstance(aux, Mapping) else None
    if not isinstance(vision, Mapping):
        return "", ""
    return str(vision.get("provider") or "").strip(), str(vision.get("model") or "").strip()


def _declares_vision(alias_name: str, entry: Mapping[str, Any]) -> bool:
    if "supports_vision" in entry:
        return bool(entry.get("supports_vision"))
    return canonical_alias(alias_name) in VISION_CAPABLE_ALIASES


def configured_vision_candidates(
    settings: OrchestrateSettings | None = None,
    *,
    hermes_config: Mapping[str, Any] | None = None,
    include_disabled: bool = False,
) -> list[VisionCandidate]:
    """Every vision model declared in config, in preference order.

    ``auxiliary.vision`` first (it is what the host's ``vision_analyze`` already calls), then the
    alias table's ``supports_vision`` entries in their configured order. Disabled aliases are not
    candidates: routing has been switched off for them, so falling back to one would re-enable a
    route the operator deliberately removed. Model ids are copied verbatim from config.
    """
    settings = settings or OrchestrateSettings()
    cfg = hermes_config if hermes_config is not None else load_hermes_config()
    disabled = set() if include_disabled else settings.disabled_alias_set()

    out: list[VisionCandidate] = []
    provider, model = _auxiliary_vision(cfg)
    if model:
        out.append(VisionCandidate("auxiliary.vision", provider, model, "auxiliary.vision"))

    for name, entry in settings.alias_map().items():
        key = canonical_alias(name)
        if not include_disabled and key.strip().lower() in disabled:
            continue
        if not isinstance(entry, Mapping) or not _declares_vision(key, entry):
            continue
        alias_model = str(entry.get("model") or "").strip()
        if not alias_model:
            continue
        out.append(
            VisionCandidate(
                alias=key,
                provider=str(entry.get("provider") or "").strip(),
                model=alias_model,
                source="alias",
            )
        )
    return out


def configured_vision_labels(
    settings: OrchestrateSettings | None = None,
    *,
    hermes_config: Mapping[str, Any] | None = None,
) -> list[str]:
    """Human-readable labels for the configured candidates, deduplicated by (provider, model)."""
    seen: set[tuple[str, str]] = set()
    labels: list[str] = []
    for cand in configured_vision_candidates(settings, hermes_config=hermes_config):
        key = (cand.provider.lower(), cand.model.lower())
        if key in seen:
            continue
        seen.add(key)
        labels.append(cand.label)
    return labels


def _fail_closed(reason: str, candidates: Sequence[VisionCandidate]) -> NoConfiguredVisionModel:
    labels = [c.label for c in candidates]
    listed = ", ".join(labels) if labels else "(none declared)"
    return NoConfiguredVisionModel(
        f"{reason} Configured vision models (the only ones that may be used): {listed}. "
        "Set auxiliary.vision.model/provider, or a supports_vision alias in the orchestrate "
        "config, to a working model. Do not invent a model id and do not probe an endpoint to "
        "discover one."
    )


def resolve_vision_candidate(
    preferred: str | None = None,
    *,
    settings: OrchestrateSettings | None = None,
    hermes_config: Mapping[str, Any] | None = None,
    candidates: Sequence[VisionCandidate] | None = None,
    usable: Callable[[VisionCandidate], bool] | None = None,
) -> VisionCandidate:
    """First usable CONFIGURED vision candidate, preferring ``preferred`` when it is declared.

    ``preferred`` may be an alias name or a model id. If it is not declared it is ignored, never
    used — a caller cannot smuggle an unconfigured model in through this parameter. ``usable`` is
    pure caller-supplied evidence (e.g. ``lambda c: c.model not in rejected``); this function does
    not call a provider. Raising ``NoConfiguredVisionModel`` lists every declared candidate.
    """
    cands = list(candidates) if candidates is not None else configured_vision_candidates(
        settings, hermes_config=hermes_config
    )
    if not cands:
        raise _fail_closed("No vision model is declared in config.", cands)

    wanted = str(preferred or "").strip().lower()
    ordered: list[VisionCandidate] = []
    if wanted:
        ordered.extend(
            c for c in cands
            if wanted in (c.alias.lower(), c.model.lower())
        )
    ordered.extend(c for c in cands if c not in ordered)

    for cand in ordered:
        if usable is None:
            return cand
        try:
            if usable(cand):
                return cand
        except Exception:
            continue
    raise _fail_closed("None of the configured vision models is currently usable.", cands)
