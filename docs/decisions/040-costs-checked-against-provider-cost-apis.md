# 040. Costs are checked against providers' own cost APIs, daily, by model

**Status:** Amended by [045](045-provider-batch-apis.md), [050](050-cur-and-azure-exports-as-sources.md)

## Context
Every ledger cost except OpenRouter's is computed from a price list, and nothing checked it. Finance trusts savings only
if spend matches the invoice.

## Decision
The worker fetches each provider's cost data every 6 hours, rereading the last 40 days: Anthropic's Usage and Cost
Analytics API, OpenAI's Costs API, AWS Cost Explorer, the Cloud Billing export in BigQuery, and Azure Cost Management's
Query API. Lines are stored per UTC day and compared with the ledger by provider, model and day. Model names match by
words, refusing a match followed by a version or variant word, with a config mapping for the rest. Unmatched lines are
listed with the reason; credits and taxes are shown beside the comparison. Days younger than the provider's settle time
are partial and never alerted on. GPU instances carry a `meritorder-deployment` tag so bills can be compared with
recorded GPU time.

**Rejected:**
- Anthropic's legacy `cost_report`: being replaced, and can't filter by key or product.
- Monthly invoice matching: too late, and invoices don't break down by model.
- Comparing after credits: they'd show as gaps every month.
- Fuzzy string similarity: can't tell Claude Sonnet 5 from 5.5.

## Consequences
Batch-tier lines are matched against batch rows since [45](045-provider-batch-apis.md).
[50](050-cur-and-azure-exports-as-sources.md) adds AWS's CUR 2.0 and Azure's cost exports as sources.
