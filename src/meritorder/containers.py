"""The memory size of an OpenAI code-interpreter container a request names by id (decision 110).

OpenAI bills a container per 20-minute session at a price set by its memory. A request that makes a new container says
the size in the tool (``container.memory_limit``); one that names an existing container (``"container": "cntr_..."``)
doesn't. Nor does the reply, which names the container each ``code_interpreter_call`` ran in (``container_id``): in
auto mode OpenAI may have reused an active container that a ``code_interpreter_call`` earlier in the model's context
used, of any size. The provider's container object says: ``GET /v1/containers/{id}`` returns ``memory_limit`` (1g, 4g,
16g or 64g) and when it expires (``expires_after`` minutes after ``last_active_at``). The gateway asks once per
container, with the route's own key: for a container the request names, beside the model call; for one the reply ran
in, after the reply. Neither holds up the reply; the answer is kept until the container expires. Where it can't find
out, the container is charged at the dearest size the route prices and the row is tagged ``usage: estimated``, except a
container the reply made new (nothing in the request named it or ran in it), which is charged at the size asked for.
Only an id shaped as OpenAI's are (``cntr_`` then letters, numbers, ``_`` or ``-``) is asked about: anything else could
change the URL's path, and is of unknown size.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time

log = logging.getLogger(__name__)

LOOKUP_SECONDS = 3.0  # the most one lookup may take; it runs beside the model call, which nearly always takes longer
IDLE_MINUTES = 20  # OpenAI's expiry when the container object doesn't say: 20 minutes after it was last used
MAX_KNOWN = 10_000  # containers remembered at once, per process
SIZES = ("1g", "4g", "16g", "64g")
CONTAINER_ID = re.compile(
    r"[A-Za-z0-9_-]{1,128}"
)  # OpenAI's are cntr_ and hex; never ".", "..", "/" or "%"


def valid_id(container_id) -> bool:
    """Whether a container id may be put in a lookup's URL (CONTAINER_ID)."""
    return (
        isinstance(container_id, str)
        and CONTAINER_ID.fullmatch(container_id) is not None
    )


def reply_containers(items: list | None) -> list[str]:
    """The containers a reply's ``code_interpreter_call`` items ran in (``container_id``), each once, in order."""
    out = [
        i["container_id"]
        for i in items or []
        if isinstance(i, dict)
        and i.get("type") == "code_interpreter_call"
        and isinstance(i.get("container_id"), str)
        and i["container_id"]
    ]
    return list(dict.fromkeys(out))


def named_containers(registry: dict | None) -> list[str]:
    """The container ids a request's code interpreters name, among the tools sent (``registry["native"]``)."""
    out = []
    for spec in (registry or {}).get("native") or []:
        if (
            isinstance(spec, dict)
            and spec.get("type") == "code_interpreter"
            and isinstance(spec.get("container"), str)
        ):
            out.append(spec["container"])
    return list(dict.fromkeys(out))


class ContainerSizes:
    """Container id -> memory size, as the provider said, kept until the container expires."""

    def __init__(self) -> None:
        self._known: dict[tuple[str, str], tuple[str, float]] = {}

    def known(self, backend: str, container_id: str) -> str | None:
        hit = self._known.get((backend, container_id))
        if hit is None:
            return None
        if hit[1] <= time.time():
            self._known.pop((backend, container_id), None)
            return None
        return hit[0]

    def remember(self, backend: str, container_id: str, obj: dict) -> str | None:
        size = str(obj.get("memory_limit") or "").lower()
        if size not in SIZES:
            return None
        now = time.time()
        after = obj.get("expires_after") or {}
        minutes = (
            after.get("minutes")
            if isinstance(after.get("minutes"), int) and after.get("minutes") > 0
            else IDLE_MINUTES
        )
        last = obj.get("last_active_at")
        last = (
            last
            if isinstance(last, (int, float)) and not isinstance(last, bool)
            else now
        )
        # This reply has just used it, so it lives at least another idle period from now.
        expires = max(last, now) + minutes * 60
        if len(self._known) >= MAX_KNOWN:
            self._known = {k: v for k, v in self._known.items() if v[1] > now}
            if len(self._known) >= MAX_KNOWN:
                self._known.pop(next(iter(self._known)))
        self._known[(backend, container_id)] = (size, expires)
        return size

    async def lookup(self, backend, container_id: str) -> str | None:
        """The container's size: remembered, or asked of the provider (``backend.retrieve_container``). None: it
        couldn't be found out (an error, a timeout, a container the provider doesn't have, a size it didn't say)."""
        if not valid_id(container_id):
            return None  # not an id OpenAI gives out: never put in a URL signed with the route's key
        size = self.known(backend.name, container_id)
        if size is not None:
            return size
        try:
            obj = await asyncio.wait_for(
                backend.retrieve_container(container_id), LOOKUP_SECONDS
            )
        except Exception as e:  # noqa: BLE001 (any failure means the size is unknown, and the reply is charged as the dearest)
            log.info(
                "%s: couldn't look up container %s: %s",
                backend.name,
                container_id,
                e or type(e).__name__,
            )
            return None
        return (
            self.remember(backend.name, container_id, obj)
            if isinstance(obj, dict)
            else None
        )

    async def sizes(self, backend, container_ids: list[str]) -> dict[str, str | None]:
        found = await asyncio.gather(*(self.lookup(backend, c) for c in container_ids))
        return dict(zip(container_ids, found, strict=True))
