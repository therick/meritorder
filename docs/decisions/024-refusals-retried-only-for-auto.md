# 024. Refusals are retried on another model only for `auto`

**Status:** Accepted

## Context
Safety classifiers sometimes refuse benign requests.

## Decision
For `auto`, a refusal is retried on the next model (the refused attempt is still billed and logged). A client that named
a model gets that model's answer, refusal included. Teams can turn the retry off.
