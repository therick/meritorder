# ruff: noqa: F811
"""Provider jobs that could run or sit untracked: a submission cut short after the provider took it, an upload left
behind, and an ended job whose results can never be read."""

import asyncio
import json
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from conftest import auth
from test_batch_providers import CHAT, JOB, SETTINGS  # noqa: F401
from test_batch_service import lines, poll, setup  # noqa: F401 (setup: the fixture)

from meritorder.backends.auth import BackendAuthProvider
from meritorder.backends.http import OpenAIBackend
from meritorder.batches import poller as poller_mod
from meritorder.batches.providers import Unconfirmed, batch_api_for, submit_within
from meritorder.config import BackendConfig
from meritorder.store import MemoryStore


def openai_api(handler, store=None):
    bc = BackendConfig.model_validate(
        {"name": "b", "format": "openai", "base_url": "https://api.openai.com/v1"}
    )
    b = OpenAIBackend(bc, BackendAuthProvider())
    b.client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return batch_api_for(b, SETTINGS, store)


async def test_a_create_call_cut_short_keeps_its_upload_and_looks_the_job_up():
    """The create call got no answer: the provider may have made the job, which reads the upload, so the upload stays
    and the provider is asked for the job by its tag. With none (yet), Unconfirmed: the worker keeps looking, and deletes
    the upload when it gives up (test_batch_orphans.py)."""
    seen: list[tuple[str, str]] = []

    async def provider(request: httpx.Request) -> httpx.Response:
        seen.append((request.method, request.url.path))
        if request.method == "POST" and request.url.path == "/v1/files":
            return httpx.Response(200, json={"id": "file-in"})
        if request.method == "POST" and request.url.path == "/v1/batches":
            await asyncio.sleep(3600)  # the create call never answers
        if request.method == "GET" and request.url.path == "/v1/batches":
            return httpx.Response(200, json={"data": [], "has_more": False})
        return httpx.Response(200, json={})

    api = openai_api(provider)
    job = dict(JOB)
    with pytest.raises(Unconfirmed):
        await submit_within(
            api,
            job,
            [("r0", {"model": "m-1", "messages": [{"role": "user", "content": "hi"}]})],
            0.05,
        )
    assert ("GET", "/v1/batches") in seen and not [m for m, _ in seen if m == "DELETE"]
    assert job["provider"]["input_file_id"] == "file-in"


async def test_the_providers_job_id_is_stored_as_soon_as_it_is_known_and_a_cut_short_submission_cancels_it(
    monkeypatch,
):
    store = MemoryStore()
    await store.add_batch_jobs(
        [{**JOB, "backend": "b", "api": "openai", "status": "submitting"}]
    )
    seen: list[tuple[str, str]] = []

    async def provider(request: httpx.Request) -> httpx.Response:
        seen.append((request.method, request.url.path))
        if request.url.path == "/v1/files":
            return httpx.Response(200, json={"id": "file-in"})
        return httpx.Response(200, json={"id": "batch_9", "status": "validating"})

    api = openai_api(provider, store)
    update = store.update_batch_job

    async def slow_after_recording(job_id, *a, **kw):
        out = await update(job_id, *a, **kw)
        if "provider_id" in kw:
            await asyncio.sleep(
                3600
            )  # the submitter stalls right after the id is on the row
        return out

    monkeypatch.setattr(store, "update_batch_job", slow_after_recording)
    job = dict(JOB)
    with pytest.raises(TimeoutError):
        await submit_within(
            api,
            job,
            [("r0", {"model": "m-1", "messages": [{"role": "user", "content": "hi"}]})],
            0.05,
        )
    row = await store.get_batch_job(JOB["id"])
    assert (
        row["provider_id"] == "batch_9"
        and row["provider"]["input_file_id"] == "file-in"
        and row["status"] == "submitting"
    )
    assert (
        "POST",
        "/v1/batches/batch_9/cancel",
    ) in seen  # the provider's job isn't left to run with nobody following it


async def test_a_half_submitted_job_the_provider_has_is_followed_not_failed(setup):  # noqa: F811
    gw, fake, c = setup()
    r = await c.post(
        "/v1/messages/batches",
        headers=auth(),
        json={"requests": lines(("a", "big", "hi"))},
    )
    bid = r.json()["id"]
    job = (await gw.store.batch_jobs(bid))[0]
    # The gateway stopped after the provider's id was stored and before it stored "running".
    gw.store._jobs[job["id"]].update(
        status="submitting", created_at=datetime.now(UTC) - timedelta(hours=1)
    )
    await poll(gw)
    assert gw.store._jobs[job["id"]]["status"] == "running"
    fake.succeed_all()
    await poll(gw)
    done = await gw.store.get_batch(bid)
    assert done["outcome"] == "completed" and [
        row["actual_cost"] > 0 for row in gw.store.ledger if row["batch_id"] == bid
    ] == [True]


async def test_an_ended_job_whose_results_are_gone_is_given_up_and_its_reservation_released(
    setup,
):  # noqa: F811
    gw, fake, c = setup()
    r = await c.post(
        "/v1/messages/batches",
        headers=auth(),
        json={"requests": lines(("a", "big", "hi"), ("b", "big", "there"))},
    )
    bid = r.json()["id"]
    assert (await gw.store.get_batch(bid))["reserved_cost"] > 0
    fake.succeed_all()

    def results_gone(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/results"):
            return httpx.Response(404, json={"error": {"message": "results expired"}})
        return fake(request)

    gw.backends["anthropic"].client = httpx.AsyncClient(
        transport=httpx.MockTransport(results_gone)
    )
    for i in range(poller_mod.GONE_TRIES - 1):
        await poll(gw)
        b = await gw.store.get_batch(bid)
        assert (
            b["status"] == "finalizing" and b["reserved_cost"] > 0
        ), i  # tried again for a while
    await poll(gw)
    b = await gw.store.get_batch(bid)
    assert (
        b["status"] == "ended"
        and b["reserved_cost"] == 0
        and b["counts"]["errored"] == 2
    )
    job = (await gw.store.batch_jobs(bid))[0]
    assert job["status"] == "failed" and "couldn't be read" in job["error"]
    assert await gw.store.batch_reserved(datetime.now(UTC).strftime("%Y-%m")) == 0
    out = [
        json.loads(x)
        for x in (
            await c.get(f"/v1/messages/batches/{bid}/results", headers=auth())
        ).text.splitlines()
    ]
    assert len(out) == 2 and all(o["result"]["type"] == "errored" for o in out)
    assert await poll(gw) == 0  # nothing left to retry


async def test_results_that_fail_for_another_reason_are_tried_for_a_day(setup):  # noqa: F811
    gw, fake, c = setup()
    r = await c.post(
        "/v1/messages/batches",
        headers=auth(),
        json={"requests": lines(("a", "big", "hi"))},
    )
    bid = r.json()["id"]
    fake.succeed_all()
    down = {"on": True}

    def results_down(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/results") and down["on"]:
            return httpx.Response(500, json={"error": {"message": "down"}})
        return fake(request)

    gw.backends["anthropic"].client = httpx.AsyncClient(
        transport=httpx.MockTransport(results_down)
    )
    for _ in range(poller_mod.GONE_TRIES + 3):
        await poll(gw)
    assert (await gw.store.get_batch(bid))[
        "status"
    ] == "finalizing"  # an outage isn't a lost result
    job = (await gw.store.batch_jobs(bid))[0]
    gw.store._jobs[job["id"]]["ended_at"] -= poller_mod.RESULTS_WAIT
    await poll(gw)
    b = await gw.store.get_batch(bid)
    assert (
        b["status"] == "ended"
        and b["reserved_cost"] == 0
        and b["counts"]["errored"] == 1
    )
