# 107. OpenAI's web search and file search prices are shipped; the reply keeps the hosted calls

**Status:** Amended by [110](110-code-interpreter-priced-by-container.md)\
**Related:** [104](104-extra-billed-items-need-price.md)

## Context
Under [104](104-extra-billed-items-need-price.md), Codex's web search on the shipped `openai` routes never worked until
an admin found and wrote a price. Where priced, clients paid for calls they never saw, and `max_tool_calls` was dropped.

## Decision
The shipped `openai` routes carry `hosted_tool_per_1k: {web_search: 10, file_search: 2.5}`, from OpenAI's pricing page
(read December 8, 2026). Hosted call items go back to Responses clients as the provider wrote them (`hosted_items`),
ahead of the answer, and in streams as `added`/`done` events. A client's `max_tool_calls` is sent on, lowered to 50
where calls are charged.

**Rejected:**
- Shipping nothing: the tool agents use most didn't work as installed.
- Code interpreter at the 1 GB rate: a 64 GB container costs 64 times that (priced by container since
  [110](110-code-interpreter-priced-by-container.md)).
- Passing in-progress events through: the finished item is what a client needs.

## Consequences
Revisit if OpenAI changes either price.
