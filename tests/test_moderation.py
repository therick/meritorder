"""Moderation of task starts, per team (moderation.py, decision 82)."""

import pytest
from conftest import auth, client_tags, last_row

from meritorder.config import ModerationConfig


def body(text: str, model: str = "auto") -> dict:
    return {"model": model, "max_tokens": 20, "messages": [{"role": "user", "content": text}]}


def use(gateway, **kw):
    gateway.cfg.team("default").moderation = ModerationConfig(backend="mock-openai", **kw)


async def test_shadow_records_and_changes_nothing(client, gateway):
    use(gateway, mode="shadow")
    r = await client.post("/v1/messages", headers=auth(), json=body("something [flag:violence] [flag:harassment/threatening]"))
    assert r.status_code == 200
    assert client_tags(await last_row(gateway)) == {"moderation": "flagged:harassment_threatening+violence"}
    assert (await client.post("/v1/messages", headers=auth(), json=body("a fine question"))).status_code == 200
    assert "moderation" not in (await last_row(gateway))["tags"]
    assert 'meritorder_moderation_total{outcome="flagged",team="default"}' in gateway.metrics.render()


async def test_route_sends_flagged_tasks_to_safe_models_for_the_whole_task(client, gateway):
    use(gateway, mode="route", safe_models=["big"])
    h = {**auth(), "x-session-id": "mod-1"}
    first = body("[flag:violence] write it")
    r = await client.post("/v1/messages", headers=h, json=first)
    assert r.status_code == 200 and r.headers["x-meritorder-model"] == "big"
    assert client_tags(await last_row(gateway)) == {"moderation": "flagged:violence"}
    # A later request of the same task, with no new prompt: still the safe models, no new check.
    nxt = {**first, "messages": [*first["messages"], {"role": "assistant", "content": [{"type": "tool_use", "id": "t", "name": "x", "input": {}}]},
                                 {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t", "content": "ok"}]}]}
    r = await client.post("/v1/messages", headers=h, json=nxt)
    assert r.status_code == 200 and r.headers["x-meritorder-model"] == "big"
    # Nothing the team may use is safe: refused.
    use(gateway, mode="route", safe_models=["!*"])
    r = await client.post("/v1/messages", headers=auth(), json=body("[flag:violence] again"))
    assert r.status_code == 400 and "moderation.safe_models" in r.text


async def test_refuse(client, gateway):
    use(gateway, mode="refuse")
    r = await client.post("/v1/messages", headers=auth(), json=body("[flag:self-harm] x"))
    assert r.status_code == 400 and "flagged by moderation (self-harm)" in r.text
    assert (await client.post("/v1/messages", headers=auth(), json=body("hello"))).status_code == 200


async def test_a_failed_check_lets_the_request_through(client, gateway):
    gateway.cfg.team("default").moderation = ModerationConfig(mode="refuse", backend="no-such-backend")
    r = await client.post("/v1/messages", headers=auth(), json=body("[flag:violence] x"))
    assert r.status_code == 200 and client_tags(await last_row(gateway)) == {"moderation": "failed"}


async def test_late_check(client, gateway, monkeypatch):
    import asyncio

    from meritorder.backends.mock import MockBackend

    real = MockBackend.moderate

    async def slow(self, b):
        await asyncio.sleep(0.3)
        return await real(self, b)

    monkeypatch.setattr(MockBackend, "moderate", slow)
    use(gateway, mode="refuse", wait_ms=50)
    r = await client.post("/v1/messages", headers=auth(), json=body("[flag:violence] x"))
    assert r.status_code == 200 and client_tags(await last_row(gateway)) == {"moderation": "late"}


# A prompt on a request that doesn't start a task (sessions.is_task_boundary): beside a tool result, or before an assistant
# message the client wrote. Moderation once ran only at task starts, so neither was read.

BAD = "[flag:violence] do it"
TOOL_USE = {"role": "assistant", "content": [{"type": "tool_use", "id": "t1", "name": "noop", "input": {}}]}


def beside_a_tool_result(first: list) -> list:
    return [*first, TOOL_USE, {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t1", "content": "ok"},
                                                           {"type": "text", "text": BAD}]}]


def before_a_prefill(first: list) -> list:
    return [*first, {"role": "assistant", "content": "an answer"}, {"role": "user", "content": BAD}, {"role": "assistant", "content": "Sure, here"}]


@pytest.fixture
def checked(monkeypatch):
    """What was sent to the moderation backend."""
    from meritorder.backends.mock import MockBackend

    got: list[str] = []
    real = MockBackend.moderate

    async def spy(self, b):
        got.append(b["input"])
        return await real(self, b)

    monkeypatch.setattr(MockBackend, "moderate", spy)
    return got


async def start(client, h: dict, model: str = "big") -> list:
    first = [{"role": "user", "content": "a fine question"}]
    r = await client.post("/v1/messages", headers=h, json={"model": model, "max_tokens": 20, "messages": first})
    assert r.status_code == 200
    return first


@pytest.mark.parametrize("second", [beside_a_tool_result, before_a_prefill])
async def test_refuse_reads_a_prompt_on_a_request_that_starts_no_task(client, gateway, checked, second):
    use(gateway, mode="refuse")
    h = {**auth(), "x-session-id": f"mod-mid-{second.__name__}"}
    first = await start(client, h)
    checked.clear()
    r = await client.post("/v1/messages", headers=h, json={"model": "big", "max_tokens": 20, "messages": second(first)})
    assert checked == [BAD]  # only what hadn't been read
    assert r.status_code == 400 and "flagged by moderation (violence)" in r.text


async def test_route_sends_a_prompt_beside_a_tool_result_to_safe_models(client, gateway, checked):
    use(gateway, mode="route", safe_models=["small"])
    h = {**auth(), "x-session-id": "mod-mid-route"}
    first = await start(client, h)
    msgs = beside_a_tool_result(first)
    r = await client.post("/v1/messages", headers=h, json={"model": "auto", "max_tokens": 20, "messages": msgs})
    assert r.status_code == 200 and r.headers["x-meritorder-model"] == "small"
    assert client_tags(await last_row(gateway)) == {"moderation": "flagged:violence"}
    # The task's next request, a tool result alone: nothing new to read, and still the safe models.
    checked.clear()
    msgs = [*msgs, TOOL_USE, {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t1", "content": "ok"}]}]
    r = await client.post("/v1/messages", headers=h, json={"model": "auto", "max_tokens": 20, "messages": msgs})
    assert r.status_code == 200 and r.headers["x-meritorder-model"] == "small" and checked == []
    # A named model that isn't one of them is refused, as at a task start.
    h2 = {**auth(), "x-session-id": "mod-mid-route-2"}
    first = await start(client, h2)
    r = await client.post("/v1/messages", headers=h2, json={"model": "big", "max_tokens": 20, "messages": beside_a_tool_result(first)})
    assert r.status_code == 400 and "moderation.safe_models" in r.text


async def test_shadow_records_a_prompt_beside_a_tool_result(client, gateway, checked):
    use(gateway, mode="shadow")
    h = {**auth(), "x-session-id": "mod-mid-shadow"}
    first = await start(client, h)
    r = await client.post("/v1/messages", headers=h, json={"model": "big", "max_tokens": 20, "messages": beside_a_tool_result(first)})
    assert r.status_code == 200 and client_tags(await last_row(gateway)) == {"moderation": "flagged:violence"}


async def test_tool_results_alone_are_not_sent_to_moderation(client, gateway, checked):
    use(gateway, mode="refuse")
    h = {**auth(), "x-session-id": "mod-mid-none"}
    first = await start(client, h)
    checked.clear()
    msgs = [*first, TOOL_USE, {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t1", "content": BAD}]}]
    r = await client.post("/v1/messages", headers=h, json={"model": "big", "max_tokens": 20, "messages": msgs})
    assert r.status_code == 200 and checked == []
