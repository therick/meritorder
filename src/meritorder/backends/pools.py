"""Many small httpx connection pools in place of one big one.

httpx's pool (httpcore 1.x) goes through every connection it holds each time a request starts or ends: whether each is
idle, expired or readable, which polls its socket. That's nothing with a few connections and most of the event loop
with hundreds: one pool holding 432 streams to one upstream cut a gateway from 145 to 112 requests a second and added
about 400 ms to the typical request (docs/guides/deployment.md#load-test). Split into pools of POOL_SIZE connections,
the same work is a few dozen checks a request.

A request takes one pool (``next``, in turn) and builds and sends on it; the pools share one TLS context, so they cost
no more to make than one.
"""

from __future__ import annotations

import math
import ssl

import httpx



class _Counted(httpx.AsyncByteStream):
    """A response's body, which counts as open until it's closed."""

    def __init__(self, stream, done) -> None:
        self.stream, self.done = stream, done

    def __aiter__(self):
        return self.stream.__aiter__()

    async def aclose(self) -> None:
        try:
            await self.stream.aclose()
        finally:
            self.done()


class _Client(httpx.AsyncClient):
    """Counts the requests it has open, streams included, so a replaced backend is closed only once it has none."""

    open = 0

    async def send(self, request, **kwargs):
        self.open += 1
        finished = False

        def done() -> None:
            nonlocal finished
            if not finished:
                finished = True
                self.open -= 1

        try:
            response = await super().send(request, **kwargs)
        except BaseException:
            done()
            raise
        if response.is_closed:
            done()
        else:
            response.stream = _Counted(response.stream, done)
        return response


POOL_SIZE = 32  # connections a pool holds at most; past a few dozen its bookkeeping per request starts to show


class PoolSet:
    def __init__(self, timeout: httpx.Timeout | float, max_connections: int, max_keepalive: int, pool_size: int = POOL_SIZE,
                 keepalive_expiry: float = 30, **client_kwargs) -> None:
        self.count = max(1, math.ceil(max(1, max_connections) / pool_size))
        self.limits = httpx.Limits(max_connections=math.ceil(max(1, max_connections) / self.count),
                                   max_keepalive_connections=max(1, math.ceil(max_keepalive / self.count)),
                                   keepalive_expiry=keepalive_expiry)
        self.timeout = timeout
        self.kwargs = client_kwargs
        self._ssl: ssl.SSLContext | None = None
        self._clients: list[httpx.AsyncClient | None] = [None] * self.count
        self._turn = 0

    @classmethod
    def of(cls, client: httpx.AsyncClient) -> PoolSet:
        """A set that is just ``client`` (tests, and callers that bring their own transport)."""
        out = cls(10.0, 1, 1)
        out._clients = [client]
        out.count = 1
        return out

    def next(self) -> httpx.AsyncClient:
        i = self._turn % self.count
        self._turn = i + 1
        client = self._clients[i]
        if client is None:
            if self._ssl is None and "transport" not in self.kwargs:
                self._ssl = httpx.create_ssl_context()  # verifies, and honours SSL_CERT_FILE / SSL_CERT_DIR
            extra = {} if "transport" in self.kwargs else {"verify": self._ssl}
            client = self._clients[i] = _Client(timeout=self.timeout, limits=self.limits, **extra, **self.kwargs)
        return client

    def open(self) -> int:
        """Requests open on these pools now."""
        return sum(getattr(c, "open", 0) for c in self.made())

    def made(self) -> list[httpx.AsyncClient]:
        return [c for c in self._clients if c is not None]

    async def aclose(self) -> None:
        for c in self.made():
            await c.aclose()
