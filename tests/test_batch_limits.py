"""A large batch doesn't stop the gateway: a batch has a most requests and its input file a largest size, planning it
gives the event loop its turns, and what's sent to a provider is written out in a thread. And `GET /v1/files` pages."""

import asyncio
import json
import threading
from datetime import UTC, datetime, timedelta

from conftest import LEAD_KEY, auth
from test_batch_service import lines, setup  # noqa: F401  (setup is the fixture)

from meritorder.auth import Principal
from meritorder.batches import service
from meritorder.batches.providers import _dumps, _enc
from meritorder.batches.service import MAX_REQUESTS, BatchError, parse_anthropic, parse_openai_file
from meritorder.config import BatchesConfig


def openai_line(i: int, model: str = "small") -> bytes:
    return json.dumps({"custom_id": f"c{i}", "method": "POST", "url": "/v1/chat/completions",
                       "body": {"model": model, "max_tokens": 16, "messages": [{"role": "user", "content": "hello"}]}}).encode() + b"\n"


async def upload(c, data: bytes, key=None):
    return await c.post("/v1/files", headers=auth(key) if key else auth(), files={"file": ("in.jsonl", data)}, data={"purpose": "batch"})


async def test_planning_a_batch_gives_the_event_loop_its_turns(setup, monkeypatch):  # noqa: F811
    """Routing, estimating and shaping every request used to run in one go: 20,000 short requests held the event loop for
    2 to 10 seconds, in which the gateway answered nothing. Now other tasks run between requests (every SLICE seconds
    of work; here after each request, so the count doesn't depend on this machine's speed)."""
    gw, _, _ = setup()
    monkeypatch.setattr(service, "SLICE", 0.0)
    n = 300
    parsed = parse_openai_file(b"".join(openai_line(i, "auto") for i in range(n)), "/v1/chat/completions")
    turns, stop = 0, False

    async def other_work():
        nonlocal turns
        while not stop:
            turns += 1
            await asyncio.sleep(0)

    task = asyncio.create_task(other_work())
    await asyncio.sleep(0)
    before = turns
    real = gw.store.create_batch

    async def create_batch(b, rows, jobs):  # everything up to here is the planning
        create_batch.turns = turns - before
        return await real(b, rows, jobs)

    monkeypatch.setattr(gw.store, "create_batch", create_batch)
    b = await gw.batches.create(Principal(user_id="alice", team="default", role="user"), {}, "openai", parsed, "/v1/chat/completions")
    stop = True
    await task
    assert b["request_count"] == n
    assert create_batch.turns >= 3 * n, f"other tasks ran {create_batch.turns} times while {n} requests were planned"


def test_the_slice_is_milliseconds():
    assert 0 < service.SLICE <= 0.02


async def test_a_batch_takes_at_most_its_apis_number_of_requests(setup):  # noqa: F811
    gw, _, c = setup()
    assert MAX_REQUESTS == {"openai": 50_000, "anthropic": 100_000}  # OpenAI's Batch API and Anthropic's Message Batches
    assert BatchesConfig().max_requests is None and BatchesConfig().max_file_mb == 200
    assert gw.batches.max_requests("openai") == 50_000 and gw.batches.max_requests("anthropic") == 100_000
    gw.cfg.batches.max_requests = 3
    f = (await upload(c, b"".join(openai_line(i) for i in range(4)))).json()
    r = await c.post("/v1/batches", headers=auth(), json={"input_file_id": f["id"], "endpoint": "/v1/chat/completions", "completion_window": "24h"})
    assert r.status_code == 400 and "at most 3 requests (batches.max_requests)" in r.json()["error"]["message"]
    r = await c.post("/v1/messages/batches", headers=auth(), json={"requests": lines(*[(f"c{i}", "small", "hi") for i in range(4)])})
    assert r.status_code == 400 and "at most 3 requests" in r.json()["error"]["message"]
    assert gw.store._batches == {} and gw.state._spend == {}  # refused before anything was routed or reserved
    f = (await upload(c, b"".join(openai_line(i) for i in range(3)))).json()
    r = await c.post("/v1/batches", headers=auth(), json={"input_file_id": f["id"], "endpoint": "/v1/chat/completions", "completion_window": "24h"})
    assert r.status_code == 200, r.text
    # The parsers stop at the limit instead of reading the rest, and the service refuses a longer list however it came.
    for parse in (lambda: parse_openai_file(b"".join(openai_line(i) for i in range(5)), "/v1/chat/completions", 4),
                  lambda: parse_anthropic(lines(*[(f"c{i}", "small", "hi") for i in range(5)]), 4)):
        try:
            parse()
            raise AssertionError("not refused")
        except BatchError as e:
            assert e.status == 400 and "at most 4 requests" in e.message
    many = parse_anthropic(lines(*[(f"c{i}", "small", "hi") for i in range(4)]))
    try:
        await gw.batches.create(Principal(user_id="alice", team="default", role="user"), {}, "anthropic", many)
        raise AssertionError("not refused")
    except BatchError as e:
        assert e.status == 400


async def test_a_batch_input_file_has_a_largest_size(setup):  # noqa: F811
    gw, _, c = setup()
    gw.cfg.batches.max_file_mb = 0.001  # about 1 KB
    r = await upload(c, b"".join(openai_line(i) for i in range(20)))
    assert r.status_code == 400 and "at most 0.001 MB (batches.max_file_mb)" in r.json()["error"]["message"]
    assert gw.store._files == {}
    # A file uploaded before the limit was lowered is refused when a batch is made from it.
    gw.cfg.batches.max_file_mb = 200
    f = (await upload(c, b"".join(openai_line(i) for i in range(20)))).json()
    gw.cfg.batches.max_file_mb = 0.001
    r = await c.post("/v1/batches", headers=auth(), json={"input_file_id": f["id"], "endpoint": "/v1/chat/completions", "completion_window": "24h"})
    assert r.status_code == 400 and "batches.max_file_mb" in r.json()["error"]["message"] and gw.store._batches == {}


async def test_an_input_file_is_parsed_off_the_event_loop(setup, monkeypatch):  # noqa: F811
    gw, _, c = setup()
    where = []
    real = service.parse_openai_file

    def spy(*a):
        where.append(threading.current_thread() is threading.main_thread())
        return real(*a)

    from meritorder.batches import api

    monkeypatch.setattr(api, "parse_openai_file", spy)
    f = (await upload(c, openai_line(0))).json()
    r = await c.post("/v1/batches", headers=auth(), json={"input_file_id": f["id"], "endpoint": "/v1/chat/completions", "completion_window": "24h"})
    assert r.status_code == 200 and where == [False]


def test_a_jobs_requests_are_written_an_item_at_a_time_and_read_the_same():
    """One json.dumps call over a whole job holds the interpreter until it's done, in a thread or not."""
    body = {"endpoint": "/v1/chat/completions", "model": None, "n": 1.5, "requests": [{"custom_id": f"é{i}", "body": {"a": [i, None]}} for i in range(200)]}
    assert _dumps(body) == _enc(body) and json.loads(_dumps(body)) == body
    assert _dumps({"requests": []}) == b'{"requests":[]}' and _dumps({}) == b"{}"


async def test_files_list_pages_with_after_and_says_when_theres_more(setup):  # noqa: F811
    """`GET /v1/files?limit=2` with 3 files said `has_more: false` and took no cursor: a client paging through its files
    stopped after the first page. And the limit was applied before the team and purpose filters."""
    gw, _, c = setup()
    ids = [(await upload(c, openai_line(i))).json()["id"] for i in range(3)]
    newest_first = list(reversed(ids))
    page = (await c.get("/v1/files?limit=2", headers=auth())).json()
    assert [f["id"] for f in page["data"]] == newest_first[:2] and page["has_more"] is True
    assert page["first_id"] == newest_first[0] and page["last_id"] == newest_first[1]
    page = (await c.get(f"/v1/files?limit=2&after={page['last_id']}", headers=auth())).json()
    assert [f["id"] for f in page["data"]] == newest_first[2:] and page["has_more"] is False
    assert (await c.get("/v1/files?limit=3", headers=auth())).json()["has_more"] is False  # exactly a page: nothing after it
    assert (await c.get("/v1/files", headers=auth())).json()["has_more"] is False
    # Oldest first, as OpenAI's `order=asc`; a cursor that names no file gives an empty page, not the first one again.
    page = (await c.get(f"/v1/files?limit=1&order=asc&after={ids[0]}", headers=auth())).json()
    assert [f["id"] for f in page["data"]] == [ids[1]] and page["has_more"] is True
    assert (await c.get("/v1/files?after=file-nope", headers=auth())).json()["data"] == []
    assert (await c.get("/v1/files?order=sideways", headers=auth())).status_code in (400, 422)
    # The filters come first: a batch adds an output and an error file (newer than the uploads), and a page of inputs is
    # still full; so is a page of the batch's files.
    r = await c.post("/v1/batches", headers=auth(), json={"input_file_id": ids[0], "endpoint": "/v1/chat/completions", "completion_window": "24h"})
    assert r.status_code == 200, r.text
    page = (await c.get("/v1/files?limit=2&purpose=batch", headers=auth())).json()
    assert [f["id"] for f in page["data"]] == newest_first[:2] and page["has_more"] is False  # ids[0] went with its batch
    out = (await c.get("/v1/files?limit=1&purpose=batch_output", headers=auth())).json()
    assert len(out["data"]) == 1 and out["data"][0]["purpose"] == "batch_output" and out["has_more"] is True
    rest = (await c.get(f"/v1/files?limit=1&purpose=batch_output&after={out['last_id']}", headers=auth())).json()
    assert len(rest["data"]) == 1 and rest["has_more"] is False and rest["data"][0]["id"] != out["data"][0]["id"]
    # The same person on another team: those files aren't in the way of this team's page.
    assert (await c.get("/v1/files", headers=auth(LEAD_KEY))).json()["data"] == []  # someone else's files are never listed
    gw.store._files[out["data"][0]["id"]]["team"] = gw.store._files[rest["data"][0]["id"]]["team"] = "other"  # the two newest
    mine = (await c.get("/v1/files?limit=2", headers=auth())).json()
    assert [f["id"] for f in mine["data"]] == newest_first[:2] and mine["has_more"] is False


async def test_files_pages_on_either_store(store):
    now = datetime.now(UTC)
    for i, (team, purpose, ago) in enumerate([("default", "batch", 9), ("default", "batch", 5), ("other", "batch", 4), ("default", "batch_output", 3),
                                              ("default", "batch", 5), ("default", "batch", 1)]):
        await store.create_batch_file({"id": f"file-{i}", "user_id": "alice", "team": team, "purpose": purpose, "bytes": 1, "filename": "f",
                                       "kind": "input" if purpose == "batch" else "output", "created_at": now - timedelta(minutes=ago)}, [])

    async def ids(**kw) -> list[str]:
        return [f["id"] for f in await store.list_batch_files("alice", **kw)]

    assert await ids() == ["file-5", "file-3", "file-2", "file-4", "file-1", "file-0"]  # newest first; the same moment: by id
    assert await ids(team="default", purpose="batch", limit=2) == ["file-5", "file-4"]  # filtered, then limited
    assert await ids(team="default", purpose="batch", limit=2, after="file-4") == ["file-1", "file-0"]
    assert await ids(team="default", purpose="batch", after="file-0") == [] == await ids(after="file-nope")
    assert await ids(team="default", newest_first=False, limit=3, after="file-0") == ["file-1", "file-4", "file-3"]
    assert await ids(purpose="batch_output") == ["file-3"] and await store.list_batch_files("bob") == []
    await store.drop_batch_file("file-4")  # a deleted file isn't listed, and still works as the cursor a client holds
    assert await ids(team="default", purpose="batch") == ["file-5", "file-1", "file-0"]
    assert await ids(team="default", purpose="batch", after="file-4") == ["file-1", "file-0"]


async def test_a_batch_cancelled_while_its_rows_are_built_reserves_nothing(setup, monkeypatch):  # noqa: F811
    """The rows were put together after the reservation, with a turn for other tasks between them: a request cancelled
    at one of those turns (the client went away) kept its reservation, and no batch was there to give it back."""
    import pytest

    gw, _, _ = setup()
    monkeypatch.setattr(service, "SLICE", 0.0)  # a turn after every request, as on a batch that takes long enough
    parsed = parse_openai_file(b"".join(openai_line(i) for i in range(5)), "/v1/chat/completions")
    real, task = gw.batches._line_row, None

    def line_row(ln):
        task.cancel()  # delivered at the next await
        return real(ln)

    monkeypatch.setattr(gw.batches, "_line_row", line_row)
    task = asyncio.create_task(gw.batches.create(Principal(user_id="alice", team="default", role="user"), {}, "openai", parsed, "/v1/chat/completions"))
    with pytest.raises(asyncio.CancelledError):
        await task
    assert gw.state._spend.get(f"{service.month_key()}:user:alice", 0.0) == pytest.approx(0)
    assert gw.state._spend.get(f"{service.month_key()}:team:default", 0.0) == pytest.approx(0)
