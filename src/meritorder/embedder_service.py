"""``meritorder embedder``: static embedding models (Model2Vec) behind OpenAI's embeddings API, on CPU.

A local, free embedding backend: the work classifier's default model (work.py, decision 78), and an embedding model
any application can use through the gateway (``/v1/embeddings``, model ``potion-base-32m``). Model2Vec's models are a
token embedding table distilled from a sentence transformer: a text's embedding is the mean of its tokens' rows, so
there's no neural network to run, and a long prompt takes under a millisecond on one CPU core (0.6 ms for 8,000
characters on a laptop). They're weaker than a transformer embedding model, and plenty for telling a bug fix from a
code review.

API (a subset of OpenAI's; the gateway's openai-format backends speak it):

    POST /v1/embeddings  {"model": "potion-base-32m", "input": "text" | ["text", ...], "dimensions": 256,
                          "encoding_format": "float" | "base64"}
                      -> {"object": "list", "data": [{"object": "embedding", "index": 0, "embedding": [...]}, ...],
                          "model": "potion-base-32m", "usage": {"prompt_tokens": N, "total_tokens": N}}
    GET  /v1/models   -> the models it serves
    GET  /healthz     -> {"ok": true, "models": [...]}

``dimensions`` keeps the first N of a model's dimensions, normalized again (Model2Vec's vectors are PCA components,
largest first, so the first N carry the most). Token arrays as input aren't taken: the token ids would be another
model's. The models are Hugging Face repositories, downloaded on first start into the Hugging Face cache (pin one with
``MERITORDER_EMBEDDER_REVISION``); a model's name here is its repository's, lowercased, without the owner.

Needs the ``embedder`` extra (model2vec, numpy, tokenizers). MIT-licensed models, as of November 2026:
minishlab/potion-base-8M (30 MB), potion-base-32M (129 MB), potion-retrieval-32M (129 MB) and
potion-multilingual-128M (512 MB).
"""

from __future__ import annotations

import asyncio
import base64
import hmac
import json
import logging
import os
import struct
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Protocol

from fastapi import FastAPI, HTTPException, Request

from .sidecar import MAX_BODY_BYTES, env_int, read_body, require_key, revision_for

log = logging.getLogger("meritorder.embedder_service")

DEFAULT_MODELS = "minishlab/potion-base-32M"
MAX_INPUTS = 2048  # OpenAI's limit on inputs per request
MAX_CHARS = 200_000  # characters of one input read; past it, cut (the model reads at most 512 tokens anyway)


class Engine(Protocol):
    name: str
    dim: int

    def encode(self, texts: list[str]) -> list[list[float]]: ...

    def tokens(self, texts: list[str]) -> int: ...


def public_name(repo: str) -> str:
    return repo.rstrip("/").rsplit("/", 1)[-1].lower()


class Model2Vec:
    """A Model2Vec static model, from a Hugging Face repository or a local folder."""

    def __init__(self, repo: str, revision: str | None = None) -> None:
        from model2vec import StaticModel

        path = repo
        if not os.path.isdir(repo):
            from huggingface_hub import snapshot_download

            path = snapshot_download(repo, revision=revision)  # the cache when it's there (and HF_HUB_OFFLINE is honored)
        self.model = StaticModel.from_pretrained(path, force_download=False)
        self.name = public_name(repo)
        self.repo = repo
        self.dim = int(self.model.dim)

    def encode(self, texts: list[str]) -> list[list[float]]:
        return self.model.encode(texts, use_multiprocessing=False).tolist()

    def tokens(self, texts: list[str]) -> int:
        return sum(len(e.ids) for e in self.model.tokenizer.encode_batch(texts, add_special_tokens=False))


def _inputs(body: dict) -> list[str]:
    raw = body.get("input")
    items = [raw] if isinstance(raw, str) else raw
    if not isinstance(items, list) or not items:
        raise HTTPException(400, "input must be a string or a non-empty list of strings")
    if not all(isinstance(x, str) for x in items):
        raise HTTPException(400, "input must be text: token arrays aren't taken (their ids would be another model's)")
    if len(items) > MAX_INPUTS:
        raise HTTPException(400, f"at most {MAX_INPUTS} inputs a request")
    return [x[:MAX_CHARS] for x in items]


def _cut(vec: list[float], dims: int | None) -> list[float]:
    if not dims or dims >= len(vec):
        return vec
    head = vec[:dims]
    n = sum(x * x for x in head) ** 0.5
    return [x / n for x in head] if n > 0 else head


def _b64(vec: list[float]) -> str:
    return base64.b64encode(struct.pack(f"<{len(vec)}f", *vec)).decode()


def create_app(engines: dict[str, Engine], api_key: str | None = None, max_body_bytes: int | None = None) -> FastAPI:
    app = FastAPI(title="Merit Order embedder")
    max_body_bytes = max_body_bytes or env_int("MERITORDER_EMBEDDER_MAX_BODY_BYTES", MAX_BODY_BYTES)
    worker = ThreadPoolExecutor(max_workers=max(1, min(4, os.cpu_count() or 1)), thread_name_prefix="model2vec")
    by_name: dict[str, Engine] = {}
    for e in engines.values():
        by_name[e.name] = e
        if (repo := getattr(e, "repo", None)) is not None:
            by_name[str(repo).lower()] = e
    first = next(iter(engines.values()))

    def check(request: Request) -> None:
        if api_key and not hmac.compare_digest(request.headers.get("authorization", ""), f"Bearer {api_key}"):
            raise HTTPException(401, "a valid bearer token is required")

    @app.get("/healthz")
    async def healthz():
        return {"ok": True, "models": [{"id": e.name, "dimensions": e.dim} for e in engines.values()]}

    @app.get("/v1/models")
    async def models(request: Request):
        check(request)
        return {"object": "list", "data": [{"id": e.name, "object": "model", "owned_by": "meritorder-embedder"} for e in engines.values()]}

    @app.post("/v1/embeddings")
    async def embeddings(request: Request):
        check(request)
        raw = await read_body(request, max_body_bytes)  # up to its limit; MAX_INPUTS and MAX_CHARS apply to what's parsed
        try:
            body: Any = json.loads(raw)
        except ValueError:
            raise HTTPException(400, "request body must be valid JSON") from None
        if not isinstance(body, dict):
            raise HTTPException(400, "request body must be a JSON object")
        name = str(body.get("model") or "").lower()
        engine = by_name.get(name) or by_name.get(public_name(name)) if name else first
        if engine is None:
            raise HTTPException(404, f"this embedder serves {', '.join(e.name for e in engines.values())}, not {body.get('model')}")
        dims = body.get("dimensions")
        if dims is not None and (not isinstance(dims, int) or isinstance(dims, bool) or not 1 <= dims <= engine.dim):
            raise HTTPException(400, f"dimensions must be a whole number from 1 to {engine.dim}")
        fmt = body.get("encoding_format") or "float"
        if fmt not in ("float", "base64"):
            raise HTTPException(400, "encoding_format must be float or base64")
        texts = _inputs(body)
        loop = asyncio.get_running_loop()
        vecs, tokens = await loop.run_in_executor(worker, lambda: (engine.encode(texts), engine.tokens(texts)))
        data = [{"object": "embedding", "index": i, "embedding": _b64(v) if fmt == "base64" else v}
                for i, v in enumerate(_cut(v, dims) for v in vecs)]
        return {"object": "list", "data": data, "model": engine.name, "usage": {"prompt_tokens": tokens, "total_tokens": tokens}}

    return app


def serve(host: str, port: int, models: list[str], revision: str | None, log_level: str) -> None:
    import uvicorn

    logging.basicConfig(level=log_level.upper())
    key = os.environ.get("MERITORDER_EMBEDDER_KEY") or None
    require_key("embedder", host, key, "MERITORDER_EMBEDDER_KEY")  # before a model loads: a refusal is immediate
    engines: dict[str, Engine] = {}
    for repo in models:
        at = revision_for(repo, revision if len(models) == 1 else None)  # the default model at its pinned commit
        log.info("loading %s%s", repo, f" at {at}" if at else "")
        e = Model2Vec(repo, at)
        engines[e.name] = e
        log.info("serving %s (%d dimensions)", e.name, e.dim)
    uvicorn.run(create_app(engines, key), host=host, port=port, log_level=log_level.lower())
