import { jsx, jsxs } from 'react/jsx-runtime'
import { useCallback, useEffect, useRef, useState } from 'react'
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

import { OrchestratePage } from './orchestrate_tab.js'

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

function OrchestrateStatusChip({ ctx }) {
  const [windowMode, setWindowMode] = useState('session')
  const [pinned, setPinned] = useState(false)
  const [hovered, setHovered] = useState(false)
  const [snapshots, setSnapshots] = useState({ session: null, '24h': null })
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
                      pctInt !== null ? ` (${pctInt}% non-${primaryLabel})` : '',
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
                    jsx('th', { style: thStyle, children: 'Tasks' }),
                  ],
                }),
              }),
              jsx('tbody', {
                children:
                  routes.length === 0
                    ? jsx('tr', {
                        children: jsx('td', {
                          colSpan: 6,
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
            'orchestrate', 'routing', 'tiers', 'flint', 'beam', 'basalt', 'deepseek',
            'sol', 'quota', 'budget', 'gates', 'telemetry', 'escalation', 'escalations',
            'reroute', 'overflow', 'tokens',
          ],
          run: () => ctx.openTab?.(TAB_ROUTE) ?? ctx.navigate?.(TAB_ROUTE),
        },
      },
    ])
  },
}
