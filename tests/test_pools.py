"""Small connection pools for upstream calls and the load generator (backends/pools.py), and the gateway's worker count."""

import httpx
import pytest

from meritorder.backends.pools import POOL_SIZE, PoolSet
from meritorder.cli import serve_workers


def test_split_into_small_pools():
    s = PoolSet(10.0, 500, 100)
    assert s.count == 16  # 500 / 32, rounded up
    assert s.limits.max_connections == 32 and s.limits.max_connections <= POOL_SIZE
    assert s.limits.max_keepalive_connections == 7  # 100 kept alive in all, split
    assert s.count * s.limits.max_connections >= 500


def test_small_limits_stay_one_pool():
    s = PoolSet(10.0, 8, 8)
    assert s.count == 1 and s.limits.max_connections == 8


async def test_turns_and_one_tls_context():
    s = PoolSet(10.0, 100, 100, pool_size=25)
    got = [s.next() for _ in range(8)]
    assert len({id(c) for c in got}) == 4  # four pools, in turn
    assert got[:4] == got[4:]
    assert len(s.made()) == 4
    contexts = {id(c._transport._pool._ssl_context) for c in s.made()}
    assert len(contexts) == 1  # made once, shared
    await s.aclose()
    assert all(c.is_closed for c in s.made())


async def test_pools_are_made_when_first_used():
    s = PoolSet(10.0, 500, 100)
    s.next()
    assert len(s.made()) == 1


async def test_of_a_client_is_that_client():
    c = httpx.AsyncClient()
    s = PoolSet.of(c)
    assert s.next() is c and s.next() is c
    await s.aclose()


async def test_kwargs_reach_each_pool():
    seen = []

    def handler(request):
        seen.append(str(request.url))
        return httpx.Response(200, json={})

    s = PoolSet(10.0, 64, 64, pool_size=16, base_url="http://gw.test", transport=httpx.MockTransport(handler))
    for _ in range(5):
        await s.next().get("/x")
    assert seen == ["http://gw.test/x"] * 5
    await s.aclose()


async def test_http_backend_uses_small_pools():
    from meritorder.backends.auth import BackendAuthProvider
    from meritorder.backends.http import HTTPBackend
    from meritorder.config import BackendConfig

    b = HTTPBackend(BackendConfig(name="p", kind="api", format="openai", base_url="https://api.example.test/v1"), BackendAuthProvider())
    assert b.pools.limits.max_connections <= POOL_SIZE and b.pools.count > 1
    first, second = b.client, b.client
    assert first is not second  # each request takes the next pool
    mine = httpx.AsyncClient()
    b.client = mine  # tests put in a client of their own
    assert b.client is mine and b.client is mine
    await b.close()


@pytest.mark.parametrize("value,expected", [("1", 1), (3, 3), ("4", 4)])
def test_workers_number(value, expected):
    assert serve_workers(value) == expected


def test_workers_auto(monkeypatch):
    import meritorder.cli as cli

    monkeypatch.setattr(cli, "cpus", lambda: 6)
    assert serve_workers("auto") == 6 and serve_workers("AUTO") == 6


@pytest.mark.parametrize("value", ["0", "-2", "many"])
def test_workers_refused(value):
    with pytest.raises(SystemExit):
        serve_workers(value)
