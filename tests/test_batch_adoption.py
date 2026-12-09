# ruff: noqa: F811
"""Adopting a provider job whose create call got no clear answer (decision 108), safely: a provider batch is never
adopted by the wrong job, never by two jobs, and never reported "failed at no cost" while the gateway saw it might run.

* Anthropic's and OpenRouter's batches carry no tag, so the requests' custom_ids carry the job's id instead
  (``<job id>-r<line>``). A lookup adopts a batch whose results say it's this job's; without results yet, it adopts the one
  candidate only when no other open job of the gateway could own it. Otherwise it's Ambiguous: the job waits.
* Settling checks the results' custom_ids: another job's, and the batch is given back, nothing settled.
* The claim of a provider job's id is atomic (unique on backend and provider id), and a lookup without a tag holds a lock
  per provider account from its list call to its claim.
* A lookup that runs out of pages can't tell (it raises); a backend switched off keeps its job until GIVE_UP; 408 and
  Cloudflare's 520-524 on the create call are unclear, as 502 and 504 are.
"""

import asyncio
import json
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from conftest import ADMIN_KEY, TEST_KEY, auth
from test_batch_gpu import run
from test_batch_gpu import setup as gpu_setup  # noqa: F401 (the fixture)
from test_batch_handoff_once import gpu_batch_past_handoff
from test_batch_orphans import BODY, PROVIDERS, api_for, job
from test_batch_providers import SETTINGS, Fake, wire
from test_batch_service import MSG, lines, poll, setup  # noqa: F401 (setup: the fixture)

from meritorder.backends.base import BackendError
from meritorder.batches import poller as poller_mod
from meritorder.batches import service
from meritorder.batches.poller import decide
from meritorder.batches.providers import (
    FIND_PAGES,
    Ambiguous,
    MockBatches,
    Submitted,
    Unconfirmed,
    batch_api_for,
    find_and_claim,
    submit_within,
)
from meritorder.batches.store import ProviderIdTaken
from meritorder.store import MemoryStore


class SlowAnthropic:
    """Anthropic while it's slow: every create call times out. ``makes`` decides which it makes all the same; each made
    batch is listed (in progress until ``end``), and once ended its results carry the custom_ids it was sent."""

    def __init__(self, makes=lambda body: True):
        self.makes = makes
        self.made: list[dict] = []
        self.sent: dict[str, list[dict]] = {}
        self.cancelled: list[str] = []

    def end(self, *ids):
        for m in self.made:
            if not ids or m["id"] in ids:
                m["processing_status"] = "ended"
                m[
                    "results_url"
                ] = f"https://api.anthropic.com/v1/messages/batches/{m['id']}/results"

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        p = request.url.path
        if request.method == "POST" and p == "/v1/messages/batches":
            reqs = json.loads(request.content)["requests"]
            if self.makes(request.content.decode()):
                bid = f"msgbatch_{len(self.made)}"
                self.sent[bid] = reqs
                self.made.append(
                    {
                        "id": bid,
                        "created_at": datetime.now(UTC).isoformat(),
                        "processing_status": "in_progress",
                        "request_counts": {"processing": len(reqs)},
                    }
                )
            await asyncio.sleep(1)  # the answer never comes in time
            return httpx.Response(200, json={})
        if request.method == "GET" and p == "/v1/messages/batches":
            return httpx.Response(200, json={"has_more": False, "data": self.made})
        if p.endswith("/cancel"):
            self.cancelled.append(p.split("/")[-2])
            return httpx.Response(200, json={"processing_status": "canceling"})
        if p.endswith("/results"):
            bid = p.split("/")[-2]
            return httpx.Response(
                200,
                content=b"".join(
                    json.dumps(
                        {
                            "custom_id": r["custom_id"],
                            "result": {
                                "type": "succeeded",
                                "message": {
                                    **MSG,
                                    "content": [
                                        {
                                            "type": "text",
                                            "text": f"answer to: {r['params']['messages'][0]['content']}",
                                        }
                                    ],
                                },
                            },
                        }
                    ).encode()
                    + b"\n"
                    for r in self.sent[bid]
                ),
            )
        m = next((m for m in self.made if m["id"] == p.split("/")[-1]), None)
        if m is None:
            return httpx.Response(404, json={})
        ended = m["processing_status"] == "ended"
        n = sum(m["request_counts"].values())
        return httpx.Response(
            200,
            json={
                **m,
                "request_counts": {
                    "processing": 0 if ended else n,
                    "succeeded": n if ended else 0,
                },
            },
        )


def slow(gw, monkeypatch, provider: SlowAnthropic) -> None:
    monkeypatch.setattr(service, "SUBMIT_LIMIT", timedelta(seconds=0.05))
    gw.backends["anthropic"].client = httpx.AsyncClient(
        transport=httpx.MockTransport(provider)
    )


async def job_row(gw, batch_id: str) -> dict:
    return gw.store._jobs[(await gw.store.batch_jobs(batch_id))[0]["id"]]


async def test_custom_ids_carry_the_job_id_within_anthropics_limits(setup):
    gw, fake, c = setup()
    r = await c.post(
        "/v1/messages/batches",
        headers=auth(),
        json={"requests": lines(("a", "big", "hi"), ("b", "big", "yo"))},
    )
    row = await job_row(gw, r.json()["id"])
    ids = [x["custom_id"] for x in fake.batch]
    assert (
        ids == [f"{row['id']}-r0", f"{row['id']}-r1"]
        and row["provider"]["keys"] == "job"
    )
    assert all(
        len(i) <= 64 and all(ch.isalnum() or ch in "_-" for ch in i) for i in ids
    )  # ^[a-zA-Z0-9_-]{1,64}$
    fake.succeed_all()
    await poll(gw)
    out = [
        json.loads(x)
        for x in (
            await c.get(
                f"/v1/messages/batches/{r.json()['id']}/results", headers=auth()
            )
        ).text.splitlines()
    ]
    assert sorted(o["custom_id"] for o in out) == ["a", "b"] and all(
        o["result"]["type"] == "succeeded" for o in out
    )


async def test_a_job_from_before_job_ids_in_custom_ids_still_settles(setup):
    """In flight across the upgrade: its batch was sent plain keys (r0, r1), and its row has no ``keys``."""
    gw, fake, c = setup()
    r = await c.post(
        "/v1/messages/batches",
        headers=auth(),
        json={"requests": lines(("a", "big", "hi"))},
    )
    row = await job_row(gw, r.json()["id"])
    row["provider"].pop("keys")
    fake.succeed_all()
    fake.results = [
        {"custom_id": "r0", "result": {"type": "succeeded", "message": MSG}}
    ]
    await poll(gw)
    assert row["status"] == "settled" and [
        x["status"] for x in gw.store.ledger if x.get("batch_id") == r.json()["id"]
    ] == [200]


async def test_one_tenants_unconfirmed_job_never_adopts_another_tenants_batch(
    setup, monkeypatch
):
    """Two 1-request batches time out together; Anthropic made only alice's. Root's job, looked up first, sees one
    candidate, but alice's job could own it as well: neither adopts it until its results say whose it is. Then alice's."""
    gw, fake, c = setup()
    provider = SlowAnthropic(makes=lambda body: "ALICE" in body)
    slow(gw, monkeypatch, provider)
    ra, rr = await asyncio.gather(
        c.post(
            "/v1/messages/batches",
            headers=auth(TEST_KEY),
            json={"requests": lines(("a", "big", "ALICE's private prompt"))},
        ),
        c.post(
            "/v1/messages/batches",
            headers=auth(ADMIN_KEY),
            json={"requests": lines(("x", "big", "root's prompt"))},
        ),
    )
    alice, root = await job_row(gw, ra.json()["id"]), await job_row(gw, rr.json()["id"])
    assert (
        alice["status"] == root["status"] == "submitting"
        and "msgbatch_0 could be it" in root["provider"]["unconfirmed"]
    )
    await poll(gw)
    assert (
        alice.get("provider_id") is None and root.get("provider_id") is None
    )  # Ambiguous for both
    assert (
        root["provider"]["candidates"]
        == ["msgbatch_0"]
        == alice["provider"]["candidates"]
    )
    provider.end()
    await poll(gw)  # the batch's results carry alice's job id: hers
    await poll(gw)
    assert (
        alice["provider_id"] == "msgbatch_0"
        and root.get("provider_id") is None
        and root["status"] == "submitting"
    )
    out = (
        await c.get(
            f"/v1/messages/batches/{ra.json()['id']}/results", headers=auth(TEST_KEY)
        )
    ).text
    assert "answer to: ALICE" in out
    assert not [
        x for x in gw.store.ledger if x["user_id"] == "root" and x["actual_cost"] > 0
    ]


async def test_two_jobs_whose_create_calls_time_out_together_never_both_adopt_the_one_batch(
    setup, monkeypatch
):
    gw, fake, c = setup()
    provider = SlowAnthropic(makes=lambda body: not provider.made)  # the first only
    slow(gw, monkeypatch, provider)
    asked = gw.store.batch_job_for_provider

    async def round_trip(
        backend, provider_id
    ):  # Postgres yields on every query; MemoryStore doesn't
        row = await asked(backend, provider_id)
        await asyncio.sleep(0.01)
        return row

    monkeypatch.setattr(gw.store, "batch_job_for_provider", round_trip)
    ra, rr = await asyncio.gather(
        c.post(
            "/v1/messages/batches",
            headers=auth(TEST_KEY),
            json={"requests": lines(("a", "big", "one"))},
        ),
        c.post(
            "/v1/messages/batches",
            headers=auth(ADMIN_KEY),
            json={"requests": lines(("x", "big", "two"))},
        ),
    )
    provider.end()
    await poll(gw)
    await poll(gw)
    await poll(gw)
    followers = [
        j["id"] for j in gw.store._jobs.values() if j.get("provider_id") == "msgbatch_0"
    ]
    charged = [x for x in gw.store.ledger if x["actual_cost"] > 0]
    assert len(followers) == 1 and len(charged) == 1


async def test_the_claim_is_atomic_and_lookups_without_a_tag_take_turns():
    """With the intent count out of the way (two jobs the store doesn't see as rivals), two lookups of one batch at once:
    the lock makes them take turns, and the second finds the batch taken."""
    store = MemoryStore()
    listed = {
        "has_more": False,
        "data": [
            {
                "id": "msgbatch_1",
                "created_at": datetime.now(UTC).isoformat(),
                "request_counts": {"processing": 1},
            }
        ],
    }
    fake = Fake().on(
        "GET", r"^/v1/messages/batches\?limit=1000$", httpx.Response(200, json=listed)
    )
    b = wire(PROVIDERS["anthropic"][0], fake)[0]
    api = batch_api_for(b, SETTINGS, store)
    jobs = [
        job(
            id=f"bj_{i}",
            backend="b",
            api="anthropic",
            status="submitting",
            batch_id="batch_1",
        )
        for i in (1, 2)
    ]
    await store.add_batch_jobs(jobs)

    async def alone(j):
        return [j]

    api.intents = alone
    real = store.batch_job_for_provider

    async def round_trip(backend, pid):
        await asyncio.sleep(0.01)
        return await real(backend, pid)

    store.batch_job_for_provider = round_trip
    got = await asyncio.gather(
        *(find_and_claim(api, j, lambda sub, j=j: api.claim(j, sub)) for j in jobs)
    )
    assert sorted(isinstance(g, Submitted) for g in got) == [False, True]
    assert [
        j["id"] for j in store._jobs.values() if j.get("provider_id") == "msgbatch_1"
    ] == ["bj_1"]
    with pytest.raises(
        ProviderIdTaken
    ):  # the store itself refuses a second follower (Postgres: the unique index)
        await store.update_batch_job("bj_2", provider_id="msgbatch_1")
    assert not await api.claim(jobs[1], Submitted("msgbatch_1"))


async def test_two_unconfirmed_jobs_the_provider_made_are_kept_not_failed_at_no_cost(
    setup, monkeypatch
):
    """Anthropic made both of two equal batches whose create calls timed out. Past the hour, neither job fails "at no
    cost": they're kept, an alert names the candidates, and once the batches end each job adopts its own."""
    gw, fake, c = setup()
    provider = SlowAnthropic()
    slow(gw, monkeypatch, provider)
    replies = await asyncio.gather(
        *(
            c.post(
                "/v1/messages/batches",
                headers=auth(key),
                json={"requests": lines(("a", "big", text))},
            )
            for key, text in ((TEST_KEY, "one"), (ADMIN_KEY, "two"))
        )
    )
    rows = [await job_row(gw, r.json()["id"]) for r in replies]
    for r in rows:  # the hour passes
        r["created_at"] = (
            datetime.now(UTC) - poller_mod.ADOPT_GRACE - timedelta(minutes=1)
        )
    for m in provider.made:
        m["created_at"] = rows[0]["created_at"].isoformat()
    await poll(gw)
    assert [r["status"] for r in rows] == ["submitting", "submitting"]
    alerts = [a["text"] for a in await gw.state.recent_alerts()]
    assert any(
        "msgbatch_0, msgbatch_1" in a and "meritorder batch job" in a for a in alerts
    )
    assert not any("no cost" in a for a in alerts)
    provider.end()
    await poll(gw)
    await poll(gw)
    mine = {r["id"]: r["provider_id"] for r in rows}
    owners = {
        bid: reqs[0]["custom_id"].split("-")[0] for bid, reqs in provider.sent.items()
    }
    assert {owners[pid]: pid for pid in mine.values()} == mine and all(
        r["status"] == "settled" for r in rows
    )


async def test_an_operator_decides_for_a_job_that_cannot_be_matched(setup, monkeypatch):
    gw, fake, c = setup()
    provider = SlowAnthropic()
    slow(gw, monkeypatch, provider)
    replies = await asyncio.gather(
        *(
            c.post(
                "/v1/messages/batches",
                headers=auth(key),
                json={"requests": lines(("a", "big", text))},
            )
            for key, text in ((TEST_KEY, "one"), (ADMIN_KEY, "two"))
        )
    )
    one, two = [await job_row(gw, r.json()["id"]) for r in replies]
    await decide(gw.store, one["id"], "msgbatch_0")
    with pytest.raises(ValueError, match="already followed"):
        await decide(gw.store, two["id"], "msgbatch_0")
    await decide(gw.store, two["id"])
    with pytest.raises(ValueError, match="nothing to decide"):
        await decide(gw.store, one["id"])
    await poll(gw)
    assert one["status"] == "running" and one["provider_id"] == "msgbatch_0"
    assert two["status"] == "failed" and "an operator gave up" in two["error"]


async def test_results_that_carry_another_jobs_id_are_not_settled_and_the_batch_is_given_back(
    setup, monkeypatch
):
    """A batch made by someone else on the account (a second gateway, a direct API user) with the same shape: adopted as
    the one candidate, but its results name another job. Nothing is settled or charged; the job goes back to looking."""
    gw, fake, c = setup()
    provider = SlowAnthropic(makes=lambda body: False)
    slow(gw, monkeypatch, provider)
    r = await c.post(
        "/v1/messages/batches",
        headers=auth(),
        json={"requests": lines(("a", "big", "mine"))},
    )
    row = await job_row(gw, r.json()["id"])
    provider.made.append(
        {
            "id": "msgbatch_x",
            "created_at": datetime.now(UTC).isoformat(),
            "processing_status": "in_progress",
            "request_counts": {"processing": 1},
        }
    )
    provider.sent["msgbatch_x"] = [
        {
            "custom_id": "bj_someoneelse0000000000000-r0",
            "params": {"messages": [{"content": "theirs"}]},
        }
    ]
    await poll(gw)
    assert (
        row["provider_id"] == "msgbatch_x"
    )  # the one candidate, the one open job: adopted
    provider.end()
    await poll(gw)  # ended
    await poll(gw)
    assert (
        row["status"] == "submitting"
        and row.get("provider_id") is None
        and row["provider"]["rejected"] == ["msgbatch_x"]
    )
    assert not [x for x in gw.store.ledger if x.get("batch_id") == r.json()["id"]]
    assert any(
        "adopted msgbatch_x" in a["text"] and "another job" in a["text"]
        for a in await gw.state.recent_alerts()
    )
    await poll(gw)
    assert row.get("provider_id") is None  # never taken again


def full_pages(tagged_on_page: int, per: int = 100):
    now = int(datetime.now(UTC).timestamp())

    def reply(request: httpx.Request) -> httpx.Response:
        after = request.url.params.get("after")
        n = int(after.split("_")[1]) + 1 if after else 0
        rows = [
            {
                "id": f"batch_{n}_{i}",
                "metadata": {"meritorder_job": "bj_other"},
                "created_at": now,
            }
            for i in range(per)
        ]
        if n == tagged_on_page:
            rows[0] = {
                "id": "batch_mine",
                "metadata": {"meritorder_job": "bj_1"},
                "created_at": now,
            }
        return httpx.Response(
            200, json={"data": rows, "has_more": True, "last_id": rows[-1]["id"]}
        )

    return reply


async def test_a_lookup_that_runs_out_of_pages_cannot_tell():
    fake = Fake().on("GET", r"/v1/batches\?", full_pages(FIND_PAGES))
    with pytest.raises(BackendError, match="more remain"):
        await api_for("openai", fake).find(job())
    endless = Fake().on(
        "GET",
        r"^/v1beta/batches\?",
        lambda request: httpx.Response(
            200,
            json={
                "operations": [
                    {"name": "batches/x", "metadata": {"displayName": "bj_0"}}
                ],
                "nextPageToken": "more",
            },
        ),
    )
    with pytest.raises(BackendError, match="more remain"):
        await api_for("gemini", endless).find(job())


@pytest.mark.parametrize("status", [408, 520, 521, 522, 523, 524])
async def test_a_gateway_in_between_giving_up_is_unclear_not_a_refusal(status):
    fake = PROVIDERS["openai"][1]()
    fake.on(
        "POST", r"/v1/batches$", httpx.Response(status, text=f"error code: {status}")
    )
    sub = await submit_within(api_for("openai", fake), job(), [("r0", BODY)], 5)
    assert sub.provider_id == "batch_9" and not fake.sent(
        "DELETE", r"/v1/files/file-in$"
    )


async def test_an_unconfirmed_job_whose_backend_is_switched_off_waits_for_it(
    setup, monkeypatch
):
    gw, fake, c = setup()
    provider = SlowAnthropic(makes=lambda body: False)
    slow(gw, monkeypatch, provider)
    r = await c.post(
        "/v1/messages/batches",
        headers=auth(),
        json={"requests": lines(("a", "big", "hi"))},
    )
    row = await job_row(gw, r.json()["id"])
    backend = gw.backends.pop("anthropic")
    await poll(gw)
    await poll(gw)
    assert row["status"] == "submitting"
    alerts = [
        a["text"] for a in await gw.state.recent_alerts() if row["id"] in a["text"]
    ]
    assert len(alerts) == 1 and "isn't enabled" in alerts[0]  # once
    row["created_at"] -= poller_mod.GIVE_UP
    await poll(gw)
    assert row["status"] == "failed" and "never asked" in row["error"]
    assert not any(
        "no cost" in a["text"]
        for a in await gw.state.recent_alerts()
        if row["id"] in a["text"]
    )
    gw.backends["anthropic"] = backend


async def test_a_handed_on_job_counts_only_the_requests_it_sends(
    gpu_setup, monkeypatch
):
    """Lines settled while the hand-off was being made aren't sent: the job's request_count (what a lookup without a
    tag matches the provider's batch by) is what was sent."""
    gw, vllm, c = gpu_setup()
    b, gpu_job = await gpu_batch_past_handoff(gw, c)
    seen: list[tuple[int, int]] = []
    real_submit, real_hand_on = MockBatches.submit, gw.store.hand_on_batch_lines

    async def submit(self, j, requests):
        seen.append((j["request_count"], len(requests)))
        return await real_submit(self, j, requests)

    async def hand_on(batch_id, from_job, owner, new_job, updates):
        gw.store._lines[batch_id][updates[0]["idx"]][
            "settled"
        ] = True  # settled meanwhile
        return await real_hand_on(batch_id, from_job, owner, new_job, updates)

    monkeypatch.setattr(MockBatches, "submit", submit)
    monkeypatch.setattr(gw.store, "hand_on_batch_lines", hand_on)
    await run(gw, 1)
    assert seen and all(count == sent for count, sent in seen), seen


async def test_ambiguous_is_returned_not_none_when_another_job_could_own_the_one_candidate():
    store = MemoryStore()
    listed = {
        "has_more": False,
        "data": [
            {
                "id": "msgbatch_1",
                "created_at": datetime.now(UTC).isoformat(),
                "request_counts": {"processing": 1},
            }
        ],
    }
    fake = Fake().on(
        "GET", r"^/v1/messages/batches\?limit=1000$", httpx.Response(200, json=listed)
    )
    b = wire(PROVIDERS["anthropic"][0], fake)[0]
    api = batch_api_for(b, SETTINGS, store)
    await store.add_batch_jobs(
        [
            job(
                id="bj_2",
                backend="b",
                api="anthropic",
                status="submitting",
                batch_id="batch_1",
            )
        ]
    )
    assert await api.find(job(id="bj_1", backend="b")) == Ambiguous(["msgbatch_1"])
    store._jobs["bj_2"]["request_count"] = 3  # another size: it couldn't own it
    assert (await api.find(job(id="bj_1", backend="b"))).provider_id == "msgbatch_1"


async def test_backends_on_one_account_see_each_others_jobs():
    from meritorder.batches.providers import account_of

    one = wire(PROVIDERS["anthropic"][0], Fake())[0]
    two = wire(PROVIDERS["anthropic"][0], Fake())[0]
    two.name = "b2"
    other = wire(
        {**PROVIDERS["anthropic"][0], "base_url": "https://elsewhere.example"}, Fake()
    )[0]
    assert account_of(one) == account_of(two) != account_of(other)
    api = batch_api_for(
        one, SETTINGS, MemoryStore(), backends={"b": one, "b2": two, "c": other}
    )
    assert api.account == ["b", "b2"]
    await api.store.add_batch_jobs(
        [
            job(
                id="bj_9",
                backend="b2",
                api="anthropic",
                status="running",
                provider_id="msgbatch_1",
            )
        ]
    )
    assert await api.known("msgbatch_1")


async def test_unconfirmed_carries_on_when_the_lookup_is_ambiguous():
    store = MemoryStore()
    two = {
        "has_more": False,
        "data": [
            {
                "id": f"msgbatch_{i}",
                "created_at": datetime.now(UTC).isoformat(),
                "request_counts": {"processing": 1},
            }
            for i in (1, 2)
        ],
    }
    fake = (
        Fake()
        .on("GET", r"^/v1/messages/batches\?limit=1000$", httpx.Response(200, json=two))
        .on(
            "POST",
            r"^/v1/messages/batches$",
            httpx.Response(524, text="error code: 524"),
        )
    )
    b = wire(PROVIDERS["anthropic"][0], fake)[0]
    api = batch_api_for(b, SETTINGS, store)
    with pytest.raises(Unconfirmed, match="msgbatch_1, msgbatch_2 could be it"):
        await submit_within(api, job(), [("r0", BODY)], 5)


async def test_one_follower_per_provider_job_and_the_open_jobs_scan_on_either_store(
    store,
):
    """Memory and (in CI) Postgres alike: a second job can't store a provider id another job of the backend has (Postgres:
    the unique index of migration 31), and the scan for open jobs finds the unconfirmed ones only."""
    now = datetime.now(UTC)
    await store.create_batch(
        {
            "id": "batch_a",
            "user_id": "alice",
            "team": "default",
            "client_format": "anthropic",
            "status": "in_progress",
        },
        [],
        [
            {
                "id": f"bj_{i}",
                "batch_id": "batch_a",
                "backend": "anthropic",
                "api": "anthropic",
                "status": "submitting",
                "created_at": now,
                "request_count": 1,
            }
            for i in (1, 2, 3)
        ],
    )
    await store.update_batch_job("bj_1", provider_id="msgbatch_1")
    with pytest.raises(ProviderIdTaken):
        await store.update_batch_job("bj_2", provider_id="msgbatch_1")
    assert (await store.update_batch_job("bj_1", provider_id="msgbatch_1"))[
        "id"
    ] == "bj_1"  # its own: fine
    await store.add_batch_jobs(
        [
            {
                "id": "bj_4",
                "batch_id": "batch_a",
                "backend": "other",
                "api": "anthropic",
                "status": "running",
                "provider_id": "msgbatch_1",
            }
        ]
    )  # another backend may (another account)
    assert (await store.batch_job_for_provider("anthropic", "msgbatch_1"))[
        "id"
    ] == "bj_1"
    open_ = await store.open_batch_intents(
        ["anthropic"], now - timedelta(minutes=1), now + timedelta(minutes=1)
    )
    assert sorted(j["id"] for j in open_) == ["bj_2", "bj_3"]
    assert (
        await store.open_batch_intents(
            ["other"], now - timedelta(minutes=1), now + timedelta(minutes=1)
        )
        == []
    )
