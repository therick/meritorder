"""Document OCR: ``POST /v1/ocr`` (decision 77, docs/guides/routing.md#ocr).

The request and the reply are Mistral's OCR API's (``OCRRequest`` and ``OCRResponse`` in its OpenAPI spec, read 25 November
2026), so Mistral's SDK and LiteLLM's ``ocr()`` work unchanged. Two additions:

* a multipart upload (``-F file=@scan.pdf -F model=ocr``), sent on as a base64 data URI, for clients that don't speak the API;
* ``text`` in the reply, every page's markdown joined, and ``Accept: text/markdown`` for the text alone.

The rest of the detail a model gives is Mistral's own options: ``include_blocks`` (paragraph boxes), ``confidence_scores_granularity``,
``table_format``, ``extract_header``/``extract_footer``, ``include_image_base64``, and the annotation formats (structured output
read from the page, priced higher).

Priced per page (``Price.per_page``, ``per_annotated_page``). The pages a request will read are counted before it's sent
where that's possible (a PDF or image sent inline, or ``pages``), so the per-request cost limit applies; what the provider
says it processed is what's charged. A document given by URL is passed to the provider as it is: the gateway never fetches
it (a caller could otherwise make the gateway reach addresses only it can).
"""

from __future__ import annotations

import base64
import binascii
import json
import re
import struct
import zlib
from typing import Any

MAX_PAGES = 1000  # Mistral's limit for one request: the worst case for a document whose pages can't be counted
# The fields of Mistral's OCRRequest; anything else is refused, so a typo isn't silently ignored.
FIELDS = {"model", "id", "document", "pages", "include_image_base64", "image_limit", "image_min_size", "bbox_annotation_format",
          "document_annotation_format", "document_annotation_prompt", "table_format", "extract_header", "extract_footer",
          "include_blocks", "confidence_scores_granularity",
          "include_words", "provider_options"}  # the gateway's own (decision 88): word boxes, and a provider's options as they are
# What provider_options can't set (decision 88): the standard fields (the document, the pages, the annotation formats,
# which are priced), what Document Intelligence calls the document, and what the gateway writes for a chat model that
# reads the document (its model, its instructions, how much it may write).
RESERVED = {**{f: f for f in FIELDS if f != "provider_options"}, "base64Source": "document", "urlSource": "document",
            "outputContentFormat": "", "messages": "document", "system": "", "contents": "document", "max_tokens": "",
            "max_completion_tokens": "", "max_output_tokens": "", "n": "", "stream": "", "tools": ""}
_BOOLS = ("include_image_base64", "extract_header", "extract_footer", "include_blocks", "include_words")
_INTS = ("image_limit", "image_min_size")
_JSON = ("bbox_annotation_format", "document_annotation_format", "provider_options")
_DATA_URI = re.compile(r"^data:([\w.+-]+/[\w.+-]+)?(?:;[\w-]+=[^;,]*)*;base64,", re.I)
# What the bytes of an uploaded file say it is, when the upload doesn't.
_MAGIC = ((b"%PDF", "application/pdf"), (b"\x89PNG", "image/png"), (b"\xff\xd8\xff", "image/jpeg"), (b"GIF8", "image/gif"),
          (b"RIFF", "image/webp"), (b"II*\x00", "image/tiff"), (b"MM\x00*", "image/tiff"), (b"BM", "image/bmp"))
_ZIP = b"PK\x03\x04"  # docx, pptx and xlsx are zip files
_OFFICE = {"word/": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
           "ppt/": "application/vnd.openxmlformats-officedocument.presentationml.presentation"}


class OcrError(Exception):
    def __init__(self, status: int, message: str, kind: str = "invalid_request_error"):
        super().__init__(message)
        self.status, self.message, self.kind = status, message, kind


def sniff(data: bytes, declared: str | None = None) -> str:
    """A file's media type: the upload's own unless it's missing or generic, else from its first bytes."""
    if declared and declared not in ("application/octet-stream", "binary/octet-stream"):
        return declared
    for magic, mime in _MAGIC:
        if data.startswith(magic):
            return mime
    if data.startswith(_ZIP):
        head = data[:4096]
        return next((m for marker, m in _OFFICE.items() if marker.encode() in head), "application/octet-stream")
    return declared or "application/octet-stream"


def document_for(data: bytes, mime: str) -> dict:
    """An uploaded file as the document Mistral's API takes: an image or a document, as a data URI."""
    uri = f"data:{mime};base64,{base64.b64encode(data).decode()}"
    if mime.startswith("image/"):
        return {"type": "image_url", "image_url": uri}
    return {"type": "document_url", "document_url": uri}


def _form_value(name: str, value: str) -> Any:
    if name in _BOOLS:
        return value.strip().lower() in ("1", "true", "yes", "on")
    if name in _INTS:
        try:
            return int(value)
        except ValueError:
            raise OcrError(400, f"'{name}' must be a whole number")
    if name in _JSON or (name == "pages" and value.strip().startswith("[")):
        try:
            return json.loads(value)
        except json.JSONDecodeError:
            raise OcrError(400, f"'{name}' must be JSON")
    return value


async def read_request(request) -> dict:
    """The request's body: JSON (Mistral's API), or a multipart form with the file in ``file`` and the other fields as
    form fields (JSON for the annotation formats)."""
    ctype = (request.headers.get("content-type") or "").lower()
    if ctype.startswith("multipart/form-data"):
        try:
            form = await request.form(max_files=1, max_fields=len(FIELDS) + 1, max_part_size=1024 * 1024)
        except Exception as e:  # a malformed form (python-multipart's errors), or too many parts
            raise OcrError(400, f"couldn't read the form: {e}")
        body: dict = {}
        upload = form.get("file")
        for name, value in form.multi_items():
            if name == "file":
                continue
            if name not in FIELDS or name == "document":
                raise OcrError(400, f"unknown form field '{name}'; send the file as 'file'")
            body[name] = _form_value(name, str(value))
        if upload is None or isinstance(upload, str):
            raise OcrError(400, "send the file to read as the form field 'file' (curl -F file=@scan.pdf)")
        data = await upload.read()
        if not data:
            raise OcrError(400, "the uploaded file is empty")
        body["document"] = document_for(data, sniff(data, getattr(upload, "content_type", None)))
        return body
    try:
        body = json.loads(await request.body())
    except (json.JSONDecodeError, UnicodeDecodeError):
        raise OcrError(400, "request body must be valid JSON, or a multipart form with the file as 'file'")
    if not isinstance(body, dict):
        raise OcrError(400, "request body must be a JSON object")
    return body


def validate(body: dict) -> None:
    unknown = sorted(set(body) - FIELDS)
    if unknown:
        raise OcrError(400, f"unknown field{'s' if len(unknown) > 1 else ''}: {', '.join(unknown)} (Mistral's OCR API fields only)")
    doc = body.get("document")
    if not isinstance(doc, dict):
        raise OcrError(400, "'document' is required: {\"type\": \"document_url\", \"document_url\": \"https://… or data:…;base64,…\"} "
                            "or {\"type\": \"image_url\", \"image_url\": …}")
    kind = doc.get("type")
    if kind == "file":
        raise OcrError(400, "a file id belongs to one provider's account; send the file itself (a data URI, or a multipart upload)")
    if kind not in ("document_url", "image_url"):
        raise OcrError(400, "'document.type' must be document_url or image_url")
    url = doc.get(kind)
    if isinstance(url, dict):  # Mistral also takes {"image_url": {"url": …}}
        url = url.get("url")
    if not isinstance(url, str) or not url:
        raise OcrError(400, f"'document.{kind}' must be a URL or a base64 data URI")
    if not (url.startswith(("https://", "http://")) or _DATA_URI.match(url)):
        raise OcrError(400, f"'document.{kind}' must be an http(s) URL or a base64 data URI (data:<type>;base64,…)")
    if body.get("confidence_scores_granularity") not in (None, "page", "word", "block"):
        raise OcrError(400, "'confidence_scores_granularity' must be page, word or block")
    for name in _BOOLS:
        if name in body and not isinstance(body[name], bool):
            raise OcrError(400, f"'{name}' must be true or false")
    from .media import MediaError, check_provider_options

    try:
        check_provider_options(body.get("provider_options"), RESERVED)
    except MediaError as e:
        raise OcrError(e.status, e.message, e.kind)
    page_list(body)  # a malformed `pages` is refused here, not by the provider


def document_url(body: dict) -> str:
    doc = body.get("document") or {}
    url = doc.get(doc.get("type") or "")
    return str(url.get("url") if isinstance(url, dict) else url or "")


def inline(body: dict) -> bool:
    """Whether the document is in the request (a data URI) rather than at a URL the provider fetches."""
    return document_url(body).startswith("data:")


def annotated(body: dict) -> bool:
    """A request asking for annotations (structured output from the page), which providers price higher."""
    return bool(body.get("bbox_annotation_format") or body.get("document_annotation_format"))


def page_list(body: dict) -> list[int] | None:
    """The pages a request asks for (0-based), from a list or Mistral's string form ("0-3,7"); None for all of them."""
    pages = body.get("pages")
    if pages is None or pages == "" or pages == []:
        return None
    out: list[int] = []
    try:
        if isinstance(pages, list):
            out = [int(p) for p in pages]
        elif isinstance(pages, str):
            for part in pages.split(","):
                part = part.strip()
                if "-" in part:
                    a, b = (int(x) for x in part.split("-", 1))
                    if b < a or b - a > MAX_PAGES:
                        raise ValueError
                    out += range(a, b + 1)
                elif part:
                    out.append(int(part))
        else:
            raise ValueError
    except (TypeError, ValueError):
        raise OcrError(400, "'pages' must be a list of page numbers (from 0) or a string like \"0-3,7\"")
    if any(p < 0 for p in out):
        raise OcrError(400, "'pages' are numbered from 0")
    return sorted(set(out))


def _decoded(url: str) -> tuple[str, bytes] | None:
    m = _DATA_URI.match(url)
    if not m:
        return None
    try:
        return (m.group(1) or "").lower(), base64.b64decode(url[m.end():], validate=False)
    except (binascii.Error, ValueError):
        raise OcrError(400, "the document's data URI isn't valid base64")


def is_pdf(mime: str, data: bytes) -> bool:
    """Whether a document sent inline is a PDF: its bytes say so (readers accept the header anywhere in the first 1,024),
    or its data URI does."""
    return b"%PDF" in data[:1024] or mime == "application/pdf"


_PAGE = re.compile(rb"/Type\s*/Page(?![a-zA-Z])")
_NAME_ESCAPE = re.compile(rb"#([0-9A-Fa-f]{2})")  # a PDF name may write any character as #xx: /P#61ge is /Page
_OBJSTM = re.compile(rb"/Type\s*/ObjStm\b")
_STREAM = re.compile(rb"stream\r?\n")
_INFLATE_BUDGET = 64 * 1024 * 1024  # the most object-stream data read to count pages: a compressed bomb stops here


def pdf_pages(data: bytes) -> int | None:
    """How many pages a PDF has, near enough to price it before it's sent: its page objects, including those packed in
    compressed object streams (PDF 1.5 and later). A page rewritten by an incremental update counts twice, so this can be
    high, never low for a well-formed file. None when nothing is found (an encrypted or broken file)."""
    def pages_in(chunk: bytes) -> int:
        if b"#" in chunk:  # names with escaped characters read the same to a PDF reader, so they count the same
            chunk = _NAME_ESCAPE.sub(lambda m: bytes([int(m.group(1), 16)]), chunk)
        return len(_PAGE.findall(chunk))

    count = pages_in(data)
    budget = _INFLATE_BUDGET
    for m in _OBJSTM.finditer(data):
        s = _STREAM.search(data, m.end(), m.end() + 4096)
        end = data.find(b"endstream", s.end()) if s else -1
        if not s or end < 0:
            continue
        try:
            d = zlib.decompressobj()
            out = d.decompress(data[s.end():end], budget)
        except zlib.error:
            continue
        budget -= len(out)
        count += pages_in(out)
        if budget <= 0:
            break
    return count or None


_TIFF_MAX_PAGES = 100_000  # where the walk of a TIFF's page list stops (a list that loops, or a file made to be slow)


def tiff_pages(data: bytes) -> int | None:
    """How many pages (image file directories) a TIFF or BigTIFF holds; None when it can't be read."""
    order = {b"II": "<", b"MM": ">"}.get(data[:2])
    if order is None or len(data) < 8:
        return None
    big = struct.unpack_from(order + "H", data, 2)[0] == 43
    try:
        offset = struct.unpack_from(order + ("Q" if big else "I"), data, 8 if big else 4)[0]
        seen: set[int] = set()
        while offset:
            if offset in seen or len(seen) >= _TIFF_MAX_PAGES:
                return None
            seen.add(offset)
            if big:
                entries = struct.unpack_from(order + "Q", data, offset)[0]
                offset = struct.unpack_from(order + "Q", data, offset + 8 + entries * 20)[0]
            else:
                entries = struct.unpack_from(order + "H", data, offset)[0]
                offset = struct.unpack_from(order + "I", data, offset + 2 + entries * 12)[0]
    except struct.error:  # a directory outside the file
        return None
    return len(seen) or None


def pages_to_read(body: dict) -> int | None:
    """The pages the provider will read, as near as can be told before sending: the ``pages`` asked for, an image's one,
    an inline PDF's count, or a TIFF's. What the file is comes from its own bytes, not from what the request calls it: a
    PDF sent as an ``image_url``, or with an image's media type, is still counted as a PDF. None when it can't be told
    (a document at a URL; an Office file)."""
    asked = page_list(body)
    total = None
    decoded = _decoded(document_url(body))
    if decoded is not None:
        mime, data = decoded
        if is_pdf(mime, data):
            total = pdf_pages(data)
        elif data.startswith((b"II*\x00", b"MM\x00*", b"II+\x00", b"MM\x00+")) or mime == "image/tiff":
            total = tiff_pages(data)
        elif data.startswith(_ZIP):  # an Office file, whatever it's called
            total = None
        elif mime.startswith("image/") or (body.get("document") or {}).get("type") == "image_url":
            total = 1
    if asked is not None:
        return len([p for p in asked if total is None or p < total]) or len(asked)
    return total


def text(resp: dict) -> str:
    """Every page's markdown, in order, separated by a blank line."""
    pages = sorted((p for p in resp.get("pages") or [] if isinstance(p, dict)), key=lambda p: p.get("index") or 0)
    return "\n\n".join(str(p.get("markdown") or "").strip() for p in pages).strip()


def pages_processed(resp: dict, fallback: int | None) -> int:
    """What the provider says it read (``usage_info.pages_processed``), else the pages in the reply, else the estimate."""
    n = (resp.get("usage_info") or {}).get("pages_processed")
    if isinstance(n, int) and n >= 0:
        return n
    return len(resp.get("pages") or []) or (fallback or 0)


def finish(resp: dict, model: str) -> dict:
    """The provider's reply as the gateway's: its model name, and ``text``."""
    return {**resp, "model": model, "text": text(resp)}


INLINE_ONLY = ("/providers/mistral/azure",)  # Mistral's models in Microsoft Foundry read a document only from a data URI
CACHE_MAX_BYTES = 4 * 1024 * 1024  # a reply bigger than this (page images, say) isn't kept in the response cache
# A vision chat model reading a page: about this many tokens in (the page as an image) and out (its text), at most.
VISION_TOKENS_IN = 3000
VISION_TOKENS_OUT = 2500
# The request option each feature answers, for saying which one a model can't do.
OPTION_OF = {"pages": "pages", "urls": "a document at a URL (send the file itself)", "blocks": "include_blocks", "words": "include_words",
             "confidence": "confidence_scores_granularity", "word_confidence": "confidence_scores_granularity=word",
             "tables": "table_format", "header_footer": "extract_header/extract_footer", "images": "include_image_base64",
             "annotations": "annotations"}


def takes_urls(backend_cfg) -> bool:
    """Whether a backend fetches a document from a URL itself. Foundry's Mistral endpoint doesn't: a document at a URL
    isn't sent there (the gateway never fetches it on the caller's behalf)."""
    return not any(part in (backend_cfg.base_url or "") for part in INLINE_ONLY)


def serves_ocr(backend) -> bool:
    """A backend that can read a document: Mistral's OCR API, Azure Document Intelligence, or a chat model."""
    from .ocr_providers import dialect

    if backend.kind not in ("api", "mock", "self_hosted"):
        return False
    d = dialect(backend)
    if d == "mistral":
        return True
    if d.startswith("azure-di"):
        return hasattr(backend, "post_media") and hasattr(backend, "get_media")
    return hasattr(backend, "send") and backend.format in ("openai", "anthropic")


def model_features(model, backends: dict) -> list[str]:
    """What an OCR model can do on any of its live routes, for /v1/capabilities and /v1/routes."""
    from .capabilities import model_features as features

    return features("ocr", model, {n: b for n, b in backends.items() if serves_ocr(b)})


async def build(gw, request, headers: dict, team):
    """``POST /v1/ocr`` as a media Job (media.py): the routes that can do what's asked, the most it can cost, and the
    reply in the one OCR shape, from whichever provider reads it (ocr_providers.py, decision 88)."""
    from fastapi.responses import JSONResponse, Response

    from . import ocr_providers
    from .media import Job, MediaError, Outcome, Spent

    try:
        body = await read_request(request)
        validate(body)
    except OcrError as e:
        raise MediaError(e.status, e.message, e.kind)
    as_text = "text/markdown" in (headers.get("accept") or "") or "text/plain" in (headers.get("accept") or "")
    requested = str(body.get("model") or "ocr")
    annotate = annotated(body)
    estimate = pages_to_read(body)
    want = ocr_providers.asked(body) | (set() if inline(body) else {"urls"})
    addons = ocr_providers.di_priced_addons(body)
    held: dict = {}

    def on_model(model) -> None:
        held["prompt"] = (model.defaults or {}).get("prompt")
        held["max_output"] = getattr(model, "max_output_tokens", None)  # a chat model reading the document may write this much

    def route_ok(model, backend, route) -> str | None:
        can = ocr_providers.features(model, backend, route)
        if "urls" in want and not takes_urls(backend.cfg):
            can = can - {"urls"}
        missing = sorted(want - can)
        if missing == ["urls"]:
            return "it can read a document only from the request itself: send the file (a base64 data URI, or a multipart upload)"
        if missing:
            from .capabilities import not_offered  # noqa: PLC0415 (capabilities imports this package's dialects)

            return not_offered("ocr", missing, model, ocr_providers.dialect(backend, route))
        if ocr_providers.dialect(backend, route).startswith("azure-di"):
            # An add-on Document Intelligence charges for goes only to a route that says what it costs a page.
            unpriced = [a for a in addons if a not in route.cost_price().per_page_addons]
            if unpriced:
                many = len(unpriced) > 1
                return (f"no price for Document Intelligence's add-on{'s' if many else ''} {', '.join(unpriced)}: the provider "
                        f"charges extra for {'them' if many else 'it'}, and this route declares none (price.per_page_addons)")
        return None
    asks = want - {"urls"}  # for naming the models that can, in a refusal

    def addon_price(route) -> float:
        """What the request's priced add-ons add to a page on this route (Document Intelligence only: elsewhere
        ``features`` is another provider's option)."""
        b = gw.backends.get(route.backend)
        if not addons or b is None or not ocr_providers.dialect(b, route).startswith("azure-di"):
            return 0.0
        declared = route.cost_price().per_page_addons
        return sum(declared.get(a, 0.0) for a in addons)

    def worst(route) -> float:
        p = route.cost_price()
        pages = estimate if estimate is not None else MAX_PAGES
        if p.per_page is not None:
            return pages * (p.page(annotate) + addon_price(route))
        return pages * (VISION_TOKENS_IN * p.input + VISION_TOKENS_OUT * p.output) / 1e6

    def reply(data: dict) -> Response:
        if as_text:
            return Response(data.get("text") or "", media_type="text/markdown; charset=utf-8")
        return JSONResponse(data)

    async def send(backend, route):
        return await ocr_providers.send(backend, route, body, held.get("prompt"), max_output=held.get("max_output"),
                                        default_max_output=gw.cfg.default_max_tokens)

    def settle(backend, route, answer) -> Outcome:
        resp, usage = answer
        data = finish(resp, held.get("model") or requested)
        pages = pages_processed(data, estimate)
        p = route.cost_price()
        tin, tout = int(usage.get("input_tokens") or 0), int(usage.get("output_tokens") or 0)
        cost = ((tin * p.input + tout * p.output) / 1e6 if (tin or tout) and p.per_page is None
                else pages * (p.page(annotate) + addon_price(route)))
        if usage.get("cut_off"):
            # A chat model that stopped at its output limit: the text ends mid-document, and returned as it is it would
            # read as the whole of it. Refused, saying how far it got; what the provider charged is on the ledger.
            of = f" of {estimate}" if estimate else ""
            raise Spent(400, f"'{held.get('model') or requested}' reached the most it can write in one reply"
                             f"{' (' + format(tout, ',') + ' tokens)' if tout else ''} on page {len(data.get('pages') or []) or 1}{of}, "
                             "so the rest of the document wasn't read. Send it in parts (fewer pages a file), or use an OCR "
                             "model that reads page by page (/v1/capabilities lists them)", cost, tin, tout)
        cacheable = data if len(str(data)) <= CACHE_MAX_BYTES else None
        return Outcome(reply=reply(data), cost=cost, units=0.0, input_tokens=tin, output_tokens=tout, cacheable=cacheable,
                       headers={"x-meritorder-pages": str(pages), "x-meritorder-ocr-provider": ocr_providers.dialect(backend, route),
                                "x-meritorder-ocr-features": ",".join(sorted(want)) or "text"},
                       ledger={"pages": pages})

    def named(model) -> None:
        on_model(model)
        held["model"] = model.name

    tags = {**({"ocr_annotated": "1"} if annotate else {}), **({"provider_options": "1"} if body.get("provider_options") else {})}
    return Job(kind="ocr", requested=requested, serves=serves_ocr, send=send, settle=settle, worst=worst,
               cache_body={k: v for k, v in body.items() if k != "model"}, replay=reply, tags=tags, on_model=named, route_ok=route_ok, asks=asks,
               why_worst_unknown="" if estimate is not None else
               f"up to {MAX_PAGES:,} pages, since its pages can't be counted before it's read; name the 'pages' to read")


async def serve(gw, request):
    """``POST /v1/ocr``."""
    from . import media

    return await media.serve(gw, request, build)
