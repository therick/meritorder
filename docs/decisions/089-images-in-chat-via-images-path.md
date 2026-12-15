# 089. An image in a chat is made by the images path, and answered in the client's format

**Status:** Accepted\
**Related:** [086](086-media-endpoints-in-client-apis.md), [088](088-provider-neutral-endpoint-contracts.md)

## Context
People want to make and refine pictures inside their chat. Chat replies were text only, and image-only models have no
chat API.

## Decision
A chat request naming an image model, or asking for `modalities` with `image` without a chat model, becomes an images
request (the latest user text as prompt, its images or the assistant's last image to edit, `image_config` as options)
through the images path ([86](086-media-endpoints-in-client-apis.md)), checked
([88](088-provider-neutral-endpoint-contracts.md)), priced and on the ledger. The reply is in the client's format:
OpenAI's `message.images`, Anthropic `image` blocks, Responses `image_generation_call` items, streamed or not.
`meritorder image` does the same from a shell.

**Rejected:**
- Passing providers' chat image output through: only some providers, each its own shape.
- Sending the whole conversation to the image model: image APIs take a prompt and images.
