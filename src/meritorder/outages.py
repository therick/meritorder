"""Telling "Postgres or Redis isn't answering" from a bug (decision 128), so a request gets a 503 that says to try again
rather than a 500."""

from __future__ import annotations

import asyncio

RETRY_AFTER = {"retry-after": "5"}


def unreachable(e: BaseException) -> str | None:
    """"Postgres" or "Redis" when ``e`` says that store can't be reached or is restarting, else None."""
    from redis.exceptions import ConnectionError as RedisConnectionError, TimeoutError as RedisTimeoutError

    if isinstance(e, (RedisConnectionError, RedisTimeoutError)):  # a loading or read-only replica's errors are among them
        return "Redis"
    from asyncpg import exceptions as pg

    if isinstance(e, (pg.PostgresConnectionError, pg.OperatorInterventionError, pg.InsufficientResourcesError, pg.InterfaceError,
                      OSError, TimeoutError)):
        return "Postgres"  # a plain network error: only asyncpg lets those through (redis-py wraps its own)
    return None


_abandoned: set[asyncio.Task] = set()  # lookups given up on, until they end


async def within(seconds: float, coro):
    """``coro``'s result, or TimeoutError after ``seconds``. Unlike ``asyncio.timeout`` it doesn't wait for the work to take
    its cancellation: asyncpg first tells the server, which takes for ever when the server is what hangs."""
    task = asyncio.ensure_future(coro)
    try:
        done, _ = await asyncio.wait({task}, timeout=seconds)
        if done:
            return task.result()
        raise TimeoutError(f"no answer in {seconds:g}s")
    finally:
        if not task.done():
            _abandoned.add(task)
            task.add_done_callback(lambda t: (_abandoned.discard(t), t.cancelled() or t.exception()))
            task.cancel()
