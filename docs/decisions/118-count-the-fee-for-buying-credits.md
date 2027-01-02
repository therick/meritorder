# 118. Count the fee for buying credits as part of the price

**Status:** Accepted\
**Related:** [043](043-route-by-cost-per-success.md)

## Context
OpenRouter passes on each provider's list price, then charges for buying credits: 5.5% on its Standard plan, 8% on
Business (December 30, 2026). Neither its price list nor `usage.cost` has the fee. Claude Sonnet 5.6 therefore looked
equally cheap on OpenRouter and on Bedrock, the faster route won the tie, and the dearer one got the traffic.

## Decision
`purchase_fee_pct` on a backend raises every price there, a route's own `price:` included, and the cost the provider
reports. The router, budgets, ledger and reports all use the result. The shipped OpenRouter backend has 5.5
(`MERITORDER_OPENROUTER_FEE_PCT`); every other backend has 0.

**Rejected:**
- A rule that prefers direct providers on a tie: it hides the reason, and is wrong where the fee is 0.
- Counting the fee in routing only: budgets and reports would show less than was paid.

## Consequences
At equal list prices a direct provider wins, as the fee is above the 2% within which speed decides. OpenRouter still wins
where it's cheaper by more than the fee, or where it's the only route. Its costs in the ledger are now higher than its
activity page shows, by the fee. With your own provider keys on OpenRouter, set 0: the fee isn't charged on those.
