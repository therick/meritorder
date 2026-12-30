# 119. Claude's cache lasts an hour only where that's expected to be cheaper

**Status:** Amended by [120](120-an-hours-marker-rewrites-the-cache.md): changing to an hour rewrites the cache, so it pays much later\
**Related:** [053](053-claude-one-hour-cache.md), [060](060-one-hour-cache-credited-for-pauses.md), [118](118-count-the-fee-for-buying-credits.md)

## Context
On a backend set to an hour, the gateway asked for one from every session's second turn. An hour costs 2x input to write
against 1.25x, and pays by surviving pauses of 5 to 60 minutes. A short session has little cached to lose, so it paid the
premium for nothing. The router priced that premium too: short Claude sessions looked 12% dearer direct than on
OpenRouter, which gets 5-minute markers, and went there.

## Decision
`Router.lifetime` prices a backend set to an hour both ways, with the pauses it expects ([60](060-one-hour-cache-credited-for-pauses.md)),
and takes the cheaper. The candidate carries the answer, and the gateway's marker asks for that lifetime. At one pause in
ten and 2,000 new tokens a turn, the hour starts to pay at roughly 15,000 tokens. The first turn still gets 5 minutes, and
a client's own markers are left alone.

**Rejected:**
- A fixed size where the hour starts: it depends on the model's prices, the pauses and how fast the session grows.
- 5 minutes everywhere: long sessions with pauses would pay for rebuilds the hour avoids.

## Consequences
A backend set to an hour is never priced above the same one set to 5 minutes. A short session that does pause rebuilds
its small cache. The expected pauses are a team's average: a session that behaves differently can get the wrong lifetime.
