# 033. Grok, Mistral's own API, DeepSeek V4.1 Flash 1017, and scores for models Epoch barely covers

**Status:** Accepted

## Context
Grok wasn't configured; Mistral models went only through OpenRouter although a Mistral key was set; DeepSeek published
V4.1 Flash 1017; eleven open models had no score, partly because Epoch names some by Hugging Face repository.

## Decision
Grok 4.7 through OpenRouter and xAI's API (the `xai` backend, off until `XAI_API_KEY` is set), scored from Epoch like
everyone. Mistral Large 4, Small 4 and Ministral 14B also route to Mistral's API. DeepSeek V4.1 Flash 1017 is its own
model next to September's, so `auto` takes whichever qualifies more cheaply. Models are matched in a fixed order:
`benchmark_name` when set, then route ids, `hf_id`, aliases. A model with no FrontierSWE/FrontierCode results and no
index gets coding ability from older benchmarks (`quality.fallback`: Terminal Bench, GSO-Bench, MirrorCode); Qwen3 Coder
gets 1.0 that way.

**Rejected:**
- Replacing September's DeepSeek with 1017: level-2 coding would cost about four times as much and score lower today.
- Older coding benchmarks for every model: they predict FrontierSWE worse than the index (2.6 vs 2.2 ability points
  off).
- WeirdML: its first version misses by about 6.
- Mistral Medium 3.5: scores below Large 4 at twice the price.
