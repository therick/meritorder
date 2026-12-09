# ruff: noqa: F811
"""Provider jobs and uploads a submission could leave behind (decision 108).

* A create call that got no clear answer (it timed out, the connection dropped after the request went out) may still have
  made the provider's job. The provider is asked for the job tagged with this one's id: found, it's adopted; not found,
  the job stays "submitting" and its requests go nowhere else, so nothing runs twice.
* A gateway that stopped after the provider made the job and before its id was stored: the worker finds the job the
  same way, and adopts it, so its results and ledger rows come through.
* No such job after the grace period: the job fails at no cost and what it uploaded is deleted.
* A create call the provider refused: what was uploaded for it (a Files API file, a bucket object) is deleted at once,
  and a cleanup that fails doesn't hide why. Failed submissions left from before are swept by the retention pass.
"""

import json
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from conftest import auth
from test_batch_providers import JOB, SETTINGS, Fake, wire
from test_batch_service import lines, poll, setup  # noqa: F401 (setup: the fixture)

from meritorder.backends.auth import BackendAuthProvider
from meritorder.backends.base import BackendError
from meritorder.batches import poller as poller_mod
from meritorder.batches.providers import Unconfirmed, _when, submit_within

BODY = {
    "model": "m-1",
    "max_tokens": 5,
    "messages": [{"role": "user", "content": "hi"}],
}
NOW = datetime.now(UTC)


def timed_out(request: httpx.Request) -> httpx.Response:
    raise httpx.ReadTimeout(
        "the provider took the request and never answered", request=request
    )


def unreachable(request: httpx.Request) -> httpx.Response:
    raise httpx.ConnectError("connection refused", request=request)


def job(**kw) -> dict:
    return {**JOB, "created_at": NOW, "request_count": 1, **kw}


# Each provider: its config, its fake (upload routes, a create call, and a list call that has the job tagged with
# bj_1), the id the lookup should find, and the upload the provider should have deleted when the create is refused.
GCS_INPUT = r"/storage/v1/b/bkt/o/pre%2Fbatch_1%2Fbj_1%2Finput.jsonl$"
S3_INPUT = r"^/pre/batch_1/bj_1/input.jsonl$"


def openai_like(create: str, listing: str, listed: dict) -> Fake:
    return (
        Fake()
        .on("POST", r"/v1/files$", httpx.Response(200, json={"id": "file-in"}))
        .on("GET", listing, httpx.Response(200, json=listed))
        .on(
            "DELETE", r"/v1/files/file-in$", httpx.Response(200, json={"deleted": True})
        )
        .on("POST", create, timed_out)
    )


def gemini_fake() -> Fake:
    return (
        Fake()
        .on(
            "POST",
            r"^/upload/v1beta/files$",
            httpx.Response(
                200, headers={"x-goog-upload-url": "https://upload.example/u1"}, json={}
            ),
        )
        .on(
            "POST", r"^/u1$", httpx.Response(200, json={"file": {"name": "files/in-1"}})
        )
        .on(
            "GET",
            r"^/v1beta/batches\?pageSize=100$",
            httpx.Response(
                200,
                json={
                    "operations": [
                        {"name": "batches/other", "metadata": {"displayName": "bj_0"}},
                        {
                            "name": "batches/b1",
                            "metadata": {
                                "displayName": "bj_1",
                                "inputConfig": {"fileName": "files/in-1"},
                            },
                        },
                    ]
                },
            ),
        )
        .on("DELETE", r"^/v1beta/files/in-1$", httpx.Response(200, json={}))
        .on("POST", r":batchGenerateContent$", timed_out)
    )


def vertex_fake() -> Fake:
    return (
        Fake()
        .on(
            "POST",
            r"^/upload/storage/v1/b/bkt/o\?uploadType=media",
            httpx.Response(200, json={}),
        )
        .on(
            "GET",
            r"/batchPredictionJobs\?filter=displayName%3D%22bj_1%22",
            httpx.Response(
                200,
                json={
                    "batchPredictionJobs": [
                        {
                            "name": "projects/p/locations/us-east5/batchPredictionJobs/77",
                            "displayName": "bj_1",
                        }
                    ]
                },
            ),
        )
        .on("DELETE", GCS_INPUT, httpx.Response(204))
        .on("POST", r"/batchPredictionJobs$", timed_out)
    )


def bedrock_fake() -> Fake:
    return (
        Fake()
        .on("PUT", S3_INPUT, httpx.Response(200))
        .on(
            "GET",
            r"^/model-invocation-jobs\?nameContains=mo-bj-1",
            httpx.Response(
                200,
                json={
                    "invocationJobSummaries": [
                        {"jobName": "mo-bj-10", "jobArn": "arn:other"},
                        {
                            "jobName": "mo-bj-1",
                            "jobArn": "arn:aws:bedrock:us-west-2:1:model-invocation-job/abc",
                        },
                    ]
                },
            ),
        )
        .on("DELETE", S3_INPUT, httpx.Response(204))
        .on("POST", r"^/model-invocation-job$", timed_out)
    )


PROVIDERS = {
    "openai": (
        {"format": "openai", "base_url": "https://api.openai.com/v1"},
        lambda: openai_like(
            r"/v1/batches$",
            r"/v1/batches\?limit=100$",
            {
                "has_more": False,
                "data": [
                    {
                        "id": "batch_other",
                        "metadata": {"meritorder_job": "bj_0"},
                        "created_at": int(NOW.timestamp()),
                    },
                    {
                        "id": "batch_9",
                        "metadata": {"meritorder_job": "bj_1"},
                        "input_file_id": "file-in",
                        "created_at": int(NOW.timestamp()),
                    },
                ],
            },
        ),
        "batch_9",
        r"/v1/files/file-in$",
    ),
    "mistral": (
        {"format": "openai", "base_url": "https://api.mistral.ai/v1"},
        lambda: openai_like(
            r"/v1/batch/jobs$",
            r"/v1/batch/jobs\?page=0&page_size=100&created_after=",
            {
                "data": [
                    {
                        "id": "job-m",
                        "metadata": {"meritorder_job": "bj_1"},
                        "input_files": ["file-in"],
                    }
                ]
            },
        ),
        "job-m",
        r"/v1/files/file-in$",
    ),
    "gemini": (
        {
            "format": "openai",
            "api": "gemini",
            "base_url": "https://generativelanguage.googleapis.com/v1beta",
        },
        gemini_fake,
        "batches/b1",
        r"^/v1beta/files/in-1$",
    ),
    "vertex": (
        {
            "format": "anthropic",
            "flavor": "vertex",
            "project": "p",
            "batch": {"bucket": "gs://bkt/pre", "region": "us-east5"},
        },
        vertex_fake,
        "projects/p/locations/us-east5/batchPredictionJobs/77",
        GCS_INPUT,
    ),
    "bedrock": (
        {
            "format": "anthropic",
            "base_url": "https://bedrock-mantle.us-west-2.api.aws/anthropic",
            "auth": {"type": "aws_sigv4", "region": "us-west-2"},
            "batch": {
                "bucket": "s3://bkt/pre",
                "role_arn": "arn:aws:iam::1:role/batch",
            },
        },
        bedrock_fake,
        "arn:aws:bedrock:us-west-2:1:model-invocation-job/abc",
        S3_INPUT,
    ),
    "anthropic": (
        {"format": "anthropic", "base_url": "https://api.anthropic.com"},
        lambda: (
            Fake()
            .on(
                "GET",
                r"^/v1/messages/batches\?limit=1000$",
                httpx.Response(
                    200,
                    json={
                        "has_more": False,
                        "data": [
                            {
                                "id": "msgbatch_9",
                                "created_at": NOW.isoformat().replace("+00:00", "Z"),
                                "request_counts": {"processing": 1},
                            },
                            {
                                "id": "msgbatch_old",
                                "created_at": "2026-01-01T00:00:00Z",
                                "request_counts": {"processing": 1},
                            },
                        ],
                    },
                ),
            )
            .on("POST", r"^/v1/messages/batches$", timed_out)
        ),
        "msgbatch_9",
        None,
    ),
    "openrouter": (
        {"format": "openai", "base_url": "https://openrouter.ai/api/v1"},
        lambda: (
            Fake()
            .on(
                "GET",
                r"^/api/v1/batches\?limit=100$",
                httpx.Response(
                    200,
                    json={
                        "data": [
                            {
                                "id": "orb_9",
                                "model": "m-1",
                                "created_at": int(NOW.timestamp()),
                                "request_counts": {"total": 1},
                            },
                            {
                                "id": "orb_2",
                                "model": "m-1",
                                "created_at": int(NOW.timestamp()),
                                "request_counts": {"total": 7},
                            },
                        ]
                    },
                ),
            )
            .on("POST", r"^/api/v1/batches$", timed_out)
        ),
        "orb_9",
        None,
    ),
}


def api_for(name: str, fake: Fake):
    cfg = PROVIDERS[name][0]
    return wire(cfg, fake, BackendAuthProvider())[
        1
    ]  # plain auth: never the developer's own cloud credentials


@pytest.mark.parametrize("name", list(PROVIDERS))
async def test_a_create_call_that_timed_out_after_the_provider_made_the_job_adopts_it(
    name,
):
    cfg, make, pid, upload = PROVIDERS[name]
    fake = make()
    api = api_for(name, fake)
    assert api.finds
    j = job()
    sub = await submit_within(api, j, [("r0", BODY)], 5)
    assert (
        sub.provider_id == pid
    )  # the provider's job, found by its tag: followed, not lost, and not submitted again
    assert (
        len(
            [
                r
                for r in fake.requests
                if r.method == "POST"
                and not r.url.path.endswith(("/files", "/u1", "/o"))
            ]
        )
        == 1
    )
    if upload:
        assert not fake.sent(
            "DELETE", upload
        )  # the adopted job reads its upload: it stays


@pytest.mark.parametrize("name", list(PROVIDERS))
async def test_a_create_call_that_timed_out_with_no_job_at_the_provider_is_unconfirmed_and_keeps_its_upload(
    name,
):
    cfg, make, pid, upload = PROVIDERS[name]
    fake = make()
    for method, rx, _ in list(fake.routes):  # the list call finds nothing
        if method == "GET":
            fake.on("GET", rx.pattern, httpx.Response(200, json={}))
    api = api_for(name, fake)
    with pytest.raises(Unconfirmed, match="didn't confirm the job"):
        await submit_within(api, job(), [("r0", BODY)], 5)
    if upload:
        assert not fake.sent("DELETE", upload)


@pytest.mark.parametrize("name", [n for n, p in PROVIDERS.items() if p[3]])
async def test_a_refused_create_call_deletes_its_upload_and_a_failing_cleanup_does_not_hide_why(
    name,
):
    cfg, make, pid, upload = PROVIDERS[name]
    fake = make()
    for method, rx, reply in list(fake.routes):
        if reply is timed_out:
            fake.on(
                "POST",
                rx.pattern,
                httpx.Response(
                    400, json={"error": {"message": "model not available for batch"}}
                ),
            )
    api = api_for(name, fake)
    with pytest.raises(BackendError, match="model not available"):
        await submit_within(api, job(), [("r0", BODY)], 5)
    assert fake.sent("DELETE", upload)
    assert not [
        r for r in fake.requests if r.method == "GET"
    ]  # a clear refusal: nothing to look up
    fake.on(
        "DELETE",
        upload,
        httpx.Response(500, json={"error": {"message": "storage down"}}),
    )
    with pytest.raises(BackendError, match="model not available"):
        await submit_within(api, job(), [("r0", BODY)], 5)
    # A connection never made sent nothing: refused as clearly, the upload deleted.
    fake.on("DELETE", upload, httpx.Response(204))
    for method, rx, reply in list(fake.routes):
        if method == "POST" and rx.pattern in (
            r"/v1/batches$",
            r"/v1/batch/jobs$",
            r":batchGenerateContent$",
            r"/batchPredictionJobs$",
            r"^/model-invocation-job$",
        ):
            fake.on("POST", rx.pattern, unreachable)
    before = len(fake.sent("DELETE", upload))
    with pytest.raises(BackendError, match="ConnectError"):
        await submit_within(api, job(), [("r0", BODY)], 5)
    assert len(fake.sent("DELETE", upload)) == before + 1


async def test_a_gateway_504_is_unsure_but_a_provider_503_is_a_refusal():
    fake = PROVIDERS["openai"][1]()
    fake.on(
        "POST",
        r"/v1/batches$",
        httpx.Response(503, json={"error": {"message": "overloaded"}}),
    )
    api = api_for("openai", fake)
    with pytest.raises(BackendError, match="overloaded"):
        await submit_within(api, job(), [("r0", BODY)], 5)
    assert fake.sent("DELETE", r"/v1/files/file-in$") and not fake.sent(
        "GET", r"/v1/batches"
    )
    fake.on(
        "POST",
        r"/v1/batches$",
        httpx.Response(504, json={"error": {"message": "upstream timed out"}}),
    )
    assert (await submit_within(api, job(), [("r0", BODY)], 5)).provider_id == "batch_9"


async def test_anthropic_lookup_adopts_only_one_unfollowed_match():
    """Anthropic's batches carry no tag: a batch another job already follows is not taken, and two candidates are none."""
    from meritorder.store import MemoryStore

    two = {
        "has_more": False,
        "data": [
            {
                "id": f"msgbatch_{i}",
                "created_at": NOW.isoformat(),
                "request_counts": {"processing": 1},
            }
            for i in (1, 2)
        ],
    }
    fake = Fake().on(
        "GET", r"^/v1/messages/batches\?limit=1000$", httpx.Response(200, json=two)
    )
    store = MemoryStore()
    b = wire(PROVIDERS["anthropic"][0], fake)[0]
    from meritorder.batches.providers import batch_api_for

    api = batch_api_for(b, SETTINGS, store)
    assert (await api.find(job())).ids == ["msgbatch_1", "msgbatch_2"]  # two could be it: Ambiguous, never "none"
    await store.add_batch_jobs(
        [
            {
                **JOB,
                "id": "bj_0",
                "backend": "b",
                "api": "anthropic",
                "status": "running",
                "provider_id": "msgbatch_1",
            }
        ]
    )
    assert (await api.find(job())).provider_id == "msgbatch_2"
    assert await api.find(job(request_count=5)) is None  # another size
    assert (
        await api.find(job(created_at=NOW - timedelta(days=2))) is None
    )  # another time


def test_provider_timestamps():
    assert (
        _when(1_700_000_000)
        == _when("1700000000")
        == _when(1_700_000_000_000)
        == datetime.fromtimestamp(1_700_000_000, UTC)
    )
    assert _when("2026-12-08T10:00:00.123456789Z") == datetime(
        2026, 12, 8, 10, 0, 0, 123456, UTC
    )
    assert _when("") is None and _when("not a time") is None


# ---------------------------------------------------------------- the worker


class Listing:
    """Anthropic's fake (test_batch_service) with its list call: the batches the provider has made."""

    def __init__(self, fake):
        self.fake, self.made = fake, []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.method == "GET" and request.url.path == "/v1/messages/batches":
            return httpx.Response(200, json={"has_more": False, "data": self.made})
        return self.fake(request)


def anthropic_listing(gw, fake) -> Listing:
    listing = Listing(fake)
    gw.backends["anthropic"].client = httpx.AsyncClient(
        transport=httpx.MockTransport(listing)
    )
    return listing


async def test_a_job_made_before_the_gateway_stopped_is_found_by_the_worker_and_settled(
    setup,
):  # noqa: F811
    """The crash case: the provider made the job, and the gateway stopped before its id was stored."""
    gw, fake, c = setup()
    listing = anthropic_listing(gw, fake)
    r = await c.post(
        "/v1/messages/batches",
        headers=auth(),
        json={"requests": lines(("a", "big", "hi"))},
    )
    bid = r.json()["id"]
    job_ = next(
        j for j in await gw.store.batch_jobs(bid) if j["backend"] == "anthropic"
    )
    started = datetime.now(UTC) - poller_mod.STUCK - timedelta(minutes=1)
    gw.store._jobs[job_["id"]].update(
        status="submitting", provider_id=None, created_at=started
    )
    listing.made = [
        {
            "id": "msgbatch_up",
            "created_at": (started + timedelta(seconds=3)).isoformat(),
            "request_counts": {"processing": 1},
        }
    ]
    posts = len(
        [
            q
            for q in fake.requests
            if q.method == "POST" and q.url.path == "/v1/messages/batches"
        ]
    )
    await poll(gw)
    row = gw.store._jobs[job_["id"]]
    assert (
        row["status"] == "running"
        and row["provider_id"] == "msgbatch_up"
        and row["provider"].get("adopted")
    )
    assert (
        len(
            [
                q
                for q in fake.requests
                if q.method == "POST" and q.url.path == "/v1/messages/batches"
            ]
        )
        == posts
    )  # never sent twice
    fake.succeed_all()
    await poll(gw)
    done = await gw.store.get_batch(bid)
    assert done["outcome"] == "completed" and [
        row["actual_cost"] > 0 for row in gw.store.ledger if row["batch_id"] == bid
    ] == [True]


async def test_an_unconfirmed_job_is_adopted_when_it_shows_up_at_the_provider(
    setup, monkeypatch
):  # noqa: F811
    """The timeout case end to end: the create call hangs, the job stays "submitting", the provider lists it later."""
    from meritorder.batches import service

    gw, fake, c = setup()
    monkeypatch.setattr(service, "SUBMIT_LIMIT", timedelta(seconds=0.05))
    listing = anthropic_listing(gw, fake)

    async def hangs(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path == "/v1/messages/batches":
            import asyncio

            fake(request)  # the provider makes the job ...
            await asyncio.sleep(1)  # ... and the answer never comes
        return listing(request)

    gw.backends["anthropic"].client = httpx.AsyncClient(
        transport=httpx.MockTransport(hangs)
    )
    r = await c.post(
        "/v1/messages/batches",
        headers=auth(),
        json={"requests": lines(("a", "big", "hi"))},
    )
    bid = r.json()["id"]
    job_ = next(
        j for j in await gw.store.batch_jobs(bid) if j["backend"] == "anthropic"
    )
    assert (
        job_["status"] == "submitting"
        and job_["provider"]["unconfirmed"]
        and job_["provider_id"] is None
    )
    assert len(await gw.store.batch_jobs(bid)) == 1  # its request went nowhere else
    await poll(gw)  # not listed yet: looked for again later
    assert gw.store._jobs[job_["id"]]["status"] == "submitting"
    listing.made = [
        {
            "id": "msgbatch_up",
            "created_at": datetime.now(UTC).isoformat(),
            "request_counts": {"processing": 1},
        }
    ]
    await poll(gw)
    assert (
        gw.store._jobs[job_["id"]]["provider_id"] == "msgbatch_up"
        and gw.store._jobs[job_["id"]]["status"] == "running"
    )
    fake.succeed_all()
    await poll(gw)
    assert (await gw.store.get_batch(bid))["outcome"] == "completed"


async def test_no_job_at_the_provider_after_the_grace_period_fails_the_job_at_no_cost(
    setup,
):  # noqa: F811
    gw, fake, c = setup()
    anthropic_listing(gw, fake)
    r = await c.post(
        "/v1/messages/batches",
        headers=auth(),
        json={"requests": lines(("a", "big", "hi"))},
    )
    bid = r.json()["id"]
    job_ = next(
        j for j in await gw.store.batch_jobs(bid) if j["backend"] == "anthropic"
    )
    row = gw.store._jobs[job_["id"]]
    row.update(
        status="submitting",
        provider_id=None,
        created_at=datetime.now(UTC) - poller_mod.STUCK - timedelta(minutes=1),
        provider={
            **row["provider"],
            "unconfirmed": "anthropic: the provider didn't confirm the job",
        },
    )
    await poll(gw)
    assert row["status"] == "submitting"  # inside the grace period: asked again later
    assert row["next_poll_at"] > datetime.now(UTC)
    row["created_at"] = (
        datetime.now(UTC) - poller_mod.ADOPT_GRACE - timedelta(minutes=1)
    )
    await poll(gw)
    assert row["status"] == "failed" and "has no job made for" in row["error"]
    done = await gw.store.get_batch(bid)
    assert (
        done["status"] == "ended"
        and done["outcome"] == "failed"
        and done["reserved_cost"] == 0
    )
    assert [
        row["actual_cost"] for row in gw.store.ledger if row["batch_id"] == bid
    ] == [0]


async def test_a_provider_that_cannot_be_asked_is_asked_again_rather_than_failed(setup):  # noqa: F811
    gw, fake, c = setup()
    r = await c.post(
        "/v1/messages/batches",
        headers=auth(),
        json={"requests": lines(("a", "big", "hi"))},
    )
    bid = r.json()["id"]
    job_ = next(
        j for j in await gw.store.batch_jobs(bid) if j["backend"] == "anthropic"
    )
    row = gw.store._jobs[job_["id"]]
    row.update(
        status="submitting",
        provider_id=None,
        created_at=datetime.now(UTC) - poller_mod.ADOPT_GRACE - timedelta(minutes=1),
    )

    def down(request):
        if request.method == "GET" and request.url.path == "/v1/messages/batches":
            return httpx.Response(
                403, json={"error": {"message": "no permission to list"}}
            )
        return fake(request)

    gw.backends["anthropic"].client = httpx.AsyncClient(
        transport=httpx.MockTransport(down)
    )
    await poll(gw)
    assert row["status"] == "submitting" and row["failures"] == 1
    row["created_at"] = datetime.now(UTC) - poller_mod.GIVE_UP - timedelta(minutes=1)
    await poll(gw)
    assert row["status"] == "failed"


# ---------------------------------------------------------------- a bucket provider in the gateway: cleanup and the sweep

VERTEX = {
    "format": "anthropic",
    "flavor": "vertex",
    "project": "p",
    "region": "us-east5",
    "batch": {"bucket": "gs://bkt/pre"},
}


def with_vertex(setup):  # noqa: F811
    gw, fake, c = setup(
        backends__vtx=VERTEX,
        models__big__routes=[
            {"backend": "vtx", "model": "claude-x", "price": {"input": 3, "output": 15}}
        ],
    )
    vfake = (
        Fake()
        .on(
            "POST",
            r"^/upload/storage/v1/b/bkt/o\?uploadType=media",
            httpx.Response(200, json={}),
        )
        .on("POST", r"/batchPredictionJobs$", timed_out)
        .on("GET", r"/batchPredictionJobs\?filter=", httpx.Response(200, json={}))
        .on("DELETE", r"/storage/v1/b/bkt/o/", httpx.Response(204))
    )
    b = gw.backends["vtx"]
    b.auth = BackendAuthProvider()
    b.client = httpx.AsyncClient(transport=httpx.MockTransport(vfake))
    return gw, vfake, c


async def test_an_unconfirmed_bucket_job_found_nowhere_deletes_its_input_when_it_fails(
    setup,
):  # noqa: F811
    gw, vfake, c = with_vertex(setup)
    r = await c.post(
        "/v1/messages/batches",
        headers=auth(),
        json={"requests": lines(("a", "big", "hi"))},
    )
    assert r.status_code == 200, r.text
    bid = r.json()["id"]
    job_ = (await gw.store.batch_jobs(bid))[0]
    assert job_["status"] == "submitting" and job_["provider"]["folder"].endswith(
        job_["id"]
    )
    assert not vfake.sent("DELETE", r"")  # the provider may be reading it
    gw.store._jobs[job_["id"]]["created_at"] = (
        datetime.now(UTC) - poller_mod.ADOPT_GRACE - timedelta(minutes=1)
    )
    await poll(gw)
    assert gw.store._jobs[job_["id"]]["status"] == "failed"
    assert vfake.sent("DELETE", rf"/o/pre%2F{bid}%2F{job_['id']}%2Finput.jsonl$")
    create = json.loads(vfake.sent("POST", r"/batchPredictionJobs$")[0].content)
    assert create["displayName"] == job_["id"] and create["labels"] == {
        "meritorder_job": job_["id"],
        "meritorder_batch": bid,
    }


async def test_the_retention_pass_sweeps_uploads_left_by_failed_submissions(setup):  # noqa: F811
    """A failed job from before this fix: no provider id, its input object still in the bucket."""
    gw, vfake, c = with_vertex(setup)
    vfake.on(
        "POST",
        r"/batchPredictionJobs$",
        httpx.Response(400, json={"error": {"message": "quota"}}),
    )
    vfake.on(
        "DELETE",
        r"/storage/v1/b/bkt/o/",
        httpx.Response(500, json={"error": {"message": "storage down"}}),
    )
    r = await c.post(
        "/v1/messages/batches",
        headers=auth(),
        json={"requests": lines(("a", "big", "hi"))},
    )
    assert (
        r.status_code == 502 and "quota" in r.text
    )  # refused; the cleanup failed and didn't hide why
    (bid,) = gw.store._batches
    b = await gw.store.get_batch(bid)
    assert b["status"] == "ended" and b["outcome"] == "failed"
    job_ = (await gw.store.batch_jobs(bid))[0]
    gw.store._batches[bid]["ended_at"] = datetime.now(UTC) - timedelta(days=30)
    vfake.on("DELETE", r"/storage/v1/b/bkt/o/", httpx.Response(204))
    before = len(vfake.sent("DELETE", r""))
    assert await poller_mod.BatchPoller(gw).purge() == 1
    assert (
        len(vfake.sent("DELETE", rf"/o/pre%2F{bid}%2F{job_['id']}%2Finput.jsonl$")) > 0
        and len(vfake.sent("DELETE", r"")) == before + 1
    )
    assert gw.store._jobs[job_["id"]]["purged_at"] is not None
