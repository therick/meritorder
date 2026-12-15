# 015. GPU scaling on addressable demand at API prices

**Status:** Accepted\
**Related:** [112](112-speech-gpus-schedules-spot-math.md)

## Context
Counting only traffic a model already serves means a stopped model never looks worth starting.

## Decision
The controller values all traffic a model *could* serve at API-equivalent prices, excluding free upgrades. That number
doesn't fall when GPUs take the traffic, so it doesn't flap. Two self-hosted models addressing the same traffic are each
credited with it; the router splits it.

## Consequences
Revisit if that over-provisions in practice. [112](112-speech-gpus-schedules-spot-math.md) extends demand to
transcription audio.
