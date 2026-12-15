# 018. Control panel in Mantine, monitoring first

**Status:** Accepted

## Context
Anyone running a company's LLM traffic will watch it far more than reconfigure it.

## Decision
The console opens on a live Dispatch view (the merit-order stack, a live request feed, backend health, the GPU fleet,
what needs attention); configuration is one page among several. Mantine gives a complete admin component set with few
dependencies; charts stay hand-written SVG.

The look ("Clean technical"): Geist and Geist Mono bundled, so the strict CSP and offline use hold; one indigo accent
for the current place, the primary action and the series that matters; other series muted grey; green, amber and red
only for status, always with an icon and a word. Both schemes are designed; the console opens dark. Tokens live in
`ui/src/theme.ts`.
