# 034. Evals try failed requests again, and reruns fill in what a run skipped

**Status:** Accepted

## Context
Server errors cost Grok, DeepSeek and Gemini hard coding tasks, and a lost gateway connection counted as a wrong answer.
A rerun of skipped tasks replaced a model's whole result.

## Decision
Server errors other than "wait" (HTTP 500, 502, 504) and lost connections are tried three times in all, 5 then 10
seconds apart, resending only the failed request so an agent task carries on; then the task is skipped, never failed. A
model's latest result is assembled task by task from the newest finished run that graded each task.

**Rejected:**
- Retrying wrong answers: best of three scores like always passing (`--repeat` counts every try).
- Keeping only the latest run: partial reruns threw away the rest.
- A recent-runs window: would quietly drop results nobody replaced.
