# 097. A provider add-on that costs extra needs a price on the route

**Status:** Accepted\
**Related:** [088](088-provider-neutral-endpoint-contracts.md), [104](104-extra-billed-items-need-price.md)

## Context
`provider_options` ([88](088-provider-neutral-endpoint-contracts.md)) passes options through, and Azure Document
Intelligence's `features` add-ons `ocrHighResolution`, `formulas`, `styleFont` and `queryFields` are charged per page on
top. The gateway priced `per_page` alone.

## Decision
A route declares add-on prices (`price.per_page_addons: {name: usd}`). A request asking for a charged add-on goes only
to routes that declare it, priced into the worst case and the charge; with none, a 400 names it. The free add-ons
(`barcodes`, `languages`, `keyValuePairs`) pass; any other name is treated as charged. A `price` setting only
`per_page_addons` keeps the live page price.

**Rejected:**
- Shipping Microsoft's prices: vary by region and agreement; a wrong price is worse than a refusal.
- Refusing `features` outright: the free add-ons are useful.
- Correcting cost afterwards: a limit checked after spending isn't one.

## Consequences
Other billed passthrough options get this same rule ([104](104-extra-billed-items-need-price.md)).
