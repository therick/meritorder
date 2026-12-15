# 001. Python for the core

**Status:** Accepted

## Context
The gateway needs a language for its routing, shaping, sessions and ledger.

## Decision
Python. The team prefers it, the ML and inference ecosystem (SkyPilot, vLLM, classifiers, compression) is Python, and
gateway overhead is a few milliseconds against model latency measured in seconds.

## Consequences
Scale by running more gateway copies. Revisit if a real deployment hits gateway CPU limits that more replicas can't fix.
