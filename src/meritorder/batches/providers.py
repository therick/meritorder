"""Each provider's batch API, behind one interface: submit a job, poll it, read its results, cancel it, delete what's left.

A job holds requests already shaped for the backend (proxy.Gateway.build_upstream: Anthropic Messages or Chat Completions,
or an embeddings request), each with a key (``r<line>``; sent to Anthropic and OpenRouter with the job's id in front,
``BatchAPI.wire_key``) that comes back with its result. Results come back the same way:
an Anthropic message or a Chat Completions reply (embeddings: the embeddings reply), whatever the provider's own format.

Written from the providers' API references as of November 2026 (docs/reference/request-flow.md#batches-work-that-can-wait lists what was followed
and what still needs checking with a real account):

* Anthropic Message Batches (``/v1/messages/batches``): requests inline; models may mix; results as JSON lines.
* OpenAI Batch API (``/v1/files`` then ``/v1/batches``), and Azure OpenAI's global and data-zone batch on its v1 API
  (``/openai/v1/...``): one model (Azure: one batch deployment) a file; output and error files.
* Moonshot's (Kimi), OpenAI's shape with its own window and fewer sampling fields.
* Mistral's (``/v1/files`` then ``/v1/batch/jobs``): one model a job; output and error files. Chat and embeddings.
* xAI's (``/v1/batches``, then its requests added in pieces, results read in pages): models may mix; chat only.
* OpenRouter's (``/v1/batches`` with the requests inline, results on the batch once it's done): one model a batch.
* The Gemini API's batch mode (``models/{model}:batchGenerateContent``, and for embeddings
  ``models/{model}:asyncBatchEmbedContent``, each with an uploaded JSONL file): one model a batch.
* Bedrock batch inference (``CreateModelInvocationJob``): input and output in an S3 bucket the operator gives; Claude only.
* Vertex AI batch prediction (``batchPredictionJobs``): input and output in a Cloud Storage bucket; Gemini and Claude.

The in-process mock backend has one too, so batches work with no keys (its "provider" keeps results in the shared state),
and so do self-hosted GPUs (gpu.py), where the gateway runs the requests itself.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from urllib.parse import quote, urlencode

import httpx

from ..backends.auth import BackendAuthProvider, SigV4Auth
from ..backends.base import Backend, BackendError
from ..config import BatchesConfig
from ..formats import gemini_upstream as gemini
from ..formats.responses_upstream import chat_to_responses_request, responses_to_chat_completion
from ..state import claim as take_key
from ..state import release as let_go
from .buckets import Bucket, GCSBucket, S3Bucket, _AwsSigner, call, json_lines, split_bucket  # noqa: F401 (split_bucket: re-exported)
from .store import ProviderIdTaken

log = logging.getLogger("meritorder.batches")
MB = 1024 * 1024
KEY = re.compile(r"^r\d+$")
# A request's key with its job's id in front (``<job id>-r<line>``): what Anthropic and OpenRouter are sent as custom_id,
# so a provider batch's results say which job made it. Anthropic takes 1 to 64 of [a-zA-Z0-9_-]; a job id is 27.
JOB_KEY = re.compile(r"^([A-Za-z0-9_]+)-(r\d+)$")


@dataclass
class Submitted:
    provider_id: str
    provider: dict = field(default_factory=dict)  # file ids, bucket paths: whatever polling, results and purging need


@dataclass
class Ambiguous:
    """A lookup without a tag found provider jobs that could be this one's, and can't tell which (or whether one is):
    more than one candidate, or one that another of the gateway's unconfirmed jobs could own as well. Never "no job"."""

    ids: list[str]


@dataclass
class Polled:
    ended: bool
    provider_status: str
    counts: dict[str, int] = field(default_factory=dict)  # processing, succeeded, errored, canceled, expired (as far as known)
    provider: dict = field(default_factory=dict)  # merged into the job's provider record (result files, output folders)
    expired: bool = False  # the provider gave up on what hadn't run when the window closed
    failed: str | None = None  # the provider failed the job as a whole (it rejected the input), and why


@dataclass
class Outcome:
    key: str
    status: str  # succeeded, errored, canceled, expired
    body: dict | None = None  # succeeded: the reply, in the backend's format
    code: int = 200  # errored: the status the provider gave the request
    kind: str = ""  # errored: the provider's error type or code
    message: str = ""
    foreign: str = ""  # the result's custom_id names another job (key is then ""): the provider job isn't this job's


def _counts(processing=0, succeeded=0, errored=0, canceled=0, expired=0) -> dict[str, int]:
    return {"processing": int(processing or 0), "succeeded": int(succeeded or 0), "errored": int(errored or 0),
            "canceled": int(canceled or 0), "expired": int(expired or 0)}


def _jsonl(rows: list[dict]) -> bytes:
    return b"".join(json.dumps(r, ensure_ascii=False, separators=(",", ":")).encode() + b"\n" for r in rows)


def _enc(value) -> bytes:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode()


def _dumps(body: dict) -> bytes:
    """A request body as compact JSON. A long list in it (a job's requests) is written an item at a time: one
    ``json.dumps`` call holds the interpreter from start to end, in a thread or not, and an item at a time lets the event
    loop's thread in between."""
    if not any(isinstance(v, list) and len(v) > 64 for v in body.values()):
        return _enc(body)
    return b"{" + b",".join(_enc(str(k)) + b":" + (b"[" + b",".join(_enc(x) for x in v) + b"]" if isinstance(v, list) else _enc(v))
                            for k, v in body.items()) + b"}"


# A job's upload is every request of it written out as JSON: up to hundreds of megabytes, seconds of work. It's built
# in a thread (asyncio.to_thread, from values nothing else changes meanwhile) and a request at a time, so the gateway's
# event loop keeps serving other requests while a job is submitted.


def _status_kind(code: int) -> str:
    return {400: "invalid_request_error", 401: "authentication_error", 403: "permission_error", 404: "not_found_error",
            413: "request_too_large", 429: "rate_limit_error", 529: "overloaded_error"}.get(code, "api_error")


def _chat_outcome(key: str, body: dict | None) -> Outcome:
    """A converted reply that is an error (Gemini's blocked or malformed replies come back as {"error": ...})."""
    err = (body or {}).get("error")
    if body is None or err:
        err = err if isinstance(err, dict) else {"message": str(err or "no reply")}
        code = err.get("code") if isinstance(err.get("code"), int) else 500
        return Outcome(key, "errored", code=code, kind=str(err.get("type") or err.get("status") or _status_kind(code)),
                       message=str(err.get("message") or "the provider returned an error"))
    return Outcome(key, "succeeded", body)


class LostLease(Exception):
    """Another worker holds this job now: stop working on it, and leave its row alone."""


class Unconfirmed(Exception):
    """The call that makes the provider's job got no clear answer (it timed out, the connection dropped after the request
    went out, a gateway in between gave up), and the provider has no job tagged with this one's id yet. The provider may
    have made it all the same, so the job stays ``submitting`` and is not sent anywhere else: the worker looks it up at
    the provider until ``poller.ADOPT_GRACE`` and adopts it, or fails it (decision 108)."""

    def __init__(self, message: str):
        super().__init__(message)
        self.message = message


def _when(value) -> datetime | None:
    """A provider's timestamp (Unix seconds or milliseconds, or RFC 3339) as a datetime; None when there's none."""
    if isinstance(value, (int, float)) or isinstance(value, str) and value.isdigit():
        n = float(value)
        return datetime.fromtimestamp(n / 1000 if n > 1e12 else n, UTC)
    if isinstance(value, str) and value:
        text = value.replace("Z", "+00:00")
        m = re.match(r"^(.*?\.\d{6})\d*(.*)$", text)  # RFC 3339 allows any number of fraction digits; Python takes six
        try:
            d = datetime.fromisoformat(m.group(1) + m.group(2) if m else text)
        except ValueError:
            return None
        return d if d.tzinfo else d.replace(tzinfo=UTC)
    return None


# A job made at the provider is looked for among those made this long before its submission started, up to this long
# after (the submission's own limit, service.SUBMIT_LIMIT, and room for the two clocks).
FIND_BEFORE = timedelta(minutes=10)
FIND_AFTER = timedelta(minutes=40)
FIND_PAGES = 20  # pages of a provider's list looked through at most
# A lookup without a tag, and the claim of what it found, run one at a time per provider account (find_and_claim).
FIND_LOCK_SECONDS = 180
FIND_LOCK_WAIT = 50  # inside look_for's own 60 s


def _window(job: dict) -> tuple[datetime, datetime]:
    start = job.get("created_at") or datetime.now(UTC)
    return start - FIND_BEFORE, start + FIND_AFTER


def _out_of_pages(api: BatchAPI, what: str) -> BackendError:
    """A lookup that read FIND_PAGES pages with more left can't say the job isn't there: "couldn't tell", which the
    worker asks again (for a day, with an alert), never "no such job", which fails it."""
    return BackendError(503, f"{api.backend.name}: looked through {FIND_PAGES} pages of {what} and more remain: can't tell whether "
                             "the job is among them", retryable=True)


# Statuses that are a gateway in between giving up, not the provider's answer: 408 (a proxy's request timeout), 502,
# 504, and Cloudflare's 520-524 (in front of api.openai.com and api.anthropic.com; 524 is "the origin took too long").
UNCLEAR = frozenset({408, 502, 504, 520, 521, 522, 523, 524})


def _maybe_made(e: BaseException) -> bool:
    """Whether the provider may have made the job though the call that makes it failed: no answer came back (a time
    limit, a cancelled task, a connection dropped after the request went out), or a gateway in between gave up (UNCLEAR).
    A connection never made, and any other answer from the provider (a 4xx, a 500, a 503), means it didn't."""
    if isinstance(e, BackendError):
        return not e.unreachable and e.status in UNCLEAR
    return True


def account_of(backend: Backend) -> str:
    """Which provider account a backend's batch API reaches: its API, address and credentials (the key's source, never
    the key itself). Backends with the same account see each other's batches, so a lookup without a tag counts them
    together. Two key settings that hold the same key aren't recognised as one account."""
    c, a = backend.cfg, backend.cfg.auth
    parts = (getattr(backend, "batch_api", None), (c.base_url or "").rstrip("/"), a.type, a.header, a.value_env, a.value_file,
             hashlib.sha256((a.value or "").encode()).hexdigest(), a.region, a.profile, getattr(c, "project", None))
    return hashlib.sha256(repr(parts).encode()).hexdigest()[:16]


_LOCAL_LOCKS: dict[tuple[int, str], asyncio.Lock] = {}


class BatchAPI:
    """One backend's batch API. ``one_model``: a job may hold one model's requests only."""

    name = ""
    one_model = True
    embeddings = False  # it takes embeddings requests too
    max_requests: int | None = None
    max_bytes: int | None = None
    min_requests = 1
    # The gateway can stop a job (cancel). A GPU hands its work only to an API that can: a provider job started late gets a
    # fresh window, and the gateway cancels it at the batch's own deadline so the client's 24 hours hold.
    cancels = True

    def __init__(self, backend: Backend, settings: BatchesConfig, store=None, content=None, state=None, account: list[str] | None = None):
        self.backend = backend
        self.cfg = backend.cfg
        self.settings = settings
        self.store = store  # only the mock's "provider" keeps anything, and it keeps it here
        self.content = content  # what the gateway holds, sealed (content.Content): only the GPUs' "provider" keeps anything there
        self.state = state  # shared state: the lock a lookup without a tag holds (find_and_claim)
        self.account = account or [backend.name]  # the backends on the same provider account (account_of), this one included
        b = backend.cfg.batch
        self.max_requests = b.max_requests or self.max_requests
        self.max_bytes = b.max_bytes or self.max_bytes
        self.min_requests = b.min_requests or self.min_requests

    @property
    def retention_seconds(self) -> int:
        return int(self.settings.retention_days * 86400)

    # --- HTTP

    async def _request(self, method: str, url: str, *, body: dict | None = None, content: bytes | None = None,
                       headers: dict | None = None, auth: BackendAuthProvider | None = None, what: str = "") -> httpx.Response:
        data = content if content is not None else await asyncio.to_thread(_dumps, body) if body is not None else b""
        hdrs = {**({"content-type": "application/json"} if body is not None else {}), **(headers or {})}
        return await call(self.backend.client, auth or self.backend.auth, self.backend.name, method, url, content=data, headers=hdrs, what=what)

    async def _json(self, method: str, url: str, **kw) -> dict:
        r = await self._request(method, url, **kw)
        try:
            out = r.json() if r.content else {}
        except ValueError:
            raise BackendError(502, f"{self.backend.name}: {kw.get('what') or 'batch'}: the provider's reply isn't JSON", retryable=True)
        return out if isinstance(out, dict) else {}

    def _lines(self, url: str, headers: dict | None = None, auth: BackendAuthProvider | None = None, what: str = "") -> AsyncIterator[dict]:
        """A JSON-lines download, read line by line: results pass through the gateway without being kept."""
        return json_lines(self.backend.client, auth or self.backend.auth, self.backend.name, url, headers, what)

    # --- the interface

    # The provider's job can be looked up by this job's id (find), so a submission that got no clear answer is adopted
    # rather than lost (decision 108).
    finds = False

    async def create(self, job: dict, method: str, url: str, **kw) -> dict:
        """The call that makes the provider's job. When it fails without a clear answer (_maybe_made), the job is marked
        ``_unsure``: submit_within then looks for it at the provider instead of counting it refused, and nothing it
        uploaded is deleted (the provider's job may be reading it)."""
        try:
            return await self._json(method, url, **kw)
        except BaseException as e:
            if _maybe_made(e):
                job["_unsure"] = True
            raise

    # The provider's jobs carry no tag to find them by (Anthropic, OpenRouter): a lookup matches by what's known, and runs
    # under a lock per provider account with the claim of what it found (find_and_claim). The requests' custom_ids carry
    # the job's id instead (wire_key), so the results say whose a provider job is, and settling checks them.
    guesses = False

    async def find(self, job: dict) -> Submitted | Ambiguous | None:
        """The provider's job made for this one (tagged with its id), if there is one; Ambiguous when there are provider
        jobs that could be it and it can't tell. Raises BackendError when the provider can't be asked, or when its list
        is longer than the lookup reads (it can't tell either way)."""
        return None

    async def known(self, provider_id: str) -> bool:
        """Whether another job of the gateway's already follows this provider job, on any backend of the same account (a
        lookup that matches without a tag must not take one of those)."""
        if self.store is None or not hasattr(self.store, "batch_job_for_provider"):
            return False
        for name in self.account:
            if await self.store.batch_job_for_provider(name, provider_id) is not None:
                return True
        return False

    async def claim(self, job: dict, sub: Submitted, owner: str | None = None, **fields) -> bool:
        """Store the provider job's id on the job: False when another job already has it (the unique index on
        (backend, provider_id)), and then it isn't this job's. Raises LostLease when ``owner`` no longer holds the job."""
        job["provider"] = {**(job.get("provider") or {}), **sub.provider, **fields.pop("provider", {})}
        if self.store is None:
            return True
        try:
            row = await self.store.update_batch_job(job["id"], owner, provider_id=sub.provider_id, provider=job["provider"], **fields)
        except ProviderIdTaken:
            log.warning("batch job %s: %s at %s is already another job's: not this one's", job["id"], sub.provider_id, self.backend.name)
            return False
        if row is None and owner is not None:
            raise LostLease(job["id"])
        return True

    @asynccontextmanager
    async def find_lock(self):
        """One lookup without a tag at a time per provider account, with the claim of what it found: across processes
        through the shared state (Redis), in one process (no state) through a lock of its own. Raises BackendError
        (couldn't ask) when another lookup holds it for longer than FIND_LOCK_WAIT."""
        key = f"lock:batch-find:{account_of(self.backend)}"
        if self.state is None:
            lock = _LOCAL_LOCKS.setdefault((id(asyncio.get_running_loop()), key), asyncio.Lock())
            async with lock:
                yield
            return
        deadline = time.monotonic() + FIND_LOCK_WAIT
        while not await take_key(self.state, key, FIND_LOCK_SECONDS):
            if time.monotonic() > deadline:
                raise BackendError(503, f"{self.backend.name}: another lookup of an unconfirmed batch job is under way", retryable=True)
            await asyncio.sleep(0.2)
        try:
            yield
        finally:
            await let_go(self.state, key)

    async def intents(self, job: dict) -> list[dict]:
        """The gateway's jobs that could own a provider job made in this job's window: unconfirmed or still being
        submitted, on this account, this one included."""
        lo, hi = _window(job)
        rows = []
        if self.store is not None and hasattr(self.store, "open_batch_intents"):
            rows = await self.store.open_batch_intents(self.account, lo - FIND_AFTER, hi + FIND_BEFORE)
        return [r for r in rows if r["id"] != job["id"]] + [job]

    @staticmethod
    def could_own(intent: dict, at: datetime, total: int, model=None) -> bool:
        """Whether a provider job made at ``at`` with ``total`` requests (of ``model``) could be ``intent``'s."""
        lo, hi = _window(intent)
        want = int(intent.get("request_count") or 0)
        return lo <= at <= hi and (not want or total == want) and (not model or not intent.get("model") or model == intent["model"])

    def wire_key(self, job: dict, key: str) -> str:
        """A request's custom_id at the provider: its key, after the job's id where the provider's job has no tag."""
        wired = f"{job['id']}-{key}"
        return wired if self.guesses and JOB_KEY.match(wired) and len(wired) <= 64 else key

    def line_key(self, job: dict, raw: str) -> str | None:
        """A result's custom_id back as the line's key (``r<line>``); None when it isn't this job's. A job submitted
        before custom_ids carried the job's id (no ``keys`` in its provider record) has its results as plain keys."""
        if not self.guesses:
            return raw
        m = JOB_KEY.match(raw)
        if m:
            return m.group(2) if m.group(1) == job["id"] else None
        return raw if KEY.match(raw) and (job.get("provider") or {}).get("keys") != "job" else None

    def owner_key(self, job: dict, raw: str | None) -> bool | None:
        """Whether a provider job whose first result has this custom_id is ``job``'s: True, False, or None when it can't
        tell (no result read, or plain keys from before custom_ids carried the job's id, for a job of that time)."""
        if raw is None:
            return None
        m = JOB_KEY.match(raw)
        if m:
            return m.group(1) == job["id"]
        if KEY.match(raw) and (job.get("provider") or {}).get("keys") != "job":
            return None
        return False

    # A provider's listed job, for match: (made at, requests, model or None), its first result's custom_id (None while it
    # has none to read), and the job as adopted.
    def listed(self, r: dict) -> tuple[datetime | None, int, str | None]:
        raise NotImplementedError

    async def first_key(self, r: dict) -> str | None:
        return None

    def submitted(self, r: dict) -> Submitted:
        return Submitted(str(r["id"]), {})

    async def match(self, job: dict, rows: list[dict]) -> Submitted | Ambiguous | None:
        """This job's provider job among those listed, without a tag. A candidate: made in the job's window, with as many
        requests (and its model), not followed by another job, not one this job gave back (``rejected``). One whose
        results carry this job's id is it; one whose results carry another's isn't. Of the rest, exactly one candidate
        is adopted only when no other of the gateway's open jobs could own it as well; otherwise Ambiguous (decision 108)."""
        rejected = set((job.get("provider") or {}).get("rejected") or [])
        found = []
        for r in rows:
            pid = str(r.get("id") or "")
            at, total, model = self.listed(r)
            if not pid or pid in rejected or at is None or not self.could_own(job, at, total, model) or await self.known(pid):
                continue
            mine = self.owner_key(job, await self.first_key(r))
            if mine:
                return self.submitted(r)  # its results carry this job's id
            if mine is None:
                found.append(r)
        if not found:
            return None
        ids = [str(r["id"]) for r in found]
        if len(found) == 1:
            at, total, model = self.listed(found[0])
            rivals = [i["id"] for i in await self.intents(job) if i["id"] != job["id"] and self.could_own(i, at, total, model)]
            if not rivals:
                return self.submitted(found[0])
            log.warning("batch job %s: %s at %s could be its, or another unconfirmed job's (%s): not adopted until its results say",
                        job.get("id"), ids[0], self.backend.name, ", ".join(rivals))
        else:
            log.warning("batch job %s: %d batches at %s could be its (%s): none adopted until their results say", job.get("id"),
                        len(found), self.backend.name, ", ".join(ids))
        return Ambiguous(ids)

    def outcome(self, job: dict, o: Outcome) -> Outcome:
        """A result with its custom_id as the line's key, or marked ``foreign`` when it's another job's."""
        key = self.line_key(job, o.key)
        return o if key == o.key else replace(o, key=key) if key is not None else replace(o, key="", foreign=o.key or "(none)")

    async def noted(self, job: dict, **provider) -> None:
        """What a submission uploaded (a file's id, a bucket folder), on the job's row before the provider's job is
        made: a submission cut short after this leaves something the worker can delete (cleanup)."""
        job["provider"] = {**(job.get("provider") or {}), **provider}
        if self.store is not None:
            await self.store.update_batch_job(job["id"], provider=job["provider"])

    async def cleanup(self, job: dict) -> None:
        """Delete what a submission uploaded for a job the provider never made (its input file, its bucket object). One
        already gone is fine. Raises BackendError when it can't be deleted now."""
        return None

    async def discard(self, job: dict) -> None:
        """cleanup, at best effort: a failure is logged, never raised, so it can't hide why the submission failed."""
        try:
            await self.cleanup(job)
        except Exception as e:  # noqa: BLE001 (the worker's retention pass tries again)
            log.warning("couldn't delete what batch job %s uploaded to %s (tried again later): %s", job.get("id"), self.backend.name, e)

    async def gone(self, job: dict) -> None:
        """A submission failed: unless the provider may have made the job, delete what it uploaded."""
        if not job.get("_unsure"):
            await self.discard(job)

    def size(self, key: str, body: dict) -> int:
        """Roughly what one request adds to the job's upload, for splitting by ``max_bytes``."""
        return len(json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode()) + len(key) + 64

    async def submit(self, job: dict, requests: list[tuple[str, dict]]) -> Submitted:
        raise NotImplementedError

    async def made(self, job: dict, sub: Submitted) -> Submitted:
        """The provider has the job from here on: its id is on the job's row before anything else happens, so a submission
        that's cut short after this (a time limit, a restart) leaves a job the gateway can still find and stop."""
        job["_made"] = sub.provider_id
        if self.store is not None and sub.provider_id:
            try:
                await self.store.update_batch_job(job["id"], provider_id=sub.provider_id, provider={**(job.get("provider") or {}), **sub.provider})
            except ProviderIdTaken:
                # Another job's lookup took this job's provider job for its own: it gives it back when the results show
                # whose it is (poller.disown), and this job's lookup finds it then. Left running meanwhile.
                raise Unconfirmed(f"{self.backend.name}: the provider made the job ({sub.provider_id}), but another job follows it "
                                  "for now") from None
        return sub

    async def poll(self, job: dict) -> Polled:
        raise NotImplementedError

    def results(self, job: dict, want: str | None = None) -> AsyncIterator[Outcome]:
        """Every result of an ended job. ``want``: "succeeded" or "failed" when only those are needed (skips a download)."""
        raise NotImplementedError

    async def cancel(self, job: dict) -> None:
        raise NotImplementedError

    async def purge(self, job: dict) -> None:
        """Delete what the provider (or the bucket) still holds for the job: its input, its results."""
        raise NotImplementedError


# ====================================================================== Anthropic


class AnthropicBatches(BatchAPI):
    name = "anthropic"
    one_model = False  # each request names its model
    max_requests = 100_000
    max_bytes = 256 * MB

    def _base(self) -> str:
        return self.cfg.base_url.rstrip("/")

    def _headers(self) -> dict:
        return {"anthropic-version": self.cfg.anthropic_version or "2023-06-01"}

    finds = True
    guesses = True

    async def submit(self, job, requests):
        await self.noted(job, keys="job")  # its custom_ids carry its id (wire_key): on the row before the batch is made
        reqs = [{"custom_id": self.wire_key(job, key), "params": {k: v for k, v in body.items() if k != "stream"}} for key, body in requests]
        d = await self.create(job, "POST", f"{self._base()}/v1/messages/batches", body={"requests": reqs}, headers=self._headers(),
                              what="creating a message batch")
        return await self.made(job, Submitted(str(d.get("id")), {"results_url": d.get("results_url")}))

    def listed(self, r):
        return _when(r.get("created_at")), sum(int(v or 0) for v in (r.get("request_counts") or {}).values()), None

    def submitted(self, r):
        return Submitted(str(r["id"]), {"results_url": r.get("results_url")})

    async def first_key(self, r):
        if r.get("processing_status") != "ended":
            return None
        lines = self._lines(r.get("results_url") or f"{self._base()}/v1/messages/batches/{r['id']}/results", headers=self._headers(),
                            what="reading batch results")
        try:
            async for d in lines:
                return str(d.get("custom_id") or "")
        finally:
            await lines.aclose()
        return None

    async def find(self, job):
        """A message batch has no name, metadata or idempotency key (platform.claude.com/docs/en/api/creating-message-batches),
        so it's matched by what is known (match): made in the submission's window, with as many requests as the job, not
        followed by another job, and once it has ended, by its results' custom_ids."""
        lo, _ = _window(job)
        rows, after = [], None
        for _ in range(FIND_PAGES):  # newest first
            q = {"limit": 1000, **({"after_id": after} if after else {})}
            d = await self._json("GET", f"{self._base()}/v1/messages/batches?{urlencode(q)}", headers=self._headers(), what="listing batches")
            page = [r for r in d.get("data") or [] if isinstance(r, dict)]
            rows += page
            oldest = _when(page[-1].get("created_at")) if page else None
            after = d.get("last_id")
            if not d.get("has_more") or not after or (oldest and oldest < lo):
                return await self.match(job, rows)
        raise _out_of_pages(self, "message batches")

    async def poll(self, job):
        d = await self._json("GET", f"{self._base()}/v1/messages/batches/{job['provider_id']}", headers=self._headers(), what="checking a batch")
        c = d.get("request_counts") or {}
        status = str(d.get("processing_status") or "")
        return Polled(status == "ended", status, _counts(**{k: c.get(k) for k in ("processing", "succeeded", "errored", "canceled", "expired")}),
                      {"results_url": d.get("results_url")} if d.get("results_url") else {}, expired=bool(c.get("expired")))

    async def results(self, job, want=None):
        url = (job.get("provider") or {}).get("results_url") or f"{self._base()}/v1/messages/batches/{job['provider_id']}/results"
        async for d in self._lines(url, headers=self._headers(), what="reading batch results"):
            key, res = str(d.get("custom_id") or ""), d.get("result") or {}
            kind = res.get("type")
            if kind == "succeeded":
                yield self.outcome(job, Outcome(key, "succeeded", res.get("message") or {}))
            elif kind in ("canceled", "expired"):
                yield self.outcome(job, Outcome(key, kind))
            else:
                err = ((res.get("error") or {}).get("error") or {})
                kind = str(err.get("type") or "api_error")
                code = {"invalid_request_error": 400, "authentication_error": 401, "permission_error": 403, "not_found_error": 404,
                        "request_too_large": 413, "rate_limit_error": 429, "overloaded_error": 529}.get(kind, 500)
                yield self.outcome(job, Outcome(key, "errored", code=code, kind=kind, message=str(err.get("message") or "the request failed")))

    async def cancel(self, job):
        await self._request("POST", f"{self._base()}/v1/messages/batches/{job['provider_id']}/cancel", headers=self._headers(),
                            what="cancelling a batch")

    async def purge(self, job):
        await self._request("DELETE", f"{self._base()}/v1/messages/batches/{job['provider_id']}", headers=self._headers(),
                            what="deleting a batch")


# ====================================================================== OpenAI and Azure OpenAI


def _openai_outcome(d: dict) -> Outcome:
    key, resp, err = str(d.get("custom_id") or ""), d.get("response"), d.get("error")
    if isinstance(resp, dict) and resp.get("status_code") is not None:
        code, body = int(resp.get("status_code") or 500), resp.get("body")
        if code < 400 and isinstance(body, dict) and not body.get("error"):
            return Outcome(key, "succeeded", body)
        e = (body or {}).get("error") if isinstance(body, dict) else None
        e = e if isinstance(e, dict) else {}
        return Outcome(key, "errored", code=code, kind=str(e.get("type") or e.get("code") or _status_kind(code)),
                       message=str(e.get("message") or "the request failed"))
    e = err if isinstance(err, dict) else {}
    code = str(e.get("code") or "")
    if code == "batch_expired":
        return Outcome(key, "expired")
    if code in ("batch_cancelled", "batch_canceled"):
        return Outcome(key, "canceled")
    return Outcome(key, "errored", code=500, kind=code or "api_error", message=str(e.get("message") or "no result"))


class OpenAIBatches(BatchAPI):
    """OpenAI's Batch API. Azure OpenAI's v1 API (``{endpoint}/openai/v1``) takes the same calls, with a global-batch or
    data-zone-batch deployment as the model, ``/chat/completions`` as the batch's endpoint, and dotted form fields."""

    name = "openai"
    embeddings = True
    max_requests = 50_000
    max_bytes = 200 * MB
    expires: tuple[int, int] | None = (3600, 2_592_000)  # what output_expires_after and expires_after accept, in seconds
    window = "24h"

    def _base(self) -> str:
        return self.cfg.base_url.rstrip("/")

    def path(self, job: dict) -> str:
        """The endpoint each line calls: the job's work, on the API the backend uses."""
        if job.get("endpoint") == "embeddings":
            return "/v1/embeddings"
        return "/v1/responses" if self.cfg.api == "responses" else "/v1/chat/completions"

    def endpoint(self, job: dict) -> str:
        return self.path(job)

    def expires_field(self, name: str) -> str:
        return f"{name}[{{}}]"

    def shape(self, job: dict, body: dict) -> dict:
        body = {k: v for k, v in body.items() if k not in ("stream", "stream_options")}
        if job.get("endpoint") == "embeddings":
            return body
        if self.cfg.api == "responses":
            return chat_to_responses_request(body)
        f = self.cfg.max_tokens_field
        if f != "max_tokens" and "max_tokens" in body:
            body[f] = body.pop("max_tokens")
        return body

    def reply(self, job: dict, body: dict) -> dict:
        if job.get("endpoint") != "embeddings" and self.cfg.api == "responses":
            return responses_to_chat_completion(body)
        return body

    def _seconds(self) -> int:
        lo, hi = self.expires or (0, 0)
        return max(lo, min(hi, self.retention_seconds))

    def line(self, job: dict, key: str, body: dict) -> dict:
        return {"custom_id": key, "method": "POST", "url": self.path(job), "body": self.shape(job, body)}

    def upload_fields(self) -> list[tuple[str, str]]:
        if not self.expires:
            return [("purpose", "batch")]
        ex = self.expires_field("expires_after")
        return [("purpose", "batch"), (ex.format("anchor"), "created_at"), (ex.format("seconds"), str(self._seconds()))]

    async def upload(self, job: dict, data: bytes) -> str:
        """The job's JSONL through the Files API (multipart, ``purpose: batch``). Returns the file's id."""
        boundary = uuid.uuid4().hex
        form = b"".join(f'--{boundary}\r\nContent-Disposition: form-data; name="{n}"\r\n\r\n{v}\r\n'.encode() for n, v in self.upload_fields())
        form += (f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="{job["id"]}.jsonl"\r\n'
                 f"Content-Type: application/jsonl\r\n\r\n").encode() + data + f"\r\n--{boundary}--\r\n".encode()
        f = await self._json("POST", f"{self._base()}/files", content=form, headers={"content-type": f"multipart/form-data; boundary={boundary}"},
                             what="uploading a batch file")
        return str(f.get("id") or "")

    def create_body(self, job: dict, file_id: str) -> dict:
        body = {"input_file_id": file_id, "endpoint": self.endpoint(job), "completion_window": self.window,
                "metadata": {"meritorder_job": job["id"], "meritorder_batch": job["batch_id"]}}
        if self.expires:
            body["output_expires_after"] = {"anchor": "created_at", "seconds": self._seconds()}
        return body

    def create_url(self) -> str:
        return f"{self._base()}/batches"

    finds = True

    async def submit(self, job, requests):
        file_id = await self.upload(job, await asyncio.to_thread(lambda: _jsonl([self.line(job, key, body) for key, body in requests])))
        await self.noted(job, input_file_id=file_id)
        try:
            b = await self.create(job, "POST", self.create_url(), what="creating a batch", body=self.create_body(job, file_id))
        except BaseException:  # a refusal, and a submission cut short before the create call: the upload isn't left behind
            await self.gone(job)
            raise
        return await self.made(job, Submitted(str(b.get("id")), {"input_file_id": file_id}))

    async def cleanup(self, job):
        file_id = (job.get("provider") or {}).get("input_file_id")
        if file_id:
            try:
                await self._request("DELETE", f"{self._base()}/files/{file_id}", what="deleting a batch file")
            except BackendError as e:
                if e.status != 404:
                    raise

    def tagged(self, job: dict, b: dict) -> bool:
        return (b.get("metadata") or {}).get("meritorder_job") == job["id"]

    async def find(self, job):
        """The batch whose ``metadata.meritorder_job`` is this job's id (set when it's made), among the batches listed
        newest first, back to the submission's window."""
        lo, _ = _window(job)
        after = None
        for _ in range(FIND_PAGES):
            q = {"limit": 100, **({"after": after} if after else {})}
            d = await self._json("GET", f"{self.create_url()}?{urlencode(q)}", what="listing batches")
            rows = [r for r in d.get("data") or [] if isinstance(r, dict)]
            for r in rows:
                if self.tagged(job, r) and r.get("id"):
                    return Submitted(str(r["id"]), {"input_file_id": r.get("input_file_id") or (job.get("provider") or {}).get("input_file_id")})
            oldest = _when(rows[-1].get("created_at")) if rows else None
            after = rows[-1].get("id") if rows else None
            if not d.get("has_more") or not after or (oldest and oldest < lo):
                return None
        raise _out_of_pages(self, "batches")

    async def poll(self, job):
        d = await self._json("GET", f"{self._base()}/batches/{job['provider_id']}", what="checking a batch")
        status = str(d.get("status") or "")
        c = d.get("request_counts") or {}
        total, done, failed = int(c.get("total") or 0), int(c.get("completed") or 0), int(c.get("failed") or 0)
        ended = status in ("completed", "failed", "expired", "cancelled")
        files = {k: d[k] for k in ("output_file_id", "error_file_id") if d.get(k)}
        why = None
        if status == "failed":
            errs = ((d.get("errors") or {}).get("data") or [])
            why = "; ".join(str(e.get("message") or e.get("code")) for e in errs[:3]) or "the provider failed the batch"
        return Polled(ended, status, _counts(max(total - done - failed, 0) if not ended else 0, done, failed), files,
                      expired=status == "expired", failed=why)

    async def results(self, job, want=None):
        p = job.get("provider") or {}
        files = [] if want == "failed" else [p.get("output_file_id")]
        files += [] if want == "succeeded" else [p.get("error_file_id")]
        for file_id in files:
            if not file_id:
                continue
            async for d in self._lines(f"{self._base()}/files/{file_id}/content", what="reading batch results"):
                o = _openai_outcome(d)
                if o.status == "succeeded":
                    o.body = self.reply(job, o.body or {})
                yield o

    async def cancel(self, job):
        await self._request("POST", f"{self._base()}/batches/{job['provider_id']}/cancel", what="cancelling a batch")

    async def purge(self, job):
        p = job.get("provider") or {}
        for key in ("input_file_id", "output_file_id", "error_file_id"):
            if p.get(key):
                try:
                    await self._request("DELETE", f"{self._base()}/files/{p[key]}", what="deleting a batch file")
                except BackendError as e:
                    if e.status != 404:
                        raise


class AzureBatches(OpenAIBatches):
    """Azure OpenAI's global and data-zone batch. No embeddings: Azure lists no embedding model for its batch deployment
    types (November 2026), so embeddings batches go to the other routes."""

    name = "azure"
    embeddings = False
    max_requests = 100_000
    expires = (1_209_600, 2_592_000)  # Azure takes 14 to 30 days

    def endpoint(self, job: dict) -> str:
        return self.path(job).removeprefix("/v1")

    def expires_field(self, name: str) -> str:
        return f"{name}.{{}}"


class MoonshotBatches(OpenAIBatches):
    """Moonshot's (Kimi) batch API: OpenAI's calls, with a window written in days, no file expiry fields, chat only, and
    no sampling fields (temperature, top_p, n, the penalties), which it refuses in a batch."""

    name = "moonshot"
    embeddings = False
    max_requests = None
    max_bytes = 100 * MB
    expires = None
    window = "1d"
    REFUSED = ("temperature", "top_p", "n", "presence_penalty", "frequency_penalty")

    def path(self, job: dict) -> str:
        return "/v1/chat/completions"

    def shape(self, job: dict, body: dict) -> dict:
        return {k: v for k, v in super().shape(job, body).items() if k not in self.REFUSED}


class MistralBatches(OpenAIBatches):
    """Mistral's batch API: the JSONL through its Files API, then ``/v1/batch/jobs`` for one model; output and error files
    like OpenAI's. Chat and embeddings."""

    name = "mistral"
    max_requests = 1_000_000
    max_bytes = 512 * MB
    expires = None
    ENDED = ("SUCCESS", "FAILED", "TIMEOUT_EXCEEDED", "CANCELLED")

    def path(self, job: dict) -> str:
        return "/v1/embeddings" if job.get("endpoint") == "embeddings" else "/v1/chat/completions"

    def line(self, job: dict, key: str, body: dict) -> dict:
        return {"custom_id": key, "body": self.shape(job, body)}

    def create_url(self) -> str:
        return f"{self._base()}/batch/jobs"

    def create_body(self, job: dict, file_id: str) -> dict:
        return {"input_files": [file_id], "endpoint": self.path(job), "model": job.get("model"), "timeout_hours": 24,
                "metadata": {"meritorder_job": job["id"], "meritorder_batch": job["batch_id"]}}

    async def find(self, job):
        """The job whose ``metadata.meritorder_job`` is this job's id, among those made since the submission's window
        (``created_after``, newest first)."""
        lo, _ = _window(job)
        for page in range(FIND_PAGES):
            q = {"page": page, "page_size": 100, "created_after": lo.isoformat().replace("+00:00", "Z"), "order_by": "-created"}
            d = await self._json("GET", f"{self.create_url()}?{urlencode(q)}", what="listing batch jobs")
            rows = [r for r in d.get("data") or [] if isinstance(r, dict)]
            for r in rows:
                if self.tagged(job, r) and r.get("id"):
                    files = r.get("input_files") or []
                    return Submitted(str(r["id"]), {"input_file_id": files[0] if files else (job.get("provider") or {}).get("input_file_id")})
            if len(rows) < 100:
                return None
        raise _out_of_pages(self, "batch jobs")

    async def poll(self, job):
        d = await self._json("GET", f"{self._base()}/batch/jobs/{job['provider_id']}", what="checking a batch job")
        status = str(d.get("status") or "").upper()
        total, ok, bad = (int(d.get(k) or 0) for k in ("total_requests", "succeeded_requests", "failed_requests"))
        ended = status in self.ENDED
        files = {k: d[f] for k, f in (("output_file_id", "output_file"), ("error_file_id", "error_file")) if d.get(f)}
        why = None
        if status == "FAILED":
            why = "; ".join(str(e.get("message")) for e in (d.get("errors") or [])[:3] if isinstance(e, dict)) or "the provider failed the job"
        return Polled(ended, status.lower(), _counts(max(total - ok - bad, 0) if not ended else 0, ok, bad), files,
                      expired=status == "TIMEOUT_EXCEEDED", failed=why)

    async def cancel(self, job):
        await self._request("POST", f"{self._base()}/batch/jobs/{job['provider_id']}/cancel", what="cancelling a batch job")

    async def purge(self, job):
        await super().purge(job)
        try:  # the job's record (in Mistral's SDK, not yet its API reference)
            await self._request("DELETE", f"{self._base()}/batch/jobs/{job['provider_id']}", what="deleting a batch job")
        except BackendError as e:
            if e.status not in (404, 405):
                raise


class OpenRouterBatches(BatchAPI):
    """OpenRouter's batch API: the requests inline in one call (``requests`` last: it reads the body as a stream), the
    results on the batch once it's done. Only models with a batch variant take it (others are refused, and their requests
    move to their next route). It has no cancel: a cancelled batch runs to its end, and what ran is billed."""

    name = "openrouter"
    embeddings = True
    cancels = False
    max_bytes = 200 * MB

    def _base(self) -> str:
        return self.cfg.base_url.rstrip("/")

    def path(self, job: dict) -> str:
        return "/v1/embeddings" if job.get("endpoint") == "embeddings" else "/v1/chat/completions"

    finds = True
    guesses = True

    async def submit(self, job, requests):
        await self.noted(job, keys="job")  # its custom_ids carry its id (wire_key): on the row before the batch is made
        reqs = [{"custom_id": self.wire_key(job, key), "body": {k: v for k, v in body.items() if k not in ("stream", "stream_options")}}
                for key, body in requests]
        d = await self.create(job, "POST", f"{self._base()}/batches", what="creating a batch", body={
            "endpoint": self.path(job), "model": job.get("model"), "completion_window": "24h", "requests": reqs})
        return await self.made(job, Submitted(str(d.get("id")), {}))

    def listed(self, r):
        return _when(r.get("created_at")), int((r.get("request_counts") or {}).get("total") or 0), r.get("model")

    async def first_key(self, r):
        if r.get("status") not in ("completed", "failed", "expired", "cancelled"):
            return None
        for x in (await self._batch({"provider_id": r["id"]})).get("results") or []:
            if isinstance(x, dict):
                return str(x.get("custom_id") or "")
        return None

    async def find(self, job):
        """OpenRouter's batch takes no metadata (openrouter.ai/docs/guides/features/batch-api), so it's matched as
        Anthropic's is (match), by its model too. Its list call's fields aren't documented: they're read as its batch
        object's, newest first; a full page that doesn't reach back past the window can't tell."""
        lo, _ = _window(job)
        d = await self._json("GET", f"{self._base()}/batches?limit=100", what="listing batches")
        rows = [r for r in d.get("data") or d.get("batches") or [] if isinstance(r, dict) and r.get("id")]
        if len(rows) >= 100 and all((_when(r.get("created_at")) or lo) >= lo for r in rows):
            raise BackendError(503, f"{self.backend.name}: the newest 100 batches are all from the submission's window: can't tell "
                                    "whether the job is among older ones", retryable=True)
        return await self.match(job, rows)

    async def _batch(self, job: dict) -> dict:
        return await self._json("GET", f"{self._base()}/batches/{job['provider_id']}", what="checking a batch")

    async def poll(self, job):
        d = await self._batch(job)
        status = str(d.get("status") or "")
        c = d.get("request_counts") or {}
        total, done, failed = int(c.get("total") or 0), int(c.get("completed") or 0), int(c.get("failed") or 0)
        ended = status in ("completed", "failed", "expired", "cancelled")
        why = str((d.get("error") or {}).get("message") or "the provider failed the batch") if status == "failed" else None
        return Polled(ended, status, _counts(max(total - done - failed, 0) if not ended else 0, done, failed), expired=status == "expired",
                      failed=why)

    async def results(self, job, want=None):
        for r in (await self._batch(job)).get("results") or []:
            if not isinstance(r, dict):
                continue
            if isinstance(r.get("response"), dict):
                yield self.outcome(job, _openai_outcome(r))
                continue
            e = r.get("error") if isinstance(r.get("error"), dict) else {}
            kind = str(e.get("type") or e.get("error_type") or "api_error")
            if kind in ("expired", "batch_expired"):
                yield self.outcome(job, Outcome(str(r.get("custom_id") or ""), "expired"))
                continue
            code = {"invalid_request_error": 400, "authentication_error": 401, "permission_error": 403, "not_found_error": 404,
                    "rate_limit_error": 429}.get(kind, 500)
            yield self.outcome(job, Outcome(str(r.get("custom_id") or ""), "errored", code=code, kind=kind,
                                            message=str(e.get("message") or "the request failed")))

    async def cancel(self, job):
        return None  # no cancel at OpenRouter: the batch runs to its end

    async def purge(self, job):
        try:
            await self._request("DELETE", f"{self._base()}/batches/{job['provider_id']}", what="deleting a batch")
        except BackendError as e:
            if e.status not in (404, 410):
                raise


class XaiBatches(BatchAPI):
    """xAI's batch API: a named batch, its requests added in pieces, their results read in pages. Models may mix; chat
    only. It takes 20% off for the models it lists (others pay the standard price: set their routes' ``price.batch``)."""

    name = "xai"
    one_model = False
    PIECE = 500  # requests a call adds
    PAGE = 1000  # results a page reads (its most)

    def _base(self) -> str:
        return self.cfg.base_url.rstrip("/")

    async def submit(self, job, requests):
        d = await self._json("POST", f"{self._base()}/batches", body={"name": job["id"]}, what="creating a batch")
        bid = str(d.get("batch_id") or d.get("id") or "")
        # On the job's row before any request is added: what's added from here on is billed, and a submission cut short
        # leaves a batch the worker follows. (An empty batch, from a create call that got no answer, bills nothing.)
        await self.made(job, Submitted(bid, {}))
        try:
            for i in range(0, len(requests), self.PIECE):
                rows = [{"batch_request_id": key, "batch_request": {"chat_get_completion": {k: v for k, v in body.items() if k != "stream"}}}
                        for key, body in requests[i:i + self.PIECE]]
                await self._json("POST", f"{self._base()}/batches/{bid}/requests", body={"batch_requests": rows}, what="adding batch requests")
        except BaseException:  # a refusal, and a submission cut short: a half-filled batch isn't left to run
            try:
                await self._request("POST", f"{self._base()}/batches/{bid}:cancel", body={}, what="cancelling a batch")
            except BackendError:
                pass
            raise
        return await self.made(job, Submitted(bid, {}))

    async def poll(self, job):
        d = await self._json("GET", f"{self._base()}/batches/{job['provider_id']}", what="checking a batch")
        st = d.get("state") or {}
        total, pending = int(st.get("num_requests") or 0), int(st.get("num_pending") or 0)
        ok, bad, cancelled = int(st.get("num_success") or 0), int(st.get("num_error") or 0), int(st.get("num_cancelled") or 0)
        ended = pending == 0 and total > 0 or bool(d.get("cancel_time")) and pending == 0
        status = "ended" if ended else "cancelling" if d.get("cancel_time") else "running"
        return Polled(ended, status, _counts(pending, ok, bad, cancelled))

    async def results(self, job, want=None):
        token = None
        while True:
            url = f"{self._base()}/batches/{job['provider_id']}/results?limit={self.PAGE}" + (f"&pagination_token={quote(token, safe='')}" if token else "")
            d = await self._json("GET", url, what="reading batch results")
            for r in d.get("results") or []:
                key, res = str(r.get("batch_request_id") or ""), r.get("batch_result") or {}
                reply = (res.get("response") or {}).get("chat_get_completion")
                if isinstance(reply, dict):
                    yield _chat_outcome(key, reply)
                else:
                    err = res.get("error")
                    message = err.get("message") if isinstance(err, dict) else err
                    yield Outcome(key, "errored", code=500, kind="api_error", message=str(message or "the request failed"))
            token = d.get("pagination_token")
            if not token:
                return

    async def cancel(self, job):
        await self._request("POST", f"{self._base()}/batches/{job['provider_id']}:cancel", body={}, what="cancelling a batch")

    async def purge(self, job):
        return None  # xAI has no call to delete a batch: its results stay with xAI under its own retention


# ====================================================================== Gemini API


def _gemini_state(value) -> str:
    return re.sub(r"^(BATCH_STATE_|JOB_STATE_)", "", str(value or "")).upper()


class GeminiBatches(BatchAPI):
    """The Gemini API's batch mode: the requests go up as a JSONL file through the Files API, and come back as one. Chat
    goes to ``batchGenerateContent``; embeddings to ``asyncBatchEmbedContent``, one Gemini request per input (a Gemini
    request gives one embedding), joined back into one embeddings reply per request."""

    name = "gemini"
    embeddings = True

    def _base(self) -> str:
        return self.cfg.base_url.rstrip("/")

    def _host(self) -> str:
        m = re.match(r"^(https?://[^/]+)(/.*)?$", self._base())
        return m.group(1) if m else self._base()

    def _version(self) -> str:
        return self._base()[len(self._host()):] or "/v1beta"

    async def submit(self, job, requests):
        def build() -> tuple[bytes, str]:
            if job.get("endpoint") == "embeddings":
                rows = [{"key": f"{key}:{j}:{len(texts)}", "request": gemini.embed_request(text, body)}
                        for key, body in requests for texts in [gemini.embed_inputs(body)] for j, text in enumerate(texts)]
                return _jsonl(rows), "asyncBatchEmbedContent"
            return _jsonl([{"key": key, "request": gemini.chat_to_gemini_request(body)} for key, body in requests]), "batchGenerateContent"

        data, method = await asyncio.to_thread(build)
        start = await self._request("POST", f"{self._host()}/upload{self._version()}/files", body={"file": {"display_name": job["id"]}},
                                    headers={"x-goog-upload-protocol": "resumable", "x-goog-upload-command": "start",
                                             "x-goog-upload-header-content-length": str(len(data)),
                                             "x-goog-upload-header-content-type": "application/jsonl"}, what="starting a file upload")
        url = start.headers.get("x-goog-upload-url")
        if not url:
            raise BackendError(502, f"{self.backend.name}: the Files API gave no upload URL", retryable=True)
        up = await self._json("POST", url, content=data, headers={"x-goog-upload-offset": "0", "x-goog-upload-command": "upload, finalize",
                                                                    "content-type": "application/jsonl"}, what="uploading a batch file")
        name = str((up.get("file") or {}).get("name") or "")
        await self.noted(job, input_file=name)
        try:
            op = await self.create(job, "POST", f"{self._base()}/models/{gemini.model_id(job['model'])}:{method}", what="creating a batch",
                                   body={"batch": {"display_name": job["id"], "input_config": {"file_name": name}}})
        except BaseException:  # the uploaded file isn't left behind (the Files API would keep it for 48 hours)
            await self.gone(job)
            raise
        return await self.made(job, Submitted(str(op.get("name") or (op.get("metadata") or {}).get("name")), {"input_file": name}))

    finds = True

    async def cleanup(self, job):
        name = (job.get("provider") or {}).get("input_file")
        if name:
            try:
                await self._request("DELETE", f"{self._base()}/{name}", what="deleting a batch file")
            except BackendError as e:
                if e.status != 404:
                    raise

    async def find(self, job):
        """The batch whose display name is this job's id (``batches.list``: operations that carry the batch as their
        metadata). The list's order and its ``filter`` grammar aren't documented (December 2026), so it can't stop at the
        submission's window: past FIND_PAGES pages it can't tell (_out_of_pages)."""
        token = None
        for _ in range(FIND_PAGES):
            q = {"pageSize": 100, **({"pageToken": token} if token else {})}
            d = await self._json("GET", f"{self._base()}/batches?{urlencode(q)}", what="listing batches")
            for op in d.get("operations") or d.get("batches") or []:
                if not isinstance(op, dict):
                    continue
                meta = op.get("metadata") or op
                name = op.get("name") or meta.get("name")
                if name and job["id"] in (meta.get("displayName"), meta.get("display_name")):
                    src = (meta.get("inputConfig") or {}).get("fileName")
                    return Submitted(str(name), {"input_file": src or (job.get("provider") or {}).get("input_file")})
            token = d.get("nextPageToken")
            if not token:
                return None
        raise _out_of_pages(self, "batches")

    async def poll(self, job):
        d = await self._json("GET", f"{self._base()}/{job['provider_id']}", what="checking a batch")
        meta = d.get("metadata") or d
        state = _gemini_state(meta.get("state"))
        s = meta.get("batchStats") or {}
        done, failed = int(s.get("successfulRequestCount") or 0), int(s.get("failedRequestCount") or 0)
        out = meta.get("output") or (d.get("response") or {}).get("output") or d.get("response") or {}
        files = {"responses_file": out["responsesFile"]} if out.get("responsesFile") else {}
        ended = state in ("SUCCEEDED", "FAILED", "CANCELLED", "EXPIRED")
        return Polled(ended, state.lower(), _counts(s.get("pendingRequestCount"), done, failed), files, expired=state == "EXPIRED",
                      failed=str((d.get("error") or {}).get("message") or "the provider failed the batch") if state == "FAILED" and not done else None)

    async def results(self, job, want=None):
        f = (job.get("provider") or {}).get("responses_file")
        if not f:
            return
        lines = self._lines(f"{self._host()}/download{self._version()}/{f}:download?alt=media", what="reading batch results")
        if job.get("endpoint") == "embeddings":
            async for o in gemini_embeddings(lines, job.get("model") or ""):
                yield o
            return
        async for d in lines:
            key = str(d.get("key") or (d.get("metadata") or {}).get("key") or "")
            if d.get("error") and not d.get("response"):
                e = d["error"] if isinstance(d["error"], dict) else {"message": str(d["error"])}
                code = e.get("code") if isinstance(e.get("code"), int) else 500
                yield Outcome(key, "errored", code=code, kind=str(e.get("status") or _status_kind(code)), message=str(e.get("message") or ""))
                continue
            yield _chat_outcome(key, gemini.gemini_to_chat_completion(d.get("response") or {}, job.get("model") or ""))

    async def cancel(self, job):
        await self._request("POST", f"{self._base()}/{job['provider_id']}:cancel", body={}, what="cancelling a batch")

    async def purge(self, job):
        p = job.get("provider") or {}
        for path in (job.get("provider_id"), p.get("input_file"), p.get("responses_file")):
            if path:
                try:
                    await self._request("DELETE", f"{self._base()}/{path}", what="deleting a batch")
                except BackendError as e:
                    if e.status != 404:
                        raise


async def gemini_embeddings(lines: AsyncIterator[dict], model: str) -> AsyncIterator[Outcome]:
    """Gemini's embedding results (one per input, keyed ``r<line>:<input>:<inputs>``) joined into one embeddings reply per
    request, as OpenAI's API gives it. A request any of whose inputs failed fails."""
    parts: dict[str, dict[int, dict]] = {}
    counts: dict[str, int] = {}
    errors: dict[str, Outcome] = {}

    def done(key: str) -> Outcome:
        got = parts.pop(key)
        if key in errors:
            return errors.pop(key)
        return Outcome(key, "succeeded", gemini.embeddings_reply([got[j] for j in sorted(got)], model))

    async for d in lines:
        raw = str(d.get("key") or (d.get("metadata") or {}).get("key") or "")
        key, _, rest = raw.partition(":")
        j, _, n = rest.partition(":")
        idx, total = (int(j), int(n)) if j.isdigit() and n.isdigit() else (0, 1)
        counts[key] = total
        got = parts.setdefault(key, {})
        if d.get("error") and not d.get("response"):
            e = d["error"] if isinstance(d["error"], dict) else {"message": str(d["error"])}
            code = e.get("code") if isinstance(e.get("code"), int) else 500
            errors.setdefault(key, Outcome(key, "errored", code=code, kind=str(e.get("status") or _status_kind(code)),
                                           message=str(e.get("message") or "")))
        got[idx] = d.get("response") or {}
        if len(got) >= total:
            yield done(key)
    for key in list(parts):
        if key in errors:
            yield errors.pop(key)
        else:
            yield Outcome(key, "errored", code=502, kind="api_error", message=f"the provider returned {len(parts[key])} of "
                                                                                  f"{counts[key]} embeddings for this request")


# ====================================================================== buckets (Bedrock: S3; Vertex AI: Cloud Storage)


class BucketBatches(BatchAPI):
    """A batch API that reads its input from a bucket and writes its results there (buckets.py). Each job gets its own folder."""

    bucket_class: type[Bucket] = Bucket

    def objects(self) -> Bucket:
        return self.bucket_class(self.cfg.batch.bucket or "", self.backend.client, self.storage_auth(), self.backend.name, self.region())

    def storage_auth(self) -> BackendAuthProvider:
        return self.backend.auth

    def region(self) -> str:
        return ""

    def folder(self, job: dict) -> str:
        return self.objects().name(job["batch_id"], job["id"])

    def bucket(self) -> str:
        return self.objects().bucket

    async def put(self, name: str, data: bytes) -> None:
        await self.objects().put(name, data, "application/jsonl")

    async def list(self, prefix: str) -> list[str]:
        return await self.objects().list(prefix)

    def read(self, name: str) -> AsyncIterator[dict]:
        return self.objects().lines(name)

    async def delete(self, name: str) -> None:
        await self.objects().delete(name)

    async def purge(self, job):
        for name in await self.list(self.folder(job) + "/"):
            await self.delete(name)

    async def cleanup(self, job):
        """The job's input object. Its name follows from the job's id, so it's found even when nothing was noted."""
        await self.delete(f"{(job.get('provider') or {}).get('folder') or self.folder(job)}/input.jsonl")

    async def put_input(self, job: dict, folder: str, data: bytes) -> None:
        await self.noted(job, folder=folder)
        try:
            await self.put(f"{folder}/input.jsonl", data)
        except BaseException:  # a write that failed part way may have left the object
            await self.gone(job)
            raise

    async def make(self, job: dict, url: str, body: dict, auth: BackendAuthProvider | None = None, what: str = "") -> dict:
        try:
            return await self.create(job, "POST", url, body=body, auth=auth, what=what)
        except BaseException:  # refused: the input object isn't left in the bucket
            await self.gone(job)
            raise


# ====================================================================== Bedrock


class BedrockBatches(BucketBatches):
    """Bedrock batch inference for Claude: a JSONL file of InvokeModel bodies in S3, results next to it."""

    name = "bedrock"
    bucket_class = S3Bucket
    max_requests = 100_000
    max_bytes = 1024 * MB
    min_requests = 100  # Bedrock's default quota: fewer records and the job is refused

    def region(self) -> str:
        return self.cfg.batch.region or getattr(self.backend.auth, "region", None) or self.cfg.auth.region or "us-east-1"

    def signer(self, service: str) -> BackendAuthProvider:
        a = self.backend.auth
        return _AwsSigner(a, service, self.region()) if isinstance(a, SigV4Auth) else a

    def storage_auth(self) -> BackendAuthProvider:
        return self.signer("s3")

    def _control(self) -> str:
        return f"https://bedrock.{self.region()}.amazonaws.com"

    async def submit(self, job, requests):
        folder = self.folder(job)
        def build() -> bytes:
            rows = []
            for key, body in requests:
                body = {k: v for k, v in body.items() if k not in ("model", "stream")}
                rows.append({"recordId": key, "modelInput": {"anthropic_version": "bedrock-2023-05-31", **body}})
            return _jsonl(rows)

        await self.put_input(job, folder, await asyncio.to_thread(build))
        # clientRequestToken: Bedrock makes one job per token, so the same create call sent twice can't make two.
        d = await self.make(job, f"{self._control()}/model-invocation-job", auth=self.signer("bedrock"), what="creating a batch job", body={
            "jobName": self.job_name(job), "roleArn": self.cfg.batch.role_arn, "modelId": job["model"], "clientRequestToken": job["id"],
            "inputDataConfig": {"s3InputDataConfig": {"s3Uri": f"s3://{self.bucket()}/{folder}/input.jsonl", "s3InputFormat": "JSONL"}},
            "outputDataConfig": {"s3OutputDataConfig": {"s3Uri": f"s3://{self.bucket()}/{folder}/output/"}},
            "timeoutDurationInHours": 24})
        return await self.made(job, Submitted(str(d.get("jobArn")), {"folder": folder}))

    finds = True

    def job_name(self, job: dict) -> str:
        return re.sub(r"[^a-zA-Z0-9-]", "-", f"mo-{job['id']}")[:63]

    async def find(self, job):
        """The job named for this one (``ListModelInvocationJobs`` with ``nameContains``), or made with its id as the
        client request token."""
        name = self.job_name(job)
        d = await self._json("GET", f"{self._control()}/model-invocation-jobs?{urlencode({'nameContains': name, 'maxResults': 100})}",
                             auth=self.signer("bedrock"), what="listing batch jobs")
        for r in d.get("invocationJobSummaries") or []:
            if isinstance(r, dict) and r.get("jobArn") and (r.get("jobName") == name or r.get("clientRequestToken") == job["id"]):
                return Submitted(str(r["jobArn"]), {"folder": self.folder(job)})
        return None

    async def poll(self, job):
        d = await self._json("GET", f"{self._control()}/model-invocation-job/{quote(job['provider_id'], safe='')}", auth=self.signer("bedrock"),
                             what="checking a batch job")
        status = str(d.get("status") or "")
        ended = status in ("Completed", "PartiallyCompleted", "Failed", "Stopped", "Expired")
        total, ok, bad = (int(d.get(k) or 0) for k in ("totalRecordCount", "successRecordCount", "errorRecordCount"))
        return Polled(ended, status, _counts(max(total - ok - bad, 0) if not ended else 0, ok, bad), expired=status == "Expired",
                      failed=str(d.get("message") or "the provider failed the job") if status == "Failed" and not ok else None)

    async def results(self, job, want=None):
        folder = (job.get("provider") or {}).get("folder") or self.folder(job)
        for name in await self.list(f"{folder}/output/"):
            if not name.endswith(".jsonl.out"):
                continue  # manifest.json.out holds totals only
            async for d in self.read(name):
                key = str(d.get("recordId") or "")
                if d.get("modelOutput") is not None and not d.get("error"):
                    yield Outcome(key, "succeeded", d["modelOutput"])
                else:
                    e = d.get("error") or {}
                    code = int(e.get("errorCode") or 500) if str(e.get("errorCode") or "").isdigit() else 500
                    yield Outcome(key, "errored", code=code, kind=_status_kind(code), message=str(e.get("errorMessage") or "the request failed"))

    async def cancel(self, job):
        await self._request("POST", f"{self._control()}/model-invocation-job/{quote(job['provider_id'], safe='')}/stop",
                            auth=self.signer("bedrock"), what="stopping a batch job")


# ====================================================================== Vertex AI


def _label(value: str) -> str:
    """A Vertex AI label value: lowercase letters, digits, - and _, at most 63 characters."""
    return re.sub(r"[^a-z0-9_-]", "-", str(value).lower())[:63]


class VertexBatches(BucketBatches):
    """Vertex AI batch prediction: Claude (Messages bodies) or Gemini (GenerateContent bodies) in a JSONL file in Cloud Storage.
    Gemini's output echoes each request rather than carrying an id, so the key rides along as a request label."""

    name = "vertex"
    bucket_class = GCSBucket
    max_requests = 200_000
    max_bytes = 1024 * MB

    @property
    def claude(self) -> bool:
        return self.cfg.format == "anthropic"

    def region(self) -> str:
        if self.cfg.batch.region:
            return self.cfg.batch.region
        own = self.cfg.region or "global"
        return "us-central1" if self.claude and own == "global" else own  # partner models have no global batch prediction

    def _host(self) -> str:
        r = self.region()
        return "https://aiplatform.googleapis.com" if r == "global" else f"https://{r}-aiplatform.googleapis.com"

    def _model(self, model: str) -> str:
        return f"publishers/{'anthropic' if self.claude else 'google'}/models/{gemini.model_id(model) if not self.claude else model}"

    def _line(self, key: str, body: dict) -> dict:
        if self.claude:
            body = {k: v for k, v in body.items() if k not in ("model", "stream")}
            return {"custom_id": key, "request": {"anthropic_version": "vertex-2023-10-16", **body}}
        req = gemini.chat_to_gemini_request(body)
        req["labels"] = {**(req.get("labels") or {}), "meritorder_key": key}
        return {"request": req}

    async def submit(self, job, requests):
        folder = self.folder(job)
        await self.put_input(job, folder, await asyncio.to_thread(lambda: _jsonl([self._line(k, b) for k, b in requests])))
        d = await self.make(job, f"{self._host()}/v1/{self._parent()}/batchPredictionJobs", what="creating a batch prediction job", body={
            "displayName": job["id"], "model": self._model(job["model"]),
            "labels": {"meritorder_job": _label(job["id"]), "meritorder_batch": _label(job["batch_id"])},
            "inputConfig": {"instancesFormat": "jsonl", "gcsSource": {"uris": [f"gs://{self.bucket()}/{folder}/input.jsonl"]}},
            "outputConfig": {"predictionsFormat": "jsonl", "gcsDestination": {"outputUriPrefix": f"gs://{self.bucket()}/{folder}/output"}}})
        return await self.made(job, Submitted(str(d.get("name")), {"folder": folder}))

    finds = True

    def _parent(self) -> str:
        return f"projects/{self.cfg.project}/locations/{self.region()}"

    async def find(self, job):
        """The job whose display name is this job's id (the list call's ``filter``)."""
        q = urlencode({"filter": f'displayName="{job["id"]}"', "pageSize": 100})
        d = await self._json("GET", f"{self._host()}/v1/{self._parent()}/batchPredictionJobs?{q}", what="listing batch prediction jobs")
        for r in d.get("batchPredictionJobs") or []:
            if isinstance(r, dict) and r.get("name") and r.get("displayName") == job["id"]:
                return Submitted(str(r["name"]), {"folder": self.folder(job)})
        return None

    async def poll(self, job):
        d = await self._json("GET", f"{self._host()}/v1/{job['provider_id']}", what="checking a batch prediction job")
        state = str(d.get("state") or "").removeprefix("JOB_STATE_")
        s = d.get("completionStats") or {}
        ok, bad, left = (int(s.get(k) or 0) for k in ("successfulCount", "failedCount", "incompleteCount"))
        ended = state in ("SUCCEEDED", "FAILED", "CANCELLED", "EXPIRED", "PARTIALLY_SUCCEEDED")
        out = (d.get("outputInfo") or {}).get("gcsOutputDirectory")
        return Polled(ended, state.lower(), _counts(left if not ended else 0, ok, bad), {"output": out} if out else {},
                      expired=state == "EXPIRED",
                      failed=str((d.get("error") or {}).get("message") or "the provider failed the job") if state == "FAILED" and not ok else None)

    async def results(self, job, want=None):
        p = job.get("provider") or {}
        out = p.get("output")
        prefix = split_bucket(out)[1] + "/" if out else f"{p.get('folder') or self.folder(job)}/output"
        for name in await self.list(prefix):
            if not name.endswith(".jsonl") or "/input.jsonl" in name:
                continue
            async for d in self.read(name):
                req = d.get("request") or {}
                key = str(d.get("custom_id") or (req.get("labels") or {}).get("meritorder_key") or "")
                resp, status = d.get("response"), d.get("status")
                if status or not resp:
                    yield Outcome(key, "errored", code=500, kind="api_error", message=str(status or "the request failed"))
                elif self.claude:
                    yield Outcome(key, "succeeded", resp)
                else:
                    yield _chat_outcome(key, gemini.gemini_to_chat_completion(resp, job.get("model") or ""))

    async def cancel(self, job):
        await self._request("POST", f"{self._host()}/v1/{job['provider_id']}:cancel", body={}, what="cancelling a batch prediction job")

    async def purge(self, job):
        await super().purge(job)
        if not job.get("provider_id"):
            return
        try:
            await self._request("DELETE", f"{self._host()}/v1/{job['provider_id']}", what="deleting a batch prediction job")
        except BackendError as e:
            if e.status != 404:
                raise


# ====================================================================== mock


class MockBatches(BatchAPI):
    """The mock backend's batch API: it answers every request at once, as the live mock would, and keeps the replies in
    the store (Postgres in a real deployment), where any gateway or worker finds them, until the batch's results are deleted.
    Like a provider would, and only for the mock: it's for trying batches out with no keys."""

    name = "mock"
    one_model = False
    embeddings = True

    def _key(self, job: dict) -> str:
        return f"mockbatch:{job['provider_id']}"

    async def submit(self, job, requests):
        pid = f"mockbatch_{uuid.uuid4().hex[:20]}"
        out = []
        for i, (key, body) in enumerate(requests):
            if i % 50 == 0:
                await asyncio.sleep(0)  # the mock answers without waiting for anything: let other requests in between
            if job.get("endpoint") == "embeddings":
                resp = await self.backend.embed(body)
            else:
                resp = await self.backend.send({k: v for k, v in body.items() if k != "stream"}, False, {})
            out.append({"key": key, "body": resp.body})
        await self.store.set_setting(f"mockbatch:{pid}", {"results": out, "at": time.time()})
        return await self.made(job, Submitted(pid, {}))

    async def poll(self, job):
        held = await self.store.get_setting(self._key(job))
        if not held:
            return Polled(True, "ended", _counts(), failed="the mock batch is gone")
        return Polled(True, "ended", _counts(succeeded=len(held["results"])))

    async def results(self, job, want=None):
        held = await self.store.get_setting(self._key(job)) or {}
        for r in held.get("results") or []:
            yield Outcome(r["key"], "succeeded", r["body"])

    async def cancel(self, job):
        return None

    async def purge(self, job):
        await self.store.set_setting(self._key(job), {})


APIS: dict[str, type[BatchAPI]] = {"anthropic": AnthropicBatches, "openai": OpenAIBatches, "azure": AzureBatches, "moonshot": MoonshotBatches,
                                   "mistral": MistralBatches, "openrouter": OpenRouterBatches, "xai": XaiBatches, "gemini": GeminiBatches,
                                   "bedrock": BedrockBatches, "vertex": VertexBatches, "mock": MockBatches}


async def submit_within(api: BatchAPI, job: dict, requests: list[tuple[str, dict]], seconds: float) -> Submitted:
    """``api.submit`` with a time limit (TimeoutError past it). A submission that doesn't finish after the provider made the
    job (the limit, a cancelled task) cancels the provider's job, where the API can: nothing is left running untracked."""
    job.pop("_made", None)
    job.pop("_unsure", None)
    try:
        return await asyncio.wait_for(api.submit(job, requests), seconds)
    except BaseException as e:
        made = job.get("_made")
        if isinstance(e, Unconfirmed):
            raise
        if made and not isinstance(e, BackendError) and api.cancels:
            try:
                await api.cancel({**job, "provider_id": made})
            except Exception as err:  # noqa: BLE001 (reported; the job's row has the provider's id for whoever looks)
                log.warning("batch job %s on %s was made (%s) but its submission didn't finish, and it couldn't be cancelled: %s",
                            job["id"], job.get("backend"), made, err)
        elif not made and job.get("_unsure") and not isinstance(e, asyncio.CancelledError):
            # The provider may have made the job without saying so: ask it, by the job's tag, before anything else is
            # decided. Found: the job is this one's, followed as if the call had answered. Not found (yet): Unconfirmed,
            # and the worker keeps looking. (A shutdown, CancelledError, leaves the row "submitting" for the worker too.)
            why = e.message if isinstance(e, BackendError) else f"no answer within {seconds / 60:g} minutes" if isinstance(e, TimeoutError) else repr(e)
            found = await look_for(api, job)
            if isinstance(found, Submitted):
                log.warning("batch job %s on %s: the create call failed (%s), but the provider has the job (%s): adopted",
                            job["id"], job.get("backend"), why, found.provider_id)
                return await api.made(job, found)
            maybe = f"; {', '.join(found.ids)} could be it" if isinstance(found, Ambiguous) else ""
            raise Unconfirmed(f"{job.get('backend') or api.backend.name}: the provider didn't confirm the job ({why}), and may "
                              f"still have made it{maybe}") from e
        raise


async def find_and_claim(api: BatchAPI, job: dict, take: Callable[[Submitted], Awaitable[bool]]) -> Submitted | Ambiguous | None:
    """``api.find``, and ``take`` (store the provider job's id on the job) for what it found. A lookup without a tag holds
    the account's lock from the list call to the claim, so two jobs never both take one provider job; and the claim is
    atomic in the store as well (unique on backend and provider id). A provider job another job took first is not this
    one's: None. Raises BackendError when the provider can't be asked."""
    if not api.guesses:
        found = await api.find(job)
        return None if isinstance(found, Submitted) and not await take(found) else found
    async with api.find_lock():
        found = await api.find(job)
        return None if isinstance(found, Submitted) and not await take(found) else found


async def look_for(api: BatchAPI, job: dict, seconds: float = 60) -> Submitted | Ambiguous | None:
    """``find_and_claim`` at best effort, right after a create call with no clear answer: None when the provider has no
    such job, or can't be asked now (the worker asks again)."""
    if not api.finds:
        return None
    try:
        return await asyncio.wait_for(find_and_claim(api, job, lambda sub: api.claim(job, sub)), seconds)
    except Exception as e:  # noqa: BLE001 (the worker asks again)
        log.warning("couldn't look batch job %s up at %s: %s", job.get("id"), api.backend.name, e)
        return None


def batch_api_for(backend: Backend, settings: BatchesConfig, store=None, content=None, state=None,
                  backends: dict[str, Backend] | None = None) -> BatchAPI | None:
    """``backends``: every backend of this process, to know which share ``backend``'s provider account (account_of)."""
    api = getattr(backend, "batch_api", None)
    if api == "gpu":
        from .gpu import GpuBatches

        return GpuBatches(backend, settings, store, content) if settings.gpu.enabled else None
    if api not in APIS:
        return None
    account = None
    if backends:
        mine = account_of(backend)
        account = [backend.name] + [n for n, b in backends.items() if n != backend.name and getattr(b, "batch_api", None) == api
                                    and account_of(b) == mine]
    return APIS[api](backend, settings, store, content, state, account)
