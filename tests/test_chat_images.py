"""A chat request that asks for an image gets one, in the client's format (chat_images.py, decision 89)."""

import base64
import copy
import json

import pytest
import yaml
from conftest import TEST_CONFIG, auth, last_row

from meritorder import chat_images
from meritorder.config import load_config

PNG = "data:image/png;base64," + base64.b64encode(b"\x89PNG\r\n\x1a\nday").decode()


@pytest.fixture
def cfg(tmp_path):
    raw = copy.deepcopy(TEST_CONFIG)
    raw["models"]["painter"] = {"kind": "image", "routes": [{"backend": "mock-openai", "model": "painter-2",
                                                             "price": {"input": 5, "image_input": 8, "image_output": 30}}]}
    path = tmp_path / "meritorder.yaml"
    path.write_text(yaml.safe_dump(raw))
    return load_config(path)


def user(text, *images):
    return {"role": "user", "content": [{"type": "text", "text": text}, *({"type": "image_url", "image_url": {"url": u}} for u in images)]}


# --------------------------------------------------------------- from the conversation

def test_prompt_and_images_from_the_conversation():
    req, edit = chat_images.image_request({"messages": [user("a lighthouse")]})
    assert req == {"prompt": "a lighthouse"} and not edit
    req, edit = chat_images.image_request({"messages": [user("make it night", PNG)], "image_config": {"size": "1024x1024"}})
    assert edit and req["images"] == [{"image_url": PNG}] and req["size"] == "1024x1024"
    # No image in the latest message: the last one the assistant returned is refined.
    thread = [user("a lighthouse"), {"role": "assistant", "content": "", "images": [{"type": "image_url", "image_url": {"url": PNG}}]},
              user("now make the sky purple")]
    req, edit = chat_images.image_request({"messages": thread})
    assert edit and req == {"prompt": "now make the sky purple", "images": [{"image_url": PNG}]}
    anthropic = [{"role": "user", "content": "a cat"},
                 {"role": "assistant", "content": [{"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "QUJD"}}]},
                 {"role": "user", "content": "give it a hat"}]
    assert chat_images.image_request({"messages": anthropic})[0]["images"] == [{"image_url": "data:image/png;base64,QUJD"}]
    with pytest.raises(chat_images.MediaError, match="no text"):
        chat_images.image_request({"messages": [{"role": "user", "content": [{"type": "image_url", "image_url": {"url": PNG}}]}]})
    with pytest.raises(chat_images.MediaError, match="unknown image_config"):
        chat_images.image_request({"messages": [user("x")], "image_config": {"colour": "red"}})


# --------------------------------------------------------------- the endpoints

async def test_openai_chat_gets_an_image(client, gateway):
    r = await client.post("/v1/chat/completions", headers=auth(), json={"model": "painter", "messages": [user("a lighthouse")]})
    assert r.status_code == 200, r.text
    msg = r.json()["choices"][0]["message"]
    assert msg["content"] == "" and msg["images"][0]["image_url"]["url"].startswith("data:image/png;base64,")
    assert r.json()["model"] == "painter" and r.json()["usage"]["completion_tokens"] == 1056
    row = await last_row(gateway)
    assert row["client_format"] == "image" and row["tags"]["chat_image"] == "1" and row["units"] == 1
    assert float(r.headers["x-meritorder-cost-usd"]) == pytest.approx((20 * 5 + 1056 * 30) / 1e6)


async def test_modalities_and_the_tier(client):
    body = {"model": "auto", "modalities": ["image", "text"], "messages": [user("a lighthouse")]}
    r = await client.post("/v1/chat/completions", headers=auth(), json=body)
    assert r.status_code == 200 and r.headers["x-meritorder-model"] == "painter"
    r = await client.post("/v1/chat/completions", headers=auth(), json={**body, "model": "small"})
    assert r.status_code == 400 and "doesn't make images" in r.text
    r = await client.post("/v1/chat/completions", headers=auth(), json={"model": "small", "messages": [user("hi")]})
    assert r.status_code == 200 and "choices" in r.json()  # an ordinary chat is untouched


async def test_a_thread_refines_its_last_image(client, gateway):
    thread = [user("a lighthouse"), {"role": "assistant", "content": "", "images": [{"type": "image_url", "image_url": {"url": PNG}}]},
              user("make it night")]
    r = await client.post("/v1/chat/completions", headers=auth(), json={"model": "painter", "messages": thread})
    assert r.status_code == 200, r.text
    row = await last_row(gateway)
    assert row["tags"]["image_edit"] == "1" and row["input_tokens"] == 520  # the image went in


async def test_openai_stream(client):
    r = await client.post("/v1/chat/completions", headers=auth(), json={"model": "painter", "stream": True, "messages": [user("x")]})
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/event-stream")
    chunks = [line[6:] for line in r.text.splitlines() if line.startswith("data: ")]
    assert chunks[-1] == "[DONE]" and json.loads(chunks[0])["choices"][0]["delta"]["images"]
    assert json.loads(chunks[1])["choices"][0]["finish_reason"] == "stop"


async def test_anthropic_messages(client):
    body = {"model": "painter", "max_tokens": 100, "messages": [{"role": "user", "content": "a lighthouse"}]}
    r = await client.post("/v1/messages", headers=auth(), json=body)
    assert r.status_code == 200, r.text
    block = r.json()["content"][0]
    assert block["type"] == "image" and block["source"]["media_type"] == "image/png" and r.json()["stop_reason"] == "end_turn"
    r = await client.post("/v1/messages", headers=auth(), json={**body, "stream": True})
    names = [line[7:] for line in r.text.splitlines() if line.startswith("event: ")]
    assert names == ["message_start", "content_block_start", "content_block_stop", "message_delta", "message_stop"]


async def test_responses_api(client):
    r = await client.post("/v1/responses", headers=auth(), json={"model": "painter", "input": "a lighthouse"})
    assert r.status_code == 200, r.text
    item = r.json()["output"][0]
    assert item["type"] == "image_generation_call" and item["status"] == "completed" and item["result"] and item["output_format"] == "png"
    r = await client.post("/v1/responses", headers=auth(), json={"model": "painter", "input": "a lighthouse", "stream": True})
    names = [line[7:] for line in r.text.splitlines() if line.startswith("event: ")]
    assert names == ["response.created", "response.output_item.added", "response.output_item.done", "response.completed"]


# --------------------------------------------------------------- the CLI

@pytest.fixture
def live(cfg):
    import logging

    from test_cli import LiveGateway

    level = logging.getLogger("httpx").level  # the CLI quiets httpx for its own run: put it back for the tests after
    with LiveGateway(cfg) as g:
        yield g
    logging.getLogger("httpx").setLevel(level)


def test_cli_makes_and_edits_images(live, tmp_path, capsys):
    from conftest import TEST_KEY

    from meritorder import cli

    out = tmp_path / "lighthouse.png"
    cli.main(["image", "a lighthouse", "--model", "painter", "--out", str(out), "--gateway", live.url, "--key", TEST_KEY])
    printed = capsys.readouterr()
    assert printed.out.strip() == str(out) and out.read_bytes().startswith(b"\x89PNG") and "painter: 1 image" in printed.err
    cli.main(["image", "make it night", "--edit", str(out), "-n", "2", "--model", "painter", "--out", str(tmp_path / "night.png"),
              "--gateway", live.url, "--key", TEST_KEY])
    assert capsys.readouterr().out.split() == [str(tmp_path / "night-1.png"), str(tmp_path / "night-2.png")]
    with pytest.raises(SystemExit, match="no such file"):
        cli.main(["image", "x", "--edit", str(tmp_path / "missing.png"), "--gateway", live.url, "--key", TEST_KEY])


async def test_responses_keep_the_image_options(client, gateway):
    r = await client.post("/v1/responses", headers=auth(), json={"model": "painter", "input": "x", "image_config": {"size": "1024x1024", "n": 2}})
    assert r.status_code == 200 and len(r.json()["output"]) == 2  # image_config reached the image request


# --------------------------------------------------------------- a stored Responses chain

async def test_a_stored_chain_keeps_its_images(client, gateway, monkeypatch):
    from test_stored_responses import spy, stored_mode

    monkeypatch.setenv("MERITORDER_RESPONSES_KEY", "test-responses-key")
    stored_mode(gateway)
    r1 = await client.post("/v1/responses", headers=auth(), json={"model": "painter", "input": "a lighthouse"})
    assert r1.status_code == 200, r1.text
    first = r1.json()
    assert first["id"].startswith("resp_") and first["store"] is True
    assert (await client.get(f"/v1/responses/{first['id']}", headers=auth())).json()["output"][0]["type"] == "image_generation_call"
    # The next turn refines the image the chain made.
    r2 = await client.post("/v1/responses", headers=auth(), json={"model": "painter", "input": "make it night", "previous_response_id": first["id"]})
    assert r2.status_code == 200, r2.text
    row = await last_row(gateway)
    assert row["tags"]["image_edit"] == "1" and row["input_tokens"] == 520
    # A chat model after it gets the conversation without the images (chat APIs take none from the assistant).
    sent = spy(gateway, "mock-openai")
    r3 = await client.post("/v1/responses", headers=auth(), json={"model": "small", "input": "thanks", "previous_response_id": r2.json()["id"]})
    assert r3.status_code == 200, r3.text
    assistant = [m for m in sent[-1]["messages"] if m["role"] == "assistant"]
    assert assistant and all("images" not in m and m["content"] == "[an image]" for m in assistant)
