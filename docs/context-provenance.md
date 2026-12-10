# Context window provenance

How a model's context window is resolved, and what the UI is allowed to say about it.

## The rule

**The model's own endpoint is authoritative; a configured number is a labelled fallback; with neither,
the answer is "unknown" — never a fabricated figure.**

`settings.effective_context_length(alias)` returns `(length, source)`, where source is exactly one of:

| Source | When |
|---|---|
| `endpoint` | The alias's endpoint published a window for the model it serves. This wins. |
| `config` | The entry carries a `context_length` and the endpoint published nothing usable. Shown with a provenance marker so it is not mistaken for a live figure. |
| `unknown` | Neither states one. No number is invented, and no global default is substituted for a per-alias answer. |

The lookup is pure: the catalogue is read once per settings load and folded into the settings object, so
no display or dispatch path performs HTTP to answer "how big is this window".

## What the UI shows

The context cell renders the number together with its provenance: a live endpoint figure plainly, and a
configured fallback with a marker so the two are never confused. When neither source has anything, the
cell shows an unknown marker rather than a number.

A per-entry `context_length` in `config.yaml` is a fallback for a provider that publishes no catalogue.
The route advertises the model's window only when `pass_context_length_in_route` is enabled.

## Why the endpoint wins

A stored number goes stale the moment the engine re-provisions or the model is swapped: a config that
says one window while the endpoint reports another is how half-size contexts slip through, and how the
banner starts quoting a figure nobody is running. Reading the endpoint and labelling the fallback keeps
the number honest even when it is stale — and says `unknown` rather than guessing when there is nothing
to read.

## Tests that hold this

- `tests/test_context_provenance.py` — source precedence and the labelled fallback.
- `tests/test_live_context.py` — the endpoint value wins when present.
- `tests/test_live_window_copy.py` — no prose quotes a stored window as if it were live.
- `tests/test_render_context_cell.py` — the cell renders the live number and the fallback marker.
