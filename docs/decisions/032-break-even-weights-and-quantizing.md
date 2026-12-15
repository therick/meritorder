# 032. Break-even weights: real file sizes, quantizing, and the machine that pays

**Status:** Accepted\
**Related:** [031](031-gpu-break-even-sizes-each-model.md)

## Context
Sizing counted every parameter at a byte, but gpt-oss, Kimi and DeepSeek ship packed 4-bit weights (Kimi K3.1 looked
like 2.8 TB; it's 1.56 TB). Quantizing had only an FP8 switch, and the cheapest machine per hour showed "never" for
models that pay on a faster one.

## Decision
Weights are the safetensors files' size (one copy per format), split by precision; packed 4-bit weights are the leftover
bytes at about half a byte a parameter. Weights can be served as published, in FP8 (16-bit checkpoints) or in 4 bits
(4.25 bits a weight with scales); FP8 is computed at FP8 where GPUs can, 4-bit at FP8 on Blackwell and 16 bits
elsewhere. Quality scores stay those of the published weights, and the tab says so. Each model lists the machines worth
considering; the report takes the cheapest that pays, else the cheapest per token (or a cheaper one within 10%). It also
names the best level an open model can host per task type.

**Rejected:**
- A quality penalty for quantizing: no number that isn't made up; evals can measure it.
- Full FP4 throughput on Blackwell: vLLM runs MXFP4 models with 8-bit activations.
- Always cheapest per token: eight GPUs for a model that fits on one ([31](031-gpu-break-even-sizes-each-model.md)).
