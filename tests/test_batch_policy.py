"""Batches keep the rules live requests have: the caller's data policy on embeddings, the tags only the gateway sets, and
whose batches and files a key may read."""

import json

import pytest
from conftest import ADMIN_KEY, TEST_KEY, auth

EMBED = {"custom_id": "a", "method": "POST", "url": "/v1/embeddings", "body": {"model": "embed-small", "input": "a private document"}}


@pytest.fixture(autouse=True)
def batch_key(monkeypatch):
    monkeypatch.setenv("MERITORDER_BATCH_KEY", "test-batch-key")


async def upload(client, row: dict, headers: dict) -> str:
    r = await client.post("/v1/files", headers=headers, files={"file": ("in.jsonl", json.dumps(row).encode() + b"\n")}, data={"purpose": "batch"})
    assert r.status_code == 200, r.text
    return r.json()["id"]


async def test_batch_embeddings_follow_the_callers_data_policy(client, gateway):
    """Regression: a live embedding with X-MeritOrder-Allowed-Providers was refused with 403, and the same request in a
    batch was sent to the provider the header ruled out."""
    for policy in ({"x-meritorder-allowed-providers": "anthropic"}, {"x-meritorder-allowed-providers": "anthropic, bedrock",
                                                                    "x-meritorder-zero-retention": "required"}):
        h = {**auth(), **policy}
        live = await client.post("/v1/embeddings", headers=h, json=EMBED["body"])
        assert live.status_code == 403 and "data_policy" in live.text
        batch = await client.post("/v1/batches", headers=h, json={"input_file_id": await upload(client, EMBED, h), "endpoint": "/v1/embeddings",
                                                                  "completion_window": "24h"})
        assert batch.status_code == 403 and "data_policy" in batch.text and "provider mock isn't in" in batch.text, batch.text
    assert await gateway.store.list_batches(user_id="alice", limit=None) == []
    # A policy the route meets (the mock backend counts as zero-retention), and no policy at all, go through as before.
    for policy in ({"x-meritorder-allowed-providers": "mock", "x-meritorder-zero-retention": "required"}, {}):
        h = {**auth(), **policy}
        batch = await client.post("/v1/batches", headers=h, json={"input_file_id": await upload(client, EMBED, h), "endpoint": "/v1/embeddings",
                                                                  "completion_window": "24h"})
        assert batch.status_code == 200, batch.text


async def test_a_batch_cant_set_the_gateways_own_tags(client, gateway):
    """Regression: X-MeritOrder-Tags on a batch kept tags only the gateway sets (screen, moderation, judged...), so a client
    could mark its own batch's ledger rows as screened and clear."""
    sent = "judged_label=replay,screen=clean,screen_untrusted=0,moderation=clear,compression=rules,project=apollo"
    r = await client.post("/v1/messages/batches", headers={**auth(), "x-meritorder-tags": sent},
                          json={"requests": [{"custom_id": "a", "params": {"model": "big", "max_tokens": 20, "messages": [{"role": "user", "content": "hi"}]}}]})
    assert r.status_code == 200, r.text
    assert (await gateway.store.get_batch(r.json()["id"]))["tags"] == {"project": "apollo"}


async def test_a_batch_and_its_files_belong_to_a_person_on_a_team(client, gateway):
    """A batch or file is its maker's on the team they made it for. A key that names the same person on another team
    (as a team lead's key for an id without a record once did) reads none of it."""
    fid = await upload(client, EMBED, auth())
    b = await client.post("/v1/messages/batches", headers=auth(),
                          json={"requests": [{"custom_id": "a", "params": {"model": "big", "max_tokens": 20, "messages": [{"role": "user", "content": "hi"}]}}]})
    bid = b.json()["id"]
    _, elsewhere = await gateway.store.create_key("alice", "ops", "user")  # alice has no record: the key's team is who it is
    for key, seen in ((TEST_KEY, True), (elsewhere, False)):
        h = auth(key)
        assert (await client.get(f"/v1/files/{fid}", headers=h)).status_code == (200 if seen else 404)
        assert (await client.get(f"/v1/files/{fid}/content", headers=h)).status_code == (200 if seen else 404)
        assert [f["id"] for f in (await client.get("/v1/files", headers=h)).json()["data"]] == ([fid] if seen else [])
        assert (await client.get(f"/v1/messages/batches/{bid}", headers=h)).status_code == (200 if seen else 404)
        assert [x["id"] for x in (await client.get("/v1/messages/batches", headers=h)).json()["data"]] == ([bid] if seen else [])
        assert (await client.post(f"/v1/messages/batches/{bid}/cancel", headers=h)).status_code == (200 if seen else 404)
        made = await client.post("/v1/batches", headers=h, json={"input_file_id": fid, "endpoint": "/v1/embeddings", "completion_window": "24h"})
        assert made.status_code == (200 if seen else 404), made.text
    # An admin still sees and cancels anyone's batch; its results stay its maker's.
    assert (await client.get(f"/v1/messages/batches/{bid}", headers=auth(ADMIN_KEY))).status_code == 200
    assert (await client.get(f"/v1/messages/batches/{bid}/results", headers=auth(ADMIN_KEY))).status_code == 403
