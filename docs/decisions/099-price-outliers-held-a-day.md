# 099. A price far from the last one is held for a day, counted from when the list first said so

**Status:** Accepted

## Context
A refreshed price below a tenth or above ten times the last is more often a list mistake than a change, and a wrong low
price wins every ranking. The hold compared only input and output prices, and its 24 hours restarted on any change or
failed fetch.

## Decision
Every price a route has is compared with its previous one (`catalog.suspect`): token, cache, image and audio, media
units, OCR add-ons, long-prompt tiers, batch. A unit price that disappears is a drop to nothing. The hold lasts 24 hours
from when the list first said so; moves within bounds continue it silently, a new out-of-bounds jump restarts and
reports it, and a failed fetch carries it over. `meritorder prices` applies the same rules.

**Rejected:**
- Never restarting: a flapping list would apply whatever it showed at hour 24.
- Restarting on any change: a price moving by a cent is never applied.
- Per-kind price fields: one more place to forget a field.

## Consequences
To apply a real tenfold cut at once, set the route's `price:`.
