"""Moderation of task starts, per team (moderation.py, decision 82)."""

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
