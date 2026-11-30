# Isonade Live Paper Dashboard Design System

This document defines the minimal visual and interaction system for the read-only live paper-trading dashboard (`python/isonade/dashboard.py`).

## Aesthetic & Hierarchy

- **Role:** Low-noise execution telemetry monitor for a single pair (`ETHUSDC` V4 paper engine), readable at a glance without scrolling past decorative chrome.
- **Clarity First:** Monospace tabular figures (`tabular-nums`) for all prices, P&L, latency, and counts; crisp vector SVG line/area charts with labelled axes and hover readouts.

## Color Tokens

- **Backgrounds (Dark Slate Neutral):**
  - `--bg-canvas`: `#0b0f14`
  - `--bg-surface`: `#121821`
  - `--bg-elevated`: `#18202c`
  - `--border-subtle`: `#242f3f`
- **Text:**
  - `--text-primary`: `#eef2f6`
  - `--text-secondary`: `#97a5b8`
  - `--text-muted`: `#6c7a8e`
- **Accent & Semantic States:**
  - `--accent-primary`: `#38bdf8` (neutral info / live feed focus)
  - `--positive`: `#22c55e` (gains, healthy live state, bids/buys)
  - `--negative`: `#ef4444` (drawdown, losses, asks/sells, alerts)
  - `--warning`: `#f59e0b` (degraded / stale feed / toxic shield active)

## Typography

- **UI Sans:** `system-ui, -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif`
  - Header title: `18px`, weight `600`, tight `-0.01em` tracking
  - Section title: `13px`, weight `600`, uppercase tracking `+0.04em`
  - Body / table cell: `13px`, weight `400`, line-height `1.45`
- **Numeric / Mono (`tabular-nums`):** `ui-monospace, SFMono-Regular, Menlo, Consolas, monospace`
  - Primary KPI values: `24px`, weight `600`
  - Chart / table numbers: `12px`, weight `500`

## Spacing & Radius Scale

- **Spacing:** `4px`, `8px`, `12px`, `16px`, `24px`
- **Radii:** `--radius-sm: 6px` (pills/inputs), `--radius-md: 10px` (panels), `--radius-lg: 14px` (primary summary shell)

## Motion & Accessibility

- **Shared Motion Tokens:** `--dur-fast: 120ms`; `--dur-med: 180ms`; `--ease-out: cubic-bezier(0.22, 1, 0.36, 1)`
- **Allowed Animations:** Hover/focus transitions only (`background-color`, `border-color`, `opacity`); never `transition: all`, never gratuitous animated counters or pulsing blobs.
- **Reduced Motion:** Under `@media (prefers-reduced-motion: reduce)`, all transition durations collapse to `0.01ms`.
- **Accessibility:** Visible `:focus-visible` outlines (`2px solid #38bdf8`), WCAG AA contrast on dark surfaces, responsive grid collapsing cleanly on narrow laptop/mobile viewports, and zero external CDN dependencies.
