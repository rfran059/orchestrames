import { jsx, jsxs } from 'react/jsx-runtime'
import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import {
  Button,
  Popover,
  PopoverContent,
  PopoverTrigger,
  PALETTE_AREA,
  ROUTES_AREA,
  Separator,
  SIDEBAR_NAV_AREA,
  STATUSBAR_AREAS,
} from '@hermes/plugin-sdk'


// Must match plugin.yaml `name` and TelemetryConfig.plugin_id.
const PLUGIN_ID = 'orchestrate'
// Route the tab is mounted at. The dashboard backend serves this path (manifest.json `tab.path`).
const TAB_ROUTE = '/orchestrate-dashboard'
// Every plugin event on the gateway stream is namespaced `plugin.<id>.<event>`
// (hermes_cli/plugin_events.py:PLUGIN_EVENT_PREFIX); host.onEvent subscribes by full wire name.
const PLUGIN_EVENT_PREFIX = 'plugin.'
const POLL_MS = 3000

function fmtTokens(n) {
  const num = Number(n || 0)
  if (num >= 1_000_000) return `${(num / 1_000_000).toFixed(2)}M`
  if (num >= 1_000) return `${(num / 1_000).toFixed(1)}k`
  return String(num)
}

function dotColor(health) {
  if (health === 'ok') return '#22c55e'
  if (health === 'warn') return '#f59e0b'
  return 'var(--muted-foreground, #71717a)'
}

function OrchestrateStatusChip({ ctx, data }) {
  const [windowMode, setWindowMode] = useState('session')
  const [pinned, setPinned] = useState(false)
  const [hovered, setHovered] = useState(false)
  const [snapshots, setSnapshots] = useState(data ? { session: data, '24h': data } : { session: null, '24h': null })
  const [error, setError] = useState(null)
  const closeTimerRef = useRef(null)

  const open = pinned || hovered
  const snap = snapshots[windowMode]

  const fetchSnapshot = useCallback(
    async (mode) => {
      try {
        const res = await ctx.rest(`/telemetry?window=${encodeURIComponent(mode)}`)
        if (res && typeof res === 'object') {
          setSnapshots((prev) => ({ ...prev, [mode]: res }))
          setError(null)
        }
      } catch (err) {
        setError(err?.message || 'Backend route unavailable')
      }
    },
    [ctx]
  )

  useEffect(() => {
    // broadcast_plugin_event emits `plugin.<id>.<event>` on the global stream, and host.onEvent
    // subscribes by FULL wire name — 'telemetry.updated' alone never matches.
    const unsub =
      typeof ctx.onEvent === 'function'
        ? ctx.onEvent(`${PLUGIN_EVENT_PREFIX}${PLUGIN_ID}.telemetry.updated`, (payload) => {
            if (!payload || typeof payload !== 'object') return
            setSnapshots((prev) => ({
              session: payload.session || prev.session,
              '24h': payload['24h'] || prev['24h'],
            }))
            setError(null)
          })
        : null

    fetchSnapshot(windowMode)
    const id = setInterval(() => fetchSnapshot(windowMode), POLL_MS)
    return () => {
      clearInterval(id)
      if (typeof unsub === 'function') unsub()
    }
  }, [ctx, fetchSnapshot, windowMode])

  // The hover-close timer also has to be cleared on unmount. The polling interval above is, but
  // this one was not, so a pointer leaving as the chip unmounted fired setState on a dead
  // component.
  useEffect(() => () => {
    if (closeTimerRef.current) {
      clearTimeout(closeTimerRef.current)
      closeTimerRef.current = null
    }
  }, [])

  const handleEnter = () => {
    if (closeTimerRef.current) {
      clearTimeout(closeTimerRef.current)
      closeTimerRef.current = null
    }
    setHovered(true)
    fetchSnapshot(windowMode)
  }

  const handleLeave = () => {
    if (pinned) return
    closeTimerRef.current = setTimeout(() => {
      setHovered(false)
      closeTimerRef.current = null
    }, 150)
  }

  const handleReset = async () => {
    try {
      const res = await ctx.rest('/reset', { method: 'POST' })
      if (res) setSnapshots((prev) => ({ ...prev, session: res }))
    } catch {
      // Ignore reset failures; next poll reconciles state.
    }
  }

  const primaryLabel = snap?.primary_label || 'Sol'
  const pctInt = snap && snap.totals?.total > 0 ? snap.non_primary_pct_int : null
  const freePctInt = snap && snap.totals?.total > 0 ? snap.non_paid_pct_int : null
  const chipLabel = pctInt === null ? `— non-${primaryLabel}` : `${pctInt}% non-${primaryLabel}`
  const health = snap?.health || 'idle'
  const totals = snap?.totals || {}
  const hitPct =
    totals.cache_hit_rate != null ? `${Math.round(totals.cache_hit_rate * 100)}%` : '—'
  const routes = Array.isArray(snap?.routes) ? snap.routes : []
  const lastBust = snap?.last_cache_bust

  const thStyle = {
    textAlign: 'right',
    fontWeight: 500,
    fontSize: '11px',
    color: 'var(--muted-foreground)',
    padding: '4px 6px',
    whiteSpace: 'nowrap',
  }
  const tdStyle = {
    textAlign: 'right',
    fontSize: '11px',
    fontVariantNumeric: 'tabular-nums',
    padding: '4px 6px',
    whiteSpace: 'nowrap',
  }

  return jsxs(Popover, {
    open,
    onOpenChange: (next) => {
      if (!next) {
        setPinned(false)
        setHovered(false)
      }
    },
    children: [
      jsx(PopoverTrigger, {
        asChild: true,
        children: jsxs('button', {
          type: 'button',
          onMouseEnter: handleEnter,
          onMouseLeave: handleLeave,
          onClick: () => setPinned((p) => !p),
          title: snap?.health_reason || 'Orchestrate token spread',
          style: {
            display: 'inline-flex',
            alignItems: 'center',
            gap: '6px',
            height: '22px',
            padding: '0 8px',
            borderRadius: '4px',
            border: 'none',
            background: open ? 'var(--accent, rgba(255,255,255,0.08))' : 'transparent',
            color: 'var(--foreground)',
            fontSize: '11px',
            fontVariantNumeric: 'tabular-nums',
            cursor: 'pointer',
          },
          children: [
            jsx('span', {
              style: {
                width: '6px',
                height: '6px',
                borderRadius: '9999px',
                backgroundColor: dotColor(health),
                flexShrink: 0,
              },
            }),
            jsx('span', { children: chipLabel }),
          ],
        }),
      }),
      jsxs(PopoverContent, {
        side: 'top',
        align: 'end',
        sideOffset: 8,
        onMouseEnter: handleEnter,
        onMouseLeave: handleLeave,
        style: {
          width: '510px',
          maxWidth: '92vw',
          padding: '12px',
          fontSize: '12px',
        },
        children: [
          jsxs('div', {
            style: {
              display: 'flex',
              alignItems: 'center',
              justifyContent: 'space-between',
              gap: '8px',
              marginBottom: '6px',
            },
            children: [
              jsxs('div', {
                children: [
                  jsxs('div', {
                    style: { fontWeight: 600, fontSize: '12px' },
                    children: [
                      windowMode === '24h' ? '24h Token Spread' : 'Session Token Spread',
                      pctInt !== null ? ` · ${pctInt}% non-${primaryLabel}` : '',
                    ],
                  }),
                  freePctInt !== null &&
                    jsx('div', {
                      style: { fontSize: '10px', color: 'var(--muted-foreground)' },
                      children: `Local / Free (non-Sol & non-DeepSeek): ${freePctInt}%`,
                    }),
                ],
              }),
              jsxs('div', {
                style: { display: 'inline-flex', gap: '4px' },
                children: ['session', '24h'].map((mode) =>
                  jsx(
                    Button,
                    {
                      size: 'sm',
                      variant: windowMode === mode ? 'secondary' : 'ghost',
                      onClick: () => {
                        setWindowMode(mode)
                        setPinned(true)
                        fetchSnapshot(mode)
                      },
                      style: { height: '22px', padding: '0 8px', fontSize: '11px' },
                      children: mode === 'session' ? 'Session' : '24h',
                    },
                    mode
                  )
                ),
              }),
            ],
          }),

          jsx(Separator, { style: { marginBottom: '8px' } }),

          error &&
            jsx('div', {
              style: {
                fontSize: '11px',
                color: '#f59e0b',
                marginBottom: '8px',
              },
              children: `Waiting for telemetry backend (${error})`,
            }),

          jsxs('table', {
            style: { width: '100%', borderCollapse: 'collapse' },
            children: [
              jsx('thead', {
                children: jsxs('tr', {
                  style: { borderBottom: '1px solid var(--border)' },
                  children: [
                    jsx('th', { style: { ...thStyle, textAlign: 'left' }, children: 'Route / Model' }),
                    jsx('th', { style: thStyle, children: 'In (new)' }),
                    jsx('th', { style: thStyle, children: 'Cache R' }),
                    jsx('th', { style: thStyle, children: 'Cache W' }),
                    jsx('th', { style: thStyle, children: 'Out' }),
                    jsx('th', { style: thStyle, children: 'Requests' }),
                    jsx('th', { style: thStyle, children: 'Tasks' }),
                  ],
                }),
              }),
              jsx('tbody', {
                children:
                  routes.length === 0
                    ? jsx('tr', {
                        children: jsx('td', {
                          colSpan: 7,
                          style: {
                            padding: '12px 6px',
                            textAlign: 'center',
                            color: 'var(--muted-foreground)',
                            fontSize: '11px',
                          },
                          children: 'No model requests recorded in this window yet.',
                        }),
                      })
                    : [
                        ...routes.map((r) =>
                          jsxs(
                            'tr',
                            {
                              style: { borderBottom: '1px solid var(--border)' },
                              children: [
                                jsxs('td', {
                                  style: {
                                    ...tdStyle,
                                    textAlign: 'left',
                                    maxWidth: '205px',
                                    overflow: 'hidden',
                                    textOverflow: 'ellipsis',
                                  },
                                  title: `${r.label} — ${r.model}`,
                                  children: [
                                    jsx('div', { style: { fontWeight: 500 }, children: r.label }),
                                    jsx('div', {
                                      style: {
                                        fontSize: '10px',
                                        color: 'var(--muted-foreground)',
                                        overflow: 'hidden',
                                        textOverflow: 'ellipsis',
                                      },
                                      children: r.model,
                                    }),
                                  ],
                                }),
                                jsx('td', { style: tdStyle, children: fmtTokens(r.in_new) }),
                                jsx('td', { style: tdStyle, children: fmtTokens(r.cache_read) }),
                                jsx('td', { style: tdStyle, children: fmtTokens(r.cache_write) }),
                                jsx('td', { style: tdStyle, children: fmtTokens(r.out) }),
                                jsx('td', { style: tdStyle, children: r.calls ? fmtTokens(r.calls) : '—' }),
                                jsx('td', {
                                  style: tdStyle,
                                  children: r.tasks_total ? `${r.tasks_ok}/${r.tasks_total}` : '—',
                                }),
                              ],
                            },
                            r.route_key
                          )
                        ),
                        jsxs(
                          'tr',
                          {
                            style: { fontWeight: 600 },
                            children: [
                              jsx('td', { style: { ...tdStyle, textAlign: 'left' }, children: 'Total' }),
                              jsx('td', { style: tdStyle, children: fmtTokens(totals.in_new) }),
                              jsx('td', { style: tdStyle, children: fmtTokens(totals.cache_read) }),
                              jsx('td', { style: tdStyle, children: fmtTokens(totals.cache_write) }),
                              jsx('td', { style: tdStyle, children: fmtTokens(totals.out) }),
                              jsx('td', { style: tdStyle, children: fmtTokens(routes.reduce((a, r) => a + (Number(r.calls) || 0), 0)) }),
                              jsx('td', { style: tdStyle, children: '—' }),
                            ],
                          },
                          '__totals__'
                        ),
                      ],
              }),
            ],
          }),

          jsx(Separator, { style: { margin: '8px 0' } }),

          jsxs('div', {
            style: {
              display: 'flex',
              alignItems: 'center',
              justifyContent: 'space-between',
              gap: '8px',
              fontSize: '11px',
              color: 'var(--muted-foreground)',
            },
            children: [
              jsxs('div', {
                style: { display: 'flex', flexWrap: 'wrap', gap: '8px' },
                children: [
                  jsx('span', { children: `Cache hit: ${hitPct}` }),
                  jsx('span', {
                    children: `Compactions: ${snap?.compactions ?? 0} (deferred: ${
                      snap?.compactions_deferred ?? 0
                    })`,
                  }),
                  jsx('span', { children: `Loop blocks: ${snap?.loop_blocks ?? 0}` }),
                  jsx('span', { children: `Escalations: ${snap?.escalations ?? 0}` }),
                  lastBust &&
                    jsx('span', {
                      style: { color: '#f59e0b' },
                      children: `Last bust: ${lastBust.culprit}`,
                    }),
                ],
              }),
              windowMode === 'session' &&
                jsx(Button, {
                  size: 'sm',
                  variant: 'ghost',
                  onClick: handleReset,
                  style: { height: '22px', padding: '0 6px', fontSize: '11px' },
                  children: 'Reset',
                }),
            ],
          }),
        ],
      }),
    ],
  })
}


// ---------------------------------------------------------------------------------------
// Orchestration tab — seven read-only views over the orchestrate ledger.
//
// Kept in this file because a runtime plugin may import ONLY '@hermes/plugin-sdk' and 'react';
// a local './orchestrate_tab.js' fails to load with "unsupported import".
// Data comes from /api/plugins/orchestrate/overview (one payload, all panels).
// ---------------------------------------------------------------------------------------

const TAB_ID = 'orchestrate'
const TAB_POLL_MS = 15000

// Roles the router knows. Kept in sync with _aggregate.ROLE_ALIASES; a name here that the backend does
// not validate would be refused on save, and one missing here would be uneditable.
const ROLES = ['scout', 'worker', 'coder', 'thinker', 'specialist', 'reviewer']

const VIEWS = [
  { id: 'overview', label: 'Overview' },
  { id: 'routes', label: 'Routes' },
  { id: 'timeline', label: 'Timeline' },
  { id: 'budget', label: 'Budget' },
  { id: 'health', label: 'Health' },
  { id: 'config', label: 'Config' },
]

// --------------------------------------------------------------------------------- design tokens
const C = {
  fg: 'var(--foreground, #e5e7eb)',
  muted: 'var(--muted-foreground, #9ca3af)',
  border: 'var(--border, #27272a)',
  card: 'var(--card, transparent)',
  accent: 'var(--accent, rgba(255,255,255,0.06))',
  // The host paints the app background behind the panel. Needed by the sticky header, which has to
  // occlude the content scrolling underneath it.
  bg: 'var(--background, #0a0a0a)',
  ok: '#22c55e',
  warn: '#f59e0b',
  bad: '#ef4444',
  mono: 'ui-monospace, SFMono-Regular, Menlo, Consolas, monospace',
}

// Every view root stacks its cards with the same rhythm.
const VSTACK = { display: 'flex', flexDirection: 'column', gap: '14px' }

const S = {
  page: { padding: '0 24px 24px', maxWidth: '1180px', color: C.fg, fontSize: '13px' },
  // Sticky header + tab bar. The panel scrolls as one document, so pinning the title and tabs to the
  // top keeps navigation reachable however far down the view you are. Negative side margins let it
  // span the page padding so content cannot show past its edges while scrolling.
  sticky: {
    position: 'sticky', top: 0, zIndex: 20,
    background: C.bg,
    // No bottom padding or margin on the tabs: the bar's own border is the last thing in it, and the
    // gap after the bar is provided by the page content wrapper so the bar cannot trim it.
    margin: '0 -24px', padding: '20px 24px 0',
    borderBottom: `1px solid ${C.border}`,
  },
  // Content below the sticky bar. The top gap lives HERE, so the bar stays visually sealed to its
  // border and the space reads as separation rather than as a gap inside the bar.
  body: { paddingTop: '16px', display: 'flex', flexDirection: 'column', gap: '14px' },
  header: { display: 'flex', alignItems: 'center', gap: '10px', marginBottom: '4px' },
  h1: { fontSize: '17px', fontWeight: 600, margin: 0 },
  sub: { color: C.muted, fontSize: '12px', marginTop: '2px' },
  tabs: { display: 'flex', gap: '2px', flexWrap: 'wrap', margin: '14px 0 10px' },
  tab: (active) => ({
    padding: '5px 11px', borderRadius: '5px', border: 'none', cursor: 'pointer',
    fontSize: '12px', fontWeight: active ? 600 : 400,
    background: active ? C.accent : 'transparent',
    color: active ? C.fg : C.muted,
  }),
  card: {
    border: `1px solid ${C.border}`, borderRadius: '8px',
    padding: '16px 18px', background: C.card,
    // Never let a wide child (a long model id, a table) push the card past the panel edge.
    minWidth: 0, overflow: 'hidden',
  },
  cardTitle: { fontSize: '12px', fontWeight: 600, marginBottom: '2px' },
  cardDesc: {
    fontSize: '11px', color: C.muted, marginBottom: '14px', lineHeight: 1.5,
    // Long descriptions must WRAP inside the card. Without a break opportunity a single long
    // sentence ran past the right border and was clipped.
    overflowWrap: 'anywhere', minWidth: 0,
  },
  grid: (min = 150) => ({
    display: 'grid', gap: '12px',
    gridTemplateColumns: `repeat(auto-fit, minmax(${min}px, 1fr))`,
  }),
  stat: {
    border: `1px solid ${C.border}`, borderRadius: '7px', padding: '13px 15px',
    background: C.card, display: 'flex', flexDirection: 'column', gap: '4px',
    // Grid items default to min-width:auto, so one wide child (a long alias-counts line) forced the
    // card wider than its track and the row overflowed its panel. minWidth:0 lets it shrink.
    minWidth: 0,
  },
  statLabel: { fontSize: '10px', color: C.muted, textTransform: 'uppercase',
    letterSpacing: '0.05em' },
  statValue: { fontSize: '19px', fontWeight: 600, fontVariantNumeric: 'tabular-nums',
    lineHeight: 1.2 },
  statNote: { fontSize: '10px', color: C.muted, lineHeight: 1.35, overflowWrap: 'anywhere' },
  table: { width: '100%', borderCollapse: 'collapse', fontSize: '12px' },
  th: {
    textAlign: 'left', fontWeight: 500, fontSize: '10px', color: C.muted,
    textTransform: 'uppercase', letterSpacing: '0.04em',
    padding: '6px 8px', borderBottom: `1px solid ${C.border}`, whiteSpace: 'nowrap',
  },
  td: {
    padding: '6px 8px', borderBottom: `1px solid ${C.border}`,
    fontVariantNumeric: 'tabular-nums', verticalAlign: 'top',
  },
  tdNum: {
    padding: '6px 8px', borderBottom: `1px solid ${C.border}`,
    fontVariantNumeric: 'tabular-nums', textAlign: 'right', whiteSpace: 'nowrap',
  },
  mono: { fontFamily: C.mono, fontSize: '11px' },
  pill: (color) => ({
    display: 'inline-block', padding: '2px 9px', borderRadius: '9999px',
    fontSize: '10px', fontWeight: 500, border: `1px solid ${color}`,
    color, whiteSpace: 'nowrap', lineHeight: 1.5,
  }),
  empty: { padding: '22px 8px', textAlign: 'center', color: C.muted, fontSize: '12px' },
  bar: { height: '6px', borderRadius: '9999px', background: C.border,
    overflow: 'hidden', width: '100%' },
  // ONE hairline. A 1px rule in the theme's border colour, spanning the full width of its parent:
  // it separates paid spend from free/workhorse spend without becoming a colour band or a heavy
  // rule. Border colour, not a tint, so it reads as the same divider the cards use.
  hairline: {
    height: '1px', minHeight: '1px', alignSelf: 'stretch', width: '100%',
    background: C.border, border: 'none', margin: '6px 0 2px',
    flexShrink: 0,
  },
}

function num(n) {
  const v = Number(n || 0)
  if (v >= 1_000_000) return `${(v / 1_000_000).toFixed(2)}M`
  if (v >= 1_000) return `${(v / 1_000).toFixed(1)}k`
  return String(v)
}

function pct(n) {
  if (n === null || n === undefined) return '—'
  return `${Number(n).toFixed(1)}%`
}

function ago(iso) {
  if (!iso) return '—'
  const t = Date.parse(iso)
  if (Number.isNaN(t)) return '—'
  const s = Math.max(0, Math.round((Date.now() - t) / 1000))
  if (s < 60) return `${s}s ago`
  if (s < 3600) return `${Math.round(s / 60)}m ago`
  if (s < 86400) return `${Math.round(s / 3600)}h ago`
  return `${Math.round(s / 86400)}d ago`
}

// Absolute local timestamp. Preferred over `ago()` for event rows: "0s ago" is indistinguishable
// between "just happened" and "clock skew made this future-dated", and a wall-clock reading is
// directly comparable to logs and git output.
function stamp(iso) {
  if (!iso) return '—'
  const t = Date.parse(iso)
  if (Number.isNaN(t)) return String(iso)
  const d = new Date(t)
  const p = (n) => String(n).padStart(2, '0')
  const ymd = `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())}`
  const hms = `${p(d.getHours())}:${p(d.getMinutes())}:${p(d.getSeconds())}`
  // A timestamp ahead of local now is clock skew, not a future event. Say so instead of implying it
  // has just happened.
  return t > Date.now() + 60000 ? `${ymd} ${hms} (ahead of clock)` : `${ymd} ${hms}`
}

const statusColor = (s) => (s === 'ok' ? C.ok : s === 'warn' ? C.warn : s === 'fail' ? C.bad : C.muted)

// ------------------------------------------------------------------------------------- primitives
function Card({ title, desc, right, children }) {
  return jsxs('div', {
    style: S.card,
    children: [
      (title || right) && jsxs('div', {
        style: { display: 'flex', justifyContent: 'space-between', alignItems: 'flex-start', gap: '12px' },
        children: [
          jsxs('div', {
            children: [
              title && jsx('div', { style: S.cardTitle, children: title }),
              desc && jsx('div', { style: S.cardDesc, children: desc }),
            ],
          }),
          right || null,
        ],
      }),
      children,
    ],
  })
}

function Stat({ label, value, note, color }) {
  return jsxs('div', {
    style: S.stat,
    children: [
      jsx('div', { style: S.statLabel, children: label }),
      jsx('div', { style: { ...S.statValue, color: color || C.fg }, children: value }),
      note && jsx('div', { style: S.statNote, children: note }),
    ],
  })
}

function Empty({ children }) {
  return jsx('div', { style: S.empty, children })
}

function Meter({ used, cap }) {
  const p = cap ? Math.min(100, (used / cap) * 100) : 0
  const color = p >= 100 ? C.bad : p >= 80 ? C.warn : C.ok
  return jsx('div', { style: S.bar, children: jsx('div', {
    style: { width: `${p}%`, height: '100%', background: color, borderRadius: '9999px' },
  }) })
}

// ------------------------------------------------------------------------------ alert banner
function AlertBanner({ alerts, onJump }) {
  if (!alerts || !alerts.length) return null
  const tone = (l) => (l === 'error' ? C.bad : l === 'warn' ? C.warn : C.muted)
  const worst = alerts.some((a) => a.level === 'error') ? C.bad
    : alerts.some((a) => a.level === 'warn') ? C.warn : C.muted
  return jsx('div', {
    style: {
      border: `1px solid ${worst}`, borderRadius: '7px',
      padding: '9px 12px', marginBottom: '12px',
      background: 'transparent',
    },
    children: jsxs('div', { style: { display: 'flex', flexDirection: 'column', gap: '9px' },
      children: alerts.map((a, i) =>
        jsxs('div', {
          style: { display: 'flex', gap: '8px', alignItems: 'baseline', fontSize: '11.5px' },
          children: [
            jsx('span', {
              style: { ...S.pill(tone(a.level)), flexShrink: 0, textTransform: 'uppercase' },
              children: a.level,
            }),
            jsx('span', { style: { fontWeight: 500, flexShrink: 0 }, children: a.title }),
            // The DETAIL is the actionable part ("1 routed with no stop event"), so it carries the
            // alert's own colour rather than muted grey. Muted detail read as background text and the
            // specific problem was the part most likely to be skimmed past.
            jsx('span', {
              style: {
                color: tone(a.level),
                flex: 1,
                fontWeight: a.level === 'error' ? 500 : 400,
              },
              children: a.detail,
            }),
            a.view && jsx('button', {
              onClick: () => onJump(a.view),
              style: { ...S.tab(false), padding: '1px 7px', fontSize: '11px', textDecoration: 'underline' },
              children: 'view',
            }),
          ],
        }, `${a.level}:${i}`)
      ) }),
  })
}

// ------------------------------------------------------------------------------------ the judge
// Sol is reported in exactly one place. It is not a alias that takes dispatches, it is not a worker
// role, and repeating it across Routes, Config and the role grid made a single-shot gate call format
// look like a distributed workload. One card, amber, with the verdict split that actually matters.
function JudgeCard({ judge }) {
  if (!judge) return null
  const verdicts = judge.verdicts || {}
  const total = Object.values(verdicts).reduce((a, b) => a + b, 0)
  const split = Object.entries(verdicts).sort((a, b) => b[1] - a[1])
  return jsx(Card, {
    // "Judge" is the ROLE. The alias (`sol`) is a resolved-model detail and appears in `right`,
    // never in the title — `Sol — the release judge` made the role unreadable as a role.
    title: 'Judge',
    desc: `Single-shot review through judge_plan and judge_check. It never receives a dispatch, so its calls are counted apart from the aliases above; each one spends Codex plan allowance.`,
    right: jsxs('span', { style: { display: 'inline-flex', gap: '5px', alignItems: 'center' }, children: [
      jsx('span', { style: S.pill(billingTone('plan')), children: tagLabel('plan') }),
      jsx('span', { style: { ...S.mono, fontSize: '10.5px', color: C.muted }, children: judge.alias }),
    ] }),
    children: jsxs('div', {
      style: { display: 'flex', alignItems: 'baseline', gap: '16px', flexWrap: 'wrap' },
      children: [
        jsxs('div', { children: [
          jsx('div', { style: { ...S.statValue, color: billingTone('plan'), fontSize: '22px' },
            children: num(judge.tasks) }),
          jsx('div', { style: S.statNote, children: judge.tasks === 1 ? 'call this month' : 'calls this month' }),
        ] }),
        total > 0 && jsx('div', {
          style: { display: 'flex', gap: '10px', flexWrap: 'wrap', alignItems: 'baseline' },
          children: split.map(([verdict, n]) => (
            jsxs('span', { style: { display: 'inline-flex', alignItems: 'baseline', gap: '5px' },
              children: [
                jsx('span', { style: S.pill(verdict === 'release' || verdict === 'run' ? C.ok : verdict === 'stop' ? C.bad : C.warn),
                  children: verdict }),
                jsx('span', { style: { ...S.mono, fontSize: '11px', color: C.muted }, children: `${n}/${total}` }),
              ] }, verdict)
          )),
        }),
      ],
    }),
  })
}

// ------------------------------------------------------------------------- role → alias strip
// The one-glance answer to "is cheap work actually going to the cheap alias?" — modelled on
// Session Lens's "best current evidence by task type".
function AuxRoutes({ auxRoutes }) {
  const routes = (auxRoutes || []).filter((a) => a.task !== 'judge_fallback')
  if (!routes.length) return null
  return jsx(Card, {
    title: 'Auxiliary routes',
    desc: 'Single-shot calls the plugin makes outside delegation. "inherits main provider" means no explicit provider/model is configured, so the route follows whatever the orchestrator is using at call time — the state this panel exists to make visible.',
    children: jsx('div', {
      style: { display: 'grid', gap: '8px', gridTemplateColumns: 'repeat(auto-fit, minmax(250px, 1fr))' },
      children: routes.map((a) =>
        jsxs('div', {
          style: { ...S.stat, borderColor: a.inherits ? C.warn : C.border },
          children: [
            jsx('div', { style: S.statLabel, children: a.label }),
            jsx('div', {
              style: { ...S.mono, fontSize: '11px', color: a.inherits ? C.warn : C.fg, marginTop: '2px',
                       wordBreak: 'break-all' },
              children: a.inherits ? 'inherits main provider' : `${a.provider} · ${a.model}`,
            }),
            jsx('div', { style: { ...S.statNote, marginTop: '3px' }, children: a.purpose }),
            (a.calls > 0 || a.last_model) &&
              jsx('div', { style: { ...S.statNote, color: C.muted, marginTop: '2px' },
                           children: [a.calls ? `${a.calls} calls` : '',
                                      a.last_model ? ` · last: ${a.last_model}` : ''].filter(Boolean).join('') }),
          ],
        }, a.task)
      ),
    }),
  })
}


function RoleStrip({ roles, intentState }) {
  if (!roles || !roles.length) return null
  const tone = (m) => (m === true ? C.ok : m === false ? C.warn : C.muted)
  const basis = intentState === 'offline' ? 'Basalt offline'
    : intentState === 'online' ? 'Basalt online' : 'Basalt state unknown'
  const verdict = (m) => (m === true ? 'as configured'
    : m === false ? `not the ${basis.toLowerCase()} alias` : 'no configured intent')
  return jsx(Card, {
    title: 'Which alias is serving each role',
    desc: `Most-used alias per agent role, against the alias the configuration intends with ${basis.toLowerCase()}. A mismatch is not automatically wrong — a task escalating, or Basalt going offline mid-run, both legitimately change it — but it should be deliberate.`,
    children: jsx('div', {
      style: { display: 'grid', gap: '10px', gridTemplateColumns: 'repeat(auto-fit, minmax(190px, 1fr))' },
      children: roles.map((r) =>
        jsxs('div', {
          style: { ...S.stat, borderColor: tone(r.matches_intended) },
          children: [
            jsxs('div', { style: { display: 'flex', alignItems: 'center', gap: '6px' },
              children: [
                jsx('div', { style: S.statLabel, children: r.role }),
              ],
            }),
            jsxs('div', { style: { display: 'flex', alignItems: 'baseline', gap: '6px' }, children: [
              jsx('div', { style: { ...S.statValue, fontSize: '16px' }, children: r.alias }),
              r.intended_alias && r.intended_alias !== r.alias &&
                jsx('span', { style: { fontSize: '11px', color: C.muted }, children: `→ ${r.intended_alias}` }),
            ] }),
            jsxs('div', { style: { ...S.statNote, color: tone(r.matches_intended) }, children: [
              `${r.tasks} ${r.tasks === 1 ? "task" : "tasks"}`,
              r.reroutes ? ` · ${r.reroutes} rerouted` : '',
              r.escalations ? ` · ${r.escalations} escalated` : '',
            ] }),
            jsx('div', { style: { ...S.statNote, marginTop: '1px' }, children: verdict(r.matches_intended) }),
            Object.keys(r.alias_counts || {}).length > 1 &&
              jsx('div', {
                style: { ...S.mono, fontSize: '9.5px', color: C.muted, marginTop: '3px' },
                children: Object.entries(r.alias_counts)
                  .sort((a, b) => b[1] - a[1])
                  .map(([t, n]) => `${t}:${n}`).join('  '),
              }),
          ],
        }, r.role)
      ),
    }),
  })
}

// ----------------------------------------------------------------------------------------- views
function OverviewView({ data, probe, onJump }) {
  const o = data?.overview || {}
  const health = data?.health || {}
  const total = o.dispatches_total || 0
  // `dispatches_by_alias` includes sol's GATE CALLS, which are not dispatches. Dividing them by the
  // dispatch total printed "sol · 133.3%" and drew a bar wider than the chart. Each row now divides
  // by the total it actually belongs to: aliases by routed dispatches, sol by all model work.
  const modelWork = o.model_work_total || 0
  const shareOf = (alias) => {
    if (alias === 'sol') return modelWork ? (Number(o.dispatches_by_alias?.[alias] || 0) / modelWork) * 100 : 0
    return total ? (Number(o.dispatches_by_alias?.[alias] || 0) / total) * 100 : 0
  }
  const byAlias = o.dispatches_by_alias || {}
  // DERIVED, NOT HARDCODED. This was a literal list of eight alias names followed by a
  // `.filter((t) => byAlias[t])`, so the chart omitted every declared route that had not been called
  // yet AND every alias the literal did not happen to name. The operator's rule is the opposite: a
  // route that exists must show, with zeros if it has carried no traffic. Order comes from the config
  // (declared routes first, so the chart matches the ladder), then anything the ledger reports — a
  // retired alias keeps its history visible — with `sol` last because its work is reviews, not
  // dispatches.
  const declaredAliases = (data?.routes || [])
    .filter((r) => !r.single_shot)
    .map((r) => r.name || r.alias)
    .filter(Boolean)
  const aliasOrder = Array.from(new Set([...declaredAliases, ...Object.keys(byAlias), 'sol']))

  return jsxs('div', {
    style: VSTACK,
    children: [
      jsxs('div', {
        style: S.grid(172),
        children: [
          jsx(Stat, {
            label: 'Routed tasks', value: num(total),
            note: `${data?.timeline?.length || 0} ledger events`,
          }),
          jsx(Stat, {
            label: 'Free share', value: pct(o.free_share_pct),
            note: `${num(o.free_dispatches)} free · ${num(o.metered_dispatches)} metered · ${num(o.plan_dispatches)} plan`,
          }),
          jsx(Stat, {
            label: 'Basalt (local)', value: probe == null ? '…' : probe.online ? 'online' : 'offline',
            note: probe?.online ? `${probe.latency_ms}ms` : 'routing to free aliases',
            color: probe == null ? C.muted : probe.online ? C.ok : C.warn,
          }),
          jsx(Stat, {
            label: 'Invariants', value: health.checks?.length ? `${health.passed}/${health.checks.length}` : '—',
            note: health.failed ? `${health.failed} failing` : 'all holding',
            color: statusColor(health.status),
          }),
          jsx(Stat, {
            label: 'Sessions tracked', value: num(o.conversations),
            note: o.unlocked ? 'gates unlocked' : 'gates enforced',
          }),
        ],
      }),

      jsx(Card, {
        title: 'Dispatch split',
        desc: 'How work was distributed across the ladder. Alias bars are a share of routed dispatches; sol is a share of ALL model work, because its gate calls are reviews rather than dispatches. A heavy deepseek bar means work is escalating.',
        children: total === 0
          ? jsx(Empty, { children: 'No routed dispatches recorded yet.' })
          : jsx('div', {
              style: { display: 'flex', flexDirection: 'column', gap: '8px' },
              children: (() => {
                // NO TRAFFIC FILTER. A declared route with zero dispatches must still get a row — the
                // operator's rule is that every existing route shows, with zeros or dashes.
                const rows = aliasOrder
                // Where paid usage BEGINS. deepseek (metered money) and sol (plan allowance) are a
                // different kind of spend from the free/workhorse aliases above them, and the bar
                // colour alone did not say so — a thin line under the last free row draws the
                // boundary once, at full width, instead of tinting every row.
                const firstPaid = rows.findIndex(isPaidAlias)
                const bar = (t) => jsxs('div', {
                  children: [
                    jsxs('div', {
                      style: { display: 'flex', justifyContent: 'space-between', fontSize: '11px' },
                      children: [
                        jsx('span', { style: { ...S.mono, color: C.fg }, children: t }),
                        jsx('span', {
                          style: { color: C.muted, fontVariantNumeric: 'tabular-nums' },
                          children: `${byAlias[t]} · ${pct(shareOf(t))}`,
                        }),
                      ],
                    }),
                    jsx('div', { style: S.bar, children: jsx('div', {
                      style: {
                        width: `${Math.min(100, shareOf(t))}%`, height: '100%',
                        background: isPaidAlias(t) ? C.warn : C.ok,
                        borderRadius: '9999px',
                      },
                    }) }),
                  ],
                }, t)
                return rows.flatMap((t, i) => (i === firstPaid && i > 0
                  ? [
                      jsx('div', { 'data-orch-divider': 'paid', style: S.hairline }, `${t}:divider`),
                      jsx('div', { style: { ...S.statLabel, marginTop: '1px' },
                        children: 'Paid — plan and metered' }, `${t}:paid`),
                      bar(t),
                    ]
                  : [bar(t)]))
              })(),
            }),
      }),

      jsx(Card, {
        title: 'Health summary',
        desc: 'Machine-checkable invariants. A red row is a real defect, not a metric to interpret.',
        right: jsx('span', {
          style: S.pill(statusColor(health.status)),
          children: health.status || 'unknown',
        }),
        children: !health.checks?.length
          ? jsx(Empty, { children: 'No checks reported.' })
          : jsx('div', {
              style: { display: 'flex', flexDirection: 'column', gap: '5px' },
              children: health.checks.map((c) =>
                jsxs('div', {
                  style: c.ok ? undefined : {
                    paddingBottom: '7px', borderBottom: `1px solid ${C.border}`,
                  },
                  children: [
                  jsxs('div', {
                  style: { display: 'flex', gap: '8px', alignItems: 'baseline', fontSize: '11.5px' },
                  children: [
                    // Same severity model as the Health tab: PASS green, FAIL red, ADV amber. The
                    // overview summarised with a bare tick/cross and grey detail, so a failing check
                    // here looked like ordinary text while the same row was red one tab over.
                    jsx('span', {
                      style: {
                        color: c.ok ? C.ok : c.advisory ? C.warn : C.bad,
                        flexShrink: 0, fontFamily: C.mono, fontWeight: 600,
                      },
                      children: c.ok ? '✓' : c.advisory ? '!' : '✕',
                    }),
                    jsx('span', { style: { flex: 1, color: c.ok ? undefined : (c.advisory ? C.warn : C.fg) },
                      children: c.label }),
                    jsx('span', {
                      style: {
                        ...S.mono, textAlign: 'right',
                        color: c.ok ? C.muted : c.advisory ? C.warn : C.bad,
                        fontWeight: c.ok ? 400 : 600,
                      },
                      children: c.detail,
                    }),
                  ],
                  }),
                  // The explanation and remedy render beneath the row, only when it is not green.
                  !c.ok && (c.why || c.fix) && jsxs('div', {
                    style: { marginLeft: '18px', marginTop: '4px', display: 'flex',
                      flexDirection: 'column', gap: '3px' },
                    children: [
                      c.why && jsx('div', { style: { fontSize: '11px', lineHeight: 1.5,
                        color: c.advisory ? C.warn : C.fg }, children: c.why }),
                      c.fix && jsx('div', { style: { fontSize: '11px', lineHeight: 1.5, color: C.muted },
                        children: c.fix }),
                      c.action && c.action.kind === 'goto' && jsx('button', {
                        onClick: () => onJump && onJump(c.action.payload?.view || 'config'),
                        style: { ...S.tab(false), border: `1px solid ${C.border}`,
                          alignSelf: 'flex-start', marginTop: '2px' },
                        children: 'open config',
                      }),
                    ],
                  }),
                ],  // end row wrapper
                }, c.id)
              ),
            }),
      }),
    ],
  })
}

function RoutesView({ data }) {
  // Dispatch routes only. The single-shot judge is not a route — it never receives a child — and
  // giving it a row here made the table look like it had dispatched 20 tasks to Sol.
  const routes = (data?.routes || []).filter((r) => !r.single_shot)
  const rolesByAlias = useMemo(() => {
    const m = {}
    for (const r of (data?.roles || [])) {
      if (!m[r.alias]) m[r.alias] = []
      m[r.alias].push(r.role)
    }
    return m
  }, [data])
  const [sort, setSort] = useState('dispatches')
  const sorted = useMemo(() => {
    // Current routes first, then history — otherwise a retired model with a big old count outranks
    // the model the alias actually serves, which reads as the live route.
    const copy = [...routes]
    copy.sort((a, b) => Number(b[sort] || 0) - Number(a[sort] || 0))
    return copy
  }, [routes, sort])

  const totalDispatches = routes.reduce((n, r) => n + (r.dispatches || 0), 0)

  return jsx(Card, {
    title: 'Routes',
    desc: `${routes.length} ${routes.length === 1 ? "route" : "routes"}, ${totalDispatches} ${totalDispatches === 1 ? "dispatch" : "dispatches"}. Sorted by ${sort}. "Reroutes" counts Basalt-offline fallbacks; "overflows" counts quota exhaustion spilling to the paid alias.`,
    right: jsx('div', {
      style: { display: 'flex', gap: '4px' },
      children: ['dispatches', 'reroutes', 'overflows', 'escalations'].map((k) =>
        jsx('button', {
          onClick: () => setSort(k),
          style: S.tab(sort === k),
          children: k,
        }, k)
      ),
    }),
    children: routes.length === 0
      ? jsx(Empty, { children: 'No routes recorded. Dispatch a subagent, or check that the plugin is loaded.' })
      : jsxs('table', {
          style: S.table,
          children: [
            jsx('thead', { children: jsxs('tr', {
              children: [
                jsx('th', { style: S.th, children: 'Alias' }),
                jsx('th', { style: S.th, children: 'Model' }),
                jsx('th', { style: S.th, children: 'Roles' }),
                jsx('th', { style: { ...S.th, textAlign: 'right' }, children: 'Dispatches' }),
                jsx('th', { style: { ...S.th, textAlign: 'right' }, children: 'Reroutes' }),
                jsx('th', { style: { ...S.th, textAlign: 'right' }, children: 'Overflows' }),
                jsx('th', { style: { ...S.th, textAlign: 'right' }, children: 'Escalations' }),
                jsx('th', { style: { ...S.th, textAlign: 'right' }, children: 'Last used' }),
              ],
            }) }),
            jsx('tbody', {
              children: sorted.map((r) =>
                jsxs('tr', {
                  children: [
                    jsx('td', { style: S.td, children: jsxs('span', { style: { display: 'inline-flex', gap: '5px' },
                      children: [
                        jsx('span', { style: S.pill(C.muted), children: r.alias }, 'a'),
                      ],
                    }) }),
                    jsx('td', { style: { ...S.td, maxWidth: '300px' }, children: [
                                          jsx('div', { style: S.mono, children: r.model }, 'm'),
                                          r.top_label && jsx('div', {
                                            style: { fontSize: '10px', color: C.muted }, children: r.top_label,
                                          }, 'l'),
                                          // A red "stop" badge with no reason forces a re-run just to learn why.
                                          !!r.last_stop_reason && jsx('div', {
                                            style: { fontSize: '10px', color: C.warn, marginTop: '2px' },
                                            children: r.last_stop_reason,
                                          }, 's'),
                                        ] }),
                                        jsx('td', { style: S.td, children: ((rolesByAlias[r.alias] || []).join(', ') || '—') }),
                    jsx('td', { style: { ...S.tdNum,
                      color: r.has_traffic === false ? C.muted : undefined },
                      children: r.dispatches }),
                    jsx('td', { style: { ...S.tdNum, color: r.reroutes ? C.warn : C.muted }, children: r.reroutes || '—' }),
                    jsx('td', { style: { ...S.tdNum, color: r.overflows ? C.bad : C.muted }, children: r.overflows || '—' }),
                    jsx('td', { style: { ...S.tdNum, color: r.escalations ? C.warn : C.muted }, children: r.escalations || '—' }),
                    jsx('td', { style: { ...S.tdNum, color: C.muted },
                      children: r.last_used ? stamp(r.last_used) : '—' }),
                  ],
                }, `${r.alias}:${r.model}`)
              ),
            }),
          ],
        }),
  })
}

// ------------------------------------------------------------------------------ human labels
// The ONE way a raw setting key or event field becomes text a reader can understand.
//
// Config keys and telemetry fields arrive as identifiers: `request_cap`, `local_fail_threshold`,
// `sol_budget.per_day`. Printed verbatim they force the reader to parse programmer spelling, and the
// same key rendered slightly differently in two panels reads as two different settings. So there is
// exactly one function, used at every display site — never an ad-hoc `.replace()` at a call site,
// because a second implementation is how "request_cap" and "request cap" end up side by side.
//
// Rules: dots become a hierarchy separator, underscores become spaces, words are capitalised, and
// known initialisms keep their spelling (`ttl` -> TTL, not "Ttl"). Unknown keys still render
// readably, so a field added later needs no edit here.
const LABEL_ACRONYMS = {
  ttl: 'TTL', api: 'API', uri: 'URI', url: 'URL', id: 'ID', ctx: 'CTX',
  sol: 'Sol', sha: 'SHA', n: 'N',
  // Event kinds that are a VERB describing what happened, not a noun. `humanLabel` only
  // capitalises, so a gate release rendered as the bare chip "Gate" and a dispatch as "Route" —
  // the reader could not tell an event from the thing it was about. These read as events.
  gate: 'Gated', route: 'Routed', commit: 'Committed',
}

function saveDelta(before, after) {
  // Render the change the server reported, and NOTHING when it reported nothing.
  //
  // `JSON.stringify(undefined)` returns undefined but `JSON.stringify(null)` returns the STRING
  // "null", so printing `${JSON.stringify(result.before)} → ${JSON.stringify(result.after)}`
  // emitted a literal "null -> null" for every operation whose response omits those fields.
  // `amount` and `alias_vision` both omit them, so the status line read
  // "Saved qwen4 vision: null -> null" — it looked like a broken value when the save had in fact
  // succeeded. Absent is not null, and neither is worth showing.
  const shown = (v) => (v === undefined || v === null)
  if (shown(before) && shown(after)) return ''
  if (shown(after)) return `: ${formatDelta(before)}`
  if (shown(before)) return ` → ${formatDelta(after)}`
  return `: ${formatDelta(before)} → ${formatDelta(after)}`
}

function formatDelta(v) {
  if (v === undefined || v === null) return ''
  if (typeof v === 'string') return v
  if (typeof v === 'boolean' || typeof v === 'number') return String(v)
  try {
    return JSON.stringify(v)
  } catch {
    return String(v)
  }
}

function humanLabel(key) {
  if (key == null) return ''
  const text = String(key).trim()
  if (!text) return ''
  const words = text.split(/[._\-\s]+/).filter(Boolean)
  return words
    .map((w, i) => {
      const lower = w.toLowerCase()
      if (LABEL_ACRONYMS[lower]) return LABEL_ACRONYMS[lower]
      if (i === 0) return lower.charAt(0).toUpperCase() + lower.slice(1)
      return lower
    })
    .join(' ')
}

// Tags and status pills read LOWERCASE; prose and headings keep sentence case.
//
// `Metered`, `Enabled`, `Plan` are status words, not sentences: capitalising them made a pill look
// like the start of a line and added a second reading weight to a row whose real content is the
// model beside it. One helper, so a billing class can never be `Metered` in one cell and `metered`
// in another. The underlying identifier stays raw wherever it is logic (save keys, comparisons).
function tagLabel(key) {
  return humanLabel(key).toLowerCase()
}

// A role label must NEVER carry the alias it resolved to.
//
// `Judge (Sol)` reads as a different role from `Judge`, and that parenthetical survived two
// rounds of "remove the (sol)". The alias is a resolved-model DETAIL and belongs beside the
// label, not inside it — so a label is split here into its bare role name and that detail, and
// every display site renders the role through roleName(). Written as one pair of helpers rather
// than a `.replace()` at a call site for the same reason humanLabel is one helper: a second
// implementation is how `Judge` and `Judge (sol)` end up on the same screen.
function roleName(label) {
  return String(label || '').replace(/\s*\([^()]*\)\s*$/, '').trim()
}

function roleAlias(label) {
  const m = String(label || '').match(/\(([^()]*)\)\s*$/)
  return m ? m[1].trim() : ''
}

// First-display loading phase.
//
// Before telemetry lands the panel renders as a blurred, dimmed skeleton instead of popping in
// empty. `filter` and `opacity` are paint-only, so the skeleton occupies exactly the space the
// loaded panel will — no layout shift when the transition resolves. The state is derived from the
// data itself, so a cached snapshot present on the FIRST render never flashes blur.
const LOADING_BLUR = 'blur(3px)'
const LOADING_OPACITY = 0.45

function loadingPhaseStyle(hasData) {
  return {
    filter: hasData ? 'none' : LOADING_BLUR,
    opacity: hasData ? 1 : LOADING_OPACITY,
    transition: 'filter .25s ease, opacity .25s ease',
  }
}

// Which aliases spend real money or plan allowance.
//
// The dispatch split and the route table both need this boundary, and both used to spell it out
// inline (`t === 'deepseek' || t === 'sol'`) — two copies that drift the moment a third paid
// alias is added. One predicate, one answer.
const PAID_ALIASES = new Set(['deepseek', 'sol'])

function isPaidAlias(name) {
  return PAID_ALIASES.has(String(name || '').toLowerCase())
}

function PanelSurface({ data, children }) {
  // One wrapper for the panel body, so every view blurs on first display by construction rather
  // than by remembering to add the style to each new view.
  return jsx('div', {
    'data-orch-loading': data ? undefined : 'true',
    // S.body supplies the layout (paddingTop gap below the sticky bar, stacking); the loading
    // phase only adds paint-level state on top of it.
    style: { ...S.body, ...loadingPhaseStyle(!!data) },
    children,
  })
}

function TimelineView({ data }) {
  const [filter, setFilter] = useState('all')
  const events = data?.timeline || []
  const g = data?.gates || {}
  const releases = g.releases || []
  const commits = g.commits || []

  const combined = useMemo(() => {
    const out = []
    for (const e of events) out.push({ ...e, kind: e.kind || 'event' })
    for (const r of releases) out.push({
      ts: r.ts, kind: 'gate', reason: r.verdict, alias: r.judge || '—',
      gate: r.gate, verdict: r.verdict, fingerprint: r.fingerprint, _src: 'gate',
    })
    for (const c of commits) out.push({
      ts: c.ts, kind: 'commit', reason: 'committed', alias: c.judge || '—',
      sha: c.sha, _src: 'commit',
    })
    out.sort((a, b) => {
      const ta = Date.parse(a.ts); const tb = Date.parse(b.ts)
      const na = Number.isNaN(ta) ? 0 : ta
      const nb = Number.isNaN(tb) ? 0 : tb
      return na - nb
    })
    return out
  }, [events, releases, commits])

  const kinds = useMemo(() => {
    const set = new Set(combined.map((e) => e.kind).filter(Boolean))
    return ['all', ...Array.from(set).sort()]
  }, [combined])

  const shown = filter === 'all' ? combined : combined.filter((e) => e.kind === filter)

  const kindColor = (k) =>
    k === 'block' ? C.bad
      : k === 'route' ? C.ok
      : k === 'gate' ? C.warn
      : k === 'commit' ? C.ok
      : k === 'release_committed' ? C.ok
      : C.muted

  return jsx(Card, {
    title: 'Timeline & Gates',
    desc: 'Every ledger event and gate decision in one chronological list — verdict, commit, unlock in order. This is the view that explains why something was blocked, rerouted or escalated.',
    right: jsx('div', { style: { display: 'flex', gap: '3px', flexWrap: 'wrap', justifyContent: 'flex-end' },
      children: kinds.map((k) => jsx('button', {
        onClick: () => setFilter(k), style: S.tab(filter === k), children: humanLabel(k),
      }, k)) }),
    children: shown.length === 0
      ? jsx(Empty, { children: 'No events in this filter.' })
      : jsxs('table', {
          style: S.table,
          children: [
            jsx('thead', { children: jsxs('tr', {
              children: [
                jsx('th', { style: S.th, children: 'When' }),
                jsx('th', { style: S.th, children: 'Event' }),
                jsx('th', { style: S.th, children: 'Reason / detail' }),
                jsx('th', { style: S.th, children: 'Alias' }),
              ],
            }) }),
            jsx('tbody', {
              children: shown.slice(0, 300).map((e, i) =>
                jsxs('tr', {
                  children: [
                    jsx('td', { style: { ...S.td, ...S.mono, color: C.muted, whiteSpace: 'nowrap' }, children: stamp(e.ts) }),
                    jsx('td', { style: S.td, children: jsx('span', { style: S.pill(kindColor(e.kind)), children: humanLabel(e.kind) }) }),
                    jsxs('td', { style: { ...S.td, maxWidth: '460px' }, children: [
                      jsx('div', { children: e.reason || e.detail || e.verdict || e.gate || (e.sha ? `sha ${e.sha}` : '') || '—' }),
                      e.command && jsx('div', { style: { ...S.mono, color: C.muted, marginTop: '2px' }, children: e.command }),
                      e.fingerprint && jsx('div', { style: { ...S.mono, color: C.muted, marginTop: '2px', fontSize: '10px' }, children: e.fingerprint }),
                    ] }),
                    jsx('td', { style: { ...S.td, ...S.mono, color: C.muted }, children: e.alias || '—' }),
                  ],
                }, `${e.ts}:${e.kind}:${i}`)
              ),
            }),
          ],
        }),
  })
}

// ------------------------------------------------------------------------------ billing tone
// The ONE definition of what each billing class looks like. Every pill, badge and row colour for
// free/metered/plan resolves through here, so the same class can never be two colours.
//
//   free    green  — consumes no allowance at all
//   plan    amber  — burns a subscription entitlement; there is no invoice to point at
//   metered red    — real money leaves the account against a monthly API allowance
function billingTone(billing) {
  if (billing === 'metered') return C.bad
  if (billing === 'plan') return C.warn
  return C.ok
}

function billingLabel(alias) {
  return alias?.billing || (alias?.paid ? 'metered' : 'free')
}

// The category a route belongs to decides WHICH failure threshold it is measured against, so the
// three classes must be visually distinct: local work never spends money, supplemental is a paid
// fallback, main is the model the router reaches for first.
const CATEGORY_CYCLE = ['local', 'supplemental', 'main']

function categoryTone(category) {
  const cat = String(category || '').toLowerCase()
  if (cat === 'local') return C.ok
  if (cat === 'supplemental') return C.warn
  return C.muted
}

// ----------------------------------------------------------------------- paid allowances (real)
// Two very different mechanisms behind one panel, and the panel says which is which so the numbers
// can be trusted: Command Code is COMPUTED from the token ledger (no usage endpoint exists), Codex
// is READ from the provider. A figure with no source is a figure nobody can check.
function PaidAllowancesCard({ cc, codex, caps }) {
  const usd = (v) => (v == null ? '—' : `$${Number(v).toFixed(2)}`)
  const pct = (v) => (v == null ? '—' : `${Math.round(Number(v))}%`)
  const codexCap = (caps || []).find((c) => c.billing === 'plan') || {}
  const ccCap = (caps || []).find((c) => c.billing === 'metered') || {}
  const monthlyCap = ccCap.monthly_cap

  const bar = (usedPct, color) => jsx('div', {
    style: { height: '4px', borderRadius: '2px', background: C.border, overflow: 'hidden',
      width: '100%', marginTop: '4px' },
    children: jsx('div', {
      style: { height: '100%', width: `${Math.max(0, Math.min(100, usedPct))}%`, background: color },
    }),
  })

  const rows = []

  // ---- Codex Plus (plan) -------------------------------------------------
  const cw = codex?.windows || []
  if (codex?.available) {
    rows.push(jsxs('div', { style: { display: 'flex', flexDirection: 'column', gap: '8px' }, children: [
      jsxs('div', { style: { display: 'flex', alignItems: 'baseline', gap: '10px', flexWrap: 'wrap' }, children: [
        jsx('span', { style: { ...S.mono, fontWeight: 600, fontSize: '12px' }, children: codexCap.alias || 'sol' }),
        jsx('span', { style: S.pill(billingTone('plan')), children: tagLabel('plan') }),
        jsx('span', { style: { fontSize: '11px', color: C.muted, flex: 1 },
          children: `${codex.plan ? `${codex.plan} plan · ` : ''}Codex entitlement, no monetary value. Read live from the provider.` }),
      ] }),
      jsx('div', { style: { display: 'flex', gap: '24px', flexWrap: 'wrap' }, children: cw.map((w) => {
        const used = w.used_percent
        const color = used == null ? C.muted : used >= 90 ? C.bad : used >= 70 ? C.warn : C.ok
        return jsxs('div', { style: { minWidth: '150px', flex: '1 1 150px' }, children: [
          jsxs('div', { style: { display: 'flex', justifyContent: 'space-between', alignItems: 'baseline' }, children: [
            jsx('span', { style: { fontSize: '11px', color: C.muted }, children: w.label }),
            jsx('span', { style: { ...S.mono, fontSize: '11px', color }, children: `${pct(w.remaining_percent)} left` }),
          ] }),
          bar(used == null ? 0 : used, color),
          w.reset_at && jsx('div', { style: { ...S.statNote, marginTop: '2px' },
            children: `resets ${stamp(w.reset_at)}` }),
        ] }, w.label)
      }) }),
    ] }, 'codex'))
  } else {
    rows.push(jsxs('div', { style: { display: 'flex', alignItems: 'baseline', gap: '10px' }, children: [
      jsx('span', { style: { ...S.mono, fontWeight: 600, fontSize: '12px' }, children: codexCap.alias || 'sol' }),
      jsx('span', { style: S.pill(billingTone('plan')), children: tagLabel('plan') }),
      jsx('span', { style: { fontSize: '11px', color: C.muted },
        children: `Codex allowance unavailable — ${codex?.reason || 'no data'}` }),
    ] }, 'codex'))
  }

  // ---- Command Code (metered) -------------------------------------------
  if (cc?.available) {
    // Track the list-rate figure: it is what the provider meters against the allowance.
    const listPct = monthlyCap && cc.usd_month_list != null
      ? (cc.usd_month_list / monthlyCap) * 100 : null
    const usedPct = listPct
    const color = usedPct == null ? C.muted : usedPct >= 90 ? C.bad : usedPct >= 70 ? C.warn : C.ok
    rows.push(jsxs('div', { style: { display: 'flex', flexDirection: 'column', gap: '8px' }, children: [
      jsxs('div', { style: { display: 'flex', alignItems: 'baseline', gap: '10px', flexWrap: 'wrap' }, children: [
        jsx('span', { style: { ...S.mono, fontWeight: 600, fontSize: '12px' }, children: ccCap.alias || 'deepseek' }),
        jsx('span', { style: S.pill(billingTone('metered')), children: tagLabel('metered') }),
        jsx('span', { style: { fontSize: '11px', color: C.muted, flex: 1 },
          children: `Hermes' own orchestrator traffic, priced from our token ledger at member rates, peak-aware. A floor, not a reconciliation: work done outside a Hermes session is invisible here, so the provider's Usage page will read higher.` }),
      ] }),
      jsxs('div', { style: { display: 'flex', justifyContent: 'space-between', alignItems: 'baseline' }, children: [
        jsxs('span', { style: { fontSize: '11px', color: C.muted }, children: [
          'month to date',
          monthlyCap ? ` · ${pct(listPct)} of $${monthlyCap}` : '',
        ] }),
        // The LIST-rate figure is the headline because it is the one that reconciles with the
        // provider's own Usage page. The member number sits beside it rather than replacing it —
        // showing only the discounted figure made the panel read ~2.5x low against the provider.
        jsxs('span', { style: { ...S.mono, fontSize: '12px', color }, children: [
          usd(cc.usd_month_list),
          jsx('span', { style: { color: C.muted }, children: `  (${usd(cc.usd_month)} member)` }),
        ] }),
      ] }),
      bar(usedPct == null ? 0 : usedPct, color),
      jsxs('div', { style: { display: 'flex', gap: '20px', flexWrap: 'wrap', fontSize: '11px', color: C.muted }, children: [
        jsx('span', { children: `7 days ${usd(cc.usd_week)}` }),
        jsx('span', { children: `5 hours ${usd(cc.usd_window_5h)}` }),
        jsx('span', { children: `24h ${usd(cc.usd_last_24h)}` }),
        jsx('span', { style: { color: C.muted }, children: '— member rate for the windows' }),
        jsx('span', {
          children: `${num(cc.calls_month)} billed calls${cc.peak_calls_month ? ` · ${num(cc.peak_calls_month)} at peak` : ' · none at peak'}`
            + (cc.calls_unpriced ? ` · ${num(cc.calls_unpriced)} more on free/local models (not billed)` : ''),
        }),
      ] }),
    ] }, 'cc'))
  } else {
    rows.push(jsxs('div', { style: { display: 'flex', alignItems: 'baseline', gap: '10px' }, children: [
      jsx('span', { style: { ...S.mono, fontWeight: 600, fontSize: '12px' }, children: ccCap.alias || 'deepseek' }),
      jsx('span', { style: S.pill(billingTone('metered')), children: tagLabel('metered') }),
      jsx('span', { style: { fontSize: '11px', color: C.muted },
        children: `Cost unavailable — ${cc?.reason || 'no token telemetry yet'}` }),
    ] }, 'cc'))
  }

  return jsx(Card, {
    title: 'Paid allowances',
    desc: 'Neither is free, and they are not the same kind of limit. The plan has no monetary value; the metered alias is real money against a monthly API allowance. Both also have weekly and 5-hour windows that bite before the month does.',
    children: jsx('div', { style: { display: 'flex', flexDirection: 'column', gap: '16px' }, children: rows }),
  })
}

function BudgetView({ data }) {
  const b = data?.budget || {}
  const aliases = b.aliases || []
  return jsxs('div', {
    style: { display: 'flex', flexDirection: 'column', gap: '14px' },
    children: [
      jsxs('div', {
        style: S.grid(220),
        children: [
          jsx(Stat, { label: 'Judge today', value: num(b.sol_today), note: b.sol_budget_per_day ? `cap ${b.sol_budget_per_day}` : 'no plugin cap' }),
          jsx(Stat, { label: 'Judge this week', value: num(b.sol_week), note: b.sol_budget_per_week ? `cap ${b.sol_budget_per_week}` : 'no plugin cap' }),
          jsx(Stat, { label: 'Judge lifetime', value: num(b.sol_total), note: 'single-shot calls' }),
          jsx(Stat, {
            label: 'Overflow events', value: num(b.overflow_events),
            note: b.overflow_alias ? `→ ${b.overflow_alias}` : 'refuse',
            color: b.overflow_events ? C.warn : C.ok,
          }),
        ],
      }),

      jsx(Card, {
        title: 'Free-alias allowances',
        desc: `Billing cycle ${b.cycle_start || '—'} to ${b.resets || '—'} (all these providers reset on the ${b.reset_day || 4}th, not the 1st). One number per alias: every dispatch it has made in the cycle, including those made before the cap was configured.`,
        children: aliases.length === 0
          ? jsx(Empty, { children: 'No free-alias caps configured — free aliases are UNMETERED.' })
          : jsx('div', {
              style: { display: 'flex', flexDirection: 'column', gap: '20px' },
              children: aliases.map((t) =>
                jsxs('div', {
                  style: { display: 'flex', flexDirection: 'column', gap: '8px' },
                  children: [
                    jsxs('div', {
                      style: {
                        display: 'flex', justifyContent: 'space-between',
                        alignItems: 'baseline', gap: '16px', flexWrap: 'wrap',
                      },
                      children: [
                        jsxs('div', {
                          style: { display: 'flex', alignItems: 'center', gap: '8px' },
                          children: [
                            jsx('span', { style: { ...S.mono, fontSize: '12px', fontWeight: 600 }, children: t.alias }),
                            t.exhausted && jsx('span', { style: S.pill(C.bad), children: 'EXHAUSTED' }),
                          ],
                        }),
                        jsxs('div', {
                          style: {
                            display: 'flex', alignItems: 'baseline', gap: '10px',
                            fontSize: '12px', fontVariantNumeric: 'tabular-nums',
                          },
                          children: [
                            jsx('span', { style: { fontWeight: 600, fontSize: '13px' },
                              // A denominator of 0 is not a ratio. `solar` has no plugin-side cap
                              // (the provider quota is the only ceiling), and rendering "273/0"
                              // reads as a broken value rather than "273 used, nothing to hit".
                              children: t.cap > 0 ? `${t.used}/${t.cap}` : `${t.used} used` }),
                            jsx('span', { style: { color: C.muted },
                              children: t.cap > 0 ? `${pct(t.pct)} of cap` : 'no cap' }),
                          ],
                        }),
                      ],
                    }),
                    jsx(Meter, { used: t.used, cap: t.cap }),
                  ],
                }, t.alias)
              ),
            }),
      }),

      // Paid allowances, with the numbers that actually exist.
      //
      // Command Code: computed from the token ledger at the published rate card, peak-aware, at the
      // GOAT member rate. It has no usage endpoint, so this is arithmetic, not a query.
      // Codex Plus: read live from Hermes's own usage API, which is the same source /usage prints.
      jsx(PaidAllowancesCard, { cc: b.command_code, codex: b.codex, caps: b.paid_allowances }),

      jsx(DispatchesCard, { d: data?.dispatches }),
    ],
  })
}

// ------------------------------------------------------------------- completed / failed dispatches
function DispatchesCard({ d }) {
  if (!d || !d.stopped) {
    return jsx(Card, {
      title: 'Dispatch outcomes',
      children: jsx(Empty, { children: 'No subagent completions recorded yet.' }),
    })
  }
  const fmtMs = (ms) => {
    if (!ms) return '—'
    const s = Math.round(ms / 1000)
    if (s < 60) return `${s}s`
    const m = Math.floor(s / 60)
    return `${m}m ${s % 60}s`
  }
  const known = (d.completed || 0) + (d.failed || 0) + (d.interrupted || 0)
  return jsxs('div', {
    style: { display: 'flex', flexDirection: 'column', gap: '14px' },
    children: [
      jsxs('div', {
        style: S.grid(230),
        children: [
          jsx(Stat, { label: 'Routed', value: num(d.routed), note: 'dispatches recorded' }),
          jsx(Stat, { label: 'Completed', value: num(d.completed), note: `of ${num(d.stopped)} stopped`, color: C.ok }),
          jsx(Stat, { label: 'Failed', value: num(d.failed), note: d.failed ? 'needs attention' : 'none',
            color: d.failed ? C.bad : C.ok }),
          jsx(Stat, { label: 'Interrupted', value: num(d.interrupted), note: 'stopped early',
            color: d.interrupted ? C.warn : C.ok }),
          jsx(Stat, {
            label: 'No status',
            value: num(d.unknown_status),
            note: d.unknown_status ? 'outcome not recorded' : 'all recorded',
            color: d.unknown_status ? C.warn : C.ok,
          }),
          jsx(Stat, {
            label: 'No completion',
            value: num(d.silent),
            note: d.silent ? 'routed, never reported' : 'all accounted for',
            color: d.silent ? C.warn : C.ok,
          }),
          jsx(Stat, { label: 'Success', value: d.success_pct == null ? '—' : pct(d.success_pct),
            note: known ? `over ${num(known)} known` : 'no known outcomes' }),
          jsx(Stat, { label: 'Avg duration', value: fmtMs(d.avg_duration_ms),
            note: d.slowest_ms ? `slowest ${fmtMs(d.slowest_ms)}` : 'no timings' }),
        ],
      }),

      jsx(Card, {
        title: 'Recent completions',
        desc: 'Newest first. "unknown" means the hook did not receive a status for that child — the outcome is genuinely not known, not assumed successful.',
        children: (d.recent || []).length === 0
          ? jsx(Empty, { children: 'No completions recorded.' })
          : jsxs('table', { style: S.table, children: [
              jsx('thead', { children: jsxs('tr', { children: [
                jsx('th', { style: S.th, children: 'When' }),
                jsx('th', { style: S.th, children: 'Role' }),
                jsx('th', { style: { ...S.th, textAlign: 'right' }, children: 'Duration' }),
              ] }) }),
              jsx('tbody', { children: (d.recent || []).map((e, i) =>
                jsxs('tr', { children: [
                  jsx('td', { style: { ...S.td, ...S.mono, color: C.muted }, children: stamp(e.ts) }),
                  jsx('td', { style: S.td, children: e.role || '—' }),
                  jsx('td', { style: S.td, children: jsx('span', {
                    style: S.pill(
                      /^(ok|success|completed?|done)$/.test(e.status) ? C.ok
                        : /^(interrupted|cancel)/.test(e.status) ? C.warn
                        : /^unknown$/.test(e.status) ? C.muted : C.bad
                    ),
                    children: e.status,
                  }) }),
                  jsx('td', { style: { ...S.tdNum, color: C.muted },
                    children: fmtMs(e.duration_ms) }),
                ] }, i)
              ) }),
            ] }),
      }),
    ],
  })
}

function GatesView({ data }) {
  const g = data?.gates || {}
  const releases = g.releases || []
  const commits = g.commits || []
  const blocks = g.block_reasons || []

  return jsxs('div', {
    style: VSTACK,
    children: [
      jsx(Card, {
        title: 'Release verdicts',
        desc: 'judge_check outcomes. A release binds the diff fingerprint; any further file change voids it.',
        children: releases.length === 0
          ? jsx(Empty, { children: 'No gate calls recorded.' })
          : jsxs('table', { style: S.table, children: [
              jsx('thead', { children: jsxs('tr', { children: [
                jsx('th', { style: S.th, children: 'When' }),
                jsx('th', { style: S.th, children: 'Gate' }),
                jsx('th', { style: S.th, children: 'Verdict' }),
                jsx('th', { style: S.th, children: 'Judged by' }),
                jsx('th', { style: S.th, children: 'Fingerprint' }),
              ] }) }),
              jsx('tbody', { children: releases.map((r, i) =>
                jsxs('tr', { children: [
                  jsx('td', { style: { ...S.td, ...S.mono, color: C.muted }, children: stamp(r.ts) }),
                  jsx('td', { style: S.td, children: r.gate }),
                  jsx('td', { style: S.td, children: jsx('span', {
                    style: S.pill(r.verdict === 'release' ? C.ok : r.verdict === 'stop' ? C.bad : C.warn),
                    children: r.verdict,
                  }) }),
                  jsx('td', { style: { ...S.td, ...S.mono, color: C.muted },
                    children: `${r.judge || '—'}${r.fallback ? ' (fallback)' : ''}` }),
                  jsx('td', { style: { ...S.td, ...S.mono, color: C.muted }, children: r.fingerprint || '—' }),
                ] }, i)
              ) }),
            ] }),
      }),

      jsx(Card, {
        title: 'Committed releases',
        desc: 'Commits recorded after a release verdict. The push gate authorizes exactly one of these SHAs.',
        children: commits.length === 0
          ? jsx(Empty, { children: 'No released commits recorded.' })
          : jsx('div', { style: { display: 'flex', flexWrap: 'wrap', gap: '6px' },
              children: commits.map((c, i) => jsxs('span', {
                style: { ...S.pill(C.muted), ...S.mono, padding: '3px 9px' },
                children: [c.sha || '?', ' · ', stamp(c.ts)],
              }, i)) }),
      }),

      jsx(Card, {
        title: 'Blocked actions',
        desc: 'What the gates refused, by reason. A high count on one reason usually means the workflow needs a fix, not more retries.',
        children: blocks.length === 0
          ? jsx(Empty, { children: 'Nothing blocked. Either the gates are quiet or the plugin is not loaded.' })
          : jsxs('table', { style: S.table, children: [
              jsx('thead', { children: jsxs('tr', { children: [
                jsx('th', { style: S.th, children: 'Reason' }),
                jsx('th', { style: { ...S.th, textAlign: 'right' }, children: 'Count' }),
              ] }) }),
              jsx('tbody', { children: blocks.map((b) =>
                jsxs('tr', { children: [
                  jsx('td', { style: { ...S.td, ...S.mono }, children: b.reason }),
                  jsx('td', { style: S.tdNum, children: b.count }),
                ] }, b.reason)
              ) }),
            ] }),
      }),
    ],
  })
}

function HealthView({ data, onRemedy, onJump }) {
  const h = data?.health || {}
  const checks = h.checks || []
  const failing = checks.filter((c) => !c.ok && !c.advisory)
  const advisory = checks.filter((c) => !c.ok && c.advisory)
  const [open, setOpen] = useState({})
  const [busy, setBusy] = useState(null)
  const [done, setDone] = useState(null)

  // A failed check's detail is the actionable part, so it gets its own colour rather than sharing
  // muted grey with passing rows. Advisory failures are a different colour again: they report a
  // fact without failing health, and colouring them like defects would cry wolf.
  const detailColor = (c) => (c.ok ? C.muted : c.advisory ? C.warn : C.bad)
  const mark = (c) => (c.ok ? 'PASS' : c.advisory ? 'ADV' : 'FAIL')

  const runRemedy = async (c) => {
    const act = c.action
    if (!act || !onRemedy) return
    setBusy(c.id)
    setDone(null)
    try {
      const res = await onRemedy(act.kind, act.payload || {})
      setDone({ id: c.id, ...(res || {}) })
    } catch (err) {
      setDone({ id: c.id, ok: false, error: err?.message || 'request failed' })
    } finally {
      setBusy(null)
    }
  }

  return jsx(Card, {
    title: 'Invariants',
    desc: 'Each row is a claim that MUST hold. A non-green row explains what breaks and how to resolve it. Red is a defect; amber is informational and does not fail health.',
    right: jsx('span', { style: S.pill(statusColor(h.status)), children: `${h.passed}/${checks.length} · ${h.status || '?'}` }),
    children: !checks.length
      ? jsx(Empty, { children: 'No checks ran — the aggregate failed. See the error banner above.' })
      : jsxs('div', { children: [
          failing.length > 0 && jsxs('div', {
            style: {
              display: 'flex', gap: '8px', alignItems: 'baseline',
              padding: '8px 10px', marginBottom: '10px', borderRadius: '6px',
              border: `1px solid ${C.bad}`, background: 'transparent',
              fontSize: '11.5px', color: C.bad, flexWrap: 'wrap',
            },
            children: [
              jsx('span', { style: { fontWeight: 600 }, children: `${failing.length} failing` }),
              jsx('span', { style: { color: C.muted }, children: failing.map((c) => c.label).join(' · ') }),
            ],
          }),

          jsx('div', { style: { display: 'flex', flexDirection: 'column', gap: '2px' },
            children: checks.map((c) => {
              const isOpen = !!open[c.id]
              const expandable = !c.ok && (c.why || c.fix)
              return jsxs('div', {
                style: { borderBottom: `1px solid ${C.border}` },
                children: [
                  jsxs('div', {
                    onClick: expandable ? () => setOpen((o) => ({ ...o, [c.id]: !o[c.id] })) : undefined,
                    style: {
                      display: 'flex', gap: '10px', alignItems: 'baseline',
                      padding: '9px 4px',
                      cursor: expandable ? 'pointer' : 'default',
                    },
                    children: [
                      jsx('span', {
                        style: { color: c.ok ? C.ok : c.advisory ? C.warn : C.bad,
                          fontFamily: C.mono, flexShrink: 0, fontWeight: 600 },
                        children: mark(c),
                      }),
                      jsx('span', { style: { flex: 1, color: c.ok ? C.fg : undefined }, children: c.label }),
                      jsx('span', {
                        style: { ...S.mono, color: detailColor(c), fontWeight: c.ok ? 400 : 600 },
                        children: c.detail,
                      }),
                      expandable && jsx('span', {
                        style: { color: C.muted, fontSize: '10px', flexShrink: 0 },
                        children: isOpen ? '▾' : '▸',
                      }),
                    ],
                  }),

                  isOpen && jsxs('div', {
                    style: {
                      margin: '0 4px 10px', padding: '10px 12px',
                      border: `1px solid ${c.advisory ? C.warn : C.bad}`,
                      borderRadius: '6px', display: 'flex', flexDirection: 'column', gap: '8px',
                      background: 'transparent',
                    },
                    children: [
                      c.why && jsxs('div', { children: [
                        jsx('div', { style: { ...S.statLabel, marginBottom: '3px' }, children: 'What this means' }),
                        jsx('div', { style: { fontSize: '11.5px', lineHeight: 1.55 }, children: c.why }),
                      ] }),
                      c.fix && jsxs('div', { children: [
                        jsx('div', { style: { ...S.statLabel, marginBottom: '3px' }, children: 'How to resolve' }),
                        jsx('div', { style: { fontSize: '11.5px', lineHeight: 1.55, color: C.muted }, children: c.fix }),
                      ] }),
                      jsxs('div', { style: { display: 'flex', gap: '8px', flexWrap: 'wrap', alignItems: 'center' }, children: [
                        c.action && c.action.kind !== 'goto' && jsx('button', {
                          disabled: busy === c.id,
                          onClick: (e) => { e.stopPropagation(); runRemedy(c) },
                          style: { ...S.tab(false), border: `1px solid ${C.ok}`, color: C.ok,
                            opacity: busy === c.id ? 0.5 : 1 },
                          children: busy === c.id ? 'working…' : 'resolve',
                        }),
                        c.action && c.action.kind === 'goto' && jsx('button', {
                          onClick: (e) => { e.stopPropagation(); onJump && onJump(c.action.payload?.view || 'config') },
                          style: { ...S.tab(false), border: `1px solid ${C.border}` },
                          children: 'open config',
                        }),
                      ] }),
                      done && done.id === c.id && jsxs('div', {
                        style: { fontSize: '11px', color: done.ok ? C.ok : C.bad,
                          borderTop: `1px solid ${C.border}`, paddingTop: '8px', lineHeight: 1.5 },
                        children: done.ok
                          ? `${done.did || 'done'}${done.count != null ? ` (${done.count})` : ''} — this check should now pass.`
                          : `Failed: ${done.error}`,
                      }),
                    ],
                  }),
                ],
              }, c.id)
            }) }),
        ] }),
  })
}


function ConfigView({ data, onSave }) {
  const c = data?.config || {}
  const aliases = c.aliases || []
  const tel = c.telemetry || {}
  const offline = c.offline_role_aliases || {}
  const cap = data?.capacity
  const onlineRole = c.role_default_aliases || {}
  const aliasNames = aliases.map((t) => t.name)
  const servedModels = c.served_models || data?.capacity?.served_models || []
  const write = data?.write_intent || {}
  const [saving, setSaving] = useState(null)
  const [result, setResult] = useState(null)
  const [draft, setDraft] = useState({})
  // The judge is one alias, chosen from the SAME table every other dropdown reads. Its draft key
  // and busy token are both `judge_alias`, so the control's compare matches what save() publishes.
  const judgeCurrent = String(c.judge_alias || '')
  const judgeSelected = draft.judge_alias ?? judgeCurrent
  const judgeDirty = judgeSelected !== judgeCurrent

  const save = async (key, value, label, draftKey) => {
    if (!onSave) return
    setSaving(draftKey || key)
    setResult(null)
    try {
      const res = await onSave(key, value, servedModels)
      setResult({ key, label, ...(res || {}) })
      if (res && res.ok) setDraft((d) => {
        const n = { ...d }; delete n[draftKey || key]; return n
      })
      // Returned so a multi-field control (add alias) can clear only after the write landed.
      return res
    } catch (err) {
      setResult({ key, label, ok: false, error: err?.message || 'request failed' })
      return null
    } finally {
      setSaving(null)
    }
  }

  const fieldStyle = {
    background: 'transparent', color: C.fg, border: `1px solid ${C.border}`,
    borderRadius: '5px', padding: '3px 7px', fontSize: '11px', width: '84px',
    fontFamily: C.mono,
  }
  const selectStyle = {
    ...fieldStyle,
    width: 'auto', minWidth: '110px',
    background: C.bg,
    color: C.fg,
    colorScheme: 'dark',
  }
  const optionStyle = { background: C.bg, color: C.fg }

  // ---- routing data -------------------------------------------------------------------------
  // One ordered chain per route entry, from the backend:
  // {role|task: [primary, secondary, tertiary, escalation]} with null in unused slots. A config
  // that predates the chain still renders truthfully: its primary and Basalt-offline maps become
  // the first two hops instead of the page showing empty selects.
  const roleChain = (c.role_chain && typeof c.role_chain === 'object') ? c.role_chain : {}
  const auxChain = (c.aux_chain && typeof c.aux_chain === 'object') ? c.aux_chain : {}
  // The ALLOWED ordered billing set, reported by the backend. Absent means display-only rather
  // than a guessed cycle: inventing an order here could offer a class the writer refuses.
  const billingClasses = Array.isArray(c.billing_classes) && c.billing_classes.length
    ? c.billing_classes : null
  // FOUR dropdowns per entry, always in this order: the three chain hops, then the alias this entry
  // escalates to. Escalation belongs to the entry it escalates FROM, so it is rendered INSIDE the
  // entry — never as a second section and never as a global ladder control.
  const ROUTE_SLOTS = ['primary', 'secondary', 'tertiary', 'escalation']
  const padChain = (given, fallback) => {
    const src = (Array.isArray(given) && given.length) ? given : (fallback || [])
    return ROUTE_SLOTS.map((_, i) => (src[i] == null ? '' : String(src[i])))
  }
  const chainFor = (role) => padChain(roleChain[role], [onlineRole[role] || '', offline[role] || ''])
  const auxChainFor = (task) => padChain(auxChain[task], [])
  // Roles present in any map, plus the canonical set so nothing is hidden.
  const chainRoles = [...new Set([...ROLES, ...Object.keys(onlineRole), ...Object.keys(offline),
                                  ...Object.keys(roleChain)])]
  // NO judge rows in the grid: the judge is ONE setting (`judge_alias`), chosen above the grid. A
  // chain for it would be overridden by that alias, and the fallback judge is a distinct fixed
  // auxiliary task, not the next hop of the same chain.
  const auxEntries = (data?.aux_routes || [])
    .filter((a) => a.task !== 'judge_sol' && a.task !== 'judge_fallback')

  // The ordered set the category control offers. The backend may publish its own order; absent
  // that, the fixed contract order applies (local → supplemental → main).
  const categoryCycle = (Array.isArray(c.category_classes) && c.category_classes.length)
    ? c.category_classes : CATEGORY_CYCLE
  // ONE failure threshold per category, read from `failure_thresholds`. The legacy `escalation`
  // map held the same two decisions under an older name, so it is NOT rendered as a second control.
  const thresholds = (c.failure_thresholds && typeof c.failure_thresholds === 'object')
    ? c.failure_thresholds : {}

  // ONE entry in the routing grid: a name and exactly FOUR dropdowns. A change saves the whole
  // four-slot chain in one intent, so moving the primary can never drop a fallback the user set.
  const routeEntry = (kind, key, label, note, chain, intent, intentKey) => jsxs('div', {
    'data-orch-route-entry': `${kind}:${key}`,
    'data-orch-route-kind': kind,
    ...(kind === 'aux' ? { 'data-orch-aux': key } : {}),
    style: { border: `1px solid ${C.border}`, borderRadius: '7px', padding: '7px 9px',
      background: C.card, minWidth: 0, display: 'flex', flexDirection: 'column', gap: '5px' },
    children: [
      jsxs('div', { style: { display: 'flex', alignItems: 'baseline', gap: '6px', minWidth: 0 }, children: [
        jsx('span', { style: { ...S.mono, fontSize: '11px', fontWeight: 600, whiteSpace: 'nowrap',
          textTransform: kind === 'role' ? 'capitalize' : 'none' }, children: label }),
        jsx('span', { style: { fontSize: '9.5px', color: C.muted, overflow: 'hidden',
          textOverflow: 'ellipsis', whiteSpace: 'nowrap' }, children: note }),
      ] }),
      jsx('div', {
        style: { display: 'grid', gridTemplateColumns: 'repeat(4, minmax(0, 1fr))', gap: '5px' },
        children: ROUTE_SLOTS.map((slot, i) => jsxs('div', {
          style: { display: 'flex', flexDirection: 'column', gap: '2px', minWidth: 0 },
          children: [
            jsx('span', { style: { fontSize: '9px', color: C.muted, textTransform: 'uppercase',
              letterSpacing: '0.04em', whiteSpace: 'nowrap' }, children: slot }),
            jsx('select', {
              'data-orch-route-slot': slot,
              value: chain[i] || '',
              disabled: saving === `${kind}:${key}`,
              onChange: (e) => {
                const next = chain.map((vv, j) => (j === i ? e.target.value : vv))
                save(intent, { [intentKey]: next.map((vv) => (vv || null)) },
                     `${label} ${slot}`, `${kind}:${key}`)
              },
              style: { ...selectStyle, minWidth: 0, width: '100%', padding: '2px 4px',
                fontSize: '10.5px' },
              children: [
                jsx('option', { value: '', style: optionStyle,
                  children: i === 0 ? '— none —'
                    : (i === 3 ? '— no escalation —' : '— no fallback —') }, '__none'),
                ...aliasNames.map((tn) =>
                  jsx('option', { value: tn, style: optionStyle, children: tn }, tn)),
              ],
            }),
          ],
        }, slot)),
      }),
    ],
  }, `${kind}:${key}`)

  // ---- plain setting rows -------------------------------------------------------------------
  // Every remaining setting is rendered as one labelled row with its own save button: there is no
  // "advanced" drawer on this page, so nothing is hidden behind a control the operator must find.
  const labelStyle = { ...S.mono, width: '150px', flexShrink: 0 }
  const saveTab = (key, onClick, dirty) => jsx('button', {
    disabled: saving === key || !dirty,
    onClick,
    style: { ...S.tab(false), border: `1px solid ${C.border}`, opacity: dirty ? 1 : 0.45 },
    children: saving === key ? '…' : 'save',
  })

  const numberRow = (key, label, current, min, max, step) => jsxs('div', {
    style: { display: 'flex', alignItems: 'center', gap: '8px' },
    children: [
      jsx('span', { style: labelStyle, children: label }),
      jsx('input', {
        type: 'number', min, max, step,
        value: draft[key] ?? (current ?? ''),
        onChange: (e) => setDraft((d) => ({ ...d, [key]: e.target.value })),
        style: fieldStyle,
      }),
      saveTab(key, () => save(key, Number(draft[key]), label), draft[key] != null),
    ],
  }, key)

  const textRow = (key, label, current) => jsxs('div', {
    style: { display: 'flex', alignItems: 'center', gap: '8px' },
    children: [
      jsx('span', { style: labelStyle, children: label }),
      jsx('input', {
        type: 'text',
        value: draft[key] ?? (current ?? ''),
        onChange: (e) => setDraft((d) => ({ ...d, [key]: e.target.value })),
        style: { ...fieldStyle, flex: 1 },
      }),
      saveTab(key, () => save(key, String(draft[key] ?? ''), label), draft[key] != null),
    ],
  }, key)

  const boolRow = (key, label, current) => jsxs('div', {
    style: { display: 'flex', alignItems: 'center', gap: '8px' },
    children: [
      jsx('span', { style: labelStyle, children: label }),
      jsx('input', {
        type: 'checkbox',
        checked: draft[key] ?? !!current,
        onChange: (e) => setDraft((d) => ({ ...d, [key]: e.target.checked })),
      }),
      saveTab(key, () => save(key, Boolean(draft[key] ?? current), label), draft[key] != null),
    ],
  }, key)

  const listRow = (key, label, current) => jsxs('div', {
    style: { display: 'flex', alignItems: 'flex-start', gap: '8px' },
    children: [
      jsx('span', { style: labelStyle, children: label }),
      jsx('textarea', {
        rows: 3,
        value: draft[key] ?? (Array.isArray(current) ? current.join('\n') : ''),
        onChange: (e) => setDraft((d) => ({ ...d, [key]: e.target.value })),
        style: { ...fieldStyle, flex: 1, fontFamily: 'monospace', resize: 'vertical' },
      }),
      saveTab(key, () => save(key, String(draft[key] || '').split(/[\s,]+/).map((x) => x.trim()).filter(Boolean), label),
              draft[key] != null),
    ],
  }, key)

  const patternRow = (key, label, current) => jsxs('div', {
    style: { display: 'flex', alignItems: 'center', gap: '8px' },
    children: [
      jsx('span', { style: labelStyle, children: label }),
      jsx('input', {
        type: 'text',
        value: draft[key] ?? (Array.isArray(current) ? current.join(', ') : ''),
        onChange: (e) => setDraft((d) => ({ ...d, [key]: e.target.value })),
        style: { ...fieldStyle, flex: 1 },
      }),
      saveTab(key, () => save(key, String(draft[key] || '').split(',').map((x) => x.trim()).filter(Boolean), label),
              draft[key] != null),
    ],
  }, key)

  const selectRow = (key, label, current, options, emptyLabel) => jsxs('div', {
    style: { display: 'flex', alignItems: 'center', gap: '8px' },
    children: [
      jsx('span', { style: labelStyle, children: label }),
      jsx('select', {
        value: draft[key] ?? (current || ''),
        onChange: (e) => setDraft((d) => ({ ...d, [key]: e.target.value })),
        style: selectStyle,
        children: [
          emptyLabel != null && jsx('option', { value: '', style: optionStyle, children: emptyLabel }, '__none'),
          ...options.map(([v, text]) => jsx('option', { value: v, style: optionStyle, children: text }, v)),
        ],
      }),
      saveTab(key, () => save(key, draft[key], label), draft[key] != null),
    ],
  }, key)

  const aliasOptions = aliasNames.map((tn) => [tn, tn])

  // The per-row controls the operator moved into their own columns. A fixed width with exactly
  // one bare control inside means no row can shift against another: nothing in these cells is
  // variable-length text, so every row's judge/vision/parallel cell lines up with the next.
  const ctrlCol = { width: '84px', minWidth: '84px', maxWidth: '84px' }
  const ctrlTh = { ...S.th, ...ctrlCol, textAlign: 'center', padding: '6px 4px' }
  const ctrlTd = { ...S.td, ...ctrlCol, textAlign: 'center', verticalAlign: 'middle', padding: '6px 4px' }
  const checkStyle = { margin: 0, width: '13px', height: '13px', accentColor: C.ok, cursor: 'pointer' }
  // The leftmost reorder cell is fixed too, so inserting it cannot resize any other column.
  const arrowCol = { width: '30px', minWidth: '30px', maxWidth: '30px' }
  const arrowTh = { ...S.th, ...arrowCol, padding: '6px 2px' }
  const arrowTd = { ...S.td, ...arrowCol, textAlign: 'center', verticalAlign: 'middle', padding: '6px 2px' }

  return jsxs('div', {
    style: VSTACK,
    children: [
      // NO "effective configuration" summary. The model that orchestrates is the model of the
      // session that is running — chosen at run time — so this page must not claim to know it.
      jsx(Card, {
        title: 'Model aliases',
        desc: 'One line per alias: name, provider, model, thinking effort, billing, status, judge-only, vision, parallel channels and the row actions. The category is assigned per alias in the actions cell — there is no column for it. Every value shown is the value the router reads.',
        children: aliases.length === 0
          ? jsx(Empty, { children: 'No aliases array in config — the plugin defaults apply.' })
          : jsxs('div', { style: { display: 'flex', flexDirection: 'column', gap: '12px' }, children: [
              // ONE row per alias, read LEFT TO RIGHT, and nothing in it wraps to a second line.
              jsx('div', { style: { overflowX: 'auto' }, children: jsxs('table', {
                'data-orch-alias-table': 'one',
                style: S.table,
                children: [
                  jsx('thead', { children: jsxs('tr', { children: [
                    // Empty header for the reorder column: the arrow explains itself in place.
                    jsx('th', { style: arrowTh, children: '' }),
                    jsx('th', { style: S.th, children: 'Alias' }),
                    jsx('th', { style: S.th, children: 'Provider' }),
                    jsx('th', { style: S.th, children: 'Model' }),
                    jsx('th', { style: S.th, children: 'Thinking' }),
                    jsx('th', { style: S.th, children: 'Billing' }),
                    // NOT headed "Enabled": every status word on this page is a lowercase tag, and a
                    // capitalised header would collide with that rule. The pill itself says enabled.
                    jsx('th', { style: S.th, children: 'Status' }),
                    // The per-row controls are HEADED here, next to status and actions; each cell
                    // below holds exactly one bare control and no word, so nothing shifts a row.
                    jsx('th', { style: ctrlTh, children: 'Judge only' }),
                    jsx('th', { style: ctrlTh, children: 'Vision' }),
                    jsx('th', { style: ctrlTh, children: 'Parallel' }),
                    jsx('th', { style: { ...S.th, textAlign: 'right' }, children: 'Actions' }),
                  ] }) }),
                  jsx('tbody', { children: aliases.map((t, idx) => {
                    const provDraft = draft[`provider:${t.name}`]
                    const modelDraft = draft[`model:${t.name}`]
                    const pending = (provDraft != null && provDraft !== t.provider) || (modelDraft != null && modelDraft !== t.model)
                    const disabled = !!t.disabled || (c.disabled_aliases || data?.disabled_aliases || []).includes(t.name)
                    // Billing: the ORDERED set the backend reports, never a guessed list. `-1` (a
                    // class the backend did not report) advances to the FIRST one.
                    const billCur = billingLabel(t)
                    const billAt = billingClasses ? billingClasses.indexOf(billCur) : -1
                    const billNext = billingClasses
                      ? billingClasses[(billAt + 1 + billingClasses.length) % billingClasses.length]
                      : null
                    // Thinking: the provider decides the allowed set, and an EMPTY set means it
                    // ignores thinking — those render as text, never as a button that cannot act.
                    const thinkOpts = Array.isArray(t.thinking_options)
                      ? t.thinking_options.filter((v) => v != null && v !== '') : []
                    const thinkCur = t.thinking || thinkOpts[0] || ''
                    const thinkAt = thinkOpts.indexOf(thinkCur)
                    const thinkNext = thinkOpts.length > 1
                      ? thinkOpts[(thinkAt + 1 + thinkOpts.length) % thinkOpts.length] : null
                    // Category: assignable PER ALIAS from the actions cell, saving `alias_category`.
                    // Offering only the reported classes means a click can never invent a rung.
                    const catCur = String(t.category || '')
                    const catOpts = catCur && !categoryCycle.includes(catCur)
                      ? [...categoryCycle, catCur] : categoryCycle
                    // Single shot: the ENTRY's own declared capability, assignable in the actions
                    // cell (never a column). ON means judge-only: the alias is never spawned as a
                    // subagent and escalation skips it. A missing field is OFF, never a made-up value.
                    const singleShot = !!t.single_shot
                    const visionOk = !!(t.trust_supports_vision ?? t.supports_vision)
                    return jsxs('tr', {
                      'data-orch-alias': t.name,
                      style: disabled ? { opacity: 0.5 } : undefined,
                      children: [
                        // MOVE: one compact up-arrow, leftmost so it reads as a handle. The first
                        // row cannot move above the top, so its arrow renders disabled AND dimmed.
                        jsx('td', { 'data-orch-alias-move': t.name, style: arrowTd, children: jsx('button', {
                          type: 'button',
                          'aria-label': `move ${t.name} up`,
                          title: idx === 0
                            ? 'Already first — cannot move up'
                            : 'Move this alias up one row',
                          disabled: idx === 0 || saving === `alias_move:${t.name}`,
                          onClick: () => save('alias_move',
                            { alias: t.name, direction: 'up' },
                            `${t.name} move up`, `alias_move:${t.name}`),
                          style: { background: 'transparent', border: `1px solid ${C.border}`,
                            borderRadius: '4px', padding: '0 3px', margin: 0, flexShrink: 0,
                            fontSize: '11px', lineHeight: '16px', fontFamily: C.mono,
                            color: idx === 0 ? C.muted : C.fg,
                            opacity: idx === 0 ? 0.35 : 0.9,
                            cursor: idx === 0 ? 'not-allowed' : 'pointer' },
                          children: '↑',
                        }) }),
                        // NAME. Rename on Enter, or with the button that appears once the field
                        // differs from the saved name.
                        jsx('td', { style: { ...S.td, whiteSpace: 'nowrap' }, children: jsxs('div', {
                          style: { display: 'flex', alignItems: 'center', gap: '5px' },
                          children: [
                            jsx('input', {
                              value: draft[`name:${t.name}`] ?? t.name,
                              onChange: (e) => setDraft((d) => ({ ...d, [`name:${t.name}`]: e.target.value })),
                              onKeyDown: (e) => {
                                if (e.key !== 'Enter') return
                                const to = String(draft[`name:${t.name}`] ?? '').trim()
                                if (to && to !== t.name) {
                                  save('alias_rename', { [t.name]: to }, `rename ${t.name} → ${to}`, `name:${t.name}`)
                                }
                              },
                              style: { ...fieldStyle, width: '96px' },
                              title: 'Rename this alias — the cap table, both role maps, the overflow target and the escalation path all follow',
                            }),
                            (draft[`name:${t.name}`] != null && (draft[`name:${t.name}`] || '').trim() !== t.name) &&
                              jsx('button', {
                                disabled: saving === `name:${t.name}`,
                                onClick: () => {
                                  const to = (draft[`name:${t.name}`] || '').trim()
                                  if (to) save('alias_rename', { [t.name]: to },
                                               `rename ${t.name} → ${to}`, `name:${t.name}`)
                                },
                                style: { ...S.tab(false), border: `1px solid ${C.ok}`, color: C.ok },
                                children: saving === `name:${t.name}` ? '…' : 'rename',
                              }),
                          ],
                        }) }),
                        // PROVIDER: its own cell on the same line. It used to be stacked above the
                        // model with the context reading beneath it, which made one alias two lines.
                        jsx('td', { style: { ...S.td, whiteSpace: 'nowrap' }, children: jsx('input', {
                          value: provDraft ?? t.provider ?? '',
                          onChange: (e) => setDraft((d) => ({ ...d, [`provider:${t.name}`]: e.target.value })),
                          style: { ...fieldStyle, ...S.mono, width: '104px' },
                          title: 'Provider for this alias',
                        }) }),
                        // MODEL: the served list suggests ids; the set button appears only once the
                        // pair differs from what is saved.
                        jsx('td', { style: { ...S.td, whiteSpace: 'nowrap', minWidth: '230px' }, children: jsxs('div', {
                          style: { display: 'flex', alignItems: 'center', gap: '5px' },
                          children: [
                            jsx('input', {
                              list: `models-${t.name}`,
                              value: modelDraft ?? t.model ?? '',
                              onChange: (e) => setDraft((d) => ({ ...d, [`model:${t.name}`]: e.target.value })),
                              style: { ...fieldStyle, ...S.mono, flex: '1 1 150px', minWidth: '150px' },
                              title: t.context_length
                                ? `Switch the model this alias uses · ctx ${num(t.context_length)}${t.context_source === 'endpoint' ? ' (endpoint)' : ''}`
                                : 'Switch the model this alias uses',
                            }),
                            jsx('datalist', { id: `models-${t.name}`,
                              children: (servedModels || []).map((mm) =>
                                jsx('option', { value: mm, style: optionStyle }, mm)) }),
                            pending && jsx('button', {
                              disabled: saving === `model:${t.name}`,
                              onClick: () => {
                                const provider = draft[`provider:${t.name}`] ?? t.provider
                                const model = draft[`model:${t.name}`] ?? t.model
                                save('alias_model', { alias: t.name, provider, model }, `${t.name} alias`, `model:${t.name}`)
                              },
                              style: { ...S.tab(false), border: `1px solid ${C.ok}`, color: C.ok },
                              children: saving === `model:${t.name}` ? '…' : 'set model',
                            }),
                          ],
                        }) }),
                        // THINKING: cycles the provider's ordered set; empty means it has none.
                        jsx('td', { style: { ...S.td, whiteSpace: 'nowrap' }, children: thinkOpts.length > 1
                          ? jsx('button', {
                              disabled: saving === `thinking:${t.name}`,
                              onClick: () => save('alias_thinking',
                                                 { alias: t.name, thinking: thinkNext },
                                                 `${t.name} thinking`, `thinking:${t.name}`),
                              style: { ...S.pill(C.ok), cursor: 'pointer', background: 'transparent' },
                              title: 'Click to cycle the thinking effort',
                              children: saving === `thinking:${t.name}` ? '…' : tagLabel(thinkCur),
                            })
                          : jsx('span', { style: { ...S.pill(C.muted), opacity: 0.7 },
                              title: thinkOpts.length === 1
                                ? 'The only thinking effort this provider accepts'
                                : 'This provider does not expose a thinking effort',
                              children: thinkOpts.length === 1 ? tagLabel(thinkCur) : 'n/a' }) }),
                        // BILLING: cycles the ordered set the backend reports, showing the human
                        // label — the raw class token must never reach the rendered text.
                        jsx('td', { style: { ...S.td, whiteSpace: 'nowrap' }, children: billingClasses
                          ? jsx('button', {
                              disabled: saving === `billing:${t.name}`,
                              onClick: () => save('alias_billing',
                                                 { alias: t.name, billing: billNext },
                                                 `${t.name} billing`, `billing:${t.name}`),
                              style: { ...S.pill(billingTone(billCur)), cursor: 'pointer', background: 'transparent' },
                              title: 'Click to cycle the billing class',
                              children: saving === `billing:${t.name}` ? '…' : tagLabel(billCur),
                            })
                          : jsx('span', { style: S.pill(billingTone(billCur)),
                              title: 'Billing class — the backend did not report billing_classes, so this is display-only',
                              children: tagLabel(billCur) }) }),
                        // ENABLED: exactly ONE status control per row.
                        jsx('td', { style: { ...S.td, whiteSpace: 'nowrap' }, children: jsx('button', {
                          onClick: () => save('route_disable', { alias: t.name, disabled: !disabled }, `${t.name} route`, `route_disable:${t.name}`),
                          style: { ...S.pill(disabled ? C.muted : C.ok), cursor: 'pointer', background: 'transparent', flexShrink: 0 },
                          title: 'Click to toggle whether this route is enabled',
                          children: saving === `route_disable:${t.name}` ? '…' : (disabled ? tagLabel('disabled') : tagLabel('enabled')),
                        }) }),
                        // JUDGE ONLY: the words live in the column header, so the cell is a bare
                        // checkbox. Checked means never spawned as a subagent and skipped by
                        // escalation. One fixed-size control, so no row can shift.
                        jsx('td', { 'data-orch-alias-judge': t.name, style: ctrlTd, children: jsx('input', {
                          type: 'checkbox',
                          checked: singleShot,
                          disabled: saving === `single_shot:${t.name}`,
                          onChange: (e) => save('alias_single_shot',
                            { alias: t.name, single_shot: e.target.checked },
                            `${t.name} single shot`, `single_shot:${t.name}`),
                          style: checkStyle,
                          title: 'Single shot — never spawned as a subagent, skipped by escalation',
                        }) }),
                        // VISION: a checkbox beside judge's, headed above. No inline word, so the
                        // former 'no vision' / 'vision' width difference cannot pull a row left.
                        jsx('td', { 'data-orch-alias-vision': t.name, style: ctrlTd, children: jsx('input', {
                          type: 'checkbox',
                          checked: visionOk,
                          disabled: saving === `vision:${t.name}`,
                          onChange: () => save('alias_vision',
                            { alias: t.name, vision: !visionOk },
                            `${t.name} vision`, `vision:${t.name}`),
                          style: checkStyle,
                          title: 'Vision capability for this alias',
                        }) }),
                        // PARALLEL: the number box is the whole cell — the header says what it is.
                        jsx('td', { 'data-orch-alias-parallel': t.name, style: ctrlTd, children: jsx('input', {
                          value: draft[`channels:${t.name}`] ?? (t.channels ?? 1),
                          onChange: (e) => setDraft((d) => ({ ...d, [`channels:${t.name}`]: e.target.value })),
                          onBlur: () => {
                            const raw = draft[`channels:${t.name}`]
                            if (raw == null) return
                            const n = parseInt(raw, 10)
                            if (!Number.isFinite(n) || n === (t.channels ?? 1)) return
                            save('alias_channels', { [t.name]: n }, `${t.name} parallel tasks`,
                                 `channels:${t.name}`)
                          },
                          style: { ...fieldStyle, ...S.mono, width: '52px', minWidth: '52px',
                            padding: '2px 4px', textAlign: 'center' },
                          title: t.channels_source === 'endpoint'
                            ? 'Parallel channels — reported by the endpoint'
                            : 'Parallel channels — set in config',
                        }) }),
                        // ACTIONS: the per-alias category (assignable here, never a column) and
                        // remove. The other controls now have columns of their own.
                        jsx('td', { style: { ...S.td, whiteSpace: 'nowrap', textAlign: 'right' }, children: jsxs('div', {
                          style: { display: 'flex', alignItems: 'center', gap: '6px', justifyContent: 'flex-end' },
                          children: [
                            jsx('select', {
                              'data-orch-alias-category': t.name,
                              value: catCur,
                              disabled: saving === `category:${t.name}`,
                              onChange: (e) => save('alias_category',
                                { alias: t.name, category: e.target.value },
                                `${t.name} category`, `category:${t.name}`),
                              style: { ...selectStyle, minWidth: '84px', width: '84px', padding: '2px 4px',
                                fontSize: '10px', color: catCur ? categoryTone(catCur) : C.muted },
                              title: 'Category for this alias — local, supplemental or main',
                              children: [
                                catCur === '' && jsx('option', { value: '', style: optionStyle, children: '— none —' }, '__none'),
                                ...catOpts.map((cat) => jsx('option', { value: cat, style: optionStyle,
                                  children: tagLabel(cat) }, cat)),
                              ],
                            }),
                            jsx('button', {
                              disabled: saving === `remove:${t.name}`,
                              onClick: () => save('alias_remove',
                                                 { alias: t.name }, `${t.name} alias`, `remove:${t.name}`),
                              style: { background: 'transparent', border: 'none', cursor: 'pointer',
                                padding: '2px 4px', flexShrink: 0, fontSize: '10px',
                                color: C.bad, opacity: 0.8, textDecoration: 'underline' },
                              title: 'Delete this alias — destructive; refused while a role chain, an aux chain or an auxiliary route still names it',
                              children: saving === `remove:${t.name}` ? '…' : 'remove',
                            }),
                          ],
                        }) }),
                      ],
                    }, t.name)
                  }) }),
                ] }) }),
              // ADD: one row beneath the entries, posting the whole definition in one intent. New
              // aliases show up in every dropdown automatically, because those read `aliases`.
              jsxs('div', {
                style: { borderTop: `1px solid ${C.border}`, paddingTop: '10px', display: 'flex',
                  alignItems: 'center', gap: '6px', flexWrap: 'wrap' },
                children: [
                  jsx('span', { style: { ...S.statLabel, flexShrink: 0 }, children: 'add alias' }),
                  jsx('input', {
                    value: draft.add_name ?? '',
                    placeholder: 'alias name',
                    onChange: (e) => setDraft((d) => ({ ...d, add_name: e.target.value })),
                    style: { ...fieldStyle, ...S.mono, width: '130px' },
                  }),
                  jsx('input', {
                    value: draft.add_provider ?? '',
                    placeholder: 'provider',
                    onChange: (e) => setDraft((d) => ({ ...d, add_provider: e.target.value })),
                    style: { ...fieldStyle, ...S.mono, width: '150px' },
                  }),
                  jsx('input', {
                    value: draft.add_model ?? '',
                    placeholder: 'model',
                    onChange: (e) => setDraft((d) => ({ ...d, add_model: e.target.value })),
                    style: { ...fieldStyle, ...S.mono, width: '160px', minWidth: '160px' },
                  }),
                  // The option VALUE is the index, not the class token: the raw identifier must not
                  // reach the markup at all, and the label is the only thing a reader needs.
                  billingClasses && jsx('select', {
                    value: String(draft.add_billing_idx ?? ''),
                    onChange: (e) => setDraft((d) => ({ ...d, add_billing_idx: e.target.value })),
                    style: { ...selectStyle, minWidth: '120px' },
                    children: [
                      jsx('option', { value: '', style: optionStyle, children: 'billing…' }, '__add_billing'),
                      ...billingClasses.map((b, bi) =>
                        jsx('option', { value: String(bi), style: optionStyle, children: tagLabel(b) }, b)),
                    ],
                  }),
                  jsxs('label', { style: { display: 'inline-flex', alignItems: 'center', gap: '4px', fontSize: '11px', color: C.muted }, children: [
                    jsx('input', {
                      type: 'checkbox',
                      checked: !!draft.add_vision,
                      onChange: (e) => setDraft((d) => ({ ...d, add_vision: e.target.checked })),
                    }),
                    'vision',
                  ] }),
                  jsx('button', {
                    disabled: !(draft.add_name || '').trim() || !(draft.add_provider || '').trim()
                      || !(draft.add_model || '').trim() || saving === 'alias_add',
                    onClick: async () => {
                      const payload = {
                        alias: String(draft.add_name || '').trim(),
                        provider: String(draft.add_provider || '').trim(),
                        model: String(draft.add_model || '').trim(),
                      }
                      if (!payload.alias || !payload.provider || !payload.model) return
                      const bi = draft.add_billing_idx
                      const picked = billingClasses && bi != null && bi !== ''
                        ? billingClasses[Number(bi)] : null
                      if (picked) payload.billing = picked
                      if (draft.add_vision) payload.vision = true
                      const res = await save('alias_add', payload, `alias ${payload.alias}`, 'alias_add')
                      if (res && res.ok) setDraft((d) => {
                        const n = { ...d }
                        delete n.add_name; delete n.add_provider; delete n.add_model
                        delete n.add_billing_idx; delete n.add_vision
                        return n
                      })
                    },
                    style: { ...S.tab(false), border: `1px solid ${C.ok}`, color: C.ok },
                    children: saving === 'alias_add' ? '…' : 'add',
                  }),
                ],
              }),
            ] }),
      }),

      // ONE routing box. Every entry — each role and each auxiliary task — is a cell in a
      // two-wide grid and carries the same FOUR dropdowns: primary, secondary, tertiary,
      // escalation. Escalation belongs to the entry it escalates FROM ("every model should have an
      // escalation path"), so there is no separate escalation section, no aux card and no global
      // ladder control anywhere on this page.
      jsx(Card, {
        title: 'Routing',
        desc: 'Two per line. Each entry names its primary, its two fallbacks and the alias it escalates to; a change writes the whole four-slot chain. The judge is one alias, chosen above the grid.',
        children: jsxs('div', { style: { display: 'flex', flexDirection: 'column', gap: '12px' }, children: [
          // THE JUDGE. One alias, one control: the release/plan judge is a model call in the judge
          // role, resolved from the alias table at call time, and it is never dispatched as a
          // subagent. Reusing the same `aliases` list keeps it in step with every other dropdown.
          jsxs('div', {
            'data-orch-judge': 'judge',
            style: { border: `1px solid ${C.border}`, borderRadius: '8px', padding: '10px 12px',
              display: 'flex', alignItems: 'center', gap: '10px', flexWrap: 'wrap' },
            children: [
              jsxs('div', { style: { minWidth: 0, flex: '1 1 220px' }, children: [
                jsx('div', { style: S.statLabel, children: 'Judge' }),
                jsx('div', { style: { fontSize: '10px', color: C.muted, lineHeight: 1.5 },
                  children: 'The release-gate and plan judge. One alias, called in the judge role — never spawned as a subagent.' }),
              ] }),
              jsx('select', {
                value: judgeSelected,
                onChange: (e) => setDraft((d) => ({ ...d, judge_alias: e.target.value })),
                style: { ...selectStyle, minWidth: '130px' },
                children: aliasNames.map((tn) =>
                  jsx('option', { value: tn, style: optionStyle, children: tn }, tn)),
              }),
              judgeDirty && jsx('button', {
                disabled: saving === 'judge_alias',
                onClick: () => save('judge_alias', judgeSelected, 'judge alias', 'judge_alias'),
                style: { ...S.tab(false), border: `1px solid ${C.ok}`, color: C.ok, flexShrink: 0 },
                children: saving === 'judge_alias' ? '…' : 'save',
              }),
            ],
          }),
          // THE GRID. Roles and auxiliary tasks are the same kind of entry — a name and four
          // dropdowns — so they share one grid, two per line. Nothing else is laid inside it.
          jsx('div', {
            'data-orch-routing-grid': 'two',
            style: { border: `1px solid ${C.border}`, borderRadius: '8px', padding: '12px',
              display: 'grid', gridTemplateColumns: 'repeat(2, minmax(0, 1fr))', gap: '8px',
              alignItems: 'stretch' },
            children: [
              ...chainRoles.map((role) => routeEntry('role', role, role, 'role',
                chainFor(role), 'role_chain', role)),
              ...auxEntries.map((a) => routeEntry('aux', a.task, a.label,
                a.calls ? `${a.calls} calls` : 'no calls',
                auxChainFor(a.task), 'aux_chain', a.task)),
            ],
          }),
          // ONE threshold per category: consecutive failures before the next rung is tried. The
          // legacy `escalation` map was the same two decisions under an older name, which is why
          // there is no second control for it.
          jsxs('div', {
            'data-orch-thresholds': 'categories',
            style: { display: 'flex', alignItems: 'center', gap: '14px', flexWrap: 'wrap' },
            children: [
              jsx('span', { style: { ...S.statLabel, flexShrink: 0 }, children: 'Failures before escalating' }),
              ...categoryCycle.map((cat) => jsxs('span', {
                style: { display: 'inline-flex', alignItems: 'center', gap: '5px' },
                children: [
                  jsx('span', { style: { ...S.mono, fontSize: '11px' }, children: tagLabel(cat) }),
                  jsx('input', {
                    type: 'number', min: 1, max: 20,
                    'data-orch-threshold': cat,
                    value: draft[`threshold:${cat}`] ?? (thresholds[cat] ?? ''),
                    onChange: (e) => setDraft((d) => ({ ...d, [`threshold:${cat}`]: e.target.value })),
                    onBlur: () => {
                      const raw = draft[`threshold:${cat}`]
                      if (raw == null) return
                      const n = parseInt(raw, 10)
                      if (!Number.isFinite(n) || n === Number(thresholds[cat])) return
                      save('category_threshold', { category: cat, count: Number(n) },
                           `${cat} threshold`, `threshold:${cat}`)
                    },
                    style: { ...fieldStyle, width: '46px', textAlign: 'right' },
                  }),
                  jsx('span', { style: { fontSize: '10px', color: C.muted }, children: 'consecutive failures' }),
                ],
              }, cat)),
            ],
          }),
        ] }),
      }),

      jsx(Card, {
        title: 'Editing',
        desc: write.supported
          ? 'Writes go to config.yaml through one audited path: values are validated against the aliases and roles that actually exist, a timestamped backup is taken, and the file is re-parsed before anything is committed. Reload after saving for the router to pick it up.'
          : (write.reason || 'This view is read-only.'),
        children: jsxs('div', {
          style: { display: 'flex', flexDirection: 'column', gap: '16px' },
          children: [
            result && jsxs('div', {
              style: {
                border: `1px solid ${result.ok ? C.ok : C.bad}`, borderRadius: '6px',
                padding: '8px 10px', fontSize: '11.5px',
                color: result.ok ? C.ok : C.bad, overflowWrap: 'anywhere',
              },
              children: result.ok
                ? `Saved ${result.label}${saveDelta(result.before, result.after)}${
                    result.backup ? ` · backup ${String(result.backup).split(/[\\/]/).pop()}` : ''}`
                : `Refused ${result.label}: ${result.error}`,
            }),

            // Every remaining setting is rendered plainly, in plain sight: no disclosure, no
            // hidden "advanced" section the operator has to open first.
            jsx('div', { style: { ...S.statLabel, marginTop: '2px' }, children: 'Defaults' }),
            textRow('telemetry.primary_label', 'primary label', tel.primary_label),
            selectRow('default_alias', 'default alias', c.default_alias, aliasOptions, null),
            selectRow('free_alias_cap_overflow', 'free-alias overflow', c.free_alias_cap_overflow,
                      aliasOptions, '— refuse work —'),
            numberRow('max_parallel_subagents', 'max parallel', c.max_parallel_subagents, 1, 64, 1),

            jsx('div', { style: { ...S.statLabel, marginTop: '4px' }, children: 'Guardrails' }),
            textRow('basalt_health_url', 'health url', c.basalt_health_url),
            numberRow('basalt_probe_timeout_s', 'probe timeout (s)', c.basalt_probe_timeout_s, 0.05, 10, 0.05),
            numberRow('basalt_probe_ttl_s', 'probe ttl (s)', c.basalt_probe_ttl_s, 0, 3600, 1),
            boolRow('telemetry.loop_guard_enabled', 'loop guard', tel.loop_guard_enabled),
            boolRow('telemetry.task_escalation_enabled', 'task escalation', tel.task_escalation_enabled),
            numberRow('max_diff_chars', 'gate diff budget', c.max_diff_chars ?? 750000, 50000, 5000000, 50000),
            numberRow('telemetry.soft_compact_ratio', 'soft compact', tel.soft_compact_ratio, 0, 1, 0.01),
            numberRow('telemetry.hard_compact_ratio', 'hard compact', tel.hard_compact_ratio, 0, 1, 0.01),

            jsx('div', { style: { ...S.statLabel, marginTop: '4px' }, children: 'Telemetry' }),
            numberRow('telemetry.cache_ttl_seconds', 'cache ttl (s)', tel.cache_ttl_seconds, 0, 86400, 1),
            numberRow('telemetry.rolling_window_seconds', 'rolling window (s)', tel.rolling_window_seconds, 60, 2592000, 60),
            numberRow('telemetry.loop_repeat_threshold', 'loop repeat', tel.loop_repeat_threshold, 1, 100, 1),
            numberRow('telemetry.loop_oscillation_window', 'loop osc window', tel.loop_oscillation_window, 1, 100, 1),
            numberRow('telemetry.warn_cache_hit_rate', 'warn cache hit', tel.warn_cache_hit_rate, 0, 1, 0.01),
            patternRow('telemetry.primary_model_patterns', 'primary patterns', tel.primary_model_patterns),

            jsx('div', { style: { ...S.statLabel, marginTop: '4px' }, children: 'Tools' }),
            listRow('edit_tools', 'edit tools', c.edit_tools),
            listRow('shell_tools', 'shell tools', c.shell_tools),

            cap && jsxs('div', {
              style: { display: 'flex', flexDirection: 'column', gap: '5px',
                paddingTop: '6px', borderTop: `1px solid ${C.border}` },
              children: [
                jsxs('div', { style: { fontSize: '11px', color: C.muted, lineHeight: 1.6 }, children: [
                  jsx('span', { style: { ...S.mono, color: C.fg }, children: String(num(cap.max_parallel_subagents)) }),
                  ' may be assigned at once · ',
                  jsx('span', { style: { ...S.mono, color: C.fg }, children: String(num(cap.local_ceiling)) }),
                  ' run at once on Basalt',
                  cap.local_exclusive ? '.' : ' (additive).',
                ] }),
              ],
            }),

            !write.supported && jsx('div', {
              style: { display: 'flex', gap: '8px', flexWrap: 'wrap', alignItems: 'center' },
              children: (write.planned || []).map((p) =>
                jsx('button', {
                  disabled: true,
                  style: { ...S.tab(false), opacity: 0.45, cursor: 'not-allowed', border: `1px solid ${C.border}` },
                  children: p,
                }, p)
              ),
            }),
          ],
        }),
      }),
    ],
  })
}

// ------------------------------------------------------------------------------------------ shell
function OrchestratePage({ ctx }) {
  const [view, setView] = useState('overview')
  const [data, setData] = useState(null)
  const [probe, setProbe] = useState(null)
  const [error, setError] = useState(null)
  const [loading, setLoading] = useState(true)
  const overviewReads = useRef({ issued: 0, applied: 0 })

  const load = useCallback(async () => {
    const reads = overviewReads.current
    const requestId = ++reads.issued
    try {
      const res = await ctx.rest('/overview')
      if (requestId < reads.applied) return
      if (res && typeof res === 'object') {
        reads.applied = requestId
        setData(res)
        setError(res.error || null)
      }
    } catch (err) {
      if (requestId < reads.applied) return
      reads.applied = requestId
      setError(err?.message || 'backend unavailable')
    } finally {
      setLoading(false)
    }
  }, [ctx])

  const loadProbe = useCallback(async () => {
    try {
      const res = await ctx.rest('/probe')
      if (res && typeof res === 'object') setProbe(res)
    } catch {
      setProbe({ online: false, error: 'unreachable' })
    }
  }, [ctx])

  const runRemedy = useCallback(async (kind, payload) => {
    const res = await ctx.rest('/remedy', { method: 'POST', body: { kind, payload } })
    // Refresh so the panel reflects the recorded reconciliation rather than assuming it worked.
    if (res && res.ok) await load()
    return res
  }, [ctx, load])

  const saveSetting = useCallback(async (key, value, servedModels) => {
    // served_models is context for validation only; it is never written to config.
    const res = await ctx.rest('/setting', {
      method: 'POST', body: { key, value, served_models: servedModels || [] },
    })
    // Refresh so the view reflects what was actually written, not what was requested.
    if (res && res.ok) await load()
    return res
  }, [ctx, load])

  useEffect(() => {
    load()
    loadProbe()
    const id = setInterval(() => { load(); loadProbe() }, TAB_POLL_MS)
    return () => clearInterval(id)
  }, [load, loadProbe])

  const health = data?.health || {}
  const status = error ? 'fail' : health.status || 'idle'

  return jsxs('div', {
    style: S.page,
    children: [
      // Title and tab bar are pinned: scrolling a long view must not take navigation with it.
      jsxs('div', {
        style: S.sticky,
        children: [
          jsxs('div', {
            style: { display: 'flex', justifyContent: 'space-between', alignItems: 'flex-start', gap: '16px' },
            children: [
              jsxs('div', {
                children: [
                  jsxs('div', { style: S.header, children: [
                    jsx('span', {
                      style: {
                        width: '8px', height: '8px', borderRadius: '9999px',
                        background: statusColor(status), flexShrink: 0,
                      },
                    }),
                    jsx('h1', { style: S.h1, children: 'Orchestration' }),
                  ] }),
                  jsx('div', { style: S.sub, children: data?.generated_at
                    ? `Read-only · updated ${ago(data.generated_at)} · ${data.data_dir || ''}`
                    : 'Read-only · waiting for backend' }),
                ],
              }),
              jsx(Button, {
                size: 'sm', variant: 'ghost',
                onClick: () => { setLoading(true); load(); loadProbe() },
                style: { fontSize: '11px', height: '24px' },
                children: loading ? 'Loading…' : 'Refresh',
              }),
            ],
          }),

          jsx('div', {
            style: S.tabs,
            children: VIEWS.map((v) =>
              jsx('button', {
                onClick: () => setView(v.id),
                style: S.tab(view === v.id),
                children: v.label,
              }, v.id)
            ),
          }),
        ],
      }),

      // Everything below the bar lives in ONE wrapper whose paddingTop provides the separation from
      // the sticky header. Applied here rather than per-view so every page gets the same gap.
      //
      // PanelSurface also owns the first-display blur: the wrapper is blurred/dimmed until data
      // lands, and resolves with a paint-only transition (no layout shift). Because the state reads
      // `data`, a cached snapshot present on the first render renders unblurred — no flash.
      jsx(PanelSurface, {
        data,
        children: [
          error && jsx('div', {
            style: {
              border: `1px solid ${C.warn}`, borderRadius: '7px', padding: '9px 12px',
              fontSize: '11.5px', color: C.warn,
            },
            children: `Backend: ${error}`,
          }),

          // Persistent across every view: a failing invariant must not live behind a tab you have to
          // remember to open.
          jsx(AlertBanner, { alerts: data?.alerts, onJump: setView }),

          view === 'overview' && jsxs('div', {
            style: { display: 'flex', flexDirection: 'column', gap: '14px' },
            children: [
              jsx(JudgeCard, { judge: (data?.roles || []).find((r) => r.single_shot) }),
              jsx(AuxRoutes, { auxRoutes: data?.aux_routes || [] }),
              jsx(RoleStrip, {
                roles: (data?.roles || []).filter((r) => !r.single_shot),
                intentState: data?.role_intent_state,
              }),
              jsx(OverviewView, { data, probe, onJump: setView }),
            ],
          }),
          view === 'routes' && jsx(RoutesView, { data }),
          view === 'timeline' && jsx(TimelineView, { data }),
                    view === 'budget' && jsx(BudgetView, { data }),
          view === 'health' && jsx(HealthView, { data, onRemedy: runRemedy, onJump: setView }),
          view === 'config' && jsx(ConfigView, { data, onSave: saveSetting }),
        ],
      }),
    ],
  })
}
const TAB_TITLE = 'Orchestrate'


export { TimelineView, RoutesView, OverviewView, PanelSurface }

export default {
  id: PLUGIN_ID,
  name: 'Orchestrate Telemetry',
  defaultEnabled: true,
  register(ctx) {
    ctx.registerMany([
      // Status-bar chip: unchanged, still the at-a-glance view.
      {
        id: 'token-spread',
        area: STATUSBAR_AREAS.right,
        order: 115,
        render: () => jsx(OrchestrateStatusChip, { ctx }),
      },
      // Full Orchestration tab: same plugin, same backend, seven read-only views.
      {
        id: 'page',
        area: ROUTES_AREA,
        data: { path: TAB_ROUTE },
        render: () => jsx(OrchestratePage, { ctx }),
      },
      {
        id: 'nav',
        area: SIDEBAR_NAV_AREA,
        order: 56,
        data: { path: TAB_ROUTE, label: 'Orchestrate', codicon: 'circuit-board' },
      },
      {
        id: 'open',
        area: PALETTE_AREA,
        data: {
          id: 'orchestrate.open',
          label: 'Orchestrate: Open routing and gates',
          keywords: [
            'orchestrate', 'routing', 'aliases', 'flint', 'beam', 'basalt', 'deepseek',
            'sol', 'quota', 'budget', 'gates', 'telemetry', 'escalation', 'escalations',
            'reroute', 'overflow', 'tokens',
          ],
          run: () => ctx.openTab?.(TAB_ROUTE) ?? ctx.navigate?.(TAB_ROUTE),
        },
      },
    ])
  },
}
