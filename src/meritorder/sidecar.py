"""What the two small model services (``meritorder compressor``, ``meritorder embedder``) share: who may call them,
how much one request may carry, and which revision of a model they load.

They sit next to the gateways and are called only by them. Each needs a shared secret unless it listens on this
machine alone, reads a request body up to a limit before parsing it, and loads its default model at a fixed revision.
"""

from __future__ import annotations

import ipaddress
import os

from fastapi import HTTPException, Request

# The gateway's own request limit is 32 MB (guards.py), and what it sends on is part of one request.
MAX_BODY_BYTES = 32 * 1024 * 1024

# The default models' Hugging Face commits (read from the Hub on 8 December 2026): the commit the measurements in
# docs/04 were made on, and the embedder's default as it was then. A model started without a revision of its own
# loads these files and no later ones, whatever is pushed to its repository afterwards. `main` as the revision follows
# the repository again; any other model has no default and is pinned with the service's --revision.
DEFAULT_REVISIONS = {
    "microsoft/llmlingua-2-xlm-roberta-large-meetingbank": "ebaba9b0e874dadd3003ffcff828e4397e568089",
    "microsoft/llmlingua-2-bert-base-multilingual-cased-meetingbank": "5f0c82792b7ea14c6484e015b6a072009496b7f2",
    "minishlab/potion-base-32M": "1e5a03f8eeb2c98b928fbbd846f22f816360919f",
}


def revision_for(model: str, revision: str | None) -> str | None:
    """The revision to load ``model`` at: the one asked for, else the default model's pinned commit, else none (the
    repository's latest)."""
    return revision or DEFAULT_REVISIONS.get(model)


def loopback(host: str) -> bool:
    """Whether a listen address is this machine only."""
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def require_key(service: str, host: str, key: str | None, variable: str) -> None:
    """Refuse to start a service that anything on the network could call. Without a key it answers whoever reaches
    its port, so it may only listen on this machine."""
    if not key and not loopback(host):
        raise SystemExit(
            f"the {service} listens on {host} and has no key: anything that can reach its port could use it. "
            f"Set {variable} (any long random string, the same one the gateways have), or listen on 127.0.0.1."
        )


def env_int(name: str, default: int) -> int:
    try:
        return max(1, int(os.environ.get(name) or default))
    except ValueError:
        return default


async def read_body(request: Request, limit: int) -> bytes:
    """The request's body, refused with 413 once it passes ``limit`` bytes: it is never held or parsed whole."""
    declared = request.headers.get("content-length")
    if declared and declared.isdigit() and int(declared) > limit:
        raise HTTPException(413, f"the request body is over {limit} bytes")
    chunks, size = [], 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > limit:
            raise HTTPException(413, f"the request body is over {limit} bytes")
        chunks.append(chunk)
    return b"".join(chunks)
