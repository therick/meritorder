# 108. A batch job the provider may have made is looked up by its tag, never submitted again

**Status:** Accepted

## Context
A provider job created in a crash or timeout window ran and billed with nothing following it; a timeout counted as a
refusal, so requests could run twice, and refused creates left uploads behind.

## Decision
The job's row ("submitting", with a stable `bj_` id) is written before the provider is asked, and the id tags the
provider's job wherever possible (OpenAI-style `metadata`, Gemini and Vertex display names and labels, Bedrock job name
and client token). An unclear create (no reply, dropped connection, 408, 502, 504, Cloudflare 520–524) is looked up at
once and adopted if found; otherwise it stays `provider.unconfirmed`, the worker looks every 5 minutes, and fails it at
no cost after an hour, deleting its upload. Anthropic and OpenRouter take no tag, so `custom_id`s carry it (`<job
id>-r<line>`); a single fitting candidate is adopted only when no other open job could own it, else it's ambiguous,
alerted, and resolved by results or `meritorder batch job <id> --adopt <provider id>` or `--fail`. A partial unique
index on `batch_jobs (backend, provider_id)` stops two jobs claiming one provider job. Refused creates delete their
uploads.

**Rejected:**
- Sending an unsure job's requests elsewhere: they could run twice.
- Cancelling a job found late: its requests ran and billed.
- Treating a provider's 500 or 503 as unsure: an answering provider didn't make the job.
- Cancelling or guessing among ambiguous candidates: one is likely the job's own.

## Consequences
An account with more than 2,000 Gemini batch operations can't be searched; such a job fails after a day with an alert.
