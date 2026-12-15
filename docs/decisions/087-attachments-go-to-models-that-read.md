# 087. A chat request with images, PDFs or audio goes to a model that reads them

**Status:** Accepted

## Context
`auto` could send a screenshot to a text-only model (DeepSeek V4 Pro, Qwen3 Coder, GPT-OSS).

## Decision
Inputs beyond text are found in any client format (`modalities.py`). Each chat model has `inputs`, from OpenRouter's and
LiteLLM's lists or the config. Under `auto` and tiers, models known not to read them are ruled out; with none left at
the level, the best one that reads them is taken. A named model gets the request anyway, with a note.

**Rejected:**
- Refusing what no model is known to read: unknown never blocks.
- Per-route inputs: rare enough to set by hand.
- Stripping the image: silently answering about a picture never seen.
