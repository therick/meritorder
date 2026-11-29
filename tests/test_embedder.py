"""`meritorder embedder` (embedder_service.py): static embedding models behind OpenAI's embeddings API."""

import base64
import struct

import httpx
import pytest

from meritorder import embedder_service as es


class Fake:
    """An engine: each text's vector is its length and its count of vowels and spaces, then ones."""

    def __init__(self, name="potion-base-8m", dim=4, repo="minishlab/potion-base-8M"):
        self.name, self.dim, self.repo = name, dim, repo

    def encode(self, texts):
        return [[float(len(t)), float(sum(c in "aeiou" for c in t)), float(t.count(" ")), 1.0][: self.dim] for t in texts]

    def tokens(self, texts):
        return sum(len(t.split()) for t in texts)


def client(key=None, *engines):
    engines = engines or (Fake(),)
    app = es.create_app({e.name: e for e in engines}, key)
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://e")


async def test_embeddings_in_openais_shape():
    async with client() as c:
        r = await c.post("/v1/embeddings", json={"model": "potion-base-8m", "input": ["a b", "hello"]})
        assert r.status_code == 200
        d = r.json()
        assert d["object"] == "list" and d["model"] == "potion-base-8m" and d["usage"] == {"prompt_tokens": 3, "total_tokens": 3}
        assert [x["index"] for x in d["data"]] == [0, 1] and d["data"][0]["embedding"] == [3.0, 1.0, 1.0, 1.0]
        # One string; the repository's name works too, and no model means the first one.
        for model in ("minishlab/potion-base-8M", "MINISHLAB/POTION-BASE-8M", None):
            body = {"input": "x"} | ({"model": model} if model else {})
            assert (await c.post("/v1/embeddings", json=body)).json()["data"][0]["embedding"] == [1.0, 0.0, 0.0, 1.0]
        assert (await c.get("/healthz")).json() == {"ok": True, "models": [{"id": "potion-base-8m", "dimensions": 4}]}
        assert [m["id"] for m in (await c.get("/v1/models")).json()["data"]] == ["potion-base-8m"]


async def test_dimensions_and_base64():
    async with client() as c:
        d = (await c.post("/v1/embeddings", json={"input": "aaa", "dimensions": 2})).json()
        v = d["data"][0]["embedding"]
        assert len(v) == 2 and abs(v[0] ** 2 + v[1] ** 2 - 1) < 1e-9  # the first two, normalized again
        b = (await c.post("/v1/embeddings", json={"input": "aaa", "encoding_format": "base64"})).json()["data"][0]["embedding"]
        assert list(struct.unpack("<4f", base64.b64decode(b))) == [3.0, 3.0, 0.0, 1.0]


@pytest.mark.parametrize("body, status, says", [
    ({"model": "nope", "input": "x"}, 404, "serves potion-base-8m"),
    ({"input": [[1, 2, 3]]}, 400, "token arrays"),
    ({"input": []}, 400, "non-empty"),
    ({"input": "x", "dimensions": 9}, 400, "from 1 to 4"),
    ({"input": "x", "dimensions": True}, 400, "whole number"),
    ({"input": "x", "encoding_format": "int8"}, 400, "float or base64"),
    ({"input": ["x"] * (es.MAX_INPUTS + 1)}, 400, "at most"),
])
async def test_refused(body, status, says):
    async with client() as c:
        r = await c.post("/v1/embeddings", json=body)
        assert r.status_code == status and says in r.json()["detail"]


async def test_not_json():
    async with client() as c:
        assert (await c.post("/v1/embeddings", content=b"{")).status_code == 400
        assert (await c.post("/v1/embeddings", json=[1])).status_code == 400


async def test_a_key_when_set():
    async with client("s3cret") as c:
        assert (await c.post("/v1/embeddings", json={"input": "x"})).status_code == 401
        assert (await c.get("/v1/models")).status_code == 401
        assert (await c.get("/healthz")).status_code == 200  # the health check needs none
        ok = await c.post("/v1/embeddings", json={"input": "x"}, headers={"authorization": "Bearer s3cret"})
        assert ok.status_code == 200


async def test_several_models():
    async with client(None, Fake(), Fake("potion-base-32m", 3, "minishlab/potion-base-32M")) as c:
        d = (await c.post("/v1/embeddings", json={"model": "potion-base-32m", "input": "x"})).json()
        assert d["model"] == "potion-base-32m" and len(d["data"][0]["embedding"]) == 3


def test_public_name():
    assert es.public_name("minishlab/potion-base-32M") == "potion-base-32m" and es.public_name("/models/my-model/") == "my-model"


def test_model2vec_from_a_local_folder(tmp_path):
    """The real engine, on a tiny model written here (needs the embedder extra)."""
    pytest.importorskip("model2vec")
    np = pytest.importorskip("numpy")
    from model2vec import StaticModel
    from tokenizers import Tokenizer, models, pre_tokenizers

    vocab = {"[UNK]": 0, "[PAD]": 1, "review": 2, "this": 3, "diff": 4}
    tok = Tokenizer(models.WordLevel(vocab, unk_token="[UNK]"))
    tok.pre_tokenizer = pre_tokenizers.Whitespace()
    StaticModel(np.eye(5, 3, dtype=np.float32), tok, normalize=True).save_pretrained(str(tmp_path / "tiny"))
    e = es.Model2Vec(str(tmp_path / "tiny"))
    assert e.name == "tiny" and e.dim == 3 and e.tokens(["review this diff"]) == 3
    v = e.encode(["review"])[0]
    assert len(v) == 3 and abs(sum(x * x for x in v) - 1) < 1e-6
