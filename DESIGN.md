# HFT-IBKR Local Operator Desk & Research Workbench Design System

## Purpose
Calm, high-clarity institutional engineering surface for offline quantitative research,
microstructure diagnostics, optimal execution planning, order-control verification,
and strictly non-binding daily shadow session rehearsal. Every surface clearly separates
synthetic fixtures, historical replay, and simulated holdings from any live execution.

## Palette Tokens
- Primary Brand / Nav Rail: `#18364a` (`--blue`), hover `#25475d`, active `#31566c`, focus ring `#519bb5`
- Page Background: `#f6f8fb` (`--paper`)
- Elevated Card / Table Surface: `#ffffff`
- Status Band Surface: `#eef4f8`, hairline border `#dfe6ec` (`--line`)
- Ink (Primary Text): `#142b38` (`--ink`)
- Muted (Secondary Text / Axis): `#627582` (`--muted`)
- Positive / Safe Accent: `#176b63` (`--teal`), subtle fill `#edf6f4`, border `#c9e0dc`
- Caution / Delayed / Sell Accent: `#a46012` (`--amber`), subtle fill `#fcf3e9`, border `#e5c9b5`
- Critical / Halt / Breach Accent: `#a63c44` (`--red`), subtle fill `#fbf0f1`, border `#ead1d4`

## Typography
- Sans: `"Segoe UI", system-ui, -apple-system, sans-serif`
- Monospace / Numerical: `ui-monospace, Consolas, Menlo, monospace` (`font-variant-numeric: tabular-nums`)
- Scale: Page H1 `30px` (600, `-0.5px` tracking), Section H2 `18px` (600), Panel H3 `15px` (600), Body `14px` (line-height `1.6`), Label/Badge `11px`–`12px`.

## Spacing & Radii
- Spacing Scale: `4px / 8px / 12px / 16px / 24px / 32px`
- Radii: `--radius-pill: 4px`, `--radius-control: 6px`, `--radius-card: 8px`

## Motion & Accessibility
- Durations: `--dur-fast: 150ms` (buttons/hover), `--dur-med: 220ms` (panel switches/feedback)
- Easing: `--ease-out: cubic-bezier(0.22, 1, 0.36, 1)`
- Properties animated: `background-color`, `border-color`, `color`, `opacity`, `transform` only (`transition: all` prohibited)
- Reduced motion: `@media (prefers-reduced-motion: reduce)` suppresses transitions and transforms while keeping visual state feedback crisp
- Keyboard & contrast: `3px solid #519bb5` `:focus-visible` outline on all interactive elements; zero external CDNs or network font fetches
