"""OCR providers behind ``/v1/ocr`` (decision 88): each one's request, and its reply as the gateway's one OCR reply.

The reply is always Mistral's OCR response (``pages[]`` with ``markdown``, ``dimensions``, ``blocks``, ``tables``,
``header``/``footer``, ``confidence_scores``, ``images``; ``usage_info``), whichever provider read the document, with
two additions for every provider:

* ``bbox`` on every block, word and image: ``[x0, y0, x1, y1]`` from 0 to 1 of the page's width and height, top left
  first. Mistral's own pixel fields (``top_left_x``, ...) are there too, computed from the page's ``dimensions``;
* ``words`` on a page, when asked for (``include_words``): each word's ``text``, ``confidence`` and ``bbox``.

Providers:

* ``mistral``: Mistral's OCR API (Mistral's own, and its models in Microsoft Foundry): the request as it is.
* ``azure-di``: Azure Document Intelligence (``prebuilt-read``, ``prebuilt-layout``, and custom models), through a
  Foundry or Document Intelligence resource: an analysis to start, then its result to poll. Paragraphs become blocks
  (with their roles as block types on layout), tables tables, words words, page headers and footers ``header`` and
  ``footer``.
* ``vision``: any chat model that reads images or PDFs (Gemini, Claude, GPT, a self-hosted OCR model such as olmOCR or
  dots.ocr on vLLM), asked to write the document out as markdown, page by page. Text only: no boxes, no confidence.

What each can do is declared in capabilities.py; a model can say otherwise (``features`` in its config).
"""

from __future__ import annotations

import asyncio
import base64
import re
import time
from typing import Any
from urllib.parse import quote

from .backends import BackendError
from .media import MediaError, with_options

DEFAULT_DPI = 200  # Mistral's pixel coordinates are at the page's dpi; a page measured in inches gets 200
DI_API_VERSION = "2024-11-30"
DI_POLL_SECONDS = 1.0
VISION_PROMPT = ("You are an OCR engine. Write out all the text of this document exactly as it appears, as Markdown: headings "
                 "as headings, lists as lists, tables as Markdown tables. Don't describe, summarize, translate or correct "
                 "anything. Before each page's text, write a line containing only <!-- page N -->, N counting from 1.")
_PAGE_MARK = re.compile(r"^\s*<!--\s*page\s+(\d+)\s*-->\s*$", re.I | re.M)


def dialect(backend, route=None) -> str:
    """Which OCR provider a backend is, by its API and address."""
    url = (getattr(backend.cfg, "base_url", None) or "").lower()
    if "documentintelligence" in url or "formrecognizer" in url:
        return "azure-di-layout" if route is not None and "layout" in route.model else "azure-di"
    if hasattr(backend, "ocr") and backend.format == "openai" and getattr(backend.cfg, "api", "chat") == "chat" and \
            (backend.kind == "mock" or "mistral" in url):
        return "mistral"
    return "vision"


def features(model, backend, route) -> set[str]:
    """What this route can do (capabilities.py): the model's own list when it has one, else its provider's."""
    from .capabilities import can

    return can("ocr", model, backend, route)


def asked(body: dict) -> set[str]:
    """The features a request asks for."""
    want: set[str] = set()
    if body.get("pages") not in (None, "", []):
        want.add("pages")
    if body.get("include_blocks"):
        want.add("blocks")
    if body.get("include_words"):
        want.add("words")
    granularity = body.get("confidence_scores_granularity")
    if granularity == "word":
        want.add("word_confidence")
    elif granularity in ("page", "block"):
        want.add("confidence")
    if body.get("table_format"):
        want.add("tables")
    if body.get("extract_header") or body.get("extract_footer"):
        want.add("header_footer")
    if body.get("include_image_base64") or body.get("image_limit") is not None or body.get("image_min_size") is not None:
        want.add("images")
    if body.get("bbox_annotation_format") or body.get("document_annotation_format") or body.get("document_annotation_prompt"):
        want.add("annotations")
    return want


# ------------------------------------------------------------------------------------------------ coordinates

def _norm(v: float, size: float) -> float:
    return round(min(1.0, max(0.0, v / size)), 5) if size else 0.0


def add_bboxes(resp: dict) -> dict:
    """``bbox`` (0 to 1) on every block and image of a Mistral-shaped reply, from its pixel fields and page size."""
    for page in resp.get("pages") or []:
        dims = page.get("dimensions") or {}
        w, h = float(dims.get("width") or 0), float(dims.get("height") or 0)
        for item in [*(page.get("blocks") or []), *(page.get("images") or [])]:
            if isinstance(item, dict) and item.get("top_left_x") is not None and "bbox" not in item:
                item["bbox"] = [_norm(item["top_left_x"], w), _norm(item["top_left_y"], h), _norm(item["bottom_right_x"], w),
                                _norm(item["bottom_right_y"], h)]
    return resp


def _from_polygon(polygon: list, w: float, h: float, dpi: float) -> dict:
    """A polygon in the page's unit (inches, or pixels) as Mistral's pixel corners and the 0-to-1 ``bbox``."""
    xs, ys = polygon[0::2] or [0], polygon[1::2] or [0]
    x0, y0, x1, y1 = min(xs), min(ys), max(xs), max(ys)
    return {"top_left_x": round(x0 * dpi), "top_left_y": round(y0 * dpi), "bottom_right_x": round(x1 * dpi),
            "bottom_right_y": round(y1 * dpi), "bbox": [_norm(x0, w), _norm(y0, h), _norm(x1, w), _norm(y1, h)]}


# ------------------------------------------------------------------------------------------------ Mistral

def mistral_document(body: dict) -> dict:
    """The request's document as Mistral takes it. Mistral reads an ``image_url`` only as an image (422 otherwise), so a
    PDF sent inline as one, or with an image's media type, goes as a ``document_url`` that says it's a PDF."""
    from .ocr import _decoded, document_url, is_pdf

    doc = body.get("document") or {}
    url = document_url(body)
    decoded = _decoded(url)
    if decoded is None or not is_pdf(*decoded):
        return doc
    if doc.get("type") == "document_url" and decoded[0] == "application/pdf":
        return doc
    if decoded[0] != "application/pdf":
        url = f"data:application/pdf;base64,{base64.b64encode(decoded[1]).decode()}"
    return {"type": "document_url", "document_url": url}


async def mistral(backend, route, body: dict) -> tuple[dict, dict]:
    """(the reply, usage for pricing: pages)."""
    req = {k: v for k, v in body.items() if k not in ("include_words", "provider_options")}
    req["document"] = mistral_document(body)
    resp = await backend.ocr(with_options(body.get("provider_options") or {}, {**req, "model": route.model}))
    data = add_bboxes(dict(resp.body or {}))
    return data, {}


# ------------------------------------------------------------------------------------------------ Azure Document Intelligence

_ROLES = {"title": "title", "sectionHeading": "title", "pageHeader": "header", "pageFooter": "footer", "pageNumber": "footer",
          "footnote": "text"}


# Document Intelligence's add-ons (``features``), by what Microsoft's add-on capabilities page says of each (read
# 7 December 2026): these three are free; high resolution, formulas, font styles and query fields are charged per page
# on top of the model's price. A name that isn't known to be free is taken as charged.
DI_FREE_ADDONS = {"barcodes", "languages", "keyValuePairs"}


def di_priced_addons(body: dict) -> list[str]:
    """The add-ons a request's provider_options turn on that Document Intelligence charges for, by name: ``features``
    (a list, or names separated by commas) less the free ones, and ``queryFields`` when fields to query are given."""
    opts = body.get("provider_options")
    if not isinstance(opts, dict):
        return []
    raw = opts.get("features")
    names = [str(x) for x in raw] if isinstance(raw, list) else str(raw).split(",") if raw not in (None, "") else []
    if opts.get("queryFields") not in (None, "", []):
        names.append("queryFields")
    return sorted({n.strip() for n in names if n.strip()} - DI_FREE_ADDONS)


def _di_pages(body: dict) -> str | None:
    """The request's pages (from 0) as Document Intelligence's (from 1): "1-3,8"."""
    from .ocr import page_list

    pages = page_list(body)
    return ",".join(str(p + 1) for p in pages) if pages else None


def di_request(body: dict, route_model: str, layout: bool) -> tuple[str, dict]:
    from .ocr import _decoded, document_url

    url = document_url(body)
    decoded = _decoded(url)
    source = {"base64Source": base64.b64encode(decoded[1]).decode()} if decoded else {"urlSource": url}
    params = [f"api-version={DI_API_VERSION}"]
    if layout:
        params.append("outputContentFormat=markdown")
    if (pages := _di_pages(body)):
        params.append(f"pages={pages}")
    extra = dict(body.get("provider_options") or {})
    for k in ("features", "locale", "queryFields"):  # query parameters, when given in provider_options
        if k in extra:
            v = extra.pop(k)
            # Encoded, so a value is one parameter's value and can't add another (pages, the API version).
            params.append(f"{k}={quote(','.join(str(x) for x in v) if isinstance(v, list) else str(v), safe=',')}")
    return f"documentModels/{route_model}:analyze?{'&'.join(params)}", with_options(extra, source)


def _cells_table(table: dict, fmt: str) -> str:
    rows: dict[int, dict[int, str]] = {}
    for c in table.get("cells") or []:
        rows.setdefault(int(c.get("rowIndex") or 0), {})[int(c.get("columnIndex") or 0)] = str(c.get("content") or "")
    ncol = int(table.get("columnCount") or (max((max(r) for r in rows.values()), default=-1) + 1))
    grid = [[rows.get(r, {}).get(c, "") for c in range(ncol)] for r in range(int(table.get("rowCount") or len(rows)))]
    if fmt == "html":
        return "<table>" + "".join("<tr>" + "".join(f"<td>{x}</td>" for x in row) + "</tr>" for row in grid) + "</table>"
    if not grid:
        return ""
    lines = ["| " + " | ".join(grid[0]) + " |", "|" + "---|" * ncol]
    lines += ["| " + " | ".join(row) + " |" for row in grid[1:]]
    return "\n".join(lines)


def from_di(result: dict, body: dict, model: str) -> dict:
    """Document Intelligence's analyzeResult as Mistral's OCR reply."""
    content = str(result.get("content") or "")
    out_pages = []
    paragraphs = result.get("paragraphs") or []
    tables = result.get("tables") or []
    figures = result.get("figures") or []
    want_words = bool(body.get("include_words"))
    granularity = body.get("confidence_scores_granularity")
    for p in result.get("pages") or []:
        number = int(p.get("pageNumber") or 1)
        w, h = float(p.get("width") or 0), float(p.get("height") or 0)
        dpi = DEFAULT_DPI if p.get("unit") == "inch" else 1
        spans = p.get("spans") or []
        start = min((s["offset"] for s in spans), default=0)
        end = max((s["offset"] + s["length"] for s in spans), default=len(content))
        page: dict[str, Any] = {"index": number - 1, "markdown": content[start:end].strip(), "images": [], "tables": [], "hyperlinks": [],
                                "header": None, "footer": None,
                                "dimensions": {"dpi": DEFAULT_DPI if dpi != 1 else 96, "height": round(h * dpi), "width": round(w * dpi)}}
        words = [wd for wd in p.get("words") or [] if isinstance(wd, dict)]
        if body.get("include_blocks"):
            blocks = []
            for para in paragraphs:
                region = next((r for r in para.get("boundingRegions") or [] if r.get("pageNumber") == number), None)
                if region:
                    blocks.append({"type": _ROLES.get(para.get("role") or "", "text"), "content": para.get("content") or "",
                                   **_from_polygon(region.get("polygon") or [], w, h, dpi)})
            for i, t in enumerate(tables):
                region = next((r for r in t.get("boundingRegions") or [] if r.get("pageNumber") == number), None)
                if region:
                    blocks.append({"type": "table", "content": _cells_table(t, "markdown"), "table_id": f"tbl-{i}",
                                   **_from_polygon(region.get("polygon") or [], w, h, dpi)})
            for i, f in enumerate(figures):
                region = next((r for r in f.get("boundingRegions") or [] if r.get("pageNumber") == number), None)
                if region:
                    blocks.append({"type": "image", "content": "", "image_id": f.get("id") or f"fig-{i}",
                                   **_from_polygon(region.get("polygon") or [], w, h, dpi)})
            blocks.sort(key=lambda b: (b["top_left_y"], b["top_left_x"]))
            page["blocks"] = blocks
        if body.get("table_format"):
            page["tables"] = [{"id": f"tbl-{i}", "content": _cells_table(t, body["table_format"]), "format": body["table_format"]}
                              for i, t in enumerate(tables) if any(r.get("pageNumber") == number for r in t.get("boundingRegions") or [])]
        if body.get("extract_header") or body.get("extract_footer"):
            for para in paragraphs:
                if any(r.get("pageNumber") == number for r in para.get("boundingRegions") or []):
                    role = _ROLES.get(para.get("role") or "")
                    if role == "header" and body.get("extract_header"):
                        page["header"] = (page["header"] + "\n" if page["header"] else "") + str(para.get("content") or "")
                    elif role == "footer" and body.get("extract_footer"):
                        page["footer"] = (page["footer"] + "\n" if page["footer"] else "") + str(para.get("content") or "")
        if want_words:
            page["words"] = [{"text": wd.get("content") or "", "confidence": wd.get("confidence"),
                              **_from_polygon(wd.get("polygon") or [], w, h, dpi)} for wd in words]
        if granularity and words:
            scores = [float(wd.get("confidence") or 0) for wd in words]
            conf: dict[str, Any] = {"average_page_confidence_score": round(sum(scores) / len(scores), 4),
                                    "minimum_page_confidence_score": round(min(scores), 4)}
            if granularity == "word":
                conf["word_confidence_scores"] = [{"text": wd.get("content") or "", "confidence": wd.get("confidence"),
                                                   "start_index": int((wd.get("span") or {}).get("offset", start)) - start} for wd in words]
            page["confidence_scores"] = conf
        out_pages.append(page)
    return {"pages": out_pages, "model": model, "document_annotation": None,
            "usage_info": {"pages_processed": len(out_pages), "doc_size_bytes": None}}


async def azure_di(backend, route, body: dict) -> tuple[dict, dict]:
    path, req = di_request(body, route.model, layout="layout" in route.model)
    started = await backend.post_media(path, req)
    op = started.headers.get("operation-location")
    if not op:
        raise MediaError(502, "the provider didn't say where to find the analysis")
    deadline = time.monotonic() + float(getattr(backend.cfg, "timeout_seconds", 600) or 600)
    while True:
        r = await backend.get_media(op)
        status = (r.body or {}).get("status")
        if status == "succeeded":
            return from_di((r.body or {}).get("analyzeResult") or {}, body, route.model), {}
        if status == "failed":
            err = ((r.body or {}).get("error") or {}).get("message") or "the analysis failed"
            raise BackendError(422, f"{backend.name}: {err}")
        if time.monotonic() > deadline:
            raise BackendError(504, f"{backend.name}: the analysis didn't finish in time", retryable=True)
        await asyncio.sleep(DI_POLL_SECONDS)


# ------------------------------------------------------------------------------------------------ a vision chat model

def vision_request(body: dict, fmt: str, prompt: str, model: str, max_tokens: int | None = None, max_tokens_field: str = "max_tokens") -> dict:
    """The chat request that asks a model to write the document out. ``max_tokens``: the most the model can write (its
    own maximum, never a smaller number of the gateway's); None on OpenAI's format leaves it out, which is the
    provider's own maximum."""
    from .ocr import _decoded, document_url
    from .ocr import is_pdf as pdf_bytes

    url = document_url(body)
    decoded = _decoded(url)
    if decoded is None:
        raise MediaError(400, "this model reads a document only from the request itself: send the file (a data URI, or an upload)")
    mime, data = decoded
    is_pdf = pdf_bytes(mime, data)  # by its bytes: a PDF sent as an image_url, or called an image, is still sent as a PDF
    mime = "application/pdf" if is_pdf else mime or "image/png"
    b64 = base64.b64encode(data).decode()
    if not is_pdf and not mime.startswith("image/"):
        raise MediaError(400, f"this model reads PDFs and images, not {mime}")
    if fmt == "anthropic":
        part = ({"type": "document", "source": {"type": "base64", "media_type": "application/pdf", "data": b64}} if is_pdf
                else {"type": "image", "source": {"type": "base64", "media_type": mime, "data": b64}})
        return {"model": model, "max_tokens": max_tokens, "system": prompt,
                "messages": [{"role": "user", "content": [part, {"type": "text", "text": "Transcribe this document."}]}]}
    part = ({"type": "file", "file": {"filename": "document.pdf", "file_data": f"data:application/pdf;base64,{b64}"}} if is_pdf
            else {"type": "image_url", "image_url": {"url": f"data:{mime};base64,{b64}"}})
    return {"model": model, **({max_tokens_field: max_tokens} if max_tokens else {}),
            "messages": [{"role": "system", "content": prompt},
                         {"role": "user", "content": [part, {"type": "text", "text": "Transcribe this document."}]}]}


def split_pages(text: str) -> list[str]:
    """The model's markdown, split at its page markers (all of it as one page when it wrote none)."""
    marks = list(_PAGE_MARK.finditer(text))
    if not marks:
        return [text.strip()]
    return [text[m.end(): (marks[i + 1].start() if i + 1 < len(marks) else len(text))].strip() for i, m in enumerate(marks)]


def _reply_text(body: dict, fmt: str) -> tuple[str, int, int, bool]:
    """(the text, tokens in, tokens out, whether the model stopped because it reached its output limit)."""
    if fmt == "anthropic":
        text = "".join(b.get("text") or "" for b in body.get("content") or [] if isinstance(b, dict) and b.get("type") == "text")
        u = body.get("usage") or {}
        return text, int(u.get("input_tokens") or 0) + int(u.get("cache_read_input_tokens") or 0), int(u.get("output_tokens") or 0), \
            body.get("stop_reason") == "max_tokens"
    choice = (body.get("choices") or [{}])[0]
    content = (choice.get("message") or {}).get("content") or ""
    u = body.get("usage") or {}
    return str(content), int(u.get("prompt_tokens") or 0), int(u.get("completion_tokens") or 0), choice.get("finish_reason") == "length"


async def vision(backend, route, body: dict, prompt: str | None = None, max_output: int | None = None,
                 default_max_output: int | None = None) -> tuple[dict, dict]:
    """``max_output``: the model's own output limit, when it's known. Anthropic's API needs a limit, so a model whose
    limit isn't known gets ``default_max_output`` there (the configuration's ``default_max_tokens``). A reply that
    stops at the limit is marked ``cut_off`` in the usage: the text ends before the document does."""
    fmt = backend.format
    limit = max_output or (default_max_output if fmt == "anthropic" else None)
    req = vision_request(body, fmt, prompt or VISION_PROMPT, route.model, limit, getattr(backend.cfg, "max_tokens_field", None) or "max_tokens")
    resp = await backend.send(with_options(body.get("provider_options") or {}, req), False, {})
    text, tin, tout, cut_off = _reply_text(resp.body or {}, fmt)
    if not text.strip() and not cut_off:
        raise MediaError(502, "the model wrote nothing")
    pages = [{"index": i, "markdown": md, "images": [], "tables": [], "hyperlinks": [], "header": None, "footer": None, "dimensions": None}
             for i, md in enumerate(split_pages(text))]
    return {"pages": pages, "model": route.model, "document_annotation": None,
            "usage_info": {"pages_processed": len(pages), "doc_size_bytes": None}}, \
        {"input_tokens": tin, "output_tokens": tout, **({"cut_off": True} if cut_off else {})}


async def send(backend, route, body: dict, prompt: str | None = None, max_output: int | None = None,
               default_max_output: int | None = None) -> tuple[dict, dict]:
    d = dialect(backend, route)
    if d == "mistral":
        return await mistral(backend, route, body)
    if d.startswith("azure-di"):
        return await azure_di(backend, route, body)
    return await vision(backend, route, body, prompt, max_output, default_max_output)
