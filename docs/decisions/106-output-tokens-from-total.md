# 106. Output tokens are what the total shows, when it shows more than the completion

**Status:** Accepted

## Context
Vertex's OpenAI-compatible endpoint (every Gemini model's default route) leaves thinking out of `completion_tokens` and
adds it to `total_tokens` only: a reply billed at 193 output tokens was recorded as 6.

## Decision
Output = `completion_tokens` plus the part of `total_tokens` that prompt and completion don't account for, up to
`reasoning_tokens` when reported, all of it otherwise. Where total = prompt + completion nothing changes, so no provider
list is needed. A stream's usage is the latest report that counts the prompt.

**Rejected:**
- Adding `reasoning_tokens` for named providers: a list, wrong when a provider changes.
- Unbounded `total − prompt`: could bill cached tokens as output.
- Rewriting the client's `usage`: the reply passes through; the ledger and cost header carry the count.
