# 092. A 403 or 404 that may be about one request opens no shared breaker

**Status:** Accepted

## Context
One 403 skipped a whole backend for a minute (doubling to ten) and one 404 skipped a model for five (doubling to an
hour), for everyone, though providers also answer 403 and 404 about one request. One caller could take a backend away
from every team.

## Decision
A 401 opens the breaker, and so does a 403 about the key, permissions, authorization, billing or subscription, or a 404
about the model or deployment (or either with no message), judged from the provider's own words. Other 403s and 404s
fail over and are counted: the breaker opens after 3 from at least 2 callers within 5 minutes, any success resetting the
count (`backends/base.py`). It also opens after 10 in a row with no success, whoever sent them
(`routing.breaker_soft_failures`; 0 turns it off); that opening is 1 minute every time and never grows.

**Rejected:**
- Never opening on 403 and 404: a revoked key would be tried first forever.
- Counting callers only: never opens on a one-caller install.
- A time window on the ten in a row: quiet installs space failures hours apart.
- A list of providers' refusal messages: wording changes.
- Sharing counts through Redis: each gateway's breaker counts its own.
