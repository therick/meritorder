# ruff: noqa: F811
"""A GPU's batch requests reach a provider once, whatever happens to the worker handing them on: its lease is renewed
while it works, the requests move to the provider's job in the write that makes it, and the submission has a time limit."""

import asyncio
from datetime import UTC, datetime, timedelta

from conftest import auth
from test_batch_gpu import lines, run, setup  # noqa: F401 (setup: the fixture)

from meritorder.batches import poller as poller_mod
from meritorder.batches import service
from meritorder.batches.poller import LEASE_SECONDS, BatchPoller
from meritorder.batches.providers import MockBatches


async def gpu_batch_past_handoff(gw, c, n: int = 4) -> tuple[dict, dict]:
    b = (
        await c.post(
            "/v1/messages/batches", headers=auth(), json={"requests": lines(n)}
        )
    ).json()
    assert b["meritorder"]["providers"] == {"gpu": n}
    gw.store._batches[b["id"]]["created_at"] -= timedelta(
        hours=13
    )  # past handoff_hours: the next slice hands the work on
    return b, next(iter(gw.store._jobs.values()))


async def test_a_second_worker_that_takes_the_gpu_job_during_a_handoff_finds_nothing_to_hand_on(
    setup, monkeypatch
):  # noqa: F811
    gw, vllm, c = setup()
    b, gpu_job = await gpu_batch_past_handoff(gw, c)
    submitted: list[list[str]] = []
    slow = asyncio.Event()
    real_submit = MockBatches.submit

    async def submit(self, job, requests):
        first = not submitted
        submitted.append([k for k, _ in requests])
        sub = await real_submit(
            self, job, requests
        )  # the provider has the job from here on
        if first:
            await slow.wait()  # ... but its answer reaches worker 1 late
        return sub

    monkeypatch.setattr(MockBatches, "submit", submit)
    w1, w2 = BatchPoller(gw, "worker-1"), BatchPoller(gw, "worker-2")
    t1 = asyncio.create_task(w1.run_once())
    for _ in range(50):
        await asyncio.sleep(0)
        if submitted:
            break
    assert (
        len(submitted) == 1
        and gw.store._jobs[gpu_job["id"]]["lease_owner"] == "worker-1"
    )
    # Worker 1's lease runs out all the same (a worker that stalled, say), and worker 2 takes the GPU job.
    gw.store._jobs[gpu_job["id"]]["lease_until"] = datetime.now(UTC) - timedelta(
        seconds=1
    )
    await w2.run_once()
    slow.set()
    await t1

    assert len(submitted) == 1, "the requests went to the provider once"
    provider_jobs = [j for j in gw.store._jobs.values() if j["api"] == "mock"]
    assert (
        len(provider_jobs) == 1
        and provider_jobs[0]["status"] == "running"
        and provider_jobs[0]["request_count"] == 4
    )
    assert len(await gw.store.batch_lines(b["id"], provider_jobs[0]["id"])) == 4
    await run(gw, 3)
    done = await gw.store.get_batch(b["id"])
    assert (
        done["status"] == "ended"
        and done["counts"]["succeeded"] == 4
        and done["reserved_cost"] == 0
    )
    rows = [r for r in gw.store.ledger if r["batch_id"] == b["id"]]
    ran = len(
        (await gw.store.get_setting(f"mockbatch:{provider_jobs[0]['provider_id']}"))[
            "results"
        ]
    )
    assert (
        ran == 4 and len(rows) == 4
    )  # every request the provider ran is in the ledger


async def test_the_lease_is_renewed_while_a_job_is_worked_and_a_lost_job_is_left_alone(
    setup,
):  # noqa: F811
    gw, vllm, c = setup()
    b, gpu_job = await gpu_batch_past_handoff(gw, c)
    w1 = BatchPoller(gw, "worker-1")
    (claimed,) = await gw.store.claim_batch_jobs("worker-1", 20, LEASE_SECONDS)
    gw.store._jobs[claimed["id"]]["lease_until"] = datetime.now(UTC) + timedelta(
        seconds=5
    )  # nearly out
    w1.held = {claimed["id"]}
    beat = asyncio.create_task(w1.hold(every=0.01))
    await asyncio.sleep(0.05)
    assert gw.store._jobs[claimed["id"]]["lease_until"] > datetime.now(UTC) + timedelta(
        seconds=LEASE_SECONDS - 60
    )
    assert (
        await gw.store.claim_batch_jobs("worker-2", 20, LEASE_SECONDS) == []
    )  # so nobody else gets it
    # Another worker has it after all (this one was stalled past its lease): the heartbeat sees it, and nothing is handed on.
    gw.store._jobs[claimed["id"]]["lease_owner"] = "worker-2"
    await asyncio.sleep(0.05)
    beat.cancel()
    assert claimed["id"] in w1.lost
    try:
        await w1.process(claimed)
        raise AssertionError("worked on a job another worker holds")
    except poller_mod.LostLease:
        pass
    assert [j for j in gw.store._jobs.values() if j["api"] == "mock"] == []
    assert all(
        ln["job_id"] == gpu_job["id"] for ln in await gw.store.batch_lines(b["id"])
    )


async def test_a_pass_skips_a_claimed_job_another_worker_took_while_earlier_jobs_ran(
    setup, monkeypatch
):  # noqa: F811
    gw, vllm, c = setup()
    b, gpu_job = await gpu_batch_past_handoff(gw, c)
    w1 = BatchPoller(gw, "worker-1")
    claim = gw.store.claim_batch_jobs

    async def claim_then_lose(owner, limit, lease):
        jobs = await claim(owner, limit, lease)
        for j in jobs:
            gw.store._jobs[j["id"]]["lease_owner"] = "worker-2"
        return jobs

    monkeypatch.setattr(gw.store, "claim_batch_jobs", claim_then_lose)
    assert await w1.run_once() == 1
    assert [j for j in gw.store._jobs.values() if j["api"] == "mock"] == []
    assert (
        gw.store._jobs[gpu_job["id"]]["lease_owner"] == "worker-2"
        and gw.store._jobs[gpu_job["id"]]["failures"] == 0
    )


async def test_a_handoff_submission_has_a_time_limit_and_a_job_the_provider_made_is_cancelled(
    setup, monkeypatch
):  # noqa: F811
    gw, vllm, c = setup()
    b, gpu_job = await gpu_batch_past_handoff(gw, c)
    real_submit = MockBatches.submit
    cancelled: list[str] = []

    async def submit(self, job, requests):
        await real_submit(
            self, job, requests
        )  # the provider made the job (its id is recorded) ...
        await asyncio.sleep(3600)  # ... and then never answers

    async def cancel(self, job):
        cancelled.append(job["provider_id"])

    monkeypatch.setattr(MockBatches, "submit", submit)
    monkeypatch.setattr(MockBatches, "cancel", cancel)
    monkeypatch.setattr(service, "SUBMIT_LIMIT", timedelta(seconds=0.05))
    await run(gw)
    (job,) = [j for j in gw.store._jobs.values() if j["api"] == "mock"]
    assert job["status"] == "failed" and "didn't take the job within" in job["error"]
    assert cancelled == [job["provider_id"]] and job["provider_id"].startswith(
        "mockbatch_"
    )  # not left running untracked
    done = await gw.store.get_batch(b["id"])
    assert (
        done["status"] == "ended"
        and done["counts"]["errored"] == 4
        and done["reserved_cost"] == 0
    )
    out = await c.get(f"/v1/messages/batches/{b['id']}/results", headers=auth())
    assert out.text.count("didn't take the job within") == 4


async def test_a_worker_that_died_after_the_provider_took_the_handoff_leaves_a_job_that_is_followed(
    setup, monkeypatch
):  # noqa: F811
    gw, vllm, c = setup()
    b, gpu_job = await gpu_batch_past_handoff(gw, c)
    real_submit = MockBatches.submit

    async def submit(self, job, requests):
        await real_submit(self, job, requests)
        raise KeyboardInterrupt  # the worker dies here: the provider has the job, the worker never stored "running"

    monkeypatch.setattr(MockBatches, "submit", submit)
    w1 = BatchPoller(gw, "worker-1")
    try:
        await w1.run_once()
    except KeyboardInterrupt:
        pass
    monkeypatch.setattr(MockBatches, "submit", real_submit)
    (job,) = [j for j in gw.store._jobs.values() if j["api"] == "mock"]
    assert (
        job["status"] == "submitting"
        and job["provider_id"]
        and len(await gw.store.batch_lines(b["id"], job["id"])) == 4
    )
    gw.store._jobs[gpu_job["id"]]["lease_until"] = datetime.now(UTC) - timedelta(
        seconds=1
    )  # the dead worker's lease runs out
    await run(
        gw
    )  # another worker: the GPU job has nothing left to hand on, and the new job may still be on its way
    assert (
        len([j for j in gw.store._jobs.values() if j["api"] == "mock"]) == 1
        and gw.store._jobs[job["id"]]["status"] == "submitting"
    )
    gw.store._jobs[job["id"]]["created_at"] -= timedelta(
        hours=1
    )  # past STUCK: its submitter stopped
    await run(gw, 3)
    done = await gw.store.get_batch(b["id"])
    assert done["status"] == "ended" and done["counts"]["succeeded"] == 4
    assert (
        len(
            [
                r
                for r in gw.store.ledger
                if r["batch_id"] == b["id"] and r["actual_cost"] > 0
            ]
        )
        == 4
    )  # what the provider ran is billed


async def test_a_handed_on_job_with_no_requests_is_cancelled_at_the_provider(
    setup, monkeypatch
):  # noqa: F811
    """What an older version could leave behind: two provider jobs for the same requests, one of them holding none."""
    gw, vllm, c = setup()
    b, gpu_job = await gpu_batch_past_handoff(gw, c)
    await run(gw)
    (real,) = [j for j in gw.store._jobs.values() if j["api"] == "mock"]
    cancelled: list[str] = []

    async def cancel(self, job):
        cancelled.append(job["id"])

    monkeypatch.setattr(MockBatches, "cancel", cancel)
    twin = {
        **real,
        "id": "bj_twin",
        "provider_id": "mockbatch_twin",
        "polls": 0,
        "lease_owner": None,
        "lease_until": None,
    }
    await gw.store.add_batch_jobs([twin])
    await gw.store.set_setting("mockbatch:mockbatch_twin", {"results": [], "at": 0})
    await run(gw, 3)
    assert cancelled == ["bj_twin"] and gw.store._jobs["bj_twin"]["status"] == "failed"
    done = await gw.store.get_batch(b["id"])
    assert done["status"] == "ended" and done["counts"]["succeeded"] == 4
    assert len([r for r in gw.store.ledger if r["batch_id"] == b["id"]]) == 4
