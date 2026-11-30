# Isonade Live Paper Dashboard Design System

A market monitor for the V4 paper simulator. The overview leads with market
price and cumulative simulated P&L. Session metrics, position, and feed
throughput sit nearby. Simulated fills, model signals, and historical research
keep their own headings and units.

## Color

| Token | Hex | Use |
| --- | --- | --- |
| `--bg-canvas` | `#101317` | Page |
| `--bg-surface` | `#171c22` | Charts, tables, panels |
| `--bg-elevated` | `#202730` | Controls, table headers |
| `--border-subtle` | `#303944` | Dividers, chart grid |
| `--text-primary` | `#edf1f5` | Titles and figures |
| `--text-secondary` | `#b6c0cb` | Labels and captions |
| `--text-muted` | `#929fac` | Chart axes and supporting metadata |
| `--accent-primary` | `#efbd7d` | Market series and active controls |
| `--positive` | `#75d6aa` | Healthy status, gains, buys |
| `--negative` | `#f19191` | Stale status, losses, sells |
| `--warning` | `#efce83` | Lagging status and triggered guards |

## Type and layout

- Use system sans for labels and headings at 14, 16, 20, and 36 px. Use a
  system monospace stack and tabular numerals for financial values and axes.
- Use the 4, 8, 12, 16, 24, and 32 px spacing scale. Radii are 4, 8, and
  12 px. The cap on page width is 1440 px. The market and performance
  panels stack when a two-column layout crowds either chart.
- Market and model charts use elapsed time for horizontal positioning.
  Market fill markers follow their event timestamps. Model alpha uses
  basis points on the left and toxicity probability uses percent on the
  right. Empty charts and status updates use plain-language labels.

## Interaction and accessibility

- Buttons and links use a 120 ms ease-out transition for background or
  border feedback, with a 2 px accent focus outline and pressed state.
  At narrow widths, use 44 px targets for frequently used controls.
- Use instant chart updates and disable transitions for reduced motion.
  Browser polling can be paused. Refresh stays available while paused.
- The fills table scrolls inside its own labelled, keyboard-focusable region
  on small screens. Label charts and identify the buy and sell markers by
  shape as well as color. Keep the dashboard self-contained.
