"""Rerank: ``POST /v1/rerank`` and ``POST /v2/rerank`` (decision 86, docs/guides/routing.md#text-to-speech-images-and-rerank).

The rerank API most clients speak (Cohere's v2, which Jina, vLLM, OpenRouter and LiteLLM share): ``model``, ``query``,
``documents`` (strings, or ``{"text": ...}``), ``top_n``, ``return_documents``, ``max_tokens_per_doc``. The reply is
``results``, each a document's ``index`` and ``relevance_score``, most relevant first, with ``document`` when asked
for, and ``usage``. A document is its text: Cohere's v1 structured documents (other keys beside ``text``, chosen with
``rank_fields``) aren't in the v2 API the gateway sends, so they're refused by name rather than dropped. Behind it:

* the Cohere shape: Cohere's own API (``/v2/rerank``), OpenRouter, Jina, a self-hosted vLLM server, Cohere's models in
  Microsoft Foundry (``/rerank`` under the base URL). Text Embeddings Inference's own ``/rerank`` is another shape
  (``texts`` in, a bare list with ``score`` out) and isn't spoken;
* Voyage AI's (MongoDB's), which names ``top_n`` ``top_k`` and answers ``data`` for ``results``.

Priced by the cost the provider reports (OpenRouter), else per search (Cohere's per-search models: one search per 100
documents, a long document counting as one for each 500 tokens of it), else by token. The most a request can cost is
known before sending: the documents' length bounds the tokens and the searches.
"""

from __future__ import annotations

import json
import math
import uuid

from fastapi.responses import JSONResponse

from .media import Job, MediaError, Outcome, reserved_fields, with_options

FIELDS = {"model", "query", "documents", "top_n", "return_documents", "max_tokens_per_doc", "provider_options"}
MAX_DOCUMENTS = 1000  # Cohere's own limit
DOCUMENTS_PER_SEARCH = 100  # Cohere bills a search for each 100 documents
# Cohere counts a document longer than 500 tokens (the query's included) as one document for each chunk of that size.
CHUNK_TOKENS = 500
MIN_CHUNK_TOKENS = 50  # the least of a chunk taken as left for the document, under a long query
CHARS_PER_TOKEN = 3  # the fewest characters a token holds, near enough: the worst case
# What provider_options can't set (decision 88): the standard fields, and what providers call them.
RESERVED = reserved_fields(FIELDS, top_k="top_n", texts="documents", rank_fields="", stream="")


def dialect(backend) -> str:
    url = (getattr(backend.cfg, "base_url", None) or "").lower()
    if "voyageai.com" in url:
        return "voyage"
    return "cohere-api" if "api.cohere.com" in url or "api.cohere.ai" in url else "cohere"


def serves(backend) -> bool:
    return hasattr(backend, "post_media") and backend.format == "openai" and backend.kind in ("api", "mock", "self_hosted") \
        and getattr(backend.cfg, "api", "chat") != "gemini"


def check(body: dict) -> list[str]:
    """The request's documents as text, after checking the request."""
    if "rank_fields" in body:
        raise MediaError(400, "'rank_fields' (Cohere's v1 option for structured documents) isn't supported: a document is its "
                              "text, so put what should be ranked in each document's text")
    unknown = sorted(set(body) - FIELDS)
    if unknown:
        raise MediaError(400, f"unknown field{'s' if len(unknown) > 1 else ''}: {', '.join(unknown)} (the rerank API's fields only)")
    if not isinstance(body.get("query"), str) or not body["query"].strip():
        raise MediaError(400, "'query' is required: what the documents are ranked against")
    docs = body.get("documents")
    if not isinstance(docs, list) or not docs:
        raise MediaError(400, "'documents' is required: a list of strings (or {\"text\": ...})")
    if len(docs) > MAX_DOCUMENTS:
        raise MediaError(400, f"'documents' has {len(docs):,}; the most is {MAX_DOCUMENTS:,}")
    texts = []
    for d in docs:
        if isinstance(d, dict) and isinstance(d.get("text"), str):
            if len(d) > 1:  # sent on, only the text would be ranked: refused rather than dropped
                other = ", ".join(sorted(repr(k) for k in d if k != "text"))
                raise MediaError(400, f"a document takes only 'text' (found {other}): put what should be ranked in its text")
            texts.append(d["text"])
        elif isinstance(d, str):
            texts.append(d)
        else:
            raise MediaError(400, "each document must be a string or {\"text\": \"...\"}")
    top_n = body.get("top_n")
    if top_n is not None and (not isinstance(top_n, int) or isinstance(top_n, bool) or top_n < 1):
        raise MediaError(400, "'top_n' must be a whole number from 1")
    return texts


def upstream(body: dict, texts: list[str], model: str, d: str) -> tuple[str, dict]:
    if d == "voyage":
        out = {"model": model, "query": body["query"], "documents": texts, "return_documents": False}
        if body.get("top_n"):
            out["top_k"] = body["top_n"]
        return "rerank", out
    out = {"model": model, "query": body["query"], "documents": texts}
    for k in ("top_n", "max_tokens_per_doc"):
        if body.get(k) is not None:
            out[k] = body[k]
    return ("v2/rerank" if d == "cohere-api" else "rerank"), out


def normalize(resp: dict, d: str, texts: list[str], want_documents: bool, model: str) -> dict:
    rows = resp.get("data") if d == "voyage" else resp.get("results")
    if not isinstance(rows, list):
        raise MediaError(502, "the reply had no results")
    results = []
    for r in rows:
        i = r.get("index")
        if not isinstance(i, int) or not 0 <= i < len(texts):
            raise MediaError(502, "the reply named a document that wasn't sent")
        item = {"index": i, "relevance_score": float(r.get("relevance_score") or 0.0)}
        if want_documents:
            item["document"] = {"text": texts[i]}
        results.append(item)
    results.sort(key=lambda x: -x["relevance_score"])
    usage = dict(resp.get("usage") or {})
    billed = (resp.get("meta") or {}).get("billed_units") or {}
    if billed.get("search_units") is not None:
        usage["search_units"] = billed["search_units"]
    return {"id": str(resp.get("id") or f"rerank-{uuid.uuid4().hex[:16]}"), "model": model, "results": results, "usage": usage}


def searches_bound(query: str, texts: list[str], per_doc: int | None = None) -> int:
    """The most searches Cohere can bill for a request: one for each 100 documents, where a document longer than a chunk
    (500 tokens, less the query's) counts once for each chunk of it. ``per_doc``: the request's max_tokens_per_doc,
    which cuts a document before it's chunked."""
    room = max(MIN_CHUNK_TOKENS, CHUNK_TOKENS - math.ceil(len(query) / CHARS_PER_TOKEN))
    chunks = 0
    for t in texts:
        tokens = math.ceil(len(t) / CHARS_PER_TOKEN)
        if per_doc is not None:
            tokens = min(tokens, per_doc)
        chunks += max(1, math.ceil(tokens / room))
    return math.ceil(chunks / DOCUMENTS_PER_SEARCH)


def cost_of(price, usage: dict, documents: int) -> float:
    if isinstance(usage.get("cost"), (int, float)):
        return float(usage["cost"])
    if price.per_query is not None:
        searches = usage.get("search_units") or math.ceil(documents / DOCUMENTS_PER_SEARCH)
        return float(searches) * price.per_query
    return int(usage.get("total_tokens") or 0) * price.input / 1e6


async def build(gw, request, headers: dict, team) -> Job:
    try:
        body = json.loads(await request.body())
    except (json.JSONDecodeError, UnicodeDecodeError):
        raise MediaError(400, "request body must be valid JSON")
    if not isinstance(body, dict):
        raise MediaError(400, "request body must be a JSON object")
    texts = check(body)
    from .media import take_provider_options

    extra = take_provider_options(body, RESERVED)
    tags: dict = {"provider_options": "1"} if extra else {}
    if team.screening.secrets != "off":  # a key in a document isn't sent on either
        redacted, found = gw.redact_secrets({"input": [body["query"], *texts]}, team)
        body["query"], texts, tags = redacted["input"][0], list(redacted["input"][1:]), {**tags, **found}
    want_documents = bool(body.get("return_documents"))
    requested = str(body.get("model") or "rerank")
    served: dict = {}  # the model's name, once known (on_model)
    per_doc = body.get("max_tokens_per_doc")
    per_doc = per_doc if isinstance(per_doc, int) and not isinstance(per_doc, bool) and per_doc > 0 else None
    tokens_bound = len(texts) * len(body["query"]) / CHARS_PER_TOKEN + sum(
        min(len(t) / CHARS_PER_TOKEN, per_doc) if per_doc is not None else len(t) / CHARS_PER_TOKEN for t in texts)
    searches = searches_bound(body["query"], texts, per_doc)

    async def send(backend, route):
        d = dialect(backend)
        path, req = upstream(body, texts, route.model, d)
        # Voyage cuts a document that's too long rather than refuse it, unless the caller's own option says otherwise.
        return await backend.post_media(path, with_options({**({"truncation": True} if d == "voyage" else {}), **extra}, req))

    def settle(backend, route, answer) -> Outcome:
        if not isinstance(answer.body, dict):
            raise MediaError(502, "the reply wasn't JSON")
        out = normalize(answer.body, dialect(backend), texts, want_documents, served.get("name") or route.model)
        cost = cost_of(route.cost_price(), out["usage"], len(texts))
        if isinstance(out["usage"].get("cost"), (int, float)):
            cost *= backend.cfg.fee_factor
        return Outcome(reply=JSONResponse(out), cost=cost, units=len(texts), input_tokens=int(out["usage"].get("total_tokens") or 0),
                       cacheable=out)

    def worst(route) -> float:
        p = route.cost_price()
        if p.per_query is not None:
            return searches * p.per_query + tokens_bound * p.input / 1e6
        return tokens_bound * p.input / 1e6

    from .capabilities import asked

    return Job(kind="rerank", requested=requested, serves=serves, send=send, settle=settle, worst=worst, asks=asked("rerank", body),
               cache_body={**{k: v for k, v in body.items() if k != "model"}, "documents": texts, "provider_options": extra},
               replay=lambda c: JSONResponse(c),
               tags=tags, on_model=lambda m: served.update(name=m.name))
